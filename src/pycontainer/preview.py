"""Pre-build preview: compare a planned build with an existing image without building it.

The planned application layer is serialized with the builder's own tar writer
into a hashing sink, so its file list, metadata and DiffID match what ``build``
would write. The baseline is read through the bounded ``layer_inspect`` readers:
a local OCI layout or docker-save archive (offline), or a registry image named
with an explicit ``docker://`` prefix. Only the baseline config and final layer
are read; every temporary file lives in a temporary directory that is removed
before returning. Nothing is built, cached or executed.

A result is reported as identical, changed, added or removed only when the
evidence supports it; otherwise it is ``unknown``.
"""
import contextlib
import copy
import hashlib
import json
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .auth import get_registry_auth
from .blob_store import digest_filename
from .builder import (
    DEFAULT_REQUIREMENTS_FILE,
    SQUASH_HISTORY_CREATOR,
    ImageBuilder,
    parse_platform,
    parse_platform_variant,
    write_app_files,
)
from .config import BuildConfig, canonical_registry
from .dependencies import _scan_requirements, reject_shipped_credentials
from .layer_inspect import (
    INSPECTION_ERRORS,
    Entry,
    LayerInspectionError,
    LayerReport,
    _load_config,
    _select_manifest,
    display,
    normalize_member_path,
    read_layer,
    resolve_reference,
)
from .local_image import (
    MAX_ARCHIVE_MEMBERS,
    MAX_LAYER_UNCOMPRESSED_BYTES,
    open_local_image_source,
    parse_local_image_reference,
)
from .oci import build_config_json
from .registry_client import RegistryClient, parse_image_reference

REMOTE_PREFIX = "docker://"
IDENTICAL, CHANGED, UNKNOWN = "identical", "changed", "unknown"
ADDED, MODIFIED, DELETED, REMOVED = "added", "modified", "deleted", "removed"
EXACT, POSITIONAL, INFERRED, NO_PROVENANCE = "exact", "positional", "inferred", "none"
REDACTED = "<redacted>"
SHELLS = ("/bin/sh", "/bin/bash", "sh", "bash")
APP_LAYER_KINDS = {"file", "symlink", "hardlink"}
DEPENDENCY_ENV = ("PATH", "PYTHONPATH")
PROVENANCE_NOTES = {
    EXACT: "The planned application layer DiffID equals the baseline's identified application layer DiffID.",
    POSITIONAL: "The planned base DiffIDs match the baseline's lower layers and its final layer looks "
                "like an application layer, but its original purpose is unverified.",
    INFERRED: "The baseline's final layer has the shape of an application layer under its WorkingDir; "
              "file changes are inferred from that layer alone.",
    NO_PROVENANCE: "The baseline's application layer could not be identified; application changes are unknown.",
}
LIMITS = (
    "Base layers are compared by the DiffIDs their image config declares; base blobs are not downloaded or verified.",
    "Dependencies are staged at build time; the preview does not run pip, so dependency results are unknown "
    "when --include-deps is planned.",
    "Only the baseline config and final layer are read. Files are compared by type, content digest, size, mode, "
    "owner and link target; modification times are not compared.",
    "Non-reproducible builds can embed modification times or reuse cached layers, so exact application "
    "identity cannot be established.",
    "Positional and shape-based file comparisons are inferred; the original layer purpose is not verified.",
    "Squashed dependency layers and signature, scanning, or runtime checks are not resolved by preview.",
    "Stage copies are not pulled or serialized during preview; stage-copy contents and collisions are unknown.",
    "Environment values are never printed.",
)


class PreviewError(RuntimeError):
    """Raised when a preview cannot be produced completely and safely."""


class _HashSink:
    """Write-only file object that hashes and counts what is written to it, up to a byte bound."""

    def __init__(self, limit: int):
        self.hasher = hashlib.sha256()
        self.offset = 0
        self.limit = limit

    def write(self, data) -> int:
        if self.offset + len(data) > self.limit:
            raise PreviewError(f"The planned application layer is larger than {self.limit} bytes.")
        self.hasher.update(data)
        self.offset += len(data)
        return len(data)

    def tell(self) -> int:
        return self.offset


class _HashingReader:
    def __init__(self, source):
        self.source = source
        self.hasher = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        data = self.source.read(size)
        self.hasher.update(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.source.close()


class _RecordingTar(tarfile.TarFile):
    """TarFile that records the metadata of every member it writes."""

    def addfile(self, tarinfo, fileobj=None, **kwargs):
        super().addfile(tarinfo, fileobj, **kwargs)
        self.recorded.append((tarinfo, getattr(fileobj, "hasher", None)))


class _RegistrySource:
    """Adapt a RegistryClient to the source interface the layer_inspect readers use."""

    def __init__(self, client: RegistryClient, reference: str, name: str):
        self.client, self.reference, self.source_name = client, reference, name

    def pull_manifest(self, digest=None, expected_digest=None, expected_size=None):
        reference = digest or self.reference
        if expected_digest is None and reference.startswith("sha256:"):
            expected_digest = reference
        return self.client.pull_manifest(reference, expected_digest=expected_digest, expected_size=expected_size)

    def pull_blob(self, digest: str, dest_path: Path, expected_size: int) -> bool:
        return self.client.pull_blob(digest, dest_path, expected_size)


def _registry_client(registry: str, repository: str, config: BuildConfig, *, base: bool = False) -> RegistryClient:
    log_options = {"log_redact": config.redact} if config.build_args else {}
    auth_options = {"include_generic_environment": False} if base else {}
    auth = get_registry_auth(registry, **auth_options, **log_options)
    return RegistryClient(
        registry, repository, auth_token=auth.bearer_token, username=auth.username, password=auth.password,
        insecure=registry.lower() in config.insecure_registries, ca_file=config.registry_ca_file,
        **log_options,
    )


def _member_entry(info: tarfile.TarInfo, digest: Optional[str]) -> Entry:
    common = {"layer": 0, "mode": info.mode & 0o7777, "uid": info.uid, "gid": info.gid}
    if info.isreg():
        return Entry("file", size=info.size, digest=digest, **common)
    if info.issym():
        return Entry("symlink", link=info.linkname, **common)
    if info.islnk():
        return Entry("hardlink", link=normalize_member_path(info.linkname, 0), **common)
    if info.isfifo():
        return Entry("fifo", **common)
    if info.ischr() or info.isblk():
        return Entry("char" if info.ischr() else "block", link=f"{info.devmajor}:{info.devminor}", **common)
    raise PreviewError(f"Planned application file {display(info.name)!r} has an unsupported type.")


def plan_app_layer(files, workdir: str, reproducible: bool) -> Tuple[str, Dict[str, Entry]]:
    """Serialize the application layer exactly as the builder would and return (DiffID, entries)."""
    if len(files) > MAX_ARCHIVE_MEMBERS:
        raise PreviewError(f"The build context selects more than {MAX_ARCHIVE_MEMBERS} files.")
    sink = _HashSink(MAX_LAYER_UNCOMPRESSED_BYTES)
    with _RecordingTar.open(fileobj=sink, mode="w") as tar:
        tar.recorded = []
        write_app_files(tar, files, workdir, reproducible,
                        opener=lambda path, _info: _HashingReader(open(path, "rb")))
    entries = {}
    for info, hasher in tar.recorded:
        digest = f"sha256:{hasher.hexdigest()}" if hasher else None
        entries[normalize_member_path(info.name, 0)] = _member_entry(info, digest)
    return f"sha256:{sink.hasher.hexdigest()}", entries


def _parse_baseline(baseline: str):
    if baseline.startswith(REMOTE_PREFIX):
        try:
            return None, parse_image_reference(baseline[len(REMOTE_PREFIX):])
        except ValueError as error:
            raise PreviewError(f"Invalid remote baseline {display(baseline)!r}: {error}") from error
    try:
        return resolve_reference(baseline), None
    except LayerInspectionError as error:
        raise PreviewError(
            f"{display(baseline)!r} is not a baseline image. Use oci:<dir>[:<ref>|@sha256:<digest>], "
            "docker-archive:<file>[:<tag>], an OCI layout directory, or docker://<registry>/<repository>"
            "[:<tag>|@sha256:<digest>] to read a registry image."
        ) from error


@contextlib.contextmanager
def _open_source(local, remote, blobs: Path, platform: str, config: BuildConfig, *, base: bool = False):
    if remote is not None:
        registry, repository, reference = remote
        client = (
            _registry_client(registry, repository, config, base=True)
            if base else _registry_client(registry, repository, config)
        )
        yield _RegistrySource(client, reference,
                              f"{registry}/{repository}{'@' if reference.startswith('sha256:') else ':'}{reference}")
        return
    os_name, arch = parse_platform(platform)
    with open_local_image_source(local, blobs, blobs / "output", os_name, arch,
                                 parse_platform_variant(platform)) as source:
        yield source


def _resolve_base(base_image: str, remote_allowed: bool, blobs: Path, platform: str, config: BuildConfig):
    """Return (base config, reason) for the planned base, or (None, reason) when it is not resolved."""
    if config.base_image_trust is not None:
        return None, "Required base-image trust is not verified during preview; the planned base was not resolved."
    local = parse_local_image_reference(base_image)
    if local is None and not remote_allowed:
        return None, ("The planned base is a registry image and a local baseline is compared offline; "
                      "the base was not resolved.")
    remote = None if local else parse_image_reference(base_image)
    if remote and canonical_registry(remote[0]) in config.registry_mirrors:
        return None, "The planned base uses a registry mirror; preview does not resolve mirrored bases."
    blobs.mkdir()
    with _open_source(local, remote, blobs, platform, config, base=True) as source:
        manifest, _, variant = _select_manifest(source, platform)
        config = _load_config(source, manifest, blobs, platform, variant)[1]
    return config, None


def _application_layer(
    source, layers, diff_ids, blobs: Path, config: Dict
) -> Tuple[List[Tuple[str, Optional[Entry], Optional[str]]], str, int]:
    selected = len(layers) - 1
    history = config.get("history")
    if isinstance(history, list):
        layered = [
            entry for entry in history
            if isinstance(entry, dict) and not entry.get("empty_layer")
        ]
        if len(layered) == len(layers):
            named = [
                index for index, entry in enumerate(layered)
                if entry.get("created_by") == "pycontainer application layer"
            ]
            if len(named) == 1:
                selected = named[0]
    digest, size, media_type = layers[selected]
    path = blobs / digest_filename(digest)
    source.pull_blob(digest, path, size)
    report = LayerReport(selected + 1, digest, media_type, size, diff_ids[selected])
    return read_layer(path, report, [0]), diff_ids[selected], selected


def _app_shape(records, workdir) -> Optional[Dict[str, Entry]]:
    """Return the layer's entries when it looks like a pycontainer application layer under ``workdir``."""
    if not isinstance(workdir, str) or not workdir.startswith("/"):
        return None
    prefix = workdir.strip("/")
    if prefix:
        prefix += "/"
    entries = {}
    for path, entry, whiteout in records:
        if whiteout or entry is None or entry.kind not in APP_LAYER_KINDS or not path.startswith(prefix):
            return None
        dependency_path = prefix + ".python"
        if path == dependency_path or path.startswith(dependency_path + "/"):
            return None
        entries[path] = entry
    return entries or None


def _reasons(before: Entry, after: Entry) -> List[str]:
    reasons = []
    if before.kind != after.kind:
        reasons.append("type")
    if (before.digest, before.size) != (after.digest, after.size):
        reasons.append("content")
    if before.link != after.link:
        reasons.append("link")
    if before.mode != after.mode:
        reasons.append("mode")
    if (before.uid, before.gid) != (after.uid, after.gid):
        reasons.append("owner")
    return reasons


def _file_changes(baseline: Dict[str, Entry], planned: Dict[str, Entry]) -> List[Dict]:
    changes = []
    for path in sorted(baseline.keys() | planned.keys()):
        before, after = baseline.get(path), planned.get(path)
        if before is None:
            changes.append({"change": ADDED, "path": "/" + path, "after": after.to_dict()})
        elif after is None:
            changes.append({"change": DELETED, "path": "/" + path, "before": before.to_dict()})
        elif reasons := _reasons(before, after):
            changes.append({"change": MODIFIED, "path": "/" + path, "reasons": reasons,
                            "before": before.to_dict(), "after": after.to_dict()})
    for change in changes:
        for side in ("before", "after"):
            change.get(side, {}).pop("layer", None)
    return changes


def _env(items) -> Dict[str, str]:
    return {item.split("=", 1)[0]: item.split("=", 1)[1] for item in items or [] if isinstance(item, str) and "=" in item}


def _planned_settings(builder: ImageBuilder, base_config: Optional[Dict]) -> Tuple[Dict, set]:
    """Return the predicted config fields and the names whose planned value cannot be established."""
    cfg = builder.config
    entry = builder._entrypoint()
    entry, exposed_ports, image_env, _ = builder._runtime_command_settings(entry, base_config)
    os_name, arch = parse_platform(cfg.platform)
    unknown = {f"Env.{name}" for name in DEPENDENCY_ENV} if cfg.include_deps else set()
    predicted = build_config_json(
        arch, os_name, image_env, cfg.workdir, entry, exposed_ports,
        labels=cfg.labels, user=cfg.user, cmd=builder._resolved_cmd(),
        base_config=base_config,
        layer_diff_ids=[], stop_signal=cfg.stop_signal, volumes=cfg.volumes,
        generated_labels=builder.release_notes_labels, healthcheck=cfg.healthcheck,
    )["config"]
    if base_config is not None:
        return predicted, unknown
    unknown |= {"Env.*", "Labels.*"}
    if entry is None:
        unknown.add("Entrypoint")
    elif entry and entry[0] in SHELLS and cfg.cmd is None:
        unknown |= {"Entrypoint", "Cmd"}
    if cfg.cmd is None:
        unknown.add("Cmd")
    if not cfg.user:
        unknown.add("User")
    if not exposed_ports:
        unknown.add("ExposedPorts")
    if not cfg.stop_signal:
        unknown.add("StopSignal")
    if cfg.healthcheck is None:
        unknown.add("Healthcheck")
    unknown.add("Volumes")
    return predicted, unknown


def _compare(name: str, before, after, known: bool, redact: bool = False) -> Optional[Dict]:
    if not known:
        status = UNKNOWN
    elif before is None and after is None:
        return None
    elif before is None:
        status = ADDED
    elif after is None:
        status = REMOVED
    else:
        status = IDENTICAL if before == after else CHANGED
    item = {"name": name, "status": status}
    if redact:
        item.update(before=REDACTED if before is not None else None,
                    after=REDACTED if after is not None and known else None)
    else:
        item.update(before=before, after=after if known else None)
    return item


def _settings(baseline_config: Dict, predicted: Dict, unknown: set) -> List[Dict]:
    before = baseline_config.get("config") if isinstance(baseline_config.get("config"), dict) else {}
    results = []
    for field in ("WorkingDir", "Entrypoint", "Cmd", "User", "ExposedPorts",
                  "StopSignal", "Volumes", "Healthcheck"):
        results.append(_compare(field, before.get(field), predicted.get(field), field not in unknown))
    for group, values, redact in (("Env", _env, True), ("Labels", lambda v: v if isinstance(v, dict) else {}, False)):
        old, new = values(before.get(group)), values(predicted.get(group))
        for key in sorted(old.keys() | new.keys()):
            name = f"{group}.{key}"
            known = name not in unknown and (key in new or f"{group}.*" not in unknown)
            results.append(_compare(name, old.get(key), new.get(key), known, redact))
    return [item for item in results if item is not None]


def _planned_builder(cfg: BuildConfig) -> ImageBuilder:
    plan = copy.deepcopy(cfg)
    plan.dry_run = True
    plan.use_cache = False
    return ImageBuilder(plan)


def preview_image(cfg: BuildConfig, baseline: str) -> Dict:
    """Compare the image ``cfg`` would build with ``baseline`` and return a JSON-serializable report."""
    if cfg.python_versions:
        raise PreviewError(
            "Preview does not support Python version matrices; use a single-version configuration."
        )
    platforms = cfg.target_platforms()
    if len(platforms) != 1:
        raise PreviewError("Preview requires a single target platform; select one with --platform.")
    local, remote = _parse_baseline(baseline)
    builder = _planned_builder(cfg)
    plan = builder.config
    plan.platform = platforms[0]
    context = Path(plan.context_dir)
    files = builder.context_files
    requirement_files = [context / (plan.requirements_file or DEFAULT_REQUIREMENTS_FILE)]
    if plan.include_deps:
        with contextlib.redirect_stdout(sys.stderr):
            source_kind, source = builder._dependency_source()
        if source_kind == "requirements":
            _, requirement_files, _ = _scan_requirements(context / source, context)
    reject_shipped_credentials(files, context, requirement_files)
    planned_diff_id, planned_entries = plan_app_layer(files, plan.workdir, plan.reproducible)

    with tempfile.TemporaryDirectory(prefix="pycontainer-preview-") as temporary, \
            contextlib.redirect_stdout(sys.stderr):
        root = Path(temporary)
        baseline_blobs = root / "baseline"
        baseline_blobs.mkdir()
        with _open_source(local, remote, baseline_blobs, plan.platform, plan) as source:
            manifest, manifest_digest, variant = _select_manifest(source, plan.platform)
            config_ref, config, platform_text, layers, diff_ids, _ = _load_config(
                source, manifest, baseline_blobs, plan.platform, variant
            )
            if not layers:
                raise PreviewError("The baseline image has no layers.")
            records, baseline_app_diff_id, baseline_app_index = _application_layer(
                source, layers, diff_ids, baseline_blobs, config
            )
            source_name = getattr(source, "source_name", str(getattr(local, "path", baseline)))
        base_config, base_reason = _resolve_base(plan.base_image, remote is not None, root / "base", plan.platform, plan)

    base_ids = None
    if base_config is not None:
        rootfs = base_config.get("rootfs")
        base_ids = rootfs.get("diff_ids") if isinstance(rootfs, dict) else None
        if not isinstance(base_ids, list) or not isinstance(base_config.get("config", {}), dict):
            raise PreviewError("The planned base image config is malformed.")
        base_config.setdefault("config", {})

    baseline_workdir = (config.get("config") or {}).get("WorkingDir") if isinstance(config.get("config"), dict) else None
    shaped = _app_shape(records, baseline_workdir)
    history = config.get("history")
    if isinstance(history, list) and any(
        isinstance(entry, dict) and entry.get("created_by") == SQUASH_HISTORY_CREATOR
        for entry in history
    ):
        shaped = None
    upper = len(diff_ids) - len(base_ids) if base_ids is not None and diff_ids[:len(base_ids)] == base_ids else None

    if base_ids is None:
        base = {"status": UNKNOWN, "reason": base_reason}
    elif upper is not None:
        base = {"status": IDENTICAL, "reason": "The planned base DiffIDs are the baseline's lower layers."}
    else:
        base = {"status": CHANGED, "reason": "The planned base DiffIDs are not the baseline's lower layers."}

    squashed = plan.squash and (plan.include_deps or plan.copy_from)
    if squashed:
        provenance = NO_PROVENANCE
    elif plan.reproducible and planned_diff_id == baseline_app_diff_id:
        provenance = EXACT
    elif upper in (1, 2) and shaped is not None:
        provenance = POSITIONAL
    elif shaped is not None:
        provenance = INFERRED
    else:
        provenance = NO_PROVENANCE

    if provenance == EXACT:
        changes = []
    elif provenance == NO_PROVENANCE:
        changes = None
    else:
        changes = _file_changes(shaped, planned_entries)
        for change in changes:
            change["inferred"] = True

    if provenance == EXACT:
        app = {"status": IDENTICAL, "reason": PROVENANCE_NOTES[EXACT]}
    elif squashed:
        app = {"status": UNKNOWN, "reason": "The dependency and application layers may be squashed together."}
    else:
        app = {"status": UNKNOWN, "reason": PROVENANCE_NOTES[provenance]}

    if plan.include_deps:
        deps = {"status": UNKNOWN, "reason": "Dependencies are staged at build time and were not resolved."}
    elif upper == 1 and provenance == EXACT:
        deps = {"status": IDENTICAL, "reason": "Neither the baseline nor the plan has a dependency layer."}
    else:
        deps = {"status": UNKNOWN, "reason": "The baseline's dependency layer could not be identified."}

    predicted, unknown = _planned_settings(builder, base_config)
    provenance_reason = (
        "The dependency and application layers may be squashed together."
        if squashed else PROVENANCE_NOTES[provenance]
    )
    return {
        "baseline": {
            "reference": baseline, "image": source_name, "source": "registry" if remote else "local",
            "platform": platform_text, "manifest": {"digest": manifest_digest, "mediaType": manifest.get("mediaType")},
            "config": {"digest": config_ref[0], "size": config_ref[1]}, "layers": len(layers),
            "finalLayerDiffId": diff_ids[-1],
            "appLayerDiffId": baseline_app_diff_id,
            "appLayerIndex": baseline_app_index + 1,
        },
        "plan": {
            "baseImage": plan.base_image, "platform": plan.platform, "workdir": plan.workdir,
            "reproducible": plan.reproducible, "includeDeps": plan.include_deps, "squash": plan.squash,
            "useCache": cfg.use_cache,
            "appLayerDiffId": planned_diff_id if plan.reproducible and not squashed else None,
            "files": len(planned_entries),
            "stages": [
                {"name": stage.name, "digest": stage.base.rsplit("@", 1)[-1]}
                for stage in plan.stages
            ],
            "copyFrom": [
                {
                    "stage": spec.stage,
                    "src": spec.src,
                    "dest": spec.dest,
                    "owner": spec.owner,
                    "mode": spec.mode,
                }
                for spec in plan.copy_from
            ],
        },
        "provenance": {"level": provenance, "reason": provenance_reason},
        "components": {
            "base": base,
            "dependencies": deps,
            **({
                "stage copy": {
                    "status": UNKNOWN,
                    "reason": "stage copy (not previewed)",
                }
            } if plan.copy_from else {}),
            "application": app,
        },
        "files": changes,
        "settings": _settings(config, predicted, unknown),
        "limits": list(LIMITS),
    }


def _value(value) -> str:
    return display(value if isinstance(value, str) else json.dumps(value))


def render_text(result: Dict) -> str:
    baseline, plan = result["baseline"], result["plan"]
    lines = [
        f"Baseline:   {display(baseline['image'])} ({baseline['source']}, {display(baseline['platform'])}, "
        f"{baseline['layers']} layers)",
        f"Plan:       base {display(plan['baseImage'])}, workdir {display(plan['workdir'])}, {plan['files']} files"
        f"{'' if plan['reproducible'] else ', non-reproducible'}",
        f"Provenance: {result['provenance']['level']} - {result['provenance']['reason']}",
        "",
    ]
    for name, component in result["components"].items():
        lines.append(f"{name:<13} {component['status']:<9} {display(component['reason'] or '')}")
    if plan.get("stages"):
        lines += ["", "Stages:"]
        for stage in plan["stages"]:
            lines.append(f"  {display(stage['name'])}@{display(stage['digest'])}")
        for index, spec in enumerate(plan["copyFrom"]):
            detail = f" owner={spec['owner']}" if spec["owner"] else ""
            if spec["mode"]:
                detail += f" mode={spec['mode']}"
            lines.append(
                f"  {index}: {display(spec['stage'])}:{display(spec['src'])} -> "
                f"{display(spec['dest'])}{detail}"
            )
    files = result["files"]
    lines.append("")
    if files is None:
        lines.append("Application files: unknown")
    else:
        kind = "inferred changes" if result["provenance"]["level"] in (POSITIONAL, INFERRED) else "changed"
        lines.append(f"Application files: {len(files)} {kind}")
        marks = {ADDED: "A", MODIFIED: "M", DELETED: "D"}
        for change in files:
            detail = f" ({', '.join(change['reasons'])})" if change.get("reasons") else ""
            inferred = " [inferred]" if change.get("inferred") else ""
            lines.append(f"  {marks[change['change']]} {display(change['path'])}{detail}{inferred}")
    lines += ["", "Settings:"]
    for item in result["settings"]:
        if item["status"] == IDENTICAL:
            continue
        values = ""
        if item["status"] != UNKNOWN and (item["before"] is not None or item["after"] is not None):
            before = "-" if item["before"] is None else _value(item["before"])
            after = "-" if item["after"] is None else _value(item["after"])
            values = f": {before} -> {after}"
        lines.append(f"  {item['status']:<9} {display(item['name'])}{values}")
    lines += ["", "Limits:"] + [f"  - {limit}" for limit in result["limits"]]
    return "\n".join(lines)


def _redact_report(value, redact, key=None, redact_keys=False):
    if isinstance(value, str):
        fixed = {IDENTICAL, CHANGED, UNKNOWN, ADDED, MODIFIED, DELETED, REMOVED,
                 EXACT, POSITIONAL, INFERRED, NO_PROVENANCE, "local", "registry"}
        return value if key in {"status", "change", "level", "source"} and value in fixed else redact(value)
    if isinstance(value, list):
        return [_redact_report(item, redact, redact_keys=redact_keys) for item in value]
    if isinstance(value, dict):
        dynamic = value.get("name") in ("Volumes", "Healthcheck")
        return {
            redact(name) if redact_keys else name: _redact_report(
                item, redact, name, redact_keys or (dynamic and name in {"before", "after"})
            )
            for name, item in value.items()
        }
    return value


def run_preview(cfg: BuildConfig, baseline: str, as_json: bool = False) -> Tuple[str, int]:
    """Run a preview for the CLI, returning (output, exit code); errors never produce a partial report."""
    try:
        result = preview_image(cfg, baseline)
    except (PreviewError, LayerInspectionError, *INSPECTION_ERRORS, tarfile.TarError, OSError) as error:
        return f"error: {display(cfg.redact(str(error)))}", 1
    result = _redact_report(result, cfg.redact)
    if as_json:
        return json.dumps(result, indent=2), 0
    return render_text(result), 0
