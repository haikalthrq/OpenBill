"""Comprehensive data integrity, provenance, pricing, sync, CSV consistency, and migration tests."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from openbill.aggregator import HubAggregator, _aggregate_periods, range_bounds_ms
from openbill.config import OpenBillConfig, RemoteNodeConfig
from openbill.migrate import backup_sqlite_db, check_sqlite_integrity, rollback_migration, run_migration, summarize_db
from openbill.parsers.antigravity import sync_antigravity
from openbill.parsers.base import UsageEvent, parse_timestamp_ms_info, safe_int
from openbill.parsers.claude import parse_claude_file, sync_claude
from openbill.parsers.codex import parse_codex_file, sync_codex
from openbill.parsers.ohmypi import sync_ohmypi
from openbill.parsers.opencode import parse_opencode_db, sync_opencode
from openbill.pricing import PRICING_VERSION, estimate_cost_usd
from openbill.pusher import _verify_ingest_ack, push_once
from openbill.quotas import QuotaManager
from openbill.schema import SCHEMA_VERSION
from openbill.server import create_server
from openbill.storage import UsageStore
from openbill.wsl import sync_wsl_nodes


def _http_req(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    body: dict | None = None,
) -> tuple[int, str]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read().decode("utf-8", errors="replace")
        finally:
            exc.close()


class TestImportAndNumericValidation(unittest.TestCase):
    def test_fresh_storage_import_has_no_circular_import(self) -> None:
        res = subprocess.run(
            [sys.executable, "-c", "from openbill.storage import UsageStore; print(UsageStore.__name__)"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stdout.strip(), "UsageStore")

    def test_ingest_rejects_negative_float_ts_and_huge_ints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = UsageStore(Path(td) / "h.db")
            try:
                base = {
                    "event_id": "e1",
                    "agent": "claude",
                    "provider": "anthropic",
                    "model": "claude-opus-5-6",
                    "project_key": "p",
                    "project_name": "P",
                    "session_id": "s1",
                    "ts_ms": 1700000000000,
                    "input_tokens": 10,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 5,
                    "reasoning_tokens": 0,
                    "cost_usd": 0.001,
                    "cost_source": "estimated",
                    "billing_mode": "plan",
                }
                bad_ts = {**base, "event_id": "bad_ts", "ts_ms": -0.5}
                huge_ts = {**base, "event_id": "huge_ts", "ts_ms": 10**400}
                huge_cost = {**base, "event_id": "huge_cost", "cost_usd": 10**400}
                res = store.ingest_pushed_batch_detailed(
                    node_id="pc",
                    node_name="PC",
                    node_role="pc",
                    pushed_ms=1700000000000,
                    events=[base, bad_ts, huge_ts, huge_cost],
                )
                self.assertEqual(res["received"], 4)
                self.assertEqual(res["ingested"], 1)
                self.assertEqual(res["rejected"], 3)
                self.assertEqual([e["event_id"] for e in store.query_pushed_events(node_id="pc")], ["e1"])
            finally:
                store.close()


class TestClaudeIntegrity(unittest.TestCase):
    def test_cross_file_fork_dedup_winner_rank_prune_safe_and_distinct_identical_stats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir = root / "claude_cfg" / "projects" / "D--Projects-Demo"
            proj_dir.mkdir(parents=True)

            # Complete higher-ranked observation
            shared_full = {
                "cwd": r"D:\Projects\Demo",
                "timestamp": "2026-12-24T10:00:00Z",
                "requestId": "req_shared_01",
                "message": {
                    "id": "msg_shared_01",
                    "model": "claude-opus-5-6",
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_read_input_tokens": 50_000,
                        "cache_creation_input_tokens": 10_000,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 2000,
                            "ephemeral_1h_input_tokens": 8000,
                        },
                        "output_tokens": 500,
                    },
                },
            }
            # Genuinely lower-ranked partial streaming chunk in fork (fewer output tokens, no stop_reason)
            shared_partial = {
                "cwd": r"D:\Projects\Demo",
                "timestamp": "2026-12-24T10:00:00Z",
                "requestId": "req_shared_01",
                "message": {
                    "id": "msg_shared_01",
                    "model": "claude-opus-5-6",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_read_input_tokens": 50_000,
                        "cache_creation_input_tokens": 10_000,
                        "output_tokens": 120,
                    },
                },
            }
            # Two DISTINCT requests at the EXACT SAME timestamp with IDENTICAL token counts!
            distinct_1 = {
                "cwd": r"D:\Projects\Demo",
                "timestamp": "2026-12-24T10:05:00Z",
                "requestId": "req_distinct_A",
                "message": {
                    "id": "msg_distinct_A",
                    "model": "claude-opus-5-6",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 500, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0, "output_tokens": 200},
                },
            }
            distinct_2 = {
                "cwd": r"D:\Projects\Demo",
                "timestamp": "2026-12-24T10:05:00Z",
                "requestId": "req_distinct_B",
                "message": {
                    "id": "msg_distinct_B",
                    "model": "claude-opus-5-6",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 500, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0, "output_tokens": 200},
                },
            }

            f_orig = proj_dir / "sess_orig.jsonl"
            f_fork = proj_dir / "sess_fork.jsonl"
            f_orig.write_text("\n".join(json.dumps(x) for x in [shared_full, distinct_1, distinct_2]) + "\n", encoding="utf-8")
            f_fork.write_text(json.dumps(shared_partial) + "\n", encoding="utf-8")

            store = UsageStore(root / "cache.db")
            cfg = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", cache_db_path=str(root / "cache.db"))
            try:
                with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(root / "claude_cfg")}):
                    sync_claude(store, cfg)
                    evts = store.query_events()
                    self.assertEqual(len(evts), 3)
                    shared = next(e for e in evts if e["event_id"] == "claude:msg:msg_shared_01")
                    self.assertEqual(shared["observation_count"], 2)
                    self.assertEqual(shared["output_tokens"], 500)  # Higher-ranked full observation wins!
                    self.assertEqual(shared["request_id"], "req_shared_01")
                    self.assertEqual(shared["cache_write_5m_tokens"], 2000)
                    self.assertEqual(shared["cache_write_1h_tokens"], 8000)
                    self.assertAlmostEqual(shared["cost_usd"], 0.098, places=6)

                    # Delete the higher-ranked original file: lower-ranked surviving observation takes over cleanly!
                    f_orig.unlink()
                    sync_claude(store, cfg)
                    evts_after = store.query_events()
                    self.assertEqual(len(evts_after), 1)
                    self.assertEqual(evts_after[0]["event_id"], "claude:msg:msg_shared_01")
                    self.assertEqual(evts_after[0]["output_tokens"], 120)
                    self.assertEqual(evts_after[0]["observation_count"], 1)
            finally:
                store.close()

    def test_claude_zero_cost_and_cache_write_ttl_mismatch_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "proj" / "s1.jsonl"
            p.parent.mkdir(parents=True)
            rec = {
                "timestamp": "2026-12-24T10:00:00Z",
                "costUSD": 0,
                "message": {
                    "id": "msg_zero_cw",
                    "model": "claude-opus-5-6",
                    "usage": {
                        "input_tokens": 1_000_000,
                        "cache_creation_input_tokens": 100,
                        "cache_creation": {"ephemeral_1h_input_tokens": 150},
                        "output_tokens": 0,
                    },
                },
            }
            p.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            evts = parse_claude_file(p)
            self.assertEqual(len(evts), 1)
            self.assertEqual(evts[0].cache_write_tokens, 150)  # Normalized to match billed TTL sum!
            self.assertIn("reported_cost_zero_fallback", evts[0].data_quality_flags)
            self.assertIn("cache_write_ttl_mismatch", evts[0].data_quality_flags)


class TestOpenCodeIntegrity(unittest.TestCase):
    def test_fork_clones_orphan_multiplicity_and_unconditional_disjoint_reasoning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "opencode.db"
            con = sqlite3.connect(str(db))
            con.executescript("""
                CREATE TABLE project (id TEXT, worktree TEXT, name TEXT);
                CREATE TABLE session (id TEXT, project_id TEXT, directory TEXT, time_created INTEGER);
                CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
            """)
            con.execute("INSERT INTO project VALUES ('p1', '/tmp/demo', 'Demo')")
            con.execute("INSERT INTO session VALUES ('s_orig', 'p1', '/tmp/demo', 1700000000000)")
            con.execute("INSERT INTO session VALUES ('s_fork', 'p1', '/tmp/demo', 1700001000000)")
            con.execute("INSERT INTO session VALUES ('s_orphan_1', 'p1', '/tmp/demo', 1700002000000)")
            con.execute("INSERT INTO session VALUES ('s_orphan_2', 'p1', '/tmp/demo', 1700003000000)")

            orig_msg = {
                "role": "assistant",
                "providerID": "openai",
                "modelID": "gpt-5.6-luna",
                "cost": 0,
                "tokens": {"total": 10800, "input": 500, "output": 100, "reasoning": 200, "cache": {"read": 10000, "write": 0}},
                "time": {"created": 1700000050000},
            }
            # Inconsistent upstream total (input 10 + out 6 = 16, ignoring reasoning 2): MUST still output 8 and flag mismatch!
            mismatch_msg = {
                "role": "assistant",
                "providerID": "openai",
                "modelID": "gpt-5.6-luna",
                "cost": 0,
                "tokens": {"total": 16, "input": 10, "output": 6, "reasoning": 2, "cache": {"read": 0, "write": 0}},
                "time": {"created": 1700000055000},
            }
            # Two IDENTICAL-STAT genuine messages copied into an orphaned fork (original session deleted!)
            orphan_msg = {
                "role": "assistant",
                "providerID": "openai",
                "modelID": "gpt-5.6-luna",
                "cost": 0,
                "tokens": {"total": 1500, "input": 1000, "output": 300, "reasoning": 200, "cache": {"read": 0, "write": 0}},
                "time": {"created": 1699999000000},
            }
            con.execute("INSERT INTO message VALUES ('m_orig', 's_orig', 1700000050000, ?)", (json.dumps(orig_msg),))
            con.execute("INSERT INTO message VALUES ('m_clone', 's_fork', 1700001000010, ?)", (json.dumps(orig_msg),))
            con.execute("INSERT INTO message VALUES ('m_mismatch', 's_orig', 1700000055000, ?)", (json.dumps(mismatch_msg),))
            # Two identical-stat orphaned turns inside s_orphan_1 (and both also cloned into s_orphan_2)
            con.execute("INSERT INTO message VALUES ('m_orph_1a', 's_orphan_1', 1700002000010, ?)", (json.dumps(orphan_msg),))
            con.execute("INSERT INTO message VALUES ('m_orph_1b', 's_orphan_1', 1700002000020, ?)", (json.dumps(orphan_msg),))
            con.execute("INSERT INTO message VALUES ('m_orph_2a', 's_orphan_2', 1700003000010, ?)", (json.dumps(orphan_msg),))
            con.execute("INSERT INTO message VALUES ('m_orph_2b', 's_orphan_2', 1700003000020, ?)", (json.dumps(orphan_msg),))
            con.commit()
            con.close()

            evts = parse_opencode_db(db)
            by_id = {e.event_id: e for e in evts}
            # Expect 4 events: m_orig, m_mismatch, AND BOTH m_orph_1a & m_orph_1b (preserving multiplicity=2!)
            self.assertEqual(
                set(by_id.keys()),
                {"opencode:m_orig", "opencode:m_mismatch", "opencode:m_orph_1a", "opencode:m_orph_1b"},
            )
            self.assertEqual(by_id["opencode:m_orig"].output_tokens, 300)
            self.assertEqual(by_id["opencode:m_mismatch"].output_tokens, 8)
            self.assertIn("opencode_total_mismatch", by_id["opencode:m_mismatch"].data_quality_flags)
            self.assertIn("fork_orphan_preserved", by_id["opencode:m_orph_1a"].data_quality_flags)
            self.assertIn("fork_orphan_preserved", by_id["opencode:m_orph_1b"].data_quality_flags)


class TestAntigravityOrderedPrefixAndFaultTolerance(unittest.TestCase):
    def test_diverged_branches_never_reunify_and_sibling_read_error_is_all_or_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"

            root_prompt = {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-25T10:00:00Z", "content": "Audit OpenBill"}
            shared_turn = {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-25T10:00:10Z", "model": "gemini-4-neon-high", "input_tokens": 5000, "cache_read_tokens": 20000, "output_tokens": 800, "content": "Shared step"}
            user_a = {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-25T10:01:00Z", "content": "User prompt A"}
            user_b = {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-25T10:01:00Z", "content": "User prompt B"}
            # IDENTICAL response at step 3 AFTER branches diverged at step 2 -> MUST stay 2 separate canonical events!
            identical_post = {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-25T10:01:05Z", "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 25000, "output_tokens": 400, "content": "Done!"}

            def write_conv(cid: str, lines: list[dict]) -> Path:
                p = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
                return p

            p_a = write_conv("conv-a", [root_prompt, shared_turn, user_a, identical_post])
            p_b = write_conv("conv-b", [root_prompt, shared_turn, user_b, identical_post])

            store = UsageStore(root / "cache.db")
            cfg = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(root / "cache.db"))
            try:
                with mock.patch("openbill.parsers.antigravity.antigravity_brain_dirs", return_value=[brain]):
                    sync_antigravity(store, cfg)
                    evts = store.query_events()
                    # 1 unified shared_turn + 2 separate post-divergence step-3 responses = 3!
                    self.assertEqual(len(evts), 3)
                    unified = [e for e in evts if "fork_lineage_unified" in e["data_quality_flags"]]
                    self.assertEqual(len(unified), 1)
                    self.assertEqual(unified[0]["observation_count"], 2)

                    # Simulate p_a receiving a new turn while sibling p_b raises transient OSError!
                    extra_a = {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": "2026-12-25T10:02:00Z", "model": "gemini-4-neon-high", "input_tokens": 200, "cache_read_tokens": 0, "output_tokens": 50, "content": "More"}
                    write_conv("conv-a", [root_prompt, shared_turn, user_a, identical_post, extra_a])
                    os.utime(p_a, (time.time() + 10, time.time() + 10))

                    orig_open = Path.open

                    def flaky_open(self_p: Path, *args, **kwargs):
                        if self_p == p_b:
                            raise OSError("transient lock on sibling")
                        return orig_open(self_p, *args, **kwargs)

                    with mock.patch.object(Path, "open", flaky_open):
                        st_err = sync_antigravity(store, cfg)
                    self.assertFalse(st_err["scanComplete"])
                    # Previous 3 canonical events MUST stay intact without splitting ancestor into duplicates!
                    self.assertEqual(len(store.query_events()), 3)

                    # Once p_b is readable again, lineage syncs cleanly to 4 canonical events (still 1 unified ancestor!)
                    st_ok = sync_antigravity(store, cfg)
                    self.assertTrue(st_ok["scanComplete"])
                    evts_rec = store.query_events()
                    self.assertEqual(len(evts_rec), 4)
                    self.assertEqual(len([e for e in evts_rec if "fork_lineage_unified" in e["data_quality_flags"]]), 1)
            finally:
                store.close()


class TestCodexStateMachineAndArchiveStability(unittest.TestCase):
    def test_turn_scoped_heartbeat_service_tier_and_line_shift_archive_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p = root / "rollout-turns.jsonl"
            lines = [
                {"timestamp": "2026-12-25T10:00:00Z", "type": "session_meta", "payload": {"id": "sess-codex-2", "cwd": "/proj/app", "model_provider": "openai"}},
                # Turn A with priority tier (2x)
                {"timestamp": "2026-12-25T10:00:01Z", "type": "turn_context", "payload": {"model": "gpt-6.3-astra", "service_tier": "priority"}},
                {"timestamp": "2026-12-25T10:00:05Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 0, "cache_write_input_tokens": 0, "output_tokens": 100, "reasoning_output_tokens": 0, "total_tokens": 1100}}}},
                # Exact heartbeat repeat within Turn A -> skipped
                {"timestamp": "2026-12-25T10:00:05Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 0, "cache_write_input_tokens": 0, "output_tokens": 100, "reasoning_output_tokens": 0, "total_tokens": 1100}}}},
                # Turn B at EXACT SAME timestamp and IDENTICAL last_token_usage, flex tier (0.5x) -> MUST BE KEPT!
                {"timestamp": "2026-12-25T10:00:05Z", "type": "turn_context", "payload": {"model": "gpt-6.3-astra", "service_tier": "flex"}},
                {"timestamp": "2026-12-25T10:00:05Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 0, "cache_write_input_tokens": 0, "output_tokens": 100, "reasoning_output_tokens": 0, "total_tokens": 1100}}}},
            ]
            p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            evts, _ = parse_codex_file(p)
            self.assertEqual(len(evts), 2)
            # Standard cost for 1000 in ($8/M) + 100 out ($40/M) = $0.008 + $0.004 = $0.012
            # Priority = 2x ($0.024), Flex = 0.5x ($0.006)
            self.assertAlmostEqual(evts[0].cost_usd or 0.0, 0.024, places=6)
            self.assertAlmostEqual(evts[1].cost_usd or 0.0, 0.006, places=6)

            # Archive copy with an extra non-billable line inserted at top -> event_ids MUST STILL MATCH!
            codex_home = root / "codex_home"
            s_file = codex_home / "sessions" / "rollout-turns.jsonl"
            a_file = codex_home / "archived_sessions" / "rollout-turns.jsonl"
            s_file.parent.mkdir(parents=True)
            a_file.parent.mkdir(parents=True)
            s_file.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            shifted = [{"timestamp": "2026-12-25T09:59:59Z", "type": "archive_note", "payload": {"note": "shifted"}}] + lines
            a_file.write_text("\n".join(json.dumps(x) for x in shifted) + "\n", encoding="utf-8")

            store = UsageStore(root / "cache.db")
            cfg = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", cache_db_path=str(root / "cache.db"))
            try:
                with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
                    sync_codex(store, cfg)
                    stored = store.query_events()
                    self.assertEqual(len(stored), 2)
                    self.assertTrue(all(e["observation_count"] == 2 for e in stored))
            finally:
                store.close()


class TestOfficialPricingCatalog(unittest.TestCase):
    def test_verified_official_2026_rates_aliases_cliffs_and_effective_dates(self) -> None:
        # Claude Opus 5.6: $4/$20/$0.20/$5/$8
        usd, _ = estimate_cost_usd("claude-opus-5-6", 1_000_000, 10_000_000, 1_000_000, 100_000, cache_write_5m=0, cache_write_1h=1_000_000)
        self.assertAlmostEqual(usd or 0.0, 16.0, places=6)

        # OpenAI GPT-5.6 Sol & bare `gpt-5.6` alias ($5/$30/$0.50/$6.25; long >272K $10/$45/$1/$12.50)
        self.assertAlmostEqual(estimate_cost_usd("gpt-5.6-sol", 100_000, 100_000, 0, 100_000)[0] or 0, 0.50 + 0.05 + 3.00, places=6)
        self.assertAlmostEqual(estimate_cost_usd("gpt-5.6", 100_000, 0, 0, 0)[0] or 0, 0.50, places=6)
        self.assertAlmostEqual(estimate_cost_usd("gpt-5.6-sol", 300_000, 0, 0, 100_000)[0] or 0, 3.00 + 4.50, places=6)

        # OpenAI GPT-6 Sol cached input ($0.20 short / $0.40 long)
        self.assertAlmostEqual(estimate_cost_usd("gpt-6-sol", 0, 100_000, 0, 0)[0] or 0, 0.02, places=6)
        self.assertAlmostEqual(estimate_cost_usd("gpt-6-sol", 0, 300_000, 0, 0)[0] or 0, 0.12, places=6)

        # OpenAI GPT-6 Luna & GPT-5.6 Luna long-context (>272K) cliffs
        self.assertAlmostEqual(estimate_cost_usd("gpt-6-luna", 300_000, 0, 0, 100_000)[0] or 0, 0.06 + 0.075, places=6)
        self.assertAlmostEqual(estimate_cost_usd("gpt-5.6-luna", 300_000, 0, 0, 100_000)[0] or 0, 0.12 + 0.18, places=6)

        # OpenAI GPT-6.3 Astra cache write ($10/M 30m short, $20/M extended short)
        self.assertAlmostEqual(estimate_cost_usd("gpt-6.3-astra", 0, 0, 100_000, 0)[0] or 0, 1.00, places=6)
        self.assertAlmostEqual(estimate_cost_usd("gpt-6.3-astra", 0, 0, 100_000, 0, cache_write_5m=0, cache_write_1h=100_000)[0] or 0, 2.00, places=6)

        # Gemini 4 Argon intro (<=Nov 30, 2026: $2/$10/$0.10) vs standard (Dec 1, 2026+: $4/$20/$0.20)
        nov26 = int(datetime(2026, 11, 15, tzinfo=timezone.utc).timestamp() * 1000)
        dec26 = int(datetime(2026, 12, 15, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertAlmostEqual(estimate_cost_usd("gemini-4-argon-high", 1_000_000, 1_000_000, 0, 1_000_000, ts_ms=nov26)[0] or 0, 12.10, places=6)
        self.assertAlmostEqual(estimate_cost_usd("gemini-4-argon-high", 1_000_000, 1_000_000, 0, 1_000_000, ts_ms=dec26)[0] or 0, 24.20, places=6)

        # Gemini 3.8 Flash promo ($0.75/$3.75/$0.075) vs standard Jan 1, 2027+ ($1.50/$7.50/$0.15 incl. cached!)
        jan27 = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertAlmostEqual(estimate_cost_usd("gemini-3.8-flash", 1_000_000, 1_000_000, 0, 0, ts_ms=dec26)[0] or 0, 0.825, places=6)
        self.assertAlmostEqual(estimate_cost_usd("gemini-3.8-flash", 1_000_000, 1_000_000, 0, 0, ts_ms=jan27)[0] or 0, 1.65, places=6)

        # DeepSeek Peak (Mon 02:00 UTC) vs Off-Peak (Mon 12:00 UTC & Sun 02:00 UTC) + `deepseek-flash` alias
        mon_peak = int(datetime(2026, 12, 28, 2, 0, tzinfo=timezone.utc).timestamp() * 1000)
        mon_off = int(datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
        sun_off = int(datetime(2026, 12, 27, 2, 0, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertAlmostEqual(estimate_cost_usd("deepseek-v4-pro", 1_000_000, 0, 0, 1_000_000, ts_ms=mon_peak)[0] or 0, 5.28, places=6)
        self.assertAlmostEqual(estimate_cost_usd("deepseek-v4-pro", 1_000_000, 0, 0, 1_000_000, ts_ms=mon_off)[0] or 0, 2.64, places=6)
        self.assertAlmostEqual(estimate_cost_usd("deepseek-flash", 1_000_000, 0, 0, 1_000_000, ts_ms=mon_peak)[0] or 0, 1.50, places=6)
        self.assertAlmostEqual(estimate_cost_usd("deepseek-flash", 1_000_000, 0, 0, 1_000_000, ts_ms=sun_off)[0] or 0, 0.75, places=6)

        # Free & unpriced
        self.assertEqual(estimate_cost_usd("openai/gpt-5/free", 100_000, 0, 0, 10_000), (0.0, "free"))
        self.assertEqual(estimate_cost_usd("antigravity-placeholder", 100_000, 0, 0, 10_000), (None, "unpriced"))


class TestAtomicStagedPushReconcileAndWsl(unittest.TestCase):
    def test_staged_guards_stale_batch_rejection_and_equal_count_id_swap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now_ms = int(time.time() * 1000)
            hub_cfg = OpenBillConfig(
                node_id="vps", node_name="VPS", node_role="vps", host="127.0.0.1", port=0,
                ingest_token="tok-123", live_probes_enabled=False, wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False,
                cache_db_path=str(root / "hub.db"),
            )
            srv = create_server(hub_cfg, mode="hub", auto_sync=False)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            url = f"{base_url}/api/v1/ingest"

            def ev(eid: str) -> dict:
                return {
                    "event_id": eid, "agent": "claude", "provider": "anthropic", "model": "claude-opus-5-6",
                    "project_key": "demo", "project_name": "Demo", "session_id": "s1", "ts_ms": now_ms - 10_000,
                    "input_tokens": 100, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 10,
                    "reasoning_tokens": 0, "cost_usd": 0.001, "cost_source": "estimated", "billing_mode": "plan",
                }

            try:
                # Seed 2 events
                st, _ = _http_req(url, method="POST", token="tok-123", body={"nodeId": "pc", "events": [ev("a"), ev("b")]})
                self.assertEqual(st, 200)

                # Missing events in replacement -> 400; live data preserved!
                st_miss, _ = _http_req(url, method="POST", token="tok-123", body={"nodeId": "pc", "replaceAll": True})
                self.assertEqual(st_miss, 400)
                self.assertEqual({e["event_id"] for e in srv.store.query_pushed_events(node_id="pc")}, {"a", "b"})

                # Legacy replacement with rejected row -> 400; live data preserved!
                bad_ev = {**ev("bad"), "input_tokens": -1}
                st_rej, _ = _http_req(url, method="POST", token="tok-123", body={"nodeId": "pc", "events": [bad_ev], "replaceAll": True})
                self.assertEqual(st_rej, 400)
                self.assertEqual({e["event_id"] for e in srv.store.query_pushed_events(node_id="pc")}, {"a", "b"})

                # Staged commit WITHOUT expectedRows -> 400; live data preserved!
                st_noexp, _ = _http_req(url, method="POST", token="tok-123", body={"nodeId": "pc", "events": [ev("c")], "replaceBatchId": "b-noexp", "commitBatch": True})
                self.assertEqual(st_noexp, 400)
                self.assertEqual({e["event_id"] for e in srv.store.query_pushed_events(node_id="pc")}, {"a", "b"})

                # Overlapping batches: batch_old starts, batch_new starts & commits, delayed batch_old commit MUST be rejected!
                self.assertEqual(_http_req(url, method="POST", token="tok-123", body={"nodeId": "pc", "events": [ev("old-1")], "replaceBatchId": "b-old", "commitBatch": False})[0], 200)
                self.assertEqual(_http_req(url, method="POST", token="tok-123", body={"nodeId": "pc", "events": [ev("new-1")], "replaceBatchId": "b-new", "commitBatch": True, "expectedRows": 1})[0], 200)
                self.assertEqual({e["event_id"] for e in srv.store.query_pushed_events(node_id="pc")}, {"new-1"})
                st_stale, _ = _http_req(url, method="POST", token="tok-123", body={"nodeId": "pc", "events": [], "replaceBatchId": "b-old", "commitBatch": True, "expectedRows": 1})
                self.assertEqual(st_stale, 400)
                self.assertEqual({e["event_id"] for e in srv.store.query_pushed_events(node_id="pc")}, {"new-1"})

                # Equal-count canonical ID replacement across two real push_once cycles (Antigravity fork!)
                brain = root / "pc_brain"
                p_a = brain / "conv-a" / ".system_generated" / "logs" / "transcript.jsonl"
                p_a.parent.mkdir(parents=True)
                l0 = {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-26T10:00:00Z", "content": "Hello"}
                l1 = {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-26T10:00:10Z", "model": "gemini-4-neon-high", "input_tokens": 500, "output_tokens": 50, "content": "Hi"}
                p_a.write_text(json.dumps(l0) + "\n" + json.dumps(l1) + "\n", encoding="utf-8")

                pc_cfg = OpenBillConfig(node_id="pc-real", node_name="PC", node_role="pc", live_probes_enabled=False, wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(root / "pc_real.db"))
                pc_store = UsageStore(pc_cfg.cache_db_path)
                pc_quotas = QuotaManager(pc_store, pc_cfg)
                try:
                    with (
                        mock.patch("openbill.parsers.antigravity.antigravity_brain_dirs", return_value=[brain]),
                        mock.patch("openbill.parsers.claude.claude_projects_dir", return_value=root / "no_c"),
                        mock.patch("openbill.parsers.codex.codex_home_dir", return_value=root / "no_x"),
                        mock.patch("openbill.parsers.opencode.opencode_db_path", return_value=root / "no_o.db"),
                        mock.patch("openbill.parsers.ohmypi.omp_agent_dir", return_value=root / "no_m"),
                    ):
                        r1 = push_once(pc_store, pc_cfg, pc_quotas, target_url=base_url, token="tok-123", live_quotas=False)
                        self.assertTrue(r1["ok"])
                        self.assertEqual(len(srv.store.query_pushed_events(node_id="pc-real")), 1)

                        # Add fork B with identical ancestor -> local count STAYS 1, canonical ID switches to `:fork:`!
                        p_b = brain / "conv-b" / ".system_generated" / "logs" / "transcript.jsonl"
                        p_b.parent.mkdir(parents=True)
                        p_b.write_text(json.dumps(l0) + "\n" + json.dumps(l1) + "\n", encoding="utf-8")

                        r2 = push_once(pc_store, pc_cfg, pc_quotas, target_url=base_url, token="tok-123", live_quotas=False)
                        self.assertTrue(r2["replaceAll"])  # Equal-count canonical ID swap triggered full reconcile!
                        hub_evts = srv.store.query_pushed_events(node_id="pc-real")
                        self.assertEqual(len(hub_evts), 1)
                        self.assertIn(":fork:", hub_evts[0]["event_id"])
                finally:
                    pc_quotas.close()
                    pc_store.close()
            finally:
                srv.shutdown()
                srv.server_close()
                srv.store.close()

    def test_wsl_partial_legacy_error_preserves_legacy_rows_and_stopped_wsl_defers_version_ack(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "wsl_brain"
            tr_a = brain / "conv-a" / ".system_generated" / "logs" / "transcript.jsonl"
            tr_b = brain / "conv-b" / ".system_generated" / "logs" / "transcript.jsonl"
            tr_a.parent.mkdir(parents=True)
            tr_b.parent.mkdir(parents=True)
            turn = lambda sid: json.dumps({"step_index": 1, "created_at": "2026-12-20T10:00:00Z", "model": "gemini-helium-medium", "input_tokens": 1000, "output_tokens": 100}) + "\n"
            tr_a.write_text(turn("a"), encoding="utf-8")
            tr_b.write_text(turn("b"), encoding="utf-8")

            store = UsageStore(root / "pc.db")
            cfg = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", wsl_enabled=True, wsl_distros=["Debian"], cache_db_path=str(root / "pc.db"))
            try:
                # Seed legacy v1 pushed_events (no pushed_event_observations yet!)
                store.ingest_pushed_batch(
                    node_id="wsl-debian", node_name="WSL (Debian)", node_role="wsl", pushed_ms=1797760800000,
                    events=[
                        {"event_id": "wsl-debian:agy:conv-a:1:0", "agent": "agy", "provider": "google", "model": "gemini-helium-medium", "project_key": "p", "project_name": "P", "session_id": "conv-a", "ts_ms": 1797760800000, "input_tokens": 1000, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 100, "reasoning_tokens": 0, "cost_usd": 0.0005, "cost_source": "estimated", "billing_mode": "plan", "schema_version": 1, "pricing_version": "old"},
                        {"event_id": "wsl-debian:agy:conv-b:1:0", "agent": "agy", "provider": "google", "model": "gemini-helium-medium", "project_key": "p", "project_name": "P", "session_id": "conv-b", "ts_ms": 1797760800000, "input_tokens": 1000, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 100, "reasoning_tokens": 0, "cost_usd": 0.0005, "cost_source": "estimated", "billing_mode": "plan", "schema_version": 1, "pricing_version": "old"},
                    ],
                )
                orig_open = Path.open

                def fail_b(self_p: Path, *args, **kwargs):
                    if self_p == tr_b:
                        raise OSError("transient read error")
                    return orig_open(self_p, *args, **kwargs)

                with (
                    mock.patch("openbill.wsl.platform.system", return_value="Windows"),
                    mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
                    mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [brain])),
                    mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=(None, [])),
                    mock.patch.object(Path, "open", fail_b),
                ):
                    res = sync_wsl_nodes(store, cfg, live_quotas=False)
                self.assertFalse(res[0]["scanComplete"])
                # Legacy conv-b MUST survive partial read error!
                self.assertEqual(len(store.query_pushed_events(node_id="wsl-debian")), 2)

                # Now simulate WSL stopped during a pricing upgrade push: version watermark MUST NOT advance!
                hub_store = UsageStore(root / "hub.db")
                quotas = QuotaManager(store, cfg)
                try:
                    store.set_push_watermark("http://hub::wsl-debian", 1797760800000, 1797760800000)
                    store.set_push_watermark("http://hub::wsl-debian::version", 12345, 1797760800000)

                    def fake_post(_u, _t, body, timeout=20.0):
                        kw: dict[str, Any] = {}
                        if "replaceBatchId" in body:
                            kw["replace_batch_id"] = body["replaceBatchId"]
                        if "commitBatch" in body:
                            kw["commit_batch"] = body["commitBatch"]
                        if "expectedRows" in body and body["expectedRows"] is not None:
                            kw["expected_rows"] = body["expectedRows"]
                        return {"ok": True, "nodeId": body["nodeId"], **hub_store.ingest_pushed_batch_detailed(
                            node_id=body["nodeId"], node_name=body["nodeName"], node_role=body["nodeRole"],
                            pushed_ms=int(time.time() * 1000), events=body["events"],
                            replace_all=body.get("replaceAll", False),
                            **kw,
                        )}

                    with (
                        mock.patch("openbill.pusher.post_ingest_payload", side_effect=fake_post),
                        mock.patch("openbill.pusher.sync_all_agents", return_value={"elapsedMs": 0.1, "scanComplete": True}),
                        mock.patch("openbill.wsl.platform.system", return_value="Windows"),
                        mock.patch("openbill.wsl.list_running_wsl_distros", return_value=set()),
                    ):
                        r_stopped = push_once(store, cfg, quotas, target_url="http://hub", token="t", live_quotas=False)
                    self.assertTrue(r_stopped["wslNodes"][0]["skipped"])
                    # Version watermark STILL old (12345) — not falsely marked upgraded while WSL slept!
                    self.assertEqual(store.get_push_watermark("http://hub::wsl-debian::version"), 12345)

                    # Once WSL wakes up, both transcripts reprice cleanly AND Hub gets full atomic replacement!
                    with (
                        mock.patch("openbill.pusher.post_ingest_payload", side_effect=fake_post),
                        mock.patch("openbill.pusher.sync_all_agents", return_value={"elapsedMs": 0.1, "scanComplete": True}),
                        mock.patch("openbill.wsl.platform.system", return_value="Windows"),
                        mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
                        mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [brain])),
                        mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=(None, [])),
                    ):
                        r_awake = push_once(store, cfg, quotas, target_url="http://hub", token="t", live_quotas=False)
                    self.assertFalse(r_awake["wslNodes"][0]["skipped"])
                    self.assertEqual(r_awake["wslNodes"][0]["eventsPushed"], 2)
                    hub_wsl = hub_store.query_pushed_events(node_id="wsl-debian")
                    self.assertEqual(len(hub_wsl), 2)
                    self.assertTrue(all(e["pricing_version"].startswith(PRICING_VERSION) for e in hub_wsl))
                finally:
                    quotas.close()
                    hub_store.close()
            finally:
                store.close()


class TestDashboardConsistencyUnpricedBudgetAndTimezones(unittest.TestCase):
    def test_unpriced_api_budget_unknown_node_counts_in_range_and_fractional_tz_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Fixed mid-month wall clock so monthly & daily bounds are deterministic on any calendar day!
            fixed_now = int(datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            old_mtd = fixed_now - 3 * 86_400_000  # Same month, outside 24h window
            recent = fixed_now - 3_600_000        # Inside 24h window & today

            cfg = OpenBillConfig(
                node_id="pc", node_name="PC", node_role="pc", live_probes_enabled=False,
                wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(Path(td) / "pc.db"),
            )
            cfg.budget.monthly_usd = 10.0
            cfg.budget.daily_usd = 10.0
            store = UsageStore(cfg.cache_db_path)
            quotas = QuotaManager(store, cfg)
            hub = HubAggregator(store, cfg, quotas)
            hub._last_local_sync_ms = fixed_now
            try:
                store.replace_file_events(
                    "opencode", "oc.db", 1, 100, fixed_now,
                    [
                        # Old MTD API unpriced event
                        UsageEvent("e-old", "opencode", "opencode", "big-pickle", "p", "P", "", "s1", old_mtd, 1000, 0, 0, 100, 0, None, "unpriced", "api", "oc.db", data_quality_flags="unpriced_model"),
                        # Recent API unpriced event
                        UsageEvent("e-api-unp", "opencode", "opencode", "big-pickle", "p", "P", "", "s1", recent, 2000, 0, 0, 200, 0, None, "unpriced", "api", "oc.db", data_quality_flags="unpriced_model"),
                        # Recent plan-billed event (must NOT leak into API-mode spend card!)
                        UsageEvent("e-plan", "ohmypi", "openai-codex", "gpt-5.6-luna", "p", "P", "", "s2", recent + 1000, 5000, 0, 0, 500, 0, 0.05, "reported", "plan", "oc.db"),
                    ],
                )
                with mock.patch("openbill.aggregator.time.time", return_value=fixed_now / 1000.0):
                    dash = hub.build_dashboard(node_filter="all", rng="24h", tz_offset_min=0)
                    csv_text = hub.build_csv(node_filter="all", rng="24h", tz_offset_min=0)
                    q_pay = quotas.get_quotas(live_override=False)

                csv_rows = list(csv.DictReader(io.StringIO(csv_text)))
                # 24h range has 2 events; node `eventCount` MUST ALSO be 2 (not 3 from MTD fetch!)
                self.assertEqual(dash["totals"]["turns"], 2)
                self.assertEqual(len(csv_rows), 2)
                self.assertEqual(dash["nodes"][0]["eventCount"], 2)

                # Unpriced API-only spend MUST yield budget state="unknown" and spentUsd=None (NOT $0.00 under!)
                self.assertEqual(dash["budget"]["daily"]["state"], "unknown")
                self.assertIsNone(dash["budget"]["daily"]["spentUsd"])
                self.assertEqual(dash["budget"]["daily"]["unpricedTurns"], 1)
                self.assertFalse(dash["budget"]["daily"]["coverageComplete"])

                # Oh-My-Pi `plan` spend MUST stay in `last30dPlanEquivalentUsd`, NOT `last30dBilledCostUsd`!
                omp_card = next(p for p in q_pay["providers"] if p["agent"] == "ohmypi")
                self.assertEqual(omp_card["windowStats"]["last30dBilledCostUsd"], 0.0)
                self.assertAlmostEqual(omp_card["windowStats"]["last30dPlanEquivalentUsd"], 0.05, places=4)

                # Fractional-hour timezone (UTC+05:30 = +330 min): 18:29 UTC (23:59 IST) vs 18:31 UTC (00:01 IST next day!)
                t_before = int(datetime(2026, 12, 15, 18, 29, 0, tzinfo=timezone.utc).timestamp() * 1000)
                t_after = int(datetime(2026, 12, 15, 18, 31, 0, tzinfo=timezone.utc).timestamp() * 1000)
                ev_tz = [
                    {"ts_ms": t_before, "project_key": "p", "project_name": "P", "agent": "claude", "model": "m", "input_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 5, "cost_usd": 0.01},
                    {"ts_ms": t_after, "project_key": "p", "project_name": "P", "agent": "claude", "model": "m", "input_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 5, "cost_usd": 0.01},
                ]
                per = _aggregate_periods(ev_tz, [{"key": "p", "name": "P"}], "project", t_before, t_after, "day", 330)
                starts = [b["start"] for b in per["buckets"] if b["turns"] > 0]
                self.assertEqual(starts, ["2026-12-15", "2026-12-16"])
            finally:
                quotas.close()
                store.close()


class TestHistoricalMigrationAndRollbackGuards(unittest.TestCase):
    def test_dry_run_collision_guard_rollback_manifest_target_active_writer_and_full_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            claude_proj = root / "claude" / "projects" / "Demo"
            claude_proj.mkdir(parents=True)
            msg = {
                "cwd": r"D:\Projects\Demo",
                "timestamp": "2026-12-24T10:00:00Z",
                "requestId": "req_1",
                "message": {
                    "id": "msg_1",
                    "model": "claude-opus-5-6",
                    "usage": {"input_tokens": 100_000, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 10_000},
                },
            }
            f1 = claude_proj / "s1.jsonl"
            f2 = claude_proj / "s2_fork.jsonl"
            f1.write_text(json.dumps(msg) + "\n", encoding="utf-8")
            f2.write_text(json.dumps(msg) + "\n", encoding="utf-8")

            db_path = root / "openbill_cache.db"
            other_db = root / "other_db.db"
            con = sqlite3.connect(str(db_path))
            con.executescript("""
                CREATE TABLE indexed_files (source_file TEXT PRIMARY KEY, agent TEXT, mtime_ns INTEGER, size_bytes INTEGER, indexed_at INTEGER);
                CREATE TABLE usage_events (
                    event_id TEXT PRIMARY KEY, agent TEXT, provider TEXT, model TEXT,
                    project_key TEXT, project_name TEXT, project_path TEXT, session_id TEXT,
                    ts_ms INTEGER, input_tokens INTEGER, cache_read_tokens INTEGER,
                    cache_write_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER,
                    cost_usd REAL, cost_source TEXT, billing_mode TEXT, source_file TEXT
                );
            """)
            ts_ms = int(datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            for idx, fp in enumerate((f1, f2), 1):
                st = fp.stat()
                con.execute("INSERT INTO indexed_files VALUES (?, 'claude', ?, ?, ?)", (str(fp), st.st_mtime_ns, st.st_size, ts_ms))
                con.execute(
                    "INSERT INTO usage_events VALUES (?, 'claude', 'anthropic', 'claude-opus-5-6', 'demo', 'Demo', '', ?, ?, 100000, 0, 0, 10000, 0, 2.25, 'estimated', 'plan', ?)",
                    (f"claude:s{idx}:msg_1", f"s{idx}", ts_ms, str(fp)),
                )
            con.commit()
            con.close()

            orig_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
            cfg = OpenBillConfig(
                node_id="pc", node_name="PC", node_role="pc",
                wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False,
                cache_db_path=str(db_path), config_path=str(root / "custom.json"),
            )

            with (
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(root / "claude"), "CODEX_HOME": str(root / "no_codex"), "OMP_AGENT_DIR": str(root / "no_omp")}),
                mock.patch("openbill.parsers.antigravity.antigravity_brain_dirs", return_value=[]),
                mock.patch("openbill.parsers.opencode.opencode_db_path", return_value=root / "no_oc.db"),
            ):
                # P0-01: dry-run report aliasing live DB or its WAL MUST fail BEFORE touching anything!
                with self.assertRaises(ValueError):
                    run_migration(cfg, apply=False, report_path=db_path)
                with self.assertRaises(ValueError):
                    run_migration(cfg, apply=False, report_path=str(db_path) + "-wal")
                self.assertEqual(hashlib.sha256(db_path.read_bytes()).hexdigest(), orig_sha)

                # Two back-to-back applies in the same second produce DISTINCT non-colliding backups!
                applied1 = run_migration(cfg, apply=True)
                applied2 = run_migration(cfg, apply=True)
                bp1 = Path(applied1["backup"]["backupPath"])
                bp2 = Path(applied2["backup"]["backupPath"])
                self.assertNotEqual(bp1, bp2)
                self.assertTrue(bp1.exists() and bp2.exists())
                # Generated rollback command preserves both --config and --db!
                self.assertIn("--config", applied1["rollbackCommand"])
                self.assertIn("--db", applied1["rollbackCommand"])

                # P1-01: Missing manifest MUST fail rollback!
                orphan_bak = root / "no_manifest.db"
                orphan_bak.write_bytes(bp1.read_bytes())
                with self.assertRaises(ValueError):
                    rollback_migration(db_path, orphan_bak)

                # P1-01: Target mismatch (restoring DB A's backup into DB B) MUST fail without force_target!
                with self.assertRaises(ValueError):
                    rollback_migration(other_db, bp1)

                # P1-02: Active writer holding a transaction on live DB MUST block rollback safely!
                active_con = sqlite3.connect(str(db_path), isolation_level=None)
                try:
                    active_con.execute("BEGIN IMMEDIATE")
                    with self.assertRaises(RuntimeError):
                        rollback_migration(db_path, bp1)
                finally:
                    active_con.execute("ROLLBACK")
                    active_con.close()

                # Valid rollback restores exact 2-row pre-migration state via exclusive SQLite backup!
                rb = rollback_migration(db_path, bp1)
                self.assertTrue(rb["ok"])
                self.assertTrue(rb["checksumVerified"])
                self.assertEqual(rb["summary"]["totalEvents"], 2)
                self.assertAlmostEqual(rb["summary"]["totalCostUsd"], 4.50, places=4)


class TestPass3AdversarialHardening(unittest.TestCase):
    """Adversarial regression suite covering every Pass 3 P0-P3 defect."""

    def test_p0_p1_migration_ntfs_ads_uri_hash_wal_sidecar_toctou_and_incomplete_reindex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # P0-A: Nonexistent DB + NTFS default data-stream alias MUST fail preflight BEFORE creating DB!
            new_db = root / "fresh.db"
            cfg_fresh = OpenBillConfig(
                node_id="pc", node_name="PC", node_role="pc",
                wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False,
                cache_db_path=str(new_db),
            )
            with self.assertRaises(ValueError):
                run_migration(cfg_fresh, apply=True, report_path=str(new_db) + "::$DATA")
            self.assertFalse(new_db.exists())

            # P1-C: Filename containing `#` MUST work cleanly in backup, integrity check, summary, and rollback!
            hash_db = root / "usage#archive.db"
            st_db = UsageStore(hash_db)
            try:
                st_db.replace_file_events(
                    "claude", "f.jsonl", 1, 10, 1_798_000_000_000,
                    [UsageEvent("e1", "claude", "anthropic", "claude-opus-5-6", "p", "P", "", "s1", 1_798_000_000_000, 100, 0, 0, 10, 0, 0.01, "estimated", "plan", "f.jsonl")],
                )
            finally:
                st_db.close()

            bak_hash = root / "backups" / "backup#1.db"
            manifest = backup_sqlite_db(hash_db, bak_hash)
            self.assertTrue(Path(manifest["backupPath"]).exists())
            ok, msg = check_sqlite_integrity(bak_hash)
            self.assertTrue(ok, msg)
            self.assertEqual(summarize_db(bak_hash)["totalEvents"], 1)

            # P2-H: Atomic non-overwrite rejects existing backup destination cleanly!
            with self.assertRaises(FileExistsError):
                backup_sqlite_db(hash_db, bak_hash)

            # P1-A: Unverified WAL sidecar next to backup MUST refuse rollback!
            wal_sidecar = Path(str(bak_hash) + "-wal")
            wal_sidecar.write_bytes(b"unverified wal bytes")
            try:
                with self.assertRaises(RuntimeError):
                    rollback_migration(hash_db, bak_hash)
            finally:
                wal_sidecar.unlink()

            # P1-A: Source backup modified AFTER staging/during safety copy CANNOT contaminate restored DB!
            # Mutate target to 2 rows first
            st_db2 = UsageStore(hash_db)
            try:
                st_db2.replace_file_events(
                    "claude", "f2.jsonl", 2, 20, 1_798_000_001_000,
                    [UsageEvent("e2", "claude", "anthropic", "claude-opus-5-6", "p", "P", "", "s2", 1_798_000_001_000, 200, 0, 0, 20, 0, 0.02, "estimated", "plan", "f2.jsonl")],
                )
            finally:
                st_db2.close()

            from openbill import migrate as mig_mod
            orig_backup_open = mig_mod._backup_from_open_conn
            tampered_bak = False

            def tamper_backup_during_safety(src_con, src_path, bp):
                nonlocal tampered_bak
                res = orig_backup_open(src_con, src_path, bp)
                # Mutate `bak_hash` on disk AFTER `_stage_verified_backup_copy` has already verified its isolated copy!
                if not tampered_bak:
                    tampered_bak = True
                    c = sqlite3.connect(str(bak_hash))
                    c.execute("DELETE FROM usage_events")
                    c.commit()
                    c.close()
                return res

            with mock.patch.object(mig_mod, "_backup_from_open_conn", side_effect=tamper_backup_during_safety):
                rb = rollback_migration(hash_db, bak_hash)
            self.assertTrue(rb["ok"])
            self.assertTrue(tampered_bak)
            # Restored DB MUST still have the verified 1 row (NOT 0 rows from post-check tampering)!
            self.assertEqual(rb["summary"]["totalEvents"], 1)
            # Pre-rollback safety copy MUST contain the 2 rows captured under EXCLUSIVE lock!
            self.assertEqual(summarize_db(Path(rb["preRollbackBackup"]))["totalEvents"], 2)

            # P2-G: Incomplete reindex MUST NOT mark schema_meta.pricing_version as complete!
            cfg_inc = OpenBillConfig(
                node_id="pc", node_name="PC", node_role="pc",
                wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False,
                cache_db_path=str(hash_db),
            )
            with mock.patch("openbill.migrate.sync_all_agents", return_value={"elapsedMs": 1.0, "scanComplete": False}):
                inc_rep = run_migration(cfg_inc, apply=True)
            self.assertFalse(inc_rep["complete"])
            st_check = UsageStore(hash_db)
            try:
                self.assertTrue((st_check.get_meta("pricing_version") or "").startswith("incomplete:"))
            finally:
                st_check.close()

    def test_p1_staged_replay_same_ms_legacy_and_malformed_protocol(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = UsageStore(Path(td) / "hub.db")

            def ev(eid: str) -> dict:
                return {
                    "event_id": eid, "agent": "claude", "provider": "anthropic", "model": "claude-opus-5-6",
                    "project_key": "p", "project_name": "P", "session_id": "s1", "ts_ms": 1_798_000_000_000,
                    "input_tokens": 100, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 10,
                    "reasoning_tokens": 0, "cost_usd": 0.001, "cost_source": "estimated", "billing_mode": "plan",
                }

            try:
                # 1. Committed batch replay MUST be rejected and NEVER overwrite newer batch B!
                store.ingest_pushed_batch_detailed(
                    node_id="pc", node_name="PC", node_role="pc", pushed_ms=100,
                    events=[ev("a")], replace_batch_id="batch-A", commit_batch=True, expected_rows=1,
                )
                store.ingest_pushed_batch_detailed(
                    node_id="pc", node_name="PC", node_role="pc", pushed_ms=101,
                    events=[ev("b")], replace_batch_id="batch-B", commit_batch=True, expected_rows=1,
                )
                with self.assertRaisesRegex(ValueError, "replace_batch_already_committed"):
                    store.ingest_pushed_batch_detailed(
                        node_id="pc", node_name="PC", node_role="pc", pushed_ms=102,
                        events=[ev("a")], replace_batch_id="batch-A", commit_batch=True, expected_rows=1,
                    )
                self.assertEqual([e["event_id"] for e in store.query_pushed_events(node_id="pc")], ["b"])

                # 2. Same-millisecond staged batch vs legacy replaceAll: delayed staged commit MUST fail!
                store.ingest_pushed_batch_detailed(
                    node_id="pc2", node_name="PC2", node_role="pc", pushed_ms=100,
                    events=[ev("old")], replace_batch_id="staged-A", commit_batch=False,
                )
                store.ingest_pushed_batch_detailed(
                    node_id="pc2", node_name="PC2", node_role="pc", pushed_ms=100,
                    events=[ev("new")], replace_all=True,
                )
                with self.assertRaisesRegex(ValueError, "stale_replace_batch_superseded"):
                    store.ingest_pushed_batch_detailed(
                        node_id="pc2", node_name="PC2", node_role="pc", pushed_ms=100,
                        events=[], replace_batch_id="staged-A", commit_batch=True, expected_rows=1,
                    )
                self.assertEqual([e["event_id"] for e in store.query_pushed_events(node_id="pc2")], ["new"])

                # 3. Malformed protocol: commitBatch=True / expectedRows without replaceBatchId MUST fail!
                with self.assertRaisesRegex(ValueError, "staged_commit_requires_replace_batch_id"):
                    store.ingest_pushed_batch_detailed(
                        node_id="pc2", node_name="PC2", node_role="pc", pushed_ms=200,
                        events=[], replace_all=True, commit_batch=True, expected_rows=123,
                    )
                self.assertEqual([e["event_id"] for e in store.query_pushed_events(node_id="pc2")], ["new"])
            finally:
                store.close()

    def test_p1_zero_ts_reconcile_historical_insert_billing_change_and_strict_ack(self) -> None:
        # P1-G: Strict ack validation rejects missing/malformed responses
        for bad_ack, staged, exp in (
            ({}, True, 1),
            ({"ok": True, "ingested": 1}, True, 1),
            ({"ok": 0, "nodeId": "pc", "ingested": 1, "rejected": -1, "committed": "false", "committedRows": 1.9}, True, 1),
            ({"ok": True, "nodeId": "wrong-node", "ingested": 1, "rejected": 0}, False, None),
            ({"ok": True, "nodeId": "pc", "ingested": 1, "rejected": False}, False, None),
        ):
            with self.assertRaises(RuntimeError, msg=f"Should reject ack={bad_ack!r}"):
                _verify_ingest_ack(bad_ack, expected_node_id="pc", is_staged_commit=staged, expected_rows=exp)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pc_cfg = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", live_probes_enabled=False, wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(root / "pc.db"))
            pc_store = UsageStore(pc_cfg.cache_db_path)
            hub_store = UsageStore(root / "hub.db")
            quotas = QuotaManager(pc_store, pc_cfg)

            def fake_post(_u, _t, body, timeout=20.0):
                kw: dict[str, Any] = {}
                if "replaceBatchId" in body:
                    kw["replace_batch_id"] = body["replaceBatchId"]
                if "commitBatch" in body:
                    kw["commit_batch"] = body["commitBatch"]
                if "expectedRows" in body and body["expectedRows"] is not None:
                    kw["expected_rows"] = body["expectedRows"]
                return {
                    "ok": True,
                    "nodeId": body["nodeId"],
                    **hub_store.ingest_pushed_batch_detailed(
                        node_id=body["nodeId"], node_name=body["nodeName"], node_role=body["nodeRole"],
                        pushed_ms=int(time.time() * 1000), events=body["events"],
                        replace_all=body.get("replaceAll", False),
                        **kw,
                    ),
                }

            try:
                # P1-E: Zero-timestamp events MUST still trigger equal-count reconciliation!
                for idx, eid in enumerate(("A", "B", "C"), 1):
                    pc_store.replace_file_events(
                        "claude", "f.jsonl", idx, 10, idx * 1000,
                        [UsageEvent(eid, "claude", "anthropic", "claude-opus-5-6", "p", "P", "", "s1", 0, 100, 0, 0, 10, 0, 0.01, "estimated", "plan", "f.jsonl")],
                    )
                    with (
                        mock.patch("openbill.pusher.post_ingest_payload", side_effect=fake_post),
                        mock.patch("openbill.pusher.sync_all_agents", return_value={"elapsedMs": 0.1, "scanComplete": True}),
                    ):
                        res = push_once(pc_store, pc_cfg, quotas, target_url="http://hub", token="t", live_quotas=False)
                    if idx > 1:
                        self.assertTrue(res["replaceAll"])
                    self.assertEqual([e["event_id"] for e in hub_store.query_pushed_events(node_id="pc")], [eid])

                # P1-F: Late historical insertion + billing-mode-only change MUST trigger reconcile to Hub!
                pc_store.replace_file_events(
                    "claude", "f.jsonl", 10, 100, 10_000,
                    [UsageEvent("recent", "claude", "anthropic", "claude-opus-5-6", "p", "P", "", "s1", 2_000_000, 100, 0, 0, 10, 0, 0.01, "estimated", "api", "f.jsonl")],
                )
                with (
                    mock.patch("openbill.pusher.post_ingest_payload", side_effect=fake_post),
                    mock.patch("openbill.pusher.sync_all_agents", return_value={"elapsedMs": 0.1, "scanComplete": True}),
                ):
                    push_once(pc_store, pc_cfg, quotas, target_url="http://hub", token="t", live_quotas=False)

                # Insert an older historical event at ts_ms = 10_000
                pc_store.replace_file_events(
                    "claude", "hist.jsonl", 11, 100, 11_000,
                    [UsageEvent("hist-old", "claude", "anthropic", "claude-opus-5-6", "p", "P", "", "s0", 10_000, 100, 0, 0, 10, 0, 0.01, "estimated", "api", "hist.jsonl")],
                )
                with (
                    mock.patch("openbill.pusher.post_ingest_payload", side_effect=fake_post),
                    mock.patch("openbill.pusher.sync_all_agents", return_value={"elapsedMs": 0.1, "scanComplete": True}),
                ):
                    r_hist = push_once(pc_store, pc_cfg, quotas, target_url="http://hub", token="t", live_quotas=False)
                self.assertTrue(r_hist["replaceAll"])
                self.assertEqual({e["event_id"] for e in hub_store.query_pushed_events(node_id="pc")}, {"recent", "hist-old"})

                # Flip ONLY billing_mode from api -> plan on `hist-old` (same tokens, same cost!)
                pc_store.replace_file_events(
                    "claude", "hist.jsonl", 12, 100, 12_000,
                    [UsageEvent("hist-old", "claude", "anthropic", "claude-opus-5-6", "p", "P", "", "s0", 10_000, 100, 0, 0, 10, 0, 0.01, "estimated", "plan", "hist.jsonl")],
                )
                with (
                    mock.patch("openbill.pusher.post_ingest_payload", side_effect=fake_post),
                    mock.patch("openbill.pusher.sync_all_agents", return_value={"elapsedMs": 0.1, "scanComplete": True}),
                ):
                    r_bm = push_once(pc_store, pc_cfg, quotas, target_url="http://hub", token="t", live_quotas=False)
                self.assertTrue(r_bm["replaceAll"])
                hub_by_id = {e["event_id"]: e for e in hub_store.query_pushed_events(node_id="pc")}
                self.assertEqual(hub_by_id["hist-old"]["billing_mode"], "plan")
            finally:
                quotas.close()
                hub_store.close()
                pc_store.close()

    def test_p1_agy_scandir_denied_4sibling_divergence_long_prompt_and_dirty_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"

            def write_tr(conv: str, lines: list[dict]) -> Path:
                p = brain / conv / ".system_generated" / "logs" / "transcript.jsonl"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
                return p

            s0 = {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-26T10:00:00Z", "content": "Root prompt"}
            s1 = {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-26T10:00:05Z", "model": "gemini-4-neon-high", "input_tokens": 1000, "output_tokens": 100, "content": "Initial"}
            p_a = {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-26T10:01:00Z", "content": "Prompt A"}
            p_b = {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-26T10:01:00Z", "content": "Prompt B"}
            done = {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-26T10:02:00Z", "model": "gemini-4-neon-high", "input_tokens": 2000, "output_tokens": 50, "content": "Done"}

            # P1-I (4-sibling divergence): A/C share Prompt A -> Done; B/D share Prompt B -> Done -> MUST yield 3 canonical events!
            write_tr("conv-a", [s0, s1, p_a, done])
            write_tr("conv-b", [s0, s1, p_b, done])
            write_tr("conv-c", [s0, s1, p_a, done])
            write_tr("conv-d", [s0, s1, p_b, done])

            cfg = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(root / "agy.db"))
            store = UsageStore(cfg.cache_db_path)
            try:
                with mock.patch("openbill.parsers.antigravity.antigravity_brain_dirs", return_value=[brain]):
                    res = sync_antigravity(store, cfg)
                self.assertTrue(res["scanComplete"])
                evts = store.query_events()
                self.assertEqual(len(evts), 3)

                # P1-H: os.scandir raising PermissionError MUST preserve all 3 cached events and set scanComplete=False!
                with (
                    mock.patch("openbill.parsers.antigravity.antigravity_brain_dirs", return_value=[brain]),
                    mock.patch("openbill.parsers.base.os.scandir", side_effect=PermissionError("access denied")),
                ):
                    denied = sync_antigravity(store, cfg)
                self.assertFalse(denied["scanComplete"])
                self.assertEqual(len(store.query_events()), 3)

                # P1-H (legacy WSL): os.scandir PermissionError MUST preserve legacy WSL pushed rows!
                store.ingest_pushed_batch(
                    node_id="wsl-debian", node_name="WSL (Debian)", node_role="wsl", pushed_ms=1797760800000,
                    events=[{
                        "event_id": "wsl-debian:agy:legacy:1:0", "agent": "agy", "provider": "google", "model": "gemini-helium-medium",
                        "project_key": "p", "project_name": "P", "session_id": "legacy", "ts_ms": 1797760800000,
                        "input_tokens": 500, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 50,
                        "reasoning_tokens": 0, "cost_usd": 0.001, "cost_source": "estimated", "billing_mode": "plan",
                    }],
                )
                cfg_wsl = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", wsl_enabled=True, wsl_distros=["Debian"], cache_db_path=str(root / "agy.db"))
                with (
                    mock.patch("openbill.wsl.platform.system", return_value="Windows"),
                    mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
                    mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [brain])),
                    mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=(None, [])),
                    mock.patch("openbill.parsers.base.os.scandir", side_effect=PermissionError("access denied")),
                ):
                    wsl_res = sync_wsl_nodes(store, cfg_wsl, live_quotas=False)
                self.assertFalse(wsl_res[0]["scanComplete"])
                self.assertEqual(len(store.query_pushed_events(node_id="wsl-debian")), 1)
            finally:
                store.close()

            # P1-I (long >2048-char prompt divergence) + P1-J (dirty sibling failing initial lineage discovery)
            brain2 = root / "brain2"

            def write_tr2(conv: str, lines: list[dict]) -> Path:
                p = brain2 / conv / ".system_generated" / "logs" / "transcript.jsonl"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
                return p

            long_prefix = "X" * 2500
            lp_a = {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-26T10:01:00Z", "content": long_prefix + "A"}
            lp_b = {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-26T10:01:00Z", "content": long_prefix + "B"}
            tr1 = write_tr2("long-a", [s0, s1, lp_a, done])
            tr2 = write_tr2("long-b", [s0, s1, lp_b, done])

            store2 = UsageStore(root / "agy2.db")
            cfg2 = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(root / "agy2.db"))
            try:
                with mock.patch("openbill.parsers.antigravity.antigravity_brain_dirs", return_value=[brain2]):
                    sync_antigravity(store2, cfg2)
                # Long prompt difference past char 2048 MUST keep post-fork steps distinct -> 3 canonical events!
                self.assertEqual(len(store2.query_events()), 3)

                # Now touch BOTH siblings (making both dirty), and fail `read_transcript_lineage_key` on tr2!
                tr1.write_text(tr1.read_text(encoding="utf-8") + "\n", encoding="utf-8")
                tr2.write_text(tr2.read_text(encoding="utf-8") + "\n", encoding="utf-8")
                from openbill.parsers import antigravity as agy_mod
                orig_lkey = agy_mod.read_transcript_lineage_key

                def fail_tr2_lkey(path: Path, *args, **kwargs):
                    if path == tr2:
                        raise PermissionError("locked during discovery")
                    return orig_lkey(path, *args, **kwargs)

                with (
                    mock.patch("openbill.parsers.antigravity.antigravity_brain_dirs", return_value=[brain2]),
                    mock.patch.object(agy_mod, "read_transcript_lineage_key", side_effect=fail_tr2_lkey),
                ):
                    r_disc = sync_antigravity(store2, cfg2)
                self.assertFalse(r_disc["scanComplete"])
                self.assertEqual(r_disc["files_updated"], 0)
                # Shared ancestor MUST NOT split into 4 events!
                self.assertEqual(len(store2.query_events()), 3)
            finally:
                store2.close()

    def test_p1_k_p2_d_opencode_openrouter_billing_and_mixed_ui_chart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fixed_now = int(datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            oc_db = root / "opencode#live.db"
            con = sqlite3.connect(str(oc_db))
            con.executescript("""
                CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT);
                CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, time_created INTEGER);
                CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
            """)
            con.execute("INSERT INTO project VALUES ('p1', 'D:/Demo', 'Demo')")
            con.execute("INSERT INTO session VALUES ('s1', 'p1', 'D:/Demo', ?)", (fixed_now - 10_000,))
            # P1-K: OpenRouter unknown model with no cost -> MUST be billing_mode='api', cost_usd=None!
            con.execute(
                "INSERT INTO message VALUES ('m1', 's1', ?, ?)",
                (
                    fixed_now - 5_000,
                    json.dumps({
                        "providerID": "openrouter",
                        "modelID": "unknown-billed-model",
                        "cost": 0,
                        "time": {"created": fixed_now - 5_000},
                        "tokens": {"input": 100, "output": 20, "reasoning": 0, "total": 120, "cache": {"read": 0, "write": 0}},
                    }),
                ),
            )
            # Also P3-B: reasoning=0 with mismatched total=999 -> MUST emit opencode_total_mismatch!
            con.execute(
                "INSERT INTO message VALUES ('m2', 's1', ?, ?)",
                (
                    fixed_now - 4_000,
                    json.dumps({
                        "providerID": "custom-unlisted-gateway",
                        "modelID": "mystery-model",
                        "time": {"created": fixed_now - 4_000},
                        "tokens": {"input": 2, "output": 3, "reasoning": 0, "total": 100, "cache": {"read": 0, "write": 0}},
                    }),
                ),
            )
            con.commit()
            con.close()

            parsed = parse_opencode_db(oc_db)
            by_id = {e.event_id: e for e in parsed}
            self.assertEqual(by_id["opencode:m1"].billing_mode, "api")
            self.assertIsNone(by_id["opencode:m1"].cost_usd)
            self.assertEqual(by_id["opencode:m2"].billing_mode, "unknown")
            self.assertIn("opencode_total_mismatch", by_id["opencode:m2"].data_quality_flags)
            self.assertIn("billing_unknown", by_id["opencode:m2"].data_quality_flags)

            cfg = OpenBillConfig(
                node_id="pc", node_name="PC", node_role="pc", live_probes_enabled=False,
                wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(root / "cache.db"),
            )
            cfg.budget.daily_usd = 5.0
            store = UsageStore(cfg.cache_db_path)
            quotas = QuotaManager(store, cfg)
            hub = HubAggregator(store, cfg, quotas)
            hub._last_local_sync_ms = fixed_now
            try:
                store.replace_file_events("opencode", str(oc_db), 1, 100, fixed_now, [by_id["opencode:m1"]])
                with mock.patch("openbill.aggregator.time.time", return_value=fixed_now / 1000.0):
                    dash = hub.build_dashboard(node_filter="all", rng="24h", tz_offset_min=0)
                    q_pay = quotas.get_quotas(live_override=False)
                self.assertEqual(dash["budget"]["daily"]["state"], "unknown")
                self.assertIsNone(dash["budget"]["daily"]["spentUsd"])
                self.assertFalse(dash["budget"]["daily"]["coverageComplete"])
                self.assertEqual(dash["budget"]["daily"]["billedTurns"], 1)
                self.assertEqual(dash["budget"]["daily"]["unpricedTurns"], 1)
                oc_card = next(p for p in q_pay["providers"] if p["agent"] == "opencode")
                self.assertEqual(oc_card["windowStats"]["last30dBilledTurns"], 1)
                self.assertEqual(oc_card["windowStats"]["last30dBilledUnpricedTurns"], 1)

                # P2-D: Mixed group (1 priced plan turn + 1 unpriced API turn) exposes billedTurns/billedUnpricedTurns!
                store.replace_file_events(
                    "claude", "c.jsonl", 1, 10, fixed_now,
                    [UsageEvent("c1", "claude", "anthropic", "claude-opus-5-6", "demo", "Demo", "", "s1", fixed_now - 2_000, 1000, 0, 0, 100, 0, 0.01, "estimated", "plan", "c.jsonl")],
                )
                with mock.patch("openbill.aggregator.time.time", return_value=fixed_now / 1000.0):
                    dash2 = hub.build_dashboard(node_filter="all", rng="24h", group_by="project", tz_offset_min=0)
                demo_grp = next(g for g in dash2["groups"] if g["key"] == "demo")
                self.assertEqual(demo_grp["billedTurns"], 1)
                self.assertEqual(demo_grp["billedUnpricedTurns"], 1)
                self.assertEqual(demo_grp["planTurns"], 1)
                self.assertEqual(demo_grp["planUnpricedTurns"], 0)

                # Verify web/app.js mixed-group & mixed-chart unpriced formatting directly in Node.js (P2-D)
                app_js = Path(__file__).resolve().parent.parent / "web" / "app.js"
                js_probe = (
                    "const fs = require('fs');\n"
                    f"const src = fs.readFileSync({json.dumps(str(app_js))}, 'utf8');\n"
                    "function extract(name) {\n"
                    "  const idx = src.indexOf('function ' + name + '(');\n"
                    "  if (idx < 0) throw new Error('missing ' + name);\n"
                    "  let depth = 0, i = src.indexOf('{', idx);\n"
                    "  for (; i < src.length; i++) {\n"
                    "    if (src[i] === '{') depth++;\n"
                    "    else if (src[i] === '}') { depth--; if (depth === 0) return src.slice(idx, i + 1); }\n"
                    "  }\n"
                    "  throw new Error('unterminated ' + name);\n"
                    "}\n"
                    "const code = [\n"
                    "  'function finiteNum(v, f = 0) { const n = Number(v); return Number.isFinite(n) ? n : f; }',\n"
                    "  'function fmtUsd(v) { return \"$\" + finiteNum(v).toFixed(2); }',\n"
                    "  extract('isFullyUnpriced'),\n"
                    "  extract('fmtGroupApiCost'),\n"
                    "  extract('fmtGroupPlanCost'),\n"
                    "  'module.exports = { fmtGroupApiCost, fmtGroupPlanCost };'\n"
                    "].join('\\n');\n"
                    "const m = { exports: {} };\n"
                    "new Function('module', code)(m);\n"
                    "const mixed = { turns: 2, pricedTurns: 1, unpricedTurns: 1, billedTurns: 1, billedUnpricedTurns: 1, billedCostUsd: 0, planTurns: 1, planUnpricedTurns: 0, planEquivalentUsd: 0.05 };\n"
                    "const apiOut = m.exports.fmtGroupApiCost(mixed);\n"
                    "const planOut = m.exports.fmtGroupPlanCost(mixed);\n"
                    "if (apiOut !== 'Unpriced') throw new Error('expected Unpriced API cost, got ' + apiOut);\n"
                    "if (planOut !== '$0.05') throw new Error('expected $0.05 plan cost, got ' + planOut);\n"
                    "const unkOnly = { turns: 1, pricedTurns: 0, unpricedTurns: 1, billedTurns: 0, billedUnpricedTurns: 0, unknownBillingTurns: 1, billedCostUsd: 0 };\n"
                    "if (m.exports.fmtGroupApiCost(unkOnly) !== 'Unpriced') throw new Error('expected Unpriced for unknown-only billing');\n"
                    "const apiPlusUnk = { turns: 2, pricedTurns: 1, unpricedTurns: 1, billedTurns: 1, billedUnpricedTurns: 0, unknownBillingTurns: 1, billedCostUsd: 1.0 };\n"
                    "if (m.exports.fmtGroupApiCost(apiPlusUnk) !== '$1.00*') throw new Error('expected $1.00* for api+unknown billing');\n"
                    "if (!src.includes('if (unp > 0 && priced === 0) return \"Unpriced\"')) throw new Error('missing priced-aware chart unpriced formatting');\n"
                    "console.log('UI_UNPRICED_OK');\n"
                )
                node_res = subprocess.run(["node", "-e", js_probe], capture_output=True, text=True, check=False)
                self.assertEqual(node_res.returncode, 0, node_res.stderr or node_res.stdout)
                self.assertIn("UI_UNPRICED_OK", node_res.stdout)
            finally:
                quotas.close()
                store.close()

    def test_p2_p3_truncated_jsonl_cross_project_orphan_codex_speed_overflow_and_ttl_partial(self) -> None:
        # P2-F: Local timestamp/int parsers never throw OverflowError
        self.assertEqual(parse_timestamp_ms_info(10**400), (None, False))
        self.assertEqual(parse_timestamp_ms_info(float("inf")), (None, False))
        self.assertEqual(parse_timestamp_ms_info("9" * 50), (None, False))
        self.assertEqual(safe_int(10**400), 0)
        self.assertEqual(safe_int(float("nan")), 0)
        self.assertEqual(safe_int(float("inf")), 0)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # P2-E: Aggregate overflow ceiling rejects oversized individual token/cost values!
            hub = UsageStore(root / "hub.db")
            try:
                res_big = hub.ingest_pushed_batch_detailed(
                    node_id="pc", node_name="PC", node_role="pc", pushed_ms=1000,
                    events=[
                        {"event_id": "big-tok", "agent": "claude", "ts_ms": 1000, "input_tokens": 10**15, "output_tokens": 1},
                        {"event_id": "big-cost", "agent": "claude", "ts_ms": 1000, "input_tokens": 10, "output_tokens": 1, "cost_usd": 1e308},
                    ],
                )
                self.assertEqual(res_big["rejected"], 2)
                self.assertEqual(res_big["ingested"], 0)
            finally:
                hub.close()

            # P2-A + P3-A: Truncated Claude JSONL preserves cached events; partial TTL emits cache_write_ttl_partial!
            c_dir = root / "claude" / "projects" / "Demo"
            c_dir.mkdir(parents=True)
            c_file = c_dir / "s1.jsonl"
            valid_msg = {
                "cwd": "D:/Demo",
                "timestamp": "2026-12-24T10:00:00Z",
                "message": {
                    "id": "msg_partial_ttl",
                    "model": "claude-opus-5-6",
                    "usage": {
                        "input_tokens": 10,
                        "cache_creation_input_tokens": 100,
                        "cache_creation": {"ephemeral_5m_input_tokens": 50, "ephemeral_1h_input_tokens": 0},
                        "output_tokens": 10,
                    },
                },
            }
            c_file.write_text(json.dumps(valid_msg) + "\n", encoding="utf-8")
            parsed_c = parse_claude_file(c_file)
            self.assertEqual(len(parsed_c), 1)
            self.assertIn("cache_write_ttl_partial", parsed_c[0].data_quality_flags)

            st_c = UsageStore(root / "c.db")
            cfg_c = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", cache_db_path=str(root / "c.db"))
            try:
                with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(root / "claude")}):
                    r1 = sync_claude(st_c, cfg_c)
                    self.assertTrue(r1["scanComplete"])
                    self.assertEqual(len(st_c.query_events()), 1)

                    # Replace file with truncated partial JSON record (no trailing newline / invalid JSON)
                    c_file.write_text('{"type":"assistant","message":{"id":"msg_partial_ttl"', encoding="utf-8")
                    r2 = sync_claude(st_c, cfg_c)
                    self.assertFalse(r2["scanComplete"])
                    self.assertEqual(len(st_c.query_events()), 1)  # Cached event PRESERVED!
            finally:
                st_c.close()

            # P2-C + P2-06: Codex session_meta.speed='fast' doubles cost, same-session meta resets speed while
            # preserving cumulative deltas, and distinct session_meta.id resets cumulative counters cleanly!
            cx_file = root / "codex.jsonl"
            cx_lines = [
                {"type": "session_meta", "payload": {"id": "sess-1", "cwd": "D:/Demo", "speed": "fast"}},
                {"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}},
                {"type": "event_msg", "timestamp": "2026-12-26T10:00:00Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 100, "reasoning_output_tokens": 0, "total_tokens": 1100}}}},
                {"type": "session_meta", "payload": {"id": "sess-1", "cwd": "D:/Demo"}},
                {"type": "event_msg", "timestamp": "2026-12-26T10:01:00Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 2000, "cached_input_tokens": 0, "output_tokens": 200, "reasoning_output_tokens": 0, "total_tokens": 2200}}}},
                {"type": "session_meta", "payload": {"id": "sess-2", "cwd": "D:/Demo"}},
                {"type": "event_msg", "timestamp": "2026-12-26T10:02:00Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 2000, "cached_input_tokens": 0, "output_tokens": 200, "reasoning_output_tokens": 0, "total_tokens": 2200}}}},
            ]
            cx_file.write_text("\n".join(json.dumps(x) for x in cx_lines) + "\n", encoding="utf-8")
            cx_evts, _ = parse_codex_file(cx_file)
            self.assertEqual(len(cx_evts), 3)
            # Fast turn = 2x ($0.024), same-session reset = 1x ($0.012), new sess-2 with identical 2000/200 total = $0.024!
            self.assertAlmostEqual(cx_evts[0].cost_usd, 0.024, places=6)
            self.assertAlmostEqual(cx_evts[1].cost_usd, 0.012, places=6)
            self.assertAlmostEqual(cx_evts[2].cost_usd, 0.024, places=6)
            self.assertEqual(cx_evts[2].session_id, "sess-2")

            # P2-B: OpenCode unrelated project orphan with identical stats MUST NOT be suppressed!
            oc_cross = root / "oc_cross.db"
            con = sqlite3.connect(str(oc_cross))
            con.executescript("""
                CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT);
                CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, time_created INTEGER);
                CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
            """)
            con.execute("INSERT INTO project VALUES ('proj-a', 'D:/ProjA', 'ProjA')")
            con.execute("INSERT INTO project VALUES ('proj-b', 'D:/ProjB', 'ProjB')")
            con.execute("INSERT INTO session VALUES ('s-orig', 'proj-a', 'D:/ProjA', 1798000000000)")
            con.execute("INSERT INTO session VALUES ('s-orphan-fork', 'proj-b', 'D:/ProjB', 1798000090000)")
            msg_payload = json.dumps({
                "providerID": "openai",
                "modelID": "gpt-5.6-sol",
                "cost": 0,
                "time": {"created": 1798000001000},
                "tokens": {"input": 500, "output": 50, "reasoning": 0, "total": 550, "cache": {"read": 0, "write": 0}},
            })
            con.execute("INSERT INTO message VALUES ('m-orig', 's-orig', 1798000001000, ?)", (msg_payload,))
            con.execute("INSERT INTO message VALUES ('m-orph', 's-orphan-fork', 1798000091000, ?)", (msg_payload,))
            con.commit()
            con.close()
            cross_evts = parse_opencode_db(oc_cross)
            self.assertEqual(len(cross_evts), 2)

    def test_pass4_permanent_batch_tombstones_obs_count_reconcile_unicode_digits_and_stat_errors(self) -> None:
        # Unicode superscript digit ('\u00b2') has .isdigit()==True in Python; must not raise ValueError!
        self.assertEqual(parse_timestamp_ms_info("\u00b2"), (None, False))
        # Overflow/inf reported cost in estimate_cost_usd falls through safely without OverflowError
        c_inf, _ = estimate_cost_usd("claude-opus-5-6", 1000, 0, 0, 100, reported_cost_usd=1e308)
        self.assertIsNotNone(c_inf)
        self.assertLess(c_inf, 1.0)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hub = UsageStore(root / "hub.db")

            def ev(eid: str) -> dict:
                return {
                    "event_id": eid, "agent": "claude", "provider": "anthropic", "model": "claude-opus-5-6",
                    "project_key": "p", "project_name": "P", "session_id": "s1", "ts_ms": 1_798_000_000_000,
                    "input_tokens": 100, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 10,
                    "reasoning_tokens": 0, "cost_usd": 0.001, "cost_source": "estimated", "billing_mode": "plan",
                }

            try:
                # 1. Committed & superseded batch tombstones survive > 7 days and NEVER allow replay!
                hub.ingest_pushed_batch_detailed(
                    node_id="pc", node_name="PC", node_role="pc", pushed_ms=100,
                    events=[ev("x")], replace_batch_id="old-committed", commit_batch=True, expected_rows=1,
                )
                hub.ingest_pushed_batch_detailed(
                    node_id="pc", node_name="PC", node_role="pc", pushed_ms=200,
                    events=[ev("y")], replace_batch_id="newer-committed", commit_batch=True, expected_rows=1,
                )
                with self.assertRaisesRegex(ValueError, "replace_batch_already_committed"):
                    hub.ingest_pushed_batch_detailed(
                        node_id="pc", node_name="PC", node_role="pc", pushed_ms=100 + 8 * 86_400_000,
                        events=[ev("x")], replace_batch_id="old-committed", commit_batch=True, expected_rows=1,
                    )
                self.assertEqual([e["event_id"] for e in hub.query_pushed_events(node_id="pc")], ["y"])

                # 2. Changing ONLY observation_count on a historical event MUST bump reconcile_gen!
                ev_obj = UsageEvent("ev-obs", "claude", "anthropic", "claude-opus-5-6", "p", "P", "", "s1", 10_000, 100, 0, 0, 10, 0, 0.001, "estimated", "plan", "f1.jsonl")
                hub.replace_file_events("claude", "f1.jsonl", 1, 10, 1000, [ev_obj])
                gen1 = hub.get_reconcile_gen("local")
                ev_obj2 = UsageEvent("ev-obs", "claude", "anthropic", "claude-opus-5-6", "p", "P", "", "s2", 10_000, 100, 0, 0, 10, 0, 0.001, "estimated", "plan", "f2.jsonl")
                hub.replace_file_events("claude", "f2.jsonl", 2, 10, 2000, [ev_obj2])
                gen2 = hub.get_reconcile_gen("local")
                self.assertGreater(gen2, gen1)

                # 3. Provider billing_mode is strictly decoupled from cost_source=='free' (github-copilot stays plan!)
                oc_db = root / "oc_billing.db"
                con = sqlite3.connect(str(oc_db))
                con.executescript("""
                    CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT);
                    CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, time_created INTEGER);
                    CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
                """)
                con.execute("INSERT INTO project VALUES ('p1', 'D:/Demo', 'Demo')")
                con.execute("INSERT INTO session VALUES ('s1', 'p1', 'D:/Demo', 1798000000000)")
                con.execute(
                    "INSERT INTO message VALUES ('m-gh', 's1', 1798000001000, ?)",
                    (json.dumps({"providerID": "github-copilot", "modelID": "demo-free", "time": {"created": 1798000001000}, "tokens": {"input": 10, "output": 5, "total": 15}}),),
                )
                con.execute(
                    "INSERT INTO message VALUES ('m-cust', 's1', 1798000002000, ?)",
                    (json.dumps({"providerID": "custom-gw", "modelID": "demo-free", "cost": 1e308, "time": {"created": 1798000002000}, "tokens": {"input": 10, "output": 5, "total": 15}}),),
                )
                con.commit()
                con.close()
                oc_evts = {e.event_id: e for e in parse_opencode_db(oc_db)}
                self.assertEqual(oc_evts["opencode:m-gh"].billing_mode, "plan")
                self.assertEqual(oc_evts["opencode:m-cust"].billing_mode, "unknown")
                self.assertEqual(oc_evts["opencode:m-cust"].cost_usd, 0.0)

                # 4. PermissionError during os.stat on Antigravity brain root MUST NOT drop cached rows!
                hub.replace_file_events(
                    "agy", "cached_tr.jsonl", 1, 10, 1000,
                    [UsageEvent("agy:c1:1:0", "agy", "google", "gemini-4-neon-high", "p", "P", "", "c1", 1_798_000_000_000, 100, 0, 0, 10, 0, 0.001, "estimated", "plan", "cached_tr.jsonl")],
                )
                cfg_agy = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(root / "hub.db"))
                with (
                    mock.patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(root / "locked_brain")}),
                    mock.patch("openbill.parsers.base.os.stat", side_effect=PermissionError("denied")),
                    mock.patch("openbill.parsers.base.os.scandir", side_effect=PermissionError("denied")),
                ):
                    r_agy = sync_antigravity(hub, cfg_agy)
                self.assertFalse(r_agy["scanComplete"])
                self.assertEqual(len([e for e in hub.query_events() if e["agent"] == "agy"]), 1)
            finally:
                hub.close()

    def test_pass4b_all_p1_p2_p3_remediations(self) -> None:
        from openbill.parsers.base import safe_walk_suffix

        # P2-04: Overflowing custom rate or huge token estimate returns (None, "unpriced") cleanly
        self.assertEqual(
            estimate_cost_usd("custom", 2, 0, 0, 0, custom_pricing={"custom": {"input": 1e308}}),
            (None, "unpriced"),
        )
        self.assertEqual(estimate_cost_usd("gpt-6.3-astra", 10**400, 0, 0, 0), (None, "unpriced"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # P1-01 + P1-06: Server rejects explicit commitBatch:false / expectedRows:null without replaceBatchId,
            # AND rejects non-finite quota floats (1e309) before persistence!
            hub_cfg = OpenBillConfig(
                node_id="vps", node_name="VPS", node_role="vps", host="127.0.0.1", port=0,
                ingest_token="tok-p4b", live_probes_enabled=False, wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False,
                cache_db_path=str(root / "hub_srv.db"),
            )
            srv = create_server(hub_cfg, mode="hub", auto_sync=False)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                ev1 = {
                    "event_id": "keep-1", "agent": "claude", "provider": "anthropic", "model": "claude-opus-5-6",
                    "project_key": "p", "project_name": "P", "session_id": "s1", "ts_ms": 1_798_000_000_000,
                    "input_tokens": 100, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 10,
                    "reasoning_tokens": 0, "cost_usd": 0.001, "cost_source": "estimated", "billing_mode": "plan",
                }
                self.assertEqual(_http_req(f"{base_url}/api/v1/ingest", method="POST", token="tok-p4b", body={"nodeId": "pc", "events": [ev1]})[0], 200)
                # Explicit commitBatch:false or expectedRows:null without replaceBatchId MUST be 400 and keep live row!
                self.assertEqual(_http_req(f"{base_url}/api/v1/ingest", method="POST", token="tok-p4b", body={"nodeId": "pc", "replaceAll": True, "commitBatch": False, "events": []})[0], 400)
                self.assertEqual(_http_req(f"{base_url}/api/v1/ingest", method="POST", token="tok-p4b", body={"nodeId": "pc", "replaceAll": True, "expectedRows": None, "events": []})[0], 400)
                self.assertEqual([e["event_id"] for e in srv.store.query_pushed_events(node_id="pc")], ["keep-1"])

                # Non-finite 1e309 in quotas payload MUST be sanitized before persistence (never breaks /api/quotas!)
                raw_inf_req = urllib.request.Request(
                    f"{base_url}/api/v1/ingest",
                    data=b'{"nodeId":"pc","events":[],"quotas":{"providers":[{"agent":"claude","windowStats":{"last30dCostUsd":1e309}}]}}',
                    headers={"Content-Type": "application/json", "Authorization": "Bearer tok-p4b"},
                    method="POST",
                )
                with urllib.request.urlopen(raw_inf_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                stored_q = json.loads(srv.store.get_pushed_nodes()[0]["quotas_json"])
                self.assertIsNone(stored_q["providers"][0]["windowStats"]["last30dCostUsd"])
                # /api/quotas remains healthy and valid strict JSON!
                st_q, body_q = _http_req(f"{base_url}/api/quotas")
                self.assertEqual(st_q, 200)
                q_obj = json.loads(body_q)
                pc_card = next(p for p in q_obj["providers"] if p["nodeId"] == "pc" and p["agent"] == "claude")
                self.assertIsNone(pc_card["windowStats"]["last30dCostUsd"])
            finally:
                srv.shutdown()
                srv.server_close()
                srv.store.close()

            # P2-02: Expired batch tombstone persists across subsequent 2ms clock regression!
            st_exp = UsageStore(root / "exp.db")
            try:
                ev_b = {
                    "event_id": "e1", "agent": "claude", "provider": "anthropic", "model": "claude-opus-5-6",
                    "project_key": "p", "project_name": "P", "session_id": "s1", "ts_ms": 1000,
                    "input_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 5,
                    "reasoning_tokens": 0, "cost_usd": 0.001, "cost_source": "estimated", "billing_mode": "plan",
                }
                st_exp.ingest_pushed_batch_detailed(node_id="pc", node_name="PC", node_role="pc", pushed_ms=100, events=[ev_b], replace_batch_id="b-exp", commit_batch=False)
                with self.assertRaises(ValueError):
                    st_exp.ingest_pushed_batch_detailed(node_id="pc", node_name="PC", node_role="pc", pushed_ms=3_600_101, events=[], replace_batch_id="b-exp", commit_batch=True, expected_rows=1)
                # Clock steps back 2ms: MUST still be rejected because 'expired' tombstone was durably committed!
                with self.assertRaises(ValueError):
                    st_exp.ingest_pushed_batch_detailed(node_id="pc", node_name="PC", node_role="pc", pushed_ms=3_600_099, events=[], replace_batch_id="b-exp", commit_batch=True, expected_rows=1)
                self.assertEqual(st_exp.query_pushed_events(node_id="pc"), [])

                # P2-03 + P2-07: Legacy 2**62 token rows & unknown billing in summarize_db / data_fingerprint!
                with st_exp._tx():
                    st_exp._conn.execute(
                        "INSERT INTO usage_events (event_id, agent, provider, model, project_key, project_name, project_path, session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode, source_file) VALUES ('ov1','claude','anthropic','m','p','P','','s',1000,?,0,0,0,0,2.5,'estimated','unknown','f')",
                        (1 << 62,),
                    )
                    st_exp._conn.execute(
                        "INSERT INTO usage_events (event_id, agent, provider, model, project_key, project_name, project_path, session_id, ts_ms, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_source, billing_mode, source_file) VALUES ('ov2','claude','anthropic','m','p','P','','s',1001,?,0,0,0,0,0.0,'estimated','plan','f')",
                        (1 << 62,),
                    )
                self.assertIsInstance(st_exp.data_fingerprint(), int)
                summ = summarize_db(root / "exp.db")
                self.assertEqual(summ["planEquivalentUsd"], 0.0)
                self.assertAlmostEqual(summ["unknownBillingUsd"], 2.5, places=4)
            finally:
                st_exp.close()

            # P1-02: safe_walk_suffix detects DirEntry.is_dir() PermissionError!
            sub_root = root / "walk_root"
            (sub_root / "nested").mkdir(parents=True)

            class FakeEntry:
                name = "nested"
                path = str(sub_root / "nested")
                def is_dir(self, follow_symlinks=False):
                    raise PermissionError("denied")
                def is_file(self, follow_symlinks=True):
                    return False

            class FakeScandir:
                def __enter__(self):
                    return iter([FakeEntry()])
                def __exit__(self, *a):
                    return False

            with mock.patch("openbill.parsers.base.os.scandir", return_value=FakeScandir()):
                files, ok_walk = safe_walk_suffix(sub_root, ".jsonl")
            self.assertFalse(ok_walk)
            self.assertEqual(files, [])

            # P1-05: Newline-terminated malformed final record after valid JSON preserves cached Claude event!
            c_dir = root / "cl_p4b" / "projects" / "Demo"
            c_dir.mkdir(parents=True)
            cf = c_dir / "s.jsonl"
            cf.write_text(json.dumps({"cwd": "D:/Demo", "timestamp": "2026-12-26T10:00:00Z", "message": {"id": "m1", "model": "claude-opus-5-6", "usage": {"input_tokens": 100, "output_tokens": 10}}}) + "\n", encoding="utf-8")
            st_c = UsageStore(root / "cl_p4b.db")
            cfg_c = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", cache_db_path=str(root / "cl_p4b.db"))
            try:
                with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(root / "cl_p4b")}):
                    self.assertTrue(sync_claude(st_c, cfg_c)["scanComplete"])
                    self.assertEqual(len(st_c.query_events()), 1)
                    cf.write_text('{}\n{"usage":\n', encoding="utf-8")
                    r_bad = sync_claude(st_c, cfg_c)
                    self.assertFalse(r_bad["scanComplete"])
                    self.assertEqual(len(st_c.query_events()), 1)
            finally:
                st_c.close()

            # P2-05: Normalized OpenCode out_tok = output + reasoning stays <= 10**9 so Hub accepts it!
            oc_clamp = root / "oc_clamp.db"
            con = sqlite3.connect(str(oc_clamp))
            con.executescript("""
                CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT);
                CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, time_created INTEGER);
                CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
            """)
            con.execute("INSERT INTO project VALUES ('p1', 'D:/Demo', 'Demo')")
            con.execute("INSERT INTO session VALUES ('s1', 'p1', 'D:/Demo', 1798000000000)")
            con.execute(
                "INSERT INTO message VALUES ('m-big', 's1', 1798000001000, ?)",
                (json.dumps({"providerID": "openrouter", "modelID": "m", "time": {"created": 1798000001000}, "tokens": {"input": 10, "output": 10**9, "reasoning": 1}}),),
            )
            con.commit()
            con.close()
            clamped_evts = parse_opencode_db(oc_clamp)
            self.assertEqual(clamped_evts[0].output_tokens, 10**9)
            self.assertIn("token_count_clamped", clamped_evts[0].data_quality_flags)

            # P2-01 + P3-01: Failed WSL auto-discovery marks reindex incomplete when wsl_enabled=True,
            # while disabled WSL (wsl_enabled=False) does NOT block local reindex completion!
            st_wsl = UsageStore(root / "wsl_mig.db")
            try:
                st_wsl.ingest_pushed_batch(
                    node_id="wsl-debian", node_name="WSL (Debian)", node_role="wsl", pushed_ms=1000,
                    events=[{
                        "event_id": "wsl-stale-1", "agent": "agy", "provider": "google", "model": "gemini-helium-medium",
                        "project_key": "p", "project_name": "P", "session_id": "s1", "ts_ms": 1000,
                        "input_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 5,
                        "reasoning_tokens": 0, "cost_usd": 0.001, "cost_source": "estimated", "billing_mode": "plan",
                        "schema_version": 1, "pricing_version": "old",
                    }],
                )
            finally:
                st_wsl.close()
            cfg_wsl_on = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", wsl_enabled=True, wsl_distros=[], agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(root / "wsl_mig.db"))
            with (
                mock.patch("openbill.migrate.sync_all_agents", return_value={"elapsedMs": 1.0, "scanComplete": True}),
                mock.patch("openbill.wsl.platform.system", return_value="Windows"),
                mock.patch("openbill.wsl._run_wsl", side_effect=OSError("wsl unavailable")),
            ):
                rep_enum_fail = run_migration(cfg_wsl_on, apply=False)
            self.assertFalse(rep_enum_fail["complete"])
            self.assertFalse(rep_enum_fail["syncStats"]["wslReindexComplete"])

            cfg_wsl_off = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(root / "wsl_mig.db"))
            with mock.patch("openbill.migrate.sync_all_agents", return_value={"elapsedMs": 1.0, "scanComplete": True}):
                rep_wsl_off = run_migration(cfg_wsl_off, apply=False)
            self.assertTrue(rep_wsl_off["complete"])

            # Pass 5 + Delta final probe edge hardening:
            # 1) Direct storage calls (both detailed & wrapper) reject explicit None/empty staged args without deleting live rows
            st_p5 = UsageStore(root / "p5.db")
            try:
                st_p5.ingest_pushed_batch_detailed(node_id="pc", node_name="PC", node_role="pc", pushed_ms=10, events=[ev1])
                for fn in (st_p5.ingest_pushed_batch_detailed, st_p5.ingest_pushed_batch):
                    with self.assertRaisesRegex(ValueError, "invalid_replace_batch_id"):
                        fn(node_id="pc", node_name="PC", node_role="pc", pushed_ms=11, events=[], replace_all=True, replace_batch_id="")
                    with self.assertRaisesRegex(ValueError, "invalid_replace_batch_id"):
                        fn(node_id="pc", node_name="PC", node_role="pc", pushed_ms=11, events=[], replace_all=True, replace_batch_id=None)
                    with self.assertRaisesRegex(ValueError, "staged_commit_requires_replace_batch_id"):
                        fn(node_id="pc", node_name="PC", node_role="pc", pushed_ms=12, events=[], replace_all=True, commit_batch=False)
                    with self.assertRaisesRegex(ValueError, "staged_commit_requires_replace_batch_id"):
                        fn(node_id="pc", node_name="PC", node_role="pc", pushed_ms=12, events=[], replace_all=True, commit_batch=None)
                    with self.assertRaisesRegex(ValueError, "staged_commit_requires_replace_batch_id"):
                        fn(node_id="pc", node_name="PC", node_role="pc", pushed_ms=12, events=[], replace_all=True, expected_rows=None)
                self.assertEqual([e["event_id"] for e in st_p5.query_pushed_events(node_id="pc")], ["keep-1"])

                # 2) Antigravity containment PermissionError preserves cached profile transcript & sets scanComplete=False
                from openbill.parsers import antigravity as agy_mod
                prof_home = root / "agy_prof_x"
                prof_brain = prof_home / ".gemini" / "antigravity" / "brain"
                prof_t = prof_brain / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
                prof_t.parent.mkdir(parents=True)
                prof_t.write_text(
                    json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-26T10:00:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 50, "output_tokens": 10}) + "\n",
                    encoding="utf-8",
                )
                cfg_ag = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", cache_db_path=str(root / "p5.db"))
                r_ag_ok = agy_mod._sync_brain_dirs(st_p5, cfg_ag, "agy:x", [prof_brain], profile_home=prof_home)
                self.assertTrue(r_ag_ok["scanComplete"])
                self.assertEqual(len(st_p5.query_events(agent="agy:x")), 1)
                with mock.patch.object(agy_mod, "is_contained_checked", return_value="error"):
                    r_ag_err = agy_mod._sync_brain_dirs(st_p5, cfg_ag, "agy:x", [prof_brain], profile_home=prof_home)
                self.assertFalse(r_ag_err["scanComplete"])
                self.assertEqual(len(st_p5.query_events(agent="agy:x")), 1)

                # 3) Antigravity fork lineage reader rejects invalid UTF-8 bytes both with & without trailing newline
                for payload in (b"{}\n\xff", b"{}\n\xff\n"):
                    bad_fork = root / "bad_fork_transcript.jsonl"
                    bad_fork.write_bytes(payload)
                    with self.assertRaises(OSError):
                        agy_mod._read_ordered_step_sequence(bad_fork)

                # 2) Local quota_cache containing inf/nan is sanitized cleanly for strict JSON
                st_p5.upsert_quota_cache("claude", "ok", '{"fiveHour":{"available":true,"usedPercent":Infinity},"extra":[{"v":NaN}]}', 1000, None)
                qm_p5 = QuotaManager(st_p5, OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", live_probes_enabled=False, wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False, cache_db_path=str(root / "p5.db")))
                try:
                    q_out = qm_p5.get_quotas(live_override=False)
                    json.dumps(q_out, allow_nan=False)  # Must never raise ValueError!
                finally:
                    qm_p5.close()

                # 3) Invalid UTF-8 bytes in JSONL trailing record fail parse cleanly and preserve cached Claude event
                utf_dir = root / "cl_utf8" / "projects" / "Demo"
                utf_dir.mkdir(parents=True)
                uf = utf_dir / "s.jsonl"
                uf.write_text(json.dumps({"cwd": "D:/Demo", "timestamp": "2026-12-26T10:00:00Z", "message": {"id": "m-u1", "model": "claude-opus-5-6", "usage": {"input_tokens": 100, "output_tokens": 10}}}) + "\n", encoding="utf-8")
                cfg_u = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", cache_db_path=str(root / "p5.db"))
                with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(root / "cl_utf8")}):
                    self.assertTrue(sync_claude(st_p5, cfg_u)["scanComplete"])
                    self.assertEqual(len(st_p5.query_events(agent="claude")), 1)
                    uf.write_bytes(b'{}\n{"x":1\xff}\n')
                    self.assertFalse(sync_claude(st_p5, cfg_u)["scanComplete"])
                    self.assertEqual(len(st_p5.query_events(agent="claude")), 1)
            finally:
                st_p5.close()


if __name__ == "__main__":
    unittest.main()
