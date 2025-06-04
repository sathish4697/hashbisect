"""SQL for one side of the reconciliation, built with sqlglot and rendered in that side's dialect.

Every query is scoped by the same logical ``--where`` (rewritten per side) and by a half-open key
range ``[lo, hi)``. Key values travel as ``?`` parameters.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlglot import exp

from hashbisect.canonical import column_text_expr, row_hash_expr, where_expr
from hashbisect.mapping import TableMapping

Key = tuple[Any, ...]


@dataclass(frozen=True)
class KeyRange:
    """Half-open key interval; ``None`` on either end means unbounded."""

    lo: Key | None = None
    hi: Key | None = None


@dataclass(frozen=True)
class Query:
    sql: str
    params: tuple[Any, ...]


def _ph() -> exp.Expression:
    return exp.Placeholder()


def _row(exprs: list[exp.Expression]) -> exp.Expression:
    return exprs[0] if len(exprs) == 1 else exp.Tuple(expressions=exprs)


def _and(conds: list[exp.Expression]) -> exp.Expression | None:
    out: exp.Expression | None = None
    for cond in conds:
        out = cond if out is None else exp.And(this=out, expression=cond)
    return out


def _order(cols: list[exp.Expression]) -> exp.Order:
    return exp.Order(expressions=[exp.Ordered(this=c.copy(), nulls_first=False) for c in cols])


class SidePlan:
    """Query builder for the source or the target of one table."""

    def __init__(self, table: TableMapping, side: str, dialect: str, where: str | None) -> None:
        self.table = table
        self.side = side
        self.dialect = dialect
        self.n_keys = len(table.keys)
        self._key_cols = [exp.column(c.column_name(side), quoted=True) for c in table.key_columns]
        self._scope = where_expr(table, where, side, dialect)
        self._from = exp.to_table(table.table_name(side), dialect=dialect)
        self._hash = row_hash_expr(table, side, dialect)

    def _keys(self) -> list[exp.Expression]:
        return [c.copy() for c in self._key_cols]

    def _render(self, expr: exp.Expression, params: list[Any]) -> Query:
        return Query(expr.sql(dialect=self.dialect), tuple(params))

    def _range_conds(self, rng: KeyRange, keys: list[exp.Expression]) -> tuple[list, list[Any]]:
        conds: list[exp.Expression] = []
        params: list[Any] = []
        if rng.lo is not None:
            conds.append(exp.GTE(this=_row(keys), expression=_row([_ph() for _ in rng.lo])))
            params.extend(rng.lo)
        if rng.hi is not None:
            conds.append(exp.LT(this=_row(keys), expression=_row([_ph() for _ in rng.hi])))
            params.extend(rng.hi)
        return conds, params

    def _scoped(self, rng: KeyRange) -> tuple[exp.Expression | None, list[Any]]:
        conds, params = self._range_conds(rng, self._keys())
        if self._scope is not None:
            conds.insert(0, exp.Paren(this=self._scope.copy()))
        return _and(conds), params

    # -- quantile boundaries -------------------------------------------------------------------

    def boundaries(self, rng: KeyRange, parts: int) -> Query:
        """First key of every tile after the first, when the range is cut into ``parts`` tiles.

        NTILE gives tiles whose sizes differ by at most one row, whatever the key distribution.
        """
        names = [f"k{i}" for i in range(self.n_keys)]
        cond, params = self._scoped(rng)
        inner = exp.select(
            *[exp.alias_(k, n) for k, n in zip(self._keys(), names, strict=True)],
            exp.alias_(
                exp.Window(
                    this=exp.Anonymous(this="NTILE", expressions=[exp.Literal.number(parts)]),
                    order=_order(self._keys()),
                ),
                "tile",
            ),
        ).from_(self._from.copy())
        if cond is not None:
            inner = inner.where(cond)
        middle = exp.select(
            *[exp.column(n) for n in names],
            exp.column("tile"),
            exp.alias_(
                exp.Window(
                    this=exp.Anonymous(this="ROW_NUMBER", expressions=[]),
                    partition_by=[exp.column("tile")],
                    order=_order([exp.column(n) for n in names]),
                ),
                "r",
            ),
        ).from_(inner.subquery("a"))
        outer = (
            exp.select(*[exp.column(n) for n in names])
            .from_(middle.subquery("b"))
            .where(
                exp.And(
                    this=exp.EQ(this=exp.column("r"), expression=exp.Literal.number(1)),
                    expression=exp.GT(this=exp.column("tile"), expression=exp.Literal.number(1)),
                )
            )
            .order_by(exp.column("tile"))
        )
        return self._render(outer, params)

    # -- (count, checksum) per segment ---------------------------------------------------------

    def checksum(self, rng: KeyRange, bounds: list[Key]) -> Query:
        """One GROUP BY query: ``(segment, count, sum(rowhash))`` for the segments cut by bounds."""
        keys = self._keys()
        params: list[Any] = []
        if bounds:
            ifs = []
            for i, bound in enumerate(bounds):
                ifs.append(
                    exp.If(
                        this=exp.LT(this=_row(keys), expression=_row([_ph() for _ in bound])),
                        true=exp.Literal.number(i),
                    )
                )
                params.extend(bound)
            seg: exp.Expression = exp.Case(ifs=ifs, default=exp.Literal.number(len(bounds)))
        else:
            seg = exp.Literal.number(0)
        cond, cparams = self._scoped(rng)
        query = (
            exp.select(
                exp.alias_(seg, "seg"),
                exp.alias_(exp.Count(this=exp.Star()), "n"),
                exp.alias_(exp.Sum(this=self._hash.copy()), "h"),
            )
            .from_(self._from.copy())
            .group_by(exp.column("seg"))
            .order_by(exp.column("seg"))
        )
        if cond is not None:
            query = query.where(cond)
        return self._render(query, params + cparams)

    # -- leaf fetches --------------------------------------------------------------------------

    def leaf_hashes(self, rng: KeyRange) -> Query:
        cond, params = self._scoped(rng)
        query = exp.select(*self._keys(), self._hash.copy()).from_(self._from.copy())
        if cond is not None:
            query = query.where(cond)
        return self._render(query, params)

    def column_texts(self, keys: list[Key]) -> Query:
        """Canonical text of every non-key column for the given keys."""
        match: list[exp.Expression] = []
        params: list[Any] = []
        for key in keys:
            eq = [exp.EQ(this=col, expression=_ph()) for col in self._keys()]
            match.append(exp.Paren(this=_and(eq)))
            params.extend(key)
        disjunction = match[0]
        for m in match[1:]:
            disjunction = exp.Or(this=disjunction, expression=m)
        cols = [column_text_expr(c, self.side, self.dialect) for c in self.table.value_columns]
        query = (
            exp.select(*self._keys(), *cols)
            .from_(self._from.copy())
            .where(exp.Paren(this=disjunction))
        )
        if self._scope is not None:
            query = query.where(exp.Paren(this=self._scope.copy()))
        return self._render(query, params)

    def all_column_texts(self) -> Query:
        """Full fetch used by the oracle: every in-scope row with its canonical columns."""
        cols = [column_text_expr(c, self.side, self.dialect) for c in self.table.value_columns]
        query = exp.select(*self._keys(), *cols).from_(self._from.copy())
        if self._scope is not None:
            query = query.where(self._scope.copy())
        return self._render(query, [])

    def count(self) -> Query:
        query = exp.select(exp.Count(this=exp.Star())).from_(self._from.copy())
        if self._scope is not None:
            query = query.where(self._scope.copy())
        return self._render(query, [])
