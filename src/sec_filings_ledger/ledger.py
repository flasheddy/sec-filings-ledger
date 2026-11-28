"""SQLite ledger DDL, transactional upserts, change detection, and queries."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sec_filings_ledger.schemas import (
    CHANGES_COLUMNS,
    DOCUMENTS_COLUMNS,
    FilingMetadata,
)

SCHEMA_VERSION = 1

RUN_STATUS_CHECK = "CHECK (status IN ('running', 'completed', 'completed_with_errors', 'failed'))"
DOC_STATUS_CHECK = "CHECK (doc_status IN ('not_requested', 'fetched', 'skipped_limit', 'failed'))"
ERROR_STAGE_CHECK = (
    "CHECK (stage IN ('fetch_submissions', 'validate_submissions', "
    "'fetch_document', 'write_ledger'))"
)

SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT NOT NULL PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL {RUN_STATUS_CHECK},
    watchlist_count INTEGER NOT NULL CHECK (watchlist_count >= 0),
    synced_cik_count INTEGER NOT NULL CHECK (synced_cik_count >= 0),
    filings_seen INTEGER NOT NULL CHECK (filings_seen >= 0),
    filings_added INTEGER NOT NULL CHECK (filings_added >= 0),
    filings_updated INTEGER NOT NULL CHECK (filings_updated >= 0),
    docs_fetched INTEGER NOT NULL CHECK (docs_fetched >= 0),
    error_count INTEGER NOT NULL CHECK (error_count >= 0)
);

CREATE TABLE IF NOT EXISTS entities (
    cik TEXT NOT NULL PRIMARY KEY,
    company_name TEXT NOT NULL,
    tickers TEXT,
    exchanges TEXT,
    sic TEXT,
    sic_description TEXT,
    fiscal_year_end TEXT,
    last_synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS filings (
    cik TEXT NOT NULL,
    accession_number TEXT NOT NULL,
    form TEXT NOT NULL,
    filing_date TEXT NOT NULL,
    report_date TEXT,
    acceptance_datetime TEXT,
    primary_document TEXT,
    primary_doc_description TEXT,
    primary_doc_url TEXT,
    items TEXT,
    file_number TEXT,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    is_xbrl INTEGER NOT NULL CHECK (is_xbrl IN (0, 1)),
    is_inline_xbrl INTEGER NOT NULL CHECK (is_inline_xbrl IN (0, 1)),
    record_hash TEXT NOT NULL,
    doc_status TEXT NOT NULL {DOC_STATUS_CHECK},
    doc_attempts INTEGER NOT NULL DEFAULT 0 CHECK (doc_attempts >= 0),
    doc_local_path TEXT,
    doc_sha256 TEXT,
    doc_fetched_bytes INTEGER CHECK (doc_fetched_bytes IS NULL OR doc_fetched_bytes >= 0),
    doc_fetched_at TEXT,
    first_seen_run_id TEXT NOT NULL,
    last_seen_run_id TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (cik, accession_number),
    FOREIGN KEY (cik) REFERENCES entities (cik),
    FOREIGN KEY (first_seen_run_id) REFERENCES runs (run_id),
    FOREIGN KEY (last_seen_run_id) REFERENCES runs (run_id)
);

CREATE TABLE IF NOT EXISTS filing_changes (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    cik TEXT NOT NULL,
    accession_number TEXT NOT NULL,
    change_type TEXT NOT NULL CHECK (change_type IN ('added', 'metadata_updated', 'doc_fetched')),
    changed_at TEXT NOT NULL,
    previous_hash TEXT,
    current_hash TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs (run_id),
    FOREIGN KEY (cik, accession_number) REFERENCES filings (cik, accession_number)
);

CREATE TABLE IF NOT EXISTS run_errors (
    error_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    cik TEXT NOT NULL,
    accession_number TEXT,
    stage TEXT NOT NULL {ERROR_STAGE_CHECK},
    error_type TEXT NOT NULL,
    message TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs (run_id)
);
"""

DOCUMENT_SELECT = ", ".join(
    ["e.company_name", "e.tickers"]
    + [f"f.{column}" for column in DOCUMENTS_COLUMNS if column not in {"company_name", "tickers"}]
)

CHANGE_SELECT = """
    fc.run_id, fc.change_type, fc.changed_at, fc.cik, e.company_name, e.tickers,
    fc.accession_number, f.form, f.filing_date, f.report_date, f.primary_document,
    f.primary_doc_url, f.doc_status, f.doc_local_path, f.doc_sha256,
    fc.previous_hash, fc.current_hash
"""


class SchemaVersionError(RuntimeError):
    """Raised when an existing ledger has an unsupported schema version."""


class Ledger:
    """Thin typed wrapper around a versioned SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    @classmethod
    def open(cls, path: Path) -> Ledger:
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        connection = sqlite3.connect(path)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            if existed:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version != SCHEMA_VERSION:
                    raise SchemaVersionError(
                        f"ledger schema version {version} is not supported; "
                        f"expected {SCHEMA_VERSION}"
                    )
                return cls(connection)
            connection.executescript(SCHEMA_SQL)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.commit()
            return cls(connection)
        except BaseException:
            connection.close()
            raise

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def create_run(self, run_id: str, *, started_at: str, watchlist_count: int) -> None:
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO runs (
                    run_id, started_at, finished_at, status, watchlist_count,
                    synced_cik_count, filings_seen, filings_added, filings_updated,
                    docs_fetched, error_count
                ) VALUES (?, ?, NULL, 'running', ?, 0, 0, 0, 0, 0, 0)
                """,
                (run_id, started_at, watchlist_count),
            )

    def finish_run(
        self,
        run_id: str,
        *,
        finished_at: str,
        status: str,
        synced_cik_count: int,
        filings_seen: int,
        filings_added: int,
        filings_updated: int,
        docs_fetched: int,
        error_count: int,
    ) -> None:
        with self.connection:
            self.connection.execute(
                """
                UPDATE runs SET
                    finished_at = ?, status = ?, synced_cik_count = ?, filings_seen = ?,
                    filings_added = ?, filings_updated = ?, docs_fetched = ?, error_count = ?
                WHERE run_id = ?
                """,
                (
                    finished_at,
                    status,
                    synced_cik_count,
                    filings_seen,
                    filings_added,
                    filings_updated,
                    docs_fetched,
                    error_count,
                    run_id,
                ),
            )

    def upsert_entity(
        self,
        *,
        cik: str,
        company_name: str,
        tickers: str | None,
        exchanges: str | None,
        sic: str | None,
        sic_description: str | None,
        fiscal_year_end: str | None,
        last_synced_at: str,
    ) -> None:
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO entities (
                    cik, company_name, tickers, exchanges, sic, sic_description,
                    fiscal_year_end, last_synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (cik) DO UPDATE SET
                    company_name = excluded.company_name,
                    tickers = excluded.tickers,
                    exchanges = excluded.exchanges,
                    sic = excluded.sic,
                    sic_description = excluded.sic_description,
                    fiscal_year_end = excluded.fiscal_year_end,
                    last_synced_at = excluded.last_synced_at
                """,
                (
                    cik,
                    company_name,
                    tickers,
                    exchanges,
                    sic,
                    sic_description,
                    fiscal_year_end,
                    last_synced_at,
                ),
            )

    def upsert_filing_metadata(
        self,
        metadata: FilingMetadata,
        *,
        run_id: str,
        seen_at: str,
    ) -> str | None:
        current_hash = metadata.record_hash()
        with self.connection:
            existing = self.connection.execute(
                "SELECT record_hash FROM filings WHERE cik = ? AND accession_number = ?",
                (metadata.cik, metadata.accession_number),
            ).fetchone()
            if existing is None:
                self.connection.execute(
                    """
                    INSERT INTO filings (
                        cik, accession_number, form, filing_date, report_date,
                        acceptance_datetime, primary_document, primary_doc_description,
                        primary_doc_url, items, file_number, size_bytes, is_xbrl,
                        is_inline_xbrl, record_hash, doc_status, doc_attempts,
                        doc_local_path, doc_sha256, doc_fetched_bytes, doc_fetched_at,
                        first_seen_run_id, last_seen_run_id, first_seen_at, last_seen_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'not_requested', 0,
                        NULL, NULL, NULL, NULL, ?, ?, ?, ?
                    )
                    """,
                    (
                        metadata.cik,
                        metadata.accession_number,
                        metadata.form,
                        metadata.filing_date,
                        metadata.report_date,
                        metadata.acceptance_datetime,
                        metadata.primary_document,
                        metadata.primary_doc_description,
                        metadata.primary_doc_url,
                        metadata.items,
                        metadata.file_number,
                        metadata.size_bytes,
                        int(metadata.is_xbrl),
                        int(metadata.is_inline_xbrl),
                        current_hash,
                        run_id,
                        run_id,
                        seen_at,
                        seen_at,
                    ),
                )
                self._insert_change(
                    run_id=run_id,
                    cik=metadata.cik,
                    accession_number=metadata.accession_number,
                    change_type="added",
                    changed_at=seen_at,
                    previous_hash=None,
                    current_hash=current_hash,
                )
                return "added"

            previous_hash = str(existing["record_hash"])
            self.connection.execute(
                """
                UPDATE filings SET
                    form = ?, filing_date = ?, report_date = ?, acceptance_datetime = ?,
                    primary_document = ?, primary_doc_description = ?, primary_doc_url = ?,
                    items = ?, file_number = ?, size_bytes = ?, is_xbrl = ?,
                    is_inline_xbrl = ?, record_hash = ?, last_seen_run_id = ?, last_seen_at = ?
                WHERE cik = ? AND accession_number = ?
                """,
                (
                    metadata.form,
                    metadata.filing_date,
                    metadata.report_date,
                    metadata.acceptance_datetime,
                    metadata.primary_document,
                    metadata.primary_doc_description,
                    metadata.primary_doc_url,
                    metadata.items,
                    metadata.file_number,
                    metadata.size_bytes,
                    int(metadata.is_xbrl),
                    int(metadata.is_inline_xbrl),
                    current_hash,
                    run_id,
                    seen_at,
                    metadata.cik,
                    metadata.accession_number,
                ),
            )
            if previous_hash == current_hash:
                return None
            self._insert_change(
                run_id=run_id,
                cik=metadata.cik,
                accession_number=metadata.accession_number,
                change_type="metadata_updated",
                changed_at=seen_at,
                previous_hash=previous_hash,
                current_hash=current_hash,
            )
            return "metadata_updated"

    def _insert_change(
        self,
        *,
        run_id: str,
        cik: str,
        accession_number: str,
        change_type: str,
        changed_at: str,
        previous_hash: str | None,
        current_hash: str,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO filing_changes (
                run_id, cik, accession_number, change_type, changed_at,
                previous_hash, current_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                cik,
                accession_number,
                change_type,
                changed_at,
                previous_hash,
                current_hash,
            ),
        )

    def record_error(
        self,
        *,
        run_id: str,
        cik: str,
        accession_number: str | None,
        stage: str,
        error_type: str,
        message: str,
        occurred_at: str,
    ) -> None:
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO run_errors (
                    run_id, cik, accession_number, stage, error_type, message, occurred_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    cik,
                    accession_number,
                    stage,
                    error_type,
                    message,
                    occurred_at,
                ),
            )

    def eligible_documents(self, ciks: Sequence[str]) -> list[sqlite3.Row]:
        if not ciks:
            return []
        placeholders = ", ".join("?" for _ in ciks)
        cursor = self.connection.execute(
            f"""
            SELECT cik, accession_number, primary_document
            FROM filings
            WHERE cik IN ({placeholders})
              AND primary_document IS NOT NULL
              AND doc_status != 'fetched'
              AND doc_attempts < 3
            ORDER BY filing_date DESC, cik ASC, accession_number ASC
            """,
            tuple(ciks),
        )
        return cursor.fetchall()

    def record_document_fetched(
        self,
        *,
        cik: str,
        accession_number: str,
        local_path: str,
        sha256: str,
        size_bytes: int,
        fetched_at: str,
        run_id: str | None = None,
    ) -> None:
        with self.connection:
            row = self.connection.execute(
                """
                SELECT record_hash, last_seen_run_id
                FROM filings
                WHERE cik = ? AND accession_number = ?
                """,
                (cik, accession_number),
            ).fetchone()
            if row is None:
                raise sqlite3.IntegrityError("filing not found for document update")
            self.connection.execute(
                """
                UPDATE filings SET
                    doc_status = 'fetched', doc_attempts = doc_attempts + 1,
                    doc_local_path = ?, doc_sha256 = ?, doc_fetched_bytes = ?,
                    doc_fetched_at = ?
                WHERE cik = ? AND accession_number = ?
                """,
                (local_path, sha256, size_bytes, fetched_at, cik, accession_number),
            )
            current_hash = str(row["record_hash"])
            change_run_id = run_id if run_id is not None else str(row["last_seen_run_id"])
            self._insert_change(
                run_id=change_run_id,
                cik=cik,
                accession_number=accession_number,
                change_type="doc_fetched",
                changed_at=fetched_at,
                previous_hash=current_hash,
                current_hash=current_hash,
            )

    def record_document_failure(
        self,
        *,
        cik: str,
        accession_number: str,
    ) -> None:
        with self.connection:
            self.connection.execute(
                """
                UPDATE filings SET
                    doc_status = 'failed', doc_attempts = doc_attempts + 1
                WHERE cik = ? AND accession_number = ?
                """,
                (cik, accession_number),
            )

    def mark_documents_skipped(self, filings: Sequence[tuple[str, str]]) -> None:
        with self.connection:
            self.connection.executemany(
                """
                UPDATE filings SET doc_status = 'skipped_limit'
                WHERE cik = ? AND accession_number = ? AND doc_status != 'fetched'
                """,
                list(filings),
            )

    def fetch_document_rows(
        self,
        *,
        ciks: Sequence[str],
        forms: Sequence[str],
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: list[str] = []
        if ciks:
            clauses.append(f"f.cik IN ({', '.join('?' for _ in ciks)})")
            parameters.extend(ciks)
        if forms:
            clauses.append(f"f.form IN ({', '.join('?' for _ in forms)})")
            parameters.extend(forms)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = self.connection.execute(
            f"""
            SELECT {DOCUMENT_SELECT}
            FROM filings f
            JOIN entities e ON e.cik = f.cik
            {where}
            ORDER BY f.filing_date DESC, f.cik ASC, f.accession_number ASC
            """,
            tuple(parameters),
        )
        return [dict(row) for row in cursor.fetchall()]

    def fetch_change_rows(
        self,
        *,
        run_id: str,
        ciks: Sequence[str],
        forms: Sequence[str],
    ) -> list[dict[str, Any]]:
        clauses = ["fc.run_id = ?"]
        parameters: list[str] = [run_id]
        if ciks:
            clauses.append(f"fc.cik IN ({', '.join('?' for _ in ciks)})")
            parameters.extend(ciks)
        if forms:
            clauses.append(f"f.form IN ({', '.join('?' for _ in forms)})")
            parameters.extend(forms)
        cursor = self.connection.execute(
            f"""
            SELECT {CHANGE_SELECT}
            FROM filing_changes fc
            JOIN filings f ON f.cik = fc.cik AND f.accession_number = fc.accession_number
            JOIN entities e ON e.cik = fc.cik
            WHERE {" AND ".join(clauses)}
            ORDER BY fc.changed_at DESC, fc.cik ASC, fc.accession_number ASC, fc.change_type ASC
            """,
            tuple(parameters),
        )
        return [dict(row) for row in cursor.fetchall()]

    def latest_run_id(self) -> str | None:
        row = self.connection.execute(
            "SELECT run_id FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        return None if row is None else str(row["run_id"])

    def run_exists(self, run_id: str) -> bool:
        row = self.connection.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return row is not None

    def count_changes(self, run_id: str) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) FROM filing_changes WHERE run_id = ?", (run_id,)
        ).fetchone()
        return int(row[0])

    def count_run_errors(self, run_id: str) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) FROM run_errors WHERE run_id = ?", (run_id,)
        ).fetchone()
        return int(row[0])

    def count_all_documents(self) -> int:
        row = self.connection.execute("SELECT COUNT(*) FROM filings").fetchone()
        return int(row[0])


__all__ = [
    "CHANGES_COLUMNS",
    "DOCUMENTS_COLUMNS",
    "SCHEMA_VERSION",
    "Ledger",
    "SchemaVersionError",
]
