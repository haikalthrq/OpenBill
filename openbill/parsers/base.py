"""Normalized usage event schema shared by all 5 agent parsers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
import os
import re
import stat
from pathlib import Path
from typing import Any, Iterable

from openbill.schema import SCHEMA_VERSION, normalize_reasoning_effort


_MAX_LOCAL_INT = 10**9              # 1B tokens/turn cap preventing 64-bit aggregate overflow
_MAX_LOCAL_COST_USD = 1e9           # $1B/turn cap preventing IEEE-754 aggregate overflow to inf
_MAX_EPOCH_MS = 4_102_444_800_000   # 2100-01-01T00:00:00Z
_MAX_DIAG_TOKENS = 100_000_000
_MAX_DIAG_MS = 86_400_000 * 7       # 7 days upper bound for duration/ttft metrics
_MAX_DIAG_MAP_ENTRIES = 32
_DIAG_TOKEN_RE = re.compile(r"^[a-z0-9._-]{1,32}$")
_DIAG_ROLE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_DIAG_NAME_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,64}$")
_SECRET_PREFIXES = (
    "sk-",
    "pk-",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "xoxb-",
    "xoxp-",
    "aiza",
    "ya29.",
    "eyj",
)
_SECRET_SUBSTRINGS = ("api_key", "apikey", "bearer")
_ALLOWED_ERROR_CATEGORIES = frozenset(
    {
        "rate_limit",
        "timeout",
        "auth",
        "network",
        "context_length",
        "tool_error",
        "refusal",
        "aborted",
        "http_4xx",
        "http_5xx",
        "parse_error",
        "unknown_error",
    }
)


def _looks_like_secret(value: str) -> bool:
    low = value.lower()
    if low.startswith(_SECRET_PREFIXES):
        return True
    return any(tok in low for tok in _SECRET_SUBSTRINGS)


def _diag_short_str(value: Any, *, allow_dot: bool = True) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip().lower()
    if not s or any(ch in s for ch in ("/", "\\", "@")) or any(ch.isspace() for ch in s):
        return None
    if _looks_like_secret(s):
        return None
    pat = _DIAG_TOKEN_RE if allow_dot else _DIAG_ROLE_RE
    return s if pat.fullmatch(s) else None


def _diag_int(value: Any, *, allow_zero: bool, max_val: int) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        v = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
        v = int(value)
    else:
        return None
    low = 0 if allow_zero else 1
    return v if low <= v <= max_val else None


def _diag_name_counts(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, int] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        name = k.strip()
        if not name or "/" in name or "\\" in name or "@" in name or ".." in name:
            continue
        if not _DIAG_NAME_RE.fullmatch(name) or _looks_like_secret(name):
            continue
        cnt = _diag_int(v, allow_zero=False, max_val=100_000)
        if cnt is None:
            continue
        out[name] = out.get(name, 0) + cnt
        if len(out) >= _MAX_DIAG_MAP_ENTRIES:
            break
    return out or None


def classify_error_category(val: Any) -> str | None:
    """Map an arbitrary error value to a safe, fixed categorical token (never leaks raw text)."""
    if val is None or val is False:
        return None
    if isinstance(val, bool):
        return "unknown_error" if val else None
    if isinstance(val, int):
        if val == 429:
            return "rate_limit"
        if val in (401, 403):
            return "auth"
        if val in (408, 504):
            return "timeout"
        if 400 <= val < 500:
            return "http_4xx"
        if 500 <= val < 600:
            return "http_5xx"
        return "unknown_error" if val != 0 else None
    if isinstance(val, dict):
        data_obj = val.get("data") if isinstance(val.get("data"), dict) else None
        status_sources = (val, data_obj) if data_obj is not None else (val,)
        for src in status_sources:
            for key in ("status", "statusCode", "status_code", "code"):
                if key in src and isinstance(src[key], (int, str)) and not isinstance(src[key], bool):
                    cat = classify_error_category(src[key])
                    if cat and cat != "unknown_error":
                        return cat
        parts: list[str] = []
        for key in ("type", "name", "error", "reason", "message"):
            v = val.get(key)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip())
        if data_obj is not None:
            for key in ("type", "name", "message", "responseBody"):
                v = data_obj.get(key)
                if isinstance(v, str) and v.strip():
                    parts.append(v.strip())
        if not parts:
            return "unknown_error" if val else None
        return classify_error_category(" ".join(parts))
    if isinstance(val, str):
        s = val.strip().lower()
        if not s:
            return None
        if s in _ALLOWED_ERROR_CATEGORIES:
            return s
        if s in ("429",) or any(tok in s for tok in ("rate_limit", "rate limit", "ratelimit", "too many requests", "quota", "throttl")):
            return "rate_limit"
        if s in ("408", "504") or any(tok in s for tok in ("timeout", "timed out", "timed_out", "deadline", "etimedout")):
            return "timeout"
        if s in ("401", "403") or any(tok in s for tok in ("auth", "unauthorized", "forbidden", "credential", "api key", "api_key", "permission denied")):
            return "auth"
        if any(tok in s for tok in ("context_length", "context length", "context_window", "context window", "too long", "token limit", "overflow", "model_context_window_exceeded")):
            return "context_length"
        if any(tok in s for tok in ("abort", "cancel", "interrupt", "stopped by user")):
            return "aborted"
        if any(tok in s for tok in ("network", "connection", "econn", "socket", "dns", "enotfound", "reset by peer", "eof")):
            return "network"
        if any(tok in s for tok in ("parse", "json", "syntax", "decode", "malformed")):
            return "parse_error"
        if any(tok in s for tok in ("refusal", "refused", "content_filter", "content filter")):
            return "refusal"
        if any(tok in s for tok in ("tool_error", "tool error", "tool_denial", "denial", "denied")):
            return "tool_error"
        if re.search(r"\b5\d{2}\b", s) or "http_5" in s or "server error" in s or "internal error" in s or "overloaded" in s:
            return "http_5xx"
        if re.search(r"\b4\d{2}\b", s) or "http_4" in s or "bad request" in s or "not found" in s:
            return "http_4xx"
        return "unknown_error"
    return "unknown_error"


def sanitize_event_diagnostics(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strictly allowlist and normalize sidecar diagnostic metadata (zero PII/raw text)."""
    if not isinstance(raw, dict) or not raw:
        return None
    out: dict[str, Any] = {}

    for key in ("speed", "service_tier", "inference_geo", "stop_reason", "tool_denial_kind"):
        val = _diag_short_str(raw.get(key))
        if val is not None:
            out[key] = val

    for key in ("agent_role", "agent_mode"):
        val = _diag_short_str(raw.get(key), allow_dot=False)
        if val is not None:
            out[key] = val

    ctx_win = _diag_int(raw.get("context_window"), allow_zero=False, max_val=_MAX_DIAG_TOKENS)
    if ctx_win is not None:
        out["context_window"] = ctx_win

    ctx_used = _diag_int(raw.get("context_used_tokens"), allow_zero=True, max_val=_MAX_DIAG_TOKENS)
    if ctx_used is not None:
        out["context_used_tokens"] = ctx_used

    for key in ("is_error", "turn_aborted", "is_sidechain", "has_parent"):
        if raw.get(key) is True:
            out[key] = True

    err_cat = classify_error_category(raw.get("error_category"))
    if err_cat is not None:
        out["error_category"] = err_cat

    tool_counts = _diag_name_counts(raw.get("tool_counts"))
    if tool_counts:
        out["tool_counts"] = tool_counts

    mcp_counts = _diag_name_counts(raw.get("mcp_server_counts"))
    if mcp_counts:
        out["mcp_server_counts"] = mcp_counts

    for key in ("thinking_duration_ms", "duration_ms", "ttft_ms"):
        ms = _diag_int(raw.get(key), allow_zero=True, max_val=_MAX_DIAG_MS)
        if ms is not None:
            out[key] = ms

    return out or None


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
    diagnostics: dict[str, Any] | None = None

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
