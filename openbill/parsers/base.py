"""Normalized usage event schema shared by all 5 agent parsers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
import os
import stat
from pathlib import Path
from typing import Iterable

from openbill.schema import SCHEMA_VERSION, normalize_reasoning_effort


_MAX_LOCAL_INT = 10**9              # 1B tokens/turn cap preventing 64-bit aggregate overflow
_MAX_LOCAL_COST_USD = 1e9           # $1B/turn cap preventing IEEE-754 aggregate overflow to inf
_MAX_EPOCH_MS = 4_102_444_800_000   # 2100-01-01T00:00:00Z


def safe_path_status(path: Path) -> str:
    """Distinguish 'dir', 'file', 'missing', and 'error' via os.stat() without hiding PermissionError."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "error"
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    if stat.S_ISREG(st.st_mode):
        return "file"
    return "other"


def safe_cost_usd(value: object) -> float | None:
    """Validate an optional positive finite reported USD cost without OverflowError."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        f = float(value)
    except OverflowError:
        return None
    if not math.isfinite(f) or f <= 0.0 or f > _MAX_LOCAL_COST_USD:
        return None
    return f


def safe_walk_suffix(root: Path, suffix: str) -> tuple[list[Path], bool]:
    """Explicit recursive os.scandir() traversal that NEVER suppresses DirEntry classification errors."""
    found: list[Path] = []
    complete = True
    if safe_path_status(root) != "dir":
        return [], False

    stack: list[Path] = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            complete = False
            continue
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                complete = False
                continue
            if is_dir:
                stack.append(Path(entry.path))
                continue
            if entry.name.endswith(suffix):
                try:
                    if entry.is_file(follow_symlinks=True):
                        found.append(Path(entry.path))
                except OSError:
                    complete = False
    found.sort()
    return found, complete


def safe_list_antigravity_transcripts(root: Path) -> tuple[list[Path], bool]:
    """Enumerate `<root>/*/.system_generated/logs/transcript.jsonl` without swallowing OS errors.

    Replaces `Path.glob()`, which silently suppresses `PermissionError`/`OSError` inside `os.scandir`.
    Uses explicit `safe_path_status()`, `os.scandir()`, and `os.stat()` so missing transcripts
    (`FileNotFoundError`/`NotADirectoryError`) are cleanly ignored while permission or I/O errors
    mark `complete = False`.
    """
    if safe_path_status(root) != "dir":
        return [], False
    found: list[Path] = []
    complete = True
    try:
        with os.scandir(root) as it:
            entries = list(it)
    except OSError:
        return [], False

    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=True):
                continue
        except OSError:
            complete = False
            continue
        cand = Path(entry.path) / ".system_generated" / "logs" / "transcript.jsonl"
        st = safe_path_status(cand)
        if st == "file":
            found.append(cand)
        elif st == "error":
            complete = False
    found.sort()
    return found, complete


@dataclass(slots=True)
class UsageEvent:
    event_id: str
    agent: str                # claude | codex | agy | agy:<profile> | opencode | ohmypi
    provider: str             # anthropic | openai | google | openrouter | ...
    model: str
    project_key: str
    project_name: str
    project_path: str
    session_id: str
    ts_ms: int                # Unix epoch milliseconds (UTC)
    input_tokens: int         # Fresh non-cached input tokens
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int        # Total billable output tokens (INCLUDES reasoning_tokens)
    reasoning_tokens: int     # Subset of output_tokens attributed to reasoning/thinking
    cost_usd: float | None
    cost_source: str          # reported | estimated | free | unpriced
    billing_mode: str         # plan | api | local | unknown
    source_file: str
    # Provenance and audit fields (defaults preserve backward compatibility)
    request_id: str = ""
    source_id: str = ""
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    pricing_version: str = ""
    schema_version: int = SCHEMA_VERSION
    data_quality_flags: str = ""
    rank_score: int = 0       # Internal observation completeness score for cross-file canonical selection
    reasoning_effort: str = ""

    def __post_init__(self) -> None:
        self.reasoning_effort = normalize_reasoning_effort(self.reasoning_effort)

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
        )


def extract_reasoning_effort(obj: dict, *keys: str) -> str:
    """Read the first nonblank native string field in precedence order."""
    for key in keys:
        if key in obj:
            label = normalize_reasoning_effort(obj.get(key))
            if label:
                return label
    return ""


def join_quality_flags(flags: Iterable[str]) -> str:
    """Canonical sorted comma-separated quality flags without duplicates or blanks."""
    uniq = sorted({f.strip() for f in flags if f and f.strip()})
    return ",".join(uniq)


def parse_timestamp_ms(value: object) -> int | None:
    """Parse ISO-8601 string or epoch seconds/milliseconds to UTC epoch ms."""
    ms, _ = parse_timestamp_ms_info(value)
    return ms


def parse_timestamp_ms_info(value: object) -> tuple[int | None, bool]:
    """Return (utc_epoch_ms, assumed_utc_from_naive_iso) safely without overflow exceptions."""
    if value is None or isinstance(value, bool):
        return None, False
    if isinstance(value, int):
        if value <= 0:
            return None, False
        ms = value if value >= 10**12 else value * 1000
        return (ms, False) if 0 < ms <= _MAX_EPOCH_MS else (None, False)
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0.0:
            return None, False
        ms_f = value if value >= 1e12 else value * 1000.0
        if not math.isfinite(ms_f) or ms_f > float(_MAX_EPOCH_MS):
            return None, False
        return int(ms_f), False
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None, False
        if s.isascii() and s.isdigit():
            if len(s) > 18:
                return None, False
            try:
                return parse_timestamp_ms_info(int(s))
            except ValueError:
                return None, False
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            naive = dt.tzinfo is None
            if naive:
                dt = dt.replace(tzinfo=timezone.utc)
            ts_f = dt.timestamp() * 1000.0
            if not math.isfinite(ts_f) or ts_f < 0.0 or ts_f > float(_MAX_EPOCH_MS):
                return None, False
            return int(ts_f), naive
        except (ValueError, OverflowError, OSError):
            return None, False
    return None, False


def safe_int(value: object) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if 0 < value <= _MAX_LOCAL_INT else 0
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0.0 or value > float(_MAX_LOCAL_INT):
            return 0
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if not s or len(s) > 24:
            return 0
        try:
            v = int(s)
            return v if 0 < v <= _MAX_LOCAL_INT else 0
        except ValueError:
            try:
                f = float(s)
                if not math.isfinite(f) or f <= 0.0 or f > float(_MAX_LOCAL_INT):
                    return 0
                return int(f)
            except (ValueError, OverflowError):
                return 0
    try:
        v = int(value)  # type: ignore[arg-type]
        return v if 0 < v <= _MAX_LOCAL_INT else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def infer_provider_from_model(model: str, default_provider: str) -> str:
    m = (model or "").lower()
    if "/" in m:
        prefix = m.split("/", 1)[0]
        if prefix in ("anthropic", "openai", "google", "deepseek", "xai", "nvidia", "moonshot", "qwen", "meta"):
            return prefix
    if m.startswith("claude"):
        return "anthropic"
    if m.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "openai"
    if m.startswith("gemini"):
        return "google"
    if m.startswith("deepseek"):
        return "deepseek"
    if m.startswith("grok"):
        return "xai"
    return default_provider
