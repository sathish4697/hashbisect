"""Cost accounting: queries issued, rows fetched and elapsed time."""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from hashbisect.adapters import Adapter


@dataclass
class CostTracker:
    """Counts every query and every row it returned, by (side, kind)."""

    queries: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    rows: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    _started: float = field(default_factory=time.perf_counter)
    _elapsed: float | None = None

    def record(self, side: str, kind: str, n_rows: int) -> None:
        self.queries[(side, kind)] += 1
        self.rows[(side, kind)] += n_rows

    def stop(self) -> None:
        self._elapsed = time.perf_counter() - self._started

    @property
    def elapsed(self) -> float:
        return self._elapsed if self._elapsed is not None else time.perf_counter() - self._started

    @property
    def total_queries(self) -> int:
        return sum(self.queries.values())

    @property
    def total_rows(self) -> int:
        return sum(self.rows.values())

    def count(self, side: str, kind: str) -> int:
        return self.queries.get((side, kind), 0)

    def by_kind(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for (side, kind), n in sorted(self.queries.items()):
            out.setdefault(kind, {})[f"{side}_queries"] = n
            out[kind][f"{side}_rows"] = self.rows[(side, kind)]
        return out


class MeteredSide:
    """An adapter whose queries are charged to a tracker."""

    def __init__(self, side: str, adapter: Adapter, tracker: CostTracker) -> None:
        self.side = side
        self.adapter = adapter
        self.tracker = tracker

    def run(self, kind: str, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        rows = self.adapter.execute(sql, params)
        self.tracker.record(self.side, kind, len(rows))
        return rows
