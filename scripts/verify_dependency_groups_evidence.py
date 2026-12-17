"""Fail-closed, exact-head acceptance evidence for dependency grouping (#33)."""
import argparse
import base64
import csv
import hashlib
import io
import json
import math
import re
import zipfile
from pathlib import Path

FORMATS = ("requirements", "uv", "pdm-static")
SCENARIOS = ("cold", "warm", "app-only", "dependency-only")
PLATFORMS = {"linux/amd64": "x86_64", "linux/arm64": "aarch64"}
SCOPE = "synthetic-loopback-payload-bytes-not-external-network-performance"
ROOT = Path(__file__).resolve().parents[1]
SOURCES = (
    "scripts/check_dependency_groups_runtime.py",
    "scripts/verify_dependency_groups_evidence.py",
    "scripts/check_runtime_image.py",
)


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def module_source(name, version):
    return (
        f"version = {version!r}\n"
        + ("import shared_dep\n" if name != "shared-dep" else "")
        + (
            "def main():\n    print('stable-console-ok')\n"
            if name == "stable-dep" else ""
        )
    ).encode()


def fixture_wheel(name, version):
    """Serialize the fixed wheel fixture independently of any recorded counters."""
    module = name.replace("-", "_")
    dist = f"{module}-{version}.dist-info"
    files = {
        f"{module}/__init__.py": module_source(name, version),
        f"{dist}/METADATA": (
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
            + ("Requires-Dist: shared-dep==1.0\n" if name != "shared-dep" else "")
            + "\n"
        ).encode(),
        f"{dist}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    if name != "shared-dep":
        group = "stable" if name == "stable-dep" else "frequent"
        files[f"group_namespace/{group}.py"] = f"value = {group!r}\n".encode()
    if name == "stable-dep":
        files[f"{dist}/entry_points.txt"] = b"[console_scripts]\nstable-dep = stable_dep:main\n"
    record = io.StringIO()
    writer = csv.writer(record, lineterminator="\n")
    for path, data in files.items():
        encoded = base64.urlsafe_b64encode(bytes.fromhex(digest(data)[7:])).decode().rstrip("=")
        writer.writerow((path, f"sha256={encoded}", len(data)))
    writer.writerow((f"{dist}/RECORD", "", ""))
    files[f"{dist}/RECORD"] = record.getvalue().encode()
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        for path, data in files.items():
            archive.writestr(zipfile.ZipInfo(path, (2020, 1, 1, 0, 0, 0)), data)
    return f"{module}-{version}-py3-none-any.whl", payload.getvalue()


def fixture_index(package, wheels):
    links = [
        f'<a href="/files/{name}#sha256={digest(data)[7:]}">{name}</a>'
        for name, data in wheels.items()
        if name.split("-", 1)[0].replace("_", "-") == package
    ]
    return ("<html>" + "".join(links) + "</html>").encode()


def expected_fixture_transfer(kind, scenario):
    """Exact healthy-request bounds: no retries, metadata probes or HEADs are needed."""
    if kind != "requirements" and scenario in ("warm", "app-only"):
        return {"wheel_body_bytes": 0, "index_body_bytes": 0, "index_requests": 0}
    wheels = dict(fixture_wheel(name, version) for name, version in (
        ("stable-dep", "1.0"), ("shared-dep", "1.0"),
        ("frequent-dep", "1.0"), ("frequent-dep", "2.0"),
    ))
    packages = ("stable-dep", "shared-dep", "frequent-dep")
    selected = [
        fixture_wheel(name, "2.0" if name == "frequent-dep" and scenario == "dependency-only" else "1.0")[0]
        for name in packages
    ]
    wheel_bytes = sum(len(wheels[name]) for name in selected)
    # A changed group still stages the complete selection before partition/cache reuse.
    page_bytes = sum(len(fixture_index(name, wheels)) for name in packages) if kind != "pdm-static" else 0
    return {
        "wheel_body_bytes": wheel_bytes, "index_body_bytes": wheel_bytes + page_bytes,
        "index_requests": len(selected) + (len(packages) if kind != "pdm-static" else 0),
    }


def expected_runtime(scenario, target):
    versions = {
        "stable-dep": "1.0", "shared-dep": "1.0",
        "frequent-dep": "2.0" if scenario == "dependency-only" else "1.0",
    }
    return {
        "marker": "dependency-groups-runtime-ok",
        "machine": PLATFORMS[target],
        "python": [3, 11],
        "app_revision": 1 if scenario in ("cold", "warm") else 2,
        "versions": versions,
        "module_hashes": {
            name: digest(module_source(name, version)) for name, version in versions.items()
        },
        "console": "stable-console-ok",
        "namespace": ["stable", "frequent"],
    }


def source_hashes():
    return {name: digest((ROOT / name).read_bytes()) for name in SOURCES}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def valid_digest(value):
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value)


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def strict_json(text):
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(_value):
        raise ValueError("non-finite JSON number")

    return json.loads(text, object_pairs_hook=unique_keys, parse_constant=reject_constant)


def verify(record, commit, run_id, run_attempt, target):
    """Recompute reuse and byte claims rather than trusting summary booleans."""
    require(target in PLATFORMS, "unsupported native target")
    require(isinstance(record, dict), "evidence must be an object")
    require(set(record) == {
        "schema", "issue", "status", "errors", "cases", "commit", "run_id", "run_attempt",
        "sources", "scope", "target_platform", "daemon_platform", "runner_machine",
        "external_network_performance_verified",
    }, "missing fields or unrecognized evidence claims")
    require(type(record.get("schema")) is int and record["schema"] == 1
            and type(record.get("issue")) is int and record["issue"] == 33, "wrong schema or issue")
    require(record.get("status") == "passed" and record.get("errors") == [], "incomplete/error evidence")
    require("error" not in record, "error evidence")
    require(isinstance(commit, str) and bool(re.fullmatch(r"[0-9a-f]{40}", commit)),
            "expected commit must be a full SHA")
    require(isinstance(run_id, str) and run_id.isdigit()
            and isinstance(run_attempt, str) and run_attempt.isdigit()
            and int(run_attempt) > 0, "missing run identity")
    require(record.get("commit") == commit, "wrong PR head")
    require(record.get("run_id") == run_id and record.get("run_attempt") == run_attempt,
            "wrong workflow run/attempt")
    require(record.get("sources") == source_hashes(), "wrong harness/verifier source hashes")
    require(record.get("scope") == SCOPE, "unsupported performance claims")
    require(record.get("target_platform") == target
            and record.get("daemon_platform") == target
            and record.get("runner_machine") == PLATFORMS[target], "not target-native")
    require(record.get("external_network_performance_verified") is False,
            "false external-network performance claim")
    cases = record.get("cases")
    require(isinstance(cases, list) and len(cases) == len(FORMATS) * len(SCENARIOS),
            "missing or extra acceptance cases")
    expected_order = [(kind, scenario) for kind in FORMATS for scenario in SCENARIOS]
    require([(case.get("format"), case.get("scenario")) for case in cases
             if isinstance(case, dict)] == expected_order, "partial, duplicate or reordered cases")
    for kind in FORMATS:
        previous_blobs, previous_groups = {}, None
        cold_groups = None
        for case in [item for item in cases if item["format"] == kind]:
            scenario = case["scenario"]
            require(set(case) == {
                "format", "scenario", "status", "runtime", "container_stdout", "image_platform",
                "imported_config_digest", "cache_hits", "image", "transfer", "build_push_seconds",
                "base_setup_seconds", "build_push_total_seconds",
            }, "missing fields or unrecognized case claims")
            require(case.get("status") == "passed" and "error" not in case, "failed case")
            timings = [case[name] for name in (
                "build_push_seconds", "base_setup_seconds", "build_push_total_seconds",
            )]
            require(all(type(value) in (int, float) and math.isfinite(value) and value >= 0
                        for value in timings), "invalid build/push or base setup timing")
            require(case["base_setup_seconds"] <= case["build_push_total_seconds"]
                    and math.isclose(case["build_push_seconds"] + case["base_setup_seconds"],
                                     case["build_push_total_seconds"], rel_tol=1e-9, abs_tol=1e-9),
                    "contradictory build/push and base setup timing")
            require(json.dumps(case.get("runtime"), sort_keys=True)
                    == json.dumps(expected_runtime(scenario, target), sort_keys=True),
                    "wrong runtime imports/startup")
            require(isinstance(case.get("container_stdout"), str)
                    and strict_json(case["container_stdout"]) == case["runtime"],
                    "missing or contradictory captured container stdout")
            require(case.get("image_platform") == target, "wrong imported platform")
            image = case.get("image", {})
            require(set(image) == {
                "groups", "manifest", "config", "manifest_digest", "config_digest",
            }, "missing fields or unrecognized image claims")
            groups = image.get("groups", {})
            require(set(groups) == {"stable", "frequent", "app"}
                    and all(valid_digest(item) for item in groups.values()), "missing grouped layers")
            manifest_text, config_text = image.get("manifest"), image.get("config")
            require(isinstance(manifest_text, str) and isinstance(config_text, str), "missing OCI documents")
            require(digest(manifest_text.encode()) == image.get("manifest_digest"), "wrong manifest digest")
            require(digest(config_text.encode()) == image.get("config_digest")
                    == case.get("imported_config_digest"), "wrong imported config")
            manifest, config = strict_json(manifest_text), strict_json(config_text)
            command = ["python", "/app/app.py"]
            if scenario == "dependency-only":
                command.append(expected_runtime(scenario, target)["module_hashes"]["frequent-dep"])
            require(config["config"]["Entrypoint"] == command
                    and not config["config"].get("Cmd"), "wrong startup command or inherited CMD")
            descriptors = manifest["layers"]
            require(len(descriptors) > 3, "missing real base image")
            group_digests = [groups[name] for name in ("stable", "frequent", "app")]
            require([item["digest"] for item in descriptors[-3:]] == group_digests,
                    "group layer order does not match manifest")
            require(config["rootfs"]["diff_ids"][-3:] == group_digests, "wrong rootfs groups")
            require(manifest["config"]["digest"] == image["config_digest"]
                    and manifest["config"]["size"] == len(config_text.encode()), "wrong config descriptor")
            all_descriptors = descriptors + [manifest["config"]]
            require(all(valid_digest(item["digest"]) and integer(item["size"], 1)
                        for item in all_descriptors), "invalid image descriptors")
            current_blobs = {item["digest"]: item["size"] for item in all_descriptors}
            new_blobs = {key: size for key, size in current_blobs.items() if key not in previous_blobs}
            transfer = case.get("transfer", {})
            require(set(transfer) == {
                "index_body_bytes", "wheel_body_bytes", "index_requests", "registry_blobs",
                "registry_blob_bytes", "registry_manifest_bytes", "registry_request_body_bytes",
                "registry_manifests",
            }, "missing fields or unrecognized transfer claims")
            require(transfer.get("registry_blobs") == new_blobs, "false uploaded blob/reuse claim")
            require(integer(transfer.get("registry_blob_bytes"))
                    and transfer["registry_blob_bytes"] == sum(new_blobs.values()), "false blob bytes")
            require(transfer.get("registry_manifest_bytes") == len(manifest_text.encode()),
                    "false manifest bytes")
            require(transfer.get("registry_manifests") == [image["manifest_digest"]],
                    "wrong transmitted manifest")
            require(transfer.get("registry_request_body_bytes")
                    == sum(new_blobs.values()) + len(manifest_text.encode()), "false transmitted bytes")
            expected_transfer = expected_fixture_transfer(kind, scenario)
            require(all(integer(transfer.get(name)) and transfer[name] == value
                        for name, value in expected_transfer.items()),
                    f"wrong fixture wheel/index payload totals or request bounds: {kind}/{scenario}")
            if scenario == "cold":
                require(transfer["wheel_body_bytes"] > 0, "cold wheels were not downloaded")
                require(transfer["index_requests"] > 0, "cold index was not exercised")
                require(case.get("cache_hits") == [], "cold cache was not isolated")
                cold_groups = groups
            else:
                require(groups["stable"] == cold_groups["stable"], "stable layer was not reused")
                expected_hits = (
                    ([] if kind == "requirements" else ["stable"])
                    if scenario == "dependency-only" else ["stable", "frequent"]
                )
                require(case.get("cache_hits") == expected_hits, "missing observed group cache hits")
                if scenario in ("warm", "app-only"):
                    require(groups["frequent"] == cold_groups["frequent"], "frequent layer was not reused")
                    if kind != "requirements":
                        require(transfer["index_body_bytes"] == 0 and transfer["index_requests"] == 0,
                                "warm locked build fetched dependencies")
                if scenario == "warm":
                    require(groups == cold_groups, "warm build changed layer content")
                elif scenario == "app-only":
                    require(groups["app"] != cold_groups["app"], "app-only edit was not exercised")
                else:
                    require(groups["frequent"] != previous_groups["frequent"]
                            and groups["app"] == previous_groups["app"], "dependency-only edit was not isolated")
                require(transfer["registry_blob_bytes"] < sum(current_blobs.values()),
                        "no measured registry reuse")
            previous_blobs.update(current_blobs)
            previous_groups = groups


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-attempt", required=True)
    parser.add_argument("--platform", required=True, choices=PLATFORMS)
    args = parser.parse_args(argv)
    try:
        record = strict_json(args.evidence.read_text(encoding="utf-8"))
        verify(record, args.commit, args.run_id, args.run_attempt, args.platform)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        parser.exit(1, f"Dependency grouping acceptance NOT verified: {exc}\n")
    print(f"Verified #33: {args.commit} {args.platform}; 12 native startup/reuse cases; {SCOPE}")


if __name__ == "__main__":
    main()
