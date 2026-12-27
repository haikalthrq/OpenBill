"""Incremental SQLite cache for ultra-fast usage indexing and aggregation."""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from openbill.pacing import (
    MAX_FUTURE_SKEW_MS,
    MAX_VALID_TS_MS,
    MIN_VALID_TS_MS,
    RESET_JITTER_MS,
    _finite,
    _valid_ts_ms,
    canonical_percent,
    is_utf8_text,
)

if TYPE_CHECKING:
    from openbill.parsers.base import UsageEvent


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=15000;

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

CREATE TABLE IF NOT EXISTS pushed_nodes (
    node_id       TEXT PRIMARY KEY,
    node_name     TEXT NOT NULL,
    node_role     TEXT NOT NULL,
    last_push_ms  INTEGER NOT NULL,
    quotas_json   TEXT,
    quotas_pushed_ms INTEGER
);

CREATE TABLE IF NOT EXISTS pushed_events (
    node_id            TEXT NOT NULL,
    event_id           TEXT NOT NULL,
    agent              TEXT NOT NULL,
    provider           TEXT NOT NULL,
    model              TEXT NOT NULL,
    project_key        TEXT NOT NULL,
    project_name       TEXT NOT NULL,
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
    PRIMARY KEY (node_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_pushed_events_ts ON pushed_events(ts_ms);
CREATE INDEX IF NOT EXISTS idx_pushed_events_node_ts ON pushed_events(node_id, ts_ms);

CREATE TABLE IF NOT EXISTS push_watermarks (
    target_url      TEXT PRIMARY KEY,
    last_ts_ms      INTEGER NOT NULL,
    last_push_ms    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS quota_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id      TEXT NOT NULL,
    agent        TEXT NOT NULL,
    account_key  TEXT NOT NULL,
    window_kind  TEXT NOT NULL,
    observed_ms  INTEGER NOT NULL,
    used_percent REAL NOT NULL,
    resets_at_ms INTEGER,
    source       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quota_hist_node_win
    ON quota_history(node_id, agent, window_kind, observed_ms);
CREATE INDEX IF NOT EXISTS idx_quota_hist_acct_win
    ON quota_history(account_key, window_kind, observed_ms);
CREATE INDEX IF NOT EXISTS idx_quota_hist_obs
    ON quota_history(observed_ms);
"""


def _clean_quota_sample(sample: Any) -> dict[str, Any] | None:
    if not isinstance(sample, dict):
        return None
    row: dict[str, Any] = {}
    for k in ("node_id", "agent", "account_key", "window_kind", "source"):
        val = sample.get(k)
        if not is_utf8_text(val, non_empty=True):
            return None
        row[k] = val
    if row["window_kind"] not in ("5h", "weekly"):
        return None
    observed = _valid_ts_ms(sample.get("observed_ms"))
    used = _finite(sample.get("used_percent"))
    raw_resets = sample.get("resets_at_ms")
    resets = _valid_ts_ms(raw_resets)
    if observed is None or used is None:
        return None
    if raw_resets is not None and resets is None:
        return None
    row.update(observed_ms=observed, used_percent=canonical_percent(used), resets_at_ms=resets)
    return row


class UsageStore:
    """Thread-safe SQLite store holding normalized, non-secret usage telemetry."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._in_batch = False
        self._revision = 0
        self._conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(pushed_nodes)")}
        if "quotas_pushed_ms" not in columns:
            self._conn.execute("ALTER TABLE pushed_nodes ADD COLUMN quotas_pushed_ms INTEGER")

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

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

    def get_indexed_agents(self, prefix: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT agent FROM indexed_files").fetchall()
            return sorted(r["agent"] for r in rows if r["agent"].startswith(prefix))

    def get_event_agents(self, prefix: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT agent FROM usage_events").fetchall()
            return sorted(r["agent"] for r in rows if r["agent"].startswith(prefix))

    def upsert_indexed_file(
        self,
        agent: str,
        source_file: str,
        mtime_ns: int,
        size_bytes: int,
        indexed_at_ms: int,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO indexed_files (source_file, agent, mtime_ns, size_bytes, indexed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (source_file, agent, mtime_ns, size_bytes, indexed_at_ms),
            )
            if not self._in_batch:
                self._conn.commit()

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
            self._revision += 1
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
            self._revision += 1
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

    def delete_quota_cache(self, agent: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM quota_cache WHERE agent = ?", (agent,))
            self._conn.commit()

    def prune_quota_cache_by_prefix(self, prefix: str, active_agents: set[str]) -> None:
        """Delete cached quotas of `prefix` agents that are not in `active_agents`."""
        with self._lock:
            rows = self._conn.execute("SELECT agent FROM quota_cache").fetchall()
            for agent in [r["agent"] for r in rows]:
                if agent.startswith(prefix) and agent not in active_agents:
                    self.delete_quota_cache(agent)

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
            top_models = [
                {"model": r["model"], "turns": int(r["c"]), "tokens": int(r["tok"])}
                for r in self._conn.execute(
                    """
                    SELECT model,
                           COUNT(*) AS c,
                           COALESCE(SUM(input_tokens + cache_read_tokens + cache_write_tokens + output_tokens), 0) AS tok
                    FROM usage_events
                    WHERE agent = ? AND ts_ms >= ? AND model != '' AND model != 'unknown'
                    GROUP BY model
                    ORDER BY tok DESC, c DESC
                    LIMIT 3
                    """,
                    (agent, since_ms),
                ).fetchall()
                if r["model"]
            ]
            base = dict(row) if row else {"turns": 0, "tokens": 0, "cost_usd": 0.0, "last_ts_ms": None}
            base["providers"] = provs
            base["topModel"] = top_models[0]["model"] if top_models else None
            base["topModels"] = top_models
            return base

    # ------------------------------------------------------------------
    # Pushed remote nodes storage (PC Auto-Push -> VPS Hub)
    # ------------------------------------------------------------------
    def ingest_pushed_batch(
        self,
        *,
        node_id: str,
        node_name: str,
        node_role: str,
        pushed_ms: int,
        events: list[dict],
        quotas_json: str | None = None,
        replace_all: bool = False,
    ) -> int:
        rows = [
            (
                node_id,
                str(e["event_id"]),
                str(e["agent"]),
                str(e.get("provider") or ""),
                str(e.get("model") or "unknown"),
                str(e.get("project_key") or "unassigned"),
                str(e.get("project_name") or "Unassigned"),
                str(e.get("session_id") or ""),
                int(e["ts_ms"]),
                int(e.get("input_tokens") or 0),
                int(e.get("cache_read_tokens") or 0),
                int(e.get("cache_write_tokens") or 0),
                int(e.get("output_tokens") or 0),
                int(e.get("reasoning_tokens") or 0),
                None if e.get("cost_usd") is None else float(e["cost_usd"]),
                str(e.get("cost_source") or "estimated"),
                str(e.get("billing_mode") or "plan"),
            )
            for e in events
            if isinstance(e, dict) and e.get("event_id") and e.get("agent") and e.get("ts_ms") is not None
        ]
        with self._lock:
            cur = self._conn.cursor()
            if replace_all:
                cur.execute("DELETE FROM pushed_events WHERE node_id = ?", (node_id,))
            if rows:
                cur.executemany(
                    """
                    INSERT OR REPLACE INTO pushed_events (
                        node_id, event_id, agent, provider, model, project_key, project_name,
                        session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens,
                        output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            existing = cur.execute(
                "SELECT quotas_json, quotas_pushed_ms FROM pushed_nodes WHERE node_id = ?", (node_id,)
            ).fetchone()
            final_quotas = quotas_json if quotas_json is not None else (existing["quotas_json"] if existing else None)
            # Only a push that carries quotas refreshes their acquisition time
            final_quotas_ms = (
                pushed_ms if quotas_json is not None else (existing["quotas_pushed_ms"] if existing else None)
            )
            cur.execute(
                """
                INSERT OR REPLACE INTO pushed_nodes
                    (node_id, node_name, node_role, last_push_ms, quotas_json, quotas_pushed_ms)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (node_id, node_name, node_role, pushed_ms, final_quotas, final_quotas_ms),
            )
            self._revision += 1
            self._conn.commit()
            return len(rows)

    def get_pushed_nodes(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT node_id, node_name, node_role, last_push_ms, quotas_json, quotas_pushed_ms "
                "FROM pushed_nodes ORDER BY node_id"
            ).fetchall()
            return [dict(r) for r in rows]

    def query_pushed_events(
        self,
        *,
        node_id: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
    ) -> list[dict]:
        clauses: list[str] = []
        params: list[object] = []
        if node_id:
            clauses.append("e.node_id = ?")
            params.append(node_id)
        if since_ms is not None:
            clauses.append("e.ts_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("e.ts_ms <= ?")
            params.append(until_ms)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT e.node_id, n.node_name, n.node_role,
                   e.event_id, e.agent, e.provider, e.model, e.project_key, e.project_name,
                   '' AS project_path, e.session_id, e.ts_ms,
                   e.input_tokens, e.cache_read_tokens, e.cache_write_tokens,
                   e.output_tokens, e.reasoning_tokens, e.cost_usd, e.cost_source, e.billing_mode
            FROM pushed_events e
            JOIN pushed_nodes n ON n.node_id = e.node_id
            {where}
            ORDER BY e.ts_ms ASC
        """
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def get_push_watermark(self, target_url: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_ts_ms FROM push_watermarks WHERE target_url = ?", (target_url,)
            ).fetchone()
            return int(row["last_ts_ms"]) if row else 0

    def set_push_watermark(self, target_url: str, last_ts_ms: int, last_push_ms: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO push_watermarks (target_url, last_ts_ms, last_push_ms)
                VALUES (?, ?, ?)
                """,
                (target_url, last_ts_ms, last_push_ms),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Quota reading history (burn-rate pacing)
    # ------------------------------------------------------------------
    def record_quota_samples(
        self,
        samples: Iterable[dict[str, Any]],
        *,
        retention_ms: int = 8 * 86400_000,
        min_unchanged_gap_ms: int = 5 * 60_000,
        now_ms: int | None = None,
    ) -> int:
        """Append changed (or periodically repeated) quota readings; returns the number written.

        Rows past retention are pruned on every call, even when nothing is inserted.
        """
        effective_now = now_ms if now_ms is not None else int(time.time() * 1000)
        rows = [
            r
            for r in map(_clean_quota_sample, samples)
            if r is not None and r["observed_ms"] <= effective_now + MAX_FUTURE_SKEW_MS
        ]
        rows.sort(key=lambda r: r["observed_ms"])
        cutoff_ms = effective_now - retention_ms
        written = 0
        with self._lock:
            try:
                for r in rows:
                    if r["observed_ms"] < cutoff_ms:
                        continue
                    latest = self._conn.execute(
                        """
                        SELECT id, account_key, observed_ms, used_percent, resets_at_ms FROM quota_history
                        WHERE node_id = ? AND agent = ? AND window_kind = ?
                        ORDER BY observed_ms DESC, id DESC LIMIT 1
                        """,
                        (r["node_id"], r["agent"], r["window_kind"]),
                    ).fetchone()
                    if latest is not None:
                        if r["observed_ms"] < latest["observed_ms"]:
                            continue
                        if r["observed_ms"] == latest["observed_ms"]:
                            if (
                                r["account_key"] == latest["account_key"]
                                and r["used_percent"] == latest["used_percent"]
                                and r["resets_at_ms"] == latest["resets_at_ms"]
                            ):
                                continue
                            self._conn.execute(
                                """
                                UPDATE quota_history
                                SET account_key = :account_key,
                                    used_percent = :used_percent,
                                    resets_at_ms = :resets_at_ms,
                                    source = :source
                                WHERE id = :id
                                """,
                                {**r, "id": latest["id"]},
                            )
                            written += 1
                            continue
                        old, new = latest["resets_at_ms"], r["resets_at_ms"]
                        same_cycle = (old is None and new is None) or (
                            old is not None and new is not None and abs(new - old) <= RESET_JITTER_MS
                        )
                        if (
                            same_cycle
                            and r["account_key"] == latest["account_key"]
                            and r["used_percent"] == latest["used_percent"]
                            and r["observed_ms"] - latest["observed_ms"] < min_unchanged_gap_ms
                        ):
                            continue
                    self._conn.execute(
                        """
                        INSERT INTO quota_history (
                            node_id, agent, account_key, window_kind, observed_ms, used_percent, resets_at_ms, source
                        ) VALUES (
                            :node_id, :agent, :account_key, :window_kind, :observed_ms, :used_percent, :resets_at_ms, :source
                        )
                        """,
                        r,
                    )
                    written += 1
                self._conn.execute("DELETE FROM quota_history WHERE observed_ms < ?", (cutoff_ms,))
                if not self._in_batch:
                    self._conn.commit()
            except Exception:
                if not self._in_batch:
                    self._conn.rollback()
                raise
        return written

    def query_quota_history(
        self,
        *,
        node_id: str | None = None,
        agent: str | None = None,
        account_key: str | None = None,
        window_kind: str,
        since_ms: int,
        until_ms: int | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """History for one node's agent, or for one account across nodes; oldest first.

        When more than `limit` rows match, the newest ones are returned.
        """
        if account_key is None and (node_id is None or agent is None):
            raise ValueError("query_quota_history needs account_key or both node_id and agent")
        # Open-ended bounds are clamped into range; anything else out of range matches nothing
        since = _valid_ts_ms(max(since_ms, MIN_VALID_TS_MS))
        until = None if until_ms is None else _valid_ts_ms(min(until_ms, MAX_VALID_TS_MS))
        if since is None or (until_ms is not None and until is None):
            return []
        clauses = ["window_kind = ?", "observed_ms >= ?"]
        params: list[object] = [window_kind, since]
        for column, value in (("node_id", node_id), ("agent", agent), ("account_key", account_key)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if until is not None:
            clauses.append("observed_ms <= ?")
            params.append(until)
        sql = f"""
            SELECT id, node_id, agent, account_key, window_kind, observed_ms, used_percent, resets_at_ms, source
            FROM quota_history
            WHERE {' AND '.join(clauses)}
            ORDER BY observed_ms DESC, id DESC
            LIMIT ?
        """
        with self._lock:
            rows = self._conn.execute(sql, (*params, max(0, limit))).fetchall()
        return [dict(r) for r in reversed(rows)]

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

    def pushed_window_token_summary(self, node_id: str, agent: str, since_ms: int) -> dict[str, int | float | None]:
        """Fast rolling-window summary for a locally indexed pushed node (e.g. WSL)."""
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
                FROM pushed_events
                WHERE node_id = ? AND agent = ? AND ts_ms >= ?
                """,
                (node_id, agent, since_ms),
            ).fetchone()
            return dict(row) if row else {}

    def pushed_agent_top_models(self, node_id: str, agent: str, since_ms: int, limit: int = 5) -> list[dict[str, object]]:
        """Top models used on a locally indexed pushed node (e.g. WSL)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT model,
                       COUNT(*) AS turns,
                       COALESCE(SUM(input_tokens + cache_read_tokens + cache_write_tokens + output_tokens), 0) AS tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                FROM pushed_events
                WHERE node_id = ? AND agent = ? AND ts_ms >= ? AND model != ''
                GROUP BY model
                ORDER BY tokens DESC
                LIMIT ?
                """,
                (node_id, agent, since_ms, limit),
            ).fetchall()
            return [
                {
                    "model": str(r["model"]),
                    "turns": int(r["turns"] or 0),
                    "tokens": int(r["tokens"] or 0),
                    "costUsd": round(float(r["cost_usd"] or 0.0), 4),
                }
                for r in rows
            ]
