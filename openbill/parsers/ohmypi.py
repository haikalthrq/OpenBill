"""Oh-My-Pi (`omp` / `pi`) session JSONL & non-PII quota history parser (~/.omp/agent)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from openbill.config import OpenBillConfig
from openbill.parsers.base import UsageEvent, infer_provider_from_model, parse_timestamp_ms, safe_int
from openbill.pricing import estimate_cost_usd
from openbill.project_norm import normalize_project
from openbill.storage import UsageStore


def omp_agent_dir() -> Path:
    env_dir = os.environ.get("OMP_AGENT_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".omp" / "agent"


def parse_omp_session_file(
    path: Path,
    custom_pricing: dict[str, dict[str, float]] | None = None,
) -> list[UsageEvent]:
    session_id = path.stem
    parent_slug = path.parent.name
    source_file = str(path)
    cwd = ""
    current_model = "unknown"
    current_provider = "ohmypi"
    events: list[UsageEvent] = []

    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for idx, line in enumerate(fh):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue

                rec_type = obj.get("type")
                if rec_type == "session" and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                    cwd = obj["cwd"].strip()
                elif rec_type == "model_change":
                    if isinstance(obj.get("model"), str) and obj["model"].strip():
                        current_model = obj["model"].strip()
                    if isinstance(obj.get("provider"), str) and obj["provider"].strip():
                        current_provider = obj["provider"].strip().lower()
                elif rec_type == "message":
                    msg = obj.get("message")
                    if not isinstance(msg, dict):
                        continue
                    usage = msg.get("usage")
                    if not isinstance(usage, dict):
                        continue

                    fresh_in = safe_int(usage.get("input"))
                    cache_read = safe_int(usage.get("cacheRead"))
                    cache_write = safe_int(usage.get("cacheWrite"))
                    out_tok = safe_int(usage.get("output"))
                    reasoning = safe_int(usage.get("reasoningTokens"))
                    if (fresh_in + cache_read + cache_write + out_tok) == 0:
                        continue

                    model = str(msg.get("model") or obj.get("model") or current_model).strip()
                    provider = str(msg.get("provider") or obj.get("provider") or current_provider).strip().lower()
                    provider = provider or infer_provider_from_model(model, "ohmypi")

                    ts_ms = parse_timestamp_ms(obj.get("timestamp")) or parse_timestamp_ms(msg.get("timestamp"))
                    if ts_ms is None:
                        try:
                            ts_ms = int(path.stat().st_mtime * 1000)
                        except OSError:
                            ts_ms = int(time.time() * 1000)

                    reported_cost: float | None = None
                    cost_obj = usage.get("cost")
                    if isinstance(cost_obj, dict) and isinstance(cost_obj.get("total"), (int, float)) and cost_obj["total"] > 0:
                        reported_cost = float(cost_obj["total"])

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

                    proj_key, proj_name = normalize_project(cwd, fallback_label=parent_slug)
                    billing_mode = "plan" if provider in ("openai-codex", "google-antigravity", "anthropic-oauth") else (
                        "api" if reported_cost is not None else "plan"
                    )

                    entry_id = str(obj.get("id") or idx)
                    events.append(
                        UsageEvent(
                            event_id=f"ohmypi:{session_id}:{entry_id}",
                            agent="ohmypi",
                            provider=provider,
                            model=model,
                            project_key=proj_key,
                            project_name=proj_name,
                            project_path=cwd or parent_slug,
                            session_id=session_id,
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
    except OSError:
        return []
    return events


def sync_omp_usage_history(store: UsageStore, agent_dir: Path) -> int:
    """Read ONLY non-PII quota rows from ~/.omp/agent/agent.db (never touches credentials/secrets)."""
    db_path = agent_dir / "agent.db"
    if not db_path.exists():
        return 0
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        return 0

    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(usage_history)").fetchall()}
        email_sel = "email" if "email" in cols else "NULL AS email"
        rows = con.execute(
            f"""
            SELECT recorded_at, provider, {email_sel}, limit_id, label, window_label, used_fraction, status, resets_at
            FROM usage_history
            ORDER BY recorded_at DESC
            LIMIT 100
            """
        ).fetchall()
    except sqlite3.Error:
        return 0
    finally:
        con.close()

    # Group latest reading per (provider, limit_id) + display email label (never credentials/tokens)
    latest_by_provider: dict[str, dict[str, dict[str, Any]]] = {}
    latest_email: dict[str, str] = {}
    latest_ts: dict[str, int] = {}
    for r in rows:
        prov = str(r["provider"] or "").strip()
        lid = str(r["limit_id"] or "").strip()
        if not prov or not lid:
            continue
        email = str(r["email"] or "").strip()
        if email and prov not in latest_email:
            latest_email[prov] = email
        rec_ms = parse_timestamp_ms(r["recorded_at"]) or 0
        bucket = latest_by_provider.setdefault(prov, {})
        if lid not in bucket:
            bucket[lid] = {
                "limit_id": lid,
                "label": r["label"],
                "window_label": r["window_label"],
                "used_fraction": float(r["used_fraction"]) if r["used_fraction"] is not None else None,
                "status": r["status"],
                "resets_at": parse_timestamp_ms(r["resets_at"]),
                "recorded_at": rec_ms,
                "email": email or None,
            }
            latest_ts[prov] = max(latest_ts.get(prov, 0), rec_ms)

    saved = 0
    for prov, limits in latest_by_provider.items():
        store.upsert_local_rate_limit(
            key=f"ohmypi:{prov}",
            agent="ohmypi",
            provider=prov,
            payload_json=json.dumps({
                "provider": prov,
                "email": latest_email.get(prov),
                "limits": list(limits.values()),
            }),
            observed_ms=latest_ts.get(prov, int(time.time() * 1000)),
        )
        saved += 1
    return saved


def sync_ohmypi(store: UsageStore, cfg: OpenBillConfig) -> dict[str, int]:
    agent_dir = omp_agent_dir()
    if not agent_dir.exists():
        return {"files_scanned": 0, "files_updated": 0, "events": 0}

    sync_omp_usage_history(store, agent_dir)

    sess_dir = agent_dir / "sessions"
    if not sess_dir.exists():
        return {"files_scanned": 0, "files_updated": 0, "events": 0}

    indexed = store.get_indexed_files("ohmypi")
    active: set[str] = set()
    updated = 0
    total_events = 0
    now_ms = int(time.time() * 1000)

    for path in sess_dir.rglob("*.jsonl"):
        sf = str(path)
        active.add(sf)
        try:
            st = path.stat()
        except OSError:
            continue
        prev = indexed.get(sf)
        if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
            continue
        evts = parse_omp_session_file(path, cfg.custom_pricing)
        total_events += store.replace_file_events("ohmypi", sf, st.st_mtime_ns, st.st_size, now_ms, evts)
        updated += 1

    store.prune_missing_files("ohmypi", active)
    return {"files_scanned": len(active), "files_updated": updated, "events": total_events}
