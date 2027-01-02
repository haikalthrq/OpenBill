"""Ultra-lightweight HTTP server supporting Hub Dashboard (`serve` + optional built-in auth + push ingest) and Collector."""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import math
import mimetypes
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from openbill import __version__
from openbill.aggregator import HubAggregator, test_remote_node
from openbill.auth import SessionAuth
from openbill.config import OpenBillConfig, RemoteNodeConfig, save_runtime_settings
from openbill.pacing import extract_history_samples
from openbill.parsers.antigravity import format_agent_label
from openbill.parsers.base import sanitize_event_diagnostics
from openbill.parsers.codex import discover_all_profile_agents
from openbill.pusher import sanitize_quota_payload_for_hub
from openbill.quotas import QuotaManager
from openbill.storage import UsageStore


WEB_DIR = Path(__file__).resolve().parent.parent / "web"
MAX_INGEST_BYTES = 16 * 1024 * 1024  # 16 MB decompressed cap


def _asset_version_hash() -> str:
    """Compute a short content fingerprint of web assets so Cloudflare & browsers never serve stale JS/CSS."""
    h = hashlib.sha256()
    for name in ("styles.css", "app.js", "favicon.svg", "index.html", "login.html"):
        p = WEB_DIR / name
        if p.is_file():
            h.update(name.encode("ascii"))
            h.update(p.read_bytes())
    return h.hexdigest()[:10]
def _safe_int(value: str | None, default: int | None = None) -> int | None:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _safe_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "off", "no")
    return default


def _check_bearer(headers: Any, expected_token: str, *, allow_empty: bool = True) -> bool:
    if not expected_token:
        return allow_empty
    auth = headers.get("Authorization") or ""
    if not auth.startswith("Bearer "):
        return False
    provided = auth[7:].strip()
    try:
        return hmac.compare_digest(provided.encode("utf-8"), expected_token.encode("utf-8"))
    except (TypeError, UnicodeEncodeError):
        return False


def _sanitize_nonfinite(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_nonfinite(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_nonfinite(v) for v in obj]
    return obj


class OpenBillServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        mode: str,
        cfg: OpenBillConfig,
        store: UsageStore,
        quotas: QuotaManager,
        hub: HubAggregator,
    ) -> None:
        super().__init__(server_address, handler_cls)
        self.mode = mode  # "hub" | "collector"
        self.cfg = cfg
        self.store = store
        self.quotas = quotas
        self.hub = hub
        self.auth = SessionAuth(cfg.dashboard_password)
        self.asset_version = _asset_version_hash()


class OpenBillHandler(BaseHTTPRequestHandler):
    server: OpenBillServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: object) -> None:
        return

    def _client_ip(self) -> str:
        for hdr in ("CF-Connecting-IP", "X-Real-IP", "X-Forwarded-For"):
            val = self.headers.get(hdr)
            if val:
                return val.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "unknown"

    def _is_https(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        if proto == "https":
            return True
        cf = self.headers.get("CF-Visitor") or ""
        return '"https"' in cf.lower()

    def _is_authenticated(self) -> bool:
        return self.server.auth.verify_cookie_header(self.headers.get("Cookie"))

    def _require_browser_auth(self, *, is_api: bool) -> bool:
        if self._is_authenticated():
            return True
        if is_api:
            self._send_json({"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
        else:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/login")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        return False

    def _accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _send_json(self, data: Any, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(data, separators=(",", ":"), allow_nan=False).encode("utf-8")
        use_gzip = len(raw) >= 1024 and self._accepts_gzip()
        body = gzip.compress(raw, compresslevel=5) if use_gzip else raw
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        extra_headers: dict[str, str] | None = None,
        *,
        compressible: bool = True,
    ) -> None:
        use_gzip = compressible and len(body) >= 1024 and self._accepts_gzip()
        payload = gzip.compress(body, compresslevel=5) if use_gzip else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def _read_json_body(self, *, max_bytes: int = 262_144) -> dict[str, Any] | None:
        length = _safe_int(self.headers.get("Content-Length"), 0) or 0
        if length <= 0 or length > max_bytes:
            return None
        raw = self.rfile.read(length)
        if (self.headers.get("Content-Encoding") or "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except Exception:
                return None
            if len(raw) > max_bytes:
                return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        def q1(name: str, default: str = "") -> str:
            vals = qs.get(name)
            return vals[0] if vals else default

        # 1. Health endpoint (both hub & collector)
        if path == "/api/health":
            self._send_json({
                "status": "ok",
                "version": __version__,
                "mode": self.server.mode,
                "nodeId": self.server.cfg.node_id,
                "nodeName": self.server.cfg.node_name,
                "nodeRole": self.server.cfg.node_role,
                "authEnabled": self.server.auth.enabled,
            })
            return

        # 2. Collector API (protected by Bearer token if configured)
        if path == "/api/v1/collector/events":
            if not _check_bearer(self.headers, self.server.cfg.collector_token):
                self._send_json({"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                return
            force = _safe_bool(q1("refresh"), False)
            self.server.hub.ensure_local_synced(force=force)
            since_ms = _safe_int(q1("since_ms"))
            until_ms = _safe_int(q1("until_ms"))
            events = self.server.store.query_events(since_ms=since_ms, until_ms=until_ms)
            event_diags = self.server.store.query_event_diagnostics(since_ms=since_ms, until_ms=until_ms)
            sanitized: list[dict[str, Any]] = []
            for e in events:
                ev = {k: ("" if k == "project_path" else v) for k, v in e.items()}
                diag = sanitize_event_diagnostics(event_diags.get(str(e["event_id"])))
                if diag:
                    ev["diagnostics"] = diag
                sanitized.append(ev)
            self._send_json({
                "nodeId": self.server.cfg.node_id,
                "nodeName": self.server.cfg.node_name,
                "nodeRole": self.server.cfg.node_role,
                "events": sanitized,
                "profileAgents": [
                    {"key": key, "name": format_agent_label(key)}
                    for key in discover_all_profile_agents(self.server.cfg)
                ],
            })
            return

        if path == "/api/v1/collector/quotas":
            if not _check_bearer(self.headers, self.server.cfg.collector_token):
                self._send_json({"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                return
            self.server.hub.ensure_local_synced(force=False)
            force = _safe_bool(q1("refresh"), False)
            live_param = q1("live", "")
            live_override = None if live_param == "" else _safe_bool(live_param, True)
            async_mode = _safe_bool(q1("async"), True)
            payload = self.server.quotas.get_quotas(force_refresh=force, live_override=live_override, async_mode=async_mode)
            self._send_json(payload)
            return

        if self.server.mode == "collector":
            self._send_json({"error": "collector_mode_only", "hint": "Use /api/health or /api/v1/collector/*"}, status=404)
            return

        # 3. Auth status & Login page (accessible before sign-in)
        if path == "/api/auth/status":
            self._send_json({
                "authEnabled": self.server.auth.enabled,
                "authenticated": self._is_authenticated(),
            })
            return

        if path == "/login":
            if not self.server.auth.enabled or self._is_authenticated():
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/")
                self.end_headers()
                return
            self._serve_static("/login.html")
            return

        if path == "/styles.css":
            self._serve_static("/styles.css", version_param=q1("v"))
            return

        if path in ("/favicon.svg", "/favicon.ico"):
            self._serve_favicon(version_param=q1("v"))
            return

        # 4. Protected Hub Dashboard APIs
        if path == "/api/v1/diagnostics/summary":
            has_valid_session = self._is_authenticated()
            has_valid_bearer = bool(self.server.cfg.collector_token) and _check_bearer(
                self.headers, self.server.cfg.collector_token, allow_empty=False
            )
            if not (has_valid_session or has_valid_bearer):
                self._send_json({"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                return
            min_samples = _safe_int(q1("minSamples", "5"), 5)
            if min_samples is None:
                min_samples = 5
            min_samples = max(3, min(50, min_samples))
            tz_offset = _safe_int(q1("tz", "0"), 0) or 0
            data = self.server.hub.build_diagnostics_summary(
                node_filter=q1("node", "all") or "all",
                rng=q1("range", "7d") or "7d",
                agent_filter=q1("agent", "all") or "all",
                model_filter=q1("model", "all") or "all",
                project_filter=q1("project", ""),
                search=q1("q", ""),
                tz_offset_min=tz_offset,
                tz_name=q1("tzName", "") or None,
                min_samples=min_samples,
                force=_safe_bool(q1("refresh", "0"), False),
            )
            self._send_json(data)
            return
        if path == "/api/dashboard":
            if not self._require_browser_auth(is_api=True):
                return
            data = self.server.hub.build_dashboard(
                node_filter=q1("node", "all"),
                rng=q1("range", "30d"),
                interval=q1("interval", "auto"),
                group_by=q1("groupBy", "project"),
                agent_filter=q1("agent", "all"),
                model_filter=q1("model", "all"),
                search=q1("q", ""),
                tz_offset_min=_safe_int(q1("tz"), 0) or 0,
                tz_name=q1("tzName", "") or None,
                force=_safe_bool(q1("refresh"), False),
                include_quotas=_safe_bool(q1("includeQuotas"), False),
            )
            self._send_json(data)
            return

        if path == "/api/quotas":
            if not self._require_browser_auth(is_api=True):
                return
            live_param = q1("live", "")
            live_override = None if live_param == "" else _safe_bool(live_param, True)
            async_mode = _safe_bool(q1("async"), True)
            data = self.server.hub.build_quotas_payload(
                node_filter=q1("node", "all"),
                force=_safe_bool(q1("refresh"), False),
                live_override=live_override,
                async_mode=async_mode,
            )
            self._send_json(data)
            return

        if path == "/api/diagnostics":
            if not self._require_browser_auth(is_api=True):
                return
            min_samples = _safe_int(q1("minSamples", "5"), 5)
            if min_samples is None:
                min_samples = 5
            min_samples = max(3, min(50, min_samples))
            tz_offset = _safe_int(q1("tz", "0"), 0) or 0
            data = self.server.hub.build_diagnostics(
                node_filter=q1("node", "all") or "all",
                rng=q1("range", "7d") or "7d",
                agent_filter=q1("agent", "all") or "all",
                model_filter=q1("model", "all") or "all",
                project_filter=q1("project", ""),
                search=q1("q", ""),
                tz_offset_min=tz_offset,
                tz_name=q1("tzName", "") or None,
                min_samples=min_samples,
                force=_safe_bool(q1("refresh", "0"), False),
            )
            self._send_json(data)
            return

        if path == "/api/export.csv":
            if not self._require_browser_auth(is_api=True):
                return
            node = q1("node", "all")
            rng = q1("range", "30d")
            agent = q1("agent", "all")
            model = q1("model", "all")
            search = q1("q", "")
            tz_offset = _safe_int(q1("tz"), 0) or 0
            tz_name = q1("tzName", "") or None
            csv_text = self.server.hub.build_csv(
                node_filter=node,
                rng=rng,
                agent_filter=agent,
                model_filter=model,
                search=search,
                tz_offset_min=tz_offset,
                tz_name=tz_name,
            )
            fname = f"openbill-{node}-{rng}.csv"
            self._send_bytes(
                csv_text.encode("utf-8"),
                "text/csv; charset=utf-8",
                extra_headers={"Content-Disposition": f'attachment; filename="{fname}"'},
            )
            return

        if path == "/api/settings":
            if not self._require_browser_auth(is_api=True):
                return
            self._send_json(self.server.cfg.to_public_dict())
            return

        # 5. Protected Static Web UI files
        if not self._require_browser_auth(is_api=False):
            return
        self._serve_static(path, version_param=q1("v"))

    def _record_pushed_quota_history(
        self, quotas_obj: dict[str, Any], node_id: str, node_name: str, node_role: str
    ) -> None:
        """Keep pushed quota history even while no dashboard is polling; never fails the ingest."""
        try:
            providers = quotas_obj.get("providers")
            if not isinstance(providers, list):
                return
            pushed_ms = int(time.time() * 1000)
            identity = {"nodeId": node_id, "nodeName": node_name, "nodeRole": node_role}
            samples = extract_history_samples(
                [{**p, **identity} for p in providers if isinstance(p, dict)],
                fallback_observed_ms=pushed_ms,
            )
            self.server.store.record_quota_samples(samples, now_ms=pushed_ms)
        except Exception as exc:
            print(f"[ingest] quota history skipped for {node_id}: {type(exc).__name__}", flush=True)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        # Push ingest API (PC Auto-Push -> VPS Hub; fail-closed Bearer auth)
        if path == "/api/v1/ingest":
            if not self.server.cfg.ingest_token:
                self._send_json({"error": "ingest_disabled"}, status=HTTPStatus.FORBIDDEN)
                return
            if not _check_bearer(self.headers, self.server.cfg.ingest_token, allow_empty=False):
                self._send_json({"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                return
            body = self._read_json_body(max_bytes=MAX_INGEST_BYTES)
            if body is None:
                self._send_json({"error": "invalid_json"}, status=400)
                return
            node_id = str(body.get("nodeId") or "").strip()[:64]
            if not node_id or node_id == self.server.cfg.node_id:
                self._send_json({"error": "invalid_node_id"}, status=400)
                return
            node_name = str(body.get("nodeName") or node_id).strip()[:120]
            node_role = str(body.get("nodeRole") or "pc").strip().lower()[:24]
            raw_replace = body.get("replaceAll", False)
            if not isinstance(raw_replace, bool):
                self._send_json({"error": "invalid_replace_all"}, status=400)
                return
            has_commit_key = "commitBatch" in body
            raw_commit = body.get("commitBatch", False)
            if not isinstance(raw_commit, bool):
                self._send_json({"error": "invalid_commit_batch"}, status=400)
                return
            has_batch_key = "replaceBatchId" in body
            raw_batch_id = body.get("replaceBatchId")
            batch_id: str | None = None
            if raw_batch_id is not None:
                if not isinstance(raw_batch_id, str) or not raw_batch_id.strip() or len(raw_batch_id.strip()) > 128:
                    self._send_json({"error": "invalid_replace_batch_id"}, status=400)
                    return
                batch_id = raw_batch_id.strip()
            if (raw_replace or batch_id is not None) and "events" not in body:
                self._send_json({"error": "missing_events_in_replacement"}, status=400)
                return
            raw_events = body.get("events", [])
            if not isinstance(raw_events, list):
                self._send_json({"error": "invalid_events"}, status=400)
                return
            sanitized_events: list[Any] = []
            for ev in raw_events:
                if isinstance(ev, dict) and "diagnostics" in ev:
                    clean_diag = sanitize_event_diagnostics(ev.get("diagnostics") if isinstance(ev.get("diagnostics"), dict) else None)
                    ev_copy = {k: v for k, v in ev.items() if k != "diagnostics"}
                    if clean_diag:
                        ev_copy["diagnostics"] = clean_diag
                    sanitized_events.append(ev_copy)
                else:
                    sanitized_events.append(ev)
            raw_events = sanitized_events
            has_expected_key = "expectedRows" in body
            raw_expected = body.get("expectedRows")
            expected_rows: int | None = None
            if raw_expected is not None:
                if isinstance(raw_expected, bool) or not isinstance(raw_expected, int) or raw_expected < 0:
                    self._send_json({"error": "invalid_expected_rows"}, status=400)
                    return
                expected_rows = raw_expected
            staged_fields_present = has_commit_key or has_expected_key or (has_batch_key and batch_id is None)
            if (staged_fields_present or raw_commit or expected_rows is not None) and batch_id is None:
                self._send_json({"error": "staged_commit_requires_replace_batch_id"}, status=400)
                return

            quotas_obj = body.get("quotas")
            quotas_json: str | None = None
            sanitized_quotas: dict[str, Any] | None = None
            if isinstance(quotas_obj, dict):
                sanitized_quotas = sanitize_quota_payload_for_hub(
                    _sanitize_nonfinite(quotas_obj),
                    redact_account_identity=False,
                )
                if sanitized_quotas is not None:
                    quotas_json = json.dumps(sanitized_quotas, separators=(",", ":"), allow_nan=False)
            staged_kwargs: dict[str, Any] = {}
            if has_batch_key:
                staged_kwargs["replace_batch_id"] = batch_id
            if has_commit_key:
                staged_kwargs["commit_batch"] = raw_commit
            if has_expected_key and (expected_rows is not None or batch_id is None):
                staged_kwargs["expected_rows"] = expected_rows
            try:
                stats = self.server.store.ingest_pushed_batch_detailed(
                    node_id=node_id,
                    node_name=node_name,
                    node_role=node_role,
                    pushed_ms=int(time.time() * 1000),
                    events=raw_events,
                    quotas_json=quotas_json,
                    replace_all=raw_replace,
                    staged_fields_present=staged_fields_present,
                    **staged_kwargs,
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            if isinstance(sanitized_quotas, dict):
                self._record_pushed_quota_history(sanitized_quotas, node_id, node_name, node_role)
            self._send_json({"ok": True, "nodeId": node_id, **stats})
            return

        if self.server.mode == "collector":
            self._send_json({"error": "collector_mode_only"}, status=404)
            return

        # Built-in login & logout
        if path == "/api/auth/login":
            body = self._read_json_body()
            if body is None:
                self._send_json({"error": "invalid_json"}, status=400)
                return
            ok, limited, token = self.server.auth.attempt_login(str(body.get("password") or ""), self._client_ip())
            if limited:
                self._send_json({"ok": False, "error": "Too many failed attempts. Wait 5 minutes."}, status=HTTPStatus.TOO_MANY_REQUESTS)
                return
            if not ok:
                self._send_json({"ok": False, "error": "Invalid password"}, status=HTTPStatus.UNAUTHORIZED)
                return
            headers = {}
            if token:
                headers["Set-Cookie"] = self.server.auth.build_set_cookie(token, secure=self._is_https())
            self._send_json({"ok": True}, extra_headers=headers)
            return

        if path == "/api/auth/logout":
            self._send_json(
                {"ok": True},
                extra_headers={"Set-Cookie": self.server.auth.build_clear_cookie(secure=self._is_https())},
            )
            return

        # Protected Hub POST routes
        if not self._require_browser_auth(is_api=True):
            return

        body = self._read_json_body()
        if body is None:
            self._send_json({"error": "invalid_json"}, status=400)
            return

        if path == "/api/settings":
            cfg = self.server.cfg
            if "liveProbesEnabled" in body:
                cfg.live_probes_enabled = bool(body["liveProbesEnabled"])
            if isinstance(body.get("budget"), dict):
                b = body["budget"]
                cfg.budget.monthly_usd = _parse_pos_float(b.get("monthlyUsd"))
                cfg.budget.daily_usd = _parse_pos_float(b.get("dailyUsd"))
                if "warnAtPercent" in b:
                    try:
                        cfg.budget.warn_at_percent = max(10, min(99, int(b["warnAtPercent"])))
                    except (TypeError, ValueError):
                        pass
            if isinstance(body.get("advisor"), dict):
                a = body["advisor"]
                adv = cfg.advisor
                new_enabled = _parse_bool(a["enabled"], adv.enabled) if "enabled" in a else adv.enabled
                new_min_turns = (
                    _clamp_int(a.get("minTurnsForAdvice"), 1, 10_000, adv.min_turns_for_advice)
                    if "minTurnsForAdvice" in a
                    else adv.min_turns_for_advice
                )
                new_cache_hit = (
                    _clamp_float(a.get("cacheHitWarnPct"), 0.0, 100.0, adv.cache_hit_warn_pct)
                    if "cacheHitWarnPct" in a
                    else adv.cache_hit_warn_pct
                )
                new_frag_ratio = (
                    _clamp_float(a.get("fragmentationWarnRatio"), 0.0, 1.0, adv.fragmentation_warn_ratio)
                    if "fragmentationWarnRatio" in a
                    else adv.fragmentation_warn_ratio
                )
                new_loop_repeats = (
                    _clamp_int(a.get("loopMinRepeats"), 2, 50, adv.loop_min_repeats)
                    if "loopMinRepeats" in a
                    else adv.loop_min_repeats
                )
                new_storm_warn = (
                    _clamp_int(a.get("stormWarnCount"), 1, 100, adv.storm_warn_count)
                    if "stormWarnCount" in a
                    else adv.storm_warn_count
                )
                new_ctx_crit = (
                    _clamp_float(a.get("contextCritUtilPct"), 10.0, 100.0, adv.context_crit_util_pct)
                    if "contextCritUtilPct" in a
                    else adv.context_crit_util_pct
                )
                adv.enabled = new_enabled
                adv.min_turns_for_advice = new_min_turns
                adv.cache_hit_warn_pct = new_cache_hit
                adv.fragmentation_warn_ratio = new_frag_ratio
                adv.loop_min_repeats = new_loop_repeats
                adv.storm_warn_count = new_storm_warn
                adv.context_crit_util_pct = new_ctx_crit
            if isinstance(body.get("remoteNodes"), list):
                existing_tokens = {n.id: n.token for n in cfg.remote_nodes}
                updated_nodes: list[RemoteNodeConfig] = []
                for item in body["remoteNodes"]:
                    if not isinstance(item, dict):
                        continue
                    url = str(item.get("url") or "").strip().rstrip("/")
                    if not url or not url.startswith(("http://", "https://")):
                        continue
                    rid = str(item.get("id") or item.get("name") or "vps").strip()
                    new_tok = str(item.get("token") or "").strip()
                    tok = new_tok if new_tok else existing_tokens.get(rid, "")
                    updated_nodes.append(
                        RemoteNodeConfig(
                            id=rid,
                            name=str(item.get("name") or rid).strip(),
                            url=url,
                            token=tok,
                            role=str(item.get("role") or "vps").strip().lower(),
                            enabled=bool(item.get("enabled", True)),
                        )
                    )
                cfg.remote_nodes = updated_nodes
            save_runtime_settings(cfg)
            self._send_json({"ok": True, "settings": cfg.to_public_dict()})
            return

        if path == "/api/nodes/test":
            url = str(body.get("url") or "").strip()
            token = str(body.get("token") or "").strip()
            if not url.startswith(("http://", "https://")):
                self._send_json({"ok": False, "error": "URL must start with http:// or https://"}, status=400)
                return
            res = test_remote_node(url, token=token)
            self._send_json(res)
            return

        self._send_json({"error": "not_found"}, status=404)

    def _serve_favicon(self, *, version_param: str = "") -> None:
        file_path = WEB_DIR / "favicon.svg"
        if not file_path.is_file():
            self._send_json({"error": "favicon_missing"}, status=404)
            return
        ver = self.server.asset_version
        raw = file_path.read_bytes()
        extra_headers: dict[str, str] = {}
        if version_param == ver:
            extra_headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            extra_headers["Cache-Control"] = "no-cache, must-revalidate"
        self._send_bytes(raw, "image/svg+xml; charset=utf-8", extra_headers=extra_headers)

    def _serve_static(self, req_path: str, *, version_param: str = "") -> None:
        rel = "index.html" if req_path in ("/", "") else req_path.lstrip("/")
        if ".." in rel or rel.startswith("/"):
            self._send_json({"error": "forbidden"}, status=403)
            return
        file_path = (WEB_DIR / rel).resolve()
        try:
            file_path.relative_to(WEB_DIR.resolve())
        except ValueError:
            self._send_json({"error": "forbidden"}, status=403)
            return
        if not file_path.is_file():
            file_path = WEB_DIR / "index.html"
        if not file_path.is_file():
            self._send_json({"error": "web_ui_missing"}, status=404)
            return
        ctype, _ = mimetypes.guess_type(str(file_path))
        ver = self.server.asset_version
        raw = file_path.read_bytes()
        extra_headers: dict[str, str] = {}
        if file_path.suffix == ".html":
            ctype = "text/html; charset=utf-8"
            # Automatically inject content-hash ?v=<hash> so Cloudflare & browsers NEVER serve stale CSS/JS after deploy
            html_text = raw.decode("utf-8")
            html_text = html_text.replace('href="/favicon.svg"', f'href="/favicon.svg?v={ver}"')
            html_text = html_text.replace('href="/styles.css"', f'href="/styles.css?v={ver}"')
            html_text = html_text.replace('src="/app.js"', f'src="/app.js?v={ver}"')
            raw = html_text.encode("utf-8")
            extra_headers["Cache-Control"] = "no-store"
        elif file_path.suffix in (".js", ".css", ".svg"):
            if file_path.suffix == ".js":
                ctype = "text/javascript; charset=utf-8"
            elif file_path.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            else:
                ctype = "image/svg+xml; charset=utf-8"
            if version_param == ver:
                extra_headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                extra_headers["Cache-Control"] = "no-cache, must-revalidate"
        self._send_bytes(raw, ctype or "application/octet-stream", extra_headers=extra_headers)


def _clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(f):
        return default
    try:
        num = int(f)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, num))


def _clamp_float(val: Any, lo: float, hi: float, default: float) -> float:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    return round(max(lo, min(hi, num)), 4)


def _parse_pos_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return round(f, 2) if f > 0 else None
    except (TypeError, ValueError):
        return None


def create_server(cfg: OpenBillConfig, mode: str = "hub", *, auto_sync: bool = True) -> OpenBillServer:
    store = UsageStore(cfg.cache_db_path)
    quotas = QuotaManager(store, cfg)
    hub = HubAggregator(store, cfg, quotas)

    if auto_sync:
        threading.Thread(target=hub.ensure_local_synced, kwargs={"force": True}, daemon=True).start()
        if cfg.live_probes_enabled:
            quotas.start_background_refresh(force=False)

    return OpenBillServer(
        (cfg.host, cfg.port),
        OpenBillHandler,
        mode=mode,
        cfg=cfg,
        store=store,
        quotas=quotas,
        hub=hub,
    )
