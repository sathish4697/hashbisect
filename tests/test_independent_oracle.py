"""An oracle that does not use the canonicaliser, the hash or the bisection.

It fetches raw physical values from both engines and compares logical values in Python:
``Decimal`` against ``Decimal``, aware ``datetime`` against aware ``datetime``, ``bool`` against
``bool`` and ``None`` against ``''`` strictly. If the SQL canonicaliser were wrong, ``diff`` and
this check would disagree.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from hashbisect.fullcompare import full_compare
from hashbisect.reconcile import Reconciler
from hashbisect.synth import PERIOD_WHERE

COLUMNS = ["account_id", "booking_date", "value_ts", "amount", "currency", "direction"]
COLUMNS += ["is_reversal", "memo"]


def _source_rows(adapter):
    sql = "SELECT posting_id, account_id, booking_date, value_ts, amount_minor, currency, "
    sql += "direction, is_reversal, memo FROM postings"
    out = {}
    for pid, acct, bdate, vts, minor, cur, direction, rev, memo in adapter.execute(sql):
        out[pid] = {
            "account_id": acct,
            "booking_date": date.fromisoformat(bdate),
            "value_ts": datetime.fromisoformat(vts),
            "amount": Decimal(minor) / 100,
            "currency": cur,
            "direction": direction,
            "is_reversal": bool(rev),
            "memo": memo,
        }
    return out


def _target_rows(adapter):
    # Text casts keep this free of any time zone or pytz handling; the parsing is done here.
    sql = "SELECT posting_id, account_id, CAST(booking_date AS VARCHAR), "
    sql += "CAST(value_ts AS VARCHAR), amount, currency, direction, is_reversal, memo FROM postings"
    out = {}
    for pid, acct, bdate, vts, amount, cur, direction, rev, memo in adapter.execute(sql):
        out[pid] = {
            "account_id": acct,
            "booking_date": date.fromisoformat(bdate),
            "value_ts": datetime.fromisoformat(vts),
            "amount": amount,
            "currency": cur,
            "direction": direction,
            "is_reversal": rev,
            "memo": memo,
        }
    return out


def _independent_diff(src, tgt, start=None, end=None):
    def scoped(rows):
        return {
            k: v
            for k, v in rows.items()
            if (start is None or v["booking_date"] >= start)
            and (end is None or v["booking_date"] < end)
        }

    s, t = scoped(_source_rows(src)), scoped(_target_rows(tgt))
    found = {}
    for pid in s.keys() - t.keys():
        found[("missing_in_target", pid)] = ()
    for pid in t.keys() - s.keys():
        found[("extra_in_target", pid)] = ()
    for pid in s.keys() & t.keys():
        cols = tuple(c for c in COLUMNS if s[pid][c] != t[pid][c])
        if cols:
            found[("value_mismatch", pid)] = cols
    return found


def test_raw_value_comparison_matches_diff_and_truth_in_period(injected):
    src, tgt = injected.open()
    independent = _independent_diff(src, tgt, date(2026, 3, 1), date(2026, 4, 1))
    diff = Reconciler(injected.table, src, tgt, where=PERIOD_WHERE).run()
    src.close()
    tgt.close()
    got = {(d.klass, d.key[0]): d.columns for d in diff.discrepancies}
    assert independent == got
    assert independent == injected.truth.expected()


def test_raw_value_comparison_matches_fullcompare_for_the_whole_table(injected):
    src, tgt = injected.open()
    independent = _independent_diff(src, tgt)
    oracle = full_compare(injected.table, src, tgt)
    src.close()
    tgt.close()
    assert independent == {(d.klass, d.key[0]): d.columns for d in oracle.discrepancies}
    assert independent == injected.truth.expected(include_out_of_period=True)


def test_raw_value_comparison_finds_nothing_in_the_clean_dataset(clean):
    src, tgt = clean.open()
    assert _independent_diff(src, tgt) == {}
    src.close()
    tgt.close()
