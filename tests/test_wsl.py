"""Unit and integration tests for Windows WSL Antigravity CLI monitoring & anti-wake policy."""

from __future__ import annotations

import json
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
from openbill.wsl import _decode_wsl_output, _parse_distro_lines, probe_wsl_agy_quota, sync_wsl_nodes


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
                    mock.patch("openbill.wsl.probe_wsl_agy_quota", return_value=fake_wsl_quota),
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


if __name__ == "__main__":
    unittest.main()
