"""SQLite usage state and read-only metadata for earlier Galley branches."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, TypedDict

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          REAL NOT NULL,
    kind        TEXT NOT NULL,
    detail_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS usage_by_time ON usage(at);
CREATE INDEX IF NOT EXISTS usage_by_kind ON usage(kind, at);
"""

@dataclass(frozen=True)
class LegacyBranch:
    label: str
    base: str | None


class UsageRow(TypedDict):
    id: int
    at: float
    kind: str
    detail: dict[str, str | int | float | bool | None]


class UsageSpan(TypedDict):
    first: float | None
    last: float | None
    n: int


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        # One connection, used from the event loop (the agent writing its log)
        # and from FastAPI's worker threads (every sync route) at once. sqlite3
        # serialises single calls but not a statement and its commit, so two
        # writers could interleave and one commit the other's half-done work.
        self._lock = threading.RLock()
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- generic ----------------------------------------------------------

    def execute(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(args))
            self._conn.commit()
            return cur

    def query(self, sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(args)).fetchall()]

    def one(self, sql: str, args: Iterable[Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(sql, tuple(args)).fetchone()
        return dict(row) if row else None

    def legacy_branches(self) -> dict[str, LegacyBranch]:
        if self.one("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'sessions'") is None:
            return {}
        rows = self.query("SELECT branch, prompt, base_sha FROM sessions ORDER BY created_at")
        return {row["branch"]: LegacyBranch(row["prompt"], row["base_sha"]) for row in rows}

    # -- usage ------------------------------------------------------------

    def append_usage(self, rows: list[tuple[float, str, str]]) -> int:
        """Write a batch of already-scrubbed usage rows. Returns how many.

        A batch because the browser sends them in one go: an interaction log
        that made a request per click would itself be the slowest thing in the
        UI, and would change the behaviour it is trying to measure.
        """
        if not rows:
            return 0
        with self._lock:
            self._conn.executemany(
                "INSERT INTO usage (at, kind, detail_json) VALUES (?, ?, ?)", rows
            )
            self._conn.commit()
        return len(rows)

    def usage_since(self, since: float) -> list[UsageRow]:
        return [
            UsageRow(id=row["id"], at=row["at"], kind=row["kind"], detail=json.loads(row["detail_json"]))
            for row in self.query("SELECT * FROM usage WHERE at >= ? ORDER BY at", (since,))
        ]

    def usage_span(self) -> UsageSpan:
        row = self.one("SELECT MIN(at) AS first, MAX(at) AS last, COUNT(*) AS n FROM usage")
        return UsageSpan(first=row["first"], last=row["last"], n=row["n"]) if row else UsageSpan(first=None, last=None, n=0)

    def forget_usage(self, before: float | None = None) -> int:
        """Delete usage rows, all of them or everything older than `before`."""
        if before is None:
            cur = self.execute("DELETE FROM usage")
        else:
            cur = self.execute("DELETE FROM usage WHERE at < ?", (before,))
        self.execute("VACUUM")
        return cur.rowcount
