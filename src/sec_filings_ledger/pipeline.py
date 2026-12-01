"""Sync and export orchestration with per-item isolation and exit mapping."""

from __future__ import annotations

import contextlib
import secrets
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast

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
from sec_filings_ledger.schemas import FilingMetadata, SubmissionsResponse

_EXIT_PRECEDENCE = {
    EXIT_SUCCESS: 0,
    EXIT_EMPTY_BATCH: 1,
    EXIT_SCHEMA_ERROR: 2,
    EXIT_UNAVAILABLE: 3,
    EXIT_EX_USAGE: 4,
}


class UsageError(ValueError):
    """Raised when pipeline options violate the CLI usage contract."""


class Reporter(Protocol):
    """Receives user-facing run messages without writing to process streams."""

    def info(self, message: str) -> None: ...

    def warning(self, message: str) -> None: ...

    def error(self, message: str) -> None: ...


class _NullReporter:
    def info(self, message: str) -> None:
        del message

    def warning(self, message: str) -> None:
        del message

    def error(self, message: str) -> None:
        del message


_NULL_REPORTER: Reporter = _NullReporter()


def _reporter(report: Reporter | None) -> Reporter:
    return _NULL_REPORTER if report is None else report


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


def _validate_sync_options(options: SyncOptions) -> tuple[str, ...]:
    try:
        validate_user_agent(options.user_agent)
        ciks = tuple(dict.fromkeys(normalize_cik(cik) for cik in options.ciks))
    except ConfigError as exc:
        raise UsageError(str(exc)) from exc
    if not ciks:
        raise UsageError("at least one CIK is required")
    if not 1 <= options.max_filings_per_cik <= 1000:
        raise UsageError("--max-filings-per-cik must be in 1..1000")
    if not 1 <= options.max_doc_bytes <= 50 * 1024 * 1024:
        raise UsageError("--max-doc-bytes must be in 1..52428800")
    if not 1 <= options.max_docs_per_run <= 500:
        raise UsageError("--max-docs-per-run must be in 1..500")
    if not 0.0 < options.rate_limit <= 8.0:
        raise UsageError("--rate-limit must be in (0.0, 8.0]")
    if not 0.0 < options.timeout <= 120.0:
        raise UsageError("--timeout must be in (0.0, 120.0]")
    if not 0 <= options.max_retries <= 5:
        raise UsageError("--max-retries must be in 0..5")
    if options.export_mode not in {"none", "csv", "parquet", "both"}:
        raise UsageError("--export must be one of none, csv, parquet, both")
    return ciks


@dataclass
class _SyncState:
    synced_ciks: list[str] = field(default_factory=list)
    failure_kinds: list[str] = field(default_factory=list)
    filings_seen: int = 0
    filings_added: int = 0
    filings_updated: int = 0
    docs_fetched: int = 0


@dataclass(frozen=True)
class _CikSyncResult:
    cik: str | None = None
    failure_kind: str | None = None
    filings_seen: int = 0
    filings_added: int = 0
    filings_updated: int = 0


@dataclass
class _FilingCounts:
    added: int = 0
    updated: int = 0


def _open_ledger(path: Path, *, report: Reporter) -> tuple[Ledger | None, int | None]:
    try:
        return Ledger.open(path), None
    except SchemaVersionError as exc:
        report.error(str(exc))
        return None, EXIT_SCHEMA_ERROR
    except (OSError, sqlite3.Error) as exc:
        report.error(f"cannot open ledger: {exc}")
        return None, EXIT_UNAVAILABLE


def _ledger_open_failure(open_error: int | None, *, report: Reporter) -> int:
    if open_error is None:
        report.error("ledger open failed without an error code")
        return EXIT_UNAVAILABLE
    return open_error


def run_sync(
    options: SyncOptions,
    *,
    transport: httpx.BaseTransport | None = None,
    report: Reporter | None = None,
) -> int:
    """Sync the watchlist into SQLite, optionally fetch documents, and export."""
    reporter = _reporter(report)
    ciks = _validate_sync_options(options)

    out_dir = options.out_dir
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        reporter.error(f"cannot create output directory: {exc}")
        return EXIT_UNAVAILABLE

    ledger, open_error = _open_ledger(out_dir / "ledger.sqlite", report=reporter)
    if ledger is None:
        return _ledger_open_failure(open_error, report=reporter)

    try:
        return _sync_with_ledger(
            options,
            ciks=ciks,
            ledger=ledger,
            transport=transport,
            report=reporter,
        )
    except (OSError, sqlite3.Error) as exc:
        reporter.error(f"fatal ledger/filesystem failure: {exc}")
        return EXIT_UNAVAILABLE
    finally:
        ledger.close()


def _sync_with_ledger(
    options: SyncOptions,
    *,
    ciks: tuple[str, ...],
    ledger: Ledger,
    transport: httpx.BaseTransport | None,
    report: Reporter,
) -> int:
    started = _utcnow()
    run_id = _make_run_id(started)
    ledger.create_run(run_id, started_at=_isoformat(started), watchlist_count=len(ciks))
    state = _SyncState()

    with EdgarClient(
        options.user_agent,
        rate_limit=options.rate_limit,
        timeout=options.timeout,
        max_retries=options.max_retries,
        max_doc_bytes=options.max_doc_bytes,
        transport=transport,
    ) as client:
        _sync_ciks(client, ledger, options, ciks=ciks, run_id=run_id, state=state, report=report)
        if options.fetch_docs and state.synced_ciks:
            _fetch_documents(client, ledger, options, run_id=run_id, state=state)

    error_count = ledger.count_run_errors(run_id)
    _finish_run(ledger, run_id=run_id, state=state, error_count=error_count)
    report.info(
        f"run {run_id}: {len(state.synced_ciks)}/{len(ciks)} CIKs synced, "
        f"{state.filings_seen} filings seen, {state.filings_added} added, "
        f"{state.filings_updated} updated, {state.docs_fetched} docs fetched, "
        f"{error_count} errors"
    )
    return _sync_exit_code(
        options, ledger, run_id=run_id, state=state, error_count=error_count, report=report
    )


def _finish_run(ledger: Ledger, *, run_id: str, state: _SyncState, error_count: int) -> None:
    if not state.synced_ciks:
        status = "failed"
    elif error_count:
        status = "completed_with_errors"
    else:
        status = "completed"
    ledger.finish_run(
        run_id,
        finished_at=_isoformat(_utcnow()),
        status=status,
        synced_cik_count=len(state.synced_ciks),
        filings_seen=state.filings_seen,
        filings_added=state.filings_added,
        filings_updated=state.filings_updated,
        docs_fetched=state.docs_fetched,
        error_count=error_count,
    )


def _sync_exit_code(
    options: SyncOptions,
    ledger: Ledger,
    *,
    run_id: str,
    state: _SyncState,
    error_count: int,
    report: Reporter,
) -> int:
    if not state.synced_ciks:
        failure_codes = [EXIT_SCHEMA_ERROR]
        if "unavailable" in state.failure_kinds:
            failure_codes.append(EXIT_UNAVAILABLE)
        return select_exit_code(failure_codes)
    try:
        exported_paths = _export_after_sync(options, ledger=ledger, run_id=run_id)
    except Exception as exc:  # noqa: BLE001 - export failures map to unavailable
        report.error(f"export failed: {exc}")
        return select_exit_code([EXIT_UNAVAILABLE])
    if exported_paths:
        report.info("exported: " + ", ".join(str(path) for path in exported_paths))
    if options.changed_only:
        return select_exit_code([EXIT_SUCCESS])
    total_rows = ledger.count_all_documents()
    terminal_codes = [EXIT_SUCCESS]
    if total_rows == 0 and error_count == 0:
        terminal_codes.append(EXIT_EMPTY_BATCH)
    return select_exit_code(terminal_codes)


def _sync_ciks(
    client: EdgarClient,
    ledger: Ledger,
    options: SyncOptions,
    *,
    ciks: tuple[str, ...],
    run_id: str,
    state: _SyncState,
    report: Reporter,
) -> None:
    for cik in ciks:
        result = _sync_one_cik(client, ledger, options, cik=cik, run_id=run_id, report=report)
        state.filings_seen += result.filings_seen
        state.filings_added += result.filings_added
        state.filings_updated += result.filings_updated
        if result.failure_kind is not None:
            state.failure_kinds.append(result.failure_kind)
            continue
        if result.cik is None:
            raise AssertionError("successful CIK sync must return a CIK")
        state.synced_ciks.append(result.cik)


def _load_submissions(
    client: EdgarClient,
    ledger: Ledger,
    *,
    cik: str,
    run_id: str,
) -> tuple[SubmissionsResponse | None, str | None]:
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
        return None, "schema"
    except Exception as exc:  # noqa: BLE001 - isolate per-CIK transport failures
        _record_error(
            ledger,
            run_id=run_id,
            cik=cik,
            accession_number=None,
            stage="fetch_submissions",
            exc=exc,
            occurred_at=_isoformat(_utcnow()),
        )
        return None, "unavailable"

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
        return None, "schema"
    if submissions.cik != cik:
        _record_error(
            ledger,
            run_id=run_id,
            cik=cik,
            accession_number=None,
            stage="validate_submissions",
            exc=ValueError(f"submissions CIK {submissions.cik} does not match requested {cik}"),
            occurred_at=_isoformat(_utcnow()),
        )
        return None, "schema"
    return submissions, None


def _sync_one_cik(
    client: EdgarClient,
    ledger: Ledger,
    options: SyncOptions,
    *,
    cik: str,
    run_id: str,
    report: Reporter | None = None,
) -> _CikSyncResult:
    submissions, failure_kind = _load_submissions(client, ledger, cik=cik, run_id=run_id)
    if submissions is None:
        return _CikSyncResult(failure_kind=failure_kind)
    records: list[FilingMetadata] | None = None
    counts = _FilingCounts()
    try:
        seen_at = _isoformat(_utcnow())
        _upsert_entity(ledger, submissions, seen_at=seen_at)
        records = _select_filings(submissions, options, report=report)
        _upsert_filings(ledger, records, run_id=run_id, seen_at=seen_at, counts=counts)
    except Exception as exc:  # noqa: BLE001 - isolate per-CIK ledger failures
        _record_error(
            ledger,
            run_id=run_id,
            cik=cik,
            accession_number=None,
            stage="write_ledger",
            exc=exc,
            occurred_at=_isoformat(_utcnow()),
        )
        return _CikSyncResult(
            failure_kind="unavailable",
            filings_seen=0 if records is None else len(records),
            filings_added=counts.added,
            filings_updated=counts.updated,
        )
    return _CikSyncResult(
        cik=submissions.cik,
        filings_seen=len(records),
        filings_added=counts.added,
        filings_updated=counts.updated,
    )


def _upsert_entity(ledger: Ledger, submissions: SubmissionsResponse, *, seen_at: str) -> None:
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


def _select_filings(
    submissions: SubmissionsResponse,
    options: SyncOptions,
    *,
    report: Reporter | None = None,
) -> list[FilingMetadata]:
    records = submissions.filing_metadata()
    filing_dates = [record.filing_date for record in records]
    if options.since is not None and filing_dates and options.since < min(filing_dates):
        _reporter(report).warning(
            f"--since {options.since} predates oldest filingDate "
            f"{min(filing_dates)} for CIK {submissions.cik}; "
            "historical filings are not traversed"
        )
    if options.forms:
        forms = {form.upper() for form in options.forms}
        records = [record for record in records if record.form in forms]
    if options.since is not None:
        records = [record for record in records if record.filing_date >= options.since]
    return records[: options.max_filings_per_cik]


def _upsert_filings(
    ledger: Ledger,
    records: Iterable[FilingMetadata],
    *,
    run_id: str,
    seen_at: str,
    counts: _FilingCounts,
) -> None:
    for record in records:
        change_type = ledger.upsert_filing_metadata(record, run_id=run_id, seen_at=seen_at)
        if change_type == "added":
            counts.added += 1
        elif change_type == "metadata_updated":
            counts.updated += 1


def _fetch_documents(
    client: EdgarClient,
    ledger: Ledger,
    options: SyncOptions,
    *,
    run_id: str,
    state: _SyncState,
) -> None:
    eligible = ledger.eligible_documents(state.synced_ciks)
    budget = eligible[: options.max_docs_per_run]
    excess = eligible[options.max_docs_per_run :]
    if excess:
        ledger.mark_documents_skipped(
            [(str(row["cik"]), str(row["accession_number"])) for row in excess]
        )
    for row in budget:
        if _fetch_document_row(client, ledger, options, row=row, run_id=run_id):
            state.docs_fetched += 1


def _fetch_document_row(
    client: EdgarClient,
    ledger: Ledger,
    options: SyncOptions,
    *,
    row: sqlite3.Row,
    run_id: str,
) -> bool:
    cik = str(row["cik"])
    accession_number = str(row["accession_number"])
    primary_document = str(row["primary_document"])
    result: DocumentResult | None = None
    try:
        result = client.fetch_document(
            cik=cik,
            accession_number=accession_number,
            primary_document=primary_document,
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
        return True
    except Exception as exc:  # noqa: BLE001 - isolate per-document failures
        if result is not None:
            with contextlib.suppress(OSError):
                result.path.unlink(missing_ok=True)
        ledger.record_document_failure(cik=cik, accession_number=accession_number)
        _record_error(
            ledger,
            run_id=run_id,
            cik=cik,
            accession_number=accession_number,
            stage="fetch_document",
            exc=exc,
            occurred_at=_isoformat(_utcnow()),
        )
        return False


def _export_after_sync(options: SyncOptions, *, ledger: Ledger, run_id: str) -> list[Path]:
    if options.export_mode == "none":
        return []
    mode = _file_mode(options.export_mode)
    if options.changed_only:
        rows = ledger.fetch_change_rows(run_id=run_id, ciks=(), forms=())
        return export_changes(rows, options.out_dir, mode)
    rows = ledger.fetch_document_rows(ciks=(), forms=())
    return export_documents(rows, options.out_dir, mode)


def _validate_export_options(options: ExportOptions) -> None:
    if options.format not in {"csv", "parquet", "both"}:
        raise UsageError("--format must be one of csv, parquet, both")
    if options.run_id is not None and not options.changed_only:
        raise UsageError("--run-id is only valid with --changed-only")


def _export_changed_rows(
    options: ExportOptions,
    ledger: Ledger,
    *,
    mode: FileMode,
    ciks: tuple[str, ...],
    report: Reporter,
) -> int:
    run_id = options.run_id if options.run_id is not None else ledger.latest_run_id()
    if run_id is None or not ledger.run_exists(run_id):
        raise UsageError("--run-id does not exist in runs")
    rows = ledger.fetch_change_rows(
        run_id=run_id,
        ciks=ciks,
        forms=tuple(form.upper() for form in options.forms),
    )
    paths = export_changes(rows, options.out_dir, mode)
    report.info("exported: " + ", ".join(str(path) for path in paths))
    return select_exit_code([EXIT_SUCCESS])


def _export_document_rows(
    options: ExportOptions,
    ledger: Ledger,
    *,
    mode: FileMode,
    ciks: tuple[str, ...],
    report: Reporter,
) -> int:
    rows = ledger.fetch_document_rows(
        ciks=ciks,
        forms=tuple(form.upper() for form in options.forms),
    )
    paths = export_documents(rows, options.out_dir, mode)
    report.info("exported: " + ", ".join(str(path) for path in paths))
    if not rows:
        return select_exit_code([EXIT_EMPTY_BATCH])
    return select_exit_code([EXIT_SUCCESS])


def run_export(options: ExportOptions, *, report: Reporter | None = None) -> int:
    """Export snapshots or deltas from an existing ledger without network access."""
    reporter = _reporter(report)
    _validate_export_options(options)
    try:
        ciks = tuple(dict.fromkeys(normalize_cik(cik) for cik in options.ciks))
    except ConfigError as exc:
        raise UsageError(str(exc)) from exc

    ledger_path = options.out_dir / "ledger.sqlite"
    if not ledger_path.is_file():
        raise UsageError(f"ledger not found: {ledger_path}")

    ledger, open_error = _open_ledger(ledger_path, report=reporter)
    if ledger is None:
        return _ledger_open_failure(open_error, report=reporter)

    try:
        mode: FileMode = cast(FileMode, options.format)
        if options.changed_only:
            return _export_changed_rows(options, ledger, mode=mode, ciks=ciks, report=reporter)
        return _export_document_rows(options, ledger, mode=mode, ciks=ciks, report=reporter)
    except UsageError:
        raise
    except Exception as exc:  # noqa: BLE001 - export failures map to unavailable
        reporter.error(f"export failed: {exc}")
        return select_exit_code([EXIT_UNAVAILABLE])
    finally:
        ledger.close()


__all__ = [
    "ExportOptions",
    "Reporter",
    "SyncOptions",
    "UsageError",
    "run_export",
    "run_sync",
    "select_exit_code",
]
