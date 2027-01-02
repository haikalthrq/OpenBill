"""Multi-node (PC & VPS) aggregation, time-bucketed charts, budget evaluation, and CSV export.

Combines OpenBot's range/interval/stacked-top-5-groups analytics model with
OpenMausBot's billing split (API billed vs Plan-equivalent) and multi-node PC/VPS isolation.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import math
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openbill.capabilities import (
    FLAG_CACHE_WRITE_UNAVAILABLE,
    FLAG_CACHE_WRITE_UNREPORTED,
    FLAG_REASONING_UNAVAILABLE,
    FLAG_REASONING_UNREPORTED,
    classify_cost_basis,
    export_capability_registry,
)
from openbill.config import SUPPORTED_AGENTS, OpenBillConfig, RemoteNodeConfig
from openbill.diagnostics import (
    build_diagnostics_consumer_summary,
    run_phase1_diagnostics,
    run_phase2_diagnostics,
    run_phase3_diagnostics,
)
from openbill.pacing import (
    FIVE_HOUR_SEC,
    MAX_FUTURE_SKEW_MS,
    QUOTA_WINDOWS,
    RECENT_LOOKBACK_MS,
    WEEKLY_SEC,
    _valid_ts_ms,
    compute_recent_burn,
    extract_history_samples,
    is_account_key,
    is_utf8_text,
    valid_window_duration_sec,
)
from openbill.parsers import sync_all_agents
from openbill.parsers.antigravity import (
    format_agent_label,
    is_profile_agent,
)
from openbill.parsers.base import sanitize_event_diagnostics
from openbill.parsers.codex import discover_all_profile_agents
from openbill.quotas import QuotaManager, _iso_from_ms
from openbill.storage import UsageStore
from openbill.wsl import sync_wsl_nodes


DAY_MS = 86_400_000
HOUR_MS = 3_600_000

RANGE_DAYS: dict[str, int | None] = {
    "24h": 1,
    "7d": 7,
    "30d": 30,
    "90d": 90,
    "all": None,
}


def _resolve_tz(tz_offset_min: int = 0, tz_name: str | None = None) -> tzinfo:
    """Resolve IANA timezone when provided and installed, else clamp fixed UTC offset."""
    if tz_name and isinstance(tz_name, str) and tz_name.strip():
        try:
            return ZoneInfo(tz_name.strip())
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            pass
    clamped = max(-840, min(840, int(tz_offset_min or 0)))
    return timezone(timedelta(minutes=clamped))


def default_interval_for_range(rng: str) -> str:
    if rng == "24h":
        return "hour"
    if rng == "90d":
        return "week"
    if rng == "all":
        return "month"
    return "day"


def range_bounds_ms(
    rng: str,
    now_ms: int,
    tz_offset_min: int = 0,
    tz_name: str | None = None,
) -> tuple[int | None, int]:
    """Compute inclusive UTC epoch-ms bounds aligned to the user's local calendar timezone."""
    days = RANGE_DAYS.get(rng, 30)
    if days is None:
        return (None, now_ms)
    if rng == "24h":
        return (now_ms - 24 * HOUR_MS, now_ms)
    tz = _resolve_tz(tz_offset_min, tz_name)
    dt = datetime.fromtimestamp(now_ms / 1000.0, tz=tz)
    start_date = dt.date() - timedelta(days=days - 1)
    start_day = datetime(start_date.year, start_date.month, start_date.day, tzinfo=tz)
    return (int(start_day.timestamp() * 1000), now_ms)


def _bucket_key(
    ts_ms: int,
    interval: str,
    tz_offset_min: int = 0,
    tz_name: str | None = None,
    *,
    tz_obj: tzinfo | None = None,
) -> str:
    tz = tz_obj or _resolve_tz(tz_offset_min, tz_name)
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=tz)
    if interval == "hour":
        return dt.strftime("%Y-%m-%dT%H:00")
    if interval == "week":
        monday = dt - timedelta(days=dt.weekday())
        return monday.strftime("%Y-%m-%d")
    if interval == "month":
        return dt.strftime("%Y-%m-01")
    return dt.strftime("%Y-%m-%d")


def _generate_empty_buckets(
    since_ms: int | None,
    until_ms: int,
    interval: str,
    tz_offset_min: int = 0,
    tz_name: str | None = None,
) -> list[str]:
    if since_ms is None:
        return []
    tz = _resolve_tz(tz_offset_min, tz_name)
    start_dt = datetime.fromtimestamp(since_ms / 1000.0, tz=tz)
    end_dt = datetime.fromtimestamp(until_ms / 1000.0, tz=tz)
    keys: list[str] = []
    seen: set[str] = set()
    cur = start_dt
    step = timedelta(hours=1) if interval == "hour" else timedelta(days=7) if interval == "week" else timedelta(days=1)
    max_steps = 2600 if interval == "hour" else 600
    guard = 0
    while cur <= end_dt and guard < max_steps:
        k = _bucket_key(int(cur.timestamp() * 1000), interval, tz_obj=tz)
        if k not in seen:
            seen.add(k)
            keys.append(k)
        if interval == "month":
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1, day=1)
            else:
                cur = cur.replace(month=cur.month + 1, day=1)
        else:
            cur += step
        guard += 1
    end_k = _bucket_key(until_ms, interval, tz_obj=tz)
    if end_k not in seen:
        keys.append(end_k)
    return keys


def _build_ssl_context() -> ssl.SSLContext:
    """Build a strict TLS context, preferring certifi's up-to-date Mozilla CA bundle on Windows."""
    env_ca = os.environ.get("SSL_CERT_FILE")
    if env_ca and os.path.isfile(env_ca):
        return ssl.create_default_context(cafile=env_ca)
    try:
        import certifi  # type: ignore[import-not-found]
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


_SSL_CTX = _build_ssl_context()


def _http_get_json(url: str, token: str = "", timeout: float = 8.0) -> tuple[dict[str, Any], float]:
    headers = {"Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": "OpenBill/0.2"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        raw_bytes = resp.read()
        if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw_bytes = gzip.decompress(raw_bytes)
        raw = raw_bytes.decode("utf-8", errors="replace")
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        return json.loads(raw), latency_ms


def test_remote_node(url: str, token: str = "", timeout: float = 6.0) -> dict[str, Any]:
    clean_url = url.rstrip("/")
    try:
        health, latency_ms = _http_get_json(f"{clean_url}/api/health", token=token, timeout=timeout)
        _http_get_json(f"{clean_url}/api/v1/collector/events?since_ms={int(time.time()*1000)}", token=token, timeout=timeout)
        return {
            "ok": True,
            "latencyMs": latency_ms,
            "remoteNodeId": health.get("nodeId"),
            "remoteNodeName": health.get("nodeName"),
            "remoteNodeRole": health.get("nodeRole"),
            "version": health.get("version"),
        }
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"HTTP {exc.code}: {exc.reason}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:180]}


def _sanitize_nonfinite(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_nonfinite(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_nonfinite(v) for v in obj]
    return obj


def _providers_of(report: Any) -> list[dict[str, Any]]:
    """Well-formed provider cards of a pushed or remote quota payload; anything else is ignored."""
    providers = report.get("providers") if isinstance(report, dict) else None
    if not isinstance(providers, list):
        return []
    return [_sanitize_nonfinite(p) for p in providers if isinstance(p, dict) and is_utf8_text(p.get("agent"), non_empty=True)]


def _sanitize_quota_report(report: dict[str, Any]) -> None:
    report["providers"] = _providers_of(report)
    if not isinstance(report.get("refreshing"), list):
        report["refreshing"] = []
    else:
        report["refreshing"] = _sanitize_nonfinite(report["refreshing"])


def select_events(
    events: list[dict[str, Any]],
    *,
    since_ms: int | None = None,
    until_ms: int | None = None,
    agent_filter: str = "all",
    model_filter: str = "all",
    search: str = "",
) -> list[dict[str, Any]]:
    """Single canonical event selection pipeline shared by Dashboard, API, and CSV export.

    Always re-enforces BOTH `since_ms` and `until_ms` bounds after cache/transport merges so
    broader cached remote ranges can never leak out-of-window events into narrower views or CSV.
    """
    af = (agent_filter or "all").strip().lower()
    mf = (model_filter or "all").strip().lower()
    q_search = (search or "").strip().lower()
    out: list[dict[str, Any]] = []
    for e in events:
        ts = e["ts_ms"]
        if since_ms is not None and ts < since_ms:
            continue
        if until_ms is not None and ts > until_ms:
            continue
        if af != "all" and str(e["agent"]).lower() != af:
            continue
        if mf != "all" and str(e["model"]).lower() != mf:
            continue
        if q_search:
            hay = (
                f"{e.get('project_name', '')} {e.get('project_key', '')} {e.get('model', '')} "
                f"{e.get('agent', '')} {e.get('node_name', '')} {e.get('provider', '')}"
            ).lower()
            if q_search not in hay:
                continue
        out.append(e)
    return out


class HubAggregator:
    """Coordinates local SQLite indexing, remote VPS collector sync, and dashboard analytics."""

    def __init__(self, store: UsageStore, cfg: OpenBillConfig, quotas: QuotaManager) -> None:
        self.store = store
        self.cfg = cfg
        self.quotas = quotas
        self._remote_lock = threading.Lock()
        self._remote_cache: dict[str, dict[str, Any]] = {}
        self._last_local_sync_ms: int = 0
        self._last_sync_stats: dict[str, Any] = {}
        self._sync_ttl_ms = 20_000
        self._sync_in_flight = False
        self._sync_flag_lock = threading.Lock()
        self._remote_ttl_sec = 30.0
        self._dash_cache_lock = threading.Lock()
        self._dash_cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}

    def ensure_local_synced(self, force: bool = False, *, blocking: bool = True) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        stale = force or (now_ms - self._last_local_sync_ms) >= self._sync_ttl_ms
        if not stale:
            return self._last_sync_stats
        if not blocking and self._last_local_sync_ms > 0:
            with self._sync_flag_lock:
                if not self._sync_in_flight:
                    self._sync_in_flight = True
                    threading.Thread(target=self._bg_sync, daemon=True).start()
            return self._last_sync_stats
        self._last_sync_stats = sync_all_agents(self.store, self.cfg)
        if self.cfg.wsl_enabled:
            self._last_sync_stats["wsl"] = sync_wsl_nodes(
                self.store,
                self.cfg,
                live_quotas=self.cfg.live_probes_enabled,
                wake_wsl=False,
                force_quota=force,
            )
        self._last_local_sync_ms = int(time.time() * 1000)
        return self._last_sync_stats

    def _bg_sync(self) -> None:
        try:
            self._last_sync_stats = sync_all_agents(self.store, self.cfg)
            if self.cfg.wsl_enabled:
                self._last_sync_stats["wsl"] = sync_wsl_nodes(
                    self.store,
                    self.cfg,
                    live_quotas=self.cfg.live_probes_enabled,
                    wake_wsl=False,
                    force_quota=False,
                )
            self._last_local_sync_ms = int(time.time() * 1000)
        finally:
            with self._sync_flag_lock:
                self._sync_in_flight = False

    def _fetch_remote_node(
        self,
        node: RemoteNodeConfig,
        since_ms: int | None,
        force: bool,
        include_quotas: bool,
        live_quotas: bool,
        *,
        include_events: bool = True,
        async_quotas: bool = True,
    ) -> dict[str, Any]:
        now = time.time()
        with self._remote_lock:
            cached = self._remote_cache.get(node.id)
            if cached is not None and cached.get("url") and cached.get("url") != node.url:
                # Topology changed (same id pointing to a different endpoint): invalidate cache
                self._remote_cache.pop(node.id, None)
                cached = None

        events_fresh = bool(
            not force
            and cached
            and (now - cached.get("events_at", 0.0)) < self._remote_ttl_sec
            and (
                cached.get("since_ms") is None
                or (since_ms is not None and cached.get("since_ms") <= since_ms)
            )
        )
        quotas_fresh = bool(
            not force
            and cached
            and cached.get("quotas") is not None
            and (now - cached.get("quotas_at", 0.0)) < 10.0
            and not (cached.get("quotas") or {}).get("refreshing")
        )

        if (not include_events or events_fresh) and (not include_quotas or quotas_fresh) and cached is not None:
            return cached

        fetched_events: dict[str, Any] = {}
        fetched_quotas: dict[str, Any] = {}
        online = bool(cached.get("online", False)) if cached else False
        error: str | None = None
        latency_ms: float | None = None

        try:
            if include_events and not events_fresh:
                qs = f"?since_ms={since_ms}" if since_ms is not None else ""
                events_started_at = time.monotonic()
                ev_resp, latency_ms = _http_get_json(
                    f"{node.url}/api/v1/collector/events{qs}", token=node.token, timeout=max(node.timeout_sec, 12.0)
                )
                raw_events = ev_resp.get("events", [])
                for e in raw_events:
                    e["node_id"] = node.id
                    e["node_name"] = node.name
                    e["node_role"] = node.role
                advertised = ev_resp.get("profileAgents")
                fetched_events = {
                    "events": raw_events,
                    "profileAgents": [
                        p["key"]
                        for p in advertised
                        if isinstance(p, dict) and is_profile_agent(p.get("key"))
                    ]
                    if isinstance(advertised, list)
                    else None,
                    "events_at": time.time(),
                    "since_ms": since_ms,
                    "events_started_at": events_started_at,
                }
                online = True

            if include_quotas and not quotas_fresh:
                q_qs = f"?refresh={1 if force else 0}&live={1 if live_quotas else 0}&async={1 if async_quotas else 0}"
                quotas_started_at = time.monotonic()
                quota_payload, q_lat = _http_get_json(
                    f"{node.url}/api/v1/collector/quotas{q_qs}",
                    token=node.token,
                    timeout=max(node.timeout_sec, 18.0),
                )
                if latency_ms is None:
                    latency_ms = q_lat
                online = True
                if isinstance(quota_payload, dict):
                    quota_payload["nodeId"] = node.id
                    quota_payload["nodeName"] = node.name
                    quota_payload["nodeRole"] = node.role
                    _sanitize_quota_report(quota_payload)
                    for p in quota_payload["providers"]:
                        p["nodeId"] = node.id
                        p["nodeName"] = node.name
                        p["nodeRole"] = node.role
                        p["id"] = f"{node.id}:{p['agent']}"
                else:
                    quota_payload = None
                fetched_quotas = {"quotas": quota_payload, "quotas_at": time.time(), "quotas_started_at": quotas_started_at}
        except Exception as exc:
            error = str(exc)[:180]
            online = False

        status = {
            "id": node.id,
            "name": node.name,
            "role": node.role,
            "url": node.url,
            "online": online,
            "error": error,
            "fetched_at": now,
            "lastSyncAt": datetime.fromtimestamp(now, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        if latency_ms is not None:
            status["latencyMs"] = latency_ms
        with self._remote_lock:
            existing = self._remote_cache.get(node.id) or {}
            if existing.get("url") and existing.get("url") != node.url:
                existing = {}
            entry = {
                "events": [],
                "events_at": 0.0,
                "since_ms": since_ms,
                "quotas": None,
                "quotas_at": 0.0,
                "profileAgents": None,
                "latencyMs": None,
                **existing,
                **status,
            }
            superseded = bool(fetched_events) and (
                existing.get("events_started_at", 0.0) > fetched_events["events_started_at"]
            )
            if fetched_events and not superseded:
                entry.update(fetched_events)
            if fetched_quotas and existing.get("quotas_started_at", 0.0) <= fetched_quotas["quotas_started_at"]:
                entry.update(fetched_quotas)
            self._remote_cache[node.id] = entry
        result = {**entry, **fetched_events, **fetched_quotas}
        if superseded:
            result["events_superseded"] = True
        if include_events and events_fresh:
            result.update({k: cached[k] for k in ("events", "events_at", "since_ms", "events_started_at") if k in cached})
        return result

    def collect_all_nodes(
        self,
        since_ms: int | None,
        until_ms: int,
        force: bool = False,
        include_quotas: bool = False,
        live_quotas: bool | None = None,
        async_quotas: bool = False,
        *,
        include_events: bool = True,
        event_versions: dict[str, float] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Return (node_statuses, merged_events, quota_reports) strictly bounded by [since_ms, until_ms]."""
        if include_events:
            self.ensure_local_synced(force=force, blocking=force)
            local_events = self.store.query_events(since_ms=since_ms, until_ms=until_ms)
            for e in local_events:
                e["node_id"] = self.cfg.node_id
                e["node_name"] = self.cfg.node_name
                e["node_role"] = self.cfg.node_role
        else:
            local_events = []

        now_iso = datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")
        nodes: list[dict[str, Any]] = [
            {
                "id": self.cfg.node_id,
                "name": self.cfg.node_name,
                "role": self.cfg.node_role,
                "local": True,
                "online": True,
                "latencyMs": 0.0,
                "lastSyncAt": now_iso,
                "eventCount": len(local_events),
                "error": None,
            }
        ]
        all_events = list(local_events)
        quota_reports: list[dict[str, Any]] = []

        live_flag = self.cfg.live_probes_enabled if live_quotas is None else live_quotas
        if include_quotas:
            quota_reports.append(
                self.quotas.get_quotas(force_refresh=force, live_override=live_flag, async_mode=async_quotas)
            )

        seen_node_ids = {self.cfg.node_id}
        # Deduplicate configured remote nodes by id (and skip any matching local node_id)
        enabled_remotes: list[RemoteNodeConfig] = []
        seen_remote_cfg_ids: set[str] = {self.cfg.node_id}
        for rn in self.cfg.remote_nodes:
            if rn.enabled and rn.id not in seen_remote_cfg_ids:
                seen_remote_cfg_ids.add(rn.id)
                enabled_remotes.append(rn)

        if enabled_remotes:
            with ThreadPoolExecutor(max_workers=min(4, len(enabled_remotes))) as pool:
                futs = [
                    pool.submit(
                        self._fetch_remote_node,
                        rn,
                        since_ms,
                        force,
                        include_quotas,
                        live_flag,
                        include_events=include_events,
                        async_quotas=async_quotas,
                    )
                    for rn in enabled_remotes
                ]
                for fut in futs:
                    res = fut.result()
                    seen_node_ids.add(res["id"])
                    # Enforce [since_ms, until_ms] on cached remote events right at merge boundary
                    bounded_remote = (
                        select_events(res["events"], since_ms=since_ms, until_ms=until_ms)
                        if include_events
                        else []
                    )
                    nodes.append(
                        {
                            "id": res["id"],
                            "name": res["name"],
                            "role": res["role"],
                            "local": False,
                            "push": False,
                            "online": res["online"],
                            "latencyMs": res["latencyMs"],
                            "lastSyncAt": res["lastSyncAt"],
                            "eventCount": len(bounded_remote),
                            "error": res["error"],
                        }
                    )
                    if include_events:
                        all_events.extend(bounded_remote)
                        if event_versions is not None:
                            event_versions[res["id"]] = (
                                -1.0 if res.get("events_superseded") else res.get("events_started_at", 0.0)
                            )
                    if include_quotas and res.get("quotas"):
                        q_rep = dict(self._prune_removed_profiles(res))
                        _sanitize_quota_report(q_rep)
                        quota_reports.append(q_rep)

        # Merge persisted pushed nodes (e.g. PC Auto-Push -> VPS Hub & local WSL)
        now_ms = int(time.time() * 1000)
        for pn in self.store.get_pushed_nodes():
            nid = str(pn["node_id"])
            if nid in seen_node_ids:
                continue
            seen_node_ids.add(nid)
            last_push_ms = int(pn["last_push_ms"])
            is_online = (now_ms - last_push_ms) <= 210_000
            pushed_evts = (
                self.store.query_pushed_events(node_id=nid, since_ms=since_ms, until_ms=until_ms)
                if include_events
                else []
            )
            offline_msg = (
                "WSL stopped (showing cached history)"
                if str(pn["node_role"]).lower() == "wsl"
                else "PC idle / offline (showing cached history)"
            )
            nodes.append(
                {
                    "id": nid,
                    "name": pn["node_name"],
                    "role": pn["node_role"],
                    "local": False,
                    "push": True,
                    "online": is_online,
                    "latencyMs": None,
                    "lastSyncAt": datetime.fromtimestamp(last_push_ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                    "eventCount": len(pushed_evts),
                    "error": None if is_online else offline_msg,
                }
            )
            if include_events:
                all_events.extend(pushed_evts)
            if include_quotas and pn.get("quotas_json"):
                try:
                    qp = json.loads(pn["quotas_json"])
                except Exception:
                    qp = None
                if isinstance(qp, dict):
                    qp["nodeId"] = nid
                    qp["nodeName"] = pn["node_name"]
                    qp["nodeRole"] = pn["node_role"]
                    qp["refreshing"] = []
                    _sanitize_quota_report(qp)
                    quotas_ms = _valid_ts_ms(pn.get("quotas_pushed_ms"))
                    for p in qp["providers"]:
                        if quotas_ms is not None and not p.get("windowStatsAt"):
                            p["windowStatsAt"] = _iso_from_ms(quotas_ms)
                        p["nodeId"] = nid
                        p["nodeName"] = pn["node_name"]
                        p["nodeRole"] = pn["node_role"]
                        p["id"] = f"{nid}:{p['agent']}"
                        p["refreshing"] = False
                    quota_reports.append(qp)

        return nodes, all_events, quota_reports

    def _prune_removed_profiles(self, res: dict[str, Any]) -> dict[str, Any]:
        """Drop `codex:*` / `agy:*` cards that a later-started events fetch no longer advertises."""
        report = res["quotas"]
        with self._remote_lock:
            latest = self._remote_cache.get(res["id"]) or {}
        advertised = latest.get("profileAgents")
        if advertised is None or latest.get("events_started_at", 0.0) <= res.get("quotas_started_at", 0.0):
            return report
        return {
            **report,
            "providers": [
                p for p in _providers_of(report) if not is_profile_agent(p["agent"]) or p["agent"] in advertised
            ],
        }

    def _events_outdated(self, event_versions: dict[str, float]) -> bool:
        with self._remote_lock:
            return any(
                (self._remote_cache.get(nid) or {}).get("events_started_at", 0.0) > started or started < 0
                for nid, started in event_versions.items()
            )

    def _quota_profile_agents(self) -> set[str]:
        remote_ids = [n.id for n in self.cfg.remote_nodes if n.enabled]
        with self._remote_lock:
            remotes = [dict(self._remote_cache.get(nid) or {}) for nid in remote_ids]
        reports: list[Any] = []
        for pn in self.store.get_pushed_nodes():
            if str(pn["node_id"]) in remote_ids:
                continue
            try:
                reports.append(json.loads(pn.get("quotas_json") or "null"))
            except ValueError:
                continue
        agents: set[str] = set()
        for r in remotes:
            advertised = r.get("profileAgents")
            newer_cards = r.get("quotas_started_at", 0.0) > r.get("events_started_at", 0.0) and _providers_of(r.get("quotas"))
            if advertised is None or newer_cards:
                reports.append(r.get("quotas"))
            else:
                agents.update(advertised)
        agents.update(
            p["agent"] for r in reports for p in _providers_of(r) if is_profile_agent(p["agent"])
        )
        return agents

    def _filter_by_node(
        self,
        items: list[dict[str, Any]],
        node_filter: str,
        nodes: list[dict[str, Any]],
        *,
        id_key: str = "node_id",
        role_key: str = "node_role",
    ) -> list[dict[str, Any]]:
        """Select by exact node id first, then unambiguous case-insensitive id, then role fallback."""
        raw = (node_filter or "all").strip()
        nf = raw.lower()
        if nf == "all":
            return items
        exact_items = [x for x in items if str(x.get(id_key, "")) == raw]
        if exact_items or any(str(n.get("id", "")) == raw for n in nodes):
            return exact_items
        ci_ids = {
            str(n.get("id", "")) for n in nodes if str(n.get("id", "")).lower() == nf
        } | {
            str(x.get(id_key, "")) for x in items if str(x.get(id_key, "")).lower() == nf
        }
        if len(ci_ids) == 1:
            target = next(iter(ci_ids))
            return [x for x in items if str(x.get(id_key, "")) == target]
        if len(ci_ids) > 1:
            return []
        return [x for x in items if str(x.get(role_key, "")).lower() == nf]

    def build_dashboard(
        self,
        node_filter: str = "all",
        rng: str = "30d",
        interval: str = "auto",
        group_by: str = "project",
        agent_filter: str = "all",
        model_filter: str = "all",
        search: str = "",
        tz_offset_min: int = 0,
        tz_name: str | None = None,
        force: bool = False,
        include_quotas: bool = False,
    ) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        rng = rng if rng in RANGE_DAYS else "30d"
        resolved_interval = default_interval_for_range(rng) if interval in ("auto", "") else interval
        if resolved_interval not in ("hour", "day", "week", "month"):
            resolved_interval = default_interval_for_range(rng)
        if group_by not in ("project", "agent", "model", "node"):
            group_by = "project"

        tz_obj = _resolve_tz(tz_offset_min, tz_name)
        dt_now = datetime.fromtimestamp(now_ms / 1000.0, tz=tz_obj)
        since_ms, until_ms = range_bounds_ms(rng, now_ms, tz_offset_min, tz_name)
        remote_topology = tuple((n.id, n.url, n.enabled) for n in self.cfg.remote_nodes)

        # Keep `members` as the final element of `cache_key` for cache-consistency invariants.
        cache_key = (
            self.store.revision,
            node_filter,
            rng,
            resolved_interval,
            group_by,
            agent_filter,
            model_filter,
            search.strip().lower(),
            tz_offset_min,
            tz_name or "",
            dt_now.strftime("%Y-%m-%d"),
            include_quotas,
            self.cfg.budget.monthly_usd,
            self.cfg.budget.daily_usd,
            self.cfg.budget.warn_at_percent,
            self.cfg.live_probes_enabled,
            remote_topology,
        )

        # Idle local profiles change no events, so they need their own place in the cache key
        local_profiles = tuple(sorted(discover_all_profile_agents(self.cfg)))

        def membership() -> tuple[str, ...]:
            return tuple(sorted(self._quota_profile_agents()))

        if not force and not include_quotas:
            self.ensure_local_synced(force=False, blocking=False)
            with self._dash_cache_lock:
                hit = self._dash_cache.get((*cache_key, local_profiles, membership()))
                if hit and (time.monotonic() - hit[0]) < 20.0:
                    return hit[1]

        month_start_ms = int(datetime(dt_now.year, dt_now.month, 1, tzinfo=tz_obj).timestamp() * 1000)
        day_start_ms = int(datetime(dt_now.year, dt_now.month, dt_now.day, tzinfo=tz_obj).timestamp() * 1000)

        fetch_since = since_ms
        if fetch_since is not None and month_start_ms < fetch_since:
            fetch_since = month_start_ms

        event_versions: dict[str, float] = {}
        nodes, all_events, quota_reports = self.collect_all_nodes(
            since_ms=fetch_since,
            until_ms=until_ms,
            force=force,
            include_quotas=include_quotas,
            event_versions=event_versions,
        )
        members = membership()
        node_events = self._filter_by_node(all_events, node_filter, nodes)

        # Compute budget spend (MTD & today) strictly separating API-billed spend from plan-equivalent value
        # AND tracking unpriced API / unknown-billing turns so unpriced spend is never shown as "$0.00 under budget".
        mtd_billed_usd = 0.0
        today_billed_usd = 0.0
        mtd_plan_usd = 0.0
        today_plan_usd = 0.0
        mtd_billed_turns = 0
        mtd_billed_unpriced = 0
        today_billed_turns = 0
        today_billed_unpriced = 0
        mtd_unknown_billing = 0
        today_unknown_billing = 0
        for e in node_events:
            c = e.get("cost_usd")
            bmode = e.get("billing_mode")
            is_api = bmode == "api"
            is_unknown = bmode == "unknown"
            has_cost = isinstance(c, (int, float))
            cf = float(c) if has_cost else 0.0
            if e["ts_ms"] >= month_start_ms:
                if is_api:
                    mtd_billed_turns += 1
                    if has_cost:
                        mtd_billed_usd += cf
                    else:
                        mtd_billed_unpriced += 1
                elif is_unknown:
                    mtd_unknown_billing += 1
                elif has_cost:
                    mtd_plan_usd += cf
            if e["ts_ms"] >= day_start_ms:
                if is_api:
                    today_billed_turns += 1
                    if has_cost:
                        today_billed_usd += cf
                    else:
                        today_billed_unpriced += 1
                elif is_unknown:
                    today_unknown_billing += 1
                elif has_cost:
                    today_plan_usd += cf

        # Ensure node `eventCount` reflects the SELECTED range `[since_ms, until_ms]` (not widened MTD budget fetch!)
        range_counts_by_node: dict[str, int] = {}
        for e in select_events(all_events, since_ms=since_ms, until_ms=until_ms):
            nid_k = str(e.get("node_id") or "")
            range_counts_by_node[nid_k] = range_counts_by_node.get(nid_k, 0) + 1
        nodes = [{**n, "eventCount": range_counts_by_node.get(str(n.get("id") or ""), 0)} for n in nodes]

        af = (agent_filter or "all").strip().lower()
        mf = (model_filter or "all").strip().lower()

        # Single canonical selection pipeline (same rules as CSV export!)
        pre_model_scoped = select_events(
            node_events,
            since_ms=since_ms,
            until_ms=until_ms,
            agent_filter=af,
            model_filter="all",
            search=search,
        )

        # Dropdown options ignore the agent filter so picking one profile never hides others
        profile_agents = set(local_profiles)
        profile_agents.update(e["agent"] for e in all_events if is_profile_agent(e["agent"]))
        profile_agents.update(members)
        agent_keys = list(SUPPORTED_AGENTS)
        for base in ("codex", "agy"):
            at = agent_keys.index(base) + 1
            agent_keys[at:at] = sorted(a for a in profile_agents if a.startswith(f"{base}:"))
        available_agents = [{"key": k, "name": format_agent_label(k)} for k in agent_keys]

        by_model = _aggregate_groups(pre_model_scoped, "model")
        by_provider = _aggregate_providers(pre_model_scoped)
        available_models = [
            {"key": m["key"], "name": m["name"], "provider": m.get("subtitle") or "", "turns": m["turns"]}
            for m in by_model
        ]

        scoped = select_events(
            pre_model_scoped,
            since_ms=since_ms,
            until_ms=until_ms,
            agent_filter="all",
            model_filter=mf,
            search="",
        )

        totals = _aggregate_totals(scoped)
        groups = _aggregate_groups(scoped, group_by)
        by_agent = _aggregate_groups(scoped, "agent")
        by_node = _aggregate_groups(
            select_events(all_events, since_ms=since_ms, until_ms=until_ms),
            "node",
        )
        periods = _aggregate_periods(
            scoped,
            groups[:5],
            group_by,
            since_ms,
            until_ms,
            resolved_interval,
            tz_offset_min,
            tz_name=tz_name,
        )

        filtered_quotas = self._filter_by_node(
            [p for qr in quota_reports for p in qr.get("providers") or []],
            node_filter,
            nodes,
            id_key="nodeId",
            role_key="nodeRole",
        )

        result = {
            "generatedAt": datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "filters": {
                "node": node_filter,
                "range": rng,
                "interval": resolved_interval,
                "groupBy": group_by,
                "agent": af,
                "model": mf,
                "search": search.strip(),
                "sinceMs": since_ms,
                "untilMs": until_ms,
                "tzOffsetMin": tz_offset_min,
                "tzName": tz_name or "",
            },
            "nodes": nodes,
            "totals": totals,
            "budget": _evaluate_budget(
                self.cfg,
                mtd_billed_usd,
                today_billed_usd,
                mtd_plan_usd,
                today_plan_usd,
                mtd_billed_turns,
                mtd_billed_unpriced,
                today_billed_turns,
                today_billed_unpriced,
                mtd_unknown_billing,
                today_unknown_billing,
            ),
            "periods": periods,
            "groups": groups,
            "byAgent": by_agent,
            "byModel": by_model,
            "byProvider": by_provider,
            "availableModels": available_models,
            "availableAgents": available_agents,
            "byNode": by_node,
            "quotas": filtered_quotas if include_quotas else None,
            "capabilities": export_capability_registry(),
            "syncStats": self._last_sync_stats,
            "settings": self.cfg.to_public_dict(),
        }
        if not include_quotas and not self._events_outdated(event_versions):
            full_cache_key = (*cache_key, local_profiles, members)
            with self._dash_cache_lock:
                if len(self._dash_cache) >= 24:
                    oldest_key = min(self._dash_cache, key=lambda k: self._dash_cache[k][0])
                    self._dash_cache.pop(oldest_key, None)
                self._dash_cache[full_cache_key] = (time.monotonic(), result)
        return result

    def build_quotas_payload(
        self,
        node_filter: str = "all",
        force: bool = False,
        live_override: bool | None = None,
        *,
        async_mode: bool = False,
    ) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        nodes, _, quota_reports = self.collect_all_nodes(
            since_ms=None,
            until_ms=now_ms,
            force=force,
            include_quotas=True,
            live_quotas=live_override,
            async_quotas=async_mode,
            include_events=False,
        )
        nf = (node_filter or "all").strip().lower()
        refreshing: list[str] = []
        all_providers = [p for qr in quota_reports for p in qr.get("providers") or []]
        try:
            self.store.record_quota_samples(
                extract_history_samples(all_providers, fallback_observed_ms=None),
                now_ms=now_ms,
            )
        except Exception:
            pass
        for qr in quota_reports:
            for r_ag in qr.get("refreshing") or []:
                refreshing.append(f"{qr.get('nodeId', 'local')}:{r_ag}")
        selected = self._filter_by_node(all_providers, node_filter, nodes, id_key="nodeId", role_key="nodeRole")
        providers = [_sanitize_nonfinite(self._with_recent_burn(p, merged=nf == "all", now_ms=now_ms)) for p in selected]
        return {
            "fetchedAt": datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "liveProbesEnabled": self.cfg.live_probes_enabled if live_override is None else live_override,
            "refreshing": _sanitize_nonfinite(refreshing),
            "nodes": nodes,
            "providers": providers,
        }

    def _with_recent_burn(self, provider: dict[str, Any], *, merged: bool, now_ms: int) -> dict[str, Any]:
        out = dict(provider)
        current = {s["window_kind"]: s for s in extract_history_samples([provider]) if not s.get("quota_group")}
        for field, window_kind in QUOTA_WINDOWS:
            win = provider.get(field)
            if not isinstance(win, dict):
                continue
            default_dur = FIVE_HOUR_SEC if window_kind == "5h" else WEEKLY_SEC
            duration = valid_window_duration_sec(win.get("windowDurationSec"), default_dur) or default_dur
            burn = None
            now = current.get(window_kind)
            if now and _valid_ts_ms(now["observed_ms"], max_ms=now_ms + MAX_FUTURE_SKEW_MS) is not None:
                key = now["account_key"]
                by_account = merged and is_account_key(key)
                identity = (
                    {"account_key": key} if by_account else {"node_id": now["node_id"], "agent": now["agent"]}
                )
                try:
                    history = self.store.query_quota_history(
                        **identity,
                        window_kind=window_kind,
                        since_ms=now["observed_ms"] - RECENT_LOOKBACK_MS[window_kind],
                        until_ms=now["observed_ms"],
                        limit=20_000,
                    )
                    burn = compute_recent_burn(
                        [s for s in history if s["account_key"] == key],
                        window_kind=window_kind,
                        current_used_percent=now["used_percent"],
                        current_observed_ms=now["observed_ms"],
                        current_resets_at_ms=now["resets_at_ms"],
                        scope="account" if by_account else "node",
                    )
                except Exception:
                    burn = None
            out[field] = {**win, "windowDurationSec": duration, "recentBurn": burn}
        return out

    def build_csv(
        self,
        node_filter: str = "all",
        rng: str = "30d",
        agent_filter: str = "all",
        model_filter: str = "all",
        search: str = "",
        tz_offset_min: int = 0,
        tz_name: str | None = None,
    ) -> str:
        """Build the usage CSV using the exact same bounds and `select_events` pipeline as `build_dashboard`."""
        now_ms = int(time.time() * 1000)
        since_ms, until_ms = range_bounds_ms(
            rng if rng in RANGE_DAYS else "30d",
            now_ms,
            tz_offset_min,
            tz_name,
        )
        nodes, all_events, _ = self.collect_all_nodes(
            since_ms=since_ms, until_ms=until_ms, force=False, include_quotas=False
        )
        node_scoped = self._filter_by_node(all_events, node_filter, nodes)
        scoped = select_events(
            node_scoped,
            since_ms=since_ms,
            until_ms=until_ms,
            agent_filter=agent_filter,
            model_filter=model_filter,
            search=search,
        )

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "timestamp_utc",
            "node_id",
            "node_role",
            "agent",
            "provider",
            "model",
            "reasoning_effort",
            "project",
            "input_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "output_tokens",
            "reasoning_tokens",
            "total_tokens",
            "cost_usd",
            "cost_source",
            "billing_mode",
            "event_id",
            "request_id",
            "session_id",
            "source_id",
            "cache_write_5m_tokens",
            "cache_write_1h_tokens",
            "observation_count",
            "pricing_version",
            "schema_version",
            "data_quality_flags",
        ])
        for e in scoped:
            ts_iso = datetime.fromtimestamp(e["ts_ms"] / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            tot = e["input_tokens"] + e["cache_read_tokens"] + e["cache_write_tokens"] + e["output_tokens"]
            writer.writerow([
                ts_iso,
                e.get("node_id", ""),
                e.get("node_role", ""),
                e["agent"],
                e["provider"],
                e["model"],
                e.get("reasoning_effort", ""),
                e["project_name"],
                e["input_tokens"],
                e["cache_read_tokens"],
                e["cache_write_tokens"],
                e["output_tokens"],
                e["reasoning_tokens"],
                tot,
                "" if e["cost_usd"] is None else f"{e['cost_usd']:.8f}",
                e["cost_source"],
                e["billing_mode"],
                e.get("event_id", ""),
                e.get("request_id", ""),
                e.get("session_id", ""),
                e.get("source_id", ""),
                e.get("cache_write_5m_tokens", 0),
                e.get("cache_write_1h_tokens", 0),
                e.get("observation_count", 1),
                e.get("pricing_version", ""),
                e.get("schema_version", 1),
                e.get("data_quality_flags", ""),
            ])
        return buf.getvalue()

    def build_diagnostics(
        self,
        node_filter: str = "all",
        rng: str = "7d",
        agent_filter: str = "all",
        model_filter: str = "all",
        project_filter: str = "",
        search: str = "",
        tz_offset_min: int = 0,
        tz_name: str | None = None,
        min_samples: int = 5,
        force: bool = False,
    ) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        since_ms, until_ms = range_bounds_ms(rng, now_ms, tz_offset_min, tz_name)
        nodes, all_events, _ = self.collect_all_nodes(
            since_ms=since_ms,
            until_ms=until_ms,
            force=force,
            include_quotas=False,
        )
        node_events = self._filter_by_node(all_events, node_filter, nodes)
        pool_scoped = select_events(node_events, since_ms=since_ms, until_ms=until_ms)
        scoped = select_events(
            node_events,
            since_ms=since_ms,
            until_ms=until_ms,
            agent_filter=agent_filter,
            model_filter=model_filter,
            search=search,
        )
        pf = (project_filter or "").strip().lower()
        if pf:
            scoped = [
                e for e in scoped
                if str(e.get("project_name") or "").strip().lower() == pf
                or str(e.get("project_key") or "").strip().lower() == pf
            ]
        qh_since = since_ms if since_ms is not None else (now_ms - 8 * DAY_MS)
        raw_qh = self.store.query_all_quota_history(since_ms=qh_since, until_ms=until_ms)
        if (node_filter or "all").strip().lower() == "all":
            scoped_qh = raw_qh
        else:
            role_by_id = {str(n.get("id") or ""): str(n.get("role") or "") for n in nodes}
            enriched_qh = [
                {**r, "node_role": role_by_id.get(str(r.get("node_id") or ""), "")}
                for r in raw_qh
            ]
            scoped_qh = self._filter_by_node(
                enriched_qh, node_filter, nodes, id_key="node_id", role_key="node_role"
            )
        clamped_min_samples = max(3, min(50, int(min_samples)))
        diag = run_phase1_diagnostics(
            scoped,
            scoped_qh,
            pool_events=pool_scoped,
            agent_filter=agent_filter,
            custom_pricing=self.cfg.custom_pricing,
            min_samples=clamped_min_samples,
            now_ms=now_ms,
        )
        diagnostics_map: dict[tuple[str, str], dict[str, Any]] = {}
        nf_raw = (node_filter or "all").strip()
        nf_low = nf_raw.lower()
        include_local = nf_low == "all" or nf_raw == self.cfg.node_id or nf_low == self.cfg.node_role.lower()
        if include_local:
            local_diag = self.store.query_event_diagnostics(since_ms=since_ms, until_ms=until_ms)
            for ev_id, payload in local_diag.items():
                diagnostics_map[(self.cfg.node_id, ev_id)] = payload
        if nf_low == "all":
            pushed_diag = self.store.query_pushed_event_diagnostics(
                node_id=None, since_ms=since_ms, until_ms=until_ms
            )
            diagnostics_map.update(pushed_diag)
        elif nf_raw != self.cfg.node_id:
            pushed_node_ids = {
                str(n.get("id") or "")
                for n in nodes
                if n.get("push") and (
                    str(n.get("id") or "") == nf_raw
                    or str(n.get("id") or "").lower() == nf_low
                    or str(n.get("role") or "").lower() == nf_low
                )
            }
            if nf_raw in pushed_node_ids:
                diagnostics_map.update(
                    self.store.query_pushed_event_diagnostics(
                        node_id=nf_raw, since_ms=since_ms, until_ms=until_ms
                    )
                )
            elif pushed_node_ids:
                for p_nid in pushed_node_ids:
                    diagnostics_map.update(
                        self.store.query_pushed_event_diagnostics(
                            node_id=p_nid, since_ms=since_ms, until_ms=until_ms
                        )
                    )
            else:
                diagnostics_map.update(
                    self.store.query_pushed_event_diagnostics(
                        node_id=nf_raw, since_ms=since_ms, until_ms=until_ms
                    )
                )
        for ev in scoped:
            raw_inline = ev.get("diagnostics")
            if not isinstance(raw_inline, dict):
                continue
            ev_id = str(ev.get("event_id") or "")
            if not ev_id:
                continue
            n_id = str(ev.get("node_id") or "")
            key = (n_id, ev_id)
            if key in diagnostics_map:
                continue
            cleaned = sanitize_event_diagnostics(raw_inline)
            if cleaned is not None:
                diagnostics_map[key] = cleaned
        phase2 = run_phase2_diagnostics(
            scoped,
            diagnostics_map=diagnostics_map,
            custom_pricing=self.cfg.custom_pricing,
        )
        advisor_cfg = getattr(self.cfg, "advisor", None)
        phase3 = run_phase3_diagnostics(
            scoped,
            diag,
            phase2,
            diagnostics_map=diagnostics_map,
            advisor_config=advisor_cfg,
        )
        return {
            "generatedAt": now_ms,
            "filters": {
                "node": node_filter,
                "range": rng,
                "agent": agent_filter,
                "model": model_filter,
                "project": project_filter,
                "search": search,
                "minSamples": clamped_min_samples,
            },
            "capabilities": export_capability_registry(),
            **diag,
            "phase2Version": "phase2-v1",
            "phase2": phase2,
            "phase3Version": "phase3-v1",
            "phase3": phase3,
        }

    def build_diagnostics_summary(self, **kwargs: Any) -> dict[str, Any]:
        full = self.build_diagnostics(**kwargs)
        return build_diagnostics_consumer_summary(full)


def _group_identity(e: dict[str, Any], group_by: str) -> tuple[str, str, str | None]:
    if group_by == "agent":
        ag = e["agent"]
        return (ag, format_agent_label(ag), None)
    if group_by == "model":
        m = e["model"]
        return (m.lower(), m, e.get("provider"))
    if group_by == "node":
        nid = str(e.get("node_id") or "local")
        return (nid, str(e.get("node_name") or nid), str(e.get("node_role") or ""))
    return (e["project_key"], e["project_name"], e.get("project_path") or None)


def _prefer_display_name(current: str, candidate: str) -> str:
    if not current:
        return candidate
    if " " in candidate and " " not in current:
        return candidate
    if current == current.lower() and candidate != candidate.lower():
        return candidate
    return current


def _aggregate_totals(events: list[dict[str, Any]]) -> dict[str, Any]:
    fresh_in = cache_read = cache_write = output = reasoning = 0
    total_cost = billed_cost = plan_cost = 0.0
    actual_billed_usd = api_estimated_usd = 0.0
    unpriced = 0
    unpriced_tokens = 0
    billed_turns = billed_unpriced = 0
    actual_billed_turns = api_estimated_turns = 0
    reasoning_unavailable_turns = reasoning_unreported_turns = 0
    cache_write_unavailable_turns = cache_write_unreported_turns = 0
    plan_turns = plan_unpriced = 0
    unknown_billing_turns = 0
    sessions: set[str] = set()
    projects: set[str] = set()

    for e in events:
        fin = e["input_tokens"]
        cr = e["cache_read_tokens"]
        cw = e["cache_write_tokens"]
        out = e["output_tokens"]
        fresh_in += fin
        cache_read += cr
        cache_write += cw
        output += out
        reasoning += e["reasoning_tokens"]
        sessions.add(f"{e.get('node_id', '')}:{e['agent']}:{e['session_id']}")
        projects.add(e["project_key"])
        bmode = e.get("billing_mode")
        cost_basis = classify_cost_basis(bmode, e.get("cost_source"))
        if cost_basis == "actual_billed":
            actual_billed_turns += 1
        elif cost_basis == "api_estimated":
            api_estimated_turns += 1
        raw_flags = e.get("data_quality_flags")
        if isinstance(raw_flags, str):
            flags = {tok.strip() for tok in raw_flags.split(",") if tok.strip()}
        elif isinstance(raw_flags, (list, tuple, set, frozenset)):
            flags = {str(tok).strip() for tok in raw_flags}
        else:
            flags = set()
        if FLAG_REASONING_UNAVAILABLE in flags:
            reasoning_unavailable_turns += 1
        if FLAG_REASONING_UNREPORTED in flags:
            reasoning_unreported_turns += 1
        if FLAG_CACHE_WRITE_UNAVAILABLE in flags:
            cache_write_unavailable_turns += 1
        if FLAG_CACHE_WRITE_UNREPORTED in flags:
            cache_write_unreported_turns += 1
        is_api = bmode == "api"
        is_unknown = bmode == "unknown"
        if is_api:
            billed_turns += 1
        elif is_unknown:
            unknown_billing_turns += 1
        else:
            plan_turns += 1
        c = e.get("cost_usd")
        if c is None:
            unpriced += 1
            unpriced_tokens += fin + cr + cw + out
            if is_api:
                billed_unpriced += 1
            elif not is_unknown:
                plan_unpriced += 1
        else:
            cf = float(c)
            total_cost += cf
            if cost_basis == "actual_billed":
                actual_billed_usd += cf
            elif cost_basis == "api_estimated":
                api_estimated_usd += cf
            if is_api:
                billed_cost += cf
            elif not is_unknown:
                plan_cost += cf

    all_in = fresh_in + cache_read + cache_write
    total_tok = all_in + output
    cache_hit = round((cache_read / all_in) * 100.0, 1) if all_in > 0 else 0.0
    turns = len(events)

    return {
        "turns": turns,
        "pricedTurns": turns - unpriced,
        "unpricedTurns": unpriced,
        "unpricedTokens": unpriced_tokens,
        "billedTurns": billed_turns,
        "billedUnpricedTurns": billed_unpriced,
        "planTurns": plan_turns,
        "planUnpricedTurns": plan_unpriced,
        "unknownBillingTurns": unknown_billing_turns,
        "sessions": len(sessions),
        "projects": len(projects),
        "inputTokens": fresh_in,
        "cacheReadTokens": cache_read,
        "cacheWriteTokens": cache_write,
        "allInputTokens": all_in,
        "outputTokens": output,
        "reasoningTokens": reasoning,
        "totalTokens": total_tok,
        "cacheHitPercent": cache_hit,
        "totalCostUsd": round(total_cost, 4),
        "billedCostUsd": round(billed_cost, 4),
        "planEquivalentUsd": round(plan_cost, 4),
        "actualBilledUsd": round(actual_billed_usd, 4),
        "apiEstimatedUsd": round(api_estimated_usd, 4),
        "actualBilledTurns": actual_billed_turns,
        "apiEstimatedTurns": api_estimated_turns,
        "reasoningUnavailableTurns": reasoning_unavailable_turns,
        "reasoningUnreportedTurns": reasoning_unreported_turns,
        "cacheWriteUnavailableTurns": cache_write_unavailable_turns,
        "cacheWriteUnreportedTurns": cache_write_unreported_turns,
    }


def _aggregate_groups(events: list[dict[str, Any]], group_by: str, since_ms: int | None = None) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    model_usage_by_bucket: dict[str, dict[str, int]] = {}
    for e in events:
        if since_ms is not None and e["ts_ms"] < since_ms:
            continue
        key, name, subtitle = _group_identity(e, group_by)
        row = buckets.get(key)
        if row is None:
            row = {
                "key": key,
                "name": name,
                "subtitle": subtitle,
                "agents": set(),
                "nodes": set(),
                "turns": 0,
                "pricedTurns": 0,
                "unpricedTurns": 0,
                "unpricedTokens": 0,
                "billedTurns": 0,
                "billedUnpricedTurns": 0,
                "planTurns": 0,
                "planUnpricedTurns": 0,
                "unknownBillingTurns": 0,
                "inputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "outputTokens": 0,
                "reasoningTokens": 0,
                "totalTokens": 0,
                "costUsd": 0.0,
                "billedCostUsd": 0.0,
                "planEquivalentUsd": 0.0,
                "lastSeenMs": 0,
            }
            if group_by == "model":
                row["efforts"] = {}
            buckets[key] = row
            if group_by != "model":
                model_usage_by_bucket[key] = {}
        else:
            row["name"] = _prefer_display_name(row["name"], name)

        tok = e["input_tokens"] + e["cache_read_tokens"] + e["cache_write_tokens"] + e["output_tokens"]
        row["turns"] += 1
        row["agents"].add(e["agent"])
        row["nodes"].add(str(e.get("node_role") or e.get("node_id") or "pc"))
        row["inputTokens"] += e["input_tokens"]
        row["cacheReadTokens"] += e["cache_read_tokens"]
        row["cacheWriteTokens"] += e["cache_write_tokens"]
        row["outputTokens"] += e["output_tokens"]
        row["reasoningTokens"] += e["reasoning_tokens"]
        row["totalTokens"] += tok
        effort = str(e.get("reasoning_effort") or "").strip().lower()
        if group_by == "model" and effort:
            effort_row = row["efforts"].get(effort)
            if effort_row is None:
                effort_row = {
                    "effort": effort,
                    "turns": 0,
                    "totalTokens": 0,
                    "inputTokens": 0,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "outputTokens": 0,
                    "reasoningTokens": 0,
                    "costUsd": 0.0,
                    "unpricedTurns": 0,
                }
                row["efforts"][effort] = effort_row
            effort_row["turns"] += 1
            effort_row["totalTokens"] += tok
            effort_row["inputTokens"] += e["input_tokens"]
            effort_row["cacheReadTokens"] += e["cache_read_tokens"]
            effort_row["cacheWriteTokens"] += e["cache_write_tokens"]
            effort_row["outputTokens"] += e["output_tokens"]
            effort_row["reasoningTokens"] += e["reasoning_tokens"]
            if e.get("cost_usd") is None:
                effort_row["unpricedTurns"] += 1
            else:
                effort_row["costUsd"] += float(e["cost_usd"])
        if group_by != "model":
            m_name = str(e.get("model") or "").strip()
            if m_name and m_name != "unknown":
                m_map = model_usage_by_bucket[key]
                m_map[m_name] = m_map.get(m_name, 0) + tok
        if e["ts_ms"] > row["lastSeenMs"]:
            row["lastSeenMs"] = e["ts_ms"]
        bmode = e.get("billing_mode")
        is_api = bmode == "api"
        is_unknown = bmode == "unknown"
        if is_api:
            row["billedTurns"] += 1
        elif is_unknown:
            row["unknownBillingTurns"] += 1
        else:
            row["planTurns"] += 1
        c = e.get("cost_usd")
        if c is None:
            row["unpricedTurns"] += 1
            row["unpricedTokens"] += tok
            if is_api:
                row["billedUnpricedTurns"] += 1
            elif not is_unknown:
                row["planUnpricedTurns"] += 1
        else:
            row["pricedTurns"] += 1
            cf = float(c)
            row["costUsd"] += cf
            if is_api:
                row["billedCostUsd"] += cf
            elif not is_unknown:
                row["planEquivalentUsd"] += cf

    out: list[dict[str, Any]] = []
    for key, row in buckets.items():
        all_in = row["inputTokens"] + row["cacheReadTokens"] + row["cacheWriteTokens"]
        row["cacheHitPercent"] = round((row["cacheReadTokens"] / all_in) * 100.0, 1) if all_in > 0 else 0.0
        row["avgTokensPerTurn"] = int(round(row["totalTokens"] / row["turns"])) if row["turns"] > 0 else 0
        row["costUsd"] = round(row["costUsd"], 4)
        row["billedCostUsd"] = round(row["billedCostUsd"], 4)
        row["planEquivalentUsd"] = round(row["planEquivalentUsd"], 4)
        if group_by == "model":
            effort_order = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
            effort_rank = {name: idx for idx, name in enumerate(effort_order)}
            row["efforts"] = [
                {**effort_row, "costUsd": round(effort_row["costUsd"], 4)}
                for _, effort_row in sorted(
                    row["efforts"].items(),
                    key=lambda kv: (
                        effort_rank.get(str(kv[0]).strip().lower(), len(effort_rank)),
                        str(kv[0]).strip().lower(),
                    ),
                )
            ]
        row["agents"] = sorted(row["agents"])
        row["nodes"] = sorted(row["nodes"])
        if group_by != "model":
            m_map = model_usage_by_bucket.get(key) or {}
            row["topModels"] = [
                m for m, _ in sorted(m_map.items(), key=lambda kv: kv[1], reverse=True)[:3]
            ]
        out.append(row)

    out.sort(key=lambda r: (r["costUsd"], r["totalTokens"]), reverse=True)
    return out


def _aggregate_providers(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for e in events:
        prov = str(e.get("provider") or "other").strip().lower() or "other"
        row = buckets.get(prov)
        if row is None:
            row = {
                "provider": prov,
                "models": set(),
                "turns": 0,
                "pricedTurns": 0,
                "unpricedTurns": 0,
                "unpricedTokens": 0,
                "totalTokens": 0,
                "costUsd": 0.0,
            }
            buckets[prov] = row
        tok = e["input_tokens"] + e["cache_read_tokens"] + e["cache_write_tokens"] + e["output_tokens"]
        row["turns"] += 1
        row["models"].add(str(e.get("model") or "unknown"))
        row["totalTokens"] += tok
        if e.get("cost_usd") is None:
            row["unpricedTurns"] += 1
            row["unpricedTokens"] += tok
        else:
            row["pricedTurns"] += 1
            row["costUsd"] += float(e["cost_usd"])

    out: list[dict[str, Any]] = []
    for row in buckets.values():
        out.append({
            "provider": row["provider"],
            "modelsCount": len(row["models"]),
            "turns": row["turns"],
            "pricedTurns": row["pricedTurns"],
            "unpricedTurns": row["unpricedTurns"],
            "unpricedTokens": row["unpricedTokens"],
            "totalTokens": row["totalTokens"],
            "costUsd": round(row["costUsd"], 4),
        })
    out.sort(key=lambda r: (r["totalTokens"], r["costUsd"]), reverse=True)
    return out


def _aggregate_periods(
    events: list[dict[str, Any]],
    top_groups: list[dict[str, Any]],
    group_by: str,
    since_ms: int | None,
    until_ms: int,
    interval: str,
    tz_offset_min: int,
    *,
    tz_name: str | None = None,
) -> dict[str, Any]:
    top_keys = [g["key"] for g in top_groups]
    top_set = set(top_keys)
    tz_obj = _resolve_tz(tz_offset_min, tz_name)

    period_keys = _generate_empty_buckets(since_ms, until_ms, interval, tz_offset_min, tz_name)
    buckets: dict[str, dict[str, Any]] = {
        k: {
            "start": k,
            "tokens": {gk: 0 for gk in top_keys},
            "otherTokens": 0,
            "costUsd": {gk: 0.0 for gk in top_keys},
            "otherCostUsd": 0.0,
            "totalTokens": 0,
            "totalCostUsd": 0.0,
            "turns": 0,
            "pricedTurns": 0,
            "unpricedTurns": 0,
        }
        for k in period_keys
    }

    slot_cache: dict[int, str] = {}
    quarter_hour_ms = 15 * 60_000
    for e in events:
        # Cache by 15-minute UTC slot (exact for every timezone including UTC+05:30, UTC+05:45, UTC+09:30 & DST!)
        q_idx = e["ts_ms"] // quarter_hour_ms
        bk = slot_cache.get(q_idx)
        if bk is None:
            bk = _bucket_key(e["ts_ms"], interval, tz_obj=tz_obj)
            slot_cache[q_idx] = bk
        b = buckets.get(bk)
        if b is None:
            b = {
                "start": bk,
                "tokens": {gk: 0 for gk in top_keys},
                "otherTokens": 0,
                "costUsd": {gk: 0.0 for gk in top_keys},
                "otherCostUsd": 0.0,
                "totalTokens": 0,
                "totalCostUsd": 0.0,
                "turns": 0,
                "pricedTurns": 0,
                "unpricedTurns": 0,
            }
            buckets[bk] = b
        gkey, _, _ = _group_identity(e, group_by)
        tok = e["input_tokens"] + e["cache_read_tokens"] + e["cache_write_tokens"] + e["output_tokens"]
        raw_cost = e.get("cost_usd")
        b["turns"] += 1
        b["totalTokens"] += tok
        if raw_cost is None:
            b["unpricedTurns"] += 1
            cost = 0.0
        else:
            b["pricedTurns"] += 1
            cost = float(raw_cost)
        b["totalCostUsd"] += cost
        if gkey in top_set:
            b["tokens"][gkey] += tok
            b["costUsd"][gkey] += cost
        else:
            b["otherTokens"] += tok
            b["otherCostUsd"] += cost

    ordered = [buckets[k] for k in sorted(buckets.keys())]
    for b in ordered:
        b["totalCostUsd"] = round(b["totalCostUsd"], 4)
        b["otherCostUsd"] = round(b["otherCostUsd"], 4)
        for gk in top_keys:
            b["costUsd"][gk] = round(b["costUsd"][gk], 4)

    return {
        "interval": interval,
        "series": [{"key": g["key"], "label": g["name"]} for g in top_groups],
        "buckets": ordered,
    }


def _evaluate_budget(
    cfg: OpenBillConfig,
    mtd_usd: float,
    today_usd: float,
    mtd_plan_usd: float = 0.0,
    today_plan_usd: float = 0.0,
    mtd_billed_turns: int = 0,
    mtd_billed_unpriced: int = 0,
    today_billed_turns: int = 0,
    today_billed_unpriced: int = 0,
    mtd_unknown_billing: int = 0,
    today_unknown_billing: int = 0,
) -> dict[str, Any]:
    """Evaluate monthly/daily budgets strictly against API-billed spend with explicit unpriced/unknown qualification."""
    warn_at = cfg.budget.warn_at_percent

    def _calc(
        spent: float,
        plan_eq: float,
        limit: float | None,
        billed_turns: int,
        billed_unpriced: int,
        unknown_billing: int,
    ) -> dict[str, Any]:
        priced_turns = max(0, billed_turns - billed_unpriced)
        all_unpriced = (billed_turns > 0 and priced_turns == 0) or (billed_turns == 0 and unknown_billing > 0)
        coverage_complete = billed_unpriced == 0 and unknown_billing == 0
        if not limit or limit <= 0:
            return {
                "spentUsd": None if all_unpriced else round(spent, 2),
                "billedUsd": None if all_unpriced else round(spent, 2),
                "planEquivalentUsd": round(plan_eq, 2),
                "basis": "api_billed",
                "limitUsd": None,
                "percent": None if all_unpriced else 0.0,
                "state": "none",
                "billedTurns": billed_turns,
                "pricedTurns": priced_turns,
                "unpricedTurns": billed_unpriced,
                "unknownBillingTurns": unknown_billing,
                "coverageComplete": coverage_complete,
            }
        if all_unpriced:
            return {
                "spentUsd": None,
                "billedUsd": None,
                "planEquivalentUsd": round(plan_eq, 2),
                "basis": "api_billed",
                "limitUsd": round(limit, 2),
                "percent": None,
                "rawPercent": None,
                "state": "unknown",
                "billedTurns": billed_turns,
                "pricedTurns": 0,
                "unpricedTurns": billed_unpriced,
                "unknownBillingTurns": unknown_billing,
                "coverageComplete": False,
            }
        pct = round((spent / limit) * 100.0, 1)
        state = "reached" if pct >= 100.0 else "near" if pct >= warn_at else ("partial" if not coverage_complete else "under")
        return {
            "spentUsd": round(spent, 2),
            "billedUsd": round(spent, 2),
            "planEquivalentUsd": round(plan_eq, 2),
            "basis": "api_billed",
            "limitUsd": round(limit, 2),
            "percent": min(100.0, pct),
            "rawPercent": pct,
            "state": state,
            "billedTurns": billed_turns,
            "pricedTurns": priced_turns,
            "unpricedTurns": billed_unpriced,
            "unknownBillingTurns": unknown_billing,
            "coverageComplete": coverage_complete,
        }

    return {
        "basis": "api_billed",
        "warnAtPercent": warn_at,
        "monthly": _calc(mtd_usd, mtd_plan_usd, cfg.budget.monthly_usd, mtd_billed_turns, mtd_billed_unpriced, mtd_unknown_billing),
        "daily": _calc(today_usd, today_plan_usd, cfg.budget.daily_usd, today_billed_turns, today_billed_unpriced, today_unknown_billing),
    }
