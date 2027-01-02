"""Provider capability registry, quota-group attribution, and cost-basis classification."""

from __future__ import annotations

import re
from typing import Any

# Metric availability statuses
STATUS_MEASURED = "measured"
STATUS_UNAVAILABLE = "unavailable"
STATUS_ESTIMATED = "estimated"
STATUS_UNKNOWN = "unknown"

# Data quality flags for null/unavailable optional telemetry fields
FLAG_REASONING_UNAVAILABLE = "reasoning_unavailable"
FLAG_REASONING_UNREPORTED = "reasoning_unreported"
FLAG_CACHE_WRITE_UNAVAILABLE = "cache_write_unavailable"
FLAG_CACHE_WRITE_UNREPORTED = "cache_write_unreported"
FLAG_CACHE_READ_UNREPORTED = "cache_read_unreported"

_METRIC_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cache_write_ttl_split",
    "reasoning_tokens",
    "reasoning_effort",
    "context_window",
    "tool_activity",
    "error_abort",
    "quota_visibility",
    "cost_reporting",
)

_DEFAULT_SOURCE_KINDS: dict[str, str] = {
    "antigravity": "transcript",
    "claude": "jsonl",
    "codex": "rollout",
    "opencode": "sqlite",
    "ohmypi": "jsonl",
}

PROVIDER_CAPABILITIES: dict[tuple[str, str], dict[str, Any]] = {
    ("antigravity", "transcript"): {
        "input_tokens": STATUS_MEASURED,
        "output_tokens": STATUS_MEASURED,
        "cache_read_tokens": STATUS_MEASURED,
        "cache_write_tokens": STATUS_UNAVAILABLE,
        "cache_write_ttl_split": STATUS_UNAVAILABLE,
        "reasoning_tokens": STATUS_UNAVAILABLE,
        "reasoning_effort": STATUS_ESTIMATED,
        "context_window": STATUS_UNAVAILABLE,
        "tool_activity": STATUS_MEASURED,
        "error_abort": STATUS_MEASURED,
        "quota_visibility": STATUS_MEASURED,
        "cost_reporting": STATUS_UNAVAILABLE,
    },
    ("antigravity", "cli_json"): {
        "input_tokens": STATUS_MEASURED,
        "output_tokens": STATUS_MEASURED,
        "cache_read_tokens": STATUS_MEASURED,
        "cache_write_tokens": STATUS_UNKNOWN,
        "cache_write_ttl_split": STATUS_UNKNOWN,
        "reasoning_tokens": STATUS_MEASURED,
        "reasoning_effort": STATUS_ESTIMATED,
        "context_window": STATUS_UNKNOWN,
        "tool_activity": STATUS_UNKNOWN,
        "error_abort": STATUS_UNKNOWN,
        "quota_visibility": STATUS_MEASURED,
        "cost_reporting": STATUS_UNAVAILABLE,
        "ingested_by_parser": False,
    },
    ("claude", "jsonl"): {
        "input_tokens": STATUS_MEASURED,
        "output_tokens": STATUS_MEASURED,
        "cache_read_tokens": STATUS_MEASURED,
        "cache_write_tokens": STATUS_MEASURED,
        "cache_write_ttl_split": STATUS_MEASURED,
        "reasoning_tokens": STATUS_MEASURED,
        "reasoning_effort": STATUS_MEASURED,
        "context_window": STATUS_UNAVAILABLE,
        "tool_activity": STATUS_MEASURED,
        "error_abort": STATUS_MEASURED,
        "quota_visibility": STATUS_MEASURED,
        "cost_reporting": STATUS_MEASURED,
    },
    ("codex", "rollout"): {
        "input_tokens": STATUS_MEASURED,
        "output_tokens": STATUS_MEASURED,
        "cache_read_tokens": STATUS_MEASURED,
        "cache_write_tokens": STATUS_MEASURED,
        "cache_write_ttl_split": STATUS_UNAVAILABLE,
        "reasoning_tokens": STATUS_MEASURED,
        "reasoning_effort": STATUS_MEASURED,
        "context_window": STATUS_MEASURED,
        "tool_activity": STATUS_MEASURED,
        "error_abort": STATUS_MEASURED,
        "quota_visibility": STATUS_MEASURED,
        "cost_reporting": STATUS_UNAVAILABLE,
    },
    ("opencode", "sqlite"): {
        "input_tokens": STATUS_MEASURED,
        "output_tokens": STATUS_MEASURED,
        "cache_read_tokens": STATUS_MEASURED,
        "cache_write_tokens": STATUS_MEASURED,
        "cache_write_ttl_split": STATUS_UNAVAILABLE,
        "reasoning_tokens": STATUS_MEASURED,
        "reasoning_effort": STATUS_MEASURED,
        "context_window": STATUS_UNAVAILABLE,
        "tool_activity": STATUS_MEASURED,
        "error_abort": STATUS_MEASURED,
        "quota_visibility": STATUS_ESTIMATED,
        "cost_reporting": STATUS_MEASURED,
    },
    ("ohmypi", "jsonl"): {
        "input_tokens": STATUS_MEASURED,
        "output_tokens": STATUS_MEASURED,
        "cache_read_tokens": STATUS_MEASURED,
        "cache_write_tokens": STATUS_MEASURED,
        "cache_write_ttl_split": STATUS_UNAVAILABLE,
        "reasoning_tokens": STATUS_MEASURED,
        "reasoning_effort": STATUS_MEASURED,
        "context_window": STATUS_MEASURED,
        "tool_activity": STATUS_MEASURED,
        "error_abort": STATUS_MEASURED,
        "quota_visibility": STATUS_MEASURED,
        "cost_reporting": STATUS_MEASURED,
    },
}


def normalize_engine(agent: str | None) -> str:
    """Normalize an agent or profile-scoped agent ID to its canonical engine key."""
    raw = (agent or "").strip().lower()
    if not raw:
        return "unknown"
    if raw == "agy" or raw == "antigravity" or raw.startswith("agy:") or raw.startswith("antigravity:"):
        return "antigravity"
    if raw == "codex" or raw.startswith("codex:"):
        return "codex"
    if raw == "claude" or raw.startswith("claude:"):
        return "claude"
    if raw == "opencode" or raw.startswith("opencode:"):
        return "opencode"
    if raw == "ohmypi" or raw == "omp" or raw.startswith("ohmypi:"):
        return "ohmypi"
    return raw


def get_engine_capabilities(agent: str | None, source_kind: str | None = None) -> dict[str, Any]:
    """Return capability metadata for `(engine, source_kind)` with unknown fallback."""
    eng = normalize_engine(agent)
    sk = (source_kind or _DEFAULT_SOURCE_KINDS.get(eng, "unknown")).strip().lower() or "unknown"
    entry = PROVIDER_CAPABILITIES.get((eng, sk))
    if entry is None:
        return {
            "known": False,
            "engine": eng,
            "source_kind": sk,
            "metrics": {field: STATUS_UNKNOWN for field in _METRIC_FIELDS},
            "ingested_by_parser": False,
        }
    return {
        "known": True,
        "engine": eng,
        "source_kind": sk,
        "metrics": {k: v for k, v in entry.items() if k != "ingested_by_parser"},
        "ingested_by_parser": bool(entry.get("ingested_by_parser", True)),
    }


def resolve_quota_group(
    agent: str | None,
    provider: str = "",
    model: str = "",
    billing_mode: str = "unknown",
    account_key: str | None = None,
) -> dict[str, Any]:
    """Resolve the quota pool for a usage event without cross-provider misattribution."""
    eng = normalize_engine(agent)
    prov = (provider or "").strip().lower()
    mod = (model or "").strip()
    bm = (billing_mode or "unknown").strip().lower() or "unknown"

    if eng == "antigravity":
        qg = "antigravity"
    elif bm == "api":
        qg = "api_metered"
    elif eng == "claude" and bm == "plan":
        qg = "claude"
    elif eng == "codex" and bm == "plan":
        qg = "codex"
    elif eng == "opencode" and bm == "plan":
        qg = "opencode_plan"
    elif eng == "ohmypi" and bm == "plan":
        qg = "ohmypi_plan"
    else:
        qg = "unknown"

    return {
        "engine": eng,
        "provider": prov,
        "model": mod,
        "account_key": account_key,
        "billing_mode": bm,
        "quota_group": qg,
    }


def normalize_antigravity_pool_key(group_name: str | None) -> str:
    name = (group_name or "").strip()
    if not name:
        return ""
    lowered = name.lower()
    if "gemini" in lowered:
        return "antigravity:gemini"
    if "claude" in lowered or "gpt" in lowered:
        return "antigravity:claude_gpt"
    slug = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_")
    return f"antigravity:{slug}"


def resolve_antigravity_event_pool(model: str | None, provider: str | None = None) -> str | None:
    mod = (model or "").strip().lower()
    if "gemini" in mod:
        return "antigravity:gemini"
    if any(token in mod for token in ("claude", "anthropic", "gpt", "openai")):
        return "antigravity:claude_gpt"
    return None


def classify_cost_basis(billing_mode: str | None, cost_source: str | None) -> str:
    """Classify the accounting basis of an event's cost without conflating estimates with bills."""
    bm = (billing_mode or "unknown").strip().lower()
    cs = (cost_source or "unknown").strip().lower()
    if cs == "unpriced":
        return "unpriced"
    if cs == "reported":
        if bm == "api":
            return "actual_billed"
        if bm == "plan":
            return "plan_reported"
        return "reported_unknown_billing"
    if cs == "estimated":
        if bm == "api":
            return "api_estimated"  # NEVER actual_billed!
        if bm == "plan":
            return "plan_equivalent"
        return "estimated_unknown_billing"
    return "unknown"


def export_capability_registry() -> dict[str, Any]:
    """Export the full capability registry as a JSON-serializable dict."""
    return {
        "statuses": [
            STATUS_MEASURED,
            STATUS_UNAVAILABLE,
            STATUS_ESTIMATED,
            STATUS_UNKNOWN,
        ],
        "engines": {
            f"{engine}:{source_kind}": get_engine_capabilities(engine, source_kind)
            for engine, source_kind in PROVIDER_CAPABILITIES
        },
    }
