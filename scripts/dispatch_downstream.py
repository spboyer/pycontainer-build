"""Validate and dispatch pycontainer release notifications."""

import argparse
import json
import re
import subprocess
from urllib.parse import quote


EVENT_TYPE = "pycontainer-released"
TARGET_REPOSITORY = "spboyer/PyContainer.Aspire.Hosting"
TAG_PATTERN = re.compile(
    r"v(?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:[A-Za-z0-9.+-]*[A-Za-z0-9])?)"
)
SHA_PATTERN = re.compile(r"[0-9a-fA-F]{40}")


def validate_inputs(tag, version, sha):
    match = TAG_PATTERN.fullmatch(tag)
    if match is None:
        raise ValueError(f"tag {tag!r} is not a valid vMAJOR.MINOR.PATCH release tag")
    if match.group("version") != version:
        raise ValueError(f"version {version!r} does not match tag {tag!r}")
    if SHA_PATTERN.fullmatch(sha) is None:
        raise ValueError(f"sha {sha!r} must be a full 40-hex commit SHA")
    return sha.lower()


def build_payload(tag, version, sha):
    return {
        "tag": tag,
        "sha": validate_inputs(tag, version, sha),
        "version": version,
    }


def _gh_api(endpoint):
    result = subprocess.run(
        ["gh", "api", endpoint],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"GitHub API returned invalid JSON for {endpoint}") from exc


def resolve_tag_sha(repository, tag):
    endpoint_tag = quote(tag, safe="")
    obj = _gh_api(f"repos/{repository}/git/ref/tags/{endpoint_tag}").get("object")
    for _ in range(10):
        if not isinstance(obj, dict):
            raise ValueError(f"tag {tag!r} has no resolvable Git object")
        object_type = obj.get("type")
        object_sha = obj.get("sha")
        if not isinstance(object_sha, str) or SHA_PATTERN.fullmatch(object_sha) is None:
            raise ValueError(f"tag {tag!r} resolved to an invalid Git object SHA")
        if object_type == "commit":
            return object_sha.lower()
        if object_type != "tag":
            raise ValueError(f"tag {tag!r} resolved to unsupported Git object type {object_type!r}")
        obj = _gh_api(
            f"repos/{repository}/git/tags/{object_sha}"
        ).get("object")
    raise ValueError(f"tag {tag!r} exceeded the annotated-tag peel limit")


def dispatch(repository, payload):
    request = {
        "event_type": EVENT_TYPE,
        "client_payload": payload,
    }
    subprocess.run(
        [
            "gh",
            "api",
            f"repos/{repository}/dispatches",
            "--method",
            "POST",
            "--input",
            "-",
        ],
        input=json.dumps(request),
        check=True,
        text=True,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--version", required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--sha")
    source.add_argument("--resolve-tag", action="store_true")
    parser.add_argument("--source-repository")
    parser.add_argument("--target-repository", default=TARGET_REPOSITORY)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.resolve_tag:
        if not args.source_repository:
            parser.error("--source-repository is required with --resolve-tag")
        # Validate the tag/version independently before making an authenticated API request.
        validate_inputs(args.tag, args.version, "0" * 40)
        sha = resolve_tag_sha(args.source_repository, args.tag)
    else:
        sha = args.sha

    payload = build_payload(args.tag, args.version, sha)
    if args.dry_run:
        print(json.dumps({"event_type": EVENT_TYPE, "client_payload": payload}, sort_keys=True))
        return
    dispatch(args.target_repository, payload)


if __name__ == "__main__":
    main()
