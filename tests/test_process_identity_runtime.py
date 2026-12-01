"""Hermetic checks for the opt-in harness, not container runtime evidence."""
import importlib.util
import json
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location(
    "check_process_identity_runtime",
    Path(__file__).resolve().parents[1] / "scripts" / "check_process_identity_runtime.py",
)
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


@pytest.mark.parametrize(
    "identity",
    [
        {"uid": 0, "euid": 0, "gid": 65534, "egid": 65534, "groups": [65534]},
        {"uid": 65534, "euid": 65534, "gid": 0, "egid": 0, "groups": [0]},
        {"uid": 65534, "euid": 65534, "gid": 65534, "egid": 65534, "groups": [0, 65534]},
    ],
)
def test_runtime_probe_rejects_wrong_identity_or_supplementary_groups(identity):
    with pytest.raises(RuntimeError, match="identity"):
        runtime.verify_identity(identity, 65534, 65534, explicit_group=True)


def test_runtime_probe_allows_primary_group_in_supplementary_list():
    runtime.verify_identity(
        {"uid": 65534, "euid": 65534, "gid": 10002, "egid": 10002, "groups": [10002]},
        65534, 10002, explicit_group=True,
    )


def test_prerequisite_failure_writes_failed_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.shutil, "which", lambda _: None)
    evidence = tmp_path / "evidence.json"
    with pytest.raises(SystemExit, match="required executable"):
        runtime.main(["--evidence", str(evidence)])
    result = json.loads(evidence.read_text())
    assert result["status"] == "failed"
    assert "required executable" in result["error"]
