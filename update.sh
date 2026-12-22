#!/bin/bash
# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Lars Vilhuber and contributors.
# Author(s): Lars Vilhuber
# Licensed under the BSD 3-Clause License; see the LICENSE file at the repository root.

# Update a checkout of editor-scripts: git pull, then run install.sh with the
# installer (pip or uv) and Python of the existing aea-editor-scripts install.
# Usage: ./update.sh [--uv | --pip] [--no-pull] [--no-skills | --skills-only]
#
# The body is a function called on the last line, so that bash has read the
# whole file before "git pull" can replace it.

PACKAGE="aea-editor-scripts"
PROBE_COMMAND="aeagit"

usage() {
    echo "Usage: $0 [--uv | --pip] [--no-pull] [--no-skills | --skills-only]"
    echo "  --uv           force uv tool (default: detected from the existing install)"
    echo "  --pip          force pip"
    echo "  --no-pull      skip git pull"
    echo "  --no-skills    passed to install.sh"
    echo "  --skills-only  passed to install.sh"
}

# Print the interpreter that runs an installed console script, if any.
installed_python() {
    local cmd interp
    cmd="$(command -v "$PROBE_COMMAND" 2>/dev/null)" || return 1
    interp="$(head -n 1 "$cmd" 2>/dev/null)"
    [[ "$interp" == '#!'* ]] || return 1
    interp="${interp#\#!}"
    interp="${interp%% *}"
    [[ -x "$interp" ]] || return 1
    echo "$interp"
}

# Print the Python environment that "uv pip" uses here, if any.
uv_python() {
    command -v uv >/dev/null 2>&1 && uv python find 2>/dev/null
}

# Print "<installer> <version> <install time> <location>" of the package as seen
# by an interpreter; fail if the package is not installed there.
package_info() {
    (cd / && "$1" -c "
import importlib.metadata as m, os
d = m.distribution('$PACKAGE')
print((d.read_text('INSTALLER') or 'unknown').strip(), d.version,
      int(os.stat(str(d._path)).st_mtime), d._path)" 2>/dev/null)
}

# Warn if the commands on PATH come from another copy than the updated one.
# Argument: location of the updated copy, or a directory that contains it.
warn_path() {
    local interp installer version mtime location
    interp="$(installed_python)" || return 0
    read -r installer version mtime location < <(package_info "$interp") || return 0
    [[ "$location" == "$1" || "$interp" == "$1"/* ]] && return 0
    echo "WARNING: $(command -v "$PROBE_COMMAND") runs another copy of $PACKAGE ($version, in $interp)." >&2
    echo "  To remove that copy: $(uninstall_command "$interp" "$installer")" >&2
}

# Print the command that uninstalls a copy. Arguments: interpreter, installer.
uninstall_command() {
    if [[ "$2" == uv ]]; then
        echo "uv pip uninstall --python $1 $PACKAGE"
    else
        echo "$1 -m pip uninstall $PACKAGE"
    fi
}

main() {
    set -e
    local script_dir mode="" do_pull=1 pass=() skills_only=0
    local interp installer version mtime location
    local python="" best_installer="" best_mtime best_location
    script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

    for arg in "$@"; do
        case "$arg" in
            --uv) mode=uv ;;
            --pip) mode=pip ;;
            --no-pull) do_pull=0 ;;
            --no-skills) pass+=("$arg") ;;
            --skills-only) pass+=("$arg"); skills_only=1 ;;
            -h|--help) usage; exit 0 ;;
            *) echo "Unknown option: $arg" >&2; usage >&2; exit 1 ;;
        esac
    done

    if [[ $do_pull -eq 1 ]]; then
        echo "Updating $script_dir ..."
        git -C "$script_dir" pull --ff-only
    fi

    if [[ $skills_only -eq 1 ]]; then
        "$script_dir/install.sh" "${pass[@]}"
        exit 0
    fi

    # Look at the copy that PATH runs and the one in uv's environment. Of those
    # matching --pip or --uv (if given), update the most recently installed.
    while IFS= read -r interp; do
        read -r installer version mtime location < <(package_info "$interp") || continue
        echo "Found $PACKAGE $version in $interp (installer: $installer)"
        [[ "$mode" == uv && "$installer" != uv ]] && continue
        [[ "$mode" == pip && "$installer" == uv ]] && continue
        if [[ -z "$python" || "$mtime" -gt "$best_mtime" ]]; then
            python="$interp"
            best_installer="$installer"
            best_mtime="$mtime"
            best_location="$location"
        fi
    done < <(installed_python || true; uv_python)

    # uv tool install: upgrade in place, then let install.sh handle skills.
    if [[ "$mode" != pip ]] && command -v uv >/dev/null 2>&1 \
        && uv tool list 2>/dev/null | grep -q "^$PACKAGE "; then
        echo "Detected uv tool install; running uv tool upgrade $PACKAGE"
        uv tool upgrade "$PACKAGE"
        warn_path "$(uv tool dir)"
        if [[ " ${pass[*]} " != *" --no-skills "* ]]; then
            "$script_dir/install.sh" --skills-only
        fi
        exit 0
    fi

    [[ "$best_installer" == uv ]] && mode=uv
    if [[ "$mode" == uv ]]; then
        "$script_dir/install.sh" --uv "${pass[@]}"
        if [[ -n "$python" && "$(installed_python)" != "$python" ]]; then
            echo "$PACKAGE is now a uv tool; the copy in $python is no longer updated."
            echo "  To remove that copy: $(uninstall_command "$python" uv)"
        fi
        warn_path "$(uv tool dir)"
    elif [[ -n "$python" ]]; then
        echo "Updating the copy in $python"
        "$script_dir/install.sh" --python "$python" "${pass[@]}"
        warn_path "$best_location"
    else
        echo "No existing $PACKAGE install found; installing with pip"
        "$script_dir/install.sh" "${pass[@]}"
    fi
}

main "$@"; exit
