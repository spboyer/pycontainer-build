"""Import a Dockerfile into pycontainer-build configuration (stdlib only)."""
import json
import os
import re
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

TABLE_NAME = "tool.pycontainer"
DEFAULT_SHELL = ["/bin/sh", "-c"]
SHELL_FORM_PREFIX = DEFAULT_SHELL

# Linux generic signal numbers (amd64/arm64), matching Docker's Linux table.
LINUX_SIGNAL_NUMBERS = {
    1: "SIGHUP", 2: "SIGINT", 3: "SIGQUIT", 4: "SIGILL", 5: "SIGTRAP", 6: "SIGABRT",
    7: "SIGBUS", 8: "SIGFPE", 9: "SIGKILL", 10: "SIGUSR1", 11: "SIGSEGV", 12: "SIGUSR2",
    13: "SIGPIPE", 14: "SIGALRM", 15: "SIGTERM", 16: "SIGSTKFLT", 17: "SIGCHLD",
    18: "SIGCONT", 19: "SIGSTOP", 20: "SIGTSTP", 21: "SIGTTIN", 22: "SIGTTOU",
    23: "SIGURG", 24: "SIGXCPU", 25: "SIGXFSZ", 26: "SIGVTALRM", 27: "SIGPROF",
    28: "SIGWINCH", 29: "SIGIO", 30: "SIGPWR", 31: "SIGSYS", 34: "SIGRTMIN", 64: "SIGRTMAX",
    **{34 + n: f"SIGRTMIN+{n}" for n in range(1, 16)},
    **{64 - n: f"SIGRTMAX-{n}" for n in range(1, 15)},
}
# Linux alias names that Docker accepts, mapped to their canonical SIGNAME.
SIGNAL_ALIASES = {"SIGIOT": "SIGABRT", "SIGCLD": "SIGCHLD", "SIGPOLL": "SIGIO"}

# Instructions with no pycontainer equivalent, and what to do instead.
UNSUPPORTED_ADVICE = {
    "RUN": "pycontainer does not execute commands; install dependencies on the host "
           "and use include_deps = true / requirements_file instead",
    "COPY": "files come from context_dir via include_paths/exclude_paths; "
            "copy destinations and --chown/--chmod are not supported",
    "ADD": "files come from context_dir via include_paths/exclude_paths; "
           "remote URLs, archive extraction and --chown are not supported",
    "HEALTHCHECK": "health checks are not supported; configure them in your runtime",
    "VOLUME": "only absolute container paths are imported, as image metadata",
    "SHELL": "only exec-form SHELL is applied, to later shell-form CMD/ENTRYPOINT",
    "STOPSIGNAL": "only Linux signal names or numbers are imported",
    "ONBUILD": "ONBUILD triggers are not supported",
    "MAINTAINER": "deprecated; add a maintainer entry under [tool.pycontainer.labels] if needed",
}

DIAGNOSTIC_KINDS = {
    "PCI-SYNTAX-IGNORED": "info",
    "PCI-ARG-ESCAPED-DOLLAR": "unverified",
    "PCI-ARG-UNDEFINED": "unverified",
    "PCI-ARG-DEFAULT-EXPANSION": "unverified",
    "PCI-ARG-NO-DEFAULT": "lossy",
    "PCI-MULTI-STAGE": "unsupported",
    "PCI-NON-FINAL-INSTRUCTION": "unsupported",
    "PCI-FROM-UNDEFINED-ARG": "lossy",
    "PCI-FROM-STAGE": "unsupported",
    "PCI-FROM-SCRATCH": "unsupported",
    "PCI-FROM-PLATFORM-UNDEFINED": "unverified",
    "PCI-UNDEFINED-VARIABLE": "lossy",
    "PCI-ARG-INHERITANCE": "unverified",
    "PCI-EXPOSE-UDP": "unsupported",
    "PCI-EXPOSE-INVALID": "lossy",
    "PCI-SHELL-FORM": "info",
    "PCI-SHELL-DISTROLESS": "unverified",
    "PCI-SHELL-INVALID": "lossy",
    "PCI-SHELL-PARTIAL": "lossy",
    "PCI-STOPSIGNAL-INVALID": "unsupported",
    "PCI-STOPSIGNAL-MAPPED": "info",
    "PCI-VOLUME-EMPTY": "lossy",
    "PCI-VOLUME-INVALID": "lossy",
    "PCI-VOLUME-METADATA": "info",
    "PCI-INSTRUCTION-UNSUPPORTED": "unsupported",
    "PCI-INSTRUCTION-UNKNOWN": "unsupported",
}


@dataclass
class Instruction:
    name: str
    args: str
    line: int


@dataclass
class Stage:
    base: str
    name: Optional[str]
    platform: Optional[str]
    line: int
    instructions: List[Instruction] = field(default_factory=list)


@dataclass
class ParsedDockerfile:
    directives: Dict[str, str]
    global_args: List[Instruction]
    stages: List[Stage]


@dataclass(frozen=True)
class Diagnostic:
    code: str
    severity: str
    kind: str
    line: Optional[int]
    instruction: Optional[str]
    message: str
    json_message: str


@dataclass
class ImportResult:
    config: Dict[str, object]
    diagnostics: List[Diagnostic]

    @property
    def warnings(self) -> List[str]:
        return [item.message for item in self.diagnostics if item.severity == "warning"]

    @property
    def notes(self) -> List[str]:
        return [item.message for item in self.diagnostics if item.severity == "note"]


def parse_dockerfile(text: str) -> ParsedDockerfile:
    """Parse Dockerfile text into stages, honoring directives and continuations."""
    lines = text.lstrip("\ufeff").splitlines()
    directives: Dict[str, str] = {}
    idx = 0
    while idx < len(lines):
        m = re.match(r"^\s*#\s*([A-Za-z]+)\s*=\s*(\S+)\s*$", lines[idx])
        if not m:
            break
        directives[m.group(1).lower()] = m.group(2)
        idx += 1
    escape = directives.get("escape", "\\")

    instructions: List[Instruction] = []
    n = len(lines)
    while idx < n:
        raw = lines[idx]
        start = idx + 1
        idx += 1
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        buf = raw.rstrip()
        while buf.endswith(escape):
            buf = buf[:-1]
            while idx < n and (not lines[idx].strip() or lines[idx].lstrip().startswith("#")):
                idx += 1
            if idx >= n:
                break
            buf += lines[idx].rstrip()
            idx += 1
        parts = buf.strip().split(None, 1)
        name = parts[0].upper()
        args = parts[1] if len(parts) > 1 else ""
        heredocs = re.findall(r"<<-?\s*[\"']?(\w+)[\"']?", args)
        for delim in heredocs:
            while idx < n:
                done = lines[idx].strip() == delim
                idx += 1
                if done:
                    break
        instructions.append(Instruction(name, args, start))

    global_args: List[Instruction] = []
    stages: List[Stage] = []
    for ins in instructions:
        if ins.name == "FROM":
            stages.append(_parse_from(ins))
        elif stages:
            stages[-1].instructions.append(ins)
        elif ins.name == "ARG":
            global_args.append(ins)
        else:
            raise ValueError(
                f"Line {ins.line}: {ins.name} appears before the first FROM instruction."
            )
    if not stages:
        raise ValueError("Dockerfile contains no FROM instruction.")
    return ParsedDockerfile(directives, global_args, stages)


def _parse_from(ins: Instruction) -> Stage:
    tokens = ins.args.split()
    platform = None
    while tokens and tokens[0].startswith("--"):
        flag = tokens.pop(0)
        if flag.startswith("--platform="):
            platform = flag.split("=", 1)[1]
    if not tokens:
        raise ValueError(f"Line {ins.line}: FROM requires an image.")
    name = None
    if len(tokens) >= 3 and tokens[1].upper() == "AS":
        name = tokens[2]
    return Stage(tokens[0], name, platform, ins.line)


def substitute(value: str, variables: Dict[str, str]) -> Tuple[str, List[str]]:
    """Expand $VAR, ${VAR}, ${VAR:-default} and ${VAR:+alt}; return unresolved names."""
    missing: List[str] = []

    def repl(m: re.Match) -> str:
        if m.group(0).startswith("\\"):
            return m.group(0)[1:]
        name = m.group("name") or m.group("braced")
        op, word = m.group("op"), m.group("word") or ""
        val = variables.get(name)
        if op in (":-", "-"):
            return val if val else word
        if op in (":+", "+"):
            return word if val else ""
        if val is None:
            missing.append(name)
            return ""
        return val

    pattern = re.compile(
        r"\\\$|\$(?:(?P<name>[A-Za-z_]\w*)|\{(?P<braced>[A-Za-z_]\w*)"
        r"(?:(?P<op>:-|:\+|-|\+)(?P<word>[^}]*))?\})"
    )
    return pattern.sub(repl, value), missing


def _split_words(value: str) -> List[str]:
    try:
        return shlex.split(value)
    except ValueError:
        return value.split()


def _parse_key_values(args: str) -> List[Tuple[str, Optional[str]]]:
    """Parse `K=V K2="v 2"` or legacy `K value` forms."""
    words = _split_words(args)
    if words and "=" not in words[0]:
        rest = args.split(None, 1)
        return [(rest[0], rest[1].strip() if len(rest) > 1 else "")]
    pairs: List[Tuple[str, Optional[str]]] = []
    for word in words:
        key, sep, val = word.partition("=")
        pairs.append((key, val if sep else None))
    return pairs


def validate_shell(shell: object, source: str = "shell") -> List[str]:
    """Return a copy of shell if it is a usable exec-form shell array, else raise ValueError."""
    if (
        not isinstance(shell, list)
        or not shell
        or not all(isinstance(part, str) for part in shell)
        or not shell[0].strip()
        or any("\x00" in part for part in shell)
    ):
        raise ValueError(
            f"{source} must be a non-empty JSON array of strings with a non-empty "
            f"executable first and no NUL characters, e.g. [\"/bin/bash\", \"-c\"]; got {shell!r}."
        )
    return list(shell)


def parse_shell_option(value: str) -> List[str]:
    """Parse the import --shell JSON array option."""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--shell must be a JSON array of strings: {exc}.") from exc
    return validate_shell(parsed, "--shell")


def _exec_form(args: str) -> Optional[List[str]]:
    stripped = args.strip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, list) and all(isinstance(p, str) for p in parsed):
            return parsed
    return None


def _command_list(args: str, shell: Optional[List[str]] = None) -> List[str]:
    exec_form = _exec_form(args)
    if exec_form is not None:
        return exec_form
    return list(shell or DEFAULT_SHELL) + [args.strip()]


def _import_stop_signal(value: str) -> Optional[str]:
    """Map a Dockerfile STOPSIGNAL value to a canonical SIGNAME, as Docker parses it."""
    from .config import STOP_SIGNALS

    raw = value.strip().upper()
    if raw.isdigit():
        return LINUX_SIGNAL_NUMBERS.get(int(raw))
    name = raw if raw.startswith("SIG") else "SIG" + raw
    name = SIGNAL_ALIASES.get(name, name)
    return name if name in STOP_SIGNALS else None


def _volume_paths(args: str) -> List[str]:
    exec_form = _exec_form(args)
    return exec_form if exec_form is not None else args.split()


def import_dockerfile(
    text: str,
    build_args: Optional[Dict[str, str]] = None,
    shell: Optional[List[str]] = None,
    *,
    strict_diagnostics: bool = False,
) -> ImportResult:
    """Map a Dockerfile to [tool.pycontainer] settings plus explicit warnings."""
    from .config import validate_user, validate_volume

    current_shell = validate_shell(shell, "shell") if shell is not None else list(DEFAULT_SHELL)
    parsed = parse_dockerfile(text)
    overrides = dict(build_args or {})
    diagnostics: List[Diagnostic] = []
    config: Dict[str, object] = {}

    def _diag(
        code: str, location: Optional[Tuple[int, str]], message: str, *,
        severity: str = "warning", json_message: Optional[str] = None,
    ) -> None:
        line, instruction = location if location is not None else (None, None)
        diagnostics.append(Diagnostic(
            code, severity, DIAGNOSTIC_KINDS[code], line, instruction, message,
            message if json_message is None else json_message,
        ))

    if "syntax" in parsed.directives:
        _diag("PCI-SYNTAX-IGNORED", None,
              f"Parser directive syntax={parsed.directives['syntax']} was read and ignored.",
              severity="note")

    def warn_unverified_arg_escape(ins: Instruction, key: str) -> None:
        escape = parsed.directives.get("escape", "\\")
        if strict_diagnostics and key not in overrides and f"{escape}$" in ins.args:
            _diag("PCI-ARG-ESCAPED-DOLLAR", (ins.line, ins.name),
                f"Line {ins.line}: ARG {key} has an escaped dollar; default translation "
                "is not verified. Supply --build-arg."
            )

    global_vars: Dict[str, str] = {}
    for ins in parsed.global_args:
        for key, val in _parse_key_values(ins.args):
            warn_unverified_arg_escape(ins, key)
            if strict_diagnostics and val is not None and key not in overrides:
                expanded, missing = substitute(val, global_vars)
                for name in missing:
                    _diag("PCI-ARG-UNDEFINED", (ins.line, ins.name),
                          f"Line {ins.line}: ARG {key} references undefined variable {name}.")
                if not missing and expanded != val:
                    _diag("PCI-ARG-DEFAULT-EXPANSION", (ins.line, ins.name),
                        f"Line {ins.line}: ARG {key} default expansion is not verified; "
                        "supply --build-arg."
                    )
            global_vars[key] = overrides.get(key, val if val is not None else "")
            if (val is None or (strict_diagnostics and ins.args.strip() == key)) and key not in overrides:
                _diag("PCI-ARG-NO-DEFAULT", (ins.line, ins.name),
                      f"Line {ins.line}: ARG {key} has no default; treated as empty.")

    final = parsed.stages[-1]
    from_location = (final.line, "FROM")
    if len(parsed.stages) > 1:
        names = ", ".join(s.name or f"#{i}" for i, s in enumerate(parsed.stages[:-1]))
        _diag("PCI-MULTI-STAGE", from_location,
            f"Multi-stage build: only the final stage (line {final.line}) is imported; "
            f"earlier stages ({names}) are not built or copied from.",
            json_message=f"Multi-stage build: only the final stage (line {final.line}) is imported; "
                         "earlier stages are not built or copied from.",
        )
        for stage in parsed.stages[:-1]:
            for ins in stage.instructions:
                if ins.name in UNSUPPORTED_ADVICE:
                    _diag("PCI-NON-FINAL-INSTRUCTION", (ins.line, ins.name),
                        f"Line {ins.line}: {ins.name} in non-final stage ignored."
                    )

    base, missing = substitute(final.base, global_vars)
    for name in missing:
        _diag("PCI-FROM-UNDEFINED-ARG", from_location,
              f"Line {final.line}: FROM references undefined ARG {name}.")
    earlier = {s.name for s in parsed.stages[:-1] if s.name}
    if base in earlier:
        _diag("PCI-FROM-STAGE", from_location,
            f"Line {final.line}: FROM {base} references an earlier stage; "
            "set base_image manually to a registry image.",
            json_message=f"Line {final.line}: FROM references an earlier stage; "
                         "set base_image manually to a registry image.",
        )
    elif base.lower() == "scratch":
        _diag("PCI-FROM-SCRATCH", from_location,
            f"Line {final.line}: FROM scratch is not supported; "
            "base_image must be a registry image."
        )
    elif base:
        config["base_image"] = base
    if final.platform:
        platform, missing = substitute(final.platform, global_vars)
        if strict_diagnostics:
            for name in missing:
                _diag("PCI-FROM-PLATFORM-UNDEFINED", from_location,
                    f"Line {final.line}: FROM --platform could not resolve ARG {name}; "
                    "use a literal platform."
                )
        config["platform"] = platform

    variables = dict(global_vars)
    stage_args: Dict[str, str] = {}
    env: Dict[str, str] = {}
    labels: Dict[str, str] = {}
    ports: List[int] = []
    volumes: List[str] = []
    workdir = "/"
    workdir_set = False

    def expand(ins: Instruction, value: str) -> str:
        out, miss = substitute(value, variables)
        for name in miss:
            _diag("PCI-UNDEFINED-VARIABLE", (ins.line, ins.name),
                  f"Line {ins.line}: {ins.name} references undefined variable {name}.")
        return out

    for ins in final.instructions:
        name = ins.name
        location = (ins.line, name)
        if name == "ARG":
            for key, val in _parse_key_values(ins.args):
                warn_unverified_arg_escape(ins, key)
                if strict_diagnostics and ins.args.strip() == key and key not in overrides:
                    _diag("PCI-ARG-INHERITANCE", location,
                        f"Line {ins.line}: ARG {key} has no explicit default; "
                        "stage ARG inheritance is not verified. Supply --build-arg."
                    )
                if key in overrides:
                    stage_args[key] = overrides[key]
                elif val is not None:
                    stage_args[key], missing = substitute(val, variables)
                    if strict_diagnostics:
                        for item in missing:
                            _diag("PCI-ARG-UNDEFINED", location,
                                  f"Line {ins.line}: ARG {key} references undefined variable {item}.")
                elif key in global_vars:
                    stage_args[key] = global_vars[key]
                else:
                    stage_args[key] = ""
                    _diag("PCI-ARG-NO-DEFAULT", location,
                          f"Line {ins.line}: ARG {key} has no default; treated as empty.")
                variables[key] = stage_args[key]
        elif name == "ENV":
            for key, val in _parse_key_values(expand(ins, ins.args)):
                env[key] = val or ""
                variables[key] = env[key]
        elif name == "LABEL":
            for key, val in _parse_key_values(expand(ins, ins.args)):
                labels[key] = val or ""
        elif name == "WORKDIR":
            path = expand(ins, ins.args).strip()
            if not path.startswith("/"):
                path = f"{workdir.rstrip('/')}/{path}"
            workdir, workdir_set = path, True
        elif name == "EXPOSE":
            for token in expand(ins, ins.args).split():
                port, _, proto = token.partition("/")
                if proto.lower() == "udp":
                    _diag("PCI-EXPOSE-UDP", location,
                          f"Line {ins.line}: EXPOSE {token} is UDP; only TCP ports are imported.",
                          json_message=f"Line {ins.line}: EXPOSE specifies UDP; only TCP ports are imported.")
                elif re.fullmatch(r"\d+", port):
                    if int(port) not in ports:
                        ports.append(int(port))
                else:
                    _diag("PCI-EXPOSE-INVALID", location,
                          f"Line {ins.line}: EXPOSE {token} is not a numeric port; skipped.",
                          json_message=f"Line {ins.line}: EXPOSE has a non-numeric port; skipped.")
        elif name in ("CMD", "ENTRYPOINT"):
            key = "cmd" if name == "CMD" else "entrypoint"
            config[key] = _command_list(ins.args, current_shell)
            if _exec_form(ins.args) is None:
                _diag("PCI-SHELL-FORM", location,
                    f"Line {ins.line}: {name} shell form converted to {current_shell} + command "
                    "(text kept verbatim; the shell must exist in the target image).",
                    severity="note",
                )
                if "distroless" in str(config.get("base_image", "")).lower():
                    _diag("PCI-SHELL-DISTROLESS", location,
                        f"Line {ins.line}: {name} shell form needs {current_shell[0]}, which "
                        "distroless images usually lack; use exec form instead."
                    )
        elif name == "SHELL":
            try:
                current_shell = validate_shell(_exec_form(ins.args), "SHELL")
            except ValueError:
                _diag("PCI-SHELL-INVALID", location,
                    f"Line {ins.line}: SHELL must be a JSON array of strings with a non-empty "
                    "executable; ignored."
                )
            else:
                _diag("PCI-SHELL-PARTIAL", location,
                    f"Line {ins.line}: SHELL {current_shell} applied only to later shell-form "
                    "CMD/ENTRYPOINT conversion; RUN is not executed, and the shell is not "
                    "recorded in the image config or inherited by images built from it."
                )
        elif name == "STOPSIGNAL":
            value = expand(ins, ins.args).strip()
            signal = _import_stop_signal(value)
            if signal is None:
                _diag("PCI-STOPSIGNAL-INVALID", location,
                    f"Line {ins.line}: STOPSIGNAL {value!r} is not a recognized Linux signal; skipped.",
                    json_message=f"Line {ins.line}: STOPSIGNAL is not a recognized Linux signal; skipped.",
                )
            else:
                config["stop_signal"] = signal
                if signal != value:
                    _diag("PCI-STOPSIGNAL-MAPPED", location,
                          f"Line {ins.line}: STOPSIGNAL {value} mapped to {signal}.",
                          severity="note",
                          json_message=f"Line {ins.line}: STOPSIGNAL mapped to {signal}.")
        elif name == "VOLUME":
            paths = _volume_paths(expand(ins, ins.args))
            if not paths:
                _diag("PCI-VOLUME-EMPTY", location, f"Line {ins.line}: VOLUME has no paths; skipped.")
                continue
            for path in paths:
                candidate = path.rstrip("/") or path
                try:
                    validate_volume(candidate)
                except ValueError:
                    _diag("PCI-VOLUME-INVALID", location,
                        f"Line {ins.line}: VOLUME {path!r} is not a normalized absolute, "
                        "non-root container path (relative or unsafe); skipped.",
                        json_message=f"Line {ins.line}: VOLUME has a relative or unsafe path; skipped.",
                    )
                    continue
                if candidate not in volumes:
                    volumes.append(candidate)
            _diag("PCI-VOLUME-METADATA", location,
                f"Line {ins.line}: VOLUME imported as image metadata only; no mount is created.",
                severity="note",
            )
        elif name == "USER":
            value, unresolved = substitute(ins.args, variables)
            if unresolved:
                raise ValueError(
                    f"Line {ins.line}: USER references undefined variable(s) "
                    f"{', '.join(sorted(set(unresolved)))}; declare them with ARG or ENV."
                )
            if not value.strip():
                raise ValueError(f"Line {ins.line}: USER expands to an empty value.")
            try:
                validate_user(value)
            except ValueError as exc:
                raise ValueError(f"Line {ins.line}: USER is invalid: {exc}") from None
            config["user"] = value
        elif name == "MAINTAINER":
            _diag("PCI-INSTRUCTION-UNSUPPORTED", location,
                  f"Line {ins.line}: MAINTAINER unsupported: {UNSUPPORTED_ADVICE[name]}.")
        elif name in UNSUPPORTED_ADVICE:
            detail = UNSUPPORTED_ADVICE[name]
            if name in ("COPY", "ADD") and re.search(r"--from=", ins.args):
                detail = "copying from another stage or image is not supported; " + detail
            _diag("PCI-INSTRUCTION-UNSUPPORTED", location, f"Line {ins.line}: {name} unsupported: {detail}.")
        else:
            _diag("PCI-INSTRUCTION-UNKNOWN", location, f"Line {ins.line}: unknown instruction {name} ignored.")

    if workdir_set:
        config["workdir"] = workdir
    if env:
        config["env"] = env
    if labels:
        config["labels"] = labels
    if ports:
        config["exposed_ports"] = ports
    if volumes:
        config["volumes"] = volumes
    return ImportResult(config, diagnostics)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    # Imported Dockerfile values are already resolved; preserve runtime dollars.
    return json.dumps(str(value).replace("$", "$$"), ensure_ascii=False)


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key)


def render_toml(config: Dict[str, object]) -> str:
    """Render config as [tool.pycontainer] with env/labels sub-tables."""
    scalars = {k: v for k, v in config.items() if not isinstance(v, dict)}
    out = [f"[{TABLE_NAME}]"]
    out += [f"{k} = {_toml_value(v)}" for k, v in scalars.items()]
    for table in ("env", "labels"):
        values = config.get(table)
        if isinstance(values, dict) and values:
            out += ["", f"[{TABLE_NAME}.{table}]"]
            out += [f"{_toml_key(k)} = {_toml_value(v)}" for k, v in values.items()]
    return "\n".join(out) + "\n"


def merge_into_pyproject(existing: str, snippet: str) -> str:
    """Replace any [tool.pycontainer*] tables in existing text with snippet."""
    # Keep float tokens comparable, including NaN, when checking unrelated values.
    original = tomllib.loads(existing, parse_float=lambda value: (value,))
    kept: List[str] = []
    trailing: List[str] = []
    skipping = False
    lines = existing.split("\n")
    segment_start = 0

    def complete_prefix(start: int, end: int) -> bool:
        prefix = "\n".join(lines[start:end]) + ("\n" if end > start else "")
        try:
            tomllib.loads(prefix)
        except tomllib.TOMLDecodeError:
            return False
        return True

    for index, line in enumerate(lines):
        if line.lstrip().startswith("["):
            try:
                header = tomllib.loads(line.rstrip("\r"))
            except tomllib.TOMLDecodeError:
                header = None
            if header is not None:
                tool = header.get("tool")
                is_target = isinstance(tool, dict) and "pycontainer" in tool
                if is_target != skipping:
                    # A header-like line inside a multiline value has an incomplete prefix.
                    is_header = complete_prefix(segment_start, index)
                    if not is_header and segment_start:
                        # Array-of-tables fragments may need earlier context.
                        is_header = complete_prefix(0, index)
                    if is_header:
                        if skipping:
                            kept.extend(trailing)
                        trailing.clear()
                        skipping = is_target
                        segment_start = index
        if skipping:
            if not line.strip() or line.lstrip().startswith("#"):
                trailing.append(line)
            else:
                trailing.clear()
        else:
            kept.append(line)
    if skipping:
        kept.extend(trailing)
    base = "\n".join(kept).rstrip()
    merged = (base + "\n\n" if base else "") + snippet
    try:
        updated = tomllib.loads(merged, parse_float=lambda value: (value,))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Cannot safely merge [tool.pycontainer]: {exc}") from exc
    for data in (original, updated):
        tool = data.get("tool")
        if isinstance(tool, dict):
            tool.pop("pycontainer", None)
            if not tool:
                data.pop("tool")
    if original != updated:
        raise ValueError("Cannot safely merge [tool.pycontainer] without changing unrelated TOML.")
    return merged


def format_report(result: ImportResult, source: str) -> str:
    lines = [f"Migration report for {source}", ""]
    imported = ", ".join(result.config) or "(nothing)"
    lines.append(f"Imported settings: {imported}")
    for note in result.notes:
        lines.append(f"  note: {note}")
    if result.warnings:
        lines += ["", f"Warnings ({len(result.warnings)}):"]
        lines += [f"  WARNING: {w}" for w in result.warnings]
    else:
        lines += ["", "No warnings."]
    return "\n".join(lines)


def _same_file(first: Path, second: Path) -> bool:
    if first.resolve() == second.resolve():
        return True
    try:
        return os.path.samefile(first, second)
    except FileNotFoundError:
        return False


def _write_diagnostics(
    path: Path, result: ImportResult, source: str, strict: bool, outcome: str,
    build_args: Iterable[Tuple[str, str]],
) -> None:
    replacements = {value: f"<build-arg:{key}>" for key, value in build_args if value}
    # Match longer values first and never re-process a placeholder.
    pattern = re.compile("|".join(map(re.escape, sorted(replacements, key=len, reverse=True)))) \
        if replacements else None

    def redact(message: str) -> str:
        return pattern.sub(lambda match: replacements[match[0]], message) if pattern else message

    payload = {
        "schema": "pycontainer.import-diagnostics",
        "version": 1,
        "source": redact(source),
        "strict": strict,
        "outcome": outcome,
        "summary": {"notes": len(result.notes), "warnings": len(result.warnings)},
        "diagnostics": [
            {
                "code": item.code,
                "severity": item.severity,
                "kind": item.kind,
                "line": item.line,
                "instruction": redact(item.instruction) if item.instruction is not None else None,
                "message": redact(item.json_message),
            }
            for item in result.diagnostics
        ],
    }
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=False) + "\n",
                        encoding="utf-8", newline="\n")
    except OSError as exc:
        raise ValueError(f"Could not write import diagnostics: {exc}") from exc


def run_import_streams(
    dockerfile: Path,
    output: Optional[Path],
    force: bool = False,
    build_args: Optional[Dict[str, str]] = None,
    shell: Optional[List[str]] = None,
    *,
    strict: bool = False,
    toml_only: bool = False,
    diagnostics_json: Optional[Path] = None,
    diagnostics_build_args: Optional[List[Tuple[str, str]]] = None,
) -> Tuple[str, str, int]:
    """Run the import; return (stdout, stderr, exit code)."""
    if diagnostics_json is not None:
        for other, label in ((dockerfile, "the Dockerfile"), (output, "--output")):
            if other is None:
                continue
            try:
                collision = _same_file(diagnostics_json, other)
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"Could not compare --diagnostics-json with {label}: {exc}") from exc
            if collision:
                raise ValueError(f"--diagnostics-json and {label} must name different files.")
    if not dockerfile.is_file():
        raise FileNotFoundError(f"Dockerfile not found: {dockerfile}")
    result = import_dockerfile(
        dockerfile.read_text(encoding="utf-8"), build_args, shell,
        strict_diagnostics=strict,
    )
    report = format_report(result, str(dockerfile))

    def write_diagnostics(outcome: str) -> None:
        if diagnostics_json is not None:
            _write_diagnostics(
                diagnostics_json, result, str(dockerfile), strict, outcome,
                (build_args or {}).items() if diagnostics_build_args is None else diagnostics_build_args,
            )

    if strict and result.warnings:
        write_diagnostics("strict-failed")
        message = f"{report}\n\nStrict mode: warnings found; configuration not emitted or written."
        return ("", message, 3) if toml_only else (message, "", 3)

    snippet = render_toml(result.config)
    if output is None:
        write_diagnostics("emitted")
        if toml_only:
            return snippet, report, 0
        return f"{report}\n\n{snippet}", "", 0
    if output.exists() and not force:
        write_diagnostics("refused")
        if toml_only:
            return "", f"{report}\n\nRefusing to overwrite existing {output}; use --force to merge.", 1
        return (
            f"{report}\n\nRefusing to overwrite existing {output}; "
            f"use --force to merge, or copy this snippet:\n\n{snippet}",
            "",
            1,
        )
    outcome = "refused"
    try:
        if output.exists():
            existing = output.read_text(encoding="utf-8")
            if "build" in tomllib.loads(existing):
                raise ValueError(
                    f"{output} already defines [build]; refusing to add [tool.pycontainer] "
                    "because a config file must use exactly one pycontainer table. "
                    "Move the settings by hand or write to a new file."
                )
            content = merge_into_pyproject(existing, snippet)
        else:
            content = snippet
        output.write_text(content, encoding="utf-8")
        outcome = "written"
    finally:
        write_diagnostics(outcome)
    message = f"{report}\n\nWrote {output}"
    return ("", message, 0) if toml_only else (message, "", 0)


def run_import(
    dockerfile: Path,
    output: Optional[Path],
    force: bool = False,
    build_args: Optional[Dict[str, str]] = None,
    shell: Optional[List[str]] = None,
) -> Tuple[str, int]:
    """Run the import; return (message for stdout, exit code)."""
    stdout, _, code = run_import_streams(dockerfile, output, force, build_args, shell)
    return stdout, code
