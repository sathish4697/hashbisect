from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from hashbisect.cli import app
from hashbisect.reconcile import Reconciler
from hashbisect.report import to_dict, to_json, to_markdown
from hashbisect.synth import PERIOD_WHERE

runner = CliRunner()


def _args(ds, *extra):
    return [
        "-m",
        str(ds.mapping_path),
        "--source",
        str(ds.source_path),
        "--target",
        str(ds.target_path),
        *extra,
    ]


@pytest.fixture(scope="module")
def result(injected):
    src, tgt = injected.open()
    res = Reconciler(injected.table, src, tgt, where=PERIOD_WHERE).run()
    src.close()
    tgt.close()
    return res


def test_markdown_report_sections(result):
    text = to_markdown(result)
    assert "## Discrepancies: 22" in text
    assert "| missing_in_target | 7 |" in text
    assert "| value_mismatch | 12 |" in text
    assert "| value_ts | 4 |" in text
    assert "## Sample keys" in text and "## Cost" in text
    assert "rows fetched" in text


def test_json_report_structure(result, injected):
    doc = json.loads(to_json(result))
    assert doc["counts_by_class"] == {
        "missing_in_target": 7,
        "extra_in_target": 3,
        "value_mismatch": 12,
    }
    assert doc["counts_by_column"] == {"amount": 5, "memo": 3, "value_ts": 4}
    assert len(doc["discrepancies"]) == 22
    mismatch = next(d for d in doc["discrepancies"] if d["class"] == "value_mismatch")
    assert set(mismatch) == {"key", "class", "columns", "source", "target"}
    assert doc["cost"]["rows_fetched"] == result.cost.rows_fetched
    assert len(doc["top_segments"]) == 32
    assert to_dict(result)["where"] == PERIOD_WHERE


def test_cli_diff_exit_code_and_reports(injected, tmp_path):
    out_json, out_md = tmp_path / "r.json", tmp_path / "r.md"
    res = runner.invoke(
        app,
        [
            "diff",
            *_args(injected, "--where", PERIOD_WHERE, "--with-fullcompare"),
            "--json",
            str(out_json),
            "--markdown",
            str(out_md),
        ],
    )
    assert res.exit_code == 1
    assert "identical discrepancy set" in res.output
    assert json.loads(out_json.read_text())["fullcompare"]["agrees"] is True
    assert out_md.read_text().startswith("# Reconciliation report: postings")


def test_cli_diff_exit_zero_when_clean(clean):
    res = runner.invoke(app, ["diff", *_args(clean)])
    assert res.exit_code == 0
    assert "## Discrepancies: 0" in res.output


def test_cli_composite_key_override(injected):
    res = runner.invoke(
        app,
        [
            "diff",
            *_args(injected, "--where", PERIOD_WHERE, "--key", "account_id", "--key", "posting_id"),
        ],
    )
    assert res.exit_code == 1
    assert "Key: account_id, posting_id" in res.output
    assert "| value_mismatch | 12 |" in res.output


def test_cli_fullcompare_matches_diff_without_filter(injected):
    res = runner.invoke(app, ["fullcompare", *_args(injected)])
    assert res.exit_code == 1
    assert "## Discrepancies: 24" in res.output
    assert "2 queries" in res.output


def test_cli_explain_canonical_prints_both_dialects(injected):
    res = runner.invoke(
        app,
        [
            "explain-canonical",
            "-m",
            str(injected.mapping_path),
            "--table",
            "postings",
            "--column",
            "value_ts",
        ],
    )
    assert res.exit_code == 0
    assert "sqlite" in res.output and "duckdb" in res.output
    assert "%Y-%m-%dT%H:%M:%fZ" in res.output
    assert "TIMEZONE('UTC'" in res.output


def test_cli_errors_exit_with_code_two(injected):
    bad_table = runner.invoke(app, ["diff", *_args(injected, "--table", "nope")])
    assert bad_table.exit_code == 2
    bad_column = runner.invoke(
        app, ["explain-canonical", "-m", str(injected.mapping_path), "--column", "nope"]
    )
    assert bad_column.exit_code == 2
    bad_where = runner.invoke(app, ["diff", *_args(injected, "--where", "no_such_col = 1")])
    assert bad_where.exit_code == 2


def test_cli_generate(tmp_path):
    res = runner.invoke(
        app, ["generate", "--out", str(tmp_path / "g"), "--postings", "400", "--accounts", "40"]
    )
    assert res.exit_code == 0, res.output
    assert (tmp_path / "g" / "truth.json").exists()


def test_null_sentinel_is_shown_as_null(injected, result):
    nulled = injected.truth.in_period["null_memo_to_empty"][0]
    doc = json.loads(to_json(result))
    entry = next(d for d in doc["discrepancies"] if d["key"] == {"posting_id": nulled})
    assert entry["source"] == {"memo": None}
    assert entry["target"] == {"memo": ""}
    assert "\u001e" not in to_markdown(result)
