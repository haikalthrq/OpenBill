"""CLI entrypoint for OpenBill (`python -m openbill serve | collector | snapshot | quota`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from openbill import __version__
from openbill.aggregator import HubAggregator
from openbill.config import default_data_dir, load_config
from openbill.migrate import rollback_migration, run_migration
from openbill.pusher import run_pusher_loop
from openbill.quotas import QuotaManager
from openbill.server import create_server
from openbill.storage import UsageStore


def _ensure_std_streams() -> None:
    """Under Windows pythonw.exe, sys.stdout/sys.stderr are None; redirect safely to ~/.openbill/openbill.log."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_dir = default_data_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = (log_dir / "openbill.log").open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    _ensure_std_streams()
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

    p_push = sub.add_parser("push", help="Run background PC Auto-Push daemon to a remote OpenBill Hub")
    p_push.add_argument("--url", help="Remote Hub URL (e.g. https://openbill.example.com)")
    p_push.add_argument("--token", help="Bearer ingest token (or set push_token in openbill.json / OPENBILL_PUSH_TOKEN)")
    p_push.add_argument("--interval", type=int, help="Push interval in seconds (default 60)")
    p_push.add_argument("--once", action="store_true", help="Push once and exit")
    p_push.add_argument("--full", action="store_true", help="Force full historical backfill on first push")
    p_push.add_argument("--no-live", action="store_true", help="Disable live CLI quota probes during push")
    p_push.add_argument("--wake-wsl", action="store_true", help="Explicitly wake stopped WSL distros once to backfill agy transcripts & quotas")

    p_snap = sub.add_parser("snapshot", help="Print JSON usage summary to stdout and exit")
    p_snap.add_argument("--range", default="7d", choices=("24h", "7d", "30d", "90d", "all"))
    p_snap.add_argument("--node", default="all")
    p_snap.add_argument("--group-by", default="project", choices=("project", "agent", "model", "node"))

    p_quota = sub.add_parser("quota", help="Print JSON quota & reset-window report to stdout and exit")
    p_quota.add_argument("--no-live", action="store_true", help="Read local logs only without running CLI probes")

    p_mig = sub.add_parser("migrate", help="Safe historical DB migration, dry-run reconciliation, and rollback")
    mig_group = p_mig.add_mutually_exclusive_group(required=True)
    mig_group.add_argument("--dry-run", action="store_true", help="Run read-only shadow migration & print reconciliation JSON")
    mig_group.add_argument("--apply", action="store_true", help="Create verified WAL backup and apply migration live")
    mig_group.add_argument("--rollback", metavar="BACKUP_PATH", help="Verify and restore a previous backup database")
    p_mig.add_argument("--db", help="Explicit SQLite database path (overrides config cache_db_path)")
    p_mig.add_argument("--force-target", action="store_true", help="Allow rollback into a different target DB path than recorded in manifest")
    p_mig.add_argument("--backup-dir", help="Custom directory for migration backups (with --apply)")
    p_mig.add_argument("--report", help="Optional path to write JSON reconciliation report")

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
        print(f"OpenBill v{__version__} [{mode}] listening on {url} (node={cfg.node_name}, auth={'ON' if srv.auth.enabled else 'OFF'}, live_probes={'ON' if cfg.live_probes_enabled else 'OFF'})", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down OpenBill...", flush=True)
        finally:
            srv.server_close()
            srv.quotas.close()
            srv.store.close()
        return 0

    if cmd == "push":
        target_url = (args.url or cfg.push_target_url or "").strip().rstrip("/")
        token = (args.token or cfg.push_token or "").strip()
        if not target_url or not token:
            print("Error: --url and --token (or push_target_url/push_token in openbill.json) are required.", file=sys.stderr)
            return 2
        interval = max(15, int(args.interval or cfg.push_interval_sec or 60))
        return run_pusher_loop(
            cfg,
            target_url=target_url,
            token=token,
            interval_sec=interval,
            full_backfill=bool(args.full),
            live_quotas=not bool(args.no_live),
            once=bool(args.once),
            wake_wsl=bool(args.wake_wsl),
        )

    if cmd == "migrate":
        if args.db:
            cfg.cache_db_path = str(Path(args.db).expanduser())
        if args.rollback:
            res = rollback_migration(cfg.cache_db_path, args.rollback, force_target=bool(args.force_target))
            print(json.dumps(res, indent=2))
            return 0
        res = run_migration(
            cfg,
            apply=bool(args.apply),
            backup_dir=args.backup_dir,
            report_path=args.report,
        )
        print(json.dumps(res, indent=2))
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
        quotas.close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
