"""End-to-end pipeline tests: sync, deltas, doc fetching, and exit mapping."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from sec_filings_ledger.client import EdgarClient
from sec_filings_ledger.exit_codes import resolve_batch_exit
from sec_filings_ledger.ledger import Ledger
from sec_filings_ledger.pipeline import (
    ExportOptions,
    SyncOptions,
    UsageError,
    _load_submissions,
    _select_filings,
    _sync_one_cik,
    run_export,
    run_sync,
)
from sec_filings_ledger.schemas import SubmissionsResponse
from tests.conftest import (
    FIXTURE_DIR,
    VALID_USER_AGENT,
    EdgarHandler,
    make_filing,
    make_payload,
    read_fixture_json,
    read_parquet,
)

TICKER_CIK = "0000320193"
SECOND_CIK = "0000789019"


class RecordingReporter:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def info(self, message: str) -> None:
        self.infos.append(message)

    def warning(self, message: str) -> None:
        self.warnings.append(message)

    def error(self, message: str) -> None:
        self.errors.append(message)


def sync_options(
    tmp_path: Path, *, ciks: tuple[str, ...] = (TICKER_CIK,), **overrides: Any
) -> SyncOptions:
    values: dict[str, Any] = {
        "ciks": ciks,
        "out_dir": tmp_path / "out",
        "user_agent": VALID_USER_AGENT,
        "rate_limit": 8.0,
    }
    values.update(overrides)
    return SyncOptions(**values)


def document_bytes() -> bytes:
    return (FIXTURE_DIR / "form4_primary.xml").read_bytes()


def query_rows(out_dir: Path, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    connection = sqlite3.connect(out_dir / "ledger.sqlite")
    connection.row_factory = sqlite3.Row
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def test_initial_sync_persists_and_exports_everything(tmp_path: Path) -> None:
    handler = EdgarHandler(
        {TICKER_CIK: read_fixture_json("submissions_aapl.json")},
        documents={"form4.xml": document_bytes()},
    )
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 0

    out = tmp_path / "out"
    assert (out / "ledger.sqlite").exists()
    assert (out / "documents.csv").exists()
    assert (out / "documents.parquet").exists()
    assert len(csv_rows(out / "documents.csv")) == 5
    assert read_parquet(out / "documents.parquet").num_rows == 5

    with Ledger.open(out / "ledger.sqlite") as ledger:
        assert ledger.count_all_documents() == 5
        run = ledger.connection.execute("SELECT * FROM runs").fetchone()
        assert run["status"] == "completed"
        assert run["watchlist_count"] == 1
        assert run["synced_cik_count"] == 1
        assert run["filings_seen"] == 5
        assert run["filings_added"] == 5
        assert run["filings_updated"] == 0
        assert run["docs_fetched"] == 0
        assert run["error_count"] == 0
        change_types = [
            row["change_type"]
            for row in ledger.connection.execute("SELECT change_type FROM filing_changes")
        ]
        assert change_types == ["added"] * 5


def test_unchanged_resync_exports_all_rows_and_exits_zero(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 0
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 0

    out = tmp_path / "out"
    assert len(csv_rows(out / "documents.csv")) == 5
    with Ledger.open(out / "ledger.sqlite") as ledger:
        latest = ledger.latest_run_id()
        assert latest is not None
        run = ledger.connection.execute("SELECT * FROM runs WHERE run_id = ?", (latest,)).fetchone()
        assert run["filings_added"] == 0
        assert run["filings_updated"] == 0
        assert ledger.count_changes(latest) == 0


def test_changed_only_zero_deltas_writes_changes_and_keeps_documents(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 0
    documents_csv = (tmp_path / "out" / "documents.csv").read_bytes()
    documents_parquet = (tmp_path / "out" / "documents.parquet").read_bytes()

    assert (
        run_sync(
            sync_options(tmp_path, changed_only=True),
            transport=handler.transport(),
        )
        == 0
    )
    assert (tmp_path / "out" / "documents.csv").read_bytes() == documents_csv
    assert (tmp_path / "out" / "documents.parquet").read_bytes() == documents_parquet
    assert csv_rows(tmp_path / "out" / "changes.csv") == []
    assert read_parquet(tmp_path / "out" / "changes.parquet").num_rows == 0


def test_full_export_includes_rows_for_ciks_removed_from_watchlist(tmp_path: Path) -> None:
    first = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert run_sync(sync_options(tmp_path), transport=first.transport()) == 0

    second_payload = make_payload(
        [make_filing("0000000002-26-000001", form="10-Q", filing_date="2026-11-20")],
        cik=SECOND_CIK,
        name="Microsoft Corporation",
        tickers=("MSFT",),
    )
    second = EdgarHandler({SECOND_CIK: second_payload})
    assert run_sync(sync_options(tmp_path, ciks=(SECOND_CIK,)), transport=second.transport()) == 0

    rows = csv_rows(tmp_path / "out" / "documents.csv")
    assert len(rows) == 6
    assert {row["cik"] for row in rows} == {TICKER_CIK, SECOND_CIK}


def test_metadata_update_is_recorded(tmp_path: Path) -> None:
    first = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert run_sync(sync_options(tmp_path), transport=first.transport()) == 0
    updated = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl_updated.json")})
    assert run_sync(sync_options(tmp_path), transport=updated.transport()) == 0

    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        latest = ledger.latest_run_id()
        assert latest is not None
        changes = ledger.connection.execute(
            "SELECT * FROM filing_changes WHERE run_id = ?", (latest,)
        ).fetchall()
        assert len(changes) == 1
        assert changes[0]["change_type"] == "metadata_updated"
        assert changes[0]["previous_hash"] != changes[0]["current_hash"]


def test_forms_since_and_max_filings_filtering(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    report = RecordingReporter()
    assert (
        run_sync(
            sync_options(
                tmp_path,
                forms=("8-K",),
                since="2020-01-01",
                max_filings_per_cik=1,
            ),
            transport=handler.transport(),
            report=report,
        )
        == 0
    )
    rows = csv_rows(tmp_path / "out" / "documents.csv")
    assert len(rows) == 1
    assert rows[0]["form"] == "8-K"
    assert any("predates oldest filingDate" in message for message in report.warnings)


def test_select_filings_applies_forms_since_and_limit(tmp_path: Path) -> None:
    payload = make_payload(
        [
            make_filing("0000000001-26-000001", form="8-K", filing_date="2026-11-20"),
            make_filing("0000000001-26-000002", form="10-Q", filing_date="2026-11-19"),
            make_filing("0000000001-26-000003", form="8-K", filing_date="2026-10-01"),
        ]
    )
    submissions = SubmissionsResponse.model_validate(payload)
    options = sync_options(
        tmp_path,
        forms=("8-K",),
        since="2026-11-01",
        max_filings_per_cik=1,
    )
    records = _select_filings(submissions, options)
    assert [record.accession_number for record in records] == ["0000000001-26-000001"]


def test_sync_one_cik_persists_entity_and_filing_counts(tmp_path: Path) -> None:
    payload = make_payload(
        [
            make_filing("0000000001-26-000001", filing_date="2026-11-20"),
            make_filing("0000000001-26-000002", filing_date="2026-11-19"),
        ]
    )
    handler = EdgarHandler({TICKER_CIK: payload})
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        ledger.create_run("run-1", started_at="2026-11-20T00:00:00Z", watchlist_count=1)
        with EdgarClient(
            VALID_USER_AGENT,
            transport=handler.transport(),
            rate_limit=8.0,
        ) as client:
            result = _sync_one_cik(
                client,
                ledger,
                sync_options(tmp_path),
                cik=TICKER_CIK,
                run_id="run-1",
            )
        assert result.cik == TICKER_CIK
        assert result.failure_kind is None
        assert result.filings_seen == 2
        assert result.filings_added == 2
        assert result.filings_updated == 0
        entity = ledger.connection.execute("SELECT * FROM entities").fetchone()
        assert entity["company_name"] == "Apple Inc."
        assert ledger.count_all_documents() == 2


def test_load_submissions_records_schema_failure(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: b"not json"})
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        ledger.create_run("run-1", started_at="2026-11-20T00:00:00Z", watchlist_count=1)
        with EdgarClient(
            VALID_USER_AGENT,
            transport=handler.transport(),
            rate_limit=8.0,
        ) as client:
            submissions, failure_kind = _load_submissions(
                client,
                ledger,
                cik=TICKER_CIK,
                run_id="run-1",
            )
        assert submissions is None
        assert failure_kind == "schema"
        error = ledger.connection.execute("SELECT * FROM run_errors").fetchone()
        assert error["stage"] == "validate_submissions"
        assert error["error_type"] == "ContentValidationError"


def test_document_fetch_global_cap_and_skipped_limit(tmp_path: Path) -> None:
    handler = EdgarHandler(
        {TICKER_CIK: read_fixture_json("submissions_aapl.json")},
        documents={
            "form4.xml": document_bytes(),
            "ef20085077_8k.htm": b"<html>8-K</html>",
            "primary_doc.xml": b"<html>144</html>",
        },
    )
    assert (
        run_sync(
            sync_options(tmp_path, fetch_docs=True, max_docs_per_run=2),
            transport=handler.transport(),
        )
        == 0
    )
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        rows = ledger.connection.execute(
            "SELECT * FROM filings ORDER BY accession_number"
        ).fetchall()
        statuses = [row["doc_status"] for row in rows]
        assert statuses.count("fetched") == 2
        assert statuses.count("skipped_limit") == 3
        for row in rows:
            if row["doc_status"] == "skipped_limit":
                assert row["doc_attempts"] == 0
        fetched = [row for row in rows if row["doc_status"] == "fetched"]
        assert all(row["doc_local_path"] is not None for row in fetched)
        assert all(
            str(tmp_path / "out" / str(row["doc_local_path"])).startswith(str(tmp_path))
            for row in fetched
        )
        latest = ledger.latest_run_id()
        assert latest is not None
        changes = ledger.connection.execute(
            "SELECT * FROM filing_changes WHERE change_type = 'doc_fetched'"
        ).fetchall()
        assert len(changes) == 2
        assert all(change["previous_hash"] == change["current_hash"] for change in changes)
        assert ledger.connection.execute("SELECT COUNT(*) FROM run_errors").fetchone()[0] == 0
    assert len(handler.document_requests()) == 2


def test_missing_primary_document_does_not_consume_budget(tmp_path: Path) -> None:
    payload = make_payload(
        [
            make_filing(
                "0000000001-26-000001",
                filing_date="2026-11-20",
                primary_document="",
            ),
            make_filing(
                "0000000001-26-000002",
                filing_date="2026-11-19",
                primary_document="filing.htm",
            ),
        ]
    )
    handler = EdgarHandler({TICKER_CIK: payload}, documents={"filing.htm": b"<html>ok</html>"})
    assert (
        run_sync(
            sync_options(tmp_path, fetch_docs=True, max_docs_per_run=1),
            transport=handler.transport(),
        )
        == 0
    )
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        rows = {
            row["accession_number"]: row
            for row in ledger.connection.execute("SELECT * FROM filings").fetchall()
        }
        assert rows["0000000001-26-000001"]["doc_status"] == "not_requested"
        assert rows["0000000001-26-000001"]["doc_attempts"] == 0
        assert rows["0000000001-26-000002"]["doc_status"] == "fetched"
        assert ledger.connection.execute("SELECT COUNT(*) FROM run_errors").fetchone()[0] == 0
    assert len(handler.document_requests()) == 1


def test_document_attempt_cap_across_runs(tmp_path: Path) -> None:
    payload = make_payload([make_filing("0000000001-26-000001", primary_document="filing.htm")])
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if str(request.url).startswith("https://data.sec.gov/"):
            return httpx.Response(
                200,
                content=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
        calls += 1
        return httpx.Response(404, content=b"missing")

    transport = httpx.MockTransport(handler)
    options = sync_options(tmp_path, fetch_docs=True, max_retries=0)
    assert run_sync(options, transport=transport) == 0
    assert run_sync(options, transport=transport) == 0
    assert run_sync(options, transport=transport) == 0
    assert run_sync(options, transport=transport) == 0
    assert calls == 3

    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        row = ledger.connection.execute("SELECT * FROM filings").fetchone()
        assert row["doc_status"] == "failed"
        assert row["doc_attempts"] == 3
        errors = ledger.connection.execute(
            "SELECT * FROM run_errors WHERE stage = 'fetch_document'"
        ).fetchall()
        assert len(errors) == 3


def test_document_failure_is_isolated_and_batch_continues(tmp_path: Path) -> None:
    payload = make_payload(
        [
            make_filing(
                "0000000001-26-000001",
                filing_date="2026-11-20",
                primary_document="bad.htm",
            ),
            make_filing(
                "0000000001-26-000002",
                filing_date="2026-11-19",
                primary_document="good.htm",
            ),
        ]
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
            return httpx.Response(500, content=b"server error")
        return httpx.Response(
            200, content=b"<html>ok</html>", headers={"Content-Type": "text/html"}
        )

    transport = httpx.MockTransport(handler)
    assert (
        run_sync(
            sync_options(tmp_path, fetch_docs=True, max_retries=0),
            transport=transport,
        )
        == 0
    )
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        rows = {
            row["accession_number"]: row
            for row in ledger.connection.execute("SELECT * FROM filings").fetchall()
        }
        assert rows["0000000001-26-000001"]["doc_status"] == "failed"
        assert rows["0000000001-26-000001"]["doc_attempts"] == 1
        assert rows["0000000001-26-000002"]["doc_status"] == "fetched"
        errors = ledger.connection.execute("SELECT * FROM run_errors").fetchall()
        assert len(errors) == 1
        assert errors[0]["stage"] == "fetch_document"
        assert errors[0]["accession_number"] == "0000000001-26-000001"


def test_document_db_failure_unlinks_file_and_batch_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = make_payload(
        [
            make_filing(
                "0000000001-26-000001",
                filing_date="2026-11-20",
                primary_document="first.htm",
            ),
            make_filing(
                "0000000001-26-000002",
                filing_date="2026-11-19",
                primary_document="second.htm",
            ),
        ]
    )
    handler = EdgarHandler(
        {TICKER_CIK: payload},
        documents={
            "first.htm": b"<html>first</html>",
            "second.htm": b"<html>second</html>",
        },
    )
    original = Ledger.record_document_fetched
    calls = 0

    def flaky(ledger: Ledger, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("simulated ledger write failure")
        original(ledger, **kwargs)

    monkeypatch.setattr(Ledger, "record_document_fetched", flaky)
    assert (
        run_sync(
            sync_options(tmp_path, fetch_docs=True, max_docs_per_run=2),
            transport=handler.transport(),
        )
        == 0
    )

    out = tmp_path / "out"
    first_path = out / "docs" / TICKER_CIK / "0000000001-26-000001" / "first.htm"
    second_path = out / "docs" / TICKER_CIK / "0000000001-26-000002" / "second.htm"
    assert not first_path.exists()
    assert second_path.exists()

    with Ledger.open(out / "ledger.sqlite") as ledger:
        rows = {
            row["accession_number"]: row
            for row in ledger.connection.execute("SELECT * FROM filings").fetchall()
        }
        assert rows["0000000001-26-000001"]["doc_status"] == "failed"
        assert rows["0000000001-26-000001"]["doc_attempts"] == 1
        assert rows["0000000001-26-000002"]["doc_status"] == "fetched"
        assert rows["0000000001-26-000002"]["doc_attempts"] == 1
        errors = ledger.connection.execute(
            "SELECT * FROM run_errors WHERE stage = 'fetch_document'"
        ).fetchall()
        assert len(errors) == 1
        assert errors[0]["accession_number"] == "0000000001-26-000001"
        assert errors[0]["error_type"] == "OperationalError"
        latest = ledger.latest_run_id()
        assert latest is not None
        run = ledger.connection.execute("SELECT * FROM runs WHERE run_id = ?", (latest,)).fetchone()
        assert run["status"] == "completed_with_errors"
        assert run["docs_fetched"] == 1
        assert run["error_count"] == 1


def test_xml_and_html_documents_use_matching_content_types(tmp_path: Path) -> None:
    payload = make_payload(
        [
            make_filing(
                "0000000001-26-000001",
                filing_date="2026-11-20",
                primary_document="xslF345X06/form4.xml",
            ),
            make_filing(
                "0000000001-26-000002",
                filing_date="2026-11-19",
                primary_document="form4_primary.html",
            ),
        ]
    )
    handler = EdgarHandler(
        {TICKER_CIK: payload},
        documents={
            "form4.xml": document_bytes(),
            "form4_primary.html": (FIXTURE_DIR / "form4_primary.html").read_bytes(),
        },
    )
    assert (
        run_sync(
            sync_options(tmp_path, fetch_docs=True, max_docs_per_run=2),
            transport=handler.transport(),
        )
        == 0
    )
    assert handler.document_content_types == [
        "application/xml; charset=utf-8",
        "text/html; charset=utf-8",
    ]
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        rows = ledger.connection.execute("SELECT * FROM filings").fetchall()
        assert {row["doc_status"] for row in rows} == {"fetched"}
        assert all(row["doc_local_path"] is not None for row in rows)
        assert ledger.connection.execute("SELECT COUNT(*) FROM run_errors").fetchone()[0] == 0


def test_submissions_cik_mismatch_is_schema_error(tmp_path: Path) -> None:
    mismatched = make_payload(
        [make_filing("0000000002-26-000001")],
        cik=SECOND_CIK,
        name="Wrong Entity",
    )
    handler = EdgarHandler({TICKER_CIK: mismatched})
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 1
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        run = ledger.connection.execute("SELECT * FROM runs").fetchone()
        assert run["status"] == "failed"
        error = ledger.connection.execute("SELECT * FROM run_errors").fetchone()
        assert error["stage"] == "validate_submissions"
        assert "does not match requested" in error["message"]


def test_document_changes_use_the_current_run_for_old_filings(tmp_path: Path) -> None:
    handler = EdgarHandler(
        {TICKER_CIK: read_fixture_json("submissions_aapl.json")},
        documents={
            "form4.xml": document_bytes(),
            "ef20085077_8k.htm": b"<html>8-K</html>",
            "ny20084621x2_424b2.htm": b"<html>424B2</html>",
            "primary_doc.xml": b"<html>primary</html>",
        },
    )
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 0
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        first_run = ledger.latest_run_id()
    assert first_run is not None

    assert (
        run_sync(
            sync_options(tmp_path, fetch_docs=True, max_filings_per_cik=1, max_docs_per_run=5),
            transport=handler.transport(),
        )
        == 0
    )
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        latest = ledger.latest_run_id()
        assert latest is not None
        assert latest != first_run
        doc_changes = ledger.connection.execute(
            """
            SELECT run_id, COUNT(*) AS count
            FROM filing_changes
            WHERE change_type = 'doc_fetched'
            GROUP BY run_id
            """
        ).fetchall()
        assert {row["run_id"] for row in doc_changes} == {latest}
        assert sum(row["count"] for row in doc_changes) == 5


def test_single_cik_failure_is_isolated(tmp_path: Path) -> None:
    handler = EdgarHandler(
        {
            SECOND_CIK: make_payload(
                [make_filing("0000000002-26-000001", form="10-Q")], cik=SECOND_CIK
            )
        },
        fail_ciks=(TICKER_CIK,),
    )
    assert (
        run_sync(
            sync_options(tmp_path, ciks=(TICKER_CIK, SECOND_CIK)),
            transport=handler.transport(),
        )
        == 0
    )
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        run = ledger.connection.execute("SELECT * FROM runs").fetchone()
        assert run["status"] == "completed_with_errors"
        assert run["synced_cik_count"] == 1
        assert run["error_count"] == 1
        errors = ledger.connection.execute("SELECT * FROM run_errors").fetchall()
        assert errors[0]["stage"] == "fetch_submissions"
        assert errors[0]["cik"] == TICKER_CIK


def test_all_transport_failures_exit_unavailable(tmp_path: Path) -> None:
    handler = EdgarHandler({}, fail_ciks=(TICKER_CIK, SECOND_CIK))
    assert (
        run_sync(
            sync_options(tmp_path, ciks=(TICKER_CIK, SECOND_CIK)),
            transport=handler.transport(),
        )
        == 69
    )
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        run = ledger.connection.execute("SELECT * FROM runs").fetchone()
        assert run["status"] == "failed"
        assert run["synced_cik_count"] == 0
        assert ledger.connection.execute("SELECT COUNT(*) FROM run_errors").fetchone()[0] == 2


def test_malformed_submissions_json_is_a_schema_error(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=b"not json",
            headers={"Content-Type": "application/json"},
        )

    assert run_sync(sync_options(tmp_path), transport=httpx.MockTransport(handler)) == 1
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        error = ledger.connection.execute("SELECT * FROM run_errors").fetchone()
        assert error["stage"] == "validate_submissions"
        assert error["error_type"] == "ContentValidationError"


def test_all_schema_failures_exit_schema_error(tmp_path: Path) -> None:
    broken = read_fixture_json("submissions_aapl.json")
    broken["filings"]["recent"]["form"].pop()
    handler = EdgarHandler({TICKER_CIK: broken})
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 1
    with Ledger.open(tmp_path / "out" / "ledger.sqlite") as ledger:
        run = ledger.connection.execute("SELECT * FROM runs").fetchone()
        assert run["status"] == "failed"
        errors = ledger.connection.execute("SELECT * FROM run_errors").fetchall()
        assert errors[0]["stage"] == "validate_submissions"


def test_mixed_schema_and_transport_failures_exit_schema_error(tmp_path: Path) -> None:
    broken = read_fixture_json("submissions_aapl.json")
    broken["filings"]["recent"]["form"].pop()
    handler = EdgarHandler({TICKER_CIK: broken}, fail_ciks=(SECOND_CIK,))
    assert (
        run_sync(
            sync_options(tmp_path, ciks=(TICKER_CIK, SECOND_CIK)),
            transport=handler.transport(),
        )
        == 1
    )


def test_empty_filings_writes_zero_row_documents_and_exits_empty_batch(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: make_payload([], tickers=(), exchanges=())})
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 3
    out = tmp_path / "out"
    assert csv_rows(out / "documents.csv") == []
    assert read_parquet(out / "documents.parquet").num_rows == 0
    assert (out / "documents.csv").read_text(encoding="utf-8").startswith("cik,company_name")


def test_empty_ledger_export_none_exits_empty_batch_without_files(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: make_payload([])})
    assert run_sync(sync_options(tmp_path, export_mode="none"), transport=handler.transport()) == 3
    assert not (tmp_path / "out" / "documents.csv").exists()
    assert not (tmp_path / "out" / "documents.parquet").exists()


def test_partial_success_with_zero_rows_exits_zero(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: make_payload([])}, fail_ciks=(SECOND_CIK,))
    assert (
        run_sync(
            sync_options(tmp_path, ciks=(TICKER_CIK, SECOND_CIK)),
            transport=handler.transport(),
        )
        == 0
    )
    assert csv_rows(tmp_path / "out" / "documents.csv") == []


def test_export_documents_offline(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 0
    (tmp_path / "out" / "documents.csv").unlink()

    assert (
        run_export(
            ExportOptions(out_dir=tmp_path / "out", format="both"),
        )
        == 0
    )
    assert len(csv_rows(tmp_path / "out" / "documents.csv")) == 5


def test_export_missing_ledger_is_usage_error(tmp_path: Path) -> None:
    with pytest.raises(UsageError, match="ledger not found"):
        run_export(ExportOptions(out_dir=tmp_path / "missing"))


def test_export_unknown_run_id_is_usage_error(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "out" / "ledger.sqlite"):
        pass
    options = ExportOptions(
        out_dir=tmp_path / "out",
        changed_only=True,
        run_id="20990101T000000Z-deadbeef",
    )
    with pytest.raises(UsageError, match="--run-id does not exist"):
        run_export(options)


def test_export_changed_only_uses_latest_run_by_default(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 0
    options = ExportOptions(out_dir=tmp_path / "out", format="both", changed_only=True)
    assert run_export(options) == 0
    assert len(csv_rows(tmp_path / "out" / "changes.csv")) == 5


def test_export_filters_by_cik_and_form(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 0
    options = ExportOptions(
        out_dir=tmp_path / "out",
        format="csv",
        ciks=(TICKER_CIK,),
        forms=("8-K",),
    )
    assert run_export(options) == 0
    rows = csv_rows(tmp_path / "out" / "documents.csv")
    assert len(rows) == 1
    assert rows[0]["form"] == "8-K"


def test_schema_version_mismatch_sync_fails_without_modification(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    connection = sqlite3.connect(out / "ledger.sqlite")
    connection.execute("PRAGMA user_version = 2")
    connection.commit()
    connection.close()

    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    assert run_sync(sync_options(tmp_path), transport=handler.transport()) == 1
    connection = sqlite3.connect(out / "ledger.sqlite")
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
    tables = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert tables == set()
    connection.close()


@pytest.mark.parametrize("command", ["sync", "export"])
def test_ledger_open_without_error_code_exits_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    command: str,
) -> None:
    def fail_open(path: Path, *, report: RecordingReporter) -> tuple[None, None]:
        del path, report
        return None, None

    monkeypatch.setattr("sec_filings_ledger.pipeline._open_ledger", fail_open)
    report = RecordingReporter()
    if command == "sync":
        assert run_sync(sync_options(tmp_path), report=report) == 69
    else:
        out = tmp_path / "out"
        out.mkdir()
        (out / "ledger.sqlite").touch()
        assert run_export(ExportOptions(out_dir=out, format="csv"), report=report) == 69
    assert "ledger open failed without an error code" in report.errors


def test_resolve_batch_exit_precedence() -> None:
    assert resolve_batch_exit([0, 3, 1, 69, 64]) == 64
    assert resolve_batch_exit([0, 3, 1, 69]) == 1
    assert resolve_batch_exit([0, 3, 69]) == 69
    assert resolve_batch_exit([0, 3, 1]) == 1
    assert resolve_batch_exit([0, 3]) == 3
    assert resolve_batch_exit([0]) == 0
    assert resolve_batch_exit([]) == 0


def test_sync_rejects_invalid_user_agent_before_side_effects(tmp_path: Path) -> None:
    handler = EdgarHandler({TICKER_CIK: read_fixture_json("submissions_aapl.json")})
    options = SyncOptions(
        ciks=(TICKER_CIK,),
        out_dir=tmp_path / "out",
        user_agent="not-valid",
        rate_limit=8.0,
    )
    with pytest.raises(UsageError, match="User-Agent"):
        run_sync(options, transport=handler.transport())
    assert not (tmp_path / "out").exists()
    assert handler.requests == []
