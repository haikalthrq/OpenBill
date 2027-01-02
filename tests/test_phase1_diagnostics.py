"""Regression and epistemic-boundary tests for Phase 1 zero-LLM diagnostics."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from openbill.aggregator import HubAggregator
from openbill.capabilities import (
    FLAG_CACHE_READ_UNREPORTED,
    FLAG_CACHE_WRITE_UNAVAILABLE,
    FLAG_REASONING_UNAVAILABLE,
    FLAG_REASONING_UNREPORTED,
)
from openbill.config import OpenBillConfig
from openbill.diagnostics import (
    analyze_adaptive_anomalies,
    analyze_cache_diagnostics,
    analyze_context_growth,
    analyze_data_integrity,
    analyze_descriptive_cohorts,
    analyze_quota_attribution,
    run_phase1_diagnostics,
)
from openbill.parsers.base import UsageEvent
from openbill.pricing import lookup_rate
from openbill.quotas import QuotaManager
from openbill.server import OpenBillHandler, OpenBillServer
from openbill.storage import UsageStore


_BASE_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z (synthetic fixed anchor)
_MIN_MS = 60_000
_HOUR_MS = 3_600_000
_DAY_MS = 86_400_000


def _make_event(
    *,
    session_id: str = "sess-1",
    ts_ms: int = _BASE_MS,
    agent: str = "claude",
    provider: str = "anthropic",
    model: str = "claude-opus-5-6",
    project_name: str = "proj-alpha",
    input_tokens: int = 1_000,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_write_1h_tokens: int = 0,
    output_tokens: int = 500,
    reasoning_tokens: int = 0,
    reasoning_effort: str = "",
    cost_usd: float | None = 0.01,
    cost_source: str = "estimated",
    billing_mode: str = "plan",
    data_quality_flags: str = "",
    node_id: str = "node-a",
    account_key: str | None = None,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "session_id": session_id,
        "ts_ms": ts_ms,
        "agent": agent,
        "provider": provider,
        "model": model,
        "project_name": project_name,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "cache_write_1h_tokens": cache_write_1h_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "reasoning_effort": reasoning_effort,
        "cost_usd": cost_usd,
        "cost_source": cost_source,
        "billing_mode": billing_mode,
        "data_quality_flags": data_quality_flags,
        "node_id": node_id,
    }
    if account_key is not None:
        ev["account_key"] = account_key
    return ev


def _make_quota_row(
    *,
    observed_ms: int,
    used_percent: float,
    node_id: str = "node-a",
    agent: str = "claude",
    window_kind: str = "5h",
    resets_at_ms: int | None = None,
    account_key: str = "acct:default",
    source: str = "probe",
) -> dict[str, Any]:
    return {
        "node_id": node_id,
        "agent": agent,
        "account_key": account_key,
        "window_kind": window_kind,
        "observed_ms": observed_ms,
        "used_percent": used_percent,
        "resets_at_ms": resets_at_ms,
        "source": source,
    }


def _make_usage_event(
    *,
    event_id: str,
    ts_ms: int,
    session_id: str = "sess-db-1",
    agent: str = "claude",
    provider: str = "anthropic",
    model: str = "claude-opus-5-6",
    project_key: str = "proj-alpha",
    project_name: str = "proj-alpha",
    project_path: str = "/synthetic/hidden/workspace/proj-alpha",
    input_tokens: int = 2_000,
    cache_read_tokens: int = 1_000,
    cache_write_tokens: int = 500,
    output_tokens: int = 400,
    reasoning_tokens: int = 100,
    cost_usd: float | None = 0.05,
    cost_source: str = "estimated",
    billing_mode: str = "plan",
    source_file: str = "synthetic://events-1.jsonl",
    data_quality_flags: str = "",
) -> UsageEvent:
    return UsageEvent(
        event_id=event_id,
        agent=agent,
        provider=provider,
        model=model,
        project_key=project_key,
        project_name=project_name,
        project_path=project_path,
        session_id=session_id,
        ts_ms=ts_ms,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        cost_usd=cost_usd,
        cost_source=cost_source,
        billing_mode=billing_mode,
        source_file=source_file,
        data_quality_flags=data_quality_flags,
    )


class TestAdaptiveAnomalies(unittest.TestCase):
    """#1 Adaptive baseline & minimum sample-size gate."""

    def test_min_sample_size_gate_suppresses_huge_outlier(self) -> None:
        events = [
            _make_event(session_id="s1", input_tokens=9_000, output_tokens=1_000, ts_ms=_BASE_MS),
            _make_event(session_id="s2", input_tokens=9_500, output_tokens=500, ts_ms=_BASE_MS + _DAY_MS),
            _make_event(session_id="s3", input_tokens=490_000, output_tokens=10_000, ts_ms=_BASE_MS + 2 * _DAY_MS),
        ]
        res = analyze_adaptive_anomalies(events, min_samples=5)
        self.assertEqual(res["sessions"]["status"], "insufficient_data")
        self.assertEqual(res["sessions"]["items"], [])
        self.assertEqual(res["sessions"]["sampleCount"], 3)
        self.assertEqual(res["sessions"]["minSamplesRequired"], 5)
        self.assertEqual(res["status"], "insufficient_data")
        self.assertTrue(res["epistemicNote"])

    def test_extreme_outlier_flagged_with_robust_z_and_metadata(self) -> None:
        normal_tokens = [9_500, 9_800, 10_000, 10_200, 10_400, 10_600]
        events = [
            _make_event(
                session_id=f"normal-{i}",
                input_tokens=tok - 1_000,
                output_tokens=1_000,
                cost_usd=0.10 + i * 0.002,
                ts_ms=_BASE_MS + i * _DAY_MS,
            )
            for i, tok in enumerate(normal_tokens)
        ]
        events.append(
            _make_event(
                session_id="outlier-session",
                input_tokens=195_000,
                output_tokens=5_000,
                cost_usd=2.50,
                ts_ms=_BASE_MS + 6 * _DAY_MS,
            )
        )

        res = analyze_adaptive_anomalies(events, min_samples=5)
        self.assertEqual(res["sessions"]["status"], "ok")
        self.assertTrue(res["epistemicNote"])

        matching = [
            item
            for item in res["sessions"]["items"]
            if item.get("sessionId") == "outlier-session" and item["metric"] == "tokensPerTurn"
        ]
        self.assertEqual(len(matching), 1)
        outlier = matching[0]
        self.assertEqual(outlier["indication"], "elevated_consumption")
        self.assertGreaterEqual(outlier["robustZ"], 3.5)
        self.assertIsNotNone(outlier["baselineMedian"])
        self.assertIsNotNone(outlier["baselineMad"])
        self.assertEqual(outlier["sampleCount"], 7)

    def test_zero_variance_cohort_produces_no_anomalies(self) -> None:
        events = [
            _make_event(
                session_id=f"same-{i}",
                input_tokens=9_000,
                output_tokens=1_000,
                cost_usd=0.25,
                ts_ms=_BASE_MS + i * _DAY_MS,
            )
            for i in range(6)
        ]
        res = analyze_adaptive_anomalies(events, min_samples=5)
        self.assertEqual(res["sessions"]["status"], "ok")
        self.assertEqual(res["sessions"]["items"], [])
        self.assertEqual(res["daily"]["items"], [])


class TestCacheAndFragmentation(unittest.TestCase):
    """#2 Cache diagnostics & #9 session fragmentation."""

    def test_first_turn_cold_start_excluded_from_post_first_hit_and_idle_waste(self) -> None:
        events = [
            # Turn 1: cold start (0 cache read)
            _make_event(session_id="s1", ts_ms=_BASE_MS, input_tokens=10_000, cache_read_tokens=0),
            # Turn 2: warm hit 10s later
            _make_event(session_id="s1", ts_ms=_BASE_MS + 10_000, input_tokens=2_000, cache_read_tokens=8_000),
        ]
        res = analyze_cache_diagnostics(events)
        self.assertEqual(res["firstTurnCount"], 1)
        self.assertEqual(res["postFirstTurnCount"], 1)
        self.assertEqual(res["idleGap5mMisses"], 0)
        self.assertEqual(res["idleGap1hMisses"], 0)
        self.assertEqual(res["postFirstTurnCacheHitPercent"], 80.0)
        self.assertEqual(res["overallCacheHitPercent"], 40.0)

    def test_unreported_cache_read_excluded_from_hit_ratio(self) -> None:
        events = [
            _make_event(
                session_id="s1",
                ts_ms=_BASE_MS,
                input_tokens=10_000,
                cache_read_tokens=0,
                data_quality_flags=FLAG_CACHE_READ_UNREPORTED,
            ),
            _make_event(
                session_id="s1",
                ts_ms=_BASE_MS + 10_000,
                input_tokens=2_000,
                cache_read_tokens=8_000,
            ),
        ]
        res = analyze_cache_diagnostics(events)
        self.assertEqual(res["excludedUnreportedTurns"], 1)
        self.assertEqual(res["overallCacheHitPercent"], 80.0)

    def test_idle_gap_5m_and_1h_misses(self) -> None:
        events = [
            _make_event(session_id="s1", ts_ms=_BASE_MS, input_tokens=10_000, cache_read_tokens=0),
            # After 10m (> 5m, <= 1h) with cache read drop + cache write
            _make_event(
                session_id="s1",
                ts_ms=_BASE_MS + 10 * _MIN_MS,
                input_tokens=2_000,
                cache_read_tokens=0,
                cache_write_tokens=8_000,
            ),
            # After 2h (> 1h) with cache read drop + cache write
            _make_event(
                session_id="s1",
                ts_ms=_BASE_MS + 10 * _MIN_MS + 2 * _HOUR_MS,
                input_tokens=1_000,
                cache_read_tokens=0,
                cache_write_tokens=9_000,
            ),
        ]
        res = analyze_cache_diagnostics(events)
        self.assertEqual(res["idleGap5mMisses"], 2)
        self.assertEqual(res["idleGap1hMisses"], 1)

    def test_short_claude_session_1h_ttl_counted(self) -> None:
        events = [
            _make_event(
                session_id="short-ttl",
                agent="claude",
                ts_ms=_BASE_MS,
                input_tokens=1_000,
                cache_write_tokens=4_000,
                cache_write_1h_tokens=4_000,
            ),
            _make_event(
                session_id="short-ttl",
                agent="claude",
                ts_ms=_BASE_MS + 60_000,
                input_tokens=500,
                cache_write_tokens=1_000,
                cache_write_1h_tokens=1_000,
            ),
            # Longer session (>= 5m) must NOT be counted as short-session 1h TTL
            _make_event(
                session_id="long-ttl",
                agent="claude",
                ts_ms=_BASE_MS,
                input_tokens=1_000,
                cache_write_tokens=2_000,
                cache_write_1h_tokens=2_000,
            ),
            _make_event(
                session_id="long-ttl",
                agent="claude",
                ts_ms=_BASE_MS + 10 * _MIN_MS,
                input_tokens=500,
                cache_read_tokens=2_000,
            ),
        ]
        res = analyze_cache_diagnostics(events)
        self.assertEqual(res["shortSession1hTtlCount"], 1)
        self.assertEqual(res["shortSession1hTtlTokens"], 5_000)

    def test_fragmented_projects_short_session_ratio(self) -> None:
        events = [
            # 1-turn session
            _make_event(session_id="frag-1", project_name="frag-proj", ts_ms=_BASE_MS, input_tokens=3_000),
            # 2-turn session
            _make_event(session_id="frag-2", project_name="frag-proj", ts_ms=_BASE_MS, input_tokens=2_000),
            _make_event(session_id="frag-2", project_name="frag-proj", ts_ms=_BASE_MS + 1_000, input_tokens=500),
            # 1-turn session
            _make_event(session_id="frag-3", project_name="frag-proj", ts_ms=_BASE_MS, input_tokens=4_000),
            # 3-turn session (NOT short)
            _make_event(session_id="long-1", project_name="frag-proj", ts_ms=_BASE_MS, input_tokens=1_000),
            _make_event(session_id="long-1", project_name="frag-proj", ts_ms=_BASE_MS + 1_000, input_tokens=1_000),
            _make_event(session_id="long-1", project_name="frag-proj", ts_ms=_BASE_MS + 2_000, input_tokens=1_000),
        ]
        res = analyze_cache_diagnostics(events)
        self.assertEqual(len(res["fragmentedProjects"]), 1)
        proj = res["fragmentedProjects"][0]
        self.assertEqual(proj["projectName"], "frag-proj")
        self.assertEqual(proj["totalSessions"], 4)
        self.assertEqual(proj["shortSessions"], 3)
        self.assertEqual(proj["shortSessionRatio"], 0.75)
        self.assertEqual(proj["coldStartInputTokens"], 9_000)


class TestContextGrowthCliff(unittest.TestCase):
    """#3 Context growth & exact long-context pricing cliff boundary."""

    def test_long_context_cliff_exact_boundary(self) -> None:
        rate = lookup_rate("gemini-2.5-pro")
        self.assertIsNotNone(rate)
        assert rate is not None and rate.long_context_threshold is not None
        threshold = rate.long_context_threshold
        self.assertEqual(threshold, 200_000)

        events = [
            # Exactly at threshold: NOT a cliff crossing
            _make_event(
                session_id="at-threshold",
                agent="agy",
                provider="google",
                model="gemini-2.5-pro",
                input_tokens=threshold,
                output_tokens=1_000,
                ts_ms=_BASE_MS,
            ),
            # One token above threshold: IS a cliff crossing
            _make_event(
                session_id="over-threshold",
                agent="agy",
                provider="google",
                model="gemini-2.5-pro",
                input_tokens=threshold + 1,
                output_tokens=1_000,
                ts_ms=_BASE_MS + _MIN_MS,
            ),
        ]
        res = analyze_context_growth(events)
        self.assertEqual(res["longContextCliffTurns"], 1)
        self.assertEqual(len(res["longContextCliffSessions"]), 1)
        cliff = res["longContextCliffSessions"][0]
        self.assertEqual(cliff["sessionId"], "over-threshold")
        self.assertEqual(cliff["threshold"], threshold)
        self.assertEqual(cliff["peakPromptTokens"], threshold + 1)
        self.assertEqual(cliff["cliffTurns"], 1)
        self.assertTrue(res["epistemicNote"])


class TestDataIntegrity(unittest.TestCase):
    """#5 Data integrity flags and cost-basis separation."""

    def test_flag_counts_and_cost_basis_separation(self) -> None:
        events = [
            _make_event(
                billing_mode="api",
                cost_source="reported",
                cost_usd=1.25,
                data_quality_flags=FLAG_REASONING_UNAVAILABLE,
            ),
            _make_event(
                billing_mode="api",
                cost_source="estimated",
                cost_usd=2.50,
                data_quality_flags=FLAG_REASONING_UNREPORTED,
            ),
            _make_event(
                billing_mode="plan",
                cost_source="estimated",
                cost_usd=3.75,
                data_quality_flags=f"{FLAG_CACHE_WRITE_UNAVAILABLE},fork_lineage_unified",
            ),
            _make_event(
                billing_mode="plan",
                cost_source="reported",
                cost_usd=0.50,
                data_quality_flags="codex_counter_reset",
            ),
            _make_event(
                billing_mode="api",
                cost_source="unpriced",
                cost_usd=None,
                data_quality_flags="unpriced_model",
            ),
        ]
        res = analyze_data_integrity(events)
        self.assertEqual(res["totalTurns"], 5)

        flags = res["flagCounts"]
        self.assertEqual(flags[FLAG_REASONING_UNAVAILABLE], 1)
        self.assertEqual(flags[FLAG_REASONING_UNREPORTED], 1)
        self.assertEqual(flags[FLAG_CACHE_WRITE_UNAVAILABLE], 1)
        self.assertEqual(flags["unpriced_model"], 1)
        self.assertEqual(flags["fork_lineage_unified"], 1)
        self.assertEqual(flags["codex_counter_reset"], 1)

        basis = res["costBasis"]
        self.assertEqual(basis["actualBilledUsd"], 1.25)
        self.assertEqual(basis["actualBilledTurns"], 1)
        self.assertEqual(basis["apiEstimatedUsd"], 2.50)
        self.assertEqual(basis["apiEstimatedTurns"], 1)
        self.assertEqual(basis["planEquivalentUsd"], 3.75)
        self.assertEqual(basis["planEquivalentTurns"], 1)
        self.assertEqual(basis["planReportedUsd"], 0.50)
        self.assertEqual(basis["planReportedTurns"], 1)
        self.assertEqual(basis["unpricedTurns"], 1)


class TestQuotaAttribution(unittest.TestCase):
    """#6 Burn-rate quota attribution enforcing the strict 3-part epistemic rule."""

    def test_single_project_window(self) -> None:
        reset_ms = _BASE_MS + 5 * _HOUR_MS
        history = [
            _make_quota_row(observed_ms=_BASE_MS, used_percent=10.0, resets_at_ms=reset_ms),
            _make_quota_row(observed_ms=_BASE_MS + 30 * _MIN_MS, used_percent=35.0, resets_at_ms=reset_ms),
        ]
        events = [
            _make_event(
                ts_ms=_BASE_MS + 10 * _MIN_MS,
                agent="claude",
                billing_mode="plan",
                project_name="solo-proj",
                input_tokens=5_000,
                output_tokens=1_000,
            )
        ]
        res = analyze_quota_attribution(events, history)
        self.assertEqual(res["status"], "ok")
        win = res["windows"][0]
        self.assertEqual(win["measuredPoolDeltaPct"], 25.0)
        self.assertEqual(win["attributionConfidence"], "single_local_project")
        self.assertEqual(win["unexplainedPortion"]["status"], "single_local_project")
        self.assertIsNone(win["unexplainedPortion"]["unexplainedPct"])

    def test_shared_pool_two_concurrent_projects(self) -> None:
        reset_ms = _BASE_MS + 5 * _HOUR_MS
        history = [
            _make_quota_row(observed_ms=_BASE_MS, used_percent=10.0, resets_at_ms=reset_ms),
            _make_quota_row(observed_ms=_BASE_MS + 30 * _MIN_MS, used_percent=50.0, resets_at_ms=reset_ms),
        ]
        events = [
            _make_event(ts_ms=_BASE_MS + 5 * _MIN_MS, project_name="proj-a", input_tokens=3_000, output_tokens=1_000),
            _make_event(ts_ms=_BASE_MS + 15 * _MIN_MS, project_name="proj-b", input_tokens=3_000, output_tokens=1_000),
        ]
        res = analyze_quota_attribution(events, history)
        win = res["windows"][0]
        self.assertEqual(win["measuredPoolDeltaPct"], 40.0)
        self.assertEqual(win["attributionConfidence"], "low_shared_pool_estimate")
        self.assertEqual(win["unexplainedPortion"]["status"], "shared_pool_ambiguous")
        self.assertIsNone(win["unexplainedPortion"]["unexplainedPct"])

    def test_external_unexplained_quota_drop(self) -> None:
        reset_ms = _BASE_MS + 5 * _HOUR_MS
        history = [
            _make_quota_row(observed_ms=_BASE_MS, used_percent=12.0, resets_at_ms=reset_ms),
            _make_quota_row(observed_ms=_BASE_MS + 30 * _MIN_MS, used_percent=32.0, resets_at_ms=reset_ms),
        ]
        res = analyze_quota_attribution([], history)
        win = res["windows"][0]
        self.assertEqual(win["measuredPoolDeltaPct"], 20.0)
        self.assertEqual(win["unexplainedPortion"]["status"], "fully_unexplained")
        self.assertEqual(win["unexplainedPortion"]["unexplainedPct"], 20.0)

    def test_reset_handling_never_subtracts_or_counts_negative_burn(self) -> None:
        reset_1 = _BASE_MS + 5 * _HOUR_MS
        reset_2 = _BASE_MS + 10 * _HOUR_MS
        history = [
            _make_quota_row(observed_ms=_BASE_MS, used_percent=60.0, resets_at_ms=reset_1),
            _make_quota_row(observed_ms=_BASE_MS + 10 * _MIN_MS, used_percent=80.0, resets_at_ms=reset_1),  # +20%
            _make_quota_row(observed_ms=_BASE_MS + 20 * _MIN_MS, used_percent=10.0, resets_at_ms=reset_1),  # drop: skip
            _make_quota_row(observed_ms=_BASE_MS + 30 * _MIN_MS, used_percent=25.0, resets_at_ms=reset_2),  # reset changed: skip
            _make_quota_row(observed_ms=_BASE_MS + 40 * _MIN_MS, used_percent=30.0, resets_at_ms=reset_2),  # +5%
        ]
        res = analyze_quota_attribution([], history)
        win = res["windows"][0]
        self.assertEqual(win["measuredPoolDeltaPct"], 25.0)
        self.assertGreaterEqual(win["measuredPoolDeltaPct"], 0.0)

    def test_cross_provider_isolation_agy_claude_model_does_not_match_claude_pool(self) -> None:
        reset_ms = _BASE_MS + 5 * _HOUR_MS
        history = [
            _make_quota_row(observed_ms=_BASE_MS, used_percent=10.0, agent="claude", resets_at_ms=reset_ms),
            _make_quota_row(observed_ms=_BASE_MS + 30 * _MIN_MS, used_percent=30.0, agent="claude", resets_at_ms=reset_ms),
        ]
        events = [
            _make_event(
                ts_ms=_BASE_MS + 10 * _MIN_MS,
                agent="agy",
                provider="anthropic",
                model="claude-opus-5-6",
                billing_mode="plan",
                project_name="cross-proj",
            )
        ]
        res = analyze_quota_attribution(events, history)
        win = res["windows"][0]
        self.assertEqual(win["estimatedAttribution"], [])
        self.assertEqual(win["attributionConfidence"], "none")
        self.assertEqual(win["unexplainedPortion"]["status"], "fully_unexplained")
        self.assertEqual(win["unexplainedPortion"]["unexplainedPct"], 20.0)

    def test_email_account_key_never_appears_in_output(self) -> None:
        email = "alice@example.com"
        reset_ms = _BASE_MS + 5 * _HOUR_MS
        history = [
            _make_quota_row(observed_ms=_BASE_MS, used_percent=10.0, resets_at_ms=reset_ms, account_key=email),
            _make_quota_row(observed_ms=_BASE_MS + 30 * _MIN_MS, used_percent=25.0, resets_at_ms=reset_ms, account_key=email),
        ]
        events = [
            _make_event(ts_ms=_BASE_MS + 10 * _MIN_MS, account_key=email, project_name="priv-proj"),
        ]
        res = analyze_quota_attribution(events, history)
        serialized = json.dumps(res, allow_nan=False)
        self.assertNotIn(email, serialized)

    def test_distinct_profiles_and_accounts_do_not_interleave(self) -> None:
        reset_ms = _BASE_MS + 5 * _HOUR_MS
        history = [
            _make_quota_row(
                observed_ms=_BASE_MS,
                used_percent=10.0,
                agent="codex",
                account_key="acctA",
                resets_at_ms=reset_ms,
            ),
            _make_quota_row(
                observed_ms=_BASE_MS + 5 * _MIN_MS,
                used_percent=60.0,
                agent="codex:work",
                account_key="acctB",
                resets_at_ms=reset_ms,
            ),
            _make_quota_row(
                observed_ms=_BASE_MS + 10 * _MIN_MS,
                used_percent=10.0,
                agent="codex",
                account_key="acctA",
                resets_at_ms=reset_ms,
            ),
            _make_quota_row(
                observed_ms=_BASE_MS + 15 * _MIN_MS,
                used_percent=60.0,
                agent="codex:work",
                account_key="acctB",
                resets_at_ms=reset_ms,
            ),
        ]
        res = analyze_quota_attribution([], history)
        windows = res["windows"]
        self.assertEqual(len(windows), 2)
        for win in windows:
            self.assertEqual(win["measuredPoolDeltaPct"], 0.0)
        serialized = json.dumps(res, allow_nan=False)
        self.assertNotIn("acctA", serialized)
        self.assertNotIn("acctB", serialized)

    def test_reset_only_series_returns_none_delta(self) -> None:
        reset_ms = _BASE_MS + 5 * _HOUR_MS
        history = [
            _make_quota_row(observed_ms=_BASE_MS, used_percent=80.0, resets_at_ms=reset_ms),
            _make_quota_row(observed_ms=_BASE_MS + 15 * _MIN_MS, used_percent=10.0, resets_at_ms=reset_ms),
        ]
        res = analyze_quota_attribution([], history)
        win = res["windows"][0]
        self.assertIsNone(win["measuredPoolDeltaPct"])
        self.assertEqual(win["unexplainedPortion"]["status"], "unmeasured")


class TestDescriptiveCohorts(unittest.TestCase):
    """#10 Model and #11 reasoning descriptive-only cohorts."""

    def test_descriptive_only_mode_exclusions_and_sample_sufficiency(self) -> None:
        events = [
            # 3 valid reasoning turns for (model, "high")
            _make_event(
                model="claude-opus-5-6",
                reasoning_effort="high",
                reasoning_tokens=400,
                output_tokens=1_000,
            )
            for _ in range(3)
        ] + [
            # 1 turn for (model, "low") -> below min_turns_per_cohort=3
            _make_event(
                model="claude-opus-5-6",
                reasoning_effort="low",
                reasoning_tokens=100,
                output_tokens=500,
            ),
            # Excluded: reasoning_unavailable
            _make_event(
                model="claude-opus-5-6",
                reasoning_effort="high",
                reasoning_tokens=0,
                output_tokens=500,
                data_quality_flags=FLAG_REASONING_UNAVAILABLE,
            ),
            # Excluded: reasoning_unreported
            _make_event(
                model="claude-opus-5-6",
                reasoning_effort="medium",
                reasoning_tokens=0,
                output_tokens=500,
                data_quality_flags=FLAG_REASONING_UNREPORTED,
            ),
        ]

        res = analyze_descriptive_cohorts(events, min_turns_per_cohort=3)
        self.assertEqual(res["mode"], "descriptive_only")
        self.assertTrue(res["epistemicNote"])
        self.assertEqual(res["excludedTurns"], 2)

        by_effort = {row["reasoningEffort"]: row for row in res["reasoningCohorts"]}
        self.assertEqual(set(by_effort.keys()), {"high", "low"})
        self.assertEqual(by_effort["high"]["turns"], 3)
        self.assertTrue(by_effort["high"]["sampleSufficient"])
        self.assertEqual(by_effort["low"]["turns"], 1)
        self.assertFalse(by_effort["low"]["sampleSufficient"])

        # Sanity check that run_phase1_diagnostics wires every section cleanly
        full = run_phase1_diagnostics(events, min_samples=3, min_turns_per_cohort=3)
        self.assertTrue(full["zeroLlmInference"])
        json.dumps(full, allow_nan=False)


class TestEndToEndDiagnostics(unittest.TestCase):
    """End-to-end HubAggregator.build_diagnostics and HTTP GET /api/diagnostics."""

    def _build_temp_env(
        self,
        tmp_dir: str,
        *,
        dashboard_password: str = "",
    ) -> tuple[OpenBillConfig, UsageStore, QuotaManager, HubAggregator]:
        db_path = Path(tmp_dir) / "openbill-test.sqlite"
        cfg = OpenBillConfig(
            node_id="test-node",
            node_name="Test Node",
            node_role="pc",
            host="127.0.0.1",
            port=0,
            cache_db_path=str(db_path),
            dashboard_password=dashboard_password,
            wsl_enabled=False,
            live_probes_enabled=False,
        )
        store = UsageStore(db_path)
        quotas = QuotaManager(store, cfg)
        hub = HubAggregator(store, cfg, quotas)
        hub._last_local_sync_ms = int(time.time() * 1000)
        return cfg, store, quotas, hub

    def test_build_diagnostics_quota_history_ordering_and_privacy(self) -> None:
        now_ms = int(time.time() * 1000)
        email = "alice@example.com"
        hidden_path = "/synthetic/hidden/workspace/proj-alpha"
        with tempfile.TemporaryDirectory() as tmp_dir:
            _, store, _, hub = self._build_temp_env(tmp_dir)
            try:
                events = [
                    _make_usage_event(
                        event_id=f"ev-{i}",
                        session_id=f"sess-{i}",
                        ts_ms=now_ms - (i + 1) * 60_000,
                        project_key="proj-alpha",
                        project_name="proj-alpha",
                        project_path=hidden_path,
                    )
                    for i in range(6)
                ] + [
                    _make_usage_event(
                        event_id="ev-other",
                        session_id="sess-other",
                        ts_ms=now_ms - 120_000,
                        project_key="proj-beta",
                        project_name="proj-beta",
                        project_path="/synthetic/hidden/workspace/proj-beta",
                    )
                ]
                store.replace_file_events(
                    agent="claude",
                    source_file="synthetic://events-1.jsonl",
                    mtime_ns=1,
                    size_bytes=100,
                    indexed_at_ms=now_ms,
                    events=events,
                )

                reset_ms = now_ms + 4 * _HOUR_MS
                # Intentionally supply out-of-order samples to verify oldest-first ordering
                store.record_quota_samples(
                    [
                        _make_quota_row(
                            node_id="test-node",
                            observed_ms=now_ms - 10 * _MIN_MS,
                            used_percent=25.0,
                            resets_at_ms=reset_ms,
                            account_key=email,
                        ),
                        _make_quota_row(
                            node_id="test-node",
                            observed_ms=now_ms - 30 * _MIN_MS,
                            used_percent=10.0,
                            resets_at_ms=reset_ms,
                            account_key=email,
                        ),
                    ],
                    now_ms=now_ms,
                )

                qh = store.query_all_quota_history(since_ms=now_ms - _HOUR_MS, until_ms=now_ms)
                self.assertEqual(len(qh), 2)
                self.assertLessEqual(qh[0]["observed_ms"], qh[1]["observed_ms"])

                diag = hub.build_diagnostics(rng="7d", project_filter="proj-alpha", min_samples=5)
                serialized = json.dumps(diag, allow_nan=False)

                self.assertTrue(diag["zeroLlmInference"])
                self.assertIn("capabilities", diag)
                self.assertEqual(diag["summary"]["totalTurns"], 6)
                self.assertNotIn("project_path", serialized)
                self.assertNotIn(hidden_path, serialized)
                self.assertNotIn(email, serialized)
            finally:
                store.close()

    def test_filtered_project_view_preserves_full_pool_attribution(self) -> None:
        now_ms = int(time.time() * 1000)
        with tempfile.TemporaryDirectory() as tmp_dir:
            _, store, _, hub = self._build_temp_env(tmp_dir)
            try:
                store.replace_file_events(
                    agent="claude",
                    source_file="synthetic://shared-pool.jsonl",
                    mtime_ns=1,
                    size_bytes=100,
                    indexed_at_ms=now_ms,
                    events=[
                        _make_usage_event(
                            event_id="ev-proja",
                            session_id="sess-proja",
                            ts_ms=now_ms - 25 * _MIN_MS,
                            agent="claude",
                            project_key="ProjA",
                            project_name="ProjA",
                            project_path="/synthetic/hidden/workspace/ProjA",
                            input_tokens=3_000,
                            output_tokens=1_000,
                        ),
                        _make_usage_event(
                            event_id="ev-projb",
                            session_id="sess-projb",
                            ts_ms=now_ms - 15 * _MIN_MS,
                            agent="claude",
                            project_key="ProjB",
                            project_name="ProjB",
                            project_path="/synthetic/hidden/workspace/ProjB",
                            input_tokens=3_000,
                            output_tokens=1_000,
                        ),
                    ],
                )

                reset_ms = now_ms + 4 * _HOUR_MS
                store.record_quota_samples(
                    [
                        _make_quota_row(
                            node_id="test-node",
                            agent="claude",
                            observed_ms=now_ms - 30 * _MIN_MS,
                            used_percent=10.0,
                            resets_at_ms=reset_ms,
                        ),
                        _make_quota_row(
                            node_id="test-node",
                            agent="claude",
                            observed_ms=now_ms - 10 * _MIN_MS,
                            used_percent=50.0,
                            resets_at_ms=reset_ms,
                        ),
                    ],
                    now_ms=now_ms,
                )

                proj_diag = hub.build_diagnostics(rng="7d", project_filter="ProjA")
                proj_windows = proj_diag["quotaAttribution"]["windows"]
                self.assertEqual(len(proj_windows), 1)
                self.assertEqual(proj_windows[0]["attributionConfidence"], "low_shared_pool_estimate")
                self.assertEqual(proj_windows[0]["unexplainedPortion"]["status"], "shared_pool_ambiguous")

                codex_diag = hub.build_diagnostics(rng="7d", agent_filter="codex")
                codex_windows = codex_diag["quotaAttribution"]["windows"]
                self.assertEqual(codex_windows, [])
            finally:
                store.close()

    def test_http_diagnostics_requires_auth_and_returns_valid_json(self) -> None:
        password = "synthetic-test-password"
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg, store, quotas, hub = self._build_temp_env(tmp_dir, dashboard_password=password)
            server = OpenBillServer(
                ("127.0.0.1", 0),
                OpenBillHandler,
                mode="hub",
                cfg=cfg,
                store=store,
                quotas=quotas,
                hub=hub,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                base_url = f"http://127.0.0.1:{port}"

                # 1. Unauthenticated request must return 401
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base_url}/api/diagnostics", timeout=5)
                self.assertEqual(ctx.exception.code, 401)
                ctx.exception.close()

                # 2. Authenticate via /api/auth/login
                login_req = urllib.request.Request(
                    f"{base_url}/api/auth/login",
                    data=json.dumps({"password": password}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(login_req, timeout=5) as login_resp:
                    self.assertEqual(login_resp.status, 200)
                    set_cookie = login_resp.headers.get("Set-Cookie") or ""
                cookie_header = set_cookie.split(";", 1)[0]
                self.assertTrue(cookie_header)

                # 3. Authenticated GET /api/diagnostics returns 200 + valid JSON
                diag_req = urllib.request.Request(
                    f"{base_url}/api/diagnostics?range=7d&minSamples=5",
                    headers={"Cookie": cookie_header},
                    method="GET",
                )
                with urllib.request.urlopen(diag_req, timeout=5) as diag_resp:
                    self.assertEqual(diag_resp.status, 200)
                    body = diag_resp.read().decode("utf-8")
                payload = json.loads(body)
                json.dumps(payload, allow_nan=False)
                self.assertTrue(payload["zeroLlmInference"])
                self.assertIn("capabilities", payload)
                self.assertEqual(payload["filters"]["range"], "7d")
                self.assertEqual(payload["filters"]["minSamples"], 5)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)
                store.close()


if __name__ == "__main__":
    unittest.main()
