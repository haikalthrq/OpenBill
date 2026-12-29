"""Unit tests for all 5 quota payload parsers (OpenMausBot CLI protocol formats)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openbill.config import OpenBillConfig
from openbill.quotas import (
    QuotaManager,
    parse_antigravity_usage_payload,
    parse_claude_account,
    parse_claude_usage_payload,
    parse_codex_account,
    parse_codex_usage_payload,
    parse_omp_history_payload,
    parse_opencode_usage_payload,
    read_antigravity_local_account,
)
from openbill.storage import UsageStore


class TestQuotaParsers(unittest.TestCase):
    def test_parse_claude_usage(self) -> None:
        raw = {
            "subscription_type": "pro",
            "rate_limits_available": True,
            "rate_limits": {
                "five_hour": {"utilization": 100, "utilization_precise": 99.6, "resets_at": "2026-12-24T21:40:00+00:00"},
                "seven_day": {"utilization": 90, "utilization_precise": 89.8, "resets_at": "2026-12-28T02:00:00+00:00"},
            },
        }
        parsed = parse_claude_usage_payload(raw)
        assert parsed is not None
        self.assertEqual(parsed["plan"], "Pro")
        self.assertEqual(parsed["fiveHour"]["usedPercent"], 99.6)
        self.assertEqual(parsed["weekly"]["usedPercent"], 89.8)
        self.assertEqual(parsed["fiveHour"]["resetsAt"], "2026-12-24T21:40:00Z")

    def test_parse_codex_usage_rpc_and_local(self) -> None:
        rpc = {
            "rateLimits": {
                "limitId": "codex",
                "planType": "plus",
                "primary": {"usedPercent": 39, "windowDurationMins": 300, "resetsAt": 1798160114},
                "secondary": {"usedPercent": 54, "windowDurationMins": 10080, "resetsAt": 1798521617},
                "credits": {"hasCredits": True, "unlimited": False},
            }
        }
        parsed = parse_codex_usage_payload(rpc)
        assert parsed is not None
        self.assertEqual(parsed["plan"], "Plus")
        self.assertEqual(parsed["fiveHour"]["usedPercent"], 39.0)
        self.assertEqual(parsed["weekly"]["remainingPercent"], 46.0)
        self.assertTrue(parsed["codexCredits"])

    def test_parse_antigravity_usage_multi_group(self) -> None:
        raw = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"window": "weekly", "remaining_fraction": 0.30, "reset_time": "2026-12-31T06:24:50Z"},
                                {"window": "5h", "remaining_fraction": 0.85, "reset_time": "2026-12-25T01:53:49Z"},
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"window": "weekly", "remaining_fraction": 1.0},
                                {"window": "5h", "remaining_fraction": 1.0},
                            ],
                        },
                    ]
                },
            },
        }
        parsed = parse_antigravity_usage_payload(raw)
        assert parsed is not None
        self.assertEqual(parsed["weekly"]["usedPercent"], 70.0)
        self.assertEqual(parsed["fiveHour"]["usedPercent"], 15.0)
        self.assertEqual(len(parsed["groups"]), 2)

    def test_parse_opencode_go_usage(self) -> None:
        raw = {"data": {"go": {"rolling": {"percent": 22.5, "resetsAt": "2026-12-25T05:00:00Z"}, "weekly": {"percent": 40}, "monthly": {"percent": 15}}}}
        parsed = parse_opencode_usage_payload(raw)
        assert parsed is not None
        self.assertEqual(parsed["plan"], "Go")
        self.assertEqual(parsed["fiveHour"]["usedPercent"], 22.5)
        self.assertEqual(parsed["weekly"]["usedPercent"], 40.0)
        self.assertEqual(parsed["extra"][0]["label"], "Monthly")

    def test_parse_omp_history(self) -> None:
        recs = [
            {
                "provider": "google-antigravity",
                "payload_json": json.dumps({
                    "provider": "google-antigravity",
                    "email": "user@example.com",
                    "limits": [
                        {"limit_id": "g:daily", "label": "Daily", "window_label": "Daily", "used_fraction": 0.5, "resets_at": 1798160114000},
                        {"limit_id": "g:weekly", "label": "Weekly", "window_label": "Weekly", "used_fraction": 0.2, "resets_at": 1798521617000},
                    ],
                }),
            }
        ]
        parsed = parse_omp_history_payload(recs)
        assert parsed is not None
        self.assertEqual(parsed["fiveHour"]["usedPercent"], 50.0)
        self.assertEqual(parsed["weekly"]["usedPercent"], 20.0)
        self.assertEqual(parsed["account"]["email"], "user@example.com")
        self.assertEqual(parsed["groups"][0]["account"], "user@example.com")

    def test_account_parsers_and_persistent_quota_cache(self) -> None:
        ca = parse_claude_account({"email": "dev@example.com", "organization": "dev@example.com's Organization", "subscriptionType": "Claude Pro"})
        assert ca is not None
        self.assertEqual(ca["email"], "dev@example.com")
        self.assertIsNone(ca["org"])  # avoids redundant "<email>'s Organization"

        xa = parse_codex_account({"account": {"type": "chatgpt", "email": "codex@example.com", "planType": "plus"}})
        assert xa is not None
        self.assertEqual(xa["email"], "codex@example.com")
        self.assertEqual(xa["authMode"], "ChatGPT OAuth")

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "cache.db"
            store = UsageStore(db)
            cached_claude = parse_claude_usage_payload(
                {"subscription_type": "pro", "rate_limits_available": True, "rate_limits": {"five_hour": {"utilization": 42, "resets_at": "2026-12-30T10:00:00Z"}}},
                account=ca,
            )
            store.upsert_quota_cache("claude", "ok", json.dumps(cached_claude), 1798180000000)

            cfg = OpenBillConfig(node_id="pc", node_name="PC", node_role="pc", live_probes_enabled=False, cache_db_path=str(db))
            qm = QuotaManager(store, cfg)
            rep = qm.get_quotas(live_override=False, async_mode=True)
            by_ag = {p["agent"]: p for p in rep["providers"]}
            self.assertEqual(by_ag["claude"]["fiveHour"]["usedPercent"], 42.0)
            self.assertEqual(by_ag["claude"]["account"]["email"], "dev@example.com")
            self.assertEqual(by_ag["opencode"]["billingKind"], "api")
            self.assertEqual(by_ag["opencode"]["source"], "api_usage")
            self.assertEqual(by_ag["ohmypi"]["billingKind"], "api")
            self.assertEqual(by_ag["ohmypi"]["source"], "api_usage")
            store.close()

    def test_read_antigravity_local_account_ignores_gemini_cli_and_uses_native_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
            # Stale Gemini CLI google_accounts.json must be ignored completely
            (home / ".gemini" / "google_accounts.json").write_text(
                json.dumps({"active": "stale-gemini-cli@example.com"}), encoding="utf-8"
            )
            env = {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "APPDATA": str(home / "AppData" / "Roaming"),
                "XDG_CONFIG_HOME": str(home / ".config"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertIsNone(read_antigravity_local_account())

                # Desktop app_storage.json (Windows/macOS/Linux unified session) wins over stale google_accounts.json
                app_dir = home / "AppData" / "Roaming" / "Antigravity"
                app_dir.mkdir(parents=True)
                (app_dir / "app_storage.json").write_text(
                    json.dumps({"agy.onboarding.lastLoginUsername": "desktop-agy@example.com"}),
                    encoding="utf-8",
                )
                (home / ".gemini" / "antigravity-unified-session").write_text("", encoding="utf-8")
                acc = read_antigravity_local_account()
                assert acc is not None
                self.assertEqual(acc["email"], "desktop-agy@example.com")
                self.assertEqual(acc["authMode"], "Google Account")

                # Unified session marker: standalone unified token beats legacy CLI token
                (home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
                    json.dumps({"token": "SECRET-DO-NOT-LEAK", "id_token_email": "legacy-cli@example.com"}),
                    encoding="utf-8",
                )
                (home / ".gemini" / "jetski-standalone-oauth-token-unified").write_text(
                    json.dumps({"token": "SECRET-DO-NOT-LEAK", "unified": True, "id_token_email": "unified@example.com"}),
                    encoding="utf-8",
                )
                acc_unified = read_antigravity_local_account()
                assert acc_unified is not None
                self.assertEqual(acc_unified["email"], "unified@example.com")
                self.assertNotIn("SECRET-DO-NOT-LEAK", json.dumps(acc_unified))

                # Without unified-session marker (e.g. headless Linux VPS CLI + remote SSH standalone token):
                # legacy CLI token takes precedence over remote jetski standalone token
                (home / ".gemini" / "antigravity-unified-session").unlink()
                acc_cli = read_antigravity_local_account()
                assert acc_cli is not None
                self.assertEqual(acc_cli["email"], "legacy-cli@example.com")

                # CLI unified token takes top priority in both modes
                (home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token-unified").write_text(
                    json.dumps({"token": "SECRET", "unified": True, "id_token_email": "cli-unified@example.com"}),
                    encoding="utf-8",
                )
                acc_cli_u = read_antigravity_local_account()
                assert acc_cli_u is not None
                self.assertEqual(acc_cli_u["email"], "cli-unified@example.com")


if __name__ == "__main__":
    unittest.main()
