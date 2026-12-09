"""Pure, offline resolution of the effective build configuration.

Shared by ``pycontainer build`` and ``pycontainer validate config``. Resolution
reads configuration and project metadata only: it never constructs an
``ImageBuilder``, touches the layer cache, contacts a registry or writes files.
"""
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .builder import parse_platform
from .build_args import (
    EXPANDABLE_FIELDS, expand_field, known_argument_values, redact_values, resolve_arguments,
)
from .config import BuildConfig, unused_stage_warnings, validate_exposed_ports
from .config_loader import (
    BUILD_TABLE,
    ConfigValidationError,
    _validate_config,
    load_explicit_file_config,
    merge_configs,
)
from .dependencies import validate_target_platform
from .file_rules import FileRuleError
from .fs_utils import relative_context_path
from .project import detect_python_version
from .registry_client import parse_image_reference
from .tags import resolve_tags
from .local_image import parse_local_image_reference

CLI_FLAGS = {
    "tag": "--tag",
    "tags": "--tag",
    "semver_tags": "--semver-tags",
    "latest_tag": "--latest",
    "base_image": "--base-image",
    "context_dir": "--context",
    "include_paths": "--include",
    "exclude_paths": "--exclude",
    "exclude_defaults": "--no-default-excludes",
    "use_cache": "--no-cache",
    "cache_dir": "--cache-dir",
    "cache_from": "--cache-from",
    "cache_to": "--cache-to",
    "include_deps": "--include-deps",
    "requirements_file": "--requirements",
    "allow_pdm_filename_only": "--allow-pdm-filename-only",
    "root_extras": "--extra",
    "verbose": "--verbose",
    "dry_run": "--dry-run",
    "platform": "--platform",
    "python_versions": "--python-version",
    "default_python_version": "--default-python-version",
    "output_dir": "--output",
    "reproducible": "--no-reproducible",
    "generate_sbom": "--sbom",
    "system_packages": "--system-package",
    "detect_system_packages": "--no-detect-system-packages",
    "build_args": "--build-arg",
    "user": "--image-user",
}


def config_warnings(cfg: BuildConfig, table: Optional[str]) -> List[str]:
    """Return source-qualified non-fatal configuration diagnostics."""
    root = table.strip("[]") if table else "build"
    return [
        f"{root}.stages[{index}].name: {message}"
        for index, message in unused_stage_warnings(cfg.stages, cfg.copy_from)
    ]


NOT_PERFORMED = (
    "registry: base image and remote cache availability, platform match, authentication and push",
    "dependency resolution: dependency source selection, wheel installation and target Python ABI",
    "runtime: OCI import and container startup",
    "build context: file selection, framework defaults and entrypoint detection",
)


def _origin(field: str, overrides: Dict[str, Any], table: Optional[str], file_keys) -> str:
    if field in overrides:
        return f"CLI option {CLI_FLAGS.get(field, field)}"
    if table and field in file_keys:
        return f"{table}.{field}"
    return f"default {field}"


CONSTRUCTOR_GROUPS = (
    ("system_packages",),
    ("generate_sbom",),
    ("tag", "tags", "semver_tags", "latest_tag"),
    ("platform",),
    ("cache_from", "cache_to", "reproducible"),
    ("root_extras", "include_deps"),
    ("user",),
    ("healthcheck",),
)


def _constructor_errors(merged: Dict[str, Any], origin) -> List[str]:
    """Attribute BuildConfig construction failures to the settings that caused them."""
    errors = []
    for group in CONSTRUCTOR_GROUPS:
        try:
            BuildConfig(**{key: merged[key] for key in group if key in merged})
        except ValueError as exc:
            if group[0] == "tag":
                primary = merged.get("tag", BuildConfig.tag)
                try:
                    resolve_tags(primary)
                except ValueError:
                    field = "tag"
                else:
                    try:
                        resolve_tags(primary, merged.get("tags"))
                    except ValueError:
                        field = "tags"
                    else:
                        field = "semver_tags" if merged.get("semver_tags") else "latest_tag"
            elif group[0] == "cache_from":
                for field in ("cache_from", "cache_to"):
                    if merged.get(field) is not None:
                        try:
                            BuildConfig(**{field: merged[field]})
                        except ValueError:
                            break
                else:
                    field = "reproducible"
            else:
                field = group[0]
            errors.append(f"{origin(field)}: {exc}")
    return errors


def semantic_errors(cfg: BuildConfig, origin) -> List[str]:
    """Return offline semantic diagnostics for settings the build would reject."""
    errors = []

    def check(field, func, *values):
        for value in values:
            try:
                func(value)
            except ValueError as exc:
                errors.append(f"{origin(field)}: {exc}")
                return

    for platform in cfg.target_platforms():
        check("platform", parse_platform, platform)
    check("base_image", lambda value: parse_local_image_reference(value) or parse_image_reference(value), cfg.base_image)
    check("tag", lambda _: cfg.all_tags(), cfg.tag)
    check("exposed_ports", validate_exposed_ports, cfg.exposed_ports)
    check("include_paths", relative_context_path, *(cfg.include_paths or []))
    check("exclude_paths", relative_context_path, *cfg.exclude_paths)
    context = Path(cfg.context_dir)
    if not context.is_dir():
        errors.append(f"{origin('context_dir')}: build context directory not found: {context}")
    if cfg.include_deps:
        if cfg.requirements_file is not None:
            check("requirements_file", relative_context_path, cfg.requirements_file)
        if not any(error.startswith(origin("platform")) for error in errors):
            for platform in cfg.target_platforms():
                check("platform", lambda value: validate_target_platform(*parse_platform(value)), platform)
    return errors


def resolve_build_config(
    config_path: Optional[Path], overrides: Dict[str, Any], build_arg_overrides: Optional[List[str]] = None
) -> Tuple[BuildConfig, Optional[str]]:
    """Resolve defaults, an optional config file and CLI overrides; return config and table.

    Raises FileNotFoundError for a missing config file and ValueError (including
    ConfigValidationError) for invalid settings.
    """
    table, file_config = None, {}
    if config_path is not None:
        table, file_config = load_explicit_file_config(
            config_path, threshold_overrides=overrides.get("validate")
        )
    cfg = resolve_settings(
        file_config, overrides, table, build_arg_overrides=build_arg_overrides,
        detect_base_image=config_path is None,
    )
    return cfg, table


def resolve_settings(
    file_config: Dict[str, Any],
    overrides: Dict[str, Any],
    table: Optional[str],
    *,
    build_arg_overrides: Optional[List[str]] = None,
    detect_base_image: bool = False,
) -> BuildConfig:
    """Validate already-loaded settings exactly as resolve_build_config does after loading."""
    if "allow_dirty" in file_config:
        raise ConfigValidationError(
            [f"{table or BUILD_TABLE}.allow_dirty is not supported; pass --allow-dirty explicitly."],
            [],
        )
    merged = merge_configs(file_config, overrides)
    origin = lambda field: _origin(field, overrides, table, file_config)
    declarations = merged.get("build_args") or {}
    try:
        arguments = resolve_arguments(declarations, build_arg_overrides)
    except ValueError as exc:
        known_values = known_argument_values(declarations, build_arg_overrides)
        field_origin = "CLI option --build-arg" if "--build-arg" in str(exc) or str(exc).startswith("Undeclared build argument ") else origin("build_args")
        raise ConfigValidationError(
            [redact_values(f"{field_origin}: {exc}", known_values)], known_values
        ) from None
    try:
        _validate_config(merged, table or BUILD_TABLE)
    except ValueError as exc:
        raise ConfigValidationError(
            [redact_values(str(exc), arguments.values())], arguments.values()
        ) from None
    expanded = dict(merged)
    for field in EXPANDABLE_FIELDS:
        if field in merged:
            try:
                expanded[field] = expand_field(merged[field], arguments, field)
            except ValueError as exc:
                raise ConfigValidationError(
                    [f"{origin(field)}: {redact_values(str(exc), arguments.values())}"], arguments.values()
                ) from None
    merged["build_args"] = arguments
    try:
        cfg = BuildConfig(**merged)
    except ValueError as exc:
        errors = _constructor_errors(expanded, origin)
        if not any(error.endswith(str(exc)) for error in errors):
            message = f"{origin('file_rules')}: {exc}" if isinstance(exc, FileRuleError) else str(exc)
            errors.append(message)
        for field in ("include_paths", "exclude_paths"):
            for value in expanded.get(field) or []:
                try:
                    relative_context_path(value)
                except ValueError as path_error:
                    errors.append(f"{origin(field)}: {path_error}")
                    break
        raise ConfigValidationError(
            [redact_values(error, arguments.values()) for error in errors], arguments.values()
        ) from None
    # Matrix versions select their own bases, so the local interpreter is irrelevant.
    if detect_base_image and "base_image" not in overrides and not cfg.python_versions:
        try:
            version = detect_python_version(cfg.context_dir)
        except (AttributeError, OSError, TypeError, ValueError) as exc:
            pyproject = Path(cfg.context_dir) / "pyproject.toml"
            raise ConfigValidationError(
                [cfg.redact(f"{pyproject} [project].requires-python: cannot detect the Python version: {exc}")],
                arguments.values(),
            ) from None
        cfg.base_image = f"python:{version}-slim"

    errors = semantic_errors(cfg, origin)
    if errors:
        raise ConfigValidationError([cfg.redact(error) for error in errors], arguments.values())
    return cfg
