# hashbisect

[![CI](https://github.com/sathish4697/hashbisect/actions/workflows/ci.yml/badge.svg)](https://github.com/sathish4697/hashbisect/actions/workflows/ci.yml)

![hashbisect](assets/hero.png)

hashbisect reconciles one table between an operational database and a warehouse without pulling the table across. It builds a canonical text form of every row from a single sqlglot expression tree rendered per SQL dialect, hashes it with the same scalar function on both engines, and compares `(count, sum(hash))` over key ranges. Only the ranges whose summaries differ are split further, down to a few dozen rows that are fetched and diffed exactly. The report names every missing, extra and changed row, and the columns that changed. All data in the repository is synthetic.

## The problem

A bank replicates core-ledger postings from its operational database into an analytics warehouse, and finance needs evidence before month-end close that every posting landed unchanged. Row counts miss value-level drift (an amount off by one cent, a memo that gained trailing spaces). A full row-by-row comparison pulls both tables across the network. Hashing each side naively gives false alarms, because the engines render the same value differently: `DECIMAL(18,2)` against integer minor units, `TIMESTAMPTZ` against text with a `+01:00` or `+02:00` offset, `BOOLEAN` against 0/1, NULL against the empty string. A report full of false alarms is ignored, and a real break (a timezone bug, a dropped batch) hides in it.

## How it works

```mermaid
flowchart TD
    M["Mapping file (TOML)<br/>keys, column names, logical types, tolerances"] --> C["sqlglot canonical row expression<br/>one tree per type pair, rendered per dialect"]
    C --> S["SQLite source<br/>rowhash UDF"]
    C --> T["DuckDB target<br/>rowhash UDF"]
    S --> Q["Key quantiles from the source<br/>32 segments"]
    Q --> K["(count, sum rowhash) per segment<br/>one GROUP BY query per engine"]
    T --> K
    K -->|"segments match"| D["Done: equal data, no recursion"]
    K -->|"segment differs"| B["Split into 8 sub-segments and recheck"]
    B -->|"still differs"| B
    B -->|"at most 64 rows"| L["Fetch (key, rowhash) from both sides<br/>diff in Python and fetch differing columns"]
    L --> R["Classified discrepancies<br/>JSON and Markdown report with cost"]
    F["fullcompare<br/>fetch everything"] -.->|"cross-check oracle"| R
```

1. The mapping file declares, per table, the key columns and for each column its source name, target name and logical type (`money(scale=2)`, `timestamp_utc(precision=ms)`, `date`, `bool`, `text`, `integer`), plus optional tolerances (`trim_trailing_whitespace`, `truncate_timestamp_to=ms|s`).
2. The canonicaliser turns each column into text that depends only on the logical value (key columns first, then the others, so a value is always tied to its key): money as integer minor units, timestamps as UTC ISO-8601 with milliseconds, dates as `YYYY-MM-DD`, booleans as `0`/`1`, NULL as a sentinel (`chr(30)`) that differs from `''`. Columns are joined with `chr(31)`. Both engines register one UDF, `rowhash(text) -> BIGINT`, the first 40 bits of md5.
3. The key range is cut at quantiles of the source keys (default 32 segments, via `NTILE`), so one hot account cannot create a giant segment. Each segment is summarised by `(count, sum(rowhash))` in one `GROUP BY` query per engine.
4. A segment whose summaries differ is cut into 8 sub-segments and compared again. Once a segment has at most 64 rows on both sides, the `(key, rowhash)` pairs are fetched and diffed in Python. Each difference is `missing_in_target`, `extra_in_target` or `value_mismatch`; for mismatches the canonical column values are fetched to name the columns that differ.
5. `--where` is written over logical column names and rewritten for each side through the mapping, so both sides are scoped identically. Composite keys work with row-value comparison.

## Quick start

```bash
uv venv .venv   # any Python 3.11+ works
uv pip install --python .venv/bin/python -e ".[dev]"

# 120,000 synthetic postings: source.sqlite, target.duckdb, mapping.toml, truth.json
.venv/bin/hashbisect generate --out data/

# Reconcile March 2026 and cross-check against the full-fetch oracle
.venv/bin/hashbisect diff -m data/mapping.toml --source data/source.sqlite \
    --target data/target.duckdb \
    --where "booking_date >= '2026-03-01' AND booking_date < '2026-04-01'" \
    --with-fullcompare --json report.json --markdown report.md

# The same set with a composite key, and without the period filter
.venv/bin/hashbisect diff -m data/mapping.toml --source data/source.sqlite \
    --target data/target.duckdb --key account_id --key posting_id

# The oracle on its own
.venv/bin/hashbisect fullcompare -m data/mapping.toml --source data/source.sqlite \
    --target data/target.duckdb

# Show the generated canonical SQL for one column
.venv/bin/hashbisect explain-canonical -m data/mapping.toml --table postings --column value_ts
```

`diff` and `fullcompare` exit with 1 when they find discrepancies, 0 when the data matches and 2 on a usage or mapping error. `diff` accepts `--segments`, `--leaf-size` and `--fanout`.

## Example output

Generated with `hashbisect generate --out data/` (120,000 postings, seed 7) and the `diff` command above. The generator injected 22 differences inside March and 2 outside it; `truth.json` lists them and the filtered run reports exactly the 22.

```text
# Reconciliation report: postings

- Method: bisect
- Key: posting_id
- Scope: booking_date >= '2026-03-01' AND booking_date < '2026-04-01'
- Parameters: segments=32, leaf_size=64, fanout=8

## Discrepancies: 22

| Class | Count |
| --- | ---: |
| missing_in_target | 7 |
| extra_in_target | 3 |
| value_mismatch | 12 |

Value mismatches by column:

| Column | Rows |
| --- | ---: |
| amount | 5 |
| memo | 3 |
| value_ts | 4 |

## Sample keys

missing_in_target:

40784, 43497, 46194, 50571, 52772

extra_in_target:

120001, 120002, 120003

value_mismatch:

| Key | Column | Source (canonical) | Target (canonical) |
| --- | --- | --- | --- |
| 39900 | value_ts | "2026-03-02T10:15:13.931Z" | "2026-03-02T11:15:13.931Z" |
| 46886 | amount | "5746" | "5747" |
| 51642 | amount | "1470" | "1471" |
| 53501 | memo | NULL | "" |
| 54136 | amount | "3793" | "3794" |

## Cost

- bisect: 175 queries, 1,757 rows fetched of 83,230 in scope (2.1%), 1.13 s
- fullcompare: 2 queries, 83,230 rows fetched of 83,230 in scope (100.0%), 0.25 s (identical discrepancy set)

| Query kind | Queries | Rows |
| --- | ---: | ---: |
| boundary | 37 | 283 |
| checksum | 74 | 640 |
| detail | 24 | 24 |
| leaf | 40 | 810 |
```

Wall time is not where bisection wins on this data: both engines run in-process on one machine, and the Python `rowhash` UDF costs more per row than a plain scan. The saving is rows moved between the systems: 2.1% of the in-scope rows instead of all of them.

Without `--where`, the same data also reports the two out-of-period differences (8 missing, 3 extra, 13 mismatches), and `fullcompare` agrees.

`explain-canonical --column value_ts` prints the canonical SQL generated for each dialect:

```text
column value_ts (timestamp_utc)

-- source: sqlite, value_ts as iso_text
COALESCE(CAST(STRFTIME('%Y-%m-%dT%H:%M:%fZ', "value_ts") AS TEXT), CHAR(30))

-- target: duckdb, value_ts as timestamptz
COALESCE(CAST(STRFTIME(TIMEZONE('UTC', "value_ts"), '%Y-%m-%dT%H:%M:%S.%gZ') AS TEXT), CHR(30))
```

SQLite converts an ISO string with an offset to UTC while parsing it, so the source side needs only `strftime`. DuckDB converts the `TIMESTAMPTZ` to a UTC timestamp first, because `strftime` on a `TIMESTAMPTZ` would otherwise format in the session time zone.

## Design decisions

- **One canonical text per row, hashed in the database.** Comparing canonical text, not native values, is what removes the false alarms: both engines produce the same string for `-0.10` (`-10`) and for `TRUE` / `1` (`1`). The cost is a Python UDF call per row in each engine. A pure-SQL hash would be faster, but SQLite has no built-in md5, and using different hash functions on the two sides would defeat the point.
- **The key is part of the hashed row.** `(count, sum(rowhash))` is order-insensitive, so if only the non-key columns were hashed, two rows that swap their values, or a row whose key changes while its values stay, would leave a segment's summary unchanged and go unreported. Hashing the key too makes each row hash depend on both, at the cost of a slightly longer string per row. Tests cover a value swap between two keys inside one segment and a key rename.
- **40-bit hashes, summed.** `(count, sum(rowhash))` lets one `GROUP BY` summarise many segments and is insensitive to row order. Forty bits keeps `SUM` far from 64-bit overflow in SQLite (about 8 million rows per segment) and makes a missed difference very unlikely, but it is a probabilistic check: two different rows can collide, or differences can cancel in a sum, with probability on the order of 2^-40. The `fullcompare` oracle exists for that reason. It compares canonical column text, so it shares the canonicaliser with `diff` and cannot catch a canonicalisation bug. That is checked separately: hand-computed canonical strings on both engines, and a test that fetches raw values and compares logical values in Python (`Decimal` against `Decimal`, aware `datetime` against aware `datetime`, `None` against `''`) without any canonical SQL, which must give the same discrepancy set as `diff`.
- **Quantile segments from the source.** `NTILE` over the source keys gives segments whose sizes differ by at most one row, even when one account holds 20% of the postings. Splitting by account would produce one segment with a fifth of the table. When the source side of a segment is already small but the target side is large (a burst of extra rows), cut points come from the target so the recursion still makes progress.
- **Row-value key ranges instead of per-column ranges.** Segments are half-open ranges over the whole key tuple, `(a, b) >= (?, ?)`, so composite keys need no special case. Keys are limited to `integer` and `text` columns, whose native ordering agrees on both engines.
- **Rows fetched, not wall time, is the cost model.** Each level fetches a few dozen summary rows per mismatched segment and each leaf fetches at most 64 rows per side, so the rows moved scale with the number of differences, not with the table. A level costs extra round trips, so when the data is already local, or most segments differ, a full compare is cheaper.
- **A row can change between the checksum and the detail fetch.** The two sides are not read in one snapshot. If a mismatched row is gone or changed key by the time its columns are fetched, it is still reported as a `value_mismatch`, with an empty column list and no values, rather than dropped.
- **Separator and NULL sentinel are control characters.** `chr(31)` and `chr(30)` cannot appear in ordinary ledger text. A value that contains them could collide with the separator or sentinel; the tool does not scan for that.

## Testing

```bash
.venv/bin/python -m pytest -q
uvx ruff check . && uvx ruff format --check .
```

The tests are offline and use seeded synthetic data. They check that canonical strings are identical on SQLite and DuckDB for a fixture with decimals (0, -0.10, 12345.67), timestamps on both sides of the DST change, NULL against `''`, booleans and unicode; that a zero-difference run with different physical types reports nothing and issues exactly one boundary query on the source and one checksum query per engine; that the filtered run reports exactly the injected set (7 missing, 3 extra, 12 mismatches in `amount`, `memo` and `value_ts`); that rows fetched stay within 2 x leaf size x differences (2,816 at the defaults) and do not grow with table size; that `trim_trailing_whitespace` removes only the two whitespace mismatches; that a composite key gives the same set; that segments stay balanced despite the hot account; and that a value swap between two keys in one segment and a key rename are both found; that `fullcompare` and `diff` agree with and without the period filter; and that an independent comparison of raw logical values in Python gives the same set as `diff`.

## Project layout

```text
src/hashbisect/
  cli.py          Typer commands: generate, diff, fullcompare, explain-canonical
  mapping.py      TOML mapping: tables, keys, columns, logical and physical types, tolerances
  canonical.py    sqlglot expressions per (logical, physical) type, rendered per dialect
  queries.py      Per-side SQL: quantile boundaries, segment checksums, leaf and detail fetches
  adapters.py     SQLite and DuckDB adapters, each registering the rowhash UDF
  hashing.py      rowhash: first 40 bits of md5
  reconcile.py    Bisection and leaf classification
  fullcompare.py  Full-fetch cross-check oracle
  cost.py         Query, row and time accounting
  model.py        Result and discrepancy types
  report.py       JSON and Markdown reports
  synth.py        Seeded ledger generator with injected differences
tests/            pytest suite
```

## License

MIT

## Maintainer

Originally authored by [sathish4697](https://github.com/sathish4697), this project is currently maintained by **Venkata Sathish Gorijala**, Data Analyst.

For project-related questions, contact [gorijala.venkata@gmail.com](mailto:gorijala.venkata@gmail.com) or connect on [LinkedIn](https://www.linkedin.com/in/venkata-sathish-gorijala-9012a5209/).