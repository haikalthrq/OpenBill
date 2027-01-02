"""Phase 0 regression and validation tests for capability registry, nullability, privacy, and cost basis."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openbill.aggregator import HubAggregator, _aggregate_totals
from openbill.capabilities import (
    FLAG_CACHE_READ_UNREPORTED,
    FLAG_CACHE_WRITE_UNAVAILABLE,
    FLAG_CACHE_WRITE_UNREPORTED,
    FLAG_REASONING_UNAVAILABLE,
    FLAG_REASONING_UNREPORTED,
    STATUS_ESTIMATED,
    STATUS_MEASURED,
    STATUS_UNKNOWN,
    STATUS_UNAVAILABLE,
    classify_cost_basis,
    export_capability_registry,
    get_engine_capabilities,
    normalize_engine,
    resolve_quota_group,
)
from openbill.config import OpenBillConfig, load_config
from openbill.parsers.antigravity import parse_antigravity_transcript
from openbill.parsers.claude import parse_claude_file
from openbill.parsers.codex import parse_codex_file
from openbill.parsers.ohmypi import parse_omp_session_file
from openbill.parsers.opencode import parse_opencode_db
from openbill.pusher import sanitize_quota_payload_for_hub
from openbill.quotas import QuotaManager, sanitize_probe_error
from openbill.storage import UsageStore


def _flags_set(raw_flags: str | None) -> set[str]:
    if not raw_flags:
        return set()
    return {tok.strip() for tok in raw_flags.split(",") if tok.strip()}


class TestCapabilityRegistry(unittest.TestCase):
    """1. Provider capability registry and unknown engine graceful degradation."""

    def test_known_engines_report_expected_statuses(self) -> None:
        agy_tx = get_engine_capabilities("antigravity", "transcript")
        self.assertTrue(agy_tx["known"])
        self.assertTrue(agy_tx["ingested_by_parser"])
        self.assertEqual(agy_tx["metrics"]["input_tokens"], STATUS_MEASURED)
        self.assertEqual(agy_tx["metrics"]["cache_read_tokens"], STATUS_MEASURED)
        self.assertEqual(agy_tx["metrics"]["cache_write_tokens"], STATUS_UNAVAILABLE)
        self.assertEqual(agy_tx["metrics"]["reasoning_tokens"], STATUS_UNAVAILABLE)
        self.assertEqual(agy_tx["metrics"]["reasoning_effort"], STATUS_ESTIMATED)
        self.assertEqual(agy_tx["metrics"]["cost_reporting"], STATUS_UNAVAILABLE)

        agy_cli = get_engine_capabilities("antigravity", "cli_json")
        self.assertTrue(agy_cli["known"])
        self.assertFalse(agy_cli["ingested_by_parser"])
        self.assertEqual(agy_cli["metrics"]["reasoning_tokens"], STATUS_MEASURED)
        self.assertEqual(agy_cli["metrics"]["cache_write_tokens"], STATUS_UNKNOWN)
        self.assertEqual(agy_cli["metrics"]["reasoning_effort"], STATUS_ESTIMATED)
        self.assertEqual(agy_cli["metrics"]["cost_reporting"], STATUS_UNAVAILABLE)

        claude = get_engine_capabilities("claude")
        self.assertTrue(claude["known"])
        self.assertEqual(claude["metrics"]["cache_write_ttl_split"], STATUS_MEASURED)
        self.assertEqual(claude["metrics"]["reasoning_tokens"], STATUS_MEASURED)
        self.assertEqual(claude["metrics"]["context_window"], STATUS_UNAVAILABLE)
        self.assertEqual(claude["metrics"]["cost_reporting"], STATUS_MEASURED)

        codex = get_engine_capabilities("codex")
        self.assertTrue(codex["known"])
        self.assertEqual(codex["metrics"]["context_window"], STATUS_MEASURED)
        self.assertEqual(codex["metrics"]["cache_write_ttl_split"], STATUS_UNAVAILABLE)
        self.assertEqual(codex["metrics"]["cost_reporting"], STATUS_UNAVAILABLE)

        opencode = get_engine_capabilities("opencode")
        self.assertTrue(opencode["known"])
        self.assertEqual(opencode["metrics"]["reasoning_tokens"], STATUS_MEASURED)
        self.assertEqual(opencode["metrics"]["quota_visibility"], STATUS_ESTIMATED)
        self.assertEqual(opencode["metrics"]["context_window"], STATUS_UNAVAILABLE)
        self.assertEqual(opencode["metrics"]["cost_reporting"], STATUS_MEASURED)

        ohmypi = get_engine_capabilities("ohmypi")
        self.assertTrue(ohmypi["known"])
        self.assertEqual(ohmypi["metrics"]["context_window"], STATUS_MEASURED)
        self.assertEqual(ohmypi["metrics"]["cache_write_ttl_split"], STATUS_UNAVAILABLE)
        self.assertEqual(ohmypi["metrics"]["quota_visibility"], STATUS_MEASURED)
        self.assertEqual(ohmypi["metrics"]["cost_reporting"], STATUS_MEASURED)

    def test_profile_prefixes_normalize_cleanly(self) -> None:
        self.assertEqual(normalize_engine("agy:agy2"), "antigravity")
        self.assertEqual(normalize_engine("antigravity:work"), "antigravity")
        self.assertEqual(normalize_engine("codex:work"), "codex")
        self.assertEqual(normalize_engine("omp"), "ohmypi")
        self.assertTrue(get_engine_capabilities("agy:agy2")["known"])
        self.assertEqual(get_engine_capabilities("agy:agy2")["engine"], "antigravity")
        self.assertTrue(get_engine_capabilities("codex:work")["known"])
        self.assertEqual(get_engine_capabilities("codex:work")["engine"], "codex")

    def test_agy_alias_normalizes_and_reports_capabilities(self) -> None:
        self.assertEqual(normalize_engine("agy"), "antigravity")
        agy_caps = get_engine_capabilities("agy")
        self.assertTrue(agy_caps["known"])
        self.assertEqual(agy_caps["metrics"]["reasoning_tokens"], "unavailable")

    def test_unknown_engine_degrades_gracefully(self) -> None:
        for agent in ("future-ai-cli", None, ""):
            caps = get_engine_capabilities(agent)
            self.assertFalse(caps["known"], msg=f"expected known=False for {agent!r}")
            self.assertFalse(caps["ingested_by_parser"])
            self.assertTrue(caps["metrics"])
            for metric, status in caps["metrics"].items():
                self.assertEqual(
                    status,
                    STATUS_UNKNOWN,
                    msg=f"expected unknown for {agent!r}.{metric}, got {status!r}",
                )

    def test_export_capability_registry_is_json_serializable(self) -> None:
        registry = export_capability_registry()
        serialized = json.dumps(registry)
        decoded = json.loads(serialized)
        self.assertEqual(
            set(decoded["statuses"]),
            {STATUS_MEASURED, STATUS_UNAVAILABLE, STATUS_ESTIMATED, STATUS_UNKNOWN},
        )
        for key in (
            "antigravity:transcript",
            "antigravity:cli_json",
            "claude:jsonl",
            "codex:rollout",
            "opencode:sqlite",
            "ohmypi:jsonl",
        ):
            self.assertIn(key, decoded["engines"])
            self.assertTrue(decoded["engines"][key]["known"])


class TestQuotaGroupAndCostBasis(unittest.TestCase):
    """2. Quota group attribution and cost basis separation."""

    def test_quota_group_prevents_cross_provider_misattribution(self) -> None:
        agy_claude = resolve_quota_group(
            "antigravity",
            provider="anthropic",
            model="claude-opus-5-6",
            billing_mode="plan",
        )
        self.assertEqual(agy_claude["quota_group"], "antigravity")

        agy_profile = resolve_quota_group(
            "agy:agy2",
            provider="anthropic",
            model="claude-sonnet-5-6",
            billing_mode="plan",
        )
        self.assertEqual(agy_profile["quota_group"], "antigravity")

        claude_plan = resolve_quota_group(
            "claude",
            provider="anthropic",
            model="claude-opus-5-6",
            billing_mode="plan",
        )
        self.assertEqual(claude_plan["quota_group"], "claude")

        codex_api = resolve_quota_group(
            "codex",
            provider="openai",
            model="gpt-6.3-astra",
            billing_mode="api",
        )
        self.assertEqual(codex_api["quota_group"], "api_metered")

    def test_agy_alias_quota_group_plan_and_api(self) -> None:
        agy_plan = resolve_quota_group(
            "agy",
            provider="anthropic",
            model="claude-opus-5-6",
            billing_mode="plan",
        )
        self.assertEqual(agy_plan["quota_group"], "antigravity")

        agy_api = resolve_quota_group(
            "agy",
            provider="anthropic",
            model="claude-opus-5-6",
            billing_mode="api",
        )
        self.assertEqual(agy_api["quota_group"], "antigravity")

    def test_classify_cost_basis_separates_estimated_from_actual(self) -> None:
        self.assertEqual(classify_cost_basis("api", "reported"), "actual_billed")
        self.assertEqual(classify_cost_basis("api", "estimated"), "api_estimated")
        self.assertNotEqual(classify_cost_basis("api", "estimated"), "actual_billed")
        self.assertEqual(classify_cost_basis("plan", "estimated"), "plan_equivalent")
        self.assertEqual(classify_cost_basis("api", "unpriced"), "unpriced")


class TestParserNullabilityFlags(unittest.TestCase):
    """3. Five-parser distinction between explicit 0, unavailable, and unreported."""

    def test_antigravity_nullability_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tx_path = Path(tmp) / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            tx_path.parent.mkdir(parents=True)
            lines = [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-10-01T10:00:00Z",
                    "content": "synthetic prompt",
                },
                {
                    "step_index": 1,
                    "created_at": "2026-10-01T10:00:05Z",
                    "model": "gemini-2.5-pro",
                    "input_tokens": 100,
                    "output_tokens": 20,
                },
                {
                    "step_index": 2,
                    "created_at": "2026-10-01T10:00:10Z",
                    "model": "gemini-2.5-pro",
                    "input_tokens": 120,
                    "cache_read_tokens": 0,
                    "output_tokens": 25,
                },
            ]
            tx_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            events = parse_antigravity_transcript(tx_path)
            self.assertEqual(len(events), 2)
            by_req = {e.request_id: _flags_set(e.data_quality_flags) for e in events}

            omitted_flags = by_req["conv-1:1"]
            self.assertIn(FLAG_REASONING_UNAVAILABLE, omitted_flags)
            self.assertIn(FLAG_CACHE_WRITE_UNAVAILABLE, omitted_flags)
            self.assertIn(FLAG_CACHE_READ_UNREPORTED, omitted_flags)

            zero_flags = by_req["conv-1:2"]
            self.assertIn(FLAG_REASONING_UNAVAILABLE, zero_flags)
            self.assertIn(FLAG_CACHE_WRITE_UNAVAILABLE, zero_flags)
            self.assertNotIn(FLAG_CACHE_READ_UNREPORTED, zero_flags)

    def test_claude_nullability_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "project-slug" / "session-1.jsonl"
            path.parent.mkdir(parents=True)
            lines = [
                {
                    "timestamp": "2026-10-01T10:00:00Z",
                    "cwd": "/work/synthetic-proj",
                    "requestId": "req-omitted",
                    "message": {
                        "id": "msg-omitted",
                        "model": "claude-sonnet-4-5",
                        "usage": {"input_tokens": 100, "output_tokens": 20},
                    },
                },
                {
                    "timestamp": "2026-10-01T10:00:05Z",
                    "cwd": "/work/synthetic-proj",
                    "requestId": "req-zero",
                    "message": {
                        "id": "msg-zero",
                        "model": "claude-sonnet-4-5",
                        "usage": {
                            "input_tokens": 120,
                            "cache_read_input_tokens": 0,
                            "cache_creation_input_tokens": 0,
                            "output_tokens": 25,
                            "output_tokens_details": {"thinking_tokens": 0},
                        },
                    },
                },
            ]
            path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            events = parse_claude_file(path)
            self.assertEqual(len(events), 2)
            by_req = {e.request_id: _flags_set(e.data_quality_flags) for e in events}

            self.assertTrue(
                {FLAG_REASONING_UNREPORTED, FLAG_CACHE_WRITE_UNREPORTED, FLAG_CACHE_READ_UNREPORTED}
                <= by_req["req-omitted"]
            )
            self.assertNotIn(FLAG_REASONING_UNREPORTED, by_req["req-zero"])
            self.assertNotIn(FLAG_CACHE_WRITE_UNREPORTED, by_req["req-zero"])
            self.assertNotIn(FLAG_CACHE_READ_UNREPORTED, by_req["req-zero"])

    def test_codex_last_token_usage_nullability_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rollout-last.jsonl"
            lines = [
                {
                    "type": "session_meta",
                    "payload": {"id": "sess-codex-last", "cwd": "/work/synthetic-proj"},
                },
                {"type": "turn_context", "payload": {"model": "gpt-5"}},
                {
                    "type": "event_msg",
                    "timestamp": "2026-10-01T10:00:00Z",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": 100,
                                "output_tokens": 20,
                                "total_tokens": 120,
                            }
                        },
                    },
                },
                {"type": "turn_context", "payload": {"model": "gpt-5"}},
                {
                    "type": "event_msg",
                    "timestamp": "2026-10-01T10:00:05Z",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": 120,
                                "cached_input_tokens": 0,
                                "cache_write_input_tokens": 0,
                                "output_tokens": 25,
                                "reasoning_output_tokens": 0,
                                "total_tokens": 145,
                            }
                        },
                    },
                },
            ]
            path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            events, _ = parse_codex_file(path)
            self.assertEqual(len(events), 2)
            omitted_flags = _flags_set(events[0].data_quality_flags)
            zero_flags = _flags_set(events[1].data_quality_flags)

            self.assertTrue(
                {FLAG_REASONING_UNREPORTED, FLAG_CACHE_WRITE_UNREPORTED, FLAG_CACHE_READ_UNREPORTED}
                <= omitted_flags
            )
            self.assertNotIn(FLAG_REASONING_UNREPORTED, zero_flags)
            self.assertNotIn(FLAG_CACHE_WRITE_UNREPORTED, zero_flags)
            self.assertNotIn(FLAG_CACHE_READ_UNREPORTED, zero_flags)

    def test_codex_total_token_usage_nullability_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rollout-total.jsonl"
            lines = [
                {
                    "type": "session_meta",
                    "payload": {"id": "sess-codex-total", "cwd": "/work/synthetic-proj"},
                },
                {"type": "turn_context", "payload": {"model": "gpt-5"}},
                {
                    "type": "event_msg",
                    "timestamp": "2026-10-01T10:00:00Z",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 100,
                                "output_tokens": 20,
                                "total_tokens": 120,
                            }
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "timestamp": "2026-10-01T10:00:05Z",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 220,
                                "cached_input_tokens": 0,
                                "cache_write_input_tokens": 0,
                                "output_tokens": 45,
                                "reasoning_output_tokens": 0,
                                "total_tokens": 265,
                            }
                        },
                    },
                },
            ]
            path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            events, _ = parse_codex_file(path)
            self.assertEqual(len(events), 2)
            omitted_flags = _flags_set(events[0].data_quality_flags)
            zero_flags = _flags_set(events[1].data_quality_flags)

            self.assertTrue(
                {FLAG_REASONING_UNREPORTED, FLAG_CACHE_WRITE_UNREPORTED, FLAG_CACHE_READ_UNREPORTED}
                <= omitted_flags
            )
            self.assertNotIn(FLAG_REASONING_UNREPORTED, zero_flags)
            self.assertNotIn(FLAG_CACHE_WRITE_UNREPORTED, zero_flags)
            self.assertNotIn(FLAG_CACHE_READ_UNREPORTED, zero_flags)

    def test_opencode_nullability_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "opencode.db"
            con = sqlite3.connect(db_path)
            try:
                con.execute(
                    "CREATE TABLE session (id TEXT PRIMARY KEY, time_created INTEGER, directory TEXT)"
                )
                con.execute(
                    "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)"
                )
                con.execute(
                    "INSERT INTO session (id, time_created, directory) VALUES (?, ?, ?)",
                    ("sess-oc", 1760000000000, "/work/synthetic-proj"),
                )
                con.execute(
                    "INSERT INTO message (id, session_id, time_created, data) VALUES (?, ?, ?, ?)",
                    (
                        "m-omitted",
                        "sess-oc",
                        1760000001000,
                        json.dumps(
                            {
                                "modelID": "claude-sonnet-4-5",
                                "providerID": "anthropic",
                                "time": {"created": 1760000001000},
                                "tokens": {"input": 100, "output": 20},
                            }
                        ),
                    ),
                )
                con.execute(
                    "INSERT INTO message (id, session_id, time_created, data) VALUES (?, ?, ?, ?)",
                    (
                        "m-zero",
                        "sess-oc",
                        1760000002000,
                        json.dumps(
                            {
                                "modelID": "claude-sonnet-4-5",
                                "providerID": "anthropic",
                                "time": {"created": 1760000002000},
                                "tokens": {
                                    "input": 120,
                                    "output": 25,
                                    "reasoning": 0,
                                    "cache": {"read": 0, "write": 0},
                                },
                            }
                        ),
                    ),
                )
                con.commit()
            finally:
                con.close()

            events = parse_opencode_db(db_path)
            self.assertEqual(len(events), 2)
            by_id = {e.event_id: _flags_set(e.data_quality_flags) for e in events}

            self.assertTrue(
                {FLAG_REASONING_UNREPORTED, FLAG_CACHE_WRITE_UNREPORTED, FLAG_CACHE_READ_UNREPORTED}
                <= by_id["opencode:m-omitted"]
            )
            self.assertNotIn(FLAG_REASONING_UNREPORTED, by_id["opencode:m-zero"])
            self.assertNotIn(FLAG_CACHE_WRITE_UNREPORTED, by_id["opencode:m-zero"])
            self.assertNotIn(FLAG_CACHE_READ_UNREPORTED, by_id["opencode:m-zero"])

    def test_ohmypi_nullability_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "omp-session.jsonl"
            lines = [
                {"type": "session", "id": "sess-omp", "cwd": "/work/synthetic-proj"},
                {
                    "type": "message",
                    "id": "e-omitted",
                    "timestamp": "2026-10-01T10:00:00Z",
                    "message": {
                        "model": "claude-sonnet-4-5",
                        "provider": "anthropic",
                        "usage": {"input": 100, "output": 20},
                    },
                },
                {
                    "type": "message",
                    "id": "e-zero",
                    "timestamp": "2026-10-01T10:00:05Z",
                    "message": {
                        "model": "claude-sonnet-4-5",
                        "provider": "anthropic",
                        "usage": {
                            "input": 120,
                            "cacheRead": 0,
                            "cacheWrite": 0,
                            "output": 25,
                            "reasoningTokens": 0,
                        },
                    },
                },
            ]
            path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            events = parse_omp_session_file(path)
            self.assertEqual(len(events), 2)
            by_req = {e.request_id: _flags_set(e.data_quality_flags) for e in events}

            self.assertTrue(
                {FLAG_REASONING_UNREPORTED, FLAG_CACHE_WRITE_UNREPORTED, FLAG_CACHE_READ_UNREPORTED}
                <= by_req["e-omitted"]
            )
            self.assertNotIn(FLAG_REASONING_UNREPORTED, by_req["e-zero"])
            self.assertNotIn(FLAG_CACHE_WRITE_UNREPORTED, by_req["e-zero"])
            self.assertNotIn(FLAG_CACHE_READ_UNREPORTED, by_req["e-zero"])


class TestHubPrivacyAndSanitization(unittest.TestCase):
    """4. Hub privacy, error sanitization, and account identity redaction."""

    def test_sanitize_probe_error_redacts_secrets_and_categorizes(self) -> None:
        raw = (
            "Traceback (most recent call last):\n"
            r"  File C:\Users\alice\.secret\key failed for alice@example.com "
            "with Authorization: Bearer sk-secret123"
        )
        sanitized = sanitize_probe_error(RuntimeError(raw))
        self.assertIsNotNone(sanitized)
        for leak in (r"C:\Users", "alice", ".secret", "sk-secret123", "example.com", "Traceback"):
            self.assertNotIn(leak.lower(), sanitized.lower())

        self.assertEqual(
            sanitize_probe_error(subprocess.TimeoutExpired(cmd=["cli"], timeout=5)),
            "Probe timed out",
        )
        self.assertEqual(
            sanitize_probe_error(FileNotFoundError("cli binary missing")),
            "CLI not installed",
        )
        self.assertEqual(
            sanitize_probe_error(RuntimeError("HTTP 401 unauthorized")),
            "Authentication required",
        )
        self.assertEqual(
            sanitize_probe_error(json.JSONDecodeError("Expecting value", "{bad", 1)),
            "Invalid probe response",
        )

    def test_sanitize_quota_payload_for_hub_privacy_and_immutability(self) -> None:
        raw_payload = {
            "last_error": "top-level secret",
            "stderr": "raw stderr",
            "stdout": "raw stdout",
            "project_path": r"C:\Users\alice\proj",
            "providers": [
                {
                    "agent": "claude",
                    "staleError": "HTTP 401 unauthorized for alice@example.com Bearer sk-secret123",
                    "note": r"failed reading C:\Users\alice\.secret\key",
                    "last_error": "provider secret",
                    "stderr": "provider stderr",
                    "stdout": "provider stdout",
                    "project_path": "/home/alice/repo",
                    "account": {
                        "email": "alice@example.com",
                        "name": "Alice Synthetic",
                        "org": "Example Org",
                    },
                }
            ],
        }
        snapshot = copy.deepcopy(raw_payload)

        preserved = sanitize_quota_payload_for_hub(raw_payload, redact_account_identity=False)
        self.assertEqual(raw_payload, snapshot)
        self.assertIsNotNone(preserved)
        for forbidden in ("last_error", "stderr", "stdout", "project_path"):
            self.assertNotIn(forbidden, preserved)
            self.assertNotIn(forbidden, preserved["providers"][0])
        card = preserved["providers"][0]
        self.assertEqual(card["staleError"], "Authentication required")
        self.assertNotIn("alice", card["note"].lower())
        self.assertNotIn(".secret", card["note"].lower())
        self.assertEqual(card["account"]["email"], "alice@example.com")

        redacted_a = sanitize_quota_payload_for_hub(raw_payload, redact_account_identity=True)
        redacted_b = sanitize_quota_payload_for_hub(raw_payload, redact_account_identity=True)
        self.assertEqual(raw_payload, snapshot)
        acct_a = redacted_a["providers"][0]["account"]
        acct_b = redacted_b["providers"][0]["account"]
        self.assertEqual(acct_a, acct_b)
        for field in ("email", "name", "org"):
            self.assertRegex(acct_a[field], r"^acct:[0-9a-f]{8}$")
            self.assertNotIn("alice", acct_a[field].lower())
            self.assertNotIn("example", acct_a[field].lower())

    def test_load_config_respects_redact_hub_identity_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "missing-openbill.json"
            with patch.dict(os.environ, {"OPENBILL_REDACT_HUB_ACCOUNT_IDENTITY": "1"}, clear=False):
                cfg_on = load_config(cfg_path)
            self.assertTrue(cfg_on.redact_hub_account_identity)
            self.assertTrue(cfg_on.to_public_dict()["redactHubAccountIdentity"])

            with patch.dict(os.environ, {"OPENBILL_REDACT_HUB_ACCOUNT_IDENTITY": "0"}, clear=False):
                cfg_off = load_config(cfg_path)
            self.assertFalse(cfg_off.redact_hub_account_identity)
            self.assertFalse(cfg_off.to_public_dict()["redactHubAccountIdentity"])

    def test_complete_identity_redaction_strips_all_at_and_labels(self) -> None:
        payload = {
            "providers": [
                {
                    "agent": "codex",
                    "account": {
                        "email": "primary@example.com",
                        "label": "primary@example.com",
                        "name": "Alice Synthetic",
                        "org": "Example Org",
                        "sub": "sub-alice-123",
                        "emails": ["a@example.com", "b@example.com"],
                    },
                    "groups": [
                        {
                            "name": "pool1",
                            "account": {
                                "email": "g@example.com",
                                "label": "g@example.com",
                            },
                        }
                    ],
                    "extra": [
                        {
                            "provider": "x",
                            "account": {
                                "email": "x@example.com",
                                "label": "WSL Debian (alice)",
                            },
                        }
                    ],
                }
            ]
        }

        sanitized = sanitize_quota_payload_for_hub(payload, redact_account_identity=True)
        serialized = json.dumps(sanitized)
        self.assertNotIn("@", serialized)
        self.assertNotIn("alice", serialized.lower())

    def test_wsl_error_field_is_sanitized(self) -> None:
        payload = {
            "providers": [
                {
                    "agent": "claude",
                    "error": "WSL probe failed: FileNotFoundError: /home/alice/.secret/token",
                }
            ]
        }

        sanitized = sanitize_quota_payload_for_hub(payload)
        err = sanitized["providers"][0]["error"]
        self.assertIsNotNone(err)
        self.assertNotIn("alice", err.lower())
        self.assertNotIn(".secret", err.lower())
        self.assertIn(err, {"CLI not installed", "Probe failed (error)"})

    def test_sanitize_probe_error_preserves_legitimate_notes_and_rejects_path_model(self) -> None:
        preserved_notes = [
            "WSL Debian transcript estimate (no live quota reading yet)",
            "API-based usage \u00b7 top model: qwen-task-1",
            "API-based usage \u00b7 top model: claude-sonnet-4@20250514",
            "CLI returned no active subscription quota",
            "Probe skipped: profile directories resolve outside the profile",
        ]
        for note in preserved_notes:
            self.assertEqual(sanitize_probe_error(note), note)

        path_model_note = sanitize_probe_error("API-based usage \u00b7 top model: /srv/alice/secret.gguf")
        self.assertIsNotNone(path_model_note)
        self.assertNotIn("/srv/alice/secret.gguf", path_model_note)

    def test_full_payload_model_leakage_regression(self) -> None:
        payload = {
            "providers": [
                {
                    "agent": "opencode",
                    "note": "API-based usage \u00b7 top model: alice@example.com",
                    "windowStats": {
                        "topModel": "/srv/alice/secret.gguf",
                        "topModels": [
                            {"model": "alice@example.com", "tokens": 100},
                            {"model": "/srv/alice/secret.gguf", "tokens": 50},
                            {"model": "claude-sonnet-4@20250514", "tokens": 200},
                            {"model": "qwen-task-1", "tokens": 300},
                        ],
                    },
                }
            ]
        }

        sanitized = sanitize_quota_payload_for_hub(payload, redact_account_identity=True)
        serialized = json.dumps(sanitized)
        self.assertNotIn("alice@example.com", serialized)
        self.assertNotIn("/srv/alice/secret.gguf", serialized)
        self.assertNotIn("alice", serialized.lower())
        self.assertIn("claude-sonnet-4@20250514", serialized)
        self.assertIn("qwen-task-1", serialized)


class TestAggregatorCostBasisAndCapabilities(unittest.TestCase):
    """5. Aggregator cost-basis separation, quality-flag counts, and capabilities export."""

    def test_aggregate_totals_cost_basis_and_quality_flags(self) -> None:
        events = [
            {
                "node_id": "test-node",
                "agent": "claude",
                "session_id": "s1",
                "project_key": "proj-a",
                "input_tokens": 100,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 20,
                "reasoning_tokens": 0,
                "billing_mode": "api",
                "cost_source": "reported",
                "cost_usd": 1.25,
                "data_quality_flags": f"{FLAG_REASONING_UNREPORTED},{FLAG_CACHE_WRITE_UNREPORTED}",
            },
            {
                "node_id": "test-node",
                "agent": "antigravity",
                "session_id": "s2",
                "project_key": "proj-a",
                "input_tokens": 200,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 40,
                "reasoning_tokens": 0,
                "billing_mode": "api",
                "cost_source": "estimated",
                "cost_usd": 2.50,
                "data_quality_flags": f"{FLAG_REASONING_UNAVAILABLE},{FLAG_CACHE_WRITE_UNAVAILABLE}",
            },
        ]

        totals = _aggregate_totals(events)
        self.assertAlmostEqual(totals["actualBilledUsd"], 1.25, places=4)
        self.assertEqual(totals["actualBilledTurns"], 1)
        self.assertAlmostEqual(totals["apiEstimatedUsd"], 2.50, places=4)
        self.assertEqual(totals["apiEstimatedTurns"], 1)
        self.assertEqual(totals["reasoningUnavailableTurns"], 1)
        self.assertEqual(totals["reasoningUnreportedTurns"], 1)
        self.assertEqual(totals["cacheWriteUnavailableTurns"], 1)
        self.assertEqual(totals["cacheWriteUnreportedTurns"], 1)

    def test_build_dashboard_exposes_capabilities_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cache.db"
            cfg = OpenBillConfig(
                node_id="synthetic-node",
                node_name="Synthetic Node",
                node_role="pc",
                cache_db_path=str(db_path),
                live_probes_enabled=False,
                wsl_enabled=False,
                agy_profiles_enabled=False,
                codex_profiles_enabled=False,
            )
            store = UsageStore(str(db_path))
            try:
                quotas = QuotaManager(store, cfg)
                agg = HubAggregator(store, cfg, quotas)
                with patch.object(agg, "ensure_local_synced", return_value={}):
                    dashboard = agg.build_dashboard(force=True, include_quotas=False)

                self.assertIn("capabilities", dashboard)
                self.assertEqual(dashboard["capabilities"], export_capability_registry())
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
