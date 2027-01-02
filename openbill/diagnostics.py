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


_TEN_MIN_MS = 600_000
_STORM_MIN_ERRORS = 3
_MAX_TOP_TOOLS = 20
_MAX_HIGH_TOOL_SESSIONS = 10
_HIGH_TOOL_SESSION_TOTAL = 15
_HIGH_TOOL_SESSION_AVG = 5.0
_HIGH_UTIL_RATIO = 0.75
_CRITICAL_UTIL_RATIO = 0.90
_NON_STANDARD_SPEEDS = frozenset({"fast", "turbo", "priority"})
_NON_STANDARD_SERVICE_TIERS = frozenset({"priority", "scale", "fast"})
_DEFAULT_INFERENCE_GEOS = frozenset(
    {"", "default", "global", "auto", "standard", "not_available", "unknown", "none"}
)
_PRIMARY_ROLES = frozenset(
    {"", "primary", "main", "user", "default", "build", "plan", "code", "ask", "architect"}
)


def _lookup_event_diag(
    ev: dict[str, Any],
    diagnostics_map: dict[Any, dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """Resolve Phase 2 sidecar metadata for an event by `(node_id, event_id)` or `event_id`."""
    if not diagnostics_map:
        return None
    event_id = str(ev.get("event_id") or "")
    if not event_id:
        return None
    node_id = str(ev.get("node_id") or "")
    entry = diagnostics_map.get((node_id, event_id))
    if isinstance(entry, dict):
        return entry
    fallback = diagnostics_map.get(event_id)
    if isinstance(fallback, dict):
        return fallback
    return None


def _opt_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f) or f < 0:
        return None
    return int(f)


def _opt_nonneg_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f) or f < 0.0:
        return None
    return f


def _norm_opt_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    return s if s else None


def _is_non_standard_tier(
    speed: str | None,
    service_tier: str | None,
    inference_geo: str | None,
) -> bool:
    if speed and speed.lower() in _NON_STANDARD_SPEEDS:
        return True
    if service_tier and service_tier.lower() in _NON_STANDARD_SERVICE_TIERS:
        return True
    if inference_geo and inference_geo.lower() not in _DEFAULT_INFERENCE_GEOS:
        return True
    return False


def _latency_summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "medianMs": None, "p95Ms": None, "maxMs": None}
    s = sorted(values)
    return {
        "count": len(s),
        "medianMs": _finite_round(_median(s), 1),
        "p95Ms": _finite_round(_percentile(s, 0.95), 1),
        "maxMs": _finite_round(s[-1], 1),
    }


def analyze_pricing_tier(
    events: list[dict[str, Any]],
    diagnostics_map: dict[Any, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """#4 Pricing tier / speed multiplier breakdown (descriptive-only)."""
    epistemic_note = (
        "Mode fast, priority tier, atau wilayah inferensi khusus sering merupakan pilihan "
        "sengaja pengguna untuk latensi atau kepatuhan data; laporan ini bersifat deskriptif "
        "dan tidak menandakan pemborosan."
    )
    groups: dict[tuple[str | None, str | None, str | None], dict[str, Any]] = {}
    covered_turns = 0
    total_cost = 0.0
    non_std_turns = 0
    non_std_cost = 0.0

    for ev in events:
        diag = _lookup_event_diag(ev, diagnostics_map)
        if not diag:
            continue
        speed = _norm_opt_str(diag.get("speed"))
        service_tier = _norm_opt_str(diag.get("service_tier"))
        inference_geo = _norm_opt_str(diag.get("inference_geo"))
        if speed is None and service_tier is None and inference_geo is None:
            continue

        covered_turns += 1
        _, _, _, output, prompt_total = _event_tokens(ev)
        total_tok = prompt_total + output
        cost = _opt_nonneg_float(ev.get("cost_usd")) or 0.0
        non_std = _is_non_standard_tier(speed, service_tier, inference_geo)

        total_cost += cost
        if non_std:
            non_std_turns += 1
            non_std_cost += cost

        key = (speed, service_tier, inference_geo)
        entry = groups.get(key)
        if entry is None:
            entry = {
                "speed": speed,
                "serviceTier": service_tier,
                "inferenceGeo": inference_geo,
                "isNonStandard": non_std,
                "turns": 0,
                "totalTokens": 0,
                "costUsd": 0.0,
            }
            groups[key] = entry
        entry["turns"] += 1
        entry["totalTokens"] += total_tok
        entry["costUsd"] += cost

    if covered_turns == 0:
        return {
            "status": "no_data",
            "mode": "descriptive_only",
            "coveredTurns": 0,
            "totalTurns": len(events),
            "nonStandardTurns": 0,
            "nonStandardSharePct": None,
            "nonStandardCostUsd": 0.0,
            "nonStandardCostSharePct": None,
            "tiers": [],
            "epistemicNote": epistemic_note,
        }

    tiers: list[dict[str, Any]] = []
    for entry in groups.values():
        turn_share = (entry["turns"] / covered_turns) * 100.0
        cost_share = (entry["costUsd"] / total_cost) * 100.0 if total_cost > 0.0 else None
        tiers.append(
            {
                "speed": entry["speed"],
                "serviceTier": entry["serviceTier"],
                "inferenceGeo": entry["inferenceGeo"],
                "isNonStandard": entry["isNonStandard"],
                "turns": entry["turns"],
                "totalTokens": entry["totalTokens"],
                "costUsd": _finite_round(entry["costUsd"], 6),
                "turnSharePct": _finite_round(turn_share, 2),
                "costSharePct": _finite_round(cost_share, 2),
            }
        )
    tiers.sort(key=lambda r: (r["costUsd"] or 0.0, r["totalTokens"], r["turns"]), reverse=True)

    return {
        "status": "ok",
        "mode": "descriptive_only",
        "coveredTurns": covered_turns,
        "totalTurns": len(events),
        "nonStandardTurns": non_std_turns,
        "nonStandardSharePct": _finite_round((non_std_turns / covered_turns) * 100.0, 2),
        "nonStandardCostUsd": _finite_round(non_std_cost, 6),
        "nonStandardCostSharePct": (
            _finite_round((non_std_cost / total_cost) * 100.0, 2) if total_cost > 0.0 else None
        ),
        "tiers": tiers,
        "epistemicNote": epistemic_note,
    }


def analyze_tool_overhead(
    events: list[dict[str, Any]],
    diagnostics_map: dict[Any, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """#7 Tool and MCP server invocation overhead (names and counts only)."""
    epistemic_note = (
        "Jumlah pemanggilan tool dan MCP server hanya menggambarkan intensitas interaksi; "
        "tanpa konteks hasil tugas, jumlah tinggi tidak membuktikan pemborosan."
    )
    tool_totals: Counter[str] = Counter()
    mcp_totals: Counter[str] = Counter()
    total_tool_calls = 0
    turns_with_tools = 0
    sessions: dict[tuple[str, str, str], dict[str, Any]] = {}

    for ev in events:
        sid = str(ev.get("session_id") or "").strip()
        node_id = str(ev.get("node_id") or "")
        agent = normalize_engine(ev.get("agent"))
        _, _, _, output, prompt_total = _event_tokens(ev)
        total_tok = prompt_total + output
        cost = _opt_nonneg_float(ev.get("cost_usd")) or 0.0

        diag = _lookup_event_diag(ev, diagnostics_map)
        ev_tool_calls = 0
        if diag:
            raw_tools = diag.get("tool_counts")
            if isinstance(raw_tools, dict):
                for name, raw_cnt in raw_tools.items():
                    clean_name = _norm_opt_str(name)
                    cnt = _safe_int(raw_cnt)
                    if clean_name and cnt > 0:
                        tool_totals[clean_name] += cnt
                        ev_tool_calls += cnt
            raw_mcp = diag.get("mcp_server_counts")
            if isinstance(raw_mcp, dict):
                for name, raw_cnt in raw_mcp.items():
                    clean_name = _norm_opt_str(name)
                    cnt = _safe_int(raw_cnt)
                    if clean_name and cnt > 0:
                        mcp_totals[clean_name] += cnt

        if ev_tool_calls > 0:
            turns_with_tools += 1
            total_tool_calls += ev_tool_calls

        if sid:
            skey = (node_id, str(ev.get("agent") or "").lower(), sid)
            s_entry = sessions.get(skey)
            if s_entry is None:
                s_entry = {
                    "sessionId": sid,
                    "agent": agent,
                    "nodeId": node_id,
                    "projectName": _project_name(ev),
                    "turns": 0,
                    "toolCalls": 0,
                    "totalTokens": 0,
                    "costUsd": 0.0,
                }
                sessions[skey] = s_entry
            s_entry["turns"] += 1
            s_entry["toolCalls"] += ev_tool_calls
            s_entry["totalTokens"] += total_tok
            s_entry["costUsd"] += cost

    if total_tool_calls == 0 and not mcp_totals:
        return {
            "status": "no_data",
            "totalToolCalls": 0,
            "turnsWithTools": 0,
            "topTools": [],
            "topMcpServers": [],
            "highToolSessions": [],
            "epistemicNote": epistemic_note,
        }

    top_tools = [
        {"name": name, "count": count}
        for name, count in tool_totals.most_common(_MAX_TOP_TOOLS)
    ]
    top_mcp = [
        {"name": name, "count": count}
        for name, count in mcp_totals.most_common(_MAX_TOP_TOOLS)
    ]

    high_sessions: list[dict[str, Any]] = []
    for s_entry in sessions.values():
        calls = s_entry["toolCalls"]
        if calls <= 0:
            continue
        turns = max(1, s_entry["turns"])
        avg_calls = calls / turns
        if calls >= _HIGH_TOOL_SESSION_TOTAL or avg_calls >= _HIGH_TOOL_SESSION_AVG:
            high_sessions.append(
                {
                    "sessionId": s_entry["sessionId"],
                    "agent": s_entry["agent"],
                    "nodeId": s_entry["nodeId"],
                    "projectName": s_entry["projectName"],
                    "turns": s_entry["turns"],
                    "toolCalls": calls,
                    "avgToolCallsPerTurn": _finite_round(avg_calls, 2),
                    "totalTokens": s_entry["totalTokens"],
                    "costUsd": _finite_round(s_entry["costUsd"], 6),
                }
            )
    high_sessions.sort(
        key=lambda r: (r["toolCalls"], r["avgToolCallsPerTurn"] or 0.0),
        reverse=True,
    )

    return {
        "status": "ok",
        "totalToolCalls": total_tool_calls,
        "turnsWithTools": turns_with_tools,
        "topTools": top_tools,
        "topMcpServers": top_mcp,
        "highToolSessions": high_sessions[:_MAX_HIGH_TOOL_SESSIONS],
        "epistemicNote": epistemic_note,
    }


def analyze_retry_and_error_storms(
    events: list[dict[str, Any]],
    diagnostics_map: dict[Any, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """#8 Error, abort, and tool-denial counts with storm cluster detection."""
    epistemic_note = (
        "Badai error/abort menunjukkan gangguan atau percobaan berulang pada satu sesi, "
        "tetapi tidak otomatis membuktikan kesalahan konfigurasi model tanpa konteks tugas."
    )
    covered_turns = 0
    error_turns = 0
    aborted_turns = 0
    denied_turns = 0
    flagged_turns = 0
    error_turn_tokens = 0
    error_turn_cost = 0.0

    error_categories: Counter[str] = Counter()
    stop_reasons: Counter[str] = Counter()
    denial_kinds: Counter[str] = Counter()

    by_session: dict[tuple[str, str, str], list[tuple[int, int, dict[str, Any], dict[str, Any] | None]]] = (
        defaultdict(list)
    )

    for idx, ev in enumerate(events):
        ts_ms = _safe_int(ev.get("ts_ms"))
        sid = str(ev.get("session_id") or "").strip()
        diag = _lookup_event_diag(ev, diagnostics_map)
        if sid:
            by_session[_session_key(ev, sid)].append((ts_ms, idx, ev, diag))

        if not diag:
            continue
        covered_turns += 1

        is_err = bool(diag.get("is_error"))
        is_aborted = bool(diag.get("turn_aborted"))
        denial_kind = _norm_opt_str(diag.get("tool_denial_kind"))
        err_cat = _norm_opt_str(diag.get("error_category"))
        stop_reason = _norm_opt_str(diag.get("stop_reason"))

        if err_cat:
            error_categories[err_cat] += 1
        if stop_reason:
            stop_reasons[stop_reason] += 1
        if denial_kind:
            denial_kinds[denial_kind] += 1
            denied_turns += 1
        if is_err:
            error_turns += 1
        if is_aborted:
            aborted_turns += 1

        if is_err or is_aborted or denial_kind is not None:
            flagged_turns += 1
            _, _, _, output, prompt_total = _event_tokens(ev)
            error_turn_tokens += prompt_total + output
            error_turn_cost += _opt_nonneg_float(ev.get("cost_usd")) or 0.0

    if covered_turns == 0:
        return {
            "status": "no_data",
            "coveredTurns": 0,
            "errorTurns": 0,
            "abortedTurns": 0,
            "deniedTurns": 0,
            "flaggedTurns": 0,
            "errorTurnTokens": 0,
            "errorTurnCostUsd": 0.0,
            "errorCategories": {},
            "stopReasons": {},
            "toolDenialKinds": {},
            "storms": [],
            "epistemicNote": epistemic_note,
        }

    storms: list[dict[str, Any]] = []
    for (node_id, _raw_agent, sid), rows in by_session.items():
        rows.sort(key=lambda r: (r[0], r[1]))
        flagged_records: list[dict[str, Any]] = []
        for seq_idx, (ts_ms, _orig_idx, ev, diag) in enumerate(rows):
            if not diag:
                continue
            is_err = bool(diag.get("is_error"))
            is_aborted = bool(diag.get("turn_aborted"))
            if not (is_err or is_aborted):
                continue
            _, _, _, output, prompt_total = _event_tokens(ev)
            flagged_records.append(
                {
                    "seqIdx": seq_idx,
                    "tsMs": ts_ms,
                    "agent": normalize_engine(ev.get("agent")),
                    "aborted": is_aborted,
                    "category": _norm_opt_str(diag.get("error_category")) or ("aborted" if is_aborted else "error"),
                    "tokens": prompt_total + output,
                    "costUsd": _opt_nonneg_float(ev.get("cost_usd")) or 0.0,
                }
            )

        if len(flagged_records) < _STORM_MIN_ERRORS:
            continue

        # Mark every flagged record belonging to >=3 consecutive turns OR >=3 within 10m window.
        in_storm: set[int] = set()
        n = len(flagged_records)

        run_start = 0
        for i in range(1, n + 1):
            if i < n and flagged_records[i]["seqIdx"] == flagged_records[i - 1]["seqIdx"] + 1:
                continue
            if i - run_start >= _STORM_MIN_ERRORS:
                for k in range(run_start, i):
                    in_storm.add(k)
            run_start = i

        win_left = 0
        for win_right in range(n):
            ts_r = flagged_records[win_right]["tsMs"]
            if ts_r <= 0:
                continue
            while win_left < win_right and (
                flagged_records[win_left]["tsMs"] <= 0
                or ts_r - flagged_records[win_left]["tsMs"] > _TEN_MIN_MS
            ):
                win_left += 1
            if win_right - win_left + 1 >= _STORM_MIN_ERRORS:
                for k in range(win_left, win_right + 1):
                    in_storm.add(k)

        if not in_storm:
            continue

        # Merge adjacent storm indices into distinct storm summaries.
        sorted_indices = sorted(in_storm)
        clusters: list[list[dict[str, Any]]] = [[flagged_records[sorted_indices[0]]]]
        for pos in sorted_indices[1:]:
            rec = flagged_records[pos]
            prev = clusters[-1][-1]
            is_adjacent_seq = rec["seqIdx"] == prev["seqIdx"] + 1
            is_within_window = (
                rec["tsMs"] > 0 and prev["tsMs"] > 0 and (rec["tsMs"] - prev["tsMs"]) <= _TEN_MIN_MS
            )
            if is_adjacent_seq or is_within_window:
                clusters[-1].append(rec)
            else:
                clusters.append([rec])

        for cluster in clusters:
            if len(cluster) < _STORM_MIN_ERRORS:
                continue
            cats = Counter(r["category"] for r in cluster)
            ts_vals = [r["tsMs"] for r in cluster if r["tsMs"] > 0]
            storms.append(
                {
                    "sessionId": sid,
                    "agent": cluster[0]["agent"],
                    "nodeId": node_id,
                    "errorCount": len(cluster),
                    "abortedCount": sum(1 for r in cluster if r["aborted"]),
                    "dominantCategory": _most_common_str(cats, "error"),
                    "tokens": sum(r["tokens"] for r in cluster),
                    "costUsd": _finite_round(sum(r["costUsd"] for r in cluster), 6),
                    "startTsMs": min(ts_vals) if ts_vals else None,
                    "endTsMs": max(ts_vals) if ts_vals else None,
                }
            )

    storms.sort(key=lambda r: (r["errorCount"], r["tokens"]), reverse=True)

    return {
        "status": "ok",
        "coveredTurns": covered_turns,
        "errorTurns": error_turns,
        "abortedTurns": aborted_turns,
        "deniedTurns": denied_turns,
        "flaggedTurns": flagged_turns,
        "errorTurnTokens": error_turn_tokens,
        "errorTurnCostUsd": _finite_round(error_turn_cost, 6),
        "errorCategories": dict(error_categories.most_common()),
        "stopReasons": dict(stop_reasons.most_common()),
        "toolDenialKinds": dict(denial_kinds.most_common()),
        "totalStormCount": len(storms),
        "storms": storms[:_MAX_ITEMS],
        "epistemicNote": epistemic_note,
    }


def analyze_context_utilization(
    events: list[dict[str, Any]],
    diagnostics_map: dict[Any, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Context window utilization against reported model context_window."""
    epistemic_note = (
        "Rasio utilisasi konteks membandingkan token terpakai dengan kapasitas jendela konteks "
        "yang dilaporkan; utilisasi tinggi tidak otomatis berarti konteks tidak relevan."
    )
    covered_turns = 0
    high_turns = 0
    critical_turns = 0
    max_util_pct: float | None = None
    by_model_acc: dict[str, dict[str, Any]] = {}

    for ev in events:
        diag = _lookup_event_diag(ev, diagnostics_map)
        if not diag:
            continue
        ctx_window = _opt_nonneg_int(diag.get("context_window"))
        if ctx_window is None or ctx_window <= 0:
            continue

        used_override = _opt_nonneg_int(diag.get("context_used_tokens"))
        if used_override is not None:
            used_tokens = used_override
        else:
            _, _, _, _, prompt_total = _event_tokens(ev)
            used_tokens = prompt_total

        ratio = used_tokens / ctx_window
        if not math.isfinite(ratio):
            continue
        util_pct = ratio * 100.0

        covered_turns += 1
        is_high = ratio >= _HIGH_UTIL_RATIO
        is_crit = ratio >= _CRITICAL_UTIL_RATIO
        if is_high:
            high_turns += 1
        if is_crit:
            critical_turns += 1
        if max_util_pct is None or util_pct > max_util_pct:
            max_util_pct = util_pct

        model = str(ev.get("model") or "").strip() or "unknown"
        m_entry = by_model_acc.get(model)
        if m_entry is None:
            m_entry = {
                "model": model,
                "coveredTurns": 0,
                "maxContextWindow": ctx_window,
                "utilPcts": [],
                "highTurns": 0,
                "criticalTurns": 0,
            }
            by_model_acc[model] = m_entry
        m_entry["coveredTurns"] += 1
        if ctx_window > m_entry["maxContextWindow"]:
            m_entry["maxContextWindow"] = ctx_window
        m_entry["utilPcts"].append(util_pct)
        if is_high:
            m_entry["highTurns"] += 1
        if is_crit:
            m_entry["criticalTurns"] += 1

    if covered_turns == 0:
        return {
            "status": "no_data",
            "coveredTurns": 0,
            "highUtilizationTurns": 0,
            "criticalUtilizationTurns": 0,
            "maxUtilizationPct": None,
            "byModel": [],
            "epistemicNote": epistemic_note,
        }

    by_model: list[dict[str, Any]] = []
    for m_entry in by_model_acc.values():
        pcts = m_entry["utilPcts"]
        by_model.append(
            {
                "model": m_entry["model"],
                "coveredTurns": m_entry["coveredTurns"],
                "maxContextWindow": m_entry["maxContextWindow"],
                "medianUtilizationPct": _finite_round(_median(pcts), 2),
                "maxUtilizationPct": _finite_round(max(pcts), 2),
                "highTurns": m_entry["highTurns"],
                "criticalTurns": m_entry["criticalTurns"],
            }
        )
    by_model.sort(
        key=lambda r: (r["criticalTurns"], r["highTurns"], r["maxUtilizationPct"] or 0.0, r["coveredTurns"]),
        reverse=True,
    )

    return {
        "status": "ok",
        "coveredTurns": covered_turns,
        "highUtilizationTurns": high_turns,
        "criticalUtilizationTurns": critical_turns,
        "maxUtilizationPct": _finite_round(max_util_pct, 2),
        "byModel": by_model[:_MAX_ITEMS],
        "epistemicNote": epistemic_note,
    }


_SUBAGENT_PROFILE_KEYS = (
    "is_sidechain",
    "has_parent",
    "agent_role",
    "agent_mode",
    "duration_ms",
    "ttft_ms",
    "thinking_duration_ms",
)


def analyze_subagent_profiler(
    events: list[dict[str, Any]],
    diagnostics_map: dict[Any, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Subagent / sidechain share and descriptive latency profiler."""
    epistemic_note = (
        "Distribusi sidechain/subagent dan statistik latensi (median/p95) bersifat deskriptif "
        "dan dipengaruhi kompleksitas tugas serta kondisi jaringan/provider."
    )
    covered_turns = 0
    sidechain_turns = 0
    primary_turns = 0
    sidechain_tokens = 0
    sidechain_cost = 0.0
    by_role_acc: dict[tuple[str, str], dict[str, Any]] = {}
    duration_vals: list[float] = []
    ttft_vals: list[float] = []
    thinking_vals: list[float] = []

    for ev in events:
        diag = _lookup_event_diag(ev, diagnostics_map)
        if not diag:
            continue
        if not any(k in diag and diag[k] is not None for k in _SUBAGENT_PROFILE_KEYS):
            continue

        covered_turns += 1
        _, _, _, output, prompt_total = _event_tokens(ev)
        total_tok = prompt_total + output
        cost = _opt_nonneg_float(ev.get("cost_usd")) or 0.0

        is_sidechain = bool(diag.get("is_sidechain"))
        has_parent = bool(diag.get("has_parent"))
        agent_role = _norm_opt_str(diag.get("agent_role"))
        agent_mode = _norm_opt_str(diag.get("agent_mode"))

        is_subagent = (
            is_sidechain
            or has_parent
            or (agent_role is not None and agent_role.lower() not in _PRIMARY_ROLES)
        )
        if is_subagent:
            sidechain_turns += 1
            sidechain_tokens += total_tok
            sidechain_cost += cost
        else:
            primary_turns += 1

        role_label = agent_role or ("sidechain" if is_subagent else "primary")
        mode_label = agent_mode or ""
        rkey = (role_label, mode_label)
        r_entry = by_role_acc.get(rkey)
        if r_entry is None:
            r_entry = {
                "role": role_label,
                "mode": mode_label or None,
                "turns": 0,
                "totalTokens": 0,
                "costUsd": 0.0,
            }
            by_role_acc[rkey] = r_entry
        r_entry["turns"] += 1
        r_entry["totalTokens"] += total_tok
        r_entry["costUsd"] += cost

        dur = _opt_nonneg_float(diag.get("duration_ms"))
        if dur is not None:
            duration_vals.append(dur)
        ttft = _opt_nonneg_float(diag.get("ttft_ms"))
        if ttft is not None:
            ttft_vals.append(ttft)
        think = _opt_nonneg_float(diag.get("thinking_duration_ms"))
        if think is not None:
            thinking_vals.append(think)

    if covered_turns == 0:
        return {
            "status": "no_data",
            "mode": "descriptive_only",
            "coveredTurns": 0,
            "sidechainTurns": 0,
            "primaryTurns": 0,
            "sidechainTokens": 0,
            "sidechainCostUsd": 0.0,
            "sidechainSharePct": None,
            "byRole": [],
            "latency": {
                "durationMs": _latency_summary([]),
                "ttftMs": _latency_summary([]),
                "thinkingDurationMs": _latency_summary([]),
            },
            "epistemicNote": epistemic_note,
        }

    total_classified = sidechain_turns + primary_turns
    by_role = [
        {
            "role": r["role"],
            "mode": r["mode"],
            "turns": r["turns"],
            "totalTokens": r["totalTokens"],
            "costUsd": _finite_round(r["costUsd"], 6),
        }
        for r in by_role_acc.values()
    ]
    by_role.sort(key=lambda r: (r["turns"], r["totalTokens"]), reverse=True)

    return {
        "status": "ok",
        "mode": "descriptive_only",
        "coveredTurns": covered_turns,
        "sidechainTurns": sidechain_turns,
        "primaryTurns": primary_turns,
        "sidechainTokens": sidechain_tokens,
        "sidechainCostUsd": _finite_round(sidechain_cost, 6),
        "sidechainSharePct": (
            _finite_round((sidechain_turns / total_classified) * 100.0, 2)
            if total_classified > 0
            else None
        ),
        "byRole": by_role[:_MAX_ITEMS],
        "latency": {
            "durationMs": _latency_summary(duration_vals),
            "ttftMs": _latency_summary(ttft_vals),
            "thinkingDurationMs": _latency_summary(thinking_vals),
        },
        "epistemicNote": epistemic_note,
    }


def run_phase2_diagnostics(
    events: list[dict[str, Any]],
    diagnostics_map: dict[Any, dict[str, Any]] | None = None,
    custom_pricing: dict[str, dict[str, float]] | None = None,
) -> dict[str, Any]:
    """Run all Phase 2 zero-LLM diagnostic analyzers using optional sidecar metadata."""
    _ = custom_pricing  # Reserved for future tier/cost-delta enrichments.

    total_turns = len(events)
    covered_turns = sum(1 for ev in events if _lookup_event_diag(ev, diagnostics_map))
    coverage_pct = _finite_round((covered_turns / total_turns) * 100.0, 2) if total_turns > 0 else 0.0

    return {
        "version": "phase2-v1",
        "zeroLlmInference": True,
        "sidecarCoverage": {
            "coveredTurns": covered_turns,
            "totalTurns": total_turns,
            "coveragePct": coverage_pct,
        },
        "pricingTier": analyze_pricing_tier(events, diagnostics_map),
        "toolOverhead": analyze_tool_overhead(events, diagnostics_map),
        "retryAndError": analyze_retry_and_error_storms(events, diagnostics_map),
        "contextUtilization": analyze_context_utilization(events, diagnostics_map),
        "subagentProfiler": analyze_subagent_profiler(events, diagnostics_map),
    }


_SEVERITY_RANK: dict[str, int] = {"critical": 0, "warn": 1, "info": 2}
_FLAT_TINY_OUTPUT_MAX = 16


def _advisor_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "off", "no")
    return default


def _advisor_int(value: Any, default: int, lo: int, hi: int) -> int:
    if value is None or isinstance(value, bool) or value == "":
        return default
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(f):
        return default
    return max(lo, min(hi, int(f)))


def _advisor_float(value: Any, default: float, lo: float, hi: float) -> float:
    if value is None or isinstance(value, bool) or value == "":
        return default
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(f):
        return default
    return max(lo, min(hi, f))


def _resolve_advisor_config(advisor_config: Any = None) -> dict[str, Any]:
    """Normalize AdvisorConfig instance, dict (snake/camel), or None to a safe dict."""
    def _get(snake: str, camel: str) -> Any:
        if advisor_config is None:
            return None
        if isinstance(advisor_config, dict):
            if snake in advisor_config:
                return advisor_config[snake]
            return advisor_config.get(camel)
        return getattr(advisor_config, snake, getattr(advisor_config, camel, None))

    return {
        "enabled": _advisor_bool(_get("enabled", "enabled"), True),
        "min_turns_for_advice": _advisor_int(_get("min_turns_for_advice", "minTurnsForAdvice"), 20, 1, 10_000),
        "cache_hit_warn_pct": _advisor_float(_get("cache_hit_warn_pct", "cacheHitWarnPct"), 35.0, 0.0, 100.0),
        "fragmentation_warn_ratio": _advisor_float(
            _get("fragmentation_warn_ratio", "fragmentationWarnRatio"), 0.65, 0.0, 1.0
        ),
        "loop_min_repeats": _advisor_int(_get("loop_min_repeats", "loopMinRepeats"), 3, 2, 50),
        "storm_warn_count": _advisor_int(_get("storm_warn_count", "stormWarnCount"), 1, 1, 100),
        "context_crit_util_pct": _advisor_float(_get("context_crit_util_pct", "contextCritUtilPct"), 90.0, 1.0, 100.0),
    }


def _advisor_thresholds_public(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "enabled": cfg["enabled"],
        "minTurnsForAdvice": cfg["min_turns_for_advice"],
        "cacheHitWarnPct": _finite_round(cfg["cache_hit_warn_pct"], 2),
        "fragmentationWarnRatio": _finite_round(cfg["fragmentation_warn_ratio"], 4),
        "loopMinRepeats": cfg["loop_min_repeats"],
        "stormWarnCount": cfg["storm_warn_count"],
        "contextCritUtilPct": _finite_round(cfg["context_crit_util_pct"], 2),
    }


def _canonical_tool_signature(diag: dict[str, Any] | None) -> tuple[tuple[str, int], ...] | None:
    if not diag:
        return None
    raw_tools = diag.get("tool_counts")
    if not isinstance(raw_tools, dict) or not raw_tools:
        return None
    pairs: list[tuple[str, int]] = []
    for k, v in raw_tools.items():
        name = _norm_opt_str(k)
        cnt = _safe_int(v)
        if name and cnt > 0:
            pairs.append((name, cnt))
    if not pairs:
        return None
    pairs.sort()
    return tuple(pairs)


def analyze_agent_loops(
    events: list[dict[str, Any]],
    diagnostics_map: dict[Any, dict[str, Any]] | None = None,
    *,
    min_repeats: int = 3,
) -> dict[str, Any]:
    """Detect repeated tool-signature loops gated on explicit distress signals."""
    gate = max(2, int(min_repeats))
    epistemic_note = (
        "Heuristic indicator only: flags repeated identical tool signatures only when paired "
        "with error, abort, denial, or flat-output distress signals. Does not inspect tool "
        "arguments or task outcomes."
    )

    by_session: dict[tuple[str, str, str], list[tuple[int, int, dict[str, Any]]]] = defaultdict(list)
    for idx, ev in enumerate(events):
        sid = str(ev.get("session_id") or "").strip()
        if not sid:
            continue
        by_session[_session_key(ev, sid)].append((_safe_int(ev.get("ts_ms")), idx, ev))

    sessions_with_tool_data = 0
    loops: list[dict[str, Any]] = []

    def _evaluate_run(
        node_id: str,
        sid: str,
        pattern: str,
        repeat_count: int,
        run: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        distress: set[str] = set()
        for item in run:
            if item["isError"]:
                distress.add("error")
            if item["turnAborted"]:
                distress.add("abort")
            if item["toolDenial"]:
                distress.add("tool_denial")

        if len(run) >= gate:
            if all(item["outputTokens"] <= 0 for item in run):
                distress.add("zero_output")
            first_out = run[0]["outputTokens"]
            if 0 < first_out <= _FLAT_TINY_OUTPUT_MAX and all(
                item["outputTokens"] == first_out for item in run
            ):
                distress.add("flat_output")

        if not distress:
            return None

        ts_vals = [item["tsMs"] for item in run if item["tsMs"] > 0]
        tools = sorted({tool_name for item in run for tool_name, _ in item["sig"]})
        run_tokens = sum(item["tokens"] for item in run)
        run_cost = sum(item["costUsd"] for item in run)
        return {
            "sessionId": sid,
            "agent": run[0]["agent"],
            "nodeId": node_id,
            "pattern": pattern,
            "repeatCount": repeat_count,
            "turnCount": len(run),
            "tools": tools,
            "distressSignals": sorted(distress),
            "tokens": run_tokens,
            "costUsd": _finite_round(run_cost, 6),
            "startTsMs": min(ts_vals) if ts_vals else None,
            "endTsMs": max(ts_vals) if ts_vals else None,
        }

    for (node_id, _raw_agent, sid), rows in by_session.items():
        rows.sort(key=lambda r: (r[0], r[1]))
        has_tool_data = False
        segments: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []

        for ts_ms, _orig_idx, ev in rows:
            diag = _lookup_event_diag(ev, diagnostics_map)
            sig = _canonical_tool_signature(diag)
            if sig is None:
                if current:
                    segments.append(current)
                    current = []
                continue
            has_tool_data = True
            _, _, _, output, prompt_total = _event_tokens(ev)
            current.append(
                {
                    "sig": sig,
                    "tsMs": ts_ms,
                    "agent": normalize_engine(ev.get("agent")),
                    "outputTokens": output,
                    "tokens": prompt_total + output,
                    "costUsd": _opt_nonneg_float(ev.get("cost_usd")) or 0.0,
                    "isError": bool(diag.get("is_error")) if diag else False,
                    "turnAborted": bool(diag.get("turn_aborted")) if diag else False,
                    "toolDenial": bool(_norm_opt_str(diag.get("tool_denial_kind"))) if diag else False,
                }
            )
        if current:
            segments.append(current)

        if has_tool_data:
            sessions_with_tool_data += 1

        for seg in segments:
            m = len(seg)
            i = 0
            while i < m:
                sig_i = seg[i]["sig"]
                j = i + 1
                while j < m and seg[j]["sig"] == sig_i:
                    j += 1
                run_len = j - i
                if run_len >= gate:
                    rec = _evaluate_run(node_id, sid, "consecutive", run_len, seg[i:j])
                    if rec is not None:
                        loops.append(rec)
                        i = j
                    else:
                        i = max(i + 1, j - 1)
                    continue

                if i + 1 < m and seg[i + 1]["sig"] != sig_i:
                    sig_a = sig_i
                    sig_b = seg[i + 1]["sig"]
                    k = i + 2
                    while k < m and seg[k]["sig"] == (sig_a if (k - i) % 2 == 0 else sig_b):
                        k += 1
                    end_k = k
                    tail_sig = seg[k - 1]["sig"]
                    tail_end = k
                    while tail_end < m and seg[tail_end]["sig"] == tail_sig:
                        tail_end += 1
                    if tail_end - (k - 1) >= gate:
                        tail_rec = _evaluate_run(
                            node_id, sid, "consecutive", tail_end - (k - 1), seg[k - 1 : tail_end]
                        )
                        if tail_rec is not None:
                            end_k = k - 1
                    cycle_len = end_k - i
                    repeats = cycle_len // 2
                    if cycle_len >= 4 and repeats >= gate:
                        rec = _evaluate_run(node_id, sid, "alternating", repeats, seg[i:end_k])
                        if rec is not None:
                            loops.append(rec)
                            i = end_k
                            continue

                i += 1

    loops.sort(key=lambda l: (l["tokens"], l["repeatCount"]), reverse=True)

    total_loop_count = len(loops)
    total_loop_tokens = sum(l["tokens"] for l in loops)
    total_loop_cost = sum(l["costUsd"] or 0.0 for l in loops)
    affected_sessions = len({(l["nodeId"], l["agent"], l["sessionId"]) for l in loops})
    loops = loops[:_MAX_ITEMS]

    return {
        "status": "no_data" if sessions_with_tool_data == 0 else "ok",
        "minRepeats": gate,
        "sessionsWithToolData": sessions_with_tool_data,
        "loopCount": total_loop_count,
        "affectedSessions": affected_sessions,
        "loopTokens": total_loop_tokens,
        "loopCostUsd": _finite_round(total_loop_cost, 6),
        "loops": loops,
        "epistemicNote": epistemic_note,
    }


def run_rule_advisor(
    phase1: dict[str, Any],
    phase2: dict[str, Any],
    loop_detector: dict[str, Any],
    *,
    advisor_config: Any = None,
) -> dict[str, Any]:
    """Evaluate deterministic, non-causal, threshold-gated optimization rules."""
    cfg = _resolve_advisor_config(advisor_config)
    thresholds = _advisor_thresholds_public(cfg)

    if not cfg["enabled"]:
        return {
            "status": "disabled",
            "enabled": False,
            "recommendationCount": 0,
            "recommendations": [],
            "thresholds": thresholds,
            "epistemicNote": "Rule-based advisor is disabled by configuration.",
        }

    p1 = phase1 if isinstance(phase1, dict) else {}
    p2 = phase2 if isinstance(phase2, dict) else {}
    ld = loop_detector if isinstance(loop_detector, dict) else {}

    summary = p1.get("summary") if isinstance(p1.get("summary"), dict) else {}
    total_turns = _safe_int(summary.get("totalTurns"))
    min_turns = cfg["min_turns_for_advice"]
    recs: list[dict[str, Any]] = []

    # 1. agent_loop_detected (deterministic high-signal rule; not gated by min_turns_for_advice)
    loop_count = _safe_int(ld.get("loopCount"))
    if loop_count > 0:
        loop_tokens = _safe_int(ld.get("loopTokens"))
        loop_cost = _opt_nonneg_float(ld.get("loopCostUsd")) or 0.0
        affected_sessions = _safe_int(ld.get("affectedSessions"))
        recs.append(
            {
                "ruleId": "agent_loop_detected",
                "severity": "critical" if loop_count >= 3 else "warn",
                "category": "reliability",
                "title": "Repeated tool-signature loops paired with distress signals",
                "summary": (
                    f"Detected {loop_count} loop candidate(s) across {affected_sessions} session(s) "
                    f"({loop_tokens} tokens, minRepeats={cfg['loop_min_repeats']})."
                ),
                "evidence": {
                    "loopCount": loop_count,
                    "affectedSessions": affected_sessions,
                    "loopTokens": loop_tokens,
                    "loopCostUsd": _finite_round(loop_cost, 6),
                    "minRepeatsThreshold": cfg["loop_min_repeats"],
                },
                "costBasisNote": (
                    "Reported loopCostUsd reflects the event cost basis mix; plan/API-equivalent "
                    "estimates are not actual billed savings."
                ),
                "limitations": (
                    "Does not inspect tool arguments or task outcomes. Some repeated calls may be "
                    "intentional retries during transient outages."
                ),
            }
        )

    # 2. retry_error_storm (deterministic high-signal rule; not gated by min_turns_for_advice)
    retry_err = p2.get("retryAndError") if isinstance(p2.get("retryAndError"), dict) else {}
    storms = retry_err.get("storms") if isinstance(retry_err.get("storms"), list) else []
    storm_count = (
        _safe_int(retry_err.get("totalStormCount"))
        if "totalStormCount" in retry_err
        else len(storms)
    )
    if storm_count >= cfg["storm_warn_count"]:
        err_tokens = _safe_int(retry_err.get("errorTurnTokens"))
        err_cost = _opt_nonneg_float(retry_err.get("errorTurnCostUsd")) or 0.0
        recs.append(
            {
                "ruleId": "retry_error_storm",
                "severity": "critical" if storm_count >= 3 else "warn",
                "category": "reliability",
                "title": "Error/abort storm clusters observed",
                "summary": (
                    f"Observed {storm_count} storm cluster(s) meeting threshold "
                    f">={cfg['storm_warn_count']} ({err_tokens} tokens on flagged turns)."
                ),
                "evidence": {
                    "stormCount": storm_count,
                    "stormWarnThreshold": cfg["storm_warn_count"],
                    "errorTurnTokens": err_tokens,
                    "errorTurnCostUsd": _finite_round(err_cost, 6),
                },
                "costBasisNote": (
                    "Reported errorTurnCostUsd reflects the event cost basis mix; plan/API-equivalent "
                    "estimates are not actual billed savings."
                ),
                "limitations": (
                    "Storm clusters indicate temporal grouping of errors/aborts without identifying "
                    "upstream root cause (provider outage, network, or prompt issue)."
                ),
            }
        )

    # 3. low_cache_hit_ratio (sample-gated)
    cache = p1.get("cache") if isinstance(p1.get("cache"), dict) else {}
    post_first_count = _safe_int(cache.get("postFirstTurnCount"))
    post_first_hit = _safe_float(cache.get("postFirstTurnCacheHitPercent"))
    if (
        total_turns >= min_turns
        and post_first_count >= min_turns
        and post_first_hit is not None
        and post_first_hit < cfg["cache_hit_warn_pct"]
    ):
        recs.append(
            {
                "ruleId": "low_cache_hit_ratio",
                "severity": "warn",
                "category": "cache_efficiency",
                "title": "Post-first-turn cache hit ratio below threshold",
                "summary": (
                    f"Observed post-first-turn cache hit ratio of {_finite_round(post_first_hit, 2)}% "
                    f"across {post_first_count} turns (threshold <{_finite_round(cfg['cache_hit_warn_pct'], 2)}%)."
                ),
                "evidence": {
                    "postFirstTurnCacheHitPercent": _finite_round(post_first_hit, 2),
                    "postFirstTurnCount": post_first_count,
                    "totalTurns": total_turns,
                    "cacheHitWarnPctThreshold": _finite_round(cfg["cache_hit_warn_pct"], 2),
                    "minTurnsForAdvice": min_turns,
                },
                "costBasisNote": (
                    "Lower cache hit ratios do not quantify exact dollar savings because cache pricing "
                    "and billing modes vary by provider and plan."
                ),
                "limitations": (
                    "Frequent idle gaps exceeding cache TTL, changing system prompts, or short unrelated "
                    "sessions can legitimately lower cache hit rates."
                ),
            }
        )

    # 4. session_fragmentation (sample-gated)
    frag_projects = cache.get("fragmentedProjects") if isinstance(cache.get("fragmentedProjects"), list) else []
    high_frag = [
        p
        for p in frag_projects
        if isinstance(p, dict)
        and (_safe_float(p.get("shortSessionRatio")) or 0.0) >= cfg["fragmentation_warn_ratio"]
    ]
    if total_turns >= min_turns and high_frag:
        top_ratio = max((_safe_float(p.get("shortSessionRatio")) or 0.0) for p in high_frag)
        recs.append(
            {
                "ruleId": "session_fragmentation",
                "severity": "info",
                "category": "workflow",
                "title": "High share of short sessions in active projects",
                "summary": (
                    f"{len(high_frag)} project(s) have short-session ratio "
                    f">={_finite_round(cfg['fragmentation_warn_ratio'], 4)} "
                    f"(highest observed: {_finite_round(top_ratio, 4)})."
                ),
                "evidence": {
                    "fragmentedProjectCount": len(high_frag),
                    "maxShortSessionRatio": _finite_round(top_ratio, 4),
                    "fragmentationWarnRatioThreshold": _finite_round(cfg["fragmentation_warn_ratio"], 4),
                    "totalTurns": total_turns,
                    "minTurnsForAdvice": min_turns,
                },
                "costBasisNote": (
                    "No billed savings are estimated from session counts; cold-start token overhead "
                    "depends on billing mode and prompt caching behavior."
                ),
                "limitations": (
                    "Short sessions are expected for quick Q&A or focused single-shot tasks and do "
                    "not necessarily indicate inefficient workflow."
                ),
            }
        )

    # 5. long_context_cliff (sample-gated)
    ctx_growth = p1.get("contextGrowth") if isinstance(p1.get("contextGrowth"), dict) else {}
    cliff_turns = _safe_int(ctx_growth.get("longContextCliffTurns"))
    if total_turns >= min_turns and cliff_turns > 0:
        cliff_sessions = (
            ctx_growth.get("longContextCliffSessions")
            if isinstance(ctx_growth.get("longContextCliffSessions"), list)
            else []
        )
        recs.append(
            {
                "ruleId": "long_context_cliff",
                "severity": "warn",
                "category": "context",
                "title": "Turns exceeded model long-context pricing threshold",
                "summary": (
                    f"Observed {cliff_turns} turn(s) across {len(cliff_sessions)} session(s) "
                    f"above model long-context thresholds."
                ),
                "evidence": {
                    "longContextCliffTurns": cliff_turns,
                    "longContextCliffSessions": len(cliff_sessions),
                    "totalTurns": total_turns,
                    "minTurnsForAdvice": min_turns,
                },
                "costBasisNote": (
                    "Long-context tier multipliers apply to API-priced models; plan/API-equivalent "
                    "values are not actual billed savings."
                ),
                "limitations": (
                    "Large prompts may be strictly necessary for repository-wide analysis or complex "
                    "multi-file changes."
                ),
            }
        )

    # 6. critical_context_utilization
    ctx_util = p2.get("contextUtilization") if isinstance(p2.get("contextUtilization"), dict) else {}
    crit_turns = _safe_int(ctx_util.get("criticalUtilizationTurns"))
    max_util = _safe_float(ctx_util.get("maxUtilizationPct"))
    if (max_util is not None and max_util >= cfg["context_crit_util_pct"]) or (
        max_util is None and crit_turns > 0
    ):
        if max_util is not None and abs(cfg["context_crit_util_pct"] - 90.0) >= 1e-6:
            summary = (
                f"Peak context window utilization reached {max_util:.1f}% "
                f"(configured threshold >={cfg['context_crit_util_pct']:.1f}%; "
                f"turns >=90%: {crit_turns})."
            )
            evidence = {
                "turnsAtOrAbove90Pct": crit_turns,
                "maxUtilizationPct": _finite_round(max_util, 2),
                "contextCritUtilPctThreshold": _finite_round(cfg["context_crit_util_pct"], 2),
            }
        else:
            summary = (
                f"Observed {crit_turns} critical utilization turn(s) "
                f"(max {_finite_round(max_util, 2) if max_util is not None else 'n/a'}%, "
                f"threshold >={_finite_round(cfg['context_crit_util_pct'], 2)}%)."
            )
            evidence = {
                "criticalUtilizationTurns": crit_turns,
                "maxUtilizationPct": _finite_round(max_util, 2),
                "contextCritUtilPctThreshold": _finite_round(cfg["context_crit_util_pct"], 2),
            }
        recs.append(
            {
                "ruleId": "critical_context_utilization",
                "severity": "warn",
                "category": "context",
                "title": "Context window utilization reached critical threshold",
                "summary": summary,
                "evidence": evidence,
                "costBasisNote": (
                    "Utilization measures token capacity pressure rather than actual billed cost."
                ),
                "limitations": (
                    "Context windows vary by model metadata; high utilization does not prove context "
                    "content was unnecessary."
                ),
            }
        )

    # 7. unpriced_model_coverage
    data_integrity = p1.get("dataIntegrity") if isinstance(p1.get("dataIntegrity"), dict) else {}
    cost_basis = data_integrity.get("costBasis") if isinstance(data_integrity.get("costBasis"), dict) else {}
    unpriced_turns = _safe_int(cost_basis.get("unpricedTurns"))
    if unpriced_turns > 0:
        recs.append(
            {
                "ruleId": "unpriced_model_coverage",
                "severity": "info",
                "category": "data_integrity",
                "title": "Some turns lack pricing coverage",
                "summary": f"Observed {unpriced_turns} unpriced turn(s) out of {total_turns} total turn(s).",
                "evidence": {
                    "unpricedTurns": unpriced_turns,
                    "totalTurns": total_turns,
                },
                "costBasisNote": (
                    "Unpriced turns are excluded from dollar totals; reported API-equivalent or "
                    "plan-equivalent costs are incomplete and not actual billed totals."
                ),
                "limitations": (
                    "New or custom models may require updated pricing entries before cost basis "
                    "coverage is complete."
                ),
            }
        )

    recs.sort(key=lambda r: (_SEVERITY_RANK.get(r["severity"], 9), r["ruleId"]))
    status = "ok" if recs else ("insufficient_data" if total_turns < min_turns else "ok")

    return {
        "status": status,
        "enabled": True,
        "recommendationCount": len(recs),
        "thresholds": thresholds,
        "recommendations": recs,
        "epistemicNote": (
            "Deterministic rule-based recommendations derived strictly from observed counters and "
            "configurable thresholds. Cost figures reflect the reported cost basis "
            "(plan/API-equivalent estimates are not actual billed savings)."
        ),
    }


def run_phase3_diagnostics(
    events: list[dict[str, Any]],
    phase1: dict[str, Any],
    phase2: dict[str, Any],
    diagnostics_map: dict[Any, dict[str, Any]] | None = None,
    *,
    advisor_config: Any = None,
) -> dict[str, Any]:
    """Run Phase 3 zero-LLM loop detector and rule-based advisor."""
    cfg = _resolve_advisor_config(advisor_config)
    loop_detector = analyze_agent_loops(
        events,
        diagnostics_map=diagnostics_map,
        min_repeats=cfg["loop_min_repeats"],
    )
    advisor = run_rule_advisor(
        phase1,
        phase2,
        loop_detector,
        advisor_config=advisor_config,
    )
    return {
        "version": "phase3-v1",
        "zeroLlmInference": True,
        "loopDetector": loop_detector,
        "advisor": advisor,
    }


def build_diagnostics_consumer_summary(full_diagnostics: dict[str, Any]) -> dict[str, Any]:
    """Build compact, privacy-safe read-only consumer envelope from full diagnostics."""
    full = full_diagnostics if isinstance(full_diagnostics, dict) else {}
    data_integrity = full.get("dataIntegrity") if isinstance(full.get("dataIntegrity"), dict) else {}
    cost_basis = data_integrity.get("costBasis") if isinstance(data_integrity.get("costBasis"), dict) else {}
    phase2 = full.get("phase2") if isinstance(full.get("phase2"), dict) else {}
    phase2_coverage = phase2.get("sidecarCoverage") if isinstance(phase2.get("sidecarCoverage"), dict) else {}
    phase3 = full.get("phase3") if isinstance(full.get("phase3"), dict) else {}
    ld = phase3.get("loopDetector") if isinstance(phase3.get("loopDetector"), dict) else {}
    raw_loops = ld.get("loops") if isinstance(ld.get("loops"), list) else []
    advisor = phase3.get("advisor") if isinstance(phase3.get("advisor"), dict) else {}

    return {
        "schemaVersion": "diagnostics-summary-v1",
        "generatedAt": full.get("generatedAt"),
        "filters": full.get("filters"),
        "zeroLlmInference": True,
        "phase1Summary": full.get("summary", {}),
        "costBasis": cost_basis,
        "phase2Coverage": phase2_coverage,
        "loopSummary": {
            "status": ld.get("status", "no_data"),
            "loopCount": _safe_int(ld.get("loopCount")),
            "affectedSessions": _safe_int(ld.get("affectedSessions")),
            "loopTokens": _safe_int(ld.get("loopTokens")),
            "loopCostUsd": _finite_round(ld.get("loopCostUsd"), 6),
            "loops": raw_loops[:5],
        },
        "advisor": advisor,
    }


__all__ = [
    "analyze_adaptive_anomalies",
    "analyze_agent_loops",
    "analyze_cache_diagnostics",
    "analyze_context_growth",
    "analyze_context_utilization",
    "analyze_data_integrity",
    "analyze_descriptive_cohorts",
    "analyze_pricing_tier",
    "analyze_quota_attribution",
    "analyze_retry_and_error_storms",
    "analyze_subagent_profiler",
    "analyze_tool_overhead",
    "build_diagnostics_consumer_summary",
    "run_phase1_diagnostics",
    "run_phase2_diagnostics",
    "run_phase3_diagnostics",
    "run_rule_advisor",
]
