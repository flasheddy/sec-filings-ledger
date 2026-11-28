set shell := ["bash", "-uc"]

# Run full canonical verification
check: lint typecheck secrets test

# Fast linter check
lint:
    uv run ruff check .
    uv run ruff format --check .

# Auto-format source code
fmt:
    uv run ruff format .

# Strict typechecking
typecheck:
    uv run basedpyright

# Secret scan using gitleaks
secrets:
    gitleaks dir . --no-banner --redact --log-level warn

# Run offline test suite
test *args:
    uv run pytest {{ args }}

# Bounded single-CIK preview run (live network + SEC_USER_AGENT required)
preview cik="0000320193":
    uv run sec-filings-ledger sync --cik {{cik}} --max-filings-per-cik 5 --fetch-docs --max-docs-per-run 3 --out-dir out/preview

# Run the CLI with arbitrary arguments
run *args:
    uv run sec-filings-ledger {{ args }}
