#!/bin/bash
# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Lars Vilhuber and contributors.
# Author(s): Lars Vilhuber
# Licensed under the BSD 3-Clause License; see the LICENSE file at the repository root.

# Update a checkout of editor-scripts: git pull, then run install.sh with the
# installer (pip or uv) that installed aea-editor-scripts previously.
# Usage: ./update.sh [--uv | --pip] [--no-pull] [--no-skills | --skills-only]
#
# The body is a function called on the last line, so that bash has read the
# whole file before "git pull" can replace it.

PACKAGE="aea-editor-scripts"
PROBE_COMMAND="aeagit"

usage() {
    echo "Usage: $0 [--uv | --pip] [--no-pull] [--no-skills | --skills-only]"
    echo "  --uv           force uv (default: detected from the existing install)"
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

# Print the INSTALLER recorded in the package metadata (pip, uv, ...).
installer_of() {
    (cd / && "$1" -c "import importlib.metadata as m; print(m.distribution('$PACKAGE').read_text('INSTALLER') or '')" 2>/dev/null) | head -n 1 | tr -d '[:space:]'
}

main() {
    set -e
    local script_dir mode="" do_pull=1 pass=() interp installer
    script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

    for arg in "$@"; do
        case "$arg" in
            --uv) mode=uv ;;
            --pip) mode=pip ;;
            --no-pull) do_pull=0 ;;
            --no-skills|--skills-only) pass+=("$arg") ;;
            -h|--help) usage; exit 0 ;;
            *) echo "Unknown option: $arg" >&2; usage >&2; exit 1 ;;
        esac
    done

    if [[ $do_pull -eq 1 ]]; then
        echo "Updating $script_dir ..."
        git -C "$script_dir" pull --ff-only
    fi

    # uv tool install: upgrade in place, then let install.sh handle skills.
    if [[ "$mode" != pip ]] && command -v uv >/dev/null 2>&1 \
        && uv tool list 2>/dev/null | grep -q "^$PACKAGE "; then
        if [[ " ${pass[*]} " != *" --skills-only "* ]]; then
            echo "Detected uv tool install; running uv tool upgrade $PACKAGE"
            uv tool upgrade "$PACKAGE"
        fi
        if [[ " ${pass[*]} " != *" --no-skills "* ]]; then
            "$script_dir/install.sh" --skills-only
        fi
        exit 0
    fi

    if [[ -z "$mode" ]]; then
        mode=pip
        if interp="$(installed_python)"; then
            installer="$(installer_of "$interp")"
            echo "Detected $PACKAGE in $interp (installer: ${installer:-unknown})"
            if [[ "$installer" == uv ]]; then
                mode=uv
                # Have uv pip target the same environment as before.
                export UV_PYTHON="$interp"
            fi
        else
            echo "$PACKAGE not found on PATH; installing with pip"
        fi
    fi

    if [[ "$mode" == uv ]]; then
        "$script_dir/install.sh" --uv "${pass[@]}"
    else
        "$script_dir/install.sh" "${pass[@]}"
    fi
}

main "$@"; exit
