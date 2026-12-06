"""Stdlib-only boundary primitives shared by the SEC filings ledger."""

from __future__ import annotations

import contextlib
import ipaddress
import os
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

DOTENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PLACEHOLDER_RE = re.compile(
    r"<[^<>@]+>|\$\{[^}]+\}|\byour[_-][a-z0-9_-]*[_-]here\b|"
    r"\b(?:changeme|replace[_-]me|todo)\b|\byou@example\.com\b",
    re.IGNORECASE,
)
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_NUMERIC_LABEL = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")
_PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


class BoundaryError(ValueError):
    """Raised when an untrusted boundary value violates the contract."""


def is_dotenv_example_placeholder(value: str) -> bool:
    """Return whether a value still looks like a sample or unexpanded placeholder."""
    return _PLACEHOLDER_RE.search(value.strip()) is not None


def normalize_host(host: str, *, context: str = "host", reject_private: bool = True) -> str:
    """Normalize an ASCII/IDNA hostname or IP and reject unsafe addresses."""
    candidate = host.strip().rstrip(".").lower()
    if not candidate:
        raise BoundaryError(f"{context} contains an empty hostname")
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        pass
    else:
        if reject_private and _is_forbidden_address(address):
            raise BoundaryError(f"{context} must not target a non-public address")
        return str(address)

    labels = candidate.split(".")
    if all(_NUMERIC_LABEL.fullmatch(label) for label in labels):
        raise BoundaryError(f"{context} contains an invalid IP address")
    try:
        ascii_host = candidate.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise BoundaryError(f"{context} contains an invalid hostname") from exc
    if len(ascii_host) > 253 or any(
        _HOST_LABEL.fullmatch(label) is None for label in ascii_host.split(".")
    ):
        raise BoundaryError(f"{context} contains an invalid hostname")
    labels = ascii_host.split(".")
    tld = labels[-1]
    if len(labels) < 2 or not (tld.isalpha() or tld.startswith("xn--")):
        raise BoundaryError(f"{context} contains an invalid hostname")
    if reject_private and (ascii_host == "localhost" or ascii_host.endswith(_PRIVATE_SUFFIXES)):
        raise BoundaryError(f"{context} must not target a private hostname")
    return ascii_host


def validate_https_url(
    url: str,
    *,
    context: str = "url",
    allowed_hosts: Iterable[str] | None = None,
) -> str:
    """Validate an HTTPS URL and return its normalized, allowlisted hostname."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise BoundaryError(f"{context} has an invalid URL or port") from exc
    if parts.scheme.lower() != "https":
        raise BoundaryError(f"{context} URL must use https://")
    if not parts.netloc:
        raise BoundaryError(f"{context} URL must include a host")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise BoundaryError(f"{context} URL must not include embedded credentials")
    if port == 0:
        raise BoundaryError(f"{context} URL has an invalid port")
    if not parts.hostname:
        raise BoundaryError(f"{context} URL must include a host")
    host = normalize_host(parts.hostname, context=context)
    if allowed_hosts is not None:
        allowed = {
            normalize_host(item, context=f"{context} allowlist", reject_private=False)
            for item in allowed_hosts
        }
        if host not in allowed:
            raise BoundaryError(f"{context} host {host!r} is not allowlisted")
    return host


def _is_forbidden_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return _is_forbidden_address(address.ipv4_mapped)
    return not address.is_global


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> Path:
    """Write text through a same-directory temp file and an atomic replace."""
    return _atomic_write(path, content.encode(encoding))


def atomic_write_bytes(path: Path, content: bytes) -> Path:
    """Write bytes through a same-directory temp file and an atomic replace."""
    return _atomic_write(path, bytes(content))


def _atomic_write(path: Path, payload: bytes) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=target.parent,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        _require_temporary_path(temporary_path).replace(target)
    except BaseException:
        if temporary_path is not None:
            with contextlib.suppress(OSError):
                temporary_path.unlink(missing_ok=True)
        raise
    return target


def _require_temporary_path(path: Path | None) -> Path:
    """Return the initialized temporary path or fail the atomic-write contract."""
    if path is None:
        raise RuntimeError("temporary file path was not initialized before replace")
    return path


def load_dotenv(path: Path) -> dict[str, str]:
    """Parse a minimal ``.env`` file, rejecting quotes and sample placeholders."""
    text = _read_dotenv_text(path)
    if text is None:
        return {}

    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        assignment = _parse_dotenv_line(raw_line, path)
        if assignment is None:
            continue
        key, value = assignment
        if is_dotenv_example_placeholder(value):
            raise BoundaryError(f"{key} in {path} still contains a sample placeholder")
        values[key] = value
    return values


def _read_dotenv_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise BoundaryError(f"cannot read .env file: {path}") from exc


def _parse_dotenv_line(raw_line: str, path: Path) -> tuple[str, str] | None:
    line = raw_line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export "):
        line = line[len("export ") :].lstrip()
    key, separator, raw_value = line.partition("=")
    key = key.strip()
    if not separator or DOTENV_KEY_RE.fullmatch(key) is None:
        return None
    return key, _parse_dotenv_value(raw_value.strip(), path=path, key=key)


def _parse_dotenv_value(value: str, *, path: Path, key: str) -> str:
    if value[:1] not in {"'", '"'}:
        return _strip_inline_comment(value)
    quote = value[0]
    end = value.find(quote, 1)
    if end == -1:
        raise BoundaryError(f"unclosed quote in {path} for {key}")
    trailing = value[end + 1 :].strip()
    if trailing and not trailing.startswith("#"):
        raise BoundaryError(f"unexpected trailing content in {path} for {key}")
    return value[1:end]


def _strip_inline_comment(value: str) -> str:
    return re.split(r"\s+#", value, maxsplit=1)[0].rstrip()


__all__ = [
    "DOTENV_KEY_RE",
    "BoundaryError",
    "atomic_write_bytes",
    "atomic_write_text",
    "is_dotenv_example_placeholder",
    "load_dotenv",
    "normalize_host",
    "validate_https_url",
]
