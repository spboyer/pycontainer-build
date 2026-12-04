"""Docker Registry v2 API client implementation."""
import base64
import hashlib
import http.client
import ipaddress
import json
import logging
import math
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import BinaryIO, Callable, Dict, Iterable, List, Optional, Tuple, Union

from .blob_store import (
    BlobIntegrityError,
    blob_matches,
    create_temporary_file,
    digest_filename,
    hash_file,
    publish_content_addressed,
)


DEFAULT_REQUEST_TIMEOUT_SECONDS = 30
MAX_REQUEST_RETRIES = 2
MAX_RETRY_DELAY_SECONDS = 5
RETRY_BACKOFF_SECONDS = 0.25
TRANSFER_CHUNK_SIZE = 1024 * 1024
MAX_ERROR_BODY_BYTES = 4096
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_ARTIFACT_CONTROL_RESPONSE_BYTES = 64 * 1024
RETRYABLE_STATUSES = {408, 429, 500, 502, 503, 504}
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MANIFEST_ACCEPT = (
    "application/vnd.oci.image.manifest.v1+json,"
    "application/vnd.docker.distribution.manifest.v2+json,"
    "application/vnd.oci.image.index.v1+json,"
    "application/vnd.docker.distribution.manifest.list.v2+json"
)
MAX_REPORTED_ERRORS = 5
MAX_ERROR_TEXT_CHARS = 200
LOW_RATE_LIMIT_REMAINING = 10
QUOTA_STATUSES = {413, 507}
MAX_TAG_PAGES = 10_000
MAX_LISTED_TAGS = 100_000
MAX_REFERRER_PAGES = 32
MAX_REFERRER_DESCRIPTORS = 1_000
MAX_REFERRER_LINK_BYTES = 16 * 1024
DOCKER_HUB_ALIASES = frozenset({"docker.io", "index.docker.io", "registry-1.docker.io"})
SENSITIVE_HEADERS = ("Authorization", "Proxy-Authorization", "Cookie")
BLOB_REGISTRY_ATTRIBUTE = "_pycontainer_blob_registry"

logger = logging.getLogger(__name__)

_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_NEXT_LINK = re.compile(
    r'<([^>]*)>\s*;[^,]*?\brel=(?:"next"|next)(?=\s*(?:[;,]|$))', re.IGNORECASE
)
_LINK_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_AUTH_SCHEME_VALUE = re.compile(r"(?i)(bearer|basic)\s+[^\s\"',;]+")
_TEXT_URL = re.compile(r"""(?i)\bhttps?://[^\s"'<>]+""")
_SECRET_FIELD_VALUE = re.compile(
    r"(?i)(\b(?:access_token|refresh_token|id_token|token|username|password|"
    r"secret|authorization)\b[\"']?\s*[:=]\s*)"
    r"""(?:"(?:\\[\s\S]|[^"\\])*"?|'(?:\\[\s\S]|[^'\\])*'?|[^\s,;}&]+)"""
)
_QUOTA_TEXT = re.compile(
    r"(?i)quota|storage limit|storage capacity|insufficient storage|too large"
)


class RegistryRequestError(RuntimeError):
    """Raised when a registry request fails operationally."""

    def __init__(self, message: str, *, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class RegistryHTTPError(RegistryRequestError):
    """A registry returned an explicit unsuccessful HTTP response."""

    def __init__(self, status: int, message: str):
        super().__init__(message, status=status)


class RegistryConnectionError(RegistryRequestError):
    """Raised when a registry cannot be reached after the retry budget."""


class RegistryAuthenticationError(RegistryRequestError):
    """Raised when registry credentials cannot be exchanged or applied."""


class RegistryAuthenticationConnectionError(
    RegistryAuthenticationError, RegistryConnectionError
):
    """Raised when a token realm cannot be reached after the retry budget."""


class RegistryNotFoundError(RegistryRequestError):
    """Raised when a requested registry manifest does not exist."""

    def __init__(self, message: str, *, status: Optional[int] = None):
        super().__init__(f"{message} (manifest not found).", status=status)


class RegistryManifestFormatError(RegistryRequestError):
    """Raised when a registry manifest cannot be decoded as a JSON object."""


class RegistryRateLimitError(RegistryRequestError):
    """Raised when a registry rejects requests because of a rate limit."""

    def __init__(self, message: str, retry_after_seconds: Optional[float] = None,
                 *, status: Optional[int] = None):
        super().__init__(message, status=status)
        self.retry_after_seconds = retry_after_seconds


class RegistryQuotaError(RegistryRequestError):
    """Raised when a registry rejects an upload for size or storage quota."""

    def __init__(self, message: str, blob_size: Optional[int] = None,
                 *, status: Optional[int] = None):
        super().__init__(message, status=status)
        self.blob_size = blob_size


class RegistryDeletionUnsupportedError(RegistryRequestError):
    """Raised when a registry refuses manifest deletion as unsupported."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Prevent forwarding registry authorization across redirects."""

    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def is_loopback_host(host: Optional[str]) -> bool:
    """Return whether a URL hostname is a literal loopback name or address."""
    if not host:
        return False
    host = host.strip("[]").lower()
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_loopback or bool(mapped and mapped.is_loopback)


def _origin(url: str) -> Tuple[str, str, Optional[int]]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    port = parsed.port
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return scheme, (parsed.hostname or "").lower(), port


def _validate_url(url: str, insecure: bool = False) -> urllib.parse.SplitResult:
    """Validate before urllib can normalize away unsafe URL components."""
    try:
        if _CONTROL_CHARACTERS.search(url) or any(char.isspace() for char in url):
            raise ValueError("URL contains whitespace or control characters")
        if re.search(r"%(?![0-9A-Fa-f]{2})", url):
            raise ValueError("Invalid percent escape")
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
        if (
            not parsed.hostname
            or not parsed.netloc
            or parsed.netloc.endswith(":")
            or port == 0
            or "\\" in parsed.netloc
            or "%" in parsed.hostname
            or (
                parsed.netloc.startswith("[")
                and not re.fullmatch(r"\[[^\]]+\](?::\d+)?", parsed.netloc)
            )
        ):
            raise ValueError("Invalid URL authority")
    except ValueError as error:
        raise RegistryRequestError(
            f"Refusing malformed registry URL: {_safe_url(url)}."
        ) from error
    if parsed.username is not None or parsed.password is not None:
        raise RegistryRequestError(
            f"Refusing embedded credentials in registry URL: {_safe_url(url)}."
        )
    if "#" in url:
        raise RegistryRequestError(
            f"Refusing fragment in registry URL: {_safe_url(url)}."
        )
    if parsed.scheme.lower() not in {"http", "https"}:
        raise RegistryRequestError(
            f"Refusing registry URL with unsupported scheme: {_safe_url(url)}."
        )
    if parsed.scheme.lower() == "http" and not insecure:
        raise RegistryRequestError(
            f"Refusing plain HTTP registry URL without explicit opt-in: {_safe_url(url)}."
        )
    return parsed


def _check_transport(
    source_url: str, target_url: str, insecure: bool = False
) -> None:
    """Validate both endpoints and always reject HTTPS-to-HTTP downgrades."""
    source = _validate_url(source_url, insecure)
    target = _validate_url(target_url, True)
    if source.scheme.lower() == "https" and target.scheme.lower() == "http":
        raise RegistryRequestError(
            f"Refusing HTTPS-to-HTTP downgrade from {_safe_url(source_url)} "
            f"to {_safe_url(target_url)}."
        )
    _validate_url(target_url, insecure)


def _join_url(source_url: str, location: str, insecure: bool = False) -> str:
    try:
        if _CONTROL_CHARACTERS.search(location) or any(
            char.isspace() for char in location
        ):
            raise ValueError("Location contains whitespace or control characters")
        raw = urllib.parse.urlsplit(location)
        if raw.scheme:
            _validate_url(location, True)
        elif location.startswith("//"):
            _validate_url(f"{urllib.parse.urlsplit(source_url).scheme}:{location}", True)
        target = urllib.parse.urljoin(source_url, location)
    except ValueError as error:
        raise RegistryRequestError(
            f"Refusing malformed registry Location: {_safe_url(location)}."
        ) from error
    _check_transport(source_url, target, insecure)
    return target


def _check_blob_redirect(registry_url: str, target_url: str, insecure: bool) -> None:
    """Allow plain HTTP blob hops only back to an explicitly insecure registry."""
    if urllib.parse.urlsplit(target_url).scheme.lower() == "https":
        return
    if insecure and _origin(target_url) == _origin(registry_url):
        return
    raise RegistryRequestError(
        "Registry blob redirects must use HTTPS unless they stay on the "
        "explicitly insecure registry's own origin."
    )


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects without downgrades or cross-origin authorization."""

    def __init__(self, insecure: bool = False):
        self.insecure = insecure

    def http_error_302(self, req, fp, code, msg, headers):
        location = headers.get("Location") or headers.get("URI")
        if location is not None:
            validate_redirect = getattr(req, "_validate_redirect", None)
            if validate_redirect is not None:
                validate_redirect(req.full_url, location)
            _join_url(req.full_url, location, self.insecure)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_transport(req.full_url, newurl, self.insecure)
        blob_registry = getattr(req, BLOB_REGISTRY_ATTRIBUTE, None)
        if blob_registry is not None:
            _check_blob_redirect(blob_registry, newurl, self.insecure)
        validate_redirect = getattr(req, "_validate_redirect", None)
        if validate_redirect is not None:
            validate_redirect(req.full_url, newurl)
        new_request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_request is not None and blob_registry is not None:
            setattr(new_request, BLOB_REGISTRY_ATTRIBUTE, blob_registry)
        if new_request is not None and validate_redirect is not None:
            new_request._validate_redirect = validate_redirect
        if new_request is not None:
            if blob_registry is not None or _origin(req.full_url) != _origin(newurl):
                for key, _value in new_request.header_items():
                    if any(key.lower() == header.lower() for header in SENSITIVE_HEADERS):
                        new_request.remove_header(key)
            elif getattr(req, "_preserve_same_origin_credentials", False):
                for key, value in req.unredirected_hdrs.items():
                    if any(key.lower() == header.lower() for header in SENSITIVE_HEADERS):
                        new_request.add_unredirected_header(key, value)
                new_request._preserve_same_origin_credentials = True
        return new_request


def create_registry_ssl_context(ca_file: Optional[str] = None) -> ssl.SSLContext:
    """Return a verifying TLS context, optionally trusting an extra CA bundle."""
    context = ssl.create_default_context()
    if ca_file is None:
        return context
    path = Path(ca_file)
    if not path.is_file():
        raise ValueError(f"Registry CA file not found or not a regular file: {ca_file}")
    try:
        context.load_verify_locations(cafile=str(path))
    except (OSError, ssl.SSLError) as error:
        raise ValueError(
            f"Registry CA file could not be loaded: {ca_file} ({error})"
        ) from error
    return context


_INVALID_URL = "<invalid registry URL>"


def _safe_url(url: str) -> str:
    try:
        if _CONTROL_CHARACTERS.search(url) or any(char.isspace() for char in url):
            return _INVALID_URL
        parsed = urllib.parse.urlsplit(url)
        parsed.port
    except ValueError:
        return _INVALID_URL
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return _INVALID_URL
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", "")
    )


def _header(headers, name: str) -> Optional[str]:
    if not headers:
        return None
    value = headers.get(name)
    if value is None:
        lowered = name.lower()
        for key, item in headers.items():
            if key.lower() == lowered:
                return item
    return value


def _retry_after_seconds(headers) -> Optional[float]:
    """Return the uncapped Retry-After delay, or None when absent or malformed."""
    retry_after = _header(headers, "Retry-After")
    if not retry_after:
        return None
    retry_after = retry_after.strip()
    try:
        delay = float(retry_after)
    except ValueError:
        try:
            retry_time = parsedate_to_datetime(retry_after)
        except (TypeError, ValueError, OverflowError, IndexError):
            return None
        if retry_time is None:
            return None
        if retry_time.tzinfo is None:
            retry_time = retry_time.replace(tzinfo=timezone.utc)
        delay = (retry_time - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delay)
    if not math.isfinite(delay) or delay < 0:
        return None
    return delay


def _retry_delay(headers, attempt: int) -> float:
    delay = _retry_after_seconds(headers)
    if delay is None:
        delay = RETRY_BACKOFF_SECONDS * (2**attempt)
    return min(MAX_RETRY_DELAY_SECONDS, max(0.0, delay))


def _should_retry(status: int, headers, attempt: int) -> bool:
    """Retry transient statuses unless a rate limit outlasts the retry budget."""
    if status not in RETRYABLE_STATUSES or attempt >= MAX_REQUEST_RETRIES:
        return False
    if status == 429:
        delay = _retry_after_seconds(headers)
        if delay is not None and delay > MAX_RETRY_DELAY_SECONDS:
            return False
    return True


def _http_error_result(error, headers) -> Tuple[int, bytes, Dict]:
    try:
        body = error.read(MAX_ERROR_BODY_BYTES)
    except OSError:
        body = b""
    return error.code, body, headers


def _rate_limit_value(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    count = value.split(";", 1)[0].strip()
    if not re.fullmatch(r"\d{1,12}", count):
        return None
    return int(count)


def _rate_limit(headers) -> Tuple[Optional[int], Optional[int]]:
    return (
        _rate_limit_value(_header(headers, "RateLimit-Limit")),
        _rate_limit_value(_header(headers, "RateLimit-Remaining")),
    )


def _format_size(size: int) -> str:
    value = float(size)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024 or unit == "TiB":
            return f"{size} bytes ({value:.1f} {unit})"
    return f"{size} bytes"


def _redact_text_url(match: re.Match) -> str:
    safe = _safe_url(match.group())
    return "[REDACTED URL]" if safe == _INVALID_URL else safe


def _truncate_text(text: str, limit: int) -> str:
    if len(text) > limit:
        return text[:limit].rstrip() + "..."
    return text


def _sanitize_text(
    text: str,
    secrets: Iterable[str],
    limit: Optional[int],
    username: Optional[str] = None,
) -> str:
    text = _TEXT_URL.sub(_redact_text_url, text)
    values = {(secret, False) for secret in secrets if secret}
    if username and not any(secret == username for secret, _ in values):
        values.add((username, True))
    for secret, word_only in tuple(values):
        values.add((urllib.parse.quote(secret, safe=""), word_only))
        values.add((urllib.parse.quote_plus(secret, safe=""), word_only))
    for secret, word_only in sorted(
        values, key=lambda value: len(value[0]), reverse=True
    ):
        pattern = re.sub(
            r"%[0-9a-f]{2}",
            lambda match: f"(?i:{match.group()})",
            re.escape(secret),
            flags=re.IGNORECASE,
        )
        if word_only:
            pattern = rf"(?<!\w){pattern}(?!\w)"
        text = re.sub(pattern, "[REDACTED]", text)
    text = _AUTH_SCHEME_VALUE.sub(r"\1 [REDACTED]", text)
    text = _SECRET_FIELD_VALUE.sub(r"\1[REDACTED]", text)
    text = " ".join(_CONTROL_CHARACTERS.sub(" ", text).split())
    return _truncate_text(text, limit) if limit is not None else text


def _registry_errors(body: bytes) -> Optional[List[Tuple[str, str]]]:
    """Parse an OCI distribution error body into (code, message) pairs."""
    try:
        document = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None
    if not isinstance(document, dict) or not isinstance(document.get("errors"), list):
        return None
    entries = []
    for entry in document["errors"]:
        if not isinstance(entry, dict):
            continue
        code = entry.get("code")
        message = entry.get("message")
        entries.append(
            (
                code if isinstance(code, str) else "",
                message if isinstance(message, str) else "",
            )
        )
    return entries or None


def _registry_error(
    operation: str,
    url: str,
    status: int,
    body: Optional[bytes],
    headers,
    secrets: Iterable[str] = (),
    blob_size: Optional[int] = None,
    repository: Optional[str] = None,
    error_class=RegistryRequestError,
    permission: str = "pull or push",
    username: Optional[str] = None,
    include_response_detail: bool = True,
) -> RegistryRequestError:
    """Build an actionable error from an untrusted registry error response."""
    secrets = [secret for secret in secrets if secret]
    body = (body or b"")[:MAX_ERROR_BODY_BYTES]
    host = _sanitize_text(
        urllib.parse.urlsplit(_safe_url(url)).netloc or "registry",
        secrets,
        MAX_ERROR_TEXT_CHARS,
        username=username,
    )
    entries = _registry_errors(body) if body else None
    codes = set()
    quota_message = False
    if entries:
        parts = []
        for index, (code, message) in enumerate(entries):
            codes.add(code.upper())
            code = _sanitize_text(code, secrets, 64, username=username).upper()
            message = _sanitize_text(message, secrets, None, username=username)
            quota_message = quota_message or bool(_QUOTA_TEXT.search(message))
            if index < MAX_REPORTED_ERRORS:
                message = _truncate_text(message, MAX_ERROR_TEXT_CHARS)
                parts.append(
                    f"{code}: {message}" if code and message else code or message
                )
        if len(entries) > MAX_REPORTED_ERRORS:
            parts.append(f"{len(entries) - MAX_REPORTED_ERRORS} more error(s) omitted")
        detail = "; ".join(part for part in parts if part) or "(empty error list)"
    elif body:
        detail = _sanitize_text(
            body.decode("utf-8", errors="replace"),
            secrets,
            None,
            username=username,
        )
        quota_message = bool(_QUOTA_TEXT.search(detail))
        detail = _truncate_text(detail, MAX_ERROR_TEXT_CHARS) or "(empty response)"
    else:
        detail = "(empty response)"

    reported_detail = detail if include_response_detail else (
        "(response details omitted)" if body else "(empty response)"
    )
    message = f"{operation} failed with HTTP {status} from {host}: {reported_detail}"
    if status == 429 or "TOOMANYREQUESTS" in codes:
        retry_after = _retry_after_seconds(headers)
        if retry_after is None:
            message += " The registry rate limit was exceeded and it did not report when the limit resets."
        else:
            seconds = math.ceil(retry_after)
            message += (
                f" The registry rate limit was exceeded; it resets in about "
                f"{seconds} second{'s' if seconds != 1 else ''}"
            )
            try:
                reset_at = datetime.now(timezone.utc) + timedelta(seconds=seconds)
            except OverflowError:
                message += "."
            else:
                message += f" (at {reset_at.strftime('%Y-%m-%dT%H:%M:%SZ')})."
        limit, remaining = _rate_limit(headers)
        if remaining is not None:
            message += f" Rate limit: {remaining} of {limit if limit is not None else 'unknown'} remaining."
        message += (
            " Authenticate to the registry (Docker Hub grants higher limits to "
            "signed-in users), wait for the reset, or use a registry mirror."
        )
        return RegistryRateLimitError(message, retry_after, status=status)

    if (
        status in QUOTA_STATUSES
        or any("QUOTA" in code for code in codes)
        or quota_message
        or _QUOTA_TEXT.search(detail)
    ):
        if blob_size is not None:
            message += f" Upload size: {_format_size(blob_size)}."
        message += (
            " The registry rejected the upload as exceeding a size or storage "
            "quota; free space in the repository, raise its quota, or reduce "
            "the image size."
        )
        return RegistryQuotaError(message, blob_size, status=status)

    if status in (401, 403) or codes & {"DENIED", "UNAUTHORIZED"}:
        target = ""
        if repository:
            target = " for " + _sanitize_text(
                repository, secrets, MAX_ERROR_TEXT_CHARS, username=username
            )
        message += (
            f" Check that the credentials have {permission} permission{target}; "
            "some registries also report exhausted quotas as DENIED."
        )
    if error_class is RegistryRequestError:
        return RegistryHTTPError(status, message)
    return error_class(message, status=status)


def _next_link(header: Optional[str]) -> Optional[str]:
    """Return the RFC 8288 rel="next" target from a Link header, if any."""
    if not header:
        return None
    match = _NEXT_LINK.search(header)
    return match.group(1) if match else None


def _referrer_next_link(header: Optional[str]) -> Optional[str]:
    """Parse Link values without silently dropping ambiguous continuation links."""
    if header is None:
        return None
    if (
        not isinstance(header, str)
        or not header
        or len(header) > MAX_REFERRER_LINK_BYTES
        or any((ord(char) < 32 and char != "\t") or 127 <= ord(char) <= 159
               for char in header)
    ):
        raise RegistryRequestError("Invalid registry referrers Link header.")

    position = 0
    next_target = None

    def skip_whitespace():
        nonlocal position
        while position < len(header) and header[position] in " \t":
            position += 1

    def token():
        nonlocal position
        match = _LINK_TOKEN.match(header, position)
        if match is None:
            raise RegistryRequestError("Invalid registry referrers Link header.")
        position = match.end()
        return match.group()

    while True:
        skip_whitespace()
        if position >= len(header) or header[position] != "<":
            raise RegistryRequestError("Invalid registry referrers Link header.")
        end = header.find(">", position + 1)
        if end < 0:
            raise RegistryRequestError("Invalid registry referrers Link header.")
        target = header[position + 1:end]
        if not target or "<" in target:
            raise RegistryRequestError("Invalid registry referrers Link header.")
        position = end + 1
        relation = None
        anchor = False
        while True:
            skip_whitespace()
            if position >= len(header) or header[position] != ";":
                break
            position += 1
            skip_whitespace()
            name = token().lower()
            skip_whitespace()
            value = None
            if position < len(header) and header[position] == "=":
                position += 1
                skip_whitespace()
                if position < len(header) and header[position] == '"':
                    position += 1
                    quoted = []
                    while position < len(header) and header[position] != '"':
                        if header[position] == "\\":
                            position += 1
                            if position >= len(header):
                                raise RegistryRequestError(
                                    "Invalid registry referrers Link header."
                                )
                        quoted.append(header[position])
                        position += 1
                    if position >= len(header):
                        raise RegistryRequestError("Invalid registry referrers Link header.")
                    position += 1
                    value = "".join(quoted)
                else:
                    value = token()
            if name == "rel":
                if relation is not None or not value:
                    raise RegistryRequestError("Invalid registry referrers Link header.")
                relation = value.lower().split()
            elif name == "anchor":
                anchor = True
        if not relation:
            raise RegistryRequestError("Invalid registry referrers Link header.")
        if "next" in relation:
            if anchor or next_target is not None:
                raise RegistryRequestError("Ambiguous registry referrers pagination.")
            next_target = target
        if position == len(header):
            return next_target
        if header[position] != ",":
            raise RegistryRequestError("Invalid registry referrers Link header.")
        position += 1


def _referrer_json(body: bytes) -> object:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(_value):
        raise ValueError("Invalid JSON constant")

    try:
        return json.loads(
            body.decode("utf-8"), object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise RegistryRequestError("Registry returned invalid referrers JSON.") from None


def _page_key(url: str) -> Tuple[str, Tuple[Tuple[str, str], ...]]:
    parsed = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    return parsed.path, tuple(sorted(query))


def _append_digest(url: str, digest: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    query = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(
            parsed.query, keep_blank_values=True
        )
        if key != "digest"
    ]
    query.append(("digest", digest))
    return urllib.parse.urlunsplit(
        parsed._replace(query=urllib.parse.urlencode(query))
    )


class RegistryClient:
    def __init__(
        self,
        registry: str,
        repository: str,
        auth_token: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        insecure: bool = False,
        ca_file: Optional[str] = None,
        *,
        strict_auth: bool = False,
        trusted_auth_realm: Optional[str] = None,
        log_redact: Optional[Callable[[str], str]] = None,
    ):
        if timeout <= 0:
            raise ValueError("Registry request timeout must be greater than zero.")
        self.registry = registry
        if self.registry in DOCKER_HUB_ALIASES:
            self.registry = "registry-1.docker.io"
        self.repository = repository
        self.auth_token = auth_token
        self.username = username
        self.password = password
        self.timeout = timeout
        self.strict_auth = strict_auth
        self.trusted_auth_realm = trusted_auth_realm
        if strict_auth and insecure:
            raise RegistryAuthenticationError(
                "Required registry trust refuses plain HTTP registries."
            )
        self._log_redact = log_redact
        self.insecure = insecure
        scheme = "http" if insecure else "https"
        self.base_url = f"{scheme}://{self.registry}/v2"
        parsed_base = _validate_url(self.base_url, insecure)
        if parsed_base.netloc != self.registry:
            raise RegistryRequestError(
                f"Refusing malformed registry authority: {_safe_url(self.base_url)}."
            )
        self._bearer_token = None
        self._bearer_scope = None
        self._token_lock = threading.Lock()
        self._rate_limit_warned = False
        if (
            insecure
            and (auth_token or username or password)
            and not self._is_loopback_registry()
        ):
            raise RegistryAuthenticationError(
                f"Refusing to send credentials over plain HTTP to non-loopback "
                f"registry {self.registry}. Use HTTPS (optionally with "
                "--registry-ca-file) or remove the credentials."
            )
        self._ssl_context = create_registry_ssl_context(ca_file)
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=self._ssl_context), SafeRedirect(insecure)
        )
        self._blob_opener = None
        self._blob_opener_lock = threading.Lock()

    def _is_loopback_registry(self) -> bool:
        return is_loopback_host(urllib.parse.urlsplit(self.base_url).hostname)

    def _refuse_plain_http_credentials(self, url: str) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme.lower() == "http" and not is_loopback_host(parsed.hostname):
            raise RegistryAuthenticationError(
                f"Refusing to send registry credentials over plain HTTP to "
                f"non-loopback host {parsed.hostname}."
            )

    def _secrets(self) -> List[str]:
        values = [self._bearer_token, self.auth_token, self.password]
        if self.username and self.password:
            values.append(
                base64.b64encode(
                    f"{self.username}:{self.password}".encode()
                ).decode()
            )
        return [value for value in values if value]

    def _safe_request_url(self, url: str) -> str:
        return _sanitize_text(
            _safe_url(url),
            self._secrets(),
            MAX_ERROR_TEXT_CHARS,
            username=self.username,
        )

    def _error(self, operation: str, url: str, status: int, body, headers, **kwargs):
        return _registry_error(
            operation,
            url,
            status,
            body,
            headers,
            secrets=self._secrets(),
            repository=self.repository,
            username=self.username,
            include_response_detail=False,
            **kwargs,
        )

    def _observe_rate_limit(self, headers, url: str) -> None:
        """Log registry rate-limit headers and warn once when nearly exhausted."""
        limit, remaining = _rate_limit(headers)
        if limit is None and remaining is None:
            return
        host = _sanitize_text(
            urllib.parse.urlsplit(_safe_url(url)).netloc,
            self._secrets(),
            MAX_ERROR_TEXT_CHARS,
            username=self.username,
        )
        message = (
            f"Registry {host} rate limit: "
            f"limit={'unknown' if limit is None else limit} "
            f"remaining={'unknown' if remaining is None else remaining}"
        )
        logger.debug("%s", self._redact_log(message))
        if remaining is None or self._rate_limit_warned:
            return
        threshold = LOW_RATE_LIMIT_REMAINING
        if limit:
            threshold = max(1, min(LOW_RATE_LIMIT_REMAINING, limit // 10))
        if remaining <= threshold:
            self._rate_limit_warned = True
            message = (
                f"Registry {host} rate limit is nearly exhausted: {remaining} of "
                f"{'unknown' if limit is None else limit} requests remaining. "
                "Authenticate or reduce pulls to avoid HTTP 429 errors."
            )
            logger.warning("%s", self._redact_log(message))

    def _redact_log(self, message: str) -> str:
        return self._log_redact(message) if self._log_redact is not None else message

    def _parse_www_authenticate(self, header: str) -> Optional[Dict[str, str]]:
        """Parse Www-Authenticate header for OAuth2 challenge."""
        if not header or not header.startswith("Bearer "):
            return None
        params = {}
        pattern = r'(\w+)="([^"]+)"'
        for match in re.finditer(pattern, header):
            params[match.group(1)] = match.group(2)
        return params if params else None

    def _is_registry_url(self, url: str) -> bool:
        return _origin(url) == _origin(self.base_url)

    def _authorization_headers(self, url: str) -> Dict[str, str]:
        if not self._is_registry_url(url):
            return {}
        token = self._bearer_token or self.auth_token
        if token:
            self._refuse_plain_http_credentials(url)
            return {"Authorization": f"Bearer {token}"}
        if self.username and self.password:
            self._refuse_plain_http_credentials(url)
            credentials = base64.b64encode(
                f"{self.username}:{self.password}".encode()
            ).decode()
            return {"Authorization": f"Basic {credentials}"}
        return {}

    def _get_bearer_token(self, auth_params: Dict[str, str]) -> str:
        """Exchange registry credentials for a bearer token."""
        realm = auth_params.get("realm")
        if not realm:
            raise RegistryAuthenticationError(
                "Registry authentication challenge did not include a token realm."
            )
        if self.insecure and not self._is_loopback_registry():
            raise RegistryAuthenticationError(
                f"Registry {self.registry} requested token authentication, but "
                "tokens are never sent over plain HTTP to non-loopback hosts."
            )

        try:
            _check_transport(self.base_url, realm, self.insecure)
            parsed = _validate_url(realm, self.insecure)
        except RegistryRequestError as error:
            raise RegistryAuthenticationError(
                f"Refusing registry token realm {_safe_url(realm)}: "
                f"HTTPS registries require an HTTPS token realm. {error}"
            ) from None
        if self.strict_auth:
            if (
                parsed.scheme.lower() != "https"
                or not parsed.netloc
                or parsed.username is not None
                or parsed.password is not None
                or parsed.fragment
            ):
                raise RegistryAuthenticationError(
                    "Required trust only permits HTTPS registry token realms."
                )
            has_credentials = bool(self.username or self.password or self.auth_token)
            if (
                has_credentials
                and not self._is_registry_url(realm)
                and realm != self.trusted_auth_realm
            ):
                raise RegistryAuthenticationError(
                    "Registry requested credentials for an untrusted token realm; "
                    "configure the exact auth_realm for required trust."
                )
        query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        for key in ("service", "scope"):
            value = auth_params.get(key)
            if value:
                query.append((key, value))
        url = urllib.parse.urlunsplit(
            parsed._replace(query=urllib.parse.urlencode(query))
        )
        headers = {}
        if self.username and self.password:
            credentials = base64.b64encode(
                f"{self.username}:{self.password}".encode()
            ).decode()
            headers["Authorization"] = f"Basic {credentials}"
        elif self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        elif self.password:
            headers["Authorization"] = f"Bearer {self.password}"
        if headers:
            self._refuse_plain_http_credentials(url)

        request = urllib.request.Request(url)
        for name, value in headers.items():
            request.add_unredirected_header(name, value)
        body = None
        for attempt in range(MAX_REQUEST_RETRIES + 1):
            try:
                with self._opener.open(
                    request, timeout=self.timeout
                ) as response:
                    body = response.read(MAX_ERROR_BODY_BYTES * 16 + 1)
                break
            except RegistryRequestError:
                raise RegistryAuthenticationError(
                    "Registry bearer-token redirect was rejected."
                ) from None
            except urllib.error.HTTPError as error:
                if _should_retry(error.code, error.headers, attempt):
                    time.sleep(_retry_delay(error.headers, attempt))
                    continue
                try:
                    error_body = error.read(MAX_ERROR_BODY_BYTES)
                except OSError:
                    error_body = b""
                # HTTP reason phrases can contain credentials.
                raise _registry_error(
                    "Registry bearer-token exchange",
                    url,
                    error.code,
                    error_body,
                    error.headers,
                    secrets=self._secrets(),
                    error_class=RegistryAuthenticationError,
                    username=self.username,
                ) from None
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                http.client.HTTPException,
            ) as error:
                if attempt < MAX_REQUEST_RETRIES:
                    time.sleep(_retry_delay({}, attempt))
                    continue
                raise RegistryAuthenticationConnectionError(
                    "Registry bearer-token exchange failed due to a network error "
                    f"after {attempt + 1} attempt(s): {type(error).__name__}."
                ) from None
        if body is None:
            raise RegistryAuthenticationError(
                "Registry bearer-token exchange failed without a response."
            )
        if len(body) > MAX_ERROR_BODY_BYTES * 16:
            raise RegistryAuthenticationError(
                "Registry token response exceeded the supported size."
            )
        try:
            data = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise RegistryAuthenticationError(
                "Registry bearer-token response was not valid JSON."
            ) from error
        if not isinstance(data, dict):
            raise RegistryAuthenticationError(
                "Registry bearer-token response was not a JSON object."
            )

        token = data.get("token") or data.get("access_token")
        if not isinstance(token, str) or not token:
            raise RegistryAuthenticationError(
                "Registry bearer-token response did not contain a token."
            )
        return token

    def _bearer_challenge(self, request, error) -> Optional[Dict[str, str]]:
        if error.code != 401 or not self._is_registry_url(request.full_url):
            return None
        return self._parse_www_authenticate(error.headers.get("Www-Authenticate"))

    def _refresh_bearer_token(self, params, error, sent_token) -> bool:
        # Callers run this outside the 401 handler so exchange failures cannot
        # chain the original, potentially credential-bearing reason.
        with self._token_lock:
            scope = params.get("scope")
            if not self._bearer_token or (
                scope != self._bearer_scope and sent_token == self._bearer_token
            ):
                error.close()
                self._bearer_token = self._get_bearer_token(params)
                self._bearer_scope = scope
                return True
            return sent_token != self._bearer_token

    def _make_request(
        self,
        method: str,
        url: str,
        data: Optional[Union[bytes, BinaryIO]] = None,
        headers: Optional[Dict[str, str]] = None,
        retry_auth: bool = True,
        max_response_bytes: Optional[int] = None,
        validate_redirect: Optional[Callable[[str, str], None]] = None,
    ) -> Tuple[int, bytes, Dict]:
        method = method.upper()
        _check_transport(self.base_url, url, self.insecure)
        retry_safe = method in {"GET", "HEAD"}
        body_position = None
        if data is not None and hasattr(data, "tell"):
            body_position = data.tell()

        for attempt in range((MAX_REQUEST_RETRIES + 1) if retry_safe else 1):
            if body_position is not None:
                data.seek(body_position)
            request_headers = dict(headers or {})
            with self._token_lock:
                sent_token = self._bearer_token
                request_headers.update(self._authorization_headers(url))
            if any(
                key.lower() == header.lower()
                for key in request_headers
                for header in SENSITIVE_HEADERS
            ):
                self._refuse_plain_http_credentials(url)
            request = urllib.request.Request(
                url, data=data, headers=request_headers, method=method
            )
            request._preserve_same_origin_credentials = self._is_registry_url(url)
            if validate_redirect is not None:
                request._validate_redirect = validate_redirect
            for name in SENSITIVE_HEADERS:
                name = name.capitalize()
                value = request.get_header(name)
                if value is not None:
                    request.remove_header(name)
                    request.add_unredirected_header(name, value)
            auth_challenge = None
            try:
                with self._opener.open(
                    request, timeout=self.timeout
                ) as response:
                    response_headers = dict(response.headers)
                    self._observe_rate_limit(response_headers, url)
                    response_body = response.read(
                        max_response_bytes + 1 if max_response_bytes is not None else -1
                    )
                    if (
                        max_response_bytes is not None
                        and len(response_body) > max_response_bytes
                    ):
                        raise RegistryRequestError(
                            f"{method} response from {self._safe_request_url(url)} exceeds "
                            f"{max_response_bytes} bytes."
                        )
                    get_all = getattr(response.headers, "get_all", None)
                    if get_all is not None:
                        digests = get_all("Docker-Content-Digest", [])
                        if len(digests) > 1:
                            response_headers = {
                                key: value for key, value in response_headers.items()
                                if key.lower() != "docker-content-digest"
                            }
                            response_headers["Docker-Content-Digest"] = ",".join(digests)
                        links = get_all("Link", [])
                        if len(links) > 1:
                            response_headers = {
                                key: value for key, value in response_headers.items()
                                if key.lower() != "link"
                            }
                            response_headers["Link"] = ",".join(links)
                    return response.status, response_body, response_headers
            except urllib.error.HTTPError as error:
                response_headers = dict(error.headers)
                self._observe_rate_limit(response_headers, url)
                if retry_auth:
                    auth_challenge = self._bearer_challenge(request, error)
                if auth_challenge is None:
                    if retry_safe and _should_retry(error.code, error.headers, attempt):
                        time.sleep(_retry_delay(error.headers, attempt))
                        continue
                    return _http_error_result(error, response_headers)
                auth_error = error
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                http.client.HTTPException,
            ) as error:
                if retry_safe and attempt < MAX_REQUEST_RETRIES:
                    time.sleep(_retry_delay({}, attempt))
                    continue
                raise RegistryConnectionError(
                    f"{method} request to {self._safe_request_url(url)} failed after "
                    f"{attempt + 1} attempt(s): {type(error).__name__}."
                ) from None

            # Exchange tokens after leaving the 401 handler to avoid leaking its context.
            if self._refresh_bearer_token(auth_challenge, auth_error, sent_token):
                auth_error.close()
                break
            if retry_safe and _should_retry(auth_error.code, auth_error.headers, attempt):
                time.sleep(_retry_delay(auth_error.headers, attempt))
                continue
            return _http_error_result(auth_error, response_headers)

        else:
            raise RegistryRequestError(
                f"{method} request to {self._safe_request_url(url)} failed."
            )

        # Leave the 401 handler before rewinding or replaying to avoid leaking its context.
        if body_position is not None:
            data.seek(body_position)
        return self._make_request(
            method,
            url,
            data,
            headers,
            retry_auth=False,
            max_response_bytes=max_response_bytes,
            validate_redirect=validate_redirect,
        )

    def blob_exists(self, digest: str) -> bool:
        """Check if blob exists in registry via HEAD request."""
        url = f"{self.base_url}/{self.repository}/blobs/{digest}"
        status, body, headers = self._make_request("HEAD", url)
        if status == 200:
            return True
        if status == 404:
            return False
        raise self._error("Registry blob HEAD", url, status, body, headers)

    def blob_descriptor_matches(self, digest: str, size: int) -> bool:
        """HEAD a blob; False if absent, True if its size and digest match."""
        url = f"{self.base_url}/{self.repository}/blobs/{digest}"
        status, body, headers = self._make_request("HEAD", url)
        if status == 404:
            return False
        if status != 200:
            raise self._error("Registry blob HEAD", url, status, body, headers)
        normalized = {name.lower(): value for name, value in headers.items()}
        length = (normalized.get("content-length") or "").strip()
        reported = (normalized.get("docker-content-digest") or "").strip()
        if length != str(size) or (reported and reported != digest):
            raise BlobIntegrityError(
                f"Registry blob {digest} reported Content-Length {length or '(missing)'} "
                f"and digest {reported or '(missing)'}, expected size {size}."
            )
        return True

    def initiate_blob_upload(
        self, blob_size: Optional[int] = None, *, max_response_bytes: Optional[int] = None
    ) -> str:
        """Initiate blob upload and return its absolute upload URL."""
        url = f"{self.base_url}/{self.repository}/blobs/uploads/"
        status, body, headers = self._make_request(
            "POST", url, data=b"", max_response_bytes=max_response_bytes
        )
        if status not in (200, 202):
            raise self._error(
                "Blob upload initiation", url, status, body, headers, blob_size=blob_size
            )
        location = headers.get("Location") or headers.get("location")
        if not location:
            raise RegistryRequestError(
                "Registry did not return a Location for the blob upload."
            )
        return _join_url(url, location, self.insecure)

    def upload_blob_monolithic(
        self, digest: str, blob_path: Path, *, max_response_bytes: Optional[int] = None
    ) -> bool:
        """Upload a content-addressed file without loading it into memory."""
        if blob_path.is_symlink() or not blob_path.is_file():
            raise FileNotFoundError(f"Registry blob is not a regular file: {blob_path}")
        actual_digest, size = hash_file(blob_path)
        if actual_digest != digest:
            raise BlobIntegrityError(
                f"Local blob hashes to {actual_digest}, not requested digest {digest}."
            )

        try:
            if max_response_bytes is None:
                upload_url = self.initiate_blob_upload()
            else:
                upload_url = self.initiate_blob_upload(max_response_bytes=max_response_bytes)
        except RegistryQuotaError as error:
            if error.blob_size is not None:
                raise
            raise RegistryQuotaError(
                f"{error} Upload size: {_format_size(size)}.", size, status=error.status
            ) from error
        final_url = _append_digest(upload_url, digest)
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
        }
        with blob_path.open("rb") as source:
            status, body, response_headers = self._make_request(
                "PUT", final_url, data=source, headers=headers,
                max_response_bytes=max_response_bytes,
            )
        if status not in (201, 202):
            raise self._error(
                "Blob upload", final_url, status, body, response_headers, blob_size=size
            )
        return True

    def push_blob(self, digest: str, blob_path: Path, check_exists: bool = True) -> bool:
        """Push blob to registry, optionally checking if it exists first."""
        if check_exists and self.blob_exists(digest):
            return False
        self.upload_blob_monolithic(digest, blob_path)
        return True

    def push_manifest(self, reference: str, manifest_data: bytes) -> bool:
        """Push manifest by tag or digest."""
        url = f"{self.base_url}/{self.repository}/manifests/{reference}"
        headers = {"Content-Type": "application/vnd.oci.image.manifest.v1+json"}
        status, body, response_headers = self._make_request(
            "PUT", url, data=manifest_data, headers=headers
        )
        if status not in (200, 201):
            raise self._error(
                "Manifest push",
                url,
                status,
                body,
                response_headers,
                blob_size=len(manifest_data),
            )
        return True

    def put_manifest(
        self, reference: str, manifest_data: bytes, media_type: str
    ) -> Dict[str, str]:
        """PUT a manifest and return the registry response headers."""
        url = f"{self.base_url}/{self.repository}/manifests/{reference}"
        headers = {"Content-Type": media_type}
        status, body, response_headers = self._make_request(
            "PUT", url, data=manifest_data, headers=headers,
            max_response_bytes=MAX_ARTIFACT_CONTROL_RESPONSE_BYTES,
        )
        if status not in (200, 201):
            raise self._error(
                "Manifest push",
                url,
                status,
                body,
                response_headers,
                blob_size=len(manifest_data),
            )
        return response_headers

    def fetch_manifest_bytes(
        self,
        reference: str,
        accept: str,
        max_size: int,
        expected_digest: Optional[str] = None,
    ) -> Tuple[bytes, str, str]:
        """GET exact manifest bytes with a size bound, returning digest and Content-Type."""
        if expected_digest is not None:
            digest_filename(expected_digest)
        url = f"{self.base_url}/{self.repository}/manifests/{reference}"
        status, body, response_headers = self._make_request(
            "GET", url, headers={"Accept": accept}, max_response_bytes=max_size
        )
        if status != 200:
            raise self._error("Manifest pull", url, status, body, response_headers)
        normalized = {name.lower(): value for name, value in response_headers.items()}
        content_length = normalized.get("content-length")
        if content_length is not None and content_length.strip() != str(len(body)):
            raise BlobIntegrityError(
                f"Manifest Content-Length {content_length!r} does not match "
                f"{len(body)} received bytes."
            )
        body_digest = f"sha256:{hashlib.sha256(body).hexdigest()}"
        reported = normalized.get("docker-content-digest")
        if reported and reported != body_digest:
            raise BlobIntegrityError(
                f"Registry reported manifest digest {reported}, but its body hashes "
                f"to {body_digest}."
            )
        if expected_digest is not None and body_digest != expected_digest:
            raise BlobIntegrityError(
                f"Downloaded manifest hashes to {body_digest}, expected {expected_digest}."
            )
        content_type = (normalized.get("content-type") or "").split(";", 1)[0].strip().lower()
        return body, body_digest, content_type

    def get_referrers(
        self, url: str, max_size: int
    ) -> Tuple[int, bytes, Dict[str, str]]:
        """GET one referrers page; the URL must belong to this registry."""
        if not self._is_registry_url(url):
            raise RegistryRequestError(
                "Referrers pagination must stay on the configured registry."
            )
        return self._make_request(
            "GET", url,
            headers={"Accept": "application/vnd.oci.image.index.v1+json"},
            max_response_bytes=max_size,
        )

    def push_index(self, reference: str, index_data: bytes) -> bool:
        """Push OCI index."""
        url = f"{self.base_url}/{self.repository}/manifests/{reference}"
        headers = {"Content-Type": "application/vnd.oci.image.index.v1+json"}
        status, body, response_headers = self._make_request(
            "PUT", url, data=index_data, headers=headers
        )
        if status not in (200, 201):
            raise self._error(
                "Index push",
                url,
                status,
                body,
                response_headers,
                blob_size=len(index_data),
            )
        return True

    def pull_manifest(
        self,
        reference: str,
        expected_digest: Optional[str] = None,
        expected_size: Optional[int] = None,
        max_size: Optional[int] = None,
    ) -> Tuple[Dict, str]:
        """Pull manifest, returning its decoded JSON and registry digest."""
        if max_size is not None and (type(max_size) is not int or max_size < 0):
            raise ValueError("Maximum manifest size must be a non-negative integer.")
        manifest, digest, _ = self._pull_manifest(
            reference, expected_digest, expected_size, strict_header=False,
            max_bytes=MAX_MANIFEST_BYTES if max_size is None else max_size,
        )
        return manifest, digest

    def pull_manifest_bytes(
        self,
        reference: str,
        expected_digest: Optional[str] = None,
        expected_size: Optional[int] = None,
    ) -> Tuple[Dict, str, bytes]:
        """Pull bounded, exact manifest bytes for a required-trust decision."""
        return self._pull_manifest(
            reference, expected_digest, expected_size, strict_header=True
        )

    def pull_optional_manifest_bytes(
        self, reference: str, max_bytes: int
    ) -> Optional[Tuple[Dict, str, bytes]]:
        """Pull bounded, exact manifest bytes, or return None when absent (404)."""
        return self._pull_manifest(
            reference, None, None, strict_header=True,
            missing_ok=True, max_bytes=max_bytes,
        )

    def pull_referrers(
        self, digest: str, artifact_type: str, max_bytes: int
    ) -> Optional[Tuple[Dict, bytes]]:
        """Return all bounded referrers pages, or None for an initial 404."""
        digest_filename(digest)
        path = f"/v2/{self.repository}/referrers/{digest}"
        query = urllib.parse.urlencode({"artifactType": artifact_type})
        url = f"{self.base_url}/{self.repository}/referrers/{digest}?{query}"
        seen_pages = set()
        manifests = []
        index = None
        total_bytes = 0

        def validate_target(current, target):
            self._validated_referrer_page_url(current, target, path, artifact_type)

        for page_number in range(MAX_REFERRER_PAGES):
            page_key = _page_key(url)
            if page_key in seen_pages:
                raise RegistryRequestError("Registry referrers pagination repeated a page.")
            seen_pages.add(page_key)
            status, body, headers = self._make_request(
                "GET", url,
                headers={"Accept": "application/vnd.oci.image.index.v1+json"},
                max_response_bytes=max_bytes - total_bytes,
                validate_redirect=validate_target,
            )
            if status == 404 and page_number == 0:
                return None
            if status != 200:
                raise self._error("Referrers query", url, status, body, headers)
            total_bytes += len(body)
            page = _referrer_json(body)
            if (
                not isinstance(page, dict)
                or type(page.get("schemaVersion")) is not int
                or page.get("schemaVersion") != 2
                or page.get("mediaType") != "application/vnd.oci.image.index.v1+json"
                or not isinstance(page.get("manifests"), list)
            ):
                raise RegistryRequestError("Registry returned an invalid referrers index.")
            manifests.extend(page["manifests"])
            if len(manifests) > MAX_REFERRER_DESCRIPTORS:
                raise RegistryRequestError("Registry returned too many referrers.")
            if index is None:
                index = page
            next_link = _referrer_next_link(_header(headers, "Link"))
            if next_link is None:
                if page_number == 0:
                    return index, body
                index["manifests"] = manifests
                try:
                    merged = json.dumps(
                        index, separators=(",", ":"), ensure_ascii=False
                    ).encode("utf-8")
                except (TypeError, ValueError, UnicodeEncodeError) as error:
                    raise RegistryRequestError(
                        "Registry returned an invalid referrers index."
                    ) from error
                if len(merged) > max_bytes:
                    raise RegistryRequestError("Registry referrers index exceeds size limit.")
                return index, merged
            url = self._validated_referrer_page_url(url, next_link, path, artifact_type)
        raise RegistryRequestError(
            f"Registry referrers pagination exceeded {MAX_REFERRER_PAGES} pages."
        )

    def _validated_referrer_page_url(
        self, current: str, link: str, path: str, artifact_type: str
    ) -> str:
        try:
            target = _join_url(current, link, self.insecure)
            parsed = urllib.parse.urlsplit(target)
            filters = [
                value for key, value in urllib.parse.parse_qsl(
                    parsed.query, keep_blank_values=True, errors="strict"
                )
                if key == "artifactType"
            ]
            if (
                not self._is_registry_url(target)
                or parsed.path != path
                or urllib.parse.unquote(parsed.path) != path
                or filters != [artifact_type]
            ):
                raise ValueError("Referrers endpoint or filter changed")
        except (RegistryRequestError, UnicodeError, ValueError):
            raise RegistryRequestError(
                "Registry referrers pagination or redirect left its scoped endpoint."
            ) from None
        return target

    def _pull_manifest(
        self,
        reference: str,
        expected_digest: Optional[str],
        expected_size: Optional[int],
        strict_header: bool,
        missing_ok: bool = False,
        max_bytes: int = MAX_MANIFEST_BYTES,
    ) -> Optional[Tuple[Dict, str, bytes]]:
        if expected_digest is not None:
            digest_filename(expected_digest)
        if expected_size is not None and (
            type(expected_size) is not int or expected_size < 0
        ):
            raise ValueError("Expected manifest size must be a non-negative integer.")
        url = f"{self.base_url}/{self.repository}/manifests/{reference}"
        headers = {"Accept": MANIFEST_ACCEPT}
        status, body, response_headers = self._make_request(
            "GET",
            url,
            headers=headers,
            max_response_bytes=(
                min(max_bytes, MAX_MANIFEST_BYTES)
                if expected_size is None
                else min(expected_size, max_bytes, MAX_MANIFEST_BYTES)
            ),
        )
        if status == 404 and missing_ok:
            return None
        if status == 404:
            raise self._error(
                "Manifest pull", url, status, body, response_headers,
                error_class=RegistryNotFoundError,
            )
        if status != 200:
            raise self._error("Manifest pull", url, status, body, response_headers)
        if expected_size is not None and len(body) != expected_size:
            raise BlobIntegrityError(
                f"Downloaded manifest has size {len(body)}, expected {expected_size}."
            )
        body_digest = f"sha256:{hashlib.sha256(body).hexdigest()}"
        if expected_digest is not None and body_digest != expected_digest:
            raise BlobIntegrityError(
                f"Downloaded manifest hashes to {body_digest}, expected "
                f"{expected_digest}."
            )
        if strict_header:
            digest_headers = [
                value for key, value in response_headers.items()
                if key.lower() == "docker-content-digest"
            ]
            if len(digest_headers) > 1 or (
                digest_headers and digest_headers[0] != body_digest
            ):
                raise BlobIntegrityError(
                    "Registry manifest digest header is invalid or does not "
                    f"match the body hash {body_digest}."
                )
            digest = body_digest
        else:
            digest = response_headers.get("Docker-Content-Digest") or response_headers.get(
                "docker-content-digest"
            ) or body_digest
            if digest.startswith("sha512:"):
                expected_header = f"sha512:{hashlib.sha512(body).hexdigest()}"
            elif digest.startswith("sha256:"):
                expected_header = body_digest
            else:
                # Unsupported algorithms remain opaque and are not treated as verified.
                expected_header = None
            if expected_header is not None and digest != expected_header:
                raise BlobIntegrityError(
                    f"Registry-reported manifest digest does not match its body "
                    f"digest {body_digest}."
                )
        if not body:
            raise RegistryManifestFormatError(
                f"Registry returned an empty manifest response for {reference}."
            )
        try:
            manifest = json.loads(body)
        except json.JSONDecodeError as error:
            parse_error = f" at line {error.lineno}, column {error.colno}"
        except UnicodeDecodeError:
            parse_error = ": expected UTF-8"
        except (RecursionError, ValueError):
            parse_error = ": exceeded supported JSON limits"
        else:
            parse_error = None
        if parse_error:
            raise RegistryManifestFormatError(
                f"Registry returned invalid manifest JSON{parse_error}."
            )
        if not isinstance(manifest, dict):
            raise RegistryManifestFormatError(
                f"Registry returned a non-object manifest for {reference}."
            )
        return manifest, digest, body

    def delete_manifest(self, digest: str) -> None:
        """Delete a manifest by digest exactly once; the request is never retried."""
        try:
            digest_filename(digest)
        except ValueError as error:
            raise ValueError(
                "Manifest deletion requires a lowercase sha256 digest."
            ) from error
        url = f"{self.base_url}/{self.repository}/manifests/{digest}"
        try:
            status, body, headers = self._make_request("DELETE", url)
        except RegistryAuthenticationError:
            raise
        except RegistryRequestError as error:
            raise RegistryRequestError(
                f"{error} The deletion outcome of {digest} is unknown; verify "
                "the repository before running the command again."
            ) from error
        if status in (200, 202, 204):
            return
        error = self._error(
            "Manifest delete", url, status, body, headers, permission="delete"
        )
        codes = {code.upper() for code, _ in (_registry_errors(body or b"") or [])}
        if status == 405 or "UNSUPPORTED" in codes:
            raise RegistryDeletionUnsupportedError(
                f"{error} The registry does not allow manifest deletion for "
                f"{self.repository}; deletion may be disabled by the registry "
                "operator or by an immutability or retention policy."
            )
        raise error

    def list_tags(self, page_size: Optional[int] = None) -> List[str]:
        """List every tag, following pagination; any failure aborts the listing."""
        if page_size is not None and (type(page_size) is not int or page_size < 1):
            raise ValueError("Tag page size must be a positive integer.")
        path = f"/v2/{self.repository}/tags/list"
        url = f"{self.base_url}/{self.repository}/tags/list"
        if page_size is not None:
            url += "?" + urllib.parse.urlencode({"n": page_size})
        tags: List[str] = []
        seen_tags = set()
        seen_pages = set()
        for _ in range(MAX_TAG_PAGES):
            page_key = _page_key(url)
            if page_key in seen_pages:
                raise RegistryRequestError(
                    "Registry tag pagination repeated a page; refusing to continue."
                )
            seen_pages.add(page_key)
            status, body, headers = self._make_request(
                "GET", url, headers={"Accept": "application/json"}
            )
            if status != 200:
                raise self._error("Tag list", url, status, body, headers)
            for tag in self._parse_tag_page(body):
                if tag not in seen_tags:
                    seen_tags.add(tag)
                    tags.append(tag)
            if len(tags) > MAX_LISTED_TAGS:
                raise RegistryRequestError(
                    f"Registry listed more than {MAX_LISTED_TAGS} tags; refusing to continue."
                )
            next_url = _next_link(_header(headers, "Link"))
            if next_url is None:
                return tags
            url = self._validated_tag_page_url(url, next_url, path)
        raise RegistryRequestError(
            f"Registry tag pagination exceeded {MAX_TAG_PAGES} pages."
        )

    def _parse_tag_page(self, body: bytes) -> List[str]:
        try:
            document = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RegistryRequestError(
                "Registry returned an invalid tag list response."
            ) from error
        if not isinstance(document, dict):
            raise RegistryRequestError("Registry tag list response was not an object.")
        name = document.get("name")
        if name is not None and name != self.repository:
            raise RegistryRequestError(
                "Registry tag list response named a different repository."
            )
        page = document.get("tags")
        if page is None:
            return []
        if not isinstance(page, list) or not all(
            isinstance(tag, str) and _TAG.fullmatch(tag) for tag in page
        ):
            raise RegistryRequestError(
                "Registry tag list response contained an invalid tag."
            )
        return page

    def _validated_tag_page_url(self, current: str, link: str, path: str) -> str:
        target = urllib.parse.urljoin(current, link)
        parsed = urllib.parse.urlsplit(target)
        if (
            not self._is_registry_url(target)
            or parsed.fragment
            or urllib.parse.unquote(parsed.path) != path
            or parsed.path != path
        ):
            raise RegistryRequestError(
                "Registry tag pagination link points outside this repository's "
                "tag list; refusing to follow it."
            )
        return target

    def verify_manifest_descriptor(
        self, reference: str, expected_digest: str, expected_size: int, expected_media_type: str
    ) -> None:
        """Verify the manifest descriptor a signer resolves through HEAD."""
        digest_filename(expected_digest)
        if type(expected_size) is not int or expected_size < 0:
            raise ValueError("Expected manifest size must be a non-negative integer.")
        url = f"{self.base_url}/{self.repository}/manifests/{reference}"
        status, _, headers = self._make_request("HEAD", url, headers={"Accept": MANIFEST_ACCEPT})
        if status != 200:
            raise RegistryRequestError(f"Manifest descriptor HEAD failed with HTTP {status}.")
        normalized = {name.lower(): value for name, value in headers.items()}
        try:
            size = int(normalized.get("content-length", ""))
        except (TypeError, ValueError):
            size = None
        media_type = (normalized.get("content-type") or "").split(";", 1)[0].strip().lower()
        if (
            normalized.get("docker-content-digest") != expected_digest
            or size != expected_size
            or media_type != expected_media_type.lower()
        ):
            raise BlobIntegrityError(
                "Registry manifest HEAD descriptor does not match the built digest, size, or media type."
            )

    def _get_blob_opener(self):
        with self._blob_opener_lock:
            if self._blob_opener is None:
                self._blob_opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}),
                    urllib.request.HTTPSHandler(context=self._ssl_context),
                    NoRedirect(),
                )
            return self._blob_opener

    def _open_blob_response(self, url: str, retry_auth: bool = True):
        _check_transport(self.base_url, url, self.insecure)
        with self._token_lock:
            sent_token = self._bearer_token
            request = urllib.request.Request(
                url, headers=self._authorization_headers(url)
            )
        auth_challenge = None
        http_error = None
        try:
            response = self._get_blob_opener().open(request, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            self._observe_rate_limit(error.headers, url)
            if retry_auth:
                auth_challenge = self._bearer_challenge(request, error)
            if auth_challenge is None and error.code not in REDIRECT_STATUSES:
                raise
            http_error = error

        # Exchange tokens and follow redirects after leaving the HTTPError
        # handler so later failures cannot chain its credential-bearing reason.
        if auth_challenge is not None:
            if self._refresh_bearer_token(auth_challenge, http_error, sent_token):
                http_error.close()
                return self._open_blob_response(url, retry_auth=False)
            raise http_error
        if http_error is not None:
            location = http_error.headers.get("Location")
            http_error.close()
            if not location:
                raise RegistryRequestError(
                    "Registry blob redirect did not include a Location."
                )
            return self._open_blob_redirect(url, location)

        self._observe_rate_limit(response.headers, url)
        if response.status in REDIRECT_STATUSES:
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise RegistryRequestError(
                    "Registry blob redirect did not include a Location."
                )
            return self._open_blob_redirect(url, location)
        return response

    def _open_blob_redirect(self, url: str, location: str):
        target = _join_url(url, location, self.insecure)
        _check_blob_redirect(self.base_url, target, self.insecure)
        # Storage receives no registry credentials, even on the same origin;
        # SafeRedirect applies the same blob policy to every later hop.
        request = urllib.request.Request(target)
        setattr(request, BLOB_REGISTRY_ATTRIBUTE, self.base_url)
        return self._opener.open(request, timeout=self.timeout)

    def _download_blob_once(
        self,
        url: str,
        staged: Path,
        digest: str,
        expected_size: int,
    ) -> None:
        hasher = hashlib.sha256()
        size = 0
        with self._open_blob_response(url) as response:
            if response.status != 200:
                error = RegistryRequestError(
                    f"Blob download failed with HTTP {response.status}."
                )
                error.status = response.status
                raise error
            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    response_size = int(content_length)
                except (TypeError, ValueError):
                    response_size = None
                if response_size is None:
                    raise RegistryRequestError(
                        "Registry returned an invalid blob Content-Length."
                    )
                if response_size != expected_size:
                    raise BlobIntegrityError(
                        f"Blob Content-Length is {response_size}, expected "
                        f"{expected_size}."
                    )

            with staged.open("wb") as target:
                while True:
                    chunk = response.read(TRANSFER_CHUNK_SIZE)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > expected_size:
                        raise BlobIntegrityError(
                            f"Downloaded blob exceeds expected size {expected_size}."
                        )
                    hasher.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())

        actual_digest = f"sha256:{hasher.hexdigest()}"
        if size != expected_size:
            raise BlobIntegrityError(
                f"Downloaded blob has size {size}, expected {expected_size}."
            )
        if actual_digest != digest:
            raise BlobIntegrityError(
                f"Downloaded blob hashes to {actual_digest}, expected {digest}."
            )

    def pull_blob(self, digest: str, dest_path: Path, expected_size: int) -> bool:
        """Stream a blob to a verified temporary file, then publish atomically."""
        digest_filename(digest)
        if type(expected_size) is not int or expected_size < 0:
            raise ValueError("Expected registry blob size must be a non-negative integer.")

        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if dest_path.exists() or dest_path.is_symlink():
            if blob_matches(dest_path, digest, expected_size):
                return False
            raise BlobIntegrityError(
                f"Existing registry blob {dest_path} does not match {digest} "
                f"and size {expected_size}; refusing to overwrite it."
            )

        staged = create_temporary_file(dest_path.parent, dest_path.name)
        url = f"{self.base_url}/{self.repository}/blobs/{digest}"
        try:
            for attempt in range(MAX_REQUEST_RETRIES + 1):
                try:
                    self._download_blob_once(url, staged, digest, expected_size)
                    publish_content_addressed(
                        staged, dest_path, digest, expected_size
                    )
                    return True
                except urllib.error.HTTPError as error:
                    error_url = getattr(error, "url", None) or url
                    if not self._is_registry_url(error_url):
                        self._observe_rate_limit(error.headers, error_url)
                    if _should_retry(error.code, error.headers, attempt):
                        time.sleep(_retry_delay(error.headers, attempt))
                        continue
                    try:
                        error_body = error.read(MAX_ERROR_BODY_BYTES)
                    except OSError:
                        error_body = b""
                    raise self._error(
                        "Blob download",
                        error_url,
                        error.code,
                        error_body,
                        error.headers,
                    ) from None
                except (
                    urllib.error.URLError,
                    TimeoutError,
                    OSError,
                    http.client.HTTPException,
                ) as error:
                    if attempt < MAX_REQUEST_RETRIES:
                        time.sleep(_retry_delay({}, attempt))
                        continue
                    raise RegistryConnectionError(
                        f"GET request to {self._safe_request_url(url)} failed after "
                        f"{attempt + 1} attempt(s): {type(error).__name__}."
                    ) from None
            raise RegistryRequestError(
                f"Blob download failed after {MAX_REQUEST_RETRIES + 1} attempts."
            )
        finally:
            staged.unlink(missing_ok=True)


def parse_image_reference(ref: str) -> Tuple[str, str, str]:
    """Parse an image reference into registry, repository, and tag or digest."""
    if not isinstance(ref, str) or not ref or ref != ref.strip():
        raise ValueError("Image reference must be a non-empty string.")
    if (
        "://" in ref
        or any(character.isspace() for character in ref)
        or any(character in ref for character in "?#")
    ):
        raise ValueError(
            "Image references must not include a URL scheme, query, fragment, "
            "or whitespace."
        )

    name, separator, digest = ref.partition("@")
    if separator:
        if "@" in digest:
            raise ValueError("Image reference contains more than one digest separator.")
        try:
            digest_filename(digest)
        except ValueError as error:
            raise ValueError(
                "Image digest references must use a lowercase sha256 digest."
            ) from error

    final_slash = name.rfind("/")
    final_component = name[final_slash + 1 :]
    if not final_component:
        raise ValueError("Image reference is missing a repository name.")
    if ":" in final_component:
        repository_component, tag = final_component.rsplit(":", 1)
        if not tag:
            raise ValueError("Image reference contains an empty tag.")
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
            raise ValueError(f"Image reference contains an invalid tag: {tag!r}.")
        name = name[: final_slash + 1] + repository_component
    else:
        tag = "latest"

    if not name or name.startswith("/") or name.endswith("/") or "//" in name:
        raise ValueError("Image reference contains an invalid repository name.")

    parts = name.split("/")
    first = parts[0]
    has_registry = len(parts) > 1 and (
        first == "localhost" or "." in first or ":" in first
    )
    if has_registry:
        registry = first
        repository = "/".join(parts[1:])
    else:
        registry = "docker.io"
        repository = name
        if "/" not in repository:
            repository = f"library/{repository}"

    if not repository or any(
        part in {"", ".", ".."} for part in repository.split("/")
    ):
        raise ValueError("Image reference contains an invalid repository name.")
    if registry in DOCKER_HUB_ALIASES and "/" not in repository:
        repository = f"library/{repository}"

    return registry, repository, digest if separator else tag
