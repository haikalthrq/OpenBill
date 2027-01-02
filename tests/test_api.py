"""End-to-end tests for PC Hub + Headless VPS Collector separation, Bearer auth, and CSV export."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from openbill.config import OpenBillConfig, RemoteNodeConfig
from openbill.parsers.base import UsageEvent
from openbill.server import create_server


def _req(url: str, *, method: str = "GET", token: str = "", body: dict | None = None) -> tuple[int, str]:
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
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read().decode("utf-8", errors="replace")
        finally:
            exc.close()


class TestHubAndVpsCollector(unittest.TestCase):
    def test_pc_hub_and_vps_collector_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            now_ms = int(time.time() * 1000)

            # 1. Start Headless VPS Collector with Bearer token auth
            vps_cfg = OpenBillConfig(
                node_id="vps-1",
                node_name="VPS Prod",
                node_role="vps",
                host="127.0.0.1",
                port=0,
                collector_token="secret-vps-token",
                live_probes_enabled=False,
                wsl_enabled=False,
                agy_profiles_enabled=False, codex_profiles_enabled=False,  # hermetic: ignore host ~/.agy-profiles
                cache_db_path=str(Path(td) / "vps.db"),
                config_path=str(Path(td) / "vps.json"),
            )
            vps_srv = create_server(vps_cfg, mode="collector", auto_sync=False)
            vps_srv.hub._last_local_sync_ms = now_ms  # Prevent touching real host files during unit test
            vps_srv.store.replace_file_events(
                "claude",
                "vps-mock.jsonl",
                1,
                100,
                now_ms,
                [
                    UsageEvent(
                        event_id="vps-e1",
                        agent="claude",
                        provider="anthropic",
                        model="claude-sonnet-5-5",
                        project_key="api-backend",
                        project_name="API Backend",
                        project_path="/srv/secret-path/api-backend",
                        session_id="s1",
                        ts_ms=now_ms - 60_000,
                        input_tokens=10_000,
                        cache_read_tokens=40_000,
                        cache_write_tokens=0,
                        output_tokens=2_000,
                        reasoning_tokens=0,
                        cost_usd=0.072,
                        cost_source="estimated",
                        billing_mode="plan",
                        source_file="vps-mock.jsonl",
                    )
                ],
            )
            vps_port = vps_srv.server_address[1]
            t_vps = threading.Thread(target=vps_srv.serve_forever, daemon=True)
            t_vps.start()

            # 2. Start PC Hub connected to VPS Collector
            pc_cfg = OpenBillConfig(
                node_id="pc-main",
                node_name="Main PC",
                node_role="pc",
                host="127.0.0.1",
                port=0,
                live_probes_enabled=False,
                wsl_enabled=False,
                agy_profiles_enabled=False, codex_profiles_enabled=False,  # hermetic: ignore host ~/.agy-profiles
                cache_db_path=str(Path(td) / "pc.db"),
                config_path=str(Path(td) / "pc.json"),
                remote_nodes=[
                    RemoteNodeConfig(
                        id="vps-1",
                        name="VPS Prod",
                        role="vps",
                        url=f"http://127.0.0.1:{vps_port}",
                        token="secret-vps-token",
                    )
                ],
            )
            pc_srv = create_server(pc_cfg, mode="hub", auto_sync=False)
            pc_srv.hub._last_local_sync_ms = now_ms
            pc_srv.store.replace_file_events(
                "codex",
                "pc-mock.jsonl",
                1,
                100,
                now_ms,
                [
                    UsageEvent(
                        event_id="pc-e1",
                        agent="codex",
                        provider="openai",
                        model="gpt-6.2-sol",
                        project_key="openbill",
                        project_name="OpenBill",
                        project_path=r"D:\My Files\Personal Project\OpenBill",
                        session_id="s2",
                        ts_ms=now_ms - 30_000,
                        input_tokens=5_000,
                        cache_read_tokens=15_000,
                        cache_write_tokens=0,
                        output_tokens=1_000,
                        reasoning_tokens=0,
                        cost_usd=0.031,
                        cost_source="estimated",
                        billing_mode="plan",
                        source_file="pc-mock.jsonl",
                    )
                ],
            )
            pc_port = pc_srv.server_address[1]
            t_pc = threading.Thread(target=pc_srv.serve_forever, daemon=True)
            t_pc.start()

            try:
                # Unauthorized collector request must be rejected (401)
                st_unauth, _ = _req(f"http://127.0.0.1:{vps_port}/api/v1/collector/events")
                self.assertEqual(st_unauth, 401)

                # Collector strips absolute file paths for privacy
                st_auth, raw_auth = _req(f"http://127.0.0.1:{vps_port}/api/v1/collector/events", token="secret-vps-token")
                self.assertEqual(st_auth, 200)
                auth_data = json.loads(raw_auth)
                self.assertEqual(auth_data["events"][0]["project_path"], "")

                # Hub: All nodes returns both PC & VPS (2 turns) + byModel/byProvider/topModels
                st_all, raw_all = _req(f"http://127.0.0.1:{pc_port}/api/dashboard?node=all&range=7d")
                self.assertEqual(st_all, 200)
                d_all = json.loads(raw_all)
                self.assertEqual(d_all["totals"]["turns"], 2)
                self.assertEqual(len(d_all["nodes"]), 2)
                self.assertTrue(all(n["online"] for n in d_all["nodes"]))
                self.assertEqual(len(d_all["byModel"]), 2)
                self.assertEqual(len(d_all["byProvider"]), 2)
                self.assertEqual(len(d_all["availableModels"]), 2)
                self.assertTrue(all("topModels" in g and len(g["topModels"]) >= 1 for g in d_all["groups"]))

                # Hub: Model cross-filtering filters totals/groups while preserving byModel/availableModels
                st_mf, raw_mf = _req(f"http://127.0.0.1:{pc_port}/api/dashboard?node=all&range=7d&model=gpt-6.2-sol")
                self.assertEqual(st_mf, 200)
                d_mf = json.loads(raw_mf)
                self.assertEqual(d_mf["totals"]["turns"], 1)
                self.assertEqual(d_mf["groups"][0]["name"], "OpenBill")
                self.assertEqual(len(d_mf["byModel"]), 2)
                self.assertEqual(len(d_mf["availableModels"]), 2)

                # Hub: PC only returns 1 turn (OpenBill)
                _, raw_pc = _req(f"http://127.0.0.1:{pc_port}/api/dashboard?node=pc&range=7d")
                d_pc = json.loads(raw_pc)
                self.assertEqual(d_pc["totals"]["turns"], 1)
                self.assertEqual(d_pc["groups"][0]["name"], "OpenBill")

                # Hub: VPS only returns 1 turn (API Backend)
                _, raw_vps = _req(f"http://127.0.0.1:{pc_port}/api/dashboard?node=vps&range=7d")
                d_vps = json.loads(raw_vps)
                self.assertEqual(d_vps["totals"]["turns"], 1)
                self.assertEqual(d_vps["groups"][0]["name"], "API Backend")

                # Hub: Quotas endpoint works for both nodes
                st_q, raw_q = _req(f"http://127.0.0.1:{pc_port}/api/quotas?node=all&live=0")
                self.assertEqual(st_q, 200)
                dq = json.loads(raw_q)
                self.assertEqual(len(dq["providers"]), 10)  # 5 agents on PC + 5 agents on VPS

                # Hub: CSV export works
                st_csv, csv_body = _req(f"http://127.0.0.1:{pc_port}/api/export.csv?node=all&range=7d")
                self.assertEqual(st_csv, 200)
                self.assertIn("timestamp_utc,node_id", csv_body)
                self.assertIn("API Backend", csv_body)
                self.assertIn("OpenBill", csv_body)

                # Hub: Node connection test endpoint works
                st_t, raw_t = _req(
                    f"http://127.0.0.1:{pc_port}/api/nodes/test",
                    method="POST",
                    body={"url": f"http://127.0.0.1:{vps_port}", "token": "secret-vps-token"},
                )
                self.assertEqual(st_t, 200)
                self.assertTrue(json.loads(raw_t)["ok"])

                # Hub: HTML injects content-hash ?v= on CSS/JS & sets proper Cache-Control + gzip
                import gzip, re
                st_html, html_body = _req(f"http://127.0.0.1:{pc_port}/")
                self.assertEqual(st_html, 200)
                m_css = re.search(r'href="/styles\.css\?v=([0-9a-f]{10})"', html_body)
                m_js = re.search(r'src="/app\.js\?v=([0-9a-f]{10})"', html_body)
                self.assertIsNotNone(m_css)
                self.assertIsNotNone(m_js)
                ver = m_css.group(1)

                req_v = urllib.request.Request(f"http://127.0.0.1:{pc_port}/styles.css?v={ver}", headers={"Accept-Encoding": "gzip"})
                with urllib.request.urlopen(req_v, timeout=5) as resp_v:
                    self.assertIn("immutable", resp_v.headers.get("Cache-Control", ""))
                    self.assertEqual(resp_v.headers.get("Content-Encoding"), "gzip")
                    css_text = gzip.decompress(resp_v.read()).decode("utf-8")
                    self.assertIn(".model-viz-grid", css_text)

                req_unv = urllib.request.Request(f"http://127.0.0.1:{pc_port}/styles.css")
                with urllib.request.urlopen(req_unv, timeout=5) as resp_unv:
                    self.assertIn("no-cache", resp_unv.headers.get("Cache-Control", ""))
            finally:
                pc_srv.shutdown()
                pc_srv.server_close()
                pc_srv.store.close()
                vps_srv.shutdown()
                vps_srv.server_close()
                vps_srv.store.close()


    def test_web_app_js_has_no_undefined_jquery_dollar_calls(self) -> None:
        import re

        app_js = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(encoding="utf-8")
        has_dollar_def = re.search(r"\b(?:function|const|let|var)\s+\$\s*[=(]", app_js) is not None
        if not has_dollar_def:
            self.assertIsNone(
                re.search(r"(?<![\w$])\$\(", app_js),
                "web/app.js must not call $(...) when $ is not defined",
            )


if __name__ == "__main__":
    unittest.main()
