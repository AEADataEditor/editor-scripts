#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2025-2026 Lars Vilhuber and contributors.
# Author(s): Lars Vilhuber
# Licensed under the BSD 3-Clause License; see the LICENSE file at the repository root.

"""
Jira Purge Query for AEA Data Editor
Checks if a Jira issue has completed the full workflow and is ready for purging.

An issue is considered completely done if:
- It has been in (or is currently in) at least one of these statuses:
   - "Pending openICPSR"
   - "Assess openICPSR"
   - "Pending Publication"
   - "Delete NDA data"

The issue does not need to be in "Done" status.

Issues that satisfy the above criteria but still have subtasks which are not in the
"Done" status category are reported as WARNING rather than OK. They still count towards
the number of issues ready for purge, but are listed in their own summary section with
their open subtasks shown, so they can be checked before purging.

Note: We intentionally do NOT check for "Approved" or "Submitted" as current statuses,
even though they can represent a legitimate final outcome. Doing so would require
cross-referencing MCRecommendationV2 to distinguish accepted/approved cases from
rejections that happen to pass through similarly named statuses — introducing too many
failure points. Issues should instead be checked once they reach one of the unambiguous
late-workflow statuses listed above.

Usage:
    # Check single issue
    python3 jira_purge_query.py aearep-8311

    # Check multiple issues
    python3 jira_purge_query.py aearep-8311 aearep-6782 aearep-6126

    # Verbose mode (shows status history)
    python3 jira_purge_query.py aearep-8311 -v

    # Report sizes of matching local directories (e.g. ./AEAREP-8311)
    python3 jira_purge_query.py aearep-8311 aearep-6782 -s

Environment Variables Required:
    JIRA_USERNAME - Your Jira email address
    JIRA_API_KEY  - API token from https://id.atlassian.com/manage-profile/security/api-tokens

Examples:
    AEAREP-7795 - "Done" but never in required statuses → NOT ready for purge
    AEAREP-8311 - "Done" and passed through required statuses → READY for purge
    AEAREP-9521 - passed through required statuses, but has open subtasks → WARNING
"""

import os
import sys
import argparse
from jira.exceptions import JIRAError

from aea_editor_scripts.jira_auth import SITE_URL, connect

from aea_editor_scripts import console
from aea_editor_scripts import with_docs
from aea_editor_scripts.box_config import RESTRICTED_SUBTASK_TYPE



def get_jira_client():
    """Initialize and return authenticated Jira client."""
    jira_username = os.environ.get('JIRA_USERNAME')
    jira_api_key = os.environ.get('JIRA_API_KEY')

    if not jira_username or not jira_api_key:
        print("Error: JIRA_USERNAME and JIRA_API_KEY environment variables must be set")
        sys.exit(1)

    try:
        jira, _ = connect(jira_username, jira_api_key)
        return jira
    except Exception as e:
        print(f"Error connecting to Jira: {e}")
        print("\nTroubleshooting tips:")
        print("1. Verify JIRA_API_KEY is a valid API token (not password)")
        print("2. Generate API token at: https://id.atlassian.com/manage-profile/security/api-tokens")
        print("3. Ensure your account has access to the aeadataeditors Jira instance")
        sys.exit(1)


def build_field_map(jira):
    """Build a mapping of field names to field IDs."""
    field_map = {}
    try:
        all_fields = jira.fields()
        for field in all_fields:
            field_map[field['name']] = field['id']
    except Exception as e:
        pass
    return field_map


def get_field_value(issue, field_map, field_name):
    """Get the value of a field by name."""
    field_id = field_map.get(field_name)
    if not field_id:
        return None

    try:
        return getattr(issue.fields, field_id, None)
    except Exception:
        return None


def get_mc_recommendation(issue, field_map):
    """Get the appropriate MC Recommendation field based on MCStatus.

    Returns:
        (field_name: str, field_value: str)
    """
    mc_status = get_field_value(issue, field_map, 'MCStatus')

    # Extract string value if mc_status is a Jira object
    status_value = mc_status
    if hasattr(mc_status, 'value'):
        status_value = mc_status.value
    elif isinstance(mc_status, list) and len(mc_status) > 0 and hasattr(mc_status[0], 'value'):
        status_value = mc_status[0].value

    # Always use MCRecommendationV2
    field_name = "MCRecommendationV2"

    field_value = get_field_value(issue, field_map, field_name)

    # Extract value if it's an object
    if field_value and hasattr(field_value, 'value'):
        field_value = field_value.value

    return field_name, (field_value if field_value else "N/A")


def extract_issue_number(issue_key):
    """Extract the numeric part from an issue key like AEAREP-5256 -> 5256"""
    try:
        return int(issue_key.split('-')[-1])
    except (ValueError, IndexError):
        return 0


def is_request_subtask(linked_issue):
    """Is this linked issue a restricted-data request, rightly linked as "relates to"?"""
    issuetype = getattr(getattr(linked_issue, 'fields', None), 'issuetype', None)
    return getattr(issuetype, 'name', None) == RESTRICTED_SUBTASK_TYPE


def get_revised_by_links(issue, very_verbose=False, indent=""):
    """
    Get all issues linked with "is revised by" relation type.

    Returns:
        (revised_by_issues: list, wrong_relates_links: list)
    """
    revised_by_issues = []
    wrong_relates_links = []
    current_issue_num = extract_issue_number(issue.key)

    if hasattr(issue.fields, 'issuelinks') and issue.fields.issuelinks:
        for link in issue.fields.issuelinks:
            # Check if this is an "is revised by" link
            link_type = link.type.name if hasattr(link.type, 'name') else str(link.type)

            if very_verbose:
                print(f"{indent}    Found link type: {link_type}")
                if hasattr(link.type, 'inward'):
                    print(f"{indent}      Inward description: {link.type.inward}")
                if hasattr(link.type, 'outward'):
                    print(f"{indent}      Outward description: {link.type.outward}")
                if hasattr(link, 'inwardIssue'):
                    print(f"{indent}      Inward issue: {link.inwardIssue.key}")
                if hasattr(link, 'outwardIssue'):
                    print(f"{indent}      Outward issue: {link.outwardIssue.key}")

            # Check if inward description says "is revised by" and there's an inward issue
            # This means the inwardIssue is a revision of the current issue
            if hasattr(link.type, 'inward') and 'revised by' in link.type.inward.lower():
                if hasattr(link, 'inwardIssue'):
                    revised_by_issues.append(link.inwardIssue.key)
                    if very_verbose:
                        print(f"{indent}    -> Adding revision (inward): {link.inwardIssue.key}")

            # Report "Relates" links but don't follow them (they are wrong)
            elif link_type.lower() == 'relates':
                # Check outward issue (relates to)
                if hasattr(link, 'outwardIssue') and not is_request_subtask(link.outwardIssue):
                    outward_num = extract_issue_number(link.outwardIssue.key)
                    wrong_relates_links.append(link.outwardIssue.key)
                    if very_verbose:
                        print(f"{indent}    -> Found 'Relates' link (not following): {link.outwardIssue.key}")
                # Check inward issue
                if hasattr(link, 'inwardIssue') and not is_request_subtask(link.inwardIssue):
                    inward_num = extract_issue_number(link.inwardIssue.key)
                    wrong_relates_links.append(link.inwardIssue.key)
                    if very_verbose:
                        print(f"{indent}    -> Found 'Relates' link (not following): {link.inwardIssue.key}")

    return revised_by_issues, wrong_relates_links


def find_last_revision(jira, issue_key, _visited=None):
    """Walk the "is revised by" link chain to the last (most recent) issue.

    An original ticket that was later revised keeps its own history (statuses,
    comments) unchanged; the revision is what is actually current. Callers that
    care about "the issue as it stands today" -- not the one a user happened to
    give -- should resolve through this first. Returns issue_key unchanged when
    there is no revision chain, or fetching an issue in it fails.
    """
    if _visited is None:
        _visited = set()
    if issue_key in _visited:
        return issue_key
    _visited.add(issue_key)

    try:
        issue = jira.issue(issue_key)
    except JIRAError:
        return issue_key

    revised_by_issues, _ = get_revised_by_links(issue)
    if not revised_by_issues:
        return issue_key

    return find_last_revision(jira, revised_by_issues[-1], _visited)


def get_revision_of_links(issue):
    """Keys of the issues that `issue` "is a revision of" (the earlier rounds)."""
    originals = []
    for link in getattr(issue.fields, 'issuelinks', None) or []:
        inward = getattr(link.type, 'inward', '') or ''
        if 'revised by' in inward.lower() and hasattr(link, 'outwardIssue'):
            originals.append(link.outwardIssue.key)
    return originals


def find_first_revision(jira, issue_key, _visited=None):
    """Walk the "is a revision of" link chain back to the first (original) issue.

    The inverse of find_last_revision. Returns issue_key unchanged when it is
    not a revision of anything, or fetching an issue in the chain fails.
    """
    if _visited is None:
        _visited = set()
    if issue_key in _visited:
        return issue_key
    _visited.add(issue_key)

    try:
        issue = jira.issue(issue_key)
    except JIRAError:
        return issue_key

    originals = get_revision_of_links(issue)
    if not originals:
        return issue.key

    return find_first_revision(jira, originals[0], _visited)


def revision_chain(jira, issue_key):
    """Every issue connected to issue_key by revision links, first to last.

    Starts from the original (find_first_revision) and follows "is revised by"
    forward, including every branch. Issues that cannot be fetched are skipped.
    """
    chain, queue = [], [find_first_revision(jira, issue_key)]
    while queue:
        key = queue.pop(0)
        if key in chain:
            continue
        try:
            issue = jira.issue(key)
        except JIRAError:
            continue
        chain.append(issue.key)
        revised_by_issues, _ = get_revised_by_links(issue)
        queue.extend(revised_by_issues)
    return chain


def get_open_subtasks(issue):
    """
    Get all subtasks of an issue that are not in the "Done" status category.

    A subtask is considered open if its status category is anything other than
    "Done" (e.g. "To Do" or "In Progress"). Using the status category rather than
    the status name keeps this robust to the many workflow-specific status names.

    Returns:
        open_subtasks: list of "KEY (Status)" strings
    """
    open_subtasks = []

    for subtask in getattr(issue.fields, 'subtasks', None) or []:
        status = getattr(subtask.fields, 'status', None)
        if status is None:
            continue
        category = getattr(status, 'statusCategory', None)
        category_key = getattr(category, 'key', None) if category else None
        if category_key and category_key.lower() == 'done':
            continue
        open_subtasks.append(f"{subtask.key} ({status.name})")

    return open_subtasks


def find_local_dir(issue_key, base="."):
    """Path of the directory in `base` whose name matches issue_key in any case.

    Returns None when there is no such directory or `base` cannot be read.
    """
    target = issue_key.lower()
    try:
        with os.scandir(base) as entries:
            for entry in entries:
                if entry.name.lower() == target and entry.is_dir():
                    return os.path.join(base, entry.name)
    except OSError:
        pass
    return None


def dir_size(path):
    """Total size in bytes of the regular files under `path`.

    Pure Python, so it behaves the same on Linux, macOS and Windows (cmd,
    PowerShell, Git Bash). Symlinks and Windows junctions are not followed;
    unreadable entries are skipped.
    """
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def format_mb(size_bytes):
    """Format a byte count as megabytes (1 MB = 1024*1024 bytes)."""
    return f"{size_bytes / (1024 * 1024):,.1f} MB"


def check_issue_ready_for_purge(jira, issue_key, field_map, verbose=False, very_verbose=False, _visited=None, _indent=""):
    """
    Check if issue is ready for purging based on status history.
    If the issue fails, recursively check any "is revised by" linked issues.

    Returns:
        (ready: bool, current_status: str, mc_recommendation: str, message: list|str,
         open_subtasks: list)
    """
    # Track visited issues to avoid infinite loops. A list, because the order in
    # which the chain was walked is what a failure reports.
    if _visited is None:
        _visited = []

    if issue_key in _visited:
        return False, "LOOP", "N/A", f"Already checked (circular reference)", []

    _visited.append(issue_key)

    # Match status names with case-insensitive and partial matching
    # to handle variations like "Pending publication" vs "Pending Publication"
    # and "Assess openICPSR changes" vs "Assess openICPSR"
    required_status_patterns = [
        "pending openicpsr",
        "assess openicpsr",
        "pending publication",
        "delete nda data",
    ]

    try:
        issue = jira.issue(issue_key, expand='changelog')
        current_status = issue.fields.status.name

        # Get MC Recommendation field using the same logic as jira_status_manager
        mc_rec_field_name, mc_recommendation = get_mc_recommendation(issue, field_map)

        # Track all statuses this issue has been in
        historical_statuses = set()

        # Get status history from changelog
        if hasattr(issue, 'changelog'):
            for history in issue.changelog.histories:
                for item in history.items:
                    if item.field == 'status':
                        # Add both 'from' and 'to' statuses
                        if hasattr(item, 'fromString') and item.fromString:
                            historical_statuses.add(item.fromString)
                        if hasattr(item, 'toString') and item.toString:
                            historical_statuses.add(item.toString)

        # Add current status to historical set
        historical_statuses.add(current_status)

        # Check if passed through any required status (case-insensitive partial match)
        matched_statuses = []
        for status in historical_statuses:
            status_lower = status.lower()
            for pattern in required_status_patterns:
                if pattern in status_lower:
                    matched_statuses.append(status)
                    break

        # Subtasks that are not yet closed make this an ambiguous (WARNING) case
        open_subtasks = get_open_subtasks(issue)

        if very_verbose:
            print(f"\n{_indent}{issue_key}:")
            print(f"{_indent}  Current Status: {current_status}")
            print(f"{_indent}  Current {mc_rec_field_name}: {mc_recommendation}")
            print(f"{_indent}  All Statuses: {', '.join(sorted(historical_statuses))}")
            if matched_statuses:
                print(f"{_indent}  Matched Required Statuses: {', '.join(matched_statuses)}")
            if open_subtasks:
                print(f"{_indent}  Open subtasks: {', '.join(open_subtasks)}")

        is_done = current_status == "Done"

        if matched_statuses:
            status_info = f"Current status: {current_status}; Current {mc_rec_field_name}: {mc_recommendation}"
            # Return as list with just status info (no "via" prefix for the actual passing issue)
            return True, current_status, mc_recommendation, [status_info], open_subtasks
        else:
            # Check for "is revised by" links
            revised_by_issues, wrong_relates_links = get_revised_by_links(issue, very_verbose, _indent)
            revised_by_issues = [key for key in revised_by_issues if key not in _visited]

            if revised_by_issues:
                if very_verbose:
                    print(f"{_indent}  Found {len(revised_by_issues)} 'is revised by' link(s): {', '.join(revised_by_issues)}")
                    print(f"{_indent}  Recursively checking linked issues...")

                # Recursively check each linked issue
                last_status = current_status
                last_mc_rec = mc_recommendation
                for linked_key in revised_by_issues:
                    # A previous branch may have reached this issue already
                    if linked_key in _visited:
                        continue
                    if very_verbose:
                        print(f"{_indent}  Checking linked issue: {linked_key}")

                    ready, status, mc_rec, message, linked_open_subtasks = check_issue_ready_for_purge(
                        jira, linked_key, field_map, verbose, very_verbose, _visited, _indent + "  "
                    )

                    if ready:
                        # Open subtasks anywhere along the chain are worth flagging
                        chain_open_subtasks = open_subtasks + linked_open_subtasks
                        # Build chain of links
                        if isinstance(message, list):
                            # message is already a list, prepend this link
                            return True, status, mc_rec, [f"via linked issue {linked_key}"] + message, chain_open_subtasks
                        else:
                            # Legacy string format, convert to list
                            return True, status, mc_rec, [f"via linked issue {linked_key}", message], chain_open_subtasks

                    # Track the last (deepest) linked issue's status/recommendation,
                    # since that's what should be reported when the whole chain fails
                    last_status, last_mc_rec = status, mc_rec

                # None of the linked issues passed - report the last linked issue's info,
                # not this (originating) issue's info
                status_info = f"Current status: {last_status}; Current {mc_rec_field_name}: {last_mc_rec}"
                wrong_relates_note = f" (Note: Found wrong 'Relates' links that should be 'Revision': {', '.join(wrong_relates_links)})" if wrong_relates_links else ""
                checked_revisions = _visited[_visited.index(issue_key) + 1:]
                revisions_list = ", ".join(checked_revisions)
                message = [
                    f"Neither this issue nor linked revisions ({revisions_list}) passed through required statuses{wrong_relates_note}",
                    f"Last checked: {checked_revisions[-1]}: {status_info}",
                ]
                return False, last_status, last_mc_rec, message, []
            else:
                status_info = f"Current status: {current_status}; Current {mc_rec_field_name}: {mc_recommendation}"
                wrong_relates_note = f" (Note: Found wrong 'Relates' links that should be 'Revision': {', '.join(wrong_relates_links)})" if wrong_relates_links else ""
                message = [f"Never passed through required statuses{wrong_relates_note}", status_info]
                return False, current_status, mc_recommendation, message, []

    except JIRAError as e:
        if e.status_code == 404:
            return False, "NOT_FOUND", "N/A", f"Issue does not exist", []
        else:
            return False, "ERROR", "N/A", f"Jira error: {e.text}", []
    except Exception as e:
        return False, "ERROR", "N/A", f"Error retrieving issue: {e}", []


def main():
    console.ensure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description=with_docs('Check if Jira issues are ready for purging based on status history'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Check single issue
  %(prog)s aearep-8311

  # Check multiple issues
  %(prog)s aearep-8311 aearep-6782 aearep-6126

  # Verbose mode (shows status history)
  %(prog)s aearep-8311 -v

  # Include Jira browse links for ready issues in the summary
  %(prog)s aearep-8311 aearep-6782 aearep-6126 -l

  # Report sizes of local directories named after each issue (e.g. ./aearep-8311)
  %(prog)s aearep-8311 aearep-6782 -s

Result Labels:
  OK      - passed through a required status, no open subtasks
  WARNING - passed through a required status, but has subtasks that are not Done;
            counted as ready for purge, listed in its own summary section
  FAIL    - never passed through a required status

Exit Codes:
  0 - All issues ready for purge (OK or WARNING)
  1 - One or more issues NOT ready for purge or error occurred

Environment Variables Required:
  JIRA_USERNAME - Your Jira email address
  JIRA_API_KEY  - API token from https://id.atlassian.com/manage-profile/security/api-tokens
"""
    )
    parser.add_argument(
        'issue_keys',
        nargs='+',
        help='One or more Jira issue keys (format: aearep-NNNN)'
    )
    parser.add_argument(
        '-v', '--verbose',
        action='count',
        default=0,
        help='Verbose mode: -v shows basic info, -vv shows all statuses and link details'
    )
    parser.add_argument(
        '-q', '--quiet',
        action='store_true',
        help='Quiet mode: only output issue keys that are ready for purge'
    )
    parser.add_argument(
        '-l', '--with-link',
        action='store_true',
        help='Also print a Jira browse link for each issue ready for purge (one per line)'
    )
    parser.add_argument(
        '-s', '--report-size',
        action='store_true',
        help='Report the size of a local directory named after each issue (any case) '
             'in the current directory, and per-category totals in the summary'
    )

    args = parser.parse_args()

    # Convert verbose count to boolean flags
    verbose = args.verbose >= 1
    very_verbose = args.verbose >= 2

    # Initialize Jira client
    if very_verbose:
        print(f"Connecting to Jira...")
    jira = get_jira_client()
    if very_verbose:
        print(f"✓ Connected\n")

    # Build field map
    field_map = build_field_map(jira)

    # Print summary statement in verbose mode
    if verbose and not args.quiet:
        print("Checking if Jira issues ever passed through required statuses:")
        print("  - Pending openICPSR")
        print("  - Assess openICPSR")
        print("  - Pending Publication")
        print("  - Delete NDA data")
        print("Issues that qualify but still have open subtasks are flagged as WARNING.")
        print()

    # Check each issue
    all_ready = True
    ready_issues = []
    warning_issues = []
    local_sizes = {}  # normalized key -> bytes, for issues with a local directory

    for issue_key in args.issue_keys:
        # Normalize issue key: add AEAREP- prefix if just a number
        normalized_key = issue_key.upper()
        if normalized_key.isdigit():
            normalized_key = f"AEAREP-{normalized_key}"
        elif not normalized_key.startswith("AEAREP-"):
            # Handle case where user might enter "aearep7795" or similar
            if normalized_key.startswith("AEAREP"):
                normalized_key = normalized_key.replace("AEAREP", "AEAREP-", 1)

        ready, status, mc_recommendation, message, open_subtasks = check_issue_ready_for_purge(jira, normalized_key, field_map, verbose, very_verbose)

        # Ready, but with unfinished subtasks: ambiguous, needs a human look
        warning = ready and bool(open_subtasks)

        if args.quiet:
            if ready:
                print(normalized_key)
        else:
            if warning:
                result_label, emoji = "WARNING", "⚠"
            elif ready:
                result_label, emoji = "OK", "✓"
            else:
                result_label, emoji = "FAIL", "✗"

            # Format message - if it's a list, format as bullet points
            if isinstance(message, list):
                formatted_message = "Ready for purge" if ready else "Not ready for purge"
                if warning:
                    formatted_message += ", but has open subtasks"
                print(f"{emoji} [{result_label}] {normalized_key}: {formatted_message}")
                for item in message:
                    print(f"  - {item}")
            else:
                print(f"{emoji} [{result_label}] {normalized_key}: {message}")

            if open_subtasks:
                print(f"  - Open subtasks: {', '.join(open_subtasks)}")

            if args.report_size:
                local_dir = find_local_dir(normalized_key)
                if local_dir:
                    local_sizes[normalized_key] = dir_size(local_dir)
                    print(f"  - Local directory: {os.path.basename(local_dir)} "
                          f"({format_mb(local_sizes[normalized_key])})")
                else:
                    print("  - Local directory: none")

        if warning:
            warning_issues.append(normalized_key)
        elif ready:
            ready_issues.append(normalized_key)
        else:
            all_ready = False

    # Summary
    if not args.quiet and len(args.issue_keys) > 1:
        def print_section(label, issues, size_label):
            if not issues:
                return
            print(f"{label}: {' '.join(issue.lower() for issue in issues)}")
            if args.with_link:
                for issue_key in issues:
                    print(f"{SITE_URL}/browse/{issue_key}")
            if args.report_size:
                with_dir = [k for k in issues if k in local_sizes]
                total = sum(local_sizes[k] for k in with_dir)
                print(f"{size_label} local size: {format_mb(total)} "
                      f"({len(with_dir)} of {len(issues)} with local directory)")

        print(f"\n{'='*60}")
        total_ready = len(ready_issues) + len(warning_issues)
        warning_note = f" ({len(warning_issues)} with open subtasks)" if warning_issues else ""
        print(f"Summary: {total_ready}/{len(args.issue_keys)} issues ready for purge{warning_note}")
        print_section("READY", ready_issues, "READY")
        print_section("WARNING (may have open subtasks)", warning_issues, "WARNING")

    # Exit code: 0 if all ready, 1 otherwise
    sys.exit(0 if all_ready else 1)


if __name__ == '__main__':
    main()
