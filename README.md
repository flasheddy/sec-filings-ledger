# sec-filings-ledger

[![CI](https://github.com/flasheddy/sec-filings-ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/flasheddy/sec-filings-ledger/actions/workflows/ci.yml)

A standalone, synchronous Python CLI that tracks SEC EDGAR filings for a watchlist of CIKs, stores state in a local SQLite ledger, optionally downloads bounded primary filing documents, and exports deterministic CSV and Parquet snapshots (`documents.*`) or per-run deltas (`changes.*`). It uses only the public `https://data.sec.gov/submissions/CIK##########.json` submissions endpoint, enforces fail-closed EDGAR compliance, and keeps the entire test suite offline with sanitized fixtures.

```mermaid
flowchart TD
    A[Watchlist CIKs] --> B[EDGAR submissions]
    B --> C[Validate JSON]
    C --> D[(SQLite ledger)]
    C --> G[Optional primary documents]
    G --> D
    D --> E[documents.csv / parquet]
    D --> F[changes.csv / parquet]
```

## Requirements

Python `>=3.13`, [`uv`](https://docs.astral.sh/uv/), [`just`](https://github.com/casey/just), [`gitleaks`](https://github.com/gitleaks/gitleaks), and [`rumdl`](https://github.com/rvben/rumdl) for the optional host-only Markdown check. Docker is optional.

## Quickstart

```bash
git clone https://github.com/flasheddy/sec-filings-ledger.git
cd sec-filings-ledger
uv sync --frozen

# Replace the .env.example sample contact before running sync
cp .env.example .env
$EDITOR .env

uv run sec-filings-ledger sync --cik 320193 --max-filings-per-cik 5
just check
```

`SEC_USER_AGENT` must contain printable ASCII, at least two whitespace-separated tokens, and an email contact such as `sec-filings-ledger/0.1 ops@acme.example`. The unedited `.env.example` contact (`you@example.com`) is rejected. Precedence is `--user-agent`, then the process environment, then `.env` in the current directory. The `export` subcommand never requires a User-Agent or network access.

## CLI Usage

### Sync a watchlist

```bash
uv run sec-filings-ledger sync \
  --watchlist watchlist.txt \
  --forms 10-K,10-Q,8-K \
  --since 2025-01-01 \
  --out-dir out
```

```text
run 20261128T104015Z-58653a80: 1/1 CIKs synced, 5 filings seen, 5 added, 0 updated, 0 docs fetched, 0 errors
exported: out/documents.csv, out/documents.parquet
```

Add `--fetch-docs` to download bounded primary documents under `out/docs/<cik>/<accession>/<basename>`. Downloads are validated, capped, and isolated per filing; see [the spec](docs/specs/sec-filings-ledger-v1.md) for retry and attempt rules.

### Export offline

```bash
# Full snapshot from an existing ledger
uv run sec-filings-ledger export --out-dir out --format both

# This run's deltas
uv run sec-filings-ledger export --out-dir out --changed-only --run-id 20261128T104015Z-58653a80
```

```text
exported: out/documents.csv, out/documents.parquet
```

## Exit Codes

The five-code contract lives in `src/sec_filings_ledger/exit_codes.py`. Mixed-failure precedence is `64 > 1 > 69 > 3 > 0`; a bare invocation exits `0`.

| Code | Constant | Meaning |
| :--- | :--- | :--- |
| `0` | `EXIT_SUCCESS` | Rows produced, or a delta completed (including zero rows). |
| `1` | `EXIT_SCHEMA_ERROR` | Ledger schema mismatch, or no CIK synced because of schema validation; wins over `69`. |
| `3` | `EXIT_EMPTY_BATCH` | Full run or export completed with zero total rows. |
| `64` | `EXIT_EX_USAGE` | Invalid flags/config, missing ledger, or unknown `--run-id`. |
| `69` | `EXIT_UNAVAILABLE` | Every CIK failed transport, or a fatal SQLite/filesystem error. |

`--changed-only` always exits `0` when it can write a valid delta, including an empty one. A sync with zero new filings against a non-empty ledger also exits `0`; full exports still contain every ledger row.

## Output Files

```text
out/
├── ledger.sqlite
├── documents.csv / documents.parquet
├── changes.csv / changes.parquet
└── docs/<cik>/<accession>/<basename>
```

All files are committed through sibling temporary files and atomic replaces, so interrupted runs never leave partial outputs. See [data_dictionary.md](data_dictionary.md) for every table, column, type, nullability rule, and export field.

## Development

```bash
just check          # lock, ruff, basedpyright, gitleaks, pytest
just lint-md        # optional host-only Markdown check
```

The suite is strictly offline: HTTP calls use `httpx.MockTransport`, and EDGAR responses live under `tests/fixtures/`. It contains 220+ offline tests and no live SEC calls. `just preview` runs a bounded live sync and requires operator approval.

## Container

```bash
docker build -t sec-filings-ledger:latest .
docker run --rm sec-filings-ledger:latest --help
docker run --rm --read-only --tmpfs /tmp -v "$PWD/out:/app/out" \
  sec-filings-ledger:latest sync --cik 320193
```

The image runs as non-root `appuser` and exposes `/app/.venv/bin` on `PATH`. Mount a writable volume at `/app/out`; the host directory must be writable by the container user.

## License

MIT — see [LICENSE](LICENSE).
