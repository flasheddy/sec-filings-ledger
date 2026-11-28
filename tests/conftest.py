"""Shared offline fixtures for the SEC filings ledger test suite."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

FIXTURE_DIR = Path(__file__).parent / "fixtures"
VALID_USER_AGENT = "sec-filings-ledger/0.1 <ops@example.com>"
DOCUMENT_CONTENT_TYPES = {
    ".htm": "text/html; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
}


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep retry backoff fast; test_client injects its own FakeClock."""

    def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("sec_filings_ledger.client.time.sleep", no_sleep)


def read_fixture_json(name: str) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))
    return payload


def read_parquet(path: Path) -> pa.Table:
    return pq.read_table(path)  # pyright: ignore[reportUnknownMemberType]


def make_filing(
    accession: str,
    *,
    form: str = "8-K",
    filing_date: str = "2026-11-09",
    report_date: str = "2026-11-05",
    acceptance: str = "2026-11-09T21:30:40.000Z",
    primary_document: str = "",
    description: str = "",
    items: str = "",
    size: int = 1024,
    is_xbrl: int = 1,
    is_inline_xbrl: int = 1,
    file_number: str = "001-36743",
) -> dict[str, Any]:
    return {
        "accessionNumber": accession,
        "filingDate": filing_date,
        "reportDate": report_date,
        "acceptanceDateTime": acceptance,
        "act": "34",
        "form": form,
        "fileNumber": file_number,
        "filmNumber": "261536464",
        "items": items,
        "core_type": form,
        "size": size,
        "isXBRL": is_xbrl,
        "isInlineXBRL": is_inline_xbrl,
        "isXBRLNumeric": 0,
        "primaryDocument": primary_document,
        "primaryDocDescription": description,
    }


def make_payload(
    filings: Sequence[Mapping[str, Any]],
    *,
    cik: str = "0000320193",
    name: str = "Apple Inc.",
    tickers: Sequence[str] = ("AAPL",),
    exchanges: Sequence[str] = ("Nasdaq",),
    sic: str = "3571",
    sic_description: str = "Electronic Computers",
    fiscal_year_end: str = "0925",
) -> dict[str, Any]:
    keys = [
        "accessionNumber",
        "filingDate",
        "reportDate",
        "acceptanceDateTime",
        "act",
        "form",
        "fileNumber",
        "filmNumber",
        "items",
        "core_type",
        "size",
        "isXBRL",
        "isInlineXBRL",
        "isXBRLNumeric",
        "primaryDocument",
        "primaryDocDescription",
    ]
    recent: dict[str, list[Any]] = {key: [] for key in keys}
    for filing in filings:
        for key in keys:
            recent[key].append(filing[key])
    return {
        "cik": cik,
        "entityType": "operating",
        "sic": sic,
        "sicDescription": sic_description,
        "name": name,
        "tickers": list(tickers),
        "exchanges": list(exchanges),
        "fiscalYearEnd": fiscal_year_end,
        "category": "Large accelerated filer",
        "ownerOrg": "06 Technology",
        "filings": {"recent": recent, "files": []},
    }


def payload_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload).encode("utf-8")


class EdgarHandler:
    """Deterministic ``httpx.MockTransport`` handler for EDGAR endpoints."""

    def __init__(
        self,
        submissions: Mapping[str, Mapping[str, Any] | bytes],
        *,
        documents: Mapping[str, bytes] | None = None,
        fail_ciks: Sequence[str] = (),
        statuses: Mapping[str, int] | None = None,
    ) -> None:
        self.submissions = dict(submissions)
        self.documents = dict(documents or {})
        self.fail_ciks = set(fail_ciks)
        self.statuses = dict(statuses or {})
        self.requests: list[httpx.Request] = []
        self.document_content_types: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url.startswith("https://data.sec.gov/submissions/"):
            cik = url.removesuffix(".json").rsplit("/", 1)[-1].removeprefix("CIK")
            if cik in self.fail_ciks:
                raise httpx.ConnectError("simulated connection failure", request=request)
            payload = self.submissions[cik]
            body = payload if isinstance(payload, bytes) else payload_bytes(payload)
            status = self.statuses.get(cik, 200)
            return httpx.Response(
                status,
                content=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                request=request,
            )
        if url.startswith("https://www.sec.gov/Archives/edgar/data/"):
            basename = url.rsplit("/", 1)[-1]
            body = self.documents.get(url, self.documents.get(basename, b""))
            content_type = DOCUMENT_CONTENT_TYPES.get(
                Path(basename).suffix.lower(), "application/octet-stream"
            )
            self.document_content_types.append(content_type)
            return httpx.Response(
                200,
                content=body,
                headers={"Content-Type": content_type},
                request=request,
            )
        return httpx.Response(404, content=b"not found", request=request)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def document_requests(self) -> list[httpx.Request]:
        return [
            request
            for request in self.requests
            if str(request.url).startswith("https://www.sec.gov/")
        ]


@pytest.fixture(name="cli_env")
def cli_env_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the CLI from an isolated CWD with a valid user agent by default."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SEC_USER_AGENT", VALID_USER_AGENT)
    return tmp_path
