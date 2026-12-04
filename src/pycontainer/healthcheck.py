"""Docker-compatible image health-check metadata (``[build.healthcheck]``).

OCI reserves ``config.Healthcheck`` without defining runtime behavior; the
serialized object follows Docker Engine's image configuration for Linux images.
"""
from typing import Any, Dict, Optional

NS_PER_MS = 1_000_000
MAX_DURATION_MS = (2**63 - 1) // NS_PER_MS
MAX_RETRIES = 2**31 - 1
MODES = ("exec", "none")
# Normalized setting, TOML spelling, Docker field.
_TIMINGS = (
    ("interval_ms", "interval-ms", "Interval"),
    ("timeout_ms", "timeout-ms", "Timeout"),
    ("start_period_ms", "start-period-ms", "StartPeriod"),
)
_KEYS = ("mode", "command", *(name for name, _, _ in _TIMINGS), "retries")


def _positive_int(value: Any, name: str, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(
            f"healthcheck.{name} must be an integer from 1 to {maximum}; got {value!r}."
        )
    return value


def _normalize_keys(value: Dict[Any, Any]) -> Dict[str, Any]:
    normalized: Dict[str, Any] = {}
    original: Dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError("healthcheck keys must be strings.")
        name = key.replace("-", "_")
        if name in normalized:
            raise ValueError(
                f"healthcheck contains both {original[name]!r} and {key!r}, which "
                f"normalize to the same setting {name!r}."
            )
        normalized[name] = item
        original[name] = key
    return normalized


def validate_healthcheck(value: Any) -> Optional[Dict[str, Any]]:
    """Return canonical health-check settings, or None when unset; raise ValueError."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("healthcheck must be a table with mode = \"exec\" or \"none\".")
    settings = _normalize_keys(value)
    unknown = sorted(set(settings) - set(_KEYS))
    if unknown:
        raise ValueError(
            f"Unknown healthcheck setting(s): {', '.join(map(repr, unknown))}. Supported "
            "settings: mode, command, interval-ms, timeout-ms, start-period-ms, retries."
        )
    mode = settings.get("mode")
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError(f"healthcheck.mode must be \"exec\" or \"none\"; got {mode!r}.")
    if mode == "none":
        extra = sorted(set(settings) - {"mode"})
        if extra:
            raise ValueError(
                "healthcheck mode \"none\" disables the check and accepts no other "
                f"settings; remove {', '.join(map(repr, extra))}."
            )
        return {"mode": "none"}
    command = settings.get("command")
    if (
        not isinstance(command, list)
        or not command
        or any(not isinstance(arg, str) for arg in command)
        or not command[0]
    ):
        raise ValueError(
            "healthcheck.command must be a nonempty list of strings whose first item "
            "(the executable) is nonempty."
        )
    if any("\x00" in arg for arg in command):
        raise ValueError("healthcheck.command arguments must not contain NUL characters.")
    canonical: Dict[str, Any] = {"mode": "exec", "command": list(command)}
    for name, spelling, _ in _TIMINGS:
        if name in settings:
            canonical[name] = _positive_int(settings[name], spelling, MAX_DURATION_MS)
    if "retries" in settings:
        canonical["retries"] = _positive_int(settings["retries"], "retries", MAX_RETRIES)
    return canonical


def docker_healthcheck(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Serialize validated settings to Docker's image-config ``Healthcheck`` object."""
    if settings["mode"] == "none":
        return {"Test": ["NONE"]}
    result: Dict[str, Any] = {"Test": ["CMD", *settings["command"]]}
    for name, _, field in _TIMINGS:
        if name in settings:
            result[field] = settings[name] * NS_PER_MS
    if "retries" in settings:
        result["Retries"] = settings["retries"]
    return result
