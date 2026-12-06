"""CLI boundary tests: subcommands, validation, exit codes, and dotenv."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from pathlib import Path

import httpx
import pytest

import sec_filings_ledger
from sec_filings_ledger.cli import main
from sec_filings_ledger.ledger import Ledger
from tests.conftest import (
    VALID_USER_AGENT,
    EdgarHandler,
    make_payload,
    read_fixture_json,
)

TICKER_CIK = "0000320193"


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == 0
    expected = distribution_version("sec-filings-ledger")
    assert capsys.readouterr().out.strip() == f"sec-filings-ledger {expected}"


def test_version_falls_back_when_distribution_metadata_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(_name: str) -> str:
        raise PackageNotFoundError

    monkeypatch.setattr(sec_filings_ledger, "version", missing)
    assert sec_filings_ledger._distribution_version() == "0.0.0+unknown"


def test_help_lists_subcommands(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    output = capsys.readouterr().out
    assert "sync" in output
    assert "export" in output


def test_no_subcommand_prints_help_and_succeeds(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    output = capsys.readouterr().out
    assert "usage" in output.lower()
    assert "sync" in output
    assert "export" in output


def test_unknown_flag_is_usage_error() -> None:
    assert main(["--definitely-not-a-flag"]) == 64


@pytest.mark.parametrize(
    "args",
    [
        ["sync"],
        ["sync", "--cik", "0"],
        ["sync", "--cik", "abc"],
        ["sync", "--cik", "12345678901"],
        ["sync", "--cik", "1", "--max-filings-per-cik", "0"],
        ["sync", "--cik", "1", "--max-filings-per-cik", "1001"],
        ["sync", "--cik", "1", "--max-doc-bytes", "0"],
        ["sync", "--cik", "1", "--max-doc-bytes", "52428801"],
        ["sync", "--cik", "1", "--max-docs-per-run", "0"],
        ["sync", "--cik", "1", "--max-docs-per-run", "501"],
        ["sync", "--cik", "1", "--rate-limit", "0"],
        ["sync", "--cik", "1", "--rate-limit", "8.1"],
        ["sync", "--cik", "1", "--timeout", "0"],
        ["sync", "--cik", "1", "--timeout", "120.1"],
        ["sync", "--cik", "1", "--max-retries", "6"],
        ["sync", "--cik", "1", "--export", "xlsx"],
        ["sync", "--cik", "1", "--since", "2026-02-30"],
        ["export", "--format", "none"],
        ["export", "--cik", "0"],
    ],
)
def test_invalid_flags_exit_usage_without_side_effects(args: Sequence[str], tmp_path: Path) -> None:
    assert main(list(args)) == 64
    assert not (tmp_path / "out").exists()


def test_missing_user_agent_fails_closed(
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    assert main(["sync", "--cik", "320193"], transport=httpx.MockTransport(handler)) == 64
    assert "SEC_USER_AGENT" in capsys.readouterr().err
    assert not (cli_env / "out").exists()
    assert seen == []


def test_invalid_user_agent_fails_closed(cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert (
        main(
            ["sync", "--cik", "320193", "--user-agent", "no-contact-info"],
            transport=handler.transport(),
        )
        == 64
    )
    assert "User-Agent" in capsys.readouterr().err or "user agent" in capsys.readouterr().err
    assert not (cli_env / "out").exists()
    assert handler.requests == []


def test_env_example_placeholder_fails_closed(
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    (cli_env / ".env").write_text(
        "SEC_USER_AGENT=sec-filings-ledger/0.1 you@example.com\n",
        encoding="utf-8",
    )
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert main(["sync", "--cik", "320193"], transport=handler.transport()) == 64
    assert "placeholder" in capsys.readouterr().err.lower()
    assert not (cli_env / "out").exists()
    assert handler.requests == []


def test_dotenv_user_agent_is_used_when_environment_is_empty(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    (cli_env / ".env").write_text(f"SEC_USER_AGENT={VALID_USER_AGENT}\n", encoding="utf-8")
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert main(["sync", "--cik", "320193", "--export", "none"], transport=handler.transport()) == 0
    assert len(handler.requests) == 1
    assert handler.requests[0].headers["User-Agent"] == VALID_USER_AGENT


def test_unclosed_dotenv_quote_exits_usage(
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    (cli_env / ".env").write_text(
        'SEC_USER_AGENT="app/1.0 <ops@example.com>\n',
        encoding="utf-8",
    )
    assert main(["sync", "--cik", "320193"]) == 64
    assert "unclosed quote" in capsys.readouterr().err
    assert not (cli_env / "out").exists()


def test_environment_user_agent_beats_dotenv(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (cli_env / ".env").write_text(
        "SEC_USER_AGENT=dotenv/1.0 <dotenv@example.com>\n", encoding="utf-8"
    )
    monkeypatch.setenv("SEC_USER_AGENT", VALID_USER_AGENT)
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert main(["sync", "--cik", "320193", "--export", "none"], transport=handler.transport()) == 0
    assert handler.requests[0].headers["User-Agent"] == VALID_USER_AGENT


def test_sync_success_summary_and_default_out_dir(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert main(["sync", "--cik", "320193"], transport=handler.transport()) == 0
    assert (cli_env / "out" / "ledger.sqlite").exists()
    output = capsys.readouterr().out
    assert "documents.csv" in output
    assert "5" in output


def test_watchlist_and_repeated_cik_are_deduplicated(cli_env: Path) -> None:
    watchlist = cli_env / "watchlist.txt"
    watchlist.write_text("# comment\n320193\n", encoding="utf-8")
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert (
        main(
            [
                "sync",
                "--cik",
                "0000320193",
                "--watchlist",
                str(watchlist),
                "--export",
                "none",
            ],
            transport=handler.transport(),
        )
        == 0
    )
    assert len(handler.requests) == 1


def test_watchlist_missing_file_is_usage_error(cli_env: Path) -> None:
    assert main(["sync", "--watchlist", str(cli_env / "missing.txt")]) == 64
    assert not (cli_env / "out").exists()


def test_bad_watchlist_line_is_usage_error(cli_env: Path) -> None:
    watchlist = cli_env / "watchlist.txt"
    watchlist.write_text("320193\nnope\n", encoding="utf-8")
    assert main(["sync", "--watchlist", str(watchlist)]) == 64
    assert not (cli_env / "out").exists()


def test_custom_out_dir(cli_env: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert (
        main(
            ["sync", "--cik", "320193", "--out-dir", "custom", "--export", "csv"],
            transport=handler.transport(),
        )
        == 0
    )
    assert (cli_env / "custom" / "ledger.sqlite").exists()
    assert (cli_env / "custom" / "documents.csv").exists()
    assert not (cli_env / "custom" / "documents.parquet").exists()


def test_export_requires_existing_ledger(cli_env: Path) -> None:
    assert main(["export"]) == 64
    assert not (cli_env / "out").exists()


def test_export_run_id_requires_changed_only(cli_env: Path) -> None:
    with Ledger.open(cli_env / "out" / "ledger.sqlite") as ledger:
        ledger.create_run(
            "20260101T000000Z-aaaaaaaa", started_at="2026-01-01T00:00:00Z", watchlist_count=1
        )
    assert main(["export", "--run-id", "20260101T000000Z-aaaaaaaa"]) == 64


def test_export_unknown_run_id(cli_env: Path) -> None:
    with Ledger.open(cli_env / "out" / "ledger.sqlite"):
        pass
    assert (
        main(
            [
                "export",
                "--changed-only",
                "--run-id",
                "20990101T000000Z-deadbeef",
            ]
        )
        == 64
    )


def test_export_offline_without_user_agent(cli_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert main(["sync", "--cik", "320193", "--export", "none"], transport=handler.transport()) == 0
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    assert main(["export", "--format", "both"]) == 0
    assert (cli_env / "out" / "documents.csv").exists()
    assert (cli_env / "out" / "documents.parquet").exists()


def test_export_changed_only_and_filters(cli_env: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert main(["sync", "--cik", "320193", "--export", "none"], transport=handler.transport()) == 0
    assert main(["export", "--changed-only", "--format", "csv"]) == 0
    assert (cli_env / "out" / "changes.csv").exists()
    assert not (cli_env / "out" / "changes.parquet").exists()


@pytest.mark.usefixtures("cli_env")
def test_user_agent_flag_beats_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEC_USER_AGENT", "env/1.0 <env@example.com>")
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert (
        main(
            [
                "sync",
                "--cik",
                "320193",
                "--export",
                "none",
                "--user-agent",
                "flag/1.0 <flag@example.com>",
            ],
            transport=handler.transport(),
        )
        == 0
    )
    assert handler.requests[0].headers["User-Agent"] == "flag/1.0 <flag@example.com>"


def test_module_entrypoint_help() -> None:
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "sec_filings_ledger", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "usage" in result.stdout.lower()


def test_module_entrypoint_without_args_prints_help() -> None:
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "sec_filings_ledger"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "usage" in result.stdout.lower()


@pytest.mark.usefixtures("cli_env")
def test_empty_batch_exit_code_through_cli() -> None:
    handler = EdgarHandler({TICKER_CIK: make_payload([])})
    assert main(["sync", "--cik", "320193"], transport=handler.transport()) == 3


@pytest.mark.usefixtures("cli_env")
def test_unavailable_exit_code_through_cli() -> None:
    handler = EdgarHandler({}, fail_ciks=(TICKER_CIK,))
    assert main(["sync", "--cik", "320193"], transport=handler.transport()) == 69


def test_schema_error_exit_code_through_cli(cli_env: Path) -> None:
    (cli_env / "out").mkdir()
    connection = sqlite3.connect(cli_env / "out" / "ledger.sqlite")
    connection.execute("PRAGMA user_version = 2")
    connection.commit()
    connection.close()
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert main(["sync", "--cik", "320193"], transport=handler.transport()) == 1
