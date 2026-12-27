"""Windows WSL (`agy` CLI) monitoring with strict anti-wake discipline.

Discovers Antigravity CLI transcripts and live quotas inside WSL distributions
(e.g. Debian) as dedicated `WSL (<Distro>)` nodes without running any daemon
inside WSL and without waking stopped WSL VMs during periodic background syncs.
"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openbill.config import OpenBillConfig
from openbill.parsers.antigravity import parse_antigravity_transcript
from openbill.quotas import (
    AGENT_LABELS,
    AGY_PROBE_LOCK,
    FIVE_HOUR_MS,
    SEVEN_DAY_MS,
    THIRTY_DAY_MS,
    closed_window,
    parse_antigravity_usage_payload,
)
from openbill.storage import UsageStore


_IGNORED_WSL_DISTROS = {
    "docker-desktop",
    "docker-desktop-data",
    "rancher-desktop",
    "rancher-desktop-data",
    "podman-machine-default",
}


def _iso_from_ms(ts_ms: int | None) -> str | None:
    if not ts_ms:
        return None
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _decode_wsl_output(raw: bytes) -> str:
    """Decode wsl.exe output safely whether UTF-8 (`WSL_UTF8=1`) or legacy UTF-16LE."""
    if not raw:
        return ""
    if raw.startswith(b"\xff\xfe") or b"\x00" in raw[:200]:
        try:
            text = raw.decode("utf-16-le", errors="ignore")
        except Exception:
            text = raw.replace(b"\x00", b"").decode("utf-8", errors="ignore")
    else:
        text = raw.decode("utf-8", errors="ignore")
    return text.lstrip("\ufeff")


def _parse_distro_lines(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        name = line.replace("\x00", "").strip()
        if not name:
            continue
        if name.lower() in _IGNORED_WSL_DISTROS:
            continue
        if name not in out:
            out.append(name)
    return out


def _run_wsl(args: list[str], timeout: float = 8.0) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    env["WSL_UTF8"] = "1"
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(["wsl.exe", *args], **kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=5,
                    check=False,
                )
            else:
                proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        raise


def list_installed_wsl_distros() -> list[str]:
    """List installed non-Docker WSL distros without starting any stopped VM."""
    if platform.system().lower() != "windows":
        return []
    try:
        res = _run_wsl(["-l", "-q"], timeout=5.0)
    except Exception:
        return []
    if res.returncode != 0:
        return []
    return _parse_distro_lines(_decode_wsl_output(res.stdout))


def list_running_wsl_distros() -> set[str]:
    """List currently running WSL distros without starting any stopped VM."""
    if platform.system().lower() != "windows":
        return set()
    try:
        res = _run_wsl(["-l", "-q", "--running"], timeout=5.0)
    except Exception:
        return set()
    if res.returncode != 0:
        return set()
    return set(_parse_distro_lines(_decode_wsl_output(res.stdout)))


def target_wsl_distros(cfg: OpenBillConfig) -> list[str]:
    if platform.system().lower() != "windows" or not cfg.wsl_enabled:
        return []
    if cfg.wsl_distros:
        return [d.strip() for d in cfg.wsl_distros if d and d.strip()]
    return list_installed_wsl_distros()


def wsl_node_id(distro: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (distro or "wsl").strip().lower()).strip("-") or "distro"
    return f"wsl-{slug}"


def discover_wsl_brain_dirs(distro: str) -> tuple[str, list[Path]]:
    """Find Antigravity brain directories inside a running WSL distro via UNC path."""
    home_roots = (
        Path(f"\\\\wsl.localhost\\{distro}\\home"),
        Path(f"\\\\wsl$\\{distro}\\home"),
    )
    linux_user = ""
    found: list[Path] = []
    for home_root in home_roots:
        try:
            if not home_root.is_dir():
                continue
            children = sorted(p for p in home_root.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError:
            continue
        for user_dir in children:
            for rel in (
                Path(".gemini") / "antigravity-cli" / "brain",
                Path(".gemini") / "antigravity" / "brain",
            ):
                cand = user_dir / rel
                try:
                    if cand.is_dir():
                        if not linux_user:
                            linux_user = user_dir.name
                        if cand not in found:
                            found.append(cand)
                except OSError:
                    continue
        if found:
            break
        if not linux_user and children:
            linux_user = children[0].name
            break
    return linux_user, found


def find_wsl_agy_binary(distro: str, linux_user: str = "") -> str | None:
    """Locate the `agy` binary inside a running WSL distro without spawning a quoted shell loop."""
    candidates: list[tuple[str, str]] = []
    if linux_user:
        candidates.extend(
            [
                (f"home\\{linux_user}\\.local\\bin\\agy", f"/home/{linux_user}/.local/bin/agy"),
                (f"home\\{linux_user}\\.gemini\\bin\\agy", f"/home/{linux_user}/.gemini/bin/agy"),
            ]
        )
    candidates.extend(
        [
            ("usr\\local\\bin\\agy", "/usr/local/bin/agy"),
            ("usr\\bin\\agy", "/usr/bin/agy"),
        ]
    )
    for root_prefix in (f"\\\\wsl.localhost\\{distro}", f"\\\\wsl$\\{distro}"):
        for win_rel, posix_path in candidates:
            try:
                if Path(f"{root_prefix}\\{win_rel}").is_file():
                    return posix_path
            except OSError:
                continue
    return None


def probe_wsl_agy_quota(
    distro: str,
    *,
    linux_user: str = "",
    custom_label: str = "",
    timeout: float = 16.0,
) -> dict[str, Any] | None:
    """Run first-party `agy usage --json` inside a WSL distro (zero credential scraping)."""
    agy_bin = find_wsl_agy_binary(distro, linux_user)
    if agy_bin:
        args = ["-d", distro, "--exec", agy_bin, "usage", "--json"]
    else:
        # Quote-free fallback when agy is installed in a custom PATH directory
        args = ["-d", distro, "--exec", "/bin/bash", "-lc", "exec agy usage --json"]
    with AGY_PROBE_LOCK:
        res = _run_wsl(args, timeout=timeout)
    out = _decode_wsl_output(res.stdout).strip()
    if not out:
        return None
    start = out.find("{")
    if start < 0:
        return None
    try:
        body = json.loads(out[start:])
    except Exception:
        return None
    label = (custom_label or "").strip()
    if not label:
        label = f"WSL {distro} ({linux_user})" if linux_user else f"WSL {distro}"
    account = {
        "label": label,
        "plan": "Antigravity",
        "source": f"WSL {distro}",
    }
    return parse_antigravity_usage_payload(body, account=account)


def _build_wsl_quota_payload(
    store: UsageStore,
    *,
    node_id: str,
    node_name: str,
    distro: str,
    linux_user: str,
    custom_label: str,
    live_data: dict[str, Any] | None,
    live_fetched_ms: int | None,
    last_error: str | None,
    now_ms: int,
) -> dict[str, Any]:
    w5 = store.pushed_window_token_summary(node_id, "agy", now_ms - FIVE_HOUR_MS)
    w7 = store.pushed_window_token_summary(node_id, "agy", now_ms - SEVEN_DAY_MS)
    w30 = store.pushed_window_token_summary(node_id, "agy", now_ms - THIRTY_DAY_MS)
    top_models = store.pushed_agent_top_models(node_id, "agy", now_ms - THIRTY_DAY_MS, limit=5)
    if not top_models:
        top_models = store.pushed_agent_top_models(node_id, "agy", 0, limit=5)

    def _sum_tok(w: dict[str, Any]) -> int:
        return int(
            (w.get("input_tokens") or 0)
            + (w.get("cache_read_tokens") or 0)
            + (w.get("cache_write_tokens") or 0)
            + (w.get("output_tokens") or 0)
        )

    window_stats = {
        "last5hTurns": int(w5.get("turns") or 0),
        "last5hTokens": _sum_tok(w5),
        "last5hCostUsd": round(float(w5.get("cost_usd") or 0.0), 4),
        "last7dTurns": int(w7.get("turns") or 0),
        "last7dTokens": _sum_tok(w7),
        "last7dCostUsd": round(float(w7.get("cost_usd") or 0.0), 4),
        "apiScope": "30d" if int(w30.get("turns") or 0) > 0 else "all",
        "last30dTurns": int(w30.get("turns") or 0),
        "last30dTokens": _sum_tok(w30),
        "last30dCostUsd": round(float(w30.get("cost_usd") or 0.0), 4),
        "activeProviders": ["google"],
        "topModel": top_models[0]["model"] if top_models else None,
        "topModels": top_models,
        "est5hResetAt": _iso_from_ms(int(w5["first_ts_ms"]) + FIVE_HOUR_MS) if w5.get("first_ts_ms") else None,
    }

    fallback_label = (custom_label or "").strip() or (f"WSL {distro} ({linux_user})" if linux_user else f"WSL {distro}")
    fallback_account = {"label": fallback_label, "plan": "Antigravity", "source": f"WSL {distro}"}

    if live_data:
        provider_row = {
            "id": f"{node_id}:agy",
            "agent": "agy",
            "name": AGENT_LABELS["agy"],
            "nodeId": node_id,
            "nodeName": node_name,
            "nodeRole": "wsl",
            "billingKind": "quota",
            "source": "live-cli",
            "plan": live_data.get("plan") or "Antigravity",
            "account": live_data.get("account") or fallback_account,
            "fiveHour": live_data.get("fiveHour") or closed_window(),
            "weekly": live_data.get("weekly") or closed_window(),
            "extra": live_data.get("extra") or [],
            "groups": live_data.get("groups") or [],
            "windowStats": window_stats,
            "note": None,
            "error": last_error,
            "refreshing": False,
            "fetchedAt": _iso_from_ms(live_fetched_ms),
        }
    else:
        provider_row = {
            "id": f"{node_id}:agy",
            "agent": "agy",
            "name": AGENT_LABELS["agy"],
            "nodeId": node_id,
            "nodeName": node_name,
            "nodeRole": "wsl",
            "billingKind": "quota",
            "source": "local-est",
            "plan": "Antigravity",
            "account": fallback_account,
            "fiveHour": closed_window(),
            "weekly": closed_window(),
            "extra": [],
            "groups": [],
            "windowStats": window_stats,
            "note": f"WSL {distro} transcript estimate (no live quota reading yet)",
            "error": last_error,
            "refreshing": False,
            "fetchedAt": _iso_from_ms(live_fetched_ms),
        }

    return {
        "nodeId": node_id,
        "nodeName": node_name,
        "nodeRole": "wsl",
        "liveProbesEnabled": True,
        "fetchedAt": _iso_from_ms(live_fetched_ms or now_ms),
        "refreshing": [],
        "providers": [provider_row],
    }


def sync_wsl_nodes(
    store: UsageStore,
    cfg: OpenBillConfig,
    *,
    live_quotas: bool = True,
    wake_wsl: bool = False,
    force_quota: bool = False,
) -> list[dict[str, Any]]:
    """Incrementally sync WSL Antigravity CLI transcripts & quotas into local pushed_nodes/pushed_events.

    Anti-wake guarantee: unless `wake_wsl=True`, stopped WSL distros are NEVER touched so
    WSL2 VMs stay completely asleep with zero RAM overhead.
    """
    distros = target_wsl_distros(cfg)
    if not distros:
        return []

    running = list_running_wsl_distros()
    now_ms = int(time.time() * 1000)
    results: list[dict[str, Any]] = []

    for distro in distros:
        nid = wsl_node_id(distro)
        nname = f"WSL ({distro})"
        is_running = distro in running

        if not is_running and not wake_wsl:
            results.append(
                {
                    "nodeId": nid,
                    "nodeName": nname,
                    "distro": distro,
                    "running": False,
                    "skippedWake": True,
                    "filesUpdated": 0,
                    "eventsSynced": 0,
                }
            )
            continue

        linux_user, brain_dirs = discover_wsl_brain_dirs(distro)
        index_agent = f"wsl:{nid}:agy"
        indexed = store.get_indexed_files(index_agent)
        files_updated = 0
        new_events: list[dict[str, Any]] = []
        active_files: set[str] = set()

        for root in brain_dirs:
            try:
                paths = list(root.glob("*/.system_generated/logs/transcript.jsonl"))
            except OSError:
                continue
            for path in paths:
                sf = str(path)
                active_files.add(sf)
                try:
                    st = path.stat()
                except OSError:
                    continue
                prev = indexed.get(sf)
                if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                    continue
                parsed = parse_antigravity_transcript(path, cfg.projects_roots, cfg.custom_pricing)
                for ev in parsed:
                    new_events.append(
                        {
                            "event_id": f"{nid}:{ev.event_id}",
                            "agent": ev.agent,
                            "provider": ev.provider,
                            "model": ev.model,
                            "project_key": ev.project_key,
                            "project_name": ev.project_name,
                            "session_id": ev.session_id,
                            "ts_ms": ev.ts_ms,
                            "input_tokens": ev.input_tokens,
                            "cache_read_tokens": ev.cache_read_tokens,
                            "cache_write_tokens": ev.cache_write_tokens,
                            "output_tokens": ev.output_tokens,
                            "reasoning_tokens": ev.reasoning_tokens,
                            "cost_usd": ev.cost_usd,
                            "cost_source": ev.cost_source,
                            "billing_mode": ev.billing_mode,
                        }
                    )
                store.upsert_indexed_file(index_agent, sf, st.st_mtime_ns, st.st_size, now_ms)
                files_updated += 1

        # Probe WSL agy quota with 5m TTL cache in SQLite quota_cache
        cache_key = f"{nid}:agy"
        q_cache = store.get_quota_cache().get(cache_key)
        live_data: dict[str, Any] | None = None
        live_fetched_ms: int | None = None
        last_error: str | None = None
        quota_refreshed = False

        if q_cache:
            try:
                live_data = json.loads(q_cache["payload_json"])
                live_fetched_ms = int(q_cache["fetched_ms"])
                last_error = q_cache.get("error_text")
            except Exception:
                live_data = None

        need_probe = bool(
            live_quotas
            and (
                force_quota
                or live_data is None
                or live_fetched_ms is None
                or (now_ms - live_fetched_ms) >= (cfg.live_probe_ttl_sec * 1000)
            )
        )
        custom_label = cfg.wsl_account_labels.get(distro) or cfg.wsl_account_labels.get(distro.lower()) or ""

        if need_probe:
            try:
                probed = probe_wsl_agy_quota(distro, linux_user=linux_user, custom_label=custom_label)
                if probed is not None:
                    live_data = probed
                    live_fetched_ms = now_ms
                    last_error = None
                    quota_refreshed = True
                    store.upsert_quota_cache(cache_key, "ok", json.dumps(probed), now_ms, None)
            except subprocess.TimeoutExpired:
                last_error = "WSL agy probe timed out (showing last cached reading)" if live_data else "WSL agy probe timed out"
            except Exception as exc:
                last_error = f"WSL probe failed: {str(exc)[:120]}"

        # Only register node when WSL actually has agy transcripts or live quota data
        existing_nodes = {n["node_id"]: n for n in store.get_pushed_nodes()}
        has_any_data = bool(new_events or active_files or live_data or nid in existing_nodes)
        if has_any_data:
            # Persist new events first so burn stats include them
            if new_events:
                store.ingest_pushed_batch(
                    node_id=nid,
                    node_name=nname,
                    node_role="wsl",
                    events=new_events,
                    quotas_json=None,
                    pushed_ms=now_ms,
                )
            quota_payload = _build_wsl_quota_payload(
                store,
                node_id=nid,
                node_name=nname,
                distro=distro,
                linux_user=linux_user,
                custom_label=custom_label,
                live_data=live_data,
                live_fetched_ms=live_fetched_ms,
                last_error=last_error,
                now_ms=now_ms,
            )
            store.ingest_pushed_batch(
                node_id=nid,
                node_name=nname,
                node_role="wsl",
                events=[],
                quotas_json=json.dumps(quota_payload, separators=(",", ":")),
                pushed_ms=now_ms,
            )

        results.append(
            {
                "nodeId": nid,
                "nodeName": nname,
                "distro": distro,
                "running": True,
                "skippedWake": False,
                "hasData": has_any_data,
                "filesScanned": len(active_files),
                "filesUpdated": files_updated,
                "eventsSynced": len(new_events),
                "quotaRefreshed": quota_refreshed,
            }
        )

    return results
