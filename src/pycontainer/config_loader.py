"""Configuration file loading and validation."""
import re
import types
import tomllib
from dataclasses import fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union, get_args, get_origin, get_type_hints
from .config import (
    BuildConfig,
    CopyFromConfig,
    StageConfig,
    canonical_registry,
    validate_stage_settings,
)
from .fs_utils import read_bytes_limited
from .build_args import redact_values, resolve_arguments
from .metadata import validate_metadata


BUILD_TABLE = "[build]"
TOOL_TABLE = "[tool.pycontainer]"
PLUGIN_ONLY_HINTS = {
    "push": "push is a Poetry plugin setting; use 'pycontainer build --push' for direct builds",
}


class ConfigValidationError(ValueError):
    """One or more source-qualified configuration diagnostics."""

    def __init__(self, diagnostics: List[str], redaction_values=()):
        self.diagnostics = list(diagnostics)
        self._redaction_values = tuple(redaction_values)
        super().__init__("\n".join(self.diagnostics))

    def redact(self, message: str) -> str:
        return redact_values(message, self._redaction_values)


def _declared_default_values(config: Dict[str, Any]) -> List[str]:
    """Return declared build-argument defaults from raw, possibly invalid, settings."""
    values = []
    for key, declarations in config.items():
        if key.replace('-', '_') != 'build_args' or not isinstance(declarations, dict):
            continue
        for declaration in declarations.values():
            value = declaration.get("default") if isinstance(declaration, dict) else declaration
            if isinstance(value, str):
                values.append(value)
    return values


class _TomlFloatLiteral(str):
    """Keep numeric TOML tokens distinct from strings until their field is known."""


def _restore_toml_floats(value):
    if isinstance(value, _TomlFloatLiteral):
        return float(value)
    if isinstance(value, dict):
        return {key: _restore_toml_floats(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_toml_floats(item) for item in value]
    return value


def _load_config_table(
    path: Path, required: bool = False, *, threshold_overrides: Optional[Dict[str, Any]] = None
) -> Tuple[str, Dict[str, Any]]:
    """Return the label and contents of the single configuration table in path."""
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    data=tomllib.loads(read_bytes_limited(path).decode(), parse_float=_TomlFloatLiteral)

    found = []
    if 'build' in data:
        if not isinstance(data['build'], dict):
            raise ValueError("The [build] configuration must be a TOML table.")
        found.append((BUILD_TABLE, data['build']))
    if 'tool' in data:
        tool = data['tool']
        if not isinstance(tool, dict) and 'build' not in data:
            raise ValueError("The [tool] configuration must be a TOML table.")
        if isinstance(tool, dict) and 'pycontainer' in tool:
            if not isinstance(tool['pycontainer'], dict):
                raise ValueError("The [tool.pycontainer] configuration must be a TOML table.")
            found.append((TOOL_TABLE, tool['pycontainer']))

    if len(found) > 1:
        raise ValueError(
            f"{path} defines both [build] and [tool.pycontainer]; keep exactly one "
            "pycontainer configuration table."
        )
    if not found and required:
        raise ValueError(
            f"Config file {path} defines neither [build] nor [tool.pycontainer]; "
            "add one of these tables (check the table name for typos)."
        )
    table, raw = found[0] if found else (BUILD_TABLE, {})
    config = _restore_toml_floats(raw)
    from .image_validation import SIZE_THRESHOLDS
    for key, value in raw.items():
        if key.replace('-', '_') == "validate" and isinstance(value, dict):
            for name in SIZE_THRESHOLDS:
                if isinstance(value.get(name), _TomlFloatLiteral):
                    try:
                        config[key][name] = Decimal(value[name])
                    except InvalidOperation:
                        if isinstance(threshold_overrides, dict) and name in threshold_overrides:
                            # The override replaces this value before validation.
                            continue
                        raise ValueError(
                            f"{table[:-1]}.validate].{name} has an unsupported decimal exponent."
                        ) from None
    return table, config


def load_config_file(path: Path) -> Dict[str, Any]:
    """Load the [build] or [tool.pycontainer] table from a TOML config file."""
    return _load_config_table(path)[1]


def _normalize_config_keys(config: Dict[str, Any], source: str) -> Dict[str, Any]:
    normalized = {}
    original_keys = {}

    for key, value in config.items():
        normalized_key = key.replace('-', '_')
        if normalized_key == "allow_pdm_filename_only":
            raise ValueError(
                f"{source}.{key} was removed; remove this setting and relock PDM "
                "projects with `pdm lock -S static_urls`."
            )
        if normalized_key in normalized:
            raise ValueError(
                f"{source} contains both {original_keys[normalized_key]!r} and "
                f"{key!r}, which normalize to the same setting "
                f"{normalized_key!r}."
            )
        normalized[normalized_key] = value
        original_keys[normalized_key] = key

    return normalized


def _matches_type(value: Any, expected_type: Any) -> bool:
    origin = get_origin(expected_type)
    if origin in (Union, types.UnionType):
        return any(_matches_type(value, option) for option in get_args(expected_type))
    if origin is list:
        item_type = get_args(expected_type)[0]
        return isinstance(value, list) and all(
            _matches_type(item, item_type) for item in value
        )
    if origin is dict:
        key_type, value_type = get_args(expected_type)
        return isinstance(value, dict) and all(
            _matches_type(key, key_type) and _matches_type(item, value_type)
            for key, item in value.items()
        )
    if expected_type is bool:
        return isinstance(value, bool)
    if expected_type is int:
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, expected_type)


def _format_type(expected_type: Any) -> str:
    origin = get_origin(expected_type)
    if origin in (Union, types.UnionType):
        return " or ".join(_format_type(option) for option in get_args(expected_type))
    if origin is list:
        return f"list[{_format_type(get_args(expected_type)[0])}]"
    if origin is dict:
        key_type, value_type = get_args(expected_type)
        return f"dict[{_format_type(key_type)}, {_format_type(value_type)}]"
    if expected_type is type(None):
        return "None"
    return getattr(expected_type, "__name__", str(expected_type))


def _nested_setting(
    value: Any, allowed: set[str], prefix: str, dataclass_type
):
    if not isinstance(value, dict):
        raise ValueError(f"Invalid value for {prefix}: expected a table.")
    normalized = {}
    originals = {}
    for key, item in value.items():
        normalized_key = key.replace("-", "_")
        if normalized_key in normalized:
            raise ValueError(
                f"{prefix} contains both {originals[normalized_key]!r} and {key!r}, "
                f"which normalize to {normalized_key!r}."
            )
        normalized[normalized_key] = item
        originals[normalized_key] = key
    unknown = sorted(set(normalized) - allowed)
    for key in unknown:
        source = f"{prefix}.{key}"
        if dataclass_type is StageConfig and key == "copy_from":
            raise ValueError(f"{source}: unsupported stage-to-stage reference")
        if key == "run":
            raise ValueError(
                f"{source}: copy-only stages: RUN steps are not supported yet (see #22)"
            )
        raise ValueError(f"{source}: unknown setting")
    try:
        return dataclass_type(**normalized)
    except (TypeError, ValueError) as exc:
        message = str(exc)
        field = next(
            (
                candidate
                for candidate in sorted(allowed)
                if message.startswith(candidate + " ")
                or message.startswith(candidate + " must")
                or message.startswith(candidate + " '")
                or message.startswith(f"{candidate} contains")
            ),
            "",
        )
        missing = (
            "name" if dataclass_type is StageConfig and "name" in message else
            "base" if dataclass_type is StageConfig and "base" in message else
            "stage" if dataclass_type is CopyFromConfig and "stage" in message else
            "src" if dataclass_type is CopyFromConfig and "src" in message else
            "dest" if dataclass_type is CopyFromConfig and "dest" in message else ""
        )
        key = field or missing
        raise ValueError(f"{prefix}{'.' + key if key else ''}: {message}") from None


def _normalize_stage_settings(config: Dict[str, Any], table: str) -> None:
    root = table.strip("[]")
    for key, item_type, allowed in (
        (
            "stages",
            StageConfig,
            {"name", "base"},
        ),
        (
            "copy_from",
            CopyFromConfig,
            {"stage", "src", "dest", "owner", "mode"},
        ),
    ):
        value = config.get(key, [])
        if not isinstance(value, list):
            raise ValueError(f"Invalid value for {root}.{key}: expected list[table].")
        normalized = []
        for index, entry in enumerate(value):
            normalized.append(
                _nested_setting(entry, allowed, f"{root}.{key}[{index}]", item_type)
            )
        config[key] = normalized

    names = [stage.name for stage in config["stages"]]
    seen = set()
    for index, name in enumerate(names):
        if name in seen:
            raise ValueError(
                f"{root}.stages[{index}].name: duplicate stage name {name!r}"
            )
        seen.add(name)
    if config["stages"] and config.get("target") is None:
        raise ValueError(
            f'{root}.target: target is required when stages are declared; '
            'add target = "final"'
        )
    if config.get("target") is not None and config.get("target") != "final":
        raise ValueError(
            f'{root}.target: target only supports "final" until source '
            "stages can be built"
        )
    for index, entry in enumerate(config["copy_from"]):
        if entry.stage not in seen:
            raise ValueError(
                f"{root}.copy_from[{index}].stage: copy_from.stage references "
                f"unknown stage {entry.stage!r}"
            )
    try:
        validate_stage_settings(
            config.get("target"), config["stages"], config["copy_from"]
        )
    except ValueError as exc:
        message = str(exc)
        if message.startswith("duplicate stage"):
            key = "stages"
        elif message.startswith("target is"):
            key = "target"
        elif message.startswith("target only"):
            key = "target"
        elif "unknown stage" in message:
            key = "copy_from"
        elif message.startswith("copy_from["):
            match = re.match(r"copy_from\[(\d+)\]", message)
            key = f"copy_from[{match.group(1)}].dest" if match else "copy_from"
        else:
            key = "copy_from"
        raise ValueError(f"{root}.{key}: {message}") from None


def _validate_config(config: Dict[str, Any], table: str = BUILD_TABLE) -> None:
    valid_fields = {
        field.name for field in fields(BuildConfig)
        if field.init and not field.name.startswith("_")
    }
    unknown_fields = sorted(set(config) - valid_fields)
    if unknown_fields:
        supported = ", ".join(sorted(valid_fields))
        unknown = ", ".join(repr(key) for key in unknown_fields)
        hints = "".join(
            f" ({PLUGIN_ONLY_HINTS[key]}.)" for key in unknown_fields if key in PLUGIN_ONLY_HINTS
        )
        raise ValueError(
            f"Unknown {table} setting(s): {unknown}.{hints} Supported settings: {supported}."
        )

    _normalize_stage_settings(config, table)
    type_hints = get_type_hints(BuildConfig)
    for key, value in config.items():
        if key == "validate":
            nested_table = f"{table[:-1]}.validate]"
            if not isinstance(value, dict):
                raise ValueError(f"Invalid value for {nested_table}: expected a table.")
            from .image_validation import SIZE_THRESHOLDS, parse_size_threshold, validate_ignores
            unknown = sorted(set(value) - {"ignore", *SIZE_THRESHOLDS})
            if unknown:
                raise ValueError(f"Unknown {nested_table} setting(s): {', '.join(unknown)}.")
            ignores = value.get("ignore", [])
            if not isinstance(ignores, list) or any(not isinstance(item, str) for item in ignores):
                raise ValueError(f"Invalid value for {nested_table}.ignore: expected list[str].")
            try:
                validate_ignores(ignores)
            except ValueError as exc:
                raise ValueError(f"{nested_table}.ignore: {exc}") from None
            for name in SIZE_THRESHOLDS:
                if name in value and isinstance(value[name], str):
                    raise ValueError(f"Invalid value for {nested_table}.{name}: expected a number.")
                if name in value:
                    parse_size_threshold(value[name], f"{nested_table}.{name}")
            continue
        expected_type = type_hints[key]
        if not _matches_type(value, expected_type):
            raise ValueError(
                f"Invalid value for {table}.{key}: expected "
                f"{_format_type(expected_type)}, got {type(value).__name__}."
            )


def _merge_validate_overrides(config: Dict[str, Any], overrides: Dict[str, Any]) -> None:
    """Keep a malformed validation table intact for the usual diagnostic."""
    settings = config.get("validate", {})
    if isinstance(settings, dict):
        config["validate"] = {**settings, **overrides}


def merge_configs(file_config: Dict[str, Any], cli_args: Dict[str, Any]) -> Dict[str, Any]:
    """Merge file config with CLI args (CLI takes precedence)."""
    merged = _normalize_config_keys(file_config, "Config file")
    cli_args = _normalize_config_keys(cli_args, "CLI options")

    metadata_fields = ("labels", "manifest_annotations", "index_annotations")
    for source, values in (("Config file", merged), ("CLI options", cli_args)):
        for key in metadata_fields:
            if key in values:
                validate_metadata(
                    values[key], f"{source} {key}", protect_reference=key != "labels"
                )

    for key, value in cli_args.items():
        if value is not None:
            if key == 'validate' and isinstance(value, dict):
                _merge_validate_overrides(merged, value)
            elif (
                key in ('env', *metadata_fields)
                and isinstance(value, dict)
                and isinstance(merged.get(key), dict)
            ):
                merged[key] = {**merged[key], **value}
            elif (
                key == 'registry_mirrors'
                and isinstance(value, dict)
                and isinstance(merged.get(key), dict)
            ):
                # A CLI upstream replaces that upstream's file list; others are kept.
                cli_keys = {canonical_registry(k) for k in value}
                merged[key] = {
                    **{
                        k: v
                        for k, v in merged[key].items()
                        if canonical_registry(k) not in cli_keys
                    },
                    **value,
                }
            else:
                merged[key] = value

    return merged


def load_explicit_file_config(
    path: Path, *, threshold_overrides: Optional[Dict[str, Any]] = None
) -> Tuple[str, Dict[str, Any]]:
    """Return the table label and normalized settings from an explicit path.

    An explicitly named file must define [build] or [tool.pycontainer]; a missing
    or misspelled table is an error rather than a silent fall-back to defaults.
    """
    table, file_config = _load_config_table(
        path, required=True, threshold_overrides=threshold_overrides
    )
    try:
        normalized = _normalize_config_keys(file_config, f"Config file {table}")
    except ValueError as exc:
        values = _declared_default_values(file_config)
        raise ConfigValidationError([redact_values(str(exc), values)], values) from None
    return table, normalized


def config_from_file(
    path: Path,
    cli_overrides: Optional[Dict] = None,
    build_arg_overrides: Optional[List[str]] = None,
) -> BuildConfig:
    """Create a validated BuildConfig from file values and explicit CLI overrides."""
    table, file_config = _load_config_table(
        path, threshold_overrides=(cli_overrides or {}).get("validate")
    )
    if "allow_dirty" in _normalize_config_keys(file_config, "Config file"):
        raise ValueError(f"{table}.allow_dirty is not supported; pass --allow-dirty explicitly.")
    config = merge_configs(file_config, cli_overrides or {})
    _validate_config(config, table)
    config["build_args"] = resolve_arguments(config.get("build_args", {}), build_arg_overrides)
    return BuildConfig(**config)
