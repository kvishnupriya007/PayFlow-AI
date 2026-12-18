"""One way to talk to the database: SQLite on your own computer, Postgres when PayFlow is hosted.

Each workspace keeps the same tables. In SQLite it gets its own file; in Postgres its own schema.
The SQL in the rest of PayFlow is written for SQLite and translated here for Postgres.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DATABASE_URL = (os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or "").strip()
IntegrityError: tuple[type[Exception], ...] = (sqlite3.IntegrityError,)
try:  # only needed with Postgres
    import psycopg
    from psycopg_pool import ConnectionPool

    IntegrityError += (psycopg.errors.UniqueViolation,)
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore[assignment]

# Tables whose rows are replaced by their key, and tables with a numbered id
_KEYS = {"app_meta": "key", "drafts": "draft_id", "usage": "model", "users": "id"}
_NUMBERED = {"messages", "events", "local_memories", "memory_traces"}
_pool = None
_made: set[str] = set()
_pool_lock = threading.Lock()


def uses_postgres() -> bool:
    return bool(DATABASE_URL)


def _schema_name(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9_]{1,50}", name):
        raise ValueError("That workspace name isn't valid.")
    return name


class Row(dict):
    """A row you can read by column name or by position, like sqlite3.Row."""

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _row(cursor) -> Any:
    names = [c.name for c in cursor.description or []]
    return lambda values: Row(zip(names, values))


def translate(sql: str, has_params: bool) -> str:
    """SQLite SQL into Postgres SQL, for the statements PayFlow uses."""
    s = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY").replace(" REAL", " DOUBLE PRECISION")
    s = s.replace("DEFAULT CURRENT_TIMESTAMP", "DEFAULT to_char(now() AT TIME ZONE 'utc', 'YYYY-MM-DD HH24:MI:SS')")
    s = s.replace("calls = calls + 1, tokens = tokens + excluded.tokens", "calls = usage.calls + 1, tokens = usage.tokens + excluded.tokens")
    m = re.match(r"\s*INSERT OR REPLACE INTO (\w+) \(([^)]*)\)", s)
    if m:
        table, cols = m.group(1), [c.strip() for c in m.group(2).split(",")]
        key = _KEYS[table]
        s = s.replace("INSERT OR REPLACE", "INSERT", 1) + f" ON CONFLICT ({key}) DO UPDATE SET " + ", ".join(
            f"{c} = EXCLUDED.{c}" for c in cols if c != key
        )
    m = re.match(r"\s*INSERT INTO (\w+)", s)
    if m and m.group(1) in _NUMBERED and "RETURNING" not in s:
        s += " RETURNING id"
    if has_params:
        s = s.replace("%", "%%").replace("?", "%s")
    return s


class _Cursor:
    def __init__(self, cur, lastrowid: int | None):
        self._cur, self.lastrowid, self.rowcount = cur, lastrowid, cur.rowcount

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


class _PgConnection:
    """Gives a Postgres connection the small part of the sqlite3 interface PayFlow uses."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql: str, params: Any = ()) -> _Cursor:
        if sql.lstrip().upper().startswith("PRAGMA"):
            return _Cursor(self._conn.execute("SELECT 1"), None)
        params = tuple(params) if params else None
        sql = translate(sql, params is not None)
        cur = self._conn.cursor(row_factory=_row)
        cur.execute(sql, params)
        lastrowid = None
        if sql.rstrip().endswith("RETURNING id"):
            lastrowid = cur.fetchone()["id"]
        return _Cursor(cur, lastrowid)

    def executemany(self, sql: str, rows: list) -> None:
        sql = translate(sql, True)
        sql = sql.removesuffix(" RETURNING id")
        with self._conn.cursor() as cur:
            cur.executemany(sql, rows)

    def commit(self) -> None:
        self._conn.commit()


def _get_pool():
    global _pool
    with _pool_lock:
        if _pool is None:
            if psycopg is None:
                raise RuntimeError("Install psycopg to use Postgres: pip install -r requirements.txt")
            # prepare_threshold=None works with poolers such as Neon's and Supabase's
            import atexit

            _pool = ConnectionPool(DATABASE_URL, min_size=0, max_size=int(os.getenv("DB_POOL_SIZE", "5")), timeout=15,
                                   kwargs={"prepare_threshold": None}, open=True)
            atexit.register(_pool.close)
        return _pool


@contextmanager
def connect(where: Path | str) -> Iterator[Any]:
    """`where` is a SQLite file, or "pg:<schema>" for a Postgres schema."""
    if isinstance(where, str) and where.startswith("pg:"):
        schema = _schema_name(where[3:])
        with _get_pool().connection() as conn:  # commits on success, rolls back on error
            if schema not in _made:
                conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
                _made.add(schema)
            conn.execute(f'SET search_path TO "{schema}"')
            yield _PgConnection(conn)
        return
    conn = sqlite3.connect(where, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()
