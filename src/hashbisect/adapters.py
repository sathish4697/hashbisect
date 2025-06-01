"""Engine adapters: one ``execute(sql, params)`` and the ``rowhash`` UDF on each engine."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Protocol

import duckdb

from hashbisect.hashing import rowhash


class Adapter(Protocol):
    dialect: str

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[tuple[Any, ...]]:
        """Run one statement and return all rows."""

    def close(self) -> None: ...


class SqliteAdapter:
    dialect = "sqlite"

    def __init__(self, path: str | Path, read_only: bool = True) -> None:
        if str(path) == ":memory:":
            self._con = sqlite3.connect(":memory:")
        else:
            uri = f"file:{Path(path).resolve()}?mode={'ro' if read_only else 'rwc'}"
            self._con = sqlite3.connect(uri, uri=True)
        self._con.create_function("rowhash", 1, rowhash, deterministic=True)

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[tuple[Any, ...]]:
        cur = self._con.execute(sql, tuple(params))
        rows = cur.fetchall()
        cur.close()
        return rows

    def close(self) -> None:
        self._con.close()


class DuckDBAdapter:
    dialect = "duckdb"

    def __init__(self, path: str | Path, read_only: bool = True) -> None:
        if str(path) == ":memory:":
            self._con = duckdb.connect(":memory:")
        else:
            self._con = duckdb.connect(str(path), read_only=read_only)
        # Timestamps are canonicalised to UTC explicitly; this only pins the session setting.
        self._con.execute("SET TimeZone = 'UTC'")
        try:
            self._con.create_function("rowhash", rowhash, ["VARCHAR"], "BIGINT")
        except duckdb.CatalogException:
            # Another connection to the same database file in this process registered it already.
            pass

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[tuple[Any, ...]]:
        return self._con.execute(sql, list(params)).fetchall()

    def close(self) -> None:
        self._con.close()


def open_adapter(engine: str, path: str | Path, read_only: bool = True) -> Adapter:
    if engine == "sqlite":
        return SqliteAdapter(path, read_only=read_only)
    if engine == "duckdb":
        return DuckDBAdapter(path, read_only=read_only)
    raise ValueError(f"unknown engine {engine!r}")
