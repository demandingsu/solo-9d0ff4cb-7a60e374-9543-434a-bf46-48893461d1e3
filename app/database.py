"""SQLite persistence layer.

Schema
------
``campaign``      - the single registration (seen dimming minute + metadata)
``candidate``     - up to 16 integer candidate periods of the campaign
``sheet``         - observation sheets with their half-open intervals
``sheet_dimming`` - every dimming minute recorded on a sheet

Mutating API endpoints are serialised with a process-wide lock and run inside
immediate SQLite transactions.  Combined with rollback on rejection this makes
the rule "a supplement that would eliminate every period is refused and the
old records stay untouched" hold even under concurrent requests.  The Compose
deployment runs a single Uvicorn worker, so the in-process lock is sufficient.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from .services import Sheet


def get_db_path() -> str:
    """Resolve the SQLite path at call time so tests can override ``DB_PATH``."""
    return os.environ.get("DB_PATH", "/data/observatory.db")


# Re-entrant so helper functions called inside a locked endpoint stay safe.
write_lock = threading.RLock()


def _connect(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(db_path: str | None = None) -> None:
    """Create tables if they do not yet exist."""
    with _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS campaign (
                id           INTEGER PRIMARY KEY CHECK (id = 1),
                seen_minute  INTEGER NOT NULL,
                created_at   TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS candidate (
                campaign_id INTEGER NOT NULL REFERENCES campaign(id),
                period      INTEGER NOT NULL CHECK (period > 0),
                PRIMARY KEY (campaign_id, period)
            );

            CREATE TABLE IF NOT EXISTS sheet (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                start_min  INTEGER NOT NULL,
                end_min    INTEGER NOT NULL CHECK (end_min > start_min),
                created_at TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sheet_dimming (
                sheet_id INTEGER NOT NULL REFERENCES sheet(id) ON DELETE CASCADE,
                minute   INTEGER NOT NULL,
                PRIMARY KEY (sheet_id, minute)
            );
            """
        )


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """Immediate write transaction; commits on success, rolls back on error."""
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def read_transaction() -> Iterator[sqlite3.Connection]:
    """Read-only deferred transaction (no writer lock is taken)."""
    conn = _connect()
    try:
        conn.execute("BEGIN")
        yield conn
        conn.rollback()
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_campaign(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT id, seen_minute, created_at FROM campaign WHERE id = 1").fetchone()


def get_candidates(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute("SELECT period FROM candidate ORDER BY period").fetchall()
    return [row["period"] for row in rows]


def create_campaign(conn: sqlite3.Connection, seen_minute: int, periods: list[int]) -> None:
    conn.execute(
        "INSERT INTO campaign (id, seen_minute, created_at) VALUES (1, ?, ?)",
        (seen_minute, _now()),
    )
    conn.executemany(
        "INSERT INTO candidate (campaign_id, period) VALUES (1, ?)",
        [(p,) for p in periods],
    )


def get_sheets(conn: sqlite3.Connection) -> list[Sheet]:
    sheet_rows = conn.execute(
        "SELECT id, start_min, end_min FROM sheet ORDER BY id"
    ).fetchall()
    result: list[Sheet] = []
    for row in sheet_rows:
        dim_rows = conn.execute(
            "SELECT minute FROM sheet_dimming WHERE sheet_id = ? ORDER BY minute",
            (row["id"],),
        ).fetchall()
        result.append(
            Sheet(
                start=row["start_min"],
                end=row["end_min"],
                dimmings=tuple(r["minute"] for r in dim_rows),
            )
        )
    return result


def insert_sheet(conn: sqlite3.Connection, start: int, end: int, dimmings: list[int]) -> int:
    cur = conn.execute(
        "INSERT INTO sheet (start_min, end_min, created_at) VALUES (?, ?, ?)",
        (start, end, _now()),
    )
    sheet_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO sheet_dimming (sheet_id, minute) VALUES (?, ?)",
        [(sheet_id, minute) for minute in dimmings],
    )
    return sheet_id
