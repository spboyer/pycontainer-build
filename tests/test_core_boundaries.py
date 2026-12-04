"""Executable dependency and offline-import contract for the core package."""
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("entrypoint", ["pycontainer", "pycontainer.cli"])
def test_core_imports_and_cli_help_without_site_packages_or_external_processes(tmp_path, entrypoint):
    source = r"""
import importlib
from pathlib import Path
import runpy
import sys

sys.path.insert(0, sys.argv[1])

def deny_external_effects(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system"}:
        raise AssertionError(f"Core import or CLI help attempted {event}")

sys.addaudithook(deny_external_effects)
package = Path(sys.argv[1]) / "pycontainer"
for path in sorted(package.rglob("*.py")):
    if path.name == "__main__.py":
        continue
    parts = path.relative_to(package.parent).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    importlib.import_module(".".join(parts))

entrypoint = sys.argv[2]
sys.argv = [entrypoint, "--help"]
runpy.run_module(entrypoint, run_name="__main__", alter_sys=True)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", source, str(ROOT / "src"), entrypoint],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "usage:" in result.stdout.lower()
