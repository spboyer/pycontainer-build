"""Synthetic contracts for the versioned safe GitHub Actions workflow."""

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
HELPER_PATH = ROOT / ".github" / "scripts" / "pycontainer_safe_workflow.py"
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "pycontainer-build-safe-v0.6.0.yml"
CALLER_CONFIG = ROOT / ".github" / "pycontainer-build.toml"
DOCS = ROOT / "docs" / "github-actions.md"


def _mask_preamble():
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    match = re.search(
        r"      - name: Protect runner checkout paths\n"
        r"        shell: bash\n"
        r"        run: \|\n"
        r"(?P<body>(?: {10}.+\n)+)",
        workflow,
    )
    assert match
    return "".join(line[10:] for line in match.group("body").splitlines(keepends=True))


def _bash():
    if os.name == "nt":
        git_bash = Path(os.environ["ProgramFiles"]) / "Git" / "bin" / "bash.exe"
        assert git_bash.is_file()
        return str(git_bash)
    return "bash"


def _helper():
    spec = importlib.util.spec_from_file_location("safe_workflow_helper", HELPER_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _environment(tmp_path, *, run_id="1001", attempt="1", sha="a" * 40, pr=17):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": pr}}), encoding="utf-8")
    return {
        "GITHUB_REPOSITORY": "example/Caller",
        "GITHUB_RUN_ID": run_id,
        "GITHUB_RUN_ATTEMPT": attempt,
        "GITHUB_SHA": sha,
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_WORKSPACE": str(tmp_path),
        "GITHUB_ENV": str(tmp_path / "github-env"),
        "GITHUB_OUTPUT": str(tmp_path / "github-output"),
    }


def _write_config(tmp_path, body):
    destination = tmp_path / ".github" / "pycontainer-build.toml"
    destination.parent.mkdir()
    destination.write_text(body, encoding="utf-8")
    return destination


def _apply_environment_file(environment):
    for line in (
        Path(environment["GITHUB_ENV"]).read_text(encoding="utf-8").splitlines()
    ):
        name, value = line.split("=", 1)
        environment[name] = value


def _events(output):
    return [json.loads(line) for line in output.splitlines() if line.startswith("{")]


def test_profile_defaults_preserve_legacy_build_argv(tmp_path):
    helper = _helper()
    config = _write_config(
        tmp_path,
        """
schema = 1
[profiles.0]
tag = "ghcr.io/{caller_repository}:{caller_sha}"
""",
    )
    profile = helper.load_profile(
        config, 0, helper.runtime_context(_environment(tmp_path))
    )
    assert profile.python_version == "3.11"
    assert helper.build_argv(profile) == [
        sys.executable,
        "-m",
        "pycontainer.cli",
        "build",
        "--tag",
        f"ghcr.io/example/caller:{'a' * 40}",
        "--context",
        ".",
        "--base-image",
        "python:3.11-slim",
        "--include-deps",
        "--push",
        "--verbose",
    ]


def test_profile_flags_and_pr_placeholder_map_to_cli_arguments(tmp_path):
    helper = _helper()
    config = _write_config(
        tmp_path,
        """
schema = 1
[profiles.0]
python-version = "3.12"
tag = "ghcr.io/{caller_repository}:pr-{pull_request_number}"
base-image = "python:3.12-slim"
context = "examples/app"
push = false
dry-run = true
include-deps = false
sbom = "cyclonedx"
""",
    )
    profile = helper.load_profile(
        config, "0", helper.runtime_context(_environment(tmp_path))
    )
    assert helper.build_argv(profile)[3:] == [
        "build",
        "--tag",
        "ghcr.io/example/caller:pr-17",
        "--context",
        "examples/app",
        "--base-image",
        "python:3.12-slim",
        "--sbom",
        "cyclonedx",
        "--dry-run",
        "--verbose",
    ]


@pytest.mark.parametrize(
    "body",
    [
        'schema = true\n[profiles.0]\ntag = "app:v1"\n',
        'schema = 1\n[profiles.0]\ntag = "app:v1"\npython-version = "3.11-dev"\n',
        'schema = 1\n[profiles.0]\ntag = "app:v1"\ncontext = "../private"\n',
        'schema = 1\n[profiles.0]\ntag = "app:{branch_name}"\n',
        'schema = 1\n[profiles.0]\ntag = "app:v1"\nregistry = "example.invalid"\n',
    ],
)
def test_config_rejects_noncanonical_or_unsupported_values(tmp_path, body):
    helper = _helper()
    config = _write_config(tmp_path, body)
    with pytest.raises(helper.SafeWorkflowError):
        helper.load_profile(config, 0, helper.runtime_context(_environment(tmp_path)))


def test_prepare_omits_sensitive_malformed_config_content(
    tmp_path, monkeypatch, capsys
):
    helper = _helper()
    canary = "synthetic-sensitive-malformed-config-value"
    _write_config(
        tmp_path,
        f'schema = 1\n[profiles.0]\ntag = "{canary}"\ninvalid = [\n',
    )
    environment = _environment(tmp_path)
    monkeypatch.setattr(helper.secrets, "token_hex", lambda _: "b" * 32)
    assert helper.main(["prepare", "--profile", "0"], environ=environment) == 2
    output = capsys.readouterr().out
    assert canary not in output
    assert canary not in Path(environment["GITHUB_ENV"]).read_text(encoding="utf-8")
    events = _events(output)
    assert [event["reason"] for event in events] == [
        "configuration_started",
        "invalid_configuration",
    ]
    assert events[-1]["status"] == "failure"
    assert set(events[-1]) == helper.EVENT_KEYS


def test_unexpected_helper_error_does_not_echo_exception(monkeypatch, capsys):
    helper = _helper()
    canary = "synthetic-sensitive-internal-error"

    def fail(*_args, **_kwargs):
        raise RuntimeError(canary)

    monkeypatch.setattr(helper, "prepare", fail)
    assert helper.main(["prepare", "--profile", "0"], environ={}) == 2
    output = capsys.readouterr().out
    assert output == "::error::Safe workflow helper failed.\n"
    assert canary not in output


def test_build_suppresses_subprocess_stdout_and_stderr(tmp_path, capsys):
    helper = _helper()
    canary = "synthetic-sensitive-subprocess-value"
    code = f"import sys; print({canary!r}); sys.stderr.write({canary!r})"
    assert helper._run_suppressed([sys.executable, "-c", code], tmp_path) == (
        0,
        False,
    )
    captured = capsys.readouterr()
    assert canary not in captured.out
    assert canary not in captured.err


@pytest.mark.parametrize(
    "result,expected_status,expected_reason,expected_code",
    [
        ((7, False), "failure", "build_failed", 7),
        ((130, True), "cancelled", "job_cancelled", 130),
    ],
)
def test_failure_and_cancellation_emit_fixed_terminal_events(
    tmp_path,
    monkeypatch,
    capsys,
    result,
    expected_status,
    expected_reason,
    expected_code,
):
    helper = _helper()
    _write_config(
        tmp_path,
        """
schema = 1
[profiles.0]
tag = "synthetic-sensitive-build-tag:{caller_sha}"
push = false
dry-run = true
include-deps = false
""",
    )
    environment = _environment(tmp_path)
    environment.update(
        {
            "PYCONTAINER_SAFE_BUILD_ID": "c" * 32,
            "PYCONTAINER_SAFE_PROFILE": "0",
            "PYCONTAINER_SAFE_PHASE": "build",
            "PYCONTAINER_SAFE_TERMINAL": "0",
        }
    )
    monkeypatch.setattr(helper, "_run_suppressed", lambda *_: result)
    assert helper.run_build(environment) == expected_code
    output = capsys.readouterr().out
    assert "synthetic-sensitive-build-tag" not in output
    events = _events(output)
    assert [event["reason"] for event in events] == [
        "build_started",
        expected_reason,
    ]
    assert events[-1]["status"] == expected_status


def test_concurrent_prepares_get_distinct_build_markers(tmp_path, monkeypatch, capsys):
    helper = _helper()
    values = iter(("d" * 32, "e" * 32))
    monkeypatch.setattr(helper.secrets, "token_hex", lambda _: next(values))
    build_ids = []
    for profile in (0, 1):
        workspace = tmp_path / f"profile-{profile}"
        workspace.mkdir()
        _write_config(
            workspace,
            """
schema = 1
[profiles.0]
tag = "app:zero"
[profiles.1]
tag = "app:one"
""",
        )
        environment = _environment(workspace, run_id="4242", attempt="3", sha="f" * 40)
        assert helper.prepare(profile, environment) == 0
        _apply_environment_file(environment)
        build_ids.append(environment["PYCONTAINER_SAFE_BUILD_ID"])
    events = _events(capsys.readouterr().out)
    assert build_ids == ["d" * 32, "e" * 32]
    assert len(set(build_ids)) == 2
    assert {event["caller_run_id"] for event in events} == {4242}
    assert {event["caller_run_attempt"] for event in events} == {3}
    assert {event["profile"] for event in events} == {0, 1}


def test_workflow_mask_preamble_assembles_native_alias_at_runtime():
    preamble = _mask_preamble()
    assert "/github/workspace" not in preamble
    assert ".pycontainer-build" not in preamble
    assert "native_workspace='/github/work''space'" in preamble
    assert "workflow_alias='.pycontainer''-build'" in preamble


def test_workflow_mask_preamble_emits_exact_nested_paths_before_roots():
    host_workspace = "/home/runner/work/example/example"
    result = subprocess.run(
        [_bash(), "-c", _mask_preamble()],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GITHUB_WORKSPACE": host_workspace},
    )
    assert result.stdout.splitlines() == [
        "::add-mask::/github/workspace/.pycontainer-build",
        "::add-mask::/github/workspace",
        f"::add-mask::{host_workspace}/.pycontainer-build",
        f"::add-mask::{host_workspace}",
    ]


def test_workflow_masks_paths_before_caller_and_source_checkouts():
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    mask_step = workflow.index("name: Protect runner checkout paths")
    caller_checkout = workflow.index("name: Checkout caller repository")
    source_checkout = workflow.index(
        "name: Checkout immutable pycontainer-build workflow source"
    )
    assert mask_step < caller_checkout < source_checkout


def test_workflow_accepts_only_profile():
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert workflow.count("::add-mask::") == 4
    assert "inputs:\n      profile:" in workflow
    assert "type: number" in workflow
    inputs = workflow.split("inputs:", 1)[1].split("secrets:", 1)[0]
    for forbidden in (
        "      tag:",
        "      base-image:",
        "      context:",
        "      python-version:",
        "      sbom:",
    ):
        assert forbidden not in inputs
    assert "GITHUB_STEP_SUMMARY" not in workflow
    assert workflow.count("${{ inputs.profile }}") == 1
    assert "if: ${{ failure() }}" in workflow
    assert "if: ${{ cancelled() }}" in workflow
    assert "REGISTRY_PASSWORD: ${{ secrets.REGISTRY_PASSWORD }}" in workflow


def test_pr_smoke_uses_multiple_profiles_and_synthetic_canaries():
    tests_workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(
        encoding="utf-8"
    )
    config = CALLER_CONFIG.read_text(encoding="utf-8")
    assert (
        "uses: ./.github/workflows/pycontainer-build-safe-v0.6.0.yml" in tests_workflow
    )
    assert "profile: [0, 1]" in tests_workflow
    assert "profile: ${{ matrix.profile }}" in tests_workflow
    assert "synthetic-private-tag-profile-0" in config
    assert "synthetic-private-tag-profile-1" in config


def test_documented_retrieval_covers_attempts_and_unavailable_logs():
    docs = DOCS.read_text(encoding="utf-8")
    assert (
        "gh run view RUN_ID --repo OWNER/REPOSITORY --attempt ATTEMPT --job JOB_ID --log"
        in docs
    )
    for boundary in (
        "Repository read access is required",
        "Actions read",
        "logs were deleted or expired",
        "Offline builds have no remote GitHub log",
        "There is no fallback sink",
        "does not upload a second archive",
        "Runner debug logging",
    ):
        assert boundary in docs
    assert re.search(r"A cancellation before runner start produces no\s+job log", docs)
    assert re.search(r"legacy.+does \*\*not\*\* provide", docs, re.DOTALL)
