#!/usr/bin/env python3
"""Private runner helper for the versioned safe reusable workflow."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import signal
import subprocess  # noqa: TID251 -- reviewed CI integration https://github.com/spboyer/pycontainer-build/issues/167
import sys
import tomllib
from typing import Mapping


CONFIG_RELATIVE_PATH = Path(".github") / "pycontainer-build.toml"
CONFIG_SCHEMA = 1
MAX_CONFIG_BYTES = 64 * 1024
MAX_EVENT_BYTES = 1024 * 1024
MAX_PROFILE = 15
SUPPORTED_PYTHON_VERSIONS = frozenset({"3.11", "3.12", "3.13", "3.14"})
PROFILE_KEYS = frozenset(
    {
        "python-version",
        "tag",
        "base-image",
        "context",
        "push",
        "dry-run",
        "include-deps",
        "sbom",
    }
)
EVENT_KEYS = frozenset(
    {
        "schema",
        "event",
        "phase",
        "status",
        "reason",
        "caller_repository",
        "caller_run_id",
        "caller_run_attempt",
        "build_id",
        "profile",
    }
)
EVENT_SCHEMA = "pycontainer.github-actions/v1"
REPOSITORY_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
BUILD_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
PLACEHOLDER_PATTERN = re.compile(r"\{([a-z_]+)\}")
SAFE_PHASES = frozenset({"configuration", "environment", "build"})
SAFE_STATUSES = frozenset({"started", "success", "failure", "cancelled"})
SAFE_REASONS = frozenset(
    {
        "configuration_started",
        "invalid_configuration",
        "build_started",
        "build_completed",
        "build_failed",
        "environment_failed",
        "job_failed",
        "job_cancelled",
    }
)


class SafeWorkflowError(ValueError):
    """A fixed-message validation error safe to handle without echoing input."""


@dataclass(frozen=True)
class RuntimeContext:
    caller_repository: str
    caller_run_id: int
    caller_run_attempt: int
    caller_sha: str
    pull_request_number: int | None


@dataclass(frozen=True)
class BuildProfile:
    selector: int
    python_version: str
    tag: str
    base_image: str
    context: str
    push: bool
    dry_run: bool
    include_deps: bool
    sbom: str


def _positive_integer(value: str, field: str) -> int:
    if not value.isascii() or not value.isdigit():
        raise SafeWorkflowError(f"{field} is unavailable.")
    parsed = int(value)
    if parsed < 1:
        raise SafeWorkflowError(f"{field} is unavailable.")
    return parsed


def _profile_selector(value: int | str) -> int:
    if isinstance(value, bool):
        raise SafeWorkflowError("The profile selector is invalid.")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise SafeWorkflowError("The profile selector is invalid.") from None
    if str(parsed) != str(value) or not 0 <= parsed <= MAX_PROFILE:
        raise SafeWorkflowError("The profile selector is invalid.")
    return parsed


def _pull_request_number(environ: Mapping[str, str]) -> int | None:
    event_path = environ.get("GITHUB_EVENT_PATH")
    if not event_path:
        return None
    path = Path(event_path)
    try:
        if path.stat().st_size > MAX_EVENT_BYTES:
            return None
        event = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    pull_request = event.get("pull_request")
    if not isinstance(pull_request, dict):
        return None
    number = pull_request.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        return None
    return number


def runtime_context(environ: Mapping[str, str]) -> RuntimeContext:
    repository = environ.get("GITHUB_REPOSITORY", "")
    sha = environ.get("GITHUB_SHA", "")
    if not REPOSITORY_PATTERN.fullmatch(repository) or len(repository) > 200:
        raise SafeWorkflowError("The caller repository is unavailable.")
    if not SHA_PATTERN.fullmatch(sha):
        raise SafeWorkflowError("The caller commit is unavailable.")
    return RuntimeContext(
        caller_repository=repository,
        caller_run_id=_positive_integer(
            environ.get("GITHUB_RUN_ID", ""), "The caller run identifier"
        ),
        caller_run_attempt=_positive_integer(
            environ.get("GITHUB_RUN_ATTEMPT", ""), "The caller run attempt"
        ),
        caller_sha=sha,
        pull_request_number=_pull_request_number(environ),
    )


def _string_setting(table: dict[str, object], key: str, default: str | None) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or "\n" in value or "\r" in value or "\0" in value:
        raise SafeWorkflowError("The selected profile contains an invalid string.")
    if len(value.encode("utf-8")) > 1024:
        raise SafeWorkflowError("The selected profile contains an oversized string.")
    return value


def _boolean_setting(table: dict[str, object], key: str, default: bool) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise SafeWorkflowError("The selected profile contains an invalid boolean.")
    return value


def _expand_tag(tag: str, context: RuntimeContext) -> str:
    if not tag:
        raise SafeWorkflowError("The selected profile requires a tag.")
    replacements = {
        "caller_repository": context.caller_repository.lower(),
        "caller_sha": context.caller_sha,
    }
    if context.pull_request_number is not None:
        replacements["pull_request_number"] = str(context.pull_request_number)
    placeholders = PLACEHOLDER_PATTERN.findall(tag)
    if any(name not in replacements for name in placeholders):
        raise SafeWorkflowError("The selected profile uses an unavailable placeholder.")
    expanded = PLACEHOLDER_PATTERN.sub(lambda match: replacements[match.group(1)], tag)
    if "{" in expanded or "}" in expanded:
        raise SafeWorkflowError("The selected profile uses an invalid placeholder.")
    return expanded


def _relative_context(value: str) -> str:
    if not value or "\\" in value:
        raise SafeWorkflowError("The selected profile context is invalid.")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise SafeWorkflowError("The selected profile context is invalid.")
    return value


def load_profile(
    config_path: Path,
    selector: int | str,
    context: RuntimeContext,
) -> BuildProfile:
    selected = _profile_selector(selector)
    try:
        raw = config_path.read_bytes()
    except OSError:
        raise SafeWorkflowError(
            "The fixed workflow configuration is unavailable."
        ) from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise SafeWorkflowError("The fixed workflow configuration is oversized.")
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise SafeWorkflowError(
            "The fixed workflow configuration is invalid."
        ) from None
    schema = data.get("schema")
    if (
        set(data) != {"schema", "profiles"}
        or isinstance(schema, bool)
        or schema != CONFIG_SCHEMA
    ):
        raise SafeWorkflowError("The fixed workflow configuration schema is invalid.")
    profiles = data.get("profiles")
    if not isinstance(profiles, dict) or "0" not in profiles:
        raise SafeWorkflowError("The fixed workflow configuration requires profile 0.")
    for profile_key in profiles:
        _profile_selector(profile_key)
    table = profiles.get(str(selected))
    if not isinstance(table, dict):
        raise SafeWorkflowError("The selected profile is unavailable.")
    if not set(table).issubset(PROFILE_KEYS):
        raise SafeWorkflowError("The selected profile contains unsupported settings.")

    python_version = _string_setting(table, "python-version", "3.11")
    if python_version not in SUPPORTED_PYTHON_VERSIONS:
        raise SafeWorkflowError("The selected Python version is unsupported.")
    sbom = _string_setting(table, "sbom", "")
    if sbom not in {"", "spdx", "cyclonedx"}:
        raise SafeWorkflowError("The selected SBOM format is unsupported.")
    return BuildProfile(
        selector=selected,
        python_version=python_version,
        tag=_expand_tag(_string_setting(table, "tag", None), context),
        base_image=_string_setting(table, "base-image", "python:3.11-slim"),
        context=_relative_context(_string_setting(table, "context", ".")),
        push=_boolean_setting(table, "push", True),
        dry_run=_boolean_setting(table, "dry-run", False),
        include_deps=_boolean_setting(table, "include-deps", True),
        sbom=sbom,
    )


def build_argv(profile: BuildProfile) -> list[str]:
    arguments = [
        sys.executable,
        "-m",
        "pycontainer.cli",
        "build",
        "--tag",
        profile.tag,
        "--context",
        profile.context,
        "--base-image",
        profile.base_image,
    ]
    if profile.include_deps:
        arguments.append("--include-deps")
    if profile.sbom:
        arguments.extend(("--sbom", profile.sbom))
    if profile.push:
        arguments.append("--push")
    if profile.dry_run:
        arguments.append("--dry-run")
    arguments.append("--verbose")
    return arguments


def _append_environment(environ: Mapping[str, str], name: str, value: str) -> None:
    destination = environ.get("GITHUB_ENV")
    if not destination or "\n" in value or "\r" in value:
        raise SafeWorkflowError("The runner environment channel is unavailable.")
    with Path(destination).open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(f"{name}={value}\n")


def _append_output(environ: Mapping[str, str], name: str, value: str) -> None:
    destination = environ.get("GITHUB_OUTPUT")
    if not destination or "\n" in value or "\r" in value:
        raise SafeWorkflowError("The runner output channel is unavailable.")
    with Path(destination).open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(f"{name}={value}\n")


def _event(
    context: RuntimeContext,
    build_id: str,
    profile: int,
    *,
    phase: str,
    status: str,
    reason: str,
) -> dict[str, object]:
    if (
        not BUILD_ID_PATTERN.fullmatch(build_id)
        or phase not in {*SAFE_PHASES, "terminal"}
        or status not in SAFE_STATUSES
        or reason not in SAFE_REASONS
    ):
        raise SafeWorkflowError("The structured event is invalid.")
    event = {
        "schema": EVENT_SCHEMA,
        "event": "pycontainer_build",
        "phase": phase,
        "status": status,
        "reason": reason,
        "caller_repository": context.caller_repository,
        "caller_run_id": context.caller_run_id,
        "caller_run_attempt": context.caller_run_attempt,
        "build_id": build_id,
        "profile": profile,
    }
    if set(event) != EVENT_KEYS:
        raise SafeWorkflowError("The structured event is invalid.")
    return event


def emit_event(event: dict[str, object]) -> None:
    if set(event) != EVENT_KEYS:
        raise SafeWorkflowError("The structured event is invalid.")
    print(json.dumps(event, sort_keys=True, separators=(",", ":")), flush=True)


def _metadata(environ: Mapping[str, str]) -> tuple[RuntimeContext, str, int]:
    context = runtime_context(environ)
    build_id = environ.get("PYCONTAINER_SAFE_BUILD_ID", "")
    profile = _profile_selector(environ.get("PYCONTAINER_SAFE_PROFILE", ""))
    if not BUILD_ID_PATTERN.fullmatch(build_id):
        raise SafeWorkflowError("The build marker is unavailable.")
    return context, build_id, profile


def _set_terminal(environ: Mapping[str, str]) -> None:
    _append_environment(environ, "PYCONTAINER_SAFE_TERMINAL", "1")


def prepare(selector: int | str, environ: Mapping[str, str]) -> int:
    context = runtime_context(environ)
    selected = _profile_selector(selector)
    build_id = secrets.token_hex(16)
    _append_environment(environ, "PYCONTAINER_SAFE_BUILD_ID", build_id)
    _append_environment(environ, "PYCONTAINER_SAFE_PROFILE", str(selected))
    _append_environment(environ, "PYCONTAINER_SAFE_PHASE", "configuration")
    _append_environment(environ, "PYCONTAINER_SAFE_TERMINAL", "0")
    emit_event(
        _event(
            context,
            build_id,
            selected,
            phase="configuration",
            status="started",
            reason="configuration_started",
        )
    )
    workspace = Path(environ.get("GITHUB_WORKSPACE", ""))
    try:
        profile = load_profile(workspace / CONFIG_RELATIVE_PATH, selected, context)
    except SafeWorkflowError:
        emit_event(
            _event(
                context,
                build_id,
                selected,
                phase="terminal",
                status="failure",
                reason="invalid_configuration",
            )
        )
        _set_terminal(environ)
        print("::error::Safe workflow configuration is invalid.", flush=True)
        return 2
    _append_output(environ, "python-version", profile.python_version)
    return 0


def set_phase(phase: str, environ: Mapping[str, str]) -> int:
    if phase not in SAFE_PHASES:
        raise SafeWorkflowError("The workflow phase is invalid.")
    _metadata(environ)
    _append_environment(environ, "PYCONTAINER_SAFE_PHASE", phase)
    return 0


def _run_suppressed(arguments: list[str], cwd: Path) -> tuple[int, bool]:
    interrupted = False
    with open(os.devnull, "wb") as sink:
        process = subprocess.Popen(
            arguments,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=sink,
            start_new_session=True,
        )

        def relay(signum, _frame):
            nonlocal interrupted
            interrupted = True
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signum)
                except ProcessLookupError:
                    pass

        previous = {
            signum: signal.signal(signum, relay)
            for signum in (signal.SIGINT, signal.SIGTERM)
        }
        try:
            return process.wait(), interrupted
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)


def run_build(environ: Mapping[str, str]) -> int:
    context, build_id, selected = _metadata(environ)
    workspace = Path(environ.get("GITHUB_WORKSPACE", ""))
    try:
        profile = load_profile(workspace / CONFIG_RELATIVE_PATH, selected, context)
    except SafeWorkflowError:
        emit_event(
            _event(
                context,
                build_id,
                selected,
                phase="terminal",
                status="failure",
                reason="invalid_configuration",
            )
        )
        _set_terminal(environ)
        print("::error::Safe workflow configuration is invalid.", flush=True)
        return 2
    emit_event(
        _event(
            context,
            build_id,
            selected,
            phase="build",
            status="started",
            reason="build_started",
        )
    )
    try:
        return_code, interrupted = _run_suppressed(build_argv(profile), workspace)
    except KeyboardInterrupt:
        return_code, interrupted = 130, True
    if interrupted:
        status, reason = "cancelled", "job_cancelled"
        return_code = 130
    elif return_code:
        status, reason = "failure", "build_failed"
    else:
        status, reason = "success", "build_completed"
    emit_event(
        _event(
            context,
            build_id,
            selected,
            phase="terminal",
            status=status,
            reason=reason,
        )
    )
    _set_terminal(environ)
    return return_code


def finalize(status: str, environ: Mapping[str, str]) -> int:
    if environ.get("PYCONTAINER_SAFE_TERMINAL") == "1":
        return 0
    context, build_id, selected = _metadata(environ)
    phase = environ.get("PYCONTAINER_SAFE_PHASE", "")
    if status == "cancelled":
        event_status, reason = "cancelled", "job_cancelled"
    elif status == "failure":
        event_status = "failure"
        reason = {
            "configuration": "invalid_configuration",
            "environment": "environment_failed",
            "build": "build_failed",
        }.get(phase, "job_failed")
    else:
        raise SafeWorkflowError("The terminal status is invalid.")
    emit_event(
        _event(
            context,
            build_id,
            selected,
            phase="terminal",
            status=event_status,
            reason=reason,
        )
    )
    _set_terminal(environ)
    return 0


def main(
    argv: list[str] | None = None, environ: Mapping[str, str] | None = None
) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--profile", required=True)
    phase_parser = commands.add_parser("phase")
    phase_parser.add_argument("phase", choices=sorted(SAFE_PHASES))
    commands.add_parser("build")
    finalize_parser = commands.add_parser("finalize")
    finalize_parser.add_argument(
        "--status", required=True, choices=("failure", "cancelled")
    )
    args = parser.parse_args(argv)
    environment = os.environ if environ is None else environ
    try:
        if args.command == "prepare":
            return prepare(args.profile, environment)
        if args.command == "phase":
            return set_phase(args.phase, environment)
        if args.command == "build":
            return run_build(environment)
        return finalize(args.status, environment)
    except SafeWorkflowError:
        print("::error::Safe workflow runtime context is invalid.", flush=True)
        return 2
    except Exception:  # noqa: BLE001 -- final privacy boundary prevents leaking untrusted details https://github.com/spboyer/pycontainer-build/issues/167
        print("::error::Safe workflow helper failed.", flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
