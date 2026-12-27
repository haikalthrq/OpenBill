"""PC Auto-Push daemon: incrementally pushes local AI agent usage & quotas to a remote OpenBill Hub."""

from __future__ import annotations

import gzip
import hashlib
import json
import time
import urllib.error
import urllib.request
from typing import Any

from openbill.aggregator import _SSL_CTX
from openbill.config import OpenBillConfig
from openbill.parsers import sync_all_agents
from openbill.parsers.antigravity import agy_profile_agent_id, discover_agy_profiles
from openbill.quotas import QuotaManager
from openbill.storage import UsageStore
from openbill.wsl import sync_wsl_nodes


CHUNK_SIZE = 3500
OVERLAP_MS = 10 * 60 * 1000  # 10-minute idempotent overlap for out-of-order writes


def post_ingest_payload(url: str, token: str, payload: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
    endpoint = url.rstrip("/") + "/api/v1/ingest"
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = gzip.compress(raw, compresslevel=6)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Encoding": "gzip",
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "OpenBill/0.1",
    }
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _agy_profile_signature(store: UsageStore, cfg: OpenBillConfig) -> int:
    """Fingerprint of local `agy:*` profiles (on disk and with events); 0 when there are none."""
    on_disk = sorted(agy_profile_agent_id(name) for name, _ in discover_agy_profiles(cfg))
    with_events = store.get_event_agents("agy:")
    if not on_disk and not with_events:
        return 0
    digest = hashlib.sha256(json.dumps([on_disk, with_events]).encode("utf-8")).digest()
    return int.from_bytes(digest[:7], "big")  # fits SQLite's signed 64-bit INTEGER


def push_once(
    store: UsageStore,
    cfg: OpenBillConfig,
    quotas: QuotaManager,
    *,
    target_url: str,
    token: str,
    full_backfill: bool = False,
    live_quotas: bool = True,
    wake_wsl: bool = False,
) -> dict[str, Any]:
    """Run one incremental sync + gzipped push cycle to the remote OpenBill Hub."""
    t0 = time.perf_counter()
    sync_stats = sync_all_agents(store, cfg)

    watermark = 0 if full_backfill else store.get_push_watermark(target_url)
    # The signature lives in its own `push_watermarks` row (no schema change). When the profile set
    # differs from the last push, resend everything: new profiles may hold old history, removed
    # ones must disappear from the Hub.
    signature_key = f"{target_url}::agy-profiles"
    signature = _agy_profile_signature(store, cfg)
    profiles_changed = watermark > 0 and signature != store.get_push_watermark(signature_key)
    # Set while a `replaceAll` or initial backfill is in flight: an interrupted one leaves the Hub
    # partial, even if the profile set has since reverted to the recorded signature
    pending_key = f"{target_url}::agy_profiles_pending"
    interrupted = store.get_push_watermark(pending_key) != 0
    replace_all = full_backfill or profiles_changed or interrupted
    since_ms = None if replace_all or watermark <= 0 else max(0, watermark - OVERLAP_MS)
    raw_events = store.query_events(since_ms=since_ms)

    # Strip local filesystem project_path before leaving this machine
    events = [{k: v for k, v in e.items() if k != "project_path"} for e in raw_events]

    # Read quotas (synchronous when live_quotas=True so fresh CLI readings are included; respects 5m TTL!)
    quota_payload = quotas.get_quotas(force_refresh=False, live_override=live_quotas, async_mode=False)

    total_pushed = 0
    total_chunks = 0
    chunks = [events[i : i + CHUNK_SIZE] for i in range(0, len(events), CHUNK_SIZE)] if events else [[]]
    mark_pending = replace_all or watermark == 0
    if mark_pending:
        store.set_push_watermark(pending_key, 1, int(time.time() * 1000))
    for idx, chunk in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        body: dict[str, Any] = {
            "nodeId": cfg.node_id,
            "nodeName": cfg.node_name,
            "nodeRole": cfg.node_role,
            "events": chunk,
            "replaceAll": replace_all and idx == 0,
        }
        if is_last:
            body["quotas"] = quota_payload
        res = post_ingest_payload(target_url, token, body)
        total_pushed += int(res.get("ingested", len(chunk)))
        total_chunks += 1

    now_ms = int(time.time() * 1000)
    max_ts = max((int(e["ts_ms"]) for e in raw_events), default=watermark)
    if max_ts > 0:
        store.set_push_watermark(target_url, max_ts, now_ms)
    # Recorded only after every chunk succeeded, so a failed reconcile is retried
    store.set_push_watermark(signature_key, signature, now_ms)
    if mark_pending:
        store.set_push_watermark(pending_key, 0, now_ms)

    # Also sync and push any local Windows WSL distros (strictly anti-wake unless wake_wsl=True)
    wsl_pushed: list[dict[str, Any]] = []
    if cfg.wsl_enabled:
        wsl_sync = sync_wsl_nodes(store, cfg, live_quotas=live_quotas, wake_wsl=wake_wsl, force_quota=wake_wsl)
        wsl_sync_by_id = {r["nodeId"]: r for r in wsl_sync}
        for pn in store.get_pushed_nodes():
            if str(pn.get("node_role") or "").lower() != "wsl":
                continue
            nid = str(pn["node_id"])
            sync_info = wsl_sync_by_id.get(nid, {})
            is_running = bool(sync_info.get("running", False))
            wm_key = f"{target_url}::{nid}"
            wsl_wm = 0 if full_backfill else store.get_push_watermark(wm_key)

            # Skip pushing a stopped WSL distro once it has already been backfilled to the Hub
            if not is_running and wsl_wm > 0 and not full_backfill:
                wsl_pushed.append({"nodeId": nid, "running": False, "eventsPushed": 0, "skipped": True})
                continue

            wsl_since = None if wsl_wm <= 0 else max(0, wsl_wm - OVERLAP_MS)
            wsl_raw = store.query_pushed_events(node_id=nid, since_ms=wsl_since)
            wsl_events = [
                {
                    k: v
                    for k, v in e.items()
                    if k not in ("project_path", "node_id", "node_name", "node_role")
                }
                for e in wsl_raw
            ]
            wsl_quotas = None
            if pn.get("quotas_json"):
                try:
                    wsl_quotas = json.loads(pn["quotas_json"])
                except Exception:
                    wsl_quotas = None

            w_chunks = [wsl_events[i : i + CHUNK_SIZE] for i in range(0, len(wsl_events), CHUNK_SIZE)] if wsl_events else [[]]
            w_pushed = 0
            for w_idx, w_chunk in enumerate(w_chunks):
                is_last = w_idx == len(w_chunks) - 1
                w_body: dict[str, Any] = {
                    "nodeId": nid,
                    "nodeName": pn["node_name"],
                    "nodeRole": "wsl",
                    "events": w_chunk,
                    "replaceAll": bool(full_backfill and w_idx == 0),
                }
                if is_last and wsl_quotas is not None:
                    w_body["quotas"] = wsl_quotas
                w_res = post_ingest_payload(target_url, token, w_body)
                w_pushed += int(w_res.get("ingested", len(w_chunk)))
                total_pushed += int(w_res.get("ingested", len(w_chunk)))
                total_chunks += 1

            w_max_ts = max((int(e["ts_ms"]) for e in wsl_raw), default=wsl_wm)
            store.set_push_watermark(wm_key, max(w_max_ts, 1), now_ms)
            wsl_pushed.append({"nodeId": nid, "running": is_running, "eventsPushed": w_pushed, "skipped": False})

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        "ok": True,
        "eventsPushed": total_pushed,
        "chunks": total_chunks,
        "elapsedMs": elapsed_ms,
        "syncMs": sync_stats.get("elapsedMs"),
        "wslNodes": wsl_pushed,
    }


def run_pusher_loop(
    cfg: OpenBillConfig,
    *,
    target_url: str,
    token: str,
    interval_sec: int = 60,
    full_backfill: bool = False,
    live_quotas: bool = True,
    once: bool = False,
    wake_wsl: bool = False,
) -> int:
    store = UsageStore(cfg.cache_db_path)
    quotas = QuotaManager(store, cfg)
    backoff = 5
    first = True
    print(
        f"OpenBill Pusher started -> {target_url} (node={cfg.node_name}, interval={interval_sec}s, live_quotas={'ON' if live_quotas else 'OFF'})",
        flush=True,
    )
    try:
        while True:
            try:
                res = push_once(
                    store,
                    cfg,
                    quotas,
                    target_url=target_url,
                    token=token,
                    full_backfill=(full_backfill and first),
                    live_quotas=live_quotas,
                    wake_wsl=(wake_wsl and first),
                )
                first = False
                backoff = 5
                wsl_summary = ""
                if res.get("wslNodes"):
                    parts = [
                        f"{w['nodeId']}:{'skip' if w.get('skipped') else w.get('eventsPushed', 0)}"
                        for w in res["wslNodes"]
                    ]
                    wsl_summary = f" wsl=[{','.join(parts)}]"
                print(
                    f"[push ok] events={res['eventsPushed']} chunks={res['chunks']}{wsl_summary} elapsed={res['elapsedMs']}ms",
                    flush=True,
                )
                if once:
                    return 0
                time.sleep(interval_sec)
            except KeyboardInterrupt:
                print("\nStopping OpenBill Pusher...", flush=True)
                return 0
            except urllib.error.HTTPError as exc:
                print(f"[push http {exc.code}] {exc.reason}", flush=True)
                if once:
                    return 1
                time.sleep(min(backoff, interval_sec))
                backoff = min(backoff * 2, 120)
            except Exception as exc:
                print(f"[push error] {exc}", flush=True)
                if once:
                    return 1
                time.sleep(min(backoff, interval_sec))
                backoff = min(backoff * 2, 120)
    finally:
        quotas.close()
        store.close()
