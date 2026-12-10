import hashlib
import importlib.util
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
COMMIT = "a" * 40
RUN_ID = "12345"
RUN_ATTEMPT = "2"


def test_ci_concurrency_supersedes_pr_and_main_but_not_manual_or_release_runs():
    workflow = (WORKFLOWS / "tests.yml").read_text()
    assert "group: ${{ github.workflow }}-${{ github.event_name }}-${{ github.event.pull_request.number || (github.event_name == 'push' && github.ref) || github.run_id }}" in workflow
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' || (github.event_name == 'push' && github.ref == 'refs/heads/main') }}" in workflow
    for name in ("release.yml", "runtime-check.yml"):
        assert "concurrency:" not in (WORKFLOWS / name).read_text()


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verifier = load_script("verify_runtime_evidence")
runtime_check = load_script("check_runtime_image")


def passing_record(target):
    return {
        "schema": 1,
        "status": "passed",
        "mode": "oci-import-startup",
        "target_platform": target,
        "base_image": "python:3.11-slim",
        "commit": COMMIT,
        "run_id": RUN_ID,
        "run_attempt": RUN_ATTEMPT,
        "started_at": "2026-11-22T14:40:00+00:00",
        "finished_at": "2026-11-22T14:41:00+00:00",
        "daemon_platform": target,
        "image_platform": target,
        "image": {
            "manifest_digest": "sha256:" + "b" * 64,
            "config_digest": "sha256:" + "c" * 64,
            "layer_digests": ["sha256:" + "d" * 64],
        },
        "container_stdout": "pycontainer-runtime-dependency-ok\n",
        "docker_version": "28.0.0",
        "skopeo_version": "skopeo version 1.13.3",
        "run_url": None,
    }


def write_records(directory, records):
    for index, record in enumerate(records):
        subdir = directory / f"artifact-{index}"
        subdir.mkdir(parents=True)
        (subdir / "evidence.json").write_text(json.dumps(record))


def run_verifier(tmp_path, records, dependency_fixture="requirements"):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    write_records(evidence, records)
    summary = tmp_path / "summary.md"
    code = verifier.main([
        "--evidence-dir", str(evidence),
        "--require", "linux/amd64",
        "--require", "linux/arm64",
        "--commit", COMMIT,
        "--run-id", RUN_ID,
        "--run-attempt", RUN_ATTEMPT,
        "--dependency-fixture", dependency_fixture,
        "--summary", str(summary),
    ])
    return code, summary.read_text()


def passing_lock_record(target):
    record = passing_record(target)
    digest, packages = verifier.expected_lock_fixture(target)
    record.update(
        dependency_fixture="lockfile",
        fixture_path=verifier.LOCK_FIXTURE_PATH,
        lock_digest=digest,
        fixture_app_digest="sha256:" + hashlib.sha256(
            (verifier.LOCK_FIXTURE / "app.py").read_bytes()
        ).hexdigest(),
        locked_packages=packages,
        lock_archive_verification="passed",
        lock_runtime_verification="passed",
        container_stdout=verifier.LOCK_MARKER + "\n",
    )
    return record


def test_lock_gate_requires_matching_committed_fixture_on_both_targets(tmp_path):
    code, summary = run_verifier(
        tmp_path, [passing_lock_record("linux/amd64"), passing_lock_record("linux/arm64")],
        "lockfile",
    )
    assert code == 0
    assert "| `linux/amd64` |" in summary
    assert "| `linux/arm64` |" in summary
    assert "archive hashes were separately verified" in summary
    assert "Python only, not native binaries" in summary


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("dependency_fixture", "requirements", "dependency fixture"),
        ("fixture_path", "other/fixture", "fixture path"),
        ("lock_digest", "sha256:" + "0" * 64, "lock digest"),
        ("fixture_app_digest", "sha256:" + "0" * 64, "fixture app digest"),
        ("locked_packages", [], "locked packages"),
        ("lock_archive_verification", "failed", "lock_archive_verification"),
        ("lock_runtime_verification", "failed", "lock_runtime_verification"),
        ("container_stdout", "pycontainer-runtime-dependency-ok\n", "runtime dependency marker"),
        ("container_stdout", "noise\npycontainer-lockfile-runtime-ok\n", "runtime dependency marker"),
        ("container_stdout", " pycontainer-lockfile-runtime-ok\n", "runtime dependency marker"),
        ("commit", "b" * 40, "expected"),
        ("run_id", "9", "run_id"),
        ("run_attempt", "1", "run_attempt"),
    ],
)
def test_lock_gate_rejects_mismatched_evidence(tmp_path, field, value, reason):
    arm = passing_lock_record("linux/arm64")
    arm[field] = value
    code, summary = run_verifier(tmp_path, [passing_lock_record("linux/amd64"), arm], "lockfile")
    assert code == 1
    assert reason in summary.split("### Not validated")[1]


def test_lock_gate_rejects_ordinary_requirements_evidence(tmp_path):
    code, summary = run_verifier(
        tmp_path, [passing_record("linux/amd64"), passing_record("linux/arm64")], "lockfile"
    )
    assert code == 1
    assert summary.count("dependency fixture does not match lockfile") == 2


@pytest.mark.parametrize("field", ["name", "version", "wheel_sha256", "module_sha256", "metadata_sha256"])
def test_lock_gate_rejects_altered_locked_package_fields(field):
    record = passing_lock_record("linux/amd64")
    record["locked_packages"][0][field] = "altered"
    assert "locked packages" in verifier.rejection_reason(
        record, "linux/amd64", COMMIT, RUN_ID, RUN_ATTEMPT, "lockfile"
    )


@pytest.mark.parametrize(
    "identity",
    [
        [],
        ["--commit", COMMIT],
        ["--commit", "abc", "--run-id", RUN_ID, "--run-attempt", RUN_ATTEMPT],
    ],
)
def test_lock_gate_requires_exact_run_identity(tmp_path, identity):
    with pytest.raises(SystemExit):
        verifier.main([
            "--evidence-dir", str(tmp_path), "--require", "linux/amd64",
            "--dependency-fixture", "lockfile", *identity,
        ])


def test_lock_gate_rejects_modified_fixture_wheel(tmp_path, monkeypatch):
    import shutil
    fixture = tmp_path / "fixture"
    shutil.copytree(verifier.LOCK_FIXTURE, fixture)
    record = passing_lock_record("linux/amd64")
    wheel = fixture / "wheelhouse" / "runtime_pure-1.0-py3-none-any.whl"
    wheel.write_bytes(wheel.read_bytes() + b"bad")
    monkeypatch.setattr(verifier, "LOCK_FIXTURE", fixture)
    assert "committed lock fixture is invalid" in verifier.rejection_reason(
        record, "linux/amd64", COMMIT, RUN_ID, RUN_ATTEMPT, "lockfile"
    )


def test_lock_gate_rejects_modified_fixture_assertion_script(tmp_path, monkeypatch):
    import shutil
    fixture = tmp_path / "fixture"
    shutil.copytree(verifier.LOCK_FIXTURE, fixture)
    record = passing_lock_record("linux/amd64")
    (fixture / "app.py").write_text('print("pycontainer-lockfile-runtime-ok")\n')
    monkeypatch.setattr(verifier, "LOCK_FIXTURE", fixture)
    assert "fixture app digest" in verifier.rejection_reason(
        record, "linux/amd64", COMMIT, RUN_ID, RUN_ATTEMPT, "lockfile"
    )


def test_gate_passes_only_with_full_evidence_for_every_target(tmp_path):
    code, summary = run_verifier(
        tmp_path, [passing_record("linux/amd64"), passing_record("linux/arm64")]
    )

    assert code == 0
    assert "| `linux/amd64` |" in summary
    assert "| `linux/arm64` |" in summary
    assert "Not validated" not in summary


@pytest.mark.parametrize(
    ("shell_command", "mode"),
    [(False, "oci-import-startup"), (True, "shell-command")],
)
@pytest.mark.parametrize("startup_fails", [False, True], ids=["passed", "failed-startup"])
def test_runtime_modes_preserve_release_evidence_boundary(
    tmp_path, monkeypatch, shell_command, mode, startup_fails
):
    configs = []
    calls = []

    class FakeBuilder:
        def __init__(self, config):
            configs.append(config)
            self.config = config
            self.manifest_digest = "sha256:" + "b" * 64
            self.config_digest = "sha256:" + "c" * 64
            self.layers = [SimpleNamespace(digest="sha256:" + "d" * 64)]

        def build(self):
            output = Path(self.config.output_dir)
            output.mkdir()
            (output / "sbom.json").write_text('{"name": "runtime-fixture"}')

    def run(command, **kwargs):
        calls.append(command)
        if command[:2] == ["docker", "version"]:
            stdout = "linux/arm64" if ".Os" in command[-1] else "28.0.0"
        elif command[:3] == ["docker", "image", "inspect"]:
            stdout = "linux/arm64"
        elif command[:2] == ["skopeo", "--version"]:
            stdout = "skopeo version 1.13.3"
        elif command[:2] == ["docker", "run"]:
            if startup_fails:
                raise subprocess.CalledProcessError(
                    1, command, output="startup failed", stderr="container error"
                )
            stdout = (
                runtime_check.SHELL_COMMAND_EXPECTED
                if shell_command
                else runtime_check.RUNTIME_MARKER + "\n"
            )
        else:
            stdout = ""
        return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

    monkeypatch.setattr(runtime_check, "ImageBuilder", FakeBuilder)
    monkeypatch.setattr(runtime_check.shutil, "which", lambda name: name)
    monkeypatch.setattr(runtime_check.subprocess, "run", run)
    monkeypatch.setenv("GITHUB_SHA", COMMIT)
    monkeypatch.setenv("GITHUB_RUN_ID", RUN_ID)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", RUN_ATTEMPT)
    evidence_path = tmp_path / "evidence.json"
    args = ["--platform", "linux/arm64", "--evidence", str(evidence_path)]
    if shell_command:
        args += ["--shell-command", "--shell", '["/bin/bash", "-c"]']
    if startup_fails:
        with pytest.raises(subprocess.CalledProcessError):
            runtime_check.main(args)
    else:
        runtime_check.main(args)
    record = json.loads(evidence_path.read_text())

    assert record["status"] == ("failed" if startup_fails else "passed")
    assert record["mode"] == mode
    assert configs[0].platform == "linux/arm64"
    assert any(command[:3] == ["docker", "image", "rm"] for command in calls)
    reason = verifier.rejection_reason(
        record, "linux/arm64", COMMIT, RUN_ID, RUN_ATTEMPT
    )
    if startup_fails:
        assert "CalledProcessError" in record["error"]
        assert reason.startswith("check failed:")
    elif shell_command:
        assert configs[0].entrypoint[:2] == ["/bin/bash", "-c"]
        assert "not a full OCI import and startup" in reason
    else:
        assert reason is None


def test_runtime_check_can_verify_pinned_stage_copy(tmp_path, monkeypatch):
    configs = []

    class FakeBuilder:
        def __init__(self, config):
            configs.append(config)
            self.config = config
            self.manifest_digest = "sha256:" + "b" * 64
            self.config_digest = "sha256:" + "c" * 64
            self.layers = [SimpleNamespace(digest="sha256:" + "d" * 64)]

        def build(self):
            output = Path(self.config.output_dir)
            output.mkdir()
            (output / "sbom.json").write_text('{"name": "runtime-fixture"}')

    def run(command, **kwargs):
        if command[:2] == ["docker", "run"]:
            stdout = "uv 0.9.17\n" + runtime_check.RUNTIME_MARKER + "\n"
        else:
            stdout = ""
        return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

    monkeypatch.setattr(runtime_check, "ImageBuilder", FakeBuilder)
    monkeypatch.setattr(runtime_check.shutil, "which", lambda name: name)
    monkeypatch.setattr(runtime_check.subprocess, "run", run)
    def output(command):
        if command[:2] == ["docker", "version"]:
            return "linux/amd64" if ".Server.Os" in command[-1] else "28.0"
        if command[:3] == ["docker", "image", "inspect"]:
            return "linux/amd64"
        if command == ["skopeo", "--version"]:
            return "skopeo version test"
        raise AssertionError(command)

    monkeypatch.setattr(runtime_check, "command_output", output)
    evidence = tmp_path / "evidence.json"
    runtime_check.main([
        "--platform", "linux/amd64",
        "--copy-stage",
        "--evidence", str(evidence),
    ])

    assert configs[0].target == "final"
    assert configs[0].stages[0].base == runtime_check.UV_STAGE_BASE
    assert configs[0].copy_from[0].dest == "/usr/local/bin/uv"
    record = json.loads(evidence.read_text())
    assert record["status"] == "passed"


def _failed(record):
    record.update(status="failed", error="RuntimeError: startup failed")


def _partial(record):
    record["mode"] = "dependency-layer-only"


def _index_only(record):
    record["mode"] = "oci-index-import-startup"


def _emulated(record):
    record["daemon_platform"] = "linux/amd64"


def _stale(record):
    record["commit"] = "c" * 40


def _no_digest(record):
    del record["image"]


def _stale_attempt(record):
    record["run_attempt"] = "1"


def _stale_run(record):
    record["run_id"] = "54321"


def _malformed_digest(record):
    record["image"]["manifest_digest"] = "sha256:not-a-digest"


def _missing_config(record):
    del record["image"]["config_digest"]


def _missing_layers(record):
    record["image"]["layer_digests"] = []


def _missing_time(record):
    del record["finished_at"]


def _invalid_image(record):
    record["image"] = "not an image object"


def _reversed_time(record):
    record["finished_at"] = "2026-11-22T14:39:00+00:00"


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (_failed, "check failed: RuntimeError: startup failed"),
        (_partial, "is not a full OCI import and startup"),
        (_index_only, "is not a full OCI import and startup"),
        (_emulated, "daemon_platform 'linux/amd64' does not match linux/arm64"),
        (_stale, "expected " + COMMIT),
        (_no_digest, "image digest"),
        (_stale_attempt, "run_attempt"),
        (_stale_run, "run_id"),
        (_malformed_digest, "image digest"),
        (_missing_config, "image digest"),
        (_missing_layers, "layer digests"),
        (_missing_time, "timestamps"),
        (_invalid_image, "image digest"),
        (_reversed_time, "timestamps"),
    ],
)
def test_gate_rejects_unproven_target_and_separates_it_from_passing(tmp_path, mutate, reason):
    arm = passing_record("linux/arm64")
    mutate(arm)

    code, summary = run_verifier(tmp_path, [passing_record("linux/amd64"), arm])

    assert code == 1
    passing, not_validated = summary.split("### Not validated")
    assert "| `linux/amd64` |" in passing
    assert "linux/arm64" not in passing
    assert f"- `linux/arm64`: " in not_validated
    assert reason in not_validated


@pytest.mark.parametrize(
    "records",
    [
        [passing_record("linux/amd64")],
        [passing_record("linux/amd64"), passing_record("linux/arm64"), passing_record("linux/arm64")],
    ],
    ids=["missing-target", "duplicate-target"],
)
def test_gate_rejects_missing_or_conflicting_evidence(tmp_path, records):
    code, summary = run_verifier(tmp_path, records)

    assert code == 1
    assert "- `linux/arm64`: " in summary.split("### Not validated")[1]


def test_gate_fails_without_any_evidence_directory(tmp_path):
    code = verifier.main([
        "--evidence-dir", str(tmp_path / "absent"),
        "--require", "linux/amd64",
    ])

    assert code == 1


def test_gate_fails_on_unverified_evidence_transfer(tmp_path):
    evidence = tmp_path / "evidence"
    write_records(evidence, [passing_record("linux/amd64")])
    summary = tmp_path / "summary.md"

    code = verifier.main([
        "--evidence-dir", str(evidence),
        "--require", "linux/amd64",
        "--error", "evidence download did not succeed",
        "--summary", str(summary),
    ])

    assert code == 1
    assert "No target passed runtime verification." in summary.read_text()
    assert "evidence download did not succeed" in summary.read_text()


def test_gate_fails_on_unreadable_evidence(tmp_path):
    records = [passing_record("linux/amd64"), passing_record("linux/arm64")]
    evidence = tmp_path / "evidence"
    write_records(evidence, records)
    (evidence / "broken.json").write_text("{")

    code = verifier.main([
        "--evidence-dir", str(evidence),
        "--require", "linux/amd64",
        "--require", "linux/arm64",
    ])

    assert code == 1


def test_runtime_check_records_failure_when_docker_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_check.shutil, "which", lambda name: None)
    monkeypatch.setenv("GITHUB_RUN_ID", RUN_ID)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", RUN_ATTEMPT)
    evidence = tmp_path / "evidence.json"

    with pytest.raises(SystemExit, match="docker"):
        runtime_check.main(["--platform", "linux/arm64", "--evidence", str(evidence)])

    record = json.loads(evidence.read_text())
    assert record["status"] == "failed"
    assert record["target_platform"] == "linux/arm64"
    assert record["run_id"] == RUN_ID
    assert record["run_attempt"] == RUN_ATTEMPT
    assert "required executable not found: docker" in record["error"]


@pytest.mark.parametrize("extra_args", [[], ["--shell-command"]], ids=["full", "shell"])
def test_runtime_check_refuses_emulated_daemon(tmp_path, monkeypatch, extra_args):
    monkeypatch.setattr(runtime_check.shutil, "which", lambda name: f"/usr/bin/{name}")

    class Result:
        stdout = "linux/amd64\n"

    monkeypatch.setattr(runtime_check.subprocess, "run", lambda *args, **kwargs: Result())

    def unexpected_build(*args, **kwargs):
        raise AssertionError("image must not be built for a mismatched daemon")

    monkeypatch.setattr(runtime_check, "ImageBuilder", unexpected_build)
    evidence = tmp_path / "evidence.json"

    with pytest.raises(RuntimeError, match="emulated runs are not runtime evidence"):
        runtime_check.main(
            ["--platform", "linux/arm64", "--evidence", str(evidence), *extra_args]
        )

    record = json.loads(evidence.read_text())
    assert record["status"] == "failed"
    assert record["daemon_platform"] == "linux/amd64"
    assert record["mode"] == ("shell-command" if extra_args else "oci-import-startup")


def _mock_index_runtime(monkeypatch, target, *, fail_copy=False, wrong_config=False):
    commands = []
    configs = []
    images = [
        SimpleNamespace(
            platform={"os": "linux", "architecture": arch},
            manifest_digest="sha256:" + digest * 64,
            config_digest="sha256:" + digest * 64,
            layers=[SimpleNamespace(digest="sha256:" + digest * 64)],
        )
        for arch, digest in (("amd64", "a"), ("arm64", "b"))
    ]

    class Builder:
        def __init__(self, config):
            configs.append(config)
            self.config = config
            self.index_digest = "sha256:" + "c" * 64
            self.platform_images = images

        def build(self):
            pass

    def run(command, **kwargs):
        commands.append(command)
        if command[0] == "skopeo" and fail_copy:
            raise runtime_check.subprocess.CalledProcessError(1, command)
        stdout = runtime_check.RUNTIME_MARKER if command[:2] == ["docker", "run"] else ""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    def output(command, timeout=30):
        if command[:2] == ["docker", "version"]:
            return target if ".Server.Os" in command[-1] else "28.0"
        if command[:3] == ["docker", "image", "inspect"]:
            if command[-2] == "{{.Id}}":
                digest = "d" if wrong_config else ("a" if target == "linux/amd64" else "b")
                return "sha256:" + digest * 64
            return target
        if command == ["skopeo", "--version"]:
            return "skopeo version test"
        raise AssertionError(command)

    monkeypatch.setattr(runtime_check, "ImageBuilder", Builder)
    monkeypatch.setattr(runtime_check, "require_executable", lambda name: name)
    monkeypatch.setattr(runtime_check.subprocess, "run", run)
    monkeypatch.setattr(runtime_check, "command_output", output)
    return commands, configs


@pytest.mark.parametrize(("target", "digest"), [("linux/amd64", "a"), ("linux/arm64", "b")])
def test_index_runtime_check_imports_native_platform(tmp_path, monkeypatch, target, digest):
    commands, configs = _mock_index_runtime(monkeypatch, target)
    evidence = tmp_path / "index-evidence.json"

    runtime_check.main(
        ["--platform", target, "--multi-platform-index", "--evidence", str(evidence)]
    )

    assert configs[0].platform == "linux/amd64,linux/arm64"
    assert not configs[0].generate_sbom
    copy = next(command for command in commands if command[0] == "skopeo")
    assert copy[:5] == ["skopeo", "--override-os", "linux", "--override-arch", target.split("/")[1]]
    assert any(part.endswith(":runtime.example/check:v1") for part in copy)
    assert ["docker", "run"] in [command[:2] for command in commands]
    record = json.loads(evidence.read_text())
    assert record["status"] == "passed"
    assert record["mode"] == "oci-index-import-startup"
    assert record["image_platform"] == target
    assert record["imported_config_digest"] == "sha256:" + digest * 64
    assert record["image"]["index_digest"] == "sha256:" + "c" * 64
    assert record["image"]["manifest_digest"] == "sha256:" + digest * 64


def test_index_runtime_copy_failure_records_failure(tmp_path, monkeypatch):
    _mock_index_runtime(monkeypatch, "linux/amd64", fail_copy=True)
    evidence = tmp_path / "index-evidence.json"

    with pytest.raises(runtime_check.subprocess.CalledProcessError):
        runtime_check.main(
            ["--platform", "linux/amd64", "--multi-platform-index", "--evidence", str(evidence)]
        )

    record = json.loads(evidence.read_text())
    assert record["status"] == "failed"
    assert record["mode"] == "oci-index-import-startup"


def test_index_runtime_rejects_wrong_imported_config(tmp_path, monkeypatch):
    commands, _ = _mock_index_runtime(monkeypatch, "linux/arm64", wrong_config=True)
    evidence = tmp_path / "index-evidence.json"

    with pytest.raises(RuntimeError, match="config digest"):
        runtime_check.main(
            ["--platform", "linux/arm64", "--multi-platform-index", "--evidence", str(evidence)]
        )

    assert not any(command[:2] == ["docker", "run"] for command in commands)
    assert json.loads(evidence.read_text())["status"] == "failed"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--platform", "linux/arm/v7"], "index check supports"),
        (["--dependency-layer-only"], "cannot be combined"),
    ],
)
def test_index_runtime_rejects_unsupported_modes(arguments, message, capsys):
    with pytest.raises(SystemExit):
        runtime_check.main(["--multi-platform-index", *arguments])
    assert message in capsys.readouterr().err


def job_block(workflow, job):
    text = (WORKFLOWS / workflow).read_text()
    match = re.search(rf"^  {re.escape(job)}:\n(.*?)(?=^  \S|\Z)", text, re.M | re.S)
    assert match, f"{workflow} has no job {job}"
    return match.group(1)


def test_release_is_blocked_by_the_runtime_gate():
    runtime = job_block("release.yml", "runtime")
    release = job_block("release.yml", "release")

    assert "uses: ./.github/workflows/runtime-check.yml" in runtime
    assert "continue-on-error" not in runtime
    assert "needs: [build, runtime]" in release
    assert not re.search(r"^    if:", release, re.M)
    assert "pattern: runtime-evidence-linux-*" in release
    assert "python3 scripts/verify_runtime_evidence.py" in release
    assert "--commit ${{ github.sha }}" in release
    assert "--run-id ${{ github.run_id }}" in release
    assert "--run-attempt ${{ github.run_attempt }}" in release
    assert "cat runtime-evidence/runtime-evidence-summary.md >> changelog.txt" in release


def test_pypi_publishing_uses_gated_smoke_tested_artifacts_and_oidc():
    workflow = (WORKFLOWS / "release.yml").read_text()
    build = job_block("release.yml", "build")
    release = job_block("release.yml", "release")
    publish = job_block("release.yml", "publish-pypi")

    assert "permissions:\n  contents: read\n" in workflow
    assert "permissions:\n      contents: write" in release
    assert "needs: test" in build
    assert "needs: [test, build, runtime, release]" in publish
    assert "environment:\n      name: pypi" in publish
    assert "permissions:\n      contents: read\n      id-token: write" in publish
    assert workflow.count("id-token: write") == 1
    assert "pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086" in publish
    assert "attestations: true" in publish
    assert "uv sync --locked --only-group build" in publish
    assert "uv run --locked --only-group build python -m twine" in publish
    assert "--group build" not in publish
    assert "packages-dir: dist/" in publish
    assert "name: dist\n          path: dist/" in build
    assert "name: dist\n          path: dist/" in publish
    assert "if-no-files-found: error" in build
    assert "overwrite: true" in build
    assert build.index("python -m build --no-isolation") < build.index("smoke_distributions.py --dist-dir dist")
    assert build.index("smoke_distributions.py --dist-dir dist") < build.index("name: Upload artifacts")
    for job in (build, publish):
        assert 'python scripts/check_release_version.py --tag "$RELEASE_TAG"' in job
        assert "RELEASE_TAG: ${{ github.ref_name }}" in job
        assert "python -m twine check --strict dist/*" in job
    assert "python -m build" not in publish
    assert "skip-existing" not in publish
    assert "password:" not in publish
    assert "PYPI_API_TOKEN" not in workflow
    assert "continue-on-error" not in publish
    assert not re.search(r"^    if:", publish, re.M)


def test_runtime_workflow_requires_native_evidence_for_each_target():
    startup = job_block("runtime-check.yml", "startup")
    gate = job_block("runtime-check.yml", "gate")

    assert "fail-fast: false" in startup
    assert "platform: linux/amd64\n            runner: ubuntu-24.04\n" in startup
    assert "platform: linux/arm64\n            runner: ubuntu-24.04-arm\n" in startup
    assert "--platform ${{ matrix.platform }}" in startup
    assert "name: runtime-evidence-${{ matrix.slug }}" in startup
    assert '"status": "failed"' in startup
    assert "if-no-files-found: error" in startup
    assert "continue-on-error" not in startup
    assert "if: always()" in gate
    assert "steps.download.outcome != 'success'" in gate
    assert "needs.startup.result != 'success'" in gate
    assert "--require linux/amd64" in gate
    assert "--require linux/arm64" in gate
    assert "--commit ${{ github.sha }}" in gate
    assert "--run-id ${{ github.run_id }}" in gate
    assert "--run-attempt ${{ github.run_attempt }}" in gate
    workflow = (WORKFLOWS / "runtime-check.yml").read_text()
    assert "dependency_fixture:" in workflow
    assert "default: requirements" in workflow
    assert "DEPENDENCY_FIXTURE: ${{ inputs.dependency_fixture || 'requirements' }}" in startup
    assert "DEPENDENCY_FIXTURE: ${{ inputs.dependency_fixture || 'requirements' }}" in gate
    assert '--dependency-fixture "$DEPENDENCY_FIXTURE"' in startup
    assert '--dependency-fixture "$DEPENDENCY_FIXTURE"' in gate


def test_pull_request_ci_runs_the_real_runtime_check():
    job = job_block("tests.yml", "runtime-check")

    assert "uses: ./.github/workflows/runtime-check.yml" in job
    assert "check-index: true" in job


def test_pull_request_ci_keeps_bounded_windows_headroom_and_matrix():
    job = job_block("tests.yml", "tests")

    assert "timeout-minutes: ${{ matrix.os == 'windows-latest' && 20 || 10 }}" in job
    assert "fail-fast: false" in job
    assert "continue-on-error" not in job
    assert "os: [ubuntu-latest, windows-latest]" in job
    assert 'python-version: ["3.11", "3.15"]' in job
    assert "pytest tests -q" in job
    assert '-m "not registry_integration and not scanner_integration"' in job
    assert "pytest tests/test_pre_commit_hook.py -q" in job


def test_windows_squash_build_uses_utf8_output():
    job = job_block("runtime-check.yml", "windows-squash-build")

    assert "PYTHONIOENCODING: utf-8" in job


def test_index_runtime_evidence_is_separate_from_release_evidence():
    startup = job_block("runtime-check.yml", "startup")
    gate = job_block("runtime-check.yml", "gate")

    assert "inputs['check-index']" in startup
    assert "--multi-platform-index" in startup
    assert "name: index-runtime-evidence-${{ matrix.slug }}" in startup
    assert "pattern: runtime-evidence-linux-*" in gate
