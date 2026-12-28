"""OpenAI Codex local JSONL parser (~/.codex/sessions/**/*.jsonl)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from openbill.config import OpenBillConfig
from openbill.parsers.base import (
    SCHEMA_VERSION,
    UsageEvent,
    infer_provider_from_model,
    join_quality_flags,
    parse_timestamp_ms_info,
    safe_int,
    safe_path_status,
    safe_walk_suffix,
)
from openbill.pricing import PRICING_VERSION, custom_pricing_fingerprint, estimate_cost_usd
from openbill.project_norm import normalize_project
from openbill.storage import UsageStore


_COUNTER_KEYS = ("input", "cached", "cache_write", "output", "reasoning", "total")


def codex_home_dir() -> Path:
    env_home = os.environ.get("CODEX_HOME")
    return Path(env_home).expanduser() if env_home else (Path.home() / ".codex")


def _extract_codex_usage(obj: dict[str, Any]) -> dict[str, int]:
    return {
        "input": safe_int(obj.get("input_tokens")),
        "cached": safe_int(obj.get("cached_input_tokens")),
        "cache_write": safe_int(obj.get("cache_write_input_tokens")),
        "output": safe_int(obj.get("output_tokens")),
        "reasoning": safe_int(obj.get("reasoning_output_tokens")),
        "total": safe_int(obj.get("total_tokens")),
    }


def _zero_counters() -> dict[str, int]:
    return {k: 0 for k in _COUNTER_KEYS}


def parse_codex_file(
    path: Path,
    custom_pricing: dict[str, dict[str, float]] | None = None,
    *,
    raise_on_error: bool = False,
) -> tuple[list[UsageEvent], tuple[dict[str, Any], int] | None]:
    """Parse one Codex session rollout JSONL file.

    Explicit state machine handling:
    - Exact duplicate cumulative heartbeat snapshots (all 6 counters equal) -> skipped.
    - Cumulative counter resets/new epochs (downward jump) -> falls back to `last_token_usage`
      (or new cumulative values) and resets baseline cleanly instead of dropping subsequent turns.
    - Mixed `total_token_usage` + `last_token_usage`-only records -> reconciles `unreconciled_last`
      so subsequent cumulative records never double-count the interim `last_token_usage` turn.
    - Consecutive identical `(raw_ts_ms, last_token_usage)` repeats -> skipped without suppressing
      distinct requests at different timestamps that happen to share identical token counts.
    """
    canonical_session_id = path.stem
    source_file = str(path)
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(custom_pricing)}"
    cwd = ""
    model = "codex"
    provider = "openai"
    current_service_tier: str | None = None
    current_speed: str | None = None
    turn_seq = 0
    billable_seq = 0

    prev_totals: dict[str, int] | None = None
    unreconciled_last: dict[str, int] = _zero_counters()
    prev_last_sig: tuple[int, int, tuple[int, ...]] | None = None
    latest_rl: tuple[dict[str, Any], int] | None = None
    events: list[UsageEvent] = []
    parse_errors = 0
    valid_lines = 0
    last_nonblank_malformed = False
    last_skipped_line: str | None = None
    has_seen_session_meta = False

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, raw_line in enumerate(fh):
                line = raw_line.strip()
                if not line:
                    continue
                looks_incomplete = (not raw_line.endswith("\n")) or not (line.startswith("{") and line.endswith("}"))
                if "token_count" not in line and "session_meta" not in line and "turn_context" not in line:
                    if looks_incomplete:
                        last_skipped_line = None
                        try:
                            json.loads(line)
                            valid_lines += 1
                            last_nonblank_malformed = False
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

                rec_type = obj.get("type")
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue

                if rec_type == "session_meta":
                    prev_last_sig = None
                    current_service_tier = None
                    current_speed = None
                    meta_id = str(payload.get("id") or "").strip()
                    if meta_id:
                        if has_seen_session_meta and meta_id != canonical_session_id:
                            # Distinct session identity in the same stream: reset cumulative counters cleanly
                            prev_totals = None
                            unreconciled_last = _zero_counters()
                            billable_seq = 0
                        canonical_session_id = meta_id
                        has_seen_session_meta = True
                    if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                        cwd = payload["cwd"].strip()
                    if isinstance(payload.get("model_provider"), str) and payload["model_provider"].strip():
                        provider = payload["model_provider"].strip().lower()
                    if isinstance(payload.get("service_tier"), str) and payload["service_tier"].strip():
                        current_service_tier = payload["service_tier"].strip()
                    if isinstance(payload.get("speed"), str) and payload["speed"].strip():
                        current_speed = payload["speed"].strip()
                elif rec_type == "turn_context":
                    turn_seq += 1
                    prev_last_sig = None  # New logical turn: never suppress identical counters across turns!
                    if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                        cwd = payload["cwd"].strip()
                    if isinstance(payload.get("model"), str) and payload["model"].strip():
                        model = payload["model"].strip()
                    if isinstance(payload.get("service_tier"), str) and payload["service_tier"].strip():
                        current_service_tier = payload["service_tier"].strip()
                    elif "service_tier" in payload and payload["service_tier"] is None:
                        current_service_tier = None
                    if isinstance(payload.get("speed"), str) and payload["speed"].strip():
                        current_speed = payload["speed"].strip()
                    elif "speed" in payload and payload["speed"] is None:
                        current_speed = None
                elif rec_type == "event_msg" and payload.get("type") == "token_count":
                    flags: list[str] = []
                    raw_ts_ms, naive_ts = parse_timestamp_ms_info(obj.get("timestamp"))
                    if naive_ts:
                        flags.append("naive_timestamp_utc")
                    ts_ms = raw_ts_ms
                    if ts_ms is None:
                        flags.append("missing_timestamp_fallback")
                        try:
                            ts_ms = int(path.stat().st_mtime * 1000)
                        except OSError:
                            ts_ms = int(time.time() * 1000)

                    rl = payload.get("rate_limits")
                    if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
                        if latest_rl is None or ts_ms >= latest_rl[1]:
                            latest_rl = (rl, ts_ms)

                    info = payload.get("info")
                    if not isinstance(info, dict):
                        continue

                    tot = info.get("total_token_usage")
                    last = info.get("last_token_usage")

                    if isinstance(tot, dict):
                        cur = _extract_codex_usage(tot)
                        if prev_totals is None:
                            d_in = max(0, cur["input"] - unreconciled_last["input"])
                            d_cached = max(0, cur["cached"] - unreconciled_last["cached"])
                            d_cwrite = max(0, cur["cache_write"] - unreconciled_last["cache_write"])
                            d_out = max(0, cur["output"] - unreconciled_last["output"])
                            d_reason = max(0, cur["reasoning"] - unreconciled_last["reasoning"])
                            unreconciled_last = _zero_counters()
                        elif cur == prev_totals:
                            continue  # Exact duplicate status snapshot across all 6 counters
                        elif (
                            cur["total"] < prev_totals["total"]
                            or cur["input"] < prev_totals["input"]
                            or cur["output"] < prev_totals["output"]
                        ):
                            # Cumulative counter reset (e.g. session compaction / new epoch)
                            flags.append("codex_counter_reset")
                            if isinstance(last, dict):
                                last_u = _extract_codex_usage(last)
                                use_last = last_u["total"] <= cur["total"] or cur["total"] == 0
                                src_u = last_u if use_last else cur
                            else:
                                src_u = cur
                            d_in = src_u["input"]
                            d_cached = src_u["cached"]
                            d_cwrite = src_u["cache_write"]
                            d_out = src_u["output"]
                            d_reason = src_u["reasoning"]
                            unreconciled_last = _zero_counters()
                        else:
                            d_in = max(0, cur["input"] - (prev_totals["input"] + unreconciled_last["input"]))
                            d_cached = max(0, cur["cached"] - (prev_totals["cached"] + unreconciled_last["cached"]))
                            d_cwrite = max(0, cur["cache_write"] - (prev_totals["cache_write"] + unreconciled_last["cache_write"]))
                            d_out = max(0, cur["output"] - (prev_totals["output"] + unreconciled_last["output"]))
                            d_reason = max(0, cur["reasoning"] - (prev_totals["reasoning"] + unreconciled_last["reasoning"]))
                            unreconciled_last = _zero_counters()
                        prev_totals = cur
                        prev_last_sig = None
                    elif isinstance(last, dict):
                        cur_last = _extract_codex_usage(last)
                        last_tuple = tuple(cur_last[k] for k in _COUNTER_KEYS)
                        # Only suppress exact duplicate status heartbeats within the SAME logical turn
                        # when an explicit record timestamp is present; never merge distinct turns or
                        # missing-timestamp records.
                        if raw_ts_ms is not None:
                            sig = (turn_seq, raw_ts_ms, last_tuple)
                            if prev_last_sig == sig:
                                continue
                            prev_last_sig = sig
                        else:
                            prev_last_sig = None
                        d_in = cur_last["input"]
                        d_cached = cur_last["cached"]
                        d_cwrite = cur_last["cache_write"]
                        d_out = cur_last["output"]
                        d_reason = cur_last["reasoning"]
                        for k in _COUNTER_KEYS:
                            unreconciled_last[k] += cur_last[k]
                    else:
                        continue

                    # In Codex telemetry, input_tokens includes cached_input_tokens,
                    # and output_tokens includes reasoning_output_tokens.
                    if d_cached + d_cwrite > d_in:
                        flags.append("codex_cached_exceeds_input")
                    fresh_in = max(0, d_in - d_cached - d_cwrite)
                    if d_reason > d_out:
                        billable_out = d_reason
                        flags.append("reasoning_exceeded_output")
                    else:
                        billable_out = d_out

                    if (fresh_in + d_cached + d_cwrite + billable_out) == 0:
                        continue

                    ev_service_tier = (
                        (str(payload.get("service_tier")).strip() if isinstance(payload.get("service_tier"), str) and payload.get("service_tier").strip() else None)
                        or (str(info.get("service_tier")).strip() if isinstance(info.get("service_tier"), str) and info.get("service_tier").strip() else None)
                        or (str(rl.get("service_tier")).strip() if isinstance(rl, dict) and isinstance(rl.get("service_tier"), str) and rl.get("service_tier").strip() else None)
                        or current_service_tier
                    )
                    ev_speed = (
                        (str(payload.get("speed")).strip() if isinstance(payload.get("speed"), str) and payload.get("speed").strip() else None)
                        or (str(info.get("speed")).strip() if isinstance(info.get("speed"), str) and info.get("speed").strip() else None)
                        or current_speed
                    )

                    cost_usd, cost_source = estimate_cost_usd(
                        model=model,
                        fresh_input=fresh_in,
                        cache_read=d_cached,
                        cache_write=d_cwrite,
                        output=billable_out,
                        reasoning=d_reason,
                        custom_pricing=custom_pricing,
                        service_tier=ev_service_tier,
                        speed=ev_speed,
                        ts_ms=ts_ms,
                    )
                    if cost_source == "unpriced":
                        flags.append("unpriced_model")

                    proj_key, proj_name = normalize_project(cwd)
                    resolved_provider = infer_provider_from_model(model, provider or "openai")
                    plan_type = rl.get("plan_type") if isinstance(rl, dict) else None
                    if cost_source == "free":
                        billing_mode = "api"
                    elif plan_type:
                        billing_mode = "plan"
                    elif resolved_provider == "openai":
                        billing_mode = "plan"
                        flags.append("billing_inferred")
                    else:
                        billing_mode = "api"

                    billable_seq += 1
                    events.append(
                        UsageEvent(
                            event_id=f"codex:{canonical_session_id}:t{billable_seq}",
                            agent="codex",
                            provider=resolved_provider,
                            model=model,
                            project_key=proj_key,
                            project_name=proj_name,
                            project_path=cwd,
                            session_id=canonical_session_id,
                            ts_ms=ts_ms,
                            input_tokens=fresh_in,
                            cache_read_tokens=d_cached,
                            cache_write_tokens=d_cwrite,
                            output_tokens=billable_out,
                            reasoning_tokens=d_reason,
                            cost_usd=cost_usd,
                            cost_source=cost_source,
                            billing_mode=billing_mode,
                            source_file=source_file,
                            request_id=f"{canonical_session_id}:t{billable_seq}",
                            source_id=f"{path.stem}:t{billable_seq}",
                            pricing_version=pricing_tag,
                            schema_version=SCHEMA_VERSION,
                            data_quality_flags=join_quality_flags(flags),
                            rank_score=billable_out + fresh_in + d_cached,
                        )
                    )
    except OSError:
        if raise_on_error:
            raise
        return [], None

    if last_skipped_line is not None:
        try:
            json.loads(last_skipped_line)
        except Exception:
            parse_errors += 1
            last_nonblank_malformed = True

    if raise_on_error and (last_nonblank_malformed or (parse_errors > 0 and valid_lines == 0)):
        raise OSError(f"incomplete_or_corrupt_jsonl: {path}")

    return events, latest_rl


def sync_codex(store: UsageStore, cfg: OpenBillConfig) -> dict[str, Any]:
    home = codex_home_dir()
    dirs: list[Path] = []
    scan_complete = True
    for cand in (home / "sessions", home / "archived_sessions"):
        st = safe_path_status(cand)
        if st == "dir":
            dirs.append(cand)
        elif st == "error":
            scan_complete = False
    if not dirs:
        return {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": scan_complete}

    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(cfg.custom_pricing)}"
    indexed = store.get_indexed_files_meta("codex")
    active: set[str] = set()
    to_commit: list[dict[str, Any]] = []
    rate_limits: list[tuple[dict[str, Any], int]] = []
    read_errors = 0
    now_ms = int(time.time() * 1000)

    for root in dirs:
        paths, ok = safe_walk_suffix(root, ".jsonl")
        if not ok:
            scan_complete = False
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
                evts, rl = parse_codex_file(path, cfg.custom_pricing, raise_on_error=True)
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
            if rl is not None:
                rate_limits.append(rl)

    authoritative = scan_complete and read_errors == 0
    total_events, _ = store.replace_files_batch(
        "codex", to_commit, active_files=active if authoritative else None
    )
    for rl_dict, rl_ts in rate_limits:
        limit_id = str(rl_dict.get("limit_id") or "codex")
        store.upsert_local_rate_limit(
            key=f"codex:{limit_id}",
            agent="codex",
            provider="openai",
            payload_json=json.dumps(rl_dict),
            observed_ms=rl_ts,
        )
    return {
        "files_scanned": len(active),
        "files_updated": len(to_commit),
        "events": total_events,
        "scanComplete": authoritative,
    }
