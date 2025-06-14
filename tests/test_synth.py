from __future__ import annotations

import sqlite3

from hashbisect.synth import PERIOD_WHERE, SynthConfig, build_rows, generate, load_truth


def test_generation_is_deterministic():
    cfg = SynthConfig(accounts=100, postings=500, seed=3)
    assert build_rows(cfg) == build_rows(cfg)
    assert build_rows(cfg) != build_rows(SynthConfig(accounts=100, postings=500, seed=4))


def test_truth_counts_match_the_brief(injected):
    truth = load_truth(injected.root / "truth.json")
    inside = truth.in_period
    assert len(inside["missing_in_target"]) == 7
    assert len(inside["extra_in_target"]) == 3
    kinds = [tuple(cols) for cols in inside["value_mismatch"].values()]
    assert kinds.count(("amount",)) == 5
    assert kinds.count(("memo",)) == 3
    assert kinds.count(("value_ts",)) == 4
    assert len(inside["whitespace_memo"]) == 2
    assert len(inside["null_memo_to_empty"]) == 1
    assert (
        len(truth.out_of_period["missing_in_target"]) + len(truth.out_of_period["value_mismatch"])
        == 2
    )


def test_source_data_properties(injected):
    con = sqlite3.connect(injected.source_path)
    assert (
        con.execute("SELECT COUNT(*), COUNT(DISTINCT account_id) FROM postings").fetchone()[0]
        == 20_000
    )
    hot = con.execute("SELECT COUNT(*) FROM postings WHERE account_id = 1").fetchone()[0]
    assert 0.18 < hot / 20_000 < 0.22
    offsets = {r[0] for r in con.execute("SELECT DISTINCT substr(value_ts, 24) FROM postings")}
    assert offsets == {"+01:00", "+02:00"}
    # The offset changes exactly at the March DST switch.
    assert (
        con.execute("SELECT MAX(value_ts) FROM postings WHERE value_ts LIKE '%+01:00'")
        .fetchone()[0]
        .startswith("2026-03-29T01:")
    )
    nulls, empties = con.execute(
        "SELECT SUM(memo IS NULL), SUM(memo = '') FROM postings"
    ).fetchone()
    assert nulls > 1000 and empties > 1000
    assert con.execute("SELECT COUNT(*) FROM postings WHERE memo != rtrim(memo)").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM postings WHERE memo GLOB '*[^ -~]*'").fetchone()[0] > 0
    months = {r[0] for r in con.execute("SELECT DISTINCT substr(booking_date, 1, 7) FROM postings")}
    assert months == {"2026-02", "2026-03", "2026-04"}
    con.close()


def test_clean_generation_has_empty_truth(clean):
    assert clean.truth.expected(include_out_of_period=True) == {}


def test_generate_writes_all_files(tmp_path):
    generate(tmp_path / "x", SynthConfig(accounts=50, postings=300, seed=1))
    names = sorted(p.name for p in (tmp_path / "x").iterdir())
    assert names == ["mapping.toml", "source.sqlite", "target.duckdb", "truth.json"]
    assert "booking_date" in PERIOD_WHERE
