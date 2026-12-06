"""Unit tests for the vendored stdlib boundary primitives."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from sec_filings_ledger import boundary
from sec_filings_ledger.boundary import (
    BoundaryError,
    atomic_write_bytes,
    atomic_write_text,
    is_dotenv_example_placeholder,
    load_dotenv,
    normalize_host,
    validate_https_url,
)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("example.com", "example.com"),
        ("EXAMPLE.COM.", "example.com"),
        ("münich.example", "xn--mnich-kva.example"),
        ("münich.рф", "xn--mnich-kva.xn--p1ai"),
        ("8.8.8.8", "8.8.8.8"),
        ("2001:4860:4860::8888", "2001:4860:4860::8888"),
    ],
)
def test_normalize_host_accepts_public_hosts(host: str, expected: str) -> None:
    assert normalize_host(host) == expected


@pytest.mark.parametrize(
    "host",
    [
        "",
        "localhost",
        "app.localhost",
        "10.0.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "0.0.0.0",
        "127.1",
        "2130706433",
        "bad_host.example",
        "-bad.example",
        f"{'a' * 64}.example",
    ],
)
def test_normalize_host_rejects_unsafe_or_invalid_hosts(host: str) -> None:
    with pytest.raises(BoundaryError):
        normalize_host(host)


@pytest.mark.parametrize(
    "host",
    ["intranet", "metadata", "example", "foo.local", "foo.internal", "service.home.arpa"],
)
def test_normalize_host_rejects_single_label_and_private_suffix_hosts(host: str) -> None:
    with pytest.raises(BoundaryError):
        normalize_host(host)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("::1", "::1"),
    ],
)
def test_normalize_host_can_allow_private_hosts(host: str, expected: str) -> None:
    assert normalize_host(host, reject_private=False) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://Example.COM:443/path?q=1#frag", "example.com"),
        ("https://münich.example/item", "xn--mnich-kva.example"),
        ("https://münich.рф/item", "xn--mnich-kva.xn--p1ai"),
        ("https://8.8.8.8", "8.8.8.8"),
        ("https://[2001:4860:4860::8888]:443/", "2001:4860:4860::8888"),
    ],
)
def test_validate_https_url_accepts_public_https(url: str, expected: str) -> None:
    assert validate_https_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "ftp://example.com",
        "https://user:pass@example.com",
        "https://user@example.com",
        "https://example.com:bad",
        "https://example.com:0",
        "https://example.com:70000",
        "https:///path",
        "https://127.0.0.1",
        "https://[::ffff:127.0.0.1]/",
        "https://localhost",
        "https://",
        "not a url",
    ],
)
def test_validate_https_url_rejects_unsafe_urls(url: str) -> None:
    with pytest.raises(BoundaryError):
        validate_https_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://intranet/",
        "https://metadata/",
        "https://foo.local/",
        "https://foo.internal/",
        "https://service.home.arpa/",
    ],
)
def test_validate_https_url_rejects_private_suffix_urls(url: str) -> None:
    with pytest.raises(BoundaryError):
        validate_https_url(url)


@pytest.mark.parametrize(
    ("url", "allowed", "expected"),
    [
        ("https://Example.com/item", {"example.com"}, "example.com"),
        ("https://münich.example", {"xn--mnich-kva.example"}, "xn--mnich-kva.example"),
    ],
)
def test_validate_https_url_enforces_allowlist(url: str, allowed: set[str], expected: str) -> None:
    assert validate_https_url(url, allowed_hosts=allowed) == expected


@pytest.mark.parametrize("allowed", [{"other.example"}, set[str]()])
def test_validate_https_url_rejects_non_allowlisted_host(allowed: set[str]) -> None:
    with pytest.raises(BoundaryError, match="allowlisted"):
        validate_https_url("https://example.com/item", allowed_hosts=allowed)


def test_load_dotenv_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_dotenv(tmp_path / "missing.env") == {}


def test_load_dotenv_handles_bom_export_quotes_and_comments(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "\ufeff# comment\n"
        'export API_KEY="secret value"\n'
        "PLAIN=value # trailing comment\n"
        "HASH=abc#def\n"
        "SINGLE='one # two'\n"
        'QUOTED="closed" # allowed comment\n'
        "EMPTY=\n"
        "1INVALID=skip\n"
        "NO_EQUALS\n",
        encoding="utf-8",
    )
    assert load_dotenv(dotenv) == {
        "API_KEY": "secret value",
        "PLAIN": "value",
        "HASH": "abc#def",
        "SINGLE": "one # two",
        "QUOTED": "closed",
        "EMPTY": "",
    }


@pytest.mark.parametrize(
    "line",
    ['KEY="unclosed', "KEY='unclosed", 'KEY="value" junk'],
)
def test_load_dotenv_rejects_bad_quotes(tmp_path: Path, line: str) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(line + "\n", encoding="utf-8")
    with pytest.raises(BoundaryError):
        load_dotenv(dotenv)


@pytest.mark.parametrize(
    "value",
    [
        "your_api_key_here",
        "<sample company domain>",
        "${MISSING_VARIABLE}",
        "you@example.com",
        "changeme",
        "todo",
    ],
)
def test_load_dotenv_rejects_sample_placeholders(tmp_path: Path, value: str) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"API_KEY={value}\n", encoding="utf-8")
    with pytest.raises(BoundaryError, match="placeholder"):
        load_dotenv(dotenv)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "real-value-123",
        "https://api.example.org/v1",
        "name@corp.example",
        "ops@example.com",
        "sec-filings-ledger/0.1 <ops@example.com>",
    ],
)
def test_is_dotenv_example_placeholder_accepts_real_values(value: str) -> None:
    assert is_dotenv_example_placeholder(value) is False


def test_read_dotenv_text_returns_none_for_missing_file(tmp_path: Path) -> None:
    assert boundary._read_dotenv_text(tmp_path / "missing.env") is None


def test_read_dotenv_text_rejects_undecodable_file(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_bytes(b"\xffKEY=value\n")
    with pytest.raises(BoundaryError, match="cannot read"):
        boundary._read_dotenv_text(dotenv)


@pytest.mark.parametrize("line", ["", "   ", "# comment", "NO_EQUALS", "1INVALID=skip"])
def test_parse_dotenv_line_skips_blank_comment_and_malformed(line: str, tmp_path: Path) -> None:
    assert boundary._parse_dotenv_line(line, tmp_path / ".env") is None


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("PLAIN=value", ("PLAIN", "value")),
        ("export API_KEY='secret value'", ("API_KEY", "secret value")),
        ("HASH=abc#def", ("HASH", "abc#def")),
        ("TRAILING=value # comment", ("TRAILING", "value")),
        ('QUOTED="closed" # comment', ("QUOTED", "closed")),
    ],
)
def test_parse_dotenv_line_parses_assignments(
    line: str, expected: tuple[str, str], tmp_path: Path
) -> None:
    assert boundary._parse_dotenv_line(line, tmp_path / ".env") == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("plain", "plain"),
        ("value # comment", "value"),
        ("'one # two'", "one # two"),
        ('"closed" # comment', "closed"),
    ],
)
def test_parse_dotenv_value_strips_quotes_and_comments(
    value: str, expected: str, tmp_path: Path
) -> None:
    assert boundary._parse_dotenv_value(value, path=tmp_path / ".env", key="KEY") == expected


@pytest.mark.parametrize("value", ['"unclosed', "'unclosed", '"closed" junk'])
def test_parse_dotenv_value_rejects_bad_quotes(value: str, tmp_path: Path) -> None:
    with pytest.raises(BoundaryError):
        boundary._parse_dotenv_value(value, path=tmp_path / ".env", key="KEY")


def test_strip_inline_comment_only_cuts_whitespace_prefixed_hash() -> None:
    assert boundary._strip_inline_comment("value # comment") == "value"
    assert boundary._strip_inline_comment("abc#def") == "abc#def"


def test_require_temporary_path_returns_initialized_path(tmp_path: Path) -> None:
    candidate = tmp_path / "candidate.tmp"
    assert boundary._require_temporary_path(candidate) is candidate


def test_require_temporary_path_rejects_uninitialized_path() -> None:
    with pytest.raises(RuntimeError, match="temporary file path"):
        boundary._require_temporary_path(None)


def test_atomic_write_text_creates_parent_directories(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "report.txt"
    assert atomic_write_text(target, "hello\n") == target
    assert target.read_text(encoding="utf-8") == "hello\n"


def test_atomic_write_bytes_writes_exact_payload(tmp_path: Path) -> None:
    target = tmp_path / "payload.bin"
    assert atomic_write_bytes(target, b"\x00\xff\x10") == target
    assert target.read_bytes() == b"\x00\xff\x10"


def test_atomic_write_overwrites_and_leaves_no_temp_files(tmp_path: Path) -> None:
    target = tmp_path / "report.txt"
    target.write_text("old", encoding="utf-8")
    atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "new"
    assert [path.name for path in tmp_path.iterdir()] == [target.name]


def test_atomic_write_cleans_temp_on_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "report.txt"
    target.write_text("old", encoding="utf-8")

    def fail_replace(_source: os.PathLike[str] | str, _destination: os.PathLike[str] | str) -> None:
        raise OSError("injected replace failure")

    monkeypatch.setattr(boundary.os, "replace", fail_replace)
    with pytest.raises(OSError, match="injected"):
        atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert [path.name for path in tmp_path.iterdir()] == [target.name]


def test_atomic_write_cleans_temp_on_base_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "report.txt"

    def interrupt_replace(
        _source: os.PathLike[str] | str, _destination: os.PathLike[str] | str
    ) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(boundary.os, "replace", interrupt_replace)
    with pytest.raises(KeyboardInterrupt):
        atomic_write_text(target, "new")
    assert list(tmp_path.iterdir()) == []
