"""Phase 1 zero-LLM deterministic diagnostics engine for OpenBill.

Pure Python, zero-I/O, 0-LLM-inference analytics operating solely on existing
`usage_events` dicts and `quota_history` dicts. All outputs are strictly JSON
safe (`allow_nan=False`), privacy-safe (no `project_path`, redacted emails, no
raw error strings), and epistemically honest about correlation vs. causation.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import math
from typing import Any

from openbill.capabilities import (
    FLAG_CACHE_READ_UNREPORTED,
    FLAG_CACHE_WRITE_UNAVAILABLE,
    FLAG_CACHE_WRITE_UNREPORTED,
    FLAG_REASONING_UNAVAILABLE,
    FLAG_REASONING_UNREPORTED,
    classify_cost_basis,
    normalize_engine,
    resolve_quota_group,
)
from openbill.pricing import lookup_rate


_FIVE_MIN_MS = 300_000
_ONE_HOUR_MS = 3_600_000
_RESET_DRIFT_TOLERANCE_MS = 60_000
_ROBUST_Z_THRESHOLD = 3.5
_MAX_ITEMS = 25
_MAX_FRAGMENTED_PROJECTS = 10
_MAX_QUOTA_ATTRIBUTIONS = 10


def _finite_round(value: float | int | None, ndigits: int = 4) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, ndigits)


def _safe_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(f) or f <= 0:
        return 0
    return int(f)


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    return f


def _parse_flags(event: dict[str, Any]) -> set[str]:
    raw = event.get("data_quality_flags")
    if not raw:
        return set()
    return {f.strip() for f in str(raw).split(",") if f.strip()}


def _project_name(event: dict[str, Any]) -> str:
    name = str(event.get("project_name") or "").strip()
    return name or "unknown"


def _redact_account_key(account_key: Any) -> str | None:
    if account_key is None:
        return None
    raw = str(account_key).strip()
    if not raw:
        return None
    if "@" in raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        return f"acct:{digest}"
    return raw


def _hash_account_alias(account_key: Any) -> str | None:
    if account_key is None:
        return None
    raw = str(account_key).strip()
    if not raw:
        return None
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"acct:{digest}"


def _session_key(ev: dict[str, Any], sid: str) -> tuple[str, str, str]:
    return (
        str(ev.get("node_id") or ""),
        str(ev.get("agent") or "").lower(),
        sid,
    )


def _utc_day(ts_ms: int) -> str | None:
    if ts_ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None


def _event_tokens(event: dict[str, Any]) -> tuple[int, int, int, int, int]:
    """Return `(fresh_input, cache_read, cache_write, output, prompt_total)`."""
    fresh_in = _safe_int(event.get("input_tokens"))
    cache_read = _safe_int(event.get("cache_read_tokens"))
    cache_write = _safe_int(event.get("cache_write_tokens"))
    output = _safe_int(event.get("output_tokens"))
    prompt_total = fresh_in + cache_read + cache_write
    return fresh_in, cache_read, cache_write, output, prompt_total


def _median(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


def _mad(vals: list[float], med: float) -> float:
    if not vals:
        return 0.0
    return _median([abs(v - med) for v in vals])


def _percentile(sorted_vals: list[float], p: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    pos = (n - 1) * p
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _iqr(vals: list[float]) -> float:
    if len(vals) < 2:
        return 0.0
    s = sorted(vals)
    return max(0.0, _percentile(s, 0.75) - _percentile(s, 0.25))


def _evaluate_robust_z(value: float, med: float, mad: float, iqr: float) -> tuple[float | None, bool]:
    """Compute robust z-score with IQR and ratio fallbacks when MAD is zero."""
    if value <= med:
        return 0.0, False
    sigma = 1.4826 * mad
    if sigma > 0.0:
        z = (value - med) / sigma
        if not math.isfinite(z):
            return None, False
        return z, z >= _ROBUST_Z_THRESHOLD
    if iqr > 0.0:
        iqr_sigma = iqr / 1.349
        if iqr_sigma > 0.0:
            z = (value - med) / iqr_sigma
            if not math.isfinite(z):
                return None, False
            return z, z >= _ROBUST_Z_THRESHOLD
    if med > 0.0 and abs(value - med) > 0.0 and value >= med * 3.0:
        ratio = value / med
        if not math.isfinite(ratio):
            return None, False
        return ratio, True
    return 0.0, False


def _detect_scope_anomalies(
    scope: str,
    buckets: dict[str, dict[str, Any]],
    min_samples: int,
) -> dict[str, Any]:
    sample_count = len(buckets)
    if sample_count < min_samples:
        return {
            "status": "insufficient_data",
            "sampleCount": sample_count,
            "minSamplesRequired": min_samples,
            "items": [],
        }

    items: list[dict[str, Any]] = []
    keys = list(buckets.keys())

    metrics: list[tuple[str, list[tuple[str, float]], int]] = []
    for metric_name in ("tokensPerTurn", "totalTokens"):
        pairs = [(k, float(buckets[k][metric_name])) for k in keys]
        metrics.append((metric_name, pairs, 2 if metric_name == "tokensPerTurn" else 0))

    priced_pairs = [
        (k, float(buckets[k]["costUsd"]))
        for k in keys
        if buckets[k]["hasPriced"] and buckets[k]["costUsd"] is not None
    ]
    if len(priced_pairs) >= min_samples:
        metrics.append(("costUsd", priced_pairs, 4))

    for metric_name, pairs, round_digits in metrics:
        vals = [v for _, v in pairs if math.isfinite(v)]
        if len(vals) < min_samples:
            continue
        med = _median(vals)
        mad = _mad(vals, med)
        iqr = _iqr(vals)
        for key, observed in pairs:
            if not math.isfinite(observed) or observed <= med:
                continue
            robust_z, flagged = _evaluate_robust_z(observed, med, mad, iqr)
            if not flagged or robust_z is None:
                continue
            meta = buckets[key]
            item: dict[str, Any] = {
                "scope": scope,
                "key": key,
                "metric": metric_name,
                "indication": "elevated_consumption",
                "observed": _finite_round(observed, round_digits),
                "baselineMedian": _finite_round(med, round_digits),
                "baselineMad": _finite_round(mad, round_digits),
                "robustZ": _finite_round(robust_z, 4),
                "sampleCount": len(vals),
                "projectName": meta["projectName"],
                "agent": meta["agent"],
                "model": meta["model"],
            }
            if scope == "session" and "sessionId" in meta:
                item["sessionId"] = meta["sessionId"]
            items.append(item)

    items.sort(key=lambda r: (r["robustZ"] or 0.0, r["observed"] or 0.0), reverse=True)
    return {
        "status": "ok",
        "sampleCount": sample_count,
        "minSamplesRequired": min_samples,
        "items": items[:_MAX_ITEMS],
    }


def _most_common_str(counter: Counter[str], default: str = "unknown") -> str:
    if not counter:
        return default
    return counter.most_common(1)[0][0]


def analyze_adaptive_anomalies(
    events: list[dict[str, Any]],
    *,
    min_samples: int = 5,
) -> dict[str, Any]:
    """#1 Rolling Median/MAD anomaly detection with strict minimum sample-size gate."""
    gate = max(3, int(min_samples))

    session_acc: dict[str, dict[str, Any]] = {}
    daily_acc: dict[str, dict[str, Any]] = {}

    for ev in events:
        _, _, _, output, prompt_total = _event_tokens(ev)
        total_tok = prompt_total + output
        cost = _safe_float(ev.get("cost_usd"))
        has_cost = cost is not None and cost >= 0.0
        proj = _project_name(ev)
        agent = normalize_engine(ev.get("agent"))
        model = str(ev.get("model") or "").strip() or "unknown"

        sid = str(ev.get("session_id") or "").strip()
        if sid:
            s_node, s_raw_agent, s_sid = _session_key(ev, sid)
            s_key = f"{s_node}:{s_raw_agent}:{s_sid}"
            s_entry = session_acc.get(s_key)
            if s_entry is None:
                s_entry = {
                    "sessionId": s_sid,
                    "turns": 0,
                    "totalTokens": 0,
                    "costSum": 0.0,
                    "hasPriced": False,
                    "projects": Counter(),
                    "agents": Counter(),
                    "models": Counter(),
                }
                session_acc[s_key] = s_entry
            s_entry["turns"] += 1
            s_entry["totalTokens"] += total_tok
            if has_cost and cost is not None:
                s_entry["costSum"] += cost
                s_entry["hasPriced"] = True
            s_entry["projects"][proj] += 1
            s_entry["agents"][agent] += 1
            s_entry["models"][model] += 1

        day = _utc_day(_safe_int(ev.get("ts_ms")))
        if day is not None:
            d_entry = daily_acc.get(day)
            if d_entry is None:
                d_entry = {
                    "turns": 0,
                    "totalTokens": 0,
                    "costSum": 0.0,
                    "hasPriced": False,
                    "projects": Counter(),
                    "agents": Counter(),
                    "models": Counter(),
                }
                daily_acc[day] = d_entry
            d_entry["turns"] += 1
            d_entry["totalTokens"] += total_tok
            if has_cost and cost is not None:
                d_entry["costSum"] += cost
                d_entry["hasPriced"] = True
            d_entry["projects"][proj] += 1
            d_entry["agents"][agent] += 1
            d_entry["models"][model] += 1

    def _finalize(acc: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for key, entry in acc.items():
            turns = max(1, entry["turns"])
            rec: dict[str, Any] = {
                "turns": entry["turns"],
                "totalTokens": entry["totalTokens"],
                "tokensPerTurn": entry["totalTokens"] / turns,
                "costUsd": entry["costSum"] if entry["hasPriced"] else None,
                "hasPriced": entry["hasPriced"],
                "projectName": _most_common_str(entry["projects"]),
                "agent": _most_common_str(entry["agents"]),
                "model": _most_common_str(entry["models"]),
            }
            if "sessionId" in entry:
                rec["sessionId"] = entry["sessionId"]
            out[key] = rec
        return out

    sessions_res = _detect_scope_anomalies("session", _finalize(session_acc), gate)
    daily_res = _detect_scope_anomalies("daily", _finalize(daily_acc), gate)

    overall_status = (
        "insufficient_data"
        if sessions_res["status"] == "insufficient_data" and daily_res["status"] == "insufficient_data"
        else "ok"
    )
    return {
        "status": overall_status,
        "minSamplesRequired": gate,
        "sessions": sessions_res,
        "daily": daily_res,
        "epistemicNote": (
            "Anomali berbasis median/MAD hanya menandai lonjakan konsumsi relatif terhadap "
            "baseline lokal dan tidak membuktikan pemborosan atau bug tanpa konteks tugas."
        ),
    }


def analyze_cache_diagnostics(events: list[dict[str, Any]]) -> dict[str, Any]:
    """#2 Cache efficiency diagnostics and #9 session fragmentation analysis."""
    excluded_unreported = 0
    total_cache_read = 0
    total_prompt = 0
    post_first_cache_read = 0
    post_first_prompt = 0
    first_turn_count = 0
    post_first_turn_count = 0
    idle_gap_5m_misses = 0
    idle_gap_1h_misses = 0

    all_by_session: dict[tuple[str, str, str], list[tuple[int, int, dict[str, Any]]]] = defaultdict(list)

    for idx, ev in enumerate(events):
        ts_ms = _safe_int(ev.get("ts_ms"))
        sid = str(ev.get("session_id") or "").strip()
        if sid:
            all_by_session[_session_key(ev, sid)].append((ts_ms, idx, ev))

        flags = _parse_flags(ev)
        if FLAG_CACHE_READ_UNREPORTED in flags:
            excluded_unreported += 1
            continue

        _, cache_read, _, _, prompt_total = _event_tokens(ev)
        total_cache_read += cache_read
        total_prompt += prompt_total

    short_session_1h_ttl_count = 0
    short_session_1h_ttl_tokens = 0
    project_frag: dict[str, dict[str, Any]] = {}

    for _skey, rows in all_by_session.items():
        rows.sort(key=lambda r: (r[0], r[1]))
        prev_ts = 0
        prev_prompt = 0
        measurable_idx = 0
        for ts_ms, _, ev in rows:
            flags = _parse_flags(ev)
            if FLAG_CACHE_READ_UNREPORTED in flags:
                # Always advance prev_ts so unreported turns do not create false >5m idle gaps.
                prev_ts = ts_ms
                continue

            fresh_in, cache_read, cache_write, _, prompt_total = _event_tokens(ev)
            if measurable_idx == 0:
                first_turn_count += 1
            else:
                post_first_turn_count += 1
                post_first_cache_read += cache_read
                post_first_prompt += prompt_total
                gap_ms = ts_ms - prev_ts if (ts_ms > 0 and prev_ts > 0) else 0
                if (
                    gap_ms > _FIVE_MIN_MS
                    and prev_prompt > 0
                    and cache_read < 0.25 * prev_prompt
                    and (cache_write > 0 or fresh_in > 0.5 * prev_prompt)
                ):
                    idle_gap_5m_misses += 1
                    if gap_ms > _ONE_HOUR_MS:
                        idle_gap_1h_misses += 1
            measurable_idx += 1
            prev_ts = ts_ms
            prev_prompt = prompt_total

        first_ev = rows[0][2]
        valid_ts = [r[0] for r in rows if r[0] > 0]
        duration_ms = (max(valid_ts) - min(valid_ts)) if len(valid_ts) >= 2 else 0
        cw_1h_sum = sum(_safe_int(r[2].get("cache_write_1h_tokens")) for r in rows)
        if normalize_engine(first_ev.get("agent")) == "claude" and duration_ms < _FIVE_MIN_MS and cw_1h_sum > 0:
            short_session_1h_ttl_count += 1
            short_session_1h_ttl_tokens += cw_1h_sum

        proj = _project_name(first_ev)
        pf = project_frag.get(proj)
        if pf is None:
            pf = {
                "projectName": proj,
                "totalSessions": 0,
                "shortSessions": 0,
                "coldStartInputTokens": 0,
            }
            project_frag[proj] = pf
        pf["totalSessions"] += 1
        if len(rows) <= 2:
            pf["shortSessions"] += 1
            f_in, _, f_cw, _, _ = _event_tokens(first_ev)
            pf["coldStartInputTokens"] += f_in + f_cw

    fragmented_projects: list[dict[str, Any]] = []
    for pf in project_frag.values():
        total_sess = pf["totalSessions"]
        if total_sess < 2:
            continue
        short_sess = pf["shortSessions"]
        fragmented_projects.append(
            {
                "projectName": pf["projectName"],
                "totalSessions": total_sess,
                "shortSessions": short_sess,
                "shortSessionRatio": _finite_round(short_sess / total_sess, 4),
                "coldStartInputTokens": pf["coldStartInputTokens"],
            }
        )
    fragmented_projects.sort(
        key=lambda p: (p["shortSessionRatio"] or 0.0, p["shortSessions"], p["coldStartInputTokens"]),
        reverse=True,
    )

    overall_hit = _finite_round((total_cache_read / total_prompt) * 100.0, 2) if total_prompt > 0 else None
    post_first_hit = (
        _finite_round((post_first_cache_read / post_first_prompt) * 100.0, 2)
        if post_first_prompt > 0
        else None
    )

    return {
        "status": "ok" if (total_prompt > 0 or excluded_unreported > 0 or all_by_session) else "no_data",
        "excludedUnreportedTurns": excluded_unreported,
        "firstTurnCount": first_turn_count,
        "postFirstTurnCount": post_first_turn_count,
        "overallCacheHitPercent": overall_hit,
        "postFirstTurnCacheHitPercent": post_first_hit,
        "idleGap5mMisses": idle_gap_5m_misses,
        "idleGap1hMisses": idle_gap_1h_misses,
        "shortSession1hTtlCount": short_session_1h_ttl_count,
        "shortSession1hTtlTokens": short_session_1h_ttl_tokens,
        "fragmentedProjects": fragmented_projects[:_MAX_FRAGMENTED_PROJECTS],
        "epistemicNote": (
            "Cold start pada turn #1 dan sesi pendek untuk pertanyaan singkat adalah perilaku "
            "normal; rendahnya cache hit atau jeda idle tidak otomatis menandakan pemborosan."
        ),
    }


def analyze_context_growth(
    events: list[dict[str, Any]],
    *,
    custom_pricing: dict[str, dict[str, float]] | None = None,
) -> dict[str, Any]:
    """#3 Session context growth and long-context pricing cliff detection."""
    by_session: dict[tuple[str, str, str], list[tuple[int, int, dict[str, Any]]]] = defaultdict(list)
    for idx, ev in enumerate(events):
        sid = str(ev.get("session_id") or "").strip()
        if not sid:
            continue
        by_session[_session_key(ev, sid)].append((_safe_int(ev.get("ts_ms")), idx, ev))

    if not by_session:
        return {
            "status": "no_data",
            "sessionsAnalyzed": 0,
            "longContextCliffTurns": 0,
            "longContextCliffSessions": [],
            "topGrowingSessions": [],
            "epistemicNote": (
                "Pertumbuhan konteks dan melewati ambang long-context mencerminkan ukuran prompt "
                "yang diproses, bukan bukti otomatis bahwa konteks tersebut tidak diperlukan."
            ),
        }

    total_cliff_turns = 0
    cliff_sessions: list[dict[str, Any]] = []
    growing_sessions: list[dict[str, Any]] = []

    for (_node_id, _raw_agent, sid), rows in by_session.items():
        rows.sort(key=lambda r: (r[0], r[1]))
        prompts: list[int] = []
        session_cliff_turns = 0
        cliff_threshold: int | None = None
        projects: Counter[str] = Counter()
        agents: Counter[str] = Counter()
        models: Counter[str] = Counter()

        for ts_ms, _, ev in rows:
            _, _, _, _, prompt_tok = _event_tokens(ev)
            prompts.append(prompt_tok)
            model = str(ev.get("model") or "").strip() or "unknown"
            projects[_project_name(ev)] += 1
            agents[normalize_engine(ev.get("agent"))] += 1
            models[model] += 1

            rate = lookup_rate(model, custom_pricing, ts_ms=ts_ms if ts_ms > 0 else None)
            if (
                rate is not None
                and rate.long_context_threshold is not None
                and prompt_tok > rate.long_context_threshold
            ):
                total_cliff_turns += 1
                session_cliff_turns += 1
                if cliff_threshold is None or rate.long_context_threshold < cliff_threshold:
                    cliff_threshold = rate.long_context_threshold

        turns = len(prompts)
        start_prompt = prompts[0]
        peak_prompt = max(prompts)
        avg_prompt = sum(prompts) / turns
        growth_per_turn = (peak_prompt - start_prompt) / max(turns - 1, 1)
        proj_name = _most_common_str(projects)
        agent_name = _most_common_str(agents)
        model_name = _most_common_str(models)

        growing_sessions.append(
            {
                "sessionId": sid,
                "turns": turns,
                "startPromptTokens": start_prompt,
                "peakPromptTokens": peak_prompt,
                "avgPromptTokens": _finite_round(avg_prompt, 2),
                "growthPerTurn": _finite_round(growth_per_turn, 2),
                "projectName": proj_name,
                "agent": agent_name,
                "model": model_name,
            }
        )

        if session_cliff_turns > 0 and cliff_threshold is not None:
            cliff_sessions.append(
                {
                    "sessionId": sid,
                    "threshold": cliff_threshold,
                    "peakPromptTokens": peak_prompt,
                    "cliffTurns": session_cliff_turns,
                    "projectName": proj_name,
                    "agent": agent_name,
                    "model": model_name,
                }
            )

    cliff_sessions.sort(key=lambda s: (s["cliffTurns"], s["peakPromptTokens"]), reverse=True)
    growing_sessions.sort(
        key=lambda s: (s["growthPerTurn"] or 0.0, s["peakPromptTokens"]),
        reverse=True,
    )

    return {
        "status": "ok",
        "sessionsAnalyzed": len(by_session),
        "longContextCliffTurns": total_cliff_turns,
        "longContextCliffSessions": cliff_sessions[:_MAX_ITEMS],
        "topGrowingSessions": growing_sessions[:_MAX_ITEMS],
        "epistemicNote": (
            "Pertumbuhan konteks dan melewati ambang long-context mencerminkan ukuran prompt "
            "yang diproses, bukan bukti otomatis bahwa konteks tersebut tidak diperlukan."
        ),
    }


def analyze_data_integrity(events: list[dict[str, Any]]) -> dict[str, Any]:
    """#5 Data integrity, telemetry coverage flags, and accounting cost-basis audit."""
    flag_counts: dict[str, int] = {
        FLAG_REASONING_UNAVAILABLE: 0,
        FLAG_REASONING_UNREPORTED: 0,
        FLAG_CACHE_WRITE_UNAVAILABLE: 0,
        FLAG_CACHE_WRITE_UNREPORTED: 0,
        FLAG_CACHE_READ_UNREPORTED: 0,
        "unpriced_model": 0,
        "fork_lineage_unified": 0,
        "codex_counter_reset": 0,
        "token_count_clamped": 0,
    }

    actual_billed_usd = 0.0
    actual_billed_turns = 0
    api_estimated_usd = 0.0
    api_estimated_turns = 0
    plan_equivalent_usd = 0.0
    plan_equivalent_turns = 0
    plan_reported_usd = 0.0
    plan_reported_turns = 0
    unpriced_turns = 0
    unknown_billing_turns = 0

    for ev in events:
        flags = _parse_flags(ev)
        for flag in flags:
            if flag in flag_counts:
                flag_counts[flag] += 1

        basis = classify_cost_basis(ev.get("billing_mode"), ev.get("cost_source"))
        cost = _safe_float(ev.get("cost_usd"))
        valid_cost = cost if (cost is not None and cost >= 0.0) else 0.0

        if basis == "actual_billed":
            actual_billed_turns += 1
            actual_billed_usd += valid_cost
        elif basis == "api_estimated":
            api_estimated_turns += 1
            api_estimated_usd += valid_cost
        elif basis == "plan_equivalent":
            plan_equivalent_turns += 1
            plan_equivalent_usd += valid_cost
        elif basis == "plan_reported":
            plan_reported_turns += 1
            plan_reported_usd += valid_cost
        elif basis == "unpriced":
            unpriced_turns += 1
        else:
            unknown_billing_turns += 1

    return {
        "totalTurns": len(events),
        "flagCounts": flag_counts,
        "costBasis": {
            "actualBilledUsd": _finite_round(actual_billed_usd, 6),
            "actualBilledTurns": actual_billed_turns,
            "apiEstimatedUsd": _finite_round(api_estimated_usd, 6),
            "apiEstimatedTurns": api_estimated_turns,
            "planEquivalentUsd": _finite_round(plan_equivalent_usd, 6),
            "planEquivalentTurns": plan_equivalent_turns,
            "planReportedUsd": _finite_round(plan_reported_usd, 6),
            "planReportedTurns": plan_reported_turns,
            "unpricedTurns": unpriced_turns,
            "unknownBillingTurns": unknown_billing_turns,
        },
        "epistemicNote": (
            "Audit ini memisahkan biaya aktual tertagih, estimasi API, nilai ekuivalen paket, "
            "dan flag data hilang; nilai estimasi tidak boleh diperlakukan sebagai tagihan aktual."
        ),
    }


_EXPECTED_QUOTA_GROUP: dict[str, str] = {
    "opencode": "opencode_plan",
    "ohmypi": "ohmypi_plan",
    "antigravity": "antigravity",
    "claude": "claude",
    "codex": "codex",
}


def analyze_quota_attribution(
    events: list[dict[str, Any]],
    quota_history: list[dict[str, Any]] | None,
    *,
    agent_filter: str = "all",
) -> dict[str, Any]:
    """#6 Burn-rate quota attribution enforcing the strict 3-part epistemic rule."""
    epistemic_note = (
        "Atribusi kuota memisahkan delta pool terukur, estimasi pembagian berdasarkan aktivitas "
        "lokal, dan porsi tak terjelaskan. Pada pool bersama atau lintas perangkat, atribusi tepat tidak mungkin."
    )
    if not quota_history:
        return {
            "status": "no_data",
            "windows": [],
            "epistemicNote": epistemic_note,
        }

    grouped_history: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in quota_history:
        node_id = str(row.get("node_id") or "").strip()
        raw_agent = str(row.get("agent") or "").strip().lower()
        account_key = str(row.get("account_key") or "").strip()
        window_kind = str(row.get("window_kind") or "").strip() or "unknown"
        grouped_history[(node_id, raw_agent, account_key, window_kind)].append(row)

    # Pre-resolve event raw agent and quota group once per event for matching
    resolved_events: list[tuple[int, str, str, str, str, str, int]] = []
    for ev in events:
        ts_ms = _safe_int(ev.get("ts_ms"))
        ev_node = str(ev.get("node_id") or "").strip()
        ev_raw_agent = str(ev.get("agent") or "").strip().lower()
        qg = resolve_quota_group(
            ev.get("agent"),
            str(ev.get("provider") or ""),
            str(ev.get("model") or ""),
            str(ev.get("billing_mode") or "unknown"),
        )["quota_group"]
        _, _, _, output, prompt_total = _event_tokens(ev)
        total_tokens = prompt_total + output
        proj = _project_name(ev)
        model = str(ev.get("model") or "").strip() or "unknown"
        resolved_events.append((ts_ms, ev_node, ev_raw_agent, qg, proj, model, total_tokens))

    af = (agent_filter or "all").strip().lower()
    windows: list[dict[str, Any]] = []
    for (node_id, raw_agent, account_key, window_kind), rows in sorted(grouped_history.items()):
        pool_engine = normalize_engine(raw_agent)
        expected_quota_group = _EXPECTED_QUOTA_GROUP.get(pool_engine, pool_engine)
        rows.sort(key=lambda r: _safe_int(r.get("observed_ms")))
        obs_times = [_safe_int(r.get("observed_ms")) for r in rows]
        first_obs_ms = obs_times[0]
        last_obs_ms = obs_times[-1]

        measured_delta: float | None
        if len(rows) < 2:
            measured_delta = None
        else:
            delta_sum = 0.0
            valid_pairs = 0
            for prev, curr in zip(rows, rows[1:]):
                prev_used = _safe_float(prev.get("used_percent"))
                curr_used = _safe_float(curr.get("used_percent"))
                if prev_used is None or curr_used is None:
                    continue
                prev_reset = prev.get("resets_at_ms")
                curr_reset = curr.get("resets_at_ms")
                if prev_reset is not None and curr_reset is not None:
                    if abs(_safe_int(curr_reset) - _safe_int(prev_reset)) > _RESET_DRIFT_TOLERANCE_MS:
                        continue
                if curr_used < prev_used:
                    continue
                delta_sum += curr_used - prev_used
                valid_pairs += 1
            measured_delta = delta_sum if valid_pairs > 0 else None

        matched: dict[tuple[str, str], dict[str, int]] = {}
        total_matched_tokens = 0
        total_matched_turns = 0
        distinct_projects: set[str] = set()

        for ts_ms, ev_node, ev_raw_agent, qg, proj, model, total_tokens in resolved_events:
            if ts_ms < first_obs_ms or ts_ms > last_obs_ms:
                continue
            if node_id and ev_node and ev_node != node_id:
                continue
            if ev_raw_agent != raw_agent:
                continue
            if qg != expected_quota_group:
                continue
            key = (proj, model)
            agg = matched.get(key)
            if agg is None:
                agg = {"turns": 0, "tokens": 0}
                matched[key] = agg
            agg["turns"] += 1
            agg["tokens"] += total_tokens
            total_matched_tokens += total_tokens
            total_matched_turns += 1
            distinct_projects.add(proj)

        attribution_list: list[dict[str, Any]] = []
        for (proj, model), agg in matched.items():
            if total_matched_tokens > 0:
                share = (agg["tokens"] / total_matched_tokens) * 100.0
            elif total_matched_turns > 0:
                share = (agg["turns"] / total_matched_turns) * 100.0
            else:
                share = 0.0
            attribution_list.append(
                {
                    "projectName": proj,
                    "model": model,
                    "turns": agg["turns"],
                    "tokens": agg["tokens"],
                    "shareEstimatedPct": _finite_round(share, 2),
                }
            )
        attribution_list.sort(key=lambda item: (item["tokens"], item["turns"]), reverse=True)
        attribution_list = attribution_list[:_MAX_QUOTA_ATTRIBUTIONS]

        if measured_delta is None:
            confidence = "insufficient_samples"
            unexplained = {
                "status": "unmeasured",
                "unexplainedPct": None,
                "reason": "insufficient_quota_history_samples",
            }
        elif not matched:
            confidence = "none"
            if measured_delta > 0.0:
                unexplained = {
                    "status": "fully_unexplained",
                    "unexplainedPct": _finite_round(measured_delta, 2),
                    "reason": "no_matching_local_events",
                }
            else:
                unexplained = {
                    "status": "no_delta_no_events",
                    "unexplainedPct": 0.0,
                    "reason": "no_quota_delta_and_no_matching_events",
                }
        elif len(distinct_projects) == 1:
            confidence = "single_local_project"
            unexplained = {
                "status": "single_local_project",
                "unexplainedPct": None,
                "reason": "single_local_project_observed_external_usage_unmeasured",
            }
        else:
            confidence = "low_shared_pool_estimate"
            unexplained = {
                "status": "shared_pool_ambiguous",
                "unexplainedPct": None,
                "reason": "concurrent_shared_pool_cannot_be_exactly_attributed",
            }

        if af != "all" and raw_agent != af and pool_engine != af:
            continue

        windows.append(
            {
                "nodeId": node_id,
                "agent": raw_agent,
                "poolEngine": pool_engine,
                "accountAlias": _hash_account_alias(account_key),
                "windowKind": window_kind,
                "sampleCount": len(rows),
                "windowStartMs": first_obs_ms,
                "windowEndMs": last_obs_ms,
                "measuredPoolDeltaPct": _finite_round(measured_delta, 2) if measured_delta is not None else None,
                "estimatedAttribution": attribution_list,
                "attributionConfidence": confidence,
                "unexplainedPortion": unexplained,
            }
        )

    return {
        "status": "ok" if windows else "no_data",
        "windows": windows,
        "epistemicNote": epistemic_note,
    }


def analyze_descriptive_cohorts(
    events: list[dict[str, Any]],
    *,
    min_turns_per_cohort: int = 10,
) -> dict[str, Any]:
    """#10 Model and #11 reasoning cohorts (strictly descriptive-only)."""
    min_turns = max(1, int(min_turns_per_cohort))

    model_acc: dict[tuple[str, str], dict[str, Any]] = {}
    reasoning_acc: dict[tuple[str, str], dict[str, Any]] = {}
    excluded_reasoning_turns = 0

    for ev in events:
        agent = normalize_engine(ev.get("agent"))
        model = str(ev.get("model") or "").strip() or "unknown"
        flags = _parse_flags(ev)
        _, cache_read, _, output, prompt_total = _event_tokens(ev)
        total_tokens = prompt_total + output

        m_key = (agent, model)
        m_entry = model_acc.get(m_key)
        if m_entry is None:
            m_entry = {
                "turns": 0,
                "tokensList": [],
                "cacheReadSum": 0,
                "cachePromptSum": 0,
                "actualBilledUsd": 0.0,
                "apiEstimatedUsd": 0.0,
                "planEquivalentUsd": 0.0,
            }
            model_acc[m_key] = m_entry
        m_entry["turns"] += 1
        m_entry["tokensList"].append(float(total_tokens))
        if FLAG_CACHE_READ_UNREPORTED not in flags:
            m_entry["cacheReadSum"] += cache_read
            m_entry["cachePromptSum"] += prompt_total

        basis = classify_cost_basis(ev.get("billing_mode"), ev.get("cost_source"))
        cost = _safe_float(ev.get("cost_usd"))
        valid_cost = cost if (cost is not None and cost >= 0.0) else 0.0
        if basis == "actual_billed":
            m_entry["actualBilledUsd"] += valid_cost
        elif basis == "api_estimated":
            m_entry["apiEstimatedUsd"] += valid_cost
        elif basis == "plan_equivalent":
            m_entry["planEquivalentUsd"] += valid_cost

        if FLAG_REASONING_UNAVAILABLE in flags or FLAG_REASONING_UNREPORTED in flags:
            excluded_reasoning_turns += 1
            continue

        effort = str(ev.get("reasoning_effort") or "").strip() or "unspecified"
        reasoning_tok = _safe_int(ev.get("reasoning_tokens"))
        r_key = (model, effort)
        r_entry = reasoning_acc.get(r_key)
        if r_entry is None:
            r_entry = {
                "turns": 0,
                "reasoningList": [],
                "ratioList": [],
                "tokensList": [],
            }
            reasoning_acc[r_key] = r_entry
        r_entry["turns"] += 1
        r_entry["reasoningList"].append(float(reasoning_tok))
        if output > 0:
            r_entry["ratioList"].append(reasoning_tok / output)
        r_entry["tokensList"].append(float(total_tokens))

    model_cohorts: list[dict[str, Any]] = []
    for (agent, model), entry in model_acc.items():
        cache_hit = (
            _finite_round((entry["cacheReadSum"] / entry["cachePromptSum"]) * 100.0, 2)
            if entry["cachePromptSum"] > 0
            else None
        )
        model_cohorts.append(
            {
                "agent": agent,
                "model": model,
                "turns": entry["turns"],
                "sampleSufficient": entry["turns"] >= min_turns,
                "medianTokensPerTurn": _finite_round(_median(entry["tokensList"]), 2),
                "cacheHitPercent": cache_hit,
                "actualBilledUsd": _finite_round(entry["actualBilledUsd"], 6),
                "apiEstimatedUsd": _finite_round(entry["apiEstimatedUsd"], 6),
                "planEquivalentUsd": _finite_round(entry["planEquivalentUsd"], 6),
            }
        )
    model_cohorts.sort(key=lambda c: (c["turns"], c["agent"], c["model"]), reverse=True)

    reasoning_cohorts: list[dict[str, Any]] = []
    for (model, effort), entry in reasoning_acc.items():
        median_ratio = (
            _finite_round(_median(entry["ratioList"]), 4) if entry["ratioList"] else None
        )
        reasoning_cohorts.append(
            {
                "model": model,
                "reasoningEffort": effort,
                "turns": entry["turns"],
                "sampleSufficient": entry["turns"] >= min_turns,
                "medianReasoningTokens": _finite_round(_median(entry["reasoningList"]), 2),
                "medianReasoningRatio": median_ratio,
                "medianTokensPerTurn": _finite_round(_median(entry["tokensList"]), 2),
            }
        )
    reasoning_cohorts.sort(key=lambda c: (c["turns"], c["model"], c["reasoningEffort"]), reverse=True)

    return {
        "mode": "descriptive_only",
        "minTurnsPerCohort": min_turns,
        "excludedTurns": excluded_reasoning_turns,
        "modelCohorts": model_cohorts,
        "reasoningCohorts": reasoning_cohorts,
        "epistemicNote": (
            "Tanpa label kualitas atau keberhasilan tugas, metrik ini bersifat deskriptif "
            "dan tidak mengukur efisiensi kausal atau pemborosan."
        ),
    }


def run_phase1_diagnostics(
    events: list[dict[str, Any]],
    quota_history: list[dict[str, Any]] | None = None,
    *,
    pool_events: list[dict[str, Any]] | None = None,
    agent_filter: str = "all",
    custom_pricing: dict[str, dict[str, float]] | None = None,
    min_samples: int = 5,
    min_turns_per_cohort: int = 10,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Run all Phase 1 zero-LLM diagnostic analyzers over existing usage & quota dicts."""
    _ = now_ms  # Reserved for deterministic time-windowed extensions.

    anomalies = analyze_adaptive_anomalies(events, min_samples=min_samples)
    cache = analyze_cache_diagnostics(events)
    context_growth = analyze_context_growth(events, custom_pricing=custom_pricing)
    data_integrity = analyze_data_integrity(events)
    quota_attribution = analyze_quota_attribution(
        pool_events if pool_events is not None else events,
        quota_history,
        agent_filter=agent_filter,
    )
    descriptive_cohorts = analyze_descriptive_cohorts(
        events, min_turns_per_cohort=min_turns_per_cohort
    )

    anomaly_count = len(anomalies["sessions"]["items"]) + len(anomalies["daily"]["items"])

    return {
        "version": "phase1-v1",
        "zeroLlmInference": True,
        "summary": {
            "totalTurns": len(events),
            "anomalyCount": anomaly_count,
            "longContextCliffTurns": context_growth["longContextCliffTurns"],
            "quotaWindowsAnalyzed": len(quota_attribution["windows"]),
        },
        "anomalies": anomalies,
        "cache": cache,
        "contextGrowth": context_growth,
        "dataIntegrity": data_integrity,
        "quotaAttribution": quota_attribution,
        "descriptiveCohorts": descriptive_cohorts,
    }


__all__ = [
    "analyze_adaptive_anomalies",
    "analyze_cache_diagnostics",
    "analyze_context_growth",
    "analyze_data_integrity",
    "analyze_descriptive_cohorts",
    "analyze_quota_attribution",
    "run_phase1_diagnostics",
]
