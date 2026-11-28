"""Sync and export orchestration with per-item isolation and exit mapping."""

from __future__ import annotations

import contextlib
import secrets
import sqlite3
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import httpx
from pydantic import ValidationError

from sec_filings_ledger.client import (
    ContentValidationError,
    DocumentResult,
    EdgarClient,
    ResponseTooLargeError,
)
from sec_filings_ledger.config import ConfigError, normalize_cik, validate_user_agent
from sec_filings_ledger.exit_codes import (
    EXIT_EMPTY_BATCH,
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from sec_filings_ledger.exporter import FileMode, export_changes, export_documents
from sec_filings_ledger.ledger import Ledger, SchemaVersionError
from sec_filings_ledger.schemas import SubmissionsResponse

_EXIT_PRECEDENCE = {
    EXIT_SUCCESS: 0,
    EXIT_EMPTY_BATCH: 1,
    EXIT_SCHEMA_ERROR: 2,
    EXIT_UNAVAILABLE: 3,
    EXIT_EX_USAGE: 4,
}


@dataclass(frozen=True)
class SyncOptions:
    ciks: tuple[str, ...]
    out_dir: Path
    user_agent: str
    forms: tuple[str, ...] = ()
    since: str | None = None
    max_filings_per_cik: int = 100
    fetch_docs: bool = False
    max_doc_bytes: int = 20 * 1024 * 1024
    max_docs_per_run: int = 25
    rate_limit: float = 5.0
    timeout: float = 20.0
    max_retries: int = 3
    export_mode: str = "both"
    changed_only: bool = False


@dataclass(frozen=True)
class ExportOptions:
    out_dir: Path
    format: str = "both"
    changed_only: bool = False
    run_id: str | None = None
    ciks: tuple[str, ...] = ()
    forms: tuple[str, ...] = ()


def select_exit_code(codes: Iterable[int]) -> int:
    """Choose the highest-precedence code (64 > 69 > 1 > 3 > 0)."""
    return max(codes, key=lambda code: _EXIT_PRECEDENCE.get(code, 0), default=EXIT_SUCCESS)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _isoformat(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_run_id(value: datetime) -> str:
    return f"{value.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"


def _file_mode(export_mode: str) -> FileMode:
    if export_mode == "both":
        return "both"
    if export_mode == "csv":
        return "csv"
    if export_mode == "parquet":
        return "parquet"
    raise ValueError(f"unsupported export mode: {export_mode}")


def _error_message(exc: BaseException) -> str:
    message = " ".join(str(exc).split())
    return message[:500] or exc.__class__.__name__


def _record_error(
    ledger: Ledger,
    *,
    run_id: str,
    cik: str,
    accession_number: str | None,
    stage: str,
    exc: BaseException,
    occurred_at: str,
) -> None:
    ledger.record_error(
        run_id=run_id,
        cik=cik,
        accession_number=accession_number,
        stage=stage,
        error_type=exc.__class__.__name__,
        message=_error_message(exc),
        occurred_at=occurred_at,
    )


def _validate_sync_options(options: SyncOptions) -> tuple[str, ...] | None:
    try:
        validate_user_agent(options.user_agent)
        ciks = tuple(dict.fromkeys(normalize_cik(cik) for cik in options.ciks))
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    if not ciks:
        print("error: at least one CIK is required", file=sys.stderr)
        return None
    if not 1 <= options.max_filings_per_cik <= 1000:
        print("error: --max-filings-per-cik must be in 1..1000", file=sys.stderr)
        return None
    if not 1 <= options.max_doc_bytes <= 50 * 1024 * 1024:
        print("error: --max-doc-bytes must be in 1..52428800", file=sys.stderr)
        return None
    if not 1 <= options.max_docs_per_run <= 500:
        print("error: --max-docs-per-run must be in 1..500", file=sys.stderr)
        return None
    if not 0.0 < options.rate_limit <= 8.0:
        print("error: --rate-limit must be in (0.0, 8.0]", file=sys.stderr)
        return None
    if not 0.0 < options.timeout <= 120.0:
        print("error: --timeout must be in (0.0, 120.0]", file=sys.stderr)
        return None
    if not 0 <= options.max_retries <= 5:
        print("error: --max-retries must be in 0..5", file=sys.stderr)
        return None
    if options.export_mode not in {"none", "csv", "parquet", "both"}:
        print("error: --export must be one of none, csv, parquet, both", file=sys.stderr)
        return None
    return ciks


def run_sync(
    options: SyncOptions,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Sync the watchlist into SQLite, optionally fetch documents, and export."""
    ciks = _validate_sync_options(options)
    if ciks is None:
        return EXIT_EX_USAGE

    out_dir = options.out_dir
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"error: cannot create output directory: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE

    try:
        ledger = Ledger.open(out_dir / "ledger.sqlite")
    except SchemaVersionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_SCHEMA_ERROR
    except (OSError, sqlite3.Error) as exc:
        print(f"error: cannot open ledger: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE

    try:
        return _sync_with_ledger(
            options,
            ciks=ciks,
            ledger=ledger,
            transport=transport,
        )
    except (OSError, sqlite3.Error) as exc:
        print(f"error: fatal ledger/filesystem failure: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    finally:
        ledger.close()


def _sync_with_ledger(
    options: SyncOptions,
    *,
    ciks: tuple[str, ...],
    ledger: Ledger,
    transport: httpx.BaseTransport | None,
) -> int:
    started = _utcnow()
    started_at = _isoformat(started)
    run_id = _make_run_id(started)
    ledger.create_run(run_id, started_at=started_at, watchlist_count=len(ciks))

    synced_ciks: list[str] = []
    failure_kinds: list[str] = []
    filings_seen = 0
    filings_added = 0
    filings_updated = 0
    docs_fetched = 0

    with EdgarClient(
        options.user_agent,
        rate_limit=options.rate_limit,
        timeout=options.timeout,
        max_retries=options.max_retries,
        max_doc_bytes=options.max_doc_bytes,
        transport=transport,
    ) as client:
        for cik in ciks:
            try:
                payload = client.fetch_submissions(cik)
            except (ContentValidationError, ResponseTooLargeError) as exc:
                _record_error(
                    ledger,
                    run_id=run_id,
                    cik=cik,
                    accession_number=None,
                    stage="validate_submissions",
                    exc=exc,
                    occurred_at=_isoformat(_utcnow()),
                )
                failure_kinds.append("schema")
                continue
            except Exception as exc:
                _record_error(
                    ledger,
                    run_id=run_id,
                    cik=cik,
                    accession_number=None,
                    stage="fetch_submissions",
                    exc=exc,
                    occurred_at=_isoformat(_utcnow()),
                )
                failure_kinds.append("unavailable")
                continue

            try:
                submissions = SubmissionsResponse.model_validate(payload)
            except ValidationError as exc:
                _record_error(
                    ledger,
                    run_id=run_id,
                    cik=cik,
                    accession_number=None,
                    stage="validate_submissions",
                    exc=exc,
                    occurred_at=_isoformat(_utcnow()),
                )
                failure_kinds.append("schema")
                continue

            if submissions.cik != cik:
                _record_error(
                    ledger,
                    run_id=run_id,
                    cik=cik,
                    accession_number=None,
                    stage="validate_submissions",
                    exc=ValueError(
                        f"submissions CIK {submissions.cik} does not match requested {cik}"
                    ),
                    occurred_at=_isoformat(_utcnow()),
                )
                failure_kinds.append("schema")
                continue

            try:
                seen_at = _isoformat(_utcnow())
                ledger.upsert_entity(
                    cik=submissions.cik,
                    company_name=submissions.name,
                    tickers=",".join(submissions.tickers) or None,
                    exchanges=",".join(submissions.exchanges) or None,
                    sic=submissions.sic,
                    sic_description=submissions.sic_description,
                    fiscal_year_end=submissions.fiscal_year_end,
                    last_synced_at=seen_at,
                )
                records = submissions.filing_metadata()
                filing_dates = [record.filing_date for record in records]
                if options.since is not None and filing_dates and options.since < min(filing_dates):
                    print(
                        f"warning: --since {options.since} predates oldest filingDate "
                        f"{min(filing_dates)} for CIK {submissions.cik}; "
                        "historical filings are not traversed",
                        file=sys.stderr,
                    )
                if options.forms:
                    forms = {form.upper() for form in options.forms}
                    records = [record for record in records if record.form in forms]
                if options.since is not None:
                    records = [record for record in records if record.filing_date >= options.since]
                records = records[: options.max_filings_per_cik]
                filings_seen += len(records)
                for record in records:
                    change_type = ledger.upsert_filing_metadata(
                        record,
                        run_id=run_id,
                        seen_at=seen_at,
                    )
                    if change_type == "added":
                        filings_added += 1
                    elif change_type == "metadata_updated":
                        filings_updated += 1
                synced_ciks.append(submissions.cik)
            except Exception as exc:
                _record_error(
                    ledger,
                    run_id=run_id,
                    cik=cik,
                    accession_number=None,
                    stage="write_ledger",
                    exc=exc,
                    occurred_at=_isoformat(_utcnow()),
                )
                failure_kinds.append("unavailable")
                continue

        if options.fetch_docs and synced_ciks:
            eligible = ledger.eligible_documents(synced_ciks)
            budget = eligible[: options.max_docs_per_run]
            excess = eligible[options.max_docs_per_run :]
            if excess:
                ledger.mark_documents_skipped(
                    [(str(row["cik"]), str(row["accession_number"])) for row in excess]
                )
            for row in budget:
                cik = str(row["cik"])
                accession_number = str(row["accession_number"])
                primary_document = str(row["primary_document"])
                result: DocumentResult | None = None
                try:
                    result = client.fetch_document(
                        cik,
                        accession_number,
                        primary_document,
                        out_dir=options.out_dir,
                    )
                    ledger.record_document_fetched(
                        cik=cik,
                        accession_number=accession_number,
                        local_path=result.path.relative_to(options.out_dir).as_posix(),
                        sha256=result.sha256,
                        size_bytes=result.size,
                        fetched_at=_isoformat(_utcnow()),
                        run_id=run_id,
                    )
                    docs_fetched += 1
                except Exception as exc:
                    if result is not None:
                        with contextlib.suppress(OSError):
                            result.path.unlink(missing_ok=True)
                    ledger.record_document_failure(
                        cik=cik,
                        accession_number=accession_number,
                    )
                    _record_error(
                        ledger,
                        run_id=run_id,
                        cik=cik,
                        accession_number=accession_number,
                        stage="fetch_document",
                        exc=exc,
                        occurred_at=_isoformat(_utcnow()),
                    )
                    continue

    error_count = ledger.count_run_errors(run_id)
    if not synced_ciks:
        status = "failed"
    elif error_count:
        status = "completed_with_errors"
    else:
        status = "completed"
    finished_at = _isoformat(_utcnow())
    ledger.finish_run(
        run_id,
        finished_at=finished_at,
        status=status,
        synced_cik_count=len(synced_ciks),
        filings_seen=filings_seen,
        filings_added=filings_added,
        filings_updated=filings_updated,
        docs_fetched=docs_fetched,
        error_count=error_count,
    )

    print(
        f"run {run_id}: {len(synced_ciks)}/{len(ciks)} CIKs synced, "
        f"{filings_seen} filings seen, {filings_added} added, "
        f"{filings_updated} updated, {docs_fetched} docs fetched, "
        f"{error_count} errors"
    )

    if not synced_ciks:
        failure_codes = [EXIT_SCHEMA_ERROR]
        if "unavailable" in failure_kinds:
            failure_codes.append(EXIT_UNAVAILABLE)
        return select_exit_code(failure_codes)

    try:
        exported_paths = _export_after_sync(options, ledger=ledger, run_id=run_id)
    except Exception as exc:
        print(f"error: export failed: {exc}", file=sys.stderr)
        return select_exit_code([EXIT_UNAVAILABLE])
    if exported_paths:
        print("exported: " + ", ".join(str(path) for path in exported_paths))

    if options.changed_only:
        return select_exit_code([EXIT_SUCCESS])

    total_rows = ledger.count_all_documents()
    terminal_codes = [EXIT_SUCCESS]
    if total_rows == 0 and error_count == 0:
        terminal_codes.append(EXIT_EMPTY_BATCH)
    return select_exit_code(terminal_codes)


def _export_after_sync(options: SyncOptions, *, ledger: Ledger, run_id: str) -> list[Path]:
    if options.export_mode == "none":
        return []
    mode = _file_mode(options.export_mode)
    if options.changed_only:
        rows = ledger.fetch_change_rows(run_id=run_id, ciks=(), forms=())
        return export_changes(rows, options.out_dir, mode)
    rows = ledger.fetch_document_rows(ciks=(), forms=())
    return export_documents(rows, options.out_dir, mode)


def run_export(options: ExportOptions) -> int:
    """Export snapshots or deltas from an existing ledger without network access."""
    if options.format not in {"csv", "parquet", "both"}:
        print("error: --format must be one of csv, parquet, both", file=sys.stderr)
        return select_exit_code([EXIT_EX_USAGE])
    if options.run_id is not None and not options.changed_only:
        print("error: --run-id is only valid with --changed-only", file=sys.stderr)
        return select_exit_code([EXIT_EX_USAGE])
    try:
        ciks = tuple(dict.fromkeys(normalize_cik(cik) for cik in options.ciks))
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return select_exit_code([EXIT_EX_USAGE])

    ledger_path = options.out_dir / "ledger.sqlite"
    if not ledger_path.is_file():
        print(f"error: ledger not found: {ledger_path}", file=sys.stderr)
        return select_exit_code([EXIT_EX_USAGE])

    try:
        ledger = Ledger.open(ledger_path)
    except SchemaVersionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return select_exit_code([EXIT_SCHEMA_ERROR])
    except (OSError, sqlite3.Error) as exc:
        print(f"error: cannot open ledger: {exc}", file=sys.stderr)
        return select_exit_code([EXIT_UNAVAILABLE])

    try:
        mode: FileMode = cast(FileMode, options.format)
        if options.changed_only:
            run_id = options.run_id if options.run_id is not None else ledger.latest_run_id()
            if run_id is None or not ledger.run_exists(run_id):
                print("error: --run-id does not exist in runs", file=sys.stderr)
                return select_exit_code([EXIT_EX_USAGE])
            rows = ledger.fetch_change_rows(
                run_id=run_id,
                ciks=ciks,
                forms=tuple(form.upper() for form in options.forms),
            )
            paths = export_changes(rows, options.out_dir, mode)
            print("exported: " + ", ".join(str(path) for path in paths))
            return select_exit_code([EXIT_SUCCESS])

        rows = ledger.fetch_document_rows(
            ciks=ciks,
            forms=tuple(form.upper() for form in options.forms),
        )
        paths = export_documents(rows, options.out_dir, mode)
        print("exported: " + ", ".join(str(path) for path in paths))
        if not rows:
            return select_exit_code([EXIT_EMPTY_BATCH])
        return select_exit_code([EXIT_SUCCESS])
    except Exception as exc:
        print(f"error: export failed: {exc}", file=sys.stderr)
        return select_exit_code([EXIT_UNAVAILABLE])
    finally:
        ledger.close()


__all__ = [
    "ExportOptions",
    "SyncOptions",
    "run_export",
    "run_sync",
    "select_exit_code",
]
