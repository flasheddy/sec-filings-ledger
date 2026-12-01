"""Deterministic, atomic CSV and Parquet exporters."""

from __future__ import annotations

import csv
import os
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, cast

import pyarrow as pa
import pyarrow.parquet as pq

from sec_filings_ledger.schemas import CHANGES_SCHEMA, DOCUMENTS_SCHEMA

FileMode = Literal["csv", "parquet", "both"]


def export_documents(
    rows: Sequence[Mapping[str, Any]],
    out_dir: Path,
    mode: FileMode,
) -> list[Path]:
    """Export the full document snapshot to one or both formats."""
    return _write_dataset(
        rows,
        out_dir=out_dir,
        stem="documents",
        schema=DOCUMENTS_SCHEMA,
        mode=mode,
    )


def export_changes(
    rows: Sequence[Mapping[str, Any]],
    out_dir: Path,
    mode: FileMode,
) -> list[Path]:
    """Export the per-run change delta to one or both formats."""
    return _write_dataset(
        rows,
        out_dir=out_dir,
        stem="changes",
        schema=CHANGES_SCHEMA,
        mode=mode,
    )


def _write_dataset(
    rows: Sequence[Mapping[str, Any]],
    *,
    out_dir: Path,
    stem: str,
    schema: pa.Schema,
    mode: FileMode,
) -> list[Path]:
    if mode not in {"csv", "parquet", "both"}:
        raise ValueError(f"unsupported export mode: {mode}")
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    if mode in {"csv", "both"}:
        paths.append(_write_csv(rows, out_dir / f"{stem}.csv", schema))
    if mode in {"parquet", "both"}:
        paths.append(_write_parquet(rows, out_dir / f"{stem}.parquet", schema))
    return paths


def _write_csv(
    rows: Sequence[Mapping[str, Any]],
    destination: Path,
    schema: pa.Schema,
) -> Path:
    temp_path = destination.parent / f".{destination.name}.tmp.{uuid.uuid4().hex}"
    try:
        with temp_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(schema.names)
            for row in rows:
                writer.writerow(
                    [
                        _csv_value(row.get(name), arrow_type)
                        for name, arrow_type, _ in _schema_fields(schema)
                    ]
                )
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(destination)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return destination


def _csv_value(value: Any, arrow_type: pa.DataType) -> str:
    if value is None:
        return ""
    if pa.types.is_boolean(arrow_type):
        return "true" if bool(value) else "false"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _write_parquet(
    rows: Sequence[Mapping[str, Any]],
    destination: Path,
    schema: pa.Schema,
) -> Path:
    arrays: list[pa.Array[Any]] = []
    for name, arrow_type, nullable in _schema_fields(schema):
        values = [row.get(name) for row in rows]
        if not nullable and any(value is None for value in values):
            raise ValueError(f"non-nullable export field {name!r} contains nulls")
        arrays.append(_arrow_array(values, arrow_type))
    table = pa.Table.from_arrays(arrays, schema=schema)
    temp_path = destination.parent / f".{destination.name}.tmp.{uuid.uuid4().hex}"
    try:
        with temp_path.open("wb") as handle:
            pq.write_table(table, handle)  # pyright: ignore[reportUnknownMemberType]
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(destination)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return destination


def _schema_fields(schema: pa.Schema) -> list[tuple[str, pa.DataType, bool]]:
    fields: list[tuple[str, pa.DataType, bool]] = []
    for index in range(len(schema)):
        field = cast(
            "pa.Field[pa.DataType]",
            schema.field(index),  # pyright: ignore[reportUnknownMemberType]
        )
        fields.append((schema.names[index], field.type, field.nullable))
    return fields


def _arrow_array(values: Sequence[Any], arrow_type: pa.DataType) -> pa.Array[Any]:
    if pa.types.is_boolean(arrow_type):
        return cast(
            "pa.Array[Any]",
            pa.array(  # pyright: ignore[reportUnknownMemberType]
                [None if value is None else bool(value) for value in values],
                type=arrow_type,
            ),
        )
    if pa.types.is_int64(arrow_type):
        return cast(
            "pa.Array[Any]",
            pa.array(  # pyright: ignore[reportUnknownMemberType]
                [None if value is None else int(value) for value in values],
                type=arrow_type,
            ),
        )
    if pa.types.is_string(arrow_type):
        return cast(
            "pa.Array[Any]",
            pa.array(  # pyright: ignore[reportUnknownMemberType]
                [None if value is None else str(value) for value in values],
                type=arrow_type,
            ),
        )
    raise TypeError(f"unsupported Arrow type: {arrow_type}")


__all__ = [
    "FileMode",
    "export_changes",
    "export_documents",
]
