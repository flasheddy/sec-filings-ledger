set shell := ["bash", "-uc"]

# Verify that uv.lock matches pyproject.toml without touching the environment
lock:
    uv lock --check

# Run full canonical verification
check: lock lint typecheck secrets test

# Fast linter check
lint:
    just --fmt --check
    uv run --frozen --no-sync ruff check .
    uv run --frozen --no-sync ruff format --check .

# Auto-format source code
fmt:
    uv run --frozen --no-sync ruff format .

# Strict typechecking
typecheck:
    uv run --frozen --no-sync basedpyright

# Secret scan using gitleaks
secrets:
    gitleaks dir . --no-banner --redact --log-level warn

# Run offline test suite
test *args:
    uv run --frozen --no-sync pytest {{ args }}

# Sync the exact locked environment (cold start)
sync:
    uv sync --frozen

# Host-only markdown lint; intentionally excluded from `check` for CI parity
lint-md:
    rumdl fmt --check README.md data_dictionary.md

# Bounded single-CIK preview run (live network + SEC_USER_AGENT required)
preview cik="0000320193":
    uv run --frozen --no-sync sec-filings-ledger sync --cik {{ cik }} --max-filings-per-cik 5 --fetch-docs --max-docs-per-run 3 --out-dir out/preview

# Run the CLI with arbitrary arguments
run *args:
    uv run --frozen --no-sync sec-filings-ledger {{ args }}
