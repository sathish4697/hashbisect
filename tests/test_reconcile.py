from __future__ import annotations

import pytest
from conftest import LEAF

from hashbisect.adapters import DuckDBAdapter, SqliteAdapter
from hashbisect.fullcompare import full_compare
from hashbisect.mapping import parse_mapping
from hashbisect.model import EXTRA, MISMATCH, MISSING
from hashbisect.reconcile import Reconciler
from hashbisect.synth import PERIOD_WHERE


def _as_expected(result):
    return {(d.klass, d.key[0]): d.columns for d in result.discrepancies}


@pytest.fixture()
def injected_run(injected):
    src, tgt = injected.open()
    result = Reconciler(injected.table, src, tgt, where=PERIOD_WHERE).run()
    yield injected, result
    src.close()
    tgt.close()


def test_zero_diff_run_has_no_discrepancies_and_no_recursion(clean):
    src, tgt = clean.open()
    result = Reconciler(clean.table, src, tgt).run()
    src.close()
    tgt.close()
    assert result.discrepancies == []
    assert result.max_depth == 0
    # Boundaries come from the source only; then one checksum query per engine and nothing else.
    kinds = result.cost.by_kind
    assert set(kinds) == {"boundary", "checksum"}
    assert kinds["boundary"] == {"source_queries": 1, "source_rows": 31}
    assert kinds["checksum"]["source_queries"] == 1
    assert kinds["checksum"]["target_queries"] == 1
    assert result.cost.queries == 3


def test_every_row_has_a_different_physical_representation(clean):
    src, tgt = clean.open()
    assert src.execute(
        "SELECT typeof(amount_minor), typeof(is_reversal) FROM postings LIMIT 1"
    ) == [("integer", "integer")]
    assert tgt.execute(
        "SELECT typeof(amount), typeof(is_reversal), typeof(value_ts) FROM postings LIMIT 1"
    ) == [("DECIMAL(18,2)", "BOOLEAN", "TIMESTAMP WITH TIME ZONE")]
    src.close()
    tgt.close()


def test_injected_run_reports_exactly_the_truth(injected_run):
    ds, result = injected_run
    expected = ds.truth.expected()
    assert len(expected) == 22
    assert _as_expected(result) == expected
    assert result.counts_by_class() == {MISSING: 7, EXTRA: 3, MISMATCH: 12}
    assert result.counts_by_column() == {"amount": 5, "memo": 3, "value_ts": 4}


def test_out_of_period_differences_are_excluded_by_the_filter(injected_run):
    ds, result = injected_run
    reported = {k for _, k in _as_expected(result)}
    outside = ds.truth.out_of_period
    assert len(outside["missing_in_target"]) == 1
    assert len(outside["value_mismatch"]) == 1
    leaked = set(outside["missing_in_target"]) | {int(k) for k in outside["value_mismatch"]}
    assert not leaked & reported


def test_rows_fetched_stay_within_leaf_bound(injected_run):
    _, result = injected_run
    bound = 2 * LEAF * 22
    assert bound == 2816
    assert result.cost.rows_fetched <= bound
    in_scope = result.cost.scope_rows_source + result.cost.scope_rows_target
    assert result.cost.rows_fetched < 0.2 * in_scope


@pytest.mark.parametrize("leaf", [8, 16, 128])
def test_bound_holds_for_other_leaf_sizes(injected, leaf):
    src, tgt = injected.open()
    result = Reconciler(injected.table, src, tgt, where=PERIOD_WHERE, leaf_size=leaf).run()
    src.close()
    tgt.close()
    assert _as_expected(result) == injected.truth.expected()
    leaf_rows = sum(result.cost.by_kind["leaf"][k] for k in ("source_rows", "target_rows"))
    assert leaf_rows <= 2 * leaf * 22
    assert result.cost.rows_fetched < 0.2 * (
        result.cost.scope_rows_source + result.cost.scope_rows_target
    )


def test_rows_fetched_do_not_grow_with_table_size(injected, clean, tmp_path):
    """Same number of differences in a table 4x larger costs about the same."""
    from hashbisect.synth import SynthConfig, generate

    big = tmp_path / "big"
    generate(big, SynthConfig(accounts=3000, postings=80_000, seed=7, inject=True))
    small = injected
    costs = []
    for root, table in ((small.root, small.table), (big, small.table)):
        from hashbisect.adapters import open_adapter

        src = open_adapter("sqlite", root / "source.sqlite")
        tgt = open_adapter("duckdb", root / "target.duckdb")
        res = Reconciler(table, src, tgt, where=PERIOD_WHERE).run()
        assert len(res.discrepancies) == 22
        costs.append(res.cost.rows_fetched)
        src.close()
        tgt.close()
    assert costs[1] <= 2 * LEAF * 22
    assert costs[1] < 2 * costs[0]


def test_trim_tolerance_removes_only_whitespace_mismatches(injected):
    src, tgt = injected.open()
    table = injected.table.with_column("memo", trim_trailing_whitespace=True)
    result = Reconciler(table, src, tgt, where=PERIOD_WHERE).run()
    src.close()
    tgt.close()
    truth = injected.truth
    expected = dict(truth.expected())
    for pid in truth.in_period["whitespace_memo"]:
        del expected[("value_mismatch", pid)]
    assert len(expected) == 20
    assert _as_expected(result) == expected
    (nulled,) = truth.in_period["null_memo_to_empty"]
    assert result.columns_by_key()[(nulled,)] == ("memo",)


def test_timezone_shifted_rows_differ_in_value_ts_only(injected_run):
    ds, result = injected_run
    by_key = result.columns_by_key()
    shifted = [
        int(k) for k, cols in ds.truth.in_period["value_mismatch"].items() if cols == ["value_ts"]
    ]
    assert len(shifted) == 4
    for pid in shifted:
        assert by_key[(pid,)] == ("value_ts",)
    sample = next(d for d in result.discrepancies if d.key == (shifted[0],))
    s, t = sample.source_values["value_ts"], sample.target_values["value_ts"]
    assert s[14:] == t[14:]  # same minutes, seconds and milliseconds
    assert s[11:13] != t[11:13] or s[:10] != t[:10]  # but an hour apart


def test_composite_key_gives_the_same_discrepancy_set(injected):
    src, tgt = injected.open()
    table = injected.table.with_keys(("account_id", "posting_id"))
    result = Reconciler(table, src, tgt, where=PERIOD_WHERE).run()
    src.close()
    tgt.close()
    got = {(d.klass, d.key[1]): d.columns for d in result.discrepancies}
    assert got == injected.truth.expected()
    assert result.key_names == ("account_id", "posting_id")


@pytest.mark.parametrize("keys", [("posting_id",), ("account_id", "posting_id")])
def test_quantile_segments_are_balanced_despite_the_hot_account(injected, keys):
    src, tgt = injected.open()
    table = injected.table.with_keys(keys)
    result = Reconciler(table, src, tgt).run()
    # The hot account holds about 20% of the rows, which would dominate any split by account.
    hot = src.execute("SELECT COUNT(*) FROM postings WHERE account_id = 1")[0][0]
    src.close()
    tgt.close()
    assert hot / 20_000 > 0.18
    sizes = [s for s, _ in result.top_segments]
    assert len(sizes) == 32
    assert sum(sizes) == 20_000
    assert max(sizes) <= 2 * (sum(sizes) / len(sizes))
    assert max(sizes) - min(sizes) <= 1


def test_fullcompare_and_diff_agree_with_and_without_the_period(injected):
    for where in (PERIOD_WHERE, None):
        src, tgt = injected.open()
        diff = Reconciler(injected.table, src, tgt, where=where).run()
        oracle = full_compare(injected.table, src, tgt, where=where)
        src.close()
        tgt.close()
        assert diff.key_set() == oracle.key_set()
        assert diff.columns_by_key() == oracle.columns_by_key()
        expected = injected.truth.expected(include_out_of_period=where is None)
        assert _as_expected(oracle) == expected
        assert len(expected) == (22 if where else 24)
    assert oracle.cost.queries == 2
    assert oracle.cost.scope_rows_source == 20_000
    assert oracle.cost.scope_rows_target == 20_000 - 8 + 3
    assert oracle.cost.rows_fetched == 20_000 + 19_995


def test_diff_costs_far_less_than_fullcompare(injected_run, injected):
    _, result = injected_run
    src, tgt = injected.open()
    oracle = full_compare(injected.table, src, tgt, where=PERIOD_WHERE)
    src.close()
    tgt.close()
    assert result.cost.rows_fetched < oracle.cost.rows_fetched / 5


# -- edge cases on small hand-built tables ---------------------------------------------------

SMALL_MAPPING = """
[tables.accts]
keys = ["code"]
[[tables.accts.columns]]
name = "code"
type = "text"
[[tables.accts.columns]]
name = "balance"
type = "money"
[[tables.accts.columns]]
name = "label"
type = "text"
"""


@pytest.fixture()
def small():
    opened = []

    def build(source_rows, target_rows):
        table, src, tgt = _build_small(source_rows, target_rows)
        opened.extend([src, tgt])
        return table, src, tgt

    yield build
    for adapter in opened:
        adapter.close()


def _build_small(source_rows, target_rows):
    table = parse_mapping(SMALL_MAPPING).table("accts")
    src = SqliteAdapter(":memory:")
    src.execute("CREATE TABLE accts (code TEXT PRIMARY KEY, balance INTEGER, label TEXT)")
    for r in source_rows:
        src.execute("INSERT INTO accts VALUES (?,?,?)", r)
    tgt = DuckDBAdapter(":memory:")
    tgt.execute("CREATE TABLE accts (code VARCHAR, balance DECIMAL(18,2), label VARCHAR)")
    for code, minor, label in target_rows:
        tgt.execute(
            "INSERT INTO accts VALUES (?, CAST(? AS DECIMAL(18,2)) / 100, ?)", (code, minor, label)
        )
    return table, src, tgt


def _rows(n):
    return [(f"A{i:05d}", i * 7, f"label {i}") for i in range(n)]


def test_text_keys_and_money_changes(small):
    rows = _rows(600)
    target = list(rows)
    target[10] = ("A00010", 71, "label 10")  # balance +1 minor unit
    target[500] = ("A00500", 3500, "other")  # label differs
    del target[300]
    table, src, tgt = small(rows, target)
    result = Reconciler(table, src, tgt, leaf_size=16).run()
    assert [(d.klass, d.key[0], d.columns) for d in result.discrepancies] == [
        (MISMATCH, "A00010", ("balance",)),
        (MISSING, "A00300", ()),
        (MISMATCH, "A00500", ("label",)),
    ]
    assert result.max_depth >= 1


def test_all_rows_extra_when_source_is_empty(small):
    table, src, tgt = small([], _rows(500))
    result = Reconciler(table, src, tgt, leaf_size=16).run()
    assert result.counts_by_class() == {MISSING: 0, EXTRA: 500, MISMATCH: 0}


def test_all_rows_missing_when_target_is_empty(small):
    table, src, tgt = small(_rows(500), [])
    result = Reconciler(table, src, tgt, leaf_size=16).run()
    assert result.counts_by_class() == {MISSING: 500, EXTRA: 0, MISMATCH: 0}


def test_both_sides_empty_is_clean(small):
    table, src, tgt = small([], [])
    result = Reconciler(table, src, tgt).run()
    assert result.discrepancies == []
    assert result.top_segments == [(0, 0)]


def test_many_extras_in_one_range_still_terminate(small):
    rows = _rows(100)
    extras = [(f"A00050x{i:03d}", i, "extra") for i in range(200)]
    table, src, tgt = small(rows, rows + extras)
    result = Reconciler(table, src, tgt, leaf_size=8).run()
    assert result.counts_by_class() == {MISSING: 0, EXTRA: 200, MISMATCH: 0}


def test_invalid_parameters_are_rejected(small):
    table, src, tgt = small([], [])
    with pytest.raises(ValueError):
        Reconciler(table, src, tgt, segments=1)


def test_values_swapped_between_two_keys_in_one_segment_are_found(small):
    rows = _rows(600)
    target = list(rows)
    # Same multiset of values in the same segment: only the key ties a value to its row.
    target[100] = ("A00100", rows[101][1], rows[101][2])
    target[101] = ("A00101", rows[100][1], rows[100][2])
    table, src, tgt = small(rows, target)
    result = Reconciler(table, src, tgt, segments=2, leaf_size=16).run()
    assert [(d.klass, d.key[0], d.columns) for d in result.discrepancies] == [
        (MISMATCH, "A00100", ("balance", "label")),
        (MISMATCH, "A00101", ("balance", "label")),
    ]


def test_key_rename_with_unchanged_values_is_found(small):
    rows = _rows(600)
    target = list(rows)
    target[250] = ("A00250x", rows[250][1], rows[250][2])
    table, src, tgt = small(rows, target)
    result = Reconciler(table, src, tgt, segments=2, leaf_size=16).run()
    assert [(d.klass, d.key[0]) for d in result.discrepancies] == [
        (MISSING, "A00250"),
        (EXTRA, "A00250x"),
    ]


def test_swapped_values_between_postings_are_found(injected, tmp_path):
    """Swap every non-key column of two neighbouring postings in the target."""
    import shutil

    from hashbisect.adapters import open_adapter

    shutil.copy(injected.target_path, tmp_path / "t.duckdb")
    con = open_adapter("duckdb", tmp_path / "t.duckdb", read_only=False)
    a, b = 14500, 14501
    cols = "account_id booking_date value_ts amount currency direction is_reversal memo".split()
    assign = ", ".join(f"{c} = s.{c}" for c in cols)
    con.execute("CREATE TEMP TABLE sw AS SELECT * FROM postings WHERE posting_id IN (?, ?)", (a, b))
    for dst, src_id in ((a, b), (b, a)):
        con.execute(
            f"UPDATE postings SET {assign} FROM sw s "
            "WHERE postings.posting_id = ? AND s.posting_id = ?",
            (dst, src_id),
        )
    con.close()
    src = open_adapter("sqlite", injected.source_path)
    tgt = open_adapter("duckdb", tmp_path / "t.duckdb")
    result = Reconciler(injected.table, src, tgt, segments=2).run()
    src.close()
    tgt.close()
    got = {d.key[0] for d in result.discrepancies if d.klass == MISMATCH}
    assert {a, b} <= got


def test_row_that_vanishes_before_the_detail_fetch_is_reported_without_columns():
    from hashbisect.reconcile import classify_mismatch

    d = classify_mismatch(("k",), ["a", "b"], ("1", "2"), None)
    assert (d.klass, d.key, d.columns, d.source_values, d.target_values) == (
        MISMATCH,
        ("k",),
        (),
        None,
        None,
    )
