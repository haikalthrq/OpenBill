"""Incremental SQLite cache for ultra-fast usage indexing and aggregation."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from openbill.parsers.base import UsageEvent


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS indexed_files (
    source_file TEXT PRIMARY KEY,
    agent       TEXT NOT NULL,
    mtime_ns    INTEGER NOT NULL,
    size_bytes  INTEGER NOT NULL,
    indexed_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_events (
    event_id           TEXT PRIMARY KEY,
    agent              TEXT NOT NULL,
    provider           TEXT NOT NULL,
    model              TEXT NOT NULL,
    project_key        TEXT NOT NULL,
    project_name       TEXT NOT NULL,
    project_path       TEXT NOT NULL,
    session_id         TEXT NOT NULL,
    ts_ms              INTEGER NOT NULL,
    input_tokens       INTEGER NOT NULL,
    cache_read_tokens  INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    output_tokens      INTEGER NOT NULL,
    reasoning_tokens   INTEGER NOT NULL,
    cost_usd           REAL,
    cost_source        TEXT NOT NULL,
    billing_mode       TEXT NOT NULL,
    source_file        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_ts ON usage_events(ts_ms);
CREATE INDEX IF NOT EXISTS idx_events_agent_ts ON usage_events(agent, ts_ms);
CREATE INDEX IF NOT EXISTS idx_events_project_ts ON usage_events(project_key, ts_ms);
CREATE INDEX IF NOT EXISTS idx_events_source ON usage_events(source_file);

CREATE TABLE IF NOT EXISTS local_rate_limits (
    key         TEXT PRIMARY KEY,
    agent       TEXT NOT NULL,
    provider    TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    observed_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS quota_cache (
    agent        TEXT PRIMARY KEY,
    status       TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    fetched_ms   INTEGER NOT NULL,
    error_text   TEXT
);
"""


class UsageStore:
    """Thread-safe SQLite store holding normalized, non-secret usage telemetry."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._in_batch = False
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def begin_batch(self) -> None:
        with self._lock:
            self._in_batch = True

    def commit_batch(self) -> None:
        with self._lock:
            self._in_batch = False
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_indexed_files(self, agent: str) -> dict[str, tuple[int, int]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT source_file, mtime_ns, size_bytes FROM indexed_files WHERE agent = ?",
                (agent,),
            ).fetchall()
            return {r["source_file"]: (int(r["mtime_ns"]), int(r["size_bytes"])) for r in rows}

    def replace_file_events(
        self,
        agent: str,
        source_file: str,
        mtime_ns: int,
        size_bytes: int,
        indexed_at_ms: int,
        events: Iterable[UsageEvent],
    ) -> int:
        rows = [
            (
                e.event_id,
                e.agent,
                e.provider,
                e.model,
                e.project_key,
                e.project_name,
                e.project_path,
                e.session_id,
                e.ts_ms,
                e.input_tokens,
                e.cache_read_tokens,
                e.cache_write_tokens,
                e.output_tokens,
                e.reasoning_tokens,
                e.cost_usd,
                e.cost_source,
                e.billing_mode,
                e.source_file,
            )
            for e in events
        ]
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM usage_events WHERE source_file = ?", (source_file,))
            if rows:
                cur.executemany(
                    """
                    INSERT OR REPLACE INTO usage_events (
                        event_id, agent, provider, model, project_key, project_name, project_path,
                        session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens,
                        output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode, source_file
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            cur.execute(
                """
                INSERT OR REPLACE INTO indexed_files (source_file, agent, mtime_ns, size_bytes, indexed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (source_file, agent, mtime_ns, size_bytes, indexed_at_ms),
            )
            if not self._in_batch:
                self._conn.commit()
            return len(rows)

    def prune_missing_files(self, agent: str, active_files: set[str]) -> int:
        with self._lock:
            existing = {
                r["source_file"]
                for r in self._conn.execute(
                    "SELECT source_file FROM indexed_files WHERE agent = ?", (agent,)
                ).fetchall()
            }
            stale = existing - active_files
            if not stale:
                return 0
            cur = self._conn.cursor()
            for sf in stale:
                cur.execute("DELETE FROM usage_events WHERE source_file = ?", (sf,))
                cur.execute("DELETE FROM indexed_files WHERE source_file = ?", (sf,))
            self._conn.commit()
            return len(stale)

    def upsert_local_rate_limit(self, key: str, agent: str, provider: str, payload_json: str, observed_ms: int) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT observed_ms FROM local_rate_limits WHERE key = ?", (key,)
            ).fetchone()
            if row and int(row["observed_ms"]) > observed_ms:
                return
            self._conn.execute(
                """
                INSERT OR REPLACE INTO local_rate_limits (key, agent, provider, payload_json, observed_ms)
                VALUES (?, ?, ?, ?, ?)
                """,
                (key, agent, provider, payload_json, observed_ms),
            )
            self._conn.commit()

    def get_local_rate_limits(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, agent, provider, payload_json, observed_ms FROM local_rate_limits ORDER BY observed_ms DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_quota_cache(
        self,
        agent: str,
        status: str,
        payload_json: str,
        fetched_ms: int,
        error_text: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO quota_cache (agent, status, payload_json, fetched_ms, error_text)
                VALUES (?, ?, ?, ?, ?)
                """,
                (agent, status, payload_json, fetched_ms, error_text),
            )
            self._conn.commit()

    def get_quota_cache(self) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT agent, status, payload_json, fetched_ms, error_text FROM quota_cache"
            ).fetchall()
            return {r["agent"]: dict(r) for r in rows}

    def agent_usage_overview(self, agent: str, since_ms: int) -> dict[str, object]:
        """Fast 30d/custom summary + active providers & top model for API/BYOK harness cards."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS turns,
                       COALESCE(SUM(input_tokens + cache_read_tokens + cache_write_tokens + output_tokens), 0) AS tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                       MAX(ts_ms) AS last_ts_ms
                FROM usage_events
                WHERE agent = ? AND ts_ms >= ?
                """,
                (agent, since_ms),
            ).fetchone()
            provs = [
                r["provider"]
                for r in self._conn.execute(
                    """
                    SELECT provider, COUNT(*) AS c
                    FROM usage_events
                    WHERE agent = ? AND ts_ms >= ?
                    GROUP BY provider
                    ORDER BY c DESC
                    LIMIT 4
                    """,
                    (agent, since_ms),
                ).fetchall()
                if r["provider"]
            ]
            top_m = self._conn.execute(
                """
                SELECT model, COUNT(*) AS c
                FROM usage_events
                WHERE agent = ? AND ts_ms >= ?
                GROUP BY model
                ORDER BY c DESC
                LIMIT 1
                """,
                (agent, since_ms),
            ).fetchone()
            base = dict(row) if row else {"turns": 0, "tokens": 0, "cost_usd": 0.0, "last_ts_ms": None}
            base["providers"] = provs
            base["topModel"] = top_m["model"] if top_m else None
            return base

    def query_events(self, since_ms: int | None = None, until_ms: int | None = None, agent: str | None = None) -> list[dict]:
        clauses: list[str] = []
        params: list[object] = []
        if since_ms is not None:
            clauses.append("ts_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("ts_ms <= ?")
            params.append(until_ms)
        if agent and agent != "all":
            clauses.append("agent = ?")
            params.append(agent)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT event_id, agent, provider, model, project_key, project_name, project_path,
                   session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens,
                   output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode
            FROM usage_events
            {where}
            ORDER BY ts_ms ASC
        """
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def window_token_summary(self, agent: str, since_ms: int) -> dict[str, int | float | None]:
        """Fast rolling-window summary for local quota fallback estimation."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS turns,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                       COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                       MIN(ts_ms) AS first_ts_ms,
                       MAX(ts_ms) AS last_ts_ms
                FROM usage_events
                WHERE agent = ? AND ts_ms >= ?
                """,
                (agent, since_ms),
            ).fetchone()
            return dict(row) if row else {}
