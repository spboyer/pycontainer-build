"""Opt-in Docker check for all six Linux image User forms and inheritance.

Requires Skopeo and a native linux/amd64 Docker daemon. Uses nobody/nogroup
from the Debian Python base, never host account lookups. Not release evidence.

    PYTHONPATH=src timeout 600 python scripts/check_process_identity_runtime.py --evidence user-runtime.json
"""
import argparse
import json
import os
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig

TAG = "identity-check"
PLATFORM = "linux/amd64"
PROBE = (
    "import json, os; print(json.dumps({"
    "'uid': os.getuid(), 'euid': os.geteuid(), "
    "'gid': os.getgid(), 'egid': os.getegid(), 'groups': os.getgroups()}))"
)
CASES = (
    ("name", "nobody", 65534, 65534),
    ("uid", "65534", 65534, 65534),
    ("name-group", "nobody:nogroup", 65534, 65534),
    ("uid-gid", "10001:10002", 10001, 10002),
    ("uid-group", "10001:nogroup", 10001, 65534),
    ("name-gid", "nobody:10002", 65534, 10002),
    ("unset", None, 65534, 65534),
    ("empty", "", 65534, 65534),
)


def run(command, timeout=60):
    return subprocess.run(
        command, check=True, capture_output=True, text=True, timeout=timeout,
    ).stdout.strip()


def verify_identity(identity, uid, gid, *, explicit_group):
    expected = {"uid": uid, "euid": uid, "gid": gid, "egid": gid}
    if any(identity.get(key) != value for key, value in expected.items()):
        raise RuntimeError(f"unexpected process identity: {identity!r}; expected {expected!r}")
    if explicit_group and set(identity["groups"]) - {gid}:
        raise RuntimeError(f"unexpected supplementary groups in process identity: {identity!r}")


def check(args, evidence):
    executables = {}
    for name in ("docker", "skopeo"):
        executables[name] = shutil.which(name)
        if executables[name] is None:
            raise SystemExit(f"required executable not found: {name}")
    docker, skopeo = executables["docker"], executables["skopeo"]
    daemon = run([docker, "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"])
    evidence["daemon_platform"] = daemon
    if daemon != PLATFORM:
        raise RuntimeError(f"Docker daemon must be native {PLATFORM}, got {daemon!r}")
    evidence["docker_version"] = run([docker, "version", "--format", "{{.Server.Version}}"])
    evidence["skopeo_version"] = run([skopeo, "--version"])
    suffix = uuid.uuid4().hex[:12]
    with tempfile.TemporaryDirectory(prefix="pycontainer-identity-") as temp:
        root = Path(temp)
        context = root / "context"
        context.mkdir()
        (context / "app.py").touch()
        base = args.base_image
        for name, user, uid, gid in CASES:
            layout = root / name
            builder = ImageBuilder(BuildConfig(
                tag=TAG, base_image=base, context_dir=str(context),
                output_dir=str(layout), platform=PLATFORM,
                entrypoint=["/usr/local/bin/python", "-c", PROBE], cmd=[],
                user=user, use_cache=False, include_deps=False,
            ))
            builder.build()
            image = f"pycontainer-identity-{name}:{suffix}"
            container = f"pycontainer-identity-{name}-{suffix}"
            try:
                subprocess.run(
                    [skopeo, "copy", f"oci:{layout}:{TAG}", f"docker-daemon:{image}"],
                    check=True, timeout=args.timeout,
                )
                imported = json.loads(run([docker, "image", "inspect", image]))[0]
                expected_user = user or "nobody"
                if imported["Id"] != builder.config_digest or imported["Config"]["User"] != expected_user:
                    raise RuntimeError(f"{name}: imported image config or User mismatch")
                if f"{imported['Os']}/{imported['Architecture']}" != PLATFORM:
                    raise RuntimeError(f"{name}: imported image platform mismatch")
                identity = json.loads(run(
                    [docker, "run", "--name", container, "--pull=never", "--rm",
                     "--network=none", image], timeout=args.timeout,
                ))
                verify_identity(identity, uid, gid, explicit_group=":" in expected_user)
                evidence["cases"][name] = {
                    "user": expected_user, "identity": identity,
                    "config_digest": builder.config_digest,
                    "manifest_digest": builder.manifest_digest,
                }
                print(f"{name}: {expected_user} -> {json.dumps(identity, sort_keys=True)}")
            finally:
                # Named resources are invocation-unique; also remove a timed-out run.
                for command in (
                    [docker, "rm", "--force", container],
                    [docker, "image", "rm", "--force", image],
                ):
                    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                    if result.returncode and "No such" not in result.stderr:
                        raise RuntimeError(f"cleanup failed: {result.stderr.strip()}")
            if name == "name":
                base = f"oci:{layout}:{TAG}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-image", default="python:3.11-slim",
                        help="Debian Python image containing nobody:65534/nogroup:65534")
    parser.add_argument("--timeout", type=int, default=120, help="per-runtime-step seconds")
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    evidence = {
        "status": "failed", "mode": "process-identity", "cases": {},
        "base_image": args.base_image, "platform": PLATFORM,
        "commit": os.environ.get("GITHUB_SHA"), "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        check(args, evidence)
        evidence["status"] = "passed"
        print("Process-identity runtime check passed.")
    except (Exception, SystemExit) as exc:
        evidence["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        evidence["finished_at"] = datetime.now(timezone.utc).isoformat()
        if args.evidence:
            args.evidence.parent.mkdir(parents=True, exist_ok=True)
            args.evidence.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
