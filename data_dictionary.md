# Data Dictionary

This reference covers the SQLite ledger at `out/ledger.sqlite` and the four export files: `documents.csv`, `documents.parquet`, `changes.csv`, and `changes.parquet`. Field names, order, types, and nullability are part of the v1 contract and are asserted by the offline test suite.

## Output Files

| File | Description |
| :--- | :--- |
| `out/ledger.sqlite` | Versioned SQLite ledger (`PRAGMA user_version = 1`). |
| `out/documents.csv` | Full snapshot, UTF-8, `\n` line endings, lowercase booleans. |
| `out/documents.parquet` | Full snapshot, explicit Arrow schema. |
| `out/changes.csv` | Per-run delta, same conventions as `documents.csv`. |
| `out/changes.parquet` | Per-run delta, explicit Arrow schema. |
| `out/docs/<cik>/<accession_number>/<basename>` | Optional validated primary filing document. |

An export is atomic per file: data streams to `.<name>.tmp.<uuid>` and commits with `os.replace()`. A full export with zero rows still writes schema-conforming zero-row files.

## SQLite Ledger

The ledger opens with `PRAGMA foreign_keys = ON` and `PRAGMA busy_timeout = 5000`. New databases initialize all five tables and set `PRAGMA user_version = 1`. Opening an existing database with any other version fails closed with exit code `1` before modifying it.

### `runs`

One row per `sync` invocation.

| Column | Type | Nullable | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `run_id` | `TEXT` | No | Primary key, `YYYYMMDDTHHMMSSZ-<8hex>`. |
| `started_at` | `TEXT` | No | ISO-8601 UTC. |
| `finished_at` | `TEXT` | Yes | Set when the run finalizes. |
| `status` | `TEXT` | No | `running`, `completed`, `completed_with_errors`, or `failed`. |
| `watchlist_count` | `INTEGER` | No | `>= 0`; deduplicated CIK count. |
| `synced_cik_count` | `INTEGER` | No | `>= 0`; CIKs that completed without error. |
| `filings_seen` | `INTEGER` | No | `>= 0`; filings after form/since filters and the per-CIK cap. |
| `filings_added` | `INTEGER` | No | `>= 0`; rows first inserted by this run. |
| `filings_updated` | `INTEGER` | No | `>= 0`; metadata hash changes observed by this run. |
| `docs_fetched` | `INTEGER` | No | `>= 0`; successful primary document downloads. |
| `error_count` | `INTEGER` | No | `>= 0`; rows written to `run_errors` for this run. |

### `entities`

Latest entity metadata per CIK.

| Column | Type | Nullable | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `cik` | `TEXT` | No | Primary key; 10-digit zero-padded CIK. |
| `company_name` | `TEXT` | No | Non-empty SEC entity name. |
| `tickers` | `TEXT` | Yes | Comma-joined uppercase tickers, or `NULL`. |
| `exchanges` | `TEXT` | Yes | Comma-joined exchanges, or `NULL`. |
| `sic` | `TEXT` | Yes | SIC code. |
| `sic_description` | `TEXT` | Yes | SIC description. |
| `fiscal_year_end` | `TEXT` | Yes | `MMDD` string when supplied by EDGAR. |
| `last_synced_at` | `TEXT` | No | ISO-8601 UTC. |

### `filings`

Canonical filing metadata and document-fetch state. Primary key `(cik, accession_number)`.

| Column | Type | Nullable | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `cik` | `TEXT` | No | Foreign key to `entities.cik`. |
| `accession_number` | `TEXT` | No | `^\d{10}-\d{2}-\d{6}$`; part of the primary key. |
| `form` | `TEXT` | No | Uppercased form type. |
| `filing_date` | `TEXT` | No | `YYYY-MM-DD`. |
| `report_date` | `TEXT` | Yes | `YYYY-MM-DD`. |
| `acceptance_datetime` | `TEXT` | Yes | ISO-8601 UTC. |
| `primary_document` | `TEXT` | Yes | Validated safe relative SEC path. |
| `primary_doc_description` | `TEXT` | Yes | SEC description. |
| `primary_doc_url` | `TEXT` | Yes | Allowlisted `https://www.sec.gov/Archives/edgar/data/...` URL. |
| `items` | `TEXT` | Yes | Comma-joined item codes. |
| `file_number` | `TEXT` | Yes | SEC file number. |
| `size_bytes` | `INTEGER` | No | `>= 0`. |
| `is_xbrl` | `INTEGER` | No | `0` or `1`. |
| `is_inline_xbrl` | `INTEGER` | No | `0` or `1`. |
| `record_hash` | `TEXT` | No | SHA-256 hex of the canonical metadata payload. |
| `doc_status` | `TEXT` | No | `not_requested`, `fetched`, `skipped_limit`, or `failed`. |
| `doc_attempts` | `INTEGER` | No | Default `0`; `>= 0`; application invariant: fetches stop after 3 attempts (not schema-enforced). |
| `doc_local_path` | `TEXT` | Yes | Path relative to `<out-dir>` when fetched. |
| `doc_sha256` | `TEXT` | Yes | 64-character SHA-256 hex digest. |
| `doc_fetched_bytes` | `INTEGER` | Yes | `NULL` or `>= 0`. |
| `doc_fetched_at` | `TEXT` | Yes | ISO-8601 UTC. |
| `first_seen_run_id` | `TEXT` | No | Foreign key to `runs.run_id`. |
| `last_seen_run_id` | `TEXT` | No | Foreign key to `runs.run_id`. |
| `first_seen_at` | `TEXT` | No | ISO-8601 UTC. |
| `last_seen_at` | `TEXT` | No | ISO-8601 UTC. |

#### `record_hash`

`record_hash` is the lowercase SHA-256 hex digest of UTF-8 canonical JSON produced with `json.dumps(payload, separators=(",", ":"), ensure_ascii=True, sort_keys=False)`. The payload contains exactly these fields, in this order:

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
11. `is_xbrl` (boolean)
12. `is_inline_xbrl` (boolean)

The hash excludes `doc_*`, `first_seen_*`, and `last_seen_*`. A `doc_fetched` change therefore stores `previous_hash == current_hash`.

### `filing_changes`

Immutable change log. Rows are never updated or deleted.

| Column | Type | Nullable | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `change_id` | `INTEGER` | No | Primary key, autoincrement. |
| `run_id` | `TEXT` | No | Foreign key to `runs.run_id`. |
| `cik` | `TEXT` | No | Part of the foreign key to `filings`. |
| `accession_number` | `TEXT` | No | Part of the foreign key to `filings`. |
| `change_type` | `TEXT` | No | `added`, `metadata_updated`, or `doc_fetched`. |
| `changed_at` | `TEXT` | No | ISO-8601 UTC. |
| `previous_hash` | `TEXT` | Yes | `NULL` for `added`; prior hash for `metadata_updated`; equal to `current_hash` for `doc_fetched`. |
| `current_hash` | `TEXT` | No | Current `filings.record_hash`. |

### `run_errors`

Per-item failures isolated from the rest of the batch.

| Column | Type | Nullable | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `error_id` | `INTEGER` | No | Primary key, autoincrement. |
| `run_id` | `TEXT` | No | Foreign key to `runs.run_id`. |
| `cik` | `TEXT` | No | Affected CIK. |
| `accession_number` | `TEXT` | Yes | `NULL` for CIK-level errors; set for document errors. |
| `stage` | `TEXT` | No | `fetch_submissions`, `validate_submissions`, `fetch_document`, or `write_ledger`. |
| `error_type` | `TEXT` | No | Exception or category name. |
| `message` | `TEXT` | No | Sanitized error message. |
| `occurred_at` | `TEXT` | No | ISO-8601 UTC. |

## Export Conventions

CSV files are UTF-8 with `\n` line endings, exact header order, lowercase `true`/`false` for booleans, and empty strings for nulls. Parquet files use explicit `pyarrow.Schema` objects; fields marked nullable accept `null`, while non-nullable fields are enforced before writing. Row order is deterministic for each dataset.

### `documents.csv` and `documents.parquet`

Full snapshot of every matching row currently in the ledger, including CIKs no longer present in the watchlist unless `export --cik` filters them. Ordered by `filing_date DESC, cik ASC, accession_number ASC`.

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

### `changes.csv` and `changes.parquet`

Per-run delta for `sync --changed-only` or `export --changed-only`. Ordered by `changed_at DESC, cik ASC, accession_number ASC, change_type ASC`.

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

## Example Values

| Field | Example |
| :--- | :--- |
| `cik` | `0000320193` |
| `accession_number` | `0001140361-26-045775` |
| `filing_date` | `2026-11-25` |
| `acceptance_datetime` | `2026-11-25T23:30:25Z` |
| `items` | `NULL` |
| `primary_document` | `xslF345X06/form4.xml` |
| `doc_local_path` | `docs/0000320193/0001140361-26-045775/form4.xml` |
| `record_hash` | 64 lowercase hexadecimal characters |
| `doc_status` | `fetched` |
