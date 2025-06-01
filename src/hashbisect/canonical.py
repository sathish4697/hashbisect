"""Canonical forms: one sqlglot expression per (logical type, physical type), rendered per dialect.

Every column becomes a text value that depends only on the logical value:

* money      integer minor units, e.g. ``-10`` for -0.10 at scale 2
* timestamp  UTC ISO-8601 with milliseconds, ``2026-03-29T00:30:00.123Z`` (or seconds)
* date       ``YYYY-MM-DD``
* bool       ``0`` / ``1``
* text       the string itself, optionally without trailing whitespace
* integer    decimal digits

NULL becomes ``chr(30)``, which is distinct from ``''``. The columns of a row are joined with
``chr(31)``. Neither control character is expected in ledger data; a text value that contains one
could collide with the sentinel or the separator.
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp

from hashbisect.mapping import ColumnSpec, MappingError, TableMapping

NULL_SENTINEL_CODE = 30
SEPARATOR_CODE = 31
HASH_FUNCTION = "rowhash"
_WHITESPACE_CODES = (9, 10, 13, 32)

_TEXT = exp.DataType.build("text")
_BIGINT = exp.DataType.build("bigint")


def _chr(code: int) -> exp.Expression:
    return exp.Chr(expressions=[exp.Literal.number(code)])


def _lit(value: str) -> exp.Expression:
    return exp.Literal.string(value)


def _num(value: int) -> exp.Expression:
    return exp.Literal.number(value)


def _fn(name: str, *args: exp.Expression) -> exp.Expression:
    return exp.Anonymous(this=name, expressions=list(args))


def _to_text(expr: exp.Expression) -> exp.Expression:
    return exp.Cast(this=expr, to=_TEXT.copy())


def _native(spec: ColumnSpec, side: str) -> exp.Expression:
    return exp.column(spec.column_name(side), quoted=True)


def _rtrim_whitespace(expr: exp.Expression, dialect: str) -> exp.Expression:
    if dialect == "sqlite":
        return _fn("rtrim", expr, _fn("char", *[_num(c) for c in _WHITESPACE_CODES]))
    chars: exp.Expression = _chr(_WHITESPACE_CODES[0])
    for code in _WHITESPACE_CODES[1:]:
        chars = exp.DPipe(this=chars, expression=_chr(code))
    return _fn("rtrim", expr, chars)


def _timestamp_format(precision: str, dialect: str) -> str:
    if precision == "s":
        return "%Y-%m-%dT%H:%M:%SZ"
    # SQLite's %f is "SS.SSS"; DuckDB spells milliseconds %g after a literal seconds field.
    return "%Y-%m-%dT%H:%M:%fZ" if dialect == "sqlite" else "%Y-%m-%dT%H:%M:%S.%gZ"


def _timestamp_text(spec: ColumnSpec, side: str, dialect: str) -> exp.Expression:
    fmt = _lit(_timestamp_format(spec.effective_precision, dialect))
    col = _native(spec, side)
    physical = spec.physical(side)
    if dialect == "sqlite":
        if physical != "iso_text":
            raise MappingError(f"{spec.name}: SQLite stores timestamps as iso_text")
        # SQLite converts an ISO string with a +hh:mm suffix to UTC while parsing it.
        return _fn("strftime", fmt, col)
    instant = col if physical == "timestamptz" else exp.cast(col, exp.DataType.build("timestamptz"))
    return _fn("strftime", _fn("timezone", _lit("UTC"), instant), fmt)


def _date_text(spec: ColumnSpec, side: str, dialect: str) -> exp.Expression:
    fmt = _lit("%Y-%m-%d")
    col = _native(spec, side)
    physical = spec.physical(side)
    if dialect == "sqlite":
        if physical != "iso_text":
            raise MappingError(f"{spec.name}: SQLite stores dates as iso_text")
        return _fn("strftime", fmt, col)
    day = col if physical == "date" else exp.cast(col, exp.DataType.build("date"))
    return _fn("strftime", day, fmt)


def _money_minor(spec: ColumnSpec, side: str) -> exp.Expression:
    col = _native(spec, side)
    if spec.physical(side) == "minor_int":
        return col
    scaled = exp.Mul(this=col, expression=_num(10**spec.scale))
    return exp.Cast(this=exp.Round(this=scaled), to=_BIGINT.copy())


def _bool_text(spec: ColumnSpec, side: str) -> exp.Expression:
    col = _native(spec, side)
    truthy = exp.NEQ(this=col, expression=_num(0)) if spec.physical(side) == "int" else col
    return exp.Case(
        ifs=[
            exp.If(this=exp.Is(this=col.copy(), expression=exp.Null()), true=exp.Null()),
            exp.If(this=truthy, true=_lit("1")),
        ],
        default=_lit("0"),
    )


def comparable_expr(spec: ColumnSpec, side: str, dialect: str) -> exp.Expression:
    """The column's canonical value before NULL handling.

    Money and integer columns stay numeric (so ``--where "amount > 1000"`` compares minor units);
    every other type is the canonical text, which sorts the same way as the value.
    """
    logical = spec.logical
    if logical == "integer":
        return _native(spec, side)
    if logical == "money":
        return _money_minor(spec, side)
    if logical == "timestamp_utc":
        return _timestamp_text(spec, side, dialect)
    if logical == "date":
        return _date_text(spec, side, dialect)
    if logical == "bool":
        return _bool_text(spec, side)
    if spec.trim_trailing_whitespace:
        return _rtrim_whitespace(_native(spec, side), dialect)
    return _native(spec, side)


def column_text_expr(spec: ColumnSpec, side: str, dialect: str) -> exp.Expression:
    """Canonical text of one column; NULL maps to the sentinel."""
    return exp.Coalesce(
        this=_to_text(comparable_expr(spec, side, dialect)), expressions=[_chr(NULL_SENTINEL_CODE)]
    )


def row_text_expr(table: TableMapping, side: str, dialect: str) -> exp.Expression:
    """Canonical text of a whole row: key columns first, then the other columns.

    The key is part of the text on purpose. Without it, two rows that swap their values, or a
    row whose key changes while its values stay, leave ``(count, sum(rowhash))`` unchanged and
    would go unreported.
    """
    parts = [column_text_expr(c, side, dialect) for c in (*table.key_columns, *table.value_columns)]
    row = parts[0]
    for part in parts[1:]:
        row = exp.DPipe(this=exp.DPipe(this=row, expression=_chr(SEPARATOR_CODE)), expression=part)
    return row


def row_hash_expr(table: TableMapping, side: str, dialect: str) -> exp.Expression:
    return _fn(HASH_FUNCTION, row_text_expr(table, side, dialect))


def render(expr: exp.Expression, dialect: str) -> str:
    return expr.sql(dialect=dialect)


def where_expr(
    table: TableMapping, where: str | None, side: str, dialect: str
) -> exp.Expression | None:
    """Rewrite a predicate over logical column names into one over this side's physical columns.

    The same text is rewritten for source and target, so both sides are scoped identically.
    """
    if not where:
        return None
    try:
        tree = sqlglot.condition(where)
    except sqlglot.errors.ParseError as exc:
        raise MappingError(f"cannot parse --where {where!r}: {exc}") from exc

    def swap(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column):
            return comparable_expr(table.column(node.name), side, dialect)
        return node

    return tree.transform(swap)
