"""Model pricing catalog (USD per 1M tokens) and spend estimation.

Distinguishes real API-billed spend vs plan-equivalent API value (subscriptions),
inspired by OpenMausBot's usage-insights billing split.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelRate:
    input_per_m: float
    output_per_m: float
    cache_read_per_m: float
    cache_write_per_m: float


# Prefix-ordered catalog: first matching prefix wins (longest/most-specific first).
# Rates are standard public API USD per 1M tokens (approximate for equivalent value on plans).
DEFAULT_RATES: tuple[tuple[str, ModelRate], ...] = (
    # Anthropic Claude family
    ("claude-opus-5", ModelRate(15.0, 75.0, 1.50, 18.75)),
    ("claude-opus-4", ModelRate(15.0, 75.0, 1.50, 18.75)),
    ("claude-3-opus", ModelRate(15.0, 75.0, 1.50, 18.75)),
    ("claude-sonnet-5", ModelRate(3.0, 15.0, 0.30, 3.75)),
    ("claude-sonnet-4", ModelRate(3.0, 15.0, 0.30, 3.75)),
    ("claude-3-7-sonnet", ModelRate(3.0, 15.0, 0.30, 3.75)),
    ("claude-3-5-sonnet", ModelRate(3.0, 15.0, 0.30, 3.75)),
    ("claude-haiku-4", ModelRate(1.0, 5.0, 0.10, 1.25)),
    ("claude-3-5-haiku", ModelRate(0.80, 4.0, 0.08, 1.00)),
    ("claude-opus", ModelRate(15.0, 75.0, 1.50, 18.75)),
    ("claude-sonnet", ModelRate(3.0, 15.0, 0.30, 3.75)),
    ("claude-haiku", ModelRate(1.0, 5.0, 0.10, 1.25)),
    # OpenAI / Codex family
    ("gpt-6.3", ModelRate(2.50, 15.0, 0.25, 2.50)),
    ("gpt-6.2", ModelRate(2.50, 15.0, 0.25, 2.50)),
    ("gpt-6.1", ModelRate(2.00, 12.0, 0.20, 2.00)),
    ("gpt-6", ModelRate(2.00, 12.0, 0.20, 2.00)),
    ("gpt-5.6", ModelRate(1.75, 14.0, 0.175, 1.75)),
    ("gpt-5.4-mini", ModelRate(0.40, 2.00, 0.04, 0.40)),
    ("gpt-5.4", ModelRate(2.50, 15.0, 0.25, 2.50)),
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
    # Google Gemini & Antigravity family
    ("gemini-4-neon", ModelRate(2.50, 15.0, 0.25, 2.50)),
    ("gemini-4-hydrogen", ModelRate(2.00, 12.0, 0.20, 2.00)),
    ("gemini-4-carbon", ModelRate(0.50, 3.00, 0.05, 0.50)),
    ("gemini-4-argon", ModelRate(1.25, 10.0, 0.125, 1.25)),
    ("gemini-helium", ModelRate(0.30, 2.50, 0.03, 0.30)),
    ("gemini-3-pro", ModelRate(2.00, 12.0, 0.20, 2.00)),
    ("gemini-3-flash", ModelRate(0.50, 3.00, 0.05, 0.50)),
    ("gemini-2.5-pro", ModelRate(1.25, 10.0, 0.125, 1.25)),
    ("gemini-2.5-flash", ModelRate(0.30, 2.50, 0.03, 0.30)),
    ("gemini-2.0-flash", ModelRate(0.10, 0.40, 0.025, 0.10)),
    ("gemini", ModelRate(1.25, 10.0, 0.125, 1.25)),
    # DeepSeek / Qwen / Kimi / Llama / Grok / Open-weight common models
    ("deepseek-r1", ModelRate(0.55, 2.19, 0.14, 0.55)),
    ("deepseek", ModelRate(0.27, 1.10, 0.07, 0.27)),
    ("kimi", ModelRate(0.60, 2.50, 0.15, 0.60)),
    ("qwen", ModelRate(0.40, 1.20, 0.08, 0.40)),
    ("grok", ModelRate(3.00, 15.0, 0.75, 3.00)),
    ("llama", ModelRate(0.20, 0.60, 0.05, 0.20)),
    ("nemotron", ModelRate(0.20, 0.60, 0.05, 0.20)),
)


def normalize_model_key(model: str) -> str:
    """Strip provider prefixes like 'openai/' or 'anthropic/' and lowercase."""
    m = (model or "").strip().lower()
    if "/" in m:
        m = m.rsplit("/", 1)[-1]
    return m


def lookup_rate(model: str, custom_pricing: dict[str, dict[str, float]] | None = None) -> ModelRate | None:
    key = normalize_model_key(model)
    if not key or key.startswith("model_placeholder") or key in ("unknown", "<synthetic>"):
        return None

    if custom_pricing:
        for prefix, spec in custom_pricing.items():
            if key == prefix.lower() or key.startswith(prefix.lower()):
                return ModelRate(
                    input_per_m=float(spec.get("input", 0.0)),
                    output_per_m=float(spec.get("output", 0.0)),
                    cache_read_per_m=float(spec.get("cache_read", 0.0)),
                    cache_write_per_m=float(spec.get("cache_write", 0.0)),
                )

    for prefix, rate in DEFAULT_RATES:
        if key.startswith(prefix):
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
) -> tuple[float | None, str]:
    """Return (cost_usd, cost_source).

    Note: `output` already includes `reasoning` for Anthropic/OpenAI/Gemini billing unless
    output == 0 and reasoning > 0; we bill max(output, reasoning) if output < reasoning.
    """
    if reported_cost_usd is not None and reported_cost_usd > 0:
        return round(float(reported_cost_usd), 8), "reported"

    norm_key = normalize_model_key(model)
    if norm_key.endswith(("-free", ":free", "/free")):
        return 0.0, "free"

    rate = lookup_rate(model, custom_pricing)
    if rate is None:
        return None, "unpriced"

    billable_output = max(output, reasoning)
    usd = (
        (max(0, fresh_input) * rate.input_per_m)
        + (max(0, cache_read) * rate.cache_read_per_m)
        + (max(0, cache_write) * rate.cache_write_per_m)
        + (max(0, billable_output) * rate.output_per_m)
    ) / 1_000_000.0
    return round(usd, 8), "estimated"
