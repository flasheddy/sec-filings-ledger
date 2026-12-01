"""Tests for SQLite ledger schema, idempotency, and change tracking."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from sec_filings_ledger.ledger import Ledger, SchemaVersionError
from sec_filings_ledger.schemas import FilingMetadata, build_archive_url

RUN_ONE = "20260101T000000Z-aaaaaaaa"
RUN_TWO = "20260102T000000Z-bbbbbbbb"
RUN_THREE = "20260103T000000Z-cccccccc"
NOW = "2026-01-01T00:00:00Z"


def make_metadata(
    accession: str = "0000000001-26-000001",
    *,
    cik: str = "0000320193",
    form: str = "8-K",
    filing_date: str = "2026-11-09",
    description: str | None = None,
    size: int = 1024,
) -> FilingMetadata:
    primary_document = "filing.htm"
    return FilingMetadata(
        cik=cik,
        accession_number=accession,
        form=form,
        filing_date=filing_date,
        report_date="2026-11-05",
        acceptance_datetime="2026-11-09T21:30:40Z",
        primary_document=primary_document,
        primary_doc_description=description,
        primary_doc_url=build_archive_url(cik, accession, primary_document),
        items="8.01,9.01",
        file_number="001-36743",
        size_bytes=size,
        is_xbrl=True,
        is_inline_xbrl=True,
    )


def create_run(ledger: Ledger, run_id: str, *, watchlist_count: int = 1) -> None:
    ledger.create_run(run_id, started_at=NOW, watchlist_count=watchlist_count)


def seed_entity(ledger: Ledger, cik: str = "0000320193") -> None:
    ledger.upsert_entity(
        cik=cik,
        company_name=f"Company {cik}",
        tickers="AAPL",
        exchanges="Nasdaq",
        sic="3571",
        sic_description="Electronic Computers",
        fiscal_year_end="0925",
        last_synced_at=NOW,
    )


def test_new_ledger_initializes_schema_and_pragmas(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    with Ledger.open(path) as ledger:
        version = ledger.connection.execute("PRAGMA user_version").fetchone()[0]
        assert version == 1
        assert ledger.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert ledger.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        tables = {
            row[0]
            for row in ledger.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"runs", "entities", "filings", "filing_changes", "run_errors"} <= tables


def test_existing_wrong_schema_version_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 2")
    connection.execute("CREATE TABLE sentinel (value TEXT)")
    connection.commit()
    connection.close()

    with pytest.raises(SchemaVersionError):
        Ledger.open(path)

    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 2
    tables = {row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {"sentinel"}
    check.close()


def test_foreign_keys_are_enforced(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        create_run(ledger, RUN_ONE)
        with pytest.raises(sqlite3.IntegrityError):
            ledger.upsert_filing_metadata(make_metadata(), run_id=RUN_ONE, seen_at=NOW)


def test_filing_upsert_added_unchanged_updated(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        create_run(ledger, RUN_ONE)
        create_run(ledger, RUN_TWO)
        create_run(ledger, RUN_THREE)
        seed_entity(ledger)

        original = make_metadata()
        assert ledger.upsert_filing_metadata(original, run_id=RUN_ONE, seen_at=NOW) == "added"
        assert ledger.upsert_filing_metadata(original, run_id=RUN_TWO, seen_at=NOW) is None

        updated = original.model_copy(update={"primary_doc_description": "CURRENT REPORT"})
        assert (
            ledger.upsert_filing_metadata(updated, run_id=RUN_THREE, seen_at=NOW)
            == "metadata_updated"
        )

        row = ledger.connection.execute(
            "SELECT * FROM filings WHERE cik = ? AND accession_number = ?",
            ("0000320193", "0000000001-26-000001"),
        ).fetchone()
        assert row["primary_doc_description"] == "CURRENT REPORT"
        assert row["first_seen_run_id"] == RUN_ONE
        assert row["last_seen_run_id"] == RUN_THREE
        assert row["record_hash"] == updated.record_hash()

        changes = ledger.connection.execute(
            "SELECT * FROM filing_changes ORDER BY change_id"
        ).fetchall()
        assert [change["change_type"] for change in changes] == ["added", "metadata_updated"]
        assert changes[0]["previous_hash"] is None
        assert changes[0]["current_hash"] == original.record_hash()
        assert changes[1]["previous_hash"] == original.record_hash()
        assert changes[1]["current_hash"] == updated.record_hash()


def test_filing_upsert_persists_every_metadata_field(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        create_run(ledger, RUN_ONE)
        seed_entity(ledger)
        original = make_metadata()
        ledger.upsert_filing_metadata(original, run_id=RUN_ONE, seen_at=NOW)

        updated = original.model_copy(
            update={
                "form": "10-Q",
                "filing_date": "2026-11-10",
                "report_date": "2026-11-06",
                "acceptance_datetime": "2026-11-10T22:31:41Z",
                "primary_document": "updated.htm",
                "primary_doc_description": "UPDATED",
                "primary_doc_url": build_archive_url(
                    original.cik, original.accession_number, "updated.htm"
                ),
                "items": "1.01",
                "file_number": "001-99999",
                "size_bytes": 2048,
                "is_xbrl": False,
                "is_inline_xbrl": False,
            }
        )
        assert (
            ledger.upsert_filing_metadata(updated, run_id=RUN_ONE, seen_at=NOW)
            == "metadata_updated"
        )

        row = ledger.connection.execute(
            "SELECT * FROM filings WHERE cik = ? AND accession_number = ?",
            (updated.cik, updated.accession_number),
        ).fetchone()
        assert row["form"] == "10-Q"
        assert row["filing_date"] == "2026-11-10"
        assert row["report_date"] == "2026-11-06"
        assert row["acceptance_datetime"] == "2026-11-10T22:31:41Z"
        assert row["primary_document"] == "updated.htm"
        assert row["primary_doc_description"] == "UPDATED"
        assert row["primary_doc_url"] == updated.primary_doc_url
        assert row["items"] == "1.01"
        assert row["file_number"] == "001-99999"
        assert row["size_bytes"] == 2048
        assert row["is_xbrl"] == 0
        assert row["is_inline_xbrl"] == 0
        assert row["record_hash"] == updated.record_hash()


def test_document_fetch_change_has_equal_previous_and_current_hash(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        create_run(ledger, RUN_ONE)
        seed_entity(ledger)
        metadata = make_metadata()
        ledger.upsert_filing_metadata(metadata, run_id=RUN_ONE, seen_at=NOW)
        ledger.record_document_fetched(
            cik=metadata.cik,
            accession_number=metadata.accession_number,
            local_path="docs/0000320193/0000000001-26-000001/filing.htm",
            sha256="a" * 64,
            size_bytes=10,
            fetched_at=NOW,
        )
        row = ledger.connection.execute(
            "SELECT * FROM filings WHERE accession_number = ?",
            (metadata.accession_number,),
        ).fetchone()
        assert row["doc_status"] == "fetched"
        assert row["doc_attempts"] == 1
        assert row["doc_sha256"] == "a" * 64
        assert row["doc_fetched_bytes"] == 10

        change = ledger.connection.execute(
            "SELECT * FROM filing_changes WHERE change_type = 'doc_fetched'"
        ).fetchone()
        assert change["previous_hash"] == change["current_hash"] == metadata.record_hash()


def test_document_failures_increment_attempts(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        create_run(ledger, RUN_ONE)
        seed_entity(ledger)
        metadata = make_metadata()
        ledger.upsert_filing_metadata(metadata, run_id=RUN_ONE, seen_at=NOW)
        for _ in range(3):
            ledger.record_document_failure(
                cik=metadata.cik,
                accession_number=metadata.accession_number,
            )
        row = ledger.connection.execute(
            "SELECT * FROM filings WHERE accession_number = ?",
            (metadata.accession_number,),
        ).fetchone()
        assert row["doc_status"] == "failed"
        assert row["doc_attempts"] == 3


def test_skipped_limit_preserves_attempts(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        create_run(ledger, RUN_ONE)
        seed_entity(ledger)
        metadata = make_metadata()
        ledger.upsert_filing_metadata(metadata, run_id=RUN_ONE, seen_at=NOW)
        ledger.mark_documents_skipped([(metadata.cik, metadata.accession_number)])
        row = ledger.connection.execute(
            "SELECT * FROM filings WHERE accession_number = ?",
            (metadata.accession_number,),
        ).fetchone()
        assert row["doc_status"] == "skipped_limit"
        assert row["doc_attempts"] == 0


def test_eligible_documents_filters_status_and_attempt_cap(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        create_run(ledger, RUN_ONE)
        seed_entity(ledger)
        for index in range(3):
            ledger.upsert_filing_metadata(
                make_metadata(f"0000000001-26-00000{index}"),
                run_id=RUN_ONE,
                seen_at=NOW,
            )
        ledger.record_document_fetched(
            cik="0000320193",
            accession_number="0000000001-26-000000",
            local_path="docs/x",
            sha256="b" * 64,
            size_bytes=1,
            fetched_at=NOW,
        )
        for _ in range(3):
            ledger.record_document_failure(
                cik="0000320193",
                accession_number="0000000001-26-000001",
            )
        eligible = ledger.eligible_documents(["0000320193"])
        assert [row["accession_number"] for row in eligible] == ["0000000001-26-000002"]


def test_run_errors_are_recorded(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        create_run(ledger, RUN_ONE)
        ledger.record_error(
            run_id=RUN_ONE,
            cik="0000320193",
            accession_number=None,
            stage="fetch_submissions",
            error_type="TransportFailure",
            message="connection failed",
            occurred_at=NOW,
        )
        row = ledger.connection.execute("SELECT * FROM run_errors").fetchone()
        assert row["stage"] == "fetch_submissions"
        assert row["cik"] == "0000320193"
        assert row["accession_number"] is None
        assert ledger.count_run_errors(RUN_ONE) == 1


def test_document_export_rows_include_entity_and_sort(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        create_run(ledger, RUN_ONE)
        seed_entity(ledger, "0000320193")
        seed_entity(ledger, "0000789019")
        ledger.upsert_filing_metadata(
            make_metadata(filing_date="2026-11-01"), run_id=RUN_ONE, seen_at=NOW
        )
        ledger.upsert_filing_metadata(
            make_metadata("0000000002-26-000001", cik="0000789019", filing_date="2026-11-03"),
            run_id=RUN_ONE,
            seen_at=NOW,
        )
        ledger.upsert_filing_metadata(
            make_metadata("0000000001-26-000003", filing_date="2026-11-02"),
            run_id=RUN_ONE,
            seen_at=NOW,
        )
        rows = ledger.fetch_document_rows(ciks=(), forms=())
        assert [row["accession_number"] for row in rows] == [
            "0000000002-26-000001",
            "0000000001-26-000003",
            "0000000001-26-000001",
        ]
        assert rows[0]["company_name"] == "Company 0000789019"
        assert rows[0]["tickers"] == "AAPL"
        assert rows[0]["is_xbrl"] == 1

        filtered = ledger.fetch_document_rows(ciks=("0000320193",), forms=("8-K",))
        assert len(filtered) == 2


def test_change_export_rows_filters_and_order(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger.sqlite") as ledger:
        create_run(ledger, RUN_ONE)
        seed_entity(ledger)
        ledger.upsert_filing_metadata(
            make_metadata("0000000001-26-000001"), run_id=RUN_ONE, seen_at=NOW
        )
        ledger.upsert_filing_metadata(
            make_metadata("0000000001-26-000002"), run_id=RUN_ONE, seen_at=NOW
        )
        rows = ledger.fetch_change_rows(run_id=RUN_ONE, ciks=(), forms=())
        assert len(rows) == 2
        assert {row["change_type"] for row in rows} == {"added"}
        assert rows[0]["company_name"] == "Company 0000320193"
        assert rows[0]["previous_hash"] is None
        assert rows[0]["current_hash"]
        assert ledger.count_changes(RUN_ONE) == 2
        assert ledger.run_exists(RUN_ONE)
        assert not ledger.run_exists("missing")
        assert ledger.latest_run_id() == RUN_ONE
        assert ledger.count_all_documents() == 2
