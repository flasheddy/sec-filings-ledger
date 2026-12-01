"""SEC EDGAR filings ledger package."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

_DISTRIBUTION_NAME = "sec-filings-ledger"
_UNKNOWN_VERSION = "0.0.0+unknown"


def _distribution_version() -> str:
    """Return the installed distribution version, or a clean fallback."""
    try:
        return version(_DISTRIBUTION_NAME)
    except PackageNotFoundError:
        return _UNKNOWN_VERSION


__version__ = _distribution_version()

__all__ = ["__version__"]
