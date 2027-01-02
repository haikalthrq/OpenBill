"""OpenCode local SQLite parser (~/.local/share/opencode/opencode.db)."""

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
    extract_reasoning_effort,
    sanitize_event_diagnostics,
)
from openbill.pricing import PRICING_VERSION, custom_pricing_fingerprint, estimate_cost_usd
from openbill.project_norm import normalize_project
from openbill.schema import sqlite_ro_uri
from openbill.storage import UsageStore


# Causal fork-clone threshold: OpenCode copies ancestor message JSON verbatim into forked sessions,
# leaving `data.time.created` strictly before `session.time_created` (typically by seconds to days).
_FORK_CLONE_TOLERANCE_MS = 1000

# Providers that are unambiguously API/BYOK billed even when model pricing is missing/unknown
_OPENCODE_API_PROVIDERS = frozenset(
    {
        "openrouter",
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
        "opencode",
        "openai-compatible",
        "anthropic",
    }
)
_OPENCODE_PLAN_PROVIDERS = frozenset(
    {
        "openai-codex",
        "github-copilot",
        "anthropic-oauth",
        "google-antigravity",
    }
)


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
    *,
    raise_on_error: bool = False,
) -> list[UsageEvent]:
    """Parse OpenCode SQLite messages with disjoint reasoning normalization & causal fork-clone filtering."""
    source_file = str(db_path)
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(custom_pricing)}"
    try:
        con = sqlite3.connect(sqlite_ro_uri(db_path), uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        if raise_on_error:
            raise
        return []

    try:
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "message" in tables:
            msg_table = "message"
            sess_table = "session" if "session" in tables else None
        elif "session_message" in tables:
            msg_table = "session_message"
            sess_table = "session_v2" if "session_v2" in tables else ("session" if "session" in tables else None)
        else:
            return []

        has_project = "project" in tables
        sess_cols = (
            {r[1] for r in con.execute(f"PRAGMA table_info({sess_table})").fetchall()}
            if sess_table
            else set()
        )
        sess_created_sel = "s.time_created AS sess_created" if "time_created" in sess_cols else "NULL AS sess_created"
        proj_id_sel = "s.project_id AS proj_id" if "project_id" in sess_cols else "NULL AS proj_id"
        sess_dir_sel = "s.directory AS sess_dir" if "directory" in sess_cols else "NULL AS sess_dir"
        if "parent_id" in sess_cols:
            sess_parent_sel = "s.parent_id AS sess_parent_id"
        elif "parentID" in sess_cols:
            sess_parent_sel = "s.parentID AS sess_parent_id"
        else:
            sess_parent_sel = "NULL AS sess_parent_id"
        sess_join = f"LEFT JOIN {sess_table} s ON s.id = m.session_id" if sess_table else ""
        if has_project and "project_id" in sess_cols:
            proj_join = "LEFT JOIN project p ON p.id = s.project_id"
            proj_sel = "p.worktree AS proj_worktree, p.name AS proj_name"
        else:
            proj_join = ""
            proj_sel = "NULL AS proj_worktree, NULL AS proj_name"

        rows = con.execute(
            f"""
            SELECT m.id AS msg_id,
                   m.session_id AS session_id,
                   m.time_created AS msg_created,
                   m.data AS msg_data,
                   {sess_created_sel},
                   {proj_id_sel},
                   {sess_dir_sel},
                   {sess_parent_sel},
                   {proj_sel}
            FROM {msg_table} m
            {sess_join}
            {proj_join}
            WHERE m.data LIKE '%"tokens"%'
            """
        ).fetchall()
    except sqlite3.Error:
        if raise_on_error:
            raise
        return []
    finally:
        con.close()

    parsed_rows: list[dict[str, Any]] = []
    original_counts: dict[tuple[Any, ...], int] = {}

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

        # Verified empirically against OpenCode SQLite + reported Google costs:
        # `tokens.input` is fresh non-cached input, and `tokens.output` & `tokens.reasoning` are DISJOINT
        # (`tokens.total == input + output + reasoning + cache.read + cache.write`).
        fresh_in = safe_int(tok.get("input"))
        raw_out = safe_int(tok.get("output"))
        reasoning = safe_int(tok.get("reasoning"))
        raw_total = safe_int(tok.get("total"))
        cache = tok.get("cache") if isinstance(tok.get("cache"), dict) else {}
        cache_read = safe_int(cache.get("read"))
        cache_write = safe_int(cache.get("write"))

        flags: list[str] = []
        if not isinstance(tok.get("cache"), dict) or cache.get("read") is None:
            flags.append(FLAG_CACHE_READ_UNREPORTED)
        if not isinstance(tok.get("cache"), dict) or cache.get("write") is None:
            flags.append(FLAG_CACHE_WRITE_UNREPORTED)
        if tok.get("reasoning") is None:
            flags.append(FLAG_REASONING_UNREPORTED)
        if reasoning > 0:
            out_tok = raw_out + reasoning
            flags.append("reasoning_disjoint_normalized")
            if out_tok > _MAX_LOCAL_INT:
                out_tok = _MAX_LOCAL_INT
                flags.append("token_count_clamped")
        else:
            out_tok = raw_out
        expected_total = fresh_in + cache_read + cache_write + out_tok
        if raw_total > 0 and raw_total != expected_total:
            flags.append("opencode_total_mismatch")

        if (fresh_in + cache_read + cache_write + out_tok) == 0:
            continue

        model = str(d.get("modelID") or "unknown").strip()
        provider_raw = str(d.get("providerID") or "").strip().lower()
        provider = provider_raw or infer_provider_from_model(model, "opencode")

        t_obj = d.get("time") if isinstance(d.get("time"), dict) else {}
        data_created_ms, naive_data_ts = parse_timestamp_ms_info(t_obj.get("created"))
        msg_created_ms, naive_msg_ts = parse_timestamp_ms_info(r["msg_created"])
        sess_created_ms, _ = parse_timestamp_ms_info(r["sess_created"])

        ts_ms = data_created_ms or msg_created_ms
        if (data_created_ms is not None and naive_data_ts) or (data_created_ms is None and naive_msg_ts):
            flags.append("naive_timestamp_utc")
        if ts_ms is None:
            flags.append("missing_timestamp_fallback")
            ts_ms = int(time.time() * 1000)

        reported_cost = safe_cost_usd(d.get("cost"))

        path_obj = d.get("path") if isinstance(d.get("path"), dict) else {}
        raw_path = (
            (path_obj.get("root") if isinstance(path_obj.get("root"), str) else "")
            or (path_obj.get("cwd") if isinstance(path_obj.get("cwd"), str) else "")
            or (r["proj_worktree"] or "")
            or (r["sess_dir"] or "")
        )
        proj_key, proj_name = normalize_project(raw_path, fallback_label=r["proj_name"] or None)
        raw_proj_id = str(r["proj_id"] or "").strip()

        # Causal fork-clone identification: cloned messages were created BEFORE the forked session existed.
        # Scope clone keys to project identity so unrelated projects with identical stats never collide.
        is_fork_clone = bool(
            sess_created_ms is not None
            and data_created_ms is not None
            and sess_created_ms > data_created_ms + _FORK_CLONE_TOLERANCE_MS
        )
        clone_key = (
            raw_proj_id,
            proj_key,
            data_created_ms,
            provider,
            model,
            fresh_in,
            cache_read,
            cache_write,
            raw_out,
            reasoning,
            round(reported_cost, 8) if reported_cost is not None else None,
        )
        if not is_fork_clone:
            original_counts[clone_key] = original_counts.get(clone_key, 0) + 1

        parsed_rows.append(
            {
                "row": r,
                "d": d,
                "fresh_in": fresh_in,
                "cache_read": cache_read,
                "cache_write": cache_write,
                "out_tok": out_tok,
                "reasoning": reasoning,
                "model": model,
                "provider": provider,
                "provider_raw": provider_raw,
                "proj_key": proj_key,
                "proj_name": proj_name,
                "raw_path": raw_path,
                "ts_ms": ts_ms,
                "sess_created_ms": sess_created_ms or 0,
                "reported_cost": reported_cost,
                "is_fork_clone": is_fork_clone,
                "clone_key": clone_key,
                "flags": flags,
            }
        )

    # Keep ALL non-cloned rows unconditionally (preserving distinct identical-stat requests!).
    # For fork clones, preserve per-session occurrence multiplicity: if a deleted original session had
    # 2 identical-stat messages copied into an orphaned fork, BOTH occurrences `(ck, 0)` and `(ck, 1)`
    # are preserved, while clones already covered by `original_counts[ck]` are skipped.
    selected: list[dict[str, Any]] = []
    clones_by_session: dict[str, list[dict[str, Any]]] = {}
    for item in parsed_rows:
        if not item["is_fork_clone"]:
            selected.append(item)
        else:
            sid = str(item["row"]["session_id"] or "")
            clones_by_session.setdefault(sid, []).append(item)

    orphan_winners: dict[tuple[Any, int], dict[str, Any]] = {}
    for sid, sess_clones in clones_by_session.items():
        sess_clones.sort(key=lambda it: (it["ts_ms"], str(it["row"]["msg_id"])))
        seen_in_sess: dict[tuple[Any, ...], int] = {}
        for item in sess_clones:
            ck = item["clone_key"]
            occ_idx = seen_in_sess.get(ck, 0)
            seen_in_sess[ck] = occ_idx + 1
            if occ_idx < original_counts.get(ck, 0):
                continue  # Covered by an existing original message
            slot = (ck, occ_idx)
            prev = orphan_winners.get(slot)
            cur_order = (item["sess_created_ms"], sid, str(item["row"]["msg_id"]))
            if prev is None:
                orphan_winners[slot] = item
            else:
                prev_order = (prev["sess_created_ms"], str(prev["row"]["session_id"] or ""), str(prev["row"]["msg_id"]))
                if cur_order < prev_order:
                    orphan_winners[slot] = item

    for orphan in orphan_winners.values():
        orphan["flags"].append("fork_orphan_preserved")
        selected.append(orphan)

    events: list[UsageEvent] = []
    for item in selected:
        r = item["row"]
        d = item["d"]
        flags = list(item["flags"])
        cost_usd, cost_source = estimate_cost_usd(
            model=item["model"],
            fresh_input=item["fresh_in"],
            cache_read=item["cache_read"],
            cache_write=item["cache_write"],
            output=item["out_tok"],
            reasoning=item["reasoning"],
            reported_cost_usd=item["reported_cost"],
            custom_pricing=custom_pricing,
            ts_ms=item["ts_ms"],
        )
        if cost_source == "unpriced":
            flags.append("unpriced_model")

        proj_key = item["proj_key"]
        proj_name = item["proj_name"]
        raw_path = item["raw_path"]
        prov = item["provider_raw"] or item["provider"]
        # Determine billing mode strictly from provider/harness semantics (INDEPENDENT of cost_source!)
        if item["reported_cost"] is not None:
            billing_mode = "api"
        elif prov in _OPENCODE_PLAN_PROVIDERS:
            billing_mode = "plan"
        elif prov in _OPENCODE_API_PROVIDERS:
            billing_mode = "api"
        elif prov == "openai":
            # OpenCode ChatGPT/Codex OAuth logs providerID='openai' with cost=0
            billing_mode = "plan"
            flags.append("billing_inferred")
        else:
            billing_mode = "unknown"
            flags.append("billing_unknown")
        msg_id = str(r["msg_id"])
        sess_id = str(r["session_id"] or "")

        finish = d.get("finish")
        finish_l = str(finish).strip().lower() if isinstance(finish, str) else ""
        sess_parent_id = r["sess_parent_id"]
        has_parent = bool(sess_parent_id.strip() if isinstance(sess_parent_id, str) else sess_parent_id)
        raw_err = d.get("error")
        is_error = bool(raw_err) or finish_l in ("error", "aborted")
        error_category = (
            classify_error_category(raw_err)
            if raw_err
            else (classify_error_category(finish_l) if finish_l in ("error", "aborted") else None)
        )
        diagnostics = sanitize_event_diagnostics(
            {
                "stop_reason": finish,
                "has_parent": has_parent,
                "is_sidechain": has_parent,
                "agent_role": d.get("agent"),
                "agent_mode": d.get("mode"),
                "is_error": is_error,
                "error_category": error_category,
            }
        )

        events.append(
            UsageEvent(
                event_id=f"opencode:{msg_id}",
                agent="opencode",
                provider=item["provider"],
                model=item["model"],
                project_key=proj_key,
                project_name=proj_name,
                project_path=raw_path,
                session_id=sess_id,
                ts_ms=item["ts_ms"],
                input_tokens=item["fresh_in"],
                cache_read_tokens=item["cache_read"],
                cache_write_tokens=item["cache_write"],
                output_tokens=item["out_tok"],
                reasoning_tokens=item["reasoning"],
                cost_usd=cost_usd,
                cost_source=cost_source,
                billing_mode=billing_mode,
                source_file=source_file,
                request_id=msg_id,
                source_id=f"{sess_id}:{msg_id}",
                reasoning_effort=extract_reasoning_effort(d, "variant", "reasoningEffort", "effort"),
                pricing_version=pricing_tag,
                schema_version=SCHEMA_VERSION,
                data_quality_flags=join_quality_flags(flags),
                rank_score=item["out_tok"],
                diagnostics=diagnostics,
            )
        )
    return events


def sync_opencode(store: UsageStore, cfg: OpenBillConfig) -> dict[str, Any]:
    db_path = opencode_db_path()
    db_status = safe_path_status(db_path)
    if db_status == "missing":
        return {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": True}
    if db_status != "file":
        return {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": False}

    sf = str(db_path)
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(cfg.custom_pricing)}"
    indexed = store.get_indexed_files_meta("opencode")
    try:
        mtime_ns, size_bytes = _db_signature(db_path)
    except OSError:
        return {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": False}

    prev = indexed.get(sf)
    if (
        prev is not None
        and prev["mtime_ns"] == mtime_ns
        and prev["size_bytes"] == size_bytes
        and prev["schema_version"] == SCHEMA_VERSION
        and prev["pricing_version"] == pricing_tag
    ):
        return {"files_scanned": 1, "files_updated": 0, "events": 0, "scanComplete": True}

    try:
        evts = parse_opencode_db(db_path, cfg.custom_pricing, raise_on_error=True)
    except sqlite3.Error:
        return {"files_scanned": 1, "files_updated": 0, "events": 0, "scanComplete": False}

    count = store.replace_file_events(
        "opencode",
        sf,
        mtime_ns,
        size_bytes,
        int(time.time() * 1000),
        evts,
        schema_version=SCHEMA_VERSION,
        pricing_version=pricing_tag,
    )
    return {"files_scanned": 1, "files_updated": 1, "events": count, "scanComplete": True}
