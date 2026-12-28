"""Model pricing catalog (USD per 1M tokens) and spend estimation.

Distinguishes real API-billed spend vs plan-equivalent API value (subscriptions),
inspired by OpenMausBot's usage-insights billing split.

Pricing source of truth: official provider public API documentation (Anthropic,
OpenAI, Google Gemini, DeepSeek) audited December 28, 2026.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math


PRICING_VERSION = "2026-12-28.2"

# Effective-date cutoffs (UTC epoch milliseconds) verified from official provider documentation:
# - Gemini 4 Argon introductory pricing: through Nov 30, 2026 UTC (standard effective Dec 1, 2026).
# - Gemini 3.8 Flash promotional pricing: through Dec 31, 2026 UTC (standard effective Jan 1, 2027).
_GEMINI_4_ARGON_INTRO_END_MS = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp() * 1000)
_GEMINI_38_PROMO_END_MS = int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


@dataclass(frozen=True)
class ModelRate:
    input_per_m: float
    output_per_m: float
    cache_read_per_m: float
    cache_write_per_m: float
    cache_write_1h_per_m: float | None = None
    long_context_threshold: int | None = None
    long_input_per_m: float | None = None
    long_output_per_m: float | None = None
    long_cache_read_per_m: float | None = None
    long_cache_write_per_m: float | None = None
    long_cache_write_1h_per_m: float | None = None


# Explicit sentinel/placeholder models that must ALWAYS stay unpriced (never hit a family catchall).
_UNPRICED_MODELS = frozenset({
    "",
    "unknown",
    "<synthetic>",
    "antigravity",
    "gemini-antigravity",
    "antigravity-placeholder",
})


# Prefix-ordered catalog: longest / most-specific prefixes first.
# Rates are standard public API USD per 1M tokens (official docs as of Dec 2026).
DEFAULT_RATES: tuple[tuple[str, ModelRate], ...] = (
    # Anthropic Claude 5.x (official: Opus 5.5/5.6 $4/$20, Sonnet 5.5/5.6 $2/$10, Haiku 5.5 tiered at 100K)
    ("claude-opus-5-6", ModelRate(4.0, 20.0, 0.20, 5.00, cache_write_1h_per_m=8.00)),
    ("claude-opus-5.6", ModelRate(4.0, 20.0, 0.20, 5.00, cache_write_1h_per_m=8.00)),
    ("claude-opus-5-5", ModelRate(4.0, 20.0, 0.20, 5.00, cache_write_1h_per_m=8.00)),
    ("claude-opus-5.5", ModelRate(4.0, 20.0, 0.20, 5.00, cache_write_1h_per_m=8.00)),
    ("claude-opus-5", ModelRate(4.0, 20.0, 0.20, 5.00, cache_write_1h_per_m=8.00)),
    ("claude-sonnet-5-6", ModelRate(2.0, 10.0, 0.10, 2.50, cache_write_1h_per_m=4.00)),
    ("claude-sonnet-5.6", ModelRate(2.0, 10.0, 0.10, 2.50, cache_write_1h_per_m=4.00)),
    ("claude-sonnet-5-5", ModelRate(2.0, 10.0, 0.10, 2.50, cache_write_1h_per_m=4.00)),
    ("claude-sonnet-5.5", ModelRate(2.0, 10.0, 0.10, 2.50, cache_write_1h_per_m=4.00)),
    ("claude-sonnet-5", ModelRate(2.0, 10.0, 0.10, 2.50, cache_write_1h_per_m=4.00)),
    (
        "claude-haiku-5",
        ModelRate(
            0.10,
            0.50,
            0.01,
            0.125,
            cache_write_1h_per_m=0.20,
            long_context_threshold=100_000,
            long_input_per_m=0.50,
            long_output_per_m=2.50,
            long_cache_read_per_m=0.05,
            long_cache_write_per_m=0.625,
            long_cache_write_1h_per_m=1.00,
        ),
    ),
    # Anthropic Claude 4.x & 3.x (Opus 4.5+ $5/$25; Opus 4.0/4.1/3 legacy $15/$75)
    ("claude-opus-4-8", ModelRate(5.0, 25.0, 0.50, 6.25, cache_write_1h_per_m=10.0)),
    ("claude-opus-4-7", ModelRate(5.0, 25.0, 0.50, 6.25, cache_write_1h_per_m=10.0)),
    ("claude-opus-4-6", ModelRate(5.0, 25.0, 0.50, 6.25, cache_write_1h_per_m=10.0)),
    ("claude-opus-4-5", ModelRate(5.0, 25.0, 0.50, 6.25, cache_write_1h_per_m=10.0)),
    ("claude-opus-4-1", ModelRate(15.0, 75.0, 1.50, 18.75, cache_write_1h_per_m=30.0)),
    ("claude-opus-4-0", ModelRate(15.0, 75.0, 1.50, 18.75, cache_write_1h_per_m=30.0)),
    ("claude-opus-4", ModelRate(15.0, 75.0, 1.50, 18.75, cache_write_1h_per_m=30.0)),
    ("claude-3-opus", ModelRate(15.0, 75.0, 1.50, 18.75, cache_write_1h_per_m=30.0)),
    ("claude-sonnet-4", ModelRate(3.0, 15.0, 0.30, 3.75, cache_write_1h_per_m=6.00)),
    ("claude-3-7-sonnet", ModelRate(3.0, 15.0, 0.30, 3.75, cache_write_1h_per_m=6.00)),
    ("claude-3-5-sonnet", ModelRate(3.0, 15.0, 0.30, 3.75, cache_write_1h_per_m=6.00)),
    ("claude-haiku-4", ModelRate(1.0, 5.0, 0.10, 1.25, cache_write_1h_per_m=2.00)),
    ("claude-3-5-haiku", ModelRate(0.80, 4.0, 0.08, 1.00, cache_write_1h_per_m=1.60)),
    # OpenAI GPT-6.x & GPT-5.x (official: 272K context cliff, 30m / extended cache writes)
    (
        "gpt-6.3-astra",
        ModelRate(
            8.0, 40.0, 0.40, 10.0, cache_write_1h_per_m=20.0,
            long_context_threshold=272_000, long_input_per_m=16.0, long_output_per_m=60.0,
            long_cache_read_per_m=0.80, long_cache_write_per_m=20.0, long_cache_write_1h_per_m=40.0,
        ),
    ),
    (
        "gpt-6.2-astra",
        ModelRate(
            8.0, 40.0, 0.40, 10.0, cache_write_1h_per_m=20.0,
            long_context_threshold=272_000, long_input_per_m=16.0, long_output_per_m=60.0,
            long_cache_read_per_m=0.80, long_cache_write_per_m=20.0, long_cache_write_1h_per_m=40.0,
        ),
    ),
    (
        "gpt-6-astra",
        ModelRate(
            10.0, 50.0, 1.00, 12.50, cache_write_1h_per_m=25.0,
            long_context_threshold=272_000, long_input_per_m=20.0, long_output_per_m=75.0,
            long_cache_read_per_m=2.00, long_cache_write_per_m=25.0, long_cache_write_1h_per_m=50.0,
        ),
    ),
    (
        "gpt-6.2-sol",
        ModelRate(
            2.0, 10.0, 0.20, 2.50, cache_write_1h_per_m=5.0,
            long_context_threshold=272_000, long_input_per_m=4.0, long_output_per_m=15.0,
            long_cache_read_per_m=0.40, long_cache_write_per_m=5.0, long_cache_write_1h_per_m=10.0,
        ),
    ),
    (
        "gpt-6.1-sol",
        ModelRate(
            2.0, 10.0, 0.20, 2.50, cache_write_1h_per_m=5.0,
            long_context_threshold=272_000, long_input_per_m=4.0, long_output_per_m=15.0,
            long_cache_read_per_m=0.40, long_cache_write_per_m=5.0, long_cache_write_1h_per_m=10.0,
        ),
    ),
    (
        "gpt-6-sol",
        ModelRate(
            2.0, 10.0, 0.20, 2.50, cache_write_1h_per_m=5.0,
            long_context_threshold=272_000, long_input_per_m=4.0, long_output_per_m=15.0,
            long_cache_read_per_m=0.40, long_cache_write_per_m=5.0, long_cache_write_1h_per_m=10.0,
        ),
    ),
    (
        "gpt-6.1-terra",
        ModelRate(
            1.0, 5.0, 0.05, 1.25, cache_write_1h_per_m=2.50,
            long_context_threshold=272_000, long_input_per_m=2.0, long_output_per_m=7.5,
            long_cache_read_per_m=0.10, long_cache_write_per_m=2.50, long_cache_write_1h_per_m=5.0,
        ),
    ),
    (
        "gpt-6-terra",
        ModelRate(
            1.0, 5.0, 0.05, 1.25, cache_write_1h_per_m=2.50,
            long_context_threshold=272_000, long_input_per_m=2.0, long_output_per_m=7.5,
            long_cache_read_per_m=0.10, long_cache_write_per_m=2.50, long_cache_write_1h_per_m=5.0,
        ),
    ),
    (
        "gpt-6-luna",
        ModelRate(
            0.10, 0.50, 0.01, 0.125, cache_write_1h_per_m=0.25,
            long_context_threshold=272_000, long_input_per_m=0.20, long_output_per_m=0.75,
            long_cache_read_per_m=0.02, long_cache_write_per_m=0.25, long_cache_write_1h_per_m=0.50,
        ),
    ),
    (
        "gpt-5.6-luna",
        ModelRate(
            0.20, 1.20, 0.02, 0.25, cache_write_1h_per_m=0.50,
            long_context_threshold=272_000, long_input_per_m=0.40, long_output_per_m=1.80,
            long_cache_read_per_m=0.04, long_cache_write_per_m=0.50, long_cache_write_1h_per_m=1.00,
        ),
    ),
    (
        "gpt-5.6-terra",
        ModelRate(
            2.0, 12.0, 0.20, 2.50, cache_write_1h_per_m=5.0,
            long_context_threshold=272_000, long_input_per_m=4.0, long_output_per_m=18.0,
            long_cache_read_per_m=0.40, long_cache_write_per_m=5.0, long_cache_write_1h_per_m=10.0,
        ),
    ),
    (
        "gpt-5.6-sol",
        ModelRate(
            5.0, 30.0, 0.50, 6.25, cache_write_1h_per_m=12.50,
            long_context_threshold=272_000, long_input_per_m=10.0, long_output_per_m=45.0,
            long_cache_read_per_m=1.00, long_cache_write_per_m=12.50, long_cache_write_1h_per_m=25.0,
        ),
    ),
    # Official OpenAI alias: bare `gpt-5.6` aliases `gpt-5.6-sol` (placed after luna & terra!)
    (
        "gpt-5.6",
        ModelRate(
            5.0, 30.0, 0.50, 6.25, cache_write_1h_per_m=12.50,
            long_context_threshold=272_000, long_input_per_m=10.0, long_output_per_m=45.0,
            long_cache_read_per_m=1.00, long_cache_write_per_m=12.50, long_cache_write_1h_per_m=25.0,
        ),
    ),
    ("gpt-5.5", ModelRate(5.0, 30.0, 0.50, 6.25)),
    ("gpt-5.4-mini", ModelRate(0.40, 2.00, 0.04, 0.40)),
    ("gpt-5.4", ModelRate(2.50, 15.0, 0.25, 2.50)),
    ("gpt-5.3-codex", ModelRate(1.75, 14.0, 0.175, 1.75)),
    ("gpt-5-codex", ModelRate(1.50, 10.0, 0.15, 1.50)),
    ("gpt-5-mini", ModelRate(0.25, 2.00, 0.025, 0.25)),
    ("gpt-5-nano", ModelRate(0.05, 0.40, 0.005, 0.05)),
    ("gpt-5", ModelRate(1.25, 10.0, 0.125, 1.25)),
    ("gpt-4.1-mini", ModelRate(0.40, 1.60, 0.10, 0.40)),
    ("gpt-4.1-nano", ModelRate(0.10, 0.40, 0.025, 0.10)),
    ("gpt-4.1", ModelRate(2.00, 8.00, 0.50, 2.00)),
    ("gpt-4o-mini", ModelRate(0.15, 0.60, 0.075, 0.15)),
    ("gpt-4o", ModelRate(2.50, 10.0, 1.25, 2.50)),
    ("o3-mini", ModelRate(1.10, 4.40, 0.55, 1.10)),
    ("o3", ModelRate(2.00, 8.00, 0.50, 2.00)),
    ("o4-mini", ModelRate(1.10, 4.40, 0.275, 1.10)),
    ("codex", ModelRate(1.50, 10.0, 0.15, 1.50)),
    # Google Gemini & Antigravity family (official 2026 docs, effective-dated)
    ("gemini-4-carbon", ModelRate(4.00, 20.0, 0.20, 4.00)),
    ("gemini-4-argon", ModelRate(4.00, 20.0, 0.20, 4.00)),  # intro $2/$10/$0.10 through Nov 30, 2026 via ts_ms
    ("gemini-4-neon", ModelRate(3.00, 15.0, 0.15, 3.00)),
    ("gemini-pro-orchestrator-neon", ModelRate(3.00, 15.0, 0.15, 3.00)),
    ("gemini-4-hydrogen", ModelRate(1.50, 7.50, 0.075, 1.50)),
    ("gemini-helium", ModelRate(1.50, 7.50, 0.075, 1.50)),
    ("gemini-3.8-flash", ModelRate(1.50, 7.50, 0.15, 1.50)),  # promo $0.75/$3.75/$0.075 through Dec 31, 2026 via ts_ms
    ("gemini-3.5-flash", ModelRate(1.50, 9.00, 0.15, 1.50)),
    ("gemini-3-pro", ModelRate(2.00, 12.0, 0.20, 2.00)),
    ("gemini-3-flash", ModelRate(0.50, 3.00, 0.05, 0.50)),
    (
        "gemini-2.5-pro",
        ModelRate(
            1.25, 10.0, 0.125, 1.25,
            long_context_threshold=200_000, long_input_per_m=2.50, long_output_per_m=15.0,
            long_cache_read_per_m=0.25, long_cache_write_per_m=2.50,
        ),
    ),
    ("gemini-2.5-flash", ModelRate(0.30, 2.50, 0.03, 0.30)),
    ("gemini-2.0-flash", ModelRate(0.10, 0.40, 0.025, 0.10)),
    # DeepSeek V4 (official peak/off-peak UTC schedule: Mon-Fri 01:00-04:00 & 06:00-10:00 UTC peak, else 0.5x)
    ("deepseek-v4-pro", ModelRate(1.32, 3.96, 0.044, 1.32)),
    ("deepseek-v4.1-flash", ModelRate(0.30, 1.20, 0.006, 0.30)),
    ("deepseek-v4-flash", ModelRate(0.30, 1.20, 0.006, 0.30)),
    ("deepseek-flash", ModelRate(0.30, 1.20, 0.006, 0.30)),
    ("deepseek-r1", ModelRate(0.55, 2.19, 0.14, 0.55)),
    ("deepseek-v3", ModelRate(0.27, 1.10, 0.07, 0.27)),
    ("deepseek-chat", ModelRate(0.27, 1.10, 0.07, 0.27)),
    ("kimi", ModelRate(0.60, 2.50, 0.15, 0.60)),
    ("qwen", ModelRate(0.40, 1.20, 0.08, 0.40)),
    ("grok", ModelRate(3.00, 15.0, 0.75, 3.00)),
    ("llama", ModelRate(0.20, 0.60, 0.05, 0.20)),
    ("nemotron", ModelRate(0.20, 0.60, 0.05, 0.20)),
)

_DEEPSEEK_TIME_BANDED = frozenset({"deepseek-v4-pro", "deepseek-v4.1-flash", "deepseek-v4-flash", "deepseek-flash"})


def is_deepseek_offpeak(ts_ms: int) -> bool:
    """Official DeepSeek UTC schedule: Peak is Mon-Fri 01:00-04:00 & 06:00-10:00 UTC; all else is Off-Peak (50%)."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    if dt.weekday() >= 5:  # Saturday, Sunday
        return True
    hr = dt.hour
    in_peak = (1 <= hr < 4) or (6 <= hr < 10)
    return not in_peak


def custom_pricing_fingerprint(custom_pricing: dict[str, dict[str, float]] | None) -> str:
    """Stable short fingerprint of user custom_pricing overrides for cache invalidation."""
    if not custom_pricing:
        return "none"
    canonical = json.dumps(custom_pricing, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def is_free_model(model: str) -> bool:
    """Check raw model identifier BEFORE stripping provider path segments."""
    raw = (model or "").strip().lower()
    if not raw:
        return False
    return raw.endswith(("-free", ":free", "/free"))


def normalize_model_key(model: str) -> str:
    """Strip provider prefixes like 'openai/' or 'anthropic/' and lowercase."""
    m = (model or "").strip().lower()
    if "/" in m:
        m = m.rsplit("/", 1)[-1]
    return m


def _prefix_matches(key: str, prefix: str) -> bool:
    if key == prefix:
        return True
    if not key.startswith(prefix):
        return False
    nxt = key[len(prefix)]
    return nxt in ("-", ".", "_", ":", "@", " ")


def _safe_rate_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        f = float(val)
    except OverflowError:
        return None
    if not math.isfinite(f) or f < 0.0 or f > 1e9:
        return None
    return f


def lookup_rate(
    model: str,
    custom_pricing: dict[str, dict[str, float]] | None = None,
    *,
    ts_ms: int | None = None,
) -> ModelRate | None:
    raw = (model or "").strip().lower()
    key = normalize_model_key(model)
    if not key or key.startswith("model_placeholder") or key in _UNPRICED_MODELS:
        return None

    if custom_pricing:
        ordered = sorted(
            custom_pricing.items(),
            key=lambda kv: (kv[0].strip().lower() in (raw, key), len(kv[0].strip())),
            reverse=True,
        )
        for prefix_raw, spec in ordered:
            if not isinstance(spec, dict):
                continue
            prefix = prefix_raw.strip().lower()
            if not prefix:
                continue
            if raw == prefix or key == prefix or key.startswith(prefix) or raw.startswith(prefix):
                in_r = _safe_rate_float(spec.get("input", 0.0))
                out_r = _safe_rate_float(spec.get("output", 0.0))
                cr_r = _safe_rate_float(spec.get("cache_read", 0.0))
                cw5_r = _safe_rate_float(spec.get("cache_write", spec.get("cache_write_5m", 0.0)))
                cw1h_raw = spec.get("cache_write_1h")
                cw1h_r = None if cw1h_raw is None else _safe_rate_float(cw1h_raw)
                if None in (in_r, out_r, cr_r, cw5_r) or (cw1h_raw is not None and cw1h_r is None):
                    return None
                return ModelRate(
                    input_per_m=in_r,
                    output_per_m=out_r,
                    cache_read_per_m=cr_r,
                    cache_write_per_m=cw5_r,
                    cache_write_1h_per_m=cw1h_r,
                )

    for prefix, rate in DEFAULT_RATES:
        if _prefix_matches(key, prefix):
            if prefix == "gemini-4-argon" and ts_ms is not None and ts_ms < _GEMINI_4_ARGON_INTRO_END_MS:
                return ModelRate(2.00, 10.0, 0.10, 2.00)
            if prefix == "gemini-3.8-flash" and ts_ms is not None and ts_ms < _GEMINI_38_PROMO_END_MS:
                return ModelRate(0.75, 3.75, 0.075, 0.75)
            if prefix in _DEEPSEEK_TIME_BANDED and ts_ms is not None and is_deepseek_offpeak(ts_ms):
                return ModelRate(
                    round(rate.input_per_m * 0.5, 6),
                    round(rate.output_per_m * 0.5, 6),
                    round(rate.cache_read_per_m * 0.5, 6),
                    round(rate.cache_write_per_m * 0.5, 6),
                )
            return rate
    return None


def estimate_cost_usd(
    model: str,
    fresh_input: int,
    cache_read: int,
    cache_write: int,
    output: int,
    reasoning: int = 0,
    reported_cost_usd: float | None = None,
    custom_pricing: dict[str, dict[str, float]] | None = None,
    *,
    cache_write_5m: int | None = None,
    cache_write_1h: int | None = None,
    speed: str | None = None,
    service_tier: str | None = None,
    inference_geo: str | None = None,
    ts_ms: int | None = None,
) -> tuple[float | None, str]:
    """Return (cost_usd, cost_source).

    Contract:
    - `output` is normalized to billable output INCLUDING reasoning; we still guard with
      `max(output, reasoning)` if an upstream record reports `output < reasoning`.
    - When `cache_write_5m` / `cache_write_1h` are supplied, extended cache writes are billed
      at `rate.cache_write_1h_per_m` (when defined) instead of the standard cache-write rate.
    - Returns `(None, "unpriced")` when no verified rate exists; never coerces unknown to 0.0.
    """
    if reported_cost_usd is not None and not isinstance(reported_cost_usd, bool):
        try:
            rep_f = float(reported_cost_usd)
        except OverflowError:
            rep_f = float("nan")
        if math.isfinite(rep_f) and 0.0 < rep_f <= 1e9:
            return round(rep_f, 8), "reported"

    if is_free_model(model):
        return 0.0, "free"

    rate = lookup_rate(model, custom_pricing, ts_ms=ts_ms)
    if rate is None:
        return None, "unpriced"

    fin = max(0, int(fresh_input))
    cr = max(0, int(cache_read))
    cw_total = max(0, int(cache_write))
    billable_output = max(0, max(int(output), int(reasoning)))
    if max(fin, cr, cw_total, billable_output) > 10**12:
        return None, "unpriced"
    total_prompt = fin + cr + cw_total

    use_long = bool(
        rate.long_context_threshold is not None
        and total_prompt > rate.long_context_threshold
    )
    in_rate = rate.long_input_per_m if (use_long and rate.long_input_per_m is not None) else rate.input_per_m
    out_rate = rate.long_output_per_m if (use_long and rate.long_output_per_m is not None) else rate.output_per_m
    cr_rate = rate.long_cache_read_per_m if (use_long and rate.long_cache_read_per_m is not None) else rate.cache_read_per_m
    cw5_rate = rate.long_cache_write_per_m if (use_long and rate.long_cache_write_per_m is not None) else rate.cache_write_per_m
    cw1h_base = (
        rate.long_cache_write_1h_per_m
        if (use_long and rate.long_cache_write_1h_per_m is not None)
        else rate.cache_write_1h_per_m
    )
    cw1h_rate = cw1h_base if cw1h_base is not None else cw5_rate

    try:
        if cache_write_5m is not None or cache_write_1h is not None:
            cw5 = max(0, int(cache_write_5m or 0))
            cw1h = max(0, int(cache_write_1h or 0))
            if max(cw5, cw1h) > 10**12:
                return None, "unpriced"
            unsplit = max(0, cw_total - cw5 - cw1h)
            cw_cost = ((cw5 + unsplit) * cw5_rate) + (cw1h * cw1h_rate)
        else:
            cw_cost = cw_total * cw5_rate

        usd = (
            (fin * in_rate)
            + (cr * cr_rate)
            + cw_cost
            + (billable_output * out_rate)
        ) / 1_000_000.0
    except OverflowError:
        return None, "unpriced"

    multiplier = 1.0
    sp = (speed or "").strip().lower()
    st = (service_tier or "").strip().lower()
    geo = (inference_geo or "").strip().lower()

    if sp == "fast":
        multiplier *= 2.0
    elif sp in ("ultrafast", "ultra_fast"):
        multiplier *= 3.0

    if st in ("batch", "flex"):
        multiplier *= 0.5
    elif st == "priority" and sp != "fast":
        multiplier *= 2.0

    if geo == "us" and normalize_model_key(model).startswith("claude-"):
        multiplier *= 1.1

    final_usd = usd * multiplier
    if not math.isfinite(final_usd) or final_usd < 0.0 or final_usd > 1e9:
        return None, "unpriced"
    return round(final_usd, 8), "estimated"
