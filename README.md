# OpenBill

Lightweight, zero-dependency multi-node (**PC & VPS**) monitoring dashboard for AI coding agents — tracking **tokens, cache efficiency, remaining plan quotas, reset countdowns, and estimated spending** per agent and per project.

Inspired by the quota UX & first-party CLI security model of [OpenMausBot](https://github.com/milind-soni/OpenMausBot) and the stacked analytics & spend-budget design of [OpenBot](https://github.com/CopilotKit/openbot).

## Supported AI Agents (PC & VPS)

| Agent | Local Telemetry Source | Live Quota Probe (Toggleable ON/OFF) |
| :--- | :--- | :--- |
| **Claude Code** | `~/.claude/projects/**/*.jsonl` (deduplicated per message ID) | `claude` stream-json `control_request: get_usage` |
| **OpenAI Codex** | `~/.codex/sessions/**/*.jsonl` (cumulative delta + native `rate_limits`) | `codex app-server` `account/rateLimits/read` (+ local JSONL fallback) |
| **Antigravity** | `~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl` | `agy usage --json` (all model groups, 5h & weekly windows) |
| **OpenCode** | `~/.local/share/opencode/opencode.db` (read-only SQLite) | API / BYOK usage card (optional `opencode_go_probe` if on Go) |
| **Oh-My-Pi (`omp`)** | `~/.omp/agent/sessions/**/*.jsonl` | API / BYOK usage card (spend, tokens, active providers) |

### Multiple Codex accounts (isolated profiles)

Every `~/.codex-profiles/<name>/` holding a standard Codex marker (`sessions`, `archived_sessions`, `log`, `config.toml`, `auth.json`, `history.jsonl`, `version.json` or `state_*.sqlite`), for example one used by a `codex2` wrapper that sets `CODEX_HOME`, is discovered automatically. It appears on the same node as its own `OpenAI Codex (<name>)` quota card, agent filter option, and token/cost rows, stored under the agent key `codex:<name>`. Names follow the same rules as Antigravity profiles below; `codex` is reserved.

Live checks run `codex app-server` with `CODEX_HOME` set to the profile and all `CODEX_*`/`OPENAI_*` variables removed, one Codex probe at a time. OpenBill reads only session rollouts from a profile; `auth.json` is never opened (only its file metadata is checked, to notice a new sign-in). Symlinks that lead outside a profile are ignored for reads, and a profile whose `sessions`, `archived_sessions`, `config.toml` or `auth.json` do so is not probed.

Optional keys: `codex_profiles_enabled` (default `true`), `codex_profiles_dir` (default `~/.codex-profiles`), and `codex_profile_labels` such as `{ "codex2": "Work account" }`, shown until the first live check reports the account email. The first two can also be set with `OPENBILL_CODEX_PROFILES_ENABLED` and `OPENBILL_CODEX_PROFILES_DIR`. A per-profile binary can be set with `cli_paths["codex:<name>"]`. Adding or removing a profile triggers the same Auto-Push reconciliation described below.

### Multiple Antigravity accounts (isolated profiles)

Every `~/.agy-profiles/<name>/` that contains `.gemini/antigravity-cli` or `.gemini/antigravity` (for example one used by a wrapper such as `agy2`) is discovered automatically. It appears on the same node as its own `Antigravity (<name>)` quota card, agent filter option, and token/cost rows, stored under the agent key `agy:<name>`. Names must match `[A-Za-z0-9][A-Za-z0-9._-]{0,31}` and are lowercased.

Live checks run `agy usage --json` with `HOME`/`XDG_*` pointed at the profile and all `ANTIGRAVITY_*`/`AGY_*` variables removed, one `agy` process at a time. Only transcripts and `google_accounts.json` (email) are read.

Symlinks that lead outside a profile are ignored for reads, and a profile whose `.gemini`, `.config`, `.cache` or `.local` directories do so is not probed.

When the set of profiles changes, Auto-Push resends the node's full local history with `replaceAll`, so removed profiles disappear from the Hub. This also drops Hub rows for this node (any agent) whose local transcripts have since been deleted or rotated.

Optional `openbill.json` keys:

```json
{
  "agy_profiles_enabled": true,
  "agy_profiles_dir": "~/.agy-profiles",
  "agy_profile_labels": { "agy2": "Work account" },
  "cli_paths": { "agy:agy2": "/absolute/path/to/agy" }
}
```

`agy_profile_labels` is shown when a profile has no `google_accounts.json`. The first two keys can also be set with `OPENBILL_AGY_PROFILES_ENABLED` and `OPENBILL_AGY_PROFILES_DIR`.

## Security & Efficiency Design

- **Zero external dependencies:** Pure Python 3.10+ stdlib backend + zero-build vanilla ES modules / SVG UI (~30 MB RAM, starts in <100 ms).
- **Incremental SQLite cache:** Tracks file `mtime` + `size` locally (`~/.openbill/openbill_cache.db`); warm refreshes run in milliseconds.
- **Zero credential scraping:** OpenBill **never** reads `auth.json`, API keys, browser cookies, or keychains. Live quota checks ask each agent's own official CLI (cached 5 minutes with 30s manual cooldown), and can be switched **OFF** anytime for pure local-log mode.
- **Privacy across PC ↔ VPS:** The VPS collector only serves aggregated token/cost numbers and quota percentages (never prompts, chat text, file paths, or secrets), protected by a Bearer token over `127.0.0.1` + SSH tunnel or Tailscale.

## Quick Start

### Mode A — Hosted Hub on VPS + PC Auto-Push (Access from PC, Phone, Anywhere)

1. **Install Hub on VPS (with built-in 30-day session login & push ingest):**
   ```bash
   git clone https://github.com/haikalthrq/OpenBill.git
   cd OpenBill
   sudo bash deploy/install-vps-hub.sh --port 8787
   ```
   Put Caddy ([deploy/Caddyfile.hub](deploy/Caddyfile.hub)) or Nginx ([deploy/nginx-hub.conf](deploy/nginx-hub.conf)) in front for HTTPS.
2. **Enable Always-On PC Auto-Push on Windows** (silently pushes incremental PC events & quotas every 60s via gzip + Bearer token):
   ```powershell
   .\deploy\install-pc-pusher.ps1 -Url "https://your-domain" -Token "<OPENBILL_INGEST_TOKEN>"
   # To remove later:
   .\deploy\uninstall-pc-pusher.ps1
   ```
3. Open `https://your-domain` from your PC or phone, sign in once (stays signed in 30 days), and switch cleanly between **All Nodes**, **PC**, and **VPS**.

### Mode B — Local Hub on PC + Headless VPS Collector

1. **Run Hub Dashboard on PC (Windows / macOS / Linux):**

```bash
git clone https://github.com/haikalthrq/OpenBill.git
cd OpenBill
python openbill.py serve --port 8787
```

Or on Windows PowerShell:

```powershell
.\deploy\start-pc.ps1 -Port 8787
```

To make it **always-on at Windows login** (background `pythonw.exe`, zero terminal window, auto-restart on crash, no admin required):

```powershell
.\deploy\install-pc-autostart.ps1 -Port 8787
# To remove later:
.\deploy\uninstall-pc-autostart.ps1
```

Open `http://127.0.0.1:8787` in your browser.

2. **Run Headless Collector on VPS (Linux):**

```bash
git clone https://github.com/haikalthrq/OpenBill.git
cd OpenBill
sudo bash deploy/install-vps.sh --port 8787
```

This binds safely to `127.0.0.1:8787` and generates a random `OPENBILL_COLLECTOR_TOKEN` in `/etc/openbill/collector.env`.

Choose how your PC connects to the VPS collector:

- **Option A — Reverse Proxy HTTPS (Recommended for always-on without Tailscale):**
  Use [deploy/Caddyfile.collector](deploy/Caddyfile.collector) (auto-TLS) or [deploy/nginx-collector.conf](deploy/nginx-collector.conf) + Certbot to expose `/api/health` and `/api/v1/collector/*` over HTTPS (`https://your-domain`), protected by `OPENBILL_COLLECTOR_TOKEN`.
- **Option B — SSH Tunnel (No domain / no public port):**
  ```bash
  ssh -N -L 8788:127.0.0.1:8787 user@<VPS-IP>
  ```
- **Option C — Tailscale:**
  Bind directly to your VPS Tailscale IP (`sudo bash deploy/install-vps.sh --port 8787 --host 100.x.y.z`).

Then open OpenBill on your PC (`http://127.0.0.1:8787`) → click **Nodes & Budget** → add your VPS URL (`https://your-domain` or `http://127.0.0.1:8788`) + token from `/etc/openbill/collector.env` → **Test Connection** → **Save Changes**.  
You can now switch cleanly between **All Nodes**, **PC**, and **VPS** from the top bar.

### 3. CLI Snapshots (Optional)

```bash
python openbill.py snapshot --range 7d --group-by project
python openbill.py quota
python openbill.py quota --no-live
```

## Key Engineering Decisions & Verification

- **Zero runtime dependencies:** Built purely on Python's standard library + SQLite + vanilla ES modules/SVG to stay lightweight (`~30 MB` RSS observed locally) and easy to deploy on both Windows PCs and headless Linux VPS nodes.
- **Streaming deduplication & cumulative token deltas:** Parsers deduplicate Claude Code JSONL streaming chunks per message ID and compute Codex cumulative session deltas safely so live refreshes never double-count token usage.
- **First-party CLI quota probes (no credential scraping):** Live quota checks invoke each agent's official CLI (`claude`, `codex`, `agy`) behind a 5-minute cache and 30-second manual cooldown, toggleable completely OFF.
- **Unit-tested core boundaries (`tests/`):**
  - `tests/test_parsers.py` — multi-agent log parsing, streaming deduplication, token delta calculation, project normalization, and pricing logic
  - `tests/test_quotas.py` — quota probing, caching, and fallback behavior
  - `tests/test_api.py` — HTTP API aggregation and response contracts
  - `tests/test_push_and_auth.py` — VPS hub session login, ingest isolation, and auth rate limiting

## Development & Tests

```bash
python -m unittest discover -s tests -v
```
