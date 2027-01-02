"""Regression coverage for pool-isolated quota history and attribution intervals."""
import tempfile
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from openbill.aggregator import HubAggregator
from openbill.diagnostics import analyze_quota_attribution
from openbill.pacing import extract_history_samples
from openbill.quotas import parse_antigravity_usage_payload
from openbill.storage import UsageStore


def snapshot(ts, gemini, claude):
    def group(name, pct):
        return {"name": name, "buckets": [{"window": "5h", "remaining_fraction": 1-pct/100,
                "reset_time": "2030-01-01T00:00:00Z"}]}
    return parse_antigravity_usage_payload({"data": {"groups": [group("Gemini Models", gemini), group("Claude and GPT models", claude)]}})


def ev(ts, project, model, tokens=100, node="n", agent="antigravity"):
    return {"ts_ms": ts, "node_id": node, "agent": agent, "provider": "google-antigravity" if agent == "antigravity" else "anthropic",
            "model": model, "project_name": project, "input_tokens": tokens, "output_tokens": 0,
            "billing_mode": "plan", "cost_source": "plan_estimate"}


class Issue5P1Tests(unittest.TestCase):
    def test_recent_burn_uses_aggregate_not_secondary_pool(self):
        provider = {"nodeId":"n", "agent":"antigravity", "account":{"id":"a"}, "source":"live-cli",
            "observedAt":1_800_000_600_000,
            "fiveHour":{"available":True,"usedPercent":80,"resetsAt":"2030-01-01T00:00:00Z"},
            "groups":[{"name":"Gemini Models","fiveHour":{"available":True,"usedPercent":80,"resetsAt":"2030-01-01T00:00:00Z"}},
                      {"name":"Claude and GPT models","fiveHour":{"available":True,"usedPercent":10,"resetsAt":"2030-01-01T00:00:00Z"}}]}
        class Store:
            def query_quota_history(self, **kwargs): return []
        hub = object.__new__(HubAggregator)
        hub.store = Store()
        seen = []
        with patch("openbill.aggregator.compute_recent_burn", side_effect=lambda *a, **kw: seen.append(kw["current_used_percent"]) or None):
            hub._with_recent_burn(provider, merged=False, now_ms=1_800_000_700_000)
        self.assertEqual(seen, [80.0])

    def test_codex_with_additional_group_preserves_main_attribution(self):
        provider = {"nodeId":"n", "agent":"codex", "source":"live-cli", "observedAt":1_800_000_000_000,
            "fiveHour":{"available":True,"usedPercent":10,"resetsAt":"2030-01-01T00:00:00Z"},
            "groups":[{"name":"GPT-5.3-Codex-Spark","fiveHour":{"available":True,"usedPercent":90,"resetsAt":"2030-01-01T00:00:00Z"}}]}
        samples = extract_history_samples([provider])
        self.assertEqual({s["quota_group"] for s in samples}, {""})
        later = {**provider, "observedAt":1_800_000_600_000,
                 "fiveHour":{"available":True,"usedPercent":50,"resetsAt":"2030-01-01T00:00:00Z"}}
        rows = samples + extract_history_samples([later])
        result = analyze_quota_attribution([ev(1_800_000_300_000,"work","gpt-5.3-codex",agent="codex")], rows)
        self.assertEqual(result["windows"][0]["measuredPoolDeltaPct"], 40.0)
        self.assertEqual(result["windows"][0]["estimatedAttribution"][0]["projectName"], "work")

    def test_pool_history_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            store = UsageStore(Path(td) / "usage.db")
            samples=[]
            for ts, g, c in ((1_800_000_000_000,60,10),(1_800_000_600_000,60,50)):
                p=snapshot(ts,g,c); p.update(nodeId="n", agent="antigravity", source="live-cli", observedAt=ts)
                samples.extend(extract_history_samples([p]))
            store.record_quota_samples(samples, now_ms=1_800_000_700_000)
            rows=store.query_all_quota_history(since_ms=1_799_999_000_000)
            out=analyze_quota_attribution([ev(1_800_000_100_000,"g","gemini-pro"),ev(1_800_000_200_000,"c","claude-3")],rows)
            pools={w["quotaGroup"]:w for w in out["windows"] if w["windowKind"]=="5h"}
            self.assertEqual(pools["antigravity:gemini"]["measuredPoolDeltaPct"],0.0)
            self.assertEqual(pools["antigravity:claude_gpt"]["measuredPoolDeltaPct"],40.0)
            store.close()

    def test_dominant_pool_swap(self):
        with tempfile.TemporaryDirectory() as td:
            store = UsageStore(Path(td) / "usage.db")
            samples=[]
            for ts, g, c in ((1_800_000_000_000,60,10),(1_800_000_600_000,60,80)):
                p=snapshot(ts,g,c); p.update(nodeId="n", agent="antigravity", source="live-cli", observedAt=ts)
                samples.extend(extract_history_samples([p]))
            store.record_quota_samples(samples, now_ms=1_800_000_700_000)
            out=analyze_quota_attribution([ev(1_800_000_100_000,"g","gemini-pro"),ev(1_800_000_200_000,"c","claude-3")],store.query_all_quota_history(since_ms=1_799_999_000_000))
            pools={w["quotaGroup"]:w for w in out["windows"] if w["windowKind"]=="5h"}
            self.assertEqual(pools["antigravity:gemini"]["measuredPoolDeltaPct"],0.0)
            self.assertEqual(pools["antigravity:claude_gpt"]["measuredPoolDeltaPct"],70.0)
            store.close()

    def test_interval_isolation_and_unexplained_delta(self):
        rows=[{"node_id":"n","agent":"claude","account_key":"a","window_kind":"5h","quota_group":"","observed_ms":t,"used_percent":u,"resets_at_ms":r}
              for t,u,r in ((1000,10,3000),(2000,18,3000),(4000,0,18003000),(5000,0,18003000))]
        # Use accepted epoch timestamps for diagnostics are not constrained by history ingestion.
        rows=[{**x,"observed_ms":x["observed_ms"]+1_700_000_000_000} for x in rows]
        t=1_700_000_000_000
        a=ev(t+1500,"A","claude-3",100,agent="claude"); b=ev(t+3500,"B","claude-3",9900,agent="claude")
        result=analyze_quota_attribution([a,b],rows)["windows"][0]
        self.assertEqual(result["measuredPoolDeltaPct"],8.0)
        self.assertEqual(result["estimatedAttribution"][0]["shareEstimatedPct"],100.0)
        self.assertEqual(result["outsideMeasuredIntervalTokens"],9900)
        self.assertEqual(result["estimatedAttribution"][0]["projectName"],"A")

    def test_empty_positive_interval_is_unexplained(self):
        rows=[{"node_id":"n","agent":"claude","account_key":"a","window_kind":"5h","observed_ms":1700000000000,"used_percent":1},
              {"node_id":"n","agent":"claude","account_key":"a","window_kind":"5h","observed_ms":1700000001000,"used_percent":13}]
        w=analyze_quota_attribution([],rows)["windows"][0]
        self.assertEqual(w["unexplainedPoolDeltaPct"],12.0)
        self.assertEqual(w["unexplainedPortion"]["unexplainedPct"],12.0)

    def test_migration_and_pacing_aggregate_filter(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"old.db"
            conn=sqlite3.connect(path)
            conn.execute("CREATE TABLE quota_history (id INTEGER PRIMARY KEY AUTOINCREMENT,node_id TEXT NOT NULL,agent TEXT NOT NULL,account_key TEXT NOT NULL,window_kind TEXT NOT NULL,observed_ms INTEGER NOT NULL,used_percent REAL NOT NULL,resets_at_ms INTEGER,source TEXT NOT NULL)")
            conn.commit(); conn.close()
            store=UsageStore(path)
            common={"node_id":"n","agent":"antigravity","account_key":"a","window_kind":"5h","observed_ms":1700000000000,"used_percent":1,"resets_at_ms":None,"source":"live-cli"}
            store.record_quota_samples([common,{**common,"quota_group":"antigravity:gemini"}],now_ms=1700000001000)
            self.assertEqual(len(store.query_quota_history(node_id="n",agent="antigravity",window_kind="5h",since_ms=1699999999000)),1)
            self.assertEqual(store.query_all_quota_history(since_ms=1699999999000)[1]["quota_group"],"antigravity:gemini")
            store.close()

    def test_node_account_and_api_billed_isolation(self):
        rows=[]
        for node, account in (("n1","a1"),("n2","a2")):
            for ts,pct in ((1700000000000,10),(1700000001000,30)):
                rows.append({"node_id":node,"agent":"claude","account_key":account,"window_kind":"5h","observed_ms":ts,"used_percent":pct,"quota_group":""})
        events=[ev(1700000000500,"plan","claude-3",100,node="n1",agent="claude"),
                {**ev(1700000000500,"api","claude-3",9000,node="n1",agent="claude"),"billing_mode":"api","cost_source":"actual"},
                ev(1700000000500,"other-node","claude-3",500,node="n2",agent="claude")]
        out=analyze_quota_attribution(events,rows)
        by_node={w["nodeId"]:w for w in out["windows"]}
        self.assertEqual(by_node["n1"]["estimatedAttribution"][0]["projectName"],"plan")
        self.assertEqual(by_node["n1"]["estimatedAttribution"][0]["tokens"],100)
        self.assertEqual(by_node["n2"]["estimatedAttribution"][0]["projectName"],"other-node")


if __name__ == "__main__":
    unittest.main()
