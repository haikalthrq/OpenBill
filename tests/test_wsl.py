"""Unit and integration tests for Windows WSL Antigravity CLI monitoring & anti-wake policy."""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from openbill.config import OpenBillConfig
from openbill.project_norm import infer_project_from_paths, normalize_project
from openbill.pusher import push_once
from openbill.quotas import QuotaManager
from openbill.server import create_server
from openbill.storage import UsageStore
from openbill.wsl import (
    _decode_wsl_output,
    _parse_distro_lines,
    discover_wsl_codex_dirs_checked,
    discover_wsl_user_home,
    probe_wsl_agy_account,
    probe_wsl_agy_quota,
    read_wsl_antigravity_account,
    sync_wsl_nodes,
)


class TestWslMonitoring(unittest.TestCase):
    def test_wsl_mnt_path_normalization_matches_windows(self) -> None:
        win_key, win_disp = normalize_project(r"D:\My Files\Personal Project\OpenBill")
        wsl_key, wsl_disp = normalize_project("/mnt/d/My Files/Personal Project/OpenBill")
        self.assertEqual(win_key, wsl_key)
        self.assertEqual(win_disp, wsl_disp)

        inf_key, inf_disp = infer_project_from_paths(
            ['"/mnt/d/My Files/Personal Project/OpenBill/web/app.js"']
        )
        self.assertEqual(inf_key, "openbill")
        self.assertEqual(inf_disp, "OpenBill")

    def test_decode_wsl_output_handles_utf8_and_utf16le_and_filters_docker(self) -> None:
        utf16 = "\ufeffDebian\r\ndocker-desktop\r\ndocker-desktop-data\r\nUbuntu\r\n".encode("utf-16-le")
        self.assertEqual(_parse_distro_lines(_decode_wsl_output(utf16)), ["Debian", "Ubuntu"])
        utf8 = b"Debian\ndocker-desktop\n"
        self.assertEqual(_parse_distro_lines(_decode_wsl_output(utf8)), ["Debian"])

    def test_probe_wsl_agy_quota_uses_direct_exec_without_nested_quotes(self) -> None:
        import subprocess

        payload = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"window": "weekly", "remaining_fraction": 0.97, "reset_time": "2027-01-02T11:05:26Z"},
                                {"window": "5h", "remaining_fraction": 0.88, "reset_time": "2026-12-26T16:05:26Z"},
                            ],
                        }
                    ]
                },
            },
        }
        fake_cp = subprocess.CompletedProcess(["wsl.exe"], 0, json.dumps(payload).encode("utf-8"), b"")
        with (
            mock.patch("openbill.wsl.find_wsl_agy_binary", return_value="/home/dev/.local/bin/agy"),
            mock.patch("openbill.wsl._run_wsl", return_value=fake_cp) as mock_run,
        ):
            parsed = probe_wsl_agy_quota("Debian", linux_user="dev")
        mock_run.assert_called_once_with(
            ["-d", "Debian", "--exec", "/home/dev/.local/bin/agy", "usage", "--json"],
            timeout=16.0,
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["weekly"]["remainingPercent"], 97.0)
        self.assertEqual(parsed["fiveHour"]["remainingPercent"], 88.0)
        self.assertEqual(parsed["account"]["label"], "WSL Debian (dev)")

    def test_anti_wake_skips_stopped_distro(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = UsageStore(Path(td) / "cache.db")
            try:
                cfg = OpenBillConfig(
                    node_id="pc",
                    node_name="PC",
                    node_role="pc",
                    cache_db_path=str(Path(td) / "cache.db"),
                    wsl_enabled=True,
                    wsl_distros=["Debian"],
                )
                with (
                    mock.patch("openbill.wsl.platform.system", return_value="Windows"),
                    mock.patch("openbill.wsl.list_running_wsl_distros", return_value=set()),
                    mock.patch("openbill.wsl.discover_wsl_brain_dirs") as mock_discover,
                    mock.patch("openbill.wsl.probe_wsl_agy_quota") as mock_probe,
                ):
                    res = sync_wsl_nodes(store, cfg, live_quotas=True, wake_wsl=False)
                self.assertEqual(len(res), 1)
                self.assertTrue(res[0]["skippedWake"])
                self.assertFalse(res[0]["running"])
                mock_discover.assert_not_called()
                mock_probe.assert_not_called()
            finally:
                store.close()

    def test_wsl_sync_and_push_once_to_hub(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "wsl_brain"
            tr_dir = brain / "conv-wsl-1" / ".system_generated" / "logs"
            tr_dir.mkdir(parents=True)
            (tr_dir / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "step_index": 0,
                                "type": "USER_INPUT",
                                "created_at": "2026-12-26T10:00:00Z",
                                "content": "Inspect OpenBill",
                            }
                        ),
                        json.dumps(
                            {
                                "step_index": 1,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2026-12-26T10:01:00Z",
                                "model": "gemini-helium-medium",
                                "input_tokens": 12000,
                                "cache_read_tokens": 4000,
                                "output_tokens": 600,
                                "tool_calls": [
                                    {
                                        "name": "read_file",
                                        "args": {"Path": "/mnt/d/My Files/Personal Project/OpenBill/openbill/wsl.py"},
                                    }
                                ],
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # Spin up a live local Hub server to receive PC + WSL push
            hub_cfg = OpenBillConfig(
                node_id="vps",
                node_name="VPS (test)",
                node_role="vps",
                host="127.0.0.1",
                port=0,
                ingest_token="test-ingest-secret",
                live_probes_enabled=False,
                wsl_enabled=False,
                cache_db_path=str(root / "hub.db"),
            )
            hub_srv = create_server(hub_cfg, mode="hub", auto_sync=False)
            t = threading.Thread(target=hub_srv.serve_forever, daemon=True)
            t.start()
            hub_url = f"http://127.0.0.1:{hub_srv.server_address[1]}"

            pc_store = UsageStore(root / "pc.db")
            try:
                pc_cfg = OpenBillConfig(
                    node_id="pc",
                    node_name="PC (test)",
                    node_role="pc",
                    cache_db_path=str(root / "pc.db"),
                    live_probes_enabled=False,
                    wsl_enabled=True,
                    wsl_distros=["Debian"],
                )
                pc_quotas = QuotaManager(pc_store, pc_cfg)
                fake_wsl_quota = {
                    "plan": "Antigravity",
                    "account": {"label": "WSL Debian (dev)", "plan": "Antigravity", "source": "WSL Debian"},
                    "fiveHour": {
                        "available": True,
                        "usedPercent": 9.0,
                        "remainingPercent": 91.0,
                        "resetsAt": "2026-12-26T16:05:26Z",
                        "meter": "Gemini Models",
                    },
                    "weekly": {
                        "available": True,
                        "usedPercent": 4.0,
                        "remainingPercent": 96.0,
                        "resetsAt": "2027-01-02T11:05:26Z",
                        "meter": "Gemini Models",
                    },
                    "extra": [],
                    "groups": [],
                }

                with (
                    mock.patch("openbill.pusher.sync_all_agents", return_value={"elapsedMs": 1.0}),
                    mock.patch.object(pc_quotas, "get_quotas", return_value={"nodeId": "pc", "providers": []}),
                    mock.patch("openbill.wsl.platform.system", return_value="Windows"),
                    mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
                    mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [brain])),
                    mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=(None, [])),
                    mock.patch("openbill.wsl.probe_wsl_agy_quota", return_value=fake_wsl_quota),
                    mock.patch("openbill.wsl.probe_wsl_agy_account", return_value=None),
                ):
                    res = push_once(
                        pc_store,
                        pc_cfg,
                        pc_quotas,
                        target_url=hub_url,
                        token="test-ingest-secret",
                        full_backfill=True,
                        live_quotas=True,
                        wake_wsl=False,
                    )

                self.assertTrue(res["ok"])
                self.assertEqual(len(res["wslNodes"]), 1)
                self.assertEqual(res["wslNodes"][0]["nodeId"], "wsl-debian")
                self.assertEqual(res["wslNodes"][0]["eventsPushed"], 1)

                # Verify Hub received the WSL node, project attribution, and live quota card
                dash = hub_srv.hub.build_dashboard(node_filter="wsl-debian", rng="all", include_quotas=True)
                node_ids = {n["id"] for n in dash["nodes"]}
                self.assertIn("wsl-debian", node_ids)
                self.assertEqual(dash["totals"]["turns"], 1)
                self.assertEqual(dash["groups"][0]["key"], "openbill")

                q_payload = hub_srv.hub.build_quotas_payload(node_filter="wsl-debian", force=False)
                self.assertEqual(len(q_payload["providers"]), 1)
                prov = q_payload["providers"][0]
                self.assertEqual(prov["nodeId"], "wsl-debian")
                self.assertEqual(prov["nodeRole"], "wsl")
                self.assertEqual(prov["account"]["label"], "WSL Debian (dev)")
                self.assertEqual(prov["weekly"]["remainingPercent"], 96.0)
            finally:
                pc_store.close()
                hub_srv.shutdown()
                hub_srv.server_close()
                hub_srv.store.close()


class TestWslAccountDetection(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home" / "dev"
        self.cli_dir = self.home / ".gemini" / "antigravity-cli"
        self.brain = self.cli_dir / "brain"
        self.brain.mkdir(parents=True)
        self.store = UsageStore(self.root / "cache.db")
        self.addCleanup(self.store.close)

    def _sign_in(self, email: str = "wsl@example.com") -> None:
        (self.cli_dir / "antigravity-oauth-token").write_text(
            json.dumps({"token": "SECRET", "id_token_email": email}), encoding="utf-8"
        )

    def _sync(
        self,
        *,
        labels: dict[str, str] | None = None,
        cli_email: str | None = None,
        live: bool = True,
        status_result: tuple | None = None,
    ):
        cfg = OpenBillConfig(
            node_id="pc",
            node_name="PC",
            node_role="pc",
            cache_db_path=str(self.root / "cache.db"),
            wsl_enabled=True,
            wsl_distros=["Debian"],
            wsl_account_labels=labels or {},
        )
        found = None if cli_email is None else {"label": cli_email, "email": cli_email}
        found = status_result or found
        quota = {"plan": "Antigravity", "account": {"label": "WSL Debian (dev)"}}
        with (
            mock.patch("openbill.wsl.platform.system", return_value="Windows"),
            mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
            mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [self.brain])),
            mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=(None, [])),
            mock.patch("openbill.wsl.probe_wsl_agy_quota", side_effect=lambda *_a, **_k: dict(quota)),
            mock.patch("openbill.wsl.probe_wsl_agy_account", return_value=found) as probe_account,
        ):
            sync_wsl_nodes(self.store, cfg, live_quotas=live)
        node = next(n for n in self.store.get_pushed_nodes() if n["node_id"] == "wsl-debian")
        return json.loads(node["quotas_json"])["providers"][0]["account"], probe_account

    def test_reads_native_token_and_log_from_user_home(self) -> None:
        log_dir = self.cli_dir / "log"
        log_dir.mkdir()
        (log_dir / "cli-1.log").write_text("applyAuthResult: email=log@example.com\n", encoding="utf-8")
        self.assertEqual(discover_wsl_user_home("Debian", "dev", [self.brain]), self.home)
        self.assertEqual(read_wsl_antigravity_account("Debian", "dev", [self.brain])["email"], "log@example.com")
        self._sign_in()
        self.assertEqual(
            read_wsl_antigravity_account("Debian", "dev", [self.brain]),
            {
                "label": "wsl@example.com",
                "email": "wsl@example.com",
                "authMode": "Google Account",
                "plan": "Antigravity",
                "source": "WSL Debian",
            },
        )

    def test_metadata_email_skips_cli_and_custom_label_wins(self) -> None:
        self._sign_in()
        account, probe_account = self._sync()
        self.assertEqual(account["label"], "wsl@example.com")
        probe_account.assert_not_called()
        account, _ = self._sync(labels={"Debian": "Work"})
        self.assertEqual((account["label"], account["email"]), ("Work", "wsl@example.com"))

    def test_cli_fallback_and_custom_label_without_metadata(self) -> None:
        account, probe_account = self._sync(labels={"Debian": "Work"}, cli_email="cli@example.com")
        probe_account.assert_not_called()
        self.store.delete_quota_cache("wsl-debian:agy")
        account, probe_account = self._sync(cli_email="cli@example.com")
        probe_account.assert_called_once_with("Debian", linux_user="dev")
        self.assertEqual(account["email"], "cli@example.com")

    def test_cached_reading_is_enriched_without_a_new_probe(self) -> None:
        account, _ = self._sync()
        self.assertNotIn("email", account)
        self._sign_in()
        account, probe_account = self._sync(live=False)
        self.assertEqual(account["email"], "wsl@example.com")
        probe_account.assert_not_called()

    def test_several_antigravity_users_are_never_guessed(self) -> None:
        homes = self.root / "multi" / "home"
        brains = []
        for user in ("alice", "bob"):
            cli_dir = homes / user / ".gemini" / "antigravity-cli"
            (cli_dir / "brain").mkdir(parents=True)
            (cli_dir / "antigravity-oauth-token").write_text(
                json.dumps({"id_token_email": f"{user}@example.com"}), encoding="utf-8"
            )
            brains.append(cli_dir / "brain")
        ok = subprocess.CompletedProcess([], 0, b"Signed in as: bob@example.com\n", b"")
        with mock.patch("openbill.wsl._wsl_home_roots", return_value=(homes,)):
            for known in (brains, []):
                self.assertIsNone(discover_wsl_user_home("Debian", "alice", known))
                self.assertIsNone(read_wsl_antigravity_account("Debian", "alice", known))
            with (
                mock.patch("openbill.wsl.find_wsl_agy_binary", return_value="/home/alice/.local/bin/agy"),
                mock.patch("openbill.wsl._run_wsl", return_value=ok) as run,
            ):
                self.assertEqual(probe_wsl_agy_account("Debian", linux_user="alice")["email"], "bob@example.com")
            run.assert_called_once_with(
                ["-d", "Debian", "--exec", "/bin/bash", "-lc", "exec agy remote-control status"], timeout=8.0
            )

    def test_removed_custom_label_clears_from_a_cached_reading(self) -> None:
        self._sign_in("dev@example.com")
        account, _ = self._sync(labels={"Debian": "Work Custom"})
        self.assertEqual((account["label"], account["email"]), ("Work Custom", "dev@example.com"))
        account, _ = self._sync(live=False)
        self.assertEqual((account["label"], account["email"]), ("dev@example.com", "dev@example.com"))

    def _sync_log_only(self, status_result, *, live: bool = True):
        log_dir = self.cli_dir / "log"
        log_dir.mkdir(exist_ok=True)
        (log_dir / "cli-1.log").write_text("applyAuthResult: email=old@example.com\n", encoding="utf-8")
        account, probe_account = self._sync(live=live, status_result=status_result)
        if live:
            probe_account.assert_called_once_with("Debian", linux_user="dev", with_status=True)
        return account

    def test_log_only_email_is_replaced_by_live_status(self) -> None:
        new = {"label": "new@example.com", "email": "new@example.com"}
        self.assertEqual(self._sync_log_only(("ok", new))["email"], "new@example.com")
        self.assertEqual(self._sync_log_only(None, live=False)["email"], "new@example.com")

    def test_log_only_email_is_cleared_when_signed_out(self) -> None:
        for live in (True, False):
            account = self._sync_log_only(("ok", None), live=live)
            self.assertEqual(account["label"], "WSL Debian (dev)")
            self.assertNotIn("email", account)
        self._sign_in("back@example.com")
        self.assertEqual(self._sync(live=False)[0]["email"], "back@example.com")

    def test_log_only_email_survives_a_status_error(self) -> None:
        self.assertEqual(self._sync_log_only(("error", None))["email"], "old@example.com")

    def test_probe_wsl_agy_account_reports_status(self) -> None:
        def done(code: int, out: bytes) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess([], code, out, b"")

        cases = (
            (done(0, b"Daemon status: inactive\n"), ("ok", None)),
            (
                done(
                    0,
                    b"Daemon status: not registered\n"
                    b"Instance name: not assigned yet; the daemon generates one on its first start.\n",
                ),
                ("error", None),
            ),
            (
                done(0, b"Daemon status: not registered\nSigned in as: dev@example.com\n"),
                (
                    "ok",
                    {
                        "label": "dev@example.com",
                        "email": "dev@example.com",
                        "authMode": "Google Account",
                        "plan": "Antigravity",
                        "source": "WSL Debian",
                    },
                ),
            ),
            (done(0, b""), ("error", None)),
            (done(1, b""), ("error", None)),
            (done(0, b"Signed in as: not-an-email\n"), ("error", None)),
            (subprocess.TimeoutExpired("wsl.exe", 8.0), ("error", None)),
        )
        with mock.patch("openbill.wsl.find_wsl_agy_binary", return_value="/usr/bin/agy"):
            for effect, expected in cases:
                with mock.patch("openbill.wsl._run_wsl", side_effect=[effect]):
                    self.assertEqual(probe_wsl_agy_account("Debian", with_status=True), expected)

    def test_stopped_distro_is_never_touched_for_identity(self) -> None:
        cfg = OpenBillConfig(
            node_id="pc",
            node_name="PC",
            node_role="pc",
            cache_db_path=str(self.root / "cache.db"),
            wsl_enabled=True,
            wsl_distros=["Debian"],
        )
        with (
            mock.patch("openbill.wsl.platform.system", return_value="Windows"),
            mock.patch("openbill.wsl.list_running_wsl_distros", return_value=set()),
            mock.patch("openbill.wsl.read_wsl_antigravity_account") as read_account,
            mock.patch("openbill.wsl.probe_wsl_agy_account") as probe_account,
            mock.patch("openbill.wsl._run_wsl") as run_wsl,
        ):
            sync_wsl_nodes(self.store, cfg, live_quotas=True, wake_wsl=False)
        read_account.assert_not_called()
        probe_account.assert_not_called()
        run_wsl.assert_not_called()

    def test_probe_wsl_agy_account_runs_status_and_fails_closed(self) -> None:
        ok = subprocess.CompletedProcess([], 0, b"Signed in as: cli@example.com\n", b"")
        bad = subprocess.CompletedProcess([], 1, b"Signed in as: cli@example.com\n", b"")
        with mock.patch("openbill.wsl.find_wsl_agy_binary", return_value="/usr/bin/agy"):
            with mock.patch("openbill.wsl._run_wsl", return_value=ok) as run:
                self.assertEqual(probe_wsl_agy_account("Debian")["email"], "cli@example.com")
            run.assert_called_once_with(
                ["-d", "Debian", "--exec", "/usr/bin/agy", "remote-control", "status"], timeout=8.0
            )
            for effect in ([bad], subprocess.TimeoutExpired("wsl.exe", 8.0), OSError("no wsl")):
                with mock.patch("openbill.wsl._run_wsl", side_effect=effect):
                    self.assertIsNone(probe_wsl_agy_account("Debian"))


class TestWslCodexMonitoring(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home_root = self.root / "home"
        self.user_home = self.home_root / "dev"
        self.codex_sessions = self.user_home / ".codex" / "sessions"
        self.codex_archived = self.user_home / ".codex" / "archived_sessions"
        self.brain = self.user_home / ".gemini" / "antigravity-cli" / "brain"
        self.store = UsageStore(self.root / "cache.db")
        self.addCleanup(self.store.close)
        self.cfg = OpenBillConfig(
            node_id="pc",
            node_name="PC",
            node_role="pc",
            cache_db_path=str(self.root / "cache.db"),
            live_probes_enabled=False,
            wsl_enabled=True,
            wsl_distros=["Debian"],
        )

    def _write_codex_session(
        self,
        path: Path,
        *,
        session_id: str = "sess-wsl-codex-1",
        ts: str = "2026-12-26T10:05:00Z",
        effort: str = "high",
        tool_name: str = "shell_command",
        used_5h: float = 22.0,
        used_weekly: float = 11.0,
        input_tokens: int = 2000,
        cached_input_tokens: int = 500,
        output_tokens: int = 300,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(
                {
                    "timestamp": ts,
                    "type": "session_meta",
                    "payload": {
                        "id": session_id,
                        "cwd": "/mnt/d/My Files/Personal Project/OpenBill",
                        "model_provider": "openai",
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": ts,
                    "type": "turn_context",
                    "payload": {
                        "model": "gpt-5.1-codex",
                        "cwd": "/mnt/d/My Files/Personal Project/OpenBill",
                        "reasoning_effort": effort,
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": ts,
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": tool_name,
                        "arguments": "{}",
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": ts,
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": input_tokens,
                                "cached_input_tokens": cached_input_tokens,
                                "output_tokens": output_tokens,
                                "reasoning_output_tokens": 50,
                                "total_tokens": input_tokens + output_tokens,
                            },
                            "last_token_usage": {
                                "input_tokens": input_tokens,
                                "cached_input_tokens": cached_input_tokens,
                                "output_tokens": output_tokens,
                                "reasoning_output_tokens": 50,
                                "total_tokens": input_tokens + output_tokens,
                            },
                        },
                        "rate_limits": {
                            "plan_type": "plus",
                            "primary": {
                                "used_percent": used_5h,
                                "window_minutes": 300,
                                "resets_at": "2026-12-26T15:00:00Z",
                            },
                            "secondary": {
                                "used_percent": used_weekly,
                                "window_minutes": 10080,
                                "resets_at": "2027-01-02T10:00:00Z",
                            },
                        },
                    },
                }
            ),
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _write_agy_transcript(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "step_index": 0,
                            "type": "USER_INPUT",
                            "created_at": "2026-12-26T10:00:00Z",
                            "content": "Check WSL",
                        }
                    ),
                    json.dumps(
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-26T10:01:00Z",
                            "model": "gemini-helium-medium",
                            "input_tokens": 1000,
                            "cache_read_tokens": 200,
                            "output_tokens": 100,
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    def _get_node_providers(self) -> list[dict]:
        node = next(n for n in self.store.get_pushed_nodes() if n["node_id"] == "wsl-debian")
        return json.loads(node["quotas_json"])["providers"]

    def test_discover_wsl_codex_dirs_checked_finds_sessions_and_archived(self) -> None:
        self.codex_sessions.mkdir(parents=True)
        self.codex_archived.mkdir(parents=True)
        with mock.patch("openbill.wsl._wsl_home_roots", return_value=(self.home_root,)):
            user, dirs, complete = discover_wsl_codex_dirs_checked("Debian")
        self.assertEqual(user, "dev")
        self.assertTrue(complete)
        self.assertEqual(dirs, [self.codex_sessions, self.codex_archived])

    def test_sync_ingests_codex_sessions_diagnostics_and_local_log_quota(self) -> None:
        session_file = self.codex_sessions / "2026" / "12" / "rollout-1.jsonl"
        self._write_codex_session(session_file)
        with (
            mock.patch("openbill.wsl.platform.system", return_value="Windows"),
            mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
            mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [])),
            mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=("dev", [self.codex_sessions])),
        ):
            res = sync_wsl_nodes(self.store, self.cfg, live_quotas=False)

        self.assertEqual(len(res), 1)
        self.assertTrue(res[0]["hasData"])
        self.assertEqual(res[0]["eventsSynced"], 1)

        ev_rows = self.store._conn.execute(
            "SELECT event_id, agent, provider, model, reasoning_effort FROM pushed_events WHERE node_id = ?",
            ("wsl-debian",),
        ).fetchall()
        self.assertEqual(len(ev_rows), 1)
        self.assertEqual(ev_rows[0]["agent"], "codex")
        self.assertEqual(ev_rows[0]["provider"], "openai")
        self.assertEqual(ev_rows[0]["reasoning_effort"], "high")

        diag_rows = self.store._conn.execute(
            "SELECT event_id, diagnostics_json FROM pushed_event_diagnostics WHERE node_id = ?",
            ("wsl-debian",),
        ).fetchall()
        self.assertEqual(len(diag_rows), 1)
        self.assertIn("shell_command", diag_rows[0]["diagnostics_json"])

        providers = self._get_node_providers()
        self.assertEqual([p["agent"] for p in providers], ["codex"])
        codex_card = providers[0]
        self.assertEqual(codex_card["source"], "local_log")
        self.assertTrue(codex_card["available"])
        self.assertEqual(codex_card["plan"], "Plus")
        self.assertEqual(codex_card["account"]["label"], "WSL Debian (dev)")
        self.assertEqual(codex_card["fiveHour"]["usedPercent"], 22.0)
        self.assertEqual(codex_card["weekly"]["usedPercent"], 11.0)
        self.assertEqual(codex_card["windowStats"]["activeProviders"], ["openai"])
        self.assertEqual(codex_card["windowStats"]["last30dTurns"], 1)

    def test_incremental_sync_skips_unchanged_codex_and_preserves_quota_windows(self) -> None:
        session_file = self.codex_sessions / "rollout-1.jsonl"
        self._write_codex_session(session_file, used_5h=33.0, used_weekly=15.0)
        with (
            mock.patch("openbill.wsl.platform.system", return_value="Windows"),
            mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
            mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [])),
            mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=("dev", [self.codex_sessions])),
        ):
            res1 = sync_wsl_nodes(self.store, self.cfg, live_quotas=False)
            with mock.patch("openbill.wsl.parse_codex_file") as mock_parse:
                res2 = sync_wsl_nodes(self.store, self.cfg, live_quotas=False)

        self.assertEqual(res1[0]["filesUpdated"], 1)
        self.assertEqual(res2[0]["filesUpdated"], 0)
        mock_parse.assert_not_called()

        codex_card = self._get_node_providers()[0]
        self.assertEqual(codex_card["source"], "local_log")
        self.assertEqual(codex_card["fiveHour"]["usedPercent"], 33.0)
        self.assertEqual(codex_card["weekly"]["usedPercent"], 15.0)
        self.assertEqual(codex_card["windowStats"]["last30dTurns"], 1)

    def test_deleting_codex_file_prunes_codex_without_affecting_agy(self) -> None:
        agy_tr = self.brain / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
        self._write_agy_transcript(agy_tr)
        codex_file = self.codex_sessions / "rollout-prune.jsonl"
        self._write_codex_session(codex_file)

        with (
            mock.patch("openbill.wsl.platform.system", return_value="Windows"),
            mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
            mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [self.brain])),
            mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=(None, [])),
            mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=("dev", [self.codex_sessions])),
        ):
            sync_wsl_nodes(self.store, self.cfg, live_quotas=False)
            codex_file.unlink()
            res2 = sync_wsl_nodes(self.store, self.cfg, live_quotas=False)

        self.assertEqual(res2[0]["filesPruned"], 1)
        agents = [
            r["agent"]
            for r in self.store._conn.execute(
                "SELECT agent FROM pushed_events WHERE node_id = ? ORDER BY agent",
                ("wsl-debian",),
            ).fetchall()
        ]
        self.assertEqual(agents, ["agy"])

    def test_agy_only_distro_emits_only_agy_card(self) -> None:
        agy_tr = self.brain / "conv-only-agy" / ".system_generated" / "logs" / "transcript.jsonl"
        self._write_agy_transcript(agy_tr)
        with (
            mock.patch("openbill.wsl.platform.system", return_value="Windows"),
            mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
            mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [self.brain])),
            mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=(None, [])),
            mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=("dev", [])),
        ):
            sync_wsl_nodes(self.store, self.cfg, live_quotas=False)

        providers = self._get_node_providers()
        self.assertEqual([p["agent"] for p in providers], ["agy"])

    def test_codex_only_distro_emits_only_codex_card(self) -> None:
        codex_file = self.codex_sessions / "rollout-only-codex.jsonl"
        self._write_codex_session(codex_file)
        with (
            mock.patch("openbill.wsl.platform.system", return_value="Windows"),
            mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
            mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [])),
            mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=("dev", [self.codex_sessions])),
        ):
            res = sync_wsl_nodes(self.store, self.cfg, live_quotas=False)

        self.assertTrue(res[0]["scanComplete"])
        providers = self._get_node_providers()
        self.assertEqual([p["agent"] for p in providers], ["codex"])
        self.assertEqual(providers[0]["source"], "local_log")
        self.assertEqual(providers[0]["agent"], "codex")

    def test_codex_user_preferred_over_agy_fallback_user(self) -> None:
        codex_file = self.codex_sessions / "rollout-codex-user.jsonl"
        self._write_codex_session(codex_file)
        with (
            mock.patch("openbill.wsl.platform.system", return_value="Windows"),
            mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
            mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("other-user", [])),
            mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=("codex-user", [self.codex_sessions])),
        ):
            res = sync_wsl_nodes(self.store, self.cfg, live_quotas=False)

        self.assertTrue(res[0]["scanComplete"])
        codex_card = self._get_node_providers()[0]
        self.assertEqual(codex_card["account"]["label"], "WSL Debian (codex-user)")

    def test_older_rate_limits_does_not_overwrite_newer_cached_local_log_and_corrupt_file_degrades(self) -> None:
        newer_file = self.codex_sessions / "rollout-newer.jsonl"
        self._write_codex_session(
            newer_file,
            session_id="sess-newer",
            ts="2026-12-26T12:00:00Z",
            used_5h=40.0,
            used_weekly=20.0,
        )
        with (
            mock.patch("openbill.wsl.platform.system", return_value="Windows"),
            mock.patch("openbill.wsl.list_running_wsl_distros", return_value={"Debian"}),
            mock.patch("openbill.wsl.discover_wsl_brain_dirs", return_value=("dev", [])),
            mock.patch("openbill.wsl.discover_wsl_codex_dirs", return_value=("dev", [self.codex_sessions])),
        ):
            sync_wsl_nodes(self.store, self.cfg, live_quotas=False)

            older_file = self.codex_sessions / "rollout-older.jsonl"
            self._write_codex_session(
                older_file,
                session_id="sess-older",
                ts="2026-12-26T09:00:00Z",
                used_5h=5.0,
                used_weekly=2.0,
            )
            res_older = sync_wsl_nodes(self.store, self.cfg, live_quotas=False)
            self.assertTrue(res_older[0]["scanComplete"])
            codex_card = self._get_node_providers()[0]
            self.assertEqual(codex_card["fiveHour"]["usedPercent"], 40.0)
            self.assertEqual(codex_card["weekly"]["usedPercent"], 20.0)

            # Corrupt/unreadable file degrades scanComplete and skips pruning without crashing
            bad_file = self.codex_sessions / "rollout-bad.jsonl"
            bad_file.write_text("{corrupt\n", encoding="utf-8")
            with mock.patch("openbill.wsl.parse_codex_file", side_effect=OSError("unreadable")):
                res_bad = sync_wsl_nodes(self.store, self.cfg, live_quotas=False)
            self.assertFalse(res_bad[0]["scanComplete"])
            self.assertEqual(res_bad[0]["filesPruned"], 0)
            ev_count = self.store._conn.execute(
                "SELECT COUNT(*) FROM pushed_events WHERE node_id = ? AND agent = ?",
                ("wsl-debian", "codex"),
            ).fetchone()[0]
            self.assertEqual(ev_count, 2)


if __name__ == "__main__":
    unittest.main()
