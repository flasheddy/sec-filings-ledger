"""Unit tests for canonical exit codes and CLI usage mapping."""

from __future__ import annotations

import pytest

from sec_filings_ledger.cli import main
from sec_filings_ledger.exit_codes import (
    EXIT_EMPTY_BATCH,
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
    resolve_batch_exit,
)


def test_canonical_exit_code_values() -> None:
    assert {
        EXIT_SUCCESS,
        EXIT_SCHEMA_ERROR,
        EXIT_EMPTY_BATCH,
        EXIT_EX_USAGE,
        EXIT_UNAVAILABLE,
    } == {0, 1, 3, 64, 69}


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        ((), EXIT_SUCCESS),
        ((EXIT_SUCCESS,), EXIT_SUCCESS),
        ((EXIT_EMPTY_BATCH, EXIT_SUCCESS), EXIT_EMPTY_BATCH),
        ((EXIT_SCHEMA_ERROR, EXIT_EMPTY_BATCH), EXIT_SCHEMA_ERROR),
        ((EXIT_SCHEMA_ERROR, EXIT_UNAVAILABLE), EXIT_SCHEMA_ERROR),
        ((EXIT_UNAVAILABLE, EXIT_EMPTY_BATCH), EXIT_UNAVAILABLE),
        ((EXIT_EX_USAGE, EXIT_UNAVAILABLE), EXIT_EX_USAGE),
        (
            (
                EXIT_SUCCESS,
                EXIT_EMPTY_BATCH,
                EXIT_SCHEMA_ERROR,
                EXIT_UNAVAILABLE,
                EXIT_EX_USAGE,
            ),
            EXIT_EX_USAGE,
        ),
    ],
)
def test_resolve_batch_exit_uses_canonical_precedence(
    codes: tuple[int, ...], expected: int
) -> None:
    assert resolve_batch_exit(codes) == expected


def test_resolve_batch_exit_rejects_unknown_codes() -> None:
    with pytest.raises(ValueError, match="unknown exit code"):
        resolve_batch_exit((EXIT_SUCCESS, 2))


def test_invalid_arguments_map_to_ex_usage() -> None:
    assert main(["--definitely-not-a-command"]) == EXIT_EX_USAGE
