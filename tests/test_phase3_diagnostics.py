"""Phase 3 diagnostics, advisor, config persistence, consumer contract, and favicon tests."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from openbill.aggregator import HubAggregator
from openbill.config import AdvisorConfig, OpenBillConfig, load_config, save_runtime_settings
from openbill.diagnostics import (
    analyze_agent_loops,
    build_diagnostics_consumer_summary,
    run_phase1_diagnostics,
    run_phase2_diagnostics,
    run_phase3_diagnostics,
    run_rule_advisor,
)
from openbill.quotas import QuotaManager
from openbill.schema import SCHEMA_VERSION
from openbill.server import OpenBillHandler, OpenBillServer, _clamp_float, _clamp_int
from openbill.storage import UsageStore


def _make_event(
    event_id: str,
    *,
    node_id: str = "node-a",
    agent: str = "claude",
    model: str = "claude-sonnet-4-5",
    session_id: str = "sess-1",
    ts_ms: int = 1_750_000_000_000,
    input_tokens: int = 100,
    cache_read_tokens: int = 200,
    cache_write_tokens: int = 50,
    output_tokens: int = 80,
    cost_usd: float | None = 0.05,
    billing_mode: str = "api",
    cost_source: str = "estimated",
    project_name: str = "demo-proj",
    project_key: str = "demo-proj",
    project_path: str = "",
) -> dict:
    return {
        "node_id": node_id,
        "event_id": event_id,
        "agent": agent,
        "provider": "anthropic",
        "model": model,
        "project_key": project_key,
        "project_name": project_name,
        "project_path": project_path,
        "session_id": session_id,
        "ts_ms": ts_ms,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": 0,
        "reasoning_effort": "",
        "cost_usd": cost_usd,
        "cost_source": cost_source,
        "billing_mode": billing_mode,
        "request_id": "",
        "source_id": "",
        "cache_write_5m_tokens": 0,
        "cache_write_1h_tokens": 0,
        "pricing_version": "v1",
        "schema_version": SCHEMA_VERSION,
        "data_quality_flags": "",
        "observation_count": 1,
    }


def _call_with_supported_kwargs(fn, *args, **kwargs):
    sig = inspect.signature(fn)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return fn(*args, **filtered)


def _extract_loops(loop_res: dict) -> list[dict]:
    for key in ("loops", "detectedLoops", "items", "sessions"):
        val = loop_res.get(key)
        if isinstance(val, list):
            return val
    return []


def _extract_recs(advisor_res: dict) -> list[dict]:
    recs = advisor_res.get("recommendations")
    return recs if isinstance(recs, list) else []


def _start_test_server(cfg: OpenBillConfig):
    store = UsageStore(cfg.cache_db_path)
    quotas = QuotaManager(store, cfg)
    hub = HubAggregator(store, cfg, quotas)
    # Prevent live disk sync from polluting isolated unit tests.
    hub.ensure_local_synced = lambda force=False, blocking=True: {}  # type: ignore[method-assign]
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
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    return server, thread, store, base_url


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = None
    req_headers = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        exc.close()
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, body


class AgentLoopDetectorTests(unittest.TestCase):
    def test_no_data_without_tool_sidecars(self) -> None:
        events = [
            _make_event("e1", ts_ms=1_750_000_000_000),
            _make_event("e2", ts_ms=1_750_000_010_000),
        ]
        res = analyze_agent_loops(events, diagnostics_map={})
        self.assertEqual(res["status"], "no_data")
        self.assertEqual(_extract_loops(res), [])
        json.dumps(res, allow_nan=False)

    def test_detects_period1_loop_with_distress_signal(self) -> None:
        base_ts = 1_750_000_000_000
        events = [
            _make_event(f"p1-{i}", session_id="loop-p1", ts_ms=base_ts + i * 5000, output_tokens=0)
            for i in range(4)
        ]
        diag_map = {
            ("node-a", f"p1-{i}"): {
                "tool_counts": {"bash": 1},
                "is_error": True if i >= 2 else False,
                "error_category": "tool_error" if i >= 2 else None,
            }
            for i in range(4)
        }
        res = analyze_agent_loops(events, diagnostics_map=diag_map, min_repeats=3)
        self.assertEqual(res["status"], "ok")
        loops = _extract_loops(res)
        self.assertGreaterEqual(len(loops), 1)
        self.assertTrue(any(l.get("sessionId") == "loop-p1" for l in loops))
        json.dumps(res, allow_nan=False)

    def test_detects_period2_alternating_cycle_with_distress(self) -> None:
        base_ts = 1_750_000_000_000
        pattern = ["read", "edit", "read", "edit", "read", "edit"]
        events = [
            _make_event(f"p2-{i}", session_id="loop-p2", ts_ms=base_ts + i * 5000, output_tokens=10)
            for i in range(len(pattern))
        ]
        diag_map = {
            ("node-a", f"p2-{i}"): {
                "tool_counts": {tool: 1},
                "turn_aborted": i == len(pattern) - 1,
            }
            for i, tool in enumerate(pattern)
        }
        res = analyze_agent_loops(events, diagnostics_map=diag_map, min_repeats=3)
        self.assertEqual(res["status"], "ok")
        loops = _extract_loops(res)
        self.assertGreaterEqual(len(loops), 1)
        self.assertTrue(any(l.get("sessionId") == "loop-p2" for l in loops))
        json.dumps(res, allow_nan=False)

    def test_healthy_repetitive_tool_calls_not_flagged(self) -> None:
        base_ts = 1_750_000_000_000
        outputs = [120, 260, 410, 195, 330]
        events = [
            _make_event(
                f"ok-{i}",
                session_id="healthy-repeat",
                ts_ms=base_ts + i * 5000,
                output_tokens=outputs[i],
            )
            for i in range(len(outputs))
        ]
        diag_map = {
            ("node-a", f"ok-{i}"): {
                "tool_counts": {"read": 1},
                "is_error": False,
                "turn_aborted": False,
            }
            for i in range(len(outputs))
        }
        res = analyze_agent_loops(events, diagnostics_map=diag_map, min_repeats=3)
        self.assertEqual(_extract_loops(res), [])
        json.dumps(res, allow_nan=False)

    def test_node_agent_session_isolation(self) -> None:
        base_ts = 1_750_000_000_000
        # 2 events on node-a and 2 events on node-b sharing the same session_id.
        # Neither node reaches min_repeats=3 on its own, so merging must NOT occur.
        events = [
            _make_event("n1-0", node_id="node-a", session_id="shared-sid", ts_ms=base_ts, output_tokens=0),
            _make_event("n1-1", node_id="node-a", session_id="shared-sid", ts_ms=base_ts + 2000, output_tokens=0),
            _make_event("n2-0", node_id="node-b", session_id="shared-sid", ts_ms=base_ts + 4000, output_tokens=0),
            _make_event("n2-1", node_id="node-b", session_id="shared-sid", ts_ms=base_ts + 6000, output_tokens=0),
        ]
        diag_map = {
            (ev["node_id"], ev["event_id"]): {
                "tool_counts": {"bash": 1},
                "is_error": True,
            }
            for ev in events
        }
        res = analyze_agent_loops(events, diagnostics_map=diag_map, min_repeats=3)
        self.assertEqual(_extract_loops(res), [])
        json.dumps(res, allow_nan=False)

    def test_p1_1_single_zero_output_not_flagged_but_all_zero_is(self) -> None:
        base_ts = 1_750_000_000_000
        # 4 R turns with a single zero-output turn and no error/abort/denial -> NOT a loop
        mixed_outputs = [500, 0, 700, 900]
        mixed_events = [
            _make_event(f"mix-{i}", session_id="mixed-zero", ts_ms=base_ts + i * 5000, output_tokens=out)
            for i, out in enumerate(mixed_outputs)
        ]
        mixed_diag = {
            ("node-a", f"mix-{i}"): {
                "tool_counts": {"read": 1},
                "is_error": False,
                "turn_aborted": False,
            }
            for i in range(4)
        }
        res_mixed = analyze_agent_loops(mixed_events, diagnostics_map=mixed_diag, min_repeats=3)
        self.assertEqual(res_mixed["loopCount"], 0)
        self.assertEqual(_extract_loops(res_mixed), [])

        # 4 R turns with all zero outputs -> MUST be flagged with "zero_output"
        zero_events = [
            _make_event(f"zero-{i}", session_id="all-zero", ts_ms=base_ts + i * 5000, output_tokens=0)
            for i in range(4)
        ]
        zero_diag = {
            ("node-a", f"zero-{i}"): {
                "tool_counts": {"read": 1},
                "is_error": False,
                "turn_aborted": False,
            }
            for i in range(4)
        }
        res_zero = analyze_agent_loops(zero_events, diagnostics_map=zero_diag, min_repeats=3)
        self.assertEqual(res_zero["loopCount"], 1)
        loops = _extract_loops(res_zero)
        self.assertEqual(len(loops), 1)
        self.assertIn("zero_output", loops[0]["distressSignals"])
        json.dumps(res_zero, allow_nan=False)

    def test_p1_2_overlapping_alternating_and_consecutive_patterns(self) -> None:
        base_ts = 1_750_000_000_000

        # A, A, A, B, A, B, A, B with errors from index 3 -> detects alternating AB loop (indices 2..7)
        seq1 = ["A", "A", "A", "B", "A", "B", "A", "B"]
        ev1 = [
            _make_event(f"ov1-{i}", session_id="overlap-alt", ts_ms=base_ts + i * 5000, output_tokens=100)
            for i in range(len(seq1))
        ]
        diag1 = {
            ("node-a", f"ov1-{i}"): {
                "tool_counts": {tool: 1},
                "is_error": i >= 3,
            }
            for i, tool in enumerate(seq1)
        }
        res1 = analyze_agent_loops(ev1, diagnostics_map=diag1, min_repeats=3)
        loops1 = _extract_loops(res1)
        self.assertTrue(
            any(
                l.get("pattern") == "alternating"
                and l.get("startTsMs") == base_ts + 2 * 5000
                and l.get("endTsMs") == base_ts + 7 * 5000
                for l in loops1
            ),
            f"Expected alternating AB loop covering indices 2..7, got {loops1}",
        )

        # A, B, A, B, A, B, B, B with errors ONLY on last 3 B turns -> detects consecutive B loop,
        # NOT a falsely attributed alternating loop over healthy turns.
        seq2 = ["A", "B", "A", "B", "A", "B", "B", "B"]
        ev2 = [
            _make_event(f"ov2-{i}", session_id="overlap-cons", ts_ms=base_ts + i * 5000, output_tokens=100)
            for i in range(len(seq2))
        ]
        diag2 = {
            ("node-a", f"ov2-{i}"): {
                "tool_counts": {tool: 1},
                "is_error": i >= 5,
            }
            for i, tool in enumerate(seq2)
        }
        res2 = analyze_agent_loops(ev2, diagnostics_map=diag2, min_repeats=3)
        loops2 = _extract_loops(res2)
        self.assertFalse(
            any(l.get("pattern") == "alternating" for l in loops2),
            f"Did not expect alternating loop over healthy turns, got {loops2}",
        )
        self.assertTrue(
            any(
                l.get("pattern") == "consecutive"
                and l.get("tools") == ["B"]
                and l.get("startTsMs") == base_ts + 5 * 5000
                and l.get("endTsMs") == base_ts + 7 * 5000
                for l in loops2
            ),
            f"Expected consecutive B loop covering indices 5..7, got {loops2}",
        )

    def test_p1_3_uncapped_loop_totals_with_capped_list(self) -> None:
        base_ts = 1_750_000_000_000
        events = []
        diag_map = {}
        # 30 distinct looping sessions, each with 3 turns of (100+200+50+50=400 tokens) = 1200 tokens/session
        expected_total_tokens = 30 * 3 * 400
        for s in range(30):
            sid = f"loop-cap-{s:02d}"
            for i in range(3):
                eid = f"lc-{s}-{i}"
                events.append(
                    _make_event(
                        eid,
                        session_id=sid,
                        ts_ms=base_ts + s * 60_000 + i * 5000,
                        input_tokens=100,
                        cache_read_tokens=200,
                        cache_write_tokens=50,
                        output_tokens=50,
                    )
                )
                diag_map[("node-a", eid)] = {"tool_counts": {"bash": 1}, "is_error": True}

        res = analyze_agent_loops(events, diagnostics_map=diag_map, min_repeats=3)
        self.assertEqual(res["loopCount"], 30)
        self.assertEqual(res["affectedSessions"], 30)
        self.assertEqual(res["loopTokens"], expected_total_tokens)
        self.assertEqual(len(res["loops"]), 25)
        json.dumps(res, allow_nan=False)


class RuleAdvisorTests(unittest.TestCase):
    def _build_noisy_inputs(self, *, turn_count: int = 30, cache_read: int = 10, fresh_in: int = 990):
        base_ts = 1_750_000_000_000
        events = []
        diag_map = {}
        # Create fragmented short sessions and low cache hit
        for i in range(turn_count):
            sid = f"frag-{i}"
            ev = _make_event(
                f"adv-{i}",
                session_id=sid,
                ts_ms=base_ts + i * 60_000,
                input_tokens=fresh_in,
                cache_read_tokens=cache_read,
                cache_write_tokens=0,
                output_tokens=0 if i < 4 else 50,
                cost_usd=0.05,
            )
            events.append(ev)
            diag_map[("node-a", ev["event_id"])] = {
                "tool_counts": {"bash": 1} if i < 4 else {"read": 1},
                "is_error": i < 4,
                "error_category": "tool_error" if i < 4 else None,
                "context_window": 200_000,
                "context_used_tokens": 190_000 if i >= turn_count - 2 else 20_000,
            }
        # Put 4 consecutive error turns in one session for a storm + loop
        for i in range(4):
            events[i]["session_id"] = "storm-sess"
            events[i]["ts_ms"] = base_ts + i * 5000
        phase1 = run_phase1_diagnostics(events, None, min_samples=3)
        phase2 = run_phase2_diagnostics(events, diagnostics_map=diag_map)
        loops = analyze_agent_loops(events, diagnostics_map=diag_map, min_repeats=3)
        return events, diag_map, phase1, phase2, loops

    def test_disabled_advisor_returns_disabled_empty(self) -> None:
        events, diag_map, phase1, phase2, loops = self._build_noisy_inputs(turn_count=25)
        cfg = AdvisorConfig(enabled=False)
        res = _call_with_supported_kwargs(
            run_rule_advisor,
            phase1=phase1,
            phase2=phase2,
            loop_detector=loops,
            advisor_config=cfg,
            config=cfg,
            enabled=False,
        )
        self.assertEqual(res["status"], "disabled")
        self.assertEqual(_extract_recs(res), [])
        json.dumps(res, allow_nan=False)

    def test_sample_gate_blocks_statistical_rules_on_tiny_sample(self) -> None:
        events, diag_map, phase1, phase2, loops = self._build_noisy_inputs(turn_count=6)
        cfg = AdvisorConfig(enabled=True, min_turns_for_advice=20, cache_hit_warn_pct=80.0, fragmentation_warn_ratio=0.3)
        res = _call_with_supported_kwargs(
            run_rule_advisor,
            phase1=phase1,
            phase2=phase2,
            loop_detector=loops,
            advisor_config=cfg,
            config=cfg,
            min_turns_for_advice=20,
        )
        recs = _extract_recs(res)
        rule_ids = " ".join(str(r.get("id") or r.get("ruleId") or r.get("code") or "") for r in recs).lower()
        # Statistical rules should stay silent under the sample gate
        self.assertNotIn("cache", rule_ids)
        self.assertNotIn("frag", rule_ids)
        # Deterministic loop/storm findings still surface with evidence & limitations
        self.assertGreaterEqual(len(recs), 1)
        for rec in recs:
            self.assertIn("evidence", rec)
            self.assertIn("limitations", rec)
        json.dumps(res, allow_nan=False)

    def test_phase3_fires_recommendations_with_evidence_and_strict_json(self) -> None:
        events, diag_map, _, _, _ = self._build_noisy_inputs(turn_count=30)
        phase1 = run_phase1_diagnostics(events, None, min_samples=3)
        phase2 = run_phase2_diagnostics(events, diagnostics_map=diag_map)
        strict_cfg = AdvisorConfig(
            enabled=True,
            min_turns_for_advice=10,
            cache_hit_warn_pct=50.0,
            fragmentation_warn_ratio=0.4,
            loop_min_repeats=3,
            storm_warn_count=1,
            context_crit_util_pct=90.0,
        )
        p3 = _call_with_supported_kwargs(
            run_phase3_diagnostics,
            events,
            phase1=phase1,
            phase2=phase2,
            diagnostics_map=diag_map,
            advisor_config=strict_cfg,
            config=strict_cfg,
        )
        self.assertEqual(p3["version"], "phase3-v1")
        self.assertTrue(p3["zeroLlmInference"])
        self.assertIn("loopDetector", p3)
        self.assertIn("advisor", p3)
        recs = _extract_recs(p3["advisor"])
        self.assertGreaterEqual(len(recs), 2)
        for rec in recs:
            self.assertIn("evidence", rec)
            self.assertIn("costBasisNote", rec)
            self.assertIn("limitations", rec)
        json.dumps(p3, allow_nan=False)

        # Relaxing thresholds should suppress cache / context / storm warnings cleanly
        lenient_cfg = AdvisorConfig(
            enabled=True,
            min_turns_for_advice=10,
            cache_hit_warn_pct=0.0,
            fragmentation_warn_ratio=1.0,
            loop_min_repeats=50,
            storm_warn_count=100,
            context_crit_util_pct=100.0,
        )
        p3_lenient = _call_with_supported_kwargs(
            run_phase3_diagnostics,
            events,
            phase1=phase1,
            phase2=phase2,
            diagnostics_map=diag_map,
            advisor_config=lenient_cfg,
            config=lenient_cfg,
        )
        self.assertEqual(_extract_recs(p3_lenient["advisor"]), [])
        json.dumps(p3_lenient, allow_nan=False)

    def test_consumer_summary_privacy_and_strict_json(self) -> None:
        events, diag_map, _, _, _ = self._build_noisy_inputs(turn_count=25)
        events[0]["project_path"] = "/secret/private/path"
        phase1 = run_phase1_diagnostics(events, None, min_samples=3)
        phase2 = run_phase2_diagnostics(events, diagnostics_map=diag_map)
        phase3 = _call_with_supported_kwargs(
            run_phase3_diagnostics,
            events,
            phase1=phase1,
            phase2=phase2,
            diagnostics_map=diag_map,
            advisor_config=AdvisorConfig(),
        )
        full_diag = {
            "generatedAt": 1_750_000_000_000,
            "filters": {"node": "all", "range": "7d"},
            **phase1,
            "phase2Version": "phase2-v1",
            "phase2": phase2,
            "phase3Version": "phase3-v1",
            "phase3": phase3,
        }
        summary = build_diagnostics_consumer_summary(full_diag)
        raw = json.dumps(summary, allow_nan=False)
        self.assertEqual(summary["schemaVersion"], "diagnostics-summary-v1")
        self.assertTrue(summary["zeroLlmInference"])
        self.assertIn("advisor", summary)
        self.assertIn("loopSummary", summary)
        self.assertNotIn("project_path", raw)
        self.assertNotIn("/secret/private/path", raw)

    def test_p1_3_retry_error_storm_uses_total_storm_count(self) -> None:
        phase1 = {"summary": {"totalTurns": 100}, "cache": {}, "contextGrowth": {}, "dataIntegrity": {}}
        phase2 = {
            "retryAndError": {
                "totalStormCount": 30,
                "storms": [{"sessionId": f"s-{i}"} for i in range(25)],
                "errorTurnTokens": 5000,
                "errorTurnCostUsd": 0.25,
            }
        }
        ld = {"loopCount": 0, "loops": []}
        cfg = AdvisorConfig(enabled=True, storm_warn_count=28)
        res = run_rule_advisor(phase1, phase2, ld, advisor_config=cfg)
        recs = _extract_recs(res)
        storm_recs = [r for r in recs if r.get("ruleId") == "retry_error_storm"]
        self.assertEqual(len(storm_recs), 1)
        self.assertEqual(storm_recs[0]["evidence"]["stormCount"], 30)
        json.dumps(res, allow_nan=False)

    def test_p1_4_critical_context_util_without_contradictory_zero_turns(self) -> None:
        phase1 = {"summary": {"totalTurns": 50}, "cache": {}, "contextGrowth": {}, "dataIntegrity": {}}
        phase2 = {
            "contextUtilization": {
                "criticalUtilizationTurns": 0,
                "maxUtilizationPct": 60.0,
            }
        }
        ld = {"loopCount": 0, "loops": []}
        cfg = AdvisorConfig(enabled=True, context_crit_util_pct=50.0)
        res = run_rule_advisor(phase1, phase2, ld, advisor_config=cfg)
        recs = _extract_recs(res)
        ctx_recs = [r for r in recs if r.get("ruleId") == "critical_context_utilization"]
        self.assertEqual(len(ctx_recs), 1)
        self.assertNotIn("Observed 0 critical utilization turn(s)", ctx_recs[0]["summary"])
        json.dumps(res, allow_nan=False)


class AdvisorConfigAndServerTests(unittest.TestCase):
    def test_legacy_config_defaults_and_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "openbill.json"
            cfg_path.write_text(
                json.dumps({"node_id": "test-node", "node_name": "Test Node", "node_role": "pc"}),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertTrue(cfg.advisor.enabled)
            self.assertEqual(cfg.advisor.min_turns_for_advice, 20)
            self.assertEqual(cfg.advisor.cache_hit_warn_pct, 35.0)
            self.assertEqual(cfg.advisor.fragmentation_warn_ratio, 0.65)
            self.assertEqual(cfg.advisor.loop_min_repeats, 3)
            self.assertEqual(cfg.advisor.storm_warn_count, 1)
            self.assertEqual(cfg.advisor.context_crit_util_pct, 90.0)

            cfg.advisor.enabled = False
            cfg.advisor.min_turns_for_advice = 42
            cfg.advisor.cache_hit_warn_pct = 27.5
            cfg.advisor.fragmentation_warn_ratio = 0.5
            cfg.advisor.loop_min_repeats = 5
            cfg.advisor.storm_warn_count = 3
            cfg.advisor.context_crit_util_pct = 85.0
            save_runtime_settings(cfg)

            reloaded = load_config(cfg_path)
            self.assertFalse(reloaded.advisor.enabled)
            self.assertEqual(reloaded.advisor.min_turns_for_advice, 42)
            self.assertEqual(reloaded.advisor.cache_hit_warn_pct, 27.5)
            self.assertEqual(reloaded.advisor.fragmentation_warn_ratio, 0.5)
            self.assertEqual(reloaded.advisor.loop_min_repeats, 5)
            self.assertEqual(reloaded.advisor.storm_warn_count, 3)
            self.assertEqual(reloaded.advisor.context_crit_util_pct, 85.0)

            pub = reloaded.to_public_dict()
            self.assertEqual(
                pub["advisor"],
                {
                    "enabled": False,
                    "minTurnsForAdvice": 42,
                    "cacheHitWarnPct": 27.5,
                    "fragmentationWarnRatio": 0.5,
                    "loopMinRepeats": 5,
                    "stormWarnCount": 3,
                    "contextCritUtilPct": 85.0,
                },
            )

    def test_post_settings_clamps_advisor_and_preserves_legacy_callers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = OpenBillConfig(
                node_id="hub-test",
                node_name="Hub Test",
                node_role="vps",
                cache_db_path=str(Path(tmp) / "cache.db"),
                config_path=str(Path(tmp) / "openbill.json"),
                live_probes_enabled=True,
            )
            server, thread, store, base_url = _start_test_server(cfg)
            try:
                # Caller omitting "advisor" must still succeed and leave defaults intact.
                status, _, body = _http_request(
                    f"{base_url}/api/settings",
                    method="POST",
                    body={"liveProbesEnabled": False},
                )
                self.assertEqual(status, 200)
                data = json.loads(body.decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertFalse(data["settings"]["liveProbesEnabled"])
                self.assertEqual(data["settings"]["advisor"]["minTurnsForAdvice"], 20)

                # Out-of-range advisor values must be clamped strictly.
                status, _, body = _http_request(
                    f"{base_url}/api/settings",
                    method="POST",
                    body={
                        "advisor": {
                            "enabled": False,
                            "minTurnsForAdvice": 999999,
                            "cacheHitWarnPct": -12.0,
                            "fragmentationWarnRatio": 3.5,
                            "loopMinRepeats": 1,
                            "stormWarnCount": 500,
                            "contextCritUtilPct": 2.0,
                        }
                    },
                )
                self.assertEqual(status, 200)
                adv = json.loads(body.decode("utf-8"))["settings"]["advisor"]
                self.assertFalse(adv["enabled"])
                self.assertEqual(adv["minTurnsForAdvice"], 10000)
                self.assertEqual(adv["cacheHitWarnPct"], 0.0)
                self.assertEqual(adv["fragmentationWarnRatio"], 1.0)
                self.assertEqual(adv["loopMinRepeats"], 2)
                self.assertEqual(adv["stormWarnCount"], 100)
                self.assertEqual(adv["contextCritUtilPct"], 10.0)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                store.close()

    def test_consumer_contract_auth_and_favicon_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = OpenBillConfig(
                node_id="hub-test",
                node_name="Hub Test",
                node_role="vps",
                cache_db_path=str(Path(tmp) / "cache.db"),
                config_path=str(Path(tmp) / "openbill.json"),
                dashboard_password="demo-password-123",
                collector_token="demo-collector-token-456",
            )
            server, thread, store, base_url = _start_test_server(cfg)
            try:
                now_ms = int(time.time() * 1000)
                store.ingest_pushed_batch(
                    node_id="remote-pc",
                    node_name="Remote PC",
                    node_role="pc",
                    pushed_ms=now_ms,
                    events=[
                        {
                            **_make_event("r1", node_id="remote-pc", ts_ms=now_ms - 10_000),
                            "project_path": "/private/should-not-leak",
                        }
                    ],
                )

                # 1. Favicon & login page are public even when auth is enabled
                for icon_path in ("/favicon.svg", "/favicon.ico"):
                    status, headers, raw = _http_request(f"{base_url}{icon_path}")
                    self.assertEqual(status, 200)
                    self.assertIn("image/svg+xml", headers.get("content-type", ""))
                    self.assertIn(b"<path", raw)

                status, _, login_html = _http_request(f"{base_url}/login")
                self.assertEqual(status, 200)
                self.assertIn(b"favicon.svg", login_html)

                # 2. Summary API strictly requires session or valid Bearer collector_token
                status, _, _ = _http_request(f"{base_url}/api/v1/diagnostics/summary")
                self.assertEqual(status, 401)

                status, _, _ = _http_request(
                    f"{base_url}/api/v1/diagnostics/summary",
                    headers={"Authorization": "Bearer wrong-token"},
                )
                self.assertEqual(status, 401)

                # 3. Valid Bearer token succeeds
                status, _, raw_summary = _http_request(
                    f"{base_url}/api/v1/diagnostics/summary?range=7d",
                    headers={"Authorization": "Bearer demo-collector-token-456"},
                )
                self.assertEqual(status, 200)
                summary_text = raw_summary.decode("utf-8")
                summary = json.loads(summary_text)
                self.assertEqual(summary["schemaVersion"], "diagnostics-summary-v1")
                self.assertTrue(summary["zeroLlmInference"])
                self.assertIn("advisor", summary)
                self.assertIn("loopSummary", summary)
                self.assertNotIn("project_path", summary_text)
                self.assertNotIn("/private/should-not-leak", summary_text)

                # 4. Login via browser session allows both summary and full /api/diagnostics
                status, login_headers, _ = _http_request(
                    f"{base_url}/api/auth/login",
                    method="POST",
                    body={"password": "demo-password-123"},
                )
                self.assertEqual(status, 200)
                cookie = login_headers.get("set-cookie", "").split(";", 1)[0]
                self.assertTrue(cookie)

                status, _, raw_session_summary = _http_request(
                    f"{base_url}/api/v1/diagnostics/summary?range=7d",
                    headers={"Cookie": cookie},
                )
                self.assertEqual(status, 200)
                self.assertEqual(
                    json.loads(raw_session_summary.decode("utf-8"))["schemaVersion"],
                    "diagnostics-summary-v1",
                )

                status, _, raw_full = _http_request(
                    f"{base_url}/api/diagnostics?range=7d",
                    headers={"Cookie": cookie},
                )
                self.assertEqual(status, 200)
                full_diag = json.loads(raw_full.decode("utf-8"))
                # Phase 1 + Phase 2 backward compatibility
                self.assertIn("anomalies", full_diag)
                self.assertIn("cache", full_diag)
                self.assertEqual(full_diag["phase2Version"], "phase2-v1")
                self.assertIn("phase2", full_diag)
                # Phase 3 additions
                self.assertEqual(full_diag["phase3Version"], "phase3-v1")
                self.assertIn("phase3", full_diag)
                self.assertEqual(full_diag["phase3"]["version"], "phase3-v1")
                self.assertTrue(full_diag["phase3"]["zeroLlmInference"])
                self.assertIn("loopDetector", full_diag["phase3"])
                self.assertIn("advisor", full_diag["phase3"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                store.close()

    def test_p1_5_and_p2_server_clamping_bool_and_non_ascii_bearer(self) -> None:
        # Direct helper checks for non-finite and huge integer values
        self.assertEqual(_clamp_int(float("inf"), 1, 10_000, 20), 20)
        self.assertEqual(_clamp_int(float("-inf"), 1, 10_000, 20), 20)
        self.assertEqual(_clamp_int(float("nan"), 1, 10_000, 20), 20)
        self.assertEqual(_clamp_int(10**400, 1, 10_000, 20), 20)
        self.assertEqual(_clamp_float(10**400, 0.0, 100.0, 35.0), 35.0)
        self.assertEqual(_clamp_float(float("inf"), 0.0, 100.0, 35.0), 35.0)
        self.assertEqual(_clamp_float(float("nan"), 0.0, 100.0, 35.0), 35.0)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = OpenBillConfig(
                node_id="hub-test",
                node_name="Hub Test",
                node_role="vps",
                cache_db_path=str(Path(tmp) / "cache.db"),
                config_path=str(Path(tmp) / "openbill.json"),
                dashboard_password="demo-password-456",
                collector_token="demo-collector-token-456",
            )
            server, thread, store, base_url = _start_test_server(cfg)
            try:
                status, login_headers, _ = _http_request(
                    f"{base_url}/api/auth/login",
                    method="POST",
                    body={"password": "demo-password-456"},
                )
                self.assertEqual(status, 200)
                cookie = login_headers.get("set-cookie", "").split(";", 1)[0]
                self.assertTrue(cookie)

                # Raw JSON payload containing 1e999 (parsed as inf) and string "false"
                raw_payload = (
                    b'{"advisor": {"enabled": "false", "minTurnsForAdvice": 1e999, "cacheHitWarnPct": 1e999}}'
                )
                req = urllib.request.Request(
                    f"{base_url}/api/settings",
                    data=raw_payload,
                    headers={"Content-Type": "application/json", "Cookie": cookie},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    status = resp.status
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(status, 200)
                adv = data["settings"]["advisor"]
                self.assertFalse(adv["enabled"])
                self.assertEqual(adv["minTurnsForAdvice"], 20)
                self.assertEqual(adv["cacheHitWarnPct"], 35.0)

                # Non-ASCII Bearer header (latin-1 encodable) must return clean 401, not drop connection
                status, _, _ = _http_request(
                    f"{base_url}/api/v1/diagnostics/summary",
                    headers={"Authorization": "Bearer caf\xe9"},
                )
                self.assertEqual(status, 401)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                store.close()


if __name__ == "__main__":
    unittest.main()
