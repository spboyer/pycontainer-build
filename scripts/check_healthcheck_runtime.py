"""Opt-in Docker Engine check for `[build.healthcheck]` image metadata.

Builds images from a real Python base, imports them into a running Docker daemon
with Skopeo and verifies Docker's interpretation. Linux only; not release evidence.

    PYTHONPATH=src timeout 600 python scripts/check_healthcheck_runtime.py --platform linux/amd64
"""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig

PYTHON = "/usr/local/bin/python"
SLEEP = [PYTHON, "-c", "import time; time.sleep(600)"]
FAST = {"interval-ms": 1000, "timeout-ms": 5000, "retries": 1}
CASES = {
    "healthy": ({"mode": "exec", "command": [PYTHON, "-c", "pass"], **FAST}, "healthy"),
    "unhealthy": ({"mode": "exec", "command": [PYTHON, "-c", "raise SystemExit(1)"], **FAST}, "unhealthy"),
}


def require_executable(name):
    executable = shutil.which(name)
    if executable is None:
        raise SystemExit(f"required executable not found: {name}")
    return executable


def run(command, timeout=60):
    return subprocess.run(
        command, check=True, capture_output=True, text=True, timeout=timeout
    ).stdout.strip()


def build(root, name, base_image, platform, healthcheck=None):
    context = root / f"{name}-context"
    context.mkdir()
    (context / "app.py").touch()
    layout = root / f"{name}-layout"
    ImageBuilder(BuildConfig(
        tag="healthcheck-check", base_image=base_image, context_dir=str(context),
        output_dir=str(layout), platform=platform, entrypoint=SLEEP, use_cache=False,
        healthcheck=healthcheck,
    )).build()
    return layout


def import_layout(skopeo, layout, image_ref, timeout):
    subprocess.run(
        [skopeo, "copy", f"oci:{layout}:healthcheck-check", f"docker-daemon:{image_ref}"],
        check=True, timeout=timeout,
    )


def image_healthcheck(docker, image_ref):
    return json.loads(run([docker, "image", "inspect", "--format", "{{json .Config.Healthcheck}}", image_ref]))


def wait_for_status(docker, container, expected, deadline):
    status = None
    while time.monotonic() < deadline:
        status = run([docker, "inspect", "--format",
                      "{{if .State.Health}}{{.State.Health.Status}}{{else}}no-health{{end}}", container])
        if status == expected or (status != "starting" and expected != "no-health"):
            break
        time.sleep(1)
    if status != expected:
        raise RuntimeError(f"{container}: expected health status {expected!r}, got {status!r}")
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-image", default="python:3.11-slim")
    parser.add_argument("--platform", default="linux/amd64")
    parser.add_argument("--timeout", type=int, default=120, help="per-step bound in seconds")
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args(argv)
    docker, skopeo = require_executable("docker"), require_executable("skopeo")
    suffix = uuid.uuid4().hex[:12]
    images, containers, evidence = [], [], {"platform": args.platform, "base_image": args.base_image}
    try:
        with tempfile.TemporaryDirectory(prefix="pycontainer-healthcheck-") as temp:
            root = Path(temp)
            layouts = {
                name: build(root, name, args.base_image, args.platform, settings)
                for name, (settings, _) in CASES.items()
            }
            base = f"oci:{layouts['healthy']}:healthcheck-check"
            layouts["none"] = build(root, "none", base, args.platform, {"mode": "none"})
            layouts["replaced"] = build(
                root, "replaced", base, args.platform,
                {"mode": "exec", "command": [PYTHON, "-c", "pass"]},
            )
            layouts["inherited"] = build(root, "inherited", base, args.platform)
            expected = {name: status for name, (_, status) in CASES.items()}
            expected.update({"none": "no-health", "replaced": "healthy", "inherited": "healthy"})
            for name, layout in layouts.items():
                image_ref = f"pycontainer-healthcheck-{name}:{suffix}"
                import_layout(skopeo, layout, image_ref, args.timeout)
                images.append(image_ref)
                config = image_healthcheck(docker, image_ref)
                if name == "none" and config.get("Test") != ["NONE"]:
                    raise RuntimeError(f"none: unexpected Healthcheck {config!r}")
                if name == "replaced" and (config.get("Interval") or config.get("Retries")):
                    raise RuntimeError(f"replaced: base timings leaked into {config!r}")
                if name == "inherited" and config.get("Interval") != FAST["interval-ms"] * 1_000_000:
                    raise RuntimeError(f"inherited: base Healthcheck not inherited: {config!r}")
                container = run([docker, "run", "-d", "--pull=never", image_ref])
                containers.append(container)
                # "replaced" uses Docker's default 30s interval, so allow for it.
                deadline = time.monotonic() + args.timeout
                status = wait_for_status(docker, container, expected[name], deadline)
                evidence[name] = {"image_healthcheck": config, "status": status}
                print(f"{name}: {status} {json.dumps(config)}")
        evidence["result"] = "passed"
        print("Health-check runtime check passed.")
    except Exception as exc:
        evidence["result"] = "failed"
        evidence["error"] = str(exc)
        raise
    finally:
        for container in containers:
            subprocess.run([docker, "rm", "--force", container], capture_output=True, timeout=30)
        for image in images:
            subprocess.run([docker, "image", "rm", "--force", image], capture_output=True, timeout=30)
        if args.evidence:
            args.evidence.parent.mkdir(parents=True, exist_ok=True)
            args.evidence.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    sys.exit(main())
