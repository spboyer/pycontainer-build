"""Hermetic acceptance-harness tests; Docker/native runtime proof is hosted only."""
import copy
import importlib
import json
import ssl
import subprocess
from pathlib import Path
from types import SimpleNamespace
import urllib.request

import pytest

from pycontainer.dependencies import install_locked_requirements, install_requirements
from pycontainer.locked_artifacts import install_locked_artifacts
from pycontainer.lockfiles import load_lockfile, preflight_lockfile, target_environment
from pycontainer.registry_client import RegistryClient
from test_runtime_verification import job_block

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return (
        importlib.import_module("check_dependency_groups_runtime"),
        importlib.import_module("verify_dependency_groups_evidence"),
    )


def passing_record(verifier):
    """Deliberately fabricated evidence for verifier rejection tests, not runtime proof."""
    record = {
        "schema": 1, "issue": 33, "status": "passed", "errors": [],
        "commit": COMMIT, "run_id": "123", "run_attempt": "2",
        "sources": verifier.source_hashes(), "scope": verifier.SCOPE,
        "target_platform": "linux/amd64", "daemon_platform": "linux/amd64",
        "runner_machine": "x86_64", "external_network_performance_verified": False,
        "cases": [],
    }
    for kind in verifier.FORMATS:
        uploaded = {}
        for scenario in verifier.SCENARIOS:
            groups = {
                name: verifier.digest(f"{name}-{revision}".encode())
                for name, revision in (
                    ("stable", 1), ("frequent", 2 if scenario == "dependency-only" else 1),
                    ("app", 1 if scenario in ("cold", "warm") else 2),
                )
            }
            command = ["python", "/app/app.py"]
            if scenario == "dependency-only":
                command.append(verifier.expected_runtime(scenario, "linux/amd64")["module_hashes"]["frequent-dep"])
            config = json.dumps({
                "rootfs": {"diff_ids": ["sha256:" + "0" * 64, *groups.values()]},
                "config": {"Entrypoint": command},
            })
            config_digest = verifier.digest(config.encode())
            layers = [
                {"digest": value, "size": 10240}
                for value in ["sha256:" + "0" * 64, *groups.values()]
            ]
            config_descriptor = {"digest": config_digest, "size": len(config.encode())}
            manifest = json.dumps({"layers": layers, "config": config_descriptor})
            all_blobs = {item["digest"]: item["size"] for item in layers + [config_descriptor]}
            new = {key: value for key, value in all_blobs.items() if key not in uploaded}
            record["cases"].append({
                "format": kind, "scenario": scenario, "status": "passed",
                "build_push_seconds": 0.1, "base_setup_seconds": 0.2,
                "build_push_total_seconds": 0.3,
                "runtime": verifier.expected_runtime(scenario, "linux/amd64"),
                "container_stdout": json.dumps(verifier.expected_runtime(scenario, "linux/amd64")),
                "image_platform": "linux/amd64", "imported_config_digest": config_digest,
                "cache_hits": ([] if scenario == "cold" or (
                    scenario == "dependency-only" and kind == "requirements") else
                               ["stable"] if scenario == "dependency-only" else ["stable", "frequent"]),
                "image": {
                    "manifest": manifest, "manifest_digest": verifier.digest(manifest.encode()),
                    "config": config, "config_digest": config_digest, "groups": groups,
                },
                "transfer": {
                    **verifier.expected_fixture_transfer(kind, scenario),
                    "registry_blobs": new, "registry_blob_bytes": sum(new.values()),
                    "registry_manifest_bytes": len(manifest.encode()),
                    "registry_manifests": [verifier.digest(manifest.encode())],
                    "registry_request_body_bytes": sum(new.values()) + len(manifest.encode()),
                },
            })
            uploaded.update(all_blobs)
    return record


def test_verifier_accepts_complete_roundtripped_contract(scripts):
    _, verifier = scripts
    record = json.loads(json.dumps(passing_record(verifier), sort_keys=True))
    verifier.verify(record, COMMIT, "123", "2", "linux/amd64")


@pytest.mark.parametrize("kind", ["requirements", "uv", "pdm-static"])
def test_verifier_rejects_counterfeit_positive_cold_transfer(scripts, kind):
    _, verifier = scripts
    record = passing_record(verifier)
    case = next(case for case in record["cases"]
                if case["format"] == kind and case["scenario"] == "cold")
    case["transfer"].update(index_body_bytes=1, wheel_body_bytes=1, index_requests=1)
    with pytest.raises(ValueError, match="fixture"):
        verifier.verify(record, COMMIT, "123", "2", "linux/amd64")


@pytest.mark.parametrize("kind", ["requirements", "uv", "pdm-static"])
@pytest.mark.parametrize("scenario", ["cold", "warm", "app-only", "dependency-only"])
@pytest.mark.parametrize("counter", ["wheel_body_bytes", "index_body_bytes", "index_requests"])
def test_verifier_rejects_incorrect_fixture_totals_in_each_case(scripts, kind, scenario, counter):
    _, verifier = scripts
    record = passing_record(verifier)
    case = next(case for case in record["cases"]
                if (case["format"], case["scenario"]) == (kind, scenario))
    case["transfer"][counter] += 1
    with pytest.raises(ValueError, match="fixture"):
        verifier.verify(record, COMMIT, "123", "2", "linux/amd64")


@pytest.mark.parametrize("defect", ["missing-base", "negative-base", "infinite-total",
                                  "boolean-base", "base-exceeds-total", "double-counted-base"])
def test_verifier_rejects_missing_or_contradictory_timing(scripts, defect):
    _, verifier = scripts
    record = passing_record(verifier)
    case = record["cases"][0]
    if defect == "missing-base":
        case.pop("base_setup_seconds")
    elif defect == "negative-base":
        case["base_setup_seconds"] = -0.1
    elif defect == "infinite-total":
        case["build_push_total_seconds"] = float("inf")
    elif defect == "boolean-base":
        case["base_setup_seconds"] = True
    elif defect == "base-exceeds-total":
        case["base_setup_seconds"] = 1.0
    else:
        case["build_push_seconds"] = case["build_push_total_seconds"]
    with pytest.raises(ValueError, match=".+"):
        verifier.verify(record, COMMIT, "123", "2", "linux/amd64")


def test_verifier_cli_rejects_counterfeit_positive_transfer(scripts, tmp_path):
    _, verifier = scripts
    record = passing_record(verifier)
    record["cases"][0]["transfer"].update(index_body_bytes=1, wheel_body_bytes=1, index_requests=1)
    path = tmp_path / "counterfeit.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        verifier.main([
            "--evidence", str(path), "--commit", COMMIT, "--run-id", "123",
            "--run-attempt", "2", "--platform", "linux/amd64",
        ])
    assert exc.value.code == 1


@pytest.mark.parametrize("defect", [
    "head", "attempt", "sources", "missing", "partial", "duplicate", "error", "case-error",
    "failed", "native", "startup", "bytes", "uploads", "cache", "platform",
    "config", "manifest", "wheel-bytes", "external", "groups", "stdout", "requests",
    "unknown-claim", "case-errors", "invalid-time", "boolean-revision",
])
def test_verifier_rejects_false_or_partial_evidence(scripts, defect):
    _, verifier = scripts
    record = passing_record(verifier)
    case = record["cases"][1]
    if defect == "head":
        record["commit"] = "b" * 40
    elif defect == "attempt":
        record["run_attempt"] = "1"
    elif defect == "sources":
        record["sources"] = {}
    elif defect == "missing":
        record.pop("cases")
    elif defect == "partial":
        record["cases"].pop()
    elif defect == "duplicate":
        record["cases"][1] = copy.deepcopy(record["cases"][0])
    elif defect == "error":
        record["error"] = "interrupted"
    elif defect == "case-error":
        case["error"] = "failed import"
    elif defect == "failed":
        record["status"] = "failed"
    elif defect == "native":
        record["daemon_platform"] = "linux/arm64"
    elif defect == "startup":
        case["runtime"]["versions"]["frequent-dep"] = "unverified"
    elif defect == "bytes":
        case["transfer"]["registry_request_body_bytes"] = 0
    elif defect == "uploads":
        case["transfer"]["registry_blobs"] = {"sha256:" + "d" * 64: 0}
    elif defect == "cache":
        case["cache_hits"] = []
    elif defect == "platform":
        case["image_platform"] = "linux/arm64"
    elif defect == "config":
        case["imported_config_digest"] = "sha256:" + "b" * 64
    elif defect == "manifest":
        case["image"]["manifest"] += " "
    elif defect == "wheel-bytes":
        record["cases"][0]["transfer"]["wheel_body_bytes"] = False
    elif defect == "external":
        record["external_network_performance_verified"] = True
    elif defect == "stdout":
        case["container_stdout"] = "import failed"
    elif defect == "requests":
        record["cases"][5]["transfer"]["index_requests"] = 1
    elif defect == "unknown-claim":
        record["external_network_speedup"] = "verified"
    elif defect == "case-errors":
        case["errors"] = ["partial"]
    elif defect == "invalid-time":
        case["build_push_seconds"] = float("nan")
    elif defect == "boolean-revision":
        case["runtime"]["app_revision"] = True
    else:
        case["image"]["groups"].pop("stable")
    with pytest.raises(ValueError, match=".+"):
        verifier.verify(record, COMMIT, "123", "2", "linux/amd64")


@pytest.mark.parametrize("content", [
    None, "{", "[]", '{"status":"passed"}', '{"schema":1,"schema":1}', '{"schema":NaN}',
])
def test_verifier_cli_fails_closed_for_absent_or_malformed_file(scripts, tmp_path, content):
    _, verifier = scripts
    path = tmp_path / "evidence.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        verifier.main([
            "--evidence", str(path), "--commit", COMMIT, "--run-id", "123",
            "--run-attempt", "2", "--platform", "linux/amd64",
        ])
    assert exc.value.code == 1


def fixture_wheels(harness, directory):
    return {
        (name, version): harness.create_wheel(directory, name, version)
        for name, version in (
            ("stable-dep", "1.0"), ("shared-dep", "1.0"),
            ("frequent-dep", "1.0"), ("frequent-dep", "2.0"),
        )
    }


@pytest.mark.parametrize("kind", ["requirements", "uv", "pdm-static"])
def test_fixtures_select_changed_dependency_without_changing_app(scripts, tmp_path, kind):
    harness, _ = scripts
    wheels = fixture_wheels(harness, tmp_path)
    server = SimpleNamespace(
        url="https://127.0.0.1:1234", index_url="http://127.0.0.1:1235/simple",
    )
    context = tmp_path / "app"
    for scenario in ("app-only", "dependency-only"):
        source = harness.write_project(context, kind, scenario, server, wheels, "linux/amd64")
        if scenario == "app-only":
            app = (context / "app.py").read_bytes()
        else:
            assert (context / "app.py").read_bytes() == app
        if kind != "requirements":
            lockfile = Path(source["lockfile"])
            preflight_lockfile(context, lockfile)
            selection = load_lockfile(
                context, lockfile, target_environment("linux", "amd64", "3.11", "3.11.8"),
            )
            versions = {package.name: package.version for package in selection.packages}
            assert versions == {
                "stable-dep": "1.0", "shared-dep": "1.0",
                "frequent-dep": "2.0" if scenario == "dependency-only" else "1.0",
            }
            assert selection.static_urls is (kind == "pdm-static")
        else:
            requirements = (context / "requirements.txt").read_text()
            version = "2.0" if scenario == "dependency-only" else "1.0"
            assert f"frequent-dep=={version} --hash=sha256:" in requirements


def test_loopback_servers_measure_actual_payloads_and_registry_deduplication(scripts, tmp_path):
    harness, verifier = scripts
    tls, bundle = harness.make_tls(tmp_path)
    wheels = fixture_wheels(harness, tmp_path)
    wheel = wheels["stable-dep", "1.0"]
    wheel_bytes = wheel.read_bytes()
    with harness.isolated_environment(tmp_path, bundle), harness.FixtureServer(wheels.values(), tls) as server:
        assert server.server.server_address[0] == "127.0.0.1"
        assert server.index_server.server_address[0] == "127.0.0.1"
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(bundle))),
        )
        with opener.open(server.url + "/files/" + wheel.name) as response:
            assert response.read() == wheel_bytes
        client = RegistryClient(server.authority, "fixture", ca_file=str(bundle))
        wheel_digest = verifier.digest(wheel_bytes)
        assert client.push_blob(wheel_digest, wheel)
        assert not client.push_blob(wheel_digest, wheel)
        client.push_manifest("fixture", b'{"fixture":true}')
        counters = server.counters()
        assert counters["registry_blobs"] == {wheel_digest: len(wheel_bytes)}
        assert counters["registry_blob_bytes"] == len(wheel_bytes)
        assert counters["registry_manifest_bytes"] == len(b'{"fixture":true}')
        assert counters["registry_manifests"] == [verifier.digest(b'{"fixture":true}')]
        assert counters["registry_request_body_bytes"] == len(wheel_bytes) + len(b'{"fixture":true}')
        assert counters["wheel_body_bytes"] == counters["index_body_bytes"] == len(wheel_bytes)
        assert counters["index_requests"] == 1
        server.reset()
        assert not client.push_blob(wheel_digest, wheel)
        assert all(value == 0 for key, value in server.counters().items()
                   if key not in {"registry_blobs", "registry_manifests"})
    assert not server.thread.is_alive() and not server.index_thread.is_alive()
    assert ssl.create_default_context().verify_mode == ssl.CERT_REQUIRED


@pytest.mark.parametrize("kind,scenario", [
    ("requirements", "cold"), ("requirements", "warm"), ("requirements", "app-only"),
    ("requirements", "dependency-only"), ("uv", "cold"), ("uv", "dependency-only"),
    ("pdm-static", "cold"), ("pdm-static", "dependency-only"),
])
def test_fixture_totals_match_real_installer_loopback_traffic(scripts, tmp_path, kind, scenario):
    """Actual package-staging traffic, not container/runtime acceptance evidence."""
    harness, verifier = scripts
    tls, bundle = harness.make_tls(tmp_path)
    wheels = fixture_wheels(harness, tmp_path)
    with harness.isolated_environment(tmp_path, bundle), harness.FixtureServer(wheels.values(), tls) as server:
        context = tmp_path / "app"
        source = harness.write_project(context, kind, scenario, server, wheels, "linux/amd64")
        destination = tmp_path / "stage" / "site-packages"
        base_config = {"config": {"Env": ["PYTHON_VERSION=3.11.8", "PYTHON_LIBC=glibc-2.36"]}}
        options = {
            "destination": destination, "context_dir": context, "os_name": "linux",
            "arch": "amd64", "python_version": "3.11", "base_image": "python:3.11-slim",
            "base_config": base_config, "base_image_tag_verified": True,
        }
        if kind == "requirements":
            install_requirements(context / source["requirements_file"], **options)
        else:
            selection = load_lockfile(
                context, Path(source["lockfile"]), target_environment("linux", "amd64", "3.11", "3.11.8"),
            )
            if kind == "uv":
                install_locked_requirements(selection.requirement_sets(), **options)
            else:
                install_locked_artifacts(selection.packages, **options)
        observed = server.counters()
        assert {key: observed[key] for key in ("wheel_body_bytes", "index_body_bytes", "index_requests")} \
            == verifier.expected_fixture_transfer(kind, scenario)


def test_orchestration_imports_every_rebuild_and_checks_imported_config(scripts, monkeypatch, tmp_path):
    harness, verifier = scripts
    _, bundle = harness.make_tls(tmp_path)
    wheels = fixture_wheels(harness, tmp_path)
    templates = passing_record(verifier)["cases"]
    builds, imports = [], []

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(harness, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def pull_base(_self, *_args):
        clock.now += 7
        return [], {}

    monkeypatch.setattr(harness.ImageBuilder, "_pull_base_image", pull_base)

    class Builder(harness.RuntimeImageBuilder):
        def __init__(self, config):
            self.config = config
            self.base_setup_seconds = 0.0
            self.template = templates[len(builds)]
            self.manifest_digest = self.template["image"]["manifest_digest"]
            self.config_digest = self.template["image"]["config_digest"]
            self.layers = [
                SimpleNamespace(digest=value) for value in self.template["image"]["groups"].values()
            ]

        def build(self):
            self._pull_base_image(None, "linux", "amd64")
            clock.now += 2
            builds.append(self.config)
            blobs = Path(self.config.output_dir) / "blobs" / "sha256"
            blobs.mkdir(parents=True)
            for name in ("manifest", "config"):
                image = self.template["image"]
                (blobs / image[name + "_digest"][7:]).write_text(image[name], encoding="utf-8")

        def push(self, **_kwargs):
            clock.now += 3

    def run_layout(_docker, _skopeo, _layout, _ref, _timeout, target, case, **kwargs):
        imports.append((case["format"], case["scenario"]))
        assert kwargs["expected_config_digest"] == case["image"]["config_digest"]
        assert target == "linux/amd64"
        return json.dumps(verifier.expected_runtime(case["scenario"], target))

    monkeypatch.setattr(harness, "RuntimeImageBuilder", Builder)
    monkeypatch.setattr(harness, "run_layout", run_layout)
    server = SimpleNamespace(
        url="https://127.0.0.1:1234", index_url="http://127.0.0.1:1235/simple",
        authority="127.0.0.1:1234", reset=lambda: None, counters=lambda: {},
    )
    evidence = {"cases": [], "status": "failed"}
    harness.exercise(
        SimpleNamespace(platform="linux/amd64", base_image="python:3.11-slim",
                        timeout=30, evidence=tmp_path / "evidence.json"),
        evidence, "mock-docker", "mock-skopeo", tmp_path, server, wheels, bundle,
    )
    assert imports == [(kind, scenario) for kind in verifier.FORMATS for scenario in verifier.SCENARIOS]
    assert len(builds) == 12
    assert all(config.cmd == [] for config in builds)
    assert all(case["status"] == "passed" for case in evidence["cases"])
    assert all(case["base_setup_seconds"] == 7
               and case["build_push_seconds"] == 5
               and case["build_push_total_seconds"] == 12 for case in evidence["cases"])
    assert json.loads((tmp_path / "evidence.json").read_text())["status"] == "failed"


def test_missing_docker_persists_failed_evidence_and_cleans_owned_workdir(scripts, monkeypatch, tmp_path):
    harness, _ = scripts
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_SHA", "b" * 40)
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setattr(harness, "command_output", lambda *_args: COMMIT)
    monkeypatch.setattr(harness, "require_executable", lambda name: name)
    monkeypatch.setattr(harness.platform, "machine", lambda: "x86_64")

    def run(command, **_kwargs):
        if command[0] == "docker":
            raise subprocess.CalledProcessError(1, command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(harness.subprocess, "run", run)
    evidence = tmp_path / "failed.json"
    work = tmp_path / "work"
    with pytest.raises(subprocess.CalledProcessError):
        harness.main([
            "--commit", COMMIT, "--platform", "linux/amd64",
            "--evidence", str(evidence), "--work-dir", str(work),
        ])
    record = json.loads(evidence.read_text())
    assert record["commit"] == COMMIT
    assert record["status"] == "failed" and record["errors"] and record["cases"] == []
    assert not work.exists()


def test_runtime_rejects_a_commit_other_than_the_checked_out_head(scripts, monkeypatch, tmp_path):
    harness, _ = scripts
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(harness, "command_output", lambda *_args: COMMIT)
    evidence = tmp_path / "failed.json"
    with pytest.raises(RuntimeError, match="exact checkout HEAD"):
        harness.main([
            "--commit", "b" * 40, "--platform", "linux/amd64",
            "--evidence", str(evidence), "--work-dir", str(tmp_path / "work"),
        ])
    assert json.loads(evidence.read_text())["status"] == "failed"


def test_ci_selects_exact_head_acceptance_without_changing_release_gate():
    tests = job_block("tests.yml", "runtime-check")
    job = job_block("runtime-check.yml", "dependency-groups")
    assert "check-dependency-groups: ${{ needs.changes.outputs.dependency-groups == 'true' }}" in tests
    assert "inputs['check-dependency-groups']" in job
    assert "ref: ${{ github.event.pull_request.head.sha || github.sha }}" in job
    assert "--commit \"${{ github.event.pull_request.head.sha || github.sha }}\"" in job
    assert "--commit \"$EXPECTED_HEAD\"" in job
    assert "--run-id" in job and "--run-attempt" in job
    assert "verify_dependency_groups_evidence.py" in job
    assert "if-no-files-found: error" in job and "continue-on-error" not in job
    assert "ubuntu-24.04-arm" in job and "ubuntu-24.04\n" in job
    assert "check-dependency-groups" not in (ROOT / ".github" / "workflows" / "release.yml").read_text()
