"""Schema v3 reasoning effort and compressed Codex rollout regressions."""

from __future__ import annotations

import base64
import csv
import io
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from openbill.aggregator import HubAggregator
from openbill.config import OpenBillConfig
from openbill.migrate import run_migration
from openbill.parsers import codex as codex_parser
from openbill.parsers.claude import parse_claude_file
from openbill.parsers.codex import parse_codex_file, sync_codex
from openbill.parsers.ohmypi import parse_omp_session_file
from openbill.parsers.base import UsageEvent
from openbill.quotas import QuotaManager
from openbill.schema import SCHEMA_VERSION
from openbill.storage import SCHEMA_SQL, UsageStore


_REAL_ZSTD_FRAME = base64.b64decode(
    "KLUv/WBdAIUGAEKNKB9QaaoDQAakt8ixrN3kJ1c3ITaZ6bWQFYOwP0xmahN6hTnnTKQGHVxWqngZaLkvAIkpstR6OQl0lhE6bYplalbJHtBBqQZbgM4hOBxzOEYAcRBHj08163P98sYvNdQDRZpDjt6KPQ59+ULZLhNgOrajJ8r29UIb7kpQIbsw5/cpM8TXBoT1ctacYPjozL2BztQmDBVfrlpfguuYlY+ukdFvBBAAP7tfkyt4SoXTyc2lfVA730jDDD/MjsMIiBl5rQtvTTgeyOQI+kesCQU="
)
_REAL_ZSTD_JSONL = (
    '{"type":"session_meta","payload":{"id":"s-zstd","cwd":"/tmp/demo"}}\n'
    '{"type":"turn_context","payload":{"model":"gpt-5-codex","effort":"high"}}\n'
    '{"type":"event_msg","timestamp":"2026-01-01T00:00:00Z","payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":30,"cached_input_tokens":4,"output_tokens":8,"reasoning_output_tokens":3}}}}\n'
)


class _FakeZstdProcess:
    def __init__(self, output: bytes, return_code: int = 0) -> None:
        self.stdout = io.BytesIO(output)
        self.return_code = return_code
        self.terminated = False

    def wait(self) -> int:
        return self.return_code

    def terminate(self) -> None:
        self.terminated = True


def _legacy_event(event_id: str, *, effort: str | None = None) -> dict:
    event = {
        "event_id": event_id,
        "agent": "codex",
        "provider": "openai",
        "model": "gpt-5-codex",
        "project_key": "demo",
        "project_name": "Demo",
        "session_id": "s1",
        "ts_ms": 1_798_200_000_000,
        "input_tokens": 20,
        "cache_read_tokens": 5,
        "cache_write_tokens": 0,
        "output_tokens": 10,
        "reasoning_tokens": 4,
        "cost_usd": 0.01,
        "cost_source": "estimated",
        "billing_mode": "plan",
    }
    if effort is not None:
        event["reasoning_effort"] = effort
    return event


class TestReasoningEffortSchemaAndDashboard(unittest.TestCase):
    def test_v2_database_auto_migrates_and_migrate_dry_run_and_apply_report_v3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy.db"
            legacy_ddl = SCHEMA_SQL.replace("    reasoning_effort      TEXT NOT NULL DEFAULT '',\n", "")
            con = sqlite3.connect(db_path)
            try:
                con.executescript(legacy_ddl)
                con.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', '2')"
                )
                con.commit()
            finally:
                con.close()

            store = UsageStore(db_path)
            try:
                self.assertEqual(store.get_meta("schema_version"), "3")
                for table in (
                    "usage_events",
                    "usage_event_observations",
                    "pushed_events",
                    "pushed_events_stage",
                    "pushed_event_observations",
                ):
                    columns = {row[1]: row for row in store._conn.execute(f"PRAGMA table_info({table})")}
                    self.assertIn("reasoning_effort", columns)
                    self.assertEqual(columns["reasoning_effort"][4], "''")
            finally:
                store.close()

            cfg = OpenBillConfig(
                node_id="pc",
                node_name="PC",
                node_role="pc",
                wsl_enabled=False,
                agy_profiles_enabled=False,
                codex_profiles_enabled=False,
                cache_db_path=str(db_path),
                config_path=str(Path(td) / "openbill.json"),
            )
            with mock.patch("openbill.migrate.sync_all_agents", return_value={"scanComplete": True}):
                dry = run_migration(cfg, apply=False)
                applied = run_migration(cfg, apply=True, backup_dir=Path(td) / "backups")
            self.assertEqual(dry["schemaVersion"], SCHEMA_VERSION)
            self.assertFalse(dry["liveDbMutated"])
            self.assertEqual(applied["schemaVersion"], SCHEMA_VERSION)
            self.assertTrue(applied["liveDbMutated"])

    def test_push_payloads_normalize_v3_effort_and_accept_legacy_v2_omission(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = UsageStore(Path(td) / "hub.db")
            try:
                result = store.ingest_pushed_batch_detailed(
                    node_id="pc",
                    node_name="PC",
                    node_role="pc",
                    pushed_ms=1_798_200_000_000,
                    events=[_legacy_event("new-v3", effort="XHIGH"), _legacy_event("old-v2")],
                )
                self.assertEqual(result["rejected"], 0)
                rows = {row["event_id"]: row for row in store.query_pushed_events(node_id="pc")}
                self.assertEqual(rows["new-v3"]["reasoning_effort"], "xhigh")
                self.assertEqual(rows["old-v2"]["reasoning_effort"], "")
            finally:
                store.close()

    def test_csv_and_by_model_effort_rollups(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            now_ms = int(time.time() * 1000)
            cfg = OpenBillConfig(
                node_id="pc",
                node_name="PC",
                node_role="pc",
                live_probes_enabled=False,
                wsl_enabled=False,
                agy_profiles_enabled=False,
                codex_profiles_enabled=False,
                cache_db_path=str(Path(td) / "usage.db"),
            )
            store = UsageStore(cfg.cache_db_path)
            events = [
                UsageEvent(
                    "effort-high-priced", "codex", "openai", "gpt-5-codex", "demo", "Demo", "", "s1",
                    now_ms - 20_000, 20, 5, 0, 10, 4, 0.01, "estimated", "plan", "rollout.jsonl",
                    reasoning_effort="HIGH",
                ),
                UsageEvent(
                    "effort-high-unpriced", "codex", "openai", "gpt-5-codex", "demo", "Demo", "", "s2",
                    now_ms - 10_000, 30, 0, 2, 12, 8, None, "unpriced", "plan", "rollout2.jsonl",
                    reasoning_effort="high",
                ),
                UsageEvent(
                    "effort-absent", "codex", "openai", "gpt-5-codex", "demo", "Demo", "", "s3",
                    now_ms - 5_000, 5, 0, 0, 3, 3, 0.002, "estimated", "plan", "rollout3.jsonl",
                ),
            ]
            store.replace_files_batch(
                "codex",
                [
                    {"source_file": e.source_file, "mtime_ns": 1, "size_bytes": 10, "indexed_at_ms": now_ms, "events": [e]}
                    for e in events
                ],
            )
            quotas = QuotaManager(store, cfg)
            hub = HubAggregator(store, cfg, quotas)
            hub._last_local_sync_ms = now_ms
            try:
                dashboard = hub.build_dashboard(node_filter="all", rng="30d", tz_offset_min=0)
                row = next(model for model in dashboard["byModel"] if model["key"] == "gpt-5-codex")
                self.assertEqual(
                    row["efforts"],
                    [{
                        "effort": "high",
                        "turns": 2,
                        "totalTokens": 79,
                        "inputTokens": 50,
                        "cacheReadTokens": 5,
                        "cacheWriteTokens": 2,
                        "outputTokens": 22,
                        "reasoningTokens": 12,
                        "costUsd": 0.01,
                        "unpricedTurns": 1,
                    }],
                )
                csv_rows = list(csv.DictReader(io.StringIO(hub.build_csv(rng="30d"))))
                self.assertIn("reasoning_effort", csv_rows[0])
                self.assertEqual(csv_rows[0]["reasoning_effort"], "high")
            finally:
                store.close()


class TestCodexZstdRollouts(unittest.TestCase):
    def _fake_popen(self, expected_bytes: bytes, *, return_code: int = 0, zstd_bin: str = "/usr/bin/zstd"):
        calls = []

        def popen(args, **kwargs):
            calls.append((args, kwargs))
            self.assertEqual(args, [zstd_bin, "-dc"])
            source = kwargs["stdin"]
            self.assertEqual(source.read(), expected_bytes)
            return _FakeZstdProcess(_REAL_ZSTD_JSONL.encode(), return_code)

        return calls, popen

    def test_primary_scan_parses_jsonl_zst_through_open_file_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rollout = root / "codex-home" / "sessions" / "2026" / "rollout-1.jsonl.zst"
            rollout.parent.mkdir(parents=True)
            rollout.write_bytes(b"compressed-rollout")
            (rollout.parent / "rollout-1.jsonl").write_text(_REAL_ZSTD_JSONL, encoding="utf-8")
            cfg = OpenBillConfig(
                wsl_enabled=False,
                agy_profiles_enabled=False,
                codex_profiles_enabled=False,
                cache_db_path=str(root / "cache.db"),
            )
            store = UsageStore(cfg.cache_db_path)
            calls, fake_popen = self._fake_popen(b"compressed-rollout")
            try:
                with mock.patch.dict(os.environ, {"CODEX_HOME": str(root / "codex-home")}), mock.patch(
                    "openbill.parsers.codex._stdlib_zstd_module", return_value=None
                ), mock.patch("openbill.parsers.codex._optional_zstandard_module", return_value=None), mock.patch(
                    "openbill.parsers.codex._resolve_zstd_cli", return_value="/usr/bin/zstd"
                ), mock.patch("openbill.parsers.codex.subprocess.Popen", side_effect=fake_popen):
                    stats = sync_codex(store, cfg)
                rows = store.query_events(agent="codex")
                self.assertEqual(stats["files_scanned"], 2)
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["reasoning_effort"], "high")
                self.assertEqual(rows[0]["session_id"], "s-zstd")
                self.assertEqual(rows[0]["observation_count"], 2)
            finally:
                store.close()

    def test_isolated_profile_zst_guard_and_corrupt_stream_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            profile = root / "profiles" / "private"
            rollout = profile / "sessions" / "rollout.jsonl.zst"
            rollout.parent.mkdir(parents=True)
            rollout.write_bytes(b"profile-rollout")
            calls, fake_popen = self._fake_popen(b"profile-rollout")
            with mock.patch("openbill.parsers.codex._stdlib_zstd_module", return_value=None), mock.patch(
                "openbill.parsers.codex._optional_zstandard_module", return_value=None
            ), mock.patch(
                "openbill.parsers.codex._resolve_zstd_cli", return_value="/usr/bin/zstd"
            ), mock.patch("openbill.parsers.codex.subprocess.Popen", side_effect=fake_popen):
                events, _ = parse_codex_file(rollout, raise_on_error=True, profile_home=profile)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].reasoning_effort, "high")
            self.assertTrue(calls)

            external = root / "outside.jsonl.zst"
            external.write_bytes(b"outside")
            linked = profile / "sessions" / "linked.jsonl.zst"
            try:
                linked.symlink_to(external)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are unavailable for this test account")
            with mock.patch("openbill.parsers.codex._stdlib_zstd_module", return_value=None), mock.patch(
                "openbill.parsers.codex._optional_zstandard_module", return_value=None
            ), mock.patch(
                "openbill.parsers.codex._resolve_zstd_cli", return_value="/usr/bin/zstd"
            ), mock.patch("openbill.parsers.codex.subprocess.Popen", side_effect=fake_popen) as popen:
                with self.assertRaises(OSError):
                    parse_codex_file(linked, raise_on_error=True, profile_home=profile)
                popen.assert_not_called()

            hardlinked = profile / "sessions" / "hardlinked.jsonl.zst"
            private_source = profile / "private-source.zst"
            private_source.write_bytes(b"inside-profile")
            try:
                os.link(private_source, hardlinked)
            except OSError:
                hardlinked = None
            if hardlinked is not None:
                with mock.patch("openbill.parsers.codex._stdlib_zstd_module", return_value=None), mock.patch(
                    "openbill.parsers.codex._optional_zstandard_module", return_value=None
                ), mock.patch(
                    "openbill.parsers.codex._resolve_zstd_cli", return_value="/usr/bin/zstd"
                ), mock.patch("openbill.parsers.codex.subprocess.Popen", side_effect=fake_popen) as popen:
                    with self.assertRaises(OSError):
                        parse_codex_file(hardlinked, raise_on_error=True, profile_home=profile)
                    popen.assert_not_called()

            calls_bad, fake_bad = self._fake_popen(b"profile-rollout", return_code=1)
            with mock.patch("openbill.parsers.codex._stdlib_zstd_module", return_value=None), mock.patch(
                "openbill.parsers.codex._optional_zstandard_module", return_value=None
            ), mock.patch(
                "openbill.parsers.codex._resolve_zstd_cli", return_value="/usr/bin/zstd"
            ), mock.patch("openbill.parsers.codex.subprocess.Popen", side_effect=fake_bad):
                with self.assertRaises(OSError):
                    parse_codex_file(rollout, raise_on_error=True, profile_home=profile)
            self.assertEqual(len(calls_bad), 1)

    def test_zstandard_backend_single_multi_and_truncated_frames(self) -> None:
        # Frame-by-frame fake matching python-zstandard's decompressobj() contract
        # (including raising if read_across_frames is passed so we enforce frame-by-frame decoding).
        class _FakeZstdError(Exception):
            pass

        class _FakeDecoder:
            def __init__(self) -> None:
                self._buf = bytearray()
                self.eof = False
                self.unused_data = b""

            def decompress(self, data: bytes) -> bytes:
                self._buf.extend(data)
                end = self._buf.find(b"|")
                if end == -1:
                    return b""
                payload = bytes(self._buf[:end])
                if payload == b"CORRUPT":
                    raise _FakeZstdError("corrupt frame")
                self.eof = True
                self.unused_data = bytes(self._buf[end + 1 :])
                return payload

        class _FakeDecompressor:
            def decompressobj(self, **kwargs):
                if kwargs.get("read_across_frames"):
                    raise AssertionError("read_across_frames must not be used")
                return _FakeDecoder()

        class _FakeZstandard:
            ZstdError = _FakeZstdError
            ZstdDecompressor = _FakeDecompressor

        line1 = '{"type":"session_meta","payload":{"id":"s-multi","cwd":"/tmp/demo"}}\n'
        line2 = '{"type":"turn_context","payload":{"model":"gpt-5-codex","effort":"medium"}}\n'
        line3 = (
            '{"type":"event_msg","timestamp":"2026-01-01T00:00:00Z",'
            '"payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":10,"cached_input_tokens":0,"output_tokens":5,"reasoning_output_tokens":2}}}}\n'
        )

        with tempfile.TemporaryDirectory() as td:
            single = Path(td) / "single.jsonl.zst"
            single.write_bytes(_REAL_ZSTD_JSONL.encode() + b"|")
            multi = Path(td) / "multi.jsonl.zst"
            multi.write_bytes(line1.encode() + b"|" + line2.encode() + b"|" + line3.encode() + b"|")
            truncated = Path(td) / "truncated.jsonl.zst"
            truncated.write_bytes(line1.encode() + b"|" + line2.encode())
            corrupt = Path(td) / "corrupt.jsonl.zst"
            corrupt.write_bytes(b"CORRUPT|")

            with mock.patch("openbill.parsers.codex._stdlib_zstd_module", return_value=None), mock.patch(
                "openbill.parsers.codex._optional_zstandard_module", return_value=_FakeZstandard
            ):
                ev_single, _ = parse_codex_file(single, raise_on_error=True)
                self.assertEqual(len(ev_single), 1)
                self.assertEqual(ev_single[0].reasoning_effort, "high")

                ev_multi, _ = parse_codex_file(multi, raise_on_error=True)
                self.assertEqual(len(ev_multi), 1)
                self.assertEqual(ev_multi[0].session_id, "s-multi")
                self.assertEqual(ev_multi[0].reasoning_effort, "medium")

                with self.assertRaises(OSError):
                    parse_codex_file(truncated, raise_on_error=True)

                with self.assertRaises(OSError):
                    parse_codex_file(corrupt, raise_on_error=True)

        # Also exercise the real `zstandard` package if installed in this environment.
        try:
            import zstandard  # noqa: F401
        except ImportError:
            return
        with tempfile.TemporaryDirectory() as td:
            single = Path(td) / "real_single.jsonl.zst"
            single.write_bytes(_REAL_ZSTD_FRAME)
            multi = Path(td) / "real_multi.jsonl.zst"
            cctx = zstandard.ZstdCompressor()
            multi.write_bytes(cctx.compress(line1.encode()) + cctx.compress(line2.encode()) + cctx.compress(line3.encode()))
            truncated = Path(td) / "real_truncated.jsonl.zst"
            truncated.write_bytes(_REAL_ZSTD_FRAME[:-4])
            with mock.patch("openbill.parsers.codex._stdlib_zstd_module", return_value=None):
                ev_s, _ = parse_codex_file(single, raise_on_error=True)
                self.assertEqual(len(ev_s), 1)
                self.assertEqual(ev_s[0].reasoning_effort, "high")
                ev_m, _ = parse_codex_file(multi, raise_on_error=True)
                self.assertEqual(len(ev_m), 1)
                self.assertEqual(ev_m[0].session_id, "s-multi")
                self.assertEqual(ev_m[0].reasoning_effort, "medium")
                with self.assertRaises(OSError):
                    parse_codex_file(truncated, raise_on_error=True)

    def test_windows_zstd_cli_rejects_cwd_and_missing_backend_warns_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cwd = Path(td) / "cwd"
            safe = Path(td) / "safe"
            cwd.mkdir()
            safe.mkdir()
            cwd_zstd = cwd / "zstd"
            safe_zstd = safe / "zstd"
            cwd_zstd.write_text("", encoding="utf-8")
            safe_zstd.write_text("", encoding="utf-8")
            os.chmod(cwd_zstd, 0o755)
            os.chmod(safe_zstd, 0o755)

            with mock.patch.object(codex_parser, "_is_windows", return_value=True), mock.patch.object(
                codex_parser.Path, "cwd", return_value=cwd
            ), mock.patch.dict(os.environ, {"PATH": os.pathsep.join(["", str(cwd), str(safe)])}):
                with mock.patch("openbill.parsers.codex.shutil.which", return_value=str(safe_zstd)) as which_mock:
                    resolved = codex_parser._resolve_zstd_cli()
                self.assertEqual(resolved, str(safe_zstd.resolve()))
                which_mock.assert_called_once_with("zstd", path=str(safe))

            rollout = Path(td) / "missing.jsonl.zst"
            rollout.write_bytes(b"data")
            stderr_buf = io.StringIO()
            with mock.patch.object(codex_parser, "_MISSING_ZSTD_WARNED", False), mock.patch(
                "openbill.parsers.codex._stdlib_zstd_module", return_value=None
            ), mock.patch("openbill.parsers.codex._optional_zstandard_module", return_value=None), mock.patch(
                "openbill.parsers.codex._resolve_zstd_cli", return_value=None
            ), mock.patch("openbill.parsers.codex.sys.stderr", stderr_buf):
                with self.assertRaises(OSError):
                    parse_codex_file(rollout, raise_on_error=True)
                with self.assertRaises(OSError):
                    parse_codex_file(rollout, raise_on_error=True)
            self.assertEqual(stderr_buf.getvalue().count("no zstd backend available"), 1)

    def test_effort_fallback_chains_codex_claude_ohmypi(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Codex: null/empty effort must fall back to collaboration_mode.settings.reasoning_effort,
            # and reset to "" when none of the candidates provides a valid effort.
            codex_path = Path(td) / "codex.jsonl"
            codex_path.write_text(
                "\n".join([
                    json.dumps({"type": "session_meta", "payload": {"id": "s-c", "cwd": "/tmp/demo"}}),
                    json.dumps({
                        "type": "turn_context",
                        "payload": {
                            "model": "gpt-5-codex",
                            "effort": None,
                            "reasoning_effort": "",
                            "collaboration_mode": {"settings": {"reasoning_effort": "high"}},
                        },
                    }),
                    json.dumps({
                        "type": "event_msg",
                        "timestamp": "2026-01-01T00:00:00Z",
                        "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 10, "output_tokens": 5}}},
                    }),
                    json.dumps({
                        "type": "turn_context",
                        "payload": {
                            "model": "gpt-5-codex",
                            "effort": "   ",
                            "reasoning_effort": None,
                            "collaboration_mode": {"settings": {"reasoning_effort": ""}},
                        },
                    }),
                    json.dumps({
                        "type": "event_msg",
                        "timestamp": "2026-01-01T00:00:01Z",
                        "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 12, "output_tokens": 6}}},
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            codex_events, _ = parse_codex_file(codex_path, raise_on_error=True)
            self.assertEqual([e.reasoning_effort for e in codex_events], ["high", ""])

            # Claude: whitespace / non-string truthy perTurnEffort/effort must not block fallback.
            claude_path = Path(td) / "claude.jsonl"
            claude_path.write_text(
                json.dumps({
                    "timestamp": "2026-01-01T00:00:00Z",
                    "cwd": "/tmp/demo",
                    "perTurnEffort": "   ",
                    "effort": 123,
                    "message": {
                        "id": "msg-1",
                        "model": "claude-sonnet-4-5",
                        "output_config": {"effort": "MAX"},
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                    },
                }) + "\n",
                encoding="utf-8",
            )
            claude_events = parse_claude_file(claude_path, raise_on_error=True)
            self.assertEqual([e.reasoning_effort for e in claude_events], ["max"])

            # OhMyPi: message effort null/empty must fall back to thinking_level_change.
            omp_path = Path(td) / "omp.jsonl"
            omp_path.write_text(
                "\n".join([
                    json.dumps({"type": "session", "id": "s-omp", "cwd": "/tmp/demo"}),
                    json.dumps({"type": "thinking_level_change", "thinkingLevel": "xhigh"}),
                    json.dumps({
                        "type": "message",
                        "id": "m1",
                        "timestamp": "2026-01-01T00:00:00Z",
                        "message": {
                            "model": "gpt-5-codex",
                            "provider": "openai-codex",
                            "effort": None,
                            "thinkingLevel": "",
                            "usage": {"input": 10, "output": 5},
                        },
                    }),
                    json.dumps({
                        "type": "message",
                        "id": "m2",
                        "timestamp": "2026-01-01T00:00:01Z",
                        "message": {
                            "model": "gpt-5-codex",
                            "provider": "openai-codex",
                            "effort": "low",
                            "usage": {"input": 10, "output": 5},
                        },
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            omp_events = parse_omp_session_file(omp_path, raise_on_error=True)
            self.assertEqual([e.reasoning_effort for e in omp_events], ["xhigh", "low"])

    def test_actual_zstd_frame_when_a_runtime_backend_exists(self) -> None:
        backend_available = shutil.which("zstd") is not None
        try:
            from compression import zstd as _stdlib_zstd  # noqa: F401
            backend_available = True
        except ImportError:
            try:
                import zstandard as _optional_zstd  # noqa: F401
                backend_available = True
            except ImportError:
                pass
        if not backend_available:
            self.skipTest("no zstd decompression backend is installed")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "rollout.jsonl.zst"
            path.write_bytes(_REAL_ZSTD_FRAME)
            events, _ = parse_codex_file(path, raise_on_error=True)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].reasoning_effort, "high")


if __name__ == "__main__":
    unittest.main()
