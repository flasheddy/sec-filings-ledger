"""Tests for deterministic, atomic CSV and Parquet exports."""

from __future__ import annotations

import csv
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

from sec_filings_ledger.exporter import FileMode, export_changes, export_documents
from sec_filings_ledger.schemas import CHANGES_SCHEMA, DOCUMENTS_SCHEMA
from tests.conftest import read_parquet

DOCUMENT_ROW: dict[str, Any] = {
    "cik": "0000320193",
    "company_name": "Apple Inc.",
    "tickers": "AAPL",
    "accession_number": "0001140361-26-042798",
    "form": "8-K",
    "filing_date": "2026-11-09",
    "report_date": "2026-11-05",
    "acceptance_datetime": "2026-11-09T21:30:40Z",
    "primary_document": "ef20085077_8k.htm",
    "primary_doc_description": None,
    "primary_doc_url": (
        "https://www.sec.gov/Archives/edgar/data/320193/000114036126042798/ef20085077_8k.htm"
    ),
    "items": "8.01,9.01",
    "file_number": "001-36743",
    "size_bytes": 1029343,
    "is_xbrl": 1,
    "is_inline_xbrl": 1,
    "doc_status": "not_requested",
    "doc_local_path": None,
    "doc_sha256": None,
    "doc_fetched_bytes": None,
    "doc_fetched_at": None,
    "first_seen_at": "2026-11-27T18:00:00Z",
    "last_seen_at": "2026-11-27T18:00:00Z",
}

CHANGE_ROW: dict[str, Any] = {
    "run_id": "20261127T180000Z-1234abcd",
    "change_type": "added",
    "changed_at": "2026-11-27T18:00:00Z",
    "cik": "0000320193",
    "company_name": "Apple Inc.",
    "tickers": "AAPL",
    "accession_number": "0001140361-26-042798",
    "form": "8-K",
    "filing_date": "2026-11-09",
    "report_date": None,
    "primary_document": None,
    "primary_doc_url": None,
    "doc_status": "not_requested",
    "doc_local_path": None,
    "doc_sha256": None,
    "previous_hash": None,
    "current_hash": "f" * 64,
}


def test_documents_csv_has_exact_header_and_conventions(tmp_path: Path) -> None:
    paths = export_documents([DOCUMENT_ROW], tmp_path, "csv")
    assert paths == [tmp_path / "documents.csv"]
    raw = paths[0].read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    lines = text.split("\n")
    assert lines[0] == ",".join(DOCUMENTS_SCHEMA.names)
    assert len([line for line in lines if line]) == 2
    assert ",true,true," in text
    assert "Apple Inc." in text

    with paths[0].open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["is_xbrl"] == "true"
    assert rows[0]["is_inline_xbrl"] == "true"
    assert rows[0]["primary_doc_description"] == ""


def test_changes_csv_has_exact_header(tmp_path: Path) -> None:
    paths = export_changes([CHANGE_ROW], tmp_path, "csv")
    lines = paths[0].read_text(encoding="utf-8").splitlines()
    assert lines[0] == ",".join(CHANGES_SCHEMA.names)
    with paths[0].open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["previous_hash"] == ""
    assert rows[0]["change_type"] == "added"


def test_documents_parquet_preserves_schema_and_types(tmp_path: Path) -> None:
    paths = export_documents([DOCUMENT_ROW], tmp_path, "parquet")
    table = read_parquet(paths[0])
    assert table.schema.equals(DOCUMENTS_SCHEMA, check_metadata=False)
    assert table.num_rows == 1
    row = table.to_pylist()[0]
    assert row["is_xbrl"] is True
    assert row["size_bytes"] == 1029343
    assert row["primary_doc_description"] is None


def test_changes_parquet_preserves_schema_and_types(tmp_path: Path) -> None:
    paths = export_changes([CHANGE_ROW], tmp_path, "parquet")
    table = read_parquet(paths[0])
    assert table.schema.equals(CHANGES_SCHEMA, check_metadata=False)
    assert table.to_pylist()[0]["previous_hash"] is None


def test_both_mode_writes_both_files(tmp_path: Path) -> None:
    paths = export_documents([DOCUMENT_ROW, DOCUMENT_ROW], tmp_path, "both")
    assert {path.name for path in paths} == {"documents.csv", "documents.parquet"}
    assert len(read_parquet(tmp_path / "documents.parquet").to_pylist()) == 2


def test_zero_row_exports_are_schema_conforming(tmp_path: Path) -> None:
    csv_paths = export_documents([], tmp_path, "csv")
    parquet_paths = export_documents([], tmp_path, "parquet")
    assert csv_paths[0].read_text(encoding="utf-8") == ",".join(DOCUMENTS_SCHEMA.names) + "\n"
    assert read_parquet(parquet_paths[0]).schema.equals(DOCUMENTS_SCHEMA, check_metadata=False)
    assert read_parquet(parquet_paths[0]).num_rows == 0

    zero_changes = export_changes([], tmp_path, "both")
    assert {path.name for path in zero_changes} == {"changes.csv", "changes.parquet"}
    assert read_parquet(tmp_path / "changes.parquet").num_rows == 0


def test_export_creates_missing_out_dir(tmp_path: Path) -> None:
    out_dir = tmp_path / "nested" / "out"
    paths = export_documents([DOCUMENT_ROW], out_dir, "csv")
    assert paths[0].exists()


def test_temp_files_are_removed_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        del src, dst
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", explode)
    with pytest.raises(KeyboardInterrupt):
        export_documents([DOCUMENT_ROW], tmp_path, "both")
    assert not list(tmp_path.glob("*.tmp.*"))
    assert not (tmp_path / "documents.csv").exists()
    assert not (tmp_path / "documents.parquet").exists()


def test_parquet_temp_file_is_removed_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        del src, dst
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", explode)
    with pytest.raises(KeyboardInterrupt):
        export_documents([DOCUMENT_ROW], tmp_path, "parquet")
    assert not list(tmp_path.glob("*.tmp.*"))
    assert not (tmp_path / "documents.parquet").exists()


def test_parquet_export_fsyncs_before_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    fsync = os.fsync
    replace = os.replace

    def record_fsync(fd: int) -> None:
        calls.append("fsync")
        fsync(fd)

    def record_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        calls.append("replace")
        replace(src, dst)

    monkeypatch.setattr(os, "fsync", record_fsync)
    monkeypatch.setattr(os, "replace", record_replace)
    export_documents([DOCUMENT_ROW], tmp_path, "parquet")
    assert calls == ["fsync", "replace"]


def test_export_is_deterministic(tmp_path: Path) -> None:
    first = export_documents([DOCUMENT_ROW], tmp_path / "one", "both")
    second = export_documents([DOCUMENT_ROW], tmp_path / "two", "both")
    assert [path.read_bytes() for path in first] == [
        (tmp_path / "two" / path.name).read_bytes() for path in second
    ]


def test_unknown_mode_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unsupported export mode"):
        export_documents([DOCUMENT_ROW], tmp_path, cast(FileMode, "xlsx"))


def test_export_does_not_mutate_row_values(tmp_path: Path) -> None:
    row: Mapping[str, Any] = dict(DOCUMENT_ROW)
    export_documents([row], tmp_path, "both")
    assert row["is_xbrl"] == 1
