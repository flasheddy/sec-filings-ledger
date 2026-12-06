# Spec: `sec-filings-ledger` v1

**Status**: Final

## 1. Goal & Scope

Build a standalone, synchronous Python CLI that tracks SEC EDGAR filings for a watchlist of CIKs via the public `https://data.sec.gov/submissions/CIK##########.json` API, persists state in a local SQLite ledger under `out/`, optionally downloads bounded primary filing documents, and exports full snapshots (`documents.*`) or run deltas (`changes.*`) to CSV and Parquet.

### In Scope (v1)

- Watchlist ingestion from CLI `--cik` arguments and/or a newline-delimited `--watchlist` file.
- Fetching `filings.recent` only from `https://data.sec.gov/submissions/CIK{cik:010d}.json` (exactly one submissions JSON request per CIK).
- Fail-closed SEC EDGAR compliance: required `SEC_USER_AGENT` with contact info, polite client-side rate limiting, bounded retries with `Retry-After` support, and strict `https` host allowlisting.
- Local SQLite ledger (`out/ledger.sqlite`) with run metadata, entity metadata, canonical filings, immutable change log, and isolated per-item error log.
- Optional bounded primary document fetching (`--fetch-docs`) with streaming size caps, EDGAR format magic-byte/content validation, path-traversal protection, and atomic file writes.
- Deterministic CSV and Parquet exports: `documents.{csv,parquet}` (full snapshot) and `changes.{csv,parquet}` (`--changed-only`), with `sync` defaulting to `--export both` and standalone offline `export` requiring no network or `SEC_USER_AGENT`.
- Offline-only test suite with sanitized fixtures under `tests/fixtures/` and `httpx.MockTransport`.
- Repo cleanup: `.env.example`, `README.md`, `data_dictionary.md`, `pyproject.toml`, and `justfile` (`preview` and `run` recipes).

### Non-Goals (v1)

- Traversing historical archive pagination files under `filings.files` (`CIK##########-submissions-###.json`).
- HTML/XBRL content parsing or financial statement extraction.
- Full-firehose SEC daily index scraping.
- LLM summarization or enrichment.
- Authentication flows, proxies, or CAPTCHA handling.
- Excel output, web UI, or built-in schedulers.

## 2. Dependencies & Package Hygiene

- **Runtime (`project.dependencies`)**: `pydantic>=2.8.0`, `httpx>=0.28.0`, `pyarrow>=18.0.0`, plus stdlib (`sqlite3`, `argparse`, `csv`, `hashlib`, `urllib.parse`).
- **Dev (`dependency-groups.dev`)**: `basedpyright>=1.18.0`, `pytest>=8.3.0`, `ruff>=0.6.0`, `pyarrow-stubs>=18.0.0`.
- **Removals**: Drop `pytest-asyncio` and remove `asyncio_mode` / `asyncio_default_fixture_loop_scope` from `pyproject.toml`.
- **Installability**: Fresh clone remains installable via `uv sync --frozen` using public PyPI only.

## 3. CLI Surface & Exit Codes

### Subcommands

#### `sec-filings-ledger sync`

Syncs watchlist CIKs from EDGAR into `<out-dir>/ledger.sqlite` and optionally exports snapshots/deltas.

| Flag | Default | Validation / Behavior |
| :--- | :--- | :--- |
| `--cik <CIK>` | none (repeatable) | 1–10 ASCII digits, non-zero; normalized to 10-digit zero-padded string. At least one `--cik` or `--watchlist` required. |
| `--watchlist <PATH>` | none | UTF-8 text file; one CIK per line; blank lines and `#` comments ignored; deduplicated while preserving order. |
| `--user-agent <STR>` | `SEC_USER_AGENT` | Precedence: `--user-agent` > `os.environ["SEC_USER_AGENT"]` > `.env` in CWD (stdlib parser, never overrides env). |
| `--out-dir <PATH>` | `out` | Ledger at `<out-dir>/ledger.sqlite`, docs under `<out-dir>/docs/`, exports directly under `<out-dir>/`. |
| `--forms <CSV>` | none | Optional comma-separated form filter (e.g. `10-K,10-Q,8-K`), trimmed and uppercased. |
| `--since <YYYY-MM-DD>` | none | Optional inclusive `filing_date` lower bound. Emits a `stderr` warning if `--since` predates the oldest `filingDate` in a CIK's `filings.recent`. |
| `--max-filings-per-cik <INT>` | `100` | Valid range `1..1000`; applied after `--forms`/`--since` filtering on `filings.recent`. |
| `--fetch-docs` | `false` | Opt-in download of primary filing documents for eligible filings (`primary_document` present, `doc_status != 'fetched'`, `doc_attempts < 3`). |
| `--max-doc-bytes <INT>` | `20971520` (20 MiB) | Valid range `1..52428800` (50 MiB). |
| `--max-docs-per-run <INT>` | `25` | Global cap per run across all CIKs; valid range `1..500`. Eligible excess filings receive `doc_status = 'skipped_limit'`. |
| `--rate-limit <FLOAT>` | `5.0` | Requests/sec; valid range `(0.0, 8.0]` (strictly below SEC's 10 req/s ceiling). |
| `--timeout <FLOAT>` | `20.0` | Per-request timeout in seconds; valid range `(0.0, 120.0]`. |
| `--max-retries <INT>` | `3` | Retry count for `429`/`5xx`/transient transport errors; valid range `0..5`. |
| `--export <MODE>` | `both` | One of `none`, `csv`, `parquet`, `both`. |
| `--changed-only` | `false` | When exporting, emit `changes.*` for this run instead of `documents.*`. |

#### `sec-filings-ledger export`

Exports datasets offline from an existing `<out-dir>/ledger.sqlite` (no network requests; does not require `SEC_USER_AGENT`).

| Flag | Default | Validation / Behavior |
| :--- | :--- | :--- |
| `--out-dir <PATH>` | `out` | Must already contain `ledger.sqlite` (else exit `64`). |
| `--format <MODE>` | `both` | One of `csv`, `parquet`, `both`. |
| `--changed-only` | `false` | Emit `changes.{csv,parquet}` instead of `documents.{csv,parquet}`. |
| `--run-id <STR>` | latest run | Only valid with `--changed-only` (else exit `64`); must exist in `runs` (else exit `64`). |
| `--cik <CIK>` | none (repeatable) | Optional CIK filter. |
| `--forms <CSV>` | none | Optional form filter. |

Invoking `sec-filings-ledger` with no arguments prints top-level help and exits `0`. Invalid or unknown arguments exit `64`.

### Exit Codes (Unchanged 5-Code Contract)

Exact constant names defined in `src/sec_filings_ledger/exit_codes.py` (`EXIT_SUCCESS`, `EXIT_SCHEMA_ERROR`, `EXIT_EMPTY_BATCH`, `EXIT_EX_USAGE`, `EXIT_UNAVAILABLE`), with deterministic mixed-failure precedence **`64 > 1 > 69 > 3 > 0`** resolved by `resolve_batch_exit`:

| Code | Constant | Condition |
| :--- | :--- | :--- |
| `0` | `EXIT_SUCCESS` | Full `sync`/`export` produced at least one total row (including a sync with 0 *new* filings against an existing non-empty ledger, or partial per-item errors logged to stderr and `run_errors` when `>= 1` CIK succeeded), or `--changed-only` completed cleanly against an existing ledger (including 0 changed rows). |
| `1` | `EXIT_SCHEMA_ERROR` | Existing `ledger.sqlite` failed `PRAGMA user_version = 1` check, or strict schema validation failed and zero CIKs succeeded, including runs with mixed schema and transport failures (schema takes precedence over `EXIT_UNAVAILABLE`). |
| `3` | `EXIT_EMPTY_BATCH` | Full `sync` or full `export` completed without fatal errors and produced **0 total rows** (never used for a sync with 0 *new* filings against a non-empty ledger, nor for `--changed-only` with 0 deltas). |
| `64` | `EXIT_EX_USAGE` | Invalid CLI flags, invalid/missing `SEC_USER_AGENT`, bad watchlist/CIK/bounds, or missing `ledger.sqlite` / unknown `--run-id` on `export`. Checked **before** any filesystem or network side effects. |
| `69` | `EXIT_UNAVAILABLE` | Transport/HTTP/rate-limit failure prevented all CIKs from syncing with no schema failures, or fatal SQLite/filesystem error occurred. |

**Empty-batch & delta export rules**:

- **Full run or full export with 0 total rows**: When `--export` is enabled (or during full `export`) and the full result set has 0 total rows, atomically write valid 0-row schema-conforming `documents.{csv,parquet}` (preventing stale exports from lingering) and exit `3` (`EXIT_EMPTY_BATCH`). When `sync --export none` finishes with 0 total rows in the ledger/run, write no export files and exit `3`.
- **Sync with 0 *new* filings against an existing non-empty ledger**: Exits `0` (`EXIT_SUCCESS`). In full export mode, `documents.*` exports all rows currently in the ledger; in `--changed-only` mode, `changes.*` is written as valid 0-row output and `documents.*` is never touched.
- **Delta (`--changed-only`) with 0 changed rows against an existing ledger**: Atomically write valid 0-row schema-conforming `changes.{csv,parquet}` (for enabled formats), never create or modify `documents.*`, and exit `0` (`EXIT_SUCCESS`).

## 4. EDGAR Compliance, Security & Fault Isolation

### Fail-Closed `SEC_USER_AGENT`

Before creating `<out-dir>`, opening SQLite, or instantiating HTTP connections, `sync` validates the resolved User-Agent:

- Printable ASCII (`0x20..0x7E`), length `8..200`, no CR/LF or control characters.
- At least two whitespace-separated tokens (identifying application/entity plus contact).
- At least one token matching an email contact pattern (`^<?[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}>?$`).
- Rejects the `.env.example` sample contact (`you@example.com`) and unexpanded placeholders such as `<sample company>`, `${VAR}`, `your_*_here`, `changeme`, or `todo`.
- Failure exits `64` immediately with a clear message on `stderr`.

### URL Allowlist & Redirect Safety

Every outbound request (and any redirect target; automatic redirects disabled, max 3 allowlisted hops) is validated before sending:

- Scheme strictly `https`.
- Host strictly `data.sec.gov` (submissions JSON) or `www.sec.gov` (primary filing documents under `/Archives/edgar/data/`).
- Port `None` or `443`; no embedded userinfo (`user:pass@`), no fragments, no `..` path segments.

### Polite Rate Limiting & Retries

- Single synchronous `httpx.Client` with a monotonic-clock minimum-interval pacer (`1.0 / rate_limit`, default `0.2s` = `5.0` req/s, hard cap `8.0` req/s).
- Retries up to `--max-retries` on HTTP `429`, `500`, `502`, `503`, `504` and transient `httpx.TransportError`, honoring numeric `Retry-After` headers (capped at `60s`) or exponential backoff (`1s, 2s, 4s...`).

### Boundary Validation & Filesystem Safety

- **Submissions JSON**:
  - Max size `20 MiB` enforced via `Content-Length` pre-check and streaming byte counter before JSON parsing.
  - `Content-Type` must indicate JSON and first non-whitespace byte must be `{`.
  - Validated strictly with Pydantic v2:
    - Equal parallel array lengths in `filings.recent`, valid `accessionNumber` (`^\d{10}-\d{2}-\d{6}$`), ISO `filingDate` (`YYYY-MM-DD`), non-empty `form`, `size >= 0`.
    - Normalize `""` (empty/whitespace-only string) to `None` for optional string/date fields (`reportDate`, `acceptanceDateTime`, `primaryDocument`, `primaryDocDescription`, `fileNumber`) **before** ISO date/datetime validation.
    - Parse `filings.recent.items` as `list[list[str]]` (filtering empty strings and joining each filing's items with `,`; empty list becomes `None`).
    - Filter empty/`None` values from entity `tickers` and `exchanges` before joining with `,` (empty result becomes `None`).
    - Emit a `stderr` warning whenever `--since` predates the oldest `filingDate` present in `filings.recent` (since v1 does not traverse `filings.files`).
- **Primary Filing Documents (`--fetch-docs`)**:
  - Archive URL rule: `https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_no_dashes}/{primary_document}` where `accession_no_dashes = accession_number.replace("-", "")`.
  - `primary_document` validated as a safe relative path composed of `/`-separated segments matching `^[A-Za-z0-9._-]+$` (no leading `/`, no empty segments, no `.` or `..` segments, no `\`, `?`, `#`, or control chars) so Form 4/XSLT subpaths like `xslF345X05/form4.xml` work for the remote URL, while writing locally to `<out-dir>/docs/<cik>/<accession_number>/<basename>` where `<basename> = Path(primary_document).name`, verified with `Path.resolve().is_relative_to(...)`.
  - **Budget, retry cap, and missing-doc handling**:
    - `--max-docs-per-run` is a **global** cap across all CIKs in a run.
    - Rows with `primary_document is None` stay `doc_status = 'not_requested'` and do **not** consume `--max-docs-per-run` budget, increment `doc_attempts`, or write rows to `run_errors`.
    - Each filing tracks `doc_attempts` (max **3** attempts total across runs). Filings with `doc_attempts >= 3` are not re-attempted so permanent 404s do not burn `--max-docs-per-run` budget on later runs.
    - Eligible filings exceeding `--max-docs-per-run` receive `doc_status = 'skipped_limit'` without incrementing `doc_attempts`.
    - Document fetch/validation errors increment `doc_attempts`, set `doc_status = 'failed'`, and record a row in `run_errors` (`stage = 'fetch_document'`).
  - Size cap (`--max-doc-bytes`, default `20 MiB`) checked on `Content-Length` and enforced while streaming chunks.
  - Magic-byte and content sniffing on the first 4 KiB before finalizing validates against expected EDGAR filing formats (**HTML, XML, TXT, and PDF** — not PDF-only):
    - `.pdf` or `application/pdf` MUST start with `%PDF-`.
    - `.htm` / `.html` / `.xml` / `.xsd` / `.txt` (and other text-based EDGAR filings) MUST NOT contain NUL bytes (`\x00`), MUST NOT start with binary executable/archive magic (`\x7fELF`, `MZ`, `PK\x03\x04`, `\x1f\x8b`, `\xca\xfe\xba\xbe`, `\xcf\xfa\xed\xfe`), and MUST NOT carry disallowed media `Content-Type` (`image/*`, `audio/*`, `video/*`, `application/zip`, `application/x-executable`).
    - Any HTML/text payload matching SEC automated-tool or rate-limit error page signatures (case-insensitive markers such as `Request Rate Threshold Exceeded` or `Undeclared Automated Tool`) is explicitly rejected before saving, logged as a document failure, and never persisted to disk.
- **Atomic Writes & Cleanup**:
  - Downloaded documents, CSVs, and Parquet files stream to sibling temp files (`*.tmp.<uuid>`) and commit via `os.replace()`.
  - Any `BaseException` closes handles and removes temp/partial files.
  - All `httpx.Client` and `sqlite3.Connection` resources are managed via context managers / `ExitStack` so initialization failures never leak open handles.

### Per-Item Error Isolation

- Each CIK sync and each primary document fetch runs inside a single per-item error handler that catches network, HTTP, boundary-validation, schema, storage, and SQLite write errors, records a row in `run_errors`, cleans up any partial temp file, and continues the remaining batch.

## 5. SQLite Ledger Schema (`out/ledger.sqlite`)

SQLite opened with `PRAGMA foreign_keys = ON`, `PRAGMA busy_timeout = 5000`, and schema version `PRAGMA user_version = 1`. Newly created ledgers initialize all five tables and set `PRAGMA user_version = 1`; opening an existing ledger with `PRAGMA user_version != 1` fails closed immediately with `EXIT_SCHEMA_ERROR` (`1`) without modifying the database. All five tables and every column are written by `src/` and asserted in tests.

### `runs`

| Column | SQLite Type | Nullable | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `run_id` | `TEXT` | No | `PRIMARY KEY` (`YYYYMMDDTHHMMSSZ-<8hex>`) |
| `started_at` | `TEXT` | No | ISO-8601 UTC (`YYYY-MM-DDTHH:MM:SSZ`) |
| `finished_at` | `TEXT` | Yes | Set when run finalizes |
| `status` | `TEXT` | No | `CHECK (status IN ('running','completed','completed_with_errors','failed'))` |
| `watchlist_count` | `INTEGER` | No | `CHECK (watchlist_count >= 0)` |
| `synced_cik_count` | `INTEGER` | No | `CHECK (synced_cik_count >= 0)` |
| `filings_seen` | `INTEGER` | No | `CHECK (filings_seen >= 0)` |
| `filings_added` | `INTEGER` | No | `CHECK (filings_added >= 0)` |
| `filings_updated` | `INTEGER` | No | `CHECK (filings_updated >= 0)` |
| `docs_fetched` | `INTEGER` | No | `CHECK (docs_fetched >= 0)` |
| `error_count` | `INTEGER` | No | `CHECK (error_count >= 0)` |

### `entities`

| Column | SQLite Type | Nullable | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `cik` | `TEXT` | No | `PRIMARY KEY`, 10-digit zero-padded |
| `company_name` | `TEXT` | No | Non-empty entity name |
| `tickers` | `TEXT` | Yes | Comma-joined uppercase tickers |
| `exchanges` | `TEXT` | Yes | Comma-joined exchanges |
| `sic` | `TEXT` | Yes | SIC code |
| `sic_description` | `TEXT` | Yes | SIC description |
| `fiscal_year_end` | `TEXT` | Yes | `MMDD` string when present |
| `last_synced_at` | `TEXT` | No | ISO-8601 UTC |

### `filings`

| Column | SQLite Type | Nullable | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `cik` | `TEXT` | No | `FK -> entities.cik`, composite PK `(cik, accession_number)` |
| `accession_number` | `TEXT` | No | `^\d{10}-\d{2}-\d{6}$`, composite PK |
| `form` | `TEXT` | No | Uppercased form type |
| `filing_date` | `TEXT` | No | `YYYY-MM-DD` |
| `report_date` | `TEXT` | Yes | `YYYY-MM-DD` |
| `acceptance_datetime` | `TEXT` | Yes | ISO-8601 UTC |
| `primary_document` | `TEXT` | Yes | Validated SEC primary document relative path |
| `primary_doc_description` | `TEXT` | Yes | SEC description |
| `primary_doc_url` | `TEXT` | Yes | Allowlisted `https://www.sec.gov/Archives/edgar/data/...` |
| `items` | `TEXT` | Yes | Comma-joined item codes |
| `file_number` | `TEXT` | Yes | SEC file number |
| `size_bytes` | `INTEGER` | No | `CHECK (size_bytes >= 0)` |
| `is_xbrl` | `INTEGER` | No | `CHECK (is_xbrl IN (0, 1))` |
| `is_inline_xbrl` | `INTEGER` | No | `CHECK (is_inline_xbrl IN (0, 1))` |
| `record_hash` | `TEXT` | No | SHA-256 hex of canonical metadata JSON (see `record_hash` contract below) |
| `doc_status` | `TEXT` | No | `CHECK (doc_status IN ('not_requested','fetched','skipped_limit','failed'))` |
| `doc_attempts` | `INTEGER` | No | `DEFAULT 0 CHECK (doc_attempts >= 0)`; capped at 3 attempts per filing |
| `doc_local_path` | `TEXT` | Yes | Relative path under `<out-dir>` when `fetched` |
| `doc_sha256` | `TEXT` | Yes | 64-char SHA-256 hex when `fetched` |
| `doc_fetched_bytes` | `INTEGER` | Yes | `CHECK (doc_fetched_bytes IS NULL OR doc_fetched_bytes >= 0)` |
| `doc_fetched_at` | `TEXT` | Yes | ISO-8601 UTC when `fetched` |
| `first_seen_run_id` | `TEXT` | No | `FK -> runs.run_id` |
| `last_seen_run_id` | `TEXT` | No | `FK -> runs.run_id` |
| `first_seen_at` | `TEXT` | No | ISO-8601 UTC |
| `last_seen_at` | `TEXT` | No | ISO-8601 UTC |

#### `record_hash` Contract

`record_hash` is the 64-character lowercase SHA-256 hex digest of the UTF-8 canonical JSON object serialized via `json.dumps(payload, separators=(",", ":"), ensure_ascii=True, sort_keys=False)` containing these exact 12 metadata fields in order:

1. `form`
2. `filing_date`
3. `report_date`
4. `acceptance_datetime`
5. `primary_document`
6. `primary_doc_description`
7. `primary_doc_url`
8. `items`
9. `file_number`
10. `size_bytes`
11. `is_xbrl` (`bool`)
12. `is_inline_xbrl` (`bool`)

`record_hash` explicitly **excludes** all `doc_*` (`doc_status`, `doc_attempts`, `doc_local_path`, `doc_sha256`, `doc_fetched_bytes`, `doc_fetched_at`), `first_seen_*`, and `last_seen_*` fields. Consequently, when `filing_changes` records `change_type = 'doc_fetched'`, `previous_hash == current_hash`.

### `filing_changes`

| Column | SQLite Type | Nullable | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `change_id` | `INTEGER` | No | `PRIMARY KEY AUTOINCREMENT` |
| `run_id` | `TEXT` | No | `FK -> runs.run_id` |
| `cik` | `TEXT` | No | `FK -> filings(cik, accession_number)` |
| `accession_number` | `TEXT` | No | `FK -> filings(cik, accession_number)` |
| `change_type` | `TEXT` | No | `CHECK (change_type IN ('added','metadata_updated','doc_fetched'))` |
| `changed_at` | `TEXT` | No | ISO-8601 UTC |
| `previous_hash` | `TEXT` | Yes | `NULL` for `added`; prior hash for `metadata_updated`; equals `current_hash` for `doc_fetched` |
| `current_hash` | `TEXT` | No | Current `filings.record_hash` |

### `run_errors`

| Column | SQLite Type | Nullable | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `error_id` | `INTEGER` | No | `PRIMARY KEY AUTOINCREMENT` |
| `run_id` | `TEXT` | No | `FK -> runs.run_id` |
| `cik` | `TEXT` | No | Affected CIK |
| `accession_number` | `TEXT` | Yes | `NULL` for CIK-level errors; set for doc-level errors |
| `stage` | `TEXT` | No | `CHECK (stage IN ('fetch_submissions','validate_submissions','fetch_document','write_ledger'))` |
| `error_type` | `TEXT` | No | Exception/category name |
| `message` | `TEXT` | No | Sanitized error message |
| `occurred_at` | `TEXT` | No | ISO-8601 UTC |

## 6. Export Schemas (`documents.*` and `changes.*`)

CSV files use UTF-8 encoding, `\n` line endings, exact header order, lowercase `true`/`false` for booleans, and empty strings for nulls. Parquet files use explicit `pyarrow.Schema` objects with field-level nullability enforced on write.

### `documents.csv` & `documents.parquet` (Full Snapshot)

Exports **all matching rows currently stored in the SQLite ledger**, even if a previously synced CIK is later removed from the watchlist (unless filtered via `export --cik`). Ordered by `(filing_date DESC, cik ASC, accession_number ASC)`.

| # | Column | Arrow Type | Nullable |
| :--- | :--- | :--- | :--- |
| 1 | `cik` | `string` | No |
| 2 | `company_name` | `string` | No |
| 3 | `tickers` | `string` | Yes |
| 4 | `accession_number` | `string` | No |
| 5 | `form` | `string` | No |
| 6 | `filing_date` | `string` | No |
| 7 | `report_date` | `string` | Yes |
| 8 | `acceptance_datetime` | `string` | Yes |
| 9 | `primary_document` | `string` | Yes |
| 10 | `primary_doc_description` | `string` | Yes |
| 11 | `primary_doc_url` | `string` | Yes |
| 12 | `items` | `string` | Yes |
| 13 | `file_number` | `string` | Yes |
| 14 | `size_bytes` | `int64` | No |
| 15 | `is_xbrl` | `bool` | No |
| 16 | `is_inline_xbrl` | `bool` | No |
| 17 | `doc_status` | `string` | No |
| 18 | `doc_local_path` | `string` | Yes |
| 19 | `doc_sha256` | `string` | Yes |
| 20 | `doc_fetched_bytes` | `int64` | Yes |
| 21 | `doc_fetched_at` | `string` | Yes |
| 22 | `first_seen_at` | `string` | No |
| 23 | `last_seen_at` | `string` | No |

### `changes.csv` & `changes.parquet` (`--changed-only`)

Ordered by `(changed_at DESC, cik ASC, accession_number ASC, change_type ASC)`.

| # | Column | Arrow Type | Nullable |
| :--- | :--- | :--- | :--- |
| 1 | `run_id` | `string` | No |
| 2 | `change_type` | `string` | No |
| 3 | `changed_at` | `string` | No |
| 4 | `cik` | `string` | No |
| 5 | `company_name` | `string` | No |
| 6 | `tickers` | `string` | Yes |
| 7 | `accession_number` | `string` | No |
| 8 | `form` | `string` | No |
| 9 | `filing_date` | `string` | No |
| 10 | `report_date` | `string` | Yes |
| 11 | `primary_document` | `string` | Yes |
| 12 | `primary_doc_url` | `string` | Yes |
| 13 | `doc_status` | `string` | No |
| 14 | `doc_local_path` | `string` | Yes |
| 15 | `doc_sha256` | `string` | Yes |
| 16 | `previous_hash` | `string` | Yes |
| 17 | `current_hash` | `string` | No |

## 7. Module Layout & Deliverables

```text
src/sec_filings_ledger/
├── __init__.py
├── __main__.py
├── boundary.py     # stdlib-only URL, host, .env, and atomic-write helpers
├── cli.py          # argparse boundary (sync, export, --version, --help)
├── config.py       # .env loader, SEC_USER_AGENT validation, watchlist/CIK parsing
├── client.py       # sync httpx client, allowlist, rate limiter, retries, streaming caps
├── schemas.py      # Pydantic submission/domain models + Arrow export schemas
├── ledger.py       # sqlite3 DDL, transactional upserts, change detection, queries
├── exporter.py     # atomic CSV & Parquet writers
├── pipeline.py     # sync/export orchestration, per-item error isolation, exit mapping
└── exit_codes.py   # canonical 0/1/3/64/69 codes and batch precedence
```

### Additional Deliverables After Approval

- `justfile`: add `preview` (bounded single-CIK preview run) and `run *args` recipes.
- `.env.example`: replace template `HTTP_PROXY_URL` and `LLM_*` entries with `SEC_USER_AGENT`.
- `README.md`: one-paragraph summary, compact Mermaid `flowchart TD` (5–8 nodes), Quickstart, CLI examples with representative output, exit-code table, output file documentation linking `data_dictionary.md`.
- `data_dictionary.md`: full table and export field reference matching Sections 5–6.

## 8. Fixture Capture & Verification Plan

### Approved Fixture Capture

- Before offline TDD, one bounded read-only check against SEC EDGAR (`https://data.sec.gov/submissions/CIK0000320193.json` plus one small primary filing document on `www.sec.gov`, using `SEC_USER_AGENT`) is approved to capture accurate, sanitized offline fixtures under `tests/fixtures/`.
- All automated test suites (`just check` / `pytest`) run strictly offline against `tests/fixtures/` and `httpx.MockTransport`.
- Any live `just preview` execution remains gated on separate operator approval.

### Offline Test Matrix

All tests run offline (`just check`: `ruff`, `basedpyright`, `gitleaks`, `pytest`) using fixtures in `tests/fixtures/` and `httpx.MockTransport`:

1. **Fail-closed compliance**: missing/invalid `SEC_USER_AGENT`, bad CIKs/flags/bounds exit `64` (`EXIT_EX_USAGE`) without creating `out/` or issuing requests; `PRAGMA user_version != 1` on existing ledger exits `1` (`EXIT_SCHEMA_ERROR`).
2. **Boundary & transport safety**: allowlist rejection (non-HTTPS, wrong host, non-443 port, off-host redirect), safe subpath acceptance (`xslF345X05/form4.xml` saved locally as `form4.xml`) and path-traversal rejection in `primaryDocument`, `"" -> None` normalization before ISO validation, `items` as `list[list[str]]`, empty/`None` filtering on `tickers`/`exchanges`, `--since` coverage stderr warning, rate-limiter interval & `Retry-After` backoff (clock/sleep injected), size-cap enforcement (20 MiB default), EDGAR format magic-byte/content validation (HTML/XML/TXT/PDF acceptance, binary rejection, SEC automated-tool/rate-limit HTML error page rejection), and temp-file cleanup on `BaseException`.
3. **Ledger idempotency, empty-batch, retries & deltas**: initial sync (`added`), unchanged re-sync against existing non-empty ledger (full sync exits `0` and exports all ledger rows even after CIK removal from watchlist; `--changed-only` writes valid 0-row `changes.*`, leaves `documents.*` untouched, exits `0`), full run/export with 0 total rows (writes valid 0-row `documents.*`, exits `3`), metadata update (`metadata_updated`), and opt-in doc download (`doc_fetched` with `previous_hash == current_hash`, `skipped_limit` global cap, `doc_attempts` cap of 3, and `primary_document is None` remaining `not_requested` without consuming budget or logging `run_errors`).
4. **Error isolation & exit precedence**: single failing CIK or document records in `run_errors` and continues the remaining batch; verify mixed-failure precedence `64 > 1 > 69 > 3 > 0`, transport-only failure exit `69`, and bare invocation exit `0`.
5. **Contract completeness**: assert `PRAGMA user_version = 1`, every SQLite table, column order, type, nullability, and CHECK constraint, plus every CSV and Parquet column order, Arrow type, and nullability end-to-end via CLI.
