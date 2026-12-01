"""Tests for submission parsing, canonical metadata, and export schemas."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import cast

import pyarrow as pa
import pytest
from pydantic import ValidationError

from sec_filings_ledger.schemas import (
    CHANGES_COLUMNS,
    CHANGES_SCHEMA,
    DOCUMENTS_COLUMNS,
    DOCUMENTS_SCHEMA,
    FilingMetadata,
    SubmissionsResponse,
    build_archive_url,
    document_local_path,
    record_hash_payload,
    validate_primary_document,
)
from tests.conftest import make_filing, make_payload, read_fixture_json

FIXTURES = Path(__file__).parent / "fixtures"


def test_parses_approved_submissions_fixture() -> None:
    submissions = SubmissionsResponse.model_validate(read_fixture_json("submissions_aapl.json"))
    assert submissions.cik == "0000320193"
    assert submissions.name == "Apple Inc."
    assert submissions.tickers == ["AAPL"]
    assert submissions.exchanges == ["Nasdaq"]
    assert submissions.sic == "3571"
    assert submissions.fiscal_year_end == "0925"
    assert len(submissions.filings.recent.accession_number) == 5
    assert submissions.filings.recent.items[0] == ["8.01", "9.01"]
    assert submissions.filings.recent.items[1] == []

    records = submissions.filing_metadata()
    assert [record.accession_number for record in records] == [
        "0001140361-26-042798",
        "0001140361-26-045775",
        "0001140361-26-042505",
        "0001950047-26-011560",
        "0001354457-26-001062",
    ]
    assert records[0].primary_doc_url == (
        "https://www.sec.gov/Archives/edgar/data/320193/000114036126042798/ef20085077_8k.htm"
    )
    assert records[0].items == "8.01,9.01"
    assert records[2].report_date is None
    assert records[3].primary_doc_description is None


def test_empty_strings_normalize_to_none_before_validation() -> None:
    payload = make_payload(
        [
            make_filing(
                "0000000001-26-000001",
                report_date="",
                acceptance="",
                primary_document="",
                description="   ",
                file_number="",
                items="",
            )
        ]
    )
    record = SubmissionsResponse.model_validate(payload).filing_metadata()[0]
    assert record.report_date is None
    assert record.acceptance_datetime is None
    assert record.primary_document is None
    assert record.primary_doc_url is None
    assert record.primary_doc_description is None
    assert record.file_number is None
    assert record.items is None


def test_acceptance_datetime_is_canonicalized() -> None:
    payload = make_payload(
        [make_filing("0000000001-26-000001", acceptance="2026-11-09T21:30:40.123Z")]
    )
    record = SubmissionsResponse.model_validate(payload).filing_metadata()[0]
    assert record.acceptance_datetime == "2026-11-09T21:30:40Z"


def test_items_accepts_flat_and_nested_forms() -> None:
    flat = make_payload([make_filing("0000000001-26-000001", items="8.01, 9.01,,2.02")])
    nested_filing = make_filing("0000000001-26-000002", items="")
    nested_payload = make_payload([nested_filing, nested_filing])
    nested_payload["filings"]["recent"]["accessionNumber"][1] = "0000000001-26-000002"
    nested_payload["filings"]["recent"]["items"] = [
        ["8.01", "", "9.01"],
        [],
    ]

    flat_record = SubmissionsResponse.model_validate(flat).filing_metadata()[0]
    assert flat_record.items == "8.01,9.01,2.02"

    nested = SubmissionsResponse.model_validate(nested_payload)
    assert nested.filings.recent.items == [["8.01", "9.01"], []]
    assert nested.filing_metadata()[0].items == "8.01,9.01"
    assert nested.filing_metadata()[1].items is None


def test_tickers_and_exchanges_filter_empty_and_none_values() -> None:
    payload = make_payload([make_filing("0000000001-26-000001")], tickers=["", " aapl ", "  "])
    payload["tickers"].append(None)
    payload["exchanges"] = ["", "Nasdaq", None]
    submissions = SubmissionsResponse.model_validate(payload)
    assert submissions.tickers == ["AAPL"]
    assert submissions.exchanges == ["Nasdaq"]


_POP = object()


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("form", _POP),
        ("accessionNumber", "bad-accession"),
        ("filingDate", "2026-02-30"),
        ("form", "  "),
        ("size", -1),
    ],
)
def test_invalid_submissions_payloads_are_rejected(
    field_name: str,
    value: object,
) -> None:
    payload = make_payload([make_filing("0000000001-26-000001")])
    recent = payload["filings"]["recent"]
    if value is _POP:
        recent[field_name].pop()
    else:
        recent[field_name][0] = value
    with pytest.raises(ValidationError):
        SubmissionsResponse.model_validate(payload)


def test_record_hash_contract() -> None:
    metadata = FilingMetadata(
        cik="0000320193",
        accession_number="0001140361-26-042798",
        form="8-K",
        filing_date="2026-11-09",
        report_date="2026-11-05",
        acceptance_datetime="2026-11-09T21:30:40Z",
        primary_document="ef20085077_8k.htm",
        primary_doc_description=None,
        primary_doc_url=(
            "https://www.sec.gov/Archives/edgar/data/320193/000114036126042798/ef20085077_8k.htm"
        ),
        items="8.01,9.01",
        file_number="001-36743",
        size_bytes=1029343,
        is_xbrl=True,
        is_inline_xbrl=True,
    )
    payload = record_hash_payload(metadata)
    assert list(payload) == [
        "form",
        "filing_date",
        "report_date",
        "acceptance_datetime",
        "primary_document",
        "primary_doc_description",
        "primary_doc_url",
        "items",
        "file_number",
        "size_bytes",
        "is_xbrl",
        "is_inline_xbrl",
    ]
    expected = hashlib.sha256(
        json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=True,
            sort_keys=False,
        ).encode("utf-8")
    ).hexdigest()
    assert metadata.record_hash() == expected
    assert len(metadata.record_hash()) == 64


@pytest.mark.parametrize(
    "value",
    [
        "xslF345X05/form4.xml",
        "form4.xml",
        "primary_document.htm",
        "a/b/c.txt",
    ],
)
def test_safe_primary_document_paths_are_accepted(value: str) -> None:
    assert validate_primary_document(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "/absolute/form4.xml",
        "../form4.xml",
        "xslF345X05/../../form4.xml",
        "a//b.xml",
        "a/./b.xml",
        "a\\b.xml",
        "form4.xml?x=1",
        "form4.xml#frag",
        "form\x00.xml",
        "form 4.xml",
    ],
)
def test_unsafe_primary_document_paths_are_rejected(value: str) -> None:
    with pytest.raises(ValueError, match="primary document path"):
        validate_primary_document(value)


def test_archive_url_and_local_path() -> None:
    assert build_archive_url("0000320193", "0001140361-26-045775", "xslF345X05/form4.xml") == (
        "https://www.sec.gov/Archives/edgar/data/320193/000114036126045775/xslF345X05/form4.xml"
    )
    local = document_local_path(
        Path("/tmp/out"),
        cik="0000320193",
        accession_number="0001140361-26-045775",
        primary_document="xslF345X05/form4.xml",
    )
    assert local == Path("/tmp/out/docs/0000320193/0001140361-26-045775/form4.xml")
    with pytest.raises(ValueError, match="primary document path"):
        document_local_path(
            Path("/tmp/out"),
            cik="0000320193",
            accession_number="bad",
            primary_document="../escape.xml",
        )


def test_documents_schema_matches_contract() -> None:
    expected = [
        ("cik", pa.string(), False),
        ("company_name", pa.string(), False),
        ("tickers", pa.string(), True),
        ("accession_number", pa.string(), False),
        ("form", pa.string(), False),
        ("filing_date", pa.string(), False),
        ("report_date", pa.string(), True),
        ("acceptance_datetime", pa.string(), True),
        ("primary_document", pa.string(), True),
        ("primary_doc_description", pa.string(), True),
        ("primary_doc_url", pa.string(), True),
        ("items", pa.string(), True),
        ("file_number", pa.string(), True),
        ("size_bytes", pa.int64(), False),
        ("is_xbrl", pa.bool_(), False),
        ("is_inline_xbrl", pa.bool_(), False),
        ("doc_status", pa.string(), False),
        ("doc_local_path", pa.string(), True),
        ("doc_sha256", pa.string(), True),
        ("doc_fetched_bytes", pa.int64(), True),
        ("doc_fetched_at", pa.string(), True),
        ("first_seen_at", pa.string(), False),
        ("last_seen_at", pa.string(), False),
    ]
    assert tuple(name for name, _, _ in expected) == DOCUMENTS_COLUMNS
    for name, arrow_type, nullable in expected:
        field = cast(
            "pa.Field[pa.DataType]",
            DOCUMENTS_SCHEMA.field(name),  # pyright: ignore[reportUnknownMemberType]
        )
        assert field.type == arrow_type
        assert field.nullable is nullable


def test_changes_schema_matches_contract() -> None:
    expected = [
        ("run_id", pa.string(), False),
        ("change_type", pa.string(), False),
        ("changed_at", pa.string(), False),
        ("cik", pa.string(), False),
        ("company_name", pa.string(), False),
        ("tickers", pa.string(), True),
        ("accession_number", pa.string(), False),
        ("form", pa.string(), False),
        ("filing_date", pa.string(), False),
        ("report_date", pa.string(), True),
        ("primary_document", pa.string(), True),
        ("primary_doc_url", pa.string(), True),
        ("doc_status", pa.string(), False),
        ("doc_local_path", pa.string(), True),
        ("doc_sha256", pa.string(), True),
        ("previous_hash", pa.string(), True),
        ("current_hash", pa.string(), False),
    ]
    assert tuple(name for name, _, _ in expected) == CHANGES_COLUMNS
    for name, arrow_type, nullable in expected:
        field = cast(
            "pa.Field[pa.DataType]",
            CHANGES_SCHEMA.field(name),  # pyright: ignore[reportUnknownMemberType]
        )
        assert field.type == arrow_type
        assert field.nullable is nullable
