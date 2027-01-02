"""Unit tests for all 5 agent parsers, pricing, and project normalization."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from openbill.parsers.antigravity import parse_antigravity_transcript
from openbill.parsers.claude import parse_claude_file
from openbill.parsers.codex import parse_codex_file
from openbill.parsers.ohmypi import parse_omp_session_file, sync_omp_usage_history
from openbill.parsers.opencode import parse_opencode_db
from openbill.pricing import estimate_cost_usd
from openbill.project_norm import infer_project_from_paths, normalize_project
from openbill.storage import UsageStore


class TestParsersAndNormalization(unittest.TestCase):
    def test_project_normalization_merges_space_and_hyphen_variants(self) -> None:
        k1, n1 = normalize_project(r"D:\My Files\Personal Project\RINGKAS 2.0")
        k2, _ = normalize_project(None, fallback_label="D--My-Files-Personal-Project-RINGKAS-2.0")
        self.assertEqual(k1, "ringkas-2.0")
        self.assertEqual(k1, k2)
        self.assertEqual(n1, "RINGKAS 2.0")
        k3, n3 = normalize_project('D:/Projects/config"')
        self.assertEqual(k3, "config")
        self.assertEqual(n3, "config")

    def test_antigravity_path_inference_handles_spaces(self) -> None:
        key, name = infer_project_from_paths([
            r"C:\Users\alice\.gemini\antigravity\brain\abc\scratch\x.py",
            r"D:\My Files\Personal Project\RINGKAS\apps\api\Program.cs",
            r"D:\My Files\Personal Project\RINGKAS\README.md",
        ])
        self.assertEqual(key, "ringkas")
        self.assertEqual(name, "RINGKAS")

    def test_claude_parser_deduplicates_streaming_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "D--My-Files-Personal-Project-OpenBill" / "sess1.jsonl"
            p.parent.mkdir(parents=True)
            lines = [
                {
                    "cwd": r"D:\My Files\Personal Project\OpenBill",
                    "timestamp": "2026-12-24T10:00:00Z",
                    "requestId": "req_1",
                    "message": {
                        "id": "msg_1",
                        "model": "claude-sonnet-5-5",
                        "usage": {"input_tokens": 1000, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 200, "output_tokens": 20},
                    },
                },
                {
                    "cwd": r"D:\My Files\Personal Project\OpenBill",
                    "timestamp": "2026-12-24T10:00:02Z",
                    "requestId": "req_1",
                    "message": {
                        "id": "msg_1",
                        "model": "claude-sonnet-5-5",
                        "output_config": {"effort": "medium"},
                        "usage": {"input_tokens": 1000, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 200, "output_tokens": 400, "output_tokens_details": {"thinking_tokens": 120}},
                    },
                    "perTurnEffort": "XHIGH",
                },
            ]
            p.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
            events = parse_claude_file(p)
            self.assertEqual(len(events), 1)
            e = events[0]
            self.assertEqual(e.input_tokens, 1000)
            self.assertEqual(e.cache_read_tokens, 5000)
            self.assertEqual(e.cache_write_tokens, 200)
            self.assertEqual(e.output_tokens, 400)
            self.assertEqual(e.reasoning_tokens, 120)
            self.assertEqual(e.reasoning_effort, "xhigh")
            self.assertEqual(e.project_key, "openbill")
            self.assertIsNotNone(e.cost_usd)
            self.assertGreater(e.cost_usd or 0, 0)

    def test_codex_parser_deltas_and_rate_limits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout-1.jsonl"
            lines = [
                {"timestamp": "2026-12-24T10:00:00Z", "type": "session_meta", "payload": {"cwd": "/home/user/OpenBill", "model_provider": "openai"}},
                {"timestamp": "2026-12-24T10:00:01Z", "type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "HIGH"}},
                {
                    "timestamp": "2026-12-24T10:00:05Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": {"input_tokens": 10000, "cached_input_tokens": 8000, "cache_write_input_tokens": 0, "output_tokens": 200, "reasoning_output_tokens": 50, "total_tokens": 10200}},
                        "rate_limits": {"limit_id": "codex", "plan_type": "plus", "primary": {"used_percent": 39, "window_minutes": 300, "resets_at": 1798160114}},
                    },
                },
                # Duplicate snapshot (should be ignored!)
                {
                    "timestamp": "2026-12-24T10:00:06Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": {"input_tokens": 10000, "cached_input_tokens": 8000, "cache_write_input_tokens": 0, "output_tokens": 200, "reasoning_output_tokens": 50, "total_tokens": 10200}},
                    },
                },
                # Next real turn (delta: +5000 input with +4000 cached = 1000 fresh, +100 output)
                {"timestamp": "2026-12-24T10:00:14Z", "type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
                {
                    "timestamp": "2026-12-24T10:00:15Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": {"input_tokens": 15000, "cached_input_tokens": 12000, "cache_write_input_tokens": 0, "output_tokens": 300, "reasoning_output_tokens": 50, "total_tokens": 15300}},
                    },
                },
            ]
            p.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
            events, rl = parse_codex_file(p)
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0].input_tokens, 2000)
            self.assertEqual(events[0].cache_read_tokens, 8000)
            self.assertEqual(events[1].input_tokens, 1000)
            self.assertEqual(events[1].cache_read_tokens, 4000)
            self.assertEqual(events[1].output_tokens, 100)
            self.assertEqual(events[0].reasoning_effort, "high")
            self.assertEqual(events[1].reasoning_effort, "")
            self.assertIsNotNone(rl)
            self.assertEqual(rl[0]["primary"]["used_percent"], 39)

    def test_antigravity_parser(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "brain" / "conv-123" / ".system_generated" / "logs" / "transcript.jsonl"
            p.parent.mkdir(parents=True)
            lines = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T12:00:00Z", "model": "gemini-4-neon-xhigh", "input_tokens": 5000, "cache_read_tokens": 35000, "output_tokens": 1200, "tool_calls": [{"Path": r"D:\My Files\Personal Project\OpenBill\openbill.py"}]},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-24T12:01:00Z", "model": "gemini-4-neon-tiered-high", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 100},
            ]
            p.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
            events = parse_antigravity_transcript(p)
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0].project_key, "openbill")
            self.assertEqual(events[0].input_tokens, 5000)
            self.assertEqual(events[0].cache_read_tokens, 35000)
            self.assertEqual(events[0].output_tokens, 1200)
            self.assertEqual(events[0].model, "gemini-4-neon-xhigh")
            self.assertEqual(events[0].reasoning_effort, "xhigh")
            self.assertEqual(events[1].model, "gemini-4-neon-tiered-high")
            self.assertEqual(events[1].reasoning_effort, "high")

    def test_opencode_and_omp_parsers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # OpenCode SQLite
            oc_db = Path(td) / "opencode.db"
            con = sqlite3.connect(str(oc_db))
            con.executescript("""
                CREATE TABLE project (id TEXT, worktree TEXT, name TEXT);
                CREATE TABLE session (id TEXT, project_id TEXT, directory TEXT);
                CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
            """)
            con.execute("INSERT INTO project VALUES ('p1', 'D:/My Files/Personal Project/RINGKAS', 'RINGKAS')")
            con.execute("INSERT INTO session VALUES ('s1', 'p1', 'D:/My Files/Personal Project/RINGKAS')")
            msg = {"role": "assistant", "providerID": "openai", "modelID": "gpt-6.1-sol", "variant": "HIGH", "cost": 0, "tokens": {"input": 500, "output": 100, "reasoning": 0, "cache": {"read": 9000, "write": 0}}, "time": {"created": 1791828060868}}
            con.execute("INSERT INTO message VALUES ('m1', 's1', 1791828060868, ?)", (json.dumps(msg),))
            con.commit()
            con.close()

            oc_events = parse_opencode_db(oc_db)
            self.assertEqual(len(oc_events), 1)
            self.assertEqual(oc_events[0].project_key, "ringkas")
            self.assertEqual(oc_events[0].input_tokens, 500)
            self.assertEqual(oc_events[0].cache_read_tokens, 9000)
            self.assertEqual(oc_events[0].reasoning_effort, "high")

            # OpenCode v2 SQLite schema (session_v2 + session_message)
            oc_v2_db = Path(td) / "opencode_v2.db"
            con_v2 = sqlite3.connect(str(oc_v2_db))
            con_v2.executescript("""
                CREATE TABLE project (id TEXT, worktree TEXT, name TEXT);
                CREATE TABLE session_v2 (id TEXT, project_id TEXT, directory TEXT, time_created INTEGER);
                CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT);
            """)
            con_v2.execute("INSERT INTO project VALUES ('p1', 'D:/My Files/Personal Project/OpenBill', 'OpenBill')")
            con_v2.execute("INSERT INTO session_v2 VALUES ('s2', 'p1', 'D:/My Files/Personal Project/OpenBill', 1791828060000)")
            con_v2.execute("INSERT INTO session_message VALUES ('m2', 's2', 'assistant', 1, 1791828060868, 1791828060900, ?)", (json.dumps(msg),))
            con_v2.commit()
            con_v2.close()
            oc_v2_events = parse_opencode_db(oc_v2_db, raise_on_error=True)
            self.assertEqual(len(oc_v2_events), 1)
            self.assertEqual(oc_v2_events[0].project_key, "openbill")
            self.assertEqual(oc_v2_events[0].cache_read_tokens, 9000)
            self.assertEqual(oc_v2_events[0].reasoning_effort, "high")

            # Oh-My-Pi session + agent.db
            omp_dir = Path(td) / "omp_agent"
            sess_f = omp_dir / "sessions" / "--D--My Files-Personal Project-OpenBill--" / "s1.jsonl"
            sess_f.parent.mkdir(parents=True)
            sess_f.write_text(
                json.dumps({"type": "session", "cwd": r"D:\My Files\Personal Project\OpenBill"}) + "\n"
                + json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}) + "\n"
                + json.dumps({"type": "message", "id": "u1", "timestamp": "2026-12-24T12:00:00Z", "message": {"model": "gpt-5.6-luna", "provider": "openai-codex", "effort": "MAX", "usage": {"input": 2000, "output": 300, "cacheRead": 1000, "cacheWrite": 0, "reasoningTokens": 50, "cost": {"total": 0.012}}}}) + "\n"
                + json.dumps({"type": "message", "id": "u2", "timestamp": "2026-12-24T12:00:01Z", "message": {"model": "gpt-5.6-luna", "provider": "openai-codex", "usage": {"input": 1000, "output": 100, "cacheRead": 0, "cacheWrite": 0, "reasoningTokens": 25, "cost": {"total": 0.006}}}}),
                encoding="utf-8",
            )
            omp_events = parse_omp_session_file(sess_f)
            self.assertEqual(len(omp_events), 2)
            self.assertEqual(omp_events[0].cost_usd, 0.012)
            self.assertEqual(omp_events[0].cost_source, "reported")
            self.assertEqual(omp_events[0].reasoning_effort, "max")
            self.assertEqual(omp_events[1].reasoning_effort, "medium")

            agent_db = omp_dir / "agent.db"
            c2 = sqlite3.connect(str(agent_db))
            c2.execute("CREATE TABLE usage_history (recorded_at INTEGER, provider TEXT, email TEXT, limit_id TEXT, label TEXT, window_label TEXT, used_fraction REAL, status TEXT, resets_at INTEGER)")
            c2.execute("INSERT INTO usage_history VALUES (1798129214427, 'openai-codex', 'dev@example.com', 'codex:primary', '30 days', '30 days', 0.25, 'ok', 1800721224000)")
            c2.commit()
            c2.close()

            store = UsageStore(Path(td) / "cache.db")
            try:
                saved = sync_omp_usage_history(store, omp_dir)
                self.assertEqual(saved, 1)
                rls = store.get_local_rate_limits()
                self.assertEqual(json.loads(rls[0]["payload_json"])["email"], "dev@example.com")
            finally:
                store.close()

    def test_pricing_custom_override_and_free_models(self) -> None:
        usd, src = estimate_cost_usd("my-custom-model", 1_000_000, 0, 0, 1_000_000, custom_pricing={"my-custom": {"input": 1.0, "output": 4.0}})
        self.assertEqual(src, "estimated")
        self.assertAlmostEqual(usd or 0.0, 5.0, places=5)

        free_usd, free_src = estimate_cost_usd("deepseek-v4-flash-free", 500_000, 0, 0, 100_000)
        self.assertEqual(free_src, "free")
        self.assertEqual(free_usd, 0.0)

        # Official GPT-6.3 Astra: <=272K ($8/$40) and >272K long-context ($16/$60)
        gpt63_short, gpt63_src = estimate_cost_usd("gpt-6.3-astra", 100_000, 0, 0, 100_000)
        self.assertEqual(gpt63_src, "estimated")
        self.assertAlmostEqual(gpt63_short or 0.0, 4.8, places=5)
        gpt63_long, _ = estimate_cost_usd("gpt-6.3-astra", 1_000_000, 0, 0, 1_000_000)
        self.assertAlmostEqual(gpt63_long or 0.0, 76.0, places=5)


if __name__ == "__main__":
    unittest.main()
