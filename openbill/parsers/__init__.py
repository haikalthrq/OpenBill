"""Orchestrates incremental local indexing across all 5 supported AI agents."""

from __future__ import annotations

import threading
import time
from typing import Any

from openbill.config import OpenBillConfig
from openbill.parsers.antigravity import sync_antigravity
from openbill.parsers.claude import sync_claude
from openbill.parsers.codex import sync_codex
from openbill.parsers.ohmypi import sync_ohmypi
from openbill.parsers.opencode import sync_opencode
from openbill.storage import UsageStore


_SYNC_LOCK = threading.Lock()


def sync_all_agents(store: UsageStore, cfg: OpenBillConfig) -> dict[str, Any]:
    """Incrementally sync all 5 local agent stores into SQLite cache.

    Each agent parses outside the DB lock and commits its file updates & prunes in
    isolated explicit SQLite transactions (rollback on any failure; zero cross-thread leakage).
    """
    with _SYNC_LOCK:
        t0 = time.perf_counter()
        stats = {
            "claude": sync_claude(store, cfg),
            "codex": sync_codex(store, cfg),
            "agy": sync_antigravity(store, cfg),
            "opencode": sync_opencode(store, cfg),
            "ohmypi": sync_ohmypi(store, cfg),
        }
        all_complete = all(bool(s.get("scanComplete", True)) for s in stats.values())
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {"elapsedMs": elapsed_ms, "scanComplete": all_complete, "agents": stats}
