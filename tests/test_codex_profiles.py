"""Tests for isolated Codex profiles (`~/.codex-profiles/<name>`). Hermetic: HOME is a temp dir."""

from __future__ import annotations

import errno
import gc
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from openbill import pusher, quotas as quotas_module
from openbill.aggregator import HubAggregator
from openbill.config import OpenBillConfig, RemoteNodeConfig, load_config
from openbill.pacing import quota_account_key
from openbill.parsers.antigravity import format_agent_label, is_profile_agent, open_profile_file
from openbill.parsers.codex import (
    codex_profile_agent_id,
    codex_profile_name,
    discover_codex_profiles,
    discover_codex_profiles_checked,
    is_codex_profile_agent,
    sync_codex,
)
from openbill.quotas import (
    CODEX_PROBE_LOCK,
    QuotaManager,
    build_codex_profile_env,
    find_cli_binary,
    probe_codex_cli,
    probe_codex_profile_cli,
)
from openbill.storage import UsageStore


_AUDIT: dict = {"on": False, "opened": []}


def _audit(event: str, args: tuple) -> None:
    if _AUDIT["on"] and event == "open" and args:
        _AUDIT["opened"].append(str(args[0]))


sys.addaudithook(_audit)


def _symlink_or_skip(case: unittest.TestCase, link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno == errno.EPERM:
            case.skipTest(f"symlinks not permitted: {exc}")
        raise


def _rate_limits(used: float) -> dict:
    return {"limit_id": "codex", "plan_type": "plus", "primary": {"used_percent": used, "window_minutes": 300, "resets_at": 4_000_000_000}}


def _write_rollout(home: Path, session: str, input_tokens: int, *, sub: str = "sessions", used: float | None = None, age_sec: int = 60) -> Path:
    path = home / sub / f"rollout-{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age_sec))
    payload: dict = {"type": "token_count", "info": {"total_token_usage": {"input_tokens": input_tokens, "output_tokens": 10, "total_tokens": input_tokens + 10}}}
    if used is not None:
        payload["rate_limits"] = _rate_limits(used)
    records = [
        {"timestamp": stamp, "type": "session_meta", "payload": {"id": session, "cwd": "/proj"}},
        {"timestamp": stamp, "type": "turn_context", "payload": {"model": "gpt-test"}},
        {"timestamp": stamp, "type": "event_msg", "payload": payload},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


class _FakeAppServer:
    """Stands in for `subprocess.Popen([codex, "app-server"])`."""

    def __init__(self, used: float, email: str | None, during: object = None) -> None:
        replies = [
            {"id": 1, "result": {"ok": True}},
            {"id": 2, "result": {"rateLimits": {"primary": {"usedPercent": used, "windowDurationMins": 300, "resetsAt": 4_000_000_000}}}},
            {"id": 3, "result": {"account": {"type": "chatgpt", "email": email}} if email else {}},
        ]
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(json.dumps(r) + "\n" for r in replies))
        self.pid = 0
        if callable(during):
            during()

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _popen(used: float = 25.0, email: str | None = "two@example.com", during: object = None):
    return mock.patch("openbill.quotas.subprocess.Popen", side_effect=lambda *_a, **_k: _FakeAppServer(used, email, during))


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.profiles = self.home / ".codex-profiles"
        self.profiles.mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CODEX_HOME", None)

    def make_profile(self, name: str = "codex2") -> Path:
        home = self.profiles / name
        home.mkdir()
        self.sign_in(home)
        return home

    def sign_in(self, profile: Path, content: str = "secret") -> None:
        """(Re)write `auth.json` with an mtime in the past, as a real sign-in precedes its sessions."""
        auth = profile / "auth.json"
        auth.write_text(content, encoding="utf-8")
        past = time.time() - 3600 + len(content)
        os.utime(auth, (past, past))

    def make_cfg(self, **overrides: object) -> OpenBillConfig:
        values: dict = {
            "node_id": "vps",
            "node_name": "VPS",
            "node_role": "vps",
            "live_probes_enabled": False,
            "wsl_enabled": False,
            "agy_profiles_enabled": False,
            "cache_db_path": str(self.root / "cache.db"),
        }
        values.update(overrides)
        return OpenBillConfig(**values)

    def make_store(self, name: str = "cache.db") -> UsageStore:
        store = UsageStore(self.root / name)
        self.addCleanup(store.close)
        return store

    def make_manager(self, store: UsageStore, cfg: OpenBillConfig | None = None) -> QuotaManager:
        manager = QuotaManager(store, cfg or self.make_cfg())
        self.addCleanup(manager.close)
        return manager

    def probe(self, manager: QuotaManager, **fake: object) -> None:
        fn = dict(manager._live_targets())["codex:codex2"]
        with mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/codex"), _popen(**fake):
            manager._probe_single_agent("codex:codex2", fn)

    def row(self, manager: QuotaManager, agent: str = "codex:codex2") -> dict:
        return next(p for p in manager.get_quotas(live_override=False)["providers"] if p["agent"] == agent)


class TestDiscovery(_Case):
    def test_fresh_login_is_discovered_without_reading_auth(self) -> None:
        profile = self.make_profile()
        (profile / "log").mkdir()
        (profile / "tmp").mkdir()
        _AUDIT["opened"].clear()
        _AUDIT["on"] = True
        try:
            store = self.make_store()
            cfg = self.make_cfg(live_probes_enabled=True)
            self.assertEqual(discover_codex_profiles(cfg), [("codex2", profile)])
            sync_codex(store, cfg)
            manager = self.make_manager(store, cfg)
            self.probe(manager)
            self.row(manager)
        finally:
            _AUDIT["on"] = False
        self.assertTrue(_AUDIT["opened"])  # the hook is live
        self.assertEqual([p for p in _AUDIT["opened"] if "auth.json" in p], [])

    def test_every_marker_is_enough_and_unrelated_content_is_not(self) -> None:
        for i, marker in enumerate(("sessions", "archived_sessions", "log", "config.toml", "history.jsonl", "version.json", "state_5.sqlite")):
            (self.profiles / f"p{i}").mkdir()
            (self.profiles / f"p{i}" / marker).touch()
        (self.profiles / "other" / "tmp").mkdir(parents=True)
        self.assertEqual([n for n, _ in discover_codex_profiles(self.make_cfg())], [f"p{i}" for i in range(7)])

    def test_rejects_invalid_colliding_and_escaping_entries(self) -> None:
        for bad in ("codex", "CODEX", ".hidden", "-dash", "has space", "x" * 33):
            (self.profiles / bad / "log").mkdir(parents=True, exist_ok=True)
        (self.profiles / "file").write_text("x", encoding="utf-8")
        outside = self.root / "outside"
        (outside / "sessions").mkdir(parents=True)
        _symlink_or_skip(self, self.profiles / "escape", outside)
        (self.profiles / "linked").mkdir()
        _symlink_or_skip(self, self.profiles / "linked" / "sessions", outside / "sessions")
        self.assertEqual(discover_codex_profiles(self.make_cfg()), [])

    def test_disabled_custom_and_missing_dir_and_errors(self) -> None:
        self.make_profile()
        self.assertEqual(discover_codex_profiles(self.make_cfg(codex_profiles_enabled=False)), [])
        self.assertEqual(discover_codex_profiles_checked(self.make_cfg(codex_profiles_dir=str(self.root / "no"))), ([], True))
        with mock.patch("openbill.parsers.codex.os.scandir", side_effect=PermissionError):
            self.assertEqual(discover_codex_profiles_checked(self.make_cfg()), ([], False))

    def test_keys_labels_config_and_pacing(self) -> None:
        self.assertEqual(codex_profile_agent_id("Work"), "codex:work")
        self.assertEqual(codex_profile_name("codex:work"), "work")
        for other in ("codex", "codex:", "codex:a b", "agy:x"):
            self.assertFalse(is_codex_profile_agent(other))
        self.assertTrue(is_profile_agent("agy:x"))
        self.assertEqual(format_agent_label("codex:codex2"), "OpenAI Codex (codex2)")
        account = {"email": "a@example.com"}
        self.assertEqual(quota_account_key("n", " codex:codex2 ", account), quota_account_key("m", "codex:codex2", account))
        self.assertNotEqual(quota_account_key("n", "codex", account), quota_account_key("n", "codex:codex2", account))
        path = self.root / "openbill.json"
        path.write_text(json.dumps({"codex_profile_labels": {"codex2": "Work"}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"OPENBILL_CODEX_PROFILES_DIR": "/x", "OPENBILL_CODEX_PROFILES_ENABLED": "0"}):
            cfg = load_config(path)
        self.assertEqual((cfg.codex_profiles_enabled, cfg.codex_profiles_dir, cfg.codex_profile_labels), (False, "/x", {"codex2": "Work"}))


class TestTranscripts(_Case):
    def events(self, store: UsageStore) -> list[tuple[str, str]]:
        return sorted((e["agent"], e["event_id"]) for e in store.query_events())

    def test_ids_are_isolated_per_profile_and_session_dir(self) -> None:
        _write_rollout(self.home / ".codex", "s", 100)
        profile = self.make_profile()
        _write_rollout(profile, "s", 200)
        archived = _write_rollout(profile, "s", 300, sub="archived_sessions")
        store, cfg = self.make_store(), self.make_cfg()
        self.assertTrue(sync_codex(store, cfg)["scanComplete"])
        self.assertEqual(
            self.events(store),
            [
                ("codex", "codex:s:t1"),
                ("codex:codex2", "codex:codex2:archived_sessions:s:t1"),
                ("codex:codex2", "codex:codex2:sessions:s:t1"),
            ],
        )
        self.assertEqual(sync_codex(store, cfg)["files_updated"], 0)
        archived.unlink()
        sync_codex(store, cfg)
        self.assertEqual(len(store.query_events()), 2)
        shutil.rmtree(profile)
        sync_codex(store, cfg)
        self.assertEqual(self.events(store), [("codex", "codex:s:t1")])

    def test_transient_errors_and_disabling_keep_history(self) -> None:
        profile = self.make_profile()
        _write_rollout(profile, "s", 5, used=10)
        store, cfg = self.make_store(), self.make_cfg()
        sync_codex(store, cfg)
        for target in ("discover_codex_profiles_checked", "safe_walk_suffix"):
            value = ([], False)
            with mock.patch(f"openbill.parsers.codex.{target}", return_value=value):
                self.assertFalse(sync_codex(store, cfg)["scanComplete"])
            self.assertEqual(len(store.query_events()), 1)
            self.assertEqual(len(store.get_local_rate_limits()), 1)
        sync_codex(store, self.make_cfg(codex_profiles_enabled=False))
        self.assertEqual(len(store.query_events()), 1)

    def test_escaping_and_symlinked_rollouts_are_never_read(self) -> None:
        outside = _write_rollout(self.root / "outside", "secret", 999)
        profile = self.make_profile()
        _write_rollout(profile, "own", 1)
        _symlink_or_skip(self, profile / "sessions" / "rollout-link.jsonl", outside)
        _symlink_or_skip(self, profile / "archived_sessions", outside.parent)
        store = self.make_store()
        sync_codex(store, self.make_cfg())
        self.assertEqual([e["session_id"] for e in store.query_events()], ["own"])

    def test_profile_used_as_primary_home_is_never_double_counted(self) -> None:
        _write_rollout(self.home / ".codex", "main", 1)
        profile = self.make_profile()
        _write_rollout(profile, "own", 2)
        store, cfg = self.make_store(), self.make_cfg()
        sync_codex(store, cfg)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(profile)}):
            sync_codex(store, cfg)
        self.assertEqual([e["agent"] for e in store.query_events()], ["codex:codex2"])


class TestProbes(_Case):
    def test_env_is_scrubbed_and_pinned(self) -> None:
        profile = self.make_profile()
        parent = {"CODEX_HOME": "/primary", "CODEX_API_KEY": "a", "OPENAI_API_KEY": "b", "OPENAI_BASE_URL": "c", "KEEP": "1"}
        with mock.patch.dict(os.environ, parent), _popen() as popen:
            env = build_codex_profile_env(profile)
            data = probe_codex_profile_cli("/bin/codex", profile_name="codex2", profile_home=profile)
        self.assertEqual(popen.call_args.kwargs["env"], env)
        self.assertEqual([k for k in env if k.upper().startswith(("CODEX_", "OPENAI_"))], ["CODEX_HOME"])
        self.assertEqual((env["CODEX_HOME"], env["KEEP"]), (str(profile), "1"))
        assert data is not None
        self.assertEqual(data["account"]["email"], "two@example.com")
        self.assertNotIn("_identitySource", data)

    def test_escaping_paths_and_deleted_profiles_are_not_launched(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        for i, rel in enumerate(("sessions", "archived_sessions", "config.toml", "auth.json")):
            profile = self.make_profile(f"p{i}")
            (profile / rel).unlink(missing_ok=True)
            (profile / "log").mkdir()
            _symlink_or_skip(self, profile / rel, outside)
            with _popen() as popen:
                self.assertIsNone(probe_codex_profile_cli("/bin/codex", profile_name=f"p{i}", profile_home=profile))
            popen.assert_not_called()
        with _popen() as popen:
            self.assertIsNone(probe_codex_profile_cli("/bin/codex", profile_name="x", profile_home=self.profiles / "x"))
        popen.assert_not_called()

    def test_profile_replaced_while_queued_is_not_launched(self) -> None:
        profile = self.make_profile()
        queued = threading.Event()
        identity = quotas_module._codex_profile_identity

        def noting(*args: object) -> object:
            result = identity(*args)  # type: ignore[arg-type]
            queued.set()
            return result

        with mock.patch.object(quotas_module, "_codex_profile_identity", side_effect=noting), _popen() as popen:
            with CODEX_PROBE_LOCK:
                worker = threading.Thread(
                    target=probe_codex_profile_cli,
                    args=("/bin/codex",),
                    kwargs={"profile_name": "codex2", "profile_home": profile},
                )
                worker.start()
                self.assertTrue(queued.wait(5))
                self.sign_in(profile, "another account")
            worker.join(timeout=5)
        popen.assert_not_called()

    def test_primary_and_profile_probes_are_serialized(self) -> None:
        profile = self.make_profile()
        held: list[bool] = []
        with _popen(during=lambda: held.append(CODEX_PROBE_LOCK.locked())):
            probe_codex_cli("/bin/codex")
            probe_codex_profile_cli("/bin/codex", profile_name="codex2", profile_home=profile)
        self.assertEqual(held, [True, True])
        with _popen() as popen:
            with CODEX_PROBE_LOCK:
                worker = threading.Thread(target=probe_codex_cli, args=("/bin/codex",))
                worker.start()
                time.sleep(0.05)
                popen.assert_not_called()
            worker.join(timeout=5)
        popen.assert_called_once()

    def test_cli_path_override(self) -> None:
        base, own = self.root / "codex", self.root / "codex-own"
        base.touch()
        own.touch()
        self.assertEqual(find_cli_binary("codex:work", self.make_cfg(cli_paths={"codex": str(base)})), str(base))
        cfg = self.make_cfg(cli_paths={"codex": str(base), "codex:Work": str(own)})
        self.assertEqual(find_cli_binary("codex:work", cfg), str(own))


class TestQuotaCards(_Case):
    def test_identity_before_and_after_probe_and_card_order(self) -> None:
        self.make_profile()
        store = self.make_store()
        manager = self.make_manager(store)
        agents = [p["agent"] for p in manager.get_quotas()["providers"]]
        self.assertEqual(agents, ["claude", "codex", "codex:codex2", "agy", "opencode", "ohmypi"])
        self.assertEqual(self.row(manager)["account"]["label"], "Profile codex2")
        labelled = self.make_manager(store, self.make_cfg(codex_profile_labels={"CODEX2": "Work"}))
        self.assertEqual(self.row(labelled)["account"]["label"], "Work")
        self.probe(manager)
        row = self.row(manager)
        self.assertEqual((row["name"], row["fiveHour"]["usedPercent"]), ("OpenAI Codex (codex2)", 25.0))
        self.assertEqual((row["account"]["email"], row["account"]["authMode"]), ("two@example.com", "ChatGPT OAuth"))
        self.assertIsNone(self.row(manager, "codex")["fiveHour"]["usedPercent"])

    def test_local_rate_limits_stay_per_profile_and_sign_in(self) -> None:
        _write_rollout(self.home / ".codex", "main", 1, used=11)
        profile = self.make_profile()
        _write_rollout(profile, "own", 2, used=77)
        store, cfg = self.make_store(), self.make_cfg()
        sync_codex(store, cfg)
        manager = self.make_manager(store, cfg)
        self.assertEqual(self.row(manager, "codex")["fiveHour"]["usedPercent"], 11.0)
        self.assertEqual(self.row(manager)["fiveHour"]["usedPercent"], 77.0)
        self.assertEqual(self.row(manager)["source"], "local_log")

        later = time.time() + 600  # signed in again after that reading
        os.utime(profile / "auth.json", (later, later))
        self.assertIsNone(self.row(manager)["fiveHour"]["usedPercent"])

        shutil.rmtree(profile)
        sync_codex(store, cfg)
        self.assertEqual([r["agent"] for r in store.get_local_rate_limits()], ["codex"])

    def test_replacement_and_relogin_drop_the_cached_reading(self) -> None:
        profile = self.make_profile()
        store = self.make_store()
        manager = self.make_manager(store)
        for change in (lambda: self.sign_in(profile, "other"), lambda: (shutil.rmtree(profile), self.make_profile())):
            self.probe(manager)
            self.assertEqual(self.row(manager)["fiveHour"]["usedPercent"], 25.0)
            change()
            self.assertIsNone(self.row(manager)["fiveHour"]["usedPercent"])
            self.assertNotIn("codex:codex2", store.get_quota_cache())
        self.probe(manager)
        shutil.rmtree(profile)
        manager.get_quotas()
        self.assertEqual(store.get_quota_cache(), {})

    def test_changes_during_a_probe(self) -> None:
        profile = self.make_profile()

        def replace() -> None:
            shutil.rmtree(profile)
            self.make_profile()

        cases = (
            ("replaced", replace, "two@example.com", False),
            ("signed-out", lambda: (profile / "auth.json").unlink(), "two@example.com", False),
            ("unnamed", lambda: self.sign_in(profile, "changed-1"), None, False),
            ("refreshed", lambda: self.sign_in(profile, "changed-22"), "two@example.com", False),
        )
        for name, during, email, kept in cases:
            with self.subTest(name):
                self.sign_in(profile)
                store = self.make_store(f"{name}.db")
                manager = self.make_manager(store)
                self.probe(manager, during=during, email=email)
                self.assertEqual("codex:codex2" in store.get_quota_cache(), kept)

    @unittest.skipUnless(os.name != "nt" and os.path.isdir("/proc/self/fd"), "needs /proc/self/fd")
    def test_close_releases_pinned_fds(self) -> None:
        self.make_profile()
        store = self.make_store()
        gc.collect()
        before = len(os.listdir("/proc/self/fd"))
        manager = QuotaManager(store, self.make_cfg())
        manager.get_quotas()
        self.assertEqual(len(os.listdir("/proc/self/fd")), before + 1)
        manager.close()
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)


class TestReviewRegressions(_Case):
    def test_hard_linked_rollout_is_never_opened(self) -> None:
        profile = self.make_profile()
        _write_rollout(profile, "own", 1)
        link = profile / "sessions" / "rollout-link.jsonl"
        try:
            os.link(profile / "auth.json", link)
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EACCES):
                raise
            self.skipTest(f"hard links not permitted: {exc}")
        store = self.make_store()
        _AUDIT["opened"].clear()
        _AUDIT["on"] = True
        try:
            self.assertTrue(sync_codex(store, self.make_cfg())["scanComplete"])
        finally:
            _AUDIT["on"] = False
        self.assertTrue(any("rollout-own" in p for p in _AUDIT["opened"]))
        self.assertEqual([p for p in _AUDIT["opened"] if "rollout-link" in p or "auth.json" in p], [])
        self.assertEqual([e["session_id"] for e in store.query_events()], ["own"])
        with self.assertRaisesRegex(OSError, "hard-linked"):
            open_profile_file(link, profile)

    def test_relogin_mid_probe_discards_the_old_account(self) -> None:
        profile = self.make_profile()
        store = self.make_store()
        manager = self.make_manager(store)
        self.probe(manager, email="a@example.com", during=lambda: self.sign_in(profile, "account b"))
        self.assertEqual(store.get_quota_cache(), {})
        self.assertIsNone(self.row(manager)["fiveHour"]["usedPercent"])

    def test_codex_home_on_a_profile_is_probed_only_as_that_profile(self) -> None:
        profile = self.make_profile()
        store = self.make_store()
        store.upsert_quota_cache("codex", "ok", json.dumps({"fiveHour": {"available": True, "usedPercent": 9.0}}), 1, None)
        manager = self.make_manager(store)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(profile)}):
            self.assertNotIn("codex", dict(manager._live_targets()))
            with mock.patch("openbill.quotas.find_cli_binary", return_value="/bin/codex"), _popen() as popen:
                manager._probe_single_agent("codex", probe_codex_cli)
                popen.assert_not_called()
                manager._probe_single_agent("codex:codex2", dict(manager._live_targets())["codex:codex2"])
                popen.assert_called_once()
                self.assertEqual(popen.call_args.kwargs["env"]["CODEX_HOME"], str(profile))
            self.assertIsNone(self.row(manager, "codex")["fiveHour"]["usedPercent"])
            self.assertEqual(self.row(manager)["fiveHour"]["usedPercent"], 25.0)
        self.assertIn("codex", dict(manager._live_targets()))

    def test_partial_discovery_keeps_history_and_rate_limits(self) -> None:
        kept = self.make_profile()
        other = self.make_profile("other")
        rollout = _write_rollout(kept, "a", 1, used=10)
        _write_rollout(other, "b", 2, used=20)
        store, cfg = self.make_store(), self.make_cfg()
        sync_codex(store, cfg)
        rollout.unlink()
        with mock.patch("openbill.parsers.codex.discover_codex_profiles_checked", return_value=([("codex2", kept)], False)):
            self.assertFalse(sync_codex(store, cfg)["scanComplete"])
        self.assertEqual(len(store.query_events()), 2)
        self.assertEqual(sorted(r["agent"] for r in store.get_local_rate_limits()), ["codex:codex2", "codex:other"])

    def test_replaced_profile_without_rate_limits_drops_the_old_reading(self) -> None:
        profile = self.make_profile()
        _write_rollout(profile, "old", 1, used=77)
        store, cfg = self.make_store(), self.make_cfg()
        sync_codex(store, cfg)
        sync_codex(store, cfg)  # an unchanged file keeps its reading
        self.assertEqual(len(store.get_local_rate_limits()), 1)
        shutil.rmtree(profile)
        profile.mkdir()
        _write_rollout(profile, "new", 2)
        sync_codex(store, cfg)
        self.assertEqual(store.get_local_rate_limits(), [])

    def test_removing_the_source_rollout_drops_its_reading(self) -> None:
        profile = self.make_profile()
        source = _write_rollout(profile, "limits", 1, used=77)
        _write_rollout(profile, "plain", 2)
        store, cfg = self.make_store(), self.make_cfg()
        sync_codex(store, cfg)
        source.unlink()
        sync_codex(store, cfg)
        self.assertEqual(store.get_local_rate_limits(), [])

    def test_reconcile_deletes_rate_limits_of_gone_and_replaced_profiles(self) -> None:
        profile = self.make_profile()
        _write_rollout(profile, "old", 1, used=77)
        store, cfg = self.make_store(), self.make_cfg()
        sync_codex(store, cfg)
        manager = self.make_manager(store, cfg)
        manager.get_quotas()
        shutil.rmtree(profile)
        self.make_profile()
        manager.get_quotas()
        self.assertEqual(store.get_local_rate_limits(), [])
        store.upsert_local_rate_limit("codex:gone:codex", "codex:gone", "openai", "{}", 1)
        manager.get_quotas()
        self.assertEqual(store.get_local_rate_limits(), [])

    def test_aliased_sessions_keeps_independent_archive(self) -> None:
        profile = self.make_profile()
        _write_rollout(profile, "own", 1)
        primary = self.home / ".codex"
        primary.mkdir()
        _write_rollout(primary, "arch", 2, sub="archived_sessions")
        _symlink_or_skip(self, primary / "sessions", profile / "sessions")
        store, cfg = self.make_store(), self.make_cfg()
        for _ in range(2):
            self.assertTrue(sync_codex(store, cfg)["scanComplete"])
            self.assertEqual(
                sorted((e["agent"], e["session_id"]) for e in store.query_events()),
                [("codex", "arch"), ("codex:codex2", "own")],
            )

    def test_escaping_log_and_state_database_abort_the_probe(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "db").touch()
        for name, rel, target in (("p0", "log", outside), ("p1", "state_1.sqlite", outside / "db"), ("p2", "state_1.sqlite-wal", outside / "new")):
            profile = self.make_profile(name)
            _symlink_or_skip(self, profile / rel, target)
            with _popen() as popen:
                self.assertIsNone(probe_codex_profile_cli("/bin/codex", profile_name=name, profile_home=profile))
            popen.assert_not_called()

    def test_incomplete_discovery_keeps_persisted_readings(self) -> None:
        self.make_profile()
        store = self.make_store()
        self.probe(self.make_manager(store))
        store.upsert_quota_cache("agy:work", "ok", "{}", 1, None)
        store.upsert_local_rate_limit("codex:codex2:codex", "codex:codex2", "openai", "{}", 1)
        with (
            mock.patch("openbill.quotas.discover_codex_profiles_checked", return_value=([], False)),
            mock.patch("openbill.quotas.discover_agy_profiles_checked", return_value=([], False)),
        ):
            manager = self.make_manager(store)
            manager.get_quotas()
        self.assertEqual(sorted(store.get_quota_cache()), ["agy:work", "codex:codex2"])
        self.assertEqual(len(store.get_local_rate_limits()), 1)
        self.assertEqual(self.row(manager)["fiveHour"]["usedPercent"], 25.0)


    def test_incomplete_scan_drops_the_reading_of_a_reparsed_rollout(self) -> None:
        profile = self.make_profile()
        _write_rollout(profile, "s", 1, used=77)
        store, cfg = self.make_store(), self.make_cfg()
        sync_codex(store, cfg)
        self.assertEqual(len(store.get_local_rate_limits()), 1)
        _write_rollout(profile, "s", 200)  # rewritten without rate limits
        partial_discovery = ([("codex2", profile)], False)
        with mock.patch("openbill.parsers.codex.discover_codex_profiles_checked", return_value=partial_discovery):
            self.assertFalse(sync_codex(store, cfg)["scanComplete"])
        self.assertEqual(sync_codex(store, cfg)["files_updated"], 0)
        self.assertEqual(store.get_local_rate_limits(), [])

    def test_sync_before_reconcile_keeps_the_replacement_reading(self) -> None:
        for name, session in (("same-file", "old"), ("new-file", "new")):
            with self.subTest(name):
                profile = self.make_profile()
                _write_rollout(profile, "old", 1, used=77, age_sec=30)
                store, cfg = self.make_store(f"{name}.db"), self.make_cfg()
                sync_codex(store, cfg)
                manager = self.make_manager(store, cfg)
                self.assertEqual(self.row(manager)["fiveHour"]["usedPercent"], 77.0)
                profile.rename(self.root / f"replaced-{name}")  # kept, so its inode is not reused
                self.make_profile()
                _write_rollout(profile, session, 200, used=24, age_sec=600)  # older than the predecessor's
                sync_codex(store, cfg)
                self.assertEqual(self.row(manager)["fiveHour"]["usedPercent"], 24.0)
                self.assertEqual(sync_codex(store, cfg)["files_updated"], 0)
                self.assertEqual(self.row(manager)["fiveHour"]["usedPercent"], 24.0)
                manager.close()
                shutil.rmtree(profile)

    def test_unreadable_auth_metadata_keeps_persisted_readings(self) -> None:
        profile = self.make_profile()
        _write_rollout(profile, "s", 1, used=77)
        store, cfg = self.make_store(), self.make_cfg()
        sync_codex(store, cfg)
        self.probe(self.make_manager(store, cfg))
        real_lstat = os.lstat

        def denied(path: object, *args: object, **kwargs: object) -> os.stat_result:
            if str(path).endswith("auth.json"):
                raise PermissionError(errno.EACCES, "denied", str(path))
            return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

        warm = self.make_manager(store, cfg)
        self.row(warm)
        for manager in (warm, self.make_manager(store, cfg)):
            with mock.patch("openbill.quotas.os.lstat", side_effect=denied):
                self.assertEqual(self.row(manager)["fiveHour"]["usedPercent"], 25.0)
            self.assertIn("codex:codex2", store.get_quota_cache())
            self.assertEqual(len(store.get_local_rate_limits()), 1)
            self.assertEqual(self.row(manager)["fiveHour"]["usedPercent"], 25.0)


class TestHub(_Case):
    def test_idle_profile_changes_refresh_the_cached_dashboard(self) -> None:
        store, cfg = self.make_store(), self.make_cfg()
        hub = HubAggregator(store, cfg, self.make_manager(store, cfg))
        hub._last_local_sync_ms = int(time.time() * 1000)

        def listed() -> bool:
            return "codex:idle" in [a["key"] for a in hub.build_dashboard(rng="7d")["availableAgents"]]

        self.assertFalse(listed())
        profile = self.make_profile("idle")
        self.assertTrue(listed())
        shutil.rmtree(profile)
        self.assertFalse(listed())

    def test_dashboard_options_filter_csv_and_freshness(self) -> None:
        _write_rollout(self.home / ".codex", "a", 100)
        profile = self.make_profile()
        _write_rollout(profile, "b", 200)
        self.make_profile("idle")
        store, cfg = self.make_store(), self.make_cfg()
        sync_codex(store, cfg)
        hub = HubAggregator(store, cfg, self.make_manager(store, cfg))
        hub._last_local_sync_ms = int(time.time() * 1000)

        dash = hub.build_dashboard(rng="7d", group_by="agent", agent_filter="codex:codex2")
        self.assertEqual({g["key"]: g["name"] for g in dash["byAgent"]}, {"codex:codex2": "OpenAI Codex (codex2)"})
        self.assertEqual(dash["totals"]["inputTokens"], 200)
        self.assertEqual(
            [a["key"] for a in dash["availableAgents"]],
            ["claude", "codex", "codex:codex2", "codex:idle", "agy", "opencode", "ohmypi"],
        )
        csv_text = hub.build_csv(rng="7d", agent_filter="codex:codex2")
        self.assertEqual(len(csv_text.strip().splitlines()), 2)
        self.assertIn(",codex:codex2,", csv_text)

    def test_removed_remote_profile_card_is_pruned(self) -> None:
        remote = RemoteNodeConfig(id="r1", name="R1", url="http://r1.invalid")
        cfg = self.make_cfg(codex_profiles_enabled=False, remote_nodes=[remote])
        store = self.make_store()
        hub = HubAggregator(store, cfg, self.make_manager(store, cfg))
        hub._last_local_sync_ms = int(time.time() * 1000)
        advertised = [{"key": "codex:old"}]

        def fake_get(url: str, **_k: object) -> tuple[dict, float]:
            if "/events" in url:
                return {"events": [], "profileAgents": list(advertised)}, 1.0
            return {"providers": [{"agent": "codex:old"}, {"agent": "codex"}]}, 1.0

        def agents() -> list[str]:
            return [p["agent"] for p in hub.build_quotas_payload()["providers"] if p["nodeId"] == "r1"]

        with mock.patch("openbill.aggregator._http_get_json", side_effect=fake_get):
            self.assertEqual(agents(), ["codex:old", "codex"])
            advertised.clear()
            hub._fetch_remote_node(remote, None, True, False, False)
            self.assertEqual(agents(), ["codex"])

    def test_auto_push_reconciles_added_and_removed_profiles(self) -> None:
        _write_rollout(self.home / ".codex", "main", 1)
        store = self.make_store("pc.db")
        cfg = self.make_cfg(node_id="pc", node_name="PC", node_role="pc")
        hub = self.make_store("hub.db")
        sent: list[bool] = []

        def fake_post(_url: str, _token: str, body: dict, timeout: float = 20.0) -> dict:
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
                "nodeId": "pc",
                "ingested": len(body["events"]),
                "rejected": 0,
                "committed": bool(body.get("commitBatch", True)),
                "committedRows": body.get("expectedRows", len(body["events"])),
            }

        def fake_sync(s: UsageStore, c: OpenBillConfig) -> dict:
            sync_codex(s, c)
            return {"elapsedMs": 0}

        def push() -> list[bool]:
            sent.clear()
            pusher.push_once(store, cfg, self.make_manager(store, cfg), target_url="http://hub", token="t", live_quotas=False)
            return list(sent)

        def held() -> list[str]:
            return sorted(e["agent"] for e in hub.query_pushed_events(node_id="pc"))

        with (
            mock.patch.object(pusher, "post_ingest_payload", side_effect=fake_post),
            mock.patch.object(pusher, "sync_all_agents", side_effect=fake_sync),
        ):
            self.assertEqual(push(), [False])
            profile = self.make_profile()
            _write_rollout(profile, "old", 2, age_sec=86400)
            self.assertEqual(push(), [True])
            self.assertEqual(held(), ["codex", "codex:codex2"])
            shutil.rmtree(profile)
            self.assertEqual(push(), [True])
            self.assertEqual(held(), ["codex"])
            self.assertEqual(push(), [False])


class TestWebScript(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_labels_order_and_dropdown(self) -> None:
        app = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")

        def chunk(first: str, after: str) -> str:
            start = app.index(first)
            return app[start : app.index(after, start)]

        script = (
            """
const AGY_PROFILE_PREFIX = "agy:", CODEX_PROFILE_PREFIX = "codex:", FAMILY_SHADES = 5;
const AGENT_NAMES = { codex: "Codex", agy: "Antigravity" }, AGENT_COLORS = {}, ROLE_ORDER = ["pc", "vps", "wsl"];
let profileColorMap = new Map();
const sel = { dataset: {}, value: "", set innerHTML(v) { this.html = v; } };
const document = { getElementById: () => sel };
const escapeHtml = (s) => s;
const state = { agent: "all", quotas: { providers: [{ agent: "agy:a" }, { agent: "codex:codex2" }] } };
"""
            + chunk("function agentLabel(", "function seriesColor(")
            + chunk("function renderAgentOptions(", "function updateExportLink(")
            + chunk("function quotaOrder(", "function quotaTitle(")
            + """
renderAgentOptions([{ key: "codex", name: "Codex" }, { key: "agy", name: "Antigravity" }, { key: "opencode", name: "OpenCode" }]);
console.log(JSON.stringify({
  keys: [...sel.html.matchAll(/value="([^"]+)"/g)].map((m) => m[1]),
  label: agentLabel("codex:codex2"),
  color: agentColor("codex:codex2"),
  order: ["agy", "codex:codex2", "codex"].sort((a, b) => quotaOrder({ agent: a }) - quotaOrder({ agent: b })),
}));
"""
        )
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(
            json.loads(out),
            {
                "keys": ["all", "codex", "codex:codex2", "agy", "agy:a", "opencode"],
                "label": "Codex (codex2)",
                "color": "var(--fam-openai-2)",
                "order": ["codex", "codex:codex2", "agy"],
            },
        )


if __name__ == "__main__":
    unittest.main()
