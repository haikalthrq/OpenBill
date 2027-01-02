"""Claude Code local JSONL parser (~/.claude/projects/**/*.jsonl)."""

from __future__ import annotations

import json
import os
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
    _MAX_LOCAL_INT,
    SCHEMA_VERSION,
    UsageEvent,
    classify_error_category,
    infer_provider_from_model,
    join_quality_flags,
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
from openbill.storage import UsageStore


def claude_projects_dir() -> Path:
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(cfg_dir).expanduser() if cfg_dir else (Path.home() / ".claude")
    return base / "projects"


def _claude_rank(usage: dict[str, Any], msg: dict[str, Any]) -> int:
    """Completeness score for choosing the final streaming observation of a Claude message."""
    out_tok = safe_int(usage.get("output_tokens"))
    stop_bonus = 1 if msg.get("stop_reason") else 0
    cc = usage.get("cache_creation")
    ttl_bonus = 1 if isinstance(cc, dict) and (
        safe_int(cc.get("ephemeral_5m_input_tokens")) + safe_int(cc.get("ephemeral_1h_input_tokens")) > 0
    ) else 0
    return (out_tok * 1000) + (stop_bonus * 100) + (ttl_bonus * 10)


def parse_claude_file(
    path: Path,
    custom_pricing: dict[str, dict[str, float]] | None = None,
    *,
    raise_on_error: bool = False,
) -> list[UsageEvent]:
    """Parse one Claude Code session JSONL file, deduplicating streaming chunks & cross-file forks."""
    parent_slug = path.parent.name
    session_id = path.stem
    source_file = str(path)
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(custom_pricing)}"

    # Deduplicate streaming updates per message/request key, keeping highest completeness rank.
    dedup: dict[str, tuple[int, dict[str, Any], str, str, int]] = {}
    agg_by_key: dict[str, dict[str, Any]] = {}
    session_cwd = ""
    parse_errors = 0
    valid_lines = 0
    last_nonblank_malformed = False
    last_skipped_line: str | None = None

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, raw_line in enumerate(fh):
                line = raw_line.strip()
                if not line:
                    continue
                looks_incomplete = (not raw_line.endswith("\n")) or not (line.startswith("{") and line.endswith("}"))
                if (
                    '"usage"' not in line
                    and '"tool_use"' not in line
                    and '"attributionMcpServer"' not in line
                    and '"thinkingDurationMs"' not in line
                    and '"toolDenialKind"' not in line
                ):
                    if (not session_cwd and '"cwd"' in line) or looks_incomplete:
                        last_skipped_line = None
                        try:
                            obj = json.loads(line)
                            valid_lines += 1
                            last_nonblank_malformed = False
                            if isinstance(obj, dict) and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                                session_cwd = obj["cwd"].strip()
                        except Exception:
                            parse_errors += 1
                            last_nonblank_malformed = True
                    else:
                        valid_lines += 1
                        last_nonblank_malformed = False
                        last_skipped_line = line
                    continue
                last_skipped_line = None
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
                if isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                    session_cwd = obj["cwd"].strip()

                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue

                raw_msg_id = str(msg.get("id") or "").strip()
                raw_req_id = str(obj.get("requestId") or "").strip()
                if raw_msg_id:
                    id_kind = "msg"
                    key = raw_msg_id
                elif raw_req_id:
                    id_kind = "req"
                    key = raw_req_id
                else:
                    id_kind = "line"
                    key = f"line-{idx}"

                agg = agg_by_key.get(key)
                if agg is None:
                    agg = {
                        "tool_counts": {},
                        "mcp_counts": {},
                        "seen_tool_ids": set(),
                        "attr_mcp_servers": set(),
                        "thinking_duration_ms": None,
                        "tool_denial_kind": None,
                    }
                    agg_by_key[key] = agg

                content_blocks = msg.get("content")
                if isinstance(content_blocks, list):
                    for block in content_blocks:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            bid = block.get("id")
                            if isinstance(bid, str) and bid.strip():
                                clean_bid = bid.strip()
                                if clean_bid in agg["seen_tool_ids"]:
                                    continue
                                agg["seen_tool_ids"].add(clean_bid)
                            tname = block.get("name")
                            if isinstance(tname, str) and tname.strip():
                                clean_name = tname.strip()
                                agg["tool_counts"][clean_name] = agg["tool_counts"].get(clean_name, 0) + 1
                                if clean_name.startswith("mcp__"):
                                    rest = clean_name[5:]
                                    if "__" in rest:
                                        srv = rest.split("__", 1)[0].strip()
                                        if srv:
                                            agg["mcp_counts"][srv] = agg["mcp_counts"].get(srv, 0) + 1

                attr_mcp = obj.get("attributionMcpServer")
                if isinstance(attr_mcp, str) and attr_mcp.strip():
                    agg["attr_mcp_servers"].add(attr_mcp.strip())

                if agg["thinking_duration_ms"] is None and obj.get("thinkingDurationMs") is not None:
                    agg["thinking_duration_ms"] = obj.get("thinkingDurationMs")
                if agg["tool_denial_kind"] is None and obj.get("toolDenialKind"):
                    agg["tool_denial_kind"] = obj.get("toolDenialKind")

                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue

                rank = _claude_rank(usage, msg)
                prev = dedup.get(key)
                if prev is None or rank >= prev[0]:
                    dedup[key] = (rank, obj, session_cwd, id_kind, idx)
    except OSError:
        if raise_on_error:
            raise
        return []

    if last_skipped_line is not None:
        try:
            json.loads(last_skipped_line)
        except Exception:
            parse_errors += 1
            last_nonblank_malformed = True

    if raise_on_error and (last_nonblank_malformed or (parse_errors > 0 and valid_lines == 0)):
        raise OSError(f"incomplete_or_corrupt_jsonl: {path}")

    events: list[UsageEvent] = []
    for msg_key, (rank, obj, cwd, id_kind, line_idx) in dedup.items():
        msg = obj["message"]
        usage = msg["usage"]
        model = str(msg.get("model") or "unknown").strip()
        output_config = msg.get("output_config") if isinstance(msg.get("output_config"), dict) else {}
        reasoning_effort = ""
        for candidate in (obj.get("perTurnEffort"), obj.get("effort"), output_config.get("effort")):
            normalized = normalize_reasoning_effort(candidate)
            if normalized:
                reasoning_effort = normalized
                break
        if model == "<synthetic>":
            continue

        flags: list[str] = []
        fresh_in = safe_int(usage.get("input_tokens"))
        cache_read = safe_int(usage.get("cache_read_input_tokens"))
        if usage.get("cache_read_input_tokens") is None:
            flags.append(FLAG_CACHE_READ_UNREPORTED)
        cache_write = safe_int(usage.get("cache_creation_input_tokens"))
        cc = usage.get("cache_creation")
        if usage.get("cache_creation_input_tokens") is None and not (
            isinstance(cc, dict)
            and (
                cc.get("ephemeral_5m_input_tokens") is not None
                or cc.get("ephemeral_1h_input_tokens") is not None
            )
        ):
            flags.append(FLAG_CACHE_WRITE_UNREPORTED)
        cw5m = safe_int(cc.get("ephemeral_5m_input_tokens")) if isinstance(cc, dict) else 0
        cw1h = safe_int(cc.get("ephemeral_1h_input_tokens")) if isinstance(cc, dict) else 0
        if cache_write == 0 and (cw5m + cw1h) > 0:
            cache_write = cw5m + cw1h
        elif cache_write > 0 and (cw5m + cw1h) == 0:
            flags.append("cache_write_ttl_unsplit")
        elif (cw5m + cw1h) > cache_write:
            cache_write = cw5m + cw1h
            flags.append("cache_write_ttl_mismatch")
        elif (cw5m + cw1h) < cache_write:
            flags.append("cache_write_ttl_partial")
        if cache_write > _MAX_LOCAL_INT:
            cache_write = _MAX_LOCAL_INT
            flags.append("token_count_clamped")

        raw_out = safe_int(usage.get("output_tokens"))
        out_details = usage.get("output_tokens_details")
        if not (isinstance(out_details, dict) and out_details.get("thinking_tokens") is not None):
            flags.append(FLAG_REASONING_UNREPORTED)
        reasoning = safe_int(out_details.get("thinking_tokens")) if isinstance(out_details, dict) else 0
        if reasoning > raw_out:
            out_tok = reasoning
            flags.append("reasoning_exceeded_output")
        else:
            out_tok = raw_out

        if (fresh_in + cache_read + cache_write + out_tok) == 0:
            continue

        ts_ms, naive_ts = parse_timestamp_ms_info(obj.get("timestamp"))
        if naive_ts:
            flags.append("naive_timestamp_utc")
        if ts_ms is None:
            flags.append("missing_timestamp_fallback")
            try:
                ts_ms = int(path.stat().st_mtime * 1000)
            except OSError:
                ts_ms = int(time.time() * 1000)

        raw_cost = obj.get("costUSD")
        reported_cost = safe_cost_usd(raw_cost)
        if reported_cost is None and isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost == 0:
            flags.append("reported_cost_zero_fallback")

        speed = str(usage.get("speed") or "").strip() or None
        service_tier = str(usage.get("service_tier") or "").strip() or None
        inference_geo = str(usage.get("inference_geo") or "").strip() or None

        cost_usd, cost_source = estimate_cost_usd(
            model=model,
            fresh_input=fresh_in,
            cache_read=cache_read,
            cache_write=cache_write,
            output=out_tok,
            reasoning=reasoning,
            reported_cost_usd=reported_cost,
            custom_pricing=custom_pricing,
            cache_write_5m=cw5m if (cw5m + cw1h) > 0 else None,
            cache_write_1h=cw1h if (cw5m + cw1h) > 0 else None,
            speed=speed,
            service_tier=service_tier,
            inference_geo=inference_geo,
            ts_ms=ts_ms,
        )
        if cost_source == "unpriced":
            flags.append("unpriced_model")

        # Globally canonical Anthropic message/request identity prevents fork/resume double-counting
        # while preserving subagents (which have distinct message IDs) and identical-stat distinct calls.
        raw_req_id = str(obj.get("requestId") or "").strip()
        if id_kind == "msg":
            event_id = f"claude:msg:{msg_key}"
        elif id_kind == "req":
            event_id = f"claude:req:{msg_key}"
        else:
            event_id = f"claude:{session_id}:line-{line_idx}"
            flags.append("fallback_line_id")

        raw_cwd = (obj.get("cwd") if isinstance(obj.get("cwd"), str) else "") or cwd
        proj_key, proj_name = normalize_project(raw_cwd, fallback_label=parent_slug)
        provider = infer_provider_from_model(model, "anthropic")
        billing_mode = "api" if (reported_cost is not None or cost_source == "free") else "plan"

        stop_reason = msg.get("stop_reason")
        stop_reason_l = str(stop_reason).strip().lower() if isinstance(stop_reason, str) else ""
        agg = agg_by_key.get(msg_key) or {}
        tool_denial_kind = obj.get("toolDenialKind") or agg.get("tool_denial_kind")
        thinking_duration_ms = obj.get("thinkingDurationMs")
        if thinking_duration_ms is None:
            thinking_duration_ms = agg.get("thinking_duration_ms")
        tool_counts: dict[str, int] = dict(agg.get("tool_counts") or {})
        mcp_counts: dict[str, int] = dict(agg.get("mcp_counts") or {})
        srv_tools = usage.get("server_tool_use")
        if isinstance(srv_tools, dict):
            for tname, tcnt in srv_tools.items():
                if isinstance(tname, str) and isinstance(tcnt, int) and not isinstance(tcnt, bool) and tcnt > 0:
                    clean_tname = tname.strip()
                    if clean_tname:
                        tool_counts[clean_tname] = tool_counts.get(clean_tname, 0) + tcnt
        for srv in (agg.get("attr_mcp_servers") or ()):
            if srv not in mcp_counts:
                mcp_counts[srv] = 1

        is_api_err = bool(obj.get("isApiErrorMessage"))
        is_stop_err = stop_reason_l in ("error", "refusal", "aborted", "model_context_window_exceeded")
        is_error = is_api_err or is_stop_err or bool(tool_denial_kind)
        error_category: str | None = None
        if is_error:
            if tool_denial_kind:
                error_category = "tool_error"
            elif stop_reason_l == "model_context_window_exceeded":
                error_category = "context_length"
            elif stop_reason_l == "aborted":
                error_category = "aborted"
            elif obj.get("error"):
                error_category = classify_error_category(obj.get("error"))
            else:
                error_category = classify_error_category(stop_reason_l or "error")

        diagnostics = sanitize_event_diagnostics(
            {
                "speed": speed,
                "service_tier": service_tier,
                "inference_geo": inference_geo,
                "stop_reason": stop_reason,
                "is_error": is_error,
                "error_category": error_category,
                "tool_denial_kind": tool_denial_kind,
                "tool_counts": tool_counts,
                "mcp_server_counts": mcp_counts,
                "is_sidechain": bool(obj.get("isSidechain")),
                "thinking_duration_ms": thinking_duration_ms,
            }
        )

        events.append(
            UsageEvent(
                event_id=event_id,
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
                request_id=raw_req_id or (msg_key if id_kind != "line" else ""),
                source_id=f"{session_id}:{msg_key}",
                reasoning_effort=reasoning_effort,
                cache_write_5m_tokens=cw5m,
                cache_write_1h_tokens=cw1h,
                pricing_version=pricing_tag,
                schema_version=SCHEMA_VERSION,
                data_quality_flags=join_quality_flags(flags),
                rank_score=rank,
                diagnostics=diagnostics,
            )
        )
    return events


def sync_claude(store: UsageStore, cfg: OpenBillConfig) -> dict[str, Any]:
    root = claude_projects_dir()
    root_status = safe_path_status(root)
    if root_status == "missing":
        return {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": True}
    if root_status != "dir":
        return {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": False}

    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(cfg.custom_pricing)}"
    indexed = store.get_indexed_files_meta("claude")
    paths, scan_complete = safe_walk_suffix(root, ".jsonl")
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
            evts = parse_claude_file(path, cfg.custom_pricing, raise_on_error=True)
        except OSError:
            read_errors += 1
            continue  # Preserve existing cached events on transient file error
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
        "claude", to_commit, active_files=active if authoritative else None
    )
    return {
        "files_scanned": len(active),
        "files_updated": len(to_commit),
        "events": total_events,
        "scanComplete": authoritative,
    }
