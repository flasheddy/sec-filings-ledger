# sec-filings-ledger

[![CI](https://github.com/flasheddy/sec-filings-ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/flasheddy/sec-filings-ledger/actions/workflows/ci.yml)

A standalone, synchronous Python CLI that tracks SEC EDGAR filings for a watchlist of CIKs, stores state in a local SQLite ledger, optionally downloads bounded primary filing documents, and exports deterministic CSV and Parquet snapshots (`documents.*`) or per-run deltas (`changes.*`). It uses only the public `https://data.sec.gov/submissions/CIK##########.json` submissions endpoint, enforces fail-closed EDGAR compliance, and keeps the entire test suite offline with sanitized fixtures.

```mermaid
flowchart TD
    A[Watchlist CIKs] --> B[EDGAR submissions]
    B --> C[Validate JSON]
    C --> D[(SQLite ledger)]
    C --> G[Optional primary docs]
    G --> D
    D --> E[documents.csv / parquet]
    D --> F[changes.csv / parquet]
```

## Prerequisites

- Python `>=3.12`
- [`uv`](https://docs.astral.sh/uv/) package manager
- [`just`](https://github.com/casey/just) command runner
- [`gitleaks`](https://github.com/gitleaks/gitleaks) for the secret-scan gate

## Quickstart

```bash
# Clone and install pinned public PyPI dependencies
git clone https://github.com/flasheddy/sec-filings-ledger.git
cd sec-filings-ledger
uv sync --frozen

# Configure the SEC-required contact User-Agent
cp .env.example .env
$EDITOR .env

# Sync one CIK and export both formats
uv run sec-filings-ledger sync --cik 320193 --max-filings-per-cik 5

# Run the offline verification gate
just check
```

`SEC_USER_AGENT` must contain printable ASCII, at least two whitespace-separated tokens, and an email contact such as `sec-filings-ledger/0.1 you@example.com`. Precedence is `--user-agent`, then the process environment, then `.env` in the current directory. The `export` subcommand never requires a User-Agent or network access.

## CLI Usage

### Sync a watchlist

```bash
uv run sec-filings-ledger sync \
  --watchlist watchlist.txt \
  --forms 10-K,10-Q,8-K \
  --since 2025-01-01 \
  --max-filings-per-cik 5 \
  --out-dir out
```

Representative output:

```text
run 20261128T104015Z-58653a80: 1/1 CIKs synced, 5 filings seen, 5 added, 0 updated, 0 docs fetched, 0 errors
exported: out/documents.csv, out/documents.parquet
```

### Download primary documents

```bash
uv run sec-filings-ledger sync --cik 320193 --fetch-docs --max-docs-per-run 10
```

Documents are written atomically under `out/docs/<cik>/<accession_number>/<basename>`. Each filing tracks up to three attempts, `--max-docs-per-run` is a global cap per run, and unsuccessful downloads are isolated in `run_errors` without stopping the batch.

### Export offline

```bash
# Full snapshot from an existing ledger
uv run sec-filings-ledger export --out-dir out --format both

# This run's deltas
uv run sec-filings-ledger export --out-dir out --changed-only --run-id 20261128T104015Z-58653a80

# Filter rows
uv run sec-filings-ledger export --out-dir out --cik 320193 --forms 8-K
```

Representative output:

```text
exported: out/documents.csv, out/documents.parquet
```

### Bounded live preview

```bash
just preview 0000320193
```

The recipe performs a bounded single-CIK sync with five filings and up to three primary documents. Live network runs require operator approval and a valid `SEC_USER_AGENT`.

## Exit Codes

The five-code contract is defined in `src/sec_filings_ledger/exit_codes.py`. Mixed-failure precedence is `64 > 69 > 1 > 3 > 0`.

| Code | Constant | Meaning |
| :--- | :--- | :--- |
| `0` | `EXIT_SUCCESS` | Run produced rows, or a delta/full run completed against a non-empty ledger, or partial per-item errors were logged while at least one CIK succeeded. |
| `1` | `EXIT_SCHEMA_ERROR` | Existing ledger failed `PRAGMA user_version = 1`, or all CIKs failed strict schema validation with no transport failures. |
| `3` | `EXIT_EMPTY_BATCH` | Full sync or full export completed without fatal errors but the result set has zero rows. Zero-row `documents.*` files are still written when exports are enabled. |
| `64` | `EXIT_EX_USAGE` | Invalid flags, invalid CIK or bounds, malformed watchlist, missing/invalid `SEC_USER_AGENT`, missing ledger, or unknown `--run-id`. Checked before filesystem or network side effects. |
| `69` | `EXIT_UNAVAILABLE` | Transport/HTTP/rate-limit failure prevented every CIK from syncing, or a fatal SQLite/filesystem error occurred. |

`--changed-only` always exits `0` when it can write a valid delta, including an empty one. A sync with zero new filings against a non-empty ledger also exits `0`; full exports still contain every ledger row.

## Output Files

| Path | Contents |
| :--- | :--- |
| `out/ledger.sqlite` | Versioned ledger with runs, entities, filings, changes, and errors. |
| `out/docs/<cik>/<accession>/` | Optional validated primary filing documents. |
| `out/documents.csv` | Full snapshot as UTF-8 CSV with `\n` endings. |
| `out/documents.parquet` | Full snapshot with an explicit Arrow schema. |
| `out/changes.csv` | Per-run delta when `--changed-only` is used. |
| `out/changes.parquet` | Per-run delta with an explicit Arrow schema. |

All files are committed through sibling temporary files and `os.replace()`, so interrupted runs never leave partial outputs. See [data_dictionary.md](data_dictionary.md) for every table, column, type, nullability rule, and export field.

## Compliance and Safety

- Every request uses `https` and is validated against `data.sec.gov` (submissions) or `www.sec.gov/Archives/edgar/data/` (documents).
- Redirects are disabled by default and followed manually for at most three allowlisted hops.
- Requests are paced at `--rate-limit` requests per second, capped at `8.0`; transient `429`/`5xx`/transport failures retry with `Retry-After` or exponential backoff.
- Submissions bodies are capped at 20 MiB, must be JSON objects, and are validated with strict Pydantic models.
- Documents are capped by `--max-doc-bytes`, checked against HTML/XML/TXT/PDF magic bytes and content types, and rejected if they match SEC automated-tool error pages.
- A failed CIK or document is recorded in `run_errors` and never stops the remaining batch.

## Development

```bash
just check          # ruff, basedpyright, gitleaks, pytest
just fmt            # format source
just test -k cli    # pass arguments to pytest
```

The suite is strictly offline: HTTP calls use `httpx.MockTransport`, and EDGAR responses live under `tests/fixtures/`. Fresh clones install from public PyPI with `uv sync --frozen`.

## Container

```bash
docker build -t sec-filings-ledger:latest .
docker run --rm sec-filings-ledger:latest --help
```

## License

MIT — see [LICENSE](LICENSE).
