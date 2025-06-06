"""Bisection: find every differing row by comparing (count, checksum) over shrinking key ranges."""

from __future__ import annotations

from typing import Any

from hashbisect.adapters import Adapter
from hashbisect.cost import CostTracker, MeteredSide
from hashbisect.mapping import TableMapping
from hashbisect.model import EXTRA, MISMATCH, MISSING, CostSummary, Discrepancy, Result
from hashbisect.queries import Key, KeyRange, SidePlan

DEFAULT_SEGMENTS = 32
DEFAULT_LEAF_SIZE = 64
DEFAULT_FANOUT = 8
DETAIL_CHUNK = 50


class Reconciler:
    """Compares one table between a source and a target engine.

    The key range is cut at source key quantiles into ``segments`` pieces and each piece is
    summarised by ``(count, sum(rowhash))`` with a single GROUP BY query per engine. Pieces whose
    summaries differ are cut again into ``fanout`` pieces; once a piece holds at most
    ``leaf_size`` rows on both sides, its ``(key, rowhash)`` pairs are fetched and diffed in Python.
    """

    def __init__(
        self,
        table: TableMapping,
        source: Adapter,
        target: Adapter,
        where: str | None = None,
        segments: int = DEFAULT_SEGMENTS,
        leaf_size: int = DEFAULT_LEAF_SIZE,
        fanout: int = DEFAULT_FANOUT,
        measure_scope: bool = True,
    ) -> None:
        if segments < 2 or fanout < 2 or leaf_size < 1:
            raise ValueError("segments and fanout must be at least 2 and leaf_size at least 1")
        self.table = table
        self.where = where
        self.segments = segments
        self.leaf_size = leaf_size
        self.fanout = fanout
        self.measure_scope = measure_scope
        self._source_adapter = source
        self._target_adapter = target
        self._plans = {
            "source": SidePlan(table, "source", source.dialect, where),
            "target": SidePlan(table, "target", target.dialect, where),
        }
        self._tracker = CostTracker()
        self._src = MeteredSide("source", source, self._tracker)
        self._tgt = MeteredSide("target", target, self._tracker)
        self._found: list[Discrepancy] = []
        self._top: list[tuple[int, int]] = []
        self._max_depth = 0

    # -- public --------------------------------------------------------------------------------

    def run(self) -> Result:
        full = KeyRange()
        bounds = self._boundaries(self._src, "source", full, self.segments)
        self._compare(full, bounds, depth=0)
        self._tracker.stop()
        scope_s, scope_t = self._scope_sizes() if self.measure_scope else (None, None)
        return Result(
            method="bisect",
            table=self.table.name,
            key_names=self.table.keys,
            where=self.where,
            parameters={
                "segments": self.segments,
                "leaf_size": self.leaf_size,
                "fanout": self.fanout,
            },
            discrepancies=sorted(self._found, key=Discrepancy.sort_key),
            cost=CostSummary(
                queries=self._tracker.total_queries,
                rows_fetched=self._tracker.total_rows,
                elapsed_seconds=self._tracker.elapsed,
                by_kind=self._tracker.by_kind(),
                scope_rows_source=scope_s,
                scope_rows_target=scope_t,
            ),
            top_segments=self._top,
            max_depth=self._max_depth,
        )

    @property
    def tracker(self) -> CostTracker:
        return self._tracker

    # -- internals -----------------------------------------------------------------------------

    def _scope_sizes(self) -> tuple[int, int]:
        # Informational only, so it is not charged to the cost of the reconciliation.
        s = self._source_adapter.execute(self._plans["source"].count().sql)[0][0]
        t = self._target_adapter.execute(self._plans["target"].count().sql)[0][0]
        return int(s), int(t)

    def _boundaries(self, side: MeteredSide, name: str, rng: KeyRange, parts: int) -> list[Key]:
        q = self._plans[name].boundaries(rng, parts)
        return [tuple(row) for row in side.run("boundary", q.sql, q.params)]

    def _summaries(
        self, side: MeteredSide, name: str, rng: KeyRange, bounds: list[Key]
    ) -> dict[int, tuple[int, int]]:
        q = self._plans[name].checksum(rng, bounds)
        return {int(seg): (int(n), int(h)) for seg, n, h in side.run("checksum", q.sql, q.params)}

    def _compare(self, parent: KeyRange, bounds: list[Key], depth: int) -> None:
        self._max_depth = max(self._max_depth, depth)
        src = self._summaries(self._src, "source", parent, bounds)
        tgt = self._summaries(self._tgt, "target", parent, bounds)
        if depth == 0:
            self._top = [
                (src.get(i, (0, 0))[0], tgt.get(i, (0, 0))[0]) for i in range(len(bounds) + 1)
            ]
        for i in range(len(bounds) + 1):
            s = src.get(i, (0, 0))
            t = tgt.get(i, (0, 0))
            if s == t:
                continue
            seg = KeyRange(
                lo=bounds[i - 1] if i > 0 else parent.lo,
                hi=bounds[i] if i < len(bounds) else parent.hi,
            )
            if max(s[0], t[0]) <= self.leaf_size:
                self._leaf(seg)
                continue
            sub = self._split(seg, s[0], t[0])
            if sub:
                self._compare(seg, sub, depth + 1)
            else:
                self._leaf(seg)

    def _split(self, seg: KeyRange, n_source: int, n_target: int) -> list[Key]:
        """Cut points inside a segment, from the source unless the source side is already tiny."""
        if n_source > self.leaf_size or n_source >= n_target:
            sub = self._boundaries(self._src, "source", seg, self.fanout)
            if sub:
                return sub
        return self._boundaries(self._tgt, "target", seg, self.fanout)

    def _leaf(self, seg: KeyRange) -> None:
        sq = self._plans["source"].leaf_hashes(seg)
        tq = self._plans["target"].leaf_hashes(seg)
        n_keys = len(self.table.keys)
        src = {tuple(r[:n_keys]): r[n_keys] for r in self._src.run("leaf", sq.sql, sq.params)}
        tgt = {tuple(r[:n_keys]): r[n_keys] for r in self._tgt.run("leaf", tq.sql, tq.params)}
        mismatched: list[Key] = []
        for key in src.keys() - tgt.keys():
            self._found.append(Discrepancy(key, MISSING))
        for key in tgt.keys() - src.keys():
            self._found.append(Discrepancy(key, EXTRA))
        for key in src.keys() & tgt.keys():
            if src[key] != tgt[key]:
                mismatched.append(key)
        self._classify(sorted(mismatched))

    def _classify(self, keys: list[Key]) -> None:
        """Fetch the canonical columns of mismatched rows and name the ones that differ."""
        names = [c.name for c in self.table.value_columns]
        n_keys = len(self.table.keys)
        for start in range(0, len(keys), DETAIL_CHUNK):
            chunk = keys[start : start + DETAIL_CHUNK]
            sq = self._plans["source"].column_texts(chunk)
            tq = self._plans["target"].column_texts(chunk)
            src = {
                tuple(r[:n_keys]): r[n_keys:] for r in self._src.run("detail", sq.sql, sq.params)
            }
            tgt = {
                tuple(r[:n_keys]): r[n_keys:] for r in self._tgt.run("detail", tq.sql, tq.params)
            }
            for key in chunk:
                self._found.append(classify_mismatch(key, names, src.get(key), tgt.get(key)))


def classify_mismatch(
    key: Key, names: list[str], src: tuple[Any, ...] | None, tgt: tuple[Any, ...] | None
) -> Discrepancy:
    if src is None or tgt is None:
        # The row changed or vanished between the checksum and the detail fetch (the sides are
        # not read in one snapshot). It is still reported as a value_mismatch, with no columns
        # and no values, so the key is never silently dropped.
        return Discrepancy(key, MISMATCH)
    cols = tuple(n for n, a, b in zip(names, src, tgt, strict=True) if a != b)
    return Discrepancy(
        key,
        MISMATCH,
        cols,
        {n: a for n, a, b in zip(names, src, tgt, strict=True) if a != b},
        {n: b for n, a, b in zip(names, src, tgt, strict=True) if a != b},
    )
