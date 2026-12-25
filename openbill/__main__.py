"""CLI entrypoint for OpenBill (`python -m openbill serve | collector | snapshot | quota`)."""

from __future__ import annotations

import argparse
import json
import sys

from openbill import __version__
from openbill.aggregator import HubAggregator
from openbill.config import load_config
from openbill.quotas import QuotaManager
from openbill.server import create_server
from openbill.storage import UsageStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="openbill",
        description="OpenBill — lightweight PC & VPS AI agent token, quota, and spend monitor.",
    )
    parser.add_argument("--version", action="version", version=f"openbill {__version__}")
    parser.add_argument("--config", help="Path to openbill.json config file")

    sub = parser.add_subparsers(dest="command", required=False)

    p_serve = sub.add_parser("serve", help="Run the Hub Dashboard + local node collector")
    p_serve.add_argument("--host", help="Bind host (default 127.0.0.1)")
    p_serve.add_argument("--port", type=int, help="Bind port (default 8787)")
    p_serve.add_argument("--no-live", action="store_true", help="Disable live CLI quota probes (local logs only)")

    p_col = sub.add_parser("collector", help="Run lightweight headless VPS collector API only")
    p_col.add_argument("--host", help="Bind host (default 127.0.0.1)")
    p_col.add_argument("--port", type=int, help="Bind port (default 8787)")
    p_col.add_argument("--token", help="Bearer token required by Hub to query this collector")
    p_col.add_argument("--no-live", action="store_true", help="Disable live CLI quota probes on this collector")

    p_snap = sub.add_parser("snapshot", help="Print JSON usage summary to stdout and exit")
    p_snap.add_argument("--range", default="7d", choices=("24h", "7d", "30d", "90d", "all"))
    p_snap.add_argument("--node", default="all")
    p_snap.add_argument("--group-by", default="project", choices=("project", "agent", "model", "node"))

    p_quota = sub.add_parser("quota", help="Print JSON quota & reset-window report to stdout and exit")
    p_quota.add_argument("--no-live", action="store_true", help="Read local logs only without running CLI probes")

    args = parser.parse_args(argv)
    cmd = args.command or "serve"
    cfg = load_config(args.config)

    if cmd in ("serve", "collector"):
        if getattr(args, "host", None):
            cfg.host = args.host
        if getattr(args, "port", None):
            cfg.port = args.port
        if getattr(args, "token", None):
            cfg.collector_token = args.token
        if getattr(args, "no_live", False):
            cfg.live_probes_enabled = False
        if cmd == "collector" and cfg.node_role == "pc" and not args.config:
            cfg.node_role = "vps"

        mode = "collector" if cmd == "collector" else "hub"
        srv = create_server(cfg, mode=mode)
        url = f"http://{cfg.host}:{cfg.port}"
        print(f"OpenBill v{__version__} [{mode}] listening on {url} (node={cfg.node_name}, live_probes={'ON' if cfg.live_probes_enabled else 'OFF'})", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down OpenBill...", flush=True)
        finally:
            srv.server_close()
            srv.store.close()
        return 0

    store = UsageStore(cfg.cache_db_path)
    quotas = QuotaManager(store, cfg)
    hub = HubAggregator(store, cfg, quotas)
    try:
        if cmd == "snapshot":
            data = hub.build_dashboard(node_filter=args.node, rng=args.range, group_by=args.group_by, force=True)
            print(json.dumps(data, indent=2))
        elif cmd == "quota":
            data = hub.build_quotas_payload(force=True, live_override=not args.no_live)
            print(json.dumps(data, indent=2))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
