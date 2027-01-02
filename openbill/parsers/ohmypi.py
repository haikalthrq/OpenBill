"""Oh-My-Pi (`omp` / `pi`) session JSONL & non-PII quota history parser (~/.omp/agent)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from openbill.capabilities import (
    FLAG_CACHE_READ_UNREPORTED,
    FLAG_CACHE_WRITE_UNREPORTED,
    FLAG_REASONING_UNREPORTED,
)
from openbill.config import OpenBillConfig
from openbill.parsers.base import (
    SCHEMA_VERSION,
    UsageEvent,
    classify_error_category,
    infer_provider_from_model,
    join_quality_flags,
    parse_timestamp_ms,
    parse_timestamp_ms_info,
    safe_cost_usd,
    safe_int,
    safe_path_status,
    safe_walk_suffix,
    normalize_reasoning_effort,
    sanitize_event_diagnostics,
)
from openbill.pricing import PRICING_VERSION, custom_pricing_fingerprint, estimate_cost_usd
from openbill.project_norm import normalize_project
from openbill.schema import sqlite_ro_uri
from openbill.storage import UsageStore


_OMP_PLAN_PROVIDERS = frozenset(
    {
        "openai-codex",
        "google-antigravity",
        "anthropic-oauth",
        "github-copilot",
    }
)
_OMP_API_PROVIDERS = frozenset(
    {
        "openrouter",
        "openai",
        "anthropic",
        "google",
        "google-ai",
        "gemini",
        "deepseek",
        "xai",
        "mistral",
        "groq",
        "together",
        "fireworks",
        "bedrock",
        "aws-bedrock",
        "vertex",
        "google-vertex",
        "azure",
        "perplexity",
        "cerebras",
        "sambanova",
        "nvidia",
        "moonshot",
        "qwen",
        "venice",
        "chutes",
        "deepinfra",
        "replicate",
        "cohere",
        "ai21",
        "huggingface",
        "openai-compatible",
    }
)


def omp_agent_dir() -> Path:
    env_dir = os.environ.get("OMP_AGENT_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".omp" / "agent"


def parse_omp_session_file(
    path: Path,
    custom_pricing: dict[str, dict[str, float]] | None = None,
    *,
    raise_on_error: bool = False,
) -> list[UsageEvent]:
    session_id = path.stem
    parent_slug = path.parent.name
    source_file = str(path)
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(custom_pricing)}"
    cwd = ""
    current_model = "unknown"
    current_provider = "ohmypi"
    current_effort = ""
    events: list[UsageEvent] = []
    parse_errors = 0
    valid_lines = 0
    last_nonblank_malformed = False

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, raw_line in enumerate(fh):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    parse_errors += 1
                    last_nonblank_malformed = True
                    continue
                valid_lines += 1
                last_nonblank_malformed = False
                if not isinstance(obj, dict):
                    continue

                rec_type = obj.get("type")
                if rec_type == "session":
                    current_effort = ""
                    if isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                        cwd = obj["cwd"].strip()
                    if isinstance(obj.get("id"), str) and obj["id"].strip():
                        session_id = obj["id"].strip()
                elif rec_type == "model_change":
                    if isinstance(obj.get("model"), str) and obj["model"].strip():
                        current_model = obj["model"].strip()
                    if isinstance(obj.get("provider"), str) and obj["provider"].strip():
                        current_provider = obj["provider"].strip().lower()
                elif rec_type == "thinking_level_change":
                    current_effort = normalize_reasoning_effort(obj.get("thinkingLevel"))
                elif rec_type == "message":
                    msg = obj.get("message")
                    if not isinstance(msg, dict):
                        continue
                    usage = msg.get("usage")
                    if not isinstance(usage, dict):
                        continue

                    flags: list[str] = []
                    fresh_in = safe_int(usage.get("input"))
                    cache_read = safe_int(usage.get("cacheRead"))
                    if usage.get("cacheRead") is None:
                        flags.append(FLAG_CACHE_READ_UNREPORTED)
                    cache_write = safe_int(usage.get("cacheWrite"))
                    if usage.get("cacheWrite") is None:
                        flags.append(FLAG_CACHE_WRITE_UNREPORTED)
                    raw_out = safe_int(usage.get("output"))
                    reasoning = safe_int(usage.get("reasoningTokens"))
                    if usage.get("reasoningTokens") is None:
                        flags.append(FLAG_REASONING_UNREPORTED)
                    # Verified against live OMP JSONL: `usage.output` already includes `reasoningTokens`.
                    if reasoning > raw_out:
                        out_tok = reasoning
                        flags.append("reasoning_exceeded_output")
                    else:
                        out_tok = raw_out

                    if (fresh_in + cache_read + cache_write + out_tok) == 0:
                        continue

                    model = str(msg.get("model") or obj.get("model") or current_model).strip()
                    provider = str(msg.get("provider") or obj.get("provider") or current_provider).strip().lower()
                    provider = provider or infer_provider_from_model(model, "ohmypi")
                    reasoning_effort = ""
                    for candidate in (
                        msg.get("effort"),
                        msg.get("thinkingLevel"),
                        obj.get("effort"),
                        obj.get("thinkingLevel"),
                    ):
                        normalized = normalize_reasoning_effort(candidate)
                        if normalized:
                            reasoning_effort = normalized
                            break
                    if not reasoning_effort:
                        reasoning_effort = current_effort

                    ts_ms, naive_ts = parse_timestamp_ms_info(obj.get("timestamp"))
                    if ts_ms is None:
                        ts_ms, naive_ts = parse_timestamp_ms_info(msg.get("timestamp"))
                    if naive_ts:
                        flags.append("naive_timestamp_utc")
                    if ts_ms is None:
                        flags.append("missing_timestamp_fallback")
                        try:
                            ts_ms = int(path.stat().st_mtime * 1000)
                        except OSError:
                            ts_ms = int(time.time() * 1000)

                    cost_obj = usage.get("cost")
                    reported_cost = safe_cost_usd(cost_obj.get("total")) if isinstance(cost_obj, dict) else None

                    cost_usd, cost_source = estimate_cost_usd(
                        model=model,
                        fresh_input=fresh_in,
                        cache_read=cache_read,
                        cache_write=cache_write,
                        output=out_tok,
                        reasoning=reasoning,
                        reported_cost_usd=reported_cost,
                        custom_pricing=custom_pricing,
                        ts_ms=ts_ms,
                    )
                    if cost_source == "unpriced":
                        flags.append("unpriced_model")

                    proj_key, proj_name = normalize_project(cwd, fallback_label=parent_slug)
                    # Determine billing mode strictly from provider/harness semantics (INDEPENDENT of cost_source!)
                    if reported_cost is not None:
                        billing_mode = "api"
                    elif provider in _OMP_PLAN_PROVIDERS:
                        billing_mode = "plan"
                    elif provider in _OMP_API_PROVIDERS:
                        billing_mode = "api"
                    else:
                        billing_mode = "unknown"
                        flags.append("billing_unknown")

                    raw_entry_id = str(obj.get("id") or "").strip()
                    entry_id = raw_entry_id or f"line-{idx}"
                    if not raw_entry_id:
                        flags.append("fallback_line_id")

                    tool_counts: dict[str, int] = {}
                    msg_tool_name = msg.get("toolName")
                    if isinstance(msg_tool_name, str) and msg_tool_name.strip():
                        clean = msg_tool_name.strip()
                        tool_counts[clean] = tool_counts.get(clean, 0) + 1
                    content_blocks = msg.get("content")
                    if isinstance(content_blocks, list):
                        for block in content_blocks:
                            if isinstance(block, dict) and block.get("type") in ("toolCall", "tool_use"):
                                tname = block.get("name")
                                if isinstance(tname, str) and tname.strip():
                                    clean = tname.strip()
                                    tool_counts[clean] = tool_counts.get(clean, 0) + 1

                    ctx = msg.get("contextSnapshot")
                    if not isinstance(ctx, dict):
                        ctx = obj.get("contextSnapshot") if isinstance(obj.get("contextSnapshot"), dict) else {}
                    ctx_window = ctx.get("contextWindow")
                    if ctx_window is None:
                        ctx_window = ctx.get("maxTokens")
                    if ctx_window is None:
                        ctx_window = ctx.get("windowTokens")
                    if ctx_window is None:
                        ctx_window = ctx.get("limit")
                    ctx_used = ctx.get("usedTokens")
                    if ctx_used is None:
                        ctx_used = ctx.get("tokens")
                    if ctx_used is None:
                        ctx_used = ctx.get("used")

                    duration_ms = msg.get("duration") if msg.get("duration") is not None else obj.get("duration")
                    ttft_ms = msg.get("ttft") if msg.get("ttft") is not None else obj.get("ttft")
                    stop_reason = msg.get("stopReason")
                    stop_reason_l = str(stop_reason).strip().lower() if isinstance(stop_reason, str) else ""
                    raw_err_val = msg.get("errorStatus") or msg.get("errorId") or ("error" if msg.get("isError") else None)
                    is_stop_err = stop_reason_l in ("error", "aborted", "cancelled", "canceled")
                    turn_aborted = stop_reason_l in ("aborted", "cancelled", "canceled")
                    is_error = bool(msg.get("isError") or msg.get("errorId") or msg.get("errorStatus") or is_stop_err)
                    error_category: str | None = None
                    if raw_err_val is not None:
                        error_category = classify_error_category(raw_err_val)
                    if turn_aborted and (not error_category or error_category == "unknown_error"):
                        error_category = "aborted"
                    elif stop_reason_l == "error" and not error_category:
                        error_category = "unknown_error"

                    diagnostics = sanitize_event_diagnostics(
                        {
                            "stop_reason": stop_reason,
                            "is_error": is_error,
                            "turn_aborted": turn_aborted,
                            "error_category": error_category,
                            "tool_counts": tool_counts,
                            "context_window": ctx_window,
                            "context_used_tokens": ctx_used,
                            "duration_ms": duration_ms,
                            "ttft_ms": ttft_ms,
                        }
                    )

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
                            request_id=raw_entry_id,
                            source_id=f"{path.stem}:{entry_id}",
                            reasoning_effort=reasoning_effort,
                            pricing_version=pricing_tag,
                            schema_version=SCHEMA_VERSION,
                            data_quality_flags=join_quality_flags(flags),
                            rank_score=out_tok,
                            diagnostics=diagnostics,
                        )
                    )
    except OSError:
        if raise_on_error:
            raise
        return []
    if raise_on_error and (last_nonblank_malformed or (parse_errors > 0 and valid_lines == 0)):
        raise OSError(f"incomplete_or_corrupt_jsonl: {path}")
    return events


def sync_omp_usage_history(store: UsageStore, agent_dir: Path) -> int:
    """Read ONLY non-PII quota rows from ~/.omp/agent/agent.db (never touches credentials/secrets)."""
    db_path = agent_dir / "agent.db"
    if not db_path.exists():
        return 0
    try:
        con = sqlite3.connect(sqlite_ro_uri(db_path), uri=True, timeout=3.0)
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


def sync_ohmypi(store: UsageStore, cfg: OpenBillConfig) -> dict[str, Any]:
    agent_dir = omp_agent_dir()
    agent_st = safe_path_status(agent_dir)
    if agent_st == "missing":
        return {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": True}
    if agent_st != "dir":
        return {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": False}

    sync_omp_usage_history(store, agent_dir)

    sess_dir = agent_dir / "sessions"
    sess_st = safe_path_status(sess_dir)
    if sess_st == "missing":
        return {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": True}
    if sess_st != "dir":
        return {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": False}

    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(cfg.custom_pricing)}"
    indexed = store.get_indexed_files_meta("ohmypi")
    paths, scan_complete = safe_walk_suffix(sess_dir, ".jsonl")
    active: set[str] = set()
    to_commit: list[dict[str, Any]] = []
    read_errors = 0
    now_ms = int(time.time() * 1000)

    for path in paths:
        sf = str(path)
        active.add(sf)
        try:
            st = path.stat()
        except OSError:
            read_errors += 1
            continue
        prev = indexed.get(sf)
        if (
            prev is not None
            and prev["mtime_ns"] == st.st_mtime_ns
            and prev["size_bytes"] == st.st_size
            and prev["schema_version"] == SCHEMA_VERSION
            and prev["pricing_version"] == pricing_tag
        ):
            continue
        try:
            evts = parse_omp_session_file(path, cfg.custom_pricing, raise_on_error=True)
        except OSError:
            read_errors += 1
            continue
        to_commit.append(
            {
                "source_file": sf,
                "mtime_ns": st.st_mtime_ns,
                "size_bytes": st.st_size,
                "indexed_at_ms": now_ms,
                "events": evts,
                "schema_version": SCHEMA_VERSION,
                "pricing_version": pricing_tag,
            }
        )

    authoritative = scan_complete and read_errors == 0
    total_events, _ = store.replace_files_batch(
        "ohmypi", to_commit, active_files=active if authoritative else None
    )
    return {
        "files_scanned": len(active),
        "files_updated": len(to_commit),
        "events": total_events,
        "scanComplete": authoritative,
    }
