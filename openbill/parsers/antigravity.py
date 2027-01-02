"""Antigravity (`agy`) local transcript parser (~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl).

Also discovers isolated profiles (`~/.agy-profiles/<name>`), indexed under the `agy:<name>` agent key.
Only transcripts are read from a profile here; credentials and auth state are never touched.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from openbill.capabilities import (
    FLAG_CACHE_READ_UNREPORTED,
    FLAG_CACHE_WRITE_UNAVAILABLE,
    FLAG_REASONING_UNAVAILABLE,
)
from openbill.config import AGENT_LABELS, OpenBillConfig
from openbill.parsers.base import (
    SCHEMA_VERSION,
    UsageEvent,
    classify_error_category,
    infer_provider_from_model,
    join_quality_flags,
    parse_timestamp_ms_info,
    safe_int,
    safe_list_antigravity_transcripts,
    safe_path_status,
    normalize_reasoning_effort,
    sanitize_event_diagnostics,
)
from openbill.pricing import PRICING_VERSION, custom_pricing_fingerprint, estimate_cost_usd
from openbill.project_norm import infer_project_from_paths
from openbill.storage import UsageStore


_PATH_KEYS = ("Path", "path", "TargetFile", "SearchPath", "DirectoryPath", "AbsolutePath", "Cwd", "cwd", "file_path", "dir_path")
_QUOTED_PATH_RE = re.compile(r'["\']([A-Za-z]:[\\/][^"\'\r\n]+|/(?:mnt/[A-Za-z]|home|root|srv|opt|var/www|Users)/[^"\'\r\n]+)["\']')
_WORKSPACE_HINT_RE = re.compile(r"(?:Command Working Directory|Active Workspaces):\s*\n?-?\s*([A-Za-z]:[\\/][^\r\n]+|/[^\s\r\n]+)")


_PROFILE_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,31}")
_PROFILE_PREFIX = "agy:"
_CODEX_PROFILE_PREFIX = "codex:"
_OPEN_AT = os.open in os.supports_dir_fd


def agy_profile_agent_id(name: str) -> str:
    return f"{_PROFILE_PREFIX}{name.lower()}"


def agy_profile_name(agent: str) -> str | None:
    """Return `<name>` for a well-formed `agy:<name>` agent key, else None."""
    if not isinstance(agent, str) or not agent.startswith(_PROFILE_PREFIX):
        return None
    name = agent[len(_PROFILE_PREFIX):]
    return name if _PROFILE_NAME_RE.fullmatch(name) else None


def is_agy_profile_agent(agent: str) -> bool:
    return agy_profile_name(agent) is not None


def _split_profile_agent(agent: str) -> tuple[str, str] | None:
    """`(base agent, name)` for a well-formed `agy:<name>` or `codex:<name>` key, else None."""
    if not isinstance(agent, str):
        return None
    for prefix in (_PROFILE_PREFIX, _CODEX_PROFILE_PREFIX):
        name = agent[len(prefix):]
        if agent.startswith(prefix) and _PROFILE_NAME_RE.fullmatch(name):
            return prefix[:-1], name
    return None


def is_profile_agent(agent: str) -> bool:
    return _split_profile_agent(agent) is not None


def format_agent_label(agent: str) -> str:
    parts = _split_profile_agent(agent)
    if parts:
        return f"{AGENT_LABELS[parts[0]]} ({parts[1]})"
    return AGENT_LABELS.get(agent, agent)


def _resolves_inside_checked(path: Path, parent: Path) -> str:
    """Return 'inside', 'outside', or 'error' without hiding resolve()/stat() OSErrors."""
    st = safe_path_status(path)
    if st == "error":
        return "error"
    if st != "dir":
        return "outside"
    try:
        resolved_parent = parent.resolve()
        resolved_path = path.resolve()
    except (OSError, RuntimeError):
        return "error"
    return "inside" if resolved_parent in resolved_path.parents else "outside"


def _resolves_inside(path: Path, parent: Path) -> bool:
    """True when `path` is a directory that stays within `parent` after following symlinks."""
    return _resolves_inside_checked(path, parent) == "inside"


def is_contained_checked(path: Path, root: Path) -> str:
    """Return 'inside', 'outside', or 'error' when checking symlink-resolved containment."""
    try:
        return "inside" if path.resolve().is_relative_to(root.resolve()) else "outside"
    except (OSError, RuntimeError):
        return "error"


def is_contained(path: Path, root: Path) -> bool:
    """True when `path` (existing or not) stays inside `root` after following every symlink."""
    return is_contained_checked(path, root) == "inside"


def open_profile_file(path: Path, profile_home: Path, *, binary: bool = False) -> TextIO | BinaryIO:
    """Open a profile file for reading; raise OSError if it is a symlink, hard link, or leaves the profile."""
    try:
        root = profile_home.parent.resolve()
        home = profile_home.resolve()
        if path.is_symlink():
            raise OSError(f"symlinked profile file: {path}")
        real = path.resolve()
    except RuntimeError as exc:
        raise OSError(str(exc)) from exc
    if root not in home.parents or not real.is_relative_to(home):
        raise OSError(f"file leaves the profile: {path}")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if _OPEN_AT:
        parts = real.relative_to(root).parts
        fd = os.open(root, os.O_RDONLY)
        try:
            for i, part in enumerate(parts):
                child = os.open(part, flags | (os.O_DIRECTORY if i < len(parts) - 1 else 0), dir_fd=fd)
                os.close(fd)
                fd = child
        except OSError:
            os.close(fd)
            raise
    else:
        fd = os.open(real, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(f"not a regular file: {path}")
        if opened.st_nlink > 1:  # may be another name for `auth.json`
            raise OSError(f"hard-linked profile file: {path}")
        if not _OPEN_AT:
            now = path.resolve()
            if not now.is_relative_to(home) or not os.path.samestat(opened, now.stat()):
                raise OSError(f"file changed while opening: {path}")
        return os.fdopen(fd, "rb") if binary else os.fdopen(fd, "r", encoding="utf-8", errors="replace")
    except BaseException:
        os.close(fd)
        raise


def discover_agy_profiles_checked(cfg: OpenBillConfig) -> tuple[list[tuple[str, Path]], bool]:
    """Return `(sorted_profiles, discovery_complete)` so permission errors never look like removed profiles."""
    if not cfg.agy_profiles_enabled:
        return [], True
    try:
        root = Path(cfg.agy_profiles_dir).expanduser() if cfg.agy_profiles_dir else Path.home() / ".agy-profiles"
    except RuntimeError:
        return [], False
    return discover_agy_profiles_in_checked(root)


def discover_agy_profiles(cfg: OpenBillConfig) -> list[tuple[str, Path]]:
    """Return sorted `(profile_name, profile_home)` pairs for isolated Antigravity profiles."""
    profiles, _ = discover_agy_profiles_checked(cfg)
    return profiles


def discover_agy_profiles_in_checked(root: Path) -> tuple[list[tuple[str, Path]], bool]:
    """Error-aware profile discovery within one profiles root."""
    root_st = safe_path_status(root)
    if root_st == "missing":
        return [], True
    if root_st != "dir":
        return [], False

    complete = True
    try:
        with os.scandir(root) as it:
            raw_entries = list(it)
    except OSError:
        return [], False

    sortable: list[tuple[bool, str, str, Path]] = []
    for de in raw_entries:
        p = Path(de.path)
        try:
            is_sym = de.is_symlink()
        except OSError:
            complete = False
            continue
        sortable.append((is_sym, de.name.lower(), de.name, p))
    sortable.sort(key=lambda item: (item[0], item[1], item[2]))

    found: list[tuple[str, Path]] = []
    seen_names: set[str] = set()
    seen_homes: set[Path] = set()
    for _, _, name, entry in sortable:
        if not _PROFILE_NAME_RE.fullmatch(name) or name.lower() == "agy" or name.lower() in seen_names:
            continue
        entry_in = _resolves_inside_checked(entry, root)
        if entry_in == "error":
            complete = False
            continue
        if entry_in != "inside":
            continue
        has_gemini_dir = False
        for sub in ("antigravity-cli", "antigravity"):
            sub_p = entry / ".gemini" / sub
            sub_in = _resolves_inside_checked(sub_p, entry)
            if sub_in == "error":
                complete = False
            elif sub_in == "inside":
                has_gemini_dir = True
        if not has_gemini_dir:
            continue
        try:
            real = entry.resolve()
        except OSError:
            complete = False
            continue
        if real in seen_homes:
            continue
        seen_names.add(name.lower())
        seen_homes.add(real)
        found.append((name, entry))
    return sorted(found, key=lambda item: item[0].lower()), complete


def discover_agy_profiles_in(root: Path) -> list[tuple[str, Path]]:
    """Discovery within one profiles root."""
    profiles, _ = discover_agy_profiles_in_checked(root)
    return profiles


def _profile_brain_dirs_checked(profile_home: Path) -> tuple[list[Path], bool]:
    dirs: dict[Path, Path] = {}
    complete = True
    for sub in ("antigravity", "antigravity-cli"):
        cand = profile_home / ".gemini" / sub / "brain"
        res = _resolves_inside_checked(cand, profile_home)
        if res == "inside":
            try:
                dirs.setdefault(cand.resolve(), cand)
            except OSError:
                complete = False
        elif res == "error":
            complete = False
    return list(dirs.values()), complete


def _profile_brain_dirs(profile_home: Path) -> list[Path]:
    dirs, _ = _profile_brain_dirs_checked(profile_home)
    return dirs


def antigravity_brain_dirs() -> list[Path]:
    """Return existing OR inaccessible Antigravity brain directories (never drops PermissionError as missing)."""
    dirs: list[Path] = []
    env_dir = os.environ.get("ANTIGRAVITY_BRAIN_DIR")
    if env_dir:
        p = Path(env_dir).expanduser()
        if safe_path_status(p) in ("dir", "error"):
            dirs.append(p)
    home = Path.home()
    for candidate in (
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-cli" / "brain",
    ):
        if safe_path_status(candidate) in ("dir", "error") and candidate not in dirs:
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


def _root_lineage_hash(first_obj: dict[str, Any]) -> str:
    """Stable root conversation fingerprint from step 0 to detect forked/branched transcripts.

    Requires step_index == 0 AND a concrete `created_at` AND non-empty `content` (e.g. initial
    USER_INPUT), hashing the full content without truncation so long prompts never collide.
    """
    if first_obj.get("step_index") != 0:
        return ""
    created_at = first_obj.get("created_at")
    content = first_obj.get("content")
    if not created_at or not isinstance(content, str) or not content.strip():
        return ""
    payload = json.dumps(
        [first_obj.get("type") or "", str(created_at), content],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()[:16]


def _step_fingerprint(step_id: Any, obj: dict[str, Any], *, session_id: str = "") -> str:
    """Content-addressed step fingerprint used ONLY along a verified ordered common transcript prefix.

    Normalizes self-references to the transcript's own conversation UUID (`session_id` -> `<CONV>`)
    inside both full `content` and full `tool_calls` JSON because Antigravity rewrites its own
    conversation ID inside copied tool/task output strings when branching a conversation, while
    preserving full un-truncated prompts, responses, timestamps, tokens, and tool arguments so any
    real branch divergence stops prefix matching immediately.
    """
    tc = obj.get("tool_calls")
    if tc is not None:
        tc_norm = json.dumps(tc, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        if session_id:
            tc_norm = tc_norm.replace(session_id, "<CONV>")
    else:
        tc_norm = ""
    content = str(obj.get("content") or "")
    if session_id:
        content = content.replace(session_id, "<CONV>")
    payload = json.dumps(
        [
            step_id,
            obj.get("type") or "",
            obj.get("created_at") or "",
            obj.get("model") or "",
            safe_int(obj.get("input_tokens")),
            safe_int(obj.get("cache_read_tokens")),
            safe_int(obj.get("output_tokens")),
            content,
            tc_norm,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()[:16]


def _chain_prefix_hash(prev_hash: str, step_pos: int, step_id: Any, step_fp: str) -> str:
    """Cumulative Merkle-style prefix hash encoding the entire ordered branch ancestry up to `step_pos`."""
    raw = f"{prev_hash}|{step_pos}|{step_id}|{step_fp}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def read_transcript_lineage_key(
    path: Path,
    profile_home: Path | None = None,
    *,
    raise_on_error: bool = False,
) -> str:
    """Fast O(1) read of line 0 of an Antigravity transcript to obtain its root lineage key."""
    try:
        opener = (
            open_profile_file(path, profile_home) if profile_home else path.open("r", encoding="utf-8", errors="replace")
        )
        with opener as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except Exception as exc:
                    if raise_on_error:
                        raise OSError(f"corrupt_or_incomplete_transcript_header: {path}") from exc
                    return ""
                return _root_lineage_hash(obj) if isinstance(obj, dict) else ""
    except OSError:
        if raise_on_error:
            raise
        return ""
    return ""


def _read_ordered_step_sequence(
    path: Path,
    *,
    profile_home: Path | None = None,
) -> list[tuple[Any, str, str]]:
    """Read EVERY ordered step `(step_id, step_fp, cumulative_prefix_hash)` from a transcript.

    Raises OSError if the transcript cannot be opened/read or ends in a truncated JSON record so
    callers enforce all-or-nothing lineage safety.
    """
    try:
        session_id = path.parents[2].name
    except IndexError:
        session_id = path.parent.name
    seq: list[tuple[Any, str, str]] = []
    prefix_hash = ""
    parse_errors = 0
    last_nonblank_malformed = False
    opener = (
        open_profile_file(path, profile_home) if profile_home else path.open("r", encoding="utf-8", errors="replace")
    )
    with opener as fh:
        for idx, raw_line in enumerate(fh):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except Exception:
                parse_errors += 1
                last_nonblank_malformed = True
                continue
            last_nonblank_malformed = False
            if not isinstance(obj, dict):
                continue
            step_pos = len(seq)
            step_id = obj.get("step_index", idx)
            step_fp = _step_fingerprint(step_id, obj, session_id=session_id)
            prefix_hash = _chain_prefix_hash(prefix_hash, step_pos, step_id, step_fp)
            seq.append((step_id, step_fp, prefix_hash))
    if last_nonblank_malformed or (parse_errors > 0 and not seq):
        raise OSError(f"incomplete_or_corrupt_transcript: {path}")
    return seq


def parse_antigravity_transcript(
    path: Path,
    known_roots: list[str] | None = None,
    custom_pricing: dict[str, dict[str, float]] | None = None,
    *,
    agent: str = "agy",
    event_id_prefix: str = "agy",
    profile_home: Path | None = None,
    shared_step_fps: set[tuple[int, Any, str, str]] | None = None,
    lineage_out: list[str] | None = None,
    step_fps_out: set[tuple[Any, str]] | None = None,
    raise_on_error: bool = False,
) -> list[UsageEvent]:
    """Parse one Antigravity transcript.jsonl into UsageEvents with inferred project attribution.

    When `shared_step_fps` is provided (for transcripts belonging to a confirmed forked lineage
    sharing the exact same root line 0), copied ancestor steps present in multiple branches are
    unified onto a canonical fork event ID encoding the full cumulative branch prefix hash while
    post-fork divergent steps (even across 4+ sub-branches) remain strictly distinct.
    """
    try:
        session_id = path.parents[2].name
    except IndexError:
        session_id = path.parent.name
    source_file = str(path)
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(custom_pricing)}"

    raw_turns: list[tuple[int, int, str, dict[str, Any]]] = []
    candidate_paths: list[str] = []
    root_hash = ""
    first_seen = False
    valid_step_pos = 0
    prefix_hash = ""
    parse_errors = 0
    last_nonblank_malformed = False
    last_skipped_line: str | None = None
    need_chain = shared_step_fps is not None

    try:
        opener = (
            open_profile_file(path, profile_home) if profile_home else path.open("r", encoding="utf-8", errors="replace")
        )
        with opener as fh:
            mtime_ms = int(os.fstat(fh.fileno()).st_mtime * 1000)
            for idx, raw_line in enumerate(fh):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                need_first = not first_seen
                need_paths = len(candidate_paths) < 16 and idx < 45
                has_tokens = '"input_tokens"' in stripped or '"output_tokens"' in stripped or '"cache_read_tokens"' in stripped
                looks_incomplete = (not raw_line.endswith("\n")) or not (stripped.startswith("{") and stripped.endswith("}"))
                if not need_first and not need_paths and not has_tokens and not need_chain and not looks_incomplete:
                    valid_step_pos += 1
                    last_nonblank_malformed = False
                    last_skipped_line = stripped
                    continue
                last_skipped_line = None
                try:
                    obj = json.loads(stripped)
                except Exception:
                    parse_errors += 1
                    last_nonblank_malformed = True
                    continue
                last_nonblank_malformed = False
                if not isinstance(obj, dict):
                    continue
                cur_pos = valid_step_pos
                valid_step_pos += 1
                if need_first:
                    first_seen = True
                    root_hash = _root_lineage_hash(obj)

                cur_prefix_hash = ""
                if need_chain:
                    s_id = obj.get("step_index", idx)
                    s_fp = _step_fingerprint(s_id, obj, session_id=session_id)
                    prefix_hash = _chain_prefix_hash(prefix_hash, cur_pos, s_id, s_fp)
                    cur_prefix_hash = prefix_hash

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
                    raw_turns.append((idx, cur_pos, cur_prefix_hash, obj))
    except OSError:
        if profile_home or raise_on_error:
            raise
        return []

    if last_skipped_line is not None:
        try:
            json.loads(last_skipped_line)
        except Exception:
            parse_errors += 1
            last_nonblank_malformed = True

    if (last_nonblank_malformed or (parse_errors > 0 and valid_step_pos == 0)) and (profile_home or raise_on_error):
        raise OSError(f"incomplete_or_corrupt_transcript: {path}")

    if lineage_out is not None:
        lineage_out.append(root_hash)

    if not raw_turns:
        return []

    proj_key, proj_name = infer_project_from_paths(candidate_paths, known_roots)
    proj_path = candidate_paths[0] if candidate_paths else ""

    events: list[UsageEvent] = []
    for idx, step_pos, step_prefix_hash, obj in raw_turns:
        flags: list[str] = [FLAG_CACHE_WRITE_UNAVAILABLE, FLAG_REASONING_UNAVAILABLE]
        raw_model = str(obj.get("model") or "").strip()
        effort_match = re.search(r"-(?:tiered-)?(low|medium|high|xhigh|max)$", raw_model, re.IGNORECASE)
        reasoning_effort = normalize_reasoning_effort(effort_match.group(1)) if effort_match else ""
        if not raw_model:
            model = "antigravity"
        elif raw_model.startswith("MODEL_PLACEHOLDER"):
            # Keep placeholder models explicitly unpriced instead of aliasing to a priced Gemini family
            model = "antigravity-placeholder"
            flags.append("placeholder_model")
        else:
            model = raw_model

        # Verified empirically: Antigravity input_tokens is fresh non-cached input.
        fresh_in = safe_int(obj.get("input_tokens"))
        cache_read = safe_int(obj.get("cache_read_tokens"))
        if obj.get("cache_read_tokens") is None:
            flags.append(FLAG_CACHE_READ_UNREPORTED)
        out_tok = safe_int(obj.get("output_tokens"))
        ts_ms, naive_ts = parse_timestamp_ms_info(obj.get("created_at"))
        if naive_ts:
            flags.append("naive_timestamp_utc")
        if ts_ms is None:
            ts_ms = mtime_ms
            flags.append("missing_timestamp_fallback")

        cost_usd, cost_source = estimate_cost_usd(
            model=model,
            fresh_input=fresh_in,
            cache_read=cache_read,
            cache_write=0,
            output=out_tok,
            custom_pricing=custom_pricing,
            ts_ms=ts_ms,
        )
        if cost_source == "unpriced":
            flags.append("unpriced_model")

        provider = infer_provider_from_model(model, "google")
        step_id = obj.get("step_index", idx)
        step_fp = _step_fingerprint(step_id, obj, session_id=session_id)
        if step_fps_out is not None:
            step_fps_out.add((step_id, step_fp))

        if (
            root_hash
            and shared_step_fps is not None
            and (step_pos, step_id, step_fp, step_prefix_hash) in shared_step_fps
        ):
            event_id = f"{event_id_prefix}:fork:{root_hash}:{step_prefix_hash}:{step_pos}:{step_id}:{step_fp}"
            flags.append("fork_lineage_unified")
        else:
            event_id = f"{event_id_prefix}:{session_id}:{step_id}:{idx}"

        tool_counts: dict[str, int] = {}
        tc_list = obj.get("tool_calls")
        if isinstance(tc_list, list):
            for tc in tc_list:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function")
                tname = tc.get("name") or (fn.get("name") if isinstance(fn, dict) else None)
                if isinstance(tname, str) and tname.strip():
                    clean = tname.strip()
                    tool_counts[clean] = tool_counts.get(clean, 0) + 1
        raw_err = obj.get("error")
        is_error = bool(raw_err)
        error_category = classify_error_category(raw_err) if is_error else None
        diagnostics = sanitize_event_diagnostics(
            {
                "tool_counts": tool_counts,
                "is_error": is_error,
                "error_category": error_category,
            }
        )

        events.append(
            UsageEvent(
                event_id=event_id,
                agent=agent,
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
                request_id=f"{session_id}:{step_id}",
                source_id=f"{session_id}:{step_id}:{idx}",
                reasoning_effort=reasoning_effort,
                pricing_version=pricing_tag,
                schema_version=SCHEMA_VERSION,
                data_quality_flags=join_quality_flags(flags),
                rank_score=out_tok + fresh_in + cache_read,
                diagnostics=diagnostics,
            )
        )
    return events


def resolve_forked_transcript_steps(
    paths: list[Path],
    *,
    profile_home: Path | None = None,
) -> dict[str, set[tuple[int, Any, str, str]]]:
    """Compute exact ordered common-prefix shared steps across sibling transcripts in a lineage.

    All-or-nothing: raises OSError if ANY sibling cannot be read so partial lineage state can
    never split a shared ancestor into duplicate standalone events.
    Each shared step encodes its cumulative Merkle prefix hash, so even across 4+ sub-branches
    (e.g. A/C vs B/D) identical responses after different prompts stay strictly distinct.
    """
    seqs: list[tuple[str, list[tuple[Any, str, str]]]] = [
        (str(p), _read_ordered_step_sequence(p, profile_home=profile_home)) for p in paths
    ]
    shared_by_sf: dict[str, set[tuple[int, Any, str, str]]] = {sf: set() for sf, _ in seqs}
    for i in range(len(seqs)):
        sf_a, seq_a = seqs[i]
        for j in range(i + 1, len(seqs)):
            sf_b, seq_b = seqs[j]
            limit = min(len(seq_a), len(seq_b))
            for pos in range(limit):
                if seq_a[pos] != seq_b[pos]:
                    break  # Branches diverged! Never unify any step after this point.
                step_id, step_fp, p_hash = seq_a[pos]
                item = (pos, step_id, step_fp, p_hash)
                shared_by_sf[sf_a].add(item)
                shared_by_sf[sf_b].add(item)
    return shared_by_sf


def _sync_brain_dirs(
    store: UsageStore,
    cfg: OpenBillConfig,
    agent: str,
    roots: list[Path],
    profile_home: Path | None = None,
    *,
    discovery_ok: bool = True,
) -> dict[str, Any]:
    """Incrementally index one agent's brain dirs (`agy` or `agy:<name>`) with ordered fork-prefix unification."""
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(cfg.custom_pricing)}"
    indexed = store.get_indexed_files_meta(agent)
    active: set[str] = set()
    now_ms = int(time.time() * 1000)
    seen_real: set[Path] = set()
    scan_complete = discovery_ok
    read_errors = 0

    discovered: list[tuple[Path, str, str, os.stat_result, str, bool]] = []
    lineage_groups: dict[str, list[Path]] = defaultdict(list)
    quarantined_lkeys: set[str] = set()
    unknown_lineage_error = not discovery_ok

    for root in roots:
        prefix = f"{agent}:{root.parent.name}" if profile_home else agent
        transcript_paths, root_ok = safe_list_antigravity_transcripts(root)
        if not root_ok:
            scan_complete = False
            unknown_lineage_error = True
        for path in transcript_paths:
            if profile_home:
                try:
                    is_link = path.is_symlink()
                except OSError:
                    read_errors += 1
                    scan_complete = False
                    unknown_lineage_error = True
                    continue
                if is_link:
                    continue
                contained = is_contained_checked(path, profile_home)
                if contained == "error":
                    read_errors += 1
                    scan_complete = False
                    unknown_lineage_error = True
                    continue
                if contained != "inside":
                    continue
                try:
                    real = path.resolve()
                except (OSError, RuntimeError):
                    read_errors += 1
                    scan_complete = False
                    unknown_lineage_error = True
                    continue
                if real in seen_real:
                    continue
                seen_real.add(real)
            sf = str(path)
            active.add(sf)
            prev = indexed.get(sf)
            cached_lkey = (prev.get("lineage_key") or "") if prev is not None else ""
            try:
                st = path.stat()
            except OSError:
                read_errors += 1
                if cached_lkey:
                    quarantined_lkeys.add(cached_lkey)
                else:
                    unknown_lineage_error = True
                continue
            unchanged = bool(
                prev is not None
                and prev["mtime_ns"] == st.st_mtime_ns
                and prev["size_bytes"] == st.st_size
                and prev["schema_version"] == SCHEMA_VERSION
                and prev["pricing_version"] == pricing_tag
            )
            if unchanged and prev is not None:
                lkey = cached_lkey
            else:
                try:
                    lkey = read_transcript_lineage_key(path, profile_home=profile_home, raise_on_error=True)
                except OSError:
                    read_errors += 1
                    if cached_lkey:
                        quarantined_lkeys.add(cached_lkey)
                    else:
                        unknown_lineage_error = True
                    continue
            if lkey:
                lineage_groups[lkey].append(path)
            discovered.append((path, sf, prefix, st, lkey, unchanged))

    # All-or-nothing lineage resolution:
    # - Any lineage with an initial discovery failure (`quarantined_lkeys`) is quarantined completely.
    # - Any discovery failure on an unknown-lineage file (`unknown_lineage_error`) defers all commits
    #   so a surviving sibling can NEVER commit standalone and split a shared ancestor!
    shared_by_sf: dict[str, set[tuple[int, Any, str, str]]] = {}
    force_resync_sfs: set[str] = set()
    aborted_lineage_sfs: set[str] = set()
    if unknown_lineage_error:
        aborted_lineage_sfs.update(sf for _, sf, _, _, _, _ in discovered)
    else:
        for _, sf, _, _, lkey, _ in discovered:
            if lkey and lkey in quarantined_lkeys:
                aborted_lineage_sfs.add(sf)
        for lkey, group_paths in lineage_groups.items():
            if lkey in quarantined_lkeys or len(group_paths) < 2:
                continue
            group_sfs = {str(p) for p in group_paths}
            any_dirty = any(not unchanged for _, sf, _, _, _, unchanged in discovered if sf in group_sfs)
            if any_dirty:
                try:
                    resolved = resolve_forked_transcript_steps(group_paths, profile_home=profile_home)
                except OSError:
                    read_errors += 1
                    aborted_lineage_sfs.update(group_sfs)
                    continue
                shared_by_sf.update(resolved)
                force_resync_sfs.update(group_sfs)

    # Parse every file; if any file in a forced lineage group fails mid-parse, abort the whole group
    to_commit_by_lkey: dict[str, list[dict[str, Any]]] = defaultdict(list)
    failed_lkeys: set[str] = set()
    standalone_commits: list[dict[str, Any]] = []

    for path, sf, prefix, st, lkey, unchanged in discovered:
        if sf in aborted_lineage_sfs:
            continue
        if unchanged and sf not in force_resync_sfs:
            continue
        in_group = bool(lkey and sf in force_resync_sfs)
        if in_group and lkey in failed_lkeys:
            continue
        try:
            evts = parse_antigravity_transcript(
                path,
                cfg.projects_roots,
                cfg.custom_pricing,
                agent=agent,
                event_id_prefix=prefix,
                profile_home=profile_home,
                shared_step_fps=shared_by_sf.get(sf),
                raise_on_error=True,
            )
        except OSError:
            read_errors += 1
            if in_group:
                failed_lkeys.add(lkey)
            continue
        entry = {
            "source_file": sf,
            "mtime_ns": st.st_mtime_ns,
            "size_bytes": st.st_size,
            "indexed_at_ms": now_ms,
            "events": evts,
            "schema_version": SCHEMA_VERSION,
            "pricing_version": pricing_tag,
            "lineage_key": lkey,
        }
        if in_group:
            to_commit_by_lkey[lkey].append(entry)
        else:
            standalone_commits.append(entry)

    to_commit = list(standalone_commits)
    for lkey, entries in to_commit_by_lkey.items():
        if lkey not in failed_lkeys:
            to_commit.extend(entries)

    authoritative = scan_complete and read_errors == 0
    total_events, _ = store.replace_files_batch(
        agent, to_commit, active_files=active if authoritative else None
    )
    return {
        "files_scanned": len(active),
        "files_updated": len(to_commit),
        "events": total_events,
        "scanComplete": authoritative,
    }


def sync_antigravity(store: UsageStore, cfg: OpenBillConfig) -> dict[str, Any]:
    profile_list, profiles_ok = discover_agy_profiles_checked(cfg)
    profiles: dict[str, tuple[Path, list[Path], bool]] = {}
    for name, home in profile_list:
        p_dirs, p_ok = _profile_brain_dirs_checked(home)
        profiles[agy_profile_agent_id(name)] = (home, p_dirs, p_ok)
    owned: set[Path] = set()
    primary_ok = True
    for _, dirs, _ in profiles.values():
        for d in dirs:
            try:
                owned.add(d.resolve())
            except OSError:
                owned.add(d)
                profiles_ok = False
                primary_ok = False
    primary: list[Path] = []
    for d in antigravity_brain_dirs():
        try:
            r = d.resolve()
        except OSError:
            r = d
            primary_ok = False
        if r not in owned:
            primary.append(d)

    stats: dict[str, Any] = {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": profiles_ok and primary_ok}
    results = [_sync_brain_dirs(store, cfg, "agy", primary, discovery_ok=primary_ok)]
    results += [
        _sync_brain_dirs(store, cfg, agent, roots, home, discovery_ok=p_ok)
        for agent, (home, roots, p_ok) in profiles.items()
    ]
    for res in results:
        for key in ("files_scanned", "files_updated", "events"):
            stats[key] += res[key]
        if not res.get("scanComplete", True):
            stats["scanComplete"] = False

    # Profiles that are gone: ONLY prune when profile enumeration succeeded cleanly AND each file
    # is explicitly confirmed missing (`safe_path_status == "missing"`, never on PermissionError).
    if profiles_ok:
        for agent in store.get_indexed_agents("agy:"):
            if agent not in profiles:
                keep: set[str] = set()
                for sf in store.get_indexed_files(agent):
                    st = safe_path_status(Path(sf))
                    if st == "error":
                        stats["scanComplete"] = False
                        keep.add(sf)
                    elif st != "missing":
                        keep.add(sf)
                store.prune_missing_files(agent, keep)
    return stats
