"""Configuration loading and local path discovery for OpenBill."""

from __future__ import annotations

import json
import math
import os
import platform
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


SUPPORTED_AGENTS = ("claude", "codex", "agy", "opencode", "ohmypi")
AGENT_LABELS = {
    "claude": "Claude Code",
    "codex": "OpenAI Codex",
    "agy": "Antigravity",
    "opencode": "OpenCode",
    "ohmypi": "Oh-My-Pi",
}


@dataclass
class RemoteNodeConfig:
    id: str
    name: str
    url: str
    token: str = ""
    role: str = "vps"  # "vps" | "pc" | "remote"
    enabled: bool = True
    timeout_sec: float = 8.0


@dataclass
class BudgetConfig:
    monthly_usd: float | None = None
    daily_usd: float | None = None
    warn_at_percent: int = 80


@dataclass
class AdvisorConfig:
    enabled: bool = True
    min_turns_for_advice: int = 20
    cache_hit_warn_pct: float = 35.0
    fragmentation_warn_ratio: float = 0.65
    loop_min_repeats: int = 3
    storm_warn_count: int = 1
    context_crit_util_pct: float = 90.0


@dataclass
class OpenBillConfig:
    node_id: str = ""
    node_name: str = ""
    node_role: str = ""  # "pc" | "vps"
    host: str = "127.0.0.1"
    port: int = 8787
    collector_token: str = ""
    ingest_token: str = ""
    dashboard_password: str = ""
    push_target_url: str = ""
    push_token: str = ""
    push_interval_sec: int = 60
    live_probes_enabled: bool = True
    opencode_go_probe: bool = False
    live_probe_ttl_sec: int = 300
    live_probe_manual_cooldown_sec: int = 30
    cache_db_path: str = ""
    config_path: str = ""
    projects_roots: list[str] = field(default_factory=list)
    remote_nodes: list[RemoteNodeConfig] = field(default_factory=list)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    advisor: AdvisorConfig = field(default_factory=AdvisorConfig)
    custom_pricing: dict[str, dict[str, float]] = field(default_factory=dict)
    cli_paths: dict[str, str] = field(default_factory=dict)
    wsl_enabled: bool = field(default_factory=lambda: platform.system().lower() == "windows")
    wsl_distros: list[str] = field(default_factory=list)
    wsl_account_labels: dict[str, str] = field(default_factory=dict)
    agy_profiles_enabled: bool = True
    agy_profiles_dir: str = ""  # empty -> ~/.agy-profiles
    agy_profile_labels: dict[str, str] = field(default_factory=dict)
    codex_profiles_enabled: bool = True
    codex_profiles_dir: str = ""  # empty -> ~/.codex-profiles
    codex_profile_labels: dict[str, str] = field(default_factory=dict)
    redact_hub_account_identity: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize settings safe for UI display (never returns tokens)."""
        return {
            "nodeId": self.node_id,
            "nodeName": self.node_name,
            "nodeRole": self.node_role,
            "authEnabled": bool(self.dashboard_password),
            "liveProbesEnabled": self.live_probes_enabled,
            "liveProbeTtlSec": self.live_probe_ttl_sec,
            "redactHubAccountIdentity": self.redact_hub_account_identity,
            "budget": {
                "monthlyUsd": self.budget.monthly_usd,
                "dailyUsd": self.budget.daily_usd,
                "warnAtPercent": self.budget.warn_at_percent,
            },
            "advisor": {
                "enabled": self.advisor.enabled,
                "minTurnsForAdvice": self.advisor.min_turns_for_advice,
                "cacheHitWarnPct": self.advisor.cache_hit_warn_pct,
                "fragmentationWarnRatio": self.advisor.fragmentation_warn_ratio,
                "loopMinRepeats": self.advisor.loop_min_repeats,
                "stormWarnCount": self.advisor.storm_warn_count,
                "contextCritUtilPct": self.advisor.context_crit_util_pct,
            },
            "remoteNodes": [
                {
                    "id": n.id,
                    "name": n.name,
                    "url": n.url,
                    "role": n.role,
                    "enabled": n.enabled,
                    "hasToken": bool(n.token),
                }
                for n in self.remote_nodes
            ],
        }


def default_data_dir() -> Path:
    env_dir = os.environ.get("OPENBILL_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".openbill"


def default_config_path() -> Path:
    env_cfg = os.environ.get("OPENBILL_CONFIG")
    if env_cfg:
        return Path(env_cfg).expanduser()
    cwd_cfg = Path.cwd() / "openbill.json"
    if cwd_cfg.exists():
        return cwd_cfg
    return default_data_dir() / "openbill.json"


def _detect_default_role() -> str:
    sys_name = platform.system().lower()
    if sys_name == "windows" or sys_name == "darwin":
        return "pc"
    return "vps"


def load_config(config_path: str | Path | None = None) -> OpenBillConfig:
    path = Path(config_path).expanduser() if config_path else default_config_path()
    raw: dict[str, Any] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            raw = {}

    hostname = socket.gethostname()
    role = str(raw.get("node_role") or os.environ.get("OPENBILL_NODE_ROLE") or _detect_default_role()).lower()
    node_id = str(raw.get("node_id") or os.environ.get("OPENBILL_NODE_ID") or role or hostname.lower())
    node_name = str(
        raw.get("node_name")
        or os.environ.get("OPENBILL_NODE_NAME")
        or (f"PC ({hostname})" if role == "pc" else f"VPS ({hostname})")
    )

    data_dir = default_data_dir()
    cache_db = str(
        raw.get("cache_db_path")
        or os.environ.get("OPENBILL_CACHE_DB")
        or (data_dir / "openbill_cache.db")
    )

    remotes: list[RemoteNodeConfig] = []
    for item in raw.get("remote_nodes", []):
        if not isinstance(item, dict) or not item.get("url"):
            continue
        rid = str(item.get("id") or item.get("name") or "vps").strip()
        remotes.append(
            RemoteNodeConfig(
                id=rid,
                name=str(item.get("name") or rid),
                url=str(item["url"]).rstrip("/"),
                token=str(item.get("token") or os.environ.get(f"OPENBILL_NODE_TOKEN_{rid.upper()}", "")),
                role=str(item.get("role") or "vps").lower(),
                enabled=bool(item.get("enabled", True)),
                timeout_sec=float(item.get("timeout_sec", 8.0)),
            )
        )

    # Also support single VPS node via env vars for quick setup
    env_vps_url = os.environ.get("OPENBILL_VPS_URL", "").strip()
    if env_vps_url and not any(r.url == env_vps_url.rstrip("/") for r in remotes):
        remotes.append(
            RemoteNodeConfig(
                id=os.environ.get("OPENBILL_VPS_ID", "vps"),
                name=os.environ.get("OPENBILL_VPS_NAME", "VPS"),
                url=env_vps_url.rstrip("/"),
                token=os.environ.get("OPENBILL_VPS_TOKEN", ""),
                role="vps",
                enabled=True,
            )
        )

    b_raw = raw.get("budget") if isinstance(raw.get("budget"), dict) else {}
    budget = BudgetConfig(
        monthly_usd=_opt_float(b_raw.get("monthly_usd")),
        daily_usd=_opt_float(b_raw.get("daily_usd")),
        warn_at_percent=int(b_raw.get("warn_at_percent", 80)),
    )

    a_raw = raw.get("advisor") if isinstance(raw.get("advisor"), dict) else {}
    advisor_enabled = _parse_bool(a_raw.get("enabled"), True)
    advisor_env = os.environ.get("OPENBILL_ADVISOR_ENABLED")
    if advisor_env is not None:
        advisor_enabled = advisor_env.strip().lower() not in ("0", "false", "off", "no")
    advisor = AdvisorConfig(
        enabled=advisor_enabled,
        min_turns_for_advice=_clamped_int(a_raw.get("min_turns_for_advice"), 20, 1, 10_000),
        cache_hit_warn_pct=_clamped_float(a_raw.get("cache_hit_warn_pct"), 35.0, 0.0, 100.0),
        fragmentation_warn_ratio=_clamped_float(a_raw.get("fragmentation_warn_ratio"), 0.65, 0.0, 1.0),
        loop_min_repeats=_clamped_int(a_raw.get("loop_min_repeats"), 3, 2, 50),
        storm_warn_count=_clamped_int(a_raw.get("storm_warn_count"), 1, 1, 100),
        context_crit_util_pct=_clamped_float(a_raw.get("context_crit_util_pct"), 90.0, 1.0, 100.0),
    )

    live_env = os.environ.get("OPENBILL_LIVE_PROBES")
    live_default = bool(raw.get("live_probes_enabled", True))
    if live_env is not None:
        live_default = live_env.strip().lower() not in ("0", "false", "off", "no")

    collector_token = str(raw.get("collector_token") or os.environ.get("OPENBILL_COLLECTOR_TOKEN") or "")
    ingest_token = str(raw.get("ingest_token") or os.environ.get("OPENBILL_INGEST_TOKEN") or collector_token)
    dashboard_password = str(raw.get("dashboard_password") or os.environ.get("OPENBILL_DASHBOARD_PASSWORD") or "")
    push_target_url = str(raw.get("push_target_url") or os.environ.get("OPENBILL_PUSH_URL") or "").rstrip("/")
    push_token = str(raw.get("push_token") or os.environ.get("OPENBILL_PUSH_TOKEN") or "")
    push_interval_sec = int(raw.get("push_interval_sec") or os.environ.get("OPENBILL_PUSH_INTERVAL") or 60)

    wsl_env = os.environ.get("OPENBILL_WSL_ENABLED")
    wsl_default = bool(raw.get("wsl_enabled", platform.system().lower() == "windows"))
    if wsl_env is not None:
        wsl_default = wsl_env.strip().lower() not in ("0", "false", "off", "no")
    wsl_distros_raw = raw.get("wsl_distros")
    if isinstance(wsl_distros_raw, list):
        wsl_distros = [str(d).strip() for d in wsl_distros_raw if isinstance(d, str) and d.strip()]
    else:
        env_distros = os.environ.get("OPENBILL_WSL_DISTROS", "").strip()
        wsl_distros = [d.strip() for d in env_distros.split(",") if d.strip()] if env_distros else []
    wsl_labels_raw = raw.get("wsl_account_labels")
    wsl_account_labels = (
        {str(k): str(v) for k, v in wsl_labels_raw.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(wsl_labels_raw, dict)
        else {}
    )

    profiles_env = os.environ.get("OPENBILL_AGY_PROFILES_ENABLED")
    profiles_enabled = bool(raw.get("agy_profiles_enabled", True))
    if profiles_env is not None:
        profiles_enabled = profiles_env.strip().lower() not in ("0", "false", "off", "no")
    profiles_dir = str(raw.get("agy_profiles_dir") or os.environ.get("OPENBILL_AGY_PROFILES_DIR") or "").strip()
    profile_labels_raw = raw.get("agy_profile_labels")
    profile_labels = (
        {str(k): str(v) for k, v in profile_labels_raw.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(profile_labels_raw, dict)
        else {}
    )

    codex_env = os.environ.get("OPENBILL_CODEX_PROFILES_ENABLED")
    codex_enabled = bool(raw.get("codex_profiles_enabled", True))
    if codex_env is not None:
        codex_enabled = codex_env.strip().lower() not in ("0", "false", "off", "no")
    codex_dir = str(raw.get("codex_profiles_dir") or os.environ.get("OPENBILL_CODEX_PROFILES_DIR") or "").strip()
    codex_labels_raw = raw.get("codex_profile_labels")
    codex_labels = (
        {str(k): str(v) for k, v in codex_labels_raw.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(codex_labels_raw, dict)
        else {}
    )

    redact_hub_env = os.environ.get("OPENBILL_REDACT_HUB_ACCOUNT_IDENTITY")
    redact_hub_identity = bool(raw.get("redact_hub_account_identity", False))
    if redact_hub_env is not None:
        redact_hub_identity = redact_hub_env.strip().lower() not in ("0", "false", "off", "no")

    return OpenBillConfig(
        node_id=node_id,
        node_name=node_name,
        node_role=role,
        host=str(raw.get("host") or os.environ.get("OPENBILL_HOST") or "127.0.0.1"),
        port=int(raw.get("port") or os.environ.get("OPENBILL_PORT") or 8787),
        collector_token=collector_token,
        ingest_token=ingest_token,
        dashboard_password=dashboard_password,
        push_target_url=push_target_url,
        push_token=push_token,
        push_interval_sec=max(15, push_interval_sec),
        live_probes_enabled=live_default,
        opencode_go_probe=bool(raw.get("opencode_go_probe", False)),
        live_probe_ttl_sec=int(raw.get("live_probe_ttl_sec", 300)),
        live_probe_manual_cooldown_sec=int(raw.get("live_probe_manual_cooldown_sec", 30)),
        cache_db_path=cache_db,
        config_path=str(path),
        projects_roots=[str(p) for p in raw.get("projects_roots", []) if isinstance(p, str)],
        remote_nodes=remotes,
        budget=budget,
        advisor=advisor,
        custom_pricing=raw.get("custom_pricing", {}) if isinstance(raw.get("custom_pricing"), dict) else {},
        cli_paths=raw.get("cli_paths", {}) if isinstance(raw.get("cli_paths"), dict) else {},
        wsl_enabled=wsl_default,
        wsl_distros=wsl_distros,
        wsl_account_labels=wsl_account_labels,
        agy_profiles_enabled=profiles_enabled,
        agy_profiles_dir=profiles_dir,
        agy_profile_labels=profile_labels,
        codex_profiles_enabled=codex_enabled,
        codex_profiles_dir=codex_dir,
        codex_profile_labels=codex_labels,
        redact_hub_account_identity=redact_hub_identity,
    )


def save_runtime_settings(cfg: OpenBillConfig) -> None:
    """Persist user-updated UI settings (live_probes, budget, remote nodes) back to config file."""
    path = Path(cfg.config_path) if cfg.config_path else default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    raw: dict[str, Any] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            raw = {}
    raw["node_id"] = cfg.node_id
    raw["node_name"] = cfg.node_name
    raw["node_role"] = cfg.node_role
    raw["live_probes_enabled"] = cfg.live_probes_enabled
    raw["budget"] = {
        "monthly_usd": cfg.budget.monthly_usd,
        "daily_usd": cfg.budget.daily_usd,
        "warn_at_percent": cfg.budget.warn_at_percent,
    }
    raw["advisor"] = {
        "enabled": cfg.advisor.enabled,
        "min_turns_for_advice": cfg.advisor.min_turns_for_advice,
        "cache_hit_warn_pct": cfg.advisor.cache_hit_warn_pct,
        "fragmentation_warn_ratio": cfg.advisor.fragmentation_warn_ratio,
        "loop_min_repeats": cfg.advisor.loop_min_repeats,
        "storm_warn_count": cfg.advisor.storm_warn_count,
        "context_crit_util_pct": cfg.advisor.context_crit_util_pct,
    }
    raw["remote_nodes"] = [
        {
            "id": n.id,
            "name": n.name,
            "url": n.url,
            "token": n.token,
            "role": n.role,
            "enabled": n.enabled,
            "timeout_sec": n.timeout_sec,
        }
        for n in cfg.remote_nodes
    ]
    path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")


def _opt_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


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


def _clamped_int(value: Any, default: int, lo: int, hi: int) -> int:
    if value is None or isinstance(value, bool) or value == "":
        return default
    try:
        num = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, num))


def _clamped_float(value: Any, default: float, lo: float, hi: float) -> float:
    if value is None or isinstance(value, bool) or value == "":
        return default
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    return max(lo, min(hi, num))
