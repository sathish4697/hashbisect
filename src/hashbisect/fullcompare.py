"""The cross-check oracle: fetch every in-scope row from both sides and compare in Python."""

from __future__ import annotations

from hashbisect.adapters import Adapter
from hashbisect.cost import CostTracker, MeteredSide
from hashbisect.mapping import TableMapping
from hashbisect.model import EXTRA, MISSING, CostSummary, Discrepancy, Result
from hashbisect.queries import SidePlan
from hashbisect.reconcile import classify_mismatch


def full_compare(
    table: TableMapping,
    source: Adapter,
    target: Adapter,
    where: str | None = None,
) -> Result:
    tracker = CostTracker()
    n_keys = len(table.keys)
    names = [c.name for c in table.value_columns]
    sq = SidePlan(table, "source", source.dialect, where).all_column_texts()
    tq = SidePlan(table, "target", target.dialect, where).all_column_texts()
    src = {
        tuple(r[:n_keys]): r[n_keys:]
        for r in MeteredSide("source", source, tracker).run("full", sq.sql)
    }
    tgt = {
        tuple(r[:n_keys]): r[n_keys:]
        for r in MeteredSide("target", target, tracker).run("full", tq.sql)
    }
    found: list[Discrepancy] = []
    for key in src.keys() - tgt.keys():
        found.append(Discrepancy(key, MISSING))
    for key in tgt.keys() - src.keys():
        found.append(Discrepancy(key, EXTRA))
    for key in src.keys() & tgt.keys():
        if src[key] != tgt[key]:
            found.append(classify_mismatch(key, names, src[key], tgt[key]))
    tracker.stop()
    return Result(
        method="fullcompare",
        table=table.name,
        key_names=table.keys,
        where=where,
        parameters={},
        discrepancies=sorted(found, key=Discrepancy.sort_key),
        cost=CostSummary(
            queries=tracker.total_queries,
            rows_fetched=tracker.total_rows,
            elapsed_seconds=tracker.elapsed,
            by_kind=tracker.by_kind(),
            scope_rows_source=len(src),
            scope_rows_target=len(tgt),
        ),
    )
