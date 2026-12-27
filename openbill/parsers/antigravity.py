"""Antigravity (`agy`) local transcript parser (~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl).

Also discovers isolated profiles (`~/.agy-profiles/<name>`), indexed under the `agy:<name>` agent key.
Only transcripts are read from a profile here; credentials and auth state are never touched.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, TextIO

from openbill.config import AGENT_LABELS, OpenBillConfig
from openbill.parsers.base import UsageEvent, infer_provider_from_model, parse_timestamp_ms, safe_int
from openbill.pricing import estimate_cost_usd
from openbill.project_norm import infer_project_from_paths
from openbill.storage import UsageStore


_PATH_KEYS = ("Path", "path", "TargetFile", "SearchPath", "DirectoryPath", "AbsolutePath", "Cwd", "cwd", "file_path", "dir_path")
_QUOTED_PATH_RE = re.compile(r'["\']([A-Za-z]:[\\/][^"\'\r\n]+|/(?:mnt/[A-Za-z]|home|root|srv|opt|var/www|Users)/[^"\'\r\n]+)["\']')
_WORKSPACE_HINT_RE = re.compile(r"(?:Command Working Directory|Active Workspaces):\s*\n?-?\s*([A-Za-z]:[\\/][^\r\n]+|/[^\s\r\n]+)")


_PROFILE_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,31}")
_PROFILE_PREFIX = "agy:"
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


def format_agent_label(agent: str) -> str:
    name = agy_profile_name(agent)
    if name:
        return f"{AGENT_LABELS['agy']} ({name})"
    return AGENT_LABELS.get(agent, agent)


def _resolves_inside(path: Path, parent: Path) -> bool:
    """True when `path` is a directory that stays within `parent` after following symlinks."""
    try:
        return path.is_dir() and parent.resolve() in path.resolve().parents
    except (OSError, RuntimeError):
        return False


def is_contained(path: Path, root: Path) -> bool:
    """True when `path` (existing or not) stays inside `root` after following every symlink."""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False


def open_profile_file(path: Path, profile_home: Path) -> TextIO:
    """Open a profile file for reading; raise OSError if it is a symlink or leaves the profile.

    Discovered homes are always `<profiles_root>/<name>`, so the parent is the trusted root. On POSIX
    every component below that root is opened with O_NOFOLLOW: a swap after the checks fails the open.
    """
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
        if not _OPEN_AT:  # no O_NOFOLLOW walk (Windows): confirm we opened what is still contained
            now = path.resolve()
            if not now.is_relative_to(home) or not os.path.samestat(opened, now.stat()):
                raise OSError(f"file changed while opening: {path}")
        return os.fdopen(fd, "r", encoding="utf-8", errors="ignore")
    except BaseException:
        os.close(fd)
        raise


def discover_agy_profiles(cfg: OpenBillConfig) -> list[tuple[str, Path]]:
    """Return sorted `(profile_name, profile_home)` pairs for isolated Antigravity profiles."""
    if not cfg.agy_profiles_enabled:
        return []
    try:
        root = Path(cfg.agy_profiles_dir).expanduser() if cfg.agy_profiles_dir else Path.home() / ".agy-profiles"
    except RuntimeError:
        return []
    return discover_agy_profiles_in(root)


def discover_agy_profiles_in(root: Path) -> list[tuple[str, Path]]:
    """Discovery within one profiles root."""
    try:
        # Real directories first, so a symlink alias never wins over the profile it points to
        entries = sorted(root.iterdir(), key=lambda p: (p.is_symlink(), p.name.lower(), p.name))
    except (OSError, RuntimeError):
        return []

    found: list[tuple[str, Path]] = []
    seen_names: set[str] = set()
    seen_homes: set[Path] = set()
    for entry in entries:
        name = entry.name
        if not _PROFILE_NAME_RE.fullmatch(name) or name.lower() == "agy" or name.lower() in seen_names:
            continue
        if not _resolves_inside(entry, root):
            continue
        # `.gemini` linked back to another home would double count and probe the wrong account
        if not any(_resolves_inside(entry / ".gemini" / sub, entry) for sub in ("antigravity-cli", "antigravity")):
            continue
        real = entry.resolve()
        if real in seen_homes:
            continue
        seen_names.add(name.lower())
        seen_homes.add(real)
        found.append((name, entry))
    return sorted(found, key=lambda item: item[0].lower())


def _profile_brain_dirs(profile_home: Path) -> list[Path]:
    dirs: dict[Path, Path] = {}
    for sub in ("antigravity", "antigravity-cli"):
        cand = profile_home / ".gemini" / sub / "brain"
        if _resolves_inside(cand, profile_home):
            dirs.setdefault(cand.resolve(), cand)
    return list(dirs.values())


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
    *,
    agent: str = "agy",
    event_id_prefix: str = "agy",
    profile_home: Path | None = None,
) -> list[UsageEvent]:
    """Parse one Antigravity transcript.jsonl into UsageEvents with inferred project attribution.

    With `profile_home`, the file is opened race-safely and OSError propagates to the caller.
    """
    # Path layout: .../brain/<conversation_id>/.system_generated/logs/transcript.jsonl
    try:
        session_id = path.parents[2].name
    except IndexError:
        session_id = path.parent.name
    source_file = str(path)

    raw_turns: list[tuple[int, dict[str, Any]]] = []
    candidate_paths: list[str] = []

    try:
        opener = (
            open_profile_file(path, profile_home) if profile_home else path.open("r", encoding="utf-8", errors="ignore")
        )
        with opener as fh:
            mtime_ms = int(os.fstat(fh.fileno()).st_mtime * 1000)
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
        if profile_home:
            raise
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
            ts_ms = mtime_ms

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
                event_id=f"{event_id_prefix}:{session_id}:{step_id}:{idx}",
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
            )
        )
    return events


def _sync_brain_dirs(
    store: UsageStore,
    cfg: OpenBillConfig,
    agent: str,
    roots: list[Path],
    profile_home: Path | None = None,
) -> dict[str, int]:
    """Incrementally index one agent's brain dirs (`agy` or `agy:<name>`).

    With `profile_home`, transcripts resolving outside it are ignored and event IDs carry the
    brain dir name, so identical conversation IDs in both brain dirs never overwrite each other.
    """
    indexed = store.get_indexed_files(agent)
    active: set[str] = set()
    updated = 0
    total_events = 0
    now_ms = int(time.time() * 1000)
    seen_real: set[Path] = set()

    for root in roots:
        # `.../.gemini/<antigravity|antigravity-cli>/brain`
        prefix = f"{agent}:{root.parent.name}" if profile_home else agent
        for path in sorted(root.glob("*/.system_generated/logs/transcript.jsonl")):
            if profile_home:
                if path.is_symlink() or not is_contained(path, profile_home):
                    continue
                real = path.resolve()
                if real in seen_real:
                    continue
                seen_real.add(real)
            sf = str(path)
            active.add(sf)
            try:
                st = path.stat()
            except OSError:
                continue
            prev = indexed.get(sf)
            if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                continue
            try:
                evts = parse_antigravity_transcript(
                    path,
                    cfg.projects_roots,
                    cfg.custom_pricing,
                    agent=agent,
                    event_id_prefix=prefix,
                    profile_home=profile_home,
                )
            except OSError:
                continue  # altered mid-sync: keep the old rows, the next sync decides
            total_events += store.replace_file_events(agent, sf, st.st_mtime_ns, st.st_size, now_ms, evts)
            updated += 1

    store.prune_missing_files(agent, active)
    return {"files_scanned": len(active), "files_updated": updated, "events": total_events}


def sync_antigravity(store: UsageStore, cfg: OpenBillConfig) -> dict[str, int]:
    profiles = {
        agy_profile_agent_id(name): (home, _profile_brain_dirs(home)) for name, home in discover_agy_profiles(cfg)
    }
    # A brain dir owned by a profile (e.g. via ANTIGRAVITY_BRAIN_DIR) is never also counted as primary
    owned = {d.resolve() for _, dirs in profiles.values() for d in dirs}
    primary = [d for d in antigravity_brain_dirs() if d.resolve() not in owned]

    stats = {"files_scanned": 0, "files_updated": 0, "events": 0}
    # Always run the primary sync: with no primary dirs left it still prunes stale `agy` rows
    results = [_sync_brain_dirs(store, cfg, "agy", primary)]
    results += [_sync_brain_dirs(store, cfg, agent, roots, home) for agent, (home, roots) in profiles.items()]
    for res in results:
        for key in stats:
            stats[key] += res[key]

    # Profiles that are gone: drop only the entries whose transcripts no longer exist on disk
    for agent in store.get_indexed_agents("agy:"):
        if agent not in profiles:
            store.prune_missing_files(agent, {f for f in store.get_indexed_files(agent) if os.path.exists(f)})
    return stats
