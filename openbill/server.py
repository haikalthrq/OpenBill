"""Ultra-lightweight HTTP server supporting both Hub Dashboard (`serve`) and VPS Headless Collector (`collector`)."""

from __future__ import annotations

import hmac
import json
import mimetypes
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from openbill import __version__
from openbill.aggregator import HubAggregator, test_remote_node
from openbill.config import OpenBillConfig, RemoteNodeConfig, save_runtime_settings
from openbill.quotas import QuotaManager
from openbill.storage import UsageStore


WEB_DIR = Path(__file__).resolve().parent.parent / "web"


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


def _check_bearer(headers: Any, expected_token: str) -> bool:
    if not expected_token:
        return True
    auth = headers.get("Authorization") or ""
    if not auth.startswith("Bearer "):
        return False
    provided = auth[7:].strip()
    return hmac.compare_digest(provided, expected_token)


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


class OpenBillHandler(BaseHTTPRequestHandler):
    server: OpenBillServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: object) -> None:
        # Quiet by default unless OPENBILL_VERBOSE=1
        return

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any] | None:
        length = _safe_int(self.headers.get("Content-Length"), 0) or 0
        if length <= 0 or length > 262_144:
            return None
        raw = self.rfile.read(length)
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
            # Strip absolute project_path over network for privacy; project_key & project_name stay intact
            sanitized = [
                {k: ("" if k == "project_path" else v) for k, v in e.items()}
                for e in events
            ]
            self._send_json({
                "nodeId": self.server.cfg.node_id,
                "nodeName": self.server.cfg.node_name,
                "nodeRole": self.server.cfg.node_role,
                "events": sanitized,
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

        # Headless collector mode exposes no UI routes
        if self.server.mode == "collector":
            self._send_json({"error": "collector_mode_only", "hint": "Use /api/health or /api/v1/collector/*"}, status=404)
            return

        # 3. Hub Dashboard APIs
        if path == "/api/dashboard":
            data = self.server.hub.build_dashboard(
                node_filter=q1("node", "all"),
                rng=q1("range", "30d"),
                interval=q1("interval", "auto"),
                group_by=q1("groupBy", "project"),
                agent_filter=q1("agent", "all"),
                search=q1("q", ""),
                tz_offset_min=_safe_int(q1("tz"), 0) or 0,
                force=_safe_bool(q1("refresh"), False),
                include_quotas=_safe_bool(q1("includeQuotas"), False),
            )
            self._send_json(data)
            return

        if path == "/api/quotas":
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

        if path == "/api/export.csv":
            node = q1("node", "all")
            rng = q1("range", "30d")
            agent = q1("agent", "all")
            csv_text = self.server.hub.build_csv(node_filter=node, rng=rng, agent_filter=agent)
            fname = f"openbill-{node}-{rng}.csv"
            self._send_bytes(
                csv_text.encode("utf-8"),
                "text/csv; charset=utf-8",
                extra_headers={"Content-Disposition": f'attachment; filename="{fname}"'},
            )
            return

        if path == "/api/settings":
            self._send_json(self.server.cfg.to_public_dict())
            return

        # 4. Static Web UI files
        self._serve_static(path)

    def do_POST(self) -> None:
        if self.server.mode == "collector":
            self._send_json({"error": "collector_mode_only"}, status=404)
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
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

    def _serve_static(self, req_path: str) -> None:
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
        if file_path.suffix == ".js":
            ctype = "text/javascript; charset=utf-8"
        elif file_path.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif file_path.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        self._send_bytes(file_path.read_bytes(), ctype or "application/octet-stream")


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

    # Warm initial local index + live quota cache in background threads so server starts in <100ms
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
