"""Pure quota history, recent-burn and hybrid pacing helpers (no I/O, no external dependencies)."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from openbill.capabilities import normalize_antigravity_pool_key, normalize_engine


FIVE_HOUR_SEC = 5 * 3600
WEEKLY_SEC = 7 * 86400
MAX_WINDOW_DURATION_SEC = 366 * 86400
RESET_JITTER_MS = 15 * 60_000
MAX_FUTURE_SKEW_MS = 15 * 60_000
# Realistic epoch bounds, far inside SQLite's signed 64-bit integer range
MIN_VALID_TS_MS = 1_577_836_800_000  # 2020-01-01 UTC
MAX_VALID_TS_MS = 4_102_444_800_000  # 2100-01-01 UTC
RECENT_LOOKBACK_MS = {"5h": 90 * 60_000, "weekly": 24 * 3600_000}
RECENT_MIN_SPAN_MS = {"5h": 10 * 60_000, "weekly": 30 * 60_000}
HYBRID_MAX_WEIGHT = {"5h": 0.55, "weekly": 0.40}
WARMUP_MS = {"5h": 15 * 60_000, "weekly": 2 * 3600_000}

# `(provider field, window_kind)` pairs that carry an actionable quota window
QUOTA_WINDOWS = (("fiveHour", "5h"), ("weekly", "weekly"))

# WSL cards report "live-cli"; hyphens are normalized before matching
_HISTORY_SOURCES = ("live_cli", "cached_cli", "local_log")
_PROFILE_PREFIXES = ("agy:", "codex:")
# Mirrors EMAIL_RE in web/app.js
_EMAIL_RE = re.compile(
    r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
)


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def _valid_ts_ms(value: Any, *, max_ms: int | None = None) -> int | None:
    """Epoch milliseconds within the accepted bounds (and not after `max_ms`), else None."""
    num = _finite(value)
    if num is None or not MIN_VALID_TS_MS <= num <= MAX_VALID_TS_MS:
        return None
    if max_ms is not None and num > max_ms:
        return None
    return int(num)


def _parse_ms(value: Any) -> int | None:
    """Unbounded parse of an ISO-8601 or epoch value; pass the result through `_valid_ts_ms`."""
    # Imported here: the parsers package imports storage, which imports this module
    from openbill.parsers.base import parse_timestamp_ms

    if isinstance(value, bool):
        return None
    try:
        return parse_timestamp_ms(value)
    except (OverflowError, ValueError, OSError):
        return None


def is_utf8_text(value: Any, *, non_empty: bool = False) -> bool:
    """True when `value` is a UTF-8 encodable string (no unpaired surrogates)."""
    if not isinstance(value, str):
        return False
    if non_empty and not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def valid_window_duration_sec(value: Any, fallback: int | None = None) -> int | None:
    """Positive, finite, bounded window duration in seconds (rejects bools and overflow)."""
    num = _finite(value)
    if num is None or num <= 0 or num > MAX_WINDOW_DURATION_SEC:
        return fallback
    return int(num)


def _norm_text(value: Any) -> str:
    return value.strip().lower() if is_utf8_text(value) else ""


def quota_account_key(node_id: str, agent: str, account: dict[str, Any] | None) -> str:
    """History identity: the signed-in account when it has a real email, otherwise the node."""
    raw = str(agent or "").strip()
    prefix = next((p for p in _PROFILE_PREFIXES if raw.startswith(p)), None)
    if prefix:
        norm_agent = f"{prefix}{raw[len(prefix):].strip()}"
    else:
        norm_agent = raw.lower()
    acc = account if isinstance(account, dict) else {}
    email = _norm_text(acc.get("email"))
    if not _EMAIL_RE.fullmatch(email):
        return json.dumps(["node2", str(node_id), norm_agent], separators=(",", ":"))
    org, workspace, subscription = (_norm_text(acc.get(k)) for k in ("org", "workspace", "subscription"))
    return json.dumps(["acct2", norm_agent, email, org, workspace, subscription], separators=(",", ":"))


def is_account_key(key: str) -> bool:
    """True for keys that identify a signed-in account (shareable across nodes)."""
    return key.startswith('["acct2",')


def canonical_percent(value: float) -> float:
    return round(min(100.0, max(0.0, value)), 2)


def extract_history_samples(
    providers: list[dict[str, Any]], *, fallback_observed_ms: int | None = None
) -> list[dict[str, Any]]:
    """Turn quota provider cards into history samples; malformed or non-actionable readings are skipped.

    A card without a valid reading time is skipped unless `fallback_observed_ms` gives a real acquisition time.
    """
    samples: list[dict[str, Any]] = []
    for p in providers:
        if not isinstance(p, dict) or p.get("billingKind") == "api":
            continue
        source = p.get("source")
        if not is_utf8_text(source, non_empty=True) or source.replace("-", "_") not in _HISTORY_SOURCES:
            continue
        node_id, agent = p.get("nodeId"), p.get("agent")
        if not is_utf8_text(node_id, non_empty=True) or not is_utf8_text(agent, non_empty=True):
            continue

        stamps = (p.get("observedAt"), p.get("fetchedAt"))
        if _norm_text(p.get("nodeRole")) == "wsl":
            stamps = stamps[::-1]  # same preference as the frontend's readingTimestamp
        parsed = (_valid_ts_ms(_parse_ms(stamp)) for stamp in stamps)
        observed_ms = next((ms for ms in parsed if ms is not None), _valid_ts_ms(fallback_observed_ms))
        if observed_ms is None:
            continue

        account_key = quota_account_key(node_id, agent, p.get("account"))
        for field, window_kind in QUOTA_WINDOWS:
            win = p.get(field)
            if not isinstance(win, dict) or not win.get("available") or win.get("resetDue"):
                continue
            raw_resets = _parse_ms(win.get("resetsAt"))
            if raw_resets is not None and raw_resets <= observed_ms:
                continue
            resets_at_ms = _valid_ts_ms(raw_resets)
            used = _finite(win.get("usedPercent"))
            if used is None:
                remaining = _finite(win.get("remainingPercent"))
                if remaining is None:
                    continue
                used = 100.0 - remaining
            samples.append({
                "node_id": node_id,
                "agent": agent,
                "account_key": account_key,
                "window_kind": window_kind,
                "observed_ms": observed_ms,
                "used_percent": canonical_percent(used),
                "resets_at_ms": resets_at_ms,
                "source": source,
                "quota_group": "",
            })
        groups = p.get("groups")
        if normalize_engine(agent) == "antigravity" and isinstance(groups, list):
            for group in groups:
                if not isinstance(group, dict):
                    continue
                quota_group = normalize_antigravity_pool_key(group.get("name"))
                for field, window_kind in QUOTA_WINDOWS:
                    win = group.get(field)
                    if not isinstance(win, dict) or not win.get("available") or win.get("resetDue"):
                        continue
                    raw_resets = _parse_ms(win.get("resetsAt"))
                    if raw_resets is not None and raw_resets <= observed_ms:
                        continue
                    resets_at_ms = _valid_ts_ms(raw_resets)
                    used = _finite(win.get("usedPercent"))
                    if used is None:
                        remaining = _finite(win.get("remainingPercent"))
                        if remaining is None:
                            continue
                        used = 100.0 - remaining
                    samples.append({
                        "node_id": node_id, "agent": agent, "account_key": account_key,
                        "window_kind": window_kind, "observed_ms": observed_ms,
                        "used_percent": canonical_percent(used), "resets_at_ms": resets_at_ms,
                        "source": source, "quota_group": quota_group,
                    })
    return samples


def compute_recent_burn(
    samples: list[dict[str, Any]],
    *,
    window_kind: str,
    current_used_percent: float,
    current_observed_ms: int,
    current_resets_at_ms: int | None,
    scope: str = "node",
) -> dict[str, Any] | None:
    """Consumption rate over the recent lookback, restricted to the current reset cycle."""
    current_used = _finite(current_used_percent)
    current_observed = _valid_ts_ms(current_observed_ms)
    if current_used is None or not 0.0 <= current_used <= 100.0 or current_observed is None:
        return None

    rows: list[tuple[int, float, dict[str, Any]]] = []
    for s in samples:
        observed = _valid_ts_ms(s.get("observed_ms"), max_ms=current_observed)
        used = _finite(s.get("used_percent"))
        if observed is not None and used is not None and 0.0 <= used <= 100.0:
            rows.append((observed, used, s))
    rows.sort(key=lambda row: row[0], reverse=True)

    floor_ms = current_observed - RECENT_LOOKBACK_MS[window_kind]
    ref_resets = _valid_ts_ms(current_resets_at_ms)
    prev_resets = ref_resets
    kept: list[tuple[int, float]] = []
    running_min = current_used
    for observed, used, s in rows:
        if observed < floor_ms:
            break
        raw_resets = _finite(s.get("resets_at_ms"))
        # A cycle that had already elapsed at the current observation is an older one
        if raw_resets is not None and raw_resets <= current_observed:
            break
        resets = _valid_ts_ms(raw_resets)
        if resets is not None:
            if ref_resets is None:
                ref_resets = resets
            elif abs(resets - ref_resets) > RESET_JITTER_MS:
                break
            elif prev_resets is not None and abs(resets - prev_resets) > RESET_JITTER_MS:
                break
            prev_resets = resets
        # Usage only grows within a cycle, so a clearly higher earlier value means a reset happened in between
        if used > running_min + 2.0:
            break
        running_min = min(running_min, used)
        kept.append((observed, used))

    if not kept:
        return None
    anchor_ms, anchor_used = kept[-1]
    span_ms = current_observed - anchor_ms
    if span_ms < RECENT_MIN_SPAN_MS[window_kind]:
        return None
    delta = max(0.0, current_used - anchor_used)
    has_current = any(observed == current_observed for observed, _ in kept)
    return {
        "ratePerHour": round(delta / (span_ms / 3_600_000.0), 4),
        "deltaPercent": round(delta, 2),
        "spanMs": int(span_ms),
        "sampleCount": len(kept) + (0 if has_current else 1),
        "fromMs": anchor_ms,
        "toMs": current_observed,
        "scope": scope,
    }


def _static_tier(left: float) -> str:
    if left < 20:
        return "critical"
    if left < 50:
        return "low"
    if left < 75:
        return "normal"
    return "safe"


def evaluate_window_pacing(
    *,
    window_kind: str,
    left_pct: float | None,
    resets_at_ms: int | None,
    observed_ms: int | None,
    now_ms: int,
    window_duration_sec: int | None = None,
    recent_burn: dict[str, Any] | None = None,
    reset_due: bool = False,
) -> dict[str, Any]:
    """Reference implementation of the 4-tier hybrid pacing verdict.

    Rates are percent of the window per hour; `pace` is relative to spending 100% evenly over the window.
    `tier` is None when there is no actionable reading (unknown allowance, or the window already reset).
    """
    result: dict[str, Any] = {
        "pace": None,
        "budgetRatePerHour": None,
        "runwayMs": None,
        "projectedLeftAtReset": None,
        "willLastFull": None,
        "coverageRatio": None,
        "tier": None,
        "method": "static",
    }
    left = _finite(left_pct)
    now = _valid_ts_ms(now_ms)
    raw_resets = _finite(resets_at_ms)
    if left is None or now is None or reset_due or (raw_resets is not None and raw_resets <= now):
        return result
    resets = _valid_ts_ms(raw_resets)
    left = min(100.0, max(0.0, left))
    used = 100.0 - left

    default_duration = FIVE_HOUR_SEC if window_kind == "5h" else WEEKLY_SEC
    duration_sec = valid_window_duration_sec(window_duration_sec, default_duration) or default_duration
    duration_ms = float(duration_sec) * 1000.0

    remaining_ms: float | None = None
    rem_at_ref_ms: float | None = None
    elapsed_ms: float | None = None
    avg_rate: float | None = None
    if resets is not None:
        remaining_ms = resets - now
        # Anchor at the reading time: a cached snapshot says nothing about consumption since then
        observed = _valid_ts_ms(observed_ms)
        ref_ms = now if observed is None else min(now, observed)
        rem_at_ref_ms = resets - ref_ms
        elapsed_ms = min(duration_ms, max(0.0, ref_ms - (resets - duration_ms)))
        if elapsed_ms > 0 and (elapsed_ms >= WARMUP_MS[window_kind] or used >= 15):
            avg_rate = used / (elapsed_ms / 3_600_000.0)

    recent_rate: float | None = None
    weight = 0.0
    if recent_burn:
        rate = _finite(recent_burn.get("ratePerHour"))
        span = _finite(recent_burn.get("spanMs"))
        to_ms = _finite(recent_burn.get("toMs"))
        lookback = RECENT_LOOKBACK_MS[window_kind]
        valid = rate is not None and rate >= 0 and span is not None and span > 0
        if valid and to_ms is not None and now - to_ms <= 2 * lookback:
            recent_rate = rate
            max_weight = HYBRID_MAX_WEIGHT[window_kind]
            weight = min(max_weight, span / lookback * max_weight)

    effective: float | None = None
    method = "static"
    if resets is not None:
        if recent_rate is not None and avg_rate is not None:
            effective, method = weight * recent_rate + (1 - weight) * avg_rate, "hybrid"
        elif recent_rate is not None:
            effective, method = recent_rate, "recent"
        elif avg_rate is not None:
            effective, method = avg_rate, "window"

    if rem_at_ref_ms is not None:
        remaining_h = rem_at_ref_ms / 3_600_000.0
        result["budgetRatePerHour"] = round(left / remaining_h, 4)
        if effective is not None:
            projected = left - effective * remaining_h
            result["pace"] = round(effective / (100.0 / (duration_ms / 3_600_000.0)), 2)
            result["projectedLeftAtReset"] = round(projected, 2)
            result["willLastFull"] = projected >= 0
            if effective > 0:
                runway_ms = left / effective * 3_600_000.0
                result["runwayMs"] = int(runway_ms)
                result["coverageRatio"] = round(runway_ms / rem_at_ref_ms, 4)

    early = (
        elapsed_ms is not None
        and elapsed_ms < WARMUP_MS[window_kind]
        and used < 15
        and recent_rate is None
    )
    if left <= 0 or (left <= 5 and remaining_ms is not None and remaining_ms > 15 * 60_000):
        tier = "critical"
    elif used == 0:
        tier, method = "safe", "early"
    elif early:
        tier = "safe" if left >= 70 else "normal" if left >= 50 else _static_tier(left)
        method = "early"
    elif effective is None:
        tier, method = _static_tier(left), "static"
    else:
        # Decide on unrounded values
        remaining_h = rem_at_ref_ms / 3_600_000.0
        projected = left - effective * remaining_h
        pace = effective * (duration_ms / 3_600_000.0) / 100.0
        if projected >= 0:
            if left <= 10 and projected < 5:
                tier = "low"
            elif projected >= 20 and pace <= 0.85:
                tier = "safe"
            else:
                tier = "normal"
        else:
            runway_ms = left / effective * 3_600_000.0
            short_runway = runway_ms < (45 * 60_000 if window_kind == "5h" else 12 * 3600_000)
            critical = runway_ms / rem_at_ref_ms < 0.60 or pace > 1.50 or short_runway
            tier = "critical" if critical else "low"

    result["tier"] = tier
    result["method"] = method
    return result
