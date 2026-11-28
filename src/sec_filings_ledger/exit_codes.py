"""Canonical process exit codes for the CLI contract."""

from __future__ import annotations

EXIT_SUCCESS = 0
EXIT_SCHEMA_ERROR = 1
EXIT_EMPTY_BATCH = 3
EXIT_EX_USAGE = 64
EXIT_UNAVAILABLE = 69

__all__ = [
    "EXIT_EMPTY_BATCH",
    "EXIT_EX_USAGE",
    "EXIT_SCHEMA_ERROR",
    "EXIT_SUCCESS",
    "EXIT_UNAVAILABLE",
]
