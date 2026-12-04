"""Executable comment/suppression policy and type-baseline regressions."""
from collections import Counter
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import tokenize
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("check_type_baseline", ROOT / "scripts" / "check_type_baseline.py")
baseline = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(baseline)
ISSUE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/issues/[1-9]\d*\b")
SUPPRESSION = re.compile(r"\b(?:noqa|type:\s*ignore|pyright:\s*ignore)\b", re.I)
CODED = re.compile(
    r"(?:noqa:\s*[A-Z]+\d+(?:\s*,\s*[A-Z]+\d+)*"
    r"|(?:type|pyright):\s*ignore\s*\[[\w-]+(?:\s*,\s*[\w-]+)*\])"
    r"\s+--\s+(.+)", re.I,
)


def comment_violations(source, *, type_checked=True):
    errors = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        text = token.string
        if not type_checked and re.search(r"\b(?:type|pyright):\s*ignore\b", text):
            errors.append(f"{token.start[0]}: type suppressions require a file checked by Pyright")
        if SUPPRESSION.search(text):
            match = CODED.search(text)
            if not match or not ISSUE.search(match[1]) or not ISSUE.sub("", match[1]).strip(" ;."):
                errors.append(f"{token.start[0]}: suppression needs rule codes, -- reason and issue URL")
        if re.search(r"\b(?:TODO|FIXME)\b", text) and not ISSUE.search(text):
            errors.append(f"{token.start[0]}: TODO/FIXME needs an issue URL")
    return errors


@pytest.mark.parametrize("source", [
    "x = 1  # noqa",
    "x = 1  # noqa: F401",
    "x = 1  # type: ignore -- reason https://github.com/o/r/issues/1",
    "x = 1  # pyright: ignore[reportArgumentType] -- https://github.com/o/r/issues/1",
    "# TODO: fix it",
    "# FIXME: later",
])
def test_policy_rejects_uncoded_unexplained_or_untracked_comments(source):
    assert comment_violations(source)


@pytest.mark.parametrize("source", [
    "text = '# noqa and TODO are examples, not comments'",
    '"""A docstring mentioning FIXME is not an outstanding task."""',
    "# Explain why a constraint exists, not what the next statement does.",
    "# TODO: simplify https://github.com/o/r/issues/1",
    "x = 1  # noqa: F401, F811 -- fixture discovery; https://github.com/o/r/issues/1",
    "x = 1  # type: ignore[attr-defined] -- upstream typing gap; https://github.com/o/r/issues/1",
    "x = 1  # pyright: ignore[reportArgumentType] -- upstream typing gap; https://github.com/o/r/issues/1",
])
def test_policy_preserves_docstrings_constraints_and_tracked_exceptions(source):
    assert not comment_violations(source)


def test_type_suppressions_cannot_escape_unused_checks_outside_core():
    source = "x = 1  # pyright: ignore[reportArgumentType] -- typing gap; https://github.com/o/r/issues/1"
    assert comment_violations(source, type_checked=False)


def test_tracked_python_comments_follow_policy():
    paths = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py", "*.pyi"], cwd=ROOT,
        capture_output=True, check=True, timeout=10,
    ).stdout.decode("utf-8").split("\0")
    errors = []
    for name in paths:
        if name and (ROOT / name).is_file():
            errors.extend(f"{name}:{error}" for error in comment_violations(
                (ROOT / name).read_text(encoding="utf-8"),
                type_checked=name.startswith("src/pycontainer/"),
            ))
    assert not errors, "\n".join(errors)


def test_baseline_rejects_new_repeated_and_resolved_diagnostics():
    assert baseline.compare(Counter({"a": 2}), Counter({"a": 1})) == ["NEW a (1)"]
    assert baseline.compare(Counter({"b": 1}), Counter({"a": 1})) == [
        "NEW b (1)", "STALE a (1); regenerate the baseline to remove resolved debt",
    ]
    assert not baseline.compare(Counter({"a": 1}), Counter({"a": 1}))


def test_diagnostic_fingerprints_survive_line_movement_not_changed_code(tmp_path):
    path = tmp_path / "module.py"
    path.write_text("bad_call()\n", encoding="utf-8")
    diagnostic = {
        "file": str(path), "severity": "error", "rule": "reportCallIssue",
        "message": "Missing argument", "range": {"start": {"line": 0}},
    }
    report = {"generalDiagnostics": [diagnostic]}
    counts = baseline.diagnostic_counts(report, tmp_path)
    path.write_text("\nbad_call()\n", encoding="utf-8")
    diagnostic["range"]["start"]["line"] = 1
    assert baseline.diagnostic_counts(report, tmp_path) == counts
    path.write_text("\nother_call()\n", encoding="utf-8")
    assert baseline.diagnostic_counts(report, tmp_path) != counts
    diagnostic["rule"] = "reportUnnecessaryTypeIgnoreComment"
    with pytest.raises(ValueError, match="cannot be baselined"):
        baseline.diagnostic_counts(report, tmp_path)


def test_type_runner_passes_the_canonical_interpreter_to_pyright(tmp_path, monkeypatch):
    monkeypatch.setattr(baseline, "sys", SimpleNamespace(version_info=(3, 11), executable="canonical-python"))
    monkeypatch.setattr(baseline, "BASELINE", tmp_path / "baseline.json")

    def run(command, **kwargs):
        assert command == ["pyright", "--pythonpath", "canonical-python", "--outputjson"]
        return subprocess.CompletedProcess(command, 0, json.dumps({
            "generalDiagnostics": [], "summary": {"errorCount": 0},
        }))

    monkeypatch.setattr(baseline.subprocess, "run", run)
    baseline.main(["--write-baseline"])
    assert json.loads(baseline.BASELINE.read_text(encoding="utf-8"))["diagnostics"] == {}


def test_type_runner_rejects_a_different_interpreter(monkeypatch):
    monkeypatch.setattr(baseline, "sys", SimpleNamespace(version_info=(3, 14)))
    with pytest.raises(SystemExit, match="Python 3.11"):
        baseline.main([])
