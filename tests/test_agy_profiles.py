"""Tests for isolated Antigravity profiles (`~/.agy-profiles/<name>`). Hermetic: HOME is a temp dir."""

from __future__ import annotations

import errno
import gc
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from openbill import pusher, quotas as quotas_module, wsl
from openbill.aggregator import HubAggregator
from openbill.config import OpenBillConfig, RemoteNodeConfig, load_config
from openbill.parsers.antigravity import (
    agy_profile_agent_id,
    agy_profile_name,
    discover_agy_profiles,
    format_agent_label,
    is_agy_profile_agent,
    parse_antigravity_transcript,
    sync_antigravity,
)
from openbill.quotas import (
    AGY_PROBE_LOCK,
    QuotaManager,
    build_agy_profile_env,
    find_cli_binary,
    probe_agy_cli,
    probe_agy_profile_cli,
    read_antigravity_local_account,
)
from openbill.server import create_server
from openbill.storage import UsageStore


def _usage_json(remaining_5h: float) -> str:
    buckets = [
        {"window": "5h", "remaining_fraction": remaining_5h, "reset_time": "2099-01-01T00:00:00Z"},
        {"window": "weekly", "remaining_fraction": 0.5, "reset_time": "2099-01-07T00:00:00Z"},
    ]
    return json.dumps({"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": buckets}]}}})


def _make_symlink_or_skip(test_case: unittest.TestCase, link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        # Windows without Developer Mode (ERROR_PRIVILEGE_NOT_HELD) or a filesystem refusing links
        if getattr(exc, "winerror", None) == 1314 or exc.errno == errno.EPERM:
            test_case.skipTest(f"symlinks not permitted: {exc}")
        raise


def _case_sensitive(directory: Path) -> bool:
    probe = directory / "CaseProbe"
    probe.mkdir()
    try:
        return not (directory / "caseprobe").exists()
    finally:
        probe.rmdir()


def _write_transcript(brain: Path, conv: str, input_tokens: int, age_sec: int = 60) -> Path:
    logs = brain / conv / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / "transcript.jsonl"
    turn = {
        "step_index": 1,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age_sec)),
        "model": "gemini-test-model",
        "input_tokens": input_tokens,
        "output_tokens": 10,
    }
    path.write_text(json.dumps(turn) + "\n", encoding="utf-8")
    return path


class _ProfileCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.profiles = self.home / ".agy-profiles"
        self.profiles.mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ANTIGRAVITY_BRAIN_DIR", None)

    def make_profile(self, name: str, sub: str = "antigravity-cli") -> Path:
        home = self.profiles / name
        (home / ".gemini" / sub / "brain").mkdir(parents=True)
        return home

    def make_cfg(self, **overrides: object) -> OpenBillConfig:
        values: dict = {
            "node_id": "vps",
            "node_name": "VPS",
            "node_role": "vps",
            "live_probes_enabled": False,
            "wsl_enabled": False,
            "cache_db_path": str(self.root / "cache.db"),
        }
        values.update(overrides)
        return OpenBillConfig(**values)

    def make_store(self, name: str = "cache.db") -> UsageStore:
        store = UsageStore(self.root / name)
        self.addCleanup(store.close)
        return store


class TestDiscovery(_ProfileCase):
    def test_discovers_valid_profiles_sorted(self) -> None:
        self.make_profile("zeta", sub="antigravity")
        self.make_profile("agy2")
        found = discover_agy_profiles(self.make_cfg())
        self.assertEqual([n for n, _ in found], ["agy2", "zeta"])
        self.assertEqual(found[0][1], self.profiles / "agy2")

    def test_rejects_invalid_colliding_and_escaping_entries(self) -> None:
        for bad in ("agy", "AGY", ".hidden", "-dash", "has space", "x" * 33):
            (self.profiles / bad / ".gemini" / "antigravity-cli").mkdir(parents=True, exist_ok=True)
        (self.profiles / "empty").mkdir()
        (self.profiles / "file").write_text("x", encoding="utf-8")
        outside = self.root / "outside"
        (outside / ".gemini" / "antigravity-cli").mkdir(parents=True)
        _make_symlink_or_skip(self, (self.profiles / "escape"), outside)
        (self.profiles / "linked-gemini").mkdir()
        _make_symlink_or_skip(self, (self.profiles / "linked-gemini" / ".gemini"), outside / ".gemini")
        self.assertEqual(discover_agy_profiles(self.make_cfg()), [])

    def test_mixed_case_name_and_alias_canonicalize(self) -> None:
        self.make_profile("Work")
        _make_symlink_or_skip(self, (self.profiles / "alias"), self.profiles / "Work")
        found = discover_agy_profiles(self.make_cfg())
        self.assertEqual([n for n, _ in found], ["Work"])
        self.assertEqual(agy_profile_agent_id(found[0][0]), "agy:work")

    def test_dual_case_siblings_collapse_to_one(self) -> None:
        if not _case_sensitive(self.root):
            self.skipTest("needs a case-sensitive filesystem")
        self.make_profile("Work")
        self.make_profile("work")
        self.assertEqual([n for n, _ in discover_agy_profiles(self.make_cfg())], ["Work"])

    def test_disabled_custom_dir_and_missing_dir(self) -> None:
        self.make_profile("agy2")
        self.assertEqual(discover_agy_profiles(self.make_cfg(agy_profiles_enabled=False, codex_profiles_enabled=False)), [])
        self.assertEqual(discover_agy_profiles(self.make_cfg(agy_profiles_dir=str(self.root / "nope"))), [])
        custom = self.root / "custom"
        (custom / "p1" / ".gemini" / "antigravity").mkdir(parents=True)
        self.assertEqual([n for n, _ in discover_agy_profiles(self.make_cfg(agy_profiles_dir=str(custom)))], ["p1"])

    def test_agent_key_helpers(self) -> None:
        self.assertEqual(agy_profile_agent_id("Agy2"), "agy:agy2")
        self.assertEqual(agy_profile_name("agy:agy2"), "agy2")
        self.assertTrue(is_agy_profile_agent("agy:agy2"))
        for other in ("agy", "agy:", "agy:a b", "claude"):
            self.assertFalse(is_agy_profile_agent(other))
        self.assertEqual(format_agent_label("agy:agy2"), "Antigravity (agy2)")
        self.assertEqual(format_agent_label("codex"), "OpenAI Codex")
        self.assertEqual(format_agent_label("mystery"), "mystery")

    def test_load_config_keys_and_env(self) -> None:
        path = self.root / "openbill.json"
        path.write_text(json.dumps({"agy_profile_labels": {"agy2": "Work"}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"OPENBILL_AGY_PROFILES_DIR": "/x", "OPENBILL_AGY_PROFILES_ENABLED": "0"}):
            cfg = load_config(path)
        self.assertFalse(cfg.agy_profiles_enabled)
        self.assertEqual(cfg.agy_profiles_dir, "/x")
        self.assertEqual(cfg.agy_profile_labels, {"agy2": "Work"})


class TestTranscripts(_ProfileCase):
    def test_profile_events_are_isolated_and_pruned(self) -> None:
        primary = self.home / ".gemini" / "antigravity-cli" / "brain"
        _write_transcript(primary, "conv-1", 100)
        profile = self.make_profile("agy2")
        _write_transcript(profile / ".gemini" / "antigravity-cli" / "brain", "conv-1", 200)
        store = self.make_store()
        cfg = self.make_cfg()

        stats = sync_antigravity(store, cfg)
        self.assertEqual(stats["events"], 2)
        by_agent = {e["agent"]: e for e in store.query_events()}
        self.assertEqual(by_agent["agy"]["event_id"], "agy:conv-1:1:0")
        self.assertEqual(by_agent["agy:agy2"]["event_id"], "agy:agy2:antigravity-cli:conv-1:1:0")
        self.assertEqual(by_agent["agy:agy2"]["input_tokens"], 200)
        self.assertEqual(sync_antigravity(store, cfg)["files_updated"], 0)

        store.upsert_quota_cache("agy:agy2", "ok", "{}", 1)
        shutil.rmtree(profile)
        sync_antigravity(store, cfg)
        self.assertEqual([e["agent"] for e in store.query_events()], ["agy"])
        self.assertEqual(store.get_indexed_agents("agy:"), [])

    def test_disabling_profiles_keeps_history(self) -> None:
        profile = self.make_profile("agy2")
        _write_transcript(profile / ".gemini" / "antigravity-cli" / "brain", "c", 5)
        store = self.make_store()
        sync_antigravity(store, self.make_cfg())
        sync_antigravity(store, self.make_cfg(agy_profiles_enabled=False, codex_profiles_enabled=False))
        self.assertEqual([e["agent"] for e in store.query_events()], ["agy:agy2"])

    def test_profile_brain_is_never_double_counted_as_primary(self) -> None:
        primary = self.home / ".gemini" / "antigravity-cli" / "brain"
        _write_transcript(primary, "main", 1)
        linked = self.make_profile("linked")
        (linked / ".gemini" / "antigravity-cli" / "brain").rmdir()
        _make_symlink_or_skip(self, (linked / ".gemini" / "antigravity-cli" / "brain"), primary)
        brain = self.make_profile("agy2") / ".gemini" / "antigravity-cli" / "brain"
        _write_transcript(brain, "own", 2)
        store = self.make_store()
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(brain)}):
            sync_antigravity(store, self.make_cfg())
        events = sorted((e["agent"], e["session_id"]) for e in store.query_events())
        self.assertEqual(events, [("agy", "main"), ("agy:agy2", "own")])


class TestProfileContainment(_ProfileCase):
    def test_escaping_transcripts_are_never_read(self) -> None:
        outside = self.root / "outside"
        secret_conv = _write_transcript(outside, "secret-conv", 999)
        secret_file = _write_transcript(outside, "secret-file", 888)
        brain = self.make_profile("agy2") / ".gemini" / "antigravity-cli" / "brain"
        _write_transcript(brain, "own", 1)
        swapped = _write_transcript(brain, "swapped", 2)
        store = self.make_store()
        cfg = self.make_cfg()
        sync_antigravity(store, cfg)
        self.assertEqual(len(store.query_events()), 2)

        _make_symlink_or_skip(self, (brain / "linked-conv"), secret_conv.parents[2])
        swapped.unlink()
        _make_symlink_or_skip(self, swapped, secret_file)
        sync_antigravity(store, cfg)
        self.assertEqual([e["session_id"] for e in store.query_events()], ["own"])

    def test_escaping_account_metadata_is_ignored(self) -> None:
        profile = self.make_profile("agy2")
        outside = self.root / "oauth_token.json"
        outside.write_text('{"id_token_email": "primary@example.com"}', encoding="utf-8")
        _make_symlink_or_skip(
            self,
            (profile / ".gemini" / "antigravity-cli" / "antigravity-oauth-token-unified"),
            outside,
        )
        account = read_antigravity_local_account(profile, "agy2")
        assert account is not None
        self.assertIsNone(account["email"])
        self.assertEqual(account["label"], "Profile agy2")

    def test_path_aliases_and_parent_xdg_are_removed(self) -> None:
        profile = self.make_profile("agy2")
        gemini_bin = self.home / ".gemini" / "bin"
        gemini_bin.mkdir(parents=True)
        alias = self.root / "innocent-bin"
        _make_symlink_or_skip(self, alias, gemini_bin)
        # Relative to a cwd on the same drive as the temp dir (Windows cannot relpath across drives)
        relative = os.path.join(".", os.path.relpath(gemini_bin, self.root))
        missing = str(self.root / "missing-bin")
        parent = {
            "PATH": os.pathsep.join([str(alias), relative, "/usr/bin", missing]),
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "XDG_CONFIG_DIRS": "/etc/xdg",
            "XDG_DATA_DIRS": "/usr/share",
        }
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            with mock.patch.dict(os.environ, parent):
                env = build_agy_profile_env(profile)
        finally:
            os.chdir(previous)
        self.assertEqual(env["PATH"], os.pathsep.join(["/usr/bin", missing]))
        for key in ("XDG_RUNTIME_DIR", "XDG_CONFIG_DIRS", "XDG_DATA_DIRS"):
            self.assertNotIn(key, env)

    def test_escaping_profile_dirs_abort_the_probe(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        for i, rel in enumerate((".config", ".cache", ".local", ".local/share", ".local/state")):
            for j, target in enumerate((outside, self.root / "dangling")):
                with self.subTest(rel=rel, target=target.name):
                    profile = self.make_profile(f"p{i}{j}")
                    (profile / rel).parent.mkdir(parents=True, exist_ok=True)
                    _make_symlink_or_skip(self, (profile / rel), target)
                    with mock.patch("openbill.quotas.subprocess.run") as run:
                        self.assertIsNone(
                            probe_agy_profile_cli("/bin/agy", profile_name=profile.name, profile_home=profile)
                        )
                    run.assert_not_called()


class TestAutoPushReconcile(_ProfileCase):
    def test_added_and_removed_profiles_reconcile_the_hub(self) -> None:
        _write_transcript(self.home / ".gemini" / "antigravity-cli" / "brain", "main", 1)
        store = self.make_store("pc.db")
        cfg = self.make_cfg(node_id="pc", node_name="PC", node_role="pc")
        hub = self.make_store("hub.db")
        bodies: list[dict] = []
        fail = False

        def fake_post(_url: str, _token: str, body: dict, timeout: float = 20.0) -> dict:
            if fail and not body["replaceAll"]:
                raise OSError("hub went away")
            bodies.append(body)
            hub.ingest_pushed_batch(
                node_id=body["nodeId"],
                node_name=body["nodeName"],
                node_role=body["nodeRole"],
                pushed_ms=int(time.time() * 1000),
                events=body["events"],
                replace_all=body["replaceAll"],
            )
            return {
                "ok": True,
                "nodeId": body["nodeId"],
                "ingested": len(body["events"]),
                "rejected": 0,
                "committed": bool(body.get("commitBatch", True)),
                "committedRows": body.get("expectedRows", len(body["events"])),
            }

        def push() -> list[bool]:
            bodies.clear()
            pusher.push_once(store, cfg, QuotaManager(store, cfg), target_url="http://hub", token="t", live_quotas=False)
            return [b["replaceAll"] for b in bodies]

        def hub_agents() -> list[str]:
            return sorted(e["agent"] for e in hub.query_pushed_events(node_id="pc"))

        def fake_sync(s: UsageStore, c: OpenBillConfig) -> dict:
            sync_antigravity(s, c)
            return {"elapsedMs": 0}

        with (
            mock.patch.object(pusher, "post_ingest_payload", side_effect=fake_post),
            mock.patch.object(pusher, "sync_all_agents", side_effect=fake_sync),
            mock.patch.object(pusher, "CHUNK_SIZE", 1),
        ):
            self.assertEqual(push(), [False])

            # History far older than the watermark overlap
            profile = self.make_profile("agy2")
            _write_transcript(profile / ".gemini" / "antigravity-cli" / "brain", "old", 2, age_sec=86400)
            fail = True
            with self.assertRaises(OSError):
                push()
            fail = False
            self.assertEqual(push(), [True, False])  # retried after the failed attempt
            self.assertEqual(hub_agents(), ["agy", "agy:agy2"])
            self.assertEqual(push(), [False])

            shutil.rmtree(profile)
            self.assertEqual(push(), [True])
            self.assertEqual(hub_agents(), ["agy"])
            self.assertEqual(push(), [False])


class TestIndexingEdges(_ProfileCase):
    def test_same_ids_in_both_brain_dirs_stay_distinct(self) -> None:
        profile = self.make_profile("agy2", sub="antigravity")
        first = _write_transcript(profile / ".gemini" / "antigravity" / "brain", "c", 1)
        _write_transcript(profile / ".gemini" / "antigravity-cli" / "brain", "c", 2)
        store = self.make_store()
        sync_antigravity(store, self.make_cfg())
        self.assertEqual(sorted(e["input_tokens"] for e in store.query_events()), [1, 2])
        first.unlink()
        sync_antigravity(store, self.make_cfg())
        self.assertEqual([e["input_tokens"] for e in store.query_events()], [2])

    def test_primary_rows_are_pruned_when_no_primary_brain_is_left(self) -> None:
        brain = self.make_profile("agy2") / ".gemini" / "antigravity-cli" / "brain"
        _write_transcript(brain, "c", 5)
        primary = self.home / ".gemini" / "antigravity-cli" / "brain"
        primary.parent.mkdir(parents=True)
        _make_symlink_or_skip(self, primary, brain)
        store = self.make_store()
        sync_antigravity(store, self.make_cfg(agy_profiles_enabled=False, codex_profiles_enabled=False))
        self.assertEqual([e["agent"] for e in store.query_events()], ["agy"])
        sync_antigravity(store, self.make_cfg())
        self.assertEqual([e["agent"] for e in store.query_events()], ["agy:agy2"])


class TestProfileReplacement(_ProfileCase):
    def _sign_in(self, profile: Path, email: str) -> None:
        cli_dir = profile / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True, exist_ok=True)
        (cli_dir / "antigravity-oauth-token-unified").write_text(
            json.dumps({"id_token_email": email}), encoding="utf-8"
        )

    def _probe(self, manager: QuotaManager, during: object = None) -> None:
        def fake_run(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
            if callable(during):
                during()
            return subprocess.CompletedProcess([], 0, _usage_json(0.25), "")

        fn = dict(manager._live_targets())["agy:agy2"]
        with (
            mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/agy"),
            mock.patch("openbill.quotas.subprocess.run", side_effect=fake_run),
        ):
            manager._probe_single_agent("agy:agy2", fn)

    def _used(self, manager: QuotaManager) -> float | None:
        row = next(p for p in manager.get_quotas(live_override=False)["providers"] if p["agent"] == "agy:agy2")
        return row["fiveHour"]["usedPercent"]

    def test_recreated_or_relogged_profile_drops_old_reading(self) -> None:
        profile = self.make_profile("agy2")
        store = self.make_store()
        manager = QuotaManager(store, self.make_cfg())
        self._probe(manager)
        self.assertEqual(self._used(manager), 75.0)

        # Re-created between two discovery cycles, same name, no sign-in file either time
        shutil.rmtree(profile)
        self.make_profile("agy2")
        self.assertIsNone(self._used(manager))
        self.assertNotIn("agy:agy2", store.get_quota_cache())

        self._sign_in(profile, "a@example.com")
        self._probe(manager)
        self.assertEqual(self._used(manager), 75.0)
        self._sign_in(profile, "b@example.com")
        restarted = QuotaManager(store, self.make_cfg())
        self.assertIsNone(self._used(restarted))
        self.assertNotIn("agy:agy2", store.get_quota_cache())

    def test_orphan_cache_rows_and_errors_are_pruned(self) -> None:
        store = self.make_store()
        store.upsert_quota_cache("agy:ghost", "ok", "{}", 1)
        store.upsert_quota_cache("wsl-debian:agy", "ok", "{}", 1)
        manager = QuotaManager(store, self.make_cfg())
        manager._agent_last_error["agy:failed"] = "boom"
        manager._agent_last_attempt["agy:failed"] = 1.0
        manager.get_quotas()
        self.assertEqual(list(store.get_quota_cache()), ["wsl-debian:agy"])
        self.assertNotIn("agy:failed", manager._agent_last_error)
        self.assertNotIn("agy:failed", manager._agent_last_attempt)

    def test_reading_from_a_profile_replaced_mid_probe_is_discarded(self) -> None:
        profile = self.make_profile("agy2")
        store = self.make_store()
        manager = QuotaManager(store, self.make_cfg())

        def replace() -> None:
            shutil.rmtree(profile)
            self.make_profile("agy2")

        self._probe(manager, during=replace)
        self.assertIsNone(self._used(manager))
        self.assertEqual(store.get_quota_cache(), {})

    def test_profile_deleted_while_queued_is_not_launched(self) -> None:
        profile = self.make_profile("agy2")
        store = self.make_store()
        manager = QuotaManager(store, self.make_cfg())
        self._probe(manager)
        fn = dict(manager._live_targets())["agy:agy2"]
        with (
            mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/agy"),
            mock.patch("openbill.quotas.subprocess.run") as run,
        ):
            with AGY_PROBE_LOCK:
                worker = threading.Thread(target=manager._probe_single_agent, args=("agy:agy2", fn))
                worker.start()
                time.sleep(0.1)
                shutil.rmtree(profile)
            worker.join(timeout=5)
        run.assert_not_called()
        self.assertNotIn("agy:agy2", manager._cached_live)
        self.assertEqual(store.get_quota_cache(), {})

    def test_wsl_probe_holds_the_shared_lock(self) -> None:
        held: list[bool] = []

        def fake_wsl(*_a: object, **_k: object) -> subprocess.CompletedProcess[bytes]:
            held.append(AGY_PROBE_LOCK.locked())
            return subprocess.CompletedProcess([], 0, _usage_json(1.0).encode(), b"")

        with (
            mock.patch.object(wsl, "_run_wsl", side_effect=fake_wsl),
            mock.patch.object(wsl, "find_wsl_agy_binary", return_value="/usr/bin/agy"),
        ):
            self.assertIsNotNone(wsl.probe_wsl_agy_quota("Debian"))
        self.assertEqual(held, [True])
        self.assertFalse(AGY_PROBE_LOCK.locked())


class TestProfileLabels(_ProfileCase):
    def test_label_lookup_ignores_case_before_and_during_probe(self) -> None:
        profile = self.make_profile("Work")
        cfg = self.make_cfg(agy_profile_labels={"Work": "Team"})
        row = QuotaManager(self.make_store(), cfg).get_quotas()["providers"][3]
        self.assertEqual(row["account"]["label"], "Team")
        done = subprocess.CompletedProcess([], 0, _usage_json(1.0), "")
        with mock.patch("openbill.quotas.subprocess.run", return_value=done):
            data = probe_agy_profile_cli(
                "/bin/agy", profile_name="Work", profile_home=profile, profile_labels={"wORK": "Team"}
            )
        assert data is not None
        self.assertEqual(data["account"]["label"], "Team")


class TestProbeIsolation(_ProfileCase):
    def test_env_is_scrubbed_and_pinned_to_profile(self) -> None:
        profile = self.make_profile("agy2")
        real = str(self.home / ".gemini")
        path = os.pathsep.join(
            [f"{real}/bin", "/usr/bin", "", "/x/.gemini/antigravity/bin", f"{real}/antigravity-cli/shim", "/opt/tools"]
        )
        parent = {"PATH": path, "ANTIGRAVITY_CONVERSATION_ID": "a", "AGY_TOKEN_DIR": "b", "AGY2_HOME": "keep"}
        with mock.patch.dict(os.environ, parent):
            env = build_agy_profile_env(profile)
        self.assertFalse([k for k in env if k.startswith(("ANTIGRAVITY_", "AGY_"))])
        self.assertEqual(env["AGY2_HOME"], "keep")
        self.assertEqual(env["PATH"], os.pathsep.join(["/usr/bin", "/opt/tools"]))
        self.assertEqual(env["HOME"], str(profile))
        self.assertEqual(env["XDG_CONFIG_HOME"], str(profile / ".config"))
        self.assertEqual(env["XDG_CACHE_HOME"], str(profile / ".cache"))
        self.assertEqual(env["XDG_DATA_HOME"], str(profile / ".local" / "share"))
        self.assertEqual(env["XDG_STATE_HOME"], str(profile / ".local" / "state"))

    def test_probe_uses_devnull_env_and_profile_identity(self) -> None:
        profile = self.make_profile("agy2")
        (self.home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        (self.home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token-unified").write_text(
            '{"id_token_email": "main@example.com"}', encoding="utf-8"
        )
        app_dir = self.home / "AppData" / "Roaming" / "Antigravity"
        app_dir.mkdir(parents=True)
        (app_dir / "app_storage.json").write_text(
            '{"agy.onboarding.lastLoginUsername": "desktop@example.com"}', encoding="utf-8"
        )
        done = subprocess.CompletedProcess([], 0, _usage_json(0.75), "")
        with mock.patch("openbill.quotas.subprocess.run", return_value=done) as run:
            data = probe_agy_profile_cli("/bin/agy", profile_name="agy2", profile_home=profile)
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["HOME"], str(profile))
        assert data is not None
        self.assertEqual(data["fiveHour"]["usedPercent"], 25.0)
        self.assertEqual(data["account"], {"label": "Profile agy2", "email": None, "org": None, "authMode": "Isolated Profile"})

    def test_deleted_profile_is_not_probed(self) -> None:
        with mock.patch("openbill.quotas.subprocess.run") as run:
            self.assertIsNone(probe_agy_profile_cli("/bin/agy", profile_name="x", profile_home=self.profiles / "x"))
        run.assert_not_called()

    def test_primary_and_profile_probes_never_overlap(self) -> None:
        profile = self.make_profile("agy2")
        guard = threading.Lock()
        running = 0
        peak = 0

        def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal running, peak
            with guard:
                running += 1
                peak = max(peak, running)
            time.sleep(0.05)
            with guard:
                running -= 1
            return subprocess.CompletedProcess([], 0, _usage_json(1.0), "")

        with mock.patch("openbill.quotas.subprocess.run", side_effect=fake_run):
            threads = [
                threading.Thread(target=probe_agy_cli, args=("/bin/agy",)),
                threading.Thread(
                    target=probe_agy_profile_cli,
                    args=("/bin/agy",),
                    kwargs={"profile_name": "agy2", "profile_home": profile},
                ),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(peak, 1)

    def test_account_identity_fallbacks(self) -> None:
        profile = self.make_profile("agy2")
        self.assertIsNone(read_antigravity_local_account())
        labelled = read_antigravity_local_account(profile, "agy2", {"agy2": "Work account"})
        assert labelled is not None
        self.assertEqual(labelled["label"], "Work account")
        # Legacy Gemini CLI google_accounts.json must NOT be treated as an Antigravity account
        (profile / ".gemini" / "google_accounts.json").write_text('{"active": "gemini-cli@example.com"}', encoding="utf-8")
        still_labelled = read_antigravity_local_account(profile, "agy2", {"agy2": "Work account"})
        assert still_labelled is not None
        self.assertIsNone(still_labelled["email"])
        self.assertEqual(still_labelled["label"], "Work account")
        # Native Antigravity CLI token metadata populates the real account email
        (profile / ".gemini" / "antigravity-cli" / "antigravity-oauth-token-unified").write_text(
            '{"id_token_email": "b@example.com"}', encoding="utf-8"
        )
        real = read_antigravity_local_account(profile, "agy2", {"agy2": "Work account"})
        assert real is not None
        self.assertEqual(real["email"], "b@example.com")

    def test_cli_path_override_is_optional(self) -> None:
        base = self.root / "agy"
        own = self.root / "agy-own"
        base.write_text("", encoding="utf-8")
        own.write_text("", encoding="utf-8")
        cfg = self.make_cfg(cli_paths={"agy": str(base)})
        self.assertEqual(find_cli_binary("agy:work", cfg), str(base))
        cfg = self.make_cfg(cli_paths={"agy": str(base), "agy:Work": str(own)})
        self.assertEqual(find_cli_binary("agy:work", cfg), str(own))


class TestRemoteControlFallback(_ProfileCase):
    def _run(self, status_out: str = "Signed in as: cli@example.com\n", code: int = 0, hang: bool = False):
        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.assertTrue(AGY_PROBE_LOCK.locked())
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            if args[1] == "usage":
                return subprocess.CompletedProcess(args, 0, _usage_json(0.75), "")
            self.assertEqual(args[1:], ["remote-control", "status"])
            if hang:
                raise subprocess.TimeoutExpired(args, 8.0)
            return subprocess.CompletedProcess(args, code, status_out, "")

        return mock.patch("openbill.quotas.subprocess.run", side_effect=fake_run)

    def test_primary_probe_asks_only_without_local_email(self) -> None:
        with self._run() as run:
            data = probe_agy_cli("/bin/agy")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(data["account"]["email"], "cli@example.com")

        cli_dir = self.home / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True)
        (cli_dir / "antigravity-oauth-token").write_text('{"id_token_email": "disk@example.com"}', encoding="utf-8")
        with self._run() as run:
            data = probe_agy_cli("/bin/agy")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(data["account"]["email"], "disk@example.com")

    def test_status_failure_never_fails_the_quota_probe(self) -> None:
        profile = self.make_profile("agy2")
        for failure in ({"code": 1}, {"hang": True}, {"status_out": "Daemon status: inactive\n"}):
            with self.subTest(**failure), self._run(**failure):
                primary = probe_agy_cli("/bin/agy")
                isolated = probe_agy_profile_cli("/bin/agy", profile_name="agy2", profile_home=profile)
                self.assertEqual(primary["fiveHour"]["usedPercent"], 25.0)
                self.assertIsNone(primary["account"])
                self.assertEqual(isolated["account"]["label"], "Profile agy2")
                self.assertEqual(isolated["_identitySource"], "filesystem")

    def test_profile_probe_cli_email_beats_labels_and_runs_in_profile_env(self) -> None:
        profile = self.make_profile("agy2")
        with self._run() as run:
            data = probe_agy_profile_cli(
                "/bin/agy", profile_name="agy2", profile_home=profile, profile_labels={"agy2": "Team"}
            )
        self.assertEqual(run.call_args.kwargs["env"]["HOME"], str(profile))
        self.assertEqual(data["account"]["label"], "cli@example.com")
        self.assertEqual(data["_identitySource"], "status_cli")

        (profile / ".gemini" / "antigravity-cli" / "antigravity-oauth-token-unified").write_text(
            '{"id_token_email": "disk@example.com"}', encoding="utf-8"
        )
        with self._run() as run:
            data = probe_agy_profile_cli("/bin/agy", profile_name="agy2", profile_home=profile)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(data["account"]["email"], "disk@example.com")
        self.assertEqual(data["_identitySource"], "filesystem")


    def _log_in_to(self, profile: Path, email: str) -> None:
        log_dir = profile / ".gemini" / "antigravity-cli" / "log"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "cli-1.log").write_text(f"applyAuthResult: email={email}\n", encoding="utf-8")

    def test_h1_sign_in_during_status_discards_the_reading(self) -> None:
        profile = self.make_profile("agy2")
        store = self.make_store()
        manager = QuotaManager(store, self.make_cfg())

        def fake_run(args: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
            if args[1] == "usage":  # account A's quota
                return subprocess.CompletedProcess(args, 0, _usage_json(0.75), "")
            (profile / ".gemini" / "antigravity-cli" / "antigravity-oauth-token-unified").write_text(
                '{"id_token_email": "b@example.com"}', encoding="utf-8"
            )
            return subprocess.CompletedProcess(args, 0, "Signed in as: b@example.com\n", "")

        fn = dict(manager._live_targets())["agy:agy2"]
        with (
            mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/agy"),
            mock.patch("openbill.quotas.subprocess.run", side_effect=fake_run) as run,
        ):
            manager._probe_single_agent("agy:agy2", fn)
        self.assertEqual(run.call_count, 2)
        self.assertNotIn("agy:agy2", manager._cached_live)
        self.assertEqual(store.get_quota_cache(), {})

    def test_m1_live_status_overrides_a_stale_log_email(self) -> None:
        profile = self.make_profile("agy2")
        self._log_in_to(profile, "old@example.com")
        self._log_in_to(self.home, "old@example.com")
        with self._run(status_out="Signed in as: current@example.com\n"):
            primary = probe_agy_cli("/bin/agy")
            isolated = probe_agy_profile_cli("/bin/agy", profile_name="agy2", profile_home=profile)
        self.assertEqual(primary["account"]["email"], "current@example.com")
        self.assertEqual(isolated["account"]["email"], "current@example.com")
        self.assertEqual(isolated["_identitySource"], "status_cli")

    def test_m1_log_email_survives_errors_but_not_a_signed_out_status(self) -> None:
        profile = self.make_profile("agy2")
        self._log_in_to(profile, "old@example.com")
        self._log_in_to(self.home, "old@example.com")
        cases = (
            ({"code": 1}, "old@example.com"),
            ({"hang": True}, "old@example.com"),
            (
                {
                    "status_out": (
                        "Daemon status: not registered\n"
                        "Instance name: not assigned yet; the daemon generates one on its first start.\n"
                    )
                },
                "old@example.com",
            ),
            ({"status_out": ""}, "old@example.com"),
            ({"status_out": "Daemon status: inactive\n"}, None),
        )
        for status, expected in cases:
            with self.subTest(**status), self._run(**status):
                primary = probe_agy_cli("/bin/agy")
                isolated = probe_agy_profile_cli("/bin/agy", profile_name="agy2", profile_home=profile)
            self.assertEqual((primary["account"] or {}).get("email"), expected)
            self.assertEqual(isolated["account"]["email"], expected)
            self.assertEqual(read_antigravity_local_account(profile, "agy2")["email"], "old@example.com")

    def test_m1_displayed_account_stays_signed_out(self) -> None:
        profile = self.make_profile("agy2")
        self._log_in_to(profile, "old@example.com")
        self._log_in_to(self.home, "old@example.com")
        for labels, expected in (({}, "Profile agy2"), ({"agy2": "Team"}, "Team")):
            with self.subTest(expected=expected):
                cfg = self.make_cfg(live_probes_enabled=True, agy_profile_labels=labels)
                manager = QuotaManager(self.make_store(f"{expected}.db"), cfg)
                agy_only = [x for x in manager._live_targets() if x[0].startswith("agy")]
                with (
                    mock.patch.object(manager, "_live_targets", return_value=agy_only),
                    mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/agy"),
                    self._run(status_out="Daemon status: inactive\n"),
                ):
                    report = manager.get_quotas(force_refresh=True)
                rows = {p["agent"]: p for p in report["providers"]}
                self.assertEqual(rows["agy"]["source"], "live_cli")
                self.assertIsNone(rows["agy"]["account"])
                self.assertEqual(rows["agy:agy2"]["account"]["label"], expected)
                self.assertIsNone(rows["agy:agy2"]["account"]["email"])
                self.assertNotIn("old@example.com", json.dumps(report))


class TestQuotaCards(_ProfileCase):
    def test_probe_cache_and_card_order(self) -> None:
        profile = self.make_profile("agy2")
        _write_transcript(profile / ".gemini" / "antigravity-cli" / "brain", "c", 300)
        store = self.make_store()
        cfg = self.make_cfg(live_probes_enabled=True)
        sync_antigravity(store, cfg)
        manager = QuotaManager(store, cfg)
        self.assertIn("agy:agy2", [agent for agent, _ in manager._live_targets()])

        def fake_run(_cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            is_profile = (kwargs.get("env") or {}).get("HOME") == str(profile)  # type: ignore[union-attr]
            return subprocess.CompletedProcess([], 0, _usage_json(0.2 if is_profile else 0.9), "")

        agy_only = [t for t in manager._live_targets() if t[0].startswith("agy")]
        with (
            mock.patch.object(manager, "_live_targets", return_value=agy_only),
            mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/agy"),
            mock.patch("openbill.quotas.subprocess.run", side_effect=fake_run),
        ):
            report = manager.get_quotas(force_refresh=True)

        rows = report["providers"]
        self.assertEqual([r["agent"] for r in rows], ["claude", "codex", "agy", "agy:agy2", "opencode", "ohmypi"])
        primary, extra = rows[2], rows[3]
        self.assertEqual(extra["name"], "Antigravity (agy2)")
        self.assertEqual(extra["id"], "vps:agy:agy2")
        self.assertEqual(extra["billingKind"], "subscription")
        self.assertEqual(extra["fiveHour"]["usedPercent"], 80.0)
        self.assertEqual(primary["fiveHour"]["usedPercent"], 10.0)
        self.assertEqual(extra["windowStats"]["last5hTokens"], 310)
        self.assertEqual(primary["windowStats"]["last5hTokens"], 0)
        self.assertIn("agy:agy2", store.get_quota_cache())

        # Persisted reading survives a restart; removing the profile drops card and cache
        restarted = QuotaManager(store, cfg)
        row = restarted.get_quotas(live_override=False)["providers"][3]
        self.assertEqual(row["fiveHour"]["usedPercent"], 80.0)
        shutil.rmtree(profile)
        agents = [r["agent"] for r in restarted.get_quotas(live_override=False)["providers"]]
        self.assertNotIn("agy:agy2", agents)
        self.assertNotIn("agy:agy2", store.get_quota_cache())

    def test_card_without_any_reading_has_identity(self) -> None:
        self.make_profile("agy2")
        manager = QuotaManager(self.make_store(), self.make_cfg())
        row = manager.get_quotas()["providers"][3]
        self.assertEqual(row["account"]["label"], "Profile agy2")
        self.assertEqual(row["source"], "estimated")


class TestReviewRegressions(_ProfileCase):
    def _sign_in(self, profile: Path, email: str) -> None:
        cli_dir = profile / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True, exist_ok=True)
        (cli_dir / "antigravity-oauth-token-unified").write_text(
            json.dumps({"id_token_email": email}), encoding="utf-8"
        )

    def _row(self, report: dict) -> dict | None:
        return next((p for p in report["providers"] if p["agent"] == "agy:work"), None)

    def test_h1_profiles_are_rediscovered_after_sync_probes(self) -> None:
        profile = self.make_profile("Work")
        manager = QuotaManager(self.make_store(), self.make_cfg(live_probes_enabled=True))
        with mock.patch.object(manager, "_run_sync_probes", side_effect=lambda: shutil.rmtree(profile)):
            report = manager.get_quotas(force_refresh=True)
        self.assertIsNone(self._row(report))

    def test_h1_profile_linked_outside_the_root_reveals_no_account(self) -> None:
        outside = self.root / "outside"
        (outside / ".gemini").mkdir(parents=True)
        self._sign_in(outside, "primary@example.com")
        _make_symlink_or_skip(self, self.profiles / "work", outside)
        account = read_antigravity_local_account(self.profiles / "work", "work")
        assert account is not None
        self.assertIsNone(account["email"])

    @unittest.skipUnless(os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"), "needs openat + O_NOFOLLOW")
    def test_h1_swap_between_check_and_open_is_refused(self) -> None:
        outside = _write_transcript(self.root / "outside", "c", 999)
        real_open = os.open
        for swap_directory in (False, True):
            with self.subTest(swap_directory=swap_directory):
                profile = self.make_profile(f"p{int(swap_directory)}")
                path = _write_transcript(profile / ".gemini" / "antigravity-cli" / "brain", "c", 1)
                victim = path.parents[2] if swap_directory else path
                target = outside.parents[2] if swap_directory else outside
                swapped = False

                def racing_open(*args: object, **kwargs: object) -> int:
                    nonlocal swapped
                    if not swapped:  # containment is already verified at the first open
                        swapped = True
                        victim.rename(self.root / f"moved-{profile.name}")
                        _make_symlink_or_skip(self, victim, target)
                    return real_open(*args, **kwargs)

                with mock.patch("openbill.parsers.antigravity.os.open", side_effect=racing_open):
                    with self.assertRaises(OSError):
                        parse_antigravity_transcript(path, profile_home=profile)

    def test_m1_profile_replaced_while_queued_is_not_launched(self) -> None:
        for how in ("recreated", "linked-to-sibling"):
            with self.subTest(how=how):
                profile = self.make_profile(how)
                sibling = self.make_profile(f"{how}-sibling")
                queued = threading.Event()
                identity = quotas_module._profile_identity

                def noting_identity(*args: object) -> object:
                    result = identity(*args)
                    queued.set()
                    return result

                with (
                    mock.patch.object(quotas_module, "_profile_identity", side_effect=noting_identity),
                    mock.patch("openbill.quotas.subprocess.run") as run,
                ):
                    with AGY_PROBE_LOCK:
                        worker = threading.Thread(
                            target=probe_agy_profile_cli,
                            args=("/bin/agy",),
                            kwargs={"profile_name": how, "profile_home": profile},
                        )
                        worker.start()
                        self.assertTrue(queued.wait(5))
                        profile.rename(self.root / f"old-{how}")
                        if how == "recreated":
                            self.make_profile(how)
                        else:
                            _make_symlink_or_skip(self, profile, sibling)
                    worker.join(timeout=5)
                run.assert_not_called()

    def test_m2_reading_replaced_before_commit_is_discarded(self) -> None:
        self.make_profile("Work")
        store = self.make_store()
        manager = QuotaManager(store, self.make_cfg())
        reconcile = manager._reconcile_profiles
        calls = 0

        def replaced_after_second_check() -> dict:
            nonlocal calls
            found = reconcile()
            calls += 1
            if calls == 2:  # another thread sees a new incarnation before this one commits
                manager._profile_stamps["agy:work"] = ["new", ""]
            return found

        done = subprocess.CompletedProcess([], 0, _usage_json(0.25), "")
        fn = dict(manager._live_targets())["agy:work"]
        with (
            mock.patch.object(manager, "_reconcile_profiles", side_effect=replaced_after_second_check),
            mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/agy"),
            mock.patch("openbill.quotas.subprocess.run", return_value=done),
        ):
            manager._probe_single_agent("agy:work", fn)
        self.assertEqual(calls, 2)
        self.assertNotIn("agy:work", manager._cached_live)
        self.assertEqual(store.get_quota_cache(), {})

    def test_m2_known_stamp_never_vouches_for_a_stale_reading(self) -> None:
        self.make_profile("Work")
        store = self.make_store()
        manager = QuotaManager(store, self.make_cfg())
        manager.get_quotas()  # records the current stamp
        stale = {"_profileStamp": ["old", ""]}
        manager._cached_live["agy:work"] = {"status": "ok", "data": stale, "fetched_ms": 1, "error": None}
        store.upsert_quota_cache("agy:work", "ok", json.dumps(stale), 1)
        manager.get_quotas()
        self.assertNotIn("agy:work", manager._cached_live)
        self.assertEqual(store.get_quota_cache(), {})

    def test_l1_default_label_keeps_directory_casing(self) -> None:
        self.make_profile("Work")
        manager = QuotaManager(self.make_store(), self.make_cfg())
        self.assertEqual(self._row(manager.get_quotas())["account"]["label"], "Profile Work")
        done = subprocess.CompletedProcess([], 0, _usage_json(1.0), "")
        fn = dict(manager._live_targets())["agy:work"]
        with (
            mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/agy"),
            mock.patch("openbill.quotas.subprocess.run", return_value=done),
        ):
            manager._probe_single_agent("agy:work", fn)
        row = self._row(manager.get_quotas())
        self.assertEqual(row["fiveHour"]["usedPercent"], 0.0)
        self.assertEqual(row["account"]["label"], "Profile Work")

    def test_h2_interrupted_reconcile_is_redone_after_profiles_revert(self) -> None:
        brain = self.home / ".gemini" / "antigravity-cli" / "brain"
        _write_transcript(brain, "old", 1, age_sec=86400)
        _write_transcript(brain, "new", 2)
        store = self.make_store("pc.db")
        cfg = self.make_cfg(node_id="pc", node_name="PC", node_role="pc")
        hub = self.make_store("hub.db")
        sent: list[bool] = []
        fail_second = False

        def fake_post(_url: str, _token: str, body: dict, timeout: float = 20.0) -> dict:
            if fail_second and len(sent) == 1:
                raise OSError("hub went away")
            sent.append(body["replaceAll"])
            hub.ingest_pushed_batch(
                node_id=body["nodeId"],
                node_name=body["nodeName"],
                node_role=body["nodeRole"],
                pushed_ms=int(time.time() * 1000),
                events=body["events"],
                replace_all=body["replaceAll"],
            )
            return {
                "ok": True,
                "nodeId": body["nodeId"],
                "ingested": len(body["events"]),
                "rejected": 0,
                "committed": bool(body.get("commitBatch", True)),
                "committedRows": body.get("expectedRows", len(body["events"])),
            }

        def fake_sync(s: UsageStore, c: OpenBillConfig) -> dict:
            sync_antigravity(s, c)
            return {"elapsedMs": 0}

        def push() -> None:
            sent.clear()
            pusher.push_once(store, cfg, QuotaManager(store, cfg), target_url="http://hub", token="t", live_quotas=False)

        def held() -> list[str]:
            return sorted(e["session_id"] for e in hub.query_pushed_events(node_id="pc"))

        with (
            mock.patch.object(pusher, "post_ingest_payload", side_effect=fake_post),
            mock.patch.object(pusher, "sync_all_agents", side_effect=fake_sync),
            mock.patch.object(pusher, "CHUNK_SIZE", 1),
        ):
            push()
            self.assertEqual(held(), ["new", "old"])
            profile = self.make_profile("agy2")
            _write_transcript(profile / ".gemini" / "antigravity-cli" / "brain", "profile", 3, age_sec=172800)
            fail_second = True
            with self.assertRaises(OSError):
                push()
            self.assertEqual(held(), ["profile"])  # the Hub is left partial
            fail_second = False
            shutil.rmtree(profile)
            push()
            self.assertEqual(sent, [True, False])
            self.assertEqual(held(), ["new", "old"])
            push()
            self.assertNotIn(True, sent)

    def test_m3_cold_and_cached_dashboards_follow_remote_profiles(self) -> None:
        self.make_profile("idle")
        collector_cfg = self.make_cfg(
            node_id="r1", port=0, cache_db_path=str(self.root / "r1.db"), config_path=str(self.root / "r1.json")
        )
        server = create_server(collector_cfg, mode="collector", auto_sync=False)
        self.addCleanup(server.store.close)
        self.addCleanup(server.server_close)
        server.hub._last_local_sync_ms = int(time.time() * 1000)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        remote = RemoteNodeConfig(id="r1", name="R1", url=f"http://127.0.0.1:{server.server_address[1]}")
        store = self.make_store("hub.db")
        cfg = self.make_cfg(agy_profiles_enabled=False, codex_profiles_enabled=False, remote_nodes=[remote])
        hub = HubAggregator(store, cfg, QuotaManager(store, cfg))
        hub._last_local_sync_ms = int(time.time() * 1000)

        def options() -> list[str]:
            return [a["key"] for a in hub.build_dashboard(rng="7d")["availableAgents"] if ":" in a["key"]]

        with mock.patch("openbill.quotas.subprocess.run") as run:
            self.assertEqual(options(), ["agy:idle"])
        run.assert_not_called()

        # A later fetch learns of a new membership: the cached dashboard must not survive it
        hub._remote_cache["r1"] = {**hub._remote_cache["r1"], "profileAgents": ["agy:added"]}
        hub._remote_cache["r1"]["events_at"] = 0.0
        self.make_profile("added")
        shutil.rmtree(self.profiles / "idle")
        self.assertEqual(options(), ["agy:added"])

    def test_m4_malformed_quota_payloads_are_ignored(self) -> None:
        store = self.make_store()
        remote = RemoteNodeConfig(id="r1", name="R1", url="http://r1.invalid")
        cfg = self.make_cfg(agy_profiles_enabled=False, codex_profiles_enabled=False, remote_nodes=[remote])
        for node, payload in (("a", {"providers": 1, "refreshing": 1}), ("b", {"providers": [1, "x", None]})):
            store.ingest_pushed_batch(
                node_id=node, node_name=node, node_role="pc", pushed_ms=1, events=[], quotas_json=json.dumps(payload)
            )
        hub = HubAggregator(store, cfg, QuotaManager(store, cfg))
        hub._last_local_sync_ms = int(time.time() * 1000)
        answer = ({"providers": 1, "refreshing": 1, "events": [], "profileAgents": 1}, 1.0)
        with mock.patch("openbill.aggregator._http_get_json", return_value=answer):
            dash = hub.build_dashboard(rng="7d", include_quotas=True)
            payload = hub.build_quotas_payload(force=True)
        self.assertEqual({p["nodeId"] for p in dash["quotas"]}, {"vps"})
        self.assertEqual({p["nodeId"] for p in payload["providers"]}, {"vps"})


class TestEdgeRegressions(_ProfileCase):
    def _sign_in(self, profile: Path, email: str | None) -> None:
        cli_dir = profile / ".gemini" / "antigravity-cli"
        path = cli_dir / "antigravity-oauth-token-unified"
        if email is None:
            path.unlink(missing_ok=True)
        else:
            cli_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"id_token_email": email}), encoding="utf-8")

    def _remote_hub(self, **overrides: object) -> HubAggregator:
        remote = RemoteNodeConfig(id="r1", name="R1", url="http://r1.invalid")
        cfg = self.make_cfg(agy_profiles_enabled=False, codex_profiles_enabled=False, remote_nodes=[remote], **overrides)
        store = self.make_store("hub.db")
        hub = HubAggregator(store, cfg, QuotaManager(store, cfg))
        hub._last_local_sync_ms = int(time.time() * 1000)
        return hub

    def _options(self, hub: HubAggregator) -> list[str]:
        return [a["key"] for a in hub.build_dashboard(rng="7d")["availableAgents"] if ":" in a["key"]]

    def test_h1_interrupted_initial_backfill_is_replaced_on_retry(self) -> None:
        _write_transcript(self.home / ".gemini" / "antigravity-cli" / "brain", "main", 1)
        profile = self.make_profile("agy2")
        _write_transcript(profile / ".gemini" / "antigravity-cli" / "brain", "profile", 2, age_sec=86400)
        store = self.make_store("pc.db")
        cfg = self.make_cfg(node_id="pc", node_name="PC", node_role="pc")
        hub = self.make_store("hub.db")
        sent: list[bool] = []
        failing = True

        def fake_post(_url: str, _token: str, body: dict, timeout: float = 20.0) -> dict:
            if failing and sent:
                raise OSError("hub went away")
            sent.append(body["replaceAll"])
            hub.ingest_pushed_batch(
                node_id="pc",
                node_name="PC",
                node_role="pc",
                pushed_ms=int(time.time() * 1000),
                events=body["events"],
                replace_all=body["replaceAll"],
            )
            return {
                "ok": True,
                "nodeId": body["nodeId"],
                "ingested": len(body["events"]),
                "rejected": 0,
                "committed": bool(body.get("commitBatch", True)),
                "committedRows": body.get("expectedRows", len(body["events"])),
            }

        def fake_sync(s: UsageStore, c: OpenBillConfig) -> dict:
            sync_antigravity(s, c)
            return {"elapsedMs": 0}

        def push() -> None:
            pusher.push_once(store, cfg, QuotaManager(store, cfg), target_url="http://hub", token="t", live_quotas=False)

        def held() -> list[str]:
            return [e["session_id"] for e in hub.query_pushed_events(node_id="pc")]

        with (
            mock.patch.object(pusher, "post_ingest_payload", side_effect=fake_post),
            mock.patch.object(pusher, "sync_all_agents", side_effect=fake_sync),
            mock.patch.object(pusher, "CHUNK_SIZE", 1),
        ):
            with self.assertRaises(OSError):
                push()
            self.assertEqual(held(), ["profile"])
            failing = False
            sent.clear()
            shutil.rmtree(profile)
            push()
            self.assertEqual(sent, [True])
            self.assertEqual(held(), ["main"])
            sent.clear()
            push()
            self.assertEqual(sent, [False])

    def test_m1_sign_in_transitions_during_probe(self) -> None:
        profile = self.make_profile("agy2")
        cases = (
            (None, "new@example.com", None, False),
            ("old@example.com", None, None, False),
            (None, "new@example.com", "new@example.com", True),
        )
        for old, new, reading_email, kept in cases:
            with self.subTest(old=old, new=new, reading=reading_email):
                self._sign_in(profile, old)
                store = self.make_store(f"{old}-{new}-{kept}.db")
                manager = QuotaManager(store, self.make_cfg())
                data = {"account": {"email": reading_email}}

                def probe(_cli: str) -> dict:
                    self._sign_in(profile, new)
                    return data

                with mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/agy"):
                    manager._probe_single_agent("agy:agy2", probe)
                self.assertEqual("agy:agy2" in manager._cached_live, kept)
                self.assertEqual("agy:agy2" in store.get_quota_cache(), kept)

    def test_m2_advertised_profiles_beat_older_quota_cards(self) -> None:
        hub = self._remote_hub()
        cards = {"providers": [{"agent": "agy:old"}]}
        offline = {"id": "r1", "name": "R1", "role": "vps", "online": False, "latencyMs": None,
                   "lastSyncAt": None, "events": [], "error": None, "quotas": cards}
        cases = (
            ([], 2.0, 1.0, []),
            (["agy:new"], 2.0, 1.0, ["agy:new"]),
            (None, 2.0, 1.0, ["agy:old"]),
            (["agy:new"], 1.0, 2.0, ["agy:old"]),
        )
        for advertised, events_at, quotas_at, expected in cases:
            with self.subTest(advertised=advertised, quotas_at=quotas_at):
                hub._dash_cache.clear()
                hub._remote_cache["r1"] = {
                    "profileAgents": advertised, "events_started_at": events_at,
                    "quotas_started_at": quotas_at, "quotas": cards,
                }
                with mock.patch.object(hub, "_fetch_remote_node", return_value=offline):
                    self.assertEqual(self._options(hub), expected)
                    dash = hub.build_dashboard(rng="7d", include_quotas=True)
                keys = [a["key"] for a in dash["availableAgents"] if ":" in a["key"]]
                self.assertEqual(keys, expected)

    def test_m3_concurrent_partial_fetches_keep_each_others_fields(self) -> None:
        def answer(url: str, **_k: object) -> tuple[dict, float]:
            if "/events" in url:
                return {"events": [], "profileAgents": [{"key": "agy:ev"}]}, 1.0
            return {"providers": [{"agent": "agy:q"}]}, 1.0

        for slow in ("/events", "/quotas"):
            with self.subTest(slow=slow):
                hub = self._remote_hub()
                node = hub.cfg.remote_nodes[0]
                entered, release = threading.Event(), threading.Event()

                def fake_get(url: str, **kwargs: object) -> tuple[dict, float]:
                    if slow in url:
                        entered.set()
                        release.wait(5)
                    return answer(url)

                def fetch(events: bool) -> None:
                    hub._fetch_remote_node(node, None, False, not events, False, include_events=events)

                with mock.patch("openbill.aggregator._http_get_json", side_effect=fake_get):
                    worker = threading.Thread(target=fetch, args=(slow == "/events",))
                    worker.start()
                    self.assertTrue(entered.wait(5))
                    fetch(slow != "/events")
                    release.set()
                    worker.join(timeout=5)
                entry = hub._remote_cache["r1"]
                self.assertEqual(entry["profileAgents"], ["agy:ev"])
                self.assertEqual(entry["quotas"]["providers"][0]["agent"], "agy:q")
                self.assertGreater(entry["events_at"], 0.0)
                self.assertGreater(entry["quotas_at"], 0.0)

    def test_m3_cache_key_matches_cached_payload(self) -> None:
        hub = self._remote_hub()
        hub._remote_cache["r1"] = {"profileAgents": ["agy:before"], "events_at": 1.0}
        offline = {"id": "r1", "name": "R1", "role": "vps", "online": False, "latencyMs": None,
                   "lastSyncAt": None, "events": [], "error": None, "quotas": None}
        evaluate = __import__("openbill.aggregator").aggregator._evaluate_budget

        def concurrent_update(*args: object) -> dict:  # runs after the dropdown is built
            hub._remote_cache["r1"] = {"profileAgents": ["agy:after"], "events_at": 2.0}
            return evaluate(*args)

        with (
            mock.patch.object(hub, "_fetch_remote_node", return_value=offline),
            mock.patch("openbill.aggregator._evaluate_budget", side_effect=concurrent_update),
        ):
            self.assertEqual(self._options(hub), ["agy:before"])
        (key, (_, cached)), = hub._dash_cache.items()
        self.assertEqual(key[-1], ("agy:before",))
        self.assertIn("agy:before", [a["key"] for a in cached["availableAgents"]])

    def test_m4_non_string_provider_agents_are_dropped(self) -> None:
        hub = self._remote_hub()
        bad = {"providers": [{"agent": 123}, {"agent": []}, {"agent": {}}, {"agent": ""}, {}]}
        hub.store.ingest_pushed_batch(
            node_id="pc", node_name="PC", node_role="pc", pushed_ms=1, events=[], quotas_json=json.dumps(bad)
        )
        answer = ({**bad, "events": [], "profileAgents": [{"key": 123}, {"key": []}, {"key": {}}]}, 1.0)
        with mock.patch("openbill.aggregator._http_get_json", return_value=answer):
            dash = hub.build_dashboard(rng="7d", include_quotas=True)
            payload = hub.build_quotas_payload(force=True)
        self.assertEqual({p["nodeId"] for p in dash["quotas"]}, {"vps"})
        self.assertEqual({p["nodeId"] for p in payload["providers"]}, {"vps"})

    @unittest.skipUnless(os.name != "nt" and os.path.isdir("/proc/self/fd"), "needs /proc/self/fd")
    def test_l1_pinned_fds_are_released_by_close_and_gc(self) -> None:
        self.make_profile("agy2")
        store = self.make_store()

        def open_fds() -> int:
            gc.collect()
            return len(os.listdir("/proc/self/fd"))

        before = open_fds()
        manager = QuotaManager(store, self.make_cfg())
        manager.get_quotas()
        self.assertGreater(open_fds(), before)
        manager.close()
        manager.close()
        self.assertEqual(open_fds(), before)

        dropped = QuotaManager(store, self.make_cfg())
        dropped.get_quotas()
        self.assertGreater(open_fds(), before)
        del dropped
        self.assertEqual(open_fds(), before)


class TestFinalPolish(_ProfileCase):
    def _sign_in(self, profile: Path, email: str | None) -> None:
        cli_dir = profile / ".gemini" / "antigravity-cli"
        path = cli_dir / "antigravity-oauth-token-unified"
        if email is None:
            path.unlink(missing_ok=True)
        else:
            cli_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"id_token_email": email}), encoding="utf-8")

    def _remote_hub(self) -> HubAggregator:
        remote = RemoteNodeConfig(id="r1", name="R1", url="http://r1.invalid")
        cfg = self.make_cfg(agy_profiles_enabled=False, codex_profiles_enabled=False, remote_nodes=[remote])
        store = self.make_store("hub.db")
        hub = HubAggregator(store, cfg, QuotaManager(store, cfg))
        hub._last_local_sync_ms = int(time.time() * 1000)
        return hub

    def test_m1_identity_free_cli_reading_is_dropped_across_sign_in_changes(self) -> None:
        profile = self.make_profile("agy2")
        for old in (None, "a@example.com"):
            with self.subTest(old=old):
                self._sign_in(profile, old)
                store = self.make_store(f"{old}.db")
                manager = QuotaManager(store, self.make_cfg())

                def fake_run(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
                    self._sign_in(profile, "b@example.com")
                    return subprocess.CompletedProcess([], 0, _usage_json(0.25), "")

                fn = dict(manager._live_targets())["agy:agy2"]
                with (
                    mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/agy"),
                    mock.patch("openbill.quotas.subprocess.run", side_effect=fake_run),
                ):
                    manager._probe_single_agent("agy:agy2", fn)
                    self.assertNotIn("agy:agy2", manager._cached_live)
                    self.assertEqual(store.get_quota_cache(), {})
                    # Once the sign-in is stable, the next reading is kept
                    manager._probe_single_agent("agy:agy2", fn)
                data = manager._cached_live["agy:agy2"]["data"]
                self.assertEqual(data["account"]["email"], "b@example.com")
                self.assertNotIn("_identitySource", data)

    def test_m2_removed_profile_card_is_not_restored_from_cache(self) -> None:
        hub = self._remote_hub()
        advertised = [{"key": "agy:old"}]

        def fake_get(url: str, **_k: object) -> tuple[dict, float]:
            if "/events" in url:
                return {"events": [], "profileAgents": list(advertised)}, 1.0
            return {"providers": [{"agent": "agy:old"}, {"agent": "agy"}]}, 1.0

        def agents() -> list[str]:
            return [p["agent"] for p in hub.build_quotas_payload()["providers"] if p["nodeId"] == "r1"]

        with mock.patch("openbill.aggregator._http_get_json", side_effect=fake_get) as get:
            self.assertEqual(agents(), ["agy:old", "agy"])
            advertised.clear()
            hub._fetch_remote_node(hub.cfg.remote_nodes[0], None, True, False, False)
            calls = get.call_count
            self.assertEqual(agents(), ["agy"])
            self.assertEqual(get.call_count, calls)  # served from the quota cache

    def test_m3_superseded_events_never_enter_the_dashboard_cache(self) -> None:
        hub = self._remote_hub()
        entered, release = threading.Event(), threading.Event()
        calls: list[str] = []

        def fake_get(url: str, **_k: object) -> tuple[dict, float]:
            calls.append(url)
            if len(calls) == 1:
                entered.set()
                release.wait(5)
                return {"events": [], "profileAgents": [{"key": "agy:older"}]}, 1.0
            return {"events": [], "profileAgents": [{"key": "agy:newer"}]}, 1.0

        with mock.patch("openbill.aggregator._http_get_json", side_effect=fake_get):
            worker = threading.Thread(target=hub.build_dashboard, kwargs={"rng": "7d"})
            worker.start()
            self.assertTrue(entered.wait(5))
            hub.build_dashboard(rng="7d")
            release.set()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            options = [a["key"] for a in hub.build_dashboard(rng="7d")["availableAgents"] if ":" in a["key"]]
        self.assertEqual(options, ["agy:newer"])
        (_, cached), = hub._dash_cache.values()
        self.assertNotIn("agy:older", [a["key"] for a in cached["availableAgents"]])

    def test_l1_probe_finishing_after_close_touches_nothing(self) -> None:
        self.make_profile("agy2")
        store = self.make_store()
        for agent in ("agy:agy2", "codex"):
            with self.subTest(agent=agent):
                manager = QuotaManager(store, self.make_cfg())
                manager.get_quotas()

                def probe(_cli: str) -> dict:
                    manager.close()
                    store_spy.reset_mock()
                    reopen.reset_mock()
                    return {"account": None}

                with (
                    mock.patch.object(manager, "store", wraps=store) as store_spy,
                    mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/cli"),
                    mock.patch("openbill.quotas.os.open") as reopen,
                ):
                    manager._probe_single_agent(agent, probe)
                    self.assertEqual(manager.start_background_refresh(), [])
                reopen.assert_not_called()
                self.assertEqual(store_spy.mock_calls, [])
                self.assertEqual(manager._profile_pins, {})
                self.assertNotIn(agent, manager._cached_live)


class TestAgentOptionsScript(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_dropdown_merges_profiles_from_quota_cards(self) -> None:
        app = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")
        start = app.index("function renderAgentOptions(")
        function = app[start : app.index("function updateExportLink(", start)]
        script = """
const AGY_PROFILE_PREFIX = "agy:", CODEX_PROFILE_PREFIX = "codex:", FAMILY_SHADES = 5;
let profileColorMap = new Map();
const sel = { dataset: {}, writes: 0, value: "", set innerHTML(v) { this.html = v; this.writes += 1; } };
const document = { getElementById: () => sel };
const escapeHtml = (s) => s;
const agentLabel = (a) => a;
const state = { agent: "all", quotas: { providers: [{ agent: "agy" }, { agent: "agy:idle" }, { agent: "agy:idle" }] } };
""" + function + """
const list = [{ key: "agy", name: "Antigravity" }, { key: "opencode", name: "OpenCode" }];
renderAgentOptions(list);
renderAgentOptions(list);
console.log(JSON.stringify({ keys: [...sel.html.matchAll(/value="([^"]+)"/g)].map((m) => m[1]), writes: sel.writes }));
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), {"keys": ["all", "agy", "agy:idle", "opencode"], "writes": 1})

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_non_string_agents_and_stale_quota_cards(self) -> None:
        app = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")

        def chunk(first: str, after: str) -> str:
            start = app.index(first)
            return app[start : app.index(after, start)]

        script = (
            '''
const AGY_PROFILE_PREFIX = "agy:", CODEX_PROFILE_PREFIX = "codex:", FAMILY_SHADES = 5, AGENT_NAMES = { agy: "Antigravity" }, AGENT_COLORS = {};
let profileColorMap = new Map();
const sel = { dataset: {}, value: "", set innerHTML(v) { this.html = v; } };
const document = { getElementById: () => sel };
const escapeHtml = (s) => s;
const bad = [123, [], {}, null, undefined];
const state = { agent: "all", quotas: { providers: [...bad.map((agent) => ({ agent })), null, { agent: "agy:gone" }] } };
'''
            + chunk("function agentLabel(", "function seriesColor(")
            + chunk("function renderAgentOptions(", "function updateExportLink(")
            + '''
bad.forEach((v) => { agentLabel(v); agentColor(v); });
const list = [{ key: "agy", name: "Antigravity" }, ...bad.map((key) => ({ key }))];
const keys = () => [...sel.html.matchAll(/value="([^"]+)"/g)].map((m) => m[1]);
state.quotasSeq = 2; state.dashboardSeq = 1; renderAgentOptions(list);
const newer = keys();
state.dashboardSeq = 3; renderAgentOptions(list);
console.log(JSON.stringify({ newer, older: keys() }));
'''
        )
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), {"newer": ["all", "agy", "agy:gone"], "older": ["all", "agy"]})

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_out_of_order_responses_are_discarded(self) -> None:
        app = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")
        start = app.index("async function loadDashboard(")
        end = app.index("\n}\n", app.index("async function loadQuotas(")) + 3
        script = (
            '''
const state = { requestSeq: 0, latestDashboardSeq: 0, latestQuotasSeq: 0, dashboardSeq: 0, quotasSeq: 0 };
const el = {}, document = { getElementById: () => el };
const pending = [], shown = [];
const apiJson = () => new Promise((resolve, reject) => pending.push({ resolve, reject }));
const updateExportLink = () => {}, renderSyncStatus = () => {}, renderNodeTabs = () => {}, renderNodeStrip = () => {};
const renderKpis = () => {}, renderModelInsights = () => {}, renderChart = () => {}, renderTable = () => {};
const renderAgentOptions = () => {}, renderQuotas = (d) => shown.push(d.tag), showError = (m) => m && shown.push(m);
'''
            + app[start:end]
            + '''
(async () => {
  const out = {};
  for (const [name, load, key] of [["dashboard", loadDashboard, "dashboardSeq"], ["quotas", loadQuotas, "quotasSeq"]]) {
    const runs = [load(), load(), load()];
    const [older, failing, newest] = pending.splice(0);
    newest.resolve({ tag: "new" });
    await runs[2];
    const seq = state[key];
    older.resolve({ tag: "old", refreshing: ["x"] });
    failing.reject(new Error("late"));
    await Promise.all(runs);
    out[name] = { tag: state[name].tag, kept: state[key] === seq };
  }
  console.log(JSON.stringify({ ...out, shown }));
})();
'''
        )
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=20).stdout
        kept = {"tag": "new", "kept": True}
        self.assertEqual(json.loads(out), {"dashboard": kept, "quotas": kept, "shown": ["new"]})


class TestDashboardAndIngest(_ProfileCase):
    def _hub(self, store: UsageStore, cfg: OpenBillConfig) -> HubAggregator:
        hub = HubAggregator(store, cfg, QuotaManager(store, cfg))
        hub._last_local_sync_ms = int(time.time() * 1000)  # events are synced explicitly below
        return hub

    def test_grouping_agent_filter_options_and_csv(self) -> None:
        _write_transcript(self.home / ".gemini" / "antigravity-cli" / "brain", "a", 100)
        profile = self.make_profile("agy2")
        _write_transcript(profile / ".gemini" / "antigravity-cli" / "brain", "b", 200)
        self.make_profile("idle")
        store = self.make_store()
        cfg = self.make_cfg()
        sync_antigravity(store, cfg)
        hub = self._hub(store, cfg)

        dash = hub.build_dashboard(rng="7d", group_by="agent")
        names = {g["key"]: g["name"] for g in dash["byAgent"]}
        self.assertEqual(names, {"agy": "Antigravity", "agy:agy2": "Antigravity (agy2)"})

        only = hub.build_dashboard(rng="7d", agent_filter="agy:agy2")
        self.assertEqual(only["totals"]["inputTokens"], 200)
        self.assertEqual(
            [a["key"] for a in only["availableAgents"]],
            ["claude", "codex", "agy", "agy:agy2", "agy:idle", "opencode", "ohmypi"],
        )
        csv_text = hub.build_csv(rng="7d", agent_filter="agy:agy2")
        self.assertEqual(len(csv_text.strip().splitlines()), 2)
        self.assertIn(",agy:agy2,", csv_text)

    def test_idle_pushed_and_remote_profiles_are_selectable(self) -> None:
        store = self.make_store()
        remote = RemoteNodeConfig(id="r1", name="R1", url="http://r1.invalid")
        cfg = self.make_cfg(agy_profiles_enabled=False, codex_profiles_enabled=False, remote_nodes=[remote])
        store.ingest_pushed_batch(
            node_id="pc",
            node_name="PC",
            node_role="pc",
            pushed_ms=int(time.time() * 1000),
            events=[],
            quotas_json=json.dumps({"providers": [{"agent": "agy:pushed"}]}),
        )
        hub = self._hub(store, cfg)
        hub._remote_cache["r1"] = {"quotas": {"providers": [{"agent": "agy:remote"}]}}
        offline = {"id": "r1", "name": "R1", "role": "vps", "online": False, "latencyMs": None,
                   "lastSyncAt": None, "events": [], "error": "offline", "quotas": None}
        with mock.patch.object(hub, "_fetch_remote_node", return_value=offline):
            dash = hub.build_dashboard(rng="7d")
        keys = [a["key"] for a in dash["availableAgents"]]
        self.assertEqual(keys, ["claude", "codex", "agy", "agy:pushed", "agy:remote", "opencode", "ohmypi"])

    def test_pushed_profile_events_and_quota_cards(self) -> None:
        profile = self.make_profile("agy2")
        _write_transcript(profile / ".gemini" / "antigravity-cli" / "brain", "b", 200)
        pc_store = self.make_store("pc.db")
        pc_cfg = self.make_cfg(node_id="pc", node_name="PC", node_role="pc")
        sync_antigravity(pc_store, pc_cfg)
        events = [{k: v for k, v in e.items() if k != "project_path"} for e in pc_store.query_events()]
        quotas = QuotaManager(pc_store, pc_cfg).get_quotas()

        # The hub itself has no local profiles: everything about `agy:agy2` comes from the push
        hub_store = self.make_store("hub.db")
        hub_cfg = self.make_cfg(agy_profiles_enabled=False, codex_profiles_enabled=False)
        hub_store.ingest_pushed_batch(
            node_id="pc",
            node_name="PC",
            node_role="pc",
            pushed_ms=int(time.time() * 1000),
            events=events,
            quotas_json=json.dumps(quotas),
        )
        hub = self._hub(hub_store, hub_cfg)
        dash = hub.build_dashboard(node_filter="pc", rng="7d", agent_filter="agy:agy2", include_quotas=True)
        self.assertEqual(dash["totals"]["inputTokens"], 200)
        self.assertIn({"key": "agy:agy2", "name": "Antigravity (agy2)"}, dash["availableAgents"])
        card = next(p for p in dash["quotas"] if p["agent"] == "agy:agy2")
        self.assertEqual(card["id"], "pc:agy:agy2")
        self.assertEqual(card["name"], "Antigravity (agy2)")


if __name__ == "__main__":
    unittest.main()
