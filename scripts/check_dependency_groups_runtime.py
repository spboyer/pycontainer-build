"""Build/import/start synthetic grouped images and measure loopback payloads (#33)."""
import argparse
import contextlib
import http.server
import io
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import threading
import time
import tempfile
import tomllib
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig
from pycontainer.lockfiles import pdm_content_hash

from check_runtime_image import command_output, os_arch, require_executable, run_layout, write_evidence
from verify_dependency_groups_evidence import (
    FORMATS, PLATFORMS, SCENARIOS, SCOPE, digest, expected_runtime, fixture_index, fixture_wheel,
    source_hashes, verify,
)


def create_wheel(directory, name, version):
    filename, payload = fixture_wheel(name, version)
    path = directory / filename
    path.write_bytes(payload)
    return path


class RuntimeImageBuilder(ImageBuilder):
    """Observe the real base phase without changing its pull/cache behavior."""

    def __init__(self, config):
        super().__init__(config)
        self.base_setup_seconds = 0.0

    def _pull_base_image(self, layers_dir, os_name, arch):
        started = time.monotonic()
        try:
            return super()._pull_base_image(layers_dir, os_name, arch)
        finally:
            self.base_setup_seconds += time.monotonic() - started


class FixtureServer:
    """Small, disposable HTTPS wheel index and OCI upload sink, never a public registry."""

    def __init__(self, wheels, tls_context):
        self.wheels = {wheel.name: wheel.read_bytes() for wheel in wheels}
        self.blobs = {}
        self.reset()
        state = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, status, body=b"", **headers):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                for key, value in headers.items():
                    self.send_header(key.replace("_", "-"), value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_GET(self):
                path = urlsplit(self.path).path
                if path.startswith(("/simple/", "/files/")):
                    state.index_requests += 1
                if path.startswith("/simple/"):
                    package = path.strip("/").split("/")[-1]
                    body = fixture_index(package, state.wheels)
                    state.index_body_bytes += len(body)
                    self.reply(200, body, Content_Type="text/html")
                elif path.startswith("/files/") and path[7:] in state.wheels:
                    body = state.wheels[path[7:]]
                    state.index_body_bytes += len(body)
                    state.wheel_body_bytes += len(body)
                    self.reply(200, body, Content_Type="application/octet-stream")
                else:
                    self.reply(404)

            def do_HEAD(self):
                if urlsplit(self.path).path.startswith(("/simple/", "/files/")):
                    state.index_requests += 1
                data = state.blobs.get(urlsplit(self.path).path)
                if data is None:
                    self.reply(404)
                else:
                    self.reply(200, data, Docker_Content_Digest=digest(data))

            def do_POST(self):
                if not self.path.endswith("/blobs/uploads/"):
                    self.reply(404)
                    return
                self.reply(202, Location=self.path + "fixture")

            def do_PUT(self):
                parsed = urlsplit(self.path)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                state.registry_request_body_bytes += len(body)
                if "/blobs/uploads/" in parsed.path:
                    requested = parse_qs(parsed.query).get("digest", [""])[0]
                    if digest(body) != requested:
                        self.reply(400)
                        return
                    path = parsed.path.split("/blobs/uploads/")[0] + "/blobs/" + requested
                    state.blobs[path] = body
                    state.registry_blobs[requested] = len(body)
                    state.registry_blob_bytes += len(body)
                    self.reply(201, Docker_Content_Digest=requested)
                elif "/manifests/" in parsed.path:
                    state.registry_manifest_bytes += len(body)
                    state.registry_manifests.append(digest(body))
                    self.reply(201, Docker_Content_Digest=digest(body))
                else:
                    self.reply(404)

            def log_message(self, *args):
                pass

        # Locked pip deliberately ignores PIP_CERT. Its index is plain loopback
        # HTTP; PDM static URLs and the registry retain verified private-CA TLS.
        self.index_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.index_url = f"http://127.0.0.1:{self.index_server.server_address[1]}/simple"
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = tls_context.wrap_socket(self.server.socket, server_side=True)
        self.authority = f"127.0.0.1:{self.server.server_address[1]}"
        self.url = f"https://{self.authority}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.index_thread = threading.Thread(target=self.index_server.serve_forever, daemon=True)

    def reset(self):
        self.index_body_bytes = self.wheel_body_bytes = 0
        self.index_requests = 0
        self.registry_blob_bytes = self.registry_manifest_bytes = self.registry_request_body_bytes = 0
        self.registry_blobs = {}
        self.registry_manifests = []

    def counters(self):
        return {
            key: getattr(self, key) for key in (
                "index_body_bytes", "wheel_body_bytes", "index_requests", "registry_blob_bytes",
                "registry_manifest_bytes", "registry_request_body_bytes", "registry_blobs",
                "registry_manifests",
            )
        }

    def __enter__(self):
        self.thread.start()
        self.index_thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.index_server.shutdown()
        self.index_server.server_close()
        self.index_thread.join()


def make_tls(directory):
    cert, key = directory / "fixture-ca.pem", directory / "fixture-key.pem"
    subprocess.run(
        [
            require_executable("openssl"), "req", "-x509", "-newkey", "rsa:2048",
            "-nodes", "-days", "1", "-subj", "/CN=pycontainer-loopback",
            "-addext", "subjectAltName=IP:127.0.0.1",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-keyout", str(key), "-out", str(cert),
        ],
        check=True, capture_output=True, timeout=30,
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert, key)
    bundle = directory / "fixture-trust.pem"
    system_ca = ssl.get_default_verify_paths().cafile
    bundle.write_bytes((Path(system_ca).read_bytes() if system_ca else b"") + b"\n" + cert.read_bytes())
    return server_context, bundle


@contextlib.contextmanager
def isolated_environment(root, bundle):
    # Keep caches, credentials and all library-created temporary files inside this checkout.
    names = {
        key for key in os.environ
        if key.upper().startswith(("PIP_", "UV_", "PYTHON"))
        or key.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
    }
    updates = {
        "HOME": str(root / "home"), "USERPROFILE": str(root / "home"),
        "DOCKER_CONFIG": str(root / "home" / ".docker"),
        "TMPDIR": str(root / "temp"), "TEMP": str(root / "temp"), "TMP": str(root / "temp"),
        "SSL_CERT_FILE": str(bundle), "PIP_CERT": str(bundle),
        "PIP_CONFIG_FILE": os.devnull, "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "NO_PROXY": "*", "no_proxy": "*", "NETRC": os.devnull,
    }
    for path in (root / "home", root / "temp"):
        path.mkdir()
    previous = {key: os.environ.get(key) for key in names | set(updates)}
    for key in names:
        os.environ.pop(key, None)
    os.environ.update(updates)
    # tempfile may already have memoized the OS-wide directory during imports.
    old_tempdir, tempfile.tempdir = tempfile.tempdir, str(root / "temp")
    try:
        yield
    finally:
        tempfile.tempdir = old_tempdir
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def write_project(context, kind, scenario, server, wheels, target):
    context.mkdir(exist_ok=True)
    version = "2.0" if scenario == "dependency-only" else "1.0"
    selected = {
        "stable-dep": wheels["stable-dep", "1.0"],
        "shared-dep": wheels["shared-dep", "1.0"],
        "frequent-dep": wheels["frequent-dep", version],
    }
    manifest = (
        '[project]\nname = "group-runtime-app"\nversion = "1.0"\nrequires-python = ">=3.11"\n'
        'dependencies = ["stable-dep==1.0", "frequent-dep>=1.0"]\n'
        f'\n[[tool.uv.index]]\nurl = "{server.index_url}"\n'
    )
    (context / "pyproject.toml").write_text(manifest, encoding="utf-8")
    # Keep application bytes identical across the dependency-only edit.
    expected = expected_runtime("app-only" if scenario == "dependency-only" else scenario, target)
    app = f"""import hashlib
import importlib
import importlib.metadata
import json
import pathlib
import platform
import subprocess
import sys
import group_namespace.stable
import group_namespace.frequent
expected = {expected!r}
if len(sys.argv) > 1:
    expected["versions"]["frequent-dep"] = "2.0"
    expected["module_hashes"]["frequent-dep"] = sys.argv[1]
observed = dict(expected)
observed["machine"] = platform.machine()
observed["python"] = list(sys.version_info[:2])
observed["versions"] = {{name: importlib.metadata.version(name) for name in expected["versions"]}}
observed["module_hashes"] = {{
    name: "sha256:" + hashlib.sha256(pathlib.Path(importlib.import_module(name.replace("-", "_")).__file__).read_bytes()).hexdigest()
    for name in expected["versions"]
}}
observed["console"] = subprocess.check_output(["stable-dep"], text=True).strip()
observed["namespace"] = [group_namespace.stable.value, group_namespace.frequent.value]
assert observed == expected, (observed, expected)
print(json.dumps(observed, sort_keys=True))
"""
    (context / "app.py").write_text(app, encoding="utf-8")
    if kind == "requirements":
        (context / "requirements.txt").write_text(
            f"--index-url {server.index_url}\n"
            + "".join(
                f"{name}=={'2.0' if name == 'frequent-dep' and version == '2.0' else '1.0'}"
                f" --hash={digest(wheel.read_bytes())}\n"
                for name, wheel in selected.items()
            ),
            encoding="utf-8",
        )
        return {"requirements_file": "requirements.txt", "use_lockfile": False}
    entries = []
    for name, wheel in selected.items():
        package_version = version if name == "frequent-dep" else "1.0"
        dependencies = 'dependencies = [{ name = "shared-dep" }]\n' if name != "shared-dep" else ""
        header = f'[[package]]\nname = "{name}"\nversion = "{package_version}"\n'
        wheel_url = f"{server.url}/files/{wheel.name}"
        if kind == "uv":
            entries.append(
                header + f'source = {{ registry = "{server.index_url}" }}\n{dependencies}'
                f'wheels = [{{ url = "{wheel_url}", hash = "{digest(wheel.read_bytes())}" }}]\n'
            )
        else:
            deps = 'dependencies = ["shared-dep==1.0"]\n' if name != "shared-dep" else ""
            entries.append(
                header + 'requires_python = ">=3.11"\ngroups = ["default"]\n' + deps
                + f'files = [{{url = "{wheel_url}", hash = "{digest(wheel.read_bytes())}"}}]\n'
            )
    if kind == "uv":
        text = (
            'version = 1\nrevision = 3\nrequires-python = ">=3.11"\n'
            '[[package]]\nname = "group-runtime-app"\nversion = "1.0"\nsource = { virtual = "." }\n'
            'dependencies = [{name = "stable-dep"}, {name = "frequent-dep"}]\n'
            '[package.metadata]\nrequires-dist = [{name = "stable-dep", specifier = "==1.0"}, '
            '{name = "frequent-dep", specifier = ">=1.0"}]\n'
        )
        filename = "uv.lock"
    else:
        text = (
            '[metadata]\ngroups = ["default"]\nstrategy = ["inherit_metadata", "static_urls"]\n'
            'lock_version = "4.5.1"\n'
            f'content_hash = "sha256:{pdm_content_hash(tomllib.loads(manifest))}"\n'
        )
        filename = "pdm.lock"
    (context / filename).write_text(text + "\n".join(entries), encoding="utf-8")
    return {"lockfile": filename}


def exercise(args, evidence, docker, skopeo, root, server, wheels, bundle):
    for kind in FORMATS:
        context = root / kind
        for scenario in SCENARIOS:
            case = {"format": kind, "scenario": scenario, "status": "failed"}
            evidence["cases"].append(case)
            source = write_project(context, kind, scenario, server, wheels, args.platform)
            output = root / f"{kind}-{scenario}-oci"
            entrypoint = ["python", "/app/app.py"]
            if scenario == "dependency-only":
                entrypoint.append(expected_runtime(scenario, args.platform)["module_hashes"]["frequent-dep"])
            builder = RuntimeImageBuilder(BuildConfig(
                tag=f"{server.authority}/{kind}:acceptance",
                base_image=args.base_image, context_dir=str(context), output_dir=str(output),
                cache_dir=str(root / f"{kind}-cache"), entrypoint=entrypoint, cmd=[],
                platform=args.platform, include_deps=True, include_paths=["app.py"],
                dependency_layer_strategy="explicit",
                stable_dependencies=["stable-dep"], frequent_dependencies=["frequent-dep"],
                use_cache=True, generate_sbom=False, registry_ca_file=str(bundle), **source,
            ))
            server.reset()
            started = time.monotonic()
            log = io.StringIO()
            with contextlib.redirect_stdout(log):
                builder.build()
                builder.push(show_progress=False)
            case["build_push_total_seconds"] = time.monotonic() - started
            case["base_setup_seconds"] = builder.base_setup_seconds
            case["build_push_seconds"] = case["build_push_total_seconds"] - case["base_setup_seconds"]
            print(log.getvalue(), end="")
            case["cache_hits"] = re.findall(r"Dependency group cache hit \((stable|frequent),", log.getvalue())
            case["transfer"] = server.counters()
            blobs = output / "blobs" / "sha256"
            case["image"] = {
                "manifest_digest": builder.manifest_digest, "config_digest": builder.config_digest,
                "manifest": (blobs / builder.manifest_digest[7:]).read_text(encoding="utf-8"),
                "config": (blobs / builder.config_digest[7:]).read_text(encoding="utf-8"),
                "groups": dict(zip(("stable", "frequent", "app"),
                                   [layer.digest for layer in builder.layers[-3:]], strict=True)),
            }
            stdout = run_layout(
                docker, skopeo, output, f"pycontainer-group-runtime:{uuid.uuid4().hex}",
                args.timeout, args.platform, case, source_reference=builder.config.tag,
                expected_config_digest=builder.config_digest,
            )
            case["runtime"] = json.loads(stdout)
            case["status"] = "passed"
            write_evidence(args.evidence, evidence)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, choices=PLATFORMS)
    parser.add_argument("--commit", required=True, help="Full SHA of the checked-out PR head")
    parser.add_argument("--base-image", default="python:3.11-slim")
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args(argv)
    evidence = {
        "schema": 1, "issue": 33, "status": "failed", "errors": [], "cases": [],
        "commit": args.commit, "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"), "sources": source_hashes(),
        "target_platform": args.platform, "runner_machine": platform.machine(),
        "scope": SCOPE, "external_network_performance_verified": False,
    }
    write_evidence(args.evidence, evidence)
    root = args.work_dir.resolve()
    require_root = Path.cwd().resolve()
    if root == require_root or not root.is_relative_to(require_root):
        parser.error("--work-dir must be a new directory inside the checkout")
    root.mkdir(exist_ok=False)
    try:
        if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
            raise RuntimeError("--commit must be a full Git SHA")
        if command_output(["git", "rev-parse", "HEAD"]) != args.commit:
            raise RuntimeError("--commit must identify this exact checkout HEAD")
        subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], check=True, timeout=30)
        docker, skopeo = require_executable("docker"), require_executable("skopeo")
        subprocess.run([docker, "info"], check=True, timeout=30, stdout=subprocess.DEVNULL)
        evidence["daemon_platform"] = os_arch(command_output(
            [docker, "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"]
        ))
        if evidence["daemon_platform"] != args.platform or platform.machine() != PLATFORMS[args.platform]:
            raise RuntimeError("native runner and Docker daemon must match the target; no emulation")
        tls, bundle = make_tls(root)
        wheels = {
            (name, version): create_wheel(root, name, version)
            for name, version in (
                ("stable-dep", "1.0"), ("shared-dep", "1.0"),
                ("frequent-dep", "1.0"), ("frequent-dep", "2.0"),
            )
        }
        with isolated_environment(root, bundle), FixtureServer(wheels.values(), tls) as server:
            exercise(args, evidence, docker, skopeo, root, server, wheels, bundle)
        evidence["status"] = "passed"
        verify(evidence, evidence["commit"], evidence["run_id"], evidence["run_attempt"], args.platform)
    except BaseException as exc:
        evidence["status"] = "failed"
        evidence["errors"].append(f"{type(exc).__name__}: {exc}")
        raise
    finally:
        write_evidence(args.evidence, evidence)
        shutil.rmtree(root)


if __name__ == "__main__":
    main()
