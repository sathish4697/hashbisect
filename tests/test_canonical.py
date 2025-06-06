from __future__ import annotations

import pytest

from hashbisect.adapters import DuckDBAdapter, SqliteAdapter
from hashbisect.canonical import (
    NULL_SENTINEL_CODE,
    SEPARATOR_CODE,
    column_text_expr,
    render,
    row_text_expr,
    where_expr,
)
from hashbisect.hashing import rowhash
from hashbisect.mapping import parse_mapping

SEP = chr(SEPARATOR_CODE)
NULL = chr(NULL_SENTINEL_CODE)

MAPPING = """
[tables.t]
keys = ["id"]
[[tables.t.columns]]
name = "id"
type = "integer"
[[tables.t.columns]]
name = "amt"
type = "money"
[[tables.t.columns]]
name = "ts"
type = "timestamp_utc"
[[tables.t.columns]]
name = "d"
type = "date"
[[tables.t.columns]]
name = "flag"
type = "bool"
[[tables.t.columns]]
name = "memo"
type = "text"
"""

# (id, source amount minor units, source ts, date, flag, memo) and the target twin of each.
SOURCE_ROWS = [
    (1, 0, "2026-03-29T01:59:59.999+01:00", "2026-03-29", 0, None),
    (2, -10, "2026-03-29T03:00:00.000+02:00", "2026-03-29", 1, ""),
    (3, 1234567, "2026-10-25T02:30:00.250+01:00", "2026-10-25", 1, "Zürich ✓ 東京"),
    (4, 5, "2026-07-01T12:00:00.000+02:00", "2026-07-01", 0, "trail  "),
]
TARGET_ROWS = [
    (1, "0.00", "2026-03-29 00:59:59.999+00", "2026-03-29", False, None),
    (2, "-0.10", "2026-03-29 01:00:00+00", "2026-03-29", True, ""),
    (3, "12345.67", "2026-10-25 01:30:00.25+00", "2026-10-25", True, "Zürich ✓ 東京"),
    (4, "0.05", "2026-07-01 10:00:00+00", "2026-07-01", False, "trail  "),
]
EXPECTED = [
    ("1", "0", "2026-03-29T00:59:59.999Z", "2026-03-29", "0", NULL),
    ("2", "-10", "2026-03-29T01:00:00.000Z", "2026-03-29", "1", ""),
    ("3", "1234567", "2026-10-25T01:30:00.250Z", "2026-10-25", "1", "Zürich ✓ 東京"),
    ("4", "5", "2026-07-01T10:00:00.000Z", "2026-07-01", "0", "trail  "),
]


@pytest.fixture()
def engines():
    table = parse_mapping(MAPPING).table("t")
    src = SqliteAdapter(":memory:")
    src.execute(
        "CREATE TABLE t (id INTEGER PRIMARY KEY, amt INTEGER, ts TEXT, d TEXT, "
        "flag INTEGER, memo TEXT)"
    )
    for row in SOURCE_ROWS:
        src.execute("INSERT INTO t VALUES (?,?,?,?,?,?)", row)
    tgt = DuckDBAdapter(":memory:")
    tgt.execute(
        "CREATE TABLE t (id BIGINT, amt DECIMAL(18,2), ts TIMESTAMPTZ, d DATE, "
        "flag BOOLEAN, memo VARCHAR)"
    )
    for row in TARGET_ROWS:
        tgt.execute(
            "INSERT INTO t VALUES (?, CAST(? AS DECIMAL(18,2)), CAST(? AS TIMESTAMPTZ), "
            "CAST(? AS DATE), ?, ?)",
            row,
        )
    yield table, src, tgt
    src.close()
    tgt.close()


def _canonical_rows(table, adapter, side):
    expr = render(row_text_expr(table, side, adapter.dialect), adapter.dialect)
    return dict(adapter.execute(f"SELECT id, {expr} FROM t ORDER BY id"))


def test_canonical_strings_identical_on_both_dialects(engines):
    table, src, tgt = engines
    expected = {i + 1: SEP.join(parts) for i, parts in enumerate(EXPECTED)}
    assert _canonical_rows(table, src, "source") == expected
    assert _canonical_rows(table, tgt, "target") == expected


def test_decimals_cover_zero_negative_fraction_and_large(engines):
    table, src, tgt = engines
    col = table.column("amt")
    for adapter, side in ((src, "source"), (tgt, "target")):
        expr = render(column_text_expr(col, side, adapter.dialect), adapter.dialect)
        assert [r[0] for r in adapter.execute(f"SELECT {expr} FROM t ORDER BY id")] == [
            "0",
            "-10",
            "1234567",
            "5",
        ]


def test_dst_change_maps_to_continuous_utc(engines):
    table, src, _ = engines
    ts = table.column("ts")
    expr = render(column_text_expr(ts, "source", "sqlite"), "sqlite")
    values = [r[0] for r in src.execute(f"SELECT {expr} FROM t WHERE id IN (1, 2) ORDER BY id")]
    # 01:59:59.999+01:00 and 03:00:00.000+02:00 are one millisecond apart in UTC.
    assert values == ["2026-03-29T00:59:59.999Z", "2026-03-29T01:00:00.000Z"]


def test_null_and_empty_string_are_distinct(engines):
    table, src, tgt = engines
    assert rowhash(NULL) != rowhash("")
    col = table.column("memo")
    expr = render(column_text_expr(col, "target", "duckdb"), "duckdb")
    assert tgt.execute(f"SELECT {expr} FROM t WHERE id IN (1, 2) ORDER BY id") == [
        (NULL,),
        ("",),
    ]


def test_rowhash_identical_in_both_engines_and_python(engines):
    _, src, tgt = engines
    text = "Zürich ✓ 東京"
    expected = rowhash(text)
    assert src.execute("SELECT rowhash(?)", (text,)) == [(expected,)]
    assert tgt.execute("SELECT rowhash(?)", (text,)) == [(expected,)]
    assert rowhash("a") == int("0cc175b9c0", 16)  # first 40 bits of md5("a")
    assert 0 <= rowhash("anything") < 2**40


def test_trailing_whitespace_tolerance_changes_only_that_column(engines):
    table, src, tgt = engines
    loose = table.with_column("memo", trim_trailing_whitespace=True)
    col = loose.column("memo")
    for adapter, side in ((src, "source"), (tgt, "target")):
        expr = render(column_text_expr(col, side, adapter.dialect), adapter.dialect)
        got = [r[0] for r in adapter.execute(f"SELECT {expr} FROM t ORDER BY id")]
        assert got == [NULL, "", "Zürich ✓ 東京", "trail"]


def test_truncate_timestamp_to_seconds(engines):
    table, src, tgt = engines
    col = table.with_column("ts", truncate_timestamp_to="s").column("ts")
    for adapter, side in ((src, "source"), (tgt, "target")):
        expr = render(column_text_expr(col, side, adapter.dialect), adapter.dialect)
        got = [r[0] for r in adapter.execute(f"SELECT {expr} FROM t ORDER BY id")]
        assert got[0] == "2026-03-29T00:59:59Z"
        assert got[2] == "2026-10-25T01:30:00Z"


def test_text_timestamp_on_duckdb_side_matches_timestamptz():
    """A (iso_text, iso_text) pair renders differently per dialect but gives the same text."""
    text_ts = MAPPING.replace(
        'name = "ts"\ntype',
        'name = "ts"\nsource_physical = "iso_text"\ntarget_physical = "iso_text"\ntype',
    )
    table = parse_mapping(text_ts).table("t")
    con = DuckDBAdapter(":memory:")
    con.execute("CREATE TABLE t (ts VARCHAR)")
    con.execute("INSERT INTO t VALUES ('2026-03-29T03:00:00.000+02:00')")
    expr = render(column_text_expr(table.column("ts"), "target", "duckdb"), "duckdb")
    assert con.execute(f"SELECT {expr} FROM t") == [("2026-03-29T01:00:00.000Z",)]
    con.close()


def test_where_is_rewritten_per_side(engines):
    table, src, tgt = engines
    pred = "d >= '2026-07-01' AND amt > 0 AND id <> 99"
    s = render(where_expr(table, pred, "source", "sqlite"), "sqlite")
    t = render(where_expr(table, pred, "target", "duckdb"), "duckdb")
    assert [r[0] for r in src.execute(f"SELECT id FROM t WHERE {s} ORDER BY id")] == [3, 4]
    assert [r[0] for r in tgt.execute(f"SELECT id FROM t WHERE {t} ORDER BY id")] == [3, 4]
    assert "STRFTIME" in s and "STRFTIME" in t
