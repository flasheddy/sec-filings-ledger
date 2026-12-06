"""Synchronous EDGAR client with compliance pacing and boundary validation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Literal, cast
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from sec_filings_ledger.boundary import BoundaryError, validate_https_url
from sec_filings_ledger.schemas import (
    build_archive_url,
    document_local_path,
    validate_primary_document,
)

SUBMISSIONS_HOST = "data.sec.gov"
DOCUMENT_HOST = "www.sec.gov"
ARCHIVE_PREFIX = "/Archives/edgar/data/"
SUBMISSIONS_MAX_BYTES = 20 * 1024 * 1024
DOCUMENT_MAX_BYTES = 20 * 1024 * 1024
MAX_REDIRECTS = 3
MAX_RETRY_AFTER_SECONDS = 60.0
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
BINARY_MAGIC_PREFIXES = (
    b"\x7fELF",
    b"MZ",
    b"PK\x03\x04",
    b"\x1f\x8b",
    b"\xca\xfe\xba\xbe",
    b"\xcf\xfa\xed\xfe",
)
DISALLOWED_MEDIA_PREFIXES = (
    "image/",
    "audio/",
    "video/",
    "application/zip",
    "application/x-executable",
)
SEC_ERROR_MARKERS = (
    b"request rate threshold exceeded",
    b"undeclared automated tool",
)
CIK_INPUT_RE = re.compile(r"^[0-9]{1,10}$")
SNIFF_BYTES = 4096
ChunkHandler = Callable[[bytes], None]


def _normalize_client_cik(cik: str) -> str:
    if not CIK_INPUT_RE.fullmatch(cik) or int(cik) == 0:
        raise ValueError(f"invalid CIK: {cik!r}")
    return cik.zfill(10)


class EdgarError(Exception):
    """Base class for EDGAR client failures."""


class UrlNotAllowedError(EdgarError):
    """Raised when a URL violates the strict EDGAR allowlist."""


class RedirectError(EdgarError):
    """Raised when redirect hops exceed the allowlisted maximum."""


class ResponseTooLargeError(EdgarError):
    """Raised when a bounded response exceeds its byte cap."""


class ContentValidationError(EdgarError):
    """Raised when response content fails boundary validation."""


class HttpStatusError(EdgarError):
    """Raised for non-retryable or exhausted HTTP status responses."""

    def __init__(self, status_code: int, url: str) -> None:
        super().__init__(f"HTTP {status_code} for {url}")
        self.status_code = status_code
        self.url = url


class TransportFailure(EdgarError):
    """Raised when transient transport failures exhaust the retry budget."""


@dataclass(frozen=True)
class DocumentResult:
    path: Path
    sha256: str
    size: int


class _DocumentCapture:
    """Mutable document state reset for every successful response attempt."""

    def __init__(self, handle: BinaryIO) -> None:
        self._handle = handle
        self.digest = hashlib.sha256()
        self.size = 0
        self.head = bytearray()

    def reset(self) -> None:
        self._handle.seek(0)
        self._handle.truncate(0)
        self.digest = hashlib.sha256()
        self.size = 0
        self.head.clear()

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if len(self.head) < SNIFF_BYTES:
            self.head.extend(chunk[: SNIFF_BYTES - len(self.head)])
        self.digest.update(chunk)
        self._handle.write(chunk)


def _reject_path_traversal(path: str) -> None:
    if "\\" in path or ".." in path.split("/"):
        raise UrlNotAllowedError("URL paths must not traverse directories")


def _parse_https_url(url: str) -> tuple[httpx.URL, str]:
    try:
        host = validate_https_url(url)
    except BoundaryError as exc:
        raise UrlNotAllowedError(str(exc)) from exc
    try:
        raw_path = unquote(urlsplit(url).path)
    except ValueError as exc:
        raise UrlNotAllowedError(f"invalid URL: {url}") from exc
    _reject_path_traversal(raw_path)
    try:
        parsed = httpx.URL(url)
        port = parsed.port
    except (httpx.InvalidURL, ValueError) as exc:
        raise UrlNotAllowedError(f"invalid URL: {url}") from exc
    if parsed.scheme != "https":
        raise UrlNotAllowedError("only https URLs are allowed")
    if parsed.userinfo:
        raise UrlNotAllowedError("URLs must not embed userinfo")
    if parsed.fragment:
        raise UrlNotAllowedError("URLs must not contain fragments")
    if port not in (None, 443):
        raise UrlNotAllowedError("only the default https port is allowed")
    return parsed, host


def _decoded_path(parsed: httpx.URL) -> str:
    path = unquote(parsed.path)
    _reject_path_traversal(path)
    return path


def _validate_submissions_url(host: str, path: str) -> None:
    if host != SUBMISSIONS_HOST:
        raise UrlNotAllowedError(f"submissions host must be {SUBMISSIONS_HOST}")
    if not re.fullmatch(r"/submissions/CIK[0-9]{10}\.json", path):
        raise UrlNotAllowedError("submissions URL must target a CIK submissions JSON file")


def _validate_document_url(host: str, path: str) -> None:
    if host != DOCUMENT_HOST:
        raise UrlNotAllowedError(f"document host must be {DOCUMENT_HOST}")
    if not path.startswith(ARCHIVE_PREFIX):
        raise UrlNotAllowedError("document URL must be under the EDGAR archive path")


_URL_VALIDATORS: dict[str, Callable[[str, str], None]] = {
    "submissions": _validate_submissions_url,
    "document": _validate_document_url,
}


def validate_url(url: str, *, kind: Literal["submissions", "document"]) -> str:
    """Validate one EDGAR URL against scheme, host, port, and path rules."""
    parsed, host = _parse_https_url(url)
    path = _decoded_path(parsed)
    try:
        validator = _URL_VALIDATORS[kind]
    except KeyError:
        raise UrlNotAllowedError(f"unsupported URL kind: {kind}") from None
    validator(host, path)
    return url


class RateLimiter:
    """Monotonic-clock minimum-interval pacer."""

    def __init__(
        self,
        rate_limit: float,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if not 0.0 < rate_limit <= 8.0:
            raise ValueError("rate_limit must be in (0.0, 8.0]")
        self.interval = 1.0 / rate_limit
        self._clock = time.monotonic if clock is None else clock
        self._sleep = time.sleep if sleep is None else sleep
        self._last: float | None = None

    def wait(self) -> None:
        now = self._clock()
        if self._last is not None:
            delay = self.interval - (now - self._last)
            if delay > 0:
                self._sleep(delay)
                now = self._clock()
        self._last = now


class EdgarClient:
    """Synchronous, allowlisted, rate-limited EDGAR HTTP client."""

    def __init__(
        self,
        user_agent: str,
        *,
        rate_limit: float = 5.0,
        timeout: float = 20.0,
        max_retries: int = 3,
        max_doc_bytes: int = DOCUMENT_MAX_BYTES,
        max_submissions_bytes: int = SUBMISSIONS_MAX_BYTES,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        clock = time.monotonic if clock is None else clock
        sleep = time.sleep if sleep is None else sleep
        self._limiter = RateLimiter(rate_limit, clock=clock, sleep=sleep)
        self._sleep = sleep
        self._max_retries = max_retries
        self._max_doc_bytes = max_doc_bytes
        self._max_submissions_bytes = max_submissions_bytes
        self._client = httpx.Client(
            headers={
                "User-Agent": user_agent,
                "Accept-Encoding": "gzip, deflate",
            },
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
            trust_env=False,
        )

    def __enter__(self) -> EdgarClient:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def fetch_submissions(self, cik: str) -> dict[str, Any]:
        """Fetch and parse one CIK submissions JSON document."""
        cik = _normalize_client_cik(cik)
        url = f"https://{SUBMISSIONS_HOST}/submissions/CIK{cik}.json"
        body, headers = self._get_bytes(
            url,
            kind="submissions",
            max_bytes=self._max_submissions_bytes,
            accept="application/json",
        )
        content_type = headers.get("content-type", "")
        if not any(
            token in content_type.lower() for token in ("application/json", "text/json", "+json")
        ):
            raise ContentValidationError(
                f"submissions Content-Type must indicate JSON, got {content_type!r}"
            )
        stripped = body.lstrip()
        if not stripped.startswith(b"{"):
            raise ContentValidationError("submissions body must be a JSON object")
        try:
            payload: Any = json.loads(stripped)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ContentValidationError("submissions body is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ContentValidationError("submissions body must be a JSON object")
        return cast(dict[str, Any], payload)

    def _redirect_target(
        self,
        response: httpx.Response,
        current_url: str,
        *,
        hop: int,
        kind: Literal["submissions", "document"],
    ) -> str | None:
        location = response.headers.get("location")
        if response.status_code not in REDIRECT_STATUSES or not location:
            return None
        if hop >= MAX_REDIRECTS:
            raise RedirectError("too many redirects")
        target = urljoin(current_url, location)
        validate_url(target, kind=kind)
        return target

    def _status_allows_body(
        self,
        response: httpx.Response,
        current_url: str,
        *,
        attempt: int,
    ) -> bool:
        status = response.status_code
        if status in RETRYABLE_STATUSES:
            if attempt < self._max_retries:
                self._sleep(self._retry_delay(response, attempt))
                return False
            raise HttpStatusError(status, current_url)
        if status >= 400:
            raise HttpStatusError(status, current_url)
        return True

    def _handle_transport_error(
        self,
        exc: httpx.TransportError,
        current_url: str,
        *,
        attempt: int,
    ) -> None:
        if attempt < self._max_retries:
            self._sleep(self._retry_delay(None, attempt))
            return
        raise TransportFailure(f"transport failure after retries for {current_url}") from exc

    def _check_content_length(
        self,
        response: httpx.Response,
        *,
        max_bytes: int,
        message: str,
    ) -> None:
        declared = _declared_content_length(response)
        if declared is not None and declared > max_bytes:
            raise ResponseTooLargeError(message)

    def _stream_response(
        self,
        url: str,
        *,
        kind: Literal["submissions", "document"],
        max_bytes: int,
        accept: str,
        size_error: str,
        body_error: str,
        on_chunk: ChunkHandler,
        on_response: Callable[[], None] | None = None,
    ) -> httpx.Headers:
        """Stream one response while applying redirect, retry, and size policy."""
        current_url = url
        hop = 0
        while True:
            validate_url(current_url, kind=kind)
            redirect_target: str | None = None
            for attempt in range(self._max_retries + 1):
                self._limiter.wait()
                try:
                    request = self._client.build_request(
                        "GET", current_url, headers={"Accept": accept}
                    )
                    response = self._client.send(request, stream=True, follow_redirects=False)
                except httpx.TransportError as exc:
                    self._handle_transport_error(exc, current_url, attempt=attempt)
                    continue
                try:
                    redirect_target = self._redirect_target(
                        response, current_url, hop=hop, kind=kind
                    )
                    if redirect_target is not None:
                        current_url = redirect_target
                        hop += 1
                        break
                    if not self._status_allows_body(response, current_url, attempt=attempt):
                        continue
                    self._check_content_length(response, max_bytes=max_bytes, message=size_error)
                    if on_response is not None:
                        on_response()
                    _consume_body(
                        response,
                        max_bytes=max_bytes,
                        message=body_error,
                        on_chunk=on_chunk,
                    )
                    return response.headers
                except httpx.TransportError as exc:
                    self._handle_transport_error(exc, current_url, attempt=attempt)
                finally:
                    response.close()
            if redirect_target is None:
                raise AssertionError("unreachable request state")

    def _download_document(self, url: str, temp_path: Path) -> tuple[str, int, str, bytes]:
        """Stream one document into a temp file and return its metadata."""
        with temp_path.open("wb") as handle:
            capture = _DocumentCapture(handle)
            headers = self._stream_response(
                url,
                kind="document",
                max_bytes=self._max_doc_bytes,
                accept="*/*",
                size_error="document Content-Length exceeds the byte cap",
                body_error="document body exceeds the byte cap",
                on_chunk=capture.write,
                on_response=capture.reset,
            )
            handle.flush()
            os.fsync(handle.fileno())
        return (
            headers.get("content-type", ""),
            capture.size,
            capture.digest.hexdigest(),
            bytes(capture.head),
        )

    def fetch_document(
        self,
        *,
        cik: str,
        accession_number: str,
        primary_document: str,
        out_dir: Path,
    ) -> DocumentResult:
        """Download one bounded primary document atomically."""
        cik = _normalize_client_cik(cik)
        validate_primary_document(primary_document)
        url = build_archive_url(cik, accession_number, primary_document)
        destination = document_local_path(
            out_dir,
            cik=cik,
            accession_number=accession_number,
            primary_document=primary_document,
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path = destination.parent / f".{destination.name}.tmp.{uuid.uuid4().hex}"
        try:
            content_type, size, sha256, head = self._download_document(url, temp_path)
            validate_document_payload(
                head,
                content_type=content_type,
                filename=destination.name,
            )
            temp_path.replace(destination)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
        return DocumentResult(path=destination, sha256=sha256, size=size)

    def _get_bytes(
        self,
        url: str,
        *,
        kind: Literal["submissions", "document"],
        max_bytes: int,
        accept: str,
    ) -> tuple[bytes, httpx.Headers]:
        chunks: list[bytes] = []
        headers = self._stream_response(
            url,
            kind=kind,
            max_bytes=max_bytes,
            accept=accept,
            size_error="response Content-Length exceeds the byte cap",
            body_error="response body exceeds the byte cap",
            on_chunk=chunks.append,
            on_response=chunks.clear,
        )
        return b"".join(chunks), headers

    def _retry_delay(self, response: httpx.Response | None, attempt: int) -> float:
        if response is not None:
            retry_after = response.headers.get("retry-after")
            if retry_after is not None:
                try:
                    return min(max(float(retry_after), 0.0), MAX_RETRY_AFTER_SECONDS)
                except ValueError:
                    pass
        return min(float(2**attempt), MAX_RETRY_AFTER_SECONDS)


def _declared_content_length(response: httpx.Response) -> int | None:
    raw = response.headers.get("content-length")
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ContentValidationError("invalid Content-Length header") from exc


def _consume_body(
    response: httpx.Response,
    *,
    max_bytes: int,
    message: str,
    on_chunk: ChunkHandler,
) -> None:
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError(message)
        on_chunk(chunk)


def validate_document_payload(head: bytes, *, content_type: str, filename: str) -> None:
    """Validate the first bytes and media type of a primary filing document."""
    lower_type = content_type.lower()
    if any(lower_type.startswith(prefix) for prefix in DISALLOWED_MEDIA_PREFIXES):
        raise ContentValidationError(f"disallowed document Content-Type: {content_type!r}")
    is_pdf = filename.lower().endswith(".pdf") or "application/pdf" in lower_type
    if is_pdf:
        if not head.startswith(b"%PDF-"):
            raise ContentValidationError("PDF document must start with %PDF-")
        return
    if not head:
        raise ContentValidationError("document body is empty")
    if b"\x00" in head:
        raise ContentValidationError("text document contains NUL bytes")
    for magic in BINARY_MAGIC_PREFIXES:
        if head.startswith(magic):
            raise ContentValidationError("document starts with binary executable/archive magic")
    lowered = head.lower()
    for marker in SEC_ERROR_MARKERS:
        if marker in lowered:
            raise ContentValidationError("SEC automated-tool or rate-limit error page rejected")
