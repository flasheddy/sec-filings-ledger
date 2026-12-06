"""Command-line boundary for the SEC filings ledger."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NoReturn, Protocol

import httpx

from sec_filings_ledger import __version__
from sec_filings_ledger.config import (
    ConfigError,
    normalize_cik,
    parse_forms,
    parse_since,
    parse_watchlist,
    resolve_user_agent,
)
from sec_filings_ledger.exit_codes import EXIT_EX_USAGE, EXIT_SUCCESS
from sec_filings_ledger.pipeline import (
    ExportOptions,
    Reporter,
    SyncOptions,
    UsageError,
    run_export,
    run_sync,
)


class _ConsoleReporter:
    def info(self, message: str) -> None:
        print(message)

    def warning(self, message: str) -> None:
        print(f"warning: {message}", file=sys.stderr)

    def error(self, message: str) -> None:
        print(f"error: {message}", file=sys.stderr)


class _UsageArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"error: {message}\n")
        raise SystemExit(EXIT_EX_USAGE)


class _SubparserFactory(Protocol):
    def add_parser(
        self,
        name: str,
        *,
        help: str | None = None,
        description: str | None = None,
    ) -> argparse.ArgumentParser: ...


def _bounded_int(name: str, minimum: int, maximum: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{name} must be an integer") from exc
        if not minimum <= value <= maximum:
            raise argparse.ArgumentTypeError(f"{name} must be in {minimum}..{maximum}, got {value}")
        return value

    return parse


def _bounded_float(
    name: str, minimum: float, maximum: float, *, inclusive: bool
) -> Callable[[str], float]:
    def parse(raw: str) -> float:
        try:
            value = float(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{name} must be a number") from exc
        lower_ok = value >= minimum if inclusive else value > minimum
        if not lower_ok or value > maximum:
            bracket = "[" if inclusive else "("
            raise argparse.ArgumentTypeError(
                f"{name} must be in {bracket}{minimum}, {maximum}], got {value}"
            )
        return value

    return parse


def _cik_arg(raw: str) -> str:
    try:
        return normalize_cik(raw)
    except ConfigError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _since_arg(raw: str) -> str:
    try:
        parsed = parse_since(raw)
    except ConfigError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if parsed is None:
        raise argparse.ArgumentTypeError("--since requires a date")
    return parsed


def _forms_arg(raw: str) -> tuple[str, ...]:
    return parse_forms(raw)


def _add_common_watchlist_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cik",
        action="append",
        default=None,
        type=_cik_arg,
        metavar="CIK",
        help="CIK to sync (repeatable; 1-10 digits)",
    )
    parser.add_argument(
        "--watchlist",
        type=Path,
        metavar="PATH",
        help="UTF-8 file with one CIK per line",
    )
    parser.add_argument(
        "--forms",
        type=_forms_arg,
        default=(),
        metavar="CSV",
        help="comma-separated form filter, e.g. 10-K,10-Q,8-K",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("out"),
        metavar="PATH",
        help="output directory (default: out)",
    )


def _add_sync_parser(subparsers: _SubparserFactory) -> None:
    sync = subparsers.add_parser(
        "sync",
        help="sync watchlist CIKs from EDGAR",
        description="Sync watchlist CIKs from EDGAR into <out-dir>/ledger.sqlite.",
    )
    _add_common_watchlist_arguments(sync)
    sync.add_argument(
        "--user-agent",
        metavar="STR",
        help="SEC User-Agent; defaults to SEC_USER_AGENT or .env",
    )
    sync.add_argument(
        "--since",
        type=_since_arg,
        metavar="YYYY-MM-DD",
        help="inclusive filing_date lower bound",
    )
    sync.add_argument(
        "--max-filings-per-cik",
        type=_bounded_int("--max-filings-per-cik", 1, 1000),
        default=100,
        metavar="INT",
        help="maximum recent filings per CIK (default: 100)",
    )
    sync.add_argument(
        "--fetch-docs",
        action="store_true",
        help="download eligible primary filing documents",
    )
    sync.add_argument(
        "--max-doc-bytes",
        type=_bounded_int("--max-doc-bytes", 1, 50 * 1024 * 1024),
        default=20 * 1024 * 1024,
        metavar="INT",
        help="per-document byte cap (default: 20971520)",
    )
    sync.add_argument(
        "--max-docs-per-run",
        type=_bounded_int("--max-docs-per-run", 1, 500),
        default=25,
        metavar="INT",
        help="global document download cap per run (default: 25)",
    )
    sync.add_argument(
        "--rate-limit",
        type=_bounded_float("--rate-limit", 0.0, 8.0, inclusive=False),
        default=5.0,
        metavar="FLOAT",
        help="requests per second in (0.0, 8.0] (default: 5.0)",
    )
    sync.add_argument(
        "--timeout",
        type=_bounded_float("--timeout", 0.0, 120.0, inclusive=False),
        default=20.0,
        metavar="FLOAT",
        help="per-request timeout seconds in (0.0, 120.0] (default: 20.0)",
    )
    sync.add_argument(
        "--max-retries",
        type=_bounded_int("--max-retries", 0, 5),
        default=3,
        metavar="INT",
        help="retry count for transient failures (default: 3)",
    )
    sync.add_argument(
        "--export",
        choices=("none", "csv", "parquet", "both"),
        default="both",
        help="export mode after sync (default: both)",
    )
    sync.add_argument(
        "--changed-only",
        action="store_true",
        help="export changes.* for this run instead of documents.*",
    )


def _add_export_parser(subparsers: _SubparserFactory) -> None:
    export = subparsers.add_parser(
        "export",
        help="export datasets offline from an existing ledger",
        description="Export datasets from <out-dir>/ledger.sqlite without network access.",
    )
    export.add_argument(
        "--out-dir",
        type=Path,
        default=Path("out"),
        metavar="PATH",
        help="directory containing ledger.sqlite (default: out)",
    )
    export.add_argument(
        "--format",
        choices=("csv", "parquet", "both"),
        default="both",
        help="export format (default: both)",
    )
    export.add_argument(
        "--changed-only",
        action="store_true",
        help="emit changes.* instead of documents.*",
    )
    export.add_argument(
        "--run-id",
        metavar="STR",
        help="run id for changes export (default: latest run)",
    )
    export.add_argument(
        "--cik",
        action="append",
        default=None,
        type=_cik_arg,
        metavar="CIK",
        help="optional CIK filter (repeatable)",
    )
    export.add_argument(
        "--forms",
        type=_forms_arg,
        default=(),
        metavar="CSV",
        help="optional comma-separated form filter",
    )


def _build_parser() -> _UsageArgumentParser:
    parser = _UsageArgumentParser(
        prog="sec-filings-ledger",
        description="Track SEC EDGAR filings in a local SQLite ledger.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"sec-filings-ledger {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_sync_parser(subparsers)
    _add_export_parser(subparsers)
    return parser


def _collect_ciks(cli_ciks: Sequence[str] | None, watchlist: Path | None) -> tuple[str, ...]:
    collected: list[str] = list(cli_ciks or [])
    if watchlist is not None:
        collected.extend(parse_watchlist(watchlist))
    return tuple(dict.fromkeys(collected))


def _run_sync_command(
    args: argparse.Namespace,
    transport: httpx.BaseTransport | None,
    report: Reporter,
) -> int:
    try:
        ciks = _collect_ciks(args.cik, args.watchlist)
        if not ciks:
            print("error: at least one --cik or --watchlist is required", file=sys.stderr)
            return EXIT_EX_USAGE
        user_agent = resolve_user_agent(args.user_agent)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_EX_USAGE

    options = SyncOptions(
        ciks=ciks,
        out_dir=args.out_dir,
        user_agent=user_agent,
        forms=tuple(args.forms),
        since=args.since,
        max_filings_per_cik=args.max_filings_per_cik,
        fetch_docs=args.fetch_docs,
        max_doc_bytes=args.max_doc_bytes,
        max_docs_per_run=args.max_docs_per_run,
        rate_limit=args.rate_limit,
        timeout=args.timeout,
        max_retries=args.max_retries,
        export_mode=args.export,
        changed_only=args.changed_only,
    )
    return run_sync(options, transport=transport, report=report)


def _run_export_command(args: argparse.Namespace, report: Reporter) -> int:
    options = ExportOptions(
        out_dir=args.out_dir,
        format=args.format,
        changed_only=args.changed_only,
        run_id=args.run_id,
        ciks=tuple(args.cik or ()),
        forms=tuple(args.forms),
    )
    return run_export(options, report=report)


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Run the CLI and return a canonical exit code."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()
    if not raw_args:
        parser.print_help()
        return EXIT_SUCCESS
    try:
        args = parser.parse_args(raw_args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_EX_USAGE
    report = _ConsoleReporter()
    try:
        if args.command == "sync":
            return _run_sync_command(args, transport, report)
        if args.command == "export":
            return _run_export_command(args, report)
    except UsageError as exc:
        report.error(str(exc))
        return EXIT_EX_USAGE
    return EXIT_EX_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
