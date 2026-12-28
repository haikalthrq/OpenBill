"""Dependency-neutral schema constants, URI helpers, and JSON sanitization shared across OpenBill."""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2


def sqlite_ro_uri(path: str | Path, *, immutable: bool = False) -> str:
    """Build a percent-encoded read-only SQLite file URI safe for `#`, `?`, `%`, and spaces."""
    p = Path(path)
    try:
        resolved = p.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(p)))
    suffix = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    return resolved.as_uri() + suffix


def sanitize_nonfinite(obj: Any) -> Any:
    """Recursively replace non-finite floats (inf/-inf/nan) with None for strict RFC-8259 JSON."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: sanitize_nonfinite(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_nonfinite(v) for v in obj]
    return obj
