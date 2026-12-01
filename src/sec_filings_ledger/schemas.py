"""Pydantic submission models, canonical filing metadata, and Arrow schemas."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TypeGuard

import pyarrow as pa
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
CIK_DIGITS_RE = re.compile(r"^[0-9]{1,10}$")
DOCUMENT_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
FISCAL_YEAR_END_RE = re.compile(r"^(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])$")

MIN_DOCUMENT_SIZE = 0


class _ApiPayloadModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


def _is_object_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _blank_to_none(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("expected a string or null")
    return None if not value.strip() else value


def _clean_optional_strings(value: object) -> list[str | None]:
    if not _is_object_list(value):
        raise ValueError("expected a list of strings")
    return [_blank_to_none(item) for item in value]


def _string_list(value: object) -> list[str]:
    if value is None:
        return []
    if not _is_object_list(value):
        raise ValueError("expected a list")
    strings: list[str] = []
    for item in value:
        if item is None:
            continue
        if not isinstance(item, str):
            raise ValueError("expected a list of strings")
        stripped = item.strip()
        if stripped:
            strings.append(stripped)
    return strings


def _require_date(value: str, field_name: str) -> str:
    if not ISO_DATE_RE.fullmatch(value):
        raise ValueError(f"{field_name} must use YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} is not a valid calendar date") from exc
    return value


def canonical_utc(value: str, field_name: str = "timestamp") -> str:
    """Validate an ISO-8601 timestamp and canonicalize it to second precision UTC."""
    text = value.strip()
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field_name} must include a UTC offset")
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_primary_document(value: str) -> str:
    """Accept only a safe relative SEC primary-document path."""
    if not value:
        raise ValueError("primary document path must be a non-empty string")
    if value.startswith("/") or "\\" in value or "?" in value or "#" in value:
        raise ValueError("primary document path must be a safe relative path")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise ValueError("primary document path must not contain control characters")
    segments = value.split("/")
    for segment in segments:
        if not segment or segment in {".", ".."}:
            raise ValueError("primary document path must not contain empty or dot segments")
        if not DOCUMENT_SEGMENT_RE.fullmatch(segment):
            raise ValueError("primary document path contains unsupported characters")
    return value


def build_archive_url(cik: str, accession_number: str, primary_document: str) -> str:
    """Build the allowlisted EDGAR archive URL for a primary document."""
    validate_primary_document(primary_document)
    if not CIK_DIGITS_RE.fullmatch(cik) or int(cik) == 0:
        raise ValueError(f"invalid CIK {cik!r}")
    if not ACCESSION_RE.fullmatch(accession_number):
        raise ValueError(f"invalid accession number {accession_number!r}")
    accession_no_dashes = accession_number.replace("-", "")
    return (
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
        f"{accession_no_dashes}/{primary_document}"
    )


def document_local_path(
    out_dir: Path,
    *,
    cik: str,
    accession_number: str,
    primary_document: str,
) -> Path:
    """Return the local destination for a validated primary document."""
    validate_primary_document(primary_document)
    if not CIK_DIGITS_RE.fullmatch(cik) or int(cik) == 0:
        raise ValueError(f"invalid CIK {cik!r}")
    cik = cik.zfill(10)
    if not ACCESSION_RE.fullmatch(accession_number):
        raise ValueError(f"invalid accession number {accession_number!r}")
    destination = out_dir / "docs" / cik / accession_number / Path(primary_document).name
    root = out_dir.resolve()
    if not destination.resolve().is_relative_to(root):
        raise ValueError("document destination escapes the output directory")
    return destination


class RecentFilings(_ApiPayloadModel):
    accession_number: list[str] = Field(alias="accessionNumber")
    filing_date: list[str] = Field(alias="filingDate")
    report_date: list[str | None] = Field(alias="reportDate")
    acceptance_datetime: list[str | None] = Field(alias="acceptanceDateTime")
    form: list[str]
    file_number: list[str | None] = Field(alias="fileNumber")
    items: list[list[str]]
    size: list[int]
    is_xbrl: list[int] = Field(alias="isXBRL")
    is_inline_xbrl: list[int] = Field(alias="isInlineXBRL")
    primary_document: list[str | None] = Field(alias="primaryDocument")
    primary_doc_description: list[str | None] = Field(alias="primaryDocDescription")

    @field_validator("accession_number", mode="before")
    @classmethod
    def _validate_accessions(cls, value: object) -> list[str]:
        if not _is_object_list(value):
            raise ValueError("accessionNumber must be a list")
        accessions: list[str] = []
        for item in value:
            if not isinstance(item, str) or not ACCESSION_RE.fullmatch(item):
                raise ValueError(f"invalid accession number {item!r}")
            accessions.append(item)
        return accessions

    @field_validator("filing_date", mode="before")
    @classmethod
    def _validate_filing_dates(cls, value: object) -> list[str]:
        if not _is_object_list(value):
            raise ValueError("filingDate must be a list")
        dates: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("filingDate entries must be strings")
            dates.append(_require_date(item, "filingDate"))
        return dates

    @field_validator("report_date", mode="before")
    @classmethod
    def _validate_report_dates(cls, value: object) -> list[str | None]:
        cleaned = _clean_optional_strings(value)
        return [None if item is None else _require_date(item, "reportDate") for item in cleaned]

    @field_validator("acceptance_datetime", mode="before")
    @classmethod
    def _validate_acceptance(cls, value: object) -> list[str | None]:
        cleaned = _clean_optional_strings(value)
        return [
            None if item is None else canonical_utc(item, "acceptanceDateTime") for item in cleaned
        ]

    @field_validator("form", mode="before")
    @classmethod
    def _validate_forms(cls, value: object) -> list[str]:
        if not _is_object_list(value):
            raise ValueError("form must be a list")
        forms: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("form must be a non-empty string")
            forms.append(item.strip().upper())
        return forms

    @field_validator("file_number", "primary_doc_description", mode="before")
    @classmethod
    def _validate_optional_text(cls, value: object) -> list[str | None]:
        cleaned = _clean_optional_strings(value)
        return [item.strip() if isinstance(item, str) else None for item in cleaned]

    @field_validator("primary_document", mode="before")
    @classmethod
    def _validate_primary_documents(cls, value: object) -> list[str | None]:
        cleaned = _clean_optional_strings(value)
        return [
            None if item is None else validate_primary_document(item.strip()) for item in cleaned
        ]

    @field_validator("items", mode="before")
    @classmethod
    def _validate_items(cls, value: object) -> list[list[str]]:
        if not _is_object_list(value):
            raise ValueError("items must be a list")
        normalized: list[list[str]] = []
        for entry in value:
            if entry is None:
                normalized.append([])
            elif isinstance(entry, str):
                normalized.append([part.strip() for part in entry.split(",") if part.strip()])
            elif _is_object_list(entry):
                normalized.append([str(part).strip() for part in entry if str(part).strip()])
            else:
                raise ValueError("items entries must be strings or lists of strings")
        return normalized

    @field_validator("size", mode="before")
    @classmethod
    def _validate_sizes(cls, value: object) -> list[int]:
        if not _is_object_list(value):
            raise ValueError("size must be a list")
        sizes: list[int] = []
        for item in value:
            if not isinstance(item, int) or isinstance(item, bool) or item < MIN_DOCUMENT_SIZE:
                raise ValueError("size must be a non-negative integer")
            sizes.append(item)
        return sizes

    @field_validator("is_xbrl", "is_inline_xbrl", mode="before")
    @classmethod
    def _validate_flags(cls, value: object) -> list[int]:
        if not _is_object_list(value):
            raise ValueError("XBRL flags must be a list")
        flags: list[int] = []
        for item in value:
            if not isinstance(item, int | float) or item not in (0, 1):
                raise ValueError("XBRL flags must be 0 or 1")
            flags.append(int(item))
        return flags

    @model_validator(mode="after")
    def _equal_parallel_lengths(self) -> RecentFilings:
        expected = len(self.accession_number)
        for name in (
            "filing_date",
            "report_date",
            "acceptance_datetime",
            "form",
            "file_number",
            "items",
            "size",
            "is_xbrl",
            "is_inline_xbrl",
            "primary_document",
            "primary_doc_description",
        ):
            if len(getattr(self, name)) != expected:
                raise ValueError(f"filings.recent.{name} length differs from accessionNumber")
        return self


class FilingsBlock(_ApiPayloadModel):
    recent: RecentFilings
    files: list[object] = Field(default_factory=list)


class SubmissionsResponse(_ApiPayloadModel):
    cik: str
    name: str
    tickers: list[str] = Field(default_factory=list)
    exchanges: list[str] = Field(default_factory=list)
    sic: str | None = None
    sic_description: str | None = Field(default=None, alias="sicDescription")
    fiscal_year_end: str | None = Field(default=None, alias="fiscalYearEnd")
    filings: FilingsBlock

    @field_validator("cik", mode="before")
    @classmethod
    def _normalize_cik(cls, value: object) -> str:
        if not isinstance(value, str) or not CIK_DIGITS_RE.fullmatch(value) or int(value) == 0:
            raise ValueError("cik must be 1-10 digit characters and non-zero")
        return value.zfill(10)

    @field_validator("name", mode="before")
    @classmethod
    def _normalize_name(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("name must be a non-empty string")
        return value.strip()

    @field_validator("tickers", mode="before")
    @classmethod
    def _clean_tickers(cls, value: object) -> list[str]:
        return [item.upper() for item in _string_list(value)]

    @field_validator("exchanges", mode="before")
    @classmethod
    def _clean_exchanges(cls, value: object) -> list[str]:
        return _string_list(value)

    @field_validator("sic", "sic_description", "fiscal_year_end", mode="before")
    @classmethod
    def _normalize_optional(cls, value: object) -> str | None:
        return _blank_to_none(value)

    @model_validator(mode="after")
    def _validate_fiscal_year_end(self) -> SubmissionsResponse:
        if self.sic is not None:
            self.sic = self.sic.strip()
        if self.fiscal_year_end is not None:
            self.fiscal_year_end = self.fiscal_year_end.strip()
            if not FISCAL_YEAR_END_RE.fullmatch(self.fiscal_year_end):
                raise ValueError("fiscalYearEnd must be an MMDD string")
        return self

    def filing_metadata(self) -> list[FilingMetadata]:
        recent = self.filings.recent
        records: list[FilingMetadata] = []
        for index, accession in enumerate(recent.accession_number):
            primary_document = recent.primary_document[index]
            records.append(
                FilingMetadata(
                    cik=self.cik,
                    accession_number=accession,
                    form=recent.form[index],
                    filing_date=recent.filing_date[index],
                    report_date=recent.report_date[index],
                    acceptance_datetime=recent.acceptance_datetime[index],
                    primary_document=primary_document,
                    primary_doc_description=recent.primary_doc_description[index],
                    primary_doc_url=(
                        build_archive_url(self.cik, accession, primary_document)
                        if primary_document is not None
                        else None
                    ),
                    items=(",".join(recent.items[index]) if recent.items[index] else None),
                    file_number=recent.file_number[index],
                    size_bytes=recent.size[index],
                    is_xbrl=bool(recent.is_xbrl[index]),
                    is_inline_xbrl=bool(recent.is_inline_xbrl[index]),
                )
            )
        return records


class FilingMetadata(BaseModel):
    cik: str
    accession_number: str
    form: str
    filing_date: str
    report_date: str | None
    acceptance_datetime: str | None
    primary_document: str | None
    primary_doc_description: str | None
    primary_doc_url: str | None
    items: str | None
    file_number: str | None
    size_bytes: int
    is_xbrl: bool
    is_inline_xbrl: bool

    @field_validator("accession_number")
    @classmethod
    def _accession(cls, value: str) -> str:
        if not ACCESSION_RE.fullmatch(value):
            raise ValueError("invalid accession number")
        return value

    @field_validator("form")
    @classmethod
    def _form(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("form must be non-empty")
        return value.strip().upper()

    @field_validator("filing_date")
    @classmethod
    def _filing_date(cls, value: str) -> str:
        return _require_date(value, "filing_date")

    @field_validator("report_date")
    @classmethod
    def _report_date(cls, value: str | None) -> str | None:
        return None if value is None else _require_date(value, "report_date")

    @field_validator("acceptance_datetime")
    @classmethod
    def _acceptance(cls, value: str | None) -> str | None:
        return None if value is None else canonical_utc(value, "acceptance_datetime")

    @field_validator("primary_document")
    @classmethod
    def _primary_document(cls, value: str | None) -> str | None:
        return None if value is None else validate_primary_document(value)

    @field_validator("size_bytes")
    @classmethod
    def _size(cls, value: int) -> int:
        if value < MIN_DOCUMENT_SIZE:
            raise ValueError("size_bytes must be non-negative")
        return value

    def record_hash(self) -> str:
        payload = record_hash_payload(self)
        canonical = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=True,
            sort_keys=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def record_hash_payload(filing: FilingMetadata) -> dict[str, object]:
    """Return the exact 12-field ordered canonical hash payload."""
    return {
        "form": filing.form,
        "filing_date": filing.filing_date,
        "report_date": filing.report_date,
        "acceptance_datetime": filing.acceptance_datetime,
        "primary_document": filing.primary_document,
        "primary_doc_description": filing.primary_doc_description,
        "primary_doc_url": filing.primary_doc_url,
        "items": filing.items,
        "file_number": filing.file_number,
        "size_bytes": filing.size_bytes,
        "is_xbrl": filing.is_xbrl,
        "is_inline_xbrl": filing.is_inline_xbrl,
    }


DOCUMENTS_COLUMNS = (
    "cik",
    "company_name",
    "tickers",
    "accession_number",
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
    "doc_status",
    "doc_local_path",
    "doc_sha256",
    "doc_fetched_bytes",
    "doc_fetched_at",
    "first_seen_at",
    "last_seen_at",
)

DOCUMENTS_SCHEMA = pa.schema(
    [
        pa.field("cik", pa.string(), nullable=False),
        pa.field("company_name", pa.string(), nullable=False),
        pa.field("tickers", pa.string(), nullable=True),
        pa.field("accession_number", pa.string(), nullable=False),
        pa.field("form", pa.string(), nullable=False),
        pa.field("filing_date", pa.string(), nullable=False),
        pa.field("report_date", pa.string(), nullable=True),
        pa.field("acceptance_datetime", pa.string(), nullable=True),
        pa.field("primary_document", pa.string(), nullable=True),
        pa.field("primary_doc_description", pa.string(), nullable=True),
        pa.field("primary_doc_url", pa.string(), nullable=True),
        pa.field("items", pa.string(), nullable=True),
        pa.field("file_number", pa.string(), nullable=True),
        pa.field("size_bytes", pa.int64(), nullable=False),
        pa.field("is_xbrl", pa.bool_(), nullable=False),
        pa.field("is_inline_xbrl", pa.bool_(), nullable=False),
        pa.field("doc_status", pa.string(), nullable=False),
        pa.field("doc_local_path", pa.string(), nullable=True),
        pa.field("doc_sha256", pa.string(), nullable=True),
        pa.field("doc_fetched_bytes", pa.int64(), nullable=True),
        pa.field("doc_fetched_at", pa.string(), nullable=True),
        pa.field("first_seen_at", pa.string(), nullable=False),
        pa.field("last_seen_at", pa.string(), nullable=False),
    ]
)

CHANGES_COLUMNS = (
    "run_id",
    "change_type",
    "changed_at",
    "cik",
    "company_name",
    "tickers",
    "accession_number",
    "form",
    "filing_date",
    "report_date",
    "primary_document",
    "primary_doc_url",
    "doc_status",
    "doc_local_path",
    "doc_sha256",
    "previous_hash",
    "current_hash",
)

CHANGES_SCHEMA = pa.schema(
    [
        pa.field("run_id", pa.string(), nullable=False),
        pa.field("change_type", pa.string(), nullable=False),
        pa.field("changed_at", pa.string(), nullable=False),
        pa.field("cik", pa.string(), nullable=False),
        pa.field("company_name", pa.string(), nullable=False),
        pa.field("tickers", pa.string(), nullable=True),
        pa.field("accession_number", pa.string(), nullable=False),
        pa.field("form", pa.string(), nullable=False),
        pa.field("filing_date", pa.string(), nullable=False),
        pa.field("report_date", pa.string(), nullable=True),
        pa.field("primary_document", pa.string(), nullable=True),
        pa.field("primary_doc_url", pa.string(), nullable=True),
        pa.field("doc_status", pa.string(), nullable=False),
        pa.field("doc_local_path", pa.string(), nullable=True),
        pa.field("doc_sha256", pa.string(), nullable=True),
        pa.field("previous_hash", pa.string(), nullable=True),
        pa.field("current_hash", pa.string(), nullable=False),
    ]
)

__all__ = [
    "ACCESSION_RE",
    "CHANGES_COLUMNS",
    "CHANGES_SCHEMA",
    "DOCUMENTS_COLUMNS",
    "DOCUMENTS_SCHEMA",
    "FilingMetadata",
    "RecentFilings",
    "SubmissionsResponse",
    "build_archive_url",
    "canonical_utc",
    "document_local_path",
    "record_hash_payload",
    "validate_primary_document",
]
