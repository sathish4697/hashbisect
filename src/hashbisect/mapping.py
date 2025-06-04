"""Column mapping: which table and columns line up between source and target, and how.

The mapping is a TOML file. Per table it names the key columns and, for every column, the
source name, the target name and a logical type. Optional tolerance rules loosen the comparison
for one column.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

LOGICAL_TYPES = ("money", "timestamp_utc", "date", "bool", "text", "integer")
ENGINES = ("sqlite", "duckdb")
KEY_TYPES = ("integer", "text")

# Physical representations a logical type may have on either side.
PHYSICAL_TYPES: dict[str, tuple[str, ...]] = {
    "money": ("minor_int", "decimal"),
    "timestamp_utc": ("iso_text", "timestamptz"),
    "date": ("iso_text", "date"),
    "bool": ("int", "bool"),
    "text": ("native",),
    "integer": ("native",),
}
DEFAULT_SOURCE_PHYSICAL = {
    "money": "minor_int",
    "timestamp_utc": "iso_text",
    "date": "iso_text",
    "bool": "int",
    "text": "native",
    "integer": "native",
}
DEFAULT_TARGET_PHYSICAL = {
    "money": "decimal",
    "timestamp_utc": "timestamptz",
    "date": "date",
    "bool": "bool",
    "text": "native",
    "integer": "native",
}
TRUNCATE_UNITS = ("ms", "s")


class MappingError(ValueError):
    """The mapping file is invalid."""


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    source: str
    target: str
    logical: str
    scale: int = 2
    precision: str = "ms"
    source_physical: str = "native"
    target_physical: str = "native"
    trim_trailing_whitespace: bool = False
    truncate_timestamp_to: str | None = None

    def physical(self, side: str) -> str:
        return self.source_physical if side == "source" else self.target_physical

    def column_name(self, side: str) -> str:
        return self.source if side == "source" else self.target

    @property
    def effective_precision(self) -> str:
        return self.truncate_timestamp_to or self.precision


@dataclass(frozen=True)
class TableMapping:
    name: str
    source_table: str
    target_table: str
    keys: tuple[str, ...]
    columns: tuple[ColumnSpec, ...]

    def column(self, name: str) -> ColumnSpec:
        for col in self.columns:
            if col.name == name:
                return col
        raise MappingError(f"table {self.name!r} has no column {name!r}")

    @property
    def key_columns(self) -> tuple[ColumnSpec, ...]:
        return tuple(self.column(k) for k in self.keys)

    @property
    def value_columns(self) -> tuple[ColumnSpec, ...]:
        """Columns that take part in the row hash: everything that is not a key."""
        return tuple(c for c in self.columns if c.name not in self.keys)

    def table_name(self, side: str) -> str:
        return self.source_table if side == "source" else self.target_table

    def with_keys(self, keys: tuple[str, ...]) -> TableMapping:
        updated = replace(self, keys=tuple(keys))
        _validate_keys(updated)
        return updated

    def with_column(self, name: str, **changes: Any) -> TableMapping:
        cols = tuple(replace(c, **changes) if c.name == name else c for c in self.columns)
        if all(c.name != name for c in self.columns):
            raise MappingError(f"table {self.name!r} has no column {name!r}")
        return replace(self, columns=cols)


@dataclass(frozen=True)
class Mapping:
    source_engine: str
    target_engine: str
    tables: dict[str, TableMapping]

    def table(self, name: str) -> TableMapping:
        try:
            return self.tables[name]
        except KeyError:
            known = ", ".join(sorted(self.tables)) or "none"
            raise MappingError(f"unknown table {name!r} (mapping declares: {known})") from None


def _validate_keys(table: TableMapping) -> None:
    if not table.keys:
        raise MappingError(f"table {table.name!r} declares no key columns")
    if len(set(table.keys)) != len(table.keys):
        raise MappingError(f"table {table.name!r} repeats a key column")
    for key in table.keys:
        col = table.column(key)
        if col.logical not in KEY_TYPES:
            raise MappingError(
                f"key column {key!r} of {table.name!r} has type {col.logical!r}; "
                f"keys must be one of {', '.join(KEY_TYPES)}"
            )
    if not table.value_columns:
        raise MappingError(f"table {table.name!r} has no non-key columns to compare")


def _parse_tolerances(raw: Any, where: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if raw is None:
        return out
    if not isinstance(raw, list):
        raise MappingError(f"{where}: tolerances must be a list of strings")
    for item in raw:
        if item == "trim_trailing_whitespace":
            out["trim_trailing_whitespace"] = True
        elif isinstance(item, str) and item.startswith("truncate_timestamp_to="):
            unit = item.split("=", 1)[1]
            if unit not in TRUNCATE_UNITS:
                raise MappingError(f"{where}: truncate_timestamp_to must be one of ms, s")
            out["truncate_timestamp_to"] = unit
        else:
            raise MappingError(f"{where}: unknown tolerance {item!r}")
    return out


def _parse_column(table: str, raw: dict[str, Any]) -> ColumnSpec:
    name = raw.get("name")
    if not isinstance(name, str):
        raise MappingError(f"table {table!r}: every column needs a name")
    where = f"table {table!r} column {name!r}"
    logical = raw.get("type")
    if logical not in LOGICAL_TYPES:
        raise MappingError(f"{where}: type must be one of {', '.join(LOGICAL_TYPES)}")
    source_physical = raw.get("source_physical", DEFAULT_SOURCE_PHYSICAL[logical])
    target_physical = raw.get("target_physical", DEFAULT_TARGET_PHYSICAL[logical])
    for phys in (source_physical, target_physical):
        if phys not in PHYSICAL_TYPES[logical]:
            raise MappingError(
                f"{where}: physical type {phys!r} is not valid for {logical}; "
                f"use one of {', '.join(PHYSICAL_TYPES[logical])}"
            )
    precision = raw.get("precision", "ms")
    if precision not in TRUNCATE_UNITS:
        raise MappingError(f"{where}: precision must be ms or s")
    scale = raw.get("scale", 2)
    if not isinstance(scale, int) or not 0 <= scale <= 9:
        raise MappingError(f"{where}: scale must be an integer between 0 and 9")
    tolerances = _parse_tolerances(raw.get("tolerances"), where)
    if tolerances.get("trim_trailing_whitespace") and logical != "text":
        raise MappingError(f"{where}: trim_trailing_whitespace only applies to text columns")
    if tolerances.get("truncate_timestamp_to") and logical != "timestamp_utc":
        raise MappingError(f"{where}: truncate_timestamp_to only applies to timestamp_utc columns")
    return ColumnSpec(
        name=name,
        source=raw.get("source", name),
        target=raw.get("target", name),
        logical=logical,
        scale=scale,
        precision=precision,
        source_physical=source_physical,
        target_physical=target_physical,
        **tolerances,
    )


def parse_mapping(text: str) -> Mapping:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise MappingError(f"mapping file is not valid TOML: {exc}") from exc
    engines = data.get("engines", {})
    source_engine = engines.get("source", "sqlite")
    target_engine = engines.get("target", "duckdb")
    for eng in (source_engine, target_engine):
        if eng not in ENGINES:
            raise MappingError(f"unknown engine {eng!r}; use one of {', '.join(ENGINES)}")
    tables: dict[str, TableMapping] = {}
    for tname, traw in (data.get("tables") or {}).items():
        columns = tuple(_parse_column(tname, c) for c in traw.get("columns", []))
        names = [c.name for c in columns]
        if len(set(names)) != len(names):
            raise MappingError(f"table {tname!r} declares a column twice")
        table = TableMapping(
            name=tname,
            source_table=traw.get("source_table", tname),
            target_table=traw.get("target_table", tname),
            keys=tuple(traw.get("keys", [])),
            columns=columns,
        )
        _validate_keys(table)
        tables[tname] = table
    if not tables:
        raise MappingError("mapping declares no tables")
    return Mapping(source_engine, target_engine, tables)


def load_mapping(path: str | Path) -> Mapping:
    return parse_mapping(Path(path).read_text(encoding="utf-8"))


DEFAULT_MAPPING_TOML = """\
# Column mapping for the synthetic banking ledger.
[engines]
source = "sqlite"
target = "duckdb"

[tables.postings]
source_table = "postings"
target_table = "postings"
keys = ["posting_id"]

[[tables.postings.columns]]
name = "posting_id"
type = "integer"

[[tables.postings.columns]]
name = "account_id"
type = "integer"

[[tables.postings.columns]]
name = "booking_date"
type = "date"

[[tables.postings.columns]]
name = "value_ts"
type = "timestamp_utc"
precision = "ms"

[[tables.postings.columns]]
name = "amount"
source = "amount_minor"
target = "amount"
type = "money"
scale = 2

[[tables.postings.columns]]
name = "currency"
type = "text"

[[tables.postings.columns]]
name = "direction"
type = "text"

[[tables.postings.columns]]
name = "is_reversal"
type = "bool"

[[tables.postings.columns]]
name = "memo"
type = "text"
"""
