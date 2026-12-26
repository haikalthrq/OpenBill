"""Antigravity (`agy`) local transcript parser (~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl)."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from openbill.config import OpenBillConfig
from openbill.parsers.base import UsageEvent, infer_provider_from_model, parse_timestamp_ms, safe_int
from openbill.pricing import estimate_cost_usd
from openbill.project_norm import infer_project_from_paths
from openbill.storage import UsageStore


_PATH_KEYS = ("Path", "path", "TargetFile", "SearchPath", "DirectoryPath", "AbsolutePath", "Cwd", "cwd", "file_path", "dir_path")
_QUOTED_PATH_RE = re.compile(r'["\']([A-Za-z]:[\\/][^"\'\r\n]+|/(?:mnt/[A-Za-z]|home|root|srv|opt|var/www|Users)/[^"\'\r\n]+)["\']')
_WORKSPACE_HINT_RE = re.compile(r"(?:Command Working Directory|Active Workspaces):\s*\n?-?\s*([A-Za-z]:[\\/][^\r\n]+|/[^\s\r\n]+)")


def antigravity_brain_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_dir = os.environ.get("ANTIGRAVITY_BRAIN_DIR")
    if env_dir:
        p = Path(env_dir).expanduser()
        if p.exists():
            dirs.append(p)
    home = Path.home()
    for candidate in (
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-cli" / "brain",
    ):
        if candidate.exists() and candidate not in dirs:
            dirs.append(candidate)
    return dirs


def _collect_paths_from_obj(obj: Any, out: list[str], budget: int = 24) -> None:
    if len(out) >= budget:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in _PATH_KEYS and isinstance(v, str) and v.strip():
                out.append(v.strip())
                if len(out) >= budget:
                    return
            elif isinstance(v, (dict, list)):
                _collect_paths_from_obj(v, out, budget)
            elif k == "CommandLine" and isinstance(v, str):
                for m in _QUOTED_PATH_RE.findall(v):
                    out.append(m)
                    if len(out) >= budget:
                        return
    elif isinstance(obj, list):
        for item in obj:
            _collect_paths_from_obj(item, out, budget)
            if len(out) >= budget:
                return


def parse_antigravity_transcript(
    path: Path,
    known_roots: list[str] | None = None,
    custom_pricing: dict[str, dict[str, float]] | None = None,
) -> list[UsageEvent]:
    """Parse one Antigravity transcript.jsonl into UsageEvents with inferred project attribution."""
    # Path layout: .../brain/<conversation_id>/.system_generated/logs/transcript.jsonl
    try:
        session_id = path.parents[2].name
    except IndexError:
        session_id = path.parent.name
    source_file = str(path)

    raw_turns: list[tuple[int, dict[str, Any]]] = []
    candidate_paths: list[str] = []

    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for idx, line in enumerate(fh):
                if not line or line == "\n":
                    continue
                need_paths = len(candidate_paths) < 16 and idx < 45
                has_tokens = '"input_tokens"' in line or '"output_tokens"' in line or '"cache_read_tokens"' in line
                if not need_paths and not has_tokens:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue

                # Gather workspace hints from early turns/tool calls (max 16 paths per conversation)
                if need_paths:
                    tc = obj.get("tool_calls")
                    if isinstance(tc, list):
                        _collect_paths_from_obj(tc, candidate_paths, 16)
                    content = obj.get("content")
                    if isinstance(content, str) and idx < 15:
                        for m in _WORKSPACE_HINT_RE.findall(content):
                            candidate_paths.append(m.strip())
                        for m in _QUOTED_PATH_RE.findall(content[:2000]):
                            candidate_paths.append(m.strip())

                if not has_tokens:
                    continue
                in_tok = safe_int(obj.get("input_tokens"))
                cache_read = safe_int(obj.get("cache_read_tokens"))
                out_tok = safe_int(obj.get("output_tokens"))
                if (in_tok + cache_read + out_tok) > 0:
                    raw_turns.append((idx, obj))
    except OSError:
        return []

    if not raw_turns:
        return []

    proj_key, proj_name = infer_project_from_paths(candidate_paths, known_roots)
    proj_path = candidate_paths[0] if candidate_paths else ""

    events: list[UsageEvent] = []
    for idx, obj in raw_turns:
        model = str(obj.get("model") or "antigravity").strip()
        if model.startswith("MODEL_PLACEHOLDER"):
            model = "gemini-antigravity"
        # Verified empirically: Antigravity input_tokens is fresh non-cached input.
        fresh_in = safe_int(obj.get("input_tokens"))
        cache_read = safe_int(obj.get("cache_read_tokens"))
        out_tok = safe_int(obj.get("output_tokens"))
        ts_ms = parse_timestamp_ms(obj.get("created_at"))
        if ts_ms is None:
            try:
                ts_ms = int(path.stat().st_mtime * 1000)
            except OSError:
                ts_ms = int(time.time() * 1000)

        cost_usd, cost_source = estimate_cost_usd(
            model=model,
            fresh_input=fresh_in,
            cache_read=cache_read,
            cache_write=0,
            output=out_tok,
            custom_pricing=custom_pricing,
        )
        provider = infer_provider_from_model(model, "google")
        step_id = obj.get("step_index", idx)

        events.append(
            UsageEvent(
                event_id=f"agy:{session_id}:{step_id}:{idx}",
                agent="agy",
                provider=provider,
                model=model,
                project_key=proj_key,
                project_name=proj_name,
                project_path=proj_path,
                session_id=session_id,
                ts_ms=ts_ms,
                input_tokens=fresh_in,
                cache_read_tokens=cache_read,
                cache_write_tokens=0,
                output_tokens=out_tok,
                reasoning_tokens=0,
                cost_usd=cost_usd,
                cost_source=cost_source,
                billing_mode="plan",
                source_file=source_file,
            )
        )
    return events


def sync_antigravity(store: UsageStore, cfg: OpenBillConfig) -> dict[str, int]:
    roots = antigravity_brain_dirs()
    if not roots:
        return {"files_scanned": 0, "files_updated": 0, "events": 0}

    indexed = store.get_indexed_files("agy")
    active: set[str] = set()
    updated = 0
    total_events = 0
    now_ms = int(time.time() * 1000)

    for root in roots:
        for path in root.glob("*/.system_generated/logs/transcript.jsonl"):
            sf = str(path)
            active.add(sf)
            try:
                st = path.stat()
            except OSError:
                continue
            prev = indexed.get(sf)
            if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                continue
            evts = parse_antigravity_transcript(path, cfg.projects_roots, cfg.custom_pricing)
            total_events += store.replace_file_events("agy", sf, st.st_mtime_ns, st.st_size, now_ms, evts)
            updated += 1

    store.prune_missing_files("agy", active)
    return {"files_scanned": len(active), "files_updated": updated, "events": total_events}
