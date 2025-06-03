"""Command line interface."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from hashbisect import report
from hashbisect.adapters import open_adapter
from hashbisect.canonical import column_text_expr, render
from hashbisect.fullcompare import full_compare
from hashbisect.mapping import MappingError, TableMapping, load_mapping
from hashbisect.model import Result
from hashbisect.reconcile import DEFAULT_FANOUT, DEFAULT_LEAF_SIZE, DEFAULT_SEGMENTS, Reconciler
from hashbisect.synth import PERIOD_WHERE, SynthConfig, generate

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Reconcile a table between a source and a target by recursive range checksums.",
)
err = Console(stderr=True)

MappingOpt = Annotated[Path, typer.Option("--mapping", "-m", help="Column mapping (TOML).")]
SourceOpt = Annotated[Path, typer.Option("--source", help="Source database file.")]
TargetOpt = Annotated[Path, typer.Option("--target", help="Target database file.")]
TableOpt = Annotated[str, typer.Option("--table", "-t", help="Table name in the mapping.")]
WhereOpt = Annotated[
    str | None,
    typer.Option("--where", help="Predicate over logical column names, applied to both sides."),
]
KeyOpt = Annotated[
    list[str] | None,
    typer.Option("--key", help="Override the mapping's key (repeat for composite)."),
]
JsonOpt = Annotated[Path | None, typer.Option("--json", help="Write the JSON report here.")]
MdOpt = Annotated[Path | None, typer.Option("--markdown", help="Write the Markdown report here.")]


def _table(mapping_path: Path, table: str, keys: list[str] | None) -> tuple[TableMapping, str, str]:
    try:
        mapping = load_mapping(mapping_path)
        spec = mapping.table(table)
        if keys:
            spec = spec.with_keys(tuple(keys))
    except (MappingError, OSError) as exc:
        err.print(f"error: {exc}")
        raise typer.Exit(2) from exc
    return spec, mapping.source_engine, mapping.target_engine


def _emit(result: Result, json_path: Path | None, md_path: Path | None) -> None:
    text = report.to_markdown(result)
    typer.echo(text)
    if json_path:
        json_path.write_text(report.to_json(result) + "\n", encoding="utf-8")
    if md_path:
        md_path.write_text(text, encoding="utf-8")
    if result.discrepancies:
        raise typer.Exit(1)


@app.command("generate")
def generate_cmd(
    out: Annotated[Path, typer.Option("--out", help="Output directory.")] = Path("data"),
    seed: Annotated[int, typer.Option(help="Random seed.")] = 7,
    postings: Annotated[int, typer.Option(help="Number of postings.")] = 120_000,
    accounts: Annotated[int, typer.Option(help="Number of accounts.")] = 3_000,
    inject: Annotated[bool, typer.Option(help="Inject differences into the target.")] = True,
) -> None:
    """Write a synthetic ledger (source.sqlite, target.duckdb, mapping.toml, truth.json)."""
    truth = generate(
        out, SynthConfig(accounts=accounts, postings=postings, seed=seed, inject=inject)
    )
    n = len(truth.expected(include_out_of_period=True))
    err.print(f"wrote {out}/ with {postings:,} postings and {n} injected differences")
    typer.echo(f'reconciled month: --where "{PERIOD_WHERE}"')


@app.command()
def diff(
    mapping: MappingOpt,
    source: SourceOpt,
    target: TargetOpt,
    table: TableOpt = "postings",
    where: WhereOpt = None,
    key: KeyOpt = None,
    segments: Annotated[int, typer.Option(help="Top-level segments.")] = DEFAULT_SEGMENTS,
    leaf_size: Annotated[int, typer.Option(help="Rows at which to fetch and diff.")] = (
        DEFAULT_LEAF_SIZE
    ),
    fanout: Annotated[int, typer.Option(help="Sub-segments per mismatched segment.")] = (
        DEFAULT_FANOUT
    ),
    with_fullcompare: Annotated[
        bool, typer.Option("--with-fullcompare", help="Also run the full-fetch oracle.")
    ] = False,
    json_out: JsonOpt = None,
    markdown_out: MdOpt = None,
) -> None:
    """Find every differing row by bisecting on (count, checksum) over key ranges."""
    spec, src_engine, tgt_engine = _table(mapping, table, key)
    src, tgt = open_adapter(src_engine, source), open_adapter(tgt_engine, target)
    try:
        result = Reconciler(
            spec, src, tgt, where=where, segments=segments, leaf_size=leaf_size, fanout=fanout
        ).run()
        if with_fullcompare:
            oracle = full_compare(spec, src, tgt, where=where)
            result.oracle = oracle.cost
            result.oracle_agrees = oracle.key_set() == result.key_set() and (
                oracle.columns_by_key() == result.columns_by_key()
            )
    except MappingError as exc:
        err.print(f"error: {exc}")
        raise typer.Exit(2) from exc
    finally:
        src.close()
        tgt.close()
    _emit(result, json_out, markdown_out)


@app.command()
def fullcompare(
    mapping: MappingOpt,
    source: SourceOpt,
    target: TargetOpt,
    table: TableOpt = "postings",
    where: WhereOpt = None,
    key: KeyOpt = None,
    json_out: JsonOpt = None,
    markdown_out: MdOpt = None,
) -> None:
    """Fetch every in-scope row from both sides and compare them (the cross-check oracle)."""
    spec, src_engine, tgt_engine = _table(mapping, table, key)
    src, tgt = open_adapter(src_engine, source), open_adapter(tgt_engine, target)
    try:
        result = full_compare(spec, src, tgt, where=where)
    except MappingError as exc:
        err.print(f"error: {exc}")
        raise typer.Exit(2) from exc
    finally:
        src.close()
        tgt.close()
    _emit(result, json_out, markdown_out)


@app.command("explain-canonical")
def explain_canonical(
    mapping: MappingOpt,
    column: Annotated[str, typer.Option("--column", "-c", help="Logical column name.")],
    table: TableOpt = "postings",
) -> None:
    """Print the generated canonical SQL for a column in both dialects."""
    spec, src_engine, tgt_engine = _table(mapping, table, None)
    try:
        col = spec.column(column)
    except MappingError as exc:
        err.print(f"error: {exc}")
        raise typer.Exit(2) from exc
    typer.echo(f"column {col.name} ({col.logical})")
    for side, engine in (("source", src_engine), ("target", tgt_engine)):
        physical = col.physical(side)
        typer.echo(f"\n-- {side}: {engine}, {col.column_name(side)} as {physical}")
        typer.echo(render(column_text_expr(col, side, engine), engine))


if __name__ == "__main__":
    app()
