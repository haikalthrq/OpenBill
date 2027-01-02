"""PC Auto-Push daemon: incrementally pushes local AI agent usage & quotas to a remote OpenBill Hub."""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

from openbill.aggregator import _SSL_CTX
from openbill.config import OpenBillConfig
from openbill.parsers import sync_all_agents
from openbill.parsers.base import SCHEMA_VERSION, sanitize_event_diagnostics
from openbill.parsers.codex import discover_all_profile_agents
from openbill.pricing import PRICING_VERSION, custom_pricing_fingerprint
from openbill.quotas import QuotaManager, sanitize_model_display_name, sanitize_probe_error
from openbill.storage import UsageStore
from openbill.wsl import sync_wsl_nodes


CHUNK_SIZE = 3500
OVERLAP_MS = 10 * 60 * 1000  # 10-minute idempotent overlap for out-of-order writes
_FORBIDDEN_HUB_QUOTA_KEYS = ("last_error", "stderr", "stdout", "project_path", "raw_error")
_REDACT_ACCOUNT_FIELDS = ("email", "name", "org", "label", "sub")


def _redact_identity_value(value: str) -> str:
    digest = hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()[:8]
    return f"acct:{digest}"


def _redact_account_dict(acct: dict[str, Any]) -> dict[str, Any]:
    out = dict(acct)
    for field in _REDACT_ACCOUNT_FIELDS:
        val = out.get(field)
        if isinstance(val, str) and val.strip():
            out[field] = _redact_identity_value(val)
    if isinstance(out.get("emails"), list):
        out["emails"] = [
            _redact_identity_value(item) if isinstance(item, str) and item.strip() else item
            for item in out["emails"]
        ]
    return out


def _sanitize_quota_entry(entry: dict[str, Any], *, redact_account_identity: bool) -> dict[str, Any]:
    d = dict(entry)
    for key in _FORBIDDEN_HUB_QUOTA_KEYS:
        d.pop(key, None)
    for field in ("staleError", "note", "error"):
        if d.get(field) is not None:
            d[field] = sanitize_probe_error(d[field])
    ws = d.get("windowStats")
    if isinstance(ws, dict):
        clean_ws = dict(ws)
        if "topModel" in clean_ws and clean_ws["topModel"] is not None:
            clean_ws["topModel"] = sanitize_model_display_name(clean_ws["topModel"]) or "redacted"
        if isinstance(clean_ws.get("topModels"), list):
            clean_ws["topModels"] = [
                {**item, "model": sanitize_model_display_name(item["model"]) or "redacted"}
                if isinstance(item, dict) and "model" in item
                else item
                for item in clean_ws["topModels"]
            ]
        d["windowStats"] = clean_ws
    if redact_account_identity:
        acct = d.get("account")
        if isinstance(acct, dict):
            d["account"] = _redact_account_dict(acct)
        elif isinstance(acct, str) and acct.strip():
            d["account"] = _redact_identity_value(acct)
        email = d.get("email")
        if isinstance(email, str) and email.strip():
            d["email"] = _redact_identity_value(email)
    if isinstance(d.get("groups"), list):
        d["groups"] = [
            _sanitize_quota_entry(g, redact_account_identity=redact_account_identity)
            if isinstance(g, dict)
            else g
            for g in d["groups"]
        ]
    if isinstance(d.get("extra"), list):
        d["extra"] = [
            _sanitize_quota_entry(x, redact_account_identity=redact_account_identity)
            if isinstance(x, dict)
            else x
            for x in d["extra"]
        ]
    return d


def sanitize_quota_payload_for_hub(
    payload: dict[str, Any] | None,
    *,
    redact_account_identity: bool = False,
) -> dict[str, Any] | None:
    """Return a sanitized deep copy of a quota payload safe to push to a Hub."""
    if not isinstance(payload, dict):
        return None
    clean = copy.deepcopy(payload)
    for key in _FORBIDDEN_HUB_QUOTA_KEYS:
        clean.pop(key, None)

    providers = clean.get("providers")
    if isinstance(providers, list):
        clean["providers"] = [
            _sanitize_quota_entry(item, redact_account_identity=redact_account_identity)
            if isinstance(item, dict)
            else item
            for item in providers
        ]
    return clean


def sanitize_event_diagnostics_for_hub(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """Sanitize optional per-event sidecar diagnostics before transmitting to a Hub."""
    return sanitize_event_diagnostics(raw)


def post_ingest_payload(url: str, token: str, payload: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
    endpoint = url.rstrip("/") + "/api/v1/ingest"
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = gzip.compress(raw, compresslevel=6)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Encoding": "gzip",
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "OpenBill/0.2",
    }
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _profile_signature(store: UsageStore, cfg: OpenBillConfig) -> int:
    """Fingerprint of local `agy:*`/`codex:*` profiles (on disk and with events); 0 when there are none."""
    on_disk = sorted(discover_all_profile_agents(cfg))
    with_events = store.get_event_agents("agy:") + store.get_event_agents("codex:")
    if not on_disk and not with_events:
        return 0
    digest = hashlib.sha256(json.dumps([on_disk, with_events]).encode("utf-8")).digest()
    return int.from_bytes(digest[:7], "big")  # fits SQLite's signed 64-bit INTEGER


def _version_signature(cfg: OpenBillConfig) -> int:
    """Fingerprint of schema version + pricing catalog version + custom pricing overrides."""
    payload = f"{SCHEMA_VERSION}|{PRICING_VERSION}|{custom_pricing_fingerprint(cfg.custom_pricing)}"
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return int.from_bytes(digest[:7], "big")


def _get_node_watermark(store: UsageStore, target_url: str, node_id: str) -> int:
    """Read node-scoped watermark, falling back to legacy URL-only watermark on first upgrade."""
    scoped_key = f"{target_url}::node::{node_id}"
    wm = store.get_push_watermark(scoped_key)
    if wm > 0:
        return wm
    return store.get_push_watermark(target_url)


def _verify_ingest_ack(
    res: dict[str, Any],
    *,
    expected_node_id: str | None = None,
    is_staged_commit: bool = False,
    expected_rows: int | None = None,
) -> None:
    if not isinstance(res, dict) or res.get("ok") is not True:
        raise RuntimeError(f"ingest_rejected_response: {res!r}")
    if expected_node_id is not None:
        ack_node = res.get("nodeId")
        if not isinstance(ack_node, str) or ack_node != expected_node_id:
            raise RuntimeError(f"ingest_node_mismatch: expected={expected_node_id!r} got={ack_node!r}")
    rejected = res.get("rejected")
    if isinstance(rejected, bool) or not isinstance(rejected, int) or rejected != 0:
        raise RuntimeError(f"ingest_rejected_events: rejected={rejected!r}")
    ingested = res.get("ingested")
    if isinstance(ingested, bool) or not isinstance(ingested, int) or ingested < 0:
        raise RuntimeError(f"ingest_invalid_ingested_count: ingested={ingested!r}")
    if is_staged_commit:
        if res.get("committed") is not True:
            raise RuntimeError(f"staged_batch_not_committed: committed={res.get('committed')!r}")
        committed_rows = res.get("committedRows")
        if (
            isinstance(committed_rows, bool)
            or not isinstance(committed_rows, int)
            or (expected_rows is not None and committed_rows != expected_rows)
        ):
            raise RuntimeError(
                f"staged_commit_count_mismatch: expected={expected_rows} committed={committed_rows!r}"
            )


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
    """Run one incremental sync + gzipped push cycle to the remote OpenBill Hub.

    Full replacements use an atomic staged batch protocol (`replaceBatchId` + `commitBatch` +
    `expectedRows`) while also setting `replaceAll: idx == 0` for legacy Hub compatibility.
    Schema/pricing upgrades, local canonical ID swaps/deletions (`reconcile_gen`), or profile
    changes automatically trigger an atomic reconciliation push so the Hub stays exact.
    """
    t0 = time.perf_counter()
    sync_stats = sync_all_agents(store, cfg)
    local_scan_complete = bool(sync_stats.get("scanComplete", True))
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(cfg.custom_pricing)}"

    wm_key_primary = f"{target_url}::node::{cfg.node_id}"
    inited_key = f"{target_url}::inited::{cfg.node_id}"
    watermark = 0 if full_backfill else _get_node_watermark(store, target_url, cfg.node_id)
    is_initialized = (not full_backfill) and (store.get_push_watermark(inited_key) != 0 or watermark > 0)

    signature_key = f"{target_url}::agy-profiles"
    version_key = f"{target_url}::version::{cfg.node_id}"
    count_key = f"{target_url}::count::{cfg.node_id}"
    reconcile_key = f"{target_url}::reconcile_gen::{cfg.node_id}"
    pending_key = f"{target_url}::agy_profiles_pending"

    signature = _profile_signature(store, cfg)
    ver_sig = _version_signature(cfg)
    local_total_count = store.count_events()
    local_reconcile_gen = store.get_reconcile_gen("local")
    local_has_stale = store.has_stale_version_events(SCHEMA_VERSION, pricing_tag)

    profiles_changed = is_initialized and signature != store.get_push_watermark(signature_key)
    version_changed = is_initialized and ver_sig != store.get_push_watermark(version_key)
    reconcile_changed = is_initialized and local_reconcile_gen != store.get_push_watermark(reconcile_key)
    prev_count = store.get_push_watermark(count_key)
    count_shrunk = is_initialized and prev_count > 0 and local_total_count < prev_count
    interrupted = store.get_push_watermark(pending_key) != 0

    replace_all = (
        full_backfill
        or profiles_changed
        or version_changed
        or reconcile_changed
        or count_shrunk
        or interrupted
    )
    since_ms = None if (replace_all or not is_initialized) else max(0, watermark - OVERLAP_MS)
    raw_events = store.query_events(since_ms=since_ms)
    local_diags = store.query_event_diagnostics(since_ms=since_ms)

    # Strip local filesystem project_path before leaving this machine; attach sanitized diagnostics when present
    events: list[dict[str, Any]] = []
    for e in raw_events:
        ev = {k: v for k, v in e.items() if k != "project_path"}
        diag = sanitize_event_diagnostics_for_hub(local_diags.get(str(e["event_id"])))
        if diag:
            ev["diagnostics"] = diag
        events.append(ev)

    # Read quotas (synchronous when live_quotas=True so fresh CLI readings are included; respects 5m TTL!)
    redact_identity = bool(getattr(cfg, "redact_hub_account_identity", False))
    quota_payload = sanitize_quota_payload_for_hub(
        quotas.get_quotas(force_refresh=False, live_override=live_quotas, async_mode=False),
        redact_account_identity=redact_identity,
    )

    total_pushed = 0
    total_chunks = 0
    chunks = [events[i : i + CHUNK_SIZE] for i in range(0, len(events), CHUNK_SIZE)] if events else [[]]
    batch_id = uuid.uuid4().hex if replace_all else None
    mark_pending = replace_all or not is_initialized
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
        if batch_id is not None:
            body["replaceBatchId"] = batch_id
            body["commitBatch"] = is_last
            if is_last:
                body["expectedRows"] = len(events)
        if is_last:
            body["quotas"] = quota_payload
        res = post_ingest_payload(target_url, token, body)
        _verify_ingest_ack(
            res,
            expected_node_id=cfg.node_id,
            is_staged_commit=(batch_id is not None and is_last),
            expected_rows=len(events) if (batch_id is not None and is_last) else None,
        )
        total_pushed += int(res["ingested"])
        total_chunks += 1

    now_ms = int(time.time() * 1000)
    max_ts = max((int(e["ts_ms"]) for e in raw_events), default=watermark)
    store.set_push_watermark(inited_key, 1, now_ms)
    store.set_push_watermark(wm_key_primary, max(0, max_ts), now_ms)
    store.set_push_watermark(target_url, max(0, max_ts), now_ms)
    store.set_push_watermark(signature_key, signature, now_ms)
    store.set_push_watermark(reconcile_key, local_reconcile_gen, now_ms)
    # Only record version synchronized when ALL local sources completed cleanly and no stale rows remain!
    if local_scan_complete and not local_has_stale:
        store.set_push_watermark(version_key, ver_sig, now_ms)
    store.set_push_watermark(count_key, local_total_count, now_ms)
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
            wsl_scan_complete = bool(sync_info.get("scanComplete", False))
            wm_key = f"{target_url}::{nid}"
            wsl_inited_key = f"{target_url}::{nid}::inited"
            wsl_ver_key = f"{target_url}::{nid}::version"
            wsl_pend_key = f"{target_url}::{nid}::pending"
            wsl_cnt_key = f"{target_url}::{nid}::count"
            wsl_rgen_key = f"{target_url}::{nid}::reconcile_gen"

            wsl_wm = 0 if full_backfill else store.get_push_watermark(wm_key)
            wsl_inited = (not full_backfill) and (store.get_push_watermark(wsl_inited_key) != 0 or wsl_wm > 0)
            wsl_reconcile_gen = store.get_reconcile_gen(f"pushed:{nid}")
            wsl_has_stale = store.has_stale_pushed_version_events(nid, SCHEMA_VERSION, pricing_tag)
            wsl_ver_changed = wsl_inited and ver_sig != store.get_push_watermark(wsl_ver_key)
            wsl_rgen_changed = wsl_inited and wsl_reconcile_gen != store.get_push_watermark(wsl_rgen_key)
            wsl_interrupted = store.get_push_watermark(wsl_pend_key) != 0
            wsl_total_count = store.count_pushed_events(nid)
            wsl_prev_cnt = store.get_push_watermark(wsl_cnt_key)
            wsl_shrunk = wsl_inited and wsl_prev_cnt > 0 and wsl_total_count < wsl_prev_cnt
            wsl_pruned = int(sync_info.get("filesPruned") or 0) > 0

            # If WSL is stopped and already backfilled, do NOT prematurely push stale pre-upgrade
            # cached rows and mark the new pricing version complete; wait until WSL starts and reprices!
            if not is_running and wsl_inited and not full_backfill and not wsl_interrupted:
                wsl_pushed.append({"nodeId": nid, "running": False, "eventsPushed": 0, "skipped": True})
                continue

            wsl_replace = (
                full_backfill
                or (wsl_ver_changed and is_running)
                or wsl_rgen_changed
                or wsl_interrupted
                or wsl_shrunk
                or wsl_pruned
            )

            wsl_since = None if (wsl_replace or not wsl_inited) else max(0, wsl_wm - OVERLAP_MS)
            wsl_raw = store.query_pushed_events(node_id=nid, since_ms=wsl_since)
            wsl_diags = store.query_pushed_event_diagnostics(node_id=nid, since_ms=wsl_since)
            wsl_events: list[dict[str, Any]] = []
            for e in wsl_raw:
                ev = {
                    k: v
                    for k, v in e.items()
                    if k not in ("project_path", "node_id", "node_name", "node_role")
                }
                diag = sanitize_event_diagnostics_for_hub(wsl_diags.get((nid, str(e["event_id"]))))
                if diag:
                    ev["diagnostics"] = diag
                wsl_events.append(ev)
            wsl_quotas = None
            if pn.get("quotas_json"):
                try:
                    wsl_quotas = sanitize_quota_payload_for_hub(
                        json.loads(pn["quotas_json"]),
                        redact_account_identity=redact_identity,
                    )
                except Exception:
                    wsl_quotas = None

            w_chunks = [wsl_events[i : i + CHUNK_SIZE] for i in range(0, len(wsl_events), CHUNK_SIZE)] if wsl_events else [[]]
            w_batch_id = uuid.uuid4().hex if wsl_replace else None
            if wsl_replace or not wsl_inited:
                store.set_push_watermark(wsl_pend_key, 1, now_ms)

            w_pushed = 0
            for w_idx, w_chunk in enumerate(w_chunks):
                is_last = w_idx == len(w_chunks) - 1
                w_body: dict[str, Any] = {
                    "nodeId": nid,
                    "nodeName": pn["node_name"],
                    "nodeRole": "wsl",
                    "events": w_chunk,
                    "replaceAll": bool(wsl_replace and w_idx == 0),
                }
                if w_batch_id is not None:
                    w_body["replaceBatchId"] = w_batch_id
                    w_body["commitBatch"] = is_last
                    if is_last:
                        w_body["expectedRows"] = len(wsl_events)
                if is_last and wsl_quotas is not None:
                    w_body["quotas"] = wsl_quotas
                w_res = post_ingest_payload(target_url, token, w_body)
                _verify_ingest_ack(
                    w_res,
                    expected_node_id=nid,
                    is_staged_commit=(w_batch_id is not None and is_last),
                    expected_rows=len(wsl_events) if (w_batch_id is not None and is_last) else None,
                )
                w_pushed += int(w_res["ingested"])
                total_pushed += int(w_res["ingested"])
                total_chunks += 1

            w_max_ts = max((int(e["ts_ms"]) for e in wsl_raw), default=wsl_wm)
            store.set_push_watermark(wsl_inited_key, 1, now_ms)
            store.set_push_watermark(wm_key, max(0, w_max_ts), now_ms)
            store.set_push_watermark(wsl_rgen_key, wsl_reconcile_gen, now_ms)
            if is_running and wsl_scan_complete and not wsl_has_stale:
                store.set_push_watermark(wsl_ver_key, ver_sig, now_ms)
            store.set_push_watermark(wsl_cnt_key, wsl_total_count, now_ms)
            store.set_push_watermark(wsl_pend_key, 0, now_ms)
            wsl_pushed.append({"nodeId": nid, "running": is_running, "eventsPushed": w_pushed, "skipped": False})

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        "ok": True,
        "eventsPushed": total_pushed,
        "chunks": total_chunks,
        "replaceAll": replace_all,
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
