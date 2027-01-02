"""End-to-end tests for built-in session authentication (Opsi 3) and PC Auto-Push -> VPS Hub ingest."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from openbill.config import OpenBillConfig
from openbill.parsers.base import UsageEvent
from openbill.pusher import push_once
from openbill.quotas import QuotaManager
from openbill.server import create_server
from openbill.storage import UsageStore


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def _req(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict | None = None,
) -> tuple[int, dict[str, str], str]:
    hdrs = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, dict(exc.headers.items()), exc.read().decode("utf-8", errors="replace")
        finally:
            exc.close()


class TestAuthAndPushIngest(unittest.TestCase):
    def test_vps_hub_auth_and_pc_auto_push_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            now_ms = int(time.time() * 1000)

            # 1. Start VPS Hub with built-in password login + ingest Bearer token
            vps_cfg = OpenBillConfig(
                node_id="vps",
                node_name="VPS (uni-studio)",
                node_role="vps",
                host="127.0.0.1",
                port=0,
                dashboard_password="my-strong-test-password",
                ingest_token="ingest-secret-123",
                live_probes_enabled=False,
                wsl_enabled=False,
                agy_profiles_enabled=False, codex_profiles_enabled=False,  # hermetic: ignore host ~/.agy-profiles
                cache_db_path=str(Path(td) / "vps.db"),
                config_path=str(Path(td) / "vps.json"),
            )
            vps_srv = create_server(vps_cfg, mode="hub", auto_sync=False)
            vps_srv.hub._last_local_sync_ms = now_ms
            vps_srv.store.replace_file_events(
                "claude",
                "vps.jsonl",
                1,
                100,
                now_ms,
                [
                    UsageEvent(
                        event_id="v1",
                        agent="claude",
                        provider="anthropic",
                        model="claude-sonnet-5-5",
                        project_key="vps-service",
                        project_name="VPS Service",
                        project_path="/srv/vps-service",
                        session_id="vs1",
                        ts_ms=now_ms - 120_000,
                        input_tokens=4000,
                        cache_read_tokens=10000,
                        cache_write_tokens=0,
                        output_tokens=600,
                        reasoning_tokens=0,
                        cost_usd=0.024,
                        cost_source="estimated",
                        billing_mode="plan",
                        source_file="vps.jsonl",
                    )
                ],
            )
            vps_port = vps_srv.server_address[1]
            vps_url = f"http://127.0.0.1:{vps_port}"
            threading.Thread(target=vps_srv.serve_forever, daemon=True).start()

            try:
                # Unauthenticated browser hits "/" -> 302 redirect to /login
                st, hdrs, _ = _req(f"{vps_url}/")
                self.assertEqual(st, 302)
                self.assertEqual(hdrs.get("Location"), "/login")

                # Login page & styles.css are reachable without cookie
                st_l, _, login_html = _req(f"{vps_url}/login")
                self.assertEqual(st_l, 200)
                self.assertIn("login-password", login_html)

                # Unauthenticated API returns 401
                st_api, _, _ = _req(f"{vps_url}/api/dashboard?node=all")
                self.assertEqual(st_api, 401)

                # Wrong password returns 401
                st_bad, _, _ = _req(f"{vps_url}/api/auth/login", method="POST", body={"password": "wrong"})
                self.assertEqual(st_bad, 401)

                # Correct password sets HttpOnly Secure cookie (when X-Forwarded-Proto: https)
                st_ok, ok_hdrs, _ = _req(
                    f"{vps_url}/api/auth/login",
                    method="POST",
                    headers={"X-Forwarded-Proto": "https"},
                    body={"password": "my-strong-test-password"},
                )
                self.assertEqual(st_ok, 200)
                set_cookie = ok_hdrs.get("Set-Cookie") or ""
                self.assertIn("openbill_session=", set_cookie)
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("Secure", set_cookie)
                cookie_pair = set_cookie.split(";", 1)[0]

                # Ingest without Bearer token MUST fail 401
                st_ing_no, _, _ = _req(f"{vps_url}/api/v1/ingest", method="POST", body={"nodeId": "pc", "events": []})
                self.assertEqual(st_ing_no, 401)

                # 2. Simulate PC Auto-Push via push_once (gzipped + Bearer token)
                pc_cfg = OpenBillConfig(
                    node_id="pc",
                    node_name="PC (Laptop)",
                    node_role="pc",
                    live_probes_enabled=False,
                    wsl_enabled=False,
                    agy_profiles_enabled=False, codex_profiles_enabled=False,  # hermetic: ignore host ~/.agy-profiles
                    cache_db_path=str(Path(td) / "pc.db"),
                    config_path=str(Path(td) / "pc.json"),
                )
                pc_store = UsageStore(pc_cfg.cache_db_path)
                try:
                    pc_store.replace_file_events(
                        "codex",
                        "pc.jsonl",
                        1,
                        100,
                        now_ms,
                        [
                            UsageEvent(
                                event_id="p1",
                                agent="codex",
                                provider="openai",
                                model="gpt-6.2-sol",
                                project_key="openbill",
                                project_name="OpenBill",
                                project_path=r"D:\My Files\Personal Project\OpenBill",
                                session_id="ps1",
                                ts_ms=now_ms - 30_000,
                                input_tokens=8000,
                                cache_read_tokens=20000,
                                cache_write_tokens=0,
                                output_tokens=1000,
                                reasoning_tokens=0,
                                cost_usd=0.04,
                                cost_source="estimated",
                                billing_mode="plan",
                                source_file="pc.jsonl",
                                reasoning_effort="HIGH",
                            )
                        ],
                    )
                    pc_quotas = QuotaManager(pc_store, pc_cfg)
                    # Avoid scanning real host logs during unit test
                    import openbill.pusher as pusher_mod
                    orig_sync = pusher_mod.sync_all_agents
                    pusher_mod.sync_all_agents = lambda s, c: {"elapsedMs": 0.1, "agents": {}}
                    try:
                        res1 = push_once(pc_store, pc_cfg, pc_quotas, target_url=vps_url, token="ingest-secret-123", live_quotas=False)
                        self.assertTrue(res1["ok"])
                        self.assertEqual(res1["eventsPushed"], 1)
                        # Idempotent second push must not duplicate events on Hub
                        res2 = push_once(pc_store, pc_cfg, pc_quotas, target_url=vps_url, token="ingest-secret-123", live_quotas=False)
                        self.assertTrue(res2["ok"])
                        pushed = vps_srv.store.query_pushed_events(node_id="pc")
                        self.assertEqual(pushed[0]["reasoning_effort"], "high")
                    finally:
                        pusher_mod.sync_all_agents = orig_sync
                finally:
                    pc_store.close()

                # 3. Authenticated browser sees BOTH VPS and pushed PC nodes cleanly separated!
                st_all, _, raw_all = _req(f"{vps_url}/api/dashboard?node=all&range=7d", headers={"Cookie": cookie_pair})
                self.assertEqual(st_all, 200)
                d_all = json.loads(raw_all)
                self.assertEqual(d_all["totals"]["turns"], 2)  # 1 VPS + 1 PC (no duplicate!)
                self.assertEqual(len(d_all["nodes"]), 2)
                self.assertTrue(d_all["settings"]["authEnabled"])

                _, _, raw_pc = _req(f"{vps_url}/api/dashboard?node=pc&range=7d", headers={"Cookie": cookie_pair})
                d_pc = json.loads(raw_pc)
                self.assertEqual(d_pc["totals"]["turns"], 1)
                self.assertEqual(d_pc["groups"][0]["name"], "OpenBill")

                _, _, raw_vps = _req(f"{vps_url}/api/dashboard?node=vps&range=7d", headers={"Cookie": cookie_pair})
                d_vps = json.loads(raw_vps)
                self.assertEqual(d_vps["totals"]["turns"], 1)
                self.assertEqual(d_vps["groups"][0]["name"], "VPS Service")

                # Quotas endpoint merges VPS local + PC pushed quotas (5 + 5 = 10)
                st_q, _, raw_q = _req(f"{vps_url}/api/quotas?node=all&live=0&async=1", headers={"Cookie": cookie_pair})
                self.assertEqual(st_q, 200)
                self.assertEqual(len(json.loads(raw_q)["providers"]), 10)

                # Logout clears cookie
                st_out, out_hdrs, _ = _req(f"{vps_url}/api/auth/logout", method="POST", headers={"Cookie": cookie_pair})
                self.assertEqual(st_out, 200)
                self.assertIn("Max-Age=0", out_hdrs.get("Set-Cookie") or "")
            finally:
                vps_srv.shutdown()
                vps_srv.server_close()
                vps_srv.store.close()

    def test_login_rate_limiting(self) -> None:
        from openbill.auth import MAX_FAILED_ATTEMPTS, SessionAuth

        auth = SessionAuth("correct-pw")
        for _ in range(MAX_FAILED_ATTEMPTS):
            ok, limited, _ = auth.attempt_login("wrong", "203.0.113.10")
            self.assertFalse(ok)
            self.assertFalse(limited)
        ok, limited, _ = auth.attempt_login("correct-pw", "203.0.113.10")
        self.assertFalse(ok)
        self.assertTrue(limited)


if __name__ == "__main__":
    unittest.main()
