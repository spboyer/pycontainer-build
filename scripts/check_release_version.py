"""Validate the release tag and synchronized package/plugin versions."""
import argparse
import json
import re
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def check_tag(tag: str, project: Path = ROOT / "pyproject.toml") -> None:
    version = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
    expected = f"v{version}"
    if tag != expected:
        raise ValueError(f"Release tag {tag!r} must equal {expected!r}")


def check_release_versions(root: Path = ROOT) -> str:
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    python_projects = (
        "plugins/hatch-pycontainer/pyproject.toml",
        "plugins/poetry-pycontainer/pyproject.toml",
    )
    python_modules = (
        "plugins/hatch-pycontainer/src/hatch_pycontainer/__init__.py",
        "plugins/poetry-pycontainer/src/poetry_pycontainer/__init__.py",
    )
    for relative in python_projects:
        found = tomllib.loads((root / relative).read_text(encoding="utf-8"))["project"]["version"]
        if found != version:
            raise ValueError(f"{relative} version {found!r} must equal core version {version!r}")
    for relative in python_modules:
        match = re.search(
            r'^__version__\s*=\s*"([^"]+)"',
            (root / relative).read_text(encoding="utf-8"),
            flags=re.MULTILINE,
        )
        if match is None or match.group(1) != version:
            found = None if match is None else match.group(1)
            raise ValueError(f"{relative} version {found!r} must equal core version {version!r}")
    package = json.loads((root / "plugins/vscode-pycontainer/package.json").read_text(encoding="utf-8"))
    lock = json.loads((root / "plugins/vscode-pycontainer/package-lock.json").read_text(encoding="utf-8"))
    if package["version"] != version:
        raise ValueError(
            f"plugins/vscode-pycontainer/package.json version {package['version']!r} "
            f"must equal core version {version!r}"
        )
    locked_versions = (lock["version"], lock["packages"][""]["version"])
    if any(found != version for found in locked_versions):
        raise ValueError(
            "plugins/vscode-pycontainer/package-lock.json versions "
            f"{locked_versions!r} must equal core version {version!r}"
        )
    return version


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    check_tag(args.tag)
    check_release_versions()


if __name__ == "__main__":
    main()
