# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Lars Vilhuber and contributors.
# Author(s): Lars Vilhuber
# Licensed under the BSD 3-Clause License; see the LICENSE file at the repository root.

"""install.sh and update.sh pick the installer and Python of the existing install."""
import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = "aea-editor-scripts"

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="needs bash")


class Sandbox:
    """A copy of the scripts, with stub pip, uv and Python on PATH."""

    def __init__(self, tmp):
        self.tmp = tmp
        self.log = tmp / "calls.log"
        self.repo = tmp / "repo"
        self.bin = tmp / "bin"
        self.toolbin = tmp / "toolbin"  # where uv tool puts commands
        self.repo.mkdir()
        self.bin.mkdir()
        self.toolbin.mkdir()
        for name in ("install.sh", "update.sh", "pyproject.toml",
                     "requirements.txt"):
            shutil.copy(os.path.join(ROOT, name), self.repo / name)

    def script(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)
        return path

    def python(self, name, installer="", mtime=0, version="3.12", package="0.3.1"):
        """Stub interpreter; installer="" means the package is not installed."""
        info = f"{installer} {package} {mtime} /site/{name}" if installer else ""
        return self.script(self.tmp / name / "bin" / "python", f'''
case "$*" in
    *importlib.metadata*) [[ -n "{info}" ]] || exit 1; echo "{info}" ;;
    *version_info*) echo {version} ;;
    *) echo "{name} $*" >>"{self.log}" ;;
esac
''')

    def pip(self, version="3.12"):
        self.script(self.bin / "pip", f'''
if [[ "$1" == --version ]]; then echo "pip 24 from /x (python {version})"; exit; fi
echo "pip $*" >>"{self.log}"
''')

    def uv(self, env_python="", tool=False):
        tool_python = self.python("uvtools/aea-editor-scripts", "uv")
        self.script(self.bin / "uv", f'''
case "$*" in
    "tool list"*) [[ -n "{tool or ''}" ]] && echo "{PACKAGE} v0.3.1"; exit 0 ;;
    "tool dir --bin") echo "{self.toolbin}" ;;
    "tool install"*) echo "uv $*" >>"{self.log}"
        printf '#!%s\\n' "{tool_python}" >"{self.toolbin}/aeagit"
        chmod +x "{self.toolbin}/aeagit" ;;
    "tool dir"*) echo "{self.tmp}/uvtools" ;;
    "python find"*) [[ -n "{env_python}" ]] || exit 1; echo "{env_python}" ;;
    *) echo "uv $*" >>"{self.log}" ;;
esac
''')

    def on_path(self, python, where=None):
        cmd = (where or self.bin) / "aeagit"
        cmd.write_text(f"#!{python}\n")
        cmd.chmod(0o755)

    def run(self, script, *args):
        env = {"PATH": f"{self.bin}:{self.toolbin}:/usr/bin:/bin", "HOME": str(self.tmp)}
        result = subprocess.run(
            ["bash", str(self.repo / script), "--no-skills", *args],
            env=env, cwd=self.tmp, capture_output=True, text=True, timeout=30)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return result, calls

    def update(self, *args):
        return self.run("update.sh", "--no-pull", *args)


@pytest.fixture
def box(tmp_path):
    return Sandbox(tmp_path)


def test_pip_install_is_updated_with_its_own_python(box):
    box.pip(version="3.9")
    box.on_path(box.python("py312", "pip"))
    result, calls = box.update()
    assert result.returncode == 0, result.stderr
    assert calls and all(c.startswith("py312 -m pip install --upgrade") for c in calls)


def test_newer_uv_environment_moves_to_uv_tool(box):
    box.pip()
    box.on_path(box.python("py312", "pip", mtime=100, package="0.3.38"))
    venv = box.python("venv", "uv", mtime=200, package="0.3.80")
    box.uv(venv)
    result, calls = box.update()
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1 and calls[0].startswith("uv tool install --upgrade git+")
    assert f"uv pip uninstall --python {venv} {PACKAGE}" in result.stdout
    # PATH still finds the pip copy first
    assert "WARNING" in result.stderr
    assert "0.3.38" in result.stderr and "py312" in result.stderr


@pytest.mark.parametrize("script, options", [
    ("install.sh", ["--uv"]), ("update.sh", ["--no-pull"])])
def test_uv_tool_does_not_overwrite_pip_commands(box, script, options):
    old = box.python("py312", "pip", mtime=100)
    box.on_path(old, where=box.toolbin)
    box.uv(box.python("venv", "uv", mtime=200))
    result, calls = box.run(script, *options)
    assert result.returncode != 0
    assert calls == []
    assert f"{old} -m pip uninstall {PACKAGE}" in result.stderr


def test_install_uv_passes_python(box):
    python = box.python("py313")
    box.uv()
    result, calls = box.run("install.sh", "--uv", "--python", str(python))
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    assert calls[0].startswith(f"uv tool install --python {python} --upgrade git+")


def test_install_uv_updates_existing_tool(box):
    box.uv(tool=True)
    box.on_path(box.python("uvtools/aea-editor-scripts", "uv"), where=box.toolbin)
    result, calls = box.run("install.sh", "--uv")
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1 and calls[0].startswith("uv tool install")


def test_newer_path_install_wins_over_uv_environment(box):
    box.on_path(box.python("py312", "pip", mtime=200))
    box.uv(box.python("venv", "uv", mtime=100))
    result, calls = box.update()
    assert result.returncode == 0, result.stderr
    assert calls and all(c.startswith("py312 -m pip") for c in calls)
    assert "venv" in result.stdout
    assert "WARNING" not in result.stderr


@pytest.mark.parametrize("option, prefix", [("--pip", "py312 -m pip"), ("--uv", "uv tool install")])
def test_forced_installer_selects_matching_install(box, option, prefix):
    box.on_path(box.python("py312", "pip", mtime=100))
    box.uv(box.python("venv", "uv", mtime=100))
    result, calls = box.update(option)
    assert result.returncode == 0, result.stderr
    assert calls and all(c.startswith(prefix) for c in calls)


def test_uv_environment_on_path_still_shadows_tool(box):
    venv = box.python("venv", "uv", mtime=100)
    box.on_path(venv)
    box.uv(venv)
    result, calls = box.update()
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1 and calls[0].startswith("uv tool install")
    assert f"uv pip uninstall --python {venv}" in result.stderr


def test_uv_environment_off_path_moves_without_warning(box):
    box.uv(box.python("venv", "uv", mtime=100))
    result, _ = box.update()
    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stderr


def test_uv_tool_warns_when_path_runs_another_copy(box):
    box.on_path(box.python("py312", "pip"))
    box.uv(tool=True)
    result, calls = box.update()
    assert result.returncode == 0, result.stderr
    assert calls == [f"uv tool upgrade {PACKAGE}"]
    assert "WARNING" in result.stderr and "py312" in result.stderr


def test_uv_tool_on_path_has_no_warning(box):
    box.on_path(box.python("uvtools/aea-editor-scripts", "uv"))
    box.uv(tool=True)
    result, _ = box.update()
    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stderr


def test_nothing_installed_uses_pip(box):
    box.pip()
    result, calls = box.update()
    assert result.returncode == 0, result.stderr
    assert calls and all(c.startswith("pip install --upgrade") for c in calls)


def test_install_rejects_old_python_of_pip(box):
    box.pip(version="3.9")
    result, calls = box.run("install.sh")
    assert result.returncode != 0
    assert calls == []
    assert "3.9" in result.stderr and "3.11" in result.stderr


def test_install_rejects_old_python_option(box):
    result, calls = box.run("install.sh", "--python", str(box.python("old", version="3.10")))
    assert result.returncode != 0
    assert calls == []
    assert "3.10" in result.stderr


def test_install_python_option_needs_a_value(box):
    result, calls = box.run("install.sh", "--python")
    assert result.returncode != 0
    assert calls == []
    assert "--python" in result.stderr
