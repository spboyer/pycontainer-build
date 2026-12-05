import importlib.util
import json
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def load_script():
    spec = importlib.util.spec_from_file_location(
        "dispatch_downstream", ROOT / "scripts" / "dispatch_downstream.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dispatch = load_script()


def job_block(workflow, job):
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    match = re.search(rf"^  {re.escape(job)}:\n(.*?)(?=^  \S|\Z)", text, re.M | re.S)
    assert match, f"{workflow} has no job {job}"
    return match.group(1)


def test_payload_pins_the_requested_release_revision():
    sha = "ABCDEF0123456789ABCDEF0123456789ABCDEF01"
    assert dispatch.build_payload("v0.3.2", "0.3.2", sha) == {
        "tag": "v0.3.2",
        "sha": sha.lower(),
        "version": "0.3.2",
    }


@pytest.mark.parametrize(
    "tag, version, sha, message",
    [
        ("0.4.0", "0.4.0", "a" * 40, "valid vMAJOR"),
        ("v0.4.0", "0.4.1", "a" * 40, "does not match"),
        ("v0.4.0", "0.4.0", "a" * 39, "40-hex"),
        ("v0.4.0", "0.4.0", "z" * 40, "40-hex"),
    ],
)
def test_payload_rejects_invalid_release_identity(tag, version, sha, message):
    with pytest.raises(ValueError, match=message):
        dispatch.build_payload(tag, version, sha)


def test_resolve_tag_peels_annotated_tags_to_a_commit(monkeypatch):
    tag_object = "b" * 40
    commit = "c" * 40
    responses = {
        "repos/example/source/git/ref/tags/v0.3.1": {
            "object": {"type": "tag", "sha": "A" * 40}
        },
        f"repos/example/source/git/tags/{'A' * 40}": {
            "object": {"type": "tag", "sha": tag_object}
        },
        f"repos/example/source/git/tags/{tag_object}": {
            "object": {"type": "commit", "sha": commit}
        },
    }
    monkeypatch.setattr(dispatch, "_gh_api", responses.__getitem__)

    assert dispatch.resolve_tag_sha("example/source", "v0.3.1") == commit


def test_resolve_tag_rejects_non_commit_or_short_sha(monkeypatch):
    monkeypatch.setattr(
        dispatch,
        "_gh_api",
        lambda endpoint: {"object": {"type": "blob", "sha": "d" * 40}},
    )
    with pytest.raises(ValueError, match="unsupported Git object type"):
        dispatch.resolve_tag_sha("example/source", "v0.4.0")

    monkeypatch.setattr(
        dispatch,
        "_gh_api",
        lambda endpoint: {"object": {"type": "commit", "sha": "d" * 39}},
    )
    with pytest.raises(ValueError, match="invalid Git object SHA"):
        dispatch.resolve_tag_sha("example/source", "v0.4.0")


def test_dry_run_prints_contract_without_dispatching(monkeypatch, capsys):
    monkeypatch.setattr(
        dispatch,
        "dispatch",
        lambda *args: pytest.fail("dry-run must not dispatch"),
    )

    dispatch.main([
        "--tag", "v0.4.0", "--version", "0.4.0", "--sha", "e" * 40, "--dry-run",
    ])

    assert json.loads(capsys.readouterr().out) == {
        "event_type": "pycontainer-released",
        "client_payload": {
            "tag": "v0.4.0",
            "version": "0.4.0",
            "sha": "e" * 40,
        },
    }


def test_dispatch_is_repeatable_without_hidden_deduplication(monkeypatch):
    requests = []

    def record(command, **kwargs):
        requests.append((command, kwargs))

    monkeypatch.setattr(dispatch.subprocess, "run", record)
    payload = dispatch.build_payload("v0.3.0", "0.3.0", "f" * 40)

    dispatch.dispatch("example/hosting", payload)
    dispatch.dispatch("example/hosting", payload)

    assert len(requests) == 2
    assert all("repos/example/hosting/dispatches" in call[0] for call in requests)
    assert all(
        json.loads(call[1]["input"]) == {
            "event_type": "pycontainer-released",
            "client_payload": payload,
        }
        for call in requests
    )


def test_release_workflow_notifies_only_after_release_and_pypi():
    notify = job_block("release.yml", "notify-downstream")

    assert "needs: [release, publish-pypi]" in notify
    assert "continue-on-error: true" in notify
    assert "ref: ${{ github.ref }}" in notify
    assert 'RELEASE_SHA=$(git rev-parse "$GITHUB_REF^{commit}")' in notify
    assert "--sha \"$RELEASE_SHA\"" in notify
    assert "DOWNSTREAM_DISPATCH_TOKEN" in notify
    assert 'echo "DOWNSTREAM_DISPATCH_TOKEN is not set;' in notify


def test_push_main_notification_contract_is_preserved():
    push = job_block("notify-downstream.yml", "aspire-hosting-main")

    assert "if: github.event_name == 'push'" in push
    assert "SHA: ${{ github.sha }}" in push
    assert "-f event_type=pycontainer-updated" in push
    assert '-f "client_payload[sha]=$SHA"' in push
    assert "pycontainer-released" not in push


def test_manual_release_resolves_the_tag_through_the_api_and_skips_bot_releases():
    manual = job_block("notify-downstream.yml", "aspire-hosting-release")

    assert "github.event_name == 'release'" in manual
    assert "github.event.release.author.login != 'github-actions[bot]'" in manual
    assert "ref: ${{ github.event.repository.default_branch }}" in manual
    assert "RELEASE_TAG: ${{ github.event.release.tag_name }}" in manual
    assert '--source-repository "$GITHUB_REPOSITORY"' in manual
    assert "--resolve-tag" in manual
    assert "github.sha" not in manual
