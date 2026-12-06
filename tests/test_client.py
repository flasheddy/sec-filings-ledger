"""Tests for EDGAR URL safety, rate limiting, retries, and document validation."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

import httpx
import pytest

from sec_filings_ledger.client import (
    ContentValidationError,
    EdgarClient,
    HttpStatusError,
    RateLimiter,
    RedirectError,
    ResponseTooLargeError,
    TransportFailure,
    UrlNotAllowedError,
    validate_url,
)

VALID_UA = "sec-filings-ledger/0.1 <ops@example.com>"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK0000320193.json"
DOCUMENT_URL = (
    "https://www.sec.gov/Archives/edgar/data/320193/000114036126045775/xslF345X05/form4.xml"
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FlakyStream(httpx.SyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...], *, fail_after: int) -> None:
        self._chunks = chunks
        self._fail_after = fail_after
        self._served = 0

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self._chunks:
            if self._served >= self._fail_after:
                raise httpx.ReadError("simulated mid-stream failure")
            self._served += 1
            yield chunk


def make_client(
    handler: httpx.MockTransport,
    *,
    clock: FakeClock | None = None,
    max_retries: int = 3,
    max_doc_bytes: int = 20 * 1024 * 1024,
    max_submissions_bytes: int = 20 * 1024 * 1024,
) -> EdgarClient:
    fake = clock or FakeClock()
    return EdgarClient(
        VALID_UA,
        transport=handler,
        rate_limit=8.0,
        timeout=5.0,
        max_retries=max_retries,
        max_doc_bytes=max_doc_bytes,
        max_submissions_bytes=max_submissions_bytes,
        clock=fake.clock,
        sleep=fake.sleep,
    )


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        (SUBMISSIONS_URL, "submissions"),
        (DOCUMENT_URL, "document"),
    ],
)
def test_validate_url_accepts_allowlisted_urls(
    url: str, kind: Literal["submissions", "document"]
) -> None:
    assert validate_url(url, kind=kind) == url


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("http://data.sec.gov/submissions/CIK0000320193.json", "submissions"),
        ("https://evil.example/submissions/CIK0000320193.json", "submissions"),
        ("https://data.sec.gov:444/submissions/CIK0000320193.json", "submissions"),
        ("https://user:pass@data.sec.gov/submissions/CIK0000320193.json", "submissions"),
        ("https://data.sec.gov/submissions/CIK0000320193.json#frag", "submissions"),
        ("https://data.sec.gov/submissions/../submissions/x.json", "submissions"),
        ("https://data.sec.gov/Archives/edgar/data/320193/x.htm", "document"),
        ("https://www.sec.gov/submissions/CIK0000320193.json", "submissions"),
        ("https://data.sec.gov/other.json", "submissions"),
        ("https://www.sec.gov/not-archives/x.htm", "document"),
        ("https://www.sec.gov/Archives/edgar/data/../x.htm", "document"),
        ("https://127.0.0.1/submissions/CIK0000320193.json", "submissions"),
        ("https://169.254.169.254/submissions/CIK0000320193.json", "submissions"),
        ("https://[::1]/submissions/CIK0000320193.json", "submissions"),
        ("https://localhost/submissions/CIK0000320193.json", "submissions"),
    ],
)
def test_validate_url_rejects_disallowed_urls(
    url: str, kind: Literal["submissions", "document"]
) -> None:
    with pytest.raises(UrlNotAllowedError):
        validate_url(url, kind=kind)


def test_rate_limiter_enforces_minimum_interval() -> None:
    clock = FakeClock()
    limiter = RateLimiter(5.0, clock=clock.clock, sleep=clock.sleep)
    limiter.wait()
    limiter.wait()
    limiter.wait()
    assert clock.sleeps == pytest.approx([0.2, 0.2])


def test_fetch_submissions_sends_user_agent_and_parses_json() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            content=json.dumps({"cik": "0000320193"}).encode(),
            headers={"Content-Type": "application/json"},
        )

    client = make_client(httpx.MockTransport(handler))
    with client:
        assert client.fetch_submissions("0000320193") == {"cik": "0000320193"}
    assert len(seen) == 1
    assert seen[0].headers["User-Agent"] == VALID_UA


def test_fetch_submissions_rejects_non_json_content_type() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=b'{"cik": "1"}',
            headers={"Content-Type": "text/html"},
        )

    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(ContentValidationError, match="Content-Type"):
        client.fetch_submissions("0000320193")


def test_fetch_submissions_rejects_non_object_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=b"[]",
            headers={"Content-Type": "application/json"},
        )

    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(ContentValidationError, match="JSON object"):
        client.fetch_submissions("0000320193")


def test_fetch_submissions_enforces_content_length_cap() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=b"{" + b" " * 100 + b"}",
            headers={
                "Content-Type": "application/json",
                "Content-Length": "20000000",
            },
        )

    client = make_client(httpx.MockTransport(handler), max_submissions_bytes=1024)
    with client, pytest.raises(ResponseTooLargeError):
        client.fetch_submissions("0000320193")


def test_fetch_submissions_enforces_streaming_cap() -> None:
    body = b"{" + b'"padding":"' + b"x" * 4096 + b'"}'

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=body,
            headers={"Content-Type": "application/json"},
        )

    client = make_client(httpx.MockTransport(handler), max_submissions_bytes=128)
    with client, pytest.raises(ResponseTooLargeError):
        client.fetch_submissions("0000320193")


def test_retry_after_header_is_honored() -> None:
    clock = FakeClock()
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(
            200,
            content=b'{"ok": true}',
            headers={"Content-Type": "application/json"},
        )

    client = make_client(httpx.MockTransport(handler), clock=clock, max_retries=1)
    with client:
        assert client.fetch_submissions("0000320193") == {"ok": True}
    assert calls == 2
    assert 7.0 in clock.sleeps


def test_exponential_backoff_on_transient_status() -> None:
    clock = FakeClock()
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            return httpx.Response(503)
        return httpx.Response(
            200,
            content=b'{"ok": true}',
            headers={"Content-Type": "application/json"},
        )

    client = make_client(httpx.MockTransport(handler), clock=clock, max_retries=2)
    with client:
        assert client.fetch_submissions("0000320193") == {"ok": True}
    assert calls == 3
    assert {1.0, 2.0}.issubset(set(clock.sleeps))


def test_fetch_submissions_retries_mid_stream_without_duplicating_body() -> None:
    body = b'{"ok": true}'
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                stream=FlakyStream((b'{"ok":', b" true}"), fail_after=1),
                headers={"Content-Type": "application/json"},
            )
        return httpx.Response(
            200,
            content=body,
            headers={"Content-Type": "application/json"},
        )

    client = make_client(httpx.MockTransport(handler), max_retries=1)
    with client:
        assert client.fetch_submissions("0000320193") == {"ok": True}
    assert calls == 2


def test_transport_error_is_retried_then_succeeds() -> None:
    clock = FakeClock()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(
            200,
            content=b'{"ok": true}',
            headers={"Content-Type": "application/json"},
        )

    client = make_client(httpx.MockTransport(handler), clock=clock, max_retries=1)
    with client:
        assert client.fetch_submissions("0000320193") == {"ok": True}
    assert calls == 2


def test_transport_failure_after_retries() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = make_client(httpx.MockTransport(handler), max_retries=0)
    with client, pytest.raises(TransportFailure):
        client.fetch_submissions("0000320193")


def test_non_retryable_http_status_raises_immediately() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(404, content=b"not found")

    client = make_client(httpx.MockTransport(handler), max_retries=3)
    with client, pytest.raises(HttpStatusError) as exc_info:
        client.fetch_submissions("0000320193")
    assert exc_info.value.status_code == 404
    assert calls == 1


def test_allowlisted_redirect_is_followed() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(302, headers={"Location": SUBMISSIONS_URL})
        return httpx.Response(
            200,
            content=b'{"ok": true}',
            headers={"Content-Type": "application/json"},
        )

    client = make_client(httpx.MockTransport(handler))
    with client:
        assert client.fetch_submissions("0000320193") == {"ok": True}
    assert calls == 2


def test_off_host_redirect_is_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            302,
            headers={"Location": "https://evil.example/submissions/x.json"},
        )

    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(UrlNotAllowedError):
        client.fetch_submissions("0000320193")


def test_redirect_limit_is_enforced() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(302, headers={"Location": SUBMISSIONS_URL})

    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(RedirectError):
        client.fetch_submissions("0000320193")


def test_stream_response_captures_allowlisted_body_and_headers() -> None:
    body = b'{"ok": true}'

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=body,
            headers={"Content-Type": "application/json"},
        )

    chunks: list[bytes] = []
    client = make_client(httpx.MockTransport(handler))
    with client:
        headers = client._stream_response(
            SUBMISSIONS_URL,
            kind="submissions",
            max_bytes=1024,
            accept="application/json",
            size_error="response Content-Length exceeds the byte cap",
            body_error="response body exceeds the byte cap",
            on_chunk=chunks.append,
        )
    assert headers["content-type"] == "application/json"
    assert b"".join(chunks) == body


def test_stream_response_honors_declared_length_cap() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=b"x",
            headers={"Content-Length": "100"},
        )

    chunks: list[bytes] = []
    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(ResponseTooLargeError, match="Content-Length"):
        client._stream_response(
            SUBMISSIONS_URL,
            kind="submissions",
            max_bytes=10,
            accept="application/json",
            size_error="response Content-Length exceeds the byte cap",
            body_error="response body exceeds the byte cap",
            on_chunk=chunks.append,
        )
    assert chunks == []


def test_stream_response_rejects_body_overflow() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=b"abcdef")

    chunks: list[bytes] = []
    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(ResponseTooLargeError, match="byte cap"):
        client._stream_response(
            SUBMISSIONS_URL,
            kind="submissions",
            max_bytes=3,
            accept="application/json",
            size_error="response Content-Length exceeds the byte cap",
            body_error="response body exceeds the byte cap",
            on_chunk=chunks.append,
        )
    assert chunks == []


def test_document_download_uses_basename_and_reads_bytes(tmp_path: Path) -> None:
    body = (Path(__file__).parent / "fixtures" / "form4_primary.xml").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == DOCUMENT_URL
        return httpx.Response(
            200,
            content=body,
            headers={"Content-Type": "application/xml; charset=utf-8"},
        )

    client = make_client(httpx.MockTransport(handler))
    with client:
        result = client.fetch_document(
            cik="0000320193",
            accession_number="0001140361-26-045775",
            primary_document="xslF345X05/form4.xml",
            out_dir=tmp_path,
        )
    expected = tmp_path / "docs" / "0000320193" / "0001140361-26-045775" / "form4.xml"
    assert result.path == expected
    assert result.size == len(body)
    assert result.sha256 == hashlib.sha256(body).hexdigest()
    assert expected.read_bytes() == body
    assert list(expected.parent.iterdir()) == [expected]


def test_document_download_retries_mid_stream_without_duplicating_bytes(tmp_path: Path) -> None:
    body = b"<html>complete</html>"
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                stream=FlakyStream((b"<html>partial", b"</html>"), fail_after=1),
                headers={"Content-Type": "text/html"},
            )
        return httpx.Response(
            200,
            content=body,
            headers={"Content-Type": "text/html"},
        )

    client = make_client(httpx.MockTransport(handler), max_retries=1)
    with client:
        result = client.fetch_document(
            cik="0000320193",
            accession_number="0001140361-26-045775",
            primary_document="filing.htm",
            out_dir=tmp_path,
        )
    expected = tmp_path / "docs" / "0000320193" / "0001140361-26-045775" / "filing.htm"
    assert calls == 2
    assert expected.read_bytes() == body
    assert result.size == len(body)
    assert result.sha256 == hashlib.sha256(body).hexdigest()


def test_document_path_traversal_is_rejected_before_request(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"x")

    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(ValueError, match="primary document path"):
        client.fetch_document(
            cik="0000320193",
            accession_number="0001140361-26-045775",
            primary_document="../escape.xml",
            out_dir=tmp_path,
        )
    assert seen == []


@pytest.mark.parametrize(
    ("filename", "body"),
    [
        ("filing.pdf", b"%PDF-1.7\n1 0 obj\n"),
        ("filing.htm", b"<html><body>10-K</body></html>"),
        ("filing.xml", b"<?xml version='1.0'?><root/>"),
        ("filing.txt", b"plain text filing\n"),
    ],
)
def test_valid_document_formats_are_accepted(tmp_path: Path, filename: str, body: bytes) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=body, headers={"Content-Type": "text/plain"})

    client = make_client(httpx.MockTransport(handler))
    with client:
        result = client.fetch_document(
            cik="0000320193",
            accession_number="0001140361-26-045775",
            primary_document=filename,
            out_dir=tmp_path,
        )
    assert result.path.read_bytes() == body


@pytest.mark.parametrize(
    "body",
    [
        b"<html>\x00binary</html>",
        b"\x7fELF\x02\x01\x01",
        b"MZ\x90\x00",
        b"PK\x03\x04rest",
        b"\x1f\x8b\x08rest",
        b"\xca\xfe\xba\xbe",
        b"\xcf\xfa\xed\xfe",
    ],
)
def test_binary_documents_are_rejected(tmp_path: Path, body: bytes) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(ContentValidationError):
        client.fetch_document(
            cik="0000320193",
            accession_number="0001140361-26-045775",
            primary_document="filing.htm",
            out_dir=tmp_path,
        )
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


def test_pdf_without_magic_is_rejected(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, content=b"<html>not a pdf</html>", headers={"Content-Type": "application/pdf"}
        )

    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(ContentValidationError, match="PDF"):
        client.fetch_document(
            cik="0000320193",
            accession_number="0001140361-26-045775",
            primary_document="filing.pdf",
            out_dir=tmp_path,
        )


def test_disallowed_media_content_type_is_rejected(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, content=b"<html>image</html>", headers={"Content-Type": "image/png"}
        )

    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(ContentValidationError, match="Content-Type"):
        client.fetch_document(
            cik="0000320193",
            accession_number="0001140361-26-045775",
            primary_document="filing.htm",
            out_dir=tmp_path,
        )


@pytest.mark.parametrize(
    "marker",
    [b"Request Rate Threshold Exceeded", b"Undeclared Automated Tool"],
)
def test_sec_automated_tool_error_pages_are_rejected(tmp_path: Path, marker: bytes) -> None:
    body = b"<html><body><h1>" + marker + b"</h1></body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(ContentValidationError):
        client.fetch_document(
            cik="0000320193",
            accession_number="0001140361-26-045775",
            primary_document="filing.htm",
            out_dir=tmp_path,
        )
    assert not list(tmp_path.rglob("*.htm"))
    assert not list(tmp_path.rglob("*.tmp.*"))


def test_document_size_cap_is_enforced(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=b"<html>" + b"x" * 2048 + b"</html>",
            headers={"Content-Type": "text/html", "Content-Length": "2048"},
        )

    client = make_client(httpx.MockTransport(handler), max_doc_bytes=64)
    with client, pytest.raises(ResponseTooLargeError):
        client.fetch_document(
            cik="0000320193",
            accession_number="0001140361-26-045775",
            primary_document="filing.htm",
            out_dir=tmp_path,
        )
    assert not list(tmp_path.rglob("*.tmp.*"))


def test_temp_file_is_cleaned_up_on_base_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b"<html>ok</html>"

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    def explode(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        del src, dst
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", explode)
    client = make_client(httpx.MockTransport(handler))
    with client, pytest.raises(KeyboardInterrupt):
        client.fetch_document(
            cik="0000320193",
            accession_number="0001140361-26-045775",
            primary_document="filing.htm",
            out_dir=tmp_path,
        )
    assert not list(tmp_path.rglob("*.tmp.*"))
    assert not list(tmp_path.rglob("filing.htm"))
