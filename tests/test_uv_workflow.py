"""Entry points and documentation pins for running pycontainer-build with uv."""
from importlib import metadata
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = {"pycontainer": "pycontainer.cli:main", "pycontainer-build": "pycontainer.cli:main"}
GIT_URL = re.compile(r"git\+https://github\.com/spboyer/pycontainer-build(?:\.git)?(@<40-character SHA>|@[^\s'\"`]*)?")
GIT_PIN = re.compile(r"@(?:v\d+\.\d+\.\d+|[0-9a-f]{40}|<40-character SHA>)$")
UV_COMMAND = re.compile(r"\b(?:uvx|uv (?:tool install|add|pip install))\b[^\n]*")
PYPI_SPEC = re.compile(r"(?<![\w/.-])pycontainer-build(?![\w-])(==\S+)?")


def _documents():
    roots = [ROOT / "README.md", ROOT / "docs", ROOT / "examples", ROOT / "plugins"]
    for root in roots:
        paths = [root] if root.is_file() else root.rglob("*")
        for path in paths:
            if path.suffix in {".md", ".toml", ".yml", ".yaml"} and "node_modules" not in path.parts:
                yield path


def _environment():
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT / "src")
    return environment


def test_pyproject_declares_both_console_scripts():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["scripts"] == SCRIPTS


def test_installed_distribution_exposes_both_console_scripts():
    try:
        distribution = metadata.distribution("pycontainer-build")
    except metadata.PackageNotFoundError:
        pytest.skip("pycontainer-build is not installed in this environment")
    scripts = {
        entry.name: entry.value
        for entry in distribution.entry_points
        if entry.group == "console_scripts"
    }
    assert scripts == SCRIPTS


@pytest.mark.parametrize("module", ["pycontainer", "pycontainer.cli"])
def test_module_invocation_prints_help(module):
    result = subprocess.run(
        [sys.executable, "-m", module, "--help"],
        capture_output=True,
        text=True,
        env=_environment(),
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "build" in result.stdout


def test_python_m_pycontainer_reports_program_name():
    result = subprocess.run(
        [sys.executable, "-m", "pycontainer", "--help"],
        capture_output=True,
        text=True,
        env=_environment(),
        timeout=60,
    )
    assert result.stdout.startswith("usage: pycontainer ")


def _unpinned_package_specs(command):
    """Yield bare or loosely pinned pycontainer-build specs in one uv command."""
    text = GIT_URL.sub("GIT", command)
    for match in PYPI_SPEC.finditer(text):
        before = text[:match.start()].rstrip()
        if match.group(1):
            if not re.fullmatch(r"==\d+\.\d+\.\d+['\"]?", match.group(1)):
                yield match.group(0)
        elif text[match.end():].lstrip().startswith("@ GIT"):
            continue  # The git URL itself is checked separately.
        elif "--from" in before and not before.endswith("--from"):
            continue  # The command name run from a pinned --from source.
        else:
            yield match.group(0)


def test_documented_installs_pin_a_release_or_commit():
    unpinned = []
    for path in _documents():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            location = f"{path.relative_to(ROOT)}:{number}"
            for match in GIT_URL.finditer(line):
                if not GIT_PIN.fullmatch(match.group(1) or ""):
                    unpinned.append(f"{location}: {match.group(0)}")
            for command in UV_COMMAND.finditer(line):
                unpinned.extend(f"{location}: {spec}" for spec in _unpinned_package_specs(command.group(0)))
    assert not unpinned, "Unpinned pycontainer-build installs:\n" + "\n".join(unpinned)


def test_uv_example_pins_builder_source():
    project = tomllib.loads((ROOT / "examples" / "uv-app" / "pyproject.toml").read_text(encoding="utf-8"))
    source = project["tool"]["uv"]["sources"]["pycontainer-build"]
    assert source["git"] == "https://github.com/spboyer/pycontainer-build"
    assert re.fullmatch(r"v\d+\.\d+\.\d+", source.get("tag", "")) or re.fullmatch(
        r"[0-9a-f]{40}", source.get("rev", "")
    )
    assert project["dependency-groups"]["dev"] == ["pycontainer-build"]
    assert project["project"]["dependencies"] == []


def test_uv_example_dry_run_uses_project_configuration():
    example = ROOT / "examples" / "uv-app"
    result = subprocess.run(
        [sys.executable, "-m", "pycontainer.cli", "build", "--config", "pyproject.toml", "--dry-run"],
        capture_output=True,
        text=True,
        cwd=example,
        env=_environment(),
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "uv-app:dev" in result.stdout
    assert "Entrypoint: python -m app.main" in result.stdout
