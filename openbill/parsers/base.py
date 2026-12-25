"""Normalized usage event schema shared by all 5 agent parsers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(slots=True)
class UsageEvent:
    event_id: str
    agent: str                # claude | codex | agy | opencode | ohmypi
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
    output_tokens: int
    reasoning_tokens: int
    cost_usd: float | None
    cost_source: str          # reported | estimated | unpriced
    billing_mode: str         # plan | api | local
    source_file: str

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
        )


def parse_timestamp_ms(value: object) -> int | None:
    """Parse ISO-8601 string or epoch seconds/milliseconds to UTC epoch ms."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return None
        return int(num if num >= 1e12 else num * 1000)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        if s.isdigit():
            return parse_timestamp_ms(int(s))
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def safe_int(value: object) -> int:
    try:
        v = int(value)  # type: ignore[arg-type]
        return v if v > 0 else 0
    except (TypeError, ValueError):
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
