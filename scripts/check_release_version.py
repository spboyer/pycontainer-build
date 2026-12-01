"""Reject release tags that do not exactly match the project version."""
import argparse
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def check_tag(tag: str, project: Path = ROOT / "pyproject.toml") -> None:
    version = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
    expected = f"v{version}"
    if tag != expected:
        raise ValueError(f"Release tag {tag!r} must equal {expected!r}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    check_tag(args.tag)


if __name__ == "__main__":
    main()
