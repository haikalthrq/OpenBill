"""OpenAI Codex local JSONL parser (~/.codex/sessions/**/*.jsonl).

Also discovers isolated profiles (`~/.codex-profiles/<name>`), indexed under the `codex:<name>` agent key.
Only session rollouts are read from a profile; `auth.json` and other credential files are only ever stat'ed.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, TextIO

from openbill.capabilities import (
    FLAG_CACHE_READ_UNREPORTED,
    FLAG_CACHE_WRITE_UNREPORTED,
    FLAG_REASONING_UNREPORTED,
)
from openbill.config import OpenBillConfig
from openbill.parsers.antigravity import (
    _CODEX_PROFILE_PREFIX,
    _PROFILE_NAME_RE,
    _resolves_inside_checked,
    agy_profile_agent_id,
    discover_agy_profiles,
    is_contained_checked,
    open_profile_file,
)
from openbill.parsers.base import (
    SCHEMA_VERSION,
    UsageEvent,
    infer_provider_from_model,
    join_quality_flags,
    parse_timestamp_ms_info,
    safe_int,
    safe_path_status,
    normalize_reasoning_effort,
    safe_walk_suffix,
    sanitize_event_diagnostics,
)
from openbill.pricing import PRICING_VERSION, custom_pricing_fingerprint, estimate_cost_usd
from openbill.project_norm import normalize_project
from openbill.storage import UsageStore


_COUNTER_KEYS = ("input", "cached", "cache_write", "output", "reasoning", "total")
_SESSION_SUBDIRS = ("sessions", "archived_sessions")
_PROFILE_MARKERS = (*_SESSION_SUBDIRS, "log", "config.toml", "auth.json", "history.jsonl", "version.json")


_MISSING_ZSTD_WARNED = False


def _codex_reasoning_effort(payload: dict[str, Any]) -> str:
    collaboration = payload.get("collaboration_mode")
    settings = collaboration.get("settings") if isinstance(collaboration, dict) else None
    candidates = (
        payload.get("effort"),
        payload.get("reasoning_effort"),
        settings.get("reasoning_effort") if isinstance(settings, dict) else None,
    )
    for candidate in candidates:
        effort = normalize_reasoning_effort(candidate)
        if effort:
            return effort
    return ""


def _rollout_stem(path: Path) -> str:
    if path.name.endswith(".jsonl.zst"):
        return path.name[:-len(".jsonl.zst")]
    if path.name.endswith(".jsonl"):
        return path.name[:-len(".jsonl")]
    return path.stem


def _stdlib_zstd_module() -> Any | None:
    try:
        from compression import zstd
    except ImportError:
        return None
    return zstd


def _optional_zstandard_module() -> Any | None:
    try:
        import zstandard
    except ImportError:
        return None
    return zstandard


def _is_windows() -> bool:
    return os.name == "nt"


def _resolve_zstd_cli() -> str | None:
    """Resolve `zstd` CLI to an absolute path, avoiding CWD hijack on Windows."""
    raw_path = os.environ.get("PATH", "")
    if _is_windows():
        try:
            cwd_resolved = Path.cwd().resolve()
        except OSError:
            cwd_resolved = None
        safe_entries: list[str] = []
        for entry in raw_path.split(os.pathsep):
            if not entry:
                continue
            try:
                entry_resolved = Path(entry).resolve()
            except OSError:
                continue
            if cwd_resolved is not None and (
                entry_resolved == cwd_resolved or entry_resolved.is_relative_to(cwd_resolved)
            ):
                continue
            safe_entries.append(entry)
        candidate = shutil.which("zstd", path=os.pathsep.join(safe_entries))
    else:
        candidate = shutil.which("zstd")
    if not candidate:
        return None
    resolved = str(Path(candidate).resolve())
    if _is_windows():
        try:
            cwd_resolved = Path.cwd().resolve()
            if Path(resolved).is_relative_to(cwd_resolved):
                return None
        except OSError:
            pass
    return resolved


class _ValidatedZstdReader(io.RawIOBase):
    """Stream optional zstandard output frame-by-frame and reject incomplete frames at compressed EOF."""

    def __init__(self, source: Any, decompressor: Any, zstd_error: Any = ()) -> None:
        self._source = source
        self._decompressor = decompressor
        self._zstd_error = zstd_error
        self._decoder: Any | None = None
        self._output = bytearray()
        self._source_eof = False
        self._bytes_read = 0
        self._frame_open = False

    def readable(self) -> bool:
        return True

    def _feed_bytes(self, data: bytes) -> None:
        pending = data
        while pending:
            try:
                if self._decoder is None:
                    self._decoder = self._decompressor.decompressobj()
                    self._frame_open = True
                out = self._decoder.decompress(pending)
            except Exception as exc:
                if self._zstd_error and isinstance(exc, self._zstd_error):
                    raise OSError(f"zstd_decompression_failed: {exc}") from exc
                raise
            if out:
                self._output.extend(out)
            if bool(getattr(self._decoder, "eof", False)):
                unused = getattr(self._decoder, "unused_data", b"") or b""
                self._decoder = None
                self._frame_open = False
                pending = unused
            else:
                break

    def readinto(self, target: Any) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed zstd reader")
        while not self._output:
            if self._source_eof:
                return 0
            chunk = self._source.read(131075)
            if not chunk:
                self._source_eof = True
                if self._bytes_read > 0 and self._frame_open:
                    raise OSError("truncated_zstd_stream")
                return 0
            self._bytes_read += len(chunk)
            self._feed_bytes(chunk)
        view = memoryview(target)
        size = min(len(view), len(self._output))
        view[:size] = self._output[:size]
        del self._output[:size]
        return size


@contextmanager
def _open_codex_text(path: Path, profile_home: Path | None = None) -> Iterator[TextIO]:
    """Open plain or Zstandard Codex JSONL while retaining profile file-handle guards."""
    if not path.name.endswith(".jsonl.zst"):
        opener = open_profile_file(path, profile_home) if profile_home else path.open("r", encoding="utf-8", errors="replace")
        with opener as text_stream:
            yield text_stream
        return

    source = open_profile_file(path, profile_home, binary=True) if profile_home else path.open("rb")
    try:
        std_zstd = _stdlib_zstd_module()
        if std_zstd is not None:
            try:
                with std_zstd.open(source, "rt", encoding="utf-8", errors="replace") as text_stream:
                    yield text_stream
            except OSError:
                raise
            except Exception as exc:
                raise OSError(f"zstd_decompression_failed: {path}") from exc
            return

        zstandard = _optional_zstandard_module()
        if zstandard is not None:
            try:
                decompressor = zstandard.ZstdDecompressor()
                zstd_error = getattr(zstandard, "ZstdError", ())
                reader = io.BufferedReader(_ValidatedZstdReader(source, decompressor, zstd_error))
                with io.TextIOWrapper(reader, encoding="utf-8", errors="replace") as text_stream:
                    yield text_stream
            except OSError:
                raise
            except Exception as exc:
                raise OSError(f"zstd_decompression_failed: {path}") from exc
            return

        zstd_cli = _resolve_zstd_cli()
        if zstd_cli is None:
            global _MISSING_ZSTD_WARNED
            if not _MISSING_ZSTD_WARNED:
                _MISSING_ZSTD_WARNED = True
                print(
                    "openbill: warning: no zstd backend available (compression.zstd, zstandard, or zstd CLI); "
                    "cannot read .jsonl.zst rollouts.",
                    file=sys.stderr,
                )
            raise OSError(f"zstd_backend_unavailable: {path}")

        proc = subprocess.Popen(
            [zstd_cli, "-dc"], stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        assert proc.stdout is not None
        text_stream = io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace")
        consumed = False
        try:
            yield text_stream
            consumed = True
        finally:
            text_stream.close()
            if consumed:
                return_code = proc.wait()
                if return_code != 0:
                    raise OSError(f"zstd_decompression_failed: {path}")
            else:
                proc.terminate()
                proc.wait()
    finally:
        source.close()


def codex_home_dir() -> Path:
    env_home = os.environ.get("CODEX_HOME")
    return Path(env_home).expanduser() if env_home else (Path.home() / ".codex")


def codex_profile_agent_id(name: str) -> str:
    return f"{_CODEX_PROFILE_PREFIX}{name.lower()}"


def codex_profile_name(agent: str) -> str | None:
    """Return `<name>` for a well-formed `codex:<name>` agent key, else None."""
    if not isinstance(agent, str) or not agent.startswith(_CODEX_PROFILE_PREFIX):
        return None
    name = agent[len(_CODEX_PROFILE_PREFIX):]
    return name if _PROFILE_NAME_RE.fullmatch(name) else None


def is_codex_profile_agent(agent: str) -> bool:
    return codex_profile_name(agent) is not None


def codex_dir_stamp(profile_home: Path) -> str:
    """Directory identity of one incarnation of a profile. Raises OSError when it cannot be read."""
    st = profile_home.stat()
    return f"{st.st_dev}:{st.st_ino}:{getattr(st, 'st_birthtime', '')}"


def _has_profile_marker(entry: Path) -> tuple[bool, bool]:
    """`(found, complete)`: does `entry` hold a contained Codex marker? Metadata only, nothing is opened."""
    complete = True
    names = list(_PROFILE_MARKERS)
    try:
        with os.scandir(entry) as it:
            names += [d.name for d in it if d.name.startswith("state_") and d.name.endswith(".sqlite")]
    except OSError:
        complete = False
    found = False
    for name in names:
        marker = entry / name
        try:
            os.lstat(marker)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            complete = False
            continue
        contained = is_contained_checked(marker, entry)
        if contained == "error":
            complete = False
        elif contained == "inside":
            found = True
    return found, complete


def discover_codex_profiles_in_checked(root: Path) -> tuple[list[tuple[str, Path]], bool]:
    """Error-aware profile discovery within one profiles root."""
    root_st = safe_path_status(root)
    if root_st == "missing":
        return [], True
    if root_st != "dir":
        return [], False
    try:
        with os.scandir(root) as it:
            raw_entries = list(it)
    except OSError:
        return [], False

    complete = True
    sortable: list[tuple[bool, str, str, Path]] = []
    for de in raw_entries:
        try:
            is_sym = de.is_symlink()
        except OSError:
            complete = False
            continue
        sortable.append((is_sym, de.name.lower(), de.name, Path(de.path)))
    sortable.sort(key=lambda item: item[:3])

    found: list[tuple[str, Path]] = []
    seen_names: set[str] = set()
    seen_homes: set[Path] = set()
    for _, lowered, name, entry in sortable:
        if not _PROFILE_NAME_RE.fullmatch(name) or lowered == "codex" or lowered in seen_names:
            continue
        entry_in = _resolves_inside_checked(entry, root)
        if entry_in == "error":
            complete = False
        if entry_in != "inside":
            continue
        has_marker, marker_ok = _has_profile_marker(entry)
        complete = complete and marker_ok
        if not has_marker:
            continue
        try:
            real = entry.resolve()
        except (OSError, RuntimeError):
            complete = False
            continue
        if real in seen_homes:
            continue
        seen_names.add(lowered)
        seen_homes.add(real)
        found.append((name, entry))
    return sorted(found, key=lambda item: item[0].lower()), complete


def discover_codex_profiles_in(root: Path) -> list[tuple[str, Path]]:
    profiles, _ = discover_codex_profiles_in_checked(root)
    return profiles


def discover_codex_profiles_checked(cfg: OpenBillConfig) -> tuple[list[tuple[str, Path]], bool]:
    """Return `(sorted_profiles, discovery_complete)` so permission errors never look like removed profiles."""
    if not cfg.codex_profiles_enabled:
        return [], True
    try:
        root = Path(cfg.codex_profiles_dir).expanduser() if cfg.codex_profiles_dir else Path.home() / ".codex-profiles"
    except RuntimeError:
        return [], False
    return discover_codex_profiles_in_checked(root)


def discover_codex_profiles(cfg: OpenBillConfig) -> list[tuple[str, Path]]:
    """Return sorted `(profile_name, profile_home)` pairs for isolated Codex profiles."""
    profiles, _ = discover_codex_profiles_checked(cfg)
    return profiles


def discover_all_profile_agents(cfg: OpenBillConfig) -> list[str]:
    """Agent keys of every local isolated profile: `codex:*` first, then `agy:*`."""
    return [codex_profile_agent_id(n) for n, _ in discover_codex_profiles(cfg)] + [
        agy_profile_agent_id(n) for n, _ in discover_agy_profiles(cfg)
    ]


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
    agent: str = "codex",
    event_id_prefix: str = "codex",
    profile_home: Path | None = None,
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
    canonical_session_id = _rollout_stem(path)
    source_file = str(path)
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(custom_pricing)}"
    cwd = ""
    model = "codex"
    provider = "openai"
    current_service_tier: str | None = None
    current_speed: str | None = None
    current_effort = ""
    turn_seq = 0
    billable_seq = 0

    prev_totals: dict[str, int] | None = None
    unreconciled_last: dict[str, int] = _zero_counters()
    prev_last_sig: tuple[int, int, tuple[int, ...]] | None = None
    latest_rl: tuple[dict[str, Any], int] | None = None
    pending_tool_counts: dict[str, int] = {}
    pending_turn_aborted = False
    last_emitted_event_in_turn: UsageEvent | None = None
    events: list[UsageEvent] = []
    parse_errors = 0
    valid_lines = 0
    last_nonblank_malformed = False
    last_skipped_line: str | None = None
    has_seen_session_meta = False

    try:
        with _open_codex_text(path, profile_home) as fh:
            for idx, raw_line in enumerate(fh):
                line = raw_line.strip()
                if not line:
                    continue
                looks_incomplete = (not raw_line.endswith("\n")) or not (line.startswith("{") and line.endswith("}"))
                if (
                    "token_count" not in line
                    and "session_meta" not in line
                    and "turn_context" not in line
                    and "turn_aborted" not in line
                    and "custom_tool_call" not in line
                    and '"function_call"' not in line
                ):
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
                    if rec_type in ("custom_tool_call", "function_call"):
                        tname = obj.get("name")
                        if isinstance(tname, str) and tname.strip():
                            clean = tname.strip()
                            pending_tool_counts[clean] = pending_tool_counts.get(clean, 0) + 1
                    continue

                if rec_type == "session_meta":
                    prev_last_sig = None
                    current_service_tier = None
                    current_speed = None
                    pending_tool_counts = {}
                    pending_turn_aborted = False
                    last_emitted_event_in_turn = None
                    current_effort = _codex_reasoning_effort(payload)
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
                    pending_tool_counts = {}
                    pending_turn_aborted = False
                    last_emitted_event_in_turn = None
                    current_effort = _codex_reasoning_effort(payload)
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
                elif rec_type == "event_msg" and payload.get("type") == "turn_aborted":
                    if last_emitted_event_in_turn is not None:
                        updated_diag = dict(last_emitted_event_in_turn.diagnostics or {})
                        updated_diag["turn_aborted"] = True
                        updated_diag["is_error"] = True
                        updated_diag["error_category"] = "aborted"
                        last_emitted_event_in_turn.diagnostics = sanitize_event_diagnostics(updated_diag)
                    else:
                        pending_turn_aborted = True
                elif (
                    (rec_type == "response_item" and payload.get("type") in ("custom_tool_call", "function_call"))
                    or rec_type in ("custom_tool_call", "function_call")
                ):
                    tname = payload.get("name") or obj.get("name")
                    if isinstance(tname, str) and tname.strip():
                        clean = tname.strip()
                        pending_tool_counts[clean] = pending_tool_counts.get(clean, 0) + 1
                elif rec_type == "event_msg" and payload.get("type") == "token_count":
                    flags: list[str] = []
                    raw_ts_ms, naive_ts = parse_timestamp_ms_info(obj.get("timestamp"))
                    if naive_ts:
                        flags.append("naive_timestamp_utc")
                    ts_ms = raw_ts_ms
                    if ts_ms is None:
                        flags.append("missing_timestamp_fallback")
                        try:
                            ts_ms = int(os.fstat(fh.fileno()).st_mtime * 1000)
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
                    raw_u: dict[str, Any] = {}

                    if isinstance(tot, dict):
                        cur = _extract_codex_usage(tot)
                        if prev_totals is None:
                            raw_u = tot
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
                                raw_u = last if use_last else tot
                            else:
                                src_u = cur
                                raw_u = tot
                            d_in = src_u["input"]
                            d_cached = src_u["cached"]
                            d_cwrite = src_u["cache_write"]
                            d_out = src_u["output"]
                            d_reason = src_u["reasoning"]
                            unreconciled_last = _zero_counters()
                        else:
                            raw_u = tot
                            d_in = max(0, cur["input"] - (prev_totals["input"] + unreconciled_last["input"]))
                            d_cached = max(0, cur["cached"] - (prev_totals["cached"] + unreconciled_last["cached"]))
                            d_cwrite = max(0, cur["cache_write"] - (prev_totals["cache_write"] + unreconciled_last["cache_write"]))
                            d_out = max(0, cur["output"] - (prev_totals["output"] + unreconciled_last["output"]))
                            d_reason = max(0, cur["reasoning"] - (prev_totals["reasoning"] + unreconciled_last["reasoning"]))
                            unreconciled_last = _zero_counters()
                        prev_totals = cur
                        prev_last_sig = None
                    elif isinstance(last, dict):
                        raw_u = last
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

                    if "cached_input_tokens" not in raw_u or raw_u.get("cached_input_tokens") is None:
                        flags.append(FLAG_CACHE_READ_UNREPORTED)
                    if "cache_write_input_tokens" not in raw_u or raw_u.get("cache_write_input_tokens") is None:
                        flags.append(FLAG_CACHE_WRITE_UNREPORTED)
                    if "reasoning_output_tokens" not in raw_u or raw_u.get("reasoning_output_tokens") is None:
                        flags.append(FLAG_REASONING_UNREPORTED)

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

                    diagnostics = sanitize_event_diagnostics(
                        {
                            "speed": ev_speed,
                            "service_tier": ev_service_tier,
                            "context_window": info.get("model_context_window"),
                            "tool_counts": pending_tool_counts or None,
                            "turn_aborted": pending_turn_aborted,
                            "is_error": pending_turn_aborted,
                            "error_category": "aborted" if pending_turn_aborted else None,
                        }
                    )
                    pending_tool_counts = {}
                    pending_turn_aborted = False

                    billable_seq += 1
                    ev = UsageEvent(
                        event_id=f"{event_id_prefix}:{canonical_session_id}:t{billable_seq}",
                        agent=agent,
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
                        source_id=f"{_rollout_stem(path)}:t{billable_seq}",
                        reasoning_effort=current_effort,
                        pricing_version=pricing_tag,
                        schema_version=SCHEMA_VERSION,
                        data_quality_flags=join_quality_flags(flags),
                        rank_score=billable_out + fresh_in + d_cached,
                        diagnostics=diagnostics,
                    )
                    last_emitted_event_in_turn = ev
                    events.append(ev)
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


def _session_dirs_checked(profile_home: Path) -> tuple[list[tuple[str, Path]], bool]:
    """`(dir_tag, path)` of the profile's session dirs that stay inside the profile."""
    dirs: dict[Path, tuple[str, Path]] = {}
    complete = True
    for sub in _SESSION_SUBDIRS:
        cand = profile_home / sub
        res = _resolves_inside_checked(cand, profile_home)
        if res == "inside":
            try:
                dirs.setdefault(cand.resolve(), (sub, cand))
            except (OSError, RuntimeError):
                complete = False
        elif res == "error":
            complete = False
    return list(dirs.values()), complete


def _sync_session_dirs(
    store: UsageStore,
    cfg: OpenBillConfig,
    agent: str,
    roots: list[tuple[str, Path]],
    profile_home: Path | None = None,
    *,
    discovery_ok: bool = True,
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], int, str]], set[str], set[str]]:
    """Incrementally index one agent's session dirs (`codex` or `codex:<name>`)."""
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(cfg.custom_pricing)}"
    indexed = store.get_indexed_files_meta(agent)
    active: set[str] = set()
    to_commit: list[dict[str, Any]] = []
    rate_limits: list[tuple[dict[str, Any], int, str]] = []
    scan_complete = discovery_ok
    read_errors = 0
    now_ms = int(time.time() * 1000)

    for dir_tag, root in roots:
        paths_jsonl, ok_jsonl = safe_walk_suffix(root, ".jsonl")
        paths_zst, ok_zst = safe_walk_suffix(root, ".jsonl.zst")
        paths = sorted(set(paths_jsonl) | set(paths_zst))
        if not (ok_jsonl and ok_zst):
            scan_complete = False
        for path in paths:
            if profile_home:
                try:
                    is_link = path.is_symlink()
                except OSError:
                    read_errors += 1
                    continue
                if is_link:
                    continue
                contained = is_contained_checked(path, profile_home)
                if contained == "error":
                    read_errors += 1
                if contained != "inside":
                    continue
            sf = str(path)
            active.add(sf)
            if profile_home:
                try:
                    if path.lstat().st_nlink > 1:
                        continue  # never opened; whatever was indexed before it was linked is kept
                except OSError:
                    read_errors += 1
                    continue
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
                evts, rl = parse_codex_file(
                    path,
                    cfg.custom_pricing,
                    raise_on_error=True,
                    agent=agent,
                    event_id_prefix=f"{agent}:{dir_tag}" if profile_home else agent,
                    profile_home=profile_home,
                )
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
                rate_limits.append((*rl, sf))

    authoritative = scan_complete and read_errors == 0
    total_events, _ = store.replace_files_batch(
        agent, to_commit, active_files=active if authoritative else None
    )
    stats = {
        "files_scanned": len(active),
        "files_updated": len(to_commit),
        "events": total_events,
        "scanComplete": authoritative,
    }
    return stats, rate_limits, active, {item["source_file"] for item in to_commit}


def sync_codex(store: UsageStore, cfg: OpenBillConfig) -> dict[str, Any]:
    profile_list, profiles_ok = discover_codex_profiles_checked(cfg)
    profiles: dict[str, Path] = {codex_profile_agent_id(name): home for name, home in profile_list}
    primary_ok = True
    owned: list[Path] = []
    for home in profiles.values():
        try:
            owned.append(home.resolve())
        except (OSError, RuntimeError):
            profiles_ok = primary_ok = False

    home = codex_home_dir()
    dirs: list[tuple[str, Path]] = []
    home_owned = False  # the whole primary home belongs to a profile
    if owned:
        try:
            home_owned = home.resolve() in owned
        except (OSError, RuntimeError):
            primary_ok = False
    excluded = home_owned  # the home, or at least one session dir, belongs to a profile
    for sub in _SESSION_SUBDIRS:
        cand = home / sub
        st = safe_path_status(cand)
        if st == "dir":
            if owned:
                try:
                    real = cand.resolve()
                except (OSError, RuntimeError):
                    primary_ok = False
                    continue
                if home_owned or any(real.is_relative_to(o) for o in owned):
                    excluded = True
                    continue
            dirs.append((sub, cand))
        elif st == "error":
            primary_ok = False

    stats: dict[str, Any] = {"files_scanned": 0, "files_updated": 0, "events": 0, "scanComplete": profiles_ok and primary_ok}
    results: list[tuple[str, tuple[dict[str, Any], list[tuple[dict[str, Any], int, str]], set[str], set[str]]]] = []
    # Without any primary dir, cached primary history is kept unless a profile now owns it
    if dirs or excluded:
        results.append(("codex", _sync_session_dirs(store, cfg, "codex", dirs, discovery_ok=primary_ok)))
    dir_stamps: dict[str, str] = {}
    for agent, profile_home in profiles.items():
        try:
            dir_stamps[agent] = codex_dir_stamp(profile_home)  # taken before the files are read
        except OSError:
            pass
        roots, roots_ok = _session_dirs_checked(profile_home)
        # Partial discovery makes every profile scan additive: nothing indexed or observed is dropped
        ok = roots_ok and profiles_ok
        results.append((agent, _sync_session_dirs(store, cfg, agent, roots, profile_home, discovery_ok=ok)))

    for agent, (res, rate_limits, active, parsed) in results:
        for key in ("files_scanned", "files_updated", "events"):
            stats[key] += res[key]
        if not res["scanComplete"]:
            stats["scanComplete"] = False
        store.prune_stale_local_rate_limits(agent, active, parsed, authoritative=res["scanComplete"])
        for rl_dict, rl_ts, source_file in rate_limits:
            if agent in dir_stamps:
                rl_dict = {**rl_dict, "_profileDirs": dir_stamps[agent]}
            store.upsert_local_rate_limit(
                key=f"{agent}:{rl_dict.get('limit_id') or 'codex'}",
                agent=agent,
                provider="openai",
                payload_json=json.dumps(rl_dict),
                observed_ms=rl_ts,
                source_file=source_file,
            )

    # Profiles that are gone: prune only after clean enumeration, and only files confirmed missing
    if profiles_ok:
        for agent in store.get_indexed_agents(_CODEX_PROFILE_PREFIX):
            if agent not in profiles:
                keep: set[str] = set()
                for sf in store.get_indexed_files(agent):
                    st = safe_path_status(Path(sf))
                    if st == "error":
                        stats["scanComplete"] = False
                    if st != "missing":
                        keep.add(sf)
                store.prune_missing_files(agent, keep)
        # A profile with no indexed session file left has no local rate-limit reading either
        store.prune_local_rate_limits_by_prefix(
            _CODEX_PROFILE_PREFIX, set(store.get_indexed_agents(_CODEX_PROFILE_PREFIX))
        )
    return stats
