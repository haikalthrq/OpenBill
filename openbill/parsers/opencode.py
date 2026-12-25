"""OpenCode local SQLite parser (~/.local/share/opencode/opencode.db)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from openbill.config import OpenBillConfig
from openbill.parsers.base import UsageEvent, infer_provider_from_model, parse_timestamp_ms, safe_int
from openbill.pricing import estimate_cost_usd
from openbill.project_norm import normalize_project
from openbill.storage import UsageStore


def opencode_db_path() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        p = Path(xdg).expanduser() / "opencode" / "opencode.db"
        if p.exists():
            return p
    return Path.home() / ".local" / "share" / "opencode" / "opencode.db"


def _db_signature(db_path: Path) -> tuple[int, int]:
    """Combine main db + WAL mtime/size so active SQLite WAL writes invalidate cache."""
    st = db_path.stat()
    mtime_ns = st.st_mtime_ns
    size_bytes = st.st_size
    wal = Path(str(db_path) + "-wal")
    if wal.exists():
        try:
            wst = wal.stat()
            mtime_ns = max(mtime_ns, wst.st_mtime_ns)
            size_bytes += wst.st_size
        except OSError:
            pass
    return mtime_ns, size_bytes


def parse_opencode_db(
    db_path: Path,
    custom_pricing: dict[str, dict[str, float]] | None = None,
) -> list[UsageEvent]:
    source_file = str(db_path)
    events: list[UsageEvent] = []
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []

    try:
        rows = con.execute(
            """
            SELECT m.id AS msg_id,
                   m.session_id AS session_id,
                   m.time_created AS msg_created,
                   m.data AS msg_data,
                   s.directory AS sess_dir,
                   p.worktree AS proj_worktree,
                   p.name AS proj_name
            FROM message m
            LEFT JOIN session s ON s.id = m.session_id
            LEFT JOIN project p ON p.id = s.project_id
            WHERE m.data LIKE '%"tokens"%'
            """
        ).fetchall()
    except sqlite3.Error:
        con.close()
        return []
    finally:
        con.close()

    for r in rows:
        try:
            d = json.loads(r["msg_data"])
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        tok = d.get("tokens")
        if not isinstance(tok, dict):
            continue

        # Verified empirically: OpenCode tokens.input is fresh non-cached input.
        fresh_in = safe_int(tok.get("input"))
        out_tok = safe_int(tok.get("output"))
        reasoning = safe_int(tok.get("reasoning"))
        cache = tok.get("cache") if isinstance(tok.get("cache"), dict) else {}
        cache_read = safe_int(cache.get("read"))
        cache_write = safe_int(cache.get("write"))
        if (fresh_in + cache_read + cache_write + out_tok) == 0:
            continue

        model = str(d.get("modelID") or "unknown").strip()
        provider_raw = str(d.get("providerID") or "").strip().lower()
        provider = provider_raw or infer_provider_from_model(model, "opencode")

        t_obj = d.get("time") if isinstance(d.get("time"), dict) else {}
        ts_ms = parse_timestamp_ms(t_obj.get("created")) or parse_timestamp_ms(r["msg_created"])
        if ts_ms is None:
            ts_ms = int(time.time() * 1000)

        reported_cost: float | None = None
        if isinstance(d.get("cost"), (int, float)) and d["cost"] > 0:
            reported_cost = float(d["cost"])

        cost_usd, cost_source = estimate_cost_usd(
            model=model,
            fresh_input=fresh_in,
            cache_read=cache_read,
            cache_write=cache_write,
            output=out_tok,
            reasoning=reasoning,
            reported_cost_usd=reported_cost,
            custom_pricing=custom_pricing,
        )

        path_obj = d.get("path") if isinstance(d.get("path"), dict) else {}
        raw_path = (
            (path_obj.get("root") if isinstance(path_obj.get("root"), str) else "")
            or (path_obj.get("cwd") if isinstance(path_obj.get("cwd"), str) else "")
            or (r["proj_worktree"] or "")
            or (r["sess_dir"] or "")
        )
        proj_key, proj_name = normalize_project(raw_path, fallback_label=r["proj_name"] or None)
        billing_mode = "api" if reported_cost is not None else "plan"

        events.append(
            UsageEvent(
                event_id=f"opencode:{r['msg_id']}",
                agent="opencode",
                provider=provider,
                model=model,
                project_key=proj_key,
                project_name=proj_name,
                project_path=raw_path,
                session_id=str(r["session_id"] or ""),
                ts_ms=ts_ms,
                input_tokens=fresh_in,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                output_tokens=out_tok,
                reasoning_tokens=reasoning,
                cost_usd=cost_usd,
                cost_source=cost_source,
                billing_mode=billing_mode,
                source_file=source_file,
            )
        )
    return events


def sync_opencode(store: UsageStore, cfg: OpenBillConfig) -> dict[str, int]:
    db_path = opencode_db_path()
    if not db_path.exists():
        return {"files_scanned": 0, "files_updated": 0, "events": 0}

    sf = str(db_path)
    indexed = store.get_indexed_files("opencode")
    try:
        mtime_ns, size_bytes = _db_signature(db_path)
    except OSError:
        return {"files_scanned": 0, "files_updated": 0, "events": 0}

    prev = indexed.get(sf)
    if prev is not None and prev[0] == mtime_ns and prev[1] == size_bytes:
        return {"files_scanned": 1, "files_updated": 0, "events": 0}

    evts = parse_opencode_db(db_path, cfg.custom_pricing)
    count = store.replace_file_events("opencode", sf, mtime_ns, size_bytes, int(time.time() * 1000), evts)
    return {"files_scanned": 1, "files_updated": 1, "events": count}
