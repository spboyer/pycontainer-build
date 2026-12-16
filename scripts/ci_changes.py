"""Conservative change selection for the tests workflow (not release gates)."""
import json
import os
import re
from pathlib import Path, PurePosixPath
import subprocess


def documentation_only(paths):
    return bool(paths) and all(
        path.startswith("website/")
        or path in {"README.md", "AGENTS.md"}
        or (path.startswith("docs/") and PurePosixPath(path).suffix == ".md")
        for path in paths
    )


def changed_paths(event_name, event):
    if event_name == "pull_request":
        base = event["pull_request"]["base"]["sha"]
        head = event["pull_request"]["head"]["sha"]
        revision = f"{base}...{head}"
    elif event_name == "push":
        base, head = event.get("before"), event["after"]
        if not base or set(base) == {"0"} or base == head:
            print("::notice::No usable push baseline; running all checks.")
            return []
        revision = f"{base}..{head}"
    else:
        return []
    result = subprocess.run(
        ["git", "diff", "--no-renames", "--name-only", "-z", revision, "--"],
        check=True, stdout=subprocess.PIPE,
    )
    return [path.decode("utf-8") for path in result.stdout.split(b"\0") if path]


def selection(event_name, paths):
    docs_only = documentation_only(paths)
    # Main always validates the whole tree, even when it supersedes a code push.
    return {
        "core": event_name != "pull_request" or not docs_only,
        "benchmark": not docs_only,
    }


def dependency_groups_requested(event_name, event):
    """Keep the new runtime extension scoped to PRs explicitly referencing #33."""
    if event_name != "pull_request":
        return False
    pull_request = event.get("pull_request", {})
    text = f"{pull_request.get('title') or ''}\n{pull_request.get('body') or ''}"
    return bool(re.search(
        r"(?<![\w/])#33(?!\w)|https://github\.com/spboyer/pycontainer-build/issues/33(?!\w)",
        text,
    ))


def main():
    event_name = os.environ["GITHUB_EVENT_NAME"]
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    selected = selection(event_name, changed_paths(event_name, event))
    selected["dependency-groups"] = dependency_groups_requested(event_name, event)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for name, enabled in selected.items():
            output.write(f"{name}={str(enabled).lower()}\n")
    print(f"Selected checks: {selected}")


if __name__ == "__main__":
    main()
