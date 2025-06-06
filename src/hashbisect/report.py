"""JSON and Markdown reports."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from hashbisect.canonical import NULL_SENTINEL_CODE
from hashbisect.model import CLASSES, MISMATCH, CostSummary, Discrepancy, Result

SAMPLE_COUNT = 5


def _key_text(key: tuple[Any, ...]) -> str:
    return str(key[0]) if len(key) == 1 else "(" + ", ".join(str(k) for k in key) + ")"


def _display(value: str | None) -> str | None:
    """The NULL sentinel is an internal marker; reports show it as NULL."""
    return None if value == chr(NULL_SENTINEL_CODE) else value


def _display_map(values: dict[str, str] | None) -> dict[str, str | None] | None:
    return None if values is None else {k: _display(v) for k, v in values.items()}


def _quote(value: str) -> str:
    shown = _display(value)
    return "NULL" if shown is None else json.dumps(shown, ensure_ascii=False)


def _cost_dict(cost: CostSummary) -> dict[str, Any]:
    return asdict(cost)


def _discrepancy_dict(d: Discrepancy, key_names: tuple[str, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "key": dict(zip(key_names, d.key, strict=True)),
        "class": d.klass,
    }
    if d.klass == MISMATCH:
        out["columns"] = list(d.columns)
        out["source"] = _display_map(d.source_values)
        out["target"] = _display_map(d.target_values)
    return out


def to_dict(result: Result) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "method": result.method,
        "table": result.table,
        "key": list(result.key_names),
        "where": result.where,
        "parameters": result.parameters,
        "counts_by_class": result.counts_by_class(),
        "counts_by_column": result.counts_by_column(),
        "cost": _cost_dict(result.cost),
        "discrepancies": [_discrepancy_dict(d, result.key_names) for d in result.discrepancies],
    }
    if result.top_segments:
        doc["top_segments"] = [{"source_rows": s, "target_rows": t} for s, t in result.top_segments]
    if result.oracle is not None:
        doc["fullcompare"] = {"cost": _cost_dict(result.oracle), "agrees": result.oracle_agrees}
    return doc


def to_json(result: Result) -> str:
    return json.dumps(to_dict(result), indent=2, default=str)


def _cost_line(cost: CostSummary) -> str:
    size = ""
    if cost.scope_rows_source is not None and cost.scope_rows_target is not None:
        total = cost.scope_rows_source + cost.scope_rows_target
        pct = 100 * cost.rows_fetched / total if total else 0.0
        size = f" of {total:,} in scope ({pct:.1f}%)"
    return (
        f"{cost.queries:,} queries, {cost.rows_fetched:,} rows fetched{size}, "
        f"{cost.elapsed_seconds:.2f} s"
    )


def to_markdown(result: Result) -> str:
    counts = result.counts_by_class()
    total = sum(counts.values())
    lines = [f"# Reconciliation report: {result.table}", ""]
    lines.append(f"- Method: {result.method}")
    lines.append(f"- Key: {', '.join(result.key_names)}")
    lines.append(f"- Scope: {result.where or 'whole table'}")
    if result.parameters:
        params = ", ".join(f"{k}={v}" for k, v in result.parameters.items())
        lines.append(f"- Parameters: {params}")
    lines += ["", f"## Discrepancies: {total}", "", "| Class | Count |", "| --- | ---: |"]
    lines += [f"| {k} | {counts[k]} |" for k in CLASSES]
    by_col = result.counts_by_column()
    if by_col:
        lines += ["", "Value mismatches by column:", "", "| Column | Rows |", "| --- | ---: |"]
        lines += [f"| {c} | {n} |" for c, n in by_col.items()]

    lines += ["", "## Sample keys", ""]
    any_sample = False
    for klass in CLASSES:
        group = [d for d in result.discrepancies if d.klass == klass][:SAMPLE_COUNT]
        if not group:
            continue
        any_sample = True
        lines.append(f"{klass}:")
        lines.append("")
        if klass == MISMATCH:
            lines += [
                "| Key | Column | Source (canonical) | Target (canonical) |",
                "| --- | --- | --- | --- |",
            ]
            for d in group:
                for col in d.columns:
                    lines.append(
                        f"| {_key_text(d.key)} | {col} | "
                        f"{_quote((d.source_values or {})[col])} | "
                        f"{_quote((d.target_values or {})[col])} |"
                    )
        else:
            lines.append(", ".join(_key_text(d.key) for d in group))
        lines.append("")
    if not any_sample:
        lines += ["None.", ""]

    lines += ["## Cost", "", f"- {result.method}: {_cost_line(result.cost)}"]
    if result.oracle is not None:
        agree = "identical discrepancy set" if result.oracle_agrees else "DIFFERENT discrepancy set"
        lines.append(f"- fullcompare: {_cost_line(result.oracle)} ({agree})")
    kinds = result.cost.by_kind
    if kinds and result.method == "bisect":
        lines += ["", "| Query kind | Queries | Rows |", "| --- | ---: | ---: |"]
        for kind, vals in kinds.items():
            q = sum(v for k, v in vals.items() if k.endswith("_queries"))
            r = sum(v for k, v in vals.items() if k.endswith("_rows"))
            lines.append(f"| {kind} | {q} | {r} |")
    return "\n".join(lines).rstrip() + "\n"
