"""PC Auto-Push daemon: incrementally pushes local AI agent usage & quotas to a remote OpenBill Hub."""

from __future__ import annotations

import gzip
import json
import time
import urllib.error
import urllib.request
from typing import Any

from openbill.aggregator import _SSL_CTX
from openbill.config import OpenBillConfig
from openbill.parsers import sync_all_agents
from openbill.quotas import QuotaManager
from openbill.storage import UsageStore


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


def push_once(
    store: UsageStore,
    cfg: OpenBillConfig,
    quotas: QuotaManager,
    *,
    target_url: str,
    token: str,
    full_backfill: bool = False,
    live_quotas: bool = True,
) -> dict[str, Any]:
    """Run one incremental sync + gzipped push cycle to the remote OpenBill Hub."""
    t0 = time.perf_counter()
    sync_stats = sync_all_agents(store, cfg)

    watermark = 0 if full_backfill else store.get_push_watermark(target_url)
    since_ms = None if watermark <= 0 else max(0, watermark - OVERLAP_MS)
    raw_events = store.query_events(since_ms=since_ms)

    # Strip local filesystem project_path before leaving this machine
    events = [{k: v for k, v in e.items() if k != "project_path"} for e in raw_events]

    # Read quotas (synchronous when live_quotas=True so fresh CLI readings are included; respects 5m TTL!)
    quota_payload = quotas.get_quotas(force_refresh=False, live_override=live_quotas, async_mode=False)

    total_pushed = 0
    chunks = [events[i : i + CHUNK_SIZE] for i in range(0, len(events), CHUNK_SIZE)] if events else [[]]
    for idx, chunk in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        body: dict[str, Any] = {
            "nodeId": cfg.node_id,
            "nodeName": cfg.node_name,
            "nodeRole": cfg.node_role,
            "events": chunk,
            "replaceAll": bool(full_backfill and idx == 0),
        }
        if is_last:
            body["quotas"] = quota_payload
        res = post_ingest_payload(target_url, token, body)
        total_pushed += int(res.get("ingested", len(chunk)))

    now_ms = int(time.time() * 1000)
    max_ts = max((int(e["ts_ms"]) for e in raw_events), default=watermark)
    if max_ts > 0:
        store.set_push_watermark(target_url, max_ts, now_ms)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        "ok": True,
        "eventsPushed": total_pushed,
        "chunks": len(chunks),
        "elapsedMs": elapsed_ms,
        "syncMs": sync_stats.get("elapsedMs"),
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
                )
                first = False
                backoff = 5
                print(
                    f"[push ok] events={res['eventsPushed']} chunks={res['chunks']} elapsed={res['elapsedMs']}ms",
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
        store.close()
