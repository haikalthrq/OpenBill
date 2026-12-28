"""Quota history, recent-burn and hybrid pacing tests (synthetic data only)."""

from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from openbill.config import OpenBillConfig
from openbill.pacing import (
    _parse_ms,
    _valid_ts_ms,
    compute_recent_burn,
    evaluate_window_pacing,
    extract_history_samples,
    quota_account_key,
)
from openbill.quotas import open_window, parse_codex_usage_payload
from openbill.server import create_server
from openbill.storage import UsageStore

MIN = 60_000
HOUR = 60 * MIN
DAY = 24 * HOUR
T0 = 1_800_000_000_000
ACCOUNT = {"email": "alice@example.com"}


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _sample(observed: int, used: float, *, node: str = "node-pc", resets: int | None = T0 + 5 * HOUR,
            key: str = "acct:codex:alice@example.com:::", kind: str = "5h") -> dict:
    return {
        "node_id": node,
        "agent": "codex",
        "account_key": key,
        "window_kind": kind,
        "observed_ms": observed,
        "used_percent": used,
        "resets_at_ms": resets,
        "source": "live_cli",
    }


class TestHistoryStore(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.store = UsageStore(Path(self._td.name) / "h.db")
        self.addCleanup(self.store.close)

    def _rows(self, **kw: object) -> list[dict]:
        kw = kw or {"node_id": "node-pc", "agent": "codex"}
        return self.store.query_quota_history(window_kind="5h", since_ms=0, **kw)

    def _rec(self, samples: list[dict]) -> int:
        # A fixed clock keeps retention independent of the day the tests run
        return self.store.record_quota_samples(samples, now_ms=max(s["observed_ms"] for s in samples))

    def test_dedupe_change_and_plateau(self) -> None:
        rec = self._rec
        self.assertEqual(rec([_sample(T0, 10)]), 1)
        self.assertEqual(rec([_sample(T0, 10)]), 0)
        self.assertEqual(rec([_sample(T0 - MIN, 50)]), 0)  # never backwards
        self.assertEqual(rec([_sample(T0 + 30_000, 10.001)]), 0)  # same canonical value
        self.assertEqual(rec([_sample(T0 + MIN, 10.01)]), 1)
        self.assertEqual(rec([_sample(T0 + 2 * MIN, 11)]), 1)
        self.assertEqual(rec([_sample(T0 + 3 * MIN, 11, resets=T0 + 5 * HOUR + 10 * MIN)]), 0)  # jitter
        self.assertEqual(rec([_sample(T0 + 3 * MIN, 11, resets=T0 + 10 * HOUR)]), 1)
        self.assertEqual(rec([_sample(T0 + 8 * MIN, 11, resets=T0 + 10 * HOUR)]), 1)  # plateau >= 5m
        self.assertEqual([r["observed_ms"] - T0 for r in self._rows()], [0, MIN, 2 * MIN, 3 * MIN, 8 * MIN])

    def test_invalid_rows_are_skipped_and_values_clamped(self) -> None:
        bad = [
            _sample(T0, float("nan")),
            _sample(T0, float("inf")),
            {**_sample(T0, 1), "window_kind": "monthly"},
            {**_sample(T0, 1), "observed_ms": 10**30},
            {"node_id": "node-pc"},
        ]
        self.assertEqual(self.store.record_quota_samples(bad, now_ms=T0), 0)
        self.assertEqual(self.store.record_quota_samples([_sample(T0 + DAY, 1)], now_ms=T0), 0)  # future clock
        self.assertEqual(self.store.record_quota_samples([_sample(T0, 140)], now_ms=T0), 1)
        self.assertEqual(self._rows()[0]["used_percent"], 100.0)

    def test_prunes_rows_older_than_retention(self) -> None:
        self._rec([_sample(T0, 10)])
        self._rec([_sample(T0 + 9 * DAY, 20)])
        self.assertEqual([r["used_percent"] for r in self._rows()], [20])

    def test_empty_batch_still_prunes(self) -> None:
        self._rec([_sample(T0, 10)])
        self.assertEqual(self.store.record_quota_samples([], now_ms=T0 + 10 * DAY), 0)
        self.assertEqual(self._rows(), [])

    def test_node_and_account_queries(self) -> None:
        self._rec([_sample(T0, 10), _sample(T0 + MIN, 12, node="node-vps")])
        self.assertEqual([r["node_id"] for r in self._rows()], ["node-pc"])
        merged = self._rows(account_key="acct:codex:alice@example.com:::")
        self.assertEqual([r["node_id"] for r in merged], ["node-pc", "node-vps"])

    def test_limit_keeps_newest_in_ascending_order(self) -> None:
        self._rec([_sample(T0 + i * MIN, i) for i in range(5)])
        rows = self._rows(node_id="node-pc", agent="codex", limit=2)
        self.assertEqual([r["used_percent"] for r in rows], [3, 4])

    def test_equal_timestamp_changed_usage_and_reset_are_corrected(self) -> None:
        rec = self._rec
        self.assertEqual(rec([_sample(T0, 10, resets=T0 + 5 * HOUR)]), 1)
        self.assertEqual(rec([_sample(T0, 10, resets=T0 + 5 * HOUR)]), 0)  # exact duplicate
        self.assertEqual(rec([_sample(T0, 12, resets=T0 + 5 * HOUR)]), 1)  # usage correction
        self.assertEqual(rec([_sample(T0, 12, resets=T0 + 6 * HOUR)]), 1)  # reset correction
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["used_percent"], rows[0]["resets_at_ms"]), (12.0, T0 + 6 * HOUR))

    def test_storage_rejects_boolean_invalid_identities_and_default_clock_future(self) -> None:
        bad = [
            {**_sample(T0, True)},
            {**_sample(T0, False)},
            {**_sample(T0, 5), "node_id": None},
            {**_sample(T0, 5), "agent": ""},
            {**_sample(T0, 5), "agent": "   "},
            {**_sample(T0, 5), "agent": "bad\ud800agent"},
            {**_sample(T0, 5), "account_key": None},
            {**_sample(T0, 5), "source": 123},
        ]
        self.assertEqual(self.store.record_quota_samples(bad, now_ms=T0), 0)
        future_ms = int(time.time() * 1000) + DAY
        self.assertEqual(self.store.record_quota_samples([_sample(future_ms, 5)]), 0)
        self.assertEqual(self._rows(), [])

    def test_existing_database_is_upgraded(self) -> None:
        path = Path(self._td.name) / "old.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE push_watermarks (target_url TEXT PRIMARY KEY, last_ts_ms INTEGER, last_push_ms INTEGER)")
        conn.commit()
        conn.close()
        store = UsageStore(path)
        try:
            self.assertEqual(store.record_quota_samples([_sample(T0, 1)], now_ms=T0), 1)
        finally:
            store.close()


class TestSamplesAndKeys(unittest.TestCase):
    def test_account_key(self) -> None:
        self.assertEqual(
            quota_account_key("node-pc", " Codex ", {"email": " Alice@Example.com ", "org": "Acme"}),
            '["acct2","codex","alice@example.com","acme","",""]',
        )
        self.assertEqual(quota_account_key("node-pc", "agy:Work ", None), '["node2","node-pc","agy:Work"]')
        self.assertEqual(quota_account_key("node-pc", "claude", {"email": "nope"}), '["node2","node-pc","claude"]')

    def test_account_key_has_no_delimiter_collisions(self) -> None:
        def key(**extra: str) -> str:
            return quota_account_key("node-pc", "codex", {**ACCOUNT, **extra})

        self.assertNotEqual(key(org="a:b", workspace="c"), key(org="a", workspace="b:c"))
        self.assertNotEqual(key(workspace="a:b", subscription="c"), key(workspace="a", subscription="b:c"))
        self.assertNotEqual(
            quota_account_key("a:b", "c", None), quota_account_key("a", "b:c", None)
        )

    def test_extract_filters_and_timestamps(self) -> None:
        card = {
            "nodeId": "node-pc", "agent": "codex", "billingKind": "subscription", "source": "live_cli",
            "observedAt": _iso(T0), "fiveHour": open_window(30, _iso(T0 + HOUR)),
            "weekly": {**open_window(40, _iso(T0 - HOUR)), "usedPercent": None},  # already elapsed
        }
        out = extract_history_samples([card], fallback_observed_ms=1)
        self.assertEqual([(s["window_kind"], s["used_percent"], s["observed_ms"]) for s in out], [("5h", 30.0, T0)])
        for override in ({"billingKind": "api"}, {"source": "estimated"}, {"source": "local-est"},
                         {"fiveHour": {**card["fiveHour"], "resetDue": True}}):
            self.assertEqual(extract_history_samples([{**card, **override}], fallback_observed_ms=1), [])
        wsl = {**card, "nodeRole": "wsl", "source": "live-cli", "fetchedAt": _iso(T0 - MIN)}
        self.assertEqual(extract_history_samples([wsl], fallback_observed_ms=1)[0]["observed_ms"], T0 - MIN)

    def test_window_duration_is_optional(self) -> None:
        self.assertNotIn("windowDurationSec", open_window(1, None))
        parsed = parse_codex_usage_payload(
            {"rateLimits": {"primary": {"usedPercent": 1, "windowDurationMins": 300}}}
        )
        self.assertEqual(parsed["fiveHour"]["windowDurationSec"], 18000)


class TestRecentBurn(unittest.TestCase):
    def _burn(self, samples: list[dict], used: float, *, kind: str = "5h", resets: int | None = T0 + 5 * HOUR):
        return compute_recent_burn(
            samples, window_kind=kind, current_used_percent=used,
            current_observed_ms=T0 + HOUR, current_resets_at_ms=resets,
        )

    def test_rate(self) -> None:
        burn = self._burn([_sample(T0 + 30 * MIN, 10), _sample(T0 + 45 * MIN, 15)], 20)
        self.assertEqual((burn["ratePerHour"], burn["deltaPercent"], burn["spanMs"]), (20.0, 10.0, 30 * MIN))
        self.assertEqual((burn["sampleCount"], burn["scope"]), (3, "node"))

    def test_idle_plateau(self) -> None:
        burn = self._burn([_sample(T0, 20), _sample(T0 + HOUR, 20)], 20)
        self.assertEqual((burn["deltaPercent"], burn["ratePerHour"], burn["sampleCount"]), (0.0, 0.0, 2))

    def test_reset_isolation(self) -> None:
        dropped = [_sample(T0, 80), _sample(T0 + 30 * MIN, 2)]
        self.assertEqual(self._burn(dropped, 7)["fromMs"], T0 + 30 * MIN)
        shifted = [_sample(T0, 1, resets=T0 + HOUR), _sample(T0 + 30 * MIN, 2)]
        self.assertEqual(self._burn(shifted, 7)["fromMs"], T0 + 30 * MIN)
        jitter = [_sample(T0, 1, resets=T0 + 5 * HOUR - 14 * MIN)]
        self.assertEqual(self._burn(jitter, 7)["fromMs"], T0)

    def test_minimum_span_and_lookback(self) -> None:
        self.assertIsNone(self._burn([], 7))
        self.assertIsNone(self._burn([_sample(T0 + 55 * MIN, 1)], 7))
        self.assertIsNone(self._burn([_sample(T0 + 35 * MIN, 1)], 7, kind="weekly"))
        self.assertIsNone(self._burn([_sample(T0 - HOUR, 1)], 7))  # outside the 90m lookback


    def test_missing_current_reset_does_not_cross_cycles(self) -> None:
        samples = [
            _sample(T0, 2, resets=T0 + 10 * MIN),
            _sample(T0 + 55 * MIN, 6, resets=T0 + 5 * HOUR),
            _sample(T0 + HOUR, 8, resets=None),
        ]
        self.assertIsNone(self._burn(samples, 8, resets=None))

    def test_missing_current_reset_adopts_the_newest_known_cycle(self) -> None:
        samples = [_sample(T0, 1, resets=T0 + 2 * HOUR), _sample(T0 + 30 * MIN, 2)]
        self.assertEqual(self._burn(samples, 7, resets=None)["fromMs"], T0 + 30 * MIN)

    def test_opposite_reset_jitter_does_not_bridge_cycles(self) -> None:
        ref = T0 + 5 * HOUR
        samples = [
            _sample(T0, 10, resets=ref - 14 * MIN),
            _sample(T0 + 55 * MIN, 14, resets=ref + 14 * MIN),
        ]
        self.assertIsNone(self._burn(samples, 15, resets=ref))
        # Boundary: exactly 15m apart stays within jitter; 15m + 1ms cuts the cycle
        exact = [_sample(T0, 10, resets=ref - 15 * MIN), _sample(T0 + 55 * MIN, 14, resets=ref)]
        self.assertIsNotNone(self._burn(exact, 15, resets=ref))
        over = [_sample(T0, 10, resets=ref - 15 * MIN - 1), _sample(T0 + 55 * MIN, 14, resets=ref)]
        self.assertIsNone(self._burn(over, 15, resets=ref))

    def test_non_finite_and_malformed_inputs(self) -> None:
        good = _sample(T0 + 30 * MIN, 10)
        for used in (float("nan"), float("inf"), -1.0, 101.0, True):
            with self.subTest(used=used):
                self.assertIsNone(self._burn([good], used))
        self.assertIsNone(
            compute_recent_burn(
                [good], window_kind="5h", current_used_percent=20,
                current_observed_ms=10**25, current_resets_at_ms=None,
            )
        )
        bad = [
            _sample(T0 + 40 * MIN, float("nan")),
            _sample(T0 + 41 * MIN, float("inf")),
            {**good, "observed_ms": float("nan")},
            {**good, "observed_ms": 10**25},
            {},
        ]
        burn = self._burn([good, *bad], 20)
        self.assertEqual((burn["fromMs"], burn["deltaPercent"], burn["sampleCount"]), (T0 + 30 * MIN, 10.0, 2))


class TestTimestampBounds(unittest.TestCase):
    def test_validator(self) -> None:
        self.assertEqual(_valid_ts_ms(T0), T0)
        for value in (True, None, "1", float("nan"), float("inf"), 0, 10**14, 10**25, 10**400):
            with self.subTest(value=str(value)[:20]):
                self.assertIsNone(_valid_ts_ms(value))
        self.assertIsNone(_valid_ts_ms(T0, max_ms=T0 - 1))


class TestPacing(unittest.TestCase):
    def _eval(self, left: float, remaining: int, kind: str = "weekly", **kw: object) -> dict:
        kw.setdefault("observed_ms", T0)
        return evaluate_window_pacing(
            window_kind=kind, left_pct=left, resets_at_ms=T0 + remaining, now_ms=T0, **kw
        )

    def test_extreme_duration_never_overflows(self) -> None:
        for bad_dur in (10**306, float("inf"), float("nan"), -10, 0, True, False):
            with self.subTest(dur=bad_dur):
                out = self._eval(90, HOUR, "5h", window_duration_sec=bad_dur)
                self.assertIn(out["tier"], ("safe", "normal", "low", "critical"))
                win = open_window(10, _iso(T0 + HOUR), window_duration_sec=bad_dur)
                self.assertNotIn("windowDurationSec", win)

    def test_real_world_scenarios(self) -> None:
        cases = [
            (15, 6 * HOUR, "weekly", 0.88, "normal", True),
            (30, 5 * DAY + 15 * HOUR, "weekly", 3.56, "critical", False),
            (60, 6 * DAY + 9 * HOUR, "weekly", 4.48, "critical", False),
            (43, 3 * HOUR + 18 * MIN, "5h", 1.68, "critical", False),
            (85, 4 * HOUR + 28 * MIN, "5h", 1.41, "low", False),
            (88, 3 * HOUR + 29 * MIN, "5h", 0.40, "safe", True),
        ]
        for left, remaining, kind, pace, tier, lasts in cases:
            with self.subTest(left=left, kind=kind):
                r = self._eval(left, remaining, kind)
                self.assertEqual((r["pace"], r["tier"], r["willLastFull"], r["method"]), (pace, tier, lasts, "window"))
        self.assertAlmostEqual(self._eval(30, 5 * DAY + 15 * HOUR)["runwayMs"] / HOUR, 14.14, places=1)
        self.assertAlmostEqual(self._eval(43, 3 * HOUR + 18 * MIN, "5h")["runwayMs"] / MIN, 77, delta=1)

    def test_warmup_and_thin_buffer(self) -> None:
        r = self._eval(97, 5 * HOUR - 5 * MIN, "5h")
        self.assertEqual((r["tier"], r["method"]), ("safe", "early"))
        self.assertEqual(self._eval(4, 2 * HOUR, "5h")["tier"], "critical")
        self.assertEqual(self._eval(0, 2 * MIN, "5h")["tier"], "critical")
        self.assertEqual(self._eval(100, 2 * HOUR, "5h")["tier"], "safe")

    def test_static_and_elapsed(self) -> None:
        r = evaluate_window_pacing(window_kind="5h", left_pct=40, resets_at_ms=None, observed_ms=None, now_ms=T0)
        self.assertEqual((r["tier"], r["method"], r["pace"]), ("low", "static", None))
        self.assertIsNone(self._eval(0, -MIN, "5h")["tier"])
        self.assertIsNone(self._eval(40, HOUR, "5h", reset_due=True)["tier"])

    def test_cached_snapshot_is_anchored_at_reading_time(self) -> None:
        anchored = self._eval(50, HOUR, "5h", observed_ms=T0 - 2 * HOUR)
        naive = self._eval(50, HOUR, "5h")
        self.assertEqual(anchored["pace"], 1.25)  # 50% in the 2h elapsed at reading time
        self.assertLess(naive["pace"], anchored["pace"])

    def test_cached_snapshot_projects_from_the_reading(self) -> None:
        live = self._eval(50, 3 * HOUR, "5h")
        cached = evaluate_window_pacing(
            window_kind="5h", left_pct=50, resets_at_ms=T0 + 3 * HOUR, observed_ms=T0, now_ms=T0 + 2 * HOUR
        )
        for field in ("pace", "projectedLeftAtReset", "budgetRatePerHour", "coverageRatio", "tier"):
            with self.subTest(field=field):
                self.assertEqual(cached[field], live[field])

    def test_hybrid_blending(self) -> None:
        def burn(rate: float, span: int, to_ms: int = T0) -> dict:
            return {"ratePerHour": rate, "spanMs": span, "toMs": to_ms}

        base = self._eval(88, 3 * HOUR + 29 * MIN, "5h")
        spike = self._eval(88, 3 * HOUR + 29 * MIN, "5h", recent_burn=burn(60, 90 * MIN))
        self.assertEqual(spike["method"], "hybrid")
        self.assertGreater(spike["pace"], base["pace"])
        self.assertEqual(spike["tier"], "critical")

        idle = self._eval(30, 5 * DAY + 15 * HOUR, recent_burn=burn(0, DAY))
        self.assertEqual((idle["method"], idle["tier"], idle["pace"]), ("hybrid", "critical", 2.14))

        stale = self._eval(88, 3 * HOUR + 29 * MIN, "5h", recent_burn=burn(60, 90 * MIN, T0 - 4 * HOUR))
        self.assertEqual(stale["method"], "window")

        early = self._eval(97, 5 * HOUR - 5 * MIN, "5h", recent_burn=burn(50, 10 * MIN))
        self.assertEqual(early["method"], "recent")


class TestQuotaHistoryEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        cfg = OpenBillConfig(
            node_id="hub", node_name="Hub", node_role="hub", host="127.0.0.1", port=0,
            ingest_token="synthetic-ingest-token", live_probes_enabled=False, wsl_enabled=False,
            agy_profiles_enabled=False, codex_profiles_enabled=False,
            cache_db_path=str(Path(td.name) / "hub.db"), config_path=str(Path(td.name) / "hub.json"),
        )
        self.srv = create_server(cfg, mode="hub", auto_sync=False)
        thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv.quotas.close()
            self.srv.store.close()
            thread.join(timeout=5)

        self.addCleanup(stop)
        self.now = int(time.time() * 1000)

    def _push(self, node: str, observed: int, used: float) -> None:
        card = {
            "agent": "codex", "billingKind": "subscription", "source": "live_cli", "account": ACCOUNT,
            "observedAt": _iso(observed), "fiveHour": open_window(used, _iso(self.now + 3 * HOUR)),
            "weekly": open_window(used, _iso(self.now + 3 * DAY)),
        }
        self._post({"nodeId": node, "nodeName": node, "nodeRole": "pc", "events": [], "quotas": {"providers": [card]}})

    def _post(self, body: dict) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.srv.server_address[1]}/api/v1/ingest",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": "Bearer synthetic-ingest-token", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)

    def _card(self, node_filter: str, node: str) -> dict:
        payload = self.srv.hub.build_quotas_payload(node_filter, live_override=False, async_mode=True)
        return next(p for p in payload["providers"] if p["nodeId"] == node and p["agent"] == "codex")

    def test_pushed_history_yields_isolated_and_merged_burn(self) -> None:
        self._push("node-pc", self.now - 20 * MIN, 10)
        self._push("node-pc", self.now, 20)
        self._push("node-vps", self.now - 15 * MIN, 19)
        self._push("node-vps", self.now, 20)

        vps = self._card("node-vps", "node-vps")["fiveHour"]
        self.assertEqual(vps["windowDurationSec"], 18000)
        self.assertEqual(
            (vps["recentBurn"]["scope"], vps["recentBurn"]["spanMs"], vps["recentBurn"]["ratePerHour"]),
            ("node", 15 * MIN, 4.0),
        )
        pc = self._card("node-pc", "node-pc")
        self.assertEqual(pc["fiveHour"]["recentBurn"]["ratePerHour"], 30.0)
        self.assertIsNone(pc["weekly"]["recentBurn"])  # weekly needs a 30m span
        self.assertEqual(pc["weekly"]["windowDurationSec"], 7 * 86400)

        merged = self._card("all", "node-vps")["fiveHour"]["recentBurn"]
        self.assertEqual((merged["scope"], merged["spanMs"]), ("account", 20 * MIN))

        # Stored cards must not be mutated by enrichment
        stored = json.loads(self.srv.store.get_pushed_nodes()[0]["quotas_json"])
        self.assertNotIn("recentBurn", stored["providers"][0]["fiveHour"])

    def test_malformed_pushed_quotas_do_not_break_ingest(self) -> None:
        card = {"agent": 7, "source": ["x"], "fiveHour": "bad"}
        nasty = {
            "agent": "codex", "source": "live_cli", "account": "bad", "observedAt": 1e999,
            "fiveHour": {"available": True, "usedPercent": "x", "resetsAt": float("inf")},
        }
        for providers in ("bad", [None, card, nasty]):
            self._post({"nodeId": "node-pc", "events": [], "quotas": {"providers": providers}})
        rows = self.srv.store.query_quota_history(node_id="node-pc", agent="codex", window_kind="5h", since_ms=0)
        self.assertEqual(rows, [])

    def _payload(self, node_filter: str = "all") -> dict:
        return self.srv.hub.build_quotas_payload(node_filter, live_override=False, async_mode=True)

    def _stub_nodes(self, nodes: list[dict], providers: list[dict]) -> None:
        report = {"nodeId": "stub", "providers": providers}
        self.srv.hub.collect_all_nodes = lambda **kw: (nodes, [], [report])

    def _card_data(self, node: str, **extra: object) -> dict:
        return {
            "nodeId": node, "nodeName": node, "nodeRole": "pc", "agent": "codex",
            "billingKind": "subscription", "source": "live_cli", "account": dict(ACCOUNT),
            "fiveHour": open_window(20, _iso(self.now + 3 * HOUR)),
            "weekly": open_window(20, _iso(self.now + 3 * DAY)),
            **extra,
        }

    def test_node_id_filter_never_includes_role_matches(self) -> None:
        nodes = [{"id": "pc", "role": "pc"}, {"id": "other", "role": "pc"}]
        self._stub_nodes(nodes, [self._card_data("pc"), self._card_data("other")])
        self.assertEqual([p["nodeId"] for p in self._payload("pc")["providers"]], ["pc"])
        # A known node without cards must not fall back to its namesake role
        self._stub_nodes(nodes, [self._card_data("other")])
        self.assertEqual(self._payload("pc")["providers"], [])
        # Role filtering still works when no node has that id
        self._stub_nodes([{"id": "other", "role": "pc"}], [self._card_data("other")])
        self.assertEqual([p["nodeId"] for p in self._payload("pc")["providers"]], ["other"])

    def test_enrichment_does_not_mutate_cached_cards(self) -> None:
        card = self._card_data("node-pc", observedAt=_iso(self.now))
        original = copy.deepcopy(card)
        self._stub_nodes([{"id": "node-pc", "role": "pc"}], [card])
        for node_filter in ("node-pc", "all"):
            out = self._payload(node_filter)["providers"][0]
            self.assertIn("recentBurn", out["fiveHour"])
            self.assertEqual(card, original)

    def test_timestampless_card_never_creates_idle_history(self) -> None:
        self._stub_nodes([{"id": "node-pc", "role": "pc"}], [self._card_data("node-pc")])
        clock = self.now / 1000.0
        for at in (clock, clock + 600):
            with mock.patch("openbill.aggregator.time.time", return_value=at):
                card = self._payload()["providers"][0]
            self.assertIsNone(card["fiveHour"]["recentBurn"])
        self.assertEqual(
            self.srv.store.query_quota_history(node_id="node-pc", agent="codex", window_kind="5h", since_ms=0), []
        )

    def test_case_distinct_node_ids_remain_isolated(self) -> None:
        self._push("pc", self.now - 20 * MIN, 10)
        self._push("pc", self.now, 20)
        self._push("PC", self.now - 20 * MIN, 40)
        self._push("PC", self.now, 60)
        self.assertEqual([p["nodeId"] for p in self._payload("pc")["providers"]], ["pc"])
        self.assertEqual([p["nodeId"] for p in self._payload("PC")["providers"]], ["PC"])
        # Ambiguous case-insensitive selector ("Pc") must not mix both nodes
        self.assertEqual(self._payload("Pc")["providers"], [])

    def test_invalid_unicode_provider_cannot_break_quota_reads(self) -> None:
        self._push("node-pc", self.now - 20 * MIN, 10)
        self._push("node-pc", self.now, 20)
        bad_card = self._card_data("bad-node", agent=f"codex{chr(0xD800)}", observedAt=_iso(self.now))
        self._post({"nodeId": "bad-node", "nodeRole": "pc", "events": [], "quotas": {"providers": [bad_card]}})
        # Healthy sibling and merged views both remain readable and intact
        single = self._card("node-pc", "node-pc")
        self.assertEqual(single["fiveHour"]["recentBurn"]["ratePerHour"], 30.0)
        merged = self._payload("all")
        self.assertTrue(any(p["nodeId"] == "node-pc" for p in merged["providers"]))
        self.assertFalse(any(p["nodeId"] == "bad-node" for p in merged["providers"]))

    def test_huge_observed_at_does_not_break_ingest_or_reads(self) -> None:
        card = self._card_data("node-pc", observedAt=10**25)
        self._post({"nodeId": "node-pc", "nodeRole": "pc", "events": [], "quotas": {"providers": [card]}})
        out = self._card("all", "node-pc")
        self.assertIsNone(out["fiveHour"]["recentBurn"])
        self.assertIsNone(self._card("node-pc", "node-pc")["weekly"]["recentBurn"])
        rows = self.srv.store.query_quota_history(node_id="node-pc", agent="codex", window_kind="5h", since_ms=0)
        self.assertEqual(len(rows), 1)  # recorded at the push time instead
        self.assertLess(abs(rows[0]["observed_ms"] - self.now), MIN)


class TestPushedQuotaAcquisitionTime(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.db = Path(self._td.name) / "p.db"

    def _ingest(self, store: UsageStore, pushed_ms: int, quotas: str | None) -> None:
        store.ingest_pushed_batch(
            node_id="node-pc", node_name="PC", node_role="pc", pushed_ms=pushed_ms, events=[], quotas_json=quotas
        )

    def test_events_only_push_preserves_quota_time_on_cards(self) -> None:
        cfg = OpenBillConfig(
            node_id="hub", node_name="Hub", node_role="hub", host="127.0.0.1", port=0,
            live_probes_enabled=False, wsl_enabled=False, agy_profiles_enabled=False, codex_profiles_enabled=False,
            cache_db_path=str(self.db), config_path=str(Path(self._td.name) / "hub.json"),
        )
        srv = create_server(cfg, mode="hub", auto_sync=False)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.store.close)
        self.addCleanup(srv.quotas.close)
        now = int(time.time() * 1000)
        quotas = json.dumps({"providers": [{"agent": "codex"}]})
        self._ingest(srv.store, now - 2 * HOUR, quotas)
        self._ingest(srv.store, now, None)

        row = srv.store.get_pushed_nodes()[0]
        self.assertEqual((row["last_push_ms"], row["quotas_pushed_ms"]), (now, now - 2 * HOUR))
        payload = srv.hub.build_quotas_payload("node-pc", live_override=False, async_mode=True)
        card = next(p for p in payload["providers"] if p["nodeId"] == "node-pc")
        self.assertEqual(_valid_ts_ms(_parse_ms(card["windowStatsAt"])), now - 2 * HOUR)

    def test_old_table_is_migrated_and_undated_until_quotas_arrive(self) -> None:
        conn = sqlite3.connect(self.db)
        conn.execute(
            "CREATE TABLE pushed_nodes (node_id TEXT PRIMARY KEY, node_name TEXT NOT NULL, "
            "node_role TEXT NOT NULL, last_push_ms INTEGER NOT NULL, quotas_json TEXT)"
        )
        conn.execute("INSERT INTO pushed_nodes VALUES ('node-pc', 'PC', 'pc', ?, '{}')", (T0,))
        conn.commit()
        conn.close()

        UsageStore(self.db).close()
        store = UsageStore(self.db)  # reopening must not repeat the migration
        self.addCleanup(store.close)
        self.assertIsNone(store.get_pushed_nodes()[0]["quotas_pushed_ms"])
        self._ingest(store, T0 + HOUR, None)
        self.assertIsNone(store.get_pushed_nodes()[0]["quotas_pushed_ms"])
        self._ingest(store, T0 + 2 * HOUR, "{}")
        self.assertEqual(store.get_pushed_nodes()[0]["quotas_pushed_ms"], T0 + 2 * HOUR)


if __name__ == "__main__":
    unittest.main()
