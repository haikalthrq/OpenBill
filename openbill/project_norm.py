"""Cross-OS project path normalization (Windows, Linux, encoded Claude/OMP folder names)."""

from __future__ import annotations

import os
import re
from pathlib import Path


_GENERIC_FOLDERS = {
    "",
    ".",
    "/",
    "\\",
    "home",
    "users",
    "root",
    "tmp",
    "temp",
    "var",
    "srv",
    "opt",
    "desktop",
    "documents",
    "downloads",
    "personal project",
    "projects",
    "workspace",
    "workspaces",
    "my files",
}


def decode_encoded_project_dir(dirname: str) -> str:
    """Best-effort decode of Claude (`D--My-Files-Personal-Project-RINGKAS`) or OMP (`--D--My Files-...--`) folder names."""
    s = dirname.strip()
    if not s:
        return ""
    if s.startswith("--") and s.endswith("--"):
        s = s[2:-2]
    if s in ("-tmp", "tmp"):
        return "/tmp"
    # Windows drive pattern: D--Foo-Bar
    m = re.match(r"^([A-Za-z])--(.+)$", s)
    if m:
        drive = m.group(1).upper()
        rest = m.group(2)
        return f"{drive}:/{rest}"
    if s.startswith("-"):
        return "/" + s.lstrip("-").replace("-", "/")
    return s


def normalize_project(raw_path: str | None, fallback_label: str | None = None) -> tuple[str, str]:
    """Return (project_key, display_name) for any Windows/Linux path or encoded slug.

    Examples:
      D:\\My Files\\Personal Project\\RINGKAS -> ('ringkas', 'RINGKAS')
      /home/user/projects/RINGKAS           -> ('ringkas', 'RINGKAS')
      D:\\My Files\\Personal Project\\ROBLOX\\project-shelter -> ('project-shelter', 'project-shelter')
    """
    path_str = (raw_path or "").strip().strip("\"'`()[]<>.,;")
    if not path_str and fallback_label:
        path_str = decode_encoded_project_dir(fallback_label).strip().strip("\"'`()[]<>.,;")
    if not path_str:
        return ("unassigned", "Unassigned / Global")

    # Normalize separators for cross-OS parsing (Windows PC, WSL /mnt/<drive>, & Linux VPS)
    clean = path_str.replace("\\", "/").rstrip("/").strip("\"'`()[]<>.,;")
    m_wsl = re.match(r"^/mnt/([A-Za-z])(?:/(.*))?$", clean)
    if m_wsl:
        drive = m_wsl.group(1).upper()
        rest = m_wsl.group(2) or ""
        clean = f"{drive}:/{rest}".rstrip("/")
    if not clean or clean in ("/", "."):
        return ("global", "Global / Home")

    # Check if this is a Claude-style single-segment encoded Windows path without slashes (e.g. D:/My-Files-Personal-Project-RINGKAS)
    parts = [p for p in clean.split("/") if p and not re.match(r"^[A-Za-z]:$", p)]
    if not parts:
        return ("global", "Global / Home")

    # If user home directory itself
    home_parts = [p.lower() for p in str(Path.home()).replace("\\", "/").strip("/").split("/") if p]
    if [p.lower() for p in parts] == home_parts:
        return ("home", "Home Directory")

    # Handle temp directories cleanly
    lower_clean = clean.lower()
    if "/appdata/local/temp" in lower_clean or lower_clean.startswith("/tmp") or lower_clean == "tmp":
        return ("temp", "Temp / Scratch")

    # Walk up from leaf if leaf is a generic subfolder like src/apps/packages/codex dated folder
    candidate = parts[-1]
    if candidate.lower() in _GENERIC_FOLDERS and len(parts) >= 2:
        candidate = parts[-2]
    # Codex desktop sessions sometimes use Documents/Codex/YYYY-MM-DD/<slug>
    if len(parts) >= 3 and parts[-3].lower() == "codex" and re.match(r"^\d{4}-\d{2}-\d{2}$", parts[-2]):
        candidate = f"Codex/{parts[-1]}"

    # Clean up Claude-encoded long slug if still hyphen-joined (fallback when cwd missing)
    if "-" in candidate and "/" not in candidate and "Personal-Project-" in candidate:
        candidate = candidate.split("Personal-Project-", 1)[-1]
    if candidate.startswith("ROBLOX-"):
        candidate = candidate[len("ROBLOX-"):]

    display = candidate.strip() or "Unassigned / Global"
    key = re.sub(r"[^a-z0-9._-]+", "-", display.lower()).strip("-") or "unassigned"
    return (key, display)


def infer_project_from_paths(paths: list[str], known_roots: list[str] | None = None) -> tuple[str, str]:
    """Infer a project from a list of touched file paths (used for Antigravity transcripts)."""
    if not paths:
        return ("unassigned", "Unassigned / Global")

    roots = [r.replace("\\", "/").rstrip("/").lower() for r in (known_roots or []) if r]
    # Also recognize common parent containers like ".../Personal Project/<Project>" or "/home/<user>/<Project>"
    container_patterns = [
        re.compile(r"/personal project/([^/]+)", re.I),
        re.compile(r"/projects?/([^/]+)", re.I),
        re.compile(r"/workspace[s]?/([^/]+)", re.I),
        re.compile(r"/repos?/([^/]+)", re.I),
        re.compile(r"/skripsi/([^/]+)", re.I),
        re.compile(r"/roblox/([^/]+)", re.I),
        re.compile(r"^/(?:home|srv|opt)/[^/]+/([^/]+)", re.I),
    ]

    counts: dict[str, tuple[int, str]] = {}
    for raw in paths:
        norm = raw.replace("\\", "/").strip().strip("\"'`")
        m_wsl = re.match(r"^/mnt/([A-Za-z])/(.*)$", norm)
        if m_wsl:
            norm = f"{m_wsl.group(1).upper()}:/{m_wsl.group(2)}"
        low = norm.lower()
        # Skip internal agent/cache/system paths
        if any(skip in low for skip in ("/.gemini/", "/.claude/", "/.codex/", "/.omp/", "/appdata/", "/windows/", "/program files/", "/temp/", "/.system_generated/")):
            continue

        matched_name: str | None = None
        for root in roots:
            if low.startswith(root + "/"):
                rel = norm[len(root) + 1 :]
                seg = rel.split("/", 1)[0]
                if seg:
                    matched_name = seg
                    break

        if not matched_name:
            # Check ROBLOX nested sub-projects before generic Personal Project
            m_rbx = re.search(r"/personal project/roblox/([^/]+)", norm, re.I)
            if m_rbx:
                matched_name = m_rbx.group(1)
            else:
                for pat in container_patterns:
                    m = pat.search(norm)
                    if m:
                        seg = m.group(1)
                        if seg.lower() not in _GENERIC_FOLDERS and not seg.startswith("."):
                            matched_name = seg
                            break

        if matched_name:
            key, disp = normalize_project(matched_name)
            prev_n, _ = counts.get(key, (0, disp))
            counts[key] = (prev_n + 1, disp)

    if not counts:
        # Fallback to first non-system directory parent
        for raw in paths:
            norm = raw.replace("\\", "/").strip().strip("\"'`")
            m_wsl = re.match(r"^/mnt/([A-Za-z])/(.*)$", norm)
            if m_wsl:
                norm = f"{m_wsl.group(1).upper()}:/{m_wsl.group(2)}"
            low = norm.lower()
            if any(skip in low for skip in ("/.gemini/", "/appdata/", "/temp/", "/windows/")):
                continue
            p = os.path.dirname(norm) if "." in os.path.basename(norm) else norm
            return normalize_project(p)
        return ("unassigned", "Unassigned / Global")

    best_key, (_, best_disp) = max(counts.items(), key=lambda kv: kv[1][0])
    return (best_key, best_disp)
