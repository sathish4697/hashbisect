"""Result types shared by the bisection, the full-compare oracle and the reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

MISSING = "missing_in_target"
EXTRA = "extra_in_target"
MISMATCH = "value_mismatch"
CLASSES = (MISSING, EXTRA, MISMATCH)


@dataclass(frozen=True)
class Discrepancy:
    key: tuple[Any, ...]
    klass: str
    columns: tuple[str, ...] = ()
    source_values: dict[str, str] | None = None
    target_values: dict[str, str] | None = None

    def sort_key(self) -> tuple[Any, ...]:
        return (self.key, self.klass)


@dataclass
class CostSummary:
    queries: int
    rows_fetched: int
    elapsed_seconds: float
    by_kind: dict[str, dict[str, int]]
    scope_rows_source: int | None = None
    scope_rows_target: int | None = None


@dataclass
class Result:
    method: str  # "bisect" or "fullcompare"
    table: str
    key_names: tuple[str, ...]
    where: str | None
    parameters: dict[str, int]
    discrepancies: list[Discrepancy]
    cost: CostSummary
    top_segments: list[tuple[int, int]] = field(default_factory=list)
    max_depth: int = 0
    oracle: CostSummary | None = None
    oracle_agrees: bool | None = None

    def key_set(self) -> set[tuple[str, tuple[Any, ...]]]:
        return {(d.klass, d.key) for d in self.discrepancies}

    def columns_by_key(self) -> dict[tuple[Any, ...], tuple[str, ...]]:
        return {d.key: d.columns for d in self.discrepancies if d.klass == MISMATCH}

    def counts_by_class(self) -> dict[str, int]:
        return {k: sum(1 for d in self.discrepancies if d.klass == k) for k in CLASSES}

    def counts_by_column(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for d in self.discrepancies:
            for col in d.columns:
                out[col] = out.get(col, 0) + 1
        return dict(sorted(out.items()))
