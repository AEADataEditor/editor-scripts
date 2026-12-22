#!/bin/bash
# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Lars Vilhuber and contributors.
# Author(s): Lars Vilhuber
# Licensed under the BSD 3-Clause License; see the LICENSE file at the repository root.

# Install or upgrade aea-editor-scripts from GitHub, and install the
# user-level Claude Code skills published in AEADataEditor/replication-template.
# Usage: ./install.sh [--uv] [--python <interpreter>] [--no-skills | --skills-only]
# Note: installation always uses --upgrade; skills are always the latest
# version from replication-template@master.
# Skills go into ${CLAUDE_CONFIG_DIR:-$HOME/.claude}. Other Claude config
# directories ($HOME/.claude, $HOME/.claude-*) are offered once; the answers
# are saved in .install.conf next to this script.
set -e

PACKAGE="aea-editor-scripts"
GITHUB_URL="git+https://github.com/AEADataEditor/editor-scripts.git"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REQUIREMENTS_FILE="$SCRIPT_DIR/requirements.txt"

TEMPLATE_TARBALL="https://codeload.github.com/AEADataEditor/replication-template/tar.gz/refs/heads/master"
TEMPLATE_TOPDIR="replication-template-master"
# Space-separated list of skills installed at user level.
USER_SKILLS="aea-multi-agent-report-review"
PRIMARY_CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
# Saved answers for other Claude config directories, one "<dir>=yes|no" per line.
CONFIG_FILE="$SCRIPT_DIR/.install.conf"

usage() {
    echo "Usage: $0 [--uv] [--python <interpreter>] [--no-skills | --skills-only]"
    echo "  --uv           use uv tool install instead of pip"
    echo "  --python <interpreter>"
    echo "                 install for this Python (default: the one pip or uv selects)"
    echo "  --no-skills    skip installing user-level Claude skills"
    echo "  --skills-only  install user-level Claude skills only (no pip)"
}

USE_UV=0
PYTHON=""
DO_PIP=1
DO_SKILLS=1
while [[ $# -gt 0 ]]; do
    case "$1" in
        --uv) USE_UV=1 ;;
        --python)
            [[ -n "${2:-}" ]] || { echo "--python needs an interpreter" >&2; exit 1; }
            PYTHON="$2"
            shift
            ;;
        --no-skills) DO_SKILLS=0 ;;
        --skills-only) DO_PIP=0 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
    esac
    shift
done
if [[ $DO_PIP -eq 0 && $DO_SKILLS -eq 0 ]]; then
    echo "--no-skills and --skills-only are mutually exclusive" >&2
    exit 1
fi

# Stop if the Python that pip installs for is older than requires-python in
# pyproject.toml. uv does this check itself.
check_pip_python() {
    local required version
    required="$(sed -n 's/^requires-python *= *">=\([0-9]*\.[0-9]*\).*/\1/p' "$SCRIPT_DIR/pyproject.toml" 2>/dev/null)" || true
    if [[ -n "$PYTHON" ]]; then
        version="$("$PYTHON" -c 'import sys; print("%d.%d" % sys.version_info[:2])')" || {
            echo "Cannot run $PYTHON" >&2
            exit 1
        }
    else
        version="$(pip --version | sed -n 's/.*(python \([0-9]*\.[0-9]*\).*/\1/p')"
    fi
    [[ -n "$required" && -n "$version" ]] || return 0
    if (( ${version%%.*} < ${required%%.*} ||
          (${version%%.*} == ${required%%.*} && ${version#*.} < ${required#*.}) )); then
        echo "ERROR: ${PYTHON:-pip} uses Python $version; aea-editor-scripts needs $required or later." >&2
        echo "Choose another Python with --python <interpreter>, or use uv with --uv." >&2
        exit 1
    fi
}

# Stop if uv tool would have to overwrite commands of another install.
check_uv_tool() {
    local cmd interp
    uv tool list 2>/dev/null | grep -q "^$PACKAGE " && return 0
    cmd="$(uv tool dir --bin)/aeagit"
    [[ -e "$cmd" ]] || return 0
    interp="$(head -n 1 "$cmd" 2>/dev/null | tr -d '\0')"
    interp="${interp#\#!}"
    echo "ERROR: $cmd belongs to another install of $PACKAGE; uv tool does not overwrite it." >&2
    echo "Remove that install, then run $0 --uv:" >&2
    echo "  ${interp%% *} -m pip uninstall $PACKAGE" >&2
    exit 1
}

install_python() {
    local installer=(pip install)
    if [[ $USE_UV -eq 1 ]]; then
        check_uv_tool
        installer=(uv tool install)
        [[ -n "$PYTHON" ]] && installer+=(--python "$PYTHON")
        "${installer[@]}" --upgrade "$GITHUB_URL"
        return 0
    fi
    check_pip_python
    [[ -n "$PYTHON" ]] && installer=("$PYTHON" -m pip install)
    "${installer[@]}" --upgrade "$GITHUB_URL"
    if [[ -f "$REQUIREMENTS_FILE" ]]; then
        "${installer[@]}" --upgrade -r "$REQUIREMENTS_FILE"
    fi
}

# Print the other Claude Code config directories ($HOME/.claude, and each
# $HOME/.claude-* holding settings.json or projects/), excluding the primary one.
other_claude_dirs() {
    local d primary
    primary="$(cd "$PRIMARY_CLAUDE_DIR" 2>/dev/null && pwd -P)" || primary="$PRIMARY_CLAUDE_DIR"
    for d in "$HOME/.claude" "$HOME"/.claude-*; do
        [[ -d "$d" ]] || continue
        [[ "$d" == "$HOME/.claude" || -f "$d/settings.json" || -d "$d/projects" ]] || continue
        [[ "$(cd "$d" && pwd -P)" == "$primary" ]] && continue
        echo "$d"
    done
}

# Print the saved answer (yes/no) for a directory, if any.
saved_choice() {
    [[ -f "$CONFIG_FILE" ]] || return 0
    awk -v key="$1=" 'index($0, key) == 1 { print substr($0, length(key) + 1) }' \
        "$CONFIG_FILE" | tail -n 1
}

# Print the Claude config directories to install skills into: the primary one,
# then each other one whose saved or newly given answer is yes. Messages go to stderr.
target_claude_dirs() {
    local d choice reply
    echo "$PRIMARY_CLAUDE_DIR"
    while IFS= read -r -u 3 d; do
        choice="$(saved_choice "$d")"
        if [[ -n "$choice" ]]; then
            echo "Saved choice for $d: $choice" >&2
        elif [[ -t 0 ]]; then
            read -r -p "Also install Claude skills into $d? [y/N] " reply
            [[ "$reply" =~ ^[Yy] ]] && choice=yes || choice=no
            echo "$d=$choice" >>"$CONFIG_FILE"
        else
            echo "Not asked about $d (no terminal); rerun interactively to choose" >&2
        fi
        [[ "$choice" == yes ]] && echo "$d"
    done 3< <(other_claude_dirs)
    if [[ -f "$CONFIG_FILE" ]]; then
        echo "To change these choices, edit or delete $CONFIG_FILE and rerun $0" >&2
    fi
    return 0
}

install_skills() {
    local tmp skill src dir skills_dir dirs=()
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' RETURN
    mapfile -t dirs < <(target_claude_dirs)
    echo "Fetching Claude skills from replication-template@master ..."
    curl -fsSL "$TEMPLATE_TARBALL" | tar -xz -C "$tmp"
    for dir in "${dirs[@]}"; do
        skills_dir="$dir/skills"
        mkdir -p "$skills_dir"
        for skill in $USER_SKILLS; do
            src="$tmp/$TEMPLATE_TOPDIR/.claude/skills/$skill"
            if [[ ! -f "$src/SKILL.md" ]]; then
                echo "WARNING: skill $skill not found in published template; skipped" >&2
                continue
            fi
            rm -rf "${skills_dir:?}/$skill"
            cp -R "$src" "$skills_dir/$skill"
            echo "Installed Claude skill $skill -> $skills_dir/$skill"
        done
    done
}

[[ $DO_PIP -eq 1 ]] && install_python
[[ $DO_SKILLS -eq 1 ]] && install_skills
exit 0
