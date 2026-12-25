"""Claude Code local JSONL parser (~/.claude/projects/**/*.jsonl)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from openbill.config import OpenBillConfig
from openbill.parsers.base import UsageEvent, infer_provider_from_model, parse_timestamp_ms, safe_int
from openbill.pricing import estimate_cost_usd
from openbill.project_norm import normalize_project
from openbill.storage import UsageStore


def claude_projects_dir() -> Path:
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(cfg_dir).expanduser() if cfg_dir else (Path.home() / ".claude")
    return base / "projects"


def parse_claude_file(
    path: Path,
    custom_pricing: dict[str, dict[str, float]] | None = None,
) -> list[UsageEvent]:
    """Parse one Claude Code session JSONL file, deduplicating streaming message updates."""
    parent_slug = path.parent.name
    session_id = path.stem
    source_file = str(path)

    # Deduplicate by message.id (or requestId fallback), preserving the record with highest output_tokens.
    dedup: dict[str, tuple[int, dict[str, Any], str]] = {}
    session_cwd = ""

    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for idx, line in enumerate(fh):
                line = line.strip()
                if not line or '"usage"' not in line:
                    if not session_cwd and '"cwd"' in line:
                        try:
                            obj = json.loads(line)
                            if isinstance(obj, dict) and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                                session_cwd = obj["cwd"].strip()
                        except Exception:
                            pass
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                    session_cwd = obj["cwd"].strip()

                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue

                msg_id = msg.get("id") or obj.get("requestId") or f"line-{idx}"
                key = str(msg_id)
                out_tok = safe_int(usage.get("output_tokens"))
                prev = dedup.get(key)
                if prev is None or out_tok >= prev[0]:
                    dedup[key] = (out_tok, obj, session_cwd)
    except OSError:
        return []

    events: list[UsageEvent] = []
    for msg_key, (_, obj, cwd) in dedup.items():
        msg = obj["message"]
        usage = msg["usage"]
        model = str(msg.get("model") or "unknown").strip()
        if model == "<synthetic>":
            continue

        fresh_in = safe_int(usage.get("input_tokens"))
        cache_read = safe_int(usage.get("cache_read_input_tokens"))
        cache_write = safe_int(usage.get("cache_creation_input_tokens"))
        out_tok = safe_int(usage.get("output_tokens"))
        out_details = usage.get("output_tokens_details")
        reasoning = safe_int(out_details.get("thinking_tokens")) if isinstance(out_details, dict) else 0

        if (fresh_in + cache_read + cache_write + out_tok) == 0:
            continue

        ts_ms = parse_timestamp_ms(obj.get("timestamp"))
        if ts_ms is None:
            try:
                ts_ms = int(path.stat().st_mtime * 1000)
            except OSError:
                ts_ms = int(time.time() * 1000)

        reported_cost: float | None = None
        if isinstance(obj.get("costUSD"), (int, float)) and obj["costUSD"] > 0:
            reported_cost = float(obj["costUSD"])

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

        raw_cwd = (obj.get("cwd") if isinstance(obj.get("cwd"), str) else "") or cwd
        proj_key, proj_name = normalize_project(raw_cwd, fallback_label=parent_slug)
        provider = infer_provider_from_model(model, "anthropic")
        billing_mode = "api" if reported_cost is not None else "plan"

        events.append(
            UsageEvent(
                event_id=f"claude:{session_id}:{msg_key}",
                agent="claude",
                provider=provider,
                model=model,
                project_key=proj_key,
                project_name=proj_name,
                project_path=raw_cwd or parent_slug,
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
    return events


def sync_claude(store: UsageStore, cfg: OpenBillConfig) -> dict[str, int]:
    root = claude_projects_dir()
    if not root.exists():
        return {"files_scanned": 0, "files_updated": 0, "events": 0}

    indexed = store.get_indexed_files("claude")
    active: set[str] = set()
    updated = 0
    total_events = 0
    now_ms = int(time.time() * 1000)

    for path in root.rglob("*.jsonl"):
        sf = str(path)
        active.add(sf)
        try:
            st = path.stat()
        except OSError:
            continue
        prev = indexed.get(sf)
        if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
            continue
        evts = parse_claude_file(path, cfg.custom_pricing)
        total_events += store.replace_file_events("claude", sf, st.st_mtime_ns, st.st_size, now_ms, evts)
        updated += 1

    store.prune_missing_files("claude", active)
    return {"files_scanned": len(active), "files_updated": updated, "events": total_events}
