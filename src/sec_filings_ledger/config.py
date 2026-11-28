"""Configuration loading and fail-closed input validation."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import date
from pathlib import Path

USER_AGENT_ENV = "SEC_USER_AGENT"
USER_AGENT_EMAIL_RE = re.compile(r"^<?[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}>?$")
CIK_RE = re.compile(r"^[0-9]{1,10}$")
DOTENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SINCE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


class ConfigError(ValueError):
    """Raised when configuration cannot satisfy the CLI contract."""


def load_dotenv(path: Path) -> dict[str, str]:
    """Parse a minimal ``.env`` file without overriding process state."""
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read .env file: {path}") from exc

    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not DOTENV_KEY_RE.fullmatch(key):
            continue
        value = value.strip()
        if value and value[0] in {"'", '"'}:
            quote = value[0]
            end = value.find(quote, 1)
            if end == -1:
                raise ConfigError(f"unclosed quote in {path} for {key}")
            value = value[1:end]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        values[key] = value
    return values


def validate_user_agent(value: str) -> str:
    """Validate the SEC-required contact-bearing User-Agent."""
    if not 8 <= len(value) <= 200:
        raise ConfigError("SEC_USER_AGENT User-Agent must be 8..200 characters long")
    if any(not 0x20 <= ord(character) <= 0x7E for character in value):
        raise ConfigError("SEC_USER_AGENT User-Agent must contain printable ASCII characters only")
    tokens = value.split()
    if len(tokens) < 2:
        raise ConfigError("SEC_USER_AGENT User-Agent must identify the application and a contact")
    if not any(USER_AGENT_EMAIL_RE.fullmatch(token) for token in tokens):
        raise ConfigError("SEC_USER_AGENT User-Agent must contain an email contact address")
    return value


def resolve_user_agent(
    explicit: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    dotenv_path: Path | None = None,
) -> str:
    """Resolve User-Agent precedence: flag, process environment, then ``.env``."""
    environment = os.environ if environ is None else environ
    if explicit is not None:
        return validate_user_agent(explicit)
    if USER_AGENT_ENV in environment:
        return validate_user_agent(environment[USER_AGENT_ENV])
    dotenv = load_dotenv(Path(".env") if dotenv_path is None else dotenv_path)
    if USER_AGENT_ENV in dotenv:
        return validate_user_agent(dotenv[USER_AGENT_ENV])
    raise ConfigError(
        "SEC_USER_AGENT User-Agent is required; pass --user-agent or set SEC_USER_AGENT"
    )


def normalize_cik(raw: str) -> str:
    """Return a validated 10-digit zero-padded CIK."""
    if not CIK_RE.fullmatch(raw) or int(raw) == 0:
        raise ConfigError(f"invalid CIK {raw!r}; expected 1-10 ASCII digits and non-zero")
    return raw.zfill(10)


def parse_watchlist(path: Path) -> list[str]:
    """Parse one CIK per line, ignoring blank lines and ``#`` comments."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read watchlist file: {path}") from exc

    ciks: list[str] = []
    seen: set[str] = set()
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            cik = normalize_cik(line)
        except ConfigError as exc:
            raise ConfigError(f"invalid CIK at {path} line {line_number}: {line!r}") from exc
        if cik not in seen:
            seen.add(cik)
            ciks.append(cik)
    return ciks


def parse_forms(raw: str | None) -> tuple[str, ...]:
    """Parse a comma-separated form filter, trimming and uppercasing entries."""
    if raw is None:
        return ()
    forms: list[str] = []
    for part in raw.split(","):
        form = part.strip().upper()
        if form and form not in forms:
            forms.append(form)
    return tuple(forms)


def parse_since(raw: str | None) -> str | None:
    """Validate an inclusive ``YYYY-MM-DD`` filing-date lower bound."""
    if raw is None:
        return None
    if not SINCE_RE.fullmatch(raw):
        raise ConfigError(f"invalid --since date {raw!r}; expected YYYY-MM-DD")
    try:
        date.fromisoformat(raw)
    except ValueError as exc:
        raise ConfigError(f"invalid --since date {raw!r}; expected YYYY-MM-DD") from exc
    return raw


__all__ = [
    "ConfigError",
    "load_dotenv",
    "normalize_cik",
    "parse_forms",
    "parse_since",
    "parse_watchlist",
    "resolve_user_agent",
    "validate_user_agent",
]
