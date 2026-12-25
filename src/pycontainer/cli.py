import argparse, configparser, json, os, logging, sys
from contextlib import ExitStack
from pathlib import Path
from .config import DEPENDENCY_LAYER_STRATEGIES, SBOM_FORMATS, SCAN_SEVERITIES, SIGNING_PROVIDERS, NOTATION_SIGNATURE_FORMATS
from .config_loader import (
    _declared_default_values, _merge_validate_overrides, _validate_config, load_explicit_file_config,
)
from .builder import DEFAULT_REQUIREMENTS_FILE, ImageBuilder
from .config_loader import load_config_file, merge_configs
from .history import BuildHistory, HistoryStorageError
from .remote_cache import RemoteCacheError
from .build_args import ARGUMENT_NAME, known_argument_values, redact_values, resolve_arguments
from .effective_config import (
    ConfigValidationError, NOT_PERFORMED, config_warnings, resolve_build_config,
)
from .dependencies import MissingPipError, UnsupportedLibcError
from .framework import FrameworkDetectionError
from .lockfiles import LOCKFILE_KINDS
from .project import CONDA_FILES, MissingRequirementsFileError, ProjectMetadataError
from .fs_utils import output_directory_lock
from .image_validation import (
    MIB, SIZE_THRESHOLDS, finding_exit_code, parse_size_threshold, validate_ignores, validate_image,
)
from .listener_record import check_record_destination, read_listener_record, write_listener_record
from .tags import GitTagError
from .release_notes import DEFAULT_RELEASE_NOTES_LABEL, ReleaseNotesError
from .scanning import GRYPE_VERSION
from .devloop import (
    DevLoopError,
    TILT_PLACEHOLDER_TAG,
    single_platform,
    skaffold_request,
    tilt_content_tag,
    tilt_expected_reference,
    write_reference,
)

class _BuildArgumentLogFilter(logging.Filter):
    def __init__(self, config):
        super().__init__()
        self.config = config

    def filter(self, record):
        record.msg = self.config.redact(record.getMessage())
        record.args = ()
        return True

def _exit_with_message(parser, message, status=None, *, suppress_context):
    try:
        if status is None:
            parser.error(message)
        else:
            parser.exit(status, message)
    except SystemExit as error:
        if suppress_context:
            raise error from None
        raise

def _metadata_argument(value: str) -> tuple[str, str]:
    key, separator, item = value.partition("=")
    if not separator or not key.strip():
        raise argparse.ArgumentTypeError("expected KEY=VALUE with a non-empty key")
    return key, item

def _add_size_threshold_arguments(parser, suffix=""):
    for name in SIZE_THRESHOLDS:
        subject = "total stored image" if name == "max_image_size_mb" else "largest stored layer"
        parser.add_argument(
            "--" + name.replace("_", "-"), metavar="MIB",
            help=f"Warn when the {subject} size exceeds MIB mebibytes{suffix}",
        )

def _size_thresholds(parser, args):
    """Parse explicitly supplied CLI thresholds."""
    thresholds = {}
    for name in SIZE_THRESHOLDS:
        value = getattr(args, name, None)
        if value is not None:
            try:
                thresholds[name] = parse_size_threshold(value, "--" + name.replace("_", "-"))
            except ValueError as exc:
                parser.error(str(exc))
    return thresholds

def _mib(size):
    return f"{size} bytes ({size / MIB:.2f} MiB)"

def _terminal_text(value):
    """Escape untrusted text containing control or other non-printable characters."""
    return value if value.isprintable() else json.dumps(value, ensure_ascii=True)[1:-1]

def _print_size(size):
    largest = size["largest_layer"]
    layers = "no layers" if largest is None else (
        f"largest layer {_mib(largest['bytes'])}, {_terminal_text(largest['media_type'])}"
    )
    print(f"Stored image size: {_mib(size['image_bytes'])} "
          f"(config and {len(size['layers'])} layer descriptor(s); {layers}).")
    contributions = size["contributions"]
    if contributions["status"] == "determined":
        print(f"Contributions: base {_mib(contributions['base_bytes'])}; application/dependency "
              f"{_mib(contributions['application_bytes'])}; config {_mib(size['config_bytes'])}.")
    else:
        print("Contributions: base versus application/dependency unknown (the layout does not "
              f"record layer origin); config {_mib(size['config_bytes'])}.")
    print(f"Note: {size['note']}")

def _print_listener_record(section):
    if section["status"] != "matched":
        print(f"Listener record: {section['status']}; no claim was used. {section['reason']}")
    elif section["applied"]:
        print("Listener record: matched; its claim was compared with the exposed ports "
              "(advisory, not an observed bind).")
    else:
        print("Listener record: matched; no claim was applied (advisory, not an observed bind).")

def _image_validation(
    output, tag, platform, ignores, format_, fail_on, expected_digest=None,
    thresholds=None, base_layer_count=None, redact=str, base_exposed_ports=None,
    listener_record=None,
):
    try:
        report=validate_image(
            output, tag=tag, platform=platform, ignores=ignores, thresholds=thresholds,
            expected_digest=expected_digest, base_layer_count=base_layer_count,
            base_exposed_ports=base_exposed_ports, redact=redact, listener_record=listener_record,
        )
    except (OSError, ValueError) as exc:
        print(f"error: {redact(str(exc))}", file=sys.stderr)
        return 2
    if format_ == "json":
        print(json.dumps(report, sort_keys=True))
    else:
        for finding in report["findings"]:
            print(f"{finding['severity']}: {finding['rule_id']}: {finding['message']}")
            print(f"  remediation: {finding['remediation']}")
        if not report["findings"]:
            print("No image validation findings.")
        _print_size(report["size"])
        print("Base image provenance: unknown (PCB002 is deferred).")
        if "listener_record" in report:
            _print_listener_record(report["listener_record"])
    return finding_exit_code(report, fail_on)

def _listener_record_destination(parser, cfg, value):
    option="--write-listener-record"
    if value == "":
        parser.error(f"{option} must not be empty.")
    if cfg.dry_run:
        parser.error(f"{option} cannot be used with --dry-run.")
    if cfg.python_versions:
        parser.error(f"{option} is not supported for Python version matrices.")
    path=Path(value)
    resolved=path.resolve()
    output=Path(cfg.output_dir).resolve()
    if resolved == output or output in resolved.parents:
        parser.error(f"{option} must be outside the output directory.")
    context=Path(cfg.context_dir).resolve()
    discovered_inputs=("pyproject.toml", "Pipfile", "setup.cfg", DEFAULT_REQUIREMENTS_FILE,
                       *LOCKFILE_KINDS, *CONDA_FILES)
    if (
        any(resolved == context / name for name in discovered_inputs)
        or any(resolved == (context / name).resolve() for name in (cfg.requirements_file, cfg.lockfile) if name)
    ):
        parser.error(f"{option} must not be a project metadata or dependency input path.")
    if resolved.is_dir():
        parser.error(f"{option} must name a file, not a directory.")
    if not resolved.parent.is_dir():
        parser.error(f"{option} must be in an existing directory.")
    # An explicit report may lie outside the output directory; the scan writes it during the build.
    if cfg.scan and cfg.scan_report and resolved == Path(cfg.scan_report).resolve():
        parser.error(f"{option} must not be the scan report path.")
    try:
        check_record_destination(path)
    except (OSError, ValueError) as exc:
        parser.error(f"{option}: {cfg.redact(str(exc))}")
    return path


STAGE_REPORT_NAME = "stage-report.json"
_XATTR_PREFIXES = ("SCHILY.xattr.", "LIBARCHIVE.xattr.")


def _render_stage_section(section, indent):
    for stage in section["stages"]:
        print(
            f"{indent}stage {_terminal_text(stage['name'])} "
            f"({stage['status']}, {_terminal_text(stage['platform'])})",
            file=sys.stderr,
        )
        print(
            f"{indent}  base: {_terminal_text(stage['base'])}",
            file=sys.stderr,
        )
        print(
            f"{indent}  resolved digest: "
            + (stage["resolvedDigest"] or "not reached"),
            file=sys.stderr,
        )
        for item in stage["copyFrom"]:
            print(
                f"{indent}  copy_from[{item['index']}]: {item['status']} "
                f"{_terminal_text(item['src'])} -> {_terminal_text(item['dest'])}",
                file=sys.stderr,
            )
            if item["nearestPaths"]:
                print(f"{indent}    nearest existing paths:", file=sys.stderr)
                for path in item["nearestPaths"]:
                    print(f"{indent}      {_terminal_text(path)}", file=sys.stderr)
    final = section["finalImage"]
    print(f"{indent}final image: {final['status']}", file=sys.stderr)
    for platform in final["platforms"]:
        digest = platform["digest"] or "not reached"
        print(
            f"{indent}  {platform['platform']}: {platform['status']} ({digest})",
            file=sys.stderr,
        )


def _write_stage_report(debug_dir, report):
    """Atomically replace ``stage-report.json``; an existing symlink is replaced, never followed."""
    import stat
    import tempfile

    directory = Path(debug_dir)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / STAGE_REPORT_NAME
    try:
        existing = os.lstat(destination)
    except FileNotFoundError:
        pass
    else:
        if not (stat.S_ISREG(existing.st_mode) or stat.S_ISLNK(existing.st_mode)):
            raise OSError(
                f"{destination} exists and is not a regular file or symlink"
            )
    fd, temporary = tempfile.mkstemp(
        dir=directory, prefix=f".{STAGE_REPORT_NAME}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, destination)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return destination


def _render_stage_diagnostics(builder, debug_dir):
    diagnostics = getattr(builder, "stage_diagnostics", None)
    if diagnostics is None or not diagnostics.should_report():
        return
    report = diagnostics.to_dict()
    print(
        "Stage diagnostics: "
        + ("build failed" if report["status"] == "failed" else "build succeeded"),
        file=sys.stderr,
    )
    failure = report["failure"]
    if failure:
        print(
            f"  failure: {_terminal_text(failure['type'])}: "
            f"{_terminal_text(failure['message'])}",
            file=sys.stderr,
        )
    if "variants" in report:
        for variant in report["variants"]:
            print(
                f"  python {_terminal_text(variant['python'])}: {variant['status']}",
                file=sys.stderr,
            )
            if variant["failure"]:
                print(
                    f"    failure: {_terminal_text(variant['failure']['type'])}: "
                    f"{_terminal_text(variant['failure']['message'])}",
                    file=sys.stderr,
                )
            _render_stage_section(variant, "    ")
    else:
        _render_stage_section(report, "  ")

    if debug_dir is not None:
        try:
            destination = _write_stage_report(debug_dir, report)
        except OSError as exc:
            print(
                "warning: could not write stage diagnostics report: "
                f"{_terminal_text(str(exc))}",
                file=sys.stderr,
            )
        else:
            print(
                f"  JSON report: {_terminal_text(str(destination))}",
                file=sys.stderr,
            )

    if sys.stdin.isatty() and sys.stdout.isatty():
        _browse_stage_diagnostics(diagnostics)


def _diagnostic_metadata(entry, path=None):
    """Allowlisted entry metadata; xattr values and digests are never exposed."""
    data = {
        "path": getattr(entry, "path", None) or path or "",
        "type": entry.kind,
    }
    if entry.mode is not None:
        data.update(mode=f"{entry.mode:04o}", uid=entry.uid, gid=entry.gid)
    data["size"] = entry.size
    if entry.link:
        data["linkTarget"] = entry.link
    layer = getattr(entry, "layer", None)
    if layer is not None:
        data["layer"] = layer
    xattr_names = sorted(
        next(
            (key[len(prefix):] for prefix in _XATTR_PREFIXES if key.startswith(prefix)),
            key,
        )
        for key, _value in getattr(entry, "xattrs", ())
    )
    if xattr_names:
        data["xattrNames"] = xattr_names
    return data


def _list_diagnostic_view(view, path):
    if hasattr(view, "list"):
        return [(_diagnostic_metadata(entry)["path"], entry) for entry in view.list(path)]
    normalized = path.strip("/")
    node = view.lookup(normalized)
    if node is None:
        raise ValueError(f"path /{normalized} is missing")
    if node.entry.kind != "dir":
        raise ValueError(f"path /{normalized} is not a directory")
    return [
        ("/" + child_path, entry)
        for child_path, entry in view.walk(node, normalized)
        if child_path.count("/") == normalized.count("/") + bool(normalized)
    ]


def _stat_diagnostic_view(view, path):
    if hasattr(view, "stat"):
        entry = view.stat(path)
        if entry is None:
            raise ValueError(f"path {path} is missing")
        return entry
    normalized = path.strip("/")
    node = view.root if not normalized else view.lookup(normalized)
    if node is None:
        raise ValueError(f"path {path} is missing")
    return node.entry


def _find_diagnostic_view(view, pattern):
    if hasattr(view, "glob"):
        return [(entry.path, entry) for entry in view.glob(pattern)]
    import fnmatch

    normalized = pattern.strip("/")
    return [
        ("/" + path, entry)
        for path, entry in view.walk()
        if fnmatch.fnmatchcase(path, normalized)
    ]


def _browse_stage_diagnostics(diagnostics):
    targets = diagnostics.browser_targets()
    current = None
    print(
        "Stage browser (metadata only). Commands: stages, use NAME|final, "
        "ls [PATH], stat PATH, find GLOB, help, exit."
    )
    while True:
        try:
            print("stage> ", end="", flush=True)
            line = sys.stdin.readline()
            if line == "":
                return
            words = line.strip().split(maxsplit=1)
            if not words:
                continue
            command, argument = words[0], words[1].strip() if len(words) == 2 else ""
            if command == "exit":
                return
            if command == "help":
                print(
                    "stages; use NAME|final; ls [PATH]; stat PATH; "
                    "find GLOB; help; exit. Python matrix views are named "
                    "pyVERSION/NAME and pyVERSION/final. File contents are unavailable."
                )
            elif command == "stages":
                finals = {}
                for name, platform, digest, view in targets:
                    if name.rpartition("/")[2] == diagnostics.FINAL:
                        finals[name] = finals.get(name, False) or view is not None
                        continue
                    print(
                        f"{_terminal_text(name)} {_terminal_text(platform)} "
                        f"{digest or 'not reached'}"
                    )
                for name, reached in finals.items():
                    print(_terminal_text(name) + ("" if reached else " (not reached)"))
            elif command == "use":
                matches = [view for name, _p, _d, view in targets if name == argument]
                available = [view for view in matches if view is not None]
                if available:
                    current = available[-1]
                    if argument.rpartition("/")[2] == diagnostics.FINAL:
                        print(f"selected {_terminal_text(argument)}")
                    else:
                        print(f"selected stage {_terminal_text(argument)}")
                elif matches:
                    print(f"{_terminal_text(argument)} is not reached")
                else:
                    print(f"unknown stage {_terminal_text(argument)!r}")
            elif command in ("ls", "stat", "find"):
                if current is None:
                    print("select a stage with 'use NAME' or 'use final' first")
                    continue
                try:
                    if command == "ls":
                        for path, entry in _list_diagnostic_view(
                            current, argument or "/"
                        ):
                            metadata = _diagnostic_metadata(entry, path)
                            marker = "/" if metadata["type"] == "dir" else ""
                            print(f"{_terminal_text(path)}{marker}")
                    elif command == "stat":
                        if not argument:
                            print("usage: stat PATH")
                            continue
                        print(json.dumps(
                            _diagnostic_metadata(
                                _stat_diagnostic_view(current, argument), argument
                            ),
                            sort_keys=True,
                        ))
                    else:
                        if not argument:
                            print("usage: find GLOB")
                            continue
                        for path, _entry in _find_diagnostic_view(current, argument):
                            print(_terminal_text(path))
                except (TypeError, ValueError) as exc:
                    print(f"error: {_terminal_text(str(exc))}")
            else:
                print("unknown command; use 'help'")
        except KeyboardInterrupt:
            raise SystemExit(130) from None

def _declared_argument_redactor(declarations):
    """Redact declared build-argument values, even when the declarations are invalid."""
    values=_declared_default_values({"build_args": declarations})
    return lambda message: redact_values(message, values)

def _validate_image_command(parser, args):
    for option in ("output", "tag", "platform", "config", "listener_record"):
        if getattr(args, option) == "":
            parser.error(f"--{option.replace('_', '-')} must not be empty.")
    ignores=list(args.ignore or [])
    file_validate=_size_thresholds(parser, args)
    redact=str
    if args.config is not None:
        try:
            table, config=load_explicit_file_config(
                Path(args.config), threshold_overrides=file_validate
            )
            redact=_declared_argument_redactor(config.get("build_args"))
            if file_validate:
                _merge_validate_overrides(config, file_validate)
            _validate_config(config, table)
            file_validate=config.get("validate", {})
            ignores=[*file_validate.get("ignore", []), *ignores]
        except (OSError, ValueError) as exc:
            print(f"error: {redact(str(exc))}", file=sys.stderr)
            raise SystemExit(2)
    try:
        validate_ignores(ignores)
    except ValueError as exc:
        parser.error(redact(str(exc)))
    listener_record=None
    if args.listener_record is not None:
        try:
            listener_record=read_listener_record(Path(args.listener_record))
        except OSError as exc:
            print(f"error: could not read listener record: {redact(str(exc))}", file=sys.stderr)
            raise SystemExit(2)
    thresholds={name: file_validate.get(name) for name in SIZE_THRESHOLDS}
    code=_image_validation(
        Path(args.output), args.tag, args.platform, ignores, args.format, args.fail_on,
        thresholds=thresholds, redact=redact,
        listener_record=listener_record,
    )
    if code:
        raise SystemExit(code)

INIT_TEMPLATE_OPTIONS = ("tag", "base_image", "context_dir", "app", "port", "platform", "include_deps")

def _structure_test_command(parser, args):
    from .blob_store import BlobIntegrityError
    from .layer_inspect import LayerInspectionError
    from .structure_tests import exit_code, load_config, load_image, render_text, run_tests
    for option in ("output", "tag", "platform"):
        if getattr(args, option) == "":
            parser.error(f"--{option} must not be empty.")
    if any(path == "" for path in args.configs):
        parser.error("--config must not be empty.")
    try:
        tests=[test for path in args.configs for test in load_config(Path(path))]
        report=run_tests(tests, load_image(Path(args.output), args.tag, args.platform))
    except (OSError, ValueError, LayerInspectionError, BlobIntegrityError) as exc:
        print(f"error: {_terminal_text(str(exc))}", file=sys.stderr)
        raise SystemExit(2)
    print(json.dumps(report, sort_keys=True) if args.format=="json" else render_text(report))
    code=exit_code(report)
    if code:
        raise SystemExit(code)

def _init_command(parser, args):
    from .init_config import DEFAULT_OUTPUT, TEMPLATES, run_template, run_wizard
    given=[name for name in (*INIT_TEMPLATE_OPTIONS, "output") if getattr(args, name) is not None]
    if args.list_templates:
        if given or args.force:
            parser.error("--list-templates takes no other options.")
        for name, spec in TEMPLATES.items():
            print(f"{name}: {spec['description']}")
        return
    if args.interactive:
        if given or args.force:
            parser.error("--interactive asks for every setting; do not combine it with other options.")
        raise SystemExit(run_wizard())
    options={name: getattr(args, name) for name in INIT_TEMPLATE_OPTIONS if getattr(args, name) is not None}
    raise SystemExit(run_template(args.template, args.output if args.output is not None else DEFAULT_OUTPUT, args.force, options))

def _tolerate_unencodable_output():
    # Redirected output on Windows defaults to a legacy code page that cannot encode status symbols.
    # Escape rather than replace so paths and other values stay lossless in diagnostics.
    for stream in (sys.stdout, sys.stderr):
        encoding=getattr(stream,"encoding",None)
        reconfigure=getattr(stream,"reconfigure",None)
        if not encoding or reconfigure is None: continue
        try: "\u2713".encode(encoding)
        except (UnicodeEncodeError, LookupError): reconfigure(errors="backslashreplace")

def _run_registry(parser, args):
    from .blob_store import BlobIntegrityError
    from .registry_cleanup import RegistryConfirmationError, run_delete, run_prune
    from .registry_client import RegistryRequestError
    if args.username and not (args.password or os.getenv('REGISTRY_PASSWORD')):
        parser.error("--username requires --password or REGISTRY_PASSWORD.")
    if args.username and not args.password:
        args.password=os.getenv('REGISTRY_PASSWORD')
    if args.registry_cmd=="prune" and args.keep<1:
        parser.error("--keep must be at least 1.")
    if args.registry_cmd=="prune" and args.page_size is not None and args.page_size<1:
        parser.error("--page-size must be at least 1.")
    try:
        return run_delete(args) if args.registry_cmd=="delete" else run_prune(args)
    except ValueError as exc:
        parser.error(str(exc))
    except (RegistryRequestError, RegistryConfirmationError, BlobIntegrityError) as exc:
        print(f"Error: {exc}",file=sys.stderr)
        return 1

def _registry_mirror_overrides(parser, entries):
    if not entries:
        return None
    mirrors={}
    for entry in entries:
        upstream,separator,mirror=entry.partition("=")
        if not separator or not upstream or not mirror or "=" in mirror:
            parser.error(f"Invalid --registry-mirror {entry!r}: expected UPSTREAM=MIRROR, e.g. docker.io=mirror.example.com.")
        mirrors.setdefault(upstream,[]).append(mirror)
    return mirrors

def _add_build_options(b,*,tagging=True,context=True,push=True,platform=True,validation=False,preview=False):
    if not validation:
        b.add_argument("--config","-c",help="Path to pycontainer.toml config file")
    b.add_argument("--build-arg",action="append",default=[],metavar="KEY=VALUE",help="Override a declared build argument (repeatable; last wins; not a secret; also used by file-rules conditions)")
    if tagging:
        b.add_argument("--tag",action="append",help="Image tag (repeatable; the first is the primary tag)")
        if not preview:
            b.add_argument("--semver-tags",action="store_true",default=None,help="Also tag the minor and major versions (v1.2.3 -> v1.2, v1)")
            b.add_argument("--latest",dest="latest_tag",action="store_true",default=None,help="Also tag the image as latest")
            b.add_argument("--tag-from-git",action="store_true",default=None,help="Use the exact Git tag on HEAD as the primary image tag")
            b.add_argument("--git-fallback",choices=("sha",),help="Use sha-<12 chars> if HEAD has no exact Git tag")
            b.add_argument("--allow-dirty",action="store_true",default=None,help="Allow Git-derived tags with a dirty worktree")
    b.add_argument("--base-image",help="Base image to layer on: a registry reference, oci:<path>[:<ref>|@sha256:<digest>], or docker-archive:<path>[:<repo-tag>] (auto-detected from requires-python if not specified)")
    if context:
        b.add_argument("--context",dest="context_dir")
    if push:
        b.add_argument("--push",action="store_true",help="Push image to registry after build")
        b.add_argument("--registry",help="Override registry from tag (e.g., ghcr.io/user/repo:v1)")
        b.add_argument("--sign",action=argparse.BooleanOptionalAction,default=None,help="Sign the registry-published image before moving tags (requires --push)")
        b.add_argument("--sign-provider",choices=SIGNING_PROVIDERS,help="Signing provider: cosign or notation")
        b.add_argument("--sign-key",help="Cosign key reference or configured Notation key name")
        b.add_argument("--sign-plugin",help="Notation signing plugin name")
        b.add_argument("--sign-key-id",help="Notation plugin key identifier")
        b.add_argument("--sign-timestamp-url",help="Notation timestamp authority URL (without credentials)")
        b.add_argument("--sign-timestamp-root-cert",help="Notation timestamp authority root certificate path")
        b.add_argument("--sign-signature-format",choices=NOTATION_SIGNATURE_FORMATS,help="Notation signature envelope format")
        b.add_argument("--sign-verify-key",help="Cosign public key reference used to verify a key-signed image before tagging")
        b.add_argument("--sign-certificate-identity",help="Expected Cosign keyless certificate identity, verified before tagging")
        b.add_argument("--sign-certificate-oidc-issuer",help="Expected Cosign keyless OIDC issuer, verified before tagging")
        b.add_argument("--attest-provenance",action="store_true",default=None,help="Attach and verify a cosign provenance attestation before moving tags (requires --sign --push)")
        b.add_argument("--provenance-verify-key",help="Cosign public key used to verify the provenance attestation (defaults to --sign-verify-key)")
        b.add_argument("--provenance-certificate-identity",help="Expected keyless signer identity for provenance verification")
        b.add_argument("--provenance-certificate-oidc-issuer",help="Expected keyless OIDC issuer for provenance verification")
        b.add_argument("--username",help="Registry username (or use REGISTRY_USERNAME env var)")
        b.add_argument("--password",help="Registry password/token (or use env vars)")
    if not preview:
        b.add_argument("--provenance",action=argparse.BooleanOptionalAction,default=None,help="Write an unsigned SLSA provenance statement (dist/image/provenance.intoto.json)")
        b.add_argument("--provenance-require-complete",action="store_true",default=None,help="Fail before writing tags if any provenance evidence is unavailable")
    b.add_argument("--insecure-registry",dest="insecure_registries",action="append",metavar="HOST[:PORT]",help="Use plain HTTP for this exact registry host[:port] (repeatable; unsafe outside trusted networks)")
    b.add_argument("--registry-ca-file",metavar="PATH",help="Trust an additional PEM CA bundle for registry HTTPS (verification stays enabled)")
    b.add_argument("--registry-mirror",dest="registry_mirrors",action="append",metavar="UPSTREAM=MIRROR",help="Pull base images from UPSTREAM through MIRROR host[:port] first (repeatable, tried in order; pushes never use mirrors)")
    b.add_argument("--include",dest="include_paths",action="append",help="Include a context-root-relative file or directory (repeatable)")
    b.add_argument("--exclude",dest="exclude_paths",action="append",help="Exclude a context-root-relative path or glob (repeatable)")
    b.add_argument("--no-default-excludes",dest="exclude_defaults",action="store_false",default=None,help="Include normally excluded generated, test, virtualenv, and VCS paths")
    if not validation and not preview:
        b.add_argument("--no-progress",action="store_true",help="Suppress progress output")
    b.add_argument("--no-cache",dest="use_cache",action="store_false",default=None,help="Plan without local cache or remote imports" if preview else "Disable local cache and remote imports (exports remain enabled)")
    b.add_argument("--cache-dir",help="Custom cache directory (default: ~/.pycontainer/cache)")
    if not preview:
        b.add_argument("--cache-from",help="Import the app layer from a registry cache: type=registry,ref=REGISTRY/REPOSITORY")
        b.add_argument("--cache-to",help="Export the app layer to a registry cache: type=registry,ref=REGISTRY/REPOSITORY")
    if not validation and not preview:
        history_options=b.add_mutually_exclusive_group()
        history_options.add_argument("--record-history",dest="record_history",action="store_true",default=None,help="Record private local build timing history")
        history_options.add_argument("--no-record-history",dest="record_history",action="store_false",default=None,help="Disable local build history")
        b.add_argument("--history-dir",help="Local history directory (default: ~/.pycontainer/history; does not enable recording)")
    b.add_argument(
        "--include-deps",
        action="store_true",
        default=None,
        help="Stage target-compatible dependencies from a lockfile, requirements file, or venv",
    )
    b.add_argument("--requirements",dest="requirements_file",help="Requirements file for dependency layer (takes precedence over auto-detected lockfiles and venvs)")
    b.add_argument("--lockfile",help="poetry.lock, Pipfile.lock, pdm.lock or uv.lock to stage dependencies from")
    b.add_argument("--no-lockfile",dest="use_lockfile",action="store_false",default=None,help="Ignore auto-detected lockfiles")
    b.add_argument("--dependency-layer-strategy",choices=DEPENDENCY_LAYER_STRATEGIES,help="Dependency grouping strategy (default: single)")
    b.add_argument("--stable-dependency",dest="stable_dependencies",action="append",help="Assign a distribution to the stable group (repeatable)")
    b.add_argument("--frequent-dependency",dest="frequent_dependencies",action="append",help="Assign a distribution to the frequent group (repeatable)")
    b.add_argument("--dependency-history-ref",help="Git commit/ref for history-based dependency grouping (default: HEAD)")
    extra_options=b.add_mutually_exclusive_group()
    extra_options.add_argument("--extra",dest="root_extras",action="append",default=None,metavar="NAME",help="Stage a root project extra from uv.lock (repeatable; replaces [build].root_extras)")
    extra_options.add_argument("--no-extras",dest="root_extras",action="store_const",const=[],help="Clear [build].root_extras")
    b.add_argument("--strip-type-stubs",action="store_true",default=None,help="Remove .pyi files and stub-only distributions (types-*, *-stubs) from the dependency layer")
    if not validation and not preview:
        b.add_argument("--verbose","-v",action="store_true",default=None,help="Verbose output with detailed logging")
    if push:
        b.add_argument("--dry-run",action="store_true",default=None,help="Show build plan without building")
        b.add_argument("--python-version",help="Comma-separated CPython minors, each built in a separate pyX.Y layout")
        b.add_argument("--default-python-version",help="Matrix version receiving unsuffixed aliases (default: first requested version)")
        b.add_argument("--output",dest="output_dir",help="OCI output directory (matrix layouts use pyX.Y subdirectories)")
    if platform:
        b.add_argument("--platform",help="Target platform (e.g., linux/amd64), or a comma-separated list of linux/amd64, linux/arm64 and linux/arm/v7 to build an OCI image index")
    b.add_argument("--no-reproducible",dest="reproducible",action="store_false",default=None,help="Disable reproducible builds")
    if not preview:
        b.add_argument(
            "--sbom",
            dest="generate_sbom",
            nargs="?",
            const="spdx",
            choices=SBOM_FORMATS,
            default=None,
            help="Generate an SBOM (default format: spdx; formats: spdx, cyclonedx)",
        )
        b.add_argument("--system-package",dest="system_packages",action="append",help="Declare a system package the base image must provide, e.g. libpq5 (repeatable); verified, not installed")
        b.add_argument("--no-detect-system-packages",dest="detect_system_packages",action="store_false",default=None,help="Disable inferring system packages from Python dependencies")
    b.add_argument("--squash",action="store_true",default=None,help="Flatten builder-created dependency and application layers into one layer (base layers are unchanged; loses layer-level cache reuse)")
    if not preview:
        b.add_argument("--analyze-layers",action="store_true",default=None,help="Report per-platform layer sizes, repeated content and squash savings to layer-analysis.json")
    b.add_argument("--label",dest="labels",action="append",type=_metadata_argument,metavar="KEY=VALUE",help="Set an image-config label (repeatable)")
    if not preview:
        b.add_argument("--manifest-annotation",dest="manifest_annotations",action="append",type=_metadata_argument,metavar="KEY=VALUE",help="Set an image-manifest annotation (repeatable)")
        b.add_argument("--index-annotation",dest="index_annotations",action="append",type=_metadata_argument,metavar="KEY=VALUE",help="Set a local image-index annotation (repeatable)")
    b.add_argument("--release-notes",dest="release_notes_file",metavar="FILE",help="Embed a UTF-8 release notes file (max 8 KiB after LF normalization) as an image label; relative to the build context")
    b.add_argument("--release-notes-label",dest="release_notes_label",metavar="KEY",help=f"Label key for --release-notes (default: {DEFAULT_RELEASE_NOTES_LABEL})")
    if not preview:
        b.add_argument("--scan",action="store_true",default=None,help=f"Gate the generated image using optional Grype {GRYPE_VERSION} (experimental)")
        b.add_argument("--scan-executable",help="Grype executable path or name")
        b.add_argument("--scan-threshold",choices=SCAN_SEVERITIES,help="Fail at this severity or higher (default: high)")
        b.add_argument("--scan-unknown",choices=("fail","ignore"),help="Unknown severity policy (default: fail)")
        b.add_argument("--scan-report-format",choices=("json","sarif"),help="Report format (default: json)")
        b.add_argument("--scan-report",help="Report destination (default: output directory)")
        b.add_argument("--scan-offline",action="store_true",default=None,help="Use an imported database without updates; freshness still enforced")
        b.add_argument("--scan-db-dir",help="Grype database cache (default: ~/.pycontainer/grype-db)")
        b.add_argument("--scan-db-max-age-hours",type=int,help="Maximum database build age (default: 120 hours)")
    b.add_argument("--stop-signal",help="OCI StopSignal, e.g. SIGTERM or SIGRTMIN+3 (overrides the base image value)")
    b.add_argument("--volume",dest="volumes",action="append",help="Declare an absolute container path as an OCI volume (repeatable; merged with base volumes; metadata only, no mount is created)")
    b.add_argument("--image-user",dest="user",metavar="USER[:GROUP]",help="OCI image User: user, uid, user:group, uid:gid, uid:group or user:gid; an empty value inherits the base image User (metadata only; names resolve in the target image at run time)")

REMOVED_PDM_OPTION = "--allow-pdm-filename-only"

def _option_strings(parser):
    for action in parser._actions:
        yield from action.option_strings
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _option_strings(child)

def _is_removed_pdm_option(name, parser):
    """Match the removed option or an abbreviation argparse would have resolved to it."""
    if not name.startswith("--") or not REMOVED_PDM_OPTION.startswith(name):
        return False
    return name == REMOVED_PDM_OPTION or not any(
        option.startswith(name) for option in _option_strings(parser)
    )

def main():
    _tolerate_unencodable_output()
    parser=argparse.ArgumentParser()
    sub=parser.add_subparsers(dest="cmd",required=True)
    b=sub.add_parser("build",help="Build an OCI image layout")
    _add_build_options(b)
    b.add_argument("--validate",action="store_true",help="Validate the image after building and before pushing")
    b.add_argument("--ignore",action="append",metavar="RULE",help="Ignore an image validation rule (requires --validate; repeatable)")
    _add_size_threshold_arguments(b, " (requires --validate)")
    b.add_argument(
        "--write-listener-record",metavar="PATH",
        help="Write a digest-bound advisory listener claim record to PATH (outside the output directory)",
    )
    b.add_argument(
        "--debug-stages",
        nargs="?",
        const="on-failure",
        choices=("on-failure", "always"),
        help="Inspect copy-only stages after a failure (default when bare) or every build",
    )
    b.add_argument(
        "--debug-dir",
        metavar="PATH",
        help="Write stage diagnostics JSON to PATH/stage-report.json (requires --debug-stages)",
    )
    # --- validate subcommand ---
    val=sub.add_parser("validate",help="Validate configuration or an OCI image offline")
    val_sub=val.add_subparsers(dest="validate_cmd",metavar="{config,image}",required=True)
    vc=val_sub.add_parser(
        "config",
        help="Validate the effective build configuration offline",
        description="Resolve defaults, configuration files and CLI overrides exactly as 'build' does, "
        "without building, pulling, pushing or touching the cache. Exit 0 when valid, 2 otherwise.",
    )
    vc.add_argument("paths",nargs="*",metavar="PATH",help="Configuration files to validate (default: build defaults)")
    vc.add_argument("--config","-c",dest="config_paths",action="append",metavar="PATH",help="Validate a single configuration file")
    _add_build_options(vc,push=False,validation=True)
    vc.set_defaults(config=None,record_history=None,history_dir=None,verbose=None)
    vi=val_sub.add_parser(
        "image",
        help="Verify and lint an existing OCI image layout offline",
        description="Verify reachable OCI blobs, then lint the selected image. Exit 0 below the "
        "failure threshold, 1 for findings, and 2 for usage, layout or integrity errors.",
    )
    vi.add_argument("--output",default="dist/image",help="OCI layout directory (default: dist/image)")
    vi.add_argument("--tag",help="Select the OCI reference name")
    vi.add_argument("--platform",help="Select the image platform (os/arch[/variant])")
    vi.add_argument("--format",choices=("text","json"),default="text",help="Output format (default: text)")
    vi.add_argument("--fail-on",choices=("warning","error"),default="warning",help="Minimum failing severity (default: warning)")
    vi.add_argument("--config","-c",help="Read validation ignores from a configuration file")
    vi.add_argument("--ignore",action="append",metavar="RULE",help="Ignore a rule ID (repeatable; extends config ignores)")
    vi.add_argument(
        "--listener-record",metavar="PATH",
        help="Compare a listener record written by 'build --write-listener-record' (advisory claim)",
    )
    _add_size_threshold_arguments(vi, " (overrides the config value)")
    # --- end validate subcommand ---
    tst=sub.add_parser(
        "test",
        help="Run offline container structure tests against an OCI image layout",
        description="Verify reachable OCI blobs, then run container-structure-test schemaVersion 2.0.0 "
        "metadata, file existence and file content tests offline. Exit 0 when all tests pass, 1 when "
        "any test fails, and 2 for usage, config, layout or integrity errors.",
    )
    tst.add_argument("--config",dest="configs",action="append",required=True,metavar="PATH",help="Structure-test config (.json, .yaml or .yml; repeatable)")
    tst.add_argument("--output",default="dist/image",help="OCI layout directory (default: dist/image)")
    tst.add_argument("--tag",help="Select the OCI reference name")
    tst.add_argument("--platform",help="Select the image platform (os/arch[/variant])")
    tst.add_argument("--format",choices=("text","json"),default="text",help="Output format (default: text)")
    sk=sub.add_parser("skaffold-build",help="Build and push for a Skaffold custom buildCommand (reads IMAGE, BUILD_CONTEXT, PUSH_IMAGE, PLATFORMS)")
    _add_build_options(sk,tagging=False,context=False,push=False,platform=False)
    ti=sub.add_parser("tilt-build",help="Build and push for a Tilt custom_build with skips_local_docker=True (reads EXPECTED_REF)")
    _add_build_options(ti,tagging=False,push=False)
    ti.add_argument("--image",help="Registry-qualified repository to push when EXPECTED_REF is unset (outputs_image_ref_to mode)")
    ti.add_argument("--output-ref",help="Write the pushed image reference to this file (Tilt outputs_image_ref_to)")
    # --- import subcommand (Dockerfile migration) ---
    imp=sub.add_parser("import",help="Convert a Dockerfile to [tool.pycontainer] settings")
    imp.add_argument("dockerfile",help="Path to the Dockerfile")
    imp.add_argument("--output","-o",help="Write settings to this pyproject.toml (default: print to stdout)")
    imp.add_argument("--force",action="store_true",help="Merge into an existing output file")
    imp.add_argument("--build-arg",action="append",default=[],metavar="KEY=VALUE",help="Value for a Dockerfile ARG (repeatable)")
    imp.add_argument("--shell",metavar="JSON",help='Shell for shell-form CMD/ENTRYPOINT conversion as a JSON array, e.g. \'["/bin/bash", "-c"]\' (default: ["/bin/sh", "-c"]); a later Dockerfile SHELL still applies')
    imp.add_argument("--format",choices=("text","toml"),default="text",help="text (default): report and snippet; toml: TOML on stdout unless --output, report on stderr")
    imp.add_argument("--diagnostics-json",metavar="PATH",help="Write a separate versioned JSON import diagnostics report")
    imp.add_argument("--strict",action="store_true",help="Fail on import warnings before writing or emitting configuration (exit 3)")
    # --- end import subcommand ---
    ins=sub.add_parser("inspect",help="Inspect the layers of a local OCI layout or docker-save archive")
    ins.add_argument("image",help="oci:<dir>[:<ref>|@sha256:<digest>], docker-archive:<file>[:<tag>], or an OCI layout directory such as dist/image")
    ins.add_argument("--platform",help="Select a platform from a multi-platform index or verify an image's platform (os/arch[/variant])")
    ins.add_argument("--files",action="store_true",help="List the entries of every layer")
    ins.add_argument("--layer",dest="layers",type=int,action="append",help="List the entries of this 1-based layer (repeatable)")
    ins.add_argument("--diff",nargs=2,type=int,metavar=("FROM","TO"),help="Compare the filesystem after layer FROM (0 = empty) with the filesystem after layer TO")
    ins.add_argument("--json",action="store_true",help="Emit the report as JSON")
    pre=sub.add_parser("preview",help="Compare the planned build with an existing image without building it")
    pre.add_argument("--baseline",required=True,help="Image to compare with: oci:<dir>[:<ref>|@sha256:<digest>], docker-archive:<file>[:<tag>], an OCI layout directory (offline), or docker://<registry>/<repository>[:<tag>|@sha256:<digest>]")
    _add_build_options(pre,push=False,preview=True)
    pre.add_argument("--json",action="store_true",help="Emit the report as JSON")
    vp=sub.add_parser("verify-provenance",help="Verify a cosign SLSA provenance attestation for an image digest")
    vp.add_argument("image",help="Immutable image reference: registry/repository@sha256:<digest>")
    vp.add_argument("--key",help="Trusted cosign public key")
    vp.add_argument("--certificate-identity",help="Expected keyless signer identity")
    vp.add_argument("--certificate-oidc-issuer",help="Expected keyless OIDC issuer")
    vp.add_argument("--require-complete",action="store_true",help="Reject attestations that record incomplete evidence")
    # --- init subcommand (templates and interactive wizard) ---
    from .init_config import DEFAULT_OUTPUT, TEMPLATES
    ini=sub.add_parser(
        "init",
        help="Create a build configuration file from a template or an interactive wizard",
        description="Write a [build] configuration file offline. Existing files are never replaced "
        "without --force; the wizard never replaces files.",
    )
    mode=ini.add_mutually_exclusive_group(required=True)
    mode.add_argument("--template","-t",choices=tuple(TEMPLATES),help="Generate a configuration from a template")
    mode.add_argument("--interactive","-i",action="store_true",help="Answer prompts in a terminal (requires a TTY)")
    mode.add_argument("--list-templates",action="store_true",help="List the available templates")
    ini.add_argument("--output","-o",help=f"Relative output path (default: {DEFAULT_OUTPUT})")
    ini.add_argument("--force",action="store_true",help="Replace an existing output file (templates only)")
    ini.add_argument("--tag",help="Image tag (default: local/<context directory name>:latest)")
    ini.add_argument("--base-image",help="Base image (default: python:<requires-python>-slim)")
    ini.add_argument("--context",dest="context_dir",help="Build context directory (default: .)")
    ini.add_argument("--app",help="Application target: module:app for fastapi/flask, module for generic")
    ini.add_argument("--port",type=int,help="Exposed port (default: 8000 fastapi, 5000 flask, none generic)")
    ini.add_argument("--platform",help="Target platform, e.g. linux/amd64 or linux/arm64")
    ini.add_argument("--include-deps",action=argparse.BooleanOptionalAction,default=None,help="Stage dependencies (default: on for fastapi/flask)")
    # --- end init subcommand ---
    reg=sub.add_parser("registry",help="Delete or prune images in a registry")
    reg_sub=reg.add_subparsers(dest="registry_cmd",required=True)
    rd=reg_sub.add_parser("delete",help="Delete one manifest digest (removes every tag pointing to it)")
    rd.add_argument("reference",help="Image reference with an explicit tag or @sha256 digest")
    rp=reg_sub.add_parser("prune",help="Delete older semantic-version tags; dry run unless --execute")
    rp.add_argument("repository",help="Repository without a tag, e.g. ghcr.io/user/app")
    rp.add_argument("--keep",type=int,required=True,help="Number of highest semantic versions to keep (>= 1)")
    rp.add_argument("--match",default="*",help="Glob selecting tags to consider (default: *)")
    rp.add_argument("--protect",action="append",help="Glob of tags never pruned (repeatable)")
    rp.add_argument("--page-size",type=int,help="Tags requested per page (registry may cap it)")
    mode=rp.add_mutually_exclusive_group()
    mode.add_argument("--dry-run",action="store_true",help="Only print the plan (default)")
    mode.add_argument("--execute",action="store_true",help="Delete the planned digests after confirmation")
    for command in (rd, rp):
        command.add_argument("--yes",action="store_true",help="Confirm deletion without prompting")
        command.add_argument("--username",help="Registry username (or use REGISTRY_USERNAME env var)")
        command.add_argument("--password",help="Registry password/token (or use env vars)")
    rd.add_argument("--dry-run",action="store_true",help="Resolve and print the digest without deleting")
    history=sub.add_parser("history",help="Inspect or delete local build history")
    history_actions=history.add_subparsers(dest="history_action",required=True)
    for action in ("list", "clear"):
        command=history_actions.add_parser(action)
        command.add_argument("--history-dir",help="Local history directory (default: ~/.pycontainer/history)")
    gen=sub.add_parser("generate",help="Generate deployment artifacts for an existing image")
    targets=gen.add_subparsers(dest="target",required=True)
    kubernetes=targets.add_parser("kubernetes",help="Generate Kubernetes resources and a Helm chart")
    compose=targets.add_parser("compose",help="Generate a Docker Compose service")
    for target in (kubernetes,compose):
        target.add_argument("--image",required=True,help="Existing image reference (no credentials)")
        target.add_argument("--port",type=int,required=True,help="Container TCP port")
        target.add_argument("--name",default="app",help="Resource/service name (default: app)")
        target.add_argument("--output","-o",required=True,help="New output directory or file")
    kubernetes.add_argument("--service-port",type=int,help="Kubernetes Service port (default: container port)")
    compose.add_argument("--host-port",type=int,help="Compose loopback host port (default: container port)")
    for argument in sys.argv[1:]:
        if argument == "--":
            break
        if _is_removed_pdm_option(argument.split("=", 1)[0], parser):
            parser.error(
                "--allow-pdm-filename-only was removed; remove the option and "
                "relock PDM projects with `pdm lock -S static_urls`."
            )
    args=parser.parse_args()

    if args.cmd=="inspect":
        from .layer_inspect import run_inspect
        output,code=run_inspect(args.image,args.platform,args.files,args.layers,args.diff,args.json)
        print(output,file=sys.stderr if code else sys.stdout)
        raise SystemExit(code)

    if args.cmd=="preview":
        from .preview import run_preview
        overrides={
            'tag': args.tag[0] if args.tag else None,
            'tags': args.tag[1:] if args.tag else None,
            'base_image': args.base_image,
            'context_dir': args.context_dir,
            'include_paths': args.include_paths,
            'exclude_paths': args.exclude_paths,
            'exclude_defaults': args.exclude_defaults,
            'use_cache': args.use_cache,
            'cache_dir': args.cache_dir,
            'include_deps': args.include_deps,
            'requirements_file': args.requirements_file,
            'lockfile': args.lockfile,
            'use_lockfile': args.use_lockfile,
            'dependency_layer_strategy': args.dependency_layer_strategy,
            'stable_dependencies': args.stable_dependencies,
            'frequent_dependencies': args.frequent_dependencies,
            'dependency_history_ref': args.dependency_history_ref,
            'root_extras': args.root_extras,
            'strip_type_stubs': args.strip_type_stubs,
            'platform': args.platform,
            'reproducible': args.reproducible,
            'squash': args.squash,
            'labels': dict(args.labels) if args.labels is not None else None,
            'release_notes_file': args.release_notes_file,
            'release_notes_label': args.release_notes_label,
            'stop_signal': args.stop_signal,
            'user': args.user,
            'volumes': args.volumes,
            'insecure_registries': args.insecure_registries,
            'registry_ca_file': args.registry_ca_file,
            'registry_mirrors': _registry_mirror_overrides(pre, args.registry_mirrors),
        }
        overrides={k:v for k,v in overrides.items() if v is not None}
        try:
            cfg,_=resolve_build_config(Path(args.config) if args.config else None,overrides,args.build_arg)
        except (OSError,ValueError) as exc:
            parser.error(str(exc))
        output,code=run_preview(cfg,args.baseline,args.json)
        print(output,file=sys.stderr if code else sys.stdout)
        raise SystemExit(code)

    if args.cmd=="init":
        _init_command(ini, args)
        return
    if args.cmd=="registry":
        raise SystemExit(_run_registry(parser,args))
    if args.cmd=="history":
        try:
            store=BuildHistory(args.history_dir)
            if args.history_action=="list":
                print(json.dumps(store.list(),indent=2))
            else:
                store.clear()
                print("Build history cleared.")
        except HistoryStorageError as exc:
            parser.exit(1,f"Build history error: {exc}\n")
        return

    if args.cmd=="import":
        from .dockerfile_import import parse_shell_option, run_import_streams
        if args.strict:
            for item in args.build_arg:
                key,separator,_=item.partition("=")
                if not separator or not ARGUMENT_NAME.fullmatch(key):
                    parser.error("--build-arg requires KEY=VALUE with a valid argument name.")
        build_arg_items=[a.partition("=")[::2] for a in args.build_arg]
        build_args=dict(build_arg_items)
        try:
            shell=parse_shell_option(args.shell) if args.shell is not None else None
            stdout,stderr,code=run_import_streams(
                Path(args.dockerfile),Path(args.output) if args.output else None,args.force,build_args,shell,
                strict=args.strict,toml_only=args.format=="toml",
                diagnostics_json=Path(args.diagnostics_json) if args.diagnostics_json is not None else None,
                diagnostics_build_args=build_arg_items,
            )
        except (FileNotFoundError,ValueError) as exc:
            parser.error(str(exc))
        if stderr:
            print(stderr,file=sys.stderr)
        if stdout:
            if args.format=="toml":
                stream=getattr(sys.stdout,"buffer",None)
                if stream is None:
                    sys.stdout.write(stdout)
                else:
                    sys.stdout.flush()
                    stream.write(stdout.encode("utf-8"))
            else:
                print(stdout)
        raise SystemExit(code)

    if args.cmd=="verify-provenance":
        from .provenance import ProvenanceError, create_verifier
        try:
            verifier=create_verifier(args.key,args.certificate_identity,args.certificate_oidc_issuer)
            statements=verifier.verify(args.image,require_complete_evidence=args.require_complete)
        except ValueError as exc:
            parser.error(str(exc))
        except ProvenanceError as exc:
            print(f"Provenance verification failed: {exc}",file=sys.stderr)
            raise SystemExit(1)
        complete=sum(
            1 for statement in statements
            if statement["predicate"]["buildDefinition"]["internalParameters"]["evidence"]["complete"]
        )
        print(f"Verified {len(statements)} provenance attestation(s) for {args.image}; {complete} record complete evidence.")
        return

    if args.cmd=="validate" and args.validate_cmd=="image":
        _validate_image_command(vi, args)
        return

    if args.cmd=="test":
        _structure_test_command(tst, args)
        return

    if args.cmd=="build" and args.ignore and not args.validate:
        b.error("--ignore requires --validate.")
    if args.cmd == "build" and args.debug_dir and not args.debug_stages:
        b.error("--debug-dir requires --debug-stages.")
    if args.cmd=="build":
        for name in SIZE_THRESHOLDS:
            if getattr(args, name) is not None and not args.validate:
                b.error(f"--{name.replace('_', '-')} requires --validate.")
    if args.cmd=="generate":
        from .deployment import generate_compose, generate_kubernetes
        try:
            if args.target=="kubernetes":
                output=generate_kubernetes(
                    args.image,args.port,Path(args.output),name=args.name,service_port=args.service_port
                )
            else:
                output=generate_compose(
                    args.image,args.port,Path(args.output),name=args.name,host_port=args.host_port
                )
        except (ValueError,OSError) as exc:
            parser.error(str(exc))
        print("Generated:",output)
        return

    devloop=args.cmd in ("skaffold-build","tilt-build")
    push=devloop or getattr(args,"push",False)
    username=getattr(args,"username",None)
    password=getattr(args,"password",None)

    registry_mirrors=_registry_mirror_overrides(parser, args.registry_mirrors)

    tag_args=getattr(args,"tag",None)
    python_version=getattr(args,"python_version",None)
    cli_overrides={
        'tag': tag_args[0] if tag_args else None,
        'tags': tag_args[1:] if tag_args else None,
        'semver_tags': getattr(args,"semver_tags",None),
        'latest_tag': getattr(args,"latest_tag",None),
        'tag_from_git': getattr(args,"tag_from_git",None),
        'git_fallback': getattr(args,"git_fallback",None),
        'allow_dirty': getattr(args,"allow_dirty",None),
        'base_image': args.base_image,
        'context_dir': getattr(args,"context_dir",None),
        'include_paths': args.include_paths,
        'exclude_paths': args.exclude_paths,
        'exclude_defaults': args.exclude_defaults,
        'use_cache': args.use_cache,
        'cache_dir': args.cache_dir,
        'cache_from': args.cache_from,
        'cache_to': args.cache_to,
        'record_history': args.record_history,
        'history_dir': args.history_dir,
        'include_deps': args.include_deps,
        'requirements_file': args.requirements_file,
        'lockfile': args.lockfile,
        'use_lockfile': args.use_lockfile,
        'dependency_layer_strategy': args.dependency_layer_strategy,
        'stable_dependencies': args.stable_dependencies,
        'frequent_dependencies': args.frequent_dependencies,
        'dependency_history_ref': args.dependency_history_ref,
        'root_extras': args.root_extras,
        'strip_type_stubs': args.strip_type_stubs,
        'verbose': args.verbose,
        'dry_run': getattr(args,"dry_run",None),
        'platform': getattr(args,"platform",None),
        'python_versions': python_version.split(",") if python_version is not None else None,
        'default_python_version': getattr(args,"default_python_version",None),
        'output_dir': getattr(args,"output_dir",None),
        'reproducible': args.reproducible,
        'generate_sbom': args.generate_sbom,
        'system_packages': args.system_packages,
        'detect_system_packages': args.detect_system_packages,
        'provenance': args.provenance,
        'provenance_require_complete': args.provenance_require_complete,
        'attest_provenance': getattr(args,"attest_provenance",None),
        'provenance_verify_key': getattr(args,"provenance_verify_key",None),
        'provenance_certificate_identity': getattr(args,"provenance_certificate_identity",None),
        'provenance_certificate_oidc_issuer': getattr(args,"provenance_certificate_oidc_issuer",None),
        'sign': getattr(args,"sign",None),
        'sign_provider': getattr(args,"sign_provider",None),
        'sign_key': getattr(args,"sign_key",None),
        'sign_plugin': getattr(args,"sign_plugin",None),
        'sign_key_id': getattr(args,"sign_key_id",None),
        'sign_timestamp_url': getattr(args,"sign_timestamp_url",None),
        'sign_timestamp_root_cert': getattr(args,"sign_timestamp_root_cert",None),
        'sign_signature_format': getattr(args,"sign_signature_format",None),
        'sign_verify_key': getattr(args,"sign_verify_key",None),
        'sign_certificate_identity': getattr(args,"sign_certificate_identity",None),
        'sign_certificate_oidc_issuer': getattr(args,"sign_certificate_oidc_issuer",None),
        'squash': args.squash,
        'analyze_layers': args.analyze_layers,
        'labels': dict(args.labels) if args.labels is not None else None,
        'manifest_annotations': dict(args.manifest_annotations) if args.manifest_annotations is not None else None,
        'index_annotations': dict(args.index_annotations) if args.index_annotations is not None else None,
        'release_notes_file': args.release_notes_file,
        'release_notes_label': args.release_notes_label,
        'scan': args.scan,
        'scan_executable': args.scan_executable,
        'scan_threshold': args.scan_threshold,
        'scan_unknown': args.scan_unknown,
        'scan_report_format': args.scan_report_format,
        'scan_report': args.scan_report,
        'scan_offline': args.scan_offline,
        'scan_db_dir': args.scan_db_dir,
        'scan_db_max_age_hours': args.scan_db_max_age_hours,
        'stop_signal': args.stop_signal,
        'user': args.user,
        'volumes': args.volumes,
        'insecure_registries': args.insecure_registries,
        'registry_ca_file': args.registry_ca_file,
        'registry_mirrors': registry_mirrors,
    }
    cli_overrides={k:v for k,v in cli_overrides.items() if v is not None}
    if args.cmd=="build":
        thresholds=_size_thresholds(b, args)
        if thresholds:
            cli_overrides["validate"]=thresholds

    if args.cmd=="validate":
        if args.config_paths and (len(args.config_paths)>1 or args.paths):
            vc.error("use positional paths or a single --config path, not both.")
        sources=args.config_paths or args.paths or [None]
        invalid=0
        for path in sources:
            label=path if path is not None else "defaults (no configuration file)"
            try:
                cfg,table=resolve_build_config(Path(path) if path is not None else None,cli_overrides,args.build_arg)
            except (OSError,ValueError) as exc:
                invalid+=1
                if isinstance(exc,ConfigValidationError):
                    label=exc.redact(label)
                for line in str(exc).splitlines():
                    print(f"error: {label}: {line}",file=sys.stderr)
            else:
                print(f"ok: {cfg.redact(label)}"+(f" {table}" if table else ""))
                for warning in config_warnings(cfg, table):
                    print(
                        f"warning: {cfg.redact(label)}: {warning}",
                        file=sys.stderr,
                    )
        print("Not performed (offline validation does not prove a successful build):")
        for check in NOT_PERFORMED:
            print(f"  - {check}")
        if invalid:
            print(f"{invalid} of {len(sources)} configuration(s) invalid.",file=sys.stderr)
            raise SystemExit(2)
        return

    push_target=getattr(args,"registry",None)
    try:
        if args.cmd=="skaffold-build":
            request=skaffold_request(os.environ)
            push_target=request.image
            cli_overrides.update(tag=request.image,context_dir=request.context_dir)
            if request.platform: cli_overrides['platform']=request.platform
        elif args.cmd=="tilt-build":
            push_target=tilt_expected_reference(os.environ,args.image)
            if push_target is None and not args.output_ref:
                raise DevLoopError("--image requires --output-ref so Tilt can read the pushed reference.")
            cli_overrides['tag']=push_target or f"{args.image}:{TILT_PLACEHOLDER_TAG}"
    except DevLoopError as exc:
        declarations={}
        try:
            file_config=load_config_file(Path(args.config)) if args.config else {}
            declarations=merge_configs(file_config, {}).get("build_args", {})
            resolved_args=resolve_arguments(declarations, args.build_arg)
        except (OSError, ValueError) as config_error:
            known_values = known_argument_values(declarations, args.build_arg)
            _exit_with_message(
                parser, redact_values(str(config_error), known_values),
                suppress_context=any(known_values),
            )
        _exit_with_message(
            parser, redact_values(str(exc), resolved_args.values()),
            suppress_context=any(resolved_args.values()),
        )
    if devloop:
        # The tool owns the pushed reference; extra tags and dry runs would break its contract.
        cli_overrides.update(tags=[],semver_tags=False,latest_tag=False,dry_run=False)

    try:
        cfg,_=resolve_build_config(Path(args.config) if args.config else None,cli_overrides,args.build_arg)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    if push and not cfg.dry_run and username and not (password or os.getenv('REGISTRY_PASSWORD')):
        parser.error("--username requires --password or REGISTRY_PASSWORD.")
    if cfg.sign and not push:
        parser.error("--sign requires --push; local-only image signing is not supported.")
    if cfg.sign and cfg.dry_run:
        parser.error("--sign cannot be used with --dry-run.")
    if cfg.provenance and cfg.dry_run:
        parser.error("--provenance cannot be used with --dry-run.")
    if cfg.attest_provenance and not push:
        parser.error("--attest-provenance requires --push.")

    validate = args.cmd=="build" and args.validate
    if validate and cfg.dry_run:
        b.error("--validate cannot be used with --dry-run.")
    if validate and cfg.python_versions:
        b.error("--validate is not supported for Python version matrices; validate each layout separately.")
    record_path=getattr(args,"write_listener_record",None)
    if record_path is not None:
        record_path=_listener_record_destination(b, cfg, record_path)
    ignores=[*cfg.validate.get("ignore", []), *(getattr(args,"ignore",None) or [])]
    try:
        validate_ignores(ignores)
    except ValueError as exc:
        b.error(cfg.redact(str(exc)))
    thresholds={name: cfg.validate.get(name) for name in SIZE_THRESHOLDS}
    if devloop:
        try:
            if cfg.python_versions:
                raise DevLoopError("Python version matrices are not supported by Skaffold or Tilt builds.")
            if cfg.tag_from_git:
                raise DevLoopError("Git-derived tags cannot be used with Skaffold or Tilt; the tool supplies the image reference.")
            source="--platform" if args.cmd=="tilt-build" and args.platform is not None else "platform"
            platform=single_platform(cfg.platform,source)
            if not platform: raise DevLoopError("platform must specify a single target platform.")
            cfg.platform=platform
        except DevLoopError as exc:
            _exit_with_message(
                parser, cfg.redact(str(exc)),
                suppress_context=cfg._needs_build_argument_redaction(),
            )

    if cfg.verbose:
        logging.basicConfig(level=logging.DEBUG, format='%(levelname)s: %(message)s')
    else:
        logging.basicConfig(level=logging.INFO, format='%(message)s')

    from .scanning import ScanError
    log_filter = _BuildArgumentLogFilter(cfg)
    handlers = list(logging.getLogger().handlers)
    for handler in handlers:
        handler.addFilter(log_filter)
    try:
        try:
            builder_options = {}
            if record_path is not None:
                builder_options["output_files"] = (record_path,)
            if getattr(args, "debug_stages", None):
                builder_options["stage_diagnostics_mode"] = args.debug_stages
            builder = ImageBuilder(cfg, **builder_options)
            try:
                out=builder.build()
            except BaseException as exc:
                diagnostics = getattr(builder, "stage_diagnostics", None)
                if diagnostics:
                    diagnostics.fail(exc)
                raise
            else:
                diagnostics = getattr(builder, "stage_diagnostics", None)
                if diagnostics:
                    diagnostics.succeed()
            finally:
                if getattr(builder, "stage_diagnostics", None):
                    try:
                        _render_stage_diagnostics(
                            builder, getattr(args, "debug_dir", None)
                        )
                    except KeyboardInterrupt:
                        raise SystemExit(130) from None
                    except SystemExit:
                        raise
                    except (OSError, TypeError, ValueError, RuntimeError) as exc:
                        print(
                            f"warning: could not render stage diagnostics: "
                            f"{cfg.redact(str(exc))}",
                            file=sys.stderr,
                        )
        except (GitTagError, ReleaseNotesError) as exc:
            _exit_with_message(
                parser, cfg.redact(str(exc)),
                suppress_context=cfg._needs_build_argument_redaction(),
            )
        except HistoryStorageError as exc:
            _exit_with_message(
                parser, f"Build history error: {cfg.redact(str(exc))}\n", 1,
                suppress_context=cfg._needs_build_argument_redaction(),
            )
        except MissingPipError as exc:
            _exit_with_message(
                parser, f"error: {cfg.redact(str(exc))}\n", 2, suppress_context=True,
            )
        except (
            FrameworkDetectionError, ProjectMetadataError, MissingRequirementsFileError,
            UnsupportedLibcError,
        ) as exc:
            if devloop:
                raise
            _exit_with_message(
                parser, cfg.redact(str(exc)),
                suppress_context=cfg._needs_build_argument_redaction(),
            )
        if cfg.dry_run:
            if push:
                try:
                    targets = builder.planned_push_targets(push_target)
                except (OSError, ValueError) as exc:
                    parser.error(cfg.redact(str(exc)))
                for target in targets:
                    print("DRY RUN: Would push image to", cfg.redact(target))
        else:
            print("Built:", cfg.redact(str(out)))

        with ExitStack() as stack:
            if validate or record_path is not None:
                try:
                    stack.enter_context(output_directory_lock(builder.config.output_dir))
                except (OSError, RuntimeError) as exc:
                    print(f"error: {cfg.redact(str(exc))}", file=sys.stderr)
                    raise SystemExit(2)
            if record_path is not None:
                try:
                    write_listener_record(builder, record_path)
                except (OSError, ValueError) as exc:
                    print(
                        f"error: could not write listener record: {cfg.redact(str(exc))}\n"
                        f"The OCI layout in {cfg.redact(str(builder.config.output_dir))} and any other "
                        "build outputs were already written; nothing was validated or pushed.",
                        file=sys.stderr,
                    )
                    raise SystemExit(1)
                print("Wrote listener record (advisory claim, not proof of a bind):", cfg.redact(str(record_path)))
            if validate:
                images = builder.platform_images
                multi = len(images) > 1
                for image in images:
                    platform = "/".join(image.platform[key] for key in ("os", "architecture") if key in image.platform)
                    if image.platform.get("variant"):
                        platform += "/" + image.platform["variant"]
                    code=_image_validation(
                        Path(builder.config.output_dir),
                        "@" + builder.manifest_digest if multi else builder.config.tag,
                        platform, ignores, "text", "warning", expected_digest=image.manifest_digest,
                        thresholds=thresholds,
                        base_layer_count=len(image.layers) - image.app_layer_count,
                        redact=cfg.redact, base_exposed_ports=image.base_exposed_ports,
                    )
                    if code:
                        raise SystemExit(code)

            if push and not cfg.dry_run:
                if username and not password:
                    password=os.getenv('REGISTRY_PASSWORD')
                if args.cmd=="tilt-build" and push_target is None:
                    push_target=f"{args.image}:{tilt_content_tag(builder.manifest_digest)}"
                push_options=dict(
                    registry_url=push_target,
                    username=username,
                    password=password,
                    show_progress=not args.no_progress,
                )
                if (validate or record_path is not None) and cfg.scan:
                    push_options["_output_locked"]=True
                try:
                    pushed=builder.push(**push_options)
                except GitTagError as exc:
                    parser.error(cfg.redact(str(exc)))
                if getattr(args,"output_ref",None):
                    write_reference(Path(args.output_ref),pushed)
                    print("Wrote image reference to", cfg.redact(str(args.output_ref)))
    except RemoteCacheError as exc:
        _exit_with_message(
            parser, f"error: {cfg.redact(str(exc))}\n", 1,
            suppress_context=cfg._needs_build_argument_redaction(),
        )
    except ScanError as exc:
        _exit_with_message(
            parser, f"{cfg.redact(str(exc))}\n", 3 if exc.category == "findings" else 4,
            suppress_context=cfg._needs_build_argument_redaction(),
        )
    except (OSError, ValueError, RuntimeError, configparser.Error) as exc:
        if not cfg._needs_build_argument_redaction():
            raise
        _exit_with_message(parser, cfg.redact(str(exc)), suppress_context=True)
    finally:
        for handler in handlers:
            handler.removeFilter(log_filter)

if __name__=="__main__":
    main()
