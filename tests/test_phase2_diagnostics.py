"""Phase 2 diagnostics, sidecar contract, privacy, storage, and HTTP regression tests."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from openbill.aggregator import HubAggregator
from openbill.config import OpenBillConfig
from openbill.diagnostics import (
    analyze_context_utilization,
    analyze_pricing_tier,
    analyze_retry_and_error_storms,
    analyze_subagent_profiler,
    analyze_tool_overhead,
    run_phase1_diagnostics,
    run_phase2_diagnostics,
)
from openbill.parsers.antigravity import parse_antigravity_transcript
from openbill.parsers.base import (
    UsageEvent,
    classify_error_category,
    sanitize_event_diagnostics,
)
from openbill.parsers.claude import parse_claude_file
from openbill.parsers.codex import parse_codex_file
from openbill.parsers.ohmypi import parse_omp_session_file
from openbill.parsers.opencode import parse_opencode_db
from openbill.quotas import QuotaManager
from openbill.schema import SCHEMA_VERSION
from openbill.server import OpenBillHandler, OpenBillServer
from openbill.storage import UsageStore, _CANONICAL_EXPORT_COLS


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
) -> dict:
    return {
        "node_id": node_id,
        "event_id": event_id,
        "agent": agent,
        "provider": "anthropic",
        "model": model,
        "project_key": project_key,
        "project_name": project_name,
        "project_path": "",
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


def _make_usage_event(
    event_id: str,
    source_file: str,
    *,
    ts_ms: int = 1_750_000_000_000,
    output_tokens: int = 100,
    rank_score: int = 100,
    diagnostics: dict | None = None,
) -> UsageEvent:
    return UsageEvent(
        event_id=event_id,
        agent="claude",
        provider="anthropic",
        model="claude-sonnet-4-5",
        project_key="demo-proj",
        project_name="demo-proj",
        project_path="/workspace/demo",
        session_id="sess-1",
        ts_ms=ts_ms,
        input_tokens=100,
        cache_read_tokens=50,
        cache_write_tokens=10,
        output_tokens=output_tokens,
        reasoning_tokens=0,
        cost_usd=0.02,
        cost_source="estimated",
        billing_mode="api",
        source_file=source_file,
        rank_score=rank_score,
        diagnostics=diagnostics,
    )


def _make_pushed_event_dict(
    event_id: str,
    *,
    ts_ms: int,
    diagnostics: dict | None = None,
) -> dict:
    ev = {
        "event_id": event_id,
        "agent": "claude",
        "provider": "anthropic",
        "model": "claude-sonnet-4-5",
        "project_key": "demo-proj",
        "project_name": "demo-proj",
        "session_id": "sess-pushed",
        "ts_ms": ts_ms,
        "input_tokens": 120,
        "cache_read_tokens": 80,
        "cache_write_tokens": 0,
        "output_tokens": 60,
        "reasoning_tokens": 0,
        "reasoning_effort": "",
        "cost_usd": 0.03,
        "cost_source": "estimated",
        "billing_mode": "api",
        "request_id": "",
        "source_id": "",
        "cache_write_5m_tokens": 0,
        "cache_write_1h_tokens": 0,
        "pricing_version": "v1",
        "schema_version": SCHEMA_VERSION,
        "data_quality_flags": "",
        "observation_count": 1,
    }
    if diagnostics is not None:
        ev["diagnostics"] = diagnostics
    return ev


class TestSanitizeAndClassifyPrivacy(unittest.TestCase):
    def test_empty_returns_none(self) -> None:
        self.assertIsNone(sanitize_event_diagnostics(None))
        self.assertIsNone(sanitize_event_diagnostics({}))
        self.assertIsNone(sanitize_event_diagnostics({"unknown_key": "secret"}))

    def test_drops_raw_error_text_paths_emails_and_tool_args(self) -> None:
        raw = {
            "speed": "fast",
            "service_tier": "user@example.test",
            "inference_geo": "/workspace/secret",
            "stop_reason": "end_turn",
            "tool_denial_kind": "permission_denied",
            "agent_role": "explorer",
            "agent_mode": "readonly",
            "error_category": "Traceback secret_token user@example.test /workspace/private.py",
            "tool_counts": {
                "read_file": 3,
                "mcp__github__search": 2,
                "/etc/passwd": 1,
                "user@example.test": 1,
                "..escape": 1,
                "zero_count": 0,
                "bool_count": True,
            },
            "mcp_server_counts": {
                "github": 2,
                "bad/server": 4,
            },
            "tool_args": {"secret": "should-never-appear"},
            "tool_output": "raw output text",
            "context_window": 200_000,
            "context_used_tokens": 50_000,
            "is_error": True,
            "turn_aborted": False,
            "is_sidechain": True,
            "has_parent": True,
            "duration_ms": 1200,
            "ttft_ms": 300,
            "thinking_duration_ms": 450,
        }
        cleaned = sanitize_event_diagnostics(raw)
        assert cleaned is not None
        serialized = json.dumps(cleaned, allow_nan=False)
        for forbidden in ("secret", "example.test", "private.py", "passwd", "tool_args", "tool_output"):
            self.assertNotIn(forbidden, serialized)
        self.assertEqual(cleaned["speed"], "fast")
        self.assertNotIn("service_tier", cleaned)
        self.assertNotIn("inference_geo", cleaned)
        self.assertEqual(cleaned["error_category"], "unknown_error")
        self.assertEqual(cleaned["tool_counts"], {"read_file": 3, "mcp__github__search": 2})
        self.assertEqual(cleaned["mcp_server_counts"], {"github": 2})
        self.assertEqual(cleaned["context_window"], 200_000)
        self.assertEqual(cleaned["context_used_tokens"], 50_000)
        self.assertTrue(cleaned["is_error"])
        self.assertNotIn("turn_aborted", cleaned)
        self.assertTrue(cleaned["is_sidechain"])
        self.assertTrue(cleaned["has_parent"])
        self.assertEqual(cleaned["duration_ms"], 1200)
        self.assertEqual(cleaned["ttft_ms"], 300)
        self.assertEqual(cleaned["thinking_duration_ms"], 450)

    def test_classify_error_category_mappings(self) -> None:
        self.assertIsNone(classify_error_category(None))
        self.assertIsNone(classify_error_category(False))
        self.assertEqual(classify_error_category(429), "rate_limit")
        self.assertEqual(classify_error_category(401), "auth")
        self.assertEqual(classify_error_category(504), "timeout")
        self.assertEqual(classify_error_category(503), "http_5xx")
        self.assertEqual(classify_error_category(400), "http_4xx")
        self.assertEqual(
            classify_error_category({"status": 429, "message": "raw secret text"}),
            "rate_limit",
        )
        self.assertEqual(
            classify_error_category("Model context_window exceeded at /workspace/file"),
            "context_length",
        )
        self.assertEqual(classify_error_category("arbitrary private details"), "unknown_error")


class TestParsersEmitPhase2Diagnostics(unittest.TestCase):
    def test_claude_parser_emits_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sess-claude.jsonl"
            rec = {
                "timestamp": "2027-01-01T10:00:00Z",
                "requestId": "req-1",
                "isSidechain": True,
                "thinkingDurationMs": 320,
                "durationMs": 1500,
                "cwd": "/workspace/demo",
                "message": {
                    "id": "msg-1",
                    "model": "claude-sonnet-4-5",
                    "stop_reason": "tool_use",
                    "content": [
                        {"type": "tool_use", "name": "Read", "input": {"path": "/secret/path"}},
                        {"type": "tool_use", "name": "mcp__docs__lookup", "input": {"q": "secret"}},
                    ],
                    "usage": {
                        "input_tokens": 100,
                        "cache_read_input_tokens": 50,
                        "cache_creation_input_tokens": 20,
                        "output_tokens": 80,
                        "speed": "fast",
                        "service_tier": "priority",
                        "inference_geo": "us",
                    },
                },
            }
            p.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            events = parse_claude_file(p)
            self.assertEqual(len(events), 1)
            diag = events[0].diagnostics
            assert diag is not None
            self.assertEqual(diag.get("speed"), "fast")
            self.assertEqual(diag.get("service_tier"), "priority")
            self.assertEqual(diag.get("inference_geo"), "us")
            self.assertTrue(diag.get("is_sidechain"))
            self.assertEqual(diag.get("thinking_duration_ms"), 320)
            self.assertIn("Read", diag.get("tool_counts", {}))
            self.assertIn("mcp__docs__lookup", diag.get("tool_counts", {}))
            self.assertEqual(diag.get("mcp_server_counts", {}).get("docs"), 1)
            self.assertNotIn("secret", json.dumps(diag))

    def test_codex_parser_emits_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rollout-1.jsonl"
            lines = [
                {
                    "timestamp": "2027-01-01T10:00:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "codex-s1",
                        "cwd": "/workspace/demo",
                        "model_provider": "openai",
                        "service_tier": "priority",
                    },
                },
                {
                    "timestamp": "2027-01-01T10:00:01Z",
                    "type": "turn_context",
                    "payload": {"model": "gpt-5-codex", "service_tier": "priority"},
                },
                {
                    "timestamp": "2027-01-01T10:00:02Z",
                    "type": "response_item",
                    "payload": {"type": "custom_tool_call", "name": "shell_exec", "arguments": "secret"},
                },
                {
                    "timestamp": "2027-01-01T10:00:03Z",
                    "type": "event_msg",
                    "payload": {"type": "turn_aborted"},
                },
                {
                    "timestamp": "2027-01-01T10:00:04Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "model_context_window": 256_000,
                            "total_token_usage": {
                                "input_tokens": 1000,
                                "cached_input_tokens": 400,
                                "output_tokens": 200,
                                "reasoning_output_tokens": 50,
                                "total_tokens": 1600,
                            },
                        },
                    },
                },
            ]
            p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            events, _rl = parse_codex_file(p)
            self.assertEqual(len(events), 1)
            diag = events[0].diagnostics
            assert diag is not None
            self.assertEqual(diag.get("service_tier"), "priority")
            self.assertEqual(diag.get("context_window"), 256_000)
            self.assertTrue(diag.get("turn_aborted"))
            self.assertEqual(diag.get("tool_counts"), {"shell_exec": 1})
            self.assertNotIn("secret", json.dumps(diag))

    def test_antigravity_parser_emits_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "sess-agy" / ".system_generated" / "logs" / "transcript.jsonl"
            tpath.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "step_index": 0,
                "created_at": "2027-01-01T10:00:00Z",
                "type": "PLANNER_RESPONSE",
                "model": "gemini-2.5-pro",
                "input_tokens": 500,
                "output_tokens": 120,
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "/workspace/secret.py"}},
                ],
                "error": "rate limit exceeded secret detail",
            }
            tpath.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            events = parse_antigravity_transcript(tpath)
            self.assertEqual(len(events), 1)
            diag = events[0].diagnostics
            assert diag is not None
            self.assertEqual(diag.get("tool_counts"), {"read_file": 1})
            self.assertTrue(diag.get("is_error"))
            self.assertEqual(diag.get("error_category"), "rate_limit")
            self.assertNotIn("secret", json.dumps(diag))

    def test_opencode_parser_emits_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "opencode.db"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT)")
                conn.execute(
                    "CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, time_created INTEGER)"
                )
                conn.execute(
                    "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)"
                )
                conn.execute("INSERT INTO project VALUES ('p1', '/workspace/demo', 'demo')")
                conn.execute("INSERT INTO session VALUES ('s1', 'p1', '/workspace/demo', 1750000000000)")
                data = {
                    "role": "assistant",
                    "providerID": "anthropic",
                    "modelID": "claude-sonnet-4-5",
                    "finish": "stop",
                    "parentID": "msg-parent",
                    "agent": "reviewer",
                    "mode": "plan",
                    "time": {"created": 1_750_000_001_000, "completed": 1_750_000_002_500},
                    "tokens": {
                        "input": 200,
                        "output": 90,
                        "reasoning": 0,
                        "cache": {"read": 100, "write": 20},
                    },
                }
                conn.execute("INSERT INTO message VALUES ('m1', 's1', 1750000001000, ?)", (json.dumps(data),))
                conn.commit()
            finally:
                conn.close()
            events = parse_opencode_db(db_path)
            self.assertEqual(len(events), 1)
            diag = events[0].diagnostics
            assert diag is not None
            self.assertEqual(diag.get("stop_reason"), "stop")
            self.assertFalse(diag.get("has_parent"))
            self.assertFalse(diag.get("is_sidechain"))
            self.assertEqual(diag.get("agent_role"), "reviewer")
            self.assertEqual(diag.get("agent_mode"), "plan")

    def test_omp_parser_emits_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "omp-s1.jsonl"
            rec = {
                "timestamp": "2027-01-01T10:00:00Z",
                "type": "message",
                "cwd": "/workspace/demo",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-5",
                    "stopReason": "error",
                    "isError": True,
                    "errorStatus": 502,
                    "toolName": "bash",
                    "duration": 2100,
                    "ttft": 420,
                    "contextSnapshot": {"used": 45_000, "limit": 100_000},
                    "usage": {
                        "input": 300,
                        "output": 40,
                        "cacheRead": 100,
                        "cacheWrite": 0,
                    },
                },
            }
            p.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            events = parse_omp_session_file(p)
            self.assertEqual(len(events), 1)
            diag = events[0].diagnostics
            assert diag is not None
            self.assertTrue(diag.get("is_error"))
            self.assertEqual(diag.get("stop_reason"), "error")
            self.assertEqual(diag.get("error_category"), "http_5xx")
            self.assertEqual(diag.get("duration_ms"), 2100)
            self.assertEqual(diag.get("ttft_ms"), 420)
            self.assertEqual(diag.get("context_window"), 100_000)
            self.assertEqual(diag.get("context_used_tokens"), 45_000)


class TestUsageStoreSidecarLifecycle(unittest.TestCase):
    def test_schema_v3_and_export_cols_unchanged(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 3)
        self.assertNotIn("diagnostics", _CANONICAL_EXPORT_COLS)
        self.assertNotIn("diagnostics_json", _CANONICAL_EXPORT_COLS)

    def test_local_winner_order_and_cleanup_on_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = UsageStore(Path(tmp) / "usage.db")
            try:
                low_ev = _make_usage_event(
                    "ev-shared",
                    "file-a.jsonl",
                    output_tokens=50,
                    rank_score=10,
                    diagnostics={"speed": "standard", "tool_counts": {"read_file": 1}},
                )
                high_ev = _make_usage_event(
                    "ev-shared",
                    "file-b.jsonl",
                    output_tokens=200,
                    rank_score=90,
                    diagnostics={"speed": "fast", "service_tier": "priority"},
                )
                store.replace_file_events("claude", "file-a.jsonl", 1, 100, 1000, [low_ev])
                store.replace_file_events("claude", "file-b.jsonl", 2, 100, 1000, [high_ev])
                dmap = store.query_event_diagnostics()
                self.assertEqual(dmap["ev-shared"]["speed"], "fast")
                self.assertEqual(dmap["ev-shared"]["service_tier"], "priority")

                # Prune winning file -> falls back to surviving observation.
                store.prune_missing_files("claude", {"file-a.jsonl"})
                dmap_after = store.query_event_diagnostics()
                self.assertEqual(dmap_after["ev-shared"]["speed"], "standard")

                # Prune remaining file -> sidecar entry removed cleanly.
                store.prune_missing_files("claude", set())
                self.assertEqual(store.query_event_diagnostics(), {})
            finally:
                store.close()

    def test_pushed_staged_replace_atomicity_and_legacy_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = UsageStore(Path(tmp) / "hub.db")
            try:
                ts = 1_750_000_000_000
                # Legacy payload without diagnostics ingests cleanly.
                legacy = store.ingest_pushed_batch_detailed(
                    node_id="remote-1",
                    node_name="Remote 1",
                    node_role="pc",
                    pushed_ms=ts,
                    events=[_make_pushed_event_dict("ev-live", ts_ms=ts)],
                )
                self.assertEqual(legacy["committedRows"], 1)
                self.assertEqual(store.query_pushed_event_diagnostics(node_id="remote-1"), {})

                # Stage a batch (uncommitted) -> must NOT leak into live diagnostics.
                store.ingest_pushed_batch_detailed(
                    node_id="remote-1",
                    node_name="Remote 1",
                    node_role="pc",
                    pushed_ms=ts + 1000,
                    events=[
                        _make_pushed_event_dict(
                            "ev-b1",
                            ts_ms=ts + 1000,
                            diagnostics={"speed": "fast", "tool_counts": {"grep": 2}},
                        )
                    ],
                    replace_batch_id="batch-1",
                    commit_batch=False,
                )
                self.assertEqual(store.query_pushed_event_diagnostics(node_id="remote-1"), {})

                # Superseded batch-2 commits atomically, cleaning batch-1 stage.
                res = store.ingest_pushed_batch_detailed(
                    node_id="remote-1",
                    node_name="Remote 1",
                    node_role="pc",
                    pushed_ms=ts + 2000,
                    events=[
                        _make_pushed_event_dict(
                            "ev-b2",
                            ts_ms=ts + 2000,
                            diagnostics={"service_tier": "priority", "tool_counts": {"edit": 3}},
                        )
                    ],
                    replace_batch_id="batch-2",
                    commit_batch=True,
                    expected_rows=1,
                )
                self.assertTrue(res["committed"])
                self.assertEqual(res["committedRows"], 1)
                live_diag = store.query_pushed_event_diagnostics(node_id="remote-1")
                self.assertIn(("remote-1", "ev-b2"), live_diag)
                self.assertNotIn(("remote-1", "ev-b1"), live_diag)
                self.assertEqual(live_diag[("remote-1", "ev-b2")]["service_tier"], "priority")
            finally:
                store.close()


class TestPhase2Analyzers(unittest.TestCase):
    def test_no_data_when_diagnostics_map_empty_or_none(self) -> None:
        events = [_make_event("e1")]
        for dmap in (None, {}):
            res = run_phase2_diagnostics(events, diagnostics_map=dmap)
            self.assertEqual(res["version"], "phase2-v1")
            self.assertTrue(res["zeroLlmInference"])
            self.assertEqual(res["sidecarCoverage"]["coveredTurns"], 0)
            self.assertEqual(res["sidecarCoverage"]["totalTurns"], 1)
            self.assertEqual(res["pricingTier"]["status"], "no_data")
            self.assertEqual(res["pricingTier"]["mode"], "descriptive_only")
            self.assertEqual(res["toolOverhead"]["status"], "no_data")
            self.assertEqual(res["retryAndError"]["status"], "no_data")
            self.assertEqual(res["contextUtilization"]["status"], "no_data")
            self.assertEqual(res["subagentProfiler"]["status"], "no_data")
            self.assertEqual(res["subagentProfiler"]["mode"], "descriptive_only")
            json.dumps(res, allow_nan=False)

    def test_pricing_tier_breakdown_descriptive_only(self) -> None:
        events = [
            _make_event("e1", cost_usd=0.30),
            _make_event("e2", cost_usd=0.10),
        ]
        dmap = {
            ("node-a", "e1"): {"speed": "fast", "service_tier": "priority"},
            ("node-a", "e2"): {"speed": "standard", "inference_geo": "global"},
        }
        res = analyze_pricing_tier(events, dmap)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["mode"], "descriptive_only")
        self.assertIn("epistemicNote", res)
        self.assertEqual(res["coveredTurns"], 2)
        self.assertEqual(res["nonStandardTurns"], 1)
        self.assertAlmostEqual(res["nonStandardSharePct"], 50.0)
        self.assertAlmostEqual(res["nonStandardCostSharePct"], 75.0)
        self.assertEqual(len(res["tiers"]), 2)
        self.assertTrue(res["tiers"][0]["isNonStandard"])

    def test_tool_overhead_and_high_tool_sessions(self) -> None:
        events = [
            _make_event("e1", session_id="s-high"),
            _make_event("e2", session_id="s-high"),
            _make_event("e3", session_id="s-low"),
        ]
        dmap = {
            "e1": {"tool_counts": {"read_file": 8, "grep": 2}, "mcp_server_counts": {"docs": 2}},
            "e2": {"tool_counts": {"edit_file": 6}, "mcp_server_counts": {"docs": 1}},
            "e3": {"tool_counts": {"read_file": 1}},
        }
        res = analyze_tool_overhead(events, dmap)
        self.assertEqual(res["status"], "ok")
        self.assertIn("epistemicNote", res)
        self.assertEqual(res["totalToolCalls"], 17)
        self.assertEqual(res["turnsWithTools"], 3)
        self.assertEqual(res["topTools"][0], {"name": "read_file", "count": 9})
        self.assertEqual(res["topMcpServers"][0], {"name": "docs", "count": 3})
        self.assertEqual(len(res["highToolSessions"]), 1)
        self.assertEqual(res["highToolSessions"][0]["sessionId"], "s-high")

    def test_retry_and_error_storm_vs_isolated_error(self) -> None:
        base_ts = 1_750_000_000_000
        events = [
            _make_event("s1", session_id="storm-sess", ts_ms=base_ts, cost_usd=0.04),
            _make_event("s2", session_id="storm-sess", ts_ms=base_ts + 60_000, cost_usd=0.05),
            _make_event("s3", session_id="storm-sess", ts_ms=base_ts + 120_000, cost_usd=0.06),
            _make_event("i1", session_id="isolated-sess", ts_ms=base_ts, cost_usd=0.01),
            _make_event("i2", session_id="isolated-sess", ts_ms=base_ts + 60_000, cost_usd=0.01),
        ]
        dmap = {
            ("node-a", "s1"): {"is_error": True, "error_category": "rate_limit"},
            ("node-a", "s2"): {"is_error": True, "error_category": "rate_limit"},
            ("node-a", "s3"): {"turn_aborted": True, "stop_reason": "aborted"},
            ("node-a", "i1"): {"is_error": True, "error_category": "timeout"},
            ("node-a", "i2"): {"stop_reason": "end_turn"},
        }
        res = analyze_retry_and_error_storms(events, dmap)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["errorTurns"], 3)
        self.assertEqual(res["abortedTurns"], 1)
        self.assertEqual(res["flaggedTurns"], 4)
        self.assertEqual(len(res["storms"]), 1)
        storm = res["storms"][0]
        self.assertEqual(storm["sessionId"], "storm-sess")
        self.assertEqual(storm["errorCount"], 3)
        self.assertEqual(storm["abortedCount"], 1)
        self.assertEqual(storm["dominantCategory"], "rate_limit")

    def test_context_utilization_thresholds_and_zero_guard(self) -> None:
        events = [
            _make_event("e1", model="m1", input_tokens=75_000, cache_read_tokens=0, cache_write_tokens=0),
            _make_event("e2", model="m1", input_tokens=100, cache_read_tokens=0, cache_write_tokens=0),
            _make_event("e3", model="m2", input_tokens=100, cache_read_tokens=0, cache_write_tokens=0),
        ]
        dmap = {
            ("node-a", "e1"): {"context_window": 100_000},
            ("node-a", "e2"): {"context_window": 100_000, "context_used_tokens": 92_000},
            ("node-a", "e3"): {"context_window": 0},  # zero-division guard
        }
        res = analyze_context_utilization(events, dmap)
        self.assertEqual(res["status"], "ok")
        self.assertIn("epistemicNote", res)
        self.assertEqual(res["coveredTurns"], 2)
        self.assertEqual(res["highUtilizationTurns"], 2)
        self.assertEqual(res["criticalUtilizationTurns"], 1)
        self.assertAlmostEqual(res["maxUtilizationPct"], 92.0)
        self.assertEqual(res["byModel"][0]["model"], "m1")

    def test_subagent_profiler_and_latency_stats(self) -> None:
        events = [
            _make_event("e1", cost_usd=0.04),
            _make_event("e2", cost_usd=0.06),
            _make_event("e3", cost_usd=0.02),
            _make_event("e4", cost_usd=0.03),
        ]
        dmap = {
            ("node-a", "e1"): {"is_sidechain": True, "agent_role": "researcher", "duration_ms": 100, "ttft_ms": 20},
            ("node-a", "e2"): {"has_parent": True, "agent_role": "coder", "duration_ms": 200, "ttft_ms": 40},
            ("node-a", "e3"): {"is_sidechain": False, "duration_ms": 300, "thinking_duration_ms": 150},
            ("node-a", "e4"): {"is_sidechain": False, "duration_ms": 400, "thinking_duration_ms": 250},
        }
        res = analyze_subagent_profiler(events, dmap)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["mode"], "descriptive_only")
        self.assertIn("epistemicNote", res)
        self.assertEqual(res["sidechainTurns"], 2)
        self.assertEqual(res["primaryTurns"], 2)
        self.assertAlmostEqual(res["sidechainSharePct"], 50.0)
        self.assertAlmostEqual(res["latency"]["durationMs"]["medianMs"], 250.0)
        self.assertEqual(res["latency"]["durationMs"]["count"], 4)
        self.assertEqual(res["latency"]["ttftMs"]["count"], 2)
        self.assertEqual(res["latency"]["thinkingDurationMs"]["count"], 2)


class TestDiagnosticsEndpointAndAggregator(unittest.TestCase):
    def test_aggregator_and_http_api_diagnostics_auth_and_strict_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "hub.db"
            now_ms = int(time.time() * 1000)
            cfg = OpenBillConfig(
                cache_db_path=str(db_path),
                node_id="local-hub",
                node_name="Local Hub",
                node_role="vps",
                dashboard_password="test-pass-phase2",
                live_probes_enabled=False,
                wsl_enabled=False,
            )
            store = UsageStore(db_path)
            quotas = QuotaManager(store, cfg)
            hub = HubAggregator(store, cfg, quotas)
            hub._last_local_sync_ms = now_ms  # Skip real local FS scans in unit test.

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
                # Seed local event + sidecar.
                ev = _make_usage_event(
                    "ev-local-1",
                    "local.jsonl",
                    ts_ms=now_ms - 60_000,
                    diagnostics={
                        "speed": "fast",
                        "context_window": 100_000,
                        "context_used_tokens": 80_000,
                        "tool_counts": {"read_file": 3},
                    },
                )
                store.replace_file_events("claude", "local.jsonl", 1, 100, now_ms, [ev])

                # Seed pushed node event + sidecar.
                store.ingest_pushed_batch_detailed(
                    node_id="remote-pc",
                    node_name="Remote PC",
                    node_role="pc",
                    pushed_ms=now_ms,
                    events=[
                        _make_pushed_event_dict(
                            "ev-pushed-1",
                            ts_ms=now_ms - 30_000,
                            diagnostics={
                                "service_tier": "priority",
                                "is_error": True,
                                "error_category": "rate_limit",
                            },
                        )
                    ],
                )

                # Direct aggregator check.
                payload = hub.build_diagnostics(rng="7d")
                self.assertEqual(payload["version"], "phase1-v1")
                self.assertTrue(payload["zeroLlmInference"])
                for key in (
                    "summary",
                    "anomalies",
                    "cache",
                    "contextGrowth",
                    "dataIntegrity",
                    "quotaAttribution",
                    "descriptiveCohorts",
                ):
                    self.assertIn(key, payload)
                self.assertEqual(payload["phase2Version"], "phase2-v1")
                phase2 = payload["phase2"]
                self.assertEqual(phase2["sidecarCoverage"]["coveredTurns"], 2)
                self.assertEqual(phase2["pricingTier"]["status"], "ok")
                self.assertEqual(phase2["contextUtilization"]["highUtilizationTurns"], 1)
                self.assertEqual(phase2["retryAndError"]["errorTurns"], 1)
                json.dumps(payload, allow_nan=False)

                port = server.server_address[1]
                base_url = f"http://127.0.0.1:{port}"

                # Unauthenticated GET /api/diagnostics -> 401.
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base_url}/api/diagnostics?range=7d", timeout=5)
                self.assertEqual(ctx.exception.code, 401)
                ctx.exception.close()

                # Login to obtain session cookie.
                login_req = urllib.request.Request(
                    f"{base_url}/api/auth/login",
                    data=json.dumps({"password": "test-pass-phase2"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(login_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    cookie_hdr = resp.headers.get("Set-Cookie", "")
                    cookie_pair = cookie_hdr.split(";", 1)[0]

                # Authenticated GET /api/diagnostics -> 200, strict JSON.
                diag_req = urllib.request.Request(
                    f"{base_url}/api/diagnostics?range=7d",
                    headers={"Cookie": cookie_pair},
                    method="GET",
                )
                with urllib.request.urlopen(diag_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["version"], "phase1-v1")
                self.assertEqual(body["phase2Version"], "phase2-v1")
                self.assertEqual(body["phase2"]["sidecarCoverage"]["coveredTurns"], 2)
                json.dumps(body, allow_nan=False)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                store.close()


class TestPhase2RemediationRegressions(unittest.TestCase):
    def test_p1_1_ordinary_parent_links_not_sidechain(self) -> None:
        # Claude ordinary turn with parentUuid and isSidechain=False is NOT sidechain.
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "claude-ordinary.jsonl"
            rec = {
                "timestamp": "2027-01-01T10:00:00Z",
                "requestId": "req-ord",
                "parentUuid": "uuid-prev-user",
                "isSidechain": False,
                "cwd": "/workspace/demo",
                "message": {
                    "id": "msg-ord",
                    "model": "claude-sonnet-4-5",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 50, "output_tokens": 20},
                },
            }
            p.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            events = parse_claude_file(p)
            self.assertEqual(len(events), 1)
            diag = events[0].diagnostics or {}
            self.assertFalse(bool(diag.get("is_sidechain")))
            self.assertFalse(bool(diag.get("has_parent")))

        # OpenCode message-level parentID without session parent_id is NOT sidechain,
        # while session-level parent_id IS sidechain.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "opencode-parent.db"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT)")
                conn.execute(
                    "CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, parent_id TEXT, time_created INTEGER)"
                )
                conn.execute(
                    "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)"
                )
                conn.execute("INSERT INTO project VALUES ('p1', '/workspace/demo', 'demo')")
                conn.execute("INSERT INTO session VALUES ('s-primary', 'p1', '/workspace/demo', NULL, 1750000000000)")
                conn.execute("INSERT INTO session VALUES ('s-child', 'p1', '/workspace/demo', 's-primary', 1750000001000)")
                base_msg = {
                    "role": "assistant",
                    "providerID": "anthropic",
                    "modelID": "claude-sonnet-4-5",
                    "finish": "stop",
                    "parentID": "msg-user-1",
                    "tokens": {"input": 100, "output": 40, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                }
                conn.execute(
                    "INSERT INTO message VALUES ('m-primary', 's-primary', 1750000000500, ?)",
                    (json.dumps(base_msg),),
                )
                conn.execute(
                    "INSERT INTO message VALUES ('m-child', 's-child', 1750000001500, ?)",
                    (json.dumps(base_msg),),
                )
                conn.commit()
            finally:
                conn.close()
            events = parse_opencode_db(db_path)
            self.assertEqual(len(events), 2)
            by_session = {e.session_id: (e.diagnostics or {}) for e in events}
            self.assertFalse(bool(by_session["s-primary"].get("has_parent")))
            self.assertTrue(bool(by_session["s-child"].get("has_parent")))

            prof = analyze_subagent_profiler(
                [
                    _make_event("e-pri", session_id="s-primary"),
                    _make_event("e-chi", session_id="s-child"),
                ],
                {
                    ("node-a", "e-pri"): {"is_sidechain": False, "has_parent": False, "agent_role": "build"},
                    ("node-a", "e-chi"): {"is_sidechain": False, "has_parent": True, "agent_role": "build"},
                },
            )
            self.assertEqual(prof["primaryTurns"], 1)
            self.assertEqual(prof["sidechainTurns"], 1)

    def test_p1_2_opencode_primary_roles_not_subagents(self) -> None:
        events = [
            _make_event("e-build"),
            _make_event("e-plan"),
            _make_event("e-code"),
            _make_event("e-ask"),
            _make_event("e-arch"),
            _make_event("e-sub"),
        ]
        dmap = {
            ("node-a", "e-build"): {"agent_role": "build", "is_sidechain": False, "has_parent": False},
            ("node-a", "e-plan"): {"agent_role": "plan", "is_sidechain": False, "has_parent": False},
            ("node-a", "e-code"): {"agent_role": "code", "is_sidechain": False, "has_parent": False},
            ("node-a", "e-ask"): {"agent_role": "ask", "is_sidechain": False, "has_parent": False},
            ("node-a", "e-arch"): {"agent_role": "architect", "is_sidechain": False, "has_parent": False},
            ("node-a", "e-sub"): {"agent_role": "explorer", "is_sidechain": False, "has_parent": False},
        }
        res = analyze_subagent_profiler(events, dmap)
        self.assertEqual(res["primaryTurns"], 5)
        self.assertEqual(res["sidechainTurns"], 1)

    def test_p1_3_inference_geo_not_available_is_standard(self) -> None:
        events = [_make_event("e-na", cost_usd=0.20), _make_event("e-us", cost_usd=0.30)]
        dmap = {
            ("node-a", "e-na"): {"inference_geo": "not_available"},
            ("node-a", "e-us"): {"inference_geo": "us"},
        }
        res = analyze_pricing_tier(events, dmap)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["coveredTurns"], 2)
        self.assertEqual(res["nonStandardTurns"], 1)
        by_geo = {t["inferenceGeo"]: t for t in res["tiers"]}
        self.assertFalse(by_geo["not_available"]["isNonStandard"])
        self.assertTrue(by_geo["us"]["isNonStandard"])

    def test_p1_4_claude_multiline_msg_preserves_and_dedupes_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "claude-multiline.jsonl"
            line1 = {
                "timestamp": "2027-01-01T10:00:00Z",
                "requestId": "req-ml",
                "cwd": "/workspace/demo",
                "message": {
                    "id": "msg-ml-1",
                    "model": "claude-sonnet-4-5",
                    "stop_reason": None,
                    "content": [
                        {"type": "tool_use", "id": "tu-1", "name": "Read", "input": {"path": "/a"}},
                        {"type": "tool_use", "id": "tu-2", "name": "Bash", "input": {"cmd": "ls"}},
                    ],
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                },
            }
            line2 = {
                "timestamp": "2027-01-01T10:00:01Z",
                "requestId": "req-ml",
                "cwd": "/workspace/demo",
                "message": {
                    "id": "msg-ml-1",
                    "model": "claude-sonnet-4-5",
                    "stop_reason": None,
                    "content": [
                        {"type": "tool_use", "id": "tu-1", "name": "Read", "input": {"path": "/a"}},
                        {"type": "tool_use", "id": "tu-3", "name": "mcp__github__search", "input": {"q": "x"}},
                    ],
                    "usage": {"input_tokens": 100, "output_tokens": 40},
                },
            }
            line3 = {
                "timestamp": "2027-01-01T10:00:02Z",
                "requestId": "req-ml",
                "cwd": "/workspace/demo",
                "message": {
                    "id": "msg-ml-1",
                    "model": "claude-sonnet-4-5",
                    "stop_reason": "tool_use",
                    "content": [],
                    "usage": {"input_tokens": 100, "output_tokens": 90},
                },
            }
            p.write_text(
                "\n".join(json.dumps(x) for x in (line1, line2, line3)) + "\n",
                encoding="utf-8",
            )
            events = parse_claude_file(p)
            self.assertEqual(len(events), 1)
            diag = events[0].diagnostics or {}
            self.assertEqual(
                diag.get("tool_counts"),
                {"Read": 1, "Bash": 1, "mcp__github__search": 1},
            )
            self.assertEqual(diag.get("mcp_server_counts"), {"github": 1})

    def test_p1_4_claude_multiline_tool_without_usage_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "claude-multiline-no-usage.jsonl"
            line1 = {
                "timestamp": "2027-01-01T10:00:00Z",
                "requestId": "req-no-usage",
                "cwd": "/workspace/demo",
                "message": {
                    "id": "msg-no-usage-1",
                    "model": "claude-sonnet-4-5",
                    "stop_reason": None,
                    "content": [
                        {"type": "tool_use", "id": "tu-no-usage", "name": "Bash", "input": {"cmd": "ls"}},
                    ],
                },
            }
            line2 = {
                "timestamp": "2027-01-01T10:00:01Z",
                "requestId": "req-no-usage",
                "cwd": "/workspace/demo",
                "message": {
                    "id": "msg-no-usage-1",
                    "model": "claude-sonnet-4-5",
                    "stop_reason": "tool_use",
                    "content": [],
                    "usage": {"input_tokens": 100, "output_tokens": 40},
                },
            }
            p.write_text(
                "\n".join(json.dumps(x) for x in (line1, line2)) + "\n",
                encoding="utf-8",
            )
            events = parse_claude_file(p)
            self.assertEqual(len(events), 1)
            diag = events[0].diagnostics or {}
            self.assertEqual(diag["tool_counts"]["Bash"], 1)

    def test_p1_5_codex_turn_aborted_attributed_to_turn_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "codex-abort.jsonl"
            lines = [
                {
                    "timestamp": "2027-01-01T10:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": "codex-abort-s1", "cwd": "/workspace/demo", "model_provider": "openai"},
                },
                {
                    "timestamp": "2027-01-01T10:00:01Z",
                    "type": "turn_context",
                    "payload": {"model": "gpt-5-codex"},
                },
                {
                    "timestamp": "2027-01-01T10:00:02Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 100,
                                "cached_input_tokens": 0,
                                "output_tokens": 20,
                                "reasoning_output_tokens": 0,
                                "total_tokens": 120,
                            }
                        },
                    },
                },
                {
                    "timestamp": "2027-01-01T10:00:03Z",
                    "type": "event_msg",
                    "payload": {"type": "turn_aborted"},
                },
                {
                    "timestamp": "2027-01-01T10:00:04Z",
                    "type": "turn_context",
                    "payload": {"model": "gpt-5-codex"},
                },
                {
                    "timestamp": "2027-01-01T10:00:05Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 250,
                                "cached_input_tokens": 0,
                                "output_tokens": 60,
                                "reasoning_output_tokens": 0,
                                "total_tokens": 310,
                            }
                        },
                    },
                },
            ]
            p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            events, _rl = parse_codex_file(p)
            self.assertEqual(len(events), 2)
            d1 = events[0].diagnostics or {}
            d2 = events[1].diagnostics or {}
            self.assertTrue(bool(d1.get("turn_aborted")))
            self.assertFalse(bool(d2.get("turn_aborted")))
            self.assertFalse(bool(d2.get("is_error")))

    def test_p1_6_pull_mode_inline_diagnostics_sanitized_in_aggregator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "hub-pull.db"
            now_ms = int(time.time() * 1000)
            cfg = OpenBillConfig(
                cache_db_path=str(db_path),
                node_id="local-hub",
                node_name="Local Hub",
                node_role="vps",
                live_probes_enabled=False,
                wsl_enabled=False,
            )
            store = UsageStore(db_path)
            try:
                quotas = QuotaManager(store, cfg)
                hub = HubAggregator(store, cfg, quotas)
                hub._last_local_sync_ms = now_ms

                remote_ev = _make_event(
                    "ev-pull-1",
                    node_id="pull-node",
                    ts_ms=now_ms - 10_000,
                    cost_usd=0.12,
                )
                remote_ev["diagnostics"] = {
                    "speed": "fast",
                    "tool_counts": {"read_file": 2, "sk-ant-api03-secret123456": 1},
                    "agent_role": "host.example.com",
                    "tool_args": {"secret": "must-be-dropped"},
                    "error_category": "raw private traceback /etc/passwd",
                    "is_error": True,
                }

                def _fake_collect(*_args, **_kwargs):
                    return (
                        [{"id": "pull-node", "name": "Pull Node", "role": "pc", "online": True}],
                        [remote_ev],
                        [],
                    )

                hub.collect_all_nodes = _fake_collect  # type: ignore[method-assign]
                payload = hub.build_diagnostics(rng="7d")
                phase2 = payload["phase2"]
                self.assertEqual(phase2["sidecarCoverage"]["coveredTurns"], 1)
                self.assertEqual(phase2["pricingTier"]["status"], "ok")
                self.assertEqual(phase2["toolOverhead"]["totalToolCalls"], 2)
                self.assertEqual(phase2["retryAndError"]["errorTurns"], 1)
                serialized = json.dumps(payload, allow_nan=False)
                self.assertNotIn("secret", serialized)
                self.assertNotIn("host.example.com", serialized)
                self.assertNotIn("must-be-dropped", serialized)
            finally:
                store.close()

    def test_p1_7_opencode_nested_error_and_refusal_classification(self) -> None:
        self.assertEqual(
            classify_error_category(
                {"name": "APIError", "data": {"statusCode": 429, "message": "Too many requests"}}
            ),
            "rate_limit",
        )
        self.assertEqual(classify_error_category("refusal"), "refusal")

    def test_p1_8_omp_stop_reason_aborted_and_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "omp-stop-reasons.jsonl"
            lines = [
                {
                    "timestamp": "2027-01-01T10:00:00Z",
                    "type": "message",
                    "cwd": "/workspace/demo",
                    "message": {
                        "id": "m-abort",
                        "role": "assistant",
                        "provider": "anthropic",
                        "model": "claude-sonnet-4-5",
                        "stopReason": "aborted",
                        "usage": {"input": 100, "output": 10},
                    },
                },
                {
                    "timestamp": "2027-01-01T10:00:05Z",
                    "type": "message",
                    "cwd": "/workspace/demo",
                    "message": {
                        "id": "m-err",
                        "role": "assistant",
                        "provider": "anthropic",
                        "model": "claude-sonnet-4-5",
                        "stopReason": "error",
                        "usage": {"input": 100, "output": 10},
                    },
                },
            ]
            p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            events = parse_omp_session_file(p)
            self.assertEqual(len(events), 2)
            d_abort = events[0].diagnostics or {}
            d_err = events[1].diagnostics or {}
            self.assertTrue(bool(d_abort.get("is_error")))
            self.assertTrue(bool(d_abort.get("turn_aborted")))
            self.assertEqual(d_abort.get("error_category"), "aborted")
            self.assertTrue(bool(d_err.get("is_error")))

    def test_p2_2_sanitize_rejects_token_tools_and_hostname_roles(self) -> None:
        cleaned = sanitize_event_diagnostics(
            {
                "tool_counts": {"sk-ant-api03-secret123456": 3, "read_file": 1},
                "agent_role": "host.example.com",
            }
        )
        assert cleaned is not None
        self.assertEqual(cleaned.get("tool_counts"), {"read_file": 1})
        self.assertNotIn("agent_role", cleaned)


if __name__ == "__main__":
    unittest.main()
