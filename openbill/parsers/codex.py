"""OpenAI Codex local JSONL parser (~/.codex/sessions/**/*.jsonl)."""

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


def codex_home_dir() -> Path:
    env_home = os.environ.get("CODEX_HOME")
    return Path(env_home).expanduser() if env_home else (Path.home() / ".codex")


def parse_codex_file(
    path: Path,
    custom_pricing: dict[str, dict[str, float]] | None = None,
) -> tuple[list[UsageEvent], tuple[dict[str, Any], int] | None]:
    """Parse one Codex session rollout JSONL file.

    Returns (usage_events, latest_rate_limit_tuple) where latest_rate_limit_tuple is (rate_limits_dict, ts_ms).
    Uses cumulative `total_token_usage` deltas to eliminate duplicate heartbeat `token_count` events.
    """
    session_id = path.stem
    source_file = str(path)
    cwd = ""
    model = "codex"
    provider = "openai"

    prev_totals: dict[str, int] | None = None
    latest_rl: tuple[dict[str, Any], int] | None = None
    events: list[UsageEvent] = []

    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for idx, line in enumerate(fh):
                if not line or ("token_count" not in line and "session_meta" not in line and "turn_context" not in line):
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue

                rec_type = obj.get("type")
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue

                if rec_type == "session_meta":
                    if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                        cwd = payload["cwd"].strip()
                    if isinstance(payload.get("model_provider"), str) and payload["model_provider"].strip():
                        provider = payload["model_provider"].strip().lower()
                elif rec_type == "turn_context":
                    if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                        cwd = payload["cwd"].strip()
                    if isinstance(payload.get("model"), str) and payload["model"].strip():
                        model = payload["model"].strip()
                elif rec_type == "event_msg" and payload.get("type") == "token_count":
                    ts_ms = parse_timestamp_ms(obj.get("timestamp"))
                    if ts_ms is None:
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
                        cur = {
                            "input": safe_int(tot.get("input_tokens")),
                            "cached": safe_int(tot.get("cached_input_tokens")),
                            "cache_write": safe_int(tot.get("cache_write_input_tokens")),
                            "output": safe_int(tot.get("output_tokens")),
                            "reasoning": safe_int(tot.get("reasoning_output_tokens")),
                            "total": safe_int(tot.get("total_tokens")),
                        }
                        if prev_totals is None:
                            d_in = cur["input"]
                            d_cached = cur["cached"]
                            d_cwrite = cur["cache_write"]
                            d_out = cur["output"]
                            d_reason = cur["reasoning"]
                        else:
                            if cur["total"] <= prev_totals["total"] and cur["input"] <= prev_totals["input"] and cur["output"] <= prev_totals["output"]:
                                continue  # Duplicate status snapshot, no new token consumption
                            d_in = max(0, cur["input"] - prev_totals["input"])
                            d_cached = max(0, cur["cached"] - prev_totals["cached"])
                            d_cwrite = max(0, cur["cache_write"] - prev_totals["cache_write"])
                            d_out = max(0, cur["output"] - prev_totals["output"])
                            d_reason = max(0, cur["reasoning"] - prev_totals["reasoning"])
                        prev_totals = cur
                    elif isinstance(last, dict):
                        d_in = safe_int(last.get("input_tokens"))
                        d_cached = safe_int(last.get("cached_input_tokens"))
                        d_cwrite = safe_int(last.get("cache_write_input_tokens"))
                        d_out = safe_int(last.get("output_tokens"))
                        d_reason = safe_int(last.get("reasoning_output_tokens"))
                    else:
                        continue

                    # In Codex telemetry, input_tokens includes cached_input_tokens.
                    fresh_in = max(0, d_in - d_cached - d_cwrite)
                    if (fresh_in + d_cached + d_cwrite + d_out) == 0:
                        continue

                    cost_usd, cost_source = estimate_cost_usd(
                        model=model,
                        fresh_input=fresh_in,
                        cache_read=d_cached,
                        cache_write=d_cwrite,
                        output=d_out,
                        reasoning=d_reason,
                        custom_pricing=custom_pricing,
                    )

                    proj_key, proj_name = normalize_project(cwd)
                    resolved_provider = infer_provider_from_model(model, provider or "openai")
                    plan_type = rl.get("plan_type") if isinstance(rl, dict) else None
                    billing_mode = "plan" if (plan_type or resolved_provider == "openai") else "api"

                    events.append(
                        UsageEvent(
                            event_id=f"codex:{session_id}:{idx}",
                            agent="codex",
                            provider=resolved_provider,
                            model=model,
                            project_key=proj_key,
                            project_name=proj_name,
                            project_path=cwd,
                            session_id=session_id,
                            ts_ms=ts_ms,
                            input_tokens=fresh_in,
                            cache_read_tokens=d_cached,
                            cache_write_tokens=d_cwrite,
                            output_tokens=d_out,
                            reasoning_tokens=d_reason,
                            cost_usd=cost_usd,
                            cost_source=cost_source,
                            billing_mode=billing_mode,
                            source_file=source_file,
                        )
                    )
    except OSError:
        return [], None

    return events, latest_rl


def sync_codex(store: UsageStore, cfg: OpenBillConfig) -> dict[str, int]:
    home = codex_home_dir()
    dirs = [d for d in (home / "sessions", home / "archived_sessions") if d.exists()]
    if not dirs:
        return {"files_scanned": 0, "files_updated": 0, "events": 0}

    indexed = store.get_indexed_files("codex")
    active: set[str] = set()
    updated = 0
    total_events = 0
    now_ms = int(time.time() * 1000)

    for root in dirs:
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
            evts, rl = parse_codex_file(path, cfg.custom_pricing)
            total_events += store.replace_file_events("codex", sf, st.st_mtime_ns, st.st_size, now_ms, evts)
            if rl is not None:
                rl_dict, rl_ts = rl
                limit_id = str(rl_dict.get("limit_id") or "codex")
                store.upsert_local_rate_limit(
                    key=f"codex:{limit_id}",
                    agent="codex",
                    provider="openai",
                    payload_json=json.dumps(rl_dict),
                    observed_ms=rl_ts,
                )
            updated += 1

    store.prune_missing_files("codex", active)
    return {"files_scanned": len(active), "files_updated": updated, "events": total_events}
