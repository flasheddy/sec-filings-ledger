"""Contract-completeness tests for SQLite, CSV, and Parquet boundaries."""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from pathlib import Path

import httpx
import pytest

from sec_filings_ledger.cli import main
from sec_filings_ledger.ledger import Ledger
from sec_filings_ledger.schemas import CHANGES_SCHEMA, DOCUMENTS_SCHEMA
from tests.conftest import make_filing, make_payload, read_parquet

EXPECTED_COLUMNS: dict[str, list[tuple[str, str, int, int]]] = {
    "runs": [
        ("run_id", "TEXT", 1, 1),
        ("started_at", "TEXT", 1, 0),
        ("finished_at", "TEXT", 0, 0),
        ("status", "TEXT", 1, 0),
        ("watchlist_count", "INTEGER", 1, 0),
        ("synced_cik_count", "INTEGER", 1, 0),
        ("filings_seen", "INTEGER", 1, 0),
        ("filings_added", "INTEGER", 1, 0),
        ("filings_updated", "INTEGER", 1, 0),
        ("docs_fetched", "INTEGER", 1, 0),
        ("error_count", "INTEGER", 1, 0),
    ],
    "entities": [
        ("cik", "TEXT", 1, 1),
        ("company_name", "TEXT", 1, 0),
        ("tickers", "TEXT", 0, 0),
        ("exchanges", "TEXT", 0, 0),
        ("sic", "TEXT", 0, 0),
        ("sic_description", "TEXT", 0, 0),
        ("fiscal_year_end", "TEXT", 0, 0),
        ("last_synced_at", "TEXT", 1, 0),
    ],
    "filings": [
        ("cik", "TEXT", 1, 1),
        ("accession_number", "TEXT", 1, 2),
        ("form", "TEXT", 1, 0),
        ("filing_date", "TEXT", 1, 0),
        ("report_date", "TEXT", 0, 0),
        ("acceptance_datetime", "TEXT", 0, 0),
        ("primary_document", "TEXT", 0, 0),
        ("primary_doc_description", "TEXT", 0, 0),
        ("primary_doc_url", "TEXT", 0, 0),
        ("items", "TEXT", 0, 0),
        ("file_number", "TEXT", 0, 0),
        ("size_bytes", "INTEGER", 1, 0),
        ("is_xbrl", "INTEGER", 1, 0),
        ("is_inline_xbrl", "INTEGER", 1, 0),
        ("record_hash", "TEXT", 1, 0),
        ("doc_status", "TEXT", 1, 0),
        ("doc_attempts", "INTEGER", 1, 0),
        ("doc_local_path", "TEXT", 0, 0),
        ("doc_sha256", "TEXT", 0, 0),
        ("doc_fetched_bytes", "INTEGER", 0, 0),
        ("doc_fetched_at", "TEXT", 0, 0),
        ("first_seen_run_id", "TEXT", 1, 0),
        ("last_seen_run_id", "TEXT", 1, 0),
        ("first_seen_at", "TEXT", 1, 0),
        ("last_seen_at", "TEXT", 1, 0),
    ],
    "filing_changes": [
        ("change_id", "INTEGER", 0, 1),
        ("run_id", "TEXT", 1, 0),
        ("cik", "TEXT", 1, 0),
        ("accession_number", "TEXT", 1, 0),
        ("change_type", "TEXT", 1, 0),
        ("changed_at", "TEXT", 1, 0),
        ("previous_hash", "TEXT", 0, 0),
        ("current_hash", "TEXT", 1, 0),
    ],
    "run_errors": [
        ("error_id", "INTEGER", 0, 1),
        ("run_id", "TEXT", 1, 0),
        ("cik", "TEXT", 1, 0),
        ("accession_number", "TEXT", 0, 0),
        ("stage", "TEXT", 1, 0),
        ("error_type", "TEXT", 1, 0),
        ("message", "TEXT", 1, 0),
        ("occurred_at", "TEXT", 1, 0),
    ],
}

EXPECTED_CHECKS = [
    "CHECK (status IN ('running', 'completed', 'completed_with_errors', 'failed'))",
    "CHECK (watchlist_count >= 0)",
    "CHECK (synced_cik_count >= 0)",
    "CHECK (filings_seen >= 0)",
    "CHECK (filings_added >= 0)",
    "CHECK (filings_updated >= 0)",
    "CHECK (docs_fetched >= 0)",
    "CHECK (error_count >= 0)",
    "CHECK (size_bytes >= 0)",
    "CHECK (is_xbrl IN (0, 1))",
    "CHECK (is_inline_xbrl IN (0, 1))",
    "CHECK (doc_status IN ('not_requested', 'fetched', 'skipped_limit', 'failed'))",
    "CHECK (doc_attempts >= 0)",
    "CHECK (doc_fetched_bytes IS NULL OR doc_fetched_bytes >= 0)",
    "CHECK (change_type IN ('added', 'metadata_updated', 'doc_fetched'))",
    "CHECK (stage IN ('fetch_submissions', 'validate_submissions', "
    "'fetch_document', 'write_ledger'))",
]


def test_every_table_and_column_matches_contract(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        connection = ledger.connection
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        for table, expected in EXPECTED_COLUMNS.items():
            actual = [
                (row[1], row[2], row[3], row[5])
                for row in connection.execute(f"PRAGMA table_info({table})")
            ]
            assert actual == expected, table


def test_all_check_constraints_are_present(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        schema_sql = " ".join(
            re.sub(r"\s+", " ", row[0])
            for row in ledger.connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL"
            )
        )
    for check in EXPECTED_CHECKS:
        assert check in schema_sql, check


def test_check_constraints_reject_invalid_rows(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        with pytest.raises(sqlite3.IntegrityError):
            ledger.connection.execute(
                "INSERT INTO runs VALUES (?, ?, NULL, 'bogus', 0, 0, 0, 0, 0, 0, 0)",
                ("r1", "2026-01-01T00:00:00Z"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            ledger.connection.execute(
                "INSERT INTO runs VALUES (?, ?, NULL, 'completed', -1, 0, 0, 0, 0, 0, 0)",
                ("r1", "2026-01-01T00:00:00Z"),
            )


def _all_tables_transport() -> httpx.MockTransport:
    payload = make_payload(
        [
            make_filing(
                "0000000001-26-000001",
                filing_date="2026-11-20",
                primary_document="good.htm",
                description="GOOD DOC",
            ),
            make_filing(
                "0000000001-26-000002",
                filing_date="2026-11-19",
                primary_document="bad.htm",
            ),
            make_filing(
                "0000000001-26-000003",
                filing_date="2026-11-18",
                primary_document="",
            ),
        ],
        tickers=("AAPL", ""),
        exchanges=("Nasdaq", ""),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://data.sec.gov/"):
            return httpx.Response(
                200,
                content=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
        if url.endswith("bad.htm"):
            return httpx.Response(404, content=b"missing")
        return httpx.Response(
            200,
            content=b"<html>good</html>",
            headers={"Content-Type": "text/html"},
        )

    return httpx.MockTransport(handler)


def test_all_five_tables_and_export_columns_are_written(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        main(
            [
                "sync",
                "--cik",
                "320193",
                "--fetch-docs",
                "--max-retries",
                "0",
            ],
            transport=_all_tables_transport(),
        )
        == 0
    )
    capsys.readouterr()

    connection = sqlite3.connect(cli_env / "out" / "ledger.sqlite")
    connection.row_factory = sqlite3.Row
    assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    assert connection.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == 1
    assert connection.execute("SELECT COUNT(*) FROM filings").fetchone()[0] == 3
    assert connection.execute("SELECT COUNT(*) FROM filing_changes").fetchone()[0] == 4
    assert connection.execute("SELECT COUNT(*) FROM run_errors").fetchone()[0] == 1

    fetched = connection.execute("SELECT * FROM filings WHERE doc_status = 'fetched'").fetchone()
    assert fetched["doc_local_path"].endswith("good.htm")
    assert len(fetched["doc_sha256"]) == 64
    assert fetched["doc_fetched_bytes"] == len(b"<html>good</html>")
    assert fetched["doc_fetched_at"]
    assert fetched["first_seen_run_id"] == fetched["last_seen_run_id"]

    not_requested = connection.execute(
        "SELECT * FROM filings WHERE primary_document IS NULL"
    ).fetchone()
    assert not_requested["doc_status"] == "not_requested"
    assert not_requested["doc_attempts"] == 0
    connection.close()

    with (cli_env / "out" / "documents.csv").open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == DOCUMENTS_SCHEMA.names
        rows = list(reader)
    assert len(rows) == 3
    assert rows[0]["tickers"] == "AAPL"
    assert rows[0]["is_xbrl"] in {"true", "false"}

    parquet = read_parquet(cli_env / "out" / "documents.parquet")
    assert parquet.schema.equals(DOCUMENTS_SCHEMA, check_metadata=False)

    assert main(["export", "--changed-only", "--out-dir", "out"]) == 0
    with (cli_env / "out" / "changes.csv").open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == CHANGES_SCHEMA.names
        changes = list(reader)
    assert len(changes) == 4
    assert {row["change_type"] for row in changes} == {"added", "doc_fetched"}
    assert read_parquet(cli_env / "out" / "changes.parquet").schema.equals(
        CHANGES_SCHEMA, check_metadata=False
    )


def test_every_declared_column_is_written_by_export_queries(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        ledger.connection.execute(
            "INSERT INTO runs VALUES (?, ?, ?, 'completed', 1, 1, 1, 1, 0, 0, 0)",
            ("r1", "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z"),
        )
        ledger.connection.execute(
            "INSERT INTO entities VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "0000320193",
                "Apple Inc.",
                "AAPL",
                "Nasdaq",
                "3571",
                "Electronic Computers",
                "0925",
                "2026-01-01T00:00:00Z",
            ),
        )
        ledger.connection.execute(
            """
            INSERT INTO filings (
                cik, accession_number, form, filing_date, report_date, acceptance_datetime,
                primary_document, primary_doc_description, primary_doc_url, items, file_number,
                size_bytes, is_xbrl, is_inline_xbrl, record_hash, doc_status, doc_attempts,
                doc_local_path, doc_sha256, doc_fetched_bytes, doc_fetched_at,
                first_seen_run_id, last_seen_run_id, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "0000320193",
                "0000000001-26-000001",
                "8-K",
                "2026-11-09",
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                0,
                0,
                0,
                "a" * 64,
                "not_requested",
                0,
                None,
                None,
                None,
                None,
                "r1",
                "r1",
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:00Z",
            ),
        )
        ledger.connection.execute(
            """
            INSERT INTO filing_changes (
                run_id, cik, accession_number, change_type, changed_at,
                previous_hash, current_hash
            ) VALUES (?, ?, ?, 'added', ?, NULL, ?)
            """,
            ("r1", "0000320193", "0000000001-26-000001", "2026-01-01T00:00:00Z", "a" * 64),
        )
        ledger.connection.execute(
            """
            INSERT INTO run_errors (
                run_id, cik, accession_number, stage, error_type, message, occurred_at
            ) VALUES (?, ?, NULL, 'write_ledger', 'OSError', 'disk full', ?)
            """,
            ("r1", "0000320193", "2026-01-01T00:00:00Z"),
        )
        ledger.connection.commit()

    assert main(["export", "--out-dir", str(tmp_path), "--format", "both"]) == 0
    assert main(["export", "--out-dir", str(tmp_path), "--format", "both", "--changed-only"]) == 0
    with (tmp_path / "documents.csv").open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == DOCUMENTS_SCHEMA.names
        assert len(list(reader)) == 1
    with (tmp_path / "changes.csv").open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == CHANGES_SCHEMA.names
        assert len(list(reader)) == 1
    assert read_parquet(tmp_path / "documents.parquet").num_rows == 1
    assert read_parquet(tmp_path / "changes.parquet").num_rows == 1
