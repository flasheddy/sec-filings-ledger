"""Canonical process exit codes for the CLI contract."""

from __future__ import annotations

from collections.abc import Iterable

EXIT_SUCCESS = 0
EXIT_SCHEMA_ERROR = 1
EXIT_EMPTY_BATCH = 3
EXIT_EX_USAGE = 64
EXIT_UNAVAILABLE = 69

_PRECEDENCE = (
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_UNAVAILABLE,
    EXIT_EMPTY_BATCH,
    EXIT_SUCCESS,
)
_KNOWN_CODES = frozenset(_PRECEDENCE)


def resolve_batch_exit(codes: Iterable[int]) -> int:
    """Return the highest-precedence exit code observed in a batch."""
    observed = set(codes)
    unknown = observed - _KNOWN_CODES
    if unknown:
        raise ValueError(f"unknown exit code(s): {sorted(unknown)!r}")
    return next((code for code in _PRECEDENCE if code in observed), EXIT_SUCCESS)


__all__ = [
    "EXIT_EMPTY_BATCH",
    "EXIT_EX_USAGE",
    "EXIT_SCHEMA_ERROR",
    "EXIT_SUCCESS",
    "EXIT_UNAVAILABLE",
    "resolve_batch_exit",
]
