"""First-party CLI live quota probes (Cara 2) + persistent SQLite cache + non-blocking progressive refresh.

Security principle (inspired by milind-soni/OpenMausBot):
  OpenBill NEVER reads stored login credentials, keychains, cookies, or auth.json tokens.
  Live quota & account identity checks ONLY use each agent's own CLI or non-secret identity labels:
    - Claude Code : `claude` stream-json `initialize` (account) + `get_usage` (5h & 7d quotas)
    - OpenAI Codex: `codex app-server` `account/read` + `account/rateLimits/read` (+ JSONL fallback)
    - Antigravity : `agy usage --json` (stdin=DEVNULL) + native Antigravity session metadata
                    (`antigravity-oauth-token*` `id_token_email` / `Antigravity/app_storage.json`)
                    (isolated `~/.agy-profiles/<name>` profiles: same, with HOME/XDG pointed at the profile)
                    (isolated `~/.codex-profiles/<name>` profiles: Codex probe with CODEX_HOME at the profile)
    - OpenCode    : API/BYOK usage card by default (optional OpenCode Go CLI probe if enabled)
    - Oh-My-Pi    : non-PII `usage_history` (provider, email, used_fraction, resets_at) in `~/.omp/agent/agent.db`
"""

from __future__ import annotations

import heapq
import json
import os
import platform
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Any, Callable

from openbill.config import AGENT_LABELS, SUPPORTED_AGENTS, OpenBillConfig
from openbill.parsers.antigravity import (
    _resolves_inside,
    agy_profile_agent_id,
    discover_agy_profiles,
    discover_agy_profiles_checked,
    discover_agy_profiles_in,
    format_agent_label,
    is_agy_profile_agent,
    is_profile_agent,
    is_contained,
    is_contained_checked,
    open_profile_file,
)
from openbill.pacing import valid_window_duration_sec
from openbill.parsers.base import parse_timestamp_ms
from openbill.parsers.codex import (
    codex_dir_stamp,
    codex_home_dir,
    codex_profile_agent_id,
    discover_codex_profiles,
    discover_codex_profiles_checked,
    discover_codex_profiles_in,
    is_codex_profile_agent,
)
from openbill.parsers.opencode import opencode_db_path
from openbill.schema import sanitize_nonfinite, sqlite_ro_uri
from openbill.storage import UsageStore


FIVE_HOUR_MS = 5 * 3600 * 1000
SEVEN_DAY_MS = 7 * 86400 * 1000
THIRTY_DAY_MS = 30 * 86400 * 1000
FIVE_HOUR_MIN_S = 3 * 3600
FIVE_HOUR_MAX_S = 8 * 3600
WEEK_MIN_S = 5 * 86400
WEEK_MAX_S = 9 * 86400

# `agy` is a heavy binary: never run two at once (keeps us inside systemd MemoryMax)
AGY_PROBE_LOCK = threading.Lock()
# One `codex app-server` at a time, primary and profiles alike
CODEX_PROBE_LOCK = threading.Lock()

# Nothing Codex would use under a probed profile may lead outside the profile
_CODEX_PROFILE_ISOLATED_PATHS = (
    "sessions",
    "archived_sessions",
    "log",
    "tmp",
    "skills",
    "rules",
    "config.toml",
    "auth.json",
    "history.jsonl",
    "version.json",
)

# Everything `agy` may use under a probed profile's HOME; none of it may lead outside the profile
_PROFILE_ISOLATED_DIRS = (
    ".gemini",
    ".gemini/antigravity",
    ".gemini/antigravity-cli",
    ".config",
    ".cache",
    ".local",
    ".local/share",
    ".local/state",
)


def _iso_from_ms(ms: int | None) -> str | None:
    if ms is None or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _iso_or_none(value: Any) -> str | None:
    return _iso_from_ms(parse_timestamp_ms(value))


def _clamp_pct(value: float) -> float:
    return round(min(100.0, max(0.0, float(value))), 1)


def closed_window() -> dict[str, Any]:
    return {"available": False, "usedPercent": None, "remainingPercent": None, "resetsAt": None, "meter": None}


def open_window(
    used_percent: float,
    resets_at: str | None,
    meter: str | None = None,
    *,
    window_duration_sec: int | None = None,
) -> dict[str, Any]:
    used = _clamp_pct(used_percent)
    window = {
        "available": True,
        "usedPercent": used,
        "remainingPercent": _clamp_pct(100.0 - used),
        "resetsAt": resets_at,
        "meter": meter,
    }
    dur = valid_window_duration_sec(window_duration_sec)
    if dur is not None:
        window["windowDurationSec"] = dur
    return window


_SAFE_STATIC_NOTES = frozenset(
    {
        "Live quota probes disabled",
        "CLI did not return quota data",
        "CLI returned no active subscription quota",
        "Isolated profile did not return quota data",
        "Probe skipped: profile directories resolve outside the profile",
        "Last observed from Codex session log",
        "No local quota data yet",
        "CLI not installed",
        "Probe timed out",
        "Authentication required",
        "Network or upstream error",
        "Invalid probe response",
        "Probe failed (error)",
        "API-based usage (not subscription quota)",
        "API-based usage (no quota window)",
        "Checking live CLI quota…",
        "Local rolling 5h/7d window (Live Quotas OFF)",
        "Waiting for first live CLI check",
        "CODEX_HOME points to a profile; see that profile's card",
    }
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_VERTEX_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*@[A-Za-z0-9_-]{1,32}$")
_STANDARD_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
_SAFE_WSL_ESTIMATE_NOTE_RE = re.compile(
    r"^WSL [A-Za-z0-9._-]{1,64} transcript estimate \(no live quota reading yet\)$"
)
_SENSITIVE_NOTE_MARKERS = ("/home/", "/users/", "/mnt/", "/tmp/", "/var/", "/etc/", "c:\\", "..", "://")
_SENSITIVE_SECRET_RE = re.compile(r"(?:^|[\s=:'\"(])(?:sk-|ctx7sk-|ghp_|aiza|bearer\s+)", re.IGNORECASE)


def sanitize_model_display_name(model: Any) -> str | None:
    """Validate and return a safe model display name, or None if invalid/sensitive."""
    if model is None:
        return None
    m = str(model).strip()
    if not m or len(m) > 120:
        return None
    if any(ch.isspace() for ch in m):
        return None
    if m.startswith(("/", "\\")) or "\\" in m:
        return None
    if _WINDOWS_DRIVE_RE.match(m) or ".." in m or "://" in m:
        return None
    if _SENSITIVE_SECRET_RE.search(m):
        return None
    if "@" in m:
        return m if _VERTEX_MODEL_RE.fullmatch(m) else None
    return m if _STANDARD_MODEL_RE.fullmatch(m) else None


def sanitize_probe_error(err: Any) -> str | None:
    """Map exceptions and raw probe messages to safe static status strings."""
    if err is None:
        return None
    if isinstance(err, subprocess.TimeoutExpired):
        return "Probe timed out"
    if isinstance(err, FileNotFoundError):
        return "CLI not installed"
    if isinstance(err, json.JSONDecodeError):
        return "Invalid probe response"

    text = str(err).strip()
    if not text:
        return None
    if text in _SAFE_STATIC_NOTES:
        return text
    if text.startswith("CODEX_HOME points to a profile"):
        return "CODEX_HOME points to a profile; see that profile's card"
    if _SAFE_WSL_ESTIMATE_NOTE_RE.fullmatch(text):
        return text

    api_prefix = "API-based usage · top model:"
    if text.startswith(api_prefix):
        model = sanitize_model_display_name(text[len(api_prefix):])
        if model:
            return f"API-based usage · top model: {model}"
        return "API-based usage (not subscription quota)"

    low = text.lower()

    if "timed out" in low or "timeout" in low:
        return "Probe timed out"
    if "not installed" in low or "not found" in low or "no such file" in low or "winerror 2" in low:
        return "CLI not installed"
    if any(
        tok in low
        for tok in ("401", "403", "unauthorized", "unauthenticated", "login", "sign in", "credential", "token expired", "oauth")
    ):
        return "Authentication required"
    if any(
        tok in low
        for tok in (
            "connection",
            "dns",
            "urlopen",
            "http error",
            "500",
            "502",
            "503",
            "504",
            "ssl",
            "certificate",
            "network",
            "unreachable",
        )
    ):
        return "Network or upstream error"
    if any(tok in low for tok in ("json", "decode", "parse")):
        return "Invalid probe response"
    return "Probe failed (error)"


def _apply_expired_reset(win: dict[str, Any], now_ms: int) -> dict[str, Any]:
    if not win.get("available") or not win.get("resetsAt"):
        return win
    reset_ms = parse_timestamp_ms(win["resetsAt"])
    if reset_ms is not None and reset_ms <= now_ms:
        return {**win, "resetDue": True}
    return win


def _clean_text(value: Any, max_len: int = 160) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s or len(s) > max_len or "\n" in s or "\r" in s:
        return None
    # Never allow anything resembling an API key or JWT token
    low = s.lower()
    if any(tok in low for tok in ("sk-ant-", "sk-proj-", "bearer ", "eyj", "access_token", "refresh_token")):
        return None
    return s


# ---------------------------------------------------------------------------
# Pure response parsers (unit-testable without spawning CLIs)
# ---------------------------------------------------------------------------

def parse_claude_account(account: Any) -> dict[str, Any] | None:
    if not isinstance(account, dict):
        return None
    email = _clean_text(account.get("email"), 200)
    org = _clean_text(account.get("organization") or account.get("orgName"), 160)
    sub = _clean_text(account.get("subscriptionType"), 80)
    provider = _clean_text(account.get("apiProvider"), 60)
    auth_method = _clean_text(account.get("authMethod"), 60)
    if not (email or org or sub):
        return None
    # Avoid redundant org label when org is just "<email>'s Organization"
    if org and email and org.lower().startswith(email.lower()):
        org = None
    return {
        "label": email or org or sub,
        "email": email,
        "org": org,
        "authMode": auth_method or ("claude.ai" if provider == "firstParty" else provider or "subscription"),
        "subscription": sub,
    }


def parse_claude_usage_payload(body: Any, account: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Parse Claude CLI `get_usage` control_response payload."""
    if not isinstance(body, dict):
        return None
    if body.get("rate_limits_available") is False:
        return None
    rl = body.get("rate_limits") if isinstance(body.get("rate_limits"), dict) else body
    if not isinstance(rl, dict):
        return None

    def _read_win(val: Any) -> dict[str, Any] | None:
        if not isinstance(val, dict):
            return None
        util = val.get("utilization_precise")
        if not isinstance(util, (int, float)):
            util = val.get("utilization")
        if not isinstance(util, (int, float)):
            return None
        return open_window(float(util), _iso_or_none(val.get("resets_at") or val.get("resetsAt")))

    five_hour = _read_win(rl.get("five_hour")) or closed_window()
    weekly = _read_win(rl.get("seven_day")) or closed_window()
    extra: list[dict[str, Any]] = []

    for key, val in rl.items():
        if key in ("five_hour", "seven_day", "spend", "extra_usage") or not isinstance(val, dict):
            continue
        w = _read_win(val)
        if not w:
            continue
        label = key.replace("seven_day_", "Weekly · ").replace("five_hour_", "5h · ").replace("_", " ").title()
        extra.append({
            "label": label,
            "usedPercent": w["usedPercent"],
            "remainingPercent": w["remainingPercent"],
            "resetsAt": w["resetsAt"],
        })

    eu = rl.get("extra_usage")
    if isinstance(eu, dict) and eu.get("is_enabled") is True:
        used_c = eu.get("used_credits")
        lim_c = eu.get("monthly_limit")
        if isinstance(used_c, (int, float)) and isinstance(lim_c, (int, float)) and lim_c > 0:
            pct = _clamp_pct((used_c / lim_c) * 100.0)
            extra.insert(0, {
                "label": "Extra Usage",
                "usedPercent": pct,
                "remainingPercent": _clamp_pct(100.0 - pct),
                "resetsAt": None,
                "spend": {
                    "usedMinor": int(used_c),
                    "limitMinor": int(lim_c),
                    "currency": str(eu.get("currency") or "USD").upper(),
                    "exponent": int(eu.get("decimal_places", 2)),
                },
            })

    if not (five_hour["available"] or weekly["available"] or extra):
        return None

    sub = body.get("subscription_type") or (account.get("subscription") if account else None)
    plan = str(sub).strip().replace("Claude ", "").title() if isinstance(sub, str) and sub.strip() else None
    return {
        "plan": plan,
        "account": account,
        "fiveHour": five_hour,
        "weekly": weekly,
        "extra": extra,
        "groups": [],
    }


def parse_codex_account(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, dict):
        return None
    acc = result.get("account") if isinstance(result.get("account"), dict) else result
    if not isinstance(acc, dict):
        return None
    email = _clean_text(acc.get("email"), 200)
    ws = _clean_text(acc.get("workspaceName"), 120)
    acc_type = _clean_text(acc.get("type"), 40)
    plan = _clean_text(acc.get("planType"), 40)
    if not (email or ws or acc_type):
        return None
    label = email or (f"{ws} ({acc_type})" if ws else acc_type)
    return {
        "label": label,
        "email": email,
        "org": ws,
        "authMode": "ChatGPT OAuth" if acc_type == "chatgpt" else (acc_type or "codex"),
        "subscription": plan.title() if plan else None,
    }


def _assign_duration_windows(raw_windows: list[tuple[float, int, str | None]]) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    five_hour = closed_window()
    weekly = closed_window()
    extra: list[dict[str, Any]] = []
    for used, seconds, resets_at in raw_windows:
        w = open_window(used, resets_at, window_duration_sec=seconds)
        if FIVE_HOUR_MIN_S <= seconds <= FIVE_HOUR_MAX_S and not five_hour["available"]:
            five_hour = w
        elif WEEK_MIN_S <= seconds <= WEEK_MAX_S and not weekly["available"]:
            weekly = w
        else:
            if seconds >= 86400:
                lbl = f"{max(1, round(seconds / 86400))}-day"
            elif seconds >= 3600:
                lbl = f"{max(1, round(seconds / 3600))}-hour"
            else:
                lbl = f"{max(1, round(seconds / 60))}-min"
            extra.append({
                "label": lbl,
                "usedPercent": w["usedPercent"],
                "remainingPercent": w["remainingPercent"],
                "resetsAt": w["resetsAt"],
            })
    return five_hour, weekly, extra


def _extract_codex_snapshot(snap: Any) -> list[tuple[float, int, str | None]]:
    if not isinstance(snap, dict):
        return []
    out: list[tuple[float, int, str | None]] = []
    for key in ("primary", "secondary"):
        w = snap.get(key)
        if not isinstance(w, dict):
            continue
        used = w.get("usedPercent") if "usedPercent" in w else w.get("used_percent")
        mins = w.get("windowDurationMins") if "windowDurationMins" in w else w.get("window_minutes")
        resets = w.get("resetsAt") if "resetsAt" in w else w.get("resets_at")
        if isinstance(used, (int, float)) and isinstance(mins, (int, float)) and mins > 0:
            out.append((float(used), int(mins) * 60, _iso_or_none(resets)))
    return out


def parse_codex_usage_payload(body: Any, account: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if not isinstance(body, dict):
        return None
    rl_root = body.get("rateLimits") if isinstance(body.get("rateLimits"), dict) else body
    if not isinstance(rl_root, dict):
        return None

    five_hour, weekly, extra = _assign_duration_windows(_extract_codex_snapshot(rl_root))
    groups: list[dict[str, Any]] = []

    by_id = body.get("rateLimitsByLimitId")
    own_id = str(rl_root.get("limitId") or rl_root.get("limit_id") or "codex")
    if isinstance(by_id, dict):
        for lid, snap in by_id.items():
            if lid == own_id or not isinstance(snap, dict):
                continue
            g5, gw, gex = _assign_duration_windows(_extract_codex_snapshot(snap))
            if g5["available"] or gw["available"] or gex:
                gname = str(snap.get("limitName") or lid).replace("_", " ").title()
                groups.append({"name": gname, "fiveHour": g5, "weekly": gw, "extra": gex})

    if not (five_hour["available"] or weekly["available"] or extra or groups):
        return None

    plan_raw = rl_root.get("planType") or rl_root.get("plan_type")
    plan = str(plan_raw).strip().title() if isinstance(plan_raw, str) and plan_raw.strip() else None
    credits = rl_root.get("credits")
    has_credits = bool(
        isinstance(credits, dict)
        and (credits.get("unlimited") is True or credits.get("hasCredits") is True or credits.get("has_credits") is True)
    )
    return {
        "plan": plan,
        "account": account,
        "fiveHour": five_hour,
        "weekly": weekly,
        "extra": extra,
        "groups": groups,
        "codexCredits": has_credits,
    }


def parse_antigravity_usage_payload(body: Any, account: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if not isinstance(body, dict):
        return None
    cmd = body.get("command") if isinstance(body.get("command"), dict) else {}
    data = cmd.get("data") if isinstance(cmd.get("data"), dict) else body.get("data")
    if not isinstance(data, dict):
        return None
    raw_groups = data.get("groups")
    if not isinstance(raw_groups, list):
        return None

    five_hour = closed_window()
    weekly = closed_window()
    groups: list[dict[str, Any]] = []

    for grp in raw_groups:
        if not isinstance(grp, dict):
            continue
        name = str(grp.get("name") or "Antigravity").strip()
        g5 = closed_window()
        gw = closed_window()
        for bucket in grp.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            left = bucket.get("remaining_fraction")
            win_kind = bucket.get("window")
            if not isinstance(left, (int, float)) or win_kind not in ("5h", "weekly"):
                continue
            w = open_window(100.0 - float(left) * 100.0, _iso_or_none(bucket.get("reset_time")), meter=name)
            if win_kind == "5h":
                g5 = w
                if not five_hour["available"] or (w["usedPercent"] or 0) > (five_hour["usedPercent"] or 0):
                    five_hour = w
            elif win_kind == "weekly":
                gw = w
                if not weekly["available"] or (w["usedPercent"] or 0) > (weekly["usedPercent"] or 0):
                    weekly = w
        if g5["available"] or gw["available"]:
            groups.append({"name": name, "fiveHour": g5, "weekly": gw, "extra": []})

    if not (five_hour["available"] or weekly["available"]):
        return None

    return {
        "plan": "Antigravity",
        "account": account,
        "fiveHour": five_hour,
        "weekly": weekly,
        "extra": [],
        "groups": groups,
    }


def parse_opencode_usage_payload(body: Any, account: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if not isinstance(body, dict):
        return None
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else None
    if usage is None:
        data = body.get("data")
        if isinstance(data, dict) and isinstance(data.get("go"), dict):
            usage = data["go"]
    if not isinstance(usage, dict):
        return None

    def _meter(val: Any) -> dict[str, Any] | None:
        if not isinstance(val, dict):
            return None
        pct = val.get("percent")
        if not isinstance(pct, (int, float)):
            return None
        return open_window(float(pct), _iso_or_none(val.get("resetsAt") or val.get("resets_at")))

    five_hour = _meter(usage.get("rolling")) or closed_window()
    weekly = _meter(usage.get("weekly")) or closed_window()
    monthly = _meter(usage.get("monthly"))
    extra = []
    if monthly:
        extra.append({
            "label": "Monthly",
            "usedPercent": monthly["usedPercent"],
            "remainingPercent": monthly["remainingPercent"],
            "resetsAt": monthly["resetsAt"],
        })

    if not (five_hour["available"] or weekly["available"] or extra):
        return None
    return {"plan": "Go", "account": account, "fiveHour": five_hour, "weekly": weekly, "extra": extra, "groups": []}


def parse_omp_history_payload(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not records:
        return None
    five_hour = closed_window()
    weekly = closed_window()
    extra: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    accounts: list[str] = []

    for rec in records:
        try:
            payload = json.loads(rec["payload_json"])
        except Exception:
            continue
        prov = str(payload.get("provider") or rec.get("provider") or "omp")
        prov_email = _clean_text(payload.get("email"), 200)
        if prov_email and prov_email not in accounts:
            accounts.append(prov_email)

        g5 = closed_window()
        gw = closed_window()
        gex: list[dict[str, Any]] = []
        for lim in payload.get("limits") or []:
            frac = lim.get("used_fraction")
            if not isinstance(frac, (int, float)):
                continue
            used = float(frac) * 100.0 if frac <= 1.0 else float(frac)
            resets = _iso_or_none(lim.get("resets_at"))
            wlbl = str(lim.get("window_label") or lim.get("label") or lim.get("limit_id") or "").lower()
            w = open_window(used, resets, meter=prov)
            if "5h" in wlbl or "5-hour" in wlbl or "daily" in wlbl:
                if not g5["available"] or (w["usedPercent"] or 0) > (g5["usedPercent"] or 0):
                    g5 = w
                if not five_hour["available"] or (w["usedPercent"] or 0) > (five_hour["usedPercent"] or 0):
                    five_hour = w
            elif "week" in wlbl or "7 day" in wlbl:
                if not gw["available"] or (w["usedPercent"] or 0) > (gw["usedPercent"] or 0):
                    gw = w
                if not weekly["available"] or (w["usedPercent"] or 0) > (weekly["usedPercent"] or 0):
                    weekly = w
            else:
                lbl = str(lim.get("label") or lim.get("window_label") or "Window")
                entry = {
                    "label": lbl,
                    "usedPercent": w["usedPercent"],
                    "remainingPercent": w["remainingPercent"],
                    "resetsAt": resets,
                }
                gex.append(entry)
                extra.append({**entry, "label": f"{prov} · {lbl}"})
        if g5["available"] or gw["available"] or gex:
            groups.append({
                "name": prov,
                "account": prov_email,
                "fiveHour": g5,
                "weekly": gw,
                "extra": gex,
            })

    if not (five_hour["available"] or weekly["available"] or extra):
        return None

    acc_obj = {
        "label": ", ".join(accounts[:2]) if accounts else "Multi-provider",
        "email": accounts[0] if accounts else None,
        "emails": accounts,
        "authMode": "OMP multi-provider",
    }
    return {
        "plan": "OMP Cache",
        "account": acc_obj,
        "fiveHour": five_hour,
        "weekly": weekly,
        "extra": extra,
        "groups": groups,
    }


# ---------------------------------------------------------------------------
# Fast local non-secret account identity helpers (0ms file/DB metadata reads)
# ---------------------------------------------------------------------------

def _read_local_json(path: Path, profile_home: Path | None) -> dict[str, Any] | None:
    """Read a JSON object safely; for isolated profiles refuse symlinks or escaping paths."""
    try:
        if profile_home is None:
            raw = path.read_text(encoding="utf-8", errors="ignore")
        else:
            with open_profile_file(path, profile_home) as fh:
                raw = fh.read()
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _has_local_file(path: Path, profile_home: Path | None) -> bool:
    """Check whether a regular file exists safely inside `profile_home` when isolated."""
    try:
        if profile_home is None:
            return path.is_file()
        with open_profile_file(path, profile_home):
            return True
    except Exception:
        return False


_EMAIL_RE = re.compile(
    r"(?=[^@]{1,64}@)[a-zA-Z0-9_%+-]+(?:\.[a-zA-Z0-9_%+-]+)*"
    r"@(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}"
)


def _clean_email(val: Any) -> str | None:
    email = _clean_text(val, 200)
    if not email or not _EMAIL_RE.fullmatch(email):
        return None
    return email


def _antigravity_app_storage_paths(base_home: Path, *, isolated: bool) -> list[Path]:
    """Candidate Antigravity desktop `app_storage.json` locations under `base_home`."""
    paths: list[Path] = []
    if not isolated:
        for env_key in ("APPDATA", "XDG_CONFIG_HOME"):
            env_val = os.environ.get(env_key)
            if not env_val:
                continue
            try:
                resolved = Path(env_val).resolve()
                if resolved.is_relative_to(base_home.resolve()):
                    paths.append(resolved / "Antigravity" / "app_storage.json")
            except (OSError, RuntimeError, ValueError):
                pass
    paths.extend(
        [
            base_home / "AppData" / "Roaming" / "Antigravity" / "app_storage.json",
            base_home / "Library" / "Application Support" / "Antigravity" / "app_storage.json",
            base_home / ".config" / "Antigravity" / "app_storage.json",
        ]
    )
    seen: set[str] = set()
    unique: list[Path] = []
    for p in paths:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


_AGY_LOG_READ_LIMIT = 256 * 1024
_AGY_LOG_MAX_FILES = 3
_AGY_LOG_SCAN_LIMIT = 4096
_AGY_LOG_EMAIL_RE = re.compile(
    r"(?:OAuth: authenticated successfully as[ \t]+|applyAuthResult: email=)([^\s,]+)"
)
_AGY_STATUS_EMAIL_RE = re.compile(r"^[ \t]*signed in as:[ \t]*(.*?)[ \t\r]*$", re.IGNORECASE | re.MULTILINE)
_AGY_STATUS_UNREGISTERED_RE = re.compile(
    r"^[ \t]*daemon status:[ \t]*not registered\b", re.IGNORECASE | re.MULTILINE
)


def _google_account(email: str) -> dict[str, Any]:
    return {"label": email, "email": email, "org": None, "authMode": "Google Account"}


def _read_log_ends(path: Path, profile_home: Path | None) -> str:
    """Read at most `_AGY_LOG_READ_LIMIT` bytes of a log: all of it, or its head and tail."""
    opened = path.open("rb") if profile_home is None else open_profile_file(path, profile_home)
    with opened as handle:
        fh = handle if profile_home is None else handle.buffer
        size = os.fstat(fh.fileno()).st_size
        if size <= _AGY_LOG_READ_LIMIT:
            raw = fh.read(_AGY_LOG_READ_LIMIT)
        else:
            half = _AGY_LOG_READ_LIMIT // 2
            head = fh.read(half)
            fh.seek(size - half)
            tail = fh.read(half)
            # Drop the lines cut by the bounds, so a truncated address is never matched
            raw = head[: head.rfind(b"\n") + 1] + tail[tail.find(b"\n") + 1 :]
    return raw.decode("utf-8", errors="replace")


def _read_agy_log_email(base_home: Path, profile_home: Path | None) -> str | None:
    """Last signed-in email named by the newest `agy` CLI logs (never follows the `cli.log` symlink)."""
    log_dir = base_home / ".gemini" / "antigravity-cli" / "log"
    if profile_home is not None and is_contained_checked(log_dir, profile_home) != "inside":
        return None
    def candidates(entries: Any) -> Any:
        for entry in islice(entries, _AGY_LOG_SCAN_LIMIT):
            if not (entry.name.startswith("cli-") and entry.name.endswith(".log")):
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    yield entry.stat(follow_symlinks=False).st_mtime, entry.name, Path(entry.path)
            except OSError:
                continue

    try:
        with os.scandir(log_dir) as entries:
            logs = heapq.nlargest(_AGY_LOG_MAX_FILES, candidates(entries))
    except OSError:
        return None
    for _, _, path in logs:
        try:
            text = _read_log_ends(path, profile_home)
        except OSError:
            continue
        for raw in reversed(_AGY_LOG_EMAIL_RE.findall(text)):
            email = _clean_email(raw)
            if email:
                return email
    return None


def parse_agy_remote_control_status(text: str) -> dict[str, Any] | None:
    """Account named by the `Signed in as: <email>` line of `agy remote-control status`."""
    match = _AGY_STATUS_EMAIL_RE.search(text or "")
    email = _clean_email(match.group(1)) if match else None
    return _google_account(email) if email else None


def classify_agy_remote_control_status(text: str) -> tuple[bool, dict[str, Any] | None]:
    """Classify `agy remote-control status` stdout as `(answered, account)`.

    Returns `(True, account)` when a valid `Signed in as:` email is present,
    `(True, None)` when the status output authoritatively omits `Signed in as:`
    (e.g. Linux `Daemon status: inactive` while signed out), and `(False, None)` when
    stdout is empty, has a malformed `Signed in as:` line, or reports
    `Daemon status: not registered` (which Windows `agy.exe` emits even while signed in).
    """
    body = text or ""
    account = parse_agy_remote_control_status(body)
    if account is not None:
        return True, account
    if not body.strip() or _AGY_STATUS_EMAIL_RE.search(body) or _AGY_STATUS_UNREGISTERED_RE.search(body):
        return False, None
    return True, None


def read_antigravity_account_in_home(base_home: Path, *, isolated: bool = False) -> dict[str, Any] | None:
    """The signed-in account named by Antigravity metadata under `base_home`, else None.

    `isolated` refuses symlinks, hard links and anything resolving outside `base_home`.
    """
    return _read_antigravity_sourced_account(base_home, isolated=isolated)[0]


def _read_antigravity_sourced_account(base_home: Path, *, isolated: bool) -> tuple[dict[str, Any] | None, str]:
    """`(account, source)`: "native_meta" is the active session, "log" only the last sign-in seen."""
    profile_home = base_home if isolated else None
    gemini_dir = base_home / ".gemini"
    unified_active = _has_local_file(gemini_dir / "antigravity-unified-session", profile_home)

    cli_unified = gemini_dir / "antigravity-cli" / "antigravity-oauth-token-unified"
    cli_legacy = gemini_dir / "antigravity-cli" / "antigravity-oauth-token"
    standalone_unified = gemini_dir / "jetski-standalone-oauth-token-unified"
    app_storages = _antigravity_app_storage_paths(base_home, isolated=isolated)

    if unified_active:
        candidates = [
            (cli_unified, "id_token_email"),
            (standalone_unified, "id_token_email"),
            *((p, "agy.onboarding.lastLoginUsername") for p in app_storages),
            (cli_legacy, "id_token_email"),
        ]
    else:
        candidates = [
            (cli_unified, "id_token_email"),
            (cli_legacy, "id_token_email"),
            *((p, "agy.onboarding.lastLoginUsername") for p in app_storages),
            (standalone_unified, "id_token_email"),
        ]

    for path, field in candidates:
        data = _read_local_json(path, profile_home)
        if not data:
            continue
        email = _clean_email(data.get(field))
        if email:
            return _google_account(email), "native_meta"

    email = _read_agy_log_email(base_home, profile_home)
    return (_google_account(email) if email else None), "log"


def read_antigravity_local_account(
    home_dir: Path | None = None,
    profile_name: str | None = None,
    profile_labels: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Read active Antigravity Google account email from native Antigravity metadata (zero secrets).

    Never reads `~/.gemini/google_accounts.json` (which belongs to Gemini CLI, not Antigravity).
    Sources checked (never touching OAuth `token` values):
      - `<home>/.gemini/antigravity-cli/antigravity-oauth-token-unified` (`id_token_email`)
      - `<home>/.gemini/antigravity-cli/antigravity-oauth-token` (`id_token_email`)
      - `<home>/.gemini/jetski-standalone-oauth-token-unified` (`id_token_email`)
      - Antigravity desktop `app_storage.json` (`agy.onboarding.lastLoginUsername`)
    Only when none of those names an email, the newest `antigravity-cli/log/cli-*.log` files are
    checked for `agy`'s own sign-in lines.
    When `<home>/.gemini/antigravity-unified-session` is present, unified sources take precedence
    over the legacy CLI token file; otherwise CLI token files take precedence over remote-app
    standalone tokens. Isolated profiles always get an identity: the configured label, else
    `Profile <name>`.
    """
    account = read_antigravity_account_in_home(home_dir or Path.home(), isolated=home_dir is not None)
    if account:
        return account

    if not profile_name:
        return None
    labels = {k.lower(): v for k, v in (profile_labels or {}).items()}
    label = _clean_text(labels.get(profile_name.lower()))
    return {"label": label or f"Profile {profile_name}", "email": None, "org": None, "authMode": "Isolated Profile"}


def read_opencode_local_account(active_providers: list[str]) -> dict[str, Any]:
    """Read non-secret email from opencode.db `account`/`control_account` if signed in, else API/BYOK provider summary."""
    db_path = opencode_db_path()
    email: str | None = None
    if db_path.exists():
        try:
            con = sqlite3.connect(sqlite_ro_uri(db_path), uri=True, timeout=2.0)
            for sql in (
                "SELECT email FROM control_account WHERE active = 1 AND email IS NOT NULL LIMIT 1",
                "SELECT email FROM account WHERE email IS NOT NULL LIMIT 1",
            ):
                try:
                    row = con.execute(sql).fetchone()
                    if row and row[0]:
                        email = _clean_text(str(row[0]), 200)
                        if email:
                            break
                except sqlite3.Error:
                    continue
            con.close()
        except sqlite3.Error:
            pass

    if email:
        return {"label": email, "email": email, "org": None, "authMode": "OpenCode Account", "providers": active_providers}
    prov_label = ", ".join(active_providers[:3]) if active_providers else "API / BYOK"
    return {
        "label": f"API / BYOK ({prov_label})" if active_providers else "API / BYOK",
        "email": None,
        "org": None,
        "authMode": "API-based",
        "providers": active_providers,
    }


# ---------------------------------------------------------------------------
# Cross-OS CLI binary discovery & safe subprocess runners
# ---------------------------------------------------------------------------

def find_cli_binary(agent: str, cfg: OpenBillConfig) -> str | None:
    custom = cfg.cli_paths.get(agent)
    if is_profile_agent(agent):
        # Profile keys are lowercased; accept the directory's own casing in cli_paths too
        custom = custom or next((v for k, v in cfg.cli_paths.items() if k.lower() == agent), None)
    if custom and Path(custom).exists():
        return custom
    if is_agy_profile_agent(agent):
        return find_cli_binary("agy", cfg)
    if is_codex_profile_agent(agent):
        return find_cli_binary("codex", cfg)

    is_win = platform.system().lower() == "windows"
    home = Path.home()
    candidates: list[str] = []

    if agent == "claude":
        for name in ("claude.exe", "claude") if is_win else ("claude",):
            found = shutil.which(name)
            if found:
                return found
        candidates = [str(home / ".local" / "bin" / ("claude.exe" if is_win else "claude"))]
    elif agent == "codex":
        for name in ("codex.cmd", "codex.exe", "codex") if is_win else ("codex",):
            found = shutil.which(name)
            if found:
                return found
        if is_win:
            candidates = [str(Path(os.environ.get("APPDATA", "")) / "npm" / "codex.cmd")]
    elif agent == "agy":
        for name in ("agy.exe", "agy") if is_win else ("agy",):
            found = shutil.which(name)
            if found:
                return found
        candidates = [
            str(home / ".gemini" / "bin" / ("agy.exe" if is_win else "agy")),
            str(home / ".local" / "bin" / ("agy.exe" if is_win else "agy")),
        ]
    elif agent == "opencode":
        for name in ("opencode.cmd", "opencode.exe", "opencode") if is_win else ("opencode",):
            found = shutil.which(name)
            if found:
                return found
        if is_win:
            candidates = [str(Path(os.environ.get("APPDATA", "")) / "npm" / "opencode.cmd")]
        else:
            candidates = [str(home / ".opencode" / "bin" / "opencode")]

    for cand in candidates:
        if cand and Path(cand).exists():
            return cand
    return None


def _creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if platform.system().lower() == "windows" else 0


def _kill_proc(proc: subprocess.Popen[str]) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=1.5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        if platform.system().lower() == "windows" and proc.pid:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    creationflags=_creationflags(),
                )
            except Exception:
                pass


def _run_agy_usage(
    cli: str,
    timeout: float,
    env_factory: Callable[[], dict[str, str] | None] | None = None,
) -> Any:
    """Run `agy usage --json` with stdin=DEVNULL (prevents hanging when launched from interactive shells)."""
    with AGY_PROBE_LOCK:
        env = None  # primary probe inherits the parent environment
        if env_factory is not None:
            # Built after the wait: a queued profile may be gone or altered by now
            env = env_factory()
            if env is None:
                return None
        res = subprocess.run(
            [cli, "usage", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            creationflags=_creationflags(),
        )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    return json.loads(res.stdout)


def _probe_agy_remote_control_account(
    cli: str,
    *,
    timeout: float = 8.0,
    env_factory: Callable[[], dict[str, str] | None] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Ask `agy remote-control status` who is signed in.

    Returns `(answered, account)`: `(True, None)` means `agy` ran fine and names nobody;
    `(False, None)` means unknown (failure, timeout or an unreadable address).
    """
    try:
        with AGY_PROBE_LOCK:
            env = None
            if env_factory is not None:
                env = env_factory()
                if env is None:
                    return False, None
            res = subprocess.run(
                [cli, "remote-control", "status"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=timeout,
                creationflags=_creationflags(),
            )
        if res.returncode != 0:
            return False, None
        return classify_agy_remote_control_status(res.stdout)
    except Exception:
        return False, None


def probe_agy_cli(cli: str, timeout: float = 20.0) -> dict[str, Any] | None:
    body = _run_agy_usage(cli, timeout)
    if body is None:
        return None
    account, source = _read_antigravity_sourced_account(Path.home(), isolated=False)
    cleared = False
    if account is None or source == "log":
        answered, named = _probe_agy_remote_control_account(cli)
        if answered:
            account, cleared = named, named is None
    data = parse_antigravity_usage_payload(body, account=account)
    # Internal flag: stops the card from reloading the signed-out log email
    return {**data, "_accountCleared": True} if data is not None and cleared else data


def _is_primary_agy_path(part: str, real_gemini: Path) -> bool:
    """True when a PATH entry points into the primary `~/.gemini`, directly or through an alias."""
    forms = [Path(os.path.abspath(part))]
    try:
        forms.append(Path(part).resolve())
    except (OSError, RuntimeError):
        pass
    roots = [real_gemini]
    try:
        roots.append(real_gemini.resolve())
    except (OSError, RuntimeError):
        pass
    return any(
        "/.gemini/antigravity" in form.as_posix().lower() or any(form.is_relative_to(r) for r in roots)
        for form in forms
    )


def agy_profile_is_isolated(profile_home: Path) -> bool:
    """True when the profile still exists and nothing `agy` would use resolves outside it."""
    if not _resolves_inside(profile_home, profile_home.parent):
        return False
    if not any((profile_home / ".gemini" / sub).is_dir() for sub in ("antigravity-cli", "antigravity")):
        return False
    return all(is_contained(profile_home / rel, profile_home) for rel in _PROFILE_ISOLATED_DIRS)


def build_agy_profile_env(profile_home: Path) -> dict[str, str]:
    """Environment that pins `agy` to one profile without inheriting the parent's Antigravity session."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("ANTIGRAVITY_", "AGY_"))}
    real_gemini = Path.home() / ".gemini"
    env["PATH"] = os.pathsep.join(
        part
        for part in env.get("PATH", os.defpath).split(os.pathsep)
        if part and not _is_primary_agy_path(part, real_gemini)
    )
    for key in ("XDG_RUNTIME_DIR", "XDG_CONFIG_DIRS", "XDG_DATA_DIRS"):
        env.pop(key, None)
    home = str(profile_home)
    env["HOME"] = home
    env["XDG_CONFIG_HOME"] = str(profile_home / ".config")
    env["XDG_CACHE_HOME"] = str(profile_home / ".cache")
    env["XDG_DATA_HOME"] = str(profile_home / ".local" / "share")
    env["XDG_STATE_HOME"] = str(profile_home / ".local" / "state")
    if platform.system().lower() == "windows":
        env["USERPROFILE"] = home
    return env


def _profile_identity(profile_name: str, profile_home: Path) -> tuple[str, list[str]] | None:
    """`(canonical path, stamp)` while the profile is still discovered and isolated, else None."""
    if dict(discover_agy_profiles_in(profile_home.parent)).get(profile_name) != profile_home:
        return None
    if not agy_profile_is_isolated(profile_home):
        return None
    try:
        return str(profile_home.resolve()), _profile_stamp(profile_home, profile_name)
    except (OSError, RuntimeError):
        return None


def probe_agy_profile_cli(
    cli: str,
    *,
    profile_name: str,
    profile_home: Path,
    profile_labels: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> dict[str, Any] | None:
    queued = _profile_identity(profile_name, profile_home)
    if queued is None:
        return None

    account: dict[str, Any] | None = None
    from_native_meta = False

    def env_if_unchanged_for_status() -> dict[str, str] | None:
        env = build_agy_profile_env(profile_home)
        # Also keeps `agy` from recreating a deleted profile
        return env if _profile_identity(profile_name, profile_home) == queued else None

    def env_if_unchanged() -> dict[str, str] | None:
        nonlocal account, from_native_meta
        # Read before launch: a sign-in during the probe must not relabel this reading
        found, source = _read_antigravity_sourced_account(profile_home, isolated=True)
        from_native_meta = found is not None and source == "native_meta"
        account = found or read_antigravity_local_account(profile_home, profile_name, profile_labels)
        return env_if_unchanged_for_status()

    body = _run_agy_usage(cli, timeout, env_factory=env_if_unchanged)
    if body is None:
        return None
    # Neither disk nor a separate `status` command can prove whose quota `usage` reported
    source = "filesystem"
    cleared = False
    if not from_native_meta:
        answered, named = _probe_agy_remote_control_account(cli, env_factory=env_if_unchanged_for_status)
        if named:
            account, source = named, "status_cli"
        elif answered and (account or {}).get("email"):
            # Signed out: drop the stale log email, keep the configured label
            labels = {k.lower(): v for k, v in (profile_labels or {}).items()}
            label = _clean_text(labels.get(profile_name.lower())) or f"Profile {profile_name}"
            account = {"label": label, "email": None, "org": None, "authMode": "Isolated Profile"}
            cleared = True
    data = parse_antigravity_usage_payload(body, account=account)
    if data is None:
        return None
    if cleared:
        data["_accountCleared"] = True
    return {**data, "_identitySource": source}


def _run_codex_app_server(cli: str, timeout: float, env: dict[str, str] | None) -> dict[str, Any] | None:
    """Ask one `codex app-server` process for BOTH `account/rateLimits/read` and `account/read`.

    The caller holds `CODEX_PROBE_LOCK`.
    """
    proc = subprocess.Popen(
        [cli, "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=_creationflags(),
    )
    # `readline` ignores the deadline; a hung server must not hold the shared lock forever
    watchdog = threading.Timer(timeout + 1.0, proc.kill)
    watchdog.daemon = True
    watchdog.start()
    try:
        assert proc.stdin and proc.stdout
        proc.stdin.write(json.dumps({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "openbill", "version": "0.1"}}}) + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + timeout
        inited = False
        rl_result: Any = None
        acc_result: Any = None
        got_rl = False
        got_acc = False

        while time.monotonic() < deadline and not (got_rl and got_acc):
            line = proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if not inited and msg.get("id") == 1:
                if msg.get("error") or not msg.get("result"):
                    return None
                inited = True
                proc.stdin.write(json.dumps({"method": "initialized", "params": {}}) + "\n")
                proc.stdin.write(json.dumps({"id": 2, "method": "account/rateLimits/read"}) + "\n")
                proc.stdin.write(json.dumps({"id": 3, "method": "account/read", "params": {"refreshToken": False}}) + "\n")
                proc.stdin.flush()
            elif inited and msg.get("id") == 2:
                got_rl = True
                if not msg.get("error"):
                    rl_result = msg.get("result")
            elif inited and msg.get("id") == 3:
                got_acc = True
                if not msg.get("error"):
                    acc_result = msg.get("result")

        if rl_result is None:
            return None
        return parse_codex_usage_payload(rl_result, account=parse_codex_account(acc_result))
    finally:
        watchdog.cancel()
        _kill_proc(proc)


def probe_codex_cli(cli: str, timeout: float = 12.0) -> dict[str, Any] | None:
    with CODEX_PROBE_LOCK:
        return _run_codex_app_server(cli, timeout, None)  # primary inherits the parent environment


def codex_profile_is_isolated(profile_home: Path) -> bool:
    """True when the profile still exists and nothing Codex would use resolves outside it."""
    if not _resolves_inside(profile_home, profile_home.parent):
        return False
    try:
        with os.scandir(profile_home) as it:
            state = [d.name for d in it if d.name.startswith("state_") and ".sqlite" in d.name]
    except OSError:
        return False
    return all(is_contained(profile_home / rel, profile_home) for rel in (*_CODEX_PROFILE_ISOLATED_PATHS, *state))


def build_codex_profile_env(profile_home: Path) -> dict[str, str]:
    """Environment that pins Codex to one profile without inheriting any Codex/OpenAI session or key."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CODEX_", "OPENAI_"))}
    env["CODEX_HOME"] = str(profile_home)
    return env


def _codex_auth_stat(profile_home: Path) -> os.stat_result | None:
    """`lstat` of a contained, regular `auth.json`; the file itself is never opened.

    None means confirmed absent or unusable; OSError means its state is unknown.
    """
    path = profile_home / "auth.json"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    contained = is_contained_checked(path, profile_home)
    if contained == "error":
        raise OSError(f"cannot check containment: {path}")
    return st if contained == "inside" else None


def _codex_profile_stamp(profile_home: Path) -> list[str]:
    """`[directory identity, auth.json metadata]` of one incarnation and sign-in of a profile."""
    dirs = codex_dir_stamp(profile_home)
    auth = _codex_auth_stat(profile_home)
    return [
        dirs,
        f"{auth.st_dev}:{auth.st_ino}:{auth.st_mtime_ns}:{auth.st_size}" if auth else "",
    ]


def _codex_profile_identity(profile_name: str, profile_home: Path) -> tuple[str, list[str]] | None:
    """`(canonical path, stamp)` while the profile is still discovered and isolated, else None."""
    if dict(discover_codex_profiles_in(profile_home.parent)).get(profile_name) != profile_home:
        return None
    if not codex_profile_is_isolated(profile_home):
        return None
    try:
        return str(profile_home.resolve()), _codex_profile_stamp(profile_home)
    except (OSError, RuntimeError):
        return None


def probe_codex_profile_cli(
    cli: str,
    *,
    profile_name: str,
    profile_home: Path,
    timeout: float = 12.0,
) -> dict[str, Any] | None:
    queued = _codex_profile_identity(profile_name, profile_home)
    if queued is None:
        return None
    with CODEX_PROBE_LOCK:
        # Built and re-verified after the wait: a queued profile may be gone or altered by now
        env = build_codex_profile_env(profile_home)
        if _codex_profile_identity(profile_name, profile_home) != queued:
            return None
        return _run_codex_app_server(cli, timeout, env)


def probe_claude_cli(cli: str, timeout: float = 18.0) -> dict[str, Any] | None:
    """Ask Claude CLI for BOTH `initialize` (account identity) and `get_usage` (5h & 7d quotas)."""
    env = os.environ.copy()
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    proc = subprocess.Popen(
        [cli, "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--permission-mode", "plan"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=_creationflags(),
    )
    try:
        assert proc.stdin and proc.stdout
        proc.stdin.write(json.dumps({"type": "control_request", "request_id": "init1", "request": {"subtype": "initialize"}}) + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + timeout
        sent_usage = False
        account: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if msg.get("type") != "control_response":
                continue
            resp = msg.get("response") if isinstance(msg.get("response"), dict) else {}
            rid = resp.get("request_id")
            if rid == "init1" and not sent_usage:
                init_body = resp.get("response") if isinstance(resp.get("response"), dict) else {}
                account = parse_claude_account(init_body.get("account"))
                sent_usage = True
                proc.stdin.write(
                    json.dumps({"type": "control_request", "request_id": "u1", "request": {"subtype": "get_usage", "skip_behaviors": True}}) + "\n"
                )
                proc.stdin.flush()
            elif rid == "u1":
                if resp.get("subtype") != "success":
                    return None
                return parse_claude_usage_payload(resp.get("response"), account=account)
        return None
    finally:
        _kill_proc(proc)


def probe_opencode_cli(cli: str, timeout: float = 12.0) -> dict[str, Any] | None:
    env = os.environ.copy()
    env["OPENCODE_DISABLE_MODELS_FETCH"] = "1"
    res = subprocess.run(
        [cli, "api", "--standalone", "GET", "/api/experimental/usage/limits"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
        creationflags=_creationflags(),
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        return parse_opencode_usage_payload(json.loads(res.stdout))
    except Exception:
        return None


def _profile_stamp(profile_home: Path, profile_name: str) -> list[str]:
    """`[directory identity, signed-in email]` of one incarnation of a profile."""
    dirs: list[str] = []
    for path in (profile_home, profile_home / ".gemini"):
        st = path.stat()
        dirs.append(f"{st.st_dev}:{st.st_ino}:{getattr(st, 'st_birthtime', '')}")
    account = read_antigravity_local_account(profile_home, profile_name) or {}
    return ["|".join(dirs), account.get("email") or ""]


def _close_pins(pins: dict[str, list[int]]) -> None:
    while pins:
        for fd in pins.popitem()[1]:
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Quota Manager (Persistent SQLite Cache + Non-blocking Per-Agent Refresh)
# ---------------------------------------------------------------------------

AGENT_BILLING_KIND = {
    "claude": "subscription",
    "codex": "subscription",
    "agy": "subscription",
    "opencode": "api",
    "ohmypi": "api",
}


class QuotaManager:
    """Manages persistent last-known-good live CLI quotas and fast non-blocking progressive refresh."""

    def __init__(self, store: UsageStore, cfg: OpenBillConfig) -> None:
        self.store = store
        self.cfg = cfg
        self._lock = threading.RLock()
        self._closed = False
        self._cached_live: dict[str, dict[str, Any]] = {}
        self._agent_refreshing: set[str] = set()
        self._agent_last_attempt: dict[str, float] = {}
        self._agent_last_error: dict[str, str | None] = {}
        self._profile_stamps: dict[str, list[str]] = {}
        self._profile_pins: dict[str, list[int]] = {}
        self._unreadable_profiles: dict[str, Path] = {}
        # Holds the dict, not `self`: a manager dropped without `close()` still releases its FDs
        weakref.finalize(self, _close_pins, self._profile_pins)
        self._load_persisted_cache()

    def close(self) -> None:
        """Release the pinned profile directory FDs (idempotent); later probe results are dropped."""
        with self._lock:
            self._closed = True
            _close_pins(self._profile_pins)

    def _load_persisted_cache(self) -> None:
        """Hydrate last-known-good live quotas from SQLite so page loads are instant (<10ms)."""
        rows = self.store.get_quota_cache()
        with self._lock:
            for ag, r in rows.items():
                try:
                    data = json.loads(r["payload_json"])
                except Exception:
                    continue
                if isinstance(data, dict):
                    self._cached_live[ag] = {
                        "status": r["status"],
                        "data": sanitize_nonfinite(data),
                        "fetched_ms": int(r["fetched_ms"]),
                        "error": r.get("error_text"),
                    }

    def clear_cache(self) -> None:
        with self._lock:
            self._cached_live.clear()
            self._agent_last_attempt.clear()
            self._agent_last_error.clear()

    def _primary_codex_is_profile(self) -> bool:
        """True when `CODEX_HOME` points at a discovered profile, which only its own probe may touch."""
        profiles = discover_codex_profiles(self.cfg)
        if not profiles:
            return False
        try:
            primary = codex_home_dir().resolve()
            return any(home.resolve() == primary for _, home in profiles)
        except (OSError, RuntimeError):
            return True  # cannot tell: never launch unsanitized

    def _live_targets(self) -> list[tuple[str, Any]]:
        targets: list[tuple[str, Any]] = [
            ("claude", probe_claude_cli),
            ("agy", probe_agy_cli),
        ]
        if not self._primary_codex_is_profile():
            targets.insert(0, ("codex", probe_codex_cli))
        for name, home in discover_codex_profiles(self.cfg):
            probe = partial(probe_codex_profile_cli, profile_name=name, profile_home=home)
            targets.append((codex_profile_agent_id(name), probe))
        for name, home in discover_agy_profiles(self.cfg):
            probe = partial(
                probe_agy_profile_cli,
                profile_name=name,
                profile_home=home,
                profile_labels=self.cfg.agy_profile_labels,
            )
            targets.append((agy_profile_agent_id(name), probe))
        if self.cfg.opencode_go_probe:
            targets.append(("opencode", probe_opencode_cli))
        return targets

    def _probe_single_agent(self, agent: str, fn: Any) -> None:
        cli = find_cli_binary(agent, self.cfg)
        now_ms = int(time.time() * 1000)
        try:
            if agent == "codex" and self._primary_codex_is_profile():
                return
            if not cli:
                with self._lock:
                    self._agent_last_error[agent] = f"{agent} CLI not installed on this node"
                return
            is_profile = is_profile_agent(agent)
            before = self._reconcile_profiles().get(agent) if is_profile else None
            if is_profile and before is None:
                return
            data = fn(cli)
            after = None
            if is_profile:
                after = self._reconcile_profiles().get(agent)
                if after is None:
                    return  # removed meanwhile; reconcile already forgot it
                (old_dirs, old_id), (new_dirs, new_id) = before[1], after[1]
                account = data.get("account") if isinstance(data, dict) else None
                # Unmarked readings name their account in the quota command's own output
                source = data.get("_identitySource") if isinstance(data, dict) else None
                from_quota_cli = source in (None, "quota_cli")
                if is_codex_profile_agent(agent):
                    # The CLI may have read the previous account before `auth.json` changed, so no email
                    # proves anything: the next cycle reads cleanly under the new stamp.
                    proven = False
                else:
                    # Across a sign-in change, only a reading where the quota command names the new email is trusted
                    proven = (
                        from_quota_cli
                        and bool(new_id)
                        and isinstance(account, dict)
                        and account.get("email") == new_id
                    )
                if old_dirs != new_dirs or (old_id != new_id and not proven):
                    return  # replaced or re-logged in mid-probe: this reading is someone else's
            if data is not None:
                if after is not None:
                    data = {**data, "_profileStamp": after[1]}
                    data.pop("_identitySource", None)
                entry = {"status": "ok", "data": data, "fetched_ms": now_ms, "error": None}
                with self._lock:
                    if self._closed:
                        return
                    if after is not None and self._profile_stamps.get(agent) != after[1]:
                        return  # replaced concurrently, after the check above
                    self._cached_live[agent] = entry
                    self._agent_last_error[agent] = None
                    self.store.upsert_quota_cache(agent, "ok", json.dumps(data), now_ms, None)
            else:
                error = "CLI returned no active subscription quota"
                isolated = codex_profile_is_isolated if is_codex_profile_agent(agent) else agy_profile_is_isolated
                if after is not None and not isolated(after[0]):
                    error = "Probe skipped: profile directories resolve outside the profile"
                with self._lock:
                    if self._closed:
                        return
                    if after is not None and self._profile_stamps.get(agent) != after[1]:
                        return
                    # Preserve last-known-good data if we had one; only mark no_plan if never had live quota
                    if agent not in self._cached_live:
                        self._cached_live[agent] = {"status": "no_plan", "data": None, "fetched_ms": now_ms, "error": None}
                    self._agent_last_error[agent] = error
        except subprocess.TimeoutExpired as exc:
            with self._lock:
                self._agent_last_error[agent] = sanitize_probe_error(exc)
        except Exception as exc:
            with self._lock:
                self._agent_last_error[agent] = sanitize_probe_error(exc)
        finally:
            with self._lock:
                self._agent_refreshing.discard(agent)

    def start_background_refresh(self, force: bool = False) -> list[str]:
        """Kick off per-agent parallel probes without blocking the caller; returns list of agents refreshing."""
        now = time.time()
        to_start: list[tuple[str, Any]] = []
        self._reconcile_profiles()
        targets = self._live_targets()
        with self._lock:
            if self._closed:
                return []
            for agent, fn in targets:
                if agent in self._agent_refreshing:
                    continue
                prev = self._cached_live.get(agent)
                last_at = (prev["fetched_ms"] / 1000.0) if (prev and prev.get("fetched_ms")) else 0.0
                last_try = self._agent_last_attempt.get(agent, 0.0)
                min_wait = self.cfg.live_probe_manual_cooldown_sec if force else self.cfg.live_probe_ttl_sec
                if force:
                    # Respect manual cooldown only against active retry spam when a recent valid reading exists
                    if (now - last_try) < 5.0:
                        continue
                else:
                    if (now - max(last_at, last_try)) < min_wait:
                        continue
                self._agent_refreshing.add(agent)
                self._agent_last_attempt[agent] = now
                to_start.append((agent, fn))
            active = sorted(self._agent_refreshing)

        for agent, fn in to_start:
            threading.Thread(target=self._probe_single_agent, args=(agent, fn), daemon=True).start()
        return active

    def _run_sync_probes(self) -> None:
        targets = self._live_targets()
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            futs = [pool.submit(self._probe_single_agent, ag, fn) for ag, fn in targets]
            for fut in as_completed(futs):
                fut.result()

    def _pin_profile(self, agent: str, profile_home: Path | None) -> None:
        """Hold the profile dirs open so a re-created profile can never reuse their inodes.

        Windows needs no pin: NTFS file IDs carry a sequence number.
        """
        old = self._profile_pins.pop(agent, [])
        if profile_home is not None and os.name != "nt":
            fds: list[int] = []
            paths = (profile_home,) if is_codex_profile_agent(agent) else (profile_home, profile_home / ".gemini")
            for path in paths:
                try:
                    fds.append(os.open(path, os.O_RDONLY))
                except OSError:
                    pass
            self._profile_pins[agent] = fds
        for fd in old:
            os.close(fd)

    def _reconcile_profiles(self) -> dict[str, tuple[Path, list[str]]]:
        """Forget readings of removed or replaced profiles; return `{agent: (home, stamp)}`.

        A family whose discovery is incomplete never has a missing profile treated as removed.
        """
        with self._lock:
            if self._closed:
                return {}
            found: dict[str, tuple[Path, list[str]]] = {}
            # Discovered but not stampable right now: nothing known about them is dropped
            unreadable: dict[str, Path] = {}
            codex_profiles, codex_complete = discover_codex_profiles_checked(self.cfg)
            for name, home in codex_profiles:
                try:
                    found[codex_profile_agent_id(name)] = (home, _codex_profile_stamp(home))
                except (OSError, RuntimeError):
                    unreadable[codex_profile_agent_id(name)] = home
                    codex_complete = False
            agy_profiles, agy_complete = discover_agy_profiles_checked(self.cfg)
            for name, home in agy_profiles:
                try:
                    found[agy_profile_agent_id(name)] = (home, _profile_stamp(home, name))
                except OSError:
                    unreadable[agy_profile_agent_id(name)] = home
                    agy_complete = False
            self._unreadable_profiles = unreadable
            complete = {"codex:": codex_complete, "agy:": agy_complete}

            replaced: set[str] = set()
            for agent, (home, stamp) in found.items():
                data = (self._cached_live.get(agent) or {}).get("data")
                known = self._profile_stamps.get(agent)
                # The reading's own stamp is checked too: a current `known` must not vouch for an old one
                if (known and known != stamp) or (data is not None and data.get("_profileStamp") != stamp):
                    replaced.add(agent)
                    if is_codex_profile_agent(agent):
                        previous = known if known and known != stamp else data.get("_profileStamp")
                        if previous and previous[0] == stamp[0]:
                            # Same directory, new sign-in: only readings older than `auth.json` are another account's
                            before_ms = int(stamp[1].split(":")[2]) // 1_000_000 if stamp[1] else None
                            self.store.delete_local_rate_limits(agent, before_ms)
                        else:
                            # New directory: a sync may already have recorded the replacement's own reading
                            self.store.delete_local_rate_limits(agent, keep_dirs=stamp[0])
                if known != stamp or agent not in self._profile_pins:
                    self._pin_profile(agent, home)
                self._profile_stamps[agent] = stamp

            persisted = set(self.store.get_quota_cache())
            local_agents = {r["agent"] for r in self.store.get_local_rate_limits()}
            seen = {*self._cached_live, *self._agent_last_attempt, *self._agent_last_error, *self._profile_stamps, *persisted, *local_agents}
            gone = {
                ag
                for ag in seen
                if is_profile_agent(ag) and ag not in found and complete["codex:" if is_codex_profile_agent(ag) else "agy:"]
            }
            # A disabled family is not evidence that local history should be deleted
            for agent in gone:
                if is_codex_profile_agent(agent) and self.cfg.codex_profiles_enabled:
                    self.store.delete_local_rate_limits(agent)
            for agent in gone | replaced:
                self._cached_live.pop(agent, None)
                self._agent_last_attempt.pop(agent, None)
                self._agent_last_error.pop(agent, None)
            for agent in gone:
                self._profile_stamps.pop(agent, None)
                self._pin_profile(agent, None)
            for prefix in ("codex:", "agy:"):
                self.store.prune_quota_cache_by_prefix(prefix, persisted - gone - replaced)
            return found

    def get_quotas(
        self,
        force_refresh: bool = False,
        live_override: bool | None = None,
        *,
        async_mode: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        now_ms = int(now * 1000)
        live_enabled = self.cfg.live_probes_enabled if live_override is None else live_override

        self._reconcile_profiles()  # drop stale readings before judging cache freshness

        refreshing: list[str] = []
        if live_enabled:
            if async_mode:
                refreshing = self.start_background_refresh(force=force_refresh)
            else:
                # Synchronous path (CLI `openbill.py quota`)
                need_sync = force_refresh or any(
                    ag not in self._cached_live or (now - self._cached_live[ag]["fetched_ms"] / 1000.0) >= self.cfg.live_probe_ttl_sec
                    for ag, _ in self._live_targets()
                )
                if need_sync:
                    self._run_sync_probes()

        with self._lock:
            # Re-discovered after the probes, atomically with the cache snapshot
            profiles = {ag: home for ag, (home, _) in self._reconcile_profiles().items()}
            profiles = dict(sorted({**profiles, **self._unreadable_profiles}.items()))
            live_map = {k: dict(v) for k, v in self._cached_live.items()}
            err_map = dict(self._agent_last_error)
            refreshing = sorted(self._agent_refreshing)

        agents = list(SUPPORTED_AGENTS)
        for base in ("codex", "agy"):
            at = agents.index(base) + 1
            agents[at:at] = [ag for ag in profiles if ag.startswith(f"{base}:")]

        local_rls = self.store.get_local_rate_limits()
        omp_locals = [r for r in local_rls if r["agent"] == "ohmypi"]

        providers: list[dict[str, Any]] = []
        latest_live_ms: int | None = None
        if self._primary_codex_is_profile():
            live_map.pop("codex", None)  # a cached primary reading would belong to that profile's card
            err_map["codex"] = "CODEX_HOME points to a profile; see that profile's card"

        for agent in agents:
            w5 = self.store.window_token_summary(agent, now_ms - FIVE_HOUR_MS)
            w7 = self.store.window_token_summary(agent, now_ms - SEVEN_DAY_MS)
            w30 = self.store.agent_usage_overview(agent, now_ms - THIRTY_DAY_MS)
            w_all = self.store.agent_usage_overview(agent, 0) if int(w30.get("turns") or 0) == 0 else w30
            api_scope = "30d" if int(w30.get("turns") or 0) > 0 else "all"
            window_stats = {
                "last5hTurns": int(w5.get("turns") or 0),
                "last5hUnpricedTurns": int(w5.get("unpriced_turns") or 0),
                "last5hTokens": int(
                    (w5.get("input_tokens") or 0)
                    + (w5.get("cache_read_tokens") or 0)
                    + (w5.get("cache_write_tokens") or 0)
                    + (w5.get("output_tokens") or 0)
                ),
                "last5hCostUsd": round(float(w5.get("cost_usd") or 0.0), 4),
                "last7dTurns": int(w7.get("turns") or 0),
                "last7dUnpricedTurns": int(w7.get("unpriced_turns") or 0),
                "last7dTokens": int(
                    (w7.get("input_tokens") or 0)
                    + (w7.get("cache_read_tokens") or 0)
                    + (w7.get("cache_write_tokens") or 0)
                    + (w7.get("output_tokens") or 0)
                ),
                "last7dCostUsd": round(float(w7.get("cost_usd") or 0.0), 4),
                "apiScope": api_scope,
                "last30dTurns": int(w_all.get("turns") or 0),
                "last30dUnpricedTurns": int(w_all.get("unpriced_turns") or 0),
                "last30dBilledTurns": int(w_all.get("billed_turns") or 0),
                "last30dBilledUnpricedTurns": int(w_all.get("billed_unpriced_turns") or 0),
                "last30dUnknownBillingTurns": int(w_all.get("unknown_billing_turns") or 0),
                "last30dTokens": int(w_all.get("tokens") or 0),
                "last30dCostUsd": round(float(w_all.get("cost_usd") or 0.0), 4),
                "last30dBilledCostUsd": round(float(w_all.get("billed_cost_usd") or 0.0), 4),
                "last30dPlanEquivalentUsd": round(float(w_all.get("plan_equivalent_usd") or 0.0), 4),
                "activeProviders": w_all.get("providers") or [],
                "topModel": sanitize_model_display_name(w_all.get("topModel")),
                "topModels": [
                    {**entry, "model": sanitize_model_display_name(entry.get("model")) or "unknown"}
                    if isinstance(entry, dict) and "model" in entry
                    else entry
                    for entry in (w_all.get("topModels") or [])
                ],
                "est5hResetAt": _iso_from_ms(int(w5["first_ts_ms"]) + FIVE_HOUR_MS) if w5.get("first_ts_ms") else None,
            }

            live_entry = live_map.get(agent)
            if live_entry and live_entry.get("fetched_ms"):
                fm = int(live_entry["fetched_ms"])
                if latest_live_ms is None or fm > latest_live_ms:
                    latest_live_ms = fm

            codex_local = None
            if agent == "codex" or is_codex_profile_agent(agent):
                # A profile reading older than its latest sign-in may belong to another account
                try:
                    auth = _codex_auth_stat(profiles[agent]) if agent in profiles else None
                    since_ms = auth.st_mtime_ns // 1_000_000 if auth else 0
                except OSError:
                    known = self._profile_stamps.get(agent)  # last sign-in that could be read
                    since_ms = int(known[1].split(":")[2]) // 1_000_000 if known and known[1] else 0
                codex_local = next(
                    (r for r in local_rls if r["agent"] == agent and int(r["observed_ms"]) >= since_ms), None
                )

            row = self._build_agent_row(
                agent=agent,
                live_enabled=live_enabled,
                live_entry=live_entry,
                last_error=err_map.get(agent),
                is_refreshing=(agent in refreshing),
                codex_local=codex_local,
                omp_locals=omp_locals,
                window_stats=window_stats,
                now_ms=now_ms,
                profile_home=profiles.get(agent),
            )
            providers.append(row)

        return sanitize_nonfinite(
            {
                "nodeId": self.cfg.node_id,
                "nodeName": self.cfg.node_name,
                "nodeRole": self.cfg.node_role,
                "liveProbesEnabled": live_enabled,
                "refreshing": refreshing,
                "fetchedAt": _iso_from_ms(now_ms),
                "liveCachedAt": _iso_from_ms(latest_live_ms),
                "providers": providers,
            }
        )

    def _build_agent_row(
        self,
        agent: str,
        live_enabled: bool,
        live_entry: dict[str, Any] | None,
        last_error: str | None,
        is_refreshing: bool,
        codex_local: dict[str, Any] | None,
        omp_locals: list[dict[str, Any]],
        window_stats: dict[str, Any],
        now_ms: int,
        profile_home: Path | None = None,
    ) -> dict[str, Any]:
        billing_kind = "subscription" if profile_home else AGENT_BILLING_KIND[agent]
        default_account: dict[str, Any] | None = None
        if agent == "agy":
            default_account = read_antigravity_local_account()
        elif profile_home and is_codex_profile_agent(agent):
            labels = {k.lower(): v for k, v in self.cfg.codex_profile_labels.items()}
            label = _clean_text(labels.get(profile_home.name.lower()))
            default_account = {
                "label": label or f"Profile {profile_home.name}",
                "email": None,
                "org": None,
                "authMode": "Isolated Profile",
            }
        elif profile_home:
            default_account = read_antigravity_local_account(
                profile_home, profile_home.name, self.cfg.agy_profile_labels
            )
        elif agent == "opencode":
            default_account = read_opencode_local_account(window_stats["activeProviders"])

        base = {
            "id": f"{self.cfg.node_id}:{agent}",
            "agent": agent,
            "name": format_agent_label(agent),
            "billingKind": billing_kind,
            "nodeId": self.cfg.node_id,
            "nodeName": self.cfg.node_name,
            "nodeRole": self.cfg.node_role,
            "plan": None,
            "account": default_account,
            "source": "api_usage" if billing_kind == "api" else "estimated",
            "refreshing": is_refreshing,
            "ok": True,
            "note": None,
            "staleError": None,
            "observedAt": None,
            "fiveHour": closed_window(),
            "weekly": closed_window(),
            "extra": [],
            "groups": [],
            "codexCredits": False,
            "windowStats": window_stats,
        }

        # 1. Prefer live CLI reading (including persisted last-known-good!) if available
        if live_entry and live_entry.get("status") == "ok" and isinstance(live_entry.get("data"), dict):
            data = live_entry["data"]
            obs_ms = int(live_entry.get("fetched_ms") or now_ms)
            # A signed-out reading must not fall back to the email in old `agy` logs
            acc = data.get("account") or (None if data.get("_accountCleared") else default_account)
            return {
                **base,
                "billingKind": "subscription",
                "plan": data.get("plan"),
                "account": acc,
                "source": "live_cli" if live_enabled else "cached_cli",
                "observedAt": _iso_from_ms(obs_ms),
                "staleError": sanitize_probe_error(last_error),
                "fiveHour": _apply_expired_reset(data.get("fiveHour") if isinstance(data.get("fiveHour"), dict) else closed_window(), now_ms),
                "weekly": _apply_expired_reset(data.get("weekly") if isinstance(data.get("weekly"), dict) else closed_window(), now_ms),
                "extra": data.get("extra", []),
                "groups": [
                    {
                        **g,
                        "fiveHour": _apply_expired_reset(g.get("fiveHour") if isinstance(g.get("fiveHour"), dict) else closed_window(), now_ms),
                        "weekly": _apply_expired_reset(g.get("weekly") if isinstance(g.get("weekly"), dict) else closed_window(), now_ms),
                    }
                    for g in data.get("groups", [])
                    if isinstance(g, dict)
                ],
                "codexCredits": bool(data.get("codexCredits", False)),
            }

        # 2. API/BYOK harnesses (OpenCode without Go subscription, and Oh-My-Pi)
        if agent in ("opencode", "ohmypi"):
            top_m = window_stats.get("topModel")
            acc = default_account
            if agent == "ohmypi":
                parsed_omp = parse_omp_history_payload(omp_locals) if omp_locals else None
                omp_acc = parsed_omp.get("account") if parsed_omp else None
                provs = window_stats.get("activeProviders") or []
                if omp_acc and omp_acc.get("email"):
                    acc = {**omp_acc, "authMode": "API / BYOK"}
                else:
                    prov_lbl = ", ".join(provs[:3])
                    acc = {
                        "label": f"API / BYOK ({prov_lbl})" if prov_lbl else "API / BYOK",
                        "email": None,
                        "org": None,
                        "authMode": "API-based",
                        "providers": provs,
                    }
            note = f"API-based usage · top model: {top_m}" if top_m else "API-based usage (no quota window)"
            return {
                **base,
                "billingKind": "api",
                "plan": "API / BYOK",
                "account": acc,
                "source": "api_usage",
                "note": note,
            }

        # 3. Local structured quota logs (Codex JSONL rate_limits)
        if codex_local is not None:
            try:
                parsed = parse_codex_usage_payload(json.loads(codex_local["payload_json"]))
            except Exception:
                parsed = None
            if parsed:
                return {
                    **base,
                    "plan": parsed.get("plan"),
                    "source": "local_log",
                    "observedAt": _iso_from_ms(int(codex_local["observed_ms"])),
                    "staleError": sanitize_probe_error(last_error),
                    "fiveHour": _apply_expired_reset(parsed["fiveHour"], now_ms),
                    "weekly": _apply_expired_reset(parsed["weekly"], now_ms),
                    "extra": parsed.get("extra", []),
                    "groups": parsed.get("groups", []),
                    "codexCredits": bool(parsed.get("codexCredits", False)),
                    "note": "Last observed from Codex session log",
                }

        # 4. Local-only rolling-window fallback
        safe_error = sanitize_probe_error(last_error)
        note = "Checking live CLI quota…" if is_refreshing else (
            safe_error or ("Local rolling 5h/7d window (Live Quotas OFF)" if not live_enabled else "Waiting for first live CLI check")
        )
        return {
            **base,
            "source": "estimated",
            "note": note,
            "fiveHour": {
                "available": False,
                "usedPercent": None,
                "remainingPercent": None,
                "resetsAt": window_stats["est5hResetAt"],
                "meter": None,
            },
        }
