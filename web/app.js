/* OpenBill Dashboard Client (Zero-build modern ES module) */

const SERIES_COLORS = [1, 2, 3, 4, 5].map((i) => `var(--series-${i})`);
const AGENT_COLORS = {
  claude: "var(--fam-anthropic-1)",
  codex: "var(--fam-openai-1)",
  agy: "var(--fam-google-1)",
  opencode: "var(--fam-other-1)",
  ohmypi: "var(--fam-deepseek-1)",
};
const AGENT_NAMES = {
  claude: "Claude Code",
  codex: "Codex",
  agy: "Antigravity",
  opencode: "OpenCode",
  ohmypi: "Oh-My-Pi",
};
const AGY_PROFILE_PREFIX = "agy:";
const DONUT_SLICES = 6;
const FAMILY_SHADES = 5;
const OTHER_COLOR = "var(--chart-other)";

// ---------------------------------------------------------------------------
// Model labels: raw IDs stay in data attributes, titles and CSV; UI shows these
// ---------------------------------------------------------------------------
const MODEL_WORDS = {
  ai: "AI",
  deepseek: "DeepSeek",
  glm: "GLM",
  gpt: "GPT",
  hy3: "HY3",
  mimo: "MiMo",
  minimax: "MiniMax",
  openai: "OpenAI",
  oss: "OSS",
};
const EFFORT_LABELS = { xhigh: "xHigh", high: "High", medium: "Medium", low: "Low" };

function formatModelLabel(rawModel) {
  const raw = String(rawModel ?? "").trim();
  let id = raw.slice(raw.lastIndexOf("/") + 1).replace(/[<>]/g, "");
  let isFree = false;
  let effort = "";
  id = id.replace(/[-:]free$/i, () => {
    isFree = true;
    return "";
  });
  id = id.replace(/[-@]20(?:\d{6}|\d{2}-\d{2}-\d{2})(?=$|-)/, ""); // snapshot date
  id = id.replace(/(?:-tiered)?-(xhigh|high|medium|low)$/i, (_, level) => {
    effort = EFFORT_LABELS[level.toLowerCase()];
    return "";
  });
  if (isFree) id = id.replace(/-contributor$/i, "");
  if (/^(gemini-)?antigravity$/i.test(id)) return { name: "Antigravity", effort, isFree, raw };

  const words = [];
  for (const token of id.split(/[-_\s]+/).filter(Boolean)) {
    const low = token.toLowerCase();
    // Version parts split by hyphens: 5-5 becomes 5.5
    if (/^\d{1,2}$/.test(token) && /^\d{1,2}(\.\d{1,2})*$/.test(words.at(-1) ?? "")) {
      words[words.length - 1] += `.${token}`;
    } else if (MODEL_WORDS[low]) {
      words.push(MODEL_WORDS[low]);
    } else if (/^o\d/.test(low)) {
      words.push(low);
    } else if (/^([vkmr]\d+(\.\d+)?|\d+[bkm])$/.test(low)) {
      words.push(low.toUpperCase());
    } else {
      words.push(token[0].toUpperCase() + token.slice(1));
    }
  }
  // OpenAI writes the family and version as one unit: GPT-6.3, GPT-OSS
  if (words[0] === "GPT" && /^(\d|OSS$)/.test(words[1] ?? "")) words.splice(0, 2, `GPT-${words[1]}`);
  return { name: words.join(" ") || "Unknown model", effort, isFree, raw };
}

/** Plain-text label for options, tooltips and text nodes. */
function modelText(rawModel) {
  const m = formatModelLabel(rawModel);
  return [m.name, m.effort, m.isFree ? "Free" : ""].filter(Boolean).join(" · ");
}

/** Name plus subtle effort / free tags. */
function modelHtml(rawModel) {
  const m = formatModelLabel(rawModel);
  const tags = [m.effort, m.isFree ? "Free" : ""].filter(Boolean);
  return `<span class="model-name">${escapeHtml(m.name)}</span>${tags.map((t) => `<span class="tag">${t}</span>`).join("")}`;
}

/** Rewrite model slugs that arrive inside backend-provided sentences or labels. */
function humanizeModelSlugs(text) {
  return String(text ?? "").replace(/\b(?:claude|gpt|gemini|deepseek|mimo|muse)-[\w.:-]*\w/gi, (slug) => modelText(slug));
}

function modelFamily(model) {
  const id = String(model ?? "").toLowerCase().split("/").pop();
  if (/claude|sonnet|opus|haiku/.test(id)) return "anthropic";
  if (/^(gpt|o\d|chatgpt|codex)/.test(id)) return "openai";
  if (/gemini|gemma|antigravity/.test(id)) return "google";
  if (id.includes("deepseek")) return "deepseek";
  return "other";
}

function providerFamily(provider) {
  const p = String(provider ?? "").toLowerCase();
  return ["anthropic", "openai", "google", "deepseek"].find((f) => p.startsWith(f)) || "other";
}

/** Assign one shade per item inside its family, in the order given. */
function familyColors(items, keyOf, familyOf) {
  const used = {};
  return new Map(items.map((item) => {
    const fam = familyOf(item);
    used[fam] = (used[fam] || 0) + 1;
    return [keyOf(item), `var(--fam-${fam}-${((used[fam] - 1) % FAMILY_SHADES) + 1})`];
  }));
}

let modelColorMap = new Map();

function modelColor(key) {
  return modelColorMap.get(key) ?? `var(--fam-${modelFamily(key)}-1)`;
}

// Isolated Antigravity profiles (`agy:<name>`) share the Google family, one shade each
let profileColorMap = new Map();

function agentLabel(ag) {
  if (typeof ag !== "string") return "";
  if (ag.startsWith(AGY_PROFILE_PREFIX)) return `${AGENT_NAMES.agy} (${ag.slice(AGY_PROFILE_PREFIX.length)})`;
  return AGENT_NAMES[ag] || ag;
}

function agentColor(ag) {
  if (typeof ag !== "string") return undefined;
  if (ag.startsWith(AGY_PROFILE_PREFIX)) return profileColorMap.get(ag) ?? "var(--fam-google-2)";
  return AGENT_COLORS[ag];
}

function seriesColor(key, idx, groupBy) {
  if (groupBy === "model") return modelColor(key);
  if (groupBy === "agent" && agentColor(key)) return agentColor(key);
  return SERIES_COLORS[idx % SERIES_COLORS.length];
}

const state = {
  node: "all",
  range: "30d",
  interval: "auto",
  groupBy: "project",
  agent: "all",
  model: "all",
  metric: "tokens", // "tokens" | "cost"
  showAllModels: false,
  search: "",
  sortBy: "costUsd",
  sortDir: "desc",
  dashboard: null,
  quotas: null,
  quotaLoading: false,
  draftNodes: [],
  requestSeq: 0,
  latestDashboardSeq: 0,
  latestQuotasSeq: 0,
  dashboardSeq: 0,
  quotasSeq: 0,
};

// Formatters
const compactFmt = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
const exactFmt = new Intl.NumberFormat();
const usdFmt = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });
const usdSmallFmt = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 4 });
const durationFmt = typeof Intl.DurationFormat === "function"
  ? new Intl.DurationFormat(undefined, { style: "narrow" })
  : null;

function fmtCompact(n) {
  return compactFmt.format(Number(n) || 0);
}

function fmtExact(n) {
  return exactFmt.format(Number(n) || 0);
}

function fmtUsd(n) {
  const v = Number(n) || 0;
  if (v > 0 && v < 0.05) return usdSmallFmt.format(v);
  return usdFmt.format(v);
}

const PROVIDER_LABELS = {
  openai: "OpenAI",
  "openai-codex": "OpenAI Codex",
  anthropic: "Anthropic",
  google: "Google",
  "google-antigravity": "Google Antigravity",
  deepseek: "DeepSeek",
  xai: "xAI",
  opencode: "OpenCode",
  nvidia: "NVIDIA",
  moonshot: "Moonshot",
  qwen: "Qwen",
  meta: "Meta",
};

function fmtProvider(p) {
  const k = String(p || "other").trim().toLowerCase();
  return PROVIDER_LABELS[k] || (k ? k[0].toUpperCase() + k.slice(1) : "Other");
}

function escapeHtml(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

/** Format time remaining until ISO reset timestamp using Temporal + Intl.DurationFormat when available. */
function formatResetCountdown(isoStr) {
  if (!isoStr) return null;
  const targetMs = Date.parse(isoStr);
  if (!Number.isFinite(targetMs)) return null;
  const nowMs = Date.now();
  if (targetMs <= nowMs) return { due: true, text: "Reset due", localTime: formatLocalStamp(isoStr) };

  let text;
  if (typeof globalThis.Temporal !== "undefined" && typeof Temporal.Instant?.from === "function") {
    try {
      const nowZdt = Temporal.Now.zonedDateTimeISO();
      const targetZdt = Temporal.Instant.from(isoStr).toZonedDateTimeISO(nowZdt.timeZoneId);
      const diff = nowZdt.until(targetZdt, { largestUnit: "day", smallestUnit: "minute" });
      text = durationFmt ? durationFmt.format(diff) : diff.toLocaleString(undefined, { style: "narrow" });
    } catch {
      text = null;
    }
  }
  if (!text) {
    const minsTotal = Math.max(1, Math.floor((targetMs - nowMs) / 60_000));
    const days = Math.floor(minsTotal / 1440);
    const hours = Math.floor((minsTotal % 1440) / 60);
    const minutes = minsTotal % 60;
    const parts = {};
    if (days > 0) parts.days = days;
    if (hours > 0) parts.hours = hours;
    if (minutes > 0 || (!days && !hours)) parts.minutes = minutes;
    if (durationFmt) {
      text = durationFmt.format(parts);
    } else {
      text = [days ? `${days}d` : "", hours ? `${hours}h` : "", minutes ? `${minutes}m` : ""].filter(Boolean).join(" ");
    }
  }
  return { due: false, text, localTime: formatLocalStamp(isoStr) };
}

function formatLocalStamp(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function formatBucketLabel(start, interval) {
  if (!start) return "";
  if (interval === "hour") return start.slice(11, 16);
  const d = new Date(`${start.slice(0, 10)}T00:00:00Z`);
  if (Number.isNaN(d.getTime())) return start;
  if (interval === "month") return d.toLocaleDateString(undefined, { month: "short", year: "numeric", timeZone: "UTC" });
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
}

function allowanceLeft(win) {
  if (!win || !win.available) return null;
  if (typeof win.remainingPercent === "number") return Math.min(100, Math.max(0, win.remainingPercent));
  if (typeof win.usedPercent === "number") return Math.min(100, Math.max(0, 100 - win.usedPercent));
  return null;
}

function toneForLeft(left) {
  if (left === null) return "tone-muted";
  if (left >= 50) return "tone-ok";
  if (left >= 20) return "tone-warn";
  return "tone-danger";
}

// ---------------------------------------------------------------------------
// Theme toggle (MWG dark-mode-toggle two-state override reverting to system)
// ---------------------------------------------------------------------------
const metaScheme = document.querySelector('meta[name="color-scheme"]');

function systemPrefersDark() {
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}

function toggleTheme() {
  let stored = null;
  try { stored = localStorage.getItem("openbill.color-scheme"); } catch {}
  const currentRenderedDark = stored ? stored === "dark" : systemPrefersDark();
  const target = currentRenderedDark ? "light" : "dark";
  const matchesSystem = (target === "dark") === systemPrefersDark();
  try {
    if (matchesSystem) localStorage.removeItem("openbill.color-scheme");
    else localStorage.setItem("openbill.color-scheme", target);
  } catch {}
  applyScheme(matchesSystem ? "light dark" : target);
}

/** Swap palettes with transitions off, so no control is caught half-way between them. */
function applyScheme(content) {
  const root = document.documentElement;
  root.classList.add("theme-switching");
  metaScheme.content = content;
  void getComputedStyle(root).color; // flush the new palette while transitions are off
  requestAnimationFrame(() => root.classList.remove("theme-switching"));
}

window.addEventListener("storage", (e) => {
  if (e.key === "openbill.color-scheme") {
    applyScheme(e.newValue === "light" || e.newValue === "dark" ? e.newValue : "light dark");
  }
});

// ---------------------------------------------------------------------------
// API Fetching
// ---------------------------------------------------------------------------
async function apiJson(url, opts) {
  const res = await fetch(url, opts);
  if (res.status === 401) {
    window.location.replace("/login");
    throw new Error("Authentication required");
  }
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

function showError(msg) {
  const el = document.getElementById("error-banner");
  if (!msg) {
    el.hidden = true;
    el.textContent = "";
  } else {
    el.hidden = false;
    el.textContent = msg;
  }
}

function renderAgentOptions(availableAgents) {
  const sel = document.getElementById("select-agent");
  if (!sel || !availableAgents?.length) return;
  const options = availableAgents.filter((a) => typeof a?.key === "string");
  // Idle remote/pushed profiles may only be known from their quota cards. Cards requested before
  // the current dashboard are ignored, so they cannot bring back a removed profile.
  const staleQuotas = state.quotasSeq < state.dashboardSeq;
  for (const card of (!staleQuotas && state.quotas?.providers) || []) {
    const agent = card?.agent;
    if (typeof agent !== "string" || !agent.startsWith(AGY_PROFILE_PREFIX)) continue;
    if (options.some((a) => a.key === agent)) continue;
    const after = options.reduce(
      (at, a, i) => (a.key === "agy" || a.key.startsWith(AGY_PROFILE_PREFIX) ? i : at),
      options.length - 1,
    );
    options.splice(after + 1, 0, { key: agent, name: agentLabel(agent) });
  }
  const profiles = options.filter((a) => a.key.startsWith(AGY_PROFILE_PREFIX));
  profileColorMap = new Map(profiles.map((a, i) => [a.key, `var(--fam-google-${(i % (FAMILY_SHADES - 1)) + 2})`]));

  // Keep the current choice selectable even when this response no longer lists it
  if (state.agent !== "all" && !options.some((a) => a.key === state.agent)) {
    options.push({ key: state.agent, name: agentLabel(state.agent) });
  }
  const html = [
    `<option value="all">All agents</option>`,
    ...options.map((a) => `<option value="${escapeHtml(a.key)}">${escapeHtml(a.name)}</option>`),
  ].join("");
  // Quota polling calls this often; rebuilding an unchanged list would disrupt an open dropdown
  if (sel.dataset.rendered !== html) {
    sel.innerHTML = html;
    sel.dataset.rendered = html;
  }
  sel.value = state.agent;
}

function updateExportLink() {
  const params = new URLSearchParams({
    node: state.node,
    range: state.range,
    agent: state.agent,
    model: state.model,
  });
  document.getElementById("btn-export-csv").href = `/api/export.csv?${params}`;
}

async function loadDashboard({ refresh = false } = {}) {
  const tzOffset = -new Date().getTimezoneOffset();
  const params = new URLSearchParams({
    node: state.node,
    range: state.range,
    interval: state.interval,
    groupBy: state.groupBy,
    agent: state.agent,
    model: state.model,
    q: state.search,
    tz: String(tzOffset),
    refresh: refresh ? "1" : "0",
  });
  updateExportLink();
  const seq = ++state.requestSeq;
  state.latestDashboardSeq = seq;
  try {
    const data = await apiJson(`/api/dashboard?${params}`);
    if (seq < state.latestDashboardSeq) return; // a newer request owns the view
    state.dashboard = data;
    state.dashboardSeq = seq;
    showError("");
    renderSyncStatus(data);
    renderNodeTabs(data.nodes || []);
    renderNodeStrip(data.nodes || []);
    renderKpis(data.totals, data.budget, data.byNode);
    renderAgentOptions(data.availableAgents);
    renderModelInsights(data.byModel || [], data.byProvider || [], data.availableModels || []);
    renderChart(data.periods);
    renderTable(data.groups, data.totals);
    if (data.settings) {
      document.getElementById("live-probes-switch").checked = Boolean(data.settings.liveProbesEnabled);
      document.getElementById("btn-logout").hidden = !data.settings.authEnabled;
    }
  } catch (err) {
    if (seq < state.latestDashboardSeq) return;
    showError(`Failed to load dashboard telemetry: ${err.message}`);
  }
}

let quotaPollTimer = null;

async function loadQuotas({ refresh = false, liveOverride = null } = {}) {
  clearTimeout(quotaPollTimer);
  state.quotaLoading = true;
  const btn = document.getElementById("btn-refresh-quotas");
  const seq = ++state.requestSeq;
  state.latestQuotasSeq = seq;
  try {
    const params = new URLSearchParams({
      node: state.node,
      refresh: refresh ? "1" : "0",
      async: "1",
    });
    if (liveOverride !== null) params.set("live", liveOverride ? "1" : "0");
    const data = await apiJson(`/api/quotas?${params}`);
    if (seq < state.latestQuotasSeq) return; // a newer request owns the view and the poll timer
    state.quotas = data;
    state.quotasSeq = seq;
    renderAgentOptions(state.dashboard?.availableAgents);
    renderQuotas(data);

    const active = data.refreshing || [];
    if (active.length > 0) {
      btn.disabled = true;
      btn.textContent = `Checking (${active.length})…`;
      quotaPollTimer = setTimeout(() => {
        void loadQuotas({ refresh: false, liveOverride });
      }, 650);
    } else {
      state.quotaLoading = false;
      btn.disabled = false;
      btn.textContent = "Check Quotas";
    }
  } catch (err) {
    if (seq < state.latestQuotasSeq) return;
    state.quotaLoading = false;
    btn.disabled = false;
    btn.textContent = "Check Quotas";
    showError(`Failed to load quota data: ${err.message}`);
  }
}

// ---------------------------------------------------------------------------
// Rendering: Header & Nodes
// ---------------------------------------------------------------------------
function renderSyncStatus(data) {
  const el = document.getElementById("sync-status");
  const ms = data.syncStats?.elapsedMs;
  const turns = data.totals?.turns ?? 0;
  const nodes = (data.nodes || []).length;
  el.innerHTML = `<span class="sync-full">${fmtExact(turns)}</span><span class="sync-short">${fmtCompact(turns)}</span> turns · ${nodes} node${nodes === 1 ? "" : "s"}${ms != null ? `<span class="sync-ms"> · synced ${Number(ms) || 0}ms</span>` : ""}`;
}

function renderNodeTabs(nodes) {
  const tablist = document.getElementById("node-tablist");
  const roles = new Set(nodes.map((n) => n.role));
  const tabs = [{ id: "all", label: "All Nodes", online: true }];

  // Offer dedicated PC and VPS tabs when roles exist, plus individual remote nodes
  for (const n of nodes) {
    tabs.push({ id: n.id, label: n.name, role: n.role, online: n.online });
  }
  const hostRole = state.dashboard?.settings?.nodeRole;
  if (hostRole !== "vps" && !roles.has("vps")) {
    tabs.push({ id: "__add_vps__", label: "+ Connect VPS", isAction: true });
  }

  tablist.innerHTML = tabs.map((t) => {
    if (t.isAction) {
      return `<button type="button" class="btn btn-sm btn-ghost" data-open-settings="1">${escapeHtml(t.label)}</button>`;
    }
    const sel = state.node === t.id;
    const dot = t.id === "all" ? "" : `<span class="dot ${t.online ? "dot-ok" : "dot-off"}" aria-hidden="true"></span>`;
    return `<button type="button" role="tab" data-node="${escapeHtml(t.id)}" aria-selected="${sel}">${dot}${escapeHtml(t.label)}</button>`;
  }).join("");
}

function renderNodeStrip(nodes) {
  const strip = document.getElementById("node-strip");
  if (!nodes.length) {
    strip.innerHTML = "";
    return;
  }
  strip.innerHTML = nodes.map((n) => {
    const statusDot = `<span class="dot ${n.online ? "dot-ok" : "dot-off"}"></span>`;
    const meta = n.online
      ? `${fmtExact(n.eventCount)} events${n.local ? "" : n.push ? ` · pushed ${formatLocalStamp(n.lastSyncAt)}` : n.latencyMs != null ? ` · ${n.latencyMs}ms` : ""}`
      : n.push
        ? `${fmtExact(n.eventCount)} events · last push ${formatLocalStamp(n.lastSyncAt)}`
        : `offline`;
    const err = n.error ? `<span class="node-chip-err" title="${escapeHtml(n.error)}">(${escapeHtml(n.error.slice(0, 48))})</span>` : "";
    return `
      <div class="node-chip">
        ${statusDot}
        <strong>${escapeHtml(n.name)}</strong>
        ${String(n.name).toLowerCase().includes(String(n.role).toLowerCase()) ? "" : `<span class="node-chip-role">${escapeHtml(n.role)}</span>`}
        <span class="node-chip-meta">${escapeHtml(meta)}</span>
        ${err}
      </div>
    `;
  }).join("");
}

// ---------------------------------------------------------------------------
// Rendering: Quotas (Dual-Ring Concentric Gauge + Reset Timers)
// ---------------------------------------------------------------------------
function renderDualRingSvg(weekly, fiveHour, expired = false) {
  const wLeft = allowanceLeft(weekly);
  const fLeft = allowanceLeft(fiveHour);
  if (expired || (wLeft === null && fLeft === null)) {
    const code = expired ? "Old" : "Est";
    return `
      <svg class="quota-ring tone-muted" viewBox="0 0 64 64" fill="none" aria-hidden="true">
        <circle cx="32" cy="32" r="26" stroke="currentColor" stroke-width="5.5" opacity="0.18"/>
        <circle cx="32" cy="32" r="17" stroke="currentColor" stroke-width="5.5" opacity="0.18"/>
        <text x="32" y="36" text-anchor="middle" fill="currentColor" font-size="11" font-weight="600">${code}</text>
      </svg>
    `;
  }
  const ringMarkup = [
    { left: wLeft, r: 26 },
    { left: fLeft, r: 17 },
  ].map(({ left, r }) => {
    if (left === null) return "";
    const tone = toneForLeft(left);
    return `
      <g class="${tone}" stroke="currentColor" stroke-width="5.5" stroke-linecap="round">
        <circle cx="32" cy="32" r="${r}" opacity="0.16"/>
        ${left > 0 ? `<circle cx="32" cy="32" r="${r}" pathLength="100" stroke-dasharray="${left} 100" transform="rotate(-90 32 32)"/>` : ""}
      </g>
    `;
  }).join("");
  return `<svg class="quota-ring" viewBox="0 0 64 64" fill="none" aria-hidden="true">${ringMarkup}</svg>`;
}

function renderAccountBar(account, billingKind) {
  const icon = billingKind === "api"
    ? `<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M9.5 2.5a3.5 3.5 0 1 0 2.48 5.98L14 10.5v2h-2v2h-2v-1.5l-1.5-1.5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/><circle cx="9.5" cy="5.5" r="1" fill="currentColor"/></svg>`
    : `<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><circle cx="8" cy="5.5" r="2.75" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M3 13.5c.6-2.2 2.5-3.5 5-3.5s4.4 1.3 5 3.5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>`;

  if (!account || !account.label) {
    return `
      <div class="quota-account-bar" title="Account identity will appear once checked by CLI">
        ${icon}
        <span class="meta-text">Account not detected yet</span>
      </div>
    `;
  }
  // "API / BYOK (...)" labels only repeat the badge and the provider stat below
  if (billingKind === "api" && account.label.startsWith("API / BYOK")) return "";
  const emailsTip = Array.isArray(account.emails) && account.emails.length ? account.emails.join(", ") : account.email;
  const fullTip = [emailsTip, account.org, account.authMode].filter(Boolean).join(" · ");
  const rawMode = account.org || account.authMode || "";
  const mode = billingKind === "api" && /^api/i.test(rawMode) ? "" : rawMode;
  return `
    <div class="quota-account-bar" title="${escapeHtml(fullTip || account.label)}">
      ${icon}
      <span class="quota-account-label">${escapeHtml(account.label)}</span>
      ${mode ? `<span class="quota-account-mode">${escapeHtml(mode)}</span>` : ""}
    </div>
  `;
}

function renderApiHarnessBody(p) {
  const ws = p.windowStats || {};
  const scopeLabel = ws.apiScope === "all" ? "All-time" : "30d";
  const provs = (ws.activeProviders || []).length ? ws.activeProviders.map(fmtProvider).join(", ") : "None recorded";
  return `
    <div class="api-card-metrics">
      <div class="api-stat">
        <span class="api-stat-label">${scopeLabel} spend (est.)</span>
        <span class="api-stat-val">${fmtUsd(ws.last30dCostUsd)}</span>
        <span class="api-stat-sub tabular">${fmtExact(ws.last30dTurns)} turns</span>
      </div>
      <div class="api-stat">
        <span class="api-stat-label">${scopeLabel} tokens</span>
        <span class="api-stat-val">${fmtCompact(ws.last30dTokens)}</span>
        <span class="api-stat-sub" title="${escapeHtml(provs)}">${escapeHtml(provs)}</span>
      </div>
    </div>
  `;
}

function renderWindowLine(label, win, ringType, muted = false, grouped = false) {
  const left = allowanceLeft(win);
  // Complement of the rounded value, so the pair always totals 100%
  const leftRounded = left === null ? null : Math.round(left);
  const used = left === null ? null : 100 - leftRounded;
  const tone = muted ? "tone-muted" : toneForLeft(left);
  const cd = formatResetCountdown(win?.resetsAt);
  const resetHtml = cd
    ? cd.due
      ? `<div class="win-reset ${muted ? "" : "win-reset-due"}">${muted ? "Last reset" : "Window elapsed · ready to refresh"} (<time datetime="${escapeHtml(win.resetsAt)}">${escapeHtml(cd.localTime)}</time>)</div>`
      : grouped
        ? `<div class="win-reset" title="${escapeHtml(cd.localTime)}">Resets in <strong>${escapeHtml(cd.text)}</strong></div>`
        : `<div class="win-reset">Resets in <strong>${escapeHtml(cd.text)}</strong> · <time datetime="${escapeHtml(win.resetsAt)}">${escapeHtml(cd.localTime)}</time></div>`
    : "";
  // With several groups, each main ring shows the tightest one: name it beside the window label
  const scope = grouped && win?.meter ? `<span class="win-scope">· ${escapeHtml(humanizeModelSlugs(win.meter))}</span>` : "";
  const meterHtml = !grouped && win?.meter ? `<div class="win-meter">${escapeHtml(win.meter)}</div>` : "";

  return `
    <div class="win-row">
      <div class="win-top">
        <span class="win-label">
          <span class="ring-key ${ringType === "outer" ? "ring-key-outer" : "ring-key-inner"} ${tone}"></span>
          ${escapeHtml(label)}
          ${scope}
        </span>
        <span class="win-pct">
          ${used !== null ? `${leftRounded}% left · ${used}% used` : "Not reported"}
        </span>
      </div>
      ${meterHtml}
      ${resetHtml}
    </div>
  `;
}

function renderExtraRow(ex, expired) {
  const left = typeof ex.usedPercent === "number" ? Math.round(Math.min(100, Math.max(0, 100 - ex.usedPercent))) : null;
  const tone = expired ? "tone-muted" : toneForLeft(left);
  return `
    <div class="mini-bar-row">
      <span title="${escapeHtml(ex.label)}">${escapeHtml(humanizeModelSlugs(ex.label).slice(0, 18))}</span>
      <div class="meter-track ${tone}"><div class="meter-fill" style="width:${left ?? 0}%"></div></div>
      <span class="tabular">${left === null ? "Not reported" : `${left}% left`}</span>
    </div>
  `;
}

function renderQuotas(payload) {
  const grid = document.getElementById("quota-grid");
  const sub = document.getElementById("quota-subtitle");
  const fetchedEl = document.getElementById("quota-fetched-at");

  sub.textContent = payload.liveProbesEnabled
    ? "Live CLI limits with local log fallback"
    : "Local log estimates only · live checks are off";
  fetchedEl.textContent = payload.fetchedAt ? `Updated ${formatLocalStamp(payload.fetchedAt)}` : "";

  const providers = payload.providers || [];
  if (!providers.length) {
    grid.innerHTML = `<div class="card empty-state">No agents detected on this node filter.</div>`;
    return;
  }

  const showNodeBadge = state.node === "all" && (payload.nodes?.length || 0) > 1;

  grid.innerHTML = providers.map((p) => {
    const isApiCard = p.billingKind === "api";
    const sourceText = p.source === "live_cli"
      ? "Live CLI"
      : p.source === "cached_cli"
        ? "Cached CLI"
        : isApiCard
          ? ""
          : p.source === "local_log" ? "Local log" : "Local est.";
    const srcBadge = sourceText ? `<span class="meta-text">${sourceText}</span>` : "";
    // API / BYOK cards carry exactly one billing label
    const byokBadge = isApiCard ? `<span class="badge">API / BYOK</span>` : "";
    const checkingBadge = p.refreshing ? `<span class="badge badge-checking">Checking…</span>` : "";
    const showPlan = p.plan
      && p.plan.toLowerCase() !== p.name.toLowerCase()
      && !(isApiCard && /^(api|omp cache)/i.test(p.plan));
    const planBadge = showPlan ? `<span class="quota-plan">${escapeHtml(p.plan)}</span>` : "";
    const nodeBadge = showNodeBadge ? `<span class="badge">${escapeHtml(p.nodeRole.toUpperCase())}</span>` : "";

    const weeklyLeft = allowanceLeft(p.weekly);
    const fiveHourShown = weeklyLeft === 0 && p.fiveHour?.available
      ? { ...p.fiveHour, usedPercent: 100, remainingPercent: 0 }
      : p.fiveHour;

    const isExpired = Boolean(p.expiredSnapshot);
    const mainBodyHtml = isApiCard
      ? renderApiHarnessBody(p)
      : `
        <div class="quota-body">
          ${renderDualRingSvg(p.weekly, fiveHourShown, isExpired)}
          <div class="quota-windows">
            ${renderWindowLine("Weekly", p.weekly, "outer", isExpired, p.groups?.length > 0)}
            ${renderWindowLine("5-hour", fiveHourShown, "inner", isExpired, p.groups?.length > 0)}
          </div>
        </div>
      `;

    const groupsHtml = (!isApiCard && p.groups && p.groups.length > 0)
      ? `<div class="quota-groups">
          ${p.groups.map((g) => {
            const bars = [
              { lbl: "5h", w: g.fiveHour },
              { lbl: "7d", w: g.weekly },
            ].filter((x) => x.w && x.w.available);
            const gExtra = (g.extra || []).slice(0, 2);
            if (!bars.length && !gExtra.length) return "";
            const cells = [
              { lbl: "5h", w: g.fiveHour },
              { lbl: "7d", w: g.weekly },
            ].map(({ lbl, w }) => {
              if (!w?.available) return `<span></span>`;
              const left = allowanceLeft(w);
              const leftRounded = left === null ? null : Math.round(left);
              const tone = isExpired ? "tone-muted" : toneForLeft(left);
              const cd = formatResetCountdown(w.resetsAt);
              const reset = !cd ? "" : cd.due ? " · window elapsed" : ` · resets in ${cd.text}`;
              const value = leftRounded === null ? "n/a" : `${leftRounded}%`;
              return `
                <div class="group-meter" title="${escapeHtml(`${lbl}: ${value} left${reset}`)}">
                  <span>${lbl}</span>
                  <div class="meter-track ${tone}" role="meter" aria-label="${escapeHtml(g.name)} ${lbl} remaining" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${leftRounded ?? 0}" aria-valuetext="${escapeHtml(`${value} left${reset}`)}">
                    <div class="meter-fill" style="width:${leftRounded ?? 0}%"></div>
                  </div>
                  <span class="tabular">${value}</span>
                </div>
              `;
            }).join("");
            return `
              <div class="quota-group-block">
                <div class="quota-group-line">
                  <div class="quota-group-id">
                    <span class="quota-group-name">${escapeHtml(humanizeModelSlugs(g.name))}</span>
                    ${g.account ? `<span class="quota-group-acc" title="${escapeHtml(g.account)}">${escapeHtml(g.account)}</span>` : ""}
                  </div>
                  ${cells}
                </div>
                ${gExtra.map((ex) => renderExtraRow(ex, isExpired)).join("")}
              </div>
            `;
          }).join("")}
        </div>`
      : "";

    const extraHtml = (!isApiCard && !(p.groups && p.groups.length > 0) && p.extra && p.extra.length > 0)
      ? `<div class="quota-groups">
          ${p.extra.slice(0, 3).map((ex) => renderExtraRow(ex, isExpired)).join("")}
        </div>`
      : "";

    const ws = p.windowStats || {};
    const topModels = Array.isArray(ws.topModels) ? ws.topModels.slice(0, 3) : [];
    const activeModelsHtml = topModels.length > 0
      ? `<div class="quota-models" aria-label="Active models">
          ${topModels.map((m) => `<button type="button" class="quota-model-chip" data-filter-model="${escapeHtml(String(m.model).toLowerCase())}" title="Filter dashboard by ${escapeHtml(m.model)} (${fmtCompact(m.tokens)} tokens · ${fmtExact(m.turns)} turns)">${modelHtml(m.model)}</button>`).join("")}
        </div>`
      : "";
    const staleHtml = p.staleError ? `<div class="quota-stale-warn"><svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M8 2 14.5 13.5h-13ZM8 6.5v3.2M8 11.6v.1" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg><span>${escapeHtml(p.staleError)}</span></div>` : "";
    // The generic "API-based usage" note repeats the badge and the model chips
    const showNote = p.note && !(isApiCard && p.note.startsWith("API-based usage"));
    const noteHtml = showNote ? `<div class="quota-note">${escapeHtml(humanizeModelSlugs(p.note))}</div>` : "";
    const creditsHtml = p.codexCredits ? `<div class="quota-note">Extra credits available</div>` : "";

    return `
      <article class="card quota-card">
        <div class="quota-card-head">
          <div class="quota-title-wrap">
            <span class="quota-title">${escapeHtml(p.name)}</span>
            ${planBadge}
            ${nodeBadge}
          </div>
          <div class="quota-head-right">
            ${checkingBadge}
            ${srcBadge}
            ${byokBadge}
          </div>
        </div>

        ${renderAccountBar(p.account, p.billingKind)}
        ${mainBodyHtml}
        ${creditsHtml}
        ${groupsHtml}
        ${extraHtml}
        ${staleHtml}
        ${noteHtml}
        ${activeModelsHtml}

        <div class="quota-foot">
          <span>5h burn <strong class="tabular">${fmtCompact(ws.last5hTokens)}</strong> · <span class="tabular">${fmtUsd(ws.last5hCostUsd)}</span></span>
          <span>7d <strong class="tabular">${fmtCompact(ws.last7dTokens)}</strong> · <span class="tabular">${fmtUsd(ws.last7dCostUsd)}</span></span>
        </div>
      </article>
    `;
  }).join("");
}

// ---------------------------------------------------------------------------
// Rendering: KPI Tiles, Budget & PC/VPS Split
// ---------------------------------------------------------------------------
function renderKpis(totals, budget, byNode) {
  const grid = document.getElementById("kpi-grid");
  const allIn = totals.allInputTokens || 0;
  const cacheWritePct = allIn > 0 ? ((totals.cacheWriteTokens / allIn) * 100).toFixed(1) : "0.0";
  const reasonPct = totals.outputTokens > 0 ? ((totals.reasoningTokens / totals.outputTokens) * 100).toFixed(1) : "0.0";

  const tiles = [
    {
      label: "Total tokens",
      value: fmtCompact(totals.totalTokens),
      title: `${fmtExact(totals.totalTokens)} tokens`,
      notes: [
        `${fmtExact(totals.turns)} turns · ${fmtExact(totals.sessions)} sessions`,
        `${fmtExact(totals.projects)} active project${totals.projects === 1 ? "" : "s"}`,
      ],
    },
    {
      label: "Input tokens",
      value: fmtCompact(allIn),
      title: `${fmtExact(allIn)} total input (${fmtExact(totals.inputTokens)} fresh)`,
      notes: [
        `${totals.cacheHitPercent}% cache reads (${fmtCompact(totals.cacheReadTokens)})`,
        totals.cacheWriteTokens > 0 ? `${cacheWritePct}% cache writes (${fmtCompact(totals.cacheWriteTokens)})` : `${fmtCompact(totals.inputTokens)} fresh uncached`,
      ],
    },
    {
      label: "Output tokens",
      value: fmtCompact(totals.outputTokens),
      title: `${fmtExact(totals.outputTokens)} output tokens`,
      notes: [
        totals.reasoningTokens > 0 ? `${reasonPct}% reasoning (${fmtCompact(totals.reasoningTokens)})` : "Standard generation",
      ],
    },
    {
      label: "Estimated spending",
      value: fmtUsd(totals.totalCostUsd),
      title: `API billed: ${fmtUsd(totals.billedCostUsd)} · Plan equivalent: ${fmtUsd(totals.planEquivalentUsd)}`,
      notes: [
        `Plan-equiv: ${fmtUsd(totals.planEquivalentUsd)} · API billed: ${fmtUsd(totals.billedCostUsd)}`,
        totals.unpricedTurns > 0 ? `${fmtExact(totals.unpricedTurns)} unpriced turns` : "All active models priced",
      ],
    },
  ];

  grid.innerHTML = tiles.map((t) => `
    <div class="kpi-tile">
      <span class="kpi-label">${escapeHtml(t.label)}</span>
      <span class="kpi-value" title="${escapeHtml(t.title)}">${escapeHtml(t.value)}</span>
      <div class="kpi-notes">
        ${t.notes.map((n) => `<span>${escapeHtml(n)}</span>`).join("")}
      </div>
    </div>
  `).join("");

  // Budget bar
  const bWrap = document.getElementById("budget-bar-container");
  const items = [];
  if (budget?.monthly?.limitUsd) items.push({ title: "Monthly spend budget (month to date)", ...budget.monthly });
  if (budget?.daily?.limitUsd) items.push({ title: "Daily spend budget (today)", ...budget.daily });

  if (!items.length) {
    bWrap.hidden = true;
    bWrap.innerHTML = "";
  } else {
    bWrap.hidden = false;
    bWrap.innerHTML = `
      <div class="card budget-card">
        ${items.map((b) => {
          const cls = b.state === "reached" ? "budget-reached" : b.state === "near" ? "budget-near" : "budget-under";
          const pct = Number(b.percent);
          const barPct = Number.isFinite(pct) ? Math.min(100, Math.max(0, pct)) : 0;
          const rawPct = Number(b.rawPercent ?? b.percent);
          const shownPct = Number.isFinite(rawPct) ? rawPct : 0;
          return `
            <div class="budget-item">
              <div class="budget-top">
                <span><strong>${escapeHtml(b.title)}</strong></span>
                <span class="tabular">${fmtUsd(b.spentUsd)} of ${fmtUsd(b.limitUsd)} (${shownPct}%)</span>
              </div>
              <div class="budget-bar" role="meter" aria-label="${escapeHtml(b.title)}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(barPct)}">
                <div class="budget-fill ${cls}" style="width:${barPct}%"></div>
              </div>
            </div>
          `;
        }).join("")}
      </div>
    `;
  }

  // PC vs VPS comparison strip when viewing All Nodes with >= 2 nodes
  const splitEl = document.getElementById("node-split-container");
  if (state.node === "all" && byNode && byNode.length > 1) {
    const grand = byNode.reduce((acc, n) => acc + n.totalTokens, 0);
    splitEl.hidden = false;
    splitEl.innerHTML = `
      <div class="card node-split-card">
        <span class="meta-text">Device split</span>
        ${byNode.map((n, i) => {
          const pct = grand > 0 ? ((n.totalTokens / grand) * 100).toFixed(1) : "0.0";
          return `
            <div class="node-split-item tabular">
              <span class="swatch" style="background:${SERIES_COLORS[i % SERIES_COLORS.length]}"></span>
              <strong>${escapeHtml(n.name)}</strong>
              <span>${fmtCompact(n.totalTokens)} (${pct}%)</span>
              <span class="meta-text">${fmtUsd(n.costUsd)}</span>
            </div>
          `;
        }).join("")}
      </div>
    `;
  } else {
    splitEl.hidden = true;
    splitEl.innerHTML = "";
  }
}

// ---------------------------------------------------------------------------
// Rendering: Models Used & Distribution (Donut + Provider Mix + Composition)
// ---------------------------------------------------------------------------
function setModelFilter(modelKey) {
  const next = (modelKey || "all").toLowerCase();
  state.model = state.model === next && next !== "all" ? "all" : next;
  const sel = document.getElementById("select-model");
  if (sel) sel.value = state.model;
  void loadDashboard();
}

function renderModelInsights(byModel, byProvider, availableModels) {
  // Colours come from the unfiltered model list so click-filtering never repaints
  modelColorMap = familyColors(availableModels, (m) => m.key, (m) => modelFamily(m.key));

  // 1. Sync Model Filter dropdown & active clear chip
  const sel = document.getElementById("select-model");
  if (sel) {
    const opts = [
      `<option value="all">All models (${availableModels.length})</option>`,
      ...availableModels.map((m) => `<option value="${escapeHtml(m.key)}" title="${escapeHtml(m.name)}">${escapeHtml(modelText(m.name))}</option>`),
    ];
    sel.innerHTML = opts.join("");
    if (state.model !== "all" && !availableModels.some((m) => m.key === state.model)) {
      state.model = "all";
    }
    sel.value = state.model;
  }

  const clearBtn = document.getElementById("btn-clear-model-filter");
  const clearLbl = document.getElementById("active-model-filter-label");
  if (state.model !== "all") {
    const matched = availableModels.find((m) => m.key === state.model);
    const rawName = matched ? matched.name : state.model;
    clearLbl.textContent = `Model: ${modelText(rawName)}`;
    clearBtn.title = `Clear filter: ${rawName}`;
    clearBtn.hidden = false;
  } else {
    clearBtn.hidden = true;
  }

  const donutStage = document.getElementById("model-donut-stage");
  const donutMeta = document.getElementById("model-donut-meta");
  const providerStage = document.getElementById("provider-mix-stage");
  const barsList = document.getElementById("model-bars-list");

  const isCost = state.metric === "cost";
  const valOf = (m) => (isCost ? Number(m.costUsd || 0) : Number(m.totalTokens || 0));
  const fmtMetric = (v) => (isCost ? fmtUsd(v) : fmtCompact(v));

  const ranked = [...byModel].sort((a, b) => valOf(b) - valOf(a) || b.totalTokens - a.totalTokens);
  const totalVal = ranked.reduce((acc, m) => acc + valOf(m), 0);

  donutMeta.textContent = `${ranked.length} active model${ranked.length === 1 ? "" : "s"}`;

  if (!ranked.length || totalVal <= 0) {
    donutStage.innerHTML = `<div class="empty-state" style="grid-column:1/-1;padding:28px 12px">No model activity in this window.</div>`;
    providerStage.innerHTML = "";
    barsList.innerHTML = `<div class="empty-state" style="padding:28px 12px">No model usage recorded for this filter.</div>`;
    return;
  }

  // 2. Build Donut Slices (Top 6 + Other)
  const topSix = ranked.slice(0, DONUT_SLICES);
  const restModels = ranked.slice(DONUT_SLICES);
  const otherVal = restModels.reduce((acc, m) => acc + valOf(m), 0);

  const slices = topSix
    .map((m) => ({
      key: m.key,
      label: modelText(m.name),
      html: modelHtml(m.name),
      raw: m.name,
      val: valOf(m),
      pct: totalVal > 0 ? (valOf(m) / totalVal) * 100 : 0,
      color: modelColor(m.key),
      isOther: false,
    }))
    .filter((s) => s.val > 0);

  if (otherVal > 0) {
    slices.push({
      key: "__other__",
      label: `Other (${restModels.length})`,
      html: `<span class="model-name">Other (${restModels.length})</span>`,
      raw: restModels.map((m) => m.name).join(", "),
      val: otherVal,
      pct: (otherVal / totalVal) * 100,
      color: OTHER_COLOR,
      isOther: true,
    });
  }

  let offsetAcc = 0;
  const radius = 68;
  const circlesSvg = slices.map((s, idx) => {
    // Small gap keeps neighbouring shades of one family distinct
    const dash = Math.max(0.4, slices.length > 1 ? s.pct - 0.5 : s.pct);
    const segOffset = -offsetAcc;
    offsetAcc += s.pct;
    const isSelected = state.model !== "all" && state.model === s.key;
    const isDimmed = state.model !== "all" && state.model !== s.key;
    return `
      <circle
        class="donut-slice${isSelected ? " is-active" : ""}${isDimmed ? " is-dimmed" : ""}"
        data-slice-idx="${idx}"
        data-model-key="${escapeHtml(s.key)}"
        cx="92" cy="92" r="${radius}"
        fill="none"
        stroke="${s.color}"
        stroke-width="19"
        pathLength="100"
        stroke-dasharray="${dash.toFixed(2)} 100"
        stroke-dashoffset="${segOffset.toFixed(2)}"
        transform="rotate(-90 92 92)"
      ><title>${escapeHtml(s.raw)}: ${fmtMetric(s.val)} (${s.pct.toFixed(1)}%)</title></circle>
    `;
  }).join("");

  const activeSlice = state.model !== "all" ? slices.find((s) => s.key === state.model) : null;
  const defaultCenterVal = activeSlice ? fmtMetric(activeSlice.val) : fmtMetric(totalVal);
  const defaultCenterLbl = activeSlice
    ? activeSlice.label
    : `${ranked.length} model${ranked.length === 1 ? "" : "s"}`;
  const defaultCenterSub = activeSlice ? `${activeSlice.pct.toFixed(1)}%` : "";

  donutStage.innerHTML = `
    <div class="donut-wrap">
      <svg class="donut-svg" viewBox="0 0 184 184" role="img" aria-label="Model share donut chart">
        <circle cx="92" cy="92" r="${radius}" fill="none" stroke="var(--surface-subtle)" stroke-width="19"/>
        ${circlesSvg}
      </svg>
      <div class="donut-center">
        <span class="donut-center-val" id="donut-center-val">${escapeHtml(defaultCenterVal)}</span>
        <span class="donut-center-lbl" id="donut-center-lbl">${escapeHtml(defaultCenterLbl)}</span>
        <span class="donut-center-sub" id="donut-center-sub">${escapeHtml(defaultCenterSub)}</span>
      </div>
    </div>
    <div class="donut-legend">
      ${slices.map((s, idx) => `
        <button
          type="button"
          class="donut-legend-row${s.isOther ? " is-other" : ""}"
          data-slice-idx="${idx}"
          data-model-key="${escapeHtml(s.key)}"
          aria-pressed="${state.model === s.key}"
          ${s.isOther ? "disabled" : ""}
        >
          <span class="swatch" style="background:${s.color}"></span>
          <span class="donut-legend-name" title="${escapeHtml(s.raw)}">${s.html}</span>
          <span class="donut-legend-val">${escapeHtml(fmtMetric(s.val))}</span>
          <span class="donut-legend-pct">${s.pct.toFixed(1)}%</span>
        </button>
      `).join("")}
    </div>
  `;

  // Dynamic hover preview inside donut center + click-to-filter
  const cVal = document.getElementById("donut-center-val");
  const cLbl = document.getElementById("donut-center-lbl");
  const cSub = document.getElementById("donut-center-sub");
  donutStage.querySelectorAll("[data-slice-idx]").forEach((el) => {
    const s = slices[Number(el.dataset.sliceIdx)];
    if (!s) return;
    el.addEventListener("pointerenter", () => {
      cVal.textContent = fmtMetric(s.val);
      cLbl.textContent = s.label;
      cSub.textContent = `${s.pct.toFixed(1)}%`;
    });
    el.addEventListener("pointerleave", () => {
      cVal.textContent = defaultCenterVal;
      cLbl.textContent = defaultCenterLbl;
      cSub.textContent = defaultCenterSub;
    });
    if (!s.isOther) {
      el.addEventListener("click", () => setModelFilter(s.key));
    }
  });

  // 3. Provider Concentration Strip
  const provVal = (p) => (isCost ? Number(p.costUsd || 0) : Number(p.totalTokens || 0));
  const provSorted = [...byProvider].sort((a, b) => provVal(b) - provVal(a));
  const provTotal = provSorted.reduce((acc, p) => acc + provVal(p), 0);
  // Shade order follows provider name so it holds still when the metric changes
  const provColors = familyColors(
    [...provSorted].sort((a, b) => String(a.provider).localeCompare(String(b.provider))),
    (p) => p.provider,
    (p) => providerFamily(p.provider),
  );
  if (provSorted.length > 0 && provTotal > 0) {
    providerStage.innerHTML = `
      <div class="provider-mix-head">
        <span><strong>Provider mix</strong> ${isCost ? "by spend" : "by tokens"}</span>
        <span>${provSorted.length} provider${provSorted.length === 1 ? "" : "s"}</span>
      </div>
      <div class="provider-bar" role="img" aria-label="Provider usage distribution">
        ${provSorted.map((p) => {
          const pct = (provVal(p) / provTotal) * 100;
          if (pct <= 0) return "";
          const col = provColors.get(p.provider);
          return `<div class="provider-bar-seg" style="width:${pct.toFixed(2)}%;background:${col}" title="${escapeHtml(fmtProvider(p.provider))}: ${fmtMetric(provVal(p))} (${pct.toFixed(1)}%)"></div>`;
        }).join("")}
      </div>
      <div class="provider-legend">
        ${provSorted.slice(0, 5).map((p) => {
          const pct = (provVal(p) / provTotal) * 100;
          const col = provColors.get(p.provider);
          return `
            <span class="provider-legend-item">
              <span class="swatch" style="background:${col}"></span>
              <strong>${escapeHtml(fmtProvider(p.provider))}</strong>
              <span>${pct.toFixed(1)}% · ${fmtExact(p.modelsCount)} model${Number(p.modelsCount) === 1 ? "" : "s"}</span>
            </span>
          `;
        }).join("")}
      </div>
    `;
  } else {
    providerStage.innerHTML = "";
  }

  // 4. Ranked Top Models & Token Composition Bars
  const visibleCount = state.showAllModels ? ranked.length : Math.min(6, ranked.length);
  const shownModels = ranked.slice(0, visibleCount);
  const maxMetric = Math.max(...shownModels.map(valOf), 1e-6);

  barsList.innerHTML = shownModels.map((m) => {
    const primaryVal = valOf(m);
    const sharePct = totalVal > 0 ? (primaryVal / totalVal) * 100 : 0;
    const barScalePct = Math.max(4, (primaryVal / maxMetric) * 100);
    const totTok = Math.max(1, m.totalTokens || 0);
    const freshPct = (m.inputTokens / totTok) * 100;
    const cacheReadPct = (m.cacheReadTokens / totTok) * 100;
    const cacheWritePct = (m.cacheWriteTokens / totTok) * 100;
    const outPct = (m.outputTokens / totTok) * 100;
    const swatch = modelColor(m.key);
    const compTitle = `Fresh: ${fmtExact(m.inputTokens)} · Cache read: ${fmtExact(m.cacheReadTokens)} · Cache write: ${fmtExact(m.cacheWriteTokens)} · Output: ${fmtExact(m.outputTokens)}`;
    const primaryLabel = isCost ? fmtUsd(m.costUsd) : fmtCompact(m.totalTokens);
    const secondaryLabel = isCost ? fmtCompact(m.totalTokens) : fmtUsd(m.costUsd);

    return `
      <button
        type="button"
        class="model-bar-item"
        data-model-filter="${escapeHtml(m.key)}"
        aria-pressed="${state.model === m.key}"
        title="Click to filter dashboard by ${escapeHtml(m.name)}"
      >
        <div class="model-bar-top">
          <div class="model-bar-label">
            <span class="swatch" style="background:${swatch}"></span>
            ${modelHtml(m.name)}
            ${m.subtitle ? `<span class="model-bar-provider">${escapeHtml(fmtProvider(m.subtitle))}</span>` : ""}
          </div>
          <div class="model-bar-nums">
            <strong>${escapeHtml(primaryLabel)}</strong>
            <span class="meta-text">${escapeHtml(secondaryLabel)}</span>
            <span class="meta-text">${sharePct.toFixed(1)}%</span>
          </div>
        </div>
        <div class="model-comp-track" title="${escapeHtml(compTitle)}">
          <div class="model-comp-fill" style="width:${barScalePct.toFixed(1)}%">
            ${cacheReadPct > 0 ? `<div class="model-comp-seg comp-cache-read" style="width:${cacheReadPct.toFixed(2)}%"></div>` : ""}
            ${cacheWritePct > 0 ? `<div class="model-comp-seg comp-cache-write" style="width:${cacheWritePct.toFixed(2)}%"></div>` : ""}
            ${freshPct > 0 ? `<div class="model-comp-seg comp-fresh" style="width:${freshPct.toFixed(2)}%"></div>` : ""}
            ${outPct > 0 ? `<div class="model-comp-seg comp-output" style="width:${outPct.toFixed(2)}%"></div>` : ""}
          </div>
        </div>
        <div class="model-bar-meta">
          <span>${fmtExact(m.turns)} turns · ${fmtCompact(m.avgTokensPerTurn || 0)}/turn</span>
          <span>${Number(m.cacheHitPercent) || 0}% cache hit · ${fmtCompact(m.outputTokens)} out</span>
        </div>
      </button>
    `;
  }).join("") + (ranked.length > 6
    ? `<div class="model-expand-wrap">
        <button type="button" class="btn btn-sm btn-ghost" id="btn-toggle-all-models">
          ${state.showAllModels ? "Show top 6" : `Show all ${ranked.length} models`}
        </button>
      </div>`
    : "");

  barsList.querySelectorAll("[data-model-filter]").forEach((btn) => {
    btn.addEventListener("click", () => setModelFilter(btn.dataset.modelFilter));
  });
  document.getElementById("btn-toggle-all-models")?.addEventListener("click", () => {
    state.showAllModels = !state.showAllModels;
    if (state.dashboard) {
      renderModelInsights(state.dashboard.byModel || [], state.dashboard.byProvider || [], state.dashboard.availableModels || []);
    }
  });
}

// ---------------------------------------------------------------------------
// Rendering: Interactive Stacked SVG Bar Chart (Zero external chart library)
// ---------------------------------------------------------------------------
/** Tell apart series whose raw IDs format to the same display name. */
function seriesQualifiers(series) {
  const count = (list) => list.reduce((acc, v) => acc.set(v, (acc.get(v) || 0) + 1), new Map());
  const names = series.map((s) => modelText(s.label));
  const prefixes = series.map((s) => String(s.label).split("/").slice(0, -1).join("/"));
  const nameCount = count(names);
  const pairCount = count(names.map((n, i) => `${n}|${prefixes[i]}`));
  const qualifiers = new Map(series.flatMap((s, i) => {
    if (nameCount.get(names[i]) < 2) return [];
    const unique = prefixes[i] && pairCount.get(`${names[i]}|${prefixes[i]}`) === 1;
    return [[s.key, unique ? prefixes[i] : s.key]];
  }));
  // A prefix can equal another member's raw key: then the whole group shows raw keys
  for (const name of new Set(names)) {
    const group = series.filter((s, i) => names[i] === name && qualifiers.has(s.key));
    if (new Set(group.map((s) => qualifiers.get(s.key))).size < group.length) {
      group.forEach((s) => qualifiers.set(s.key, s.key));
    }
  }
  return qualifiers;
}

function renderChart(periods) {
  const stage = document.getElementById("chart-stage");
  const legend = document.getElementById("chart-legend");
  const tooltip = document.getElementById("chart-tooltip");
  tooltip.hidden = true;

  const series = periods?.series || [];
  const buckets = periods?.buckets || [];
  const interval = periods?.interval || "day";
  const isCost = state.metric === "cost";
  const groupBy = state.dashboard?.filters?.groupBy || state.groupBy;
  const colors = series.map((s, idx) => seriesColor(s.key, idx, groupBy));
  const qualifiers = groupBy === "model" ? seriesQualifiers(series) : new Map();
  const labelHtml = (s) => {
    if (groupBy !== "model") return escapeHtml(s.label);
    const q = qualifiers.get(s.key);
    return `${modelHtml(s.label)}${q ? `<span class="meta-text">${escapeHtml(q)}</span>` : ""}`;
  };

  const hasOther = buckets.some((b) => (isCost ? b.otherCostUsd : b.otherTokens) > 0);
  legend.innerHTML = [
    ...series.map((s, idx) => `<span class="legend-item" title="${escapeHtml(s.label)}"><span class="swatch" style="background:${colors[idx]}"></span>${labelHtml(s)}</span>`),
    ...(hasOther ? [`<span class="legend-item"><span class="swatch" style="background:${OTHER_COLOR}"></span>Other</span>`] : []),
  ].join("");

  if (!buckets.length || buckets.every((b) => (isCost ? b.totalCostUsd : b.totalTokens) === 0)) {
    stage.innerHTML = `<div class="empty-state">No usage events in this time window.</div>`;
    return;
  }

  // Draw at the real pixel width so axis text is never stretched
  chartWidth = Math.round(stage.clientWidth) || 960;
  const width = Math.max(260, chartWidth);
  const height = 236;
  const padL = isCost ? 68 : 48;
  const padR = 18;
  const padT = 12;
  const padB = 28;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  const maxVal = Math.max(...buckets.map((b) => (isCost ? b.totalCostUsd : b.totalTokens)), 1e-6);
  const yTicks = [0, 0.25, 0.5, 0.75, 1];

  const barStep = plotW / buckets.length;
  const barW = Math.max(2, Math.min(28, barStep * 0.64));
  const labelStride = Math.max(1, Math.ceil(buckets.length / Math.max(2, Math.floor(plotW / 76))));
  const lastIdx = buckets.length - 1;

  const gridLines = yTicks.map((frac) => {
    const y = padT + plotH * (1 - frac);
    const val = maxVal * frac;
    const lbl = isCost ? fmtUsd(val) : fmtCompact(val);
    return `
      <line x1="${padL}" y1="${y}" x2="${width - padR}" y2="${y}" class="chart-grid-line"/>
      <text x="${padL - 8}" y="${y + 4}" text-anchor="end" class="chart-axis-text">${escapeHtml(lbl)}</text>
    `;
  }).join("");

  const barsSvg = buckets.map((b, i) => {
    const cx = padL + i * barStep + barStep / 2;
    const x = cx - barW / 2;
    let yCursor = padT + plotH;
    const rects = [];

    const segs = [
      ...series.map((s, si) => ({
        val: isCost ? (b.costUsd?.[s.key] || 0) : (b.tokens?.[s.key] || 0),
        color: colors[si],
      })),
      ...(hasOther ? [{ val: isCost ? b.otherCostUsd : b.otherTokens, color: OTHER_COLOR }] : []),
    ];

    for (const seg of segs) {
      if (seg.val <= 0) continue;
      const h = Math.max(1, (seg.val / maxVal) * plotH);
      yCursor -= h;
      rects.push(`<rect x="${x.toFixed(1)}" y="${yCursor.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" fill="${seg.color}"/>`);
    }

    // Always label the latest bucket, and drop any neighbour that would collide
    const showLabel = i === lastIdx || (i % labelStride === 0 && lastIdx - i >= labelStride * 0.75);
    const xLabel = showLabel
      ? `<text x="${cx.toFixed(1)}" y="${height - 6}" text-anchor="middle" class="chart-axis-text">${escapeHtml(formatBucketLabel(b.start, interval))}</text>`
      : "";

    return `
      <g>
        ${rects.join("")}
        <rect class="chart-bar-hit" data-bidx="${i}" x="${(padL + i * barStep).toFixed(1)}" y="${padT}" width="${barStep.toFixed(1)}" height="${plotH}"/>
        ${xLabel}
      </g>
    `;
  }).join("");

  stage.innerHTML = `<svg class="chart-svg" viewBox="0 0 ${width} ${height}" role="img" aria-label="Token and spend history bar chart">${gridLines}${barsSvg}</svg>`;

  // Hover tooltip
  const cardRect = () => stage.closest(".chart-card").getBoundingClientRect();
  stage.querySelectorAll(".chart-bar-hit").forEach((rect) => {
    rect.addEventListener("pointerenter", (ev) => {
      const b = buckets[Number(rect.dataset.bidx)];
      if (!b) return;
      const rows = [
        ...series.map((s, si) => ({
          html: labelHtml(s),
          color: colors[si],
          val: isCost ? (b.costUsd?.[s.key] || 0) : (b.tokens?.[s.key] || 0),
        })),
        ...(hasOther ? [{ html: "Other", color: OTHER_COLOR, val: isCost ? b.otherCostUsd : b.otherTokens }] : []),
      ].filter((r) => r.val > 0);

      tooltip.innerHTML = `
        <div class="tooltip-title">${escapeHtml(formatBucketLabel(b.start, interval))} (${fmtExact(b.turns)} turns)</div>
        ${rows.map((r) => `
          <div class="tooltip-row">
            <span class="legend-item"><span class="swatch" style="background:${r.color}"></span>${r.html}</span>
            <span class="tabular">${isCost ? fmtUsd(r.val) : fmtCompact(r.val)}</span>
          </div>
        `).join("")}
        <div class="tooltip-row tooltip-total">
          <span>Total</span>
          <span class="tabular">${isCost ? fmtUsd(b.totalCostUsd) : fmtCompact(b.totalTokens)}</span>
        </div>
      `;
      tooltip.hidden = false;
      positionTooltip(ev, tooltip, cardRect());
    });
    rect.addEventListener("pointermove", (ev) => positionTooltip(ev, tooltip, cardRect()));
    rect.addEventListener("pointerleave", () => { tooltip.hidden = true; });
  });
}

let chartWidth = 0;
new ResizeObserver(([entry]) => {
  const next = Math.round(entry.contentRect.width);
  if (next && state.dashboard && Math.abs(next - chartWidth) > 4) renderChart(state.dashboard.periods);
}).observe(document.getElementById("chart-stage"));

function positionTooltip(ev, tooltip, box) {
  const relX = ev.clientX - box.left;
  const relY = ev.clientY - box.top;
  const left = relX + 14 + tooltip.offsetWidth > box.width ? Math.max(8, relX - tooltip.offsetWidth - 14) : relX + 14;
  const top = Math.max(8, Math.min(box.height - tooltip.offsetHeight - 8, relY - 12));
  tooltip.style.left = `${left}px`;
  tooltip.style.top = `${top}px`;
}

// ---------------------------------------------------------------------------
// Rendering: Sortable Breakdown Table
// ---------------------------------------------------------------------------
const GROUP_TITLES = {
  project: "Projects",
  agent: "AI agents",
  model: "Models",
  node: "Nodes (PC / VPS)",
};

function renderTable(groups, totals) {
  // Label rows by the grouping the data was fetched with
  const groupBy = state.dashboard?.filters?.groupBy || state.groupBy;
  const displayName = (g) => (groupBy === "model" ? modelText(g.name) : g.name);
  document.getElementById("table-title").textContent = GROUP_TITLES[groupBy] || "Breakdown";
  document.getElementById("table-meta").textContent = `${groups.length} row${groups.length === 1 ? "" : "s"}`;

  const tbody = document.getElementById("breakdown-tbody");
  if (!groups.length) {
    tbody.innerHTML = `<tr><td colspan="9"><div class="empty-state">No matching records for the current filter.</div></td></tr>`;
    return;
  }

  // Preserve top-5 chart swatch index by server rank (default spend order)
  const swatchMap = new Map(groups.slice(0, 5).map((g, idx) => [g.key, seriesColor(g.key, idx, groupBy)]));

  const sorted = [...groups].sort((a, b) => {
    const dir = state.sortDir === "asc" ? 1 : -1;
    if (state.sortBy === "name") return displayName(a).localeCompare(displayName(b), undefined, { numeric: true }) * dir;
    return ((a[state.sortBy] ?? 0) - (b[state.sortBy] ?? 0)) * dir;
  });

  const wholeTokens = totals.totalTokens || 0;
  tbody.innerHTML = sorted.map((g) => {
    const sw = swatchMap.get(g.key);
    const sharePct = wholeTokens > 0 ? `${((g.totalTokens / wholeTokens) * 100).toFixed(1)}%` : "0%";
    const sources = [
      (g.agents || []).map(agentLabel).join(", "),
      (g.nodes || []).map((n) => n.toUpperCase()).join(", "),
    ].filter(Boolean).join(" · ");
    const allIn = g.inputTokens + g.cacheReadTokens + g.cacheWriteTokens;

    const topModels = Array.isArray(g.topModels) ? g.topModels : [];
    const rowSub = groupBy === "model"
      ? [g.subtitle ? fmtProvider(g.subtitle) : "", g.avgTokensPerTurn ? `${fmtCompact(g.avgTokensPerTurn)}/turn` : ""].filter(Boolean).join(" · ")
      : topModels.map(modelText).join(", ");
    const rowSubTip = groupBy === "model" ? rowSub : topModels.join(", ");
    const rowTip = groupBy === "model" ? g.name : g.subtitle || g.name;

    return `
      <tr>
        <th scope="row" title="${escapeHtml(rowTip)}">
          <div class="row-name-wrap">
            ${sw ? `<span class="swatch" style="background:${sw}"></span>` : ""}
            <div class="row-name-body">
              <span class="row-name-text">${groupBy === "model" ? modelHtml(g.name) : escapeHtml(g.name)}</span>
              ${rowSub ? `<span class="row-sub" title="${escapeHtml(rowSubTip)}">${escapeHtml(rowSub)}</span>` : ""}
            </div>
          </div>
        </th>
        <td class="row-sources" data-label="Agents / Nodes">${escapeHtml(sources)}</td>
        <td class="num" data-label="Turns">${fmtExact(g.turns)}</td>
        <td class="num" data-label="Input" title="${fmtExact(allIn)} total (${fmtExact(g.inputTokens)} fresh)">${fmtCompact(allIn)}</td>
        <td class="num" data-label="Cache hit">${Number(g.cacheHitPercent) || 0}%</td>
        <td class="num" data-label="Output" title="${fmtExact(g.outputTokens)}">${fmtCompact(g.outputTokens)}</td>
        <td class="num" data-label="Total tokens" title="${fmtExact(g.totalTokens)}"><strong>${fmtCompact(g.totalTokens)}</strong></td>
        <td class="num" data-label="Est. spend" title="Plan-equiv ${fmtUsd(g.planEquivalentUsd)} · API ${fmtUsd(g.billedCostUsd)}"><strong>${fmtUsd(g.costUsd)}</strong></td>
        <td class="num" data-label="Share">${sharePct}</td>
      </tr>
    `;
  }).join("");
}

// ---------------------------------------------------------------------------
// Settings Dialog (Budget + Remote VPS Nodes)
// ---------------------------------------------------------------------------
const dialog = document.getElementById("settings-dialog");

async function openSettings() {
  const cfg = await apiJson("/api/settings");
  document.getElementById("cfg-monthly-usd").value = cfg.budget?.monthlyUsd ?? "";
  document.getElementById("cfg-daily-usd").value = cfg.budget?.dailyUsd ?? "";
  document.getElementById("cfg-warn-pct").value = cfg.budget?.warnAtPercent ?? 80;
  state.draftNodes = (cfg.remoteNodes || []).map((n) => ({ ...n, token: "" }));
  document.getElementById("node-test-result").textContent = "";
  document.getElementById("settings-save-status").textContent = "";
  renderDraftNodes();
  dialog.showModal();
}

function renderDraftNodes() {
  const list = document.getElementById("remote-nodes-list");
  if (!state.draftNodes.length) {
    list.innerHTML = `<div class="meta-text">No remote VPS collectors configured yet. Add one below to monitor PC and VPS separately.</div>`;
    return;
  }
  list.innerHTML = state.draftNodes.map((n, idx) => `
    <div class="remote-node-row">
      <div class="remote-node-info">
        <span><strong>${escapeHtml(n.name)}</strong> <span class="badge">${escapeHtml(n.role.toUpperCase())}</span> ${n.hasToken || n.token ? `<span class="badge">Token set</span>` : ""}</span>
        <span class="remote-node-url">${escapeHtml(n.url)}</span>
      </div>
      <button type="button" class="btn btn-sm btn-danger-ghost" data-remove-node="${idx}">Remove</button>
    </div>
  `).join("");
}

// ---------------------------------------------------------------------------
// Event Wiring
// ---------------------------------------------------------------------------
document.getElementById("btn-theme").addEventListener("click", toggleTheme);

document.getElementById("btn-logout")?.addEventListener("click", async () => {
  try {
    await fetch("/api/auth/logout", { method: "POST" });
  } finally {
    window.location.replace("/login");
  }
});

document.getElementById("node-tablist").addEventListener("click", (e) => {
  const settingsBtn = e.target.closest("[data-open-settings]");
  if (settingsBtn) {
    void openSettings();
    return;
  }
  const tab = e.target.closest('[role="tab"]');
  if (!tab) return;
  state.node = tab.dataset.node;
  void loadDashboard();
  void loadQuotas();
});

document.getElementById("live-probes-switch").addEventListener("change", async (e) => {
  const enabled = e.target.checked;
  try {
    await apiJson("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ liveProbesEnabled: enabled }),
    });
    await loadQuotas({ refresh: enabled, liveOverride: enabled });
  } catch (err) {
    showError(`Could not update live quota mode: ${err.message}`);
  }
});

document.getElementById("btn-refresh").addEventListener("click", async () => {
  const btn = document.getElementById("btn-refresh");
  const svg = btn.querySelector(".icon-spin-target");
  btn.disabled = true;
  svg?.classList.add("spinning");
  try {
    await Promise.all([loadDashboard({ refresh: true }), loadQuotas({ refresh: true })]);
  } finally {
    btn.disabled = false;
    svg?.classList.remove("spinning");
  }
});

document.getElementById("btn-refresh-quotas").addEventListener("click", () => {
  void loadQuotas({ refresh: true });
});

document.getElementById("select-range").addEventListener("change", (e) => {
  state.range = e.target.value;
  state.interval = "auto";
  syncSegmented("interval-group", "interval", "auto");
  void loadDashboard();
});

document.getElementById("select-agent").addEventListener("change", (e) => {
  state.agent = e.target.value;
  void loadDashboard();
});

document.getElementById("select-model").addEventListener("change", (e) => {
  state.model = e.target.value;
  void loadDashboard();
});

document.getElementById("btn-clear-model-filter").addEventListener("click", () => {
  state.model = "all";
  document.getElementById("select-model").value = "all";
  void loadDashboard();
});

document.getElementById("quota-grid").addEventListener("click", (e) => {
  const chip = e.target.closest("[data-filter-model]");
  if (!chip) return;
  setModelFilter(chip.dataset.filterModel);
  document.getElementById("models-section")?.scrollIntoView({ behavior: "smooth", block: "start" });
});

function setChartMetric(metric) {
  state.metric = metric;
  syncSegmented("metric-group", "metric", state.metric);
  syncSegmented("model-metric-group", "metric", state.metric);
  if (state.dashboard) {
    renderModelInsights(state.dashboard.byModel || [], state.dashboard.byProvider || [], state.dashboard.availableModels || []);
    renderChart(state.dashboard.periods);
  }
}

document.getElementById("model-metric-group").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-metric]");
  if (!btn) return;
  setChartMetric(btn.dataset.metric);
});

let searchTimer = null;
document.getElementById("input-search").addEventListener("input", (e) => {
  state.search = e.target.value;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => void loadDashboard(), 180);
});

function syncSegmented(containerId, attr, value) {
  document.querySelectorAll(`#${containerId} button`).forEach((b) => {
    b.setAttribute("aria-pressed", String(b.dataset[attr] === value));
  });
}

document.getElementById("interval-group").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-interval]");
  if (!btn) return;
  state.interval = btn.dataset.interval;
  syncSegmented("interval-group", "interval", state.interval);
  void loadDashboard();
});

document.getElementById("groupby-group").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-groupby]");
  if (!btn) return;
  state.groupBy = btn.dataset.groupby;
  syncSegmented("groupby-group", "groupby", state.groupBy);
  void loadDashboard();
});

document.getElementById("metric-group").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-metric]");
  if (!btn) return;
  setChartMetric(btn.dataset.metric);
});

document.querySelector("#breakdown-table thead").addEventListener("click", (e) => {
  const btn = e.target.closest("button.sort-btn");
  if (!btn) return;
  const col = btn.dataset.sort;
  if (state.sortBy === col) {
    state.sortDir = state.sortDir === "desc" ? "asc" : "desc";
  } else {
    state.sortBy = col;
    state.sortDir = col === "name" ? "asc" : "desc";
  }
  document.querySelectorAll("#breakdown-table th[aria-sort]").forEach((th) => th.removeAttribute("aria-sort"));
  btn.closest("th").setAttribute("aria-sort", state.sortDir === "desc" ? "descending" : "ascending");
  if (state.dashboard) renderTable(state.dashboard.groups, state.dashboard.totals);
});

// Settings dialog events
document.getElementById("btn-settings").addEventListener("click", () => void openSettings());
document.getElementById("btn-close-dialog").addEventListener("click", () => dialog.close());
document.getElementById("btn-cancel-dialog").addEventListener("click", () => dialog.close());

document.getElementById("remote-nodes-list").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-remove-node]");
  if (!btn) return;
  state.draftNodes.splice(Number(btn.dataset.removeNode), 1);
  renderDraftNodes();
});

document.getElementById("btn-test-node").addEventListener("click", async () => {
  const url = document.getElementById("new-node-url").value.trim();
  const token = document.getElementById("new-node-token").value.trim();
  const out = document.getElementById("node-test-result");
  if (!url) {
    out.textContent = "Enter a collector URL first.";
    return;
  }
  out.textContent = "Testing…";
  try {
    const res = await apiJson("/api/nodes/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, token }),
    });
    out.textContent = res.ok
      ? `Connected! (${res.remoteNodeName || "remote"} · ${res.latencyMs}ms)`
      : `Failed: ${res.error}`;
  } catch (err) {
    out.textContent = `Error: ${err.message}`;
  }
});

document.getElementById("btn-add-node").addEventListener("click", () => {
  const name = document.getElementById("new-node-name").value.trim() || "VPS";
  const role = document.getElementById("new-node-role").value;
  const url = document.getElementById("new-node-url").value.trim().replace(/\/+$/, "");
  const token = document.getElementById("new-node-token").value.trim();
  const out = document.getElementById("node-test-result");
  if (!url.startsWith("http://") && !url.startsWith("https://")) {
    out.textContent = "URL must start with http:// or https://";
    return;
  }
  const id = name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || `node-${Date.now()}`;
  state.draftNodes.push({ id, name, role, url, token, enabled: true, hasToken: Boolean(token) });
  document.getElementById("new-node-name").value = "";
  document.getElementById("new-node-url").value = "";
  document.getElementById("new-node-token").value = "";
  out.textContent = `Added "${name}" — click Save changes to apply.`;
  renderDraftNodes();
});

document.getElementById("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const statusEl = document.getElementById("settings-save-status");
  statusEl.textContent = "Saving…";
  const payload = {
    budget: {
      monthlyUsd: document.getElementById("cfg-monthly-usd").value || null,
      dailyUsd: document.getElementById("cfg-daily-usd").value || null,
      warnAtPercent: Number(document.getElementById("cfg-warn-pct").value) || 80,
    },
    remoteNodes: state.draftNodes.map((n) => ({
      id: n.id,
      name: n.name,
      role: n.role,
      url: n.url,
      token: n.token || "",
      enabled: n.enabled !== false,
    })),
  };
  try {
    await apiJson("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    dialog.close();
    await Promise.all([loadDashboard({ refresh: true }), loadQuotas({ refresh: false })]);
  } catch (err) {
    statusEl.textContent = `Save failed: ${err.message}`;
  }
});

// Live countdown tick every 30s + quiet periodic refresh every 60s
setInterval(() => {
  if (document.visibilityState === "hidden") return;
  if (state.quotas) renderQuotas(state.quotas);
}, 30_000);

setInterval(() => {
  if (document.visibilityState === "hidden") return;
  void loadDashboard();
}, 60_000);

// Initial parallel boot: fast usage first, live quotas asynchronously
void loadDashboard();
void loadQuotas();
