"""Change selection and fail-closed summary contracts for repository CI."""
import importlib.util
import json
import re
import subprocess
import textwrap
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
SPEC = importlib.util.spec_from_file_location("ci_changes", ROOT / "scripts" / "ci_changes.py")
ci_changes = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ci_changes)


@pytest.mark.parametrize("paths", [
    ["docs/TESTING.md", "README.md", "AGENTS.md"],
    ["website/package-lock.json", "website/src/pages/index.astro"],
    ["docs/guide with spaces.md", "docs/nested/\u00e9.md"],
])
def test_documentation_pr_skips_core_but_main_never_does(paths):
    assert ci_changes.selection("pull_request", paths) == {"core": False, "benchmark": False}
    assert ci_changes.selection("push", paths) == {"core": True, "benchmark": False}
    assert ci_changes.selection("workflow_dispatch", []) == {"core": True, "benchmark": True}


@pytest.mark.parametrize("paths", [
    [], ["src/pycontainer/builder.py"], ["uv.lock"], ["pyproject.toml"],
    [".github/workflows/pages.yml"], ["docs/example.py"], ["examples/app/README.md"],
    ["README.md", "tests/test_ci_selection.py"], ["unknown"], ["benchmarks/run_build_benchmarks.py"],
])
def test_unknown_code_and_workflow_changes_run_everything(paths):
    assert ci_changes.selection("pull_request", paths) == {"core": True, "benchmark": True}
    assert ci_changes.selection("push", paths) == {"core": True, "benchmark": True}


@pytest.mark.parametrize("event_name,event,revision", [
    ("pull_request", {"pull_request": {"base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}},
     f"{'a' * 40}...{'b' * 40}"),
    ("push", {"before": "a" * 40, "after": "b" * 40}, f"{'a' * 40}..{'b' * 40}"),
])
def test_complete_diff_keeps_deleted_paths_and_unusual_filenames(monkeypatch, event_name, event, revision):
    def run(command, **kwargs):
        assert command == ["git", "diff", "--no-renames", "--name-only", "-z", revision, "--"]
        assert kwargs["check"] is True
        # A code -> docs rename is deliberately returned as deletion + addition.
        return subprocess.CompletedProcess(command, 0, b"src/old.py\0docs/new.md\0docs/a\nb.md\0")

    monkeypatch.setattr(ci_changes.subprocess, "run", run)
    paths = ci_changes.changed_paths(event_name, event)
    assert paths == ["src/old.py", "docs/new.md", "docs/a\nb.md"]
    assert ci_changes.selection(event_name, paths)["core"]


@pytest.mark.parametrize("before", [None, "0" * 40, "b" * 40])
def test_missing_or_unusable_push_baseline_runs_all_checks(before, capsys):
    paths = ci_changes.changed_paths("push", {"before": before, "after": "b" * 40})
    assert ci_changes.selection("push", paths) == {"core": True, "benchmark": True}
    assert "::notice::" in capsys.readouterr().out


def test_git_diff_failure_does_not_skip_checks(monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(128, args[0])

    monkeypatch.setattr(ci_changes.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        ci_changes.changed_paths("push", {"before": "a" * 40, "after": "b" * 40})


def test_manual_selection_publishes_full_outputs(tmp_path, monkeypatch):
    event, output = tmp_path / "event.json", tmp_path / "output"
    event.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    ci_changes.main()
    assert output.read_text(encoding="utf-8") == "core=true\nbenchmark=true\ndependency-groups=false\n"


@pytest.mark.parametrize("event_name,body,expected", [
    ("pull_request", "Closes #33. Grouped image acceptance.", True),
    ("pull_request", "Relates to https://github.com/spboyer/pycontainer-build/issues/33", True),
    ("pull_request", "Closes #330", False),
    ("pull_request", "other/repo#33", False),
    ("pull_request", "https://github.com/other/repo/issues/33", False),
    ("pull_request", None, False),
    ("push", "Closes #33", False),
    ("workflow_dispatch", "#33", False),
])
def test_dependency_groups_runtime_selection_is_issue_scoped(event_name, body, expected):
    event = {"pull_request": {"body": body}}
    assert ci_changes.dependency_groups_requested(event_name, event) is expected


def job_block(name):
    return re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)", WORKFLOW, re.M | re.S)[1]


def test_every_core_job_uses_selection_and_summary():
    gate = job_block("gate")
    assert "if: always()" in gate
    gate_needs = next(line for line in gate.splitlines() if line.strip().startswith("needs:"))
    gate_dependencies = {name.strip() for name in gate_needs.split(":", 1)[1].strip(" []").split(",")}
    assert {"keyless-signing-preflight", "keyless-signing"} <= gate_dependencies
    assert "KEYLESS_SELECTED: ${{ github.event_name == 'workflow_dispatch' && inputs['keyless-signing'] || 'off' }}" in gate
    for name in (
        "ruff", "tests", "package-smoke", "poetry-plugin", "hatch-plugin",
        "vscode-extension", "reusable-workflow-smoke", "runtime-check",
        "cache-portability-populate", "cache-portability-verify",
    ):
        block = job_block(name)
        assert "needs:" in block and "changes" in block
        assert "if: needs.changes.outputs.core == 'true'" in block
        if not name.startswith("cache-portability"):
            assert name in gate
    assert "fetch-depth: 0" in job_block("changes")
    assert "needs.changes.outputs.benchmark == 'true'" in job_block("performance-baseline")
    assert "paths:" not in WORKFLOW


@pytest.mark.parametrize("command", ["populate", "verify"])
def test_cache_portability_installs_checkout_before_running_script(command):
    block = job_block(f"cache-portability-{command}")
    install = re.search(r"^\s+run: python -m pip install -e \.$", block, re.M)
    invocation = re.search(rf"^\s+python -m scripts\.check_cache_portability {command}\b", block, re.M)
    assert install and invocation and install.end() < invocation.start()


def check_gate(monkeypatch, *, core="true", fork=False, results=None,
               registry=False, benchmark=False, keyless="off", selection_result="success"):
    needs = {
        "changes": {"result": selection_result, "outputs": {"core": core}},
        **{name: {"result": "success" if core == "true" else "skipped"} for name in (
            "ruff", "tests", "package-smoke", "poetry-plugin", "hatch-plugin", "vscode-extension",
        )},
        **{name: {"result": "success" if core == "true" and not fork else "skipped"}
           for name in ("runtime-check", "reusable-workflow-smoke")},
        "registry-integration": {"result": "success" if registry else "skipped"},
        "performance-baseline": {"result": "success" if benchmark else "skipped"},
        "keyless-signing-preflight": {"result": "success" if keyless in {"preflight", "run"} else "skipped"},
        "keyless-signing": {"result": "success" if keyless == "run" else "skipped"},
    }
    for name, result in (results or {}).items():
        needs[name]["result"] = result
    monkeypatch.setenv("NEEDS", json.dumps(needs))
    for name, selected in (
        ("FORK_PR", fork), ("REGISTRY_SELECTED", registry), ("BENCHMARK_SELECTED", benchmark),
    ):
        monkeypatch.setenv(name, str(selected).lower())
    monkeypatch.setenv("KEYLESS_SELECTED", keyless)
    code = job_block("gate").split("python3 - <<'PY'\n", 1)[1].rsplit("          PY", 1)[0]
    exec(compile(textwrap.dedent(code), "CI summary", "exec"), {})


@pytest.mark.parametrize("kwargs", [
    {}, {"core": "false"}, {"fork": True},
    {"registry": True, "benchmark": True},
    {"keyless": "preflight"}, {"keyless": "run"},
])
def test_summary_accepts_only_expected_successes_and_skips(monkeypatch, kwargs):
    check_gate(monkeypatch, **kwargs)


@pytest.mark.parametrize("kwargs", [
    {"selection_result": "failure"}, {"core": None},
    {"results": {"runtime-check": "skipped"}},
    {"results": {"tests": "cancelled"}},
    {"results": {"poetry-plugin": "failure"}},
    {"results": {"ruff": "failure"}},
    {"results": {"ruff": "skipped"}},
    {"core": "false", "results": {"tests": "success"}},
    {"registry": True, "results": {"registry-integration": "skipped"}},
    {"benchmark": True, "results": {"performance-baseline": "failure"}},
    {"keyless": "preflight", "results": {"keyless-signing-preflight": "skipped"}},
    {"keyless": "preflight", "results": {"keyless-signing-preflight": "failure"}},
    {"keyless": "run", "results": {"keyless-signing-preflight": "failure"}},
    {"keyless": "run", "results": {"keyless-signing": "skipped"}},
    {"keyless": "run", "results": {"keyless-signing": "failure"}},
    {"results": {"keyless-signing": "success"}},
    {"keyless": "invalid"},
])
def test_summary_rejects_missing_failed_or_cancelled_checks(monkeypatch, kwargs):
    with pytest.raises(SystemExit):
        check_gate(monkeypatch, **kwargs)
