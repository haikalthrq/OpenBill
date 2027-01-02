"""Incremental SQLite cache for ultra-fast usage indexing, provenance, and atomic sync."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import sqlite3
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Iterator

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
from openbill.schema import SCHEMA_VERSION, normalize_reasoning_effort

if TYPE_CHECKING:
    from openbill.parsers.base import UsageEvent


_MAX_SAFE_INT = (1 << 62) - 1
_MAX_EVENT_TOKENS = 10**9        # 1B tokens/turn cap preventing SQLite 64-bit aggregate overflow
_MAX_EVENT_COST_USD = 1e9        # $1B/turn cap preventing float aggregate overflow to inf
_STAGE_TTL_MS = 3_600_000        # 1 hour stale open staging payload cleanup
_HIST_MOD_OVERLAP_MS = 10 * 60 * 1000  # Modifications/insertions older than 10m trigger full Hub reconcile
_CANONICAL_EXPORT_COLS = (
    "agent",
    "provider",
    "model",
    "reasoning_effort",
    "project_key",
    "project_name",
    "session_id",
    "ts_ms",
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cost_usd",
    "cost_source",
    "billing_mode",
    "request_id",
    "source_id",
    "cache_write_5m_tokens",
    "cache_write_1h_tokens",
    "pricing_version",
    "schema_version",
    "data_quality_flags",
)
_CANONICAL_EXPORT_SQL = ", ".join(_CANONICAL_EXPORT_COLS)
_TS_EXPORT_IDX = _CANONICAL_EXPORT_COLS.index("ts_ms")


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=15000;

CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS indexed_files (
    source_file     TEXT PRIMARY KEY,
    agent           TEXT NOT NULL,
    mtime_ns        INTEGER NOT NULL,
    size_bytes      INTEGER NOT NULL,
    indexed_at      INTEGER NOT NULL,
    schema_version  INTEGER NOT NULL DEFAULT 1,
    pricing_version TEXT NOT NULL DEFAULT '',
    lineage_key     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS usage_events (
    event_id              TEXT PRIMARY KEY,
    agent                 TEXT NOT NULL,
    provider              TEXT NOT NULL,
    model                 TEXT NOT NULL,
    project_key           TEXT NOT NULL,
    project_name          TEXT NOT NULL,
    project_path          TEXT NOT NULL,
    session_id            TEXT NOT NULL,
    ts_ms                 INTEGER NOT NULL,
    input_tokens          INTEGER NOT NULL,
    cache_read_tokens     INTEGER NOT NULL,
    cache_write_tokens    INTEGER NOT NULL,
    output_tokens         INTEGER NOT NULL,
    reasoning_tokens      INTEGER NOT NULL,
    reasoning_effort      TEXT NOT NULL DEFAULT '',
    cost_usd              REAL,
    cost_source           TEXT NOT NULL,
    billing_mode          TEXT NOT NULL,
    source_file           TEXT NOT NULL,
    request_id            TEXT NOT NULL DEFAULT '',
    source_id             TEXT NOT NULL DEFAULT '',
    cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    pricing_version       TEXT NOT NULL DEFAULT '',
    schema_version        INTEGER NOT NULL DEFAULT 1,
    data_quality_flags    TEXT NOT NULL DEFAULT '',
    observation_count     INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_events_ts ON usage_events(ts_ms);
CREATE INDEX IF NOT EXISTS idx_events_agent_ts ON usage_events(agent, ts_ms);
CREATE INDEX IF NOT EXISTS idx_events_project_ts ON usage_events(project_key, ts_ms);
CREATE INDEX IF NOT EXISTS idx_events_source ON usage_events(source_file);

CREATE TABLE IF NOT EXISTS usage_event_observations (
    source_file           TEXT NOT NULL,
    event_id              TEXT NOT NULL,
    agent                 TEXT NOT NULL,
    provider              TEXT NOT NULL,
    model                 TEXT NOT NULL,
    project_key           TEXT NOT NULL,
    project_name          TEXT NOT NULL,
    project_path          TEXT NOT NULL,
    session_id            TEXT NOT NULL,
    ts_ms                 INTEGER NOT NULL,
    input_tokens          INTEGER NOT NULL,
    cache_read_tokens     INTEGER NOT NULL,
    cache_write_tokens    INTEGER NOT NULL,
    output_tokens         INTEGER NOT NULL,
    reasoning_tokens      INTEGER NOT NULL,
    reasoning_effort      TEXT NOT NULL DEFAULT '',
    cost_usd              REAL,
    cost_source           TEXT NOT NULL,
    billing_mode          TEXT NOT NULL,
    request_id            TEXT NOT NULL DEFAULT '',
    source_id             TEXT NOT NULL DEFAULT '',
    cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    pricing_version       TEXT NOT NULL DEFAULT '',
    schema_version        INTEGER NOT NULL DEFAULT 1,
    data_quality_flags    TEXT NOT NULL DEFAULT '',
    rank_score            INTEGER NOT NULL DEFAULT 0,
    diagnostics_json      TEXT,
    PRIMARY KEY (source_file, event_id)
);

CREATE INDEX IF NOT EXISTS idx_obs_event_id ON usage_event_observations(event_id);
CREATE INDEX IF NOT EXISTS idx_obs_agent_source ON usage_event_observations(agent, source_file);

CREATE TABLE IF NOT EXISTS usage_event_diagnostics (
    event_id         TEXT PRIMARY KEY,
    diagnostics_json TEXT NOT NULL,
    updated_ms       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS local_rate_limits (
    key          TEXT PRIMARY KEY,
    agent        TEXT NOT NULL,
    provider     TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    observed_ms  INTEGER NOT NULL,
    source_file  TEXT
);

CREATE TABLE IF NOT EXISTS quota_cache (
    agent        TEXT PRIMARY KEY,
    status       TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    fetched_ms   INTEGER NOT NULL,
    error_text   TEXT
);

CREATE TABLE IF NOT EXISTS pushed_nodes (
    node_id          TEXT PRIMARY KEY,
    node_name        TEXT NOT NULL,
    node_role        TEXT NOT NULL,
    last_push_ms     INTEGER NOT NULL,
    quotas_json      TEXT,
    quotas_pushed_ms INTEGER,
    last_replace_ms  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pushed_replace_batches (
    node_id    TEXT NOT NULL,
    batch_id   TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    status     TEXT NOT NULL DEFAULT 'open',
    PRIMARY KEY (node_id, batch_id)
);

CREATE TABLE IF NOT EXISTS pushed_events (
    node_id               TEXT NOT NULL,
    event_id              TEXT NOT NULL,
    agent                 TEXT NOT NULL,
    provider              TEXT NOT NULL,
    model                 TEXT NOT NULL,
    project_key           TEXT NOT NULL,
    project_name          TEXT NOT NULL,
    session_id            TEXT NOT NULL,
    ts_ms                 INTEGER NOT NULL,
    input_tokens          INTEGER NOT NULL,
    cache_read_tokens     INTEGER NOT NULL,
    cache_write_tokens    INTEGER NOT NULL,
    output_tokens         INTEGER NOT NULL,
    reasoning_tokens      INTEGER NOT NULL,
    reasoning_effort      TEXT NOT NULL DEFAULT '',
    cost_usd              REAL,
    cost_source           TEXT NOT NULL,
    billing_mode          TEXT NOT NULL,
    request_id            TEXT NOT NULL DEFAULT '',
    source_id             TEXT NOT NULL DEFAULT '',
    cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    pricing_version       TEXT NOT NULL DEFAULT '',
    schema_version        INTEGER NOT NULL DEFAULT 1,
    data_quality_flags    TEXT NOT NULL DEFAULT '',
    observation_count     INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (node_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_pushed_events_ts ON pushed_events(ts_ms);
CREATE INDEX IF NOT EXISTS idx_pushed_events_node_ts ON pushed_events(node_id, ts_ms);

CREATE TABLE IF NOT EXISTS pushed_events_stage (
    node_id               TEXT NOT NULL,
    batch_id              TEXT NOT NULL,
    event_id              TEXT NOT NULL,
    agent                 TEXT NOT NULL,
    provider              TEXT NOT NULL,
    model                 TEXT NOT NULL,
    project_key           TEXT NOT NULL,
    project_name          TEXT NOT NULL,
    session_id            TEXT NOT NULL,
    ts_ms                 INTEGER NOT NULL,
    input_tokens          INTEGER NOT NULL,
    cache_read_tokens     INTEGER NOT NULL,
    cache_write_tokens    INTEGER NOT NULL,
    output_tokens         INTEGER NOT NULL,
    reasoning_tokens      INTEGER NOT NULL,
    reasoning_effort      TEXT NOT NULL DEFAULT '',
    cost_usd              REAL,
    cost_source           TEXT NOT NULL,
    billing_mode          TEXT NOT NULL,
    request_id            TEXT NOT NULL DEFAULT '',
    source_id             TEXT NOT NULL DEFAULT '',
    cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    pricing_version       TEXT NOT NULL DEFAULT '',
    schema_version        INTEGER NOT NULL DEFAULT 1,
    data_quality_flags    TEXT NOT NULL DEFAULT '',
    observation_count     INTEGER NOT NULL DEFAULT 1,
    staged_ms             INTEGER NOT NULL,
    diagnostics_json      TEXT,
    PRIMARY KEY (node_id, batch_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_pushed_stage_node_batch ON pushed_events_stage(node_id, batch_id);

CREATE TABLE IF NOT EXISTS pushed_event_diagnostics (
    node_id          TEXT NOT NULL,
    event_id         TEXT NOT NULL,
    diagnostics_json TEXT NOT NULL,
    updated_ms       INTEGER NOT NULL,
    PRIMARY KEY (node_id, event_id)
);

CREATE TABLE IF NOT EXISTS pushed_event_diagnostics_stage (
    node_id          TEXT NOT NULL,
    batch_id         TEXT NOT NULL,
    event_id         TEXT NOT NULL,
    diagnostics_json TEXT NOT NULL,
    PRIMARY KEY (node_id, batch_id, event_id)
);

CREATE TABLE IF NOT EXISTS pushed_event_observations (
    node_id               TEXT NOT NULL,
    source_file           TEXT NOT NULL,
    event_id              TEXT NOT NULL,
    agent                 TEXT NOT NULL,
    provider              TEXT NOT NULL,
    model                 TEXT NOT NULL,
    project_key           TEXT NOT NULL,
    project_name          TEXT NOT NULL,
    session_id            TEXT NOT NULL,
    ts_ms                 INTEGER NOT NULL,
    input_tokens          INTEGER NOT NULL,
    cache_read_tokens     INTEGER NOT NULL,
    cache_write_tokens    INTEGER NOT NULL,
    output_tokens         INTEGER NOT NULL,
    reasoning_tokens      INTEGER NOT NULL,
    reasoning_effort      TEXT NOT NULL DEFAULT '',
    cost_usd              REAL,
    cost_source           TEXT NOT NULL,
    billing_mode          TEXT NOT NULL,
    request_id            TEXT NOT NULL DEFAULT '',
    source_id             TEXT NOT NULL DEFAULT '',
    cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    pricing_version       TEXT NOT NULL DEFAULT '',
    schema_version        INTEGER NOT NULL DEFAULT 1,
    data_quality_flags    TEXT NOT NULL DEFAULT '',
    rank_score            INTEGER NOT NULL DEFAULT 0,
    diagnostics_json      TEXT,
    PRIMARY KEY (node_id, source_file, event_id)
);

CREATE INDEX IF NOT EXISTS idx_pushed_obs_node_event ON pushed_event_observations(node_id, event_id);

CREATE TABLE IF NOT EXISTS push_watermarks (
    target_url   TEXT PRIMARY KEY,
    last_ts_ms   INTEGER NOT NULL,
    last_push_ms INTEGER NOT NULL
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
    source       TEXT NOT NULL,
    quota_group  TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_quota_hist_obs ON quota_history(observed_ms);
"""


def _sanitize_nonfinite_json(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_nonfinite_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_nonfinite_json(v) for v in obj]
    return obj


def _validate_quotas_json(quotas_json: str | None) -> str | None:
    """Recursively scrub any non-finite float (inf/-inf/nan) before persisting quota JSON."""
    if quotas_json is None:
        return None
    try:
        parsed = json.loads(quotas_json)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    sanitized = _sanitize_nonfinite_json(parsed)
    return json.dumps(sanitized, separators=(",", ":"), allow_nan=False)


def _rate_limit_dirs(payload_json: str) -> str | None:
    """Profile directory stamp recorded in a local rate-limit payload, if any."""
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError):
        return None
    dirs = payload.get("_profileDirs") if isinstance(payload, dict) else None
    return dirs if isinstance(dirs, str) else None


def _valid_nonneg_int(value: Any, *, default: int | None = 0, max_val: int = _MAX_SAFE_INT) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= max_val else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0 or value > max_val or int(value) != value:
            return None
        return int(value)
    return None


def _valid_event_ts_ms(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= MAX_VALID_TS_MS else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0.0 or value > float(MAX_VALID_TS_MS):
            return None
        iv = int(value)
        return iv if float(iv) == value else None
    return None


def _valid_opt_cost(value: Any) -> tuple[bool, float | None]:
    if value is None:
        return True, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, None
    try:
        f = float(value)
    except OverflowError:
        return False, None
    if not math.isfinite(f) or f < 0.0 or f > _MAX_EVENT_COST_USD:
        return False, None
    return True, f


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
    row["quota_group"] = str(sample.get("quota_group") or "")
    return row


def _add_missing_columns(conn: sqlite3.Connection, table: str, specs: tuple[tuple[str, str], ...]) -> None:
    existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    for col, ddl in specs:
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def _sanitize_diag(raw: Any) -> dict[str, Any] | None:
    from openbill.parsers.base import sanitize_event_diagnostics
    return sanitize_event_diagnostics(raw)


def _serialize_diagnostics(raw: Any) -> str | None:
    """Sanitize and compactly serialize optional sidecar diagnostics JSON (None if empty/invalid)."""
    clean = _sanitize_diag(raw if isinstance(raw, dict) else None)
    if not clean:
        return None
    return json.dumps(clean, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _deserialize_diagnostics(raw_json: Any) -> dict[str, Any] | None:
    if not isinstance(raw_json, str) or not raw_json:
        return None
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return None
    return _sanitize_diag(parsed if isinstance(parsed, dict) else None)


def _event_to_obs_tuple(e: UsageEvent) -> tuple[Any, ...]:
    return (
        e.source_file,
        e.event_id,
        e.agent,
        e.provider,
        e.model,
        e.project_key,
        e.project_name,
        e.project_path,
        e.session_id,
        int(e.ts_ms),
        max(0, int(e.input_tokens)),
        max(0, int(e.cache_read_tokens)),
        max(0, int(e.cache_write_tokens)),
        max(0, int(e.output_tokens)),
        max(0, int(e.reasoning_tokens)),
        e.cost_usd,
        e.cost_source,
        e.billing_mode,
        e.request_id or "",
        e.source_id or "",
        normalize_reasoning_effort(e.reasoning_effort),
        max(0, int(e.cache_write_5m_tokens)),
        max(0, int(e.cache_write_1h_tokens)),
        e.pricing_version or "",
        int(e.schema_version or SCHEMA_VERSION),
        e.data_quality_flags or "",
        int(e.rank_score or 0),
        _serialize_diagnostics(getattr(e, "diagnostics", None)),
    )


def _validate_pushed_event(node_id: str, e: Any) -> tuple[Any, ...] | None:
    if not isinstance(e, dict):
        return None
    event_id = e.get("event_id")
    agent = e.get("agent")
    if not is_utf8_text(event_id, non_empty=True) or not is_utf8_text(agent, non_empty=True):
        return None
    ts_ms = _valid_event_ts_ms(e.get("ts_ms"))
    if ts_ms is None:
        return None
    in_tok = _valid_nonneg_int(e.get("input_tokens"), max_val=_MAX_EVENT_TOKENS)
    cr_tok = _valid_nonneg_int(e.get("cache_read_tokens"), max_val=_MAX_EVENT_TOKENS)
    cw_tok = _valid_nonneg_int(e.get("cache_write_tokens"), max_val=_MAX_EVENT_TOKENS)
    out_tok = _valid_nonneg_int(e.get("output_tokens"), max_val=_MAX_EVENT_TOKENS)
    rea_tok = _valid_nonneg_int(e.get("reasoning_tokens"), max_val=_MAX_EVENT_TOKENS)
    cw5_tok = _valid_nonneg_int(e.get("cache_write_5m_tokens"), max_val=_MAX_EVENT_TOKENS)
    cw1h_tok = _valid_nonneg_int(e.get("cache_write_1h_tokens"), max_val=_MAX_EVENT_TOKENS)
    obs_cnt = _valid_nonneg_int(e.get("observation_count"), default=1, max_val=10**9)
    sch_ver = _valid_nonneg_int(e.get("schema_version"), default=1, max_val=10**9)
    if None in (in_tok, cr_tok, cw_tok, out_tok, rea_tok, cw5_tok, cw1h_tok, obs_cnt, sch_ver):
        return None
    cost_ok, cost_usd = _valid_opt_cost(e.get("cost_usd"))
    if not cost_ok:
        return None
    return (
        node_id,
        str(event_id),
        str(agent),
        str(e.get("provider") or ""),
        str(e.get("model") or "unknown"),
        str(e.get("project_key") or "unassigned"),
        str(e.get("project_name") or "Unassigned"),
        str(e.get("session_id") or ""),
        ts_ms,
        in_tok,
        cr_tok,
        cw_tok,
        out_tok,
        rea_tok,
        cost_usd,
        str(e.get("cost_source") or "estimated"),
        str(e.get("billing_mode") or "plan"),
        str(e.get("request_id") or ""),
        str(e.get("source_id") or ""),
        normalize_reasoning_effort(e.get("reasoning_effort")),
        cw5_tok,
        cw1h_tok,
        str(e.get("pricing_version") or ""),
        max(1, int(sch_ver or 1)),
        str(e.get("data_quality_flags") or ""),
        max(1, int(obs_cnt or 1)),
    )


class UsageStore:
    """Thread-safe SQLite store holding normalized, non-secret usage telemetry & provenance."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._revision = 0
        # Explicit transaction management (`isolation_level=None`) eliminates cross-thread
        # implicit-transaction leakage and guarantees clean rollback on any error.
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(SCHEMA_SQL)
        with self._tx():
            self._migrate()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        """Acquire exclusive lock + explicit SQLite transaction (or nested SAVEPOINT)."""
        with self._lock:
            if self._tx_depth == 0:
                self._conn.execute("BEGIN IMMEDIATE")
                self._tx_depth = 1
                try:
                    yield
                    self._conn.execute("COMMIT")
                except BaseException:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    self._tx_depth = 0
            else:
                sp = f"ob_sp_{self._tx_depth}"
                self._tx_depth += 1
                self._conn.execute(f"SAVEPOINT {sp}")
                try:
                    yield
                    self._conn.execute(f"RELEASE SAVEPOINT {sp}")
                except BaseException:
                    try:
                        self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                        self._conn.execute(f"RELEASE SAVEPOINT {sp}")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    self._tx_depth -= 1

    def _migrate(self) -> None:
        _add_missing_columns(self._conn, "quota_history", (("quota_group", "TEXT NOT NULL DEFAULT ''"),))
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_quota_history_node_group_time ON quota_history(node_id, agent, window_kind, quota_group, observed_ms)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_quota_history_acct_group_time ON quota_history(account_key, window_kind, quota_group, observed_ms)")
        _add_missing_columns(
            self._conn,
            "pushed_nodes",
            (
                ("quotas_pushed_ms", "INTEGER"),
                ("last_replace_ms", "INTEGER NOT NULL DEFAULT 0"),
            ),
        )
        _add_missing_columns(
            self._conn,
            "pushed_replace_batches",
            (
                ("status", "TEXT NOT NULL DEFAULT 'open'"),
            ),
        )
        _add_missing_columns(self._conn, "local_rate_limits", (("source_file", "TEXT"),))
        _add_missing_columns(
            self._conn,
            "indexed_files",
            (
                ("schema_version", "INTEGER NOT NULL DEFAULT 1"),
                ("pricing_version", "TEXT NOT NULL DEFAULT ''"),
                ("lineage_key", "TEXT NOT NULL DEFAULT ''"),
            ),
        )
        v2_event_cols = (
            ("request_id", "TEXT NOT NULL DEFAULT ''"),
            ("source_id", "TEXT NOT NULL DEFAULT ''"),
            ("cache_write_5m_tokens", "INTEGER NOT NULL DEFAULT 0"),
            ("cache_write_1h_tokens", "INTEGER NOT NULL DEFAULT 0"),
            ("pricing_version", "TEXT NOT NULL DEFAULT ''"),
            ("schema_version", "INTEGER NOT NULL DEFAULT 1"),
            ("data_quality_flags", "TEXT NOT NULL DEFAULT ''"),
            ("observation_count", "INTEGER NOT NULL DEFAULT 1"),
        )
        _add_missing_columns(self._conn, "usage_events", v2_event_cols)
        _add_missing_columns(self._conn, "pushed_events", v2_event_cols)

        effort_col = (("reasoning_effort", "TEXT NOT NULL DEFAULT ''"),)
        for table in (
            "usage_events",
            "usage_event_observations",
            "pushed_events",
            "pushed_events_stage",
            "pushed_event_observations",
        ):
            _add_missing_columns(self._conn, table, effort_col)

        diag_col = (("diagnostics_json", "TEXT"),)
        for table in (
            "usage_event_observations",
            "pushed_events_stage",
            "pushed_event_observations",
        ):
            _add_missing_columns(self._conn, table, diag_col)

        # Backfill observations table from legacy usage_events on first upgrade so file
        # pruning and cross-file deduplication immediately behave consistently.
        obs_count = self._conn.execute("SELECT COUNT(*) FROM usage_event_observations").fetchone()[0]
        if obs_count == 0:
            ev_count = self._conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]
            if ev_count > 0:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO usage_event_observations (
                        source_file, event_id, agent, provider, model, project_key, project_name,
                        project_path, session_id, ts_ms, input_tokens, cache_read_tokens,
                        cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_source,
                        billing_mode, request_id, source_id, reasoning_effort, cache_write_5m_tokens,
                        cache_write_1h_tokens, pricing_version, schema_version,
                        data_quality_flags, rank_score
                    )
                    SELECT
                        source_file, event_id, agent, provider, model, project_key, project_name,
                        project_path, session_id, ts_ms, input_tokens, cache_read_tokens,
                        cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_source,
                        billing_mode, request_id, source_id, reasoning_effort, cache_write_5m_tokens,
                        cache_write_1h_tokens, pricing_version, schema_version,
                        data_quality_flags, output_tokens
                    FROM usage_events
                    """
                )

        self._conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )

    @property
    def revision(self) -> int:
        """Monotonic revision combining in-process writes and SQLite cross-process `PRAGMA data_version`."""
        with self._lock:
            try:
                dv = int(self._conn.execute("PRAGMA data_version").fetchone()[0])
            except sqlite3.Error:
                dv = 0
            return (self._revision << 32) | (dv & 0xFFFFFFFF)

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._tx():
            self._conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                (key, value),
            )

    def begin_batch(self) -> None:
        """Retained for backward compatibility; writes now use isolated explicit transactions."""
        return

    def commit_batch(self) -> None:
        """Retained for backward compatibility; writes commit atomically per transaction."""
        return

    def rollback_batch(self) -> None:
        """Retained for backward compatibility."""
        return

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

    def get_indexed_files_meta(self, agent: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT source_file, mtime_ns, size_bytes, schema_version, pricing_version, lineage_key
                FROM indexed_files
                WHERE agent = ?
                """,
                (agent,),
            ).fetchall()
            return {
                r["source_file"]: {
                    "mtime_ns": int(r["mtime_ns"]),
                    "size_bytes": int(r["size_bytes"]),
                    "schema_version": int(r["schema_version"] or 1),
                    "pricing_version": str(r["pricing_version"] or ""),
                    "lineage_key": str(r["lineage_key"] or ""),
                }
                for r in rows
            }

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
        *,
        schema_version: int = SCHEMA_VERSION,
        pricing_version: str = "",
        lineage_key: str = "",
    ) -> None:
        with self._tx():
            self._conn.execute(
                """
                INSERT OR REPLACE INTO indexed_files (
                    source_file, agent, mtime_ns, size_bytes, indexed_at,
                    schema_version, pricing_version, lineage_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_file,
                    agent,
                    mtime_ns,
                    size_bytes,
                    indexed_at_ms,
                    schema_version,
                    pricing_version,
                    lineage_key,
                ),
            )

    def _bump_reconcile_gen_in_cur(self, cur: sqlite3.Cursor, scope: str) -> None:
        key = f"reconcile_gen::{scope}"
        row = cur.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
        cur_val = int(row["value"]) if row else 0
        cur.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
            (key, str(cur_val + 1)),
        )

    def get_reconcile_gen(self, scope: str = "local") -> int:
        val = self.get_meta(f"reconcile_gen::{scope}", "0")
        try:
            return int(val)
        except ValueError:
            return 0

    def has_stale_version_events(self, schema_version: int, pricing_version: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM usage_events
                WHERE schema_version != ? OR pricing_version != ?
                LIMIT 1
                """,
                (schema_version, pricing_version),
            ).fetchone()
            return row is not None

    def has_stale_pushed_version_events(self, node_id: str, schema_version: int, pricing_version: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM pushed_events
                WHERE node_id = ? AND (schema_version != ? OR pricing_version != ?)
                LIMIT 1
                """,
                (node_id, schema_version, pricing_version),
            ).fetchone()
            return row is not None

    def _reconcile_canonical_events(self, cur: sqlite3.Cursor, affected_ids: set[str]) -> None:
        """Materialize canonical `usage_events` rows deterministically from surviving observations."""
        if not affected_ids:
            return
        id_list = sorted(affected_ids)
        chunk_size = 400
        now_ms = int(time.time() * 1000)
        max_existing_ts = int(cur.execute("SELECT COALESCE(MAX(ts_ms), -1) FROM usage_events").fetchone()[0])
        hist_cutoff = max(now_ms, max_existing_ts) - _HIST_MOD_OVERLAP_MS
        needs_hub_reconcile = False
        for i in range(0, len(id_list), chunk_size):
            batch = id_list[i : i + chunk_size]
            placeholders = ",".join("?" for _ in batch)
            existing_before = {
                r["event_id"]: (*tuple(r[c] for c in _CANONICAL_EXPORT_COLS), int(r["observation_count"]))
                for r in cur.execute(
                    f"""
                    SELECT event_id, {_CANONICAL_EXPORT_SQL}, observation_count
                    FROM usage_events
                    WHERE event_id IN ({placeholders})
                    """,
                    batch,
                ).fetchall()
            }
            rows = cur.execute(
                f"""
                SELECT
                    source_file, event_id, agent, provider, model, project_key, project_name,
                    project_path, session_id, ts_ms, input_tokens, cache_read_tokens,
                    cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_source,
                    billing_mode, request_id, source_id, reasoning_effort, cache_write_5m_tokens,
                    cache_write_1h_tokens, pricing_version, schema_version,
                    data_quality_flags, rank_score, diagnostics_json
                FROM usage_event_observations
                WHERE event_id IN ({placeholders})
                ORDER BY event_id ASC, rank_score DESC, output_tokens DESC, ts_ms ASC, source_file ASC
                """,
                batch,
            ).fetchall()

            winners: dict[str, sqlite3.Row] = {}
            counts: dict[str, int] = {}
            for r in rows:
                eid = r["event_id"]
                counts[eid] = counts.get(eid, 0) + 1
                if eid not in winners:
                    winners[eid] = r

            to_delete = [eid for eid in batch if eid not in winners and eid in existing_before]
            if to_delete:
                needs_hub_reconcile = True
                del_ph = ",".join("?" for _ in to_delete)
                cur.execute(f"DELETE FROM usage_events WHERE event_id IN ({del_ph})", to_delete)
                cur.execute(f"DELETE FROM usage_event_diagnostics WHERE event_id IN ({del_ph})", to_delete)
            else:
                orphan_check = [eid for eid in batch if eid not in winners]
                if orphan_check:
                    del_ph = ",".join("?" for _ in orphan_check)
                    cur.execute(f"DELETE FROM usage_event_diagnostics WHERE event_id IN ({del_ph})", orphan_check)

            if winners:
                if not needs_hub_reconcile:
                    for eid, w in winners.items():
                        prev = existing_before.get(eid)
                        new_sig = (*tuple(w[c] for c in _CANONICAL_EXPORT_COLS), counts[eid])
                        new_ts = int(w["ts_ms"])
                        if prev is None:
                            if new_ts < hist_cutoff:
                                needs_hub_reconcile = True
                                break
                        elif prev != new_sig:
                            prev_ts = int(prev[_TS_EXPORT_IDX])
                            if new_ts < hist_cutoff or prev_ts < hist_cutoff:
                                needs_hub_reconcile = True
                                break
                cur.executemany(
                    """
                    INSERT OR REPLACE INTO usage_events (
                        event_id, agent, provider, model, reasoning_effort, project_key, project_name, project_path,
                        session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens,
                        output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode,
                        source_file, request_id, source_id, cache_write_5m_tokens,
                        cache_write_1h_tokens, pricing_version, schema_version,
                        data_quality_flags, observation_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            w["event_id"],
                            w["agent"],
                            w["provider"],
                            w["model"],
                            w["reasoning_effort"],
                            w["project_key"],
                            w["project_name"],
                            w["project_path"],
                            w["session_id"],
                            w["ts_ms"],
                            w["input_tokens"],
                            w["cache_read_tokens"],
                            w["cache_write_tokens"],
                            w["output_tokens"],
                            w["reasoning_tokens"],
                            w["cost_usd"],
                            w["cost_source"],
                            w["billing_mode"],
                            w["source_file"],
                            w["request_id"],
                            w["source_id"],
                            w["cache_write_5m_tokens"],
                            w["cache_write_1h_tokens"],
                            w["pricing_version"],
                            w["schema_version"],
                            w["data_quality_flags"],
                            counts[w["event_id"]],
                        )
                        for w in winners.values()
                    ],
                )
                diag_upserts: list[tuple[str, str, int]] = []
                diag_deletes: list[str] = []
                for eid, w in winners.items():
                    dj = w["diagnostics_json"]
                    if isinstance(dj, str) and dj:
                        diag_upserts.append((eid, dj, now_ms))
                    else:
                        diag_deletes.append(eid)
                if diag_upserts:
                    cur.executemany(
                        """
                        INSERT OR REPLACE INTO usage_event_diagnostics (event_id, diagnostics_json, updated_ms)
                        VALUES (?, ?, ?)
                        """,
                        diag_upserts,
                    )
                if diag_deletes:
                    dd_ph = ",".join("?" for _ in diag_deletes)
                    cur.execute(
                        f"DELETE FROM usage_event_diagnostics WHERE event_id IN ({dd_ph})",
                        diag_deletes,
                    )
        if needs_hub_reconcile:
            self._bump_reconcile_gen_in_cur(cur, "local")

    def _replace_file_in_cur(
        self,
        cur: sqlite3.Cursor,
        agent: str,
        source_file: str,
        mtime_ns: int,
        size_bytes: int,
        indexed_at_ms: int,
        events: Iterable[UsageEvent],
        *,
        schema_version: int = SCHEMA_VERSION,
        pricing_version: str = "",
        lineage_key: str = "",
    ) -> tuple[int, set[str]]:
        # Deduplicate duplicate event_ids within the same file deterministically by rank_score
        by_eid: dict[str, UsageEvent] = {}
        for e in events:
            prev = by_eid.get(e.event_id)
            if prev is None or (e.rank_score, e.output_tokens) > (prev.rank_score, prev.output_tokens):
                by_eid[e.event_id] = e
        obs_rows = [_event_to_obs_tuple(e) for e in by_eid.values()]

        old_ids = {
            r["event_id"]
            for r in cur.execute(
                "SELECT event_id FROM usage_event_observations WHERE source_file = ?",
                (source_file,),
            ).fetchall()
        }
        # Also catch any legacy rows still attributed via usage_events.source_file
        old_ids.update(
            r["event_id"]
            for r in cur.execute(
                "SELECT event_id FROM usage_events WHERE source_file = ?",
                (source_file,),
            ).fetchall()
        )
        cur.execute("DELETE FROM usage_event_observations WHERE source_file = ?", (source_file,))
        if obs_rows:
            cur.executemany(
                """
                INSERT OR REPLACE INTO usage_event_observations (
                    source_file, event_id, agent, provider, model, project_key, project_name,
                    project_path, session_id, ts_ms, input_tokens, cache_read_tokens,
                    cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_source,
                    billing_mode, request_id, source_id, reasoning_effort, cache_write_5m_tokens,
                    cache_write_1h_tokens, pricing_version, schema_version,
                    data_quality_flags, rank_score, diagnostics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                obs_rows,
            )
        cur.execute(
            """
            INSERT OR REPLACE INTO indexed_files (
                source_file, agent, mtime_ns, size_bytes, indexed_at,
                schema_version, pricing_version, lineage_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source_file,
                agent,
                mtime_ns,
                size_bytes,
                indexed_at_ms,
                schema_version,
                pricing_version,
                lineage_key,
            ),
        )
        affected = old_ids | set(by_eid.keys())
        return len(obs_rows), affected

    def replace_file_events(
        self,
        agent: str,
        source_file: str,
        mtime_ns: int,
        size_bytes: int,
        indexed_at_ms: int,
        events: Iterable[UsageEvent],
        *,
        schema_version: int = SCHEMA_VERSION,
        pricing_version: str = "",
        lineage_key: str = "",
    ) -> int:
        with self._tx():
            cur = self._conn.cursor()
            count, affected = self._replace_file_in_cur(
                cur,
                agent,
                source_file,
                mtime_ns,
                size_bytes,
                indexed_at_ms,
                events,
                schema_version=schema_version,
                pricing_version=pricing_version,
                lineage_key=lineage_key,
            )
            self._reconcile_canonical_events(cur, affected)
        with self._lock:
            self._revision += 1
        return count

    def replace_files_batch(
        self,
        agent: str,
        entries: list[dict[str, Any]],
        *,
        active_files: set[str] | None = None,
    ) -> tuple[int, int]:
        """Atomically replace a batch of parsed files (and optionally prune missing ones) in ONE transaction."""
        total_events = 0
        pruned_count = 0
        with self._tx():
            cur = self._conn.cursor()
            affected: set[str] = set()
            for item in entries:
                cnt, aff = self._replace_file_in_cur(
                    cur,
                    agent,
                    item["source_file"],
                    item["mtime_ns"],
                    item["size_bytes"],
                    item["indexed_at_ms"],
                    item["events"],
                    schema_version=int(item.get("schema_version", SCHEMA_VERSION)),
                    pricing_version=str(item.get("pricing_version", "")),
                    lineage_key=str(item.get("lineage_key", "")),
                )
                total_events += cnt
                affected |= aff

            if active_files is not None:
                existing = {
                    r["source_file"]
                    for r in cur.execute(
                        "SELECT source_file FROM indexed_files WHERE agent = ?", (agent,)
                    ).fetchall()
                }
                stale = existing - active_files
                for sf in stale:
                    affected.update(
                        r["event_id"]
                        for r in cur.execute(
                            "SELECT event_id FROM usage_event_observations WHERE source_file = ?", (sf,)
                        ).fetchall()
                    )
                    affected.update(
                        r["event_id"]
                        for r in cur.execute(
                            "SELECT event_id FROM usage_events WHERE source_file = ?", (sf,)
                        ).fetchall()
                    )
                    cur.execute("DELETE FROM usage_event_observations WHERE source_file = ?", (sf,))
                    cur.execute("DELETE FROM indexed_files WHERE source_file = ?", (sf,))
                    pruned_count += 1

            self._reconcile_canonical_events(cur, affected)
        if entries or pruned_count:
            with self._lock:
                self._revision += 1
        return total_events, pruned_count

    def prune_missing_files(self, agent: str, active_files: set[str]) -> int:
        with self._tx():
            cur = self._conn.cursor()
            existing = {
                r["source_file"]
                for r in cur.execute(
                    "SELECT source_file FROM indexed_files WHERE agent = ?", (agent,)
                ).fetchall()
            }
            stale = existing - active_files
            if not stale:
                return 0
            affected: set[str] = set()
            for sf in stale:
                affected.update(
                    r["event_id"]
                    for r in cur.execute(
                        "SELECT event_id FROM usage_event_observations WHERE source_file = ?", (sf,)
                    ).fetchall()
                )
                affected.update(
                    r["event_id"]
                    for r in cur.execute(
                        "SELECT event_id FROM usage_events WHERE source_file = ?", (sf,)
                    ).fetchall()
                )
                cur.execute("DELETE FROM usage_event_observations WHERE source_file = ?", (sf,))
                cur.execute("DELETE FROM indexed_files WHERE source_file = ?", (sf,))
            self._reconcile_canonical_events(cur, affected)
        with self._lock:
            self._revision += 1
        return len(stale)

    def count_events(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0])

    def count_pushed_events(self, node_id: str) -> int:
        with self._lock:
            return int(
                self._conn.execute("SELECT COUNT(*) FROM pushed_events WHERE node_id = ?", (node_id,)).fetchone()[0]
            )

    def data_fingerprint(self) -> int:
        """Fast deterministic fingerprint of canonical local usage_events (overflow-safe)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS n,
                       TOTAL(CAST(input_tokens AS REAL) + CAST(cache_read_tokens AS REAL) + CAST(cache_write_tokens AS REAL) + CAST(output_tokens AS REAL)) AS tok,
                       ROUND(TOTAL(cost_usd), 4) AS usd,
                       MIN(event_id) AS first_id,
                       MAX(event_id) AS last_id,
                       MAX(schema_version) AS sv
                FROM usage_events
                """
            ).fetchone()
            payload = "|".join(str(row[k]) for k in ("n", "tok", "usd", "first_id", "last_id", "sv"))
            digest = hashlib.sha256(payload.encode("utf-8")).digest()
            return int.from_bytes(digest[:7], "big")

    def pushed_node_fingerprint(self, node_id: str) -> int:
        """Fast deterministic fingerprint of a pushed node's events (overflow-safe)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS n,
                       TOTAL(CAST(input_tokens AS REAL) + CAST(cache_read_tokens AS REAL) + CAST(cache_write_tokens AS REAL) + CAST(output_tokens AS REAL)) AS tok,
                       ROUND(TOTAL(cost_usd), 4) AS usd,
                       MIN(event_id) AS first_id,
                       MAX(event_id) AS last_id,
                       MAX(schema_version) AS sv
                FROM pushed_events
                WHERE node_id = ?
                """,
                (node_id,),
            ).fetchone()
            payload = "|".join(str(row[k]) for k in ("n", "tok", "usd", "first_id", "last_id", "sv"))
            digest = hashlib.sha256(payload.encode("utf-8")).digest()
            return int.from_bytes(digest[:7], "big")

    def upsert_local_rate_limit(
        self,
        key: str,
        agent: str,
        provider: str,
        payload_json: str,
        observed_ms: int,
        source_file: str | None = None,
    ) -> None:
        with self._tx():
            row = self._conn.execute(
                "SELECT observed_ms, payload_json FROM local_rate_limits WHERE key = ?", (key,)
            ).fetchone()
            if row and int(row["observed_ms"]) > observed_ms:
                # A replaced profile directory supersedes its predecessor's reading, however recent
                old_dirs, new_dirs = _rate_limit_dirs(row["payload_json"]), _rate_limit_dirs(payload_json)
                if not (old_dirs and new_dirs and old_dirs != new_dirs):
                    return
            self._conn.execute(
                """
                INSERT OR REPLACE INTO local_rate_limits (key, agent, provider, payload_json, observed_ms, source_file)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (key, agent, provider, payload_json, observed_ms, source_file),
            )

    def get_local_rate_limits(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, agent, provider, payload_json, observed_ms FROM local_rate_limits ORDER BY observed_ms DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def prune_local_rate_limits_by_prefix(self, prefix: str, active_agents: set[str]) -> None:
        """Delete local rate-limit readings of `prefix` agents that are not in `active_agents`."""
        with self._tx():
            rows = self._conn.execute("SELECT DISTINCT agent FROM local_rate_limits").fetchall()
            for agent in [r["agent"] for r in rows]:
                if agent.startswith(prefix) and agent not in active_agents:
                    self._conn.execute("DELETE FROM local_rate_limits WHERE agent = ?", (agent,))

    def prune_stale_local_rate_limits(
        self, agent: str, active_files: set[str], parsed_files: set[str], *, authoritative: bool
    ) -> None:
        """Apply a scan: drop `agent` readings whose source file was re-parsed or, if authoritative, is gone.

        A reading with no recorded source is dropped only when an authoritative scan re-parsed every active file.
        """
        with self._tx():
            rows = self._conn.execute("SELECT key, source_file FROM local_rate_limits WHERE agent = ?", (agent,)).fetchall()
            for row in rows:
                source = row["source_file"]
                if source is None:
                    stale = authoritative and active_files <= parsed_files
                else:
                    stale = source in parsed_files or (authoritative and source not in active_files)
                if stale:
                    self._conn.execute("DELETE FROM local_rate_limits WHERE key = ?", (row["key"],))

    def delete_local_rate_limits(self, agent: str, before_ms: int | None = None, *, keep_dirs: str | None = None) -> None:
        """Delete `agent`'s local readings: all of them, or only those observed before `before_ms`.

        With `keep_dirs`, delete only readings not recorded from that profile directory.
        """
        with self._tx():
            if keep_dirs is not None:
                rows = self._conn.execute(
                    "SELECT key, payload_json FROM local_rate_limits WHERE agent = ?", (agent,)
                ).fetchall()
                for row in rows:
                    if _rate_limit_dirs(row["payload_json"]) != keep_dirs:
                        self._conn.execute("DELETE FROM local_rate_limits WHERE key = ?", (row["key"],))
            elif before_ms is None:
                self._conn.execute("DELETE FROM local_rate_limits WHERE agent = ?", (agent,))
            else:
                self._conn.execute("DELETE FROM local_rate_limits WHERE agent = ? AND observed_ms < ?", (agent, before_ms))

    def upsert_quota_cache(
        self,
        agent: str,
        status: str,
        payload_json: str,
        fetched_ms: int,
        error_text: str | None = None,
    ) -> None:
        with self._tx():
            self._conn.execute(
                """
                INSERT OR REPLACE INTO quota_cache (agent, status, payload_json, fetched_ms, error_text)
                VALUES (?, ?, ?, ?, ?)
                """,
                (agent, status, payload_json, fetched_ms, error_text),
            )

    def get_quota_cache(self) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT agent, status, payload_json, fetched_ms, error_text FROM quota_cache"
            ).fetchall()
            return {r["agent"]: dict(r) for r in rows}

    def delete_quota_cache(self, agent: str) -> None:
        with self._tx():
            self._conn.execute("DELETE FROM quota_cache WHERE agent = ?", (agent,))

    def prune_quota_cache_by_prefix(self, prefix: str, active_agents: set[str]) -> None:
        """Delete cached quotas of `prefix` agents that are not in `active_agents`."""
        with self._tx():
            rows = self._conn.execute("SELECT agent FROM quota_cache").fetchall()
            for agent in [r["agent"] for r in rows]:
                if agent.startswith(prefix) and agent not in active_agents:
                    self._conn.execute("DELETE FROM quota_cache WHERE agent = ?", (agent,))

    def agent_usage_overview(self, agent: str, since_ms: int) -> dict[str, object]:
        """Fast 30d/custom summary + active providers & top model, separating API-billed vs plan-equiv."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS turns,
                       SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_turns,
                       SUM(CASE WHEN billing_mode = 'api' THEN 1 ELSE 0 END) AS billed_turns,
                       SUM(CASE WHEN billing_mode = 'api' AND cost_usd IS NULL THEN 1 ELSE 0 END) AS billed_unpriced_turns,
                       SUM(CASE WHEN billing_mode = 'unknown' THEN 1 ELSE 0 END) AS unknown_billing_turns,
                       TOTAL(CAST(input_tokens AS REAL) + CAST(cache_read_tokens AS REAL) + CAST(cache_write_tokens AS REAL) + CAST(output_tokens AS REAL)) AS tokens,
                       TOTAL(cost_usd) AS cost_usd,
                       TOTAL(CASE WHEN billing_mode = 'api' THEN cost_usd ELSE 0.0 END) AS billed_cost_usd,
                       TOTAL(CASE WHEN billing_mode NOT IN ('api', 'unknown') THEN cost_usd ELSE 0.0 END) AS plan_equivalent_usd,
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
                {"model": r["model"], "turns": int(r["c"]), "tokens": int(round(float(r["tok"] or 0.0)))}
                for r in self._conn.execute(
                    """
                    SELECT model,
                           COUNT(*) AS c,
                           TOTAL(CAST(input_tokens AS REAL) + CAST(cache_read_tokens AS REAL) + CAST(cache_write_tokens AS REAL) + CAST(output_tokens AS REAL)) AS tok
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
            base = dict(row) if row else {
                "turns": 0,
                "unpriced_turns": 0,
                "billed_turns": 0,
                "billed_unpriced_turns": 0,
                "unknown_billing_turns": 0,
                "tokens": 0,
                "cost_usd": 0.0,
                "billed_cost_usd": 0.0,
                "plan_equivalent_usd": 0.0,
                "last_ts_ms": None,
            }
            for k in ("unpriced_turns", "billed_turns", "billed_unpriced_turns", "unknown_billing_turns"):
                base[k] = int(base.get(k) or 0)
            base["tokens"] = int(round(float(base.get("tokens") or 0.0)))
            base["providers"] = provs
            base["topModel"] = top_models[0]["model"] if top_models else None
            base["topModels"] = top_models
            return base

    # ------------------------------------------------------------------
    # Pushed remote nodes storage (PC Auto-Push -> VPS Hub & local WSL)
    # ------------------------------------------------------------------
    def _reconcile_pushed_events(self, cur: sqlite3.Cursor, node_id: str, affected_ids: set[str]) -> bool:
        """Materialize canonical `pushed_events` for a source-indexed pushed node (e.g. WSL).

        Returns True when any event was deleted or any historical event was inserted/modified.
        """
        if not affected_ids:
            return False
        id_list = sorted(affected_ids)
        chunk_size = 400
        now_ms = int(time.time() * 1000)
        max_existing_ts = int(
            cur.execute("SELECT COALESCE(MAX(ts_ms), -1) FROM pushed_events WHERE node_id = ?", (node_id,)).fetchone()[0]
        )
        hist_cutoff = max(now_ms, max_existing_ts) - _HIST_MOD_OVERLAP_MS
        needs_reconcile = False
        for i in range(0, len(id_list), chunk_size):
            batch = id_list[i : i + chunk_size]
            placeholders = ",".join("?" for _ in batch)
            existing_before = {
                r["event_id"]: (*tuple(r[c] for c in _CANONICAL_EXPORT_COLS), int(r["observation_count"]))
                for r in cur.execute(
                    f"""
                    SELECT event_id, {_CANONICAL_EXPORT_SQL}, observation_count
                    FROM pushed_events
                    WHERE node_id = ? AND event_id IN ({placeholders})
                    """,
                    [node_id, *batch],
                ).fetchall()
            }
            rows = cur.execute(
                f"""
                SELECT
                    source_file, event_id, agent, provider, model, project_key, project_name,
                    session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode,
                    request_id, source_id, reasoning_effort, cache_write_5m_tokens, cache_write_1h_tokens,
                    pricing_version, schema_version, data_quality_flags, rank_score, diagnostics_json
                FROM pushed_event_observations
                WHERE node_id = ? AND event_id IN ({placeholders})
                ORDER BY event_id ASC, rank_score DESC, output_tokens DESC, ts_ms ASC, source_file ASC
                """,
                [node_id, *batch],
            ).fetchall()

            winners: dict[str, sqlite3.Row] = {}
            counts: dict[str, int] = {}
            for r in rows:
                eid = r["event_id"]
                counts[eid] = counts.get(eid, 0) + 1
                if eid not in winners:
                    winners[eid] = r

            to_delete = [eid for eid in batch if eid not in winners and eid in existing_before]
            if to_delete:
                needs_reconcile = True
                del_ph = ",".join("?" for _ in to_delete)
                cur.execute(
                    f"DELETE FROM pushed_events WHERE node_id = ? AND event_id IN ({del_ph})",
                    [node_id, *to_delete],
                )
                cur.execute(
                    f"DELETE FROM pushed_event_diagnostics WHERE node_id = ? AND event_id IN ({del_ph})",
                    [node_id, *to_delete],
                )
            else:
                orphan_check = [eid for eid in batch if eid not in winners]
                if orphan_check:
                    del_ph = ",".join("?" for _ in orphan_check)
                    cur.execute(
                        f"DELETE FROM pushed_event_diagnostics WHERE node_id = ? AND event_id IN ({del_ph})",
                        [node_id, *orphan_check],
                    )

            if winners:
                if not needs_reconcile:
                    for eid, w in winners.items():
                        prev = existing_before.get(eid)
                        new_sig = (*tuple(w[c] for c in _CANONICAL_EXPORT_COLS), counts[eid])
                        new_ts = int(w["ts_ms"])
                        if prev is None:
                            if new_ts < hist_cutoff:
                                needs_reconcile = True
                                break
                        elif prev != new_sig:
                            prev_ts = int(prev[_TS_EXPORT_IDX])
                            if new_ts < hist_cutoff or prev_ts < hist_cutoff:
                                needs_reconcile = True
                                break
                cur.executemany(
                    """
                    INSERT OR REPLACE INTO pushed_events (
                        node_id, event_id, agent, provider, model, reasoning_effort, project_key, project_name,
                        session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens,
                        output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode,
                        request_id, source_id, cache_write_5m_tokens, cache_write_1h_tokens,
                        pricing_version, schema_version, data_quality_flags, observation_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            node_id,
                            w["event_id"],
                            w["agent"],
                            w["provider"],
                            w["model"],
                            w["reasoning_effort"],
                            w["project_key"],
                            w["project_name"],
                            w["session_id"],
                            w["ts_ms"],
                            w["input_tokens"],
                            w["cache_read_tokens"],
                            w["cache_write_tokens"],
                            w["output_tokens"],
                            w["reasoning_tokens"],
                            w["cost_usd"],
                            w["cost_source"],
                            w["billing_mode"],
                            w["request_id"],
                            w["source_id"],
                            w["cache_write_5m_tokens"],
                            w["cache_write_1h_tokens"],
                            w["pricing_version"],
                            w["schema_version"],
                            w["data_quality_flags"],
                            counts[w["event_id"]],
                        )
                        for w in winners.values()
                    ],
                )
                p_diag_upserts: list[tuple[str, str, str, int]] = []
                p_diag_deletes: list[str] = []
                for eid, w in winners.items():
                    dj = w["diagnostics_json"]
                    if isinstance(dj, str) and dj:
                        p_diag_upserts.append((node_id, eid, dj, now_ms))
                    else:
                        p_diag_deletes.append(eid)
                if p_diag_upserts:
                    cur.executemany(
                        """
                        INSERT OR REPLACE INTO pushed_event_diagnostics (node_id, event_id, diagnostics_json, updated_ms)
                        VALUES (?, ?, ?, ?)
                        """,
                        p_diag_upserts,
                    )
                if p_diag_deletes:
                    dd_ph = ",".join("?" for _ in p_diag_deletes)
                    cur.execute(
                        f"DELETE FROM pushed_event_diagnostics WHERE node_id = ? AND event_id IN ({dd_ph})",
                        [node_id, *p_diag_deletes],
                    )
        return needs_reconcile

    def replace_pushed_files_batch(
        self,
        *,
        node_id: str,
        node_name: str,
        node_role: str,
        index_agent: str,
        entries: list[dict[str, Any]],
        active_files: set[str] | None,
        pushed_ms: int,
        quotas_json: str | None = None,
    ) -> tuple[int, int]:
        """Atomically persist WSL/source-indexed pushed files, observations, and deletions in ONE transaction."""
        total_events = 0
        pruned_files = 0
        with self._tx():
            cur = self._conn.cursor()
            affected: set[str] = set()
            for item in entries:
                sf = item["source_file"]
                old_ids = {
                    r["event_id"]
                    for r in cur.execute(
                        "SELECT event_id FROM pushed_event_observations WHERE node_id = ? AND source_file = ?",
                        (node_id, sf),
                    ).fetchall()
                }
                by_eid: dict[str, dict[str, Any]] = {}
                for ev in item["events"]:
                    eid = str(ev["event_id"])
                    prev = by_eid.get(eid)
                    rank = int(ev.get("rank_score", 0))
                    out = int(ev.get("output_tokens", 0))
                    if prev is None or (rank, out) > (int(prev.get("rank_score", 0)), int(prev.get("output_tokens", 0))):
                        by_eid[eid] = ev

                cur.execute(
                    "DELETE FROM pushed_event_observations WHERE node_id = ? AND source_file = ?",
                    (node_id, sf),
                )
                if by_eid:
                    cur.executemany(
                        """
                        INSERT OR REPLACE INTO pushed_event_observations (
                            node_id, source_file, event_id, agent, provider, model, project_key,
                            project_name, session_id, ts_ms, input_tokens, cache_read_tokens,
                            cache_write_tokens, output_tokens, reasoning_tokens, cost_usd,
                            cost_source, billing_mode, request_id, source_id, reasoning_effort,
                            cache_write_5m_tokens, cache_write_1h_tokens, pricing_version,
                            schema_version, data_quality_flags, rank_score, diagnostics_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                node_id,
                                sf,
                                str(ev["event_id"]),
                                str(ev["agent"]),
                                str(ev.get("provider") or ""),
                                str(ev.get("model") or "unknown"),
                                str(ev.get("project_key") or "unassigned"),
                                str(ev.get("project_name") or "Unassigned"),
                                str(ev.get("session_id") or ""),
                                int(ev["ts_ms"]),
                                max(0, int(ev.get("input_tokens") or 0)),
                                max(0, int(ev.get("cache_read_tokens") or 0)),
                                max(0, int(ev.get("cache_write_tokens") or 0)),
                                max(0, int(ev.get("output_tokens") or 0)),
                                max(0, int(ev.get("reasoning_tokens") or 0)),
                                ev.get("cost_usd"),
                                str(ev.get("cost_source") or "estimated"),
                                str(ev.get("billing_mode") or "plan"),
                                str(ev.get("request_id") or ""),
                                str(ev.get("source_id") or ""),
                                normalize_reasoning_effort(ev.get("reasoning_effort")),
                                max(0, int(ev.get("cache_write_5m_tokens") or 0)),
                                max(0, int(ev.get("cache_write_1h_tokens") or 0)),
                                str(ev.get("pricing_version") or ""),
                                int(ev.get("schema_version") or SCHEMA_VERSION),
                                str(ev.get("data_quality_flags") or ""),
                                int(ev.get("rank_score") or 0),
                                _serialize_diagnostics(ev.get("diagnostics")),
                            )
                            for ev in by_eid.values()
                        ],
                    )
                cur.execute(
                    """
                    INSERT OR REPLACE INTO indexed_files (
                        source_file, agent, mtime_ns, size_bytes, indexed_at,
                        schema_version, pricing_version, lineage_key
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sf,
                        index_agent,
                        item["mtime_ns"],
                        item["size_bytes"],
                        pushed_ms,
                        int(item.get("schema_version", SCHEMA_VERSION)),
                        str(item.get("pricing_version", "")),
                        str(item.get("lineage_key", "")),
                    ),
                )
                total_events += len(by_eid)
                affected |= old_ids | set(by_eid.keys())

            if active_files is not None:
                existing_sf = {
                    r["source_file"]
                    for r in cur.execute(
                        "SELECT source_file FROM indexed_files WHERE agent = ?", (index_agent,)
                    ).fetchall()
                }
                stale_sf = existing_sf - active_files
                for sf in stale_sf:
                    affected.update(
                        r["event_id"]
                        for r in cur.execute(
                            "SELECT event_id FROM pushed_event_observations WHERE node_id = ? AND source_file = ?",
                            (node_id, sf),
                        ).fetchall()
                    )
                    cur.execute(
                        "DELETE FROM pushed_event_observations WHERE node_id = ? AND source_file = ?",
                        (node_id, sf),
                    )
                    cur.execute("DELETE FROM indexed_files WHERE source_file = ?", (sf,))
                    pruned_files += 1

            reconciled_changed = self._reconcile_pushed_events(cur, node_id, affected)

            # Only remove legacy pushed_events without observations when caller guarantees a COMPLETE authoritative scan!
            if active_files is not None:
                del_cur = cur.execute(
                    """
                    DELETE FROM pushed_events
                    WHERE node_id = ?
                      AND event_id NOT IN (
                          SELECT event_id FROM pushed_event_observations WHERE node_id = ?
                      )
                    """,
                    (node_id, node_id),
                )
                cur.execute(
                    """
                    DELETE FROM pushed_event_diagnostics
                    WHERE node_id = ?
                      AND event_id NOT IN (
                          SELECT event_id FROM pushed_events WHERE node_id = ?
                      )
                    """,
                    (node_id, node_id),
                )
                if del_cur.rowcount and del_cur.rowcount > 0:
                    reconciled_changed = True

            if reconciled_changed:
                self._bump_reconcile_gen_in_cur(cur, f"pushed:{node_id}")

            existing_node = cur.execute(
                "SELECT quotas_json, quotas_pushed_ms, last_replace_ms FROM pushed_nodes WHERE node_id = ?", (node_id,)
            ).fetchone()
            final_quotas = quotas_json if quotas_json is not None else (existing_node["quotas_json"] if existing_node else None)
            final_quotas_ms = (
                pushed_ms if quotas_json is not None else (existing_node["quotas_pushed_ms"] if existing_node else None)
            )
            final_replace_ms = int(existing_node["last_replace_ms"]) if existing_node else 0
            cur.execute(
                """
                INSERT OR REPLACE INTO pushed_nodes
                    (node_id, node_name, node_role, last_push_ms, quotas_json, quotas_pushed_ms, last_replace_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (node_id, node_name, node_role, pushed_ms, final_quotas, final_quotas_ms, final_replace_ms),
            )
        with self._lock:
            self._revision += 1
        return total_events, pruned_files

    _UNSET_STAGED: Any = object()

    def ingest_pushed_batch_detailed(
        self,
        *,
        node_id: str,
        node_name: str,
        node_role: str,
        pushed_ms: int,
        events: list[dict],
        quotas_json: str | None = None,
        replace_all: bool = False,
        replace_batch_id: Any = _UNSET_STAGED,
        commit_batch: Any = _UNSET_STAGED,
        expected_rows: Any = _UNSET_STAGED,
        staged_fields_present: bool = False,
    ) -> dict[str, Any]:
        """Validate and ingest pushed events with optional atomic multi-chunk staged snapshot commit."""
        quotas_json = _validate_quotas_json(quotas_json)
        has_batch_arg = replace_batch_id is not self._UNSET_STAGED
        has_commit_arg = commit_batch is not self._UNSET_STAGED
        has_expected_arg = expected_rows is not self._UNSET_STAGED

        norm_batch_id: str | None = None
        if has_batch_arg:
            if not isinstance(replace_batch_id, str) or not replace_batch_id.strip():
                raise ValueError("invalid_replace_batch_id")
            norm_batch_id = replace_batch_id.strip()

        if (staged_fields_present or has_commit_arg or has_expected_arg) and not norm_batch_id:
            raise ValueError("staged_commit_requires_replace_batch_id")

        if has_commit_arg and not isinstance(commit_batch, bool):
            raise ValueError("invalid_commit_batch")

        norm_expected_rows: int | None = None
        if has_expected_arg:
            if isinstance(expected_rows, bool) or not isinstance(expected_rows, int) or expected_rows < 0:
                raise ValueError("invalid_expected_rows")
            norm_expected_rows = expected_rows

        replace_batch_id = norm_batch_id
        expected_rows = norm_expected_rows

        dedup_rows: dict[str, tuple[Any, ...]] = {}
        dedup_diag: dict[str, str | None] = {}
        rejected = 0
        received = len(events)
        for e in events:
            row = _validate_pushed_event(node_id, e)
            if row is None:
                rejected += 1
                continue
            # Last occurrence in batch wins deterministically; unique count reflects stored keys.
            dedup_rows[row[1]] = row
            dedup_diag[row[1]] = _serialize_diagnostics(e.get("diagnostics")) if isinstance(e, dict) else None
        rows = list(dedup_rows.values())
        unique_count = len(rows)

        if rejected > 0 and (replace_all or replace_batch_id):
            raise ValueError(f"rejected_events_in_replacement_batch: rejected={rejected}")

        do_commit = bool(commit_batch) if has_commit_arg else False
        if replace_batch_id and do_commit and expected_rows is None:
            raise ValueError("missing_expected_rows_for_staged_commit")

        # Persist batch expirations in their own committed transaction FIRST so a rejected commit
        # on an expired batch NEVER rolls back its 'expired' tombstone across clock jitter!
        if replace_batch_id:
            with self._tx():
                ecur = self._conn.cursor()
                ecur.execute(
                    "UPDATE pushed_replace_batches SET status = 'expired' WHERE status = 'open' AND created_ms < ?",
                    (pushed_ms - _STAGE_TTL_MS,),
                )
                ecur.execute(
                    """
                    DELETE FROM pushed_events_stage
                    WHERE staged_ms < ?
                       OR (node_id, batch_id) IN (
                           SELECT node_id, batch_id FROM pushed_replace_batches WHERE status != 'open'
                       )
                    """,
                    (pushed_ms - _STAGE_TTL_MS,),
                )
                ecur.execute(
                    """
                    DELETE FROM pushed_event_diagnostics_stage
                    WHERE (node_id, batch_id) IN (
                        SELECT node_id, batch_id FROM pushed_replace_batches WHERE status != 'open'
                    )
                    """
                )

        with self._tx():
            cur = self._conn.cursor()

            if replace_batch_id:
                # Atomic staged snapshot protocol: live `pushed_events` stays untouched until `commit_batch=True`!
                batch_row = cur.execute(
                    "SELECT created_ms, status FROM pushed_replace_batches WHERE node_id = ? AND batch_id = ?",
                    (node_id, replace_batch_id),
                ).fetchone()
                if batch_row is None:
                    # Strictly monotonic creation timestamp per node so overlapping batches order cleanly
                    max_seen = cur.execute(
                        """
                        SELECT MAX(ts) FROM (
                            SELECT COALESCE(MAX(created_ms), 0) AS ts FROM pushed_replace_batches WHERE node_id = ?
                            UNION ALL
                            SELECT COALESCE(MAX(last_replace_ms), 0) AS ts FROM pushed_nodes WHERE node_id = ?
                        )
                        """,
                        (node_id, node_id),
                    ).fetchone()[0] or 0
                    batch_created_ms = max(pushed_ms, int(max_seen) + 1)
                    cur.execute(
                        "INSERT INTO pushed_replace_batches (node_id, batch_id, created_ms, status) VALUES (?, ?, ?, 'open')",
                        (node_id, replace_batch_id, batch_created_ms),
                    )
                else:
                    status = str(batch_row["status"] or "open")
                    if status == "committed":
                        raise ValueError("replace_batch_already_committed")
                    if status != "open":
                        raise ValueError("stale_replace_batch_superseded")
                    batch_created_ms = int(batch_row["created_ms"])

                existing_node = cur.execute(
                    "SELECT last_replace_ms FROM pushed_nodes WHERE node_id = ?", (node_id,)
                ).fetchone()
                last_replace_ms = int(existing_node["last_replace_ms"]) if existing_node else 0
                if batch_created_ms < last_replace_ms:
                    cur.execute(
                        "DELETE FROM pushed_events_stage WHERE node_id = ? AND batch_id = ?",
                        (node_id, replace_batch_id),
                    )
                    cur.execute(
                        "DELETE FROM pushed_event_diagnostics_stage WHERE node_id = ? AND batch_id = ?",
                        (node_id, replace_batch_id),
                    )
                    cur.execute(
                        "UPDATE pushed_replace_batches SET status = 'superseded' WHERE node_id = ? AND batch_id = ?",
                        (node_id, replace_batch_id),
                    )
                    raise ValueError("stale_replace_batch_superseded")

                if rows:
                    cur.executemany(
                        """
                        INSERT OR REPLACE INTO pushed_events_stage (
                            node_id, batch_id, event_id, agent, provider, model, project_key,
                            project_name, session_id, ts_ms, input_tokens, cache_read_tokens,
                            cache_write_tokens, output_tokens, reasoning_tokens, cost_usd,
                            cost_source, billing_mode, request_id, source_id, reasoning_effort,
                            cache_write_5m_tokens, cache_write_1h_tokens, pricing_version,
                            schema_version, data_quality_flags, observation_count, staged_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [(r[0], replace_batch_id, *r[1:], pushed_ms) for r in rows],
                    )
                    stage_diag_upserts = [
                        (node_id, replace_batch_id, eid, dj)
                        for eid, dj in dedup_diag.items()
                        if dj is not None
                    ]
                    stage_diag_deletes = [
                        eid for eid, dj in dedup_diag.items() if dj is None
                    ]
                    if stage_diag_upserts:
                        cur.executemany(
                            """
                            INSERT OR REPLACE INTO pushed_event_diagnostics_stage
                                (node_id, batch_id, event_id, diagnostics_json)
                            VALUES (?, ?, ?, ?)
                            """,
                            stage_diag_upserts,
                        )
                    if stage_diag_deletes:
                        for j in range(0, len(stage_diag_deletes), 400):
                            sub = stage_diag_deletes[j : j + 400]
                            sph = ",".join("?" for _ in sub)
                            cur.execute(
                                f"DELETE FROM pushed_event_diagnostics_stage WHERE node_id = ? AND batch_id = ? AND event_id IN ({sph})",
                                [node_id, replace_batch_id, *sub],
                            )

                committed_total = 0
                if do_commit:
                    staged_count = int(
                        cur.execute(
                            "SELECT COUNT(*) FROM pushed_events_stage WHERE node_id = ? AND batch_id = ?",
                            (node_id, replace_batch_id),
                        ).fetchone()[0]
                    )
                    if expected_rows is not None and staged_count != expected_rows:
                        raise ValueError(
                            f"staged_row_count_mismatch: expected={expected_rows} staged={staged_count}"
                        )
                    cur.execute("DELETE FROM pushed_events WHERE node_id = ?", (node_id,))
                    cur.execute("DELETE FROM pushed_event_diagnostics WHERE node_id = ?", (node_id,))
                    cur.execute(
                        """
                        INSERT OR REPLACE INTO pushed_events (
                            node_id, event_id, agent, provider, model, reasoning_effort, project_key, project_name,
                            session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens,
                            output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode,
                            request_id, source_id, cache_write_5m_tokens, cache_write_1h_tokens,
                            pricing_version, schema_version, data_quality_flags, observation_count
                        )
                        SELECT
                            node_id, event_id, agent, provider, model, reasoning_effort, project_key, project_name,
                            session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens,
                            output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode,
                            request_id, source_id, cache_write_5m_tokens, cache_write_1h_tokens,
                            pricing_version, schema_version, data_quality_flags, observation_count
                        FROM pushed_events_stage
                        WHERE node_id = ? AND batch_id = ?
                        """,
                        (node_id, replace_batch_id),
                    )
                    cur.execute(
                        """
                        INSERT OR REPLACE INTO pushed_event_diagnostics (
                            node_id, event_id, diagnostics_json, updated_ms
                        )
                        SELECT node_id, event_id, diagnostics_json, ?
                        FROM pushed_event_diagnostics_stage
                        WHERE node_id = ? AND batch_id = ?
                        """,
                        (pushed_ms, node_id, replace_batch_id),
                    )
                    cur.execute(
                        "DELETE FROM pushed_events_stage WHERE node_id = ? AND batch_id = ?",
                        (node_id, replace_batch_id),
                    )
                    cur.execute(
                        "DELETE FROM pushed_event_diagnostics_stage WHERE node_id = ? AND batch_id = ?",
                        (node_id, replace_batch_id),
                    )
                    cur.execute(
                        "UPDATE pushed_replace_batches SET status = 'committed' WHERE node_id = ? AND batch_id = ?",
                        (node_id, replace_batch_id),
                    )
                    cur.execute(
                        """
                        UPDATE pushed_replace_batches
                        SET status = 'superseded'
                        WHERE node_id = ? AND status = 'open' AND created_ms < ?
                        """,
                        (node_id, batch_created_ms),
                    )
                    cur.execute(
                        """
                        DELETE FROM pushed_events_stage
                        WHERE node_id = ?
                          AND batch_id IN (
                              SELECT batch_id FROM pushed_replace_batches
                              WHERE node_id = ? AND status = 'superseded'
                          )
                        """,
                        (node_id, node_id),
                    )
                    cur.execute(
                        """
                        DELETE FROM pushed_event_diagnostics_stage
                        WHERE node_id = ?
                          AND batch_id IN (
                              SELECT batch_id FROM pushed_replace_batches
                              WHERE node_id = ? AND status = 'superseded'
                          )
                        """,
                        (node_id, node_id),
                    )
                    committed_total = staged_count
                    self._upsert_pushed_node_in_cur(
                        cur, node_id, node_name, node_role, pushed_ms, quotas_json, replace_ms=batch_created_ms
                    )
                else:
                    if quotas_json is not None:
                        self._upsert_pushed_node_in_cur(cur, node_id, node_name, node_role, pushed_ms, quotas_json)

                result = {
                    "received": received,
                    "ingested": unique_count,
                    "uniqueEvents": unique_count,
                    "rejected": rejected,
                    "staged": not do_commit,
                    "committed": do_commit,
                    "committedRows": committed_total,
                }
            else:
                new_replace_ms: int | None = None
                if replace_all:
                    max_seen = cur.execute(
                        """
                        SELECT MAX(ts) FROM (
                            SELECT COALESCE(MAX(created_ms), 0) AS ts FROM pushed_replace_batches WHERE node_id = ?
                            UNION ALL
                            SELECT COALESCE(MAX(last_replace_ms), 0) AS ts FROM pushed_nodes WHERE node_id = ?
                        )
                        """,
                        (node_id, node_id),
                    ).fetchone()[0] or 0
                    new_replace_ms = max(pushed_ms, int(max_seen) + 1)
                    cur.execute(
                        """
                        UPDATE pushed_replace_batches
                        SET status = 'superseded'
                        WHERE node_id = ? AND status = 'open' AND created_ms < ?
                        """,
                        (node_id, new_replace_ms),
                    )
                    cur.execute(
                        """
                        DELETE FROM pushed_events_stage
                        WHERE node_id = ?
                          AND batch_id IN (
                              SELECT batch_id FROM pushed_replace_batches
                              WHERE node_id = ? AND status = 'superseded'
                          )
                        """,
                        (node_id, node_id),
                    )
                    cur.execute(
                        """
                        DELETE FROM pushed_event_diagnostics_stage
                        WHERE node_id = ?
                          AND batch_id IN (
                              SELECT batch_id FROM pushed_replace_batches
                              WHERE node_id = ? AND status = 'superseded'
                          )
                        """,
                        (node_id, node_id),
                    )
                    cur.execute("DELETE FROM pushed_events WHERE node_id = ?", (node_id,))
                    cur.execute("DELETE FROM pushed_event_diagnostics WHERE node_id = ?", (node_id,))
                if rows:
                    cur.executemany(
                        """
                        INSERT OR REPLACE INTO pushed_events (
                            node_id, event_id, agent, provider, model, project_key, project_name,
                            session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens,
                            output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode,
                            request_id, source_id, reasoning_effort, cache_write_5m_tokens, cache_write_1h_tokens,
                            pricing_version, schema_version, data_quality_flags, observation_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
                    diag_upserts = [
                        (node_id, eid, dj, pushed_ms)
                        for eid, dj in dedup_diag.items()
                        if dj is not None
                    ]
                    diag_deletes = [eid for eid, dj in dedup_diag.items() if dj is None]
                    if diag_upserts:
                        cur.executemany(
                            """
                            INSERT OR REPLACE INTO pushed_event_diagnostics
                                (node_id, event_id, diagnostics_json, updated_ms)
                            VALUES (?, ?, ?, ?)
                            """,
                            diag_upserts,
                        )
                    if diag_deletes:
                        for j in range(0, len(diag_deletes), 400):
                            sub = diag_deletes[j : j + 400]
                            sph = ",".join("?" for _ in sub)
                            cur.execute(
                                f"DELETE FROM pushed_event_diagnostics WHERE node_id = ? AND event_id IN ({sph})",
                                [node_id, *sub],
                            )
                self._upsert_pushed_node_in_cur(
                    cur, node_id, node_name, node_role, pushed_ms, quotas_json, replace_ms=new_replace_ms
                )
                result = {
                    "received": received,
                    "ingested": unique_count,
                    "uniqueEvents": unique_count,
                    "rejected": rejected,
                    "staged": False,
                    "committed": True,
                    "committedRows": unique_count,
                }

        with self._lock:
            self._revision += 1
        return result

    def _upsert_pushed_node_in_cur(
        self,
        cur: sqlite3.Cursor,
        node_id: str,
        node_name: str,
        node_role: str,
        pushed_ms: int,
        quotas_json: str | None,
        *,
        replace_ms: int | None = None,
    ) -> None:
        existing = cur.execute(
            "SELECT quotas_json, quotas_pushed_ms, last_replace_ms FROM pushed_nodes WHERE node_id = ?", (node_id,)
        ).fetchone()
        final_quotas = quotas_json if quotas_json is not None else (existing["quotas_json"] if existing else None)
        final_quotas_ms = (
            pushed_ms if quotas_json is not None else (existing["quotas_pushed_ms"] if existing else None)
        )
        prev_replace_ms = int(existing["last_replace_ms"]) if existing else 0
        final_replace_ms = max(prev_replace_ms, replace_ms) if replace_ms is not None else prev_replace_ms
        cur.execute(
            """
            INSERT OR REPLACE INTO pushed_nodes
                (node_id, node_name, node_role, last_push_ms, quotas_json, quotas_pushed_ms, last_replace_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (node_id, node_name, node_role, pushed_ms, final_quotas, final_quotas_ms, final_replace_ms),
        )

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
        replace_batch_id: Any = _UNSET_STAGED,
        commit_batch: Any = _UNSET_STAGED,
        expected_rows: Any = _UNSET_STAGED,
    ) -> int:
        res = self.ingest_pushed_batch_detailed(
            node_id=node_id,
            node_name=node_name,
            node_role=node_role,
            pushed_ms=pushed_ms,
            events=events,
            quotas_json=quotas_json,
            replace_all=replace_all,
            replace_batch_id=replace_batch_id,
            commit_batch=commit_batch,
            expected_rows=expected_rows,
        )
        return int(res["ingested"])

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
                   e.output_tokens, e.reasoning_tokens, e.reasoning_effort, e.cost_usd, e.cost_source, e.billing_mode,
                   e.request_id, e.source_id, e.cache_write_5m_tokens, e.cache_write_1h_tokens,
                   e.pricing_version, e.schema_version, e.data_quality_flags, e.observation_count
            FROM pushed_events e
            JOIN pushed_nodes n ON n.node_id = e.node_id
            {where}
            ORDER BY e.ts_ms ASC, e.event_id ASC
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
        with self._tx():
            self._conn.execute(
                """
                INSERT OR REPLACE INTO push_watermarks (target_url, last_ts_ms, last_push_ms)
                VALUES (?, ?, ?)
                """,
                (target_url, last_ts_ms, last_push_ms),
            )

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
        with self._tx():
            for r in rows:
                if r["observed_ms"] < cutoff_ms:
                    continue
                latest = self._conn.execute(
                    """
                    SELECT id, account_key, observed_ms, used_percent, resets_at_ms FROM quota_history
                    WHERE node_id = ? AND agent = ? AND window_kind = ? AND quota_group = ?
                    ORDER BY observed_ms DESC, id DESC LIMIT 1
                    """,
                    (r["node_id"], r["agent"], r["window_kind"], r["quota_group"]),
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
                                source = :source,
                                quota_group = :quota_group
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
                        node_id, agent, account_key, window_kind, observed_ms, used_percent, resets_at_ms, source, quota_group
                    ) VALUES (
                        :node_id, :agent, :account_key, :window_kind, :observed_ms, :used_percent, :resets_at_ms, :source, :quota_group
                    )
                    """,
                    r,
                )
                written += 1
            self._conn.execute("DELETE FROM quota_history WHERE observed_ms < ?", (cutoff_ms,))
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
        quota_group: str = "",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """History for one node's agent, or for one account across nodes; oldest first."""
        if account_key is None and (node_id is None or agent is None):
            raise ValueError("query_quota_history needs account_key or both node_id and agent")
        since = _valid_ts_ms(max(since_ms, MIN_VALID_TS_MS))
        until = None if until_ms is None else _valid_ts_ms(min(until_ms, MAX_VALID_TS_MS))
        if since is None or (until_ms is not None and until is None):
            return []
        clauses = ["window_kind = ?", "observed_ms >= ?", "quota_group = ?"]
        params: list[object] = [window_kind, since, quota_group]
        for column, value in (("node_id", node_id), ("agent", agent), ("account_key", account_key)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if until is not None:
            clauses.append("observed_ms <= ?")
            params.append(until)
        sql = f"""
            SELECT id, node_id, agent, account_key, window_kind, observed_ms, used_percent, resets_at_ms, source, quota_group
            FROM quota_history
            WHERE {' AND '.join(clauses)}
            ORDER BY observed_ms DESC, id DESC
            LIMIT ?
        """
        with self._lock:
            rows = self._conn.execute(sql, (*params, max(0, limit))).fetchall()
        return [dict(r) for r in reversed(rows)]

    def query_all_quota_history(
        self,
        *,
        since_ms: int,
        until_ms: int | None = None,
        node_id: str | None = None,
        limit: int = 20_000,
    ) -> list[dict[str, Any]]:
        """Read-only chronological quota history across agents and windows; oldest first."""
        since = _valid_ts_ms(max(since_ms, MIN_VALID_TS_MS))
        until = None if until_ms is None else _valid_ts_ms(min(until_ms, MAX_VALID_TS_MS))
        if since is None or (until_ms is not None and until is None):
            return []
        clauses = ["observed_ms >= ?"]
        params: list[object] = [since]
        if until is not None:
            clauses.append("observed_ms <= ?")
            params.append(until)
        if node_id is not None:
            clauses.append("node_id = ?")
            params.append(node_id)
        clamped_limit = max(1, min(50_000, int(limit)))
        sql = f"""
            SELECT id, node_id, agent, account_key, window_kind, observed_ms, used_percent, resets_at_ms, source, quota_group
            FROM quota_history
            WHERE {' AND '.join(clauses)}
            ORDER BY observed_ms DESC, id DESC
            LIMIT ?
        """
        with self._lock:
            rows = self._conn.execute(sql, (*params, clamped_limit)).fetchall()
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
                   output_tokens, reasoning_tokens, reasoning_effort, cost_usd, cost_source, billing_mode,
                   request_id, source_id, cache_write_5m_tokens, cache_write_1h_tokens,
                   pricing_version, schema_version, data_quality_flags, observation_count
            FROM usage_events
            {where}
            ORDER BY ts_ms ASC, event_id ASC
        """
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def query_event_diagnostics(
        self,
        since_ms: int | None = None,
        until_ms: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return sanitized sidecar diagnostics keyed by `event_id`, filtered by `usage_events` window."""
        clauses: list[str] = []
        params: list[object] = []
        if since_ms is not None:
            clauses.append("e.ts_ms >= ?")
            params.append(since_ms)
        if until_ms is not None:
            clauses.append("e.ts_ms <= ?")
            params.append(until_ms)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT d.event_id, d.diagnostics_json
            FROM usage_event_diagnostics d
            JOIN usage_events e ON e.event_id = d.event_id
            {where}
        """
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            for r in self._conn.execute(sql, params).fetchall():
                diag = _deserialize_diagnostics(r["diagnostics_json"])
                if diag:
                    out[str(r["event_id"])] = diag
        return out

    def query_pushed_event_diagnostics(
        self,
        node_id: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Return sanitized sidecar diagnostics keyed by `(node_id, event_id)`, filtered by `pushed_events` window."""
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
            SELECT d.node_id, d.event_id, d.diagnostics_json
            FROM pushed_event_diagnostics d
            JOIN pushed_events e ON e.node_id = d.node_id AND e.event_id = d.event_id
            {where}
        """
        out: dict[tuple[str, str], dict[str, Any]] = {}
        with self._lock:
            for r in self._conn.execute(sql, params).fetchall():
                diag = _deserialize_diagnostics(r["diagnostics_json"])
                if diag:
                    out[(str(r["node_id"]), str(r["event_id"]))] = diag
        return out

    def window_token_summary(self, agent: str, since_ms: int) -> dict[str, int | float | None]:
        """Fast rolling-window summary for local quota fallback estimation (overflow-safe)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS turns,
                       SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_turns,
                       TOTAL(input_tokens) AS input_tokens,
                       TOTAL(cache_read_tokens) AS cache_read_tokens,
                       TOTAL(cache_write_tokens) AS cache_write_tokens,
                       TOTAL(output_tokens) AS output_tokens,
                       TOTAL(cost_usd) AS cost_usd,
                       MIN(ts_ms) AS first_ts_ms,
                       MAX(ts_ms) AS last_ts_ms
                FROM usage_events
                WHERE agent = ? AND ts_ms >= ?
                """,
                (agent, since_ms),
            ).fetchone()
            if not row:
                return {}
            d = dict(row)
            for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"):
                d[k] = int(round(float(d.get(k) or 0.0)))
            return d

    def pushed_window_token_summary(self, node_id: str, agent: str, since_ms: int) -> dict[str, int | float | None]:
        """Fast rolling-window summary for a locally indexed pushed node (e.g. WSL, overflow-safe)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS turns,
                       SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_turns,
                       TOTAL(input_tokens) AS input_tokens,
                       TOTAL(cache_read_tokens) AS cache_read_tokens,
                       TOTAL(cache_write_tokens) AS cache_write_tokens,
                       TOTAL(output_tokens) AS output_tokens,
                       TOTAL(cost_usd) AS cost_usd,
                       MIN(ts_ms) AS first_ts_ms,
                       MAX(ts_ms) AS last_ts_ms
                FROM pushed_events
                WHERE node_id = ? AND agent = ? AND ts_ms >= ?
                """,
                (node_id, agent, since_ms),
            ).fetchone()
            if not row:
                return {}
            d = dict(row)
            for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"):
                d[k] = int(round(float(d.get(k) or 0.0)))
            return d

    def pushed_agent_top_models(self, node_id: str, agent: str, since_ms: int, limit: int = 5) -> list[dict[str, object]]:
        """Top models used on a locally indexed pushed node (e.g. WSL, overflow-safe)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT model,
                       COUNT(*) AS turns,
                       SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_turns,
                       TOTAL(CAST(input_tokens AS REAL) + CAST(cache_read_tokens AS REAL) + CAST(cache_write_tokens AS REAL) + CAST(output_tokens AS REAL)) AS tokens,
                       TOTAL(cost_usd) AS cost_usd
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
                    "unpricedTurns": int(r["unpriced_turns"] or 0),
                    "tokens": int(round(float(r["tokens"] or 0.0))),
                    "costUsd": round(float(r["cost_usd"] or 0.0), 4),
                }
                for r in rows
            ]
