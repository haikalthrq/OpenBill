"""Windows WSL (`agy` CLI) monitoring with strict anti-wake discipline.

Discovers Antigravity CLI transcripts and live quotas inside WSL distributions
(e.g. Debian) as dedicated `WSL (<Distro>)` nodes without running any daemon
inside WSL and without waking stopped WSL VMs during periodic background syncs.
"""

from __future__ import annotations

from collections import defaultdict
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
from openbill.parsers.antigravity import (
    parse_antigravity_transcript,
    read_transcript_lineage_key,
    resolve_forked_transcript_steps,
)
from openbill.parsers.base import (
    SCHEMA_VERSION,
    safe_list_antigravity_transcripts,
    safe_path_status,
    safe_walk_suffix,
    sanitize_event_diagnostics,
)
from openbill.parsers.codex import parse_codex_file
from openbill.pricing import PRICING_VERSION, custom_pricing_fingerprint
from openbill.quotas import (
    AGENT_LABELS,
    AGY_PROBE_LOCK,
    FIVE_HOUR_MS,
    SEVEN_DAY_MS,
    THIRTY_DAY_MS,
    closed_window,
    classify_agy_remote_control_status,
    parse_antigravity_usage_payload,
    parse_codex_usage_payload,
    sanitize_probe_error,
    _read_antigravity_sourced_account,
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


def list_installed_wsl_distros_checked() -> tuple[list[str], bool]:
    """List installed non-Docker WSL distros, distinguishing enumeration error from empty list."""
    if platform.system().lower() != "windows":
        return [], True
    try:
        res = _run_wsl(["-l", "-q"], timeout=5.0)
    except Exception:
        return [], False
    if res.returncode != 0:
        return [], False
    return _parse_distro_lines(_decode_wsl_output(res.stdout)), True


def list_installed_wsl_distros() -> list[str]:
    """List installed non-Docker WSL distros without starting any stopped VM."""
    distros, _ = list_installed_wsl_distros_checked()
    return distros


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


def target_wsl_distros_checked(cfg: OpenBillConfig) -> tuple[list[str], bool]:
    if platform.system().lower() != "windows" or not cfg.wsl_enabled:
        return [], True
    if cfg.wsl_distros:
        return [d.strip() for d in cfg.wsl_distros if d and d.strip()], True
    return list_installed_wsl_distros_checked()


def target_wsl_distros(cfg: OpenBillConfig) -> list[str]:
    distros, _ = target_wsl_distros_checked(cfg)
    return distros


def wsl_node_id(distro: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (distro or "wsl").strip().lower()).strip("-") or "distro"
    return f"wsl-{slug}"


def discover_wsl_brain_dirs_checked(distro: str) -> tuple[str, list[Path], bool]:
    """Find Antigravity brain directories inside a running WSL distro with explicit error propagation.

    Returns `(linux_user, brain_dirs, discovery_complete)`. Any `PermissionError`/OSError on a
    home root, user directory, or brain candidate sets `discovery_complete = False` rather than
    passing an unrelated user directory as a fake brain directory.
    """
    home_roots = (
        Path(f"\\\\wsl.localhost\\{distro}\\home"),
        Path(f"\\\\wsl$\\{distro}\\home"),
    )
    linux_user = ""
    found: list[Path] = []
    complete = True
    any_root_checked = False
    for home_root in home_roots:
        h_status = safe_path_status(home_root)
        if h_status == "error":
            complete = False
            continue
        if h_status != "dir":
            continue
        any_root_checked = True
        try:
            with os.scandir(home_root) as it:
                entries = list(it)
        except OSError:
            complete = False
            continue
        children: list[Path] = []
        for e in sorted(entries, key=lambda de: de.name):
            if e.name.startswith("."):
                continue
            p = Path(e.path)
            c_st = safe_path_status(p)
            if c_st == "dir":
                children.append(p)
            elif c_st == "error":
                complete = False
        for user_dir in children:
            for rel in (
                Path(".gemini") / "antigravity-cli" / "brain",
                Path(".gemini") / "antigravity" / "brain",
            ):
                cand = user_dir / rel
                st = safe_path_status(cand)
                if st == "dir":
                    if not linux_user:
                        linux_user = user_dir.name
                    if cand not in found:
                        found.append(cand)
                elif st == "error":
                    complete = False
        if found:
            break
        if not linux_user and children:
            linux_user = children[0].name
            break
    return linux_user, found, (complete and any_root_checked)


def discover_wsl_brain_dirs(distro: str) -> tuple[str, list[Path]]:
    """Find Antigravity brain directories inside a running WSL distro via UNC path."""
    linux_user, found, _ = discover_wsl_brain_dirs_checked(distro)
    return linux_user, found


_DEFAULT_DISCOVER_WSL_BRAIN_DIRS = discover_wsl_brain_dirs


def discover_wsl_codex_dirs_checked(distro: str) -> tuple[str | None, list[Path], bool]:
    """Find Codex CLI session directories inside a running WSL distro with explicit error propagation.

    Scans `<home>/<user>/.codex/sessions` and `<home>/<user>/.codex/archived_sessions` over UNC.
    NEVER reads `auth.json` or any credential file.
    Returns `(linux_user, codex_dirs, discovery_complete)`.
    """
    linux_user: str | None = None
    found: list[Path] = []
    complete = True
    any_root_checked = False
    for home_root in _wsl_home_roots(distro):
        h_status = safe_path_status(home_root)
        if h_status == "error":
            complete = False
            continue
        if h_status != "dir":
            continue
        any_root_checked = True
        try:
            with os.scandir(home_root) as it:
                entries = list(it)
        except OSError:
            complete = False
            continue
        children: list[Path] = []
        for e in sorted(entries, key=lambda de: de.name):
            if e.name.startswith("."):
                continue
            p = Path(e.path)
            c_st = safe_path_status(p)
            if c_st == "dir":
                children.append(p)
            elif c_st == "error":
                complete = False
        for user_dir in children:
            for rel in (
                Path(".codex") / "sessions",
                Path(".codex") / "archived_sessions",
            ):
                cand = user_dir / rel
                st = safe_path_status(cand)
                if st == "dir":
                    if linux_user is None:
                        linux_user = user_dir.name
                    if cand not in found:
                        found.append(cand)
                elif st == "error":
                    complete = False
        if found:
            break
        if linux_user is None and children:
            linux_user = children[0].name
            break
    return linux_user, found, (complete and any_root_checked)


def discover_wsl_codex_dirs(distro: str) -> tuple[str | None, list[Path]]:
    """Find Codex CLI session directories inside a running WSL distro via UNC path."""
    linux_user, found, _ = discover_wsl_codex_dirs_checked(distro)
    return linux_user, found


_DEFAULT_DISCOVER_WSL_CODEX_DIRS = discover_wsl_codex_dirs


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


def _wsl_home_roots(distro: str) -> tuple[Path, ...]:
    return (Path(f"\\\\wsl.localhost\\{distro}\\home"), Path(f"\\\\wsl$\\{distro}\\home"))


def _wsl_home_is_ambiguous(home_root: Path) -> bool:
    """True unless at most one user under `home_root` can be shown to hold Antigravity data.

    `wsl.exe` runs as the distro's default user, which the UNC share cannot name.
    """
    if safe_path_status(home_root) != "dir":
        return False
    try:
        with os.scandir(home_root) as it:
            users = [Path(entry.path) for entry in it if not entry.name.startswith(".")]
    except OSError:
        return True
    holders = 0
    for user in users:
        statuses = {safe_path_status(user / rel) for rel in (".gemini", ".config/Antigravity")}
        if "error" in statuses:
            return True
        holders += "dir" in statuses
    return holders > 1


def discover_wsl_user_home(distro: str, linux_user: str, brain_dirs: list[Path] | None = None) -> Path | None:
    """Home directory of the WSL user, from a known brain directory or the distro's UNC share.

    None when several users hold Antigravity data. Callers must already know the distro is
    running (or may be woken).
    """
    for brain in brain_dirs or []:
        if (
            brain.name == "brain"
            and brain.parent.name in ("antigravity", "antigravity-cli")
            and brain.parent.parent.name == ".gemini"
        ):
            home = brain.parents[2]
            return None if _wsl_home_is_ambiguous(home.parent) else home
    if not linux_user:
        return None
    for home_root in _wsl_home_roots(distro):
        home = home_root / linux_user
        if safe_path_status(home) == "dir":
            return None if _wsl_home_is_ambiguous(home_root) else home
    return None


def _wsl_account(distro: str, email: str) -> dict[str, Any]:
    return {
        "label": email,
        "email": email,
        "authMode": "Google Account",
        "plan": "Antigravity",
        "source": f"WSL {distro}",
    }


def read_wsl_antigravity_account(
    distro: str, linux_user: str, brain_dirs: list[Path] | None = None, *, with_source: bool = False
) -> Any:
    """Signed-in email from the WSL user's non-secret Antigravity metadata, read over UNC.

    With `with_source`, returns `(account, source)`: "native_meta", "log" or None.
    """
    account, source = None, None
    home = discover_wsl_user_home(distro, linux_user, brain_dirs)
    if home is not None:
        try:
            # Not an isolated profile: UNC paths cannot satisfy its containment checks
            found, found_source = _read_antigravity_sourced_account(home, isolated=False)
        except Exception:
            found = None
        if found:
            account, source = _wsl_account(distro, found["email"]), found_source
    return (account, source) if with_source else account


def probe_wsl_agy_account(
    distro: str, *, linux_user: str = "", timeout: float = 8.0, with_status: bool = False
) -> Any:
    """Ask `agy remote-control status` inside a running distro who is signed in (best effort).

    With `with_status`, returns `("ok", account_or_None)` when `agy` answered (None: signed out),
    else `("error", None)`.
    """
    status, account = "error", None
    try:
        agy_bin = find_wsl_agy_binary(distro, linux_user)
        if agy_bin and agy_bin.startswith("/home/"):
            # Another user's binary would be a guess: let the default user's PATH decide
            if any(_wsl_home_is_ambiguous(root) for root in _wsl_home_roots(distro)):
                agy_bin = None
        if agy_bin:
            args = ["-d", distro, "--exec", agy_bin, "remote-control", "status"]
        else:
            args = ["-d", distro, "--exec", "/bin/bash", "-lc", "exec agy remote-control status"]
        with AGY_PROBE_LOCK:
            res = _run_wsl(args, timeout=timeout)
        if res.returncode == 0:
            out = _decode_wsl_output(res.stdout)
            answered, named = classify_agy_remote_control_status(out)
            if answered:
                status = "ok"
                if named:
                    account = _wsl_account(distro, named["email"])
    except Exception:
        pass
    return (status, account) if with_status else account


def _wsl_display_account(
    distro: str, linux_user: str, custom_label: str, detected: dict[str, Any] | None
) -> dict[str, Any]:
    """Configured label > detected email > `WSL <distro> (<user>)`; a detected email is always kept."""
    label = (custom_label or "").strip()
    if detected and detected.get("email"):
        return {**_wsl_account(distro, detected["email"]), "label": label or detected["email"]}
    if not label:
        label = f"WSL {distro} ({linux_user})" if linux_user else f"WSL {distro}"
    return {"label": label, "plan": "Antigravity", "source": f"WSL {distro}"}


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
    account = _wsl_display_account(distro, linux_user, custom_label, None)
    return parse_antigravity_usage_payload(body, account=account)


def _parse_iso_ms(ts: str | None) -> int | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def _wsl_window_stats(
    store: UsageStore,
    node_id: str,
    agent: str,
    now_ms: int,
    active_providers: list[str],
) -> tuple[dict[str, Any], int]:
    w5 = store.pushed_window_token_summary(node_id, agent, now_ms - FIVE_HOUR_MS)
    w7 = store.pushed_window_token_summary(node_id, agent, now_ms - SEVEN_DAY_MS)
    w30 = store.pushed_window_token_summary(node_id, agent, now_ms - THIRTY_DAY_MS)
    wall = store.pushed_window_token_summary(node_id, agent, 0)
    top_models = store.pushed_agent_top_models(node_id, agent, now_ms - THIRTY_DAY_MS, limit=5)
    if not top_models:
        top_models = store.pushed_agent_top_models(node_id, agent, 0, limit=5)

    def _sum_tok(w: dict[str, Any]) -> int:
        return int(
            (w.get("input_tokens") or 0)
            + (w.get("cache_read_tokens") or 0)
            + (w.get("cache_write_tokens") or 0)
            + (w.get("output_tokens") or 0)
        )

    all_turns = int(wall.get("turns") or 0)
    w30_turns = int(w30.get("turns") or 0)
    window_stats = {
        "last5hTurns": int(w5.get("turns") or 0),
        "last5hUnpricedTurns": int(w5.get("unpriced_turns") or 0),
        "last5hTokens": _sum_tok(w5),
        "last5hCostUsd": round(float(w5.get("cost_usd") or 0.0), 4),
        "last7dTurns": int(w7.get("turns") or 0),
        "last7dUnpricedTurns": int(w7.get("unpriced_turns") or 0),
        "last7dTokens": _sum_tok(w7),
        "last7dCostUsd": round(float(w7.get("cost_usd") or 0.0), 4),
        "apiScope": "30d" if w30_turns > 0 else "all",
        "last30dTurns": w30_turns,
        "last30dUnpricedTurns": int(w30.get("unpriced_turns") or 0),
        "last30dTokens": _sum_tok(w30),
        "last30dCostUsd": round(float(w30.get("cost_usd") or 0.0), 4),
        "activeProviders": list(active_providers),
        "topModel": top_models[0]["model"] if top_models else None,
        "topModels": top_models,
        "est5hResetAt": _iso_from_ms(int(w5["first_ts_ms"]) + FIVE_HOUR_MS) if w5.get("first_ts_ms") else None,
    }
    return window_stats, all_turns


def _build_wsl_codex_provider(
    store: UsageStore,
    *,
    node_id: str,
    node_name: str,
    distro: str,
    linux_user: str,
    codex_dirs: list[Path],
    latest_rl: tuple[dict[str, Any], int] | None,
    existing_card: dict[str, Any] | None,
    now_ms: int,
) -> dict[str, Any] | None:
    """Build the WSL Codex provider card for `pushed_quotas` (never reads `auth.json`)."""
    window_stats, all_turns = _wsl_window_stats(store, node_id, "codex", now_ms, ["openai"])
    has_cached_log = bool(existing_card and existing_card.get("source") == "local_log")
    if not (all_turns > 0 or latest_rl is not None or has_cached_log):
        return None

    now_iso = _iso_from_ms(now_ms)
    base_label = f"WSL {distro} ({linux_user})" if linux_user else f"WSL {distro}"
    default_account = {"label": base_label, "plan": "Codex", "source": f"WSL {distro}"}

    cached_fetched_ms = _parse_iso_ms(existing_card.get("fetchedAt")) if existing_card else None
    parsed_rl: dict[str, Any] | None = None
    rl_observed_ms: int | None = None
    if latest_rl is not None:
        rl_dict, obs_ms = latest_rl
        if cached_fetched_ms is None or obs_ms >= cached_fetched_ms or not has_cached_log:
            parsed_rl = parse_codex_usage_payload(rl_dict, account=dict(default_account))
            if parsed_rl is not None:
                rl_observed_ms = obs_ms

    if parsed_rl is not None and rl_observed_ms is not None:
        plan_name = parsed_rl.get("plan") or "Codex"
        account = {**(parsed_rl.get("account") or default_account), "plan": plan_name}
        obs_iso = _iso_from_ms(rl_observed_ms)
        return {
            "id": f"{node_id}:codex",
            "agent": "codex",
            "name": AGENT_LABELS.get("codex", "Codex"),
            "nodeId": node_id,
            "nodeName": node_name,
            "nodeRole": "wsl",
            "billingKind": "subscription",
            "source": "local_log",
            "available": True,
            "plan": plan_name,
            "account": account,
            "fiveHour": parsed_rl.get("fiveHour"),
            "weekly": parsed_rl.get("weekly"),
            "extra": parsed_rl.get("extra") or [],
            "groups": parsed_rl.get("groups") or [],
            "windowStats": window_stats,
            "windowStatsAt": now_iso,
            "note": None,
            "error": None,
            "refreshing": False,
            "observedAt": obs_iso,
            "fetchedAt": obs_iso,
        }

    if has_cached_log and existing_card is not None:
        plan_name = existing_card.get("plan") or "Codex"
        cached_account = existing_card.get("account")
        account = (
            {**default_account, **cached_account, "plan": plan_name}
            if isinstance(cached_account, dict)
            else {**default_account, "plan": plan_name}
        )
        obs_iso = existing_card.get("observedAt") or existing_card.get("fetchedAt")
        return {
            "id": f"{node_id}:codex",
            "agent": "codex",
            "name": AGENT_LABELS.get("codex", "Codex"),
            "nodeId": node_id,
            "nodeName": node_name,
            "nodeRole": "wsl",
            "billingKind": "subscription",
            "source": "local_log",
            "available": True,
            "plan": plan_name,
            "account": account,
            "fiveHour": existing_card.get("fiveHour"),
            "weekly": existing_card.get("weekly"),
            "extra": existing_card.get("extra") or [],
            "groups": existing_card.get("groups") or [],
            "windowStats": window_stats,
            "windowStatsAt": now_iso,
            "note": None,
            "error": None,
            "refreshing": False,
            "observedAt": obs_iso,
            "fetchedAt": existing_card.get("fetchedAt"),
        }

    return {
        "id": f"{node_id}:codex",
        "agent": "codex",
        "name": AGENT_LABELS.get("codex", "Codex"),
        "nodeId": node_id,
        "nodeName": node_name,
        "nodeRole": "wsl",
        "billingKind": "subscription",
        "source": "estimated",
        "available": False,
        "plan": "Codex",
        "account": default_account,
        "fiveHour": None,
        "weekly": None,
        "extra": [],
        "groups": [],
        "windowStats": window_stats,
        "windowStatsAt": now_iso,
        "note": f"WSL {distro} Codex session estimate (no local_log rate limit reading yet)",
        "error": None,
        "refreshing": False,
        "observedAt": None,
        "fetchedAt": None,
    }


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
    detected_account: dict[str, Any] | None = None,
    codex_card: dict[str, Any] | None = None,
    include_agy: bool = True,
) -> dict[str, Any]:
    window_stats, _ = _wsl_window_stats(store, node_id, "agy", now_ms, ["google"])

    fallback_account = _wsl_display_account(distro, linux_user, custom_label, detected_account)
    obs_iso = _iso_from_ms(live_fetched_ms)
    now_iso = _iso_from_ms(now_ms)

    providers: list[dict[str, Any]] = []
    if include_agy:
        if live_data:
            provider_row = {
                "id": f"{node_id}:agy",
                "agent": "agy",
                "name": AGENT_LABELS["agy"],
                "nodeId": node_id,
                "nodeName": node_name,
                "nodeRole": "wsl",
                "billingKind": "subscription",
                "source": "live_cli",
                "plan": live_data.get("plan") or "Antigravity",
                "account": live_data.get("account") or fallback_account,
                "fiveHour": live_data.get("fiveHour") or closed_window(),
                "weekly": live_data.get("weekly") or closed_window(),
                "extra": live_data.get("extra") or [],
                "groups": live_data.get("groups") or [],
                "windowStats": window_stats,
                "windowStatsAt": now_iso,
                "note": None,
                "error": sanitize_probe_error(last_error),
                "refreshing": False,
                "observedAt": obs_iso,
                "fetchedAt": obs_iso,
            }
        else:
            provider_row = {
                "id": f"{node_id}:agy",
                "agent": "agy",
                "name": AGENT_LABELS["agy"],
                "nodeId": node_id,
                "nodeName": node_name,
                "nodeRole": "wsl",
                "billingKind": "subscription",
                "source": "estimated",
                "plan": "Antigravity",
                "account": fallback_account,
                "fiveHour": closed_window(),
                "weekly": closed_window(),
                "extra": [],
                "groups": [],
                "windowStats": window_stats,
                "windowStatsAt": now_iso,
                "note": f"WSL {distro} transcript estimate (no live quota reading yet)",
                "error": sanitize_probe_error(last_error),
                "refreshing": False,
                "observedAt": obs_iso,
                "fetchedAt": obs_iso,
            }
        providers.append(provider_row)

    if codex_card is not None:
        providers.append(codex_card)

    return {
        "nodeId": node_id,
        "nodeName": node_name,
        "nodeRole": "wsl",
        "liveProbesEnabled": True,
        "fetchedAt": _iso_from_ms(live_fetched_ms or now_ms),
        "refreshing": [],
        "providers": providers,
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
    Source-scoped transactional reconciliation ensures truncated, forked, or deleted WSL
    transcripts never leave stale or orphaned rows behind.
    """
    distros, enum_ok = target_wsl_distros_checked(cfg)
    if not enum_ok:
        return [
            {
                "nodeId": "wsl",
                "nodeName": "WSL",
                "distro": "",
                "running": True,
                "skippedWake": False,
                "scanComplete": False,
                "enumerationError": True,
                "filesUpdated": 0,
                "eventsSynced": 0,
            }
        ]
    if not distros:
        return []

    running = list_running_wsl_distros()
    now_ms = int(time.time() * 1000)
    pricing_tag = f"{PRICING_VERSION}:{custom_pricing_fingerprint(cfg.custom_pricing)}"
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

        if discover_wsl_codex_dirs is _DEFAULT_DISCOVER_WSL_CODEX_DIRS:
            codex_user, codex_dirs, codex_discover_ok = discover_wsl_codex_dirs_checked(distro)
        else:
            codex_user, codex_dirs = discover_wsl_codex_dirs(distro)
            codex_discover_ok = True

        if discover_wsl_brain_dirs is _DEFAULT_DISCOVER_WSL_BRAIN_DIRS:
            linux_user, brain_dirs, discover_ok = discover_wsl_brain_dirs_checked(distro)
        else:
            linux_user, brain_dirs = discover_wsl_brain_dirs(distro)
            discover_ok = bool(brain_dirs) or bool(codex_dirs)

        if not brain_dirs and codex_dirs and codex_user:
            linux_user = codex_user
        elif not linux_user and codex_user:
            linux_user = codex_user

        index_agent = f"wsl:{nid}:agy"
        indexed = store.get_indexed_files_meta(index_agent)
        active_files: set[str] = set()
        scan_complete = discover_ok and bool(brain_dirs)
        read_errors = 0

        discovered: list[tuple[Path, str, os.stat_result, str, bool]] = []
        lineage_groups: dict[str, list[Path]] = defaultdict(list)
        quarantined_lkeys: set[str] = set()
        unknown_lineage_error = not discover_ok

        for root in brain_dirs:
            paths, root_ok = safe_list_antigravity_transcripts(root)
            if not root_ok:
                scan_complete = False
                unknown_lineage_error = True
            for path in paths:
                sf = str(path)
                active_files.add(sf)
                prev = indexed.get(sf)
                cached_lkey = (prev.get("lineage_key") or "") if prev is not None else ""
                try:
                    st = path.stat()
                except OSError:
                    read_errors += 1
                    if cached_lkey:
                        quarantined_lkeys.add(cached_lkey)
                    else:
                        unknown_lineage_error = True
                    continue
                unchanged = bool(
                    prev is not None
                    and prev["mtime_ns"] == st.st_mtime_ns
                    and prev["size_bytes"] == st.st_size
                    and prev["schema_version"] == SCHEMA_VERSION
                    and prev["pricing_version"] == pricing_tag
                )
                if unchanged and prev is not None:
                    lkey = cached_lkey
                else:
                    try:
                        lkey = read_transcript_lineage_key(path, raise_on_error=True)
                    except OSError:
                        read_errors += 1
                        if cached_lkey:
                            quarantined_lkeys.add(cached_lkey)
                        else:
                            unknown_lineage_error = True
                        continue
                if lkey:
                    lineage_groups[lkey].append(path)
                discovered.append((path, sf, st, lkey, unchanged))

        shared_by_sf: dict[str, set[tuple[int, Any, str, str]]] = {}
        force_resync_sfs: set[str] = set()
        aborted_lineage_sfs: set[str] = set()
        if unknown_lineage_error:
            aborted_lineage_sfs.update(sf for _, sf, _, _, _ in discovered)
        else:
            for _, sf, _, lkey, _ in discovered:
                if lkey and lkey in quarantined_lkeys:
                    aborted_lineage_sfs.add(sf)
            for lkey, group_paths in lineage_groups.items():
                if lkey in quarantined_lkeys or len(group_paths) < 2:
                    continue
                group_sfs = {str(p) for p in group_paths}
                if any(not unchanged for _, sf, _, _, unchanged in discovered if sf in group_sfs):
                    try:
                        shared_by_sf.update(resolve_forked_transcript_steps(group_paths))
                    except OSError:
                        read_errors += 1
                        aborted_lineage_sfs.update(group_sfs)
                        continue
                    force_resync_sfs.update(group_sfs)

        file_entries_by_lkey: dict[str, list[dict[str, Any]]] = defaultdict(list)
        failed_lkeys: set[str] = set()
        standalone_entries: list[dict[str, Any]] = []
        for path, sf, st, lkey, unchanged in discovered:
            if sf in aborted_lineage_sfs:
                continue
            if unchanged and sf not in force_resync_sfs:
                continue
            in_group = bool(lkey and sf in force_resync_sfs)
            if in_group and lkey in failed_lkeys:
                continue
            try:
                parsed = parse_antigravity_transcript(
                    path,
                    cfg.projects_roots,
                    cfg.custom_pricing,
                    shared_step_fps=shared_by_sf.get(sf),
                    raise_on_error=True,
                )
            except OSError:
                read_errors += 1
                if in_group:
                    failed_lkeys.add(lkey)
                continue
            ev_dicts = [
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
                    "request_id": ev.request_id,
                    "source_id": ev.source_id,
                    "cache_write_5m_tokens": ev.cache_write_5m_tokens,
                    "cache_write_1h_tokens": ev.cache_write_1h_tokens,
                    "pricing_version": ev.pricing_version,
                    "schema_version": ev.schema_version,
                    "data_quality_flags": ev.data_quality_flags,
                    "rank_score": ev.rank_score,
                    "reasoning_effort": ev.reasoning_effort,
                    "diagnostics": sanitize_event_diagnostics(ev.diagnostics),
                }
                for ev in parsed
            ]
            entry = {
                "source_file": sf,
                "mtime_ns": st.st_mtime_ns,
                "size_bytes": st.st_size,
                "events": ev_dicts,
                "schema_version": SCHEMA_VERSION,
                "pricing_version": pricing_tag,
                "lineage_key": lkey,
            }
            if in_group:
                file_entries_by_lkey[lkey].append(entry)
            else:
                standalone_entries.append(entry)

        file_entries = list(standalone_entries)
        for lkey, entries in file_entries_by_lkey.items():
            if lkey not in failed_lkeys:
                file_entries.extend(entries)

        authoritative_scan = scan_complete and read_errors == 0

        # Incremental Codex CLI session ingestion (separate index_agent so cursors/pruning never collide)
        codex_index_agent = f"wsl:{nid}:codex"
        codex_indexed = store.get_indexed_files_meta(codex_index_agent)
        codex_active_files: set[str] = set()
        codex_entries: list[dict[str, Any]] = []
        codex_read_errors = 0
        codex_scan_complete = codex_discover_ok
        codex_latest_rl: tuple[dict[str, Any], int] | None = None

        for croot in codex_dirs:
            for suffix in (".jsonl", ".jsonl.zst"):
                cpaths, croot_ok = safe_walk_suffix(croot, suffix)
                if not croot_ok:
                    codex_scan_complete = False
                for cpath in cpaths:
                    csf = str(cpath)
                    codex_active_files.add(csf)
                    cprev = codex_indexed.get(csf)
                    try:
                        cst = cpath.stat()
                    except OSError:
                        codex_read_errors += 1
                        continue
                    c_unchanged = bool(
                        cprev is not None
                        and cprev["mtime_ns"] == cst.st_mtime_ns
                        and cprev["size_bytes"] == cst.st_size
                        and cprev["schema_version"] == SCHEMA_VERSION
                        and cprev["pricing_version"] == pricing_tag
                    )
                    if c_unchanged:
                        continue
                    try:
                        cparsed, c_rl = parse_codex_file(
                            cpath,
                            custom_pricing=cfg.custom_pricing,
                            raise_on_error=True,
                            agent="codex",
                            event_id_prefix="codex",
                            profile_home=None,
                        )
                    except Exception:
                        codex_read_errors += 1
                        continue
                    if c_rl is not None:
                        rl_dict, rl_ms = c_rl
                        if isinstance(rl_dict, dict):
                            if codex_latest_rl is None or rl_ms >= codex_latest_rl[1]:
                                codex_latest_rl = (rl_dict, rl_ms)
                    cev_dicts = [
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
                            "request_id": ev.request_id,
                            "source_id": ev.source_id,
                            "cache_write_5m_tokens": ev.cache_write_5m_tokens,
                            "cache_write_1h_tokens": ev.cache_write_1h_tokens,
                            "pricing_version": ev.pricing_version,
                            "schema_version": ev.schema_version,
                            "data_quality_flags": ev.data_quality_flags,
                            "rank_score": ev.rank_score,
                            "reasoning_effort": ev.reasoning_effort,
                            "diagnostics": sanitize_event_diagnostics(ev.diagnostics),
                        }
                        for ev in cparsed
                    ]
                    codex_entries.append(
                        {
                            "source_file": csf,
                            "mtime_ns": cst.st_mtime_ns,
                            "size_bytes": cst.st_size,
                            "events": cev_dicts,
                            "schema_version": SCHEMA_VERSION,
                            "pricing_version": pricing_tag,
                            "lineage_key": "",
                        }
                    )

        codex_authoritative = codex_scan_complete and codex_read_errors == 0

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

        detected, detected_source = read_wsl_antigravity_account(distro, linux_user, brain_dirs, with_source=True)

        if need_probe:
            try:
                probed = probe_wsl_agy_quota(distro, linux_user=linux_user, custom_label=custom_label)
                if probed is not None:
                    if detected_source == "log":
                        # A log only shows the last sign-in: let `agy` confirm, replace or clear it
                        status, named = probe_wsl_agy_account(distro, linux_user=linux_user, with_status=True)
                        if status == "ok":
                            detected = named
                            if named is None:
                                probed["_accountCleared"] = True
                    elif detected is None and not custom_label:
                        detected = probe_wsl_agy_account(distro, linux_user=linux_user)
                    if detected:
                        probed["account"] = _wsl_display_account(distro, linux_user, custom_label, detected)
                    live_data = probed
                    live_fetched_ms = now_ms
                    last_error = None
                    quota_refreshed = True
                    store.upsert_quota_cache(cache_key, "ok", json.dumps(probed), now_ms, None)
            except subprocess.TimeoutExpired:
                last_error = "WSL agy probe timed out (showing last cached reading)" if live_data else "WSL agy probe timed out"
            except Exception as exc:
                last_error = sanitize_probe_error(exc) or "Probe failed (error)"

        # Relabel on every sync, so a cached reading follows label edits without waiting for the TTL
        if live_data:
            cached = live_data.get("account") or {}
            if live_data.get("_accountCleared") and detected_source != "native_meta":
                detected = None  # signed out: the log email stays hidden on cached syncs too
            email = cached.get("email") or (detected or {}).get("email")
            shown = _wsl_display_account(distro, linux_user, custom_label, {"email": email} if email else None)
            live_data = {**live_data, "account": {**cached, **shown}}

        existing_nodes = {n["node_id"]: n for n in store.get_pushed_nodes()}
        existing_codex_card: dict[str, Any] | None = None
        existing_quotas_raw = (existing_nodes.get(nid) or {}).get("quotas_json")
        if existing_quotas_raw:
            try:
                existing_providers = json.loads(existing_quotas_raw).get("providers") or []
                existing_codex_card = next(
                    (p for p in existing_providers if isinstance(p, dict) and p.get("agent") == "codex"),
                    None,
                )
            except Exception:
                existing_codex_card = None

        has_any_data = bool(
            file_entries
            or active_files
            or live_data
            or codex_entries
            or codex_active_files
            or codex_dirs
            or codex_latest_rl is not None
            or nid in existing_nodes
        )
        events_synced = 0
        pruned_files = 0
        codex_events_synced = 0
        codex_pruned_files = 0
        if has_any_data:
            # Atomically persist updated files + indexed_files + pruned stale files BEFORE computing window_stats.
            # Pass `active_files` ONLY on a 100% authoritative scan (zero directory/file errors) so partial
            # reads never wipe valid legacy cached events.
            if file_entries or (authoritative_scan and (active_files or indexed)):
                events_synced, pruned_files = store.replace_pushed_files_batch(
                    node_id=nid,
                    node_name=nname,
                    node_role="wsl",
                    index_agent=index_agent,
                    entries=file_entries,
                    active_files=active_files if authoritative_scan else None,
                    pushed_ms=now_ms,
                    quotas_json=None,
                )
            if codex_entries or (codex_authoritative and (codex_active_files or codex_indexed)):
                codex_events_synced, codex_pruned_files = store.replace_pushed_files_batch(
                    node_id=nid,
                    node_name=nname,
                    node_role="wsl",
                    index_agent=codex_index_agent,
                    entries=codex_entries,
                    active_files=codex_active_files if codex_authoritative else None,
                    pushed_ms=now_ms,
                    quotas_json=None,
                )
            codex_card = _build_wsl_codex_provider(
                store,
                node_id=nid,
                node_name=nname,
                distro=distro,
                linux_user=codex_user or linux_user,
                codex_dirs=codex_dirs,
                latest_rl=codex_latest_rl,
                existing_card=existing_codex_card,
                now_ms=now_ms,
            )
            agy_has_events = int(store.pushed_window_token_summary(nid, "agy", 0).get("turns") or 0) > 0
            include_agy = bool(brain_dirs or live_data or agy_has_events or codex_card is None)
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
                detected_account=detected,
                codex_card=codex_card,
                include_agy=include_agy,
            )
            store.ingest_pushed_batch(
                node_id=nid,
                node_name=nname,
                node_role="wsl",
                events=[],
                quotas_json=json.dumps(quota_payload, separators=(",", ":")),
                pushed_ms=now_ms,
            )

        agy_reported_complete = authoritative_scan or (
            discover_ok and not brain_dirs and not indexed and read_errors == 0
        )

        results.append(
            {
                "nodeId": nid,
                "nodeName": nname,
                "distro": distro,
                "running": True,
                "skippedWake": False,
                "hasData": has_any_data,
                "filesScanned": len(active_files) + len(codex_active_files),
                "filesUpdated": len(file_entries) + len(codex_entries),
                "filesPruned": pruned_files + codex_pruned_files,
                "eventsSynced": events_synced + codex_events_synced,
                "scanComplete": agy_reported_complete and codex_authoritative,
                "quotaRefreshed": quota_refreshed,
            }
        )

    return results
