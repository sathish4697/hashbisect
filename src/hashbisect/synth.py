"""Seeded synthetic banking ledger: a SQLite source, a DuckDB replica and the injected truth.

The source ``postings`` table has the usual operational shapes: amounts as INTEGER minor units,
timestamps as TEXT with a local UTC offset (+01:00 or +02:00, changing at the last-Sunday-of-March
DST switch), booleans as 0/1 and dates as TEXT. The replica stores the same postings as
DECIMAL(18,2), TIMESTAMPTZ (UTC), DATE and BOOLEAN. Every row therefore has a different physical
representation on the two sides even when the data is identical.

Properties:

* postings are numbered in booking order over Feb 1 to Apr 30 2026
* one account holds 20% of all postings, the rest are spread over the other accounts
* memos are unicode text; about 10% are NULL and about 8% are the empty string
* a few percent of postings are reversals with a negative amount

Injected differences (``inject=True``), recorded in ``truth.json``:

* inside the reconciled month (March 2026): 7 postings missing in the target, 3 extra postings,
  5 amounts off by one minor unit, 2 memos with trailing whitespace, 4 value_ts shifted by an hour
  and 1 NULL memo turned into ''
* outside it: 1 amount off by one in February and 1 posting missing in April
"""

from __future__ import annotations

import json
import random
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb

PERIOD_FROM = "2026-03-01"
PERIOD_TO = "2026-04-01"
PERIOD_WHERE = f"booking_date >= '{PERIOD_FROM}' AND booking_date < '{PERIOD_TO}'"

_FIRST_INSTANT = datetime(2026, 1, 31, 23, 0, tzinfo=UTC)  # Feb 1 00:00 at +01:00
_LAST_INSTANT = datetime(2026, 4, 30, 22, 0, tzinfo=UTC)  # May 1 00:00 at +02:00
_DST_START = datetime(2026, 3, 29, 1, 0, tzinfo=UTC)  # last Sunday of March, 01:00 UTC
_CURRENCIES = (("EUR", 0.8), ("GBP", 0.12), ("CHF", 0.08))
_MEMOS = (
    "Salary March",
    "Café Zürich",
    "Überweisung Miete",
    "東京 hotel",
    "Rent – flat 4B",
    "Müller & Söhne GmbH",
    "Groceries ✓",
    "Standing order",
    "Refund order",
    "Pension contribution",
    "Zażółć gęślą jaźń",
    "Ελληνικά payment",
)

SOURCE_DDL = """
CREATE TABLE postings (
    posting_id   INTEGER PRIMARY KEY,
    account_id   INTEGER NOT NULL,
    booking_date TEXT NOT NULL,
    value_ts     TEXT NOT NULL,
    amount_minor INTEGER NOT NULL,
    currency     TEXT NOT NULL,
    direction    TEXT NOT NULL,
    is_reversal  INTEGER NOT NULL,
    memo         TEXT
)
"""
TARGET_DDL = """
CREATE TABLE postings (
    posting_id   BIGINT PRIMARY KEY,
    account_id   BIGINT NOT NULL,
    booking_date DATE NOT NULL,
    value_ts     TIMESTAMPTZ NOT NULL,
    amount       DECIMAL(18,2) NOT NULL,
    currency     VARCHAR NOT NULL,
    direction    VARCHAR NOT NULL,
    is_reversal  BOOLEAN NOT NULL,
    memo         VARCHAR
)
"""

Row = tuple[Any, ...]  # posting_id, account_id, booking_date, value_ts, amount, currency, ...


@dataclass(frozen=True)
class SynthConfig:
    accounts: int = 3000
    postings: int = 120_000
    seed: int = 7
    inject: bool = True


@dataclass
class Truth:
    """What was injected; keys are posting ids."""

    config: dict[str, Any]
    in_period: dict[str, Any] = field(default_factory=dict)
    out_of_period: dict[str, Any] = field(default_factory=dict)

    def expected(
        self, include_out_of_period: bool = False
    ) -> dict[tuple[str, int], tuple[str, ...]]:
        """``{(class, posting_id): columns}`` for the in-period (and optionally the other) cases."""
        out: dict[tuple[str, int], tuple[str, ...]] = {}
        parts = [self.in_period] + ([self.out_of_period] if include_out_of_period else [])
        for part in parts:
            for pid in part.get("missing_in_target", []):
                out[("missing_in_target", pid)] = ()
            for pid in part.get("extra_in_target", []):
                out[("extra_in_target", pid)] = ()
            for pid, cols in part.get("value_mismatch", {}).items():
                out[("value_mismatch", int(pid))] = tuple(cols)
        return out

    def to_json(self) -> str:
        return json.dumps(
            {
                "config": self.config,
                "period": {"column": "booking_date", "from": PERIOD_FROM, "to": PERIOD_TO},
                "in_period": self.in_period,
                "out_of_period": self.out_of_period,
            },
            indent=2,
            sort_keys=True,
        )


def load_truth(path: str | Path) -> Truth:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return Truth(data["config"], data["in_period"], data["out_of_period"])


def _offset_hours(instant: datetime) -> int:
    return 2 if instant >= _DST_START else 1


def _format_local(instant: datetime) -> tuple[str, str]:
    hours = _offset_hours(instant)
    local = instant.astimezone(timezone(timedelta(hours=hours)))
    ts = local.strftime("%Y-%m-%dT%H:%M:%S.") + f"{local.microsecond // 1000:03d}"
    return local.strftime("%Y-%m-%d"), f"{ts}+{hours:02d}:00"


def _memo(rng: random.Random) -> str | None:
    roll = rng.random()
    if roll < 0.10:
        return None
    if roll < 0.18:
        return ""
    return f"{rng.choice(_MEMOS)} #{rng.randrange(1000, 9999)}"


def _make_row(rng: random.Random, posting_id: int, instant: datetime, accounts: int) -> Row:
    booking_date, value_ts = _format_local(instant)
    account = 1 if rng.random() < 0.20 else rng.randrange(2, accounts + 1)
    amount = 0 if rng.random() < 0.01 else int(rng.lognormvariate(8.0, 1.3)) + 1
    reversal = rng.random() < 0.03
    if reversal:
        amount = -amount
    currency = rng.choices([c for c, _ in _CURRENCIES], [w for _, w in _CURRENCIES])[0]
    return (
        posting_id,
        account,
        booking_date,
        value_ts,
        amount,
        currency,
        rng.choice("DC"),
        1 if reversal else 0,
        _memo(rng),
    )


def build_rows(config: SynthConfig) -> list[Row]:
    rng = random.Random(config.seed)
    span = int((_LAST_INSTANT - _FIRST_INSTANT).total_seconds() * 1000)
    millis = sorted(rng.randrange(span) for _ in range(config.postings))
    return [
        _make_row(rng, i + 1, _FIRST_INSTANT + timedelta(milliseconds=ms), config.accounts)
        for i, ms in enumerate(millis)
    ]


def _minor_to_decimal(minor: int) -> str:
    sign = "-" if minor < 0 else ""
    whole, frac = divmod(abs(minor), 100)
    return f"{sign}{whole}.{frac:02d}"


def _utc_text(value_ts: str, shift_hours: int = 0) -> str:
    instant = datetime.fromisoformat(value_ts).astimezone(UTC) + timedelta(hours=shift_hours)
    return instant.strftime("%Y-%m-%d %H:%M:%S.") + f"{instant.microsecond // 1000:03d}+00"


def _to_target(row: Row, shift_hours: int = 0) -> Row:
    pid, acct, bdate, vts, amount, cur, direction, rev, memo = row
    return (
        pid,
        acct,
        bdate,
        _utc_text(vts, shift_hours),
        _minor_to_decimal(amount),
        cur,
        direction,
        bool(rev),
        memo,
    )


def _inject(rows: list[Row], config: SynthConfig) -> tuple[list[Row], Truth]:
    """Return the target rows (already in target representation) and the truth."""
    rng = random.Random(config.seed + 1)
    in_march = [r for r in rows if PERIOD_FROM <= r[2] < PERIOD_TO]
    used: set[int] = set()

    def pick(pool: list[Row], n: int) -> list[Row]:
        free = [r for r in pool if r[0] not in used]
        chosen = rng.sample(free, n)
        used.update(r[0] for r in chosen)
        return chosen

    with_memo = [r for r in in_march if r[8] not in (None, "")]
    null_memo = [r for r in in_march if r[8] is None]
    missing = pick(in_march, 7)
    amount_rows = pick(in_march, 5)
    shifted = pick(in_march, 4)
    spaced = pick(with_memo, 2)
    nulled = pick(null_memo, 1)
    feb_amount = pick([r for r in rows if r[2] < PERIOD_FROM], 1)
    apr_missing = pick([r for r in rows if r[2] >= PERIOD_TO], 1)

    amount_ids = {r[0] for r in amount_rows} | {r[0] for r in feb_amount}
    shifted_ids = {r[0] for r in shifted}
    spaced_ids = {r[0] for r in spaced}
    nulled_ids = {r[0] for r in nulled}
    dropped_ids = {r[0] for r in missing} | {r[0] for r in apr_missing}

    target: list[Row] = []
    for row in rows:
        pid = row[0]
        if pid in dropped_ids:
            continue
        t = list(_to_target(row, 1 if pid in shifted_ids else 0))
        if pid in amount_ids:
            t[4] = _minor_to_decimal(row[4] + 1)
        if pid in spaced_ids:
            t[8] = row[8] + " " * rng.choice((1, 2, 3))
        if pid in nulled_ids:
            t[8] = ""
        target.append(tuple(t))

    next_id = max(r[0] for r in rows) + 1
    extra_ids = []
    for offset in range(3):
        base = _make_row(
            rng,
            next_id + offset,
            datetime(2026, 3, 10 + offset * 7, 9, 30, tzinfo=UTC),
            config.accounts,
        )
        target.append(_to_target(base))
        extra_ids.append(base[0])

    mismatch: dict[str, list[str]] = {}
    for r in amount_rows:
        mismatch[str(r[0])] = ["amount"]
    for r in spaced:
        mismatch[str(r[0])] = ["memo"]
    for r in shifted:
        mismatch[str(r[0])] = ["value_ts"]
    for r in nulled:
        mismatch[str(r[0])] = ["memo"]
    truth = Truth(
        config={
            "accounts": config.accounts,
            "postings": config.postings,
            "seed": config.seed,
        },
        in_period={
            "missing_in_target": sorted(r[0] for r in missing),
            "extra_in_target": extra_ids,
            "value_mismatch": dict(sorted(mismatch.items(), key=lambda kv: int(kv[0]))),
            "whitespace_memo": sorted(spaced_ids),
            "null_memo_to_empty": sorted(nulled_ids),
        },
        out_of_period={
            "missing_in_target": sorted(r[0] for r in apr_missing),
            "extra_in_target": [],
            "value_mismatch": {str(r[0]): ["amount"] for r in feb_amount},
        },
    )
    return target, truth


def write_source(path: str | Path, rows: list[Row]) -> None:
    con = sqlite3.connect(str(path))
    con.execute(SOURCE_DDL)
    con.executemany("INSERT INTO postings VALUES (?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def write_target(path: str | Path, target_rows: list[Row], chunk: int = 500) -> None:
    con = duckdb.connect(str(path))
    con.execute("SET TimeZone = 'UTC'")
    con.execute(TARGET_DDL)
    values = "(?, ?, CAST(? AS DATE), CAST(? AS TIMESTAMPTZ), CAST(? AS DECIMAL(18,2)), ?, ?, ?, ?)"
    for start in range(0, len(target_rows), chunk):
        part = target_rows[start : start + chunk]
        params = [v for row in part for v in row]
        con.execute("INSERT INTO postings VALUES " + ", ".join([values] * len(part)), params)
    con.close()


def generate(out_dir: str | Path, config: SynthConfig | None = None) -> Truth:
    """Write ``source.sqlite``, ``target.duckdb``, ``mapping.toml`` and ``truth.json``."""
    from hashbisect.mapping import DEFAULT_MAPPING_TOML

    config = config or SynthConfig()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rows = build_rows(config)
    if config.inject:
        target_rows, truth = _inject(rows, config)
    else:
        target_rows = [_to_target(r) for r in rows]
        truth = Truth(
            {"accounts": config.accounts, "postings": config.postings, "seed": config.seed},
            {"missing_in_target": [], "extra_in_target": [], "value_mismatch": {}},
            {"missing_in_target": [], "extra_in_target": [], "value_mismatch": {}},
        )
    for name in ("source.sqlite", "target.duckdb"):
        (out / name).unlink(missing_ok=True)
    write_source(out / "source.sqlite", rows)
    write_target(out / "target.duckdb", target_rows)
    (out / "mapping.toml").write_text(DEFAULT_MAPPING_TOML, encoding="utf-8")
    (out / "truth.json").write_text(truth.to_json() + "\n", encoding="utf-8")
    return truth
