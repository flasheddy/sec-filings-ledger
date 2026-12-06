"""Tests for configuration loading and fail-closed input validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from sec_filings_ledger.config import (
    ConfigError,
    load_dotenv,
    normalize_cik,
    parse_forms,
    parse_since,
    parse_watchlist,
    resolve_user_agent,
    validate_user_agent,
)

VALID_UA = "sec-filings-ledger/0.1 <ops@example.com>"


def test_load_dotenv_parses_supported_syntax(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# comment\n"
        "\n"
        "SEC_USER_AGENT=ledger/1.0 <ops@example.com>\n"
        "export QUOTED='single value'\n"
        'DOUBLE="double value" # quoted with comment\n'
        "INLINE=value # trailing comment\n"
        "EMPTY=\n",
        encoding="utf-8",
    )
    values = load_dotenv(dotenv)
    assert values == {
        "SEC_USER_AGENT": "ledger/1.0 <ops@example.com>",
        "QUOTED": "single value",
        "DOUBLE": "double value",
        "INLINE": "value",
        "EMPTY": "",
    }


def test_load_dotenv_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_dotenv(tmp_path / "missing.env") == {}


def test_load_dotenv_rejects_unclosed_quote(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        'SEC_USER_AGENT="app/1.0 <ops@example.com>\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="unclosed quote"):
        load_dotenv(dotenv)


def test_resolve_user_agent_precedence(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text("SEC_USER_AGENT=dotenv/1.0 <dotenv@example.com>\n", encoding="utf-8")
    environ = {"SEC_USER_AGENT": "environ/1.0 <environ@example.com>"}

    assert (
        resolve_user_agent(
            "explicit/1.0 <explicit@example.com>",
            environ=environ,
            dotenv_path=dotenv,
        )
        == "explicit/1.0 <explicit@example.com>"
    )
    assert resolve_user_agent(None, environ=environ, dotenv_path=dotenv) == (
        "environ/1.0 <environ@example.com>"
    )
    assert resolve_user_agent(None, environ={}, dotenv_path=dotenv) == (
        "dotenv/1.0 <dotenv@example.com>"
    )


def test_resolve_user_agent_dotenv_never_overrides_environment(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text("SEC_USER_AGENT=dotenv/1.0 <dotenv@example.com>\n", encoding="utf-8")
    assert resolve_user_agent(None, environ={"SEC_USER_AGENT": VALID_UA}, dotenv_path=dotenv) == (
        VALID_UA
    )


def test_resolve_user_agent_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="SEC_USER_AGENT"):
        resolve_user_agent(None, environ={}, dotenv_path=tmp_path / ".env")


@pytest.mark.parametrize(
    "value",
    [
        "",
        "short",
        "onlyonecontact@example.com",
        "app/1.0 contact",
        "app/1.0\nops@example.com",
        "app/1.0 ops@example.com\r\nInjected: yes",
        "app/1.0 <ops@example.com>\u00e9",
        "app/1.0 " + "x" * 250,
    ],
)
def test_invalid_user_agents_are_rejected(value: str) -> None:
    with pytest.raises(ConfigError):
        validate_user_agent(value)


def test_valid_user_agent_tokens() -> None:
    assert validate_user_agent(VALID_UA) == VALID_UA
    assert validate_user_agent("app/1.0 <ops@example.co.uk>") == "app/1.0 <ops@example.co.uk>"


@pytest.mark.parametrize(
    "value",
    [
        "sec-filings-ledger/0.1 you@example.com",
        "app/1.0 <you@example.com>",
    ],
)
def test_validate_user_agent_rejects_env_example_placeholder(value: str) -> None:
    with pytest.raises(ConfigError, match="placeholder"):
        validate_user_agent(value)


def test_resolve_user_agent_rejects_dotenv_placeholder(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "SEC_USER_AGENT=sec-filings-ledger/0.1 you@example.com\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="placeholder"):
        resolve_user_agent(None, environ={}, dotenv_path=dotenv)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("320193", "0000320193"),
        ("0000320193", "0000320193"),
        ("1", "0000000001"),
    ],
)
def test_normalize_cik(raw: str, expected: str) -> None:
    assert normalize_cik(raw) == expected


@pytest.mark.parametrize("raw", ["", "0", "0000000000", "abc", "12345678901", "-1", "1.5"])
def test_normalize_cik_rejects(raw: str) -> None:
    with pytest.raises(ConfigError):
        normalize_cik(raw)


def test_parse_watchlist_deduplicates_and_preserves_order(tmp_path: Path) -> None:
    watchlist = tmp_path / "watchlist.txt"
    watchlist.write_text(
        "# large caps\n320193\n\n  789019  # Microsoft\n320193\n0000320193\n# trailing\n",
        encoding="utf-8",
    )
    assert parse_watchlist(watchlist) == ["0000320193", "0000789019"]


def test_parse_watchlist_reports_line_number(tmp_path: Path) -> None:
    watchlist = tmp_path / "watchlist.txt"
    watchlist.write_text("320193\nnot-a-cik\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="line 2"):
        parse_watchlist(watchlist)


def test_parse_watchlist_accepts_utf8_bom(tmp_path: Path) -> None:
    watchlist = tmp_path / "watchlist.txt"
    watchlist.write_text("\ufeff320193\n", encoding="utf-8")
    assert parse_watchlist(watchlist) == ["0000320193"]


def test_parse_watchlist_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="watchlist"):
        parse_watchlist(tmp_path / "missing.txt")


def test_parse_forms_trims_uppercases_and_drops_blanks() -> None:
    assert parse_forms("10-k, 8-K ,,") == ("10-K", "8-K")
    assert parse_forms("") == ()
    assert parse_forms(None) == ()


def test_parse_since_validates_iso_date() -> None:
    assert parse_since("2024-02-29") == "2024-02-29"
    assert parse_since(None) is None
    for raw in ("2024-02-30", "2024/01/01", "20240101", "2024-1-1"):
        with pytest.raises(ConfigError):
            parse_since(raw)
