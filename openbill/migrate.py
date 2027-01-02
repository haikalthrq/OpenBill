"""Safe historical database migration, WAL-consistent backup, dry-run reconciliation, and rollback."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import uuid
from pathlib import Path
from typing import Any

from openbill.config import OpenBillConfig
from openbill.parsers import sync_all_agents
from openbill.pricing import PRICING_VERSION, custom_pricing_fingerprint
from openbill.schema import SCHEMA_VERSION, sqlite_ro_uri
from openbill.storage import UsageStore
from openbill.wsl import sync_wsl_nodes


# Dec 21-27, 2026 reference windows (UTC and WIB UTC+7) for Opus 5.6 reconciliation reporting
_OPUS_WINDOW_UTC = (
    int(datetime(2026, 12, 21, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000),
    int(datetime(2026, 12, 28, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000),
)
_OPUS_WINDOW_WIB = (
    int(datetime(2026, 12, 20, 17, 0, 0, tzinfo=timezone.utc).timestamp() * 1000),
    int(datetime(2026, 12, 27, 17, 0, 0, tzinfo=timezone.utc).timestamp() * 1000),
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def _reject_ambiguous_destination(dest: Path, *, dest_label: str) -> None:
    """Reject symlinks, NTFS Alternate Data Stream aliases, device prefixes, and trailing dot/space aliases."""
    raw = str(dest)
    if not raw or not raw.strip():
        raise ValueError(f"Empty {dest_label} path.")
    if raw.startswith(("\\\\.\\", "\\\\?\\", "//./", "//?/")):
        raise ValueError(f"Refusing device-prefixed {dest_label} path: {dest}")
    # Reject ':' anywhere outside an ordinary Windows drive prefix (`C:\...`)
    rest = raw[2:] if (len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":") else raw
    if ":" in rest:
        raise ValueError(f"Refusing ambiguous {dest_label} path containing stream/colon syntax: {dest}")
    if os.name == "nt":
        for part in dest.parts:
            if len(part) >= 2 and part[1] == ":":
                continue
            if part and part not in ("\\", "/", ".", "..") and part != part.rstrip(" ."):
                raise ValueError(f"Refusing ambiguous Windows {dest_label} path with trailing dots/spaces: {dest}")
    try:
        if dest.is_symlink():
            raise ValueError(f"Refusing to write {dest_label} through symlink: {dest}")
    except OSError:
        pass


def _canonical_path(path: Path) -> str:
    """Resolve symlinks, relative segments, and OS case-folding cleanly."""
    try:
        resolved = os.path.realpath(os.path.abspath(str(path)))
    except OSError:
        resolved = os.path.abspath(str(path))
    return os.path.normcase(resolved)


def _paths_collide(a: Path, b: Path) -> bool:
    """True when `a` and `b` refer to the same filesystem path (incl. symlinks, case, and hardlinks)."""
    if _canonical_path(a) == _canonical_path(b):
        return True
    try:
        if a.exists() and b.exists() and os.path.samefile(a, b):
            return True
    except OSError:
        pass
    return False


def _protected_db_paths(db_path: Path) -> list[tuple[str, Path]]:
    """Protect BOTH the supplied DB path and its realpath target along with all SQLite sidecars."""
    roots: list[Path] = [db_path]
    try:
        real = Path(os.path.realpath(os.path.abspath(str(db_path))))
        if os.path.normcase(str(real)) != os.path.normcase(os.path.abspath(str(db_path))):
            roots.append(real)
    except OSError:
        pass
    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for base in roots:
        for suffix, label in (
            ("", "live database"),
            ("-wal", "live WAL sidecar"),
            ("-shm", "live SHM sidecar"),
            ("-journal", "live journal sidecar"),
        ):
            p = Path(str(base) + suffix) if suffix else base
            key = os.path.normcase(os.path.abspath(str(p)))
            if key not in seen:
                seen.add(key)
                out.append((label, p))
    return out


def _assert_distinct_destination(dest: Path, protected: list[tuple[str, Path]], *, dest_label: str) -> None:
    _reject_ambiguous_destination(dest, dest_label=dest_label)
    for label, p in protected:
        if _paths_collide(dest, p):
            raise ValueError(f"Refusing to write {dest_label} to {label} path: {dest}")


def _write_json_exclusive(
    dest: Path,
    payload: dict[str, Any],
    protected: list[tuple[str, Path]],
    *,
    dest_label: str,
) -> Path:
    """Atomically create a brand-new JSON file via `O_CREAT | O_EXCL` (never overwrites or follows symlinks)."""
    _assert_distinct_destination(dest, protected, dest_label=dest_label)
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    fd = os.open(str(dest), os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        try:
            dest.unlink()
        except OSError:
            pass
        raise
    return dest


def _write_json_atomic(
    dest: Path,
    payload: dict[str, Any],
    protected: list[tuple[str, Path]],
    *,
    dest_label: str,
) -> Path:
    """Atomically publish a JSON report via private `O_EXCL` temp file + re-validated `os.replace()`."""
    _assert_distinct_destination(dest, protected, dest_label=dest_label)
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    tmp_path = dest.parent / f".{dest.name}.tmp.{uuid.uuid4().hex[:10]}"
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        # Re-validate destination identity right before replacing the directory entry
        _assert_distinct_destination(dest, protected, dest_label=dest_label)
        os.replace(str(tmp_path), str(dest))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return dest


def _unique_backup_path(base_dir: Path, db_path: Path, kind: str) -> Path:
    """Generate a collision-free backup path using microsecond UTC timestamp + random nonce."""
    ts_tag = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    nonce = uuid.uuid4().hex[:8]
    return base_dir / f"{db_path.stem}.{kind}.{ts_tag}.{nonce}{db_path.suffix or '.db'}"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_sqlite_integrity(db_path: Path, *, immutable: bool = False) -> tuple[bool, str]:
    """Run SQLite PRAGMA integrity_check on `db_path` using a properly escaped read-only URI."""
    try:
        con = sqlite3.connect(sqlite_ro_uri(db_path, immutable=immutable), uri=True, timeout=10.0)
        try:
            row = con.execute("PRAGMA integrity_check").fetchone()
            msg = str(row[0]) if row else "unknown"
            return msg.lower() == "ok", msg
        finally:
            con.close()
    except sqlite3.Error as exc:
        return False, str(exc)


def _backup_from_open_conn(
    src_con: sqlite3.Connection,
    src_path: Path,
    backup_path: Path,
) -> dict[str, Any]:
    """Atomically reserve destination files (`O_EXCL`), copy via SQLite backup API, verify, and write manifest."""
    protected = _protected_db_paths(src_path)
    _assert_distinct_destination(backup_path, protected, dest_label="backup")
    manifest_path = Path(str(backup_path) + ".manifest.json")
    _assert_distinct_destination(manifest_path, [*protected, ("backup", backup_path)], dest_label="backup manifest")

    backup_path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic non-overwrite reservation for BOTH backup file and manifest file BEFORE SQLite opens them
    try:
        b_fd = os.open(str(backup_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW, 0o600)
    except FileExistsError as exc:
        raise FileExistsError(f"Refusing to overwrite existing backup: {backup_path}") from exc
    os.close(b_fd)

    try:
        m_fd = os.open(str(manifest_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW, 0o600)
    except FileExistsError as exc:
        try:
            backup_path.unlink()
        except OSError:
            pass
        raise FileExistsError(f"Refusing to overwrite existing backup manifest: {manifest_path}") from exc
    except BaseException:
        try:
            backup_path.unlink()
        except OSError:
            pass
        raise

    manifest_fh = None
    try:
        dst_con = sqlite3.connect(str(backup_path), timeout=15.0)
        try:
            src_con.backup(dst_con)
            dst_con.commit()
            # Convert backup file to self-contained DELETE journal mode so subsequent read-only opens
            # never generate -shm/-wal sidecars alongside immutable backup snapshots.
            dst_con.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst_con.close()

        ok, check_msg = check_sqlite_integrity(backup_path, immutable=True)
        if not ok:
            raise RuntimeError(f"Backup integrity check failed: {check_msg}")

        digest = _sha256_file(backup_path)
        manifest = {
            "createdAtUtc": datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "sourcePath": str(src_path.resolve()),
            "backupPath": str(backup_path.resolve()),
            "sizeBytes": backup_path.stat().st_size,
            "sha256": digest,
            "integrityCheck": check_msg,
            "targetSchemaVersion": SCHEMA_VERSION,
            "targetPricingVersion": PRICING_VERSION,
        }
        manifest_fh = os.fdopen(m_fd, "wb")
        m_fd = -1
        manifest_fh.write((json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
        manifest_fh.flush()
        os.fsync(manifest_fh.fileno())
        manifest_fh.close()
        manifest_fh = None
        manifest["manifestPath"] = str(manifest_path.resolve())
        return manifest
    except BaseException:
        if manifest_fh is not None:
            try:
                manifest_fh.close()
            except OSError:
                pass
        elif m_fd >= 0:
            try:
                os.close(m_fd)
            except OSError:
                pass
        for p in (backup_path, manifest_path):
            try:
                p.unlink()
            except OSError:
                pass
        raise


def backup_sqlite_db(src_path: Path, backup_path: Path) -> dict[str, Any]:
    """Create a transactionally consistent WAL-safe SQLite backup + integrity verification + manifest.

    Atomically refuses to overwrite an existing backup/manifest or write onto the source database / sidecars.
    """
    if not src_path.exists():
        raise FileNotFoundError(f"Source database does not exist: {src_path}")
    src_con = sqlite3.connect(sqlite_ro_uri(src_path), uri=True, timeout=15.0)
    try:
        return _backup_from_open_conn(src_con, src_path, backup_path)
    finally:
        src_con.close()


def summarize_db(db_path: Path) -> dict[str, Any]:
    """Read-only statistical snapshot of a SQLite OpenBill database for before/after reconciliation."""
    if not db_path.exists():
        return {"exists": False, "totalEvents": 0, "totalTokens": 0, "totalCostUsd": 0.0}

    con = sqlite3.connect(sqlite_ro_uri(db_path), uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "usage_events" not in tables:
            return {"exists": True, "totalEvents": 0, "totalTokens": 0, "totalCostUsd": 0.0}

        ev_cols = {r["name"] for r in con.execute("PRAGMA table_info(usage_events)").fetchall()}
        has_v2 = "observation_count" in ev_cols and "cache_write_5m_tokens" in ev_cols

        def _as_int(v: Any) -> int:
            return int(round(float(v or 0.0)))

        tot = con.execute(
            """
            SELECT COUNT(*) AS turns,
                   SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_turns,
                   TOTAL(input_tokens) AS input_tokens,
                   TOTAL(cache_read_tokens) AS cache_read_tokens,
                   TOTAL(cache_write_tokens) AS cache_write_tokens,
                   TOTAL(output_tokens) AS output_tokens,
                   TOTAL(reasoning_tokens) AS reasoning_tokens,
                   TOTAL(CAST(input_tokens AS REAL) + CAST(cache_read_tokens AS REAL) + CAST(cache_write_tokens AS REAL) + CAST(output_tokens AS REAL)) AS total_tokens,
                   TOTAL(cost_usd) AS total_cost_usd,
                   TOTAL(CASE WHEN billing_mode = 'api' THEN cost_usd ELSE 0.0 END) AS billed_cost_usd,
                   TOTAL(CASE WHEN billing_mode NOT IN ('api', 'unknown') THEN cost_usd ELSE 0.0 END) AS plan_equiv_usd,
                   TOTAL(CASE WHEN billing_mode = 'unknown' THEN cost_usd ELSE 0.0 END) AS unknown_billing_usd
            FROM usage_events
            """
        ).fetchone()

        by_agent: dict[str, dict[str, Any]] = {}
        for r in con.execute(
            """
            SELECT agent,
                   COUNT(*) AS turns,
                   SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_turns,
                   TOTAL(input_tokens) AS input_tokens,
                   TOTAL(cache_read_tokens) AS cache_read_tokens,
                   TOTAL(cache_write_tokens) AS cache_write_tokens,
                   TOTAL(output_tokens) AS output_tokens,
                   TOTAL(reasoning_tokens) AS reasoning_tokens,
                   TOTAL(CAST(input_tokens AS REAL) + CAST(cache_read_tokens AS REAL) + CAST(cache_write_tokens AS REAL) + CAST(output_tokens AS REAL)) AS total_tokens,
                   TOTAL(cost_usd) AS cost_usd
            FROM usage_events
            GROUP BY agent
            ORDER BY total_tokens DESC
            """
        ):
            by_agent[str(r["agent"])] = {
                "turns": int(r["turns"]),
                "unpricedTurns": int(r["unpriced_turns"] or 0),
                "inputTokens": _as_int(r["input_tokens"]),
                "cacheReadTokens": _as_int(r["cache_read_tokens"]),
                "cacheWriteTokens": _as_int(r["cache_write_tokens"]),
                "outputTokens": _as_int(r["output_tokens"]),
                "reasoningTokens": _as_int(r["reasoning_tokens"]),
                "totalTokens": _as_int(r["total_tokens"]),
                "costUsd": round(float(r["cost_usd"]), 4),
            }

        by_model: dict[str, dict[str, Any]] = {}
        for r in con.execute(
            """
            SELECT model,
                   COUNT(*) AS turns,
                   SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_turns,
                   TOTAL(CAST(input_tokens AS REAL) + CAST(cache_read_tokens AS REAL) + CAST(cache_write_tokens AS REAL) + CAST(output_tokens AS REAL)) AS total_tokens,
                   TOTAL(cost_usd) AS cost_usd
            FROM usage_events
            GROUP BY model
            ORDER BY total_tokens DESC
            """
        ):
            by_model[str(r["model"])] = {
                "turns": int(r["turns"]),
                "unpricedTurns": int(r["unpriced_turns"] or 0),
                "totalTokens": _as_int(r["total_tokens"]),
                "costUsd": round(float(r["cost_usd"]), 4),
            }

        def _opus_window(bounds: tuple[int, int]) -> dict[str, Any]:
            cw_cols = (
                "TOTAL(cache_write_5m_tokens) AS cw5m, TOTAL(cache_write_1h_tokens) AS cw1h,"
                if has_v2
                else "0.0 AS cw5m, 0.0 AS cw1h,"
            )
            r = con.execute(
                f"""
                SELECT COUNT(*) AS turns,
                       TOTAL(input_tokens) AS input_tokens,
                       TOTAL(cache_read_tokens) AS cache_read_tokens,
                       TOTAL(cache_write_tokens) AS cache_write_tokens,
                       {cw_cols}
                       TOTAL(output_tokens) AS output_tokens,
                       TOTAL(CAST(input_tokens AS REAL) + CAST(cache_read_tokens AS REAL) + CAST(cache_write_tokens AS REAL) + CAST(output_tokens AS REAL)) AS total_tokens,
                       TOTAL(cost_usd) AS cost_usd
                FROM usage_events
                WHERE LOWER(model) LIKE 'claude-opus-5-6%'
                  AND ts_ms >= ? AND ts_ms < ?
                """,
                bounds,
            ).fetchone()
            return {
                "turns": int(r["turns"]),
                "inputTokens": _as_int(r["input_tokens"]),
                "cacheReadTokens": _as_int(r["cache_read_tokens"]),
                "cacheWriteTokens": _as_int(r["cache_write_tokens"]),
                "cacheWrite5mTokens": _as_int(r["cw5m"]),
                "cacheWrite1hTokens": _as_int(r["cw1h"]),
                "outputTokens": _as_int(r["output_tokens"]),
                "totalTokens": _as_int(r["total_tokens"]),
                "costUsd": round(float(r["cost_usd"]), 4),
            }

        quality_flags: dict[str, int] = {}
        multi_obs_events = 0
        total_observations = int(tot["turns"])
        if has_v2:
            for r in con.execute("SELECT data_quality_flags FROM usage_events WHERE data_quality_flags != ''"):
                for fl in str(r["data_quality_flags"]).split(","):
                    fl = fl.strip()
                    if fl:
                        quality_flags[fl] = quality_flags.get(fl, 0) + 1
            multi_obs_events = int(
                con.execute("SELECT COUNT(*) FROM usage_events WHERE observation_count > 1").fetchone()[0]
            )
            if "usage_event_observations" in tables:
                total_observations = int(
                    con.execute("SELECT COUNT(*) FROM usage_event_observations").fetchone()[0]
                )

        pushed_cnt = (
            int(con.execute("SELECT COUNT(*) FROM pushed_events").fetchone()[0])
            if "pushed_events" in tables
            else 0
        )
        schema_ver = 1
        if "schema_meta" in tables:
            row = con.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
            if row:
                schema_ver = int(row["value"])

        return {
            "exists": True,
            "schemaVersion": schema_ver,
            "totalEvents": int(tot["turns"]),
            "totalObservations": total_observations,
            "multiObservationEvents": multi_obs_events,
            "unpricedTurns": int(tot["unpriced_turns"] or 0),
            "inputTokens": _as_int(tot["input_tokens"]),
            "cacheReadTokens": _as_int(tot["cache_read_tokens"]),
            "cacheWriteTokens": _as_int(tot["cache_write_tokens"]),
            "outputTokens": _as_int(tot["output_tokens"]),
            "reasoningTokens": _as_int(tot["reasoning_tokens"]),
            "totalTokens": _as_int(tot["total_tokens"]),
            "totalCostUsd": round(float(tot["total_cost_usd"]), 4),
            "billedCostUsd": round(float(tot["billed_cost_usd"]), 4),
            "planEquivalentUsd": round(float(tot["plan_equiv_usd"]), 4),
            "unknownBillingUsd": round(float(tot["unknown_billing_usd"]), 4),
            "pushedEvents": pushed_cnt,
            "byAgent": by_agent,
            "byModel": by_model,
            "opus56Dec21_27Utc": _opus_window(_OPUS_WINDOW_UTC),
            "opus56Dec21_27Wib": _opus_window(_OPUS_WINDOW_WIB),
            "qualityFlags": quality_flags,
        }
    finally:
        con.close()


def _compute_deltas(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    agents = sorted(set(before.get("byAgent", {})) | set(after.get("byAgent", {})))
    by_agent_delta: dict[str, dict[str, Any]] = {}
    for ag in agents:
        b = before.get("byAgent", {}).get(ag, {})
        a = after.get("byAgent", {}).get(ag, {})
        by_agent_delta[ag] = {
            "turnsBefore": b.get("turns", 0),
            "turnsAfter": a.get("turns", 0),
            "turnsDelta": a.get("turns", 0) - b.get("turns", 0),
            "tokensBefore": b.get("totalTokens", 0),
            "tokensAfter": a.get("totalTokens", 0),
            "tokensDelta": a.get("totalTokens", 0) - b.get("totalTokens", 0),
            "costBeforeUsd": b.get("costUsd", 0.0),
            "costAfterUsd": a.get("costUsd", 0.0),
            "costDeltaUsd": round(a.get("costUsd", 0.0) - b.get("costUsd", 0.0), 4),
        }

    models = sorted(set(before.get("byModel", {})) | set(after.get("byModel", {})))
    by_model_delta: dict[str, dict[str, Any]] = {}
    for m in models:
        b = before.get("byModel", {}).get(m, {})
        a = after.get("byModel", {}).get(m, {})
        if b != a:
            by_model_delta[m] = {
                "turnsBefore": b.get("turns", 0),
                "turnsAfter": a.get("turns", 0),
                "turnsDelta": a.get("turns", 0) - b.get("turns", 0),
                "tokensBefore": b.get("totalTokens", 0),
                "tokensAfter": a.get("totalTokens", 0),
                "tokensDelta": a.get("totalTokens", 0) - b.get("totalTokens", 0),
                "costBeforeUsd": b.get("costUsd", 0.0),
                "costAfterUsd": a.get("costUsd", 0.0),
                "costDeltaUsd": round(a.get("costUsd", 0.0) - b.get("costUsd", 0.0), 4),
            }

    return {
        "eventsDelta": after.get("totalEvents", 0) - before.get("totalEvents", 0),
        "tokensDelta": after.get("totalTokens", 0) - before.get("totalTokens", 0),
        "costDeltaUsd": round(after.get("totalCostUsd", 0.0) - before.get("totalCostUsd", 0.0), 4),
        "billedCostDeltaUsd": round(after.get("billedCostUsd", 0.0) - before.get("billedCostUsd", 0.0), 4),
        "planEquivalentDeltaUsd": round(after.get("planEquivalentUsd", 0.0) - before.get("planEquivalentUsd", 0.0), 4),
        "byAgent": by_agent_delta,
        "byModel": by_model_delta,
    }


def _execute_reindex_on_db(db_path: Path, cfg: OpenBillConfig) -> dict[str, Any]:
    """Open `db_path` with `UsageStore` (running idempotent schema migration) and sync all local sources."""
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(cfg.custom_pricing)}"
    store = UsageStore(db_path)
    try:
        with store._tx():
            store._conn.execute("UPDATE indexed_files SET schema_version = 0, pricing_version = ''")
        sync_stats = sync_all_agents(store, cfg)
        if cfg.wsl_enabled:
            sync_stats["wsl"] = sync_wsl_nodes(
                store,
                cfg,
                live_quotas=False,
                wake_wsl=False,
                force_quota=False,
            )
        local_complete = bool(sync_stats.get("scanComplete", True))
        has_stale = store.has_stale_version_events(SCHEMA_VERSION, pricing_tag)
        if cfg.wsl_enabled:
            wsl_results = sync_stats.get("wsl") or []
            wsl_enum_failed = any(bool(r.get("enumerationError", False)) for r in wsl_results)
            wsl_complete = (not wsl_enum_failed) and all(
                bool(r.get("scanComplete", False)) for r in wsl_results if r.get("running")
            )
            wsl_skipped_any = any(bool(r.get("skippedWake", False)) for r in wsl_results)
            wsl_has_stale = any(
                store.has_stale_pushed_version_events(str(pn["node_id"]), SCHEMA_VERSION, pricing_tag)
                for pn in store.get_pushed_nodes()
                if str(pn.get("node_role") or "").lower() == "wsl"
            )
            wsl_reindex_ok = wsl_complete and not wsl_has_stale and not wsl_skipped_any
        else:
            wsl_reindex_ok = True
        reindex_complete = local_complete and not has_stale and wsl_reindex_ok
        store.set_meta("pricing_version", pricing_tag if reindex_complete else f"incomplete:{pricing_tag}")
        sync_stats["reindexComplete"] = reindex_complete
        sync_stats["localReindexComplete"] = local_complete and not has_stale
        sync_stats["wslReindexComplete"] = wsl_reindex_ok
        return sync_stats
    finally:
        store.close()


def run_migration(
    cfg: OpenBillConfig,
    *,
    apply: bool = False,
    backup_dir: str | Path | None = None,
    report_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run dry-run shadow reconciliation or backed-up live migration with rollback metadata.

    Validates all output destinations BEFORE opening or mutating any file, rejects ambiguous/symlink
    paths, and uses atomic/exclusive file publication so reports or backups can never clobber live DBs.
    """
    db_path = Path(cfg.cache_db_path)
    _reject_ambiguous_destination(db_path, dest_label="target database")
    protected = _protected_db_paths(db_path)

    rp_obj = Path(report_path) if report_path else None
    if rp_obj is not None:
        _assert_distinct_destination(rp_obj, protected, dest_label="report")

    if not apply:
        with tempfile.TemporaryDirectory(prefix="openbill-migrate-dryrun-") as td:
            shadow_db = Path(td) / "shadow.db"
            if db_path.exists():
                backup_sqlite_db(db_path, shadow_db)
            before = summarize_db(shadow_db)
            sync_stats = _execute_reindex_on_db(shadow_db, cfg)
            ok, check_msg = check_sqlite_integrity(shadow_db)
            after = summarize_db(shadow_db)
            report = {
                "mode": "dry-run",
                "liveDbMutated": False,
                "complete": bool(sync_stats.get("reindexComplete", False)),
                "targetDbPath": str(db_path),
                "generatedAtUtc": datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                "schemaVersion": SCHEMA_VERSION,
                "pricingVersion": PRICING_VERSION,
                "integrityCheck": {"ok": ok, "message": check_msg},
                "syncStats": sync_stats,
                "before": before,
                "after": after,
                "deltas": _compute_deltas(before, after),
            }
            if rp_obj is not None:
                _write_json_atomic(rp_obj, report, protected, dest_label="report")
            return report

    b_dir = Path(backup_dir) if backup_dir else (db_path.parent / "backups")
    backup_path = _unique_backup_path(b_dir, db_path, "backup")
    manifest_path = Path(str(backup_path) + ".manifest.json")
    rec_path = Path(str(backup_path) + ".reconciliation.json")

    _assert_distinct_destination(backup_path, protected, dest_label="backup")
    _assert_distinct_destination(manifest_path, [*protected, ("backup", backup_path)], dest_label="manifest")
    _assert_distinct_destination(
        rec_path,
        [*protected, ("backup", backup_path), ("manifest", manifest_path)],
        dest_label="reconciliation report",
    )
    if rp_obj is not None:
        _assert_distinct_destination(
            rp_obj,
            [*protected, ("backup", backup_path), ("manifest", manifest_path), ("reconciliation", rec_path)],
            dest_label="report",
        )

    manifest: dict[str, Any] | None = None
    if db_path.exists():
        manifest = backup_sqlite_db(db_path, backup_path)
        before = summarize_db(backup_path)
    else:
        before = summarize_db(db_path)

    sync_stats = _execute_reindex_on_db(db_path, cfg)
    ok, check_msg = check_sqlite_integrity(db_path)
    if not ok:
        raise RuntimeError(f"Post-migration integrity check failed ({check_msg}). Roll back with: {backup_path}")
    after = summarize_db(db_path)

    # Recompute protected paths now that `db_path` definitely exists on disk (catches newly-created hardlink/realpath)
    protected_post = _protected_db_paths(db_path)
    cfg_flag = f' --config "{cfg.config_path}"' if cfg.config_path else ""
    db_flag = f' --db "{db_path.resolve()}"'
    rollback_cmd = f'python -m openbill{cfg_flag} migrate --rollback "{backup_path.resolve()}"{db_flag}' if manifest else None

    report = {
        "mode": "apply",
        "liveDbMutated": True,
        "complete": bool(sync_stats.get("reindexComplete", False)),
        "targetDbPath": str(db_path.resolve()),
        "generatedAtUtc": datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z"),
        "schemaVersion": SCHEMA_VERSION,
        "pricingVersion": PRICING_VERSION,
        "backup": manifest,
        "rollbackCommand": rollback_cmd,
        "integrityCheck": {"ok": ok, "message": check_msg},
        "syncStats": sync_stats,
        "before": before,
        "after": after,
        "deltas": _compute_deltas(before, after),
    }
    if manifest:
        _write_json_exclusive(
            rec_path,
            report,
            [*protected_post, ("backup", backup_path), ("manifest", manifest_path)],
            dest_label="reconciliation report",
        )
        report["reconciliationReportPath"] = str(rec_path.resolve())
    if rp_obj is not None:
        _write_json_atomic(
            rp_obj,
            report,
            [*protected_post, ("backup", backup_path), ("manifest", manifest_path), ("reconciliation", rec_path)],
            dest_label="report",
        )
    return report


def _assert_no_backup_sidecars(backup: Path) -> None:
    """Refuse rollback if unverified SQLite WAL/SHM/journal sidecars sit next to `backup`."""
    bases = [backup]
    try:
        real = Path(os.path.realpath(os.path.abspath(str(backup))))
        if os.path.normcase(str(real)) != os.path.normcase(os.path.abspath(str(backup))):
            bases.append(real)
    except OSError:
        pass
    for base in bases:
        for suf in _SQLITE_SIDECAR_SUFFIXES:
            sc = Path(str(base) + suf)
            if sc.exists():
                raise RuntimeError(
                    f"Refusing rollback: unverified SQLite sidecar present alongside backup ({sc})."
                )


def _stage_verified_backup_copy(backup: Path, dst_copy: Path, expected_sha: str) -> None:
    """Stream-copy `backup` ONCE while computing SHA-256 so the verified byte stream IS the restored SQLite image."""
    h = hashlib.sha256()
    with backup.open("rb") as src_fh:
        fd = os.open(str(dst_copy), os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as dst_fh:
            for chunk in iter(lambda: src_fh.read(65536), b""):
                h.update(chunk)
                dst_fh.write(chunk)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
    actual_sha = h.hexdigest()
    if actual_sha != expected_sha:
        raise RuntimeError(f"Backup SHA-256 mismatch! expected={expected_sha} actual={actual_sha}")


def rollback_migration(
    db_path: str | Path,
    backup_path: str | Path,
    *,
    force_target: bool = False,
) -> dict[str, Any]:
    """Verify backup manifest, bind SHA-256 to an isolated snapshot, lock exclusively, backup safely, and restore.

    Safety guarantees:
    - Refuses rollback when `<backup>.manifest.json` or its SHA-256 is missing/invalid, or when unverified
      `-wal`/`-shm`/`-journal` sidecars exist alongside `<backup>`.
    - Refuses rollback when `manifest.sourcePath` does not match `db_path` (unless `force_target=True`).
    - Streams `<backup>` ONCE into a private isolated temp copy while verifying SHA-256 and `PRAGMA integrity_check`,
      so the exact verified byte image is what SQLite restores (zero TOCTOU / WAL smuggling).
    - Acquires SQLite `PRAGMA locking_mode = EXCLUSIVE` + `BEGIN EXCLUSIVE` BEFORE taking the pre-rollback
      safety copy directly from the exclusively locked connection, eliminating any lost-write window.
    - Verifies `PRAGMA wal_checkpoint(TRUNCATE)` succeeds with `busy == 0`.
    """
    target = Path(db_path)
    backup = Path(backup_path)
    _reject_ambiguous_destination(target, dest_label="rollback target")
    if not backup.exists():
        raise FileNotFoundError(f"Backup file not found: {backup}")
    if _paths_collide(target, backup):
        raise ValueError("Refusing to restore backup onto itself.")
    _assert_no_backup_sidecars(backup)

    # 1. Require manifest + valid SHA-256 + target identity match BEFORE touching target!
    manifest_path = Path(str(backup) + ".manifest.json")
    if not manifest_path.exists():
        raise ValueError(f"Missing required backup manifest: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid backup manifest JSON ({manifest_path}): {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError(f"Invalid backup manifest object: {manifest_path}")

    expected_sha = str(manifest.get("sha256") or "").strip().lower()
    if not _SHA256_RE.fullmatch(expected_sha):
        raise ValueError(f"Backup manifest missing valid SHA-256 digest: {manifest_path}")

    source_in_manifest = manifest.get("sourcePath")
    if not force_target:
        if not isinstance(source_in_manifest, str) or not source_in_manifest.strip():
            raise ValueError(f"Backup manifest missing sourcePath (pass force_target=True to override): {manifest_path}")
        if not _paths_collide(target, Path(source_in_manifest)):
            raise ValueError(
                f"Rollback target mismatch: backup belongs to {source_in_manifest}, target is {target}. "
                "Pass --db / --config matching the original database or --force-target to override."
            )

    # 2. Stream-copy + SHA-256 verify + integrity check into an isolated temp directory (zero TOCTOU / WAL smuggling)
    pre_rollback_copy: str | None = None
    with tempfile.TemporaryDirectory(prefix="openbill-rollback-verify-") as td:
        verified_backup = Path(td) / "verified_backup.db"
        _stage_verified_backup_copy(backup, verified_backup, expected_sha)
        ok, check_msg = check_sqlite_integrity(verified_backup, immutable=True)
        if not ok:
            raise RuntimeError(f"Refusing to restore corrupted backup ({check_msg}): {backup}")

        # 3. Acquire EXCLUSIVE ownership of `target` FIRST, THEN capture safety snapshot from the locked connection!
        target_existed = target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        dst_con = sqlite3.connect(str(target), timeout=1.0, isolation_level=None)
        src_con = sqlite3.connect(sqlite_ro_uri(verified_backup, immutable=True), uri=True, timeout=10.0)
        try:
            try:
                dst_con.execute("PRAGMA locking_mode = EXCLUSIVE")
                dst_con.execute("BEGIN EXCLUSIVE")
                dst_con.execute("ROLLBACK")
            except sqlite3.OperationalError as exc:
                raise RuntimeError(
                    f"Cannot acquire exclusive lock on {target} (stop OpenBill server/pusher first): {exc}"
                ) from exc

            if target_existed:
                safety_dir = target.parent / "backups"
                safety_path = _unique_backup_path(safety_dir, target, "pre-rollback")
                _backup_from_open_conn(dst_con, target, safety_path)
                pre_rollback_copy = str(safety_path.resolve())

            src_con.backup(dst_con)

            ck = dst_con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if ck is not None and int(ck[0]) != 0:
                raise RuntimeError(
                    f"WAL checkpoint did not complete cleanly during rollback: busy={ck[0]} log={ck[1]} checkpointed={ck[2]}"
                )
            dst_con.execute("PRAGMA locking_mode = NORMAL")
            dst_con.execute("BEGIN IMMEDIATE")
            dst_con.execute("ROLLBACK")
        finally:
            src_con.close()
            dst_con.close()

    restored_ok, restored_msg = check_sqlite_integrity(target)
    if not restored_ok:
        raise RuntimeError(f"Restored database failed integrity check: {restored_msg}")

    return {
        "ok": True,
        "restoredTo": str(target.resolve()),
        "restoredFrom": str(backup.resolve()),
        "checksumVerified": True,
        "preRollbackBackup": pre_rollback_copy,
        "integrityCheck": restored_msg,
        "summary": summarize_db(target),
    }
