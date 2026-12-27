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
const FAMILY_SHADES = 5;
const OTHER_COLOR = "var(--chart-other)";
const TOP_MODELS = 5;
const PAGE_SIZE = 10;
const SCHEME_KEY = "openbill.color-scheme";
const VIEWS = ["quotas", "usage", "models", "history", "settings"];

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

function modelTags(m) {
  return [m.effort, m.isFree ? "Free" : ""].filter(Boolean).map((t) => `<span class="tag">${t}</span>`).join("");
}

/** Name plus subtle effort / free tags. */
function modelHtml(rawModel) {
  const m = formatModelLabel(rawModel);
  return `<span class="model-name">${escapeHtml(m.name)}</span>${modelTags(m)}`;
}

/** Rewrite model slugs that arrive inside backend-provided sentences or labels. */
function humanizeModelSlugs(text) {
  return String(text ?? "").replace(/\b(?:claude|gpt|gemini|deepseek|mimo|muse|glm|kimi|qwen|grok|llama)-[\w.:-]*\w/gi, (slug) => modelText(slug));
}

function modelFamily(model) {
  const id = String(model ?? "").toLowerCase().split("/").pop();
  if (/claude|sonnet|opus|haiku/.test(id)) return "anthropic";
  if (/^(gpt|o\d|chatgpt|codex)/.test(id)) return "openai";
  if (/gemini|gemma|antigravity/.test(id)) return "google";
  if (id.includes("deepseek")) return "deepseek";
  return "other";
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
  return Object.hasOwn(AGENT_NAMES, ag) ? AGENT_NAMES[ag] : ag;
}

function agentColor(ag) {
  if (typeof ag !== "string") return undefined;
  if (ag.startsWith(AGY_PROFILE_PREFIX)) return profileColorMap.get(ag) ?? "var(--fam-google-2)";
  return Object.hasOwn(AGENT_COLORS, ag) ? AGENT_COLORS[ag] : undefined;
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
  model: "all", // global filter
  selectedModel: null, // Models view detail panel only
  metric: "tokens", // "tokens" | "cost"
  chartStyle: "single", // "single" | "stacked"
  showAllModels: false,
  search: "", // table rows only
  sortBy: "costUsd",
  sortDir: "desc",
  page: 1,
  openQuotas: new Set(),
  openRows: new Set(),
  dashboard: null,
  quotas: null,
  draftNodes: [],
  savedNodeIds: [],
  retiredNodes: new Map(), // id -> URL of remote nodes removed in this session
  committedSettings: null, // last settings known to be on the server
  settingsDraftRev: 0,
  settingsSaving: false,
  settingsLoaded: false,
  settingsDirty: false,
  requestSeq: 0,
  latestDashboardSeq: 0,
  latestQuotasSeq: 0,
  dashboardSeq: 0,
  quotasSeq: 0,
};

// Formatters
const compactFmt = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 });
const exactFmt = new Intl.NumberFormat("en-US");
const usdFmt = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });
const usdSmallFmt = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 4 });
const usdAxisFmt = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", minimumFractionDigits: 0, maximumFractionDigits: 2 });

/** Only real finite numbers pass: strings, booleans, arrays, NaN and Infinity fall back. */
function finiteNum(val, fallback = 0) {
  return typeof val === "number" && Number.isFinite(val) ? val : fallback;
}

function clampPct(val) {
  return Math.min(100, Math.max(0, finiteNum(val)));
}

function asList(val) {
  return Array.isArray(val) ? val : [];
}

function fmtCompact(n) {
  return compactFmt.format(finiteNum(n));
}

function fmtExact(n) {
  return exactFmt.format(finiteNum(n));
}

function fmtUsd(n) {
  const v = finiteNum(n);
  if (v > 0 && v < 0.05) return usdSmallFmt.format(v);
  return usdFmt.format(v);
}

/** One decimal at most; never shows a non-zero share as 0%. */
function fmtShare(pct) {
  const v = finiteNum(pct);
  if (v > 0 && v < 0.1) return "<0.1%";
  return `${Math.round(v * 10) / 10}%`;
}

function fmtWholeShare(pct) {
  const v = finiteNum(pct);
  if (v > 0 && v < 0.5) return "<1%";
  return `${Math.round(v)}%`;
}

function plural(n, word) {
  return `${fmtExact(n)} ${word}${n === 1 ? "" : "s"}`;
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

function own(map, key, fallback) {
  return Object.hasOwn(map, key) ? map[key] : fallback;
}

function fmtProvider(p) {
  const k = String(p || "other").trim().toLowerCase();
  return own(PROVIDER_LABELS, k, k ? k[0].toUpperCase() + k.slice(1) : "Other");
}

function escapeHtml(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function formatLocalStamp(isoStr, withZone = false) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleString("en-US", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23", ...(withZone ? { timeZoneName: "short" } : {}) });
}

function formatClock(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZoneName: "short" });
}

/** Time remaining until an ISO reset timestamp, as its two largest units: "1d 4h", "2h 14m". */
function formatResetCountdown(isoStr) {
  if (!isoStr) return null;
  const targetMs = Date.parse(isoStr);
  if (!Number.isFinite(targetMs)) return null;
  const left = targetMs - Date.now();
  if (left <= 0) return { due: true, text: "Reset due" };
  const mins = Math.max(1, Math.floor(left / 60_000));
  const days = Math.floor(mins / 1440);
  const hours = Math.floor((mins % 1440) / 60);
  const parts = days > 0
    ? [`${days}d`, hours ? `${hours}h` : ""]
    : [hours ? `${hours}h` : "", mins % 60 ? `${mins % 60}m` : ""];
  return { due: false, text: parts.filter(Boolean).join(" ") };
}

function formatBucketLabel(start, interval) {
  if (!start) return "";
  if (interval === "hour") return start.slice(11, 16);
  const d = new Date(`${start.slice(0, 10)}T00:00:00Z`);
  if (Number.isNaN(d.getTime())) return start;
  if (interval === "month") return d.toLocaleDateString("en-US", { month: "short", year: "numeric", timeZone: "UTC" });
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
}

function allowanceLeft(win) {
  if (!win || !win.available) return null;
  if (Number.isFinite(win.remainingPercent)) return clampPct(win.remainingPercent);
  if (Number.isFinite(win.usedPercent)) return clampPct(100 - win.usedPercent);
  return null;
}

function toneForLeft(left) {
  if (left === null) return "tone-muted";
  if (left >= 50) return "tone-ok";
  if (left >= 20) return "tone-warn";
  return "tone-danger";
}

/** Proportional fill for a bar track; non-zero values stay visible. */
function barFill(pct) {
  const width = clampPct(pct);
  return width > 0 ? `<i style="width:${width}%;min-width:4px"></i>` : "";
}

/** Replace a region's markup only when it changed, keeping keyboard focus on the same control. */
function swapHtml(el, html) {
  if (el.dataset.rendered === html) return;
  const focusKey = el.contains(document.activeElement) ? document.activeElement.dataset.fk : null;
  el.innerHTML = html;
  el.dataset.rendered = html;
  if (focusKey) el.querySelector(`[data-fk="${CSS.escape(focusKey)}"]`)?.focus({ preventScroll: true });
}

// ---------------------------------------------------------------------------
// Theme: topbar two-state override (reverting to system) + 3-state Settings choice
// ---------------------------------------------------------------------------
const metaScheme = document.querySelector('meta[name="color-scheme"]');

function systemPrefersDark() {
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}

function toggleTheme() {
  const forced = metaScheme.content === "light" || metaScheme.content === "dark" ? metaScheme.content : null;
  const currentRenderedDark = forced ? forced === "dark" : systemPrefersDark();
  const target = currentRenderedDark ? "light" : "dark";
  setScheme((target === "dark") === systemPrefersDark() ? "system" : target);
}

function setScheme(choice) {
  try {
    if (choice === "system") localStorage.removeItem(SCHEME_KEY);
    else localStorage.setItem(SCHEME_KEY, choice);
  } catch {}
  applyScheme(choice === "system" ? "light dark" : choice);
}

/** Swap palettes with transitions off, so no control is caught half-way between them. */
function applyScheme(content) {
  const root = document.documentElement;
  root.classList.add("theme-switching");
  metaScheme.content = content;
  void getComputedStyle(root).color; // flush the new palette while transitions are off
  requestAnimationFrame(() => root.classList.remove("theme-switching"));
  syncAppearance();
}

function syncAppearance() {
  const choice = metaScheme.content === "light" || metaScheme.content === "dark" ? metaScheme.content : "system";
  document.querySelectorAll('input[name="appearance"]').forEach((r) => { r.checked = r.value === choice; });
}

window.addEventListener("storage", (e) => {
  if (e.key === SCHEME_KEY) {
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
  const btn = document.getElementById("btn-refresh-quotas");
  const label = document.getElementById("refresh-quotas-label");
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
      label.textContent = `Checking (${active.length})…`;
      quotaPollTimer = setTimeout(() => {
        void loadQuotas({ refresh: false, liveOverride });
      }, 650);
    } else {
      btn.disabled = false;
      label.textContent = "Refresh";
    }
  } catch (err) {
    if (seq < state.latestQuotasSeq) return;
    btn.disabled = false;
    label.textContent = "Refresh";
    showError(`Failed to load quota data: ${err.message}`);
  }
}

// ---------------------------------------------------------------------------
// Rendering: Sync status, node selectors, connected nodes
// ---------------------------------------------------------------------------
function renderSynced() {
  const el = document.getElementById("sync-status");
  const stamp = state.quotas?.fetchedAt || state.dashboard?.generatedAt;
  const clock = formatClock(stamp);
  el.textContent = clock ? `Synced ${clock}` : "";
}

function renderSyncStatus(data) {
  renderSynced();
  const ms = data.syncStats?.elapsedMs;
  const nodes = (data.nodes || []).length;
  document.getElementById("sync-status").title = `${plural(data.totals?.turns ?? 0, "turn")} · ${plural(nodes, "node")}${ms != null ? ` · indexed in ${finiteNum(ms)}ms` : ""}`;
}

/** A lone WSL node reads as "WSL"; its distro name only matters when there are several. */
function shortNodeName(name, role, roles) {
  const isOnlyWsl = String(role).toLowerCase() === "wsl"
    && roles.filter((r) => String(r).toLowerCase() === "wsl").length <= 1;
  return isOnlyWsl ? "WSL" : String(name || role || "Local");
}

/** Populate every node selector. */
function renderNodeTabs(nodes) {
  const roles = nodes.map((n) => n.role);
  const options = nodes.map((n) => ({ id: String(n.id), name: shortNodeName(n.name, n.role, roles) }));
  if (state.node !== "all" && !options.some((o) => o.id === state.node)) {
    options.push({ id: state.node, name: state.node });
  }
  const html = [
    `<option value="all">All nodes</option>`,
    ...options.map((o) => `<option value="${escapeHtml(o.id)}">${escapeHtml(o.name)}</option>`),
  ].join("");
  document.querySelectorAll("select.select-node").forEach((sel) => {
    swapHtml(sel, html);
    sel.value = state.node;
  });
}

const NODE_ICONS = {
  pc: `<path d="M3.5 4.5h17v11h-17zM9 20h6M12 15.5V20"/>`,
  vps: `<path d="M4 4.5h16v6H4zM4 13.5h16v6H4zM7.5 7.5h.01M7.5 16.5h.01M11 7.5h2M11 16.5h2"/>`,
  wsl: `<path d="M12 2.8c-2.4 0-3.6 1.8-3.6 4.2v3c0 1.6-2.4 3.6-2.4 6.4 0 .9.3 1.6.8 2.1M12 2.8c2.4 0 3.6 1.8 3.6 4.2v3c0 1.6 2.4 3.6 2.4 6.4 0 .9-.3 1.6-.8 2.1M9 20.8c.8-.7 1.8-1 3-1s2.2.3 3 1M10.3 7.3h.01M13.7 7.3h.01M10 9.6l2 1.4 2-1.4M4.5 20.8h4.5M15 20.8h4.5"/>`,
};

function nodeIcon(role) {
  return `<svg class="node-icon" viewBox="0 0 24 24" aria-hidden="true">${own(NODE_ICONS, String(role).toLowerCase(), NODE_ICONS.vps)}</svg>`;
}

/** Connected nodes list in Settings: live status merged with the unsaved remote-node draft. */
function renderNodeStrip(nodes) {
  const list = document.getElementById("remote-nodes-list");
  if (list.querySelector(":popover-open")) return; // do not close a menu the user is reading
  const draftIds = new Set(state.draftNodes.map((n) => n.id));
  // A local node never stands in for a remote draft, so every draft keeps a remove control
  const seen = new Set(nodes.filter((n) => !n.local).map((n) => n.id));
  const rows = nodes.map((n) => ({
    ...n,
    removable: !n.local && draftIds.has(n.id),
    removed: !n.local && !n.push && state.savedNodeIds.includes(n.id) && !draftIds.has(n.id),
  }));
  for (const d of state.draftNodes) {
    if (!seen.has(d.id)) rows.push({ ...d, removable: true, pending: true });
  }
  if (!rows.length) {
    swapHtml(list, `<li class="empty-state">No nodes reporting yet.</li>`);
    return;
  }
  const roles = rows.map((n) => n.role);
  swapHtml(list, rows.map((n, i) => {
    const name = shortNodeName(n.name, n.role, roles);
    const isCached = !n.online && (n.push || finiteNum(n.eventCount) > 0);
    const status = n.removed
      ? "Removed on save"
      : n.enabled === false
        ? "Disabled"
        : n.pending
        ? (state.savedNodeIds.includes(n.id) ? "Waiting for sync" : "Saves with your changes")
        : n.online
          ? "Online"
          : isCached ? `Cached · ${formatClock(n.lastSyncAt)}` : "Offline";
    const facts = [
      name === n.name ? null : ["Name", n.name],
      ["Role", String(n.role || "").toUpperCase()],
      n.local ? ["Connection", "This machine"] : null,
      n.url ? ["Collector", n.url] : null,
      !n.local && n.latencyMs != null ? ["Latency", `${finiteNum(n.latencyMs)} ms`] : null,
      n.eventCount != null ? ["Events in range", fmtExact(n.eventCount)] : null,
      !n.local && n.lastSyncAt ? [n.push ? "Last push" : "Last sync", formatLocalStamp(n.lastSyncAt)] : null,
      n.error ? ["Note", n.error] : null,
    ].filter(Boolean);
    return `
      <li class="node-row">
        ${nodeIcon(n.role)}
        <strong class="node-name">${escapeHtml(name)}</strong>
        <span class="pill ${n.online && !n.removed ? "pill-ok" : ""}"><span class="pill-dot" aria-hidden="true"></span>${escapeHtml(status)}</span>
        <button type="button" class="icon-btn node-more" popovertarget="node-menu-${i}" data-fk="more:${escapeHtml(n.id)}" aria-label="Details for ${escapeHtml(name)}">···</button>
        <div class="popover node-menu" id="node-menu-${i}" popover="auto">
          <dl class="facts">${facts.map(([k, v]) => `<div><dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd></div>`).join("")}</dl>
          ${n.removable ? `<button type="button" class="btn btn-danger" data-remove-node="${escapeHtml(n.id)}">Remove node</button>` : ""}
        </div>
      </li>
    `;
  }).join(""));
}

// ---------------------------------------------------------------------------
// Rendering: Quotas
// ---------------------------------------------------------------------------
const BRAND_ICONS = {
  claude: `<svg class="brand-icon brand-claude" viewBox="0 0 32 32" aria-hidden="true"><path d="M16 3v10M16 19v10M3 16h10M19 16h10M6.8 6.8l7 7M18.2 18.2l7 7M25.2 6.8l-7 7M13.8 18.2l-7 7" stroke="currentColor" stroke-width="3.2" stroke-linecap="round"/></svg>`,
  codex: `<svg class="brand-icon brand-codex" viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="2.2" stroke-linejoin="round">${[0, 60, 120, 180, 240, 300].map((a) => `<path d="M11.5 14V7.8a4.5 4.5 0 0 1 9 0v4.7L16 15.2" transform="rotate(${a} 16 16)"/>`).join("")}</g></svg>`,
  agy: `<svg class="brand-icon brand-agy" viewBox="0 0 32 32" aria-hidden="true"><path d="M4 27 13.4 7.4a2.9 2.9 0 0 1 5.2 0L28 27" fill="none" stroke="currentColor" stroke-width="4.4" stroke-linecap="round" stroke-linejoin="round"/><path d="M11.5 22.5q4.5-4.5 9 0" fill="none" stroke="currentColor" stroke-width="3.4" stroke-linecap="round"/></svg>`,
  opencode: `<svg class="brand-icon" viewBox="0 0 32 32" aria-hidden="true"><path d="m12 8-8 8 8 8M20 8l8 8-8 8" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg>`,
  ohmypi: `<svg class="brand-icon" viewBox="0 0 32 32" aria-hidden="true"><path d="M5 11c2-3 3-3 7-3h15M12 9c0 8-1 12-4 16M21 9c0 10 0 16 5 14" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"/></svg>`,
};
const WARN_ICON = `<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M8 2 14.5 13.5h-13ZM8 6.5v3.2M8 11.6v.1" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const CHEVRON = `<svg class="chevron" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="m6 3.5 5 4.5-5 4.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const ROLE_ORDER = ["pc", "vps", "wsl"];

function brandIcon(agent) {
  return own(BRAND_ICONS, String(agent).split(":")[0], BRAND_ICONS.opencode);
}

function quotaOrder(p) {
  const agent = String(p.agent);
  const order = ["claude", "codex", "agy", "agy:", "opencode", "ohmypi"];
  const at = order.indexOf(agent.startsWith(AGY_PROFILE_PREFIX) ? "agy:" : agent);
  const role = ROLE_ORDER.indexOf(String(p.nodeRole).toLowerCase());
  return (at < 0 ? order.length : at) * 10 + (role < 0 ? ROLE_ORDER.length : role);
}

function quotaTitle(p) {
  const name = agentLabel(p.agent) || String(p.name ?? "");
  const plan = String(p.plan ?? "").replaceAll("_", " ").trim();
  const redundant = !plan || name.toLowerCase().includes(plan.toLowerCase()) || /^(api|omp cache)/i.test(plan);
  return redundant ? name : `${name} ${plan}`;
}

/** Short freshness tag: empty when the reading is live. */
function quotaFreshness(p, nodes) {
  if (p.billingKind === "api") return "";
  if (p.refreshing) return "Checking…";
  if (p.source === "local_log") return "Local log";
  if (p.source === "local-est" || p.source === "estimated") return "No live reading";
  const offline = nodes.some((n) => n.id === p.nodeId && n.online === false);
  const oldReading = p.fetchedAt && Date.now() - Date.parse(p.fetchedAt) > 600_000;
  return p.source === "cached_cli" || offline || oldReading ? "Cached" : "";
}

function accountLabel(p) {
  const label = p.account?.label;
  if (typeof label !== "string" || !label || (p.billingKind === "api" && label.startsWith("API / BYOK"))) return "";
  return label;
}

function accountTip(p) {
  const a = p.account || {};
  const emails = Array.isArray(a.emails) && a.emails.length ? a.emails.join(", ") : a.email;
  return [emails || a.label, a.org, a.authMode].filter(Boolean).join(" · ");
}

function meterHtml(left, label, muted = false) {
  const rounded = left === null ? null : Math.round(left);
  const tone = muted ? "tone-muted" : toneForLeft(rounded);
  return `<div class="meter ${tone}" role="meter" aria-label="${escapeHtml(label)}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${rounded ?? 0}" aria-valuetext="${rounded === null ? "Not reported" : `${rounded}% left`}"><i style="width:${rounded ?? 0}%"></i></div>`;
}

function quotaCell(label, win, title) {
  const left = allowanceLeft(win);
  const cd = formatResetCountdown(win?.resetsAt);
  let reset = "Not reported";
  if (cd) reset = cd.due ? "Reset due" : `${left === null ? "Est. resets" : "Resets"} in ${cd.text}`;
  else if (left !== null) reset = "No reset time";
  return `
    <td data-label="${label}">
      <span class="quota-pct">${left === null ? "—" : `${Math.round(left)}%`}</span>
      ${meterHtml(left, `${title} ${label}`)}
      <span class="quota-reset">${escapeHtml(reset)}</span>
    </td>
  `;
}

function quotaDetailHtml(p, fiveHour) {
  const ws = p.windowStats || {};
  const windows = [["5h", fiveHour], ["Weekly", p.weekly]];
  const groupList = asList(p.groups).filter(Boolean);
  const extraList = asList(p.extra).filter(Boolean);

  const facts = windows.flatMap(([label, win]) => {
    const left = allowanceLeft(win);
    const scope = win?.meter && groupList.length ? ` (${humanizeModelSlugs(win.meter)})` : "";
    const out = [];
    if (left !== null) out.push([`${label} window${scope}`, `${Math.round(left)}% left · ${100 - Math.round(left)}% used`]);
    if (win?.resetsAt) out.push([`${label} ${left === null ? "estimated reset" : "resets"}`, formatLocalStamp(win.resetsAt, true)]);
    return out;
  });
  facts.push(["5h burn", `${fmtCompact(ws.last5hTokens)} · ${fmtUsd(ws.last5hCostUsd)}`]);
  facts.push(["7d burn", `${fmtCompact(ws.last7dTokens)} · ${fmtUsd(ws.last7dCostUsd)}`]);
  if (accountTip(p)) facts.push(["Account", accountTip(p)]);

  const groups = groupList.map((g) => `
    <div class="quota-group">
      <h3>${escapeHtml(humanizeModelSlugs(g.name))}${g.account ? ` <span>${escapeHtml(g.account)}</span>` : ""}</h3>
      ${[["5h", g.fiveHour], ["7d", g.weekly]].filter(([, w]) => w?.available).map(([label, w]) => {
        const left = allowanceLeft(w);
        const cd = formatResetCountdown(w.resetsAt);
        return `
          <div class="mini-meter">
            <span>${label}</span>
            ${meterHtml(left, `${g.name} ${label}`)}
            <span class="tabular">${left === null ? "—" : `${Math.round(left)}%`}</span>
            <span class="muted">${cd ? escapeHtml(cd.due ? "Reset due" : `resets in ${cd.text}`) : ""}</span>
          </div>
        `;
      }).join("")}
      ${asList(g.extra).filter(Boolean).slice(0, 3).map(extraRow).join("")}
    </div>
  `).join("");
  const extras = !groupList.length && extraList.length
    ? `<div class="quota-group"><h3>Other limits</h3>${extraList.slice(0, 4).map(extraRow).join("")}</div>`
    : "";

  const models = (Array.isArray(ws.topModels) ? ws.topModels.slice(0, 4) : []).map((m) => `
    <button type="button" class="chip" data-jump-model="${escapeHtml(String(m.model).toLowerCase())}" data-fk="chip:${escapeHtml(`${p.id}:${m.model}`)}" title="${escapeHtml(`${m.model} — ${fmtCompact(m.tokens)} tokens · ${fmtExact(m.turns)} turns`)}">${modelHtml(m.model)}</button>
  `).join("");

  const warnings = [p.staleError, p.error].filter(Boolean)
    .map((w) => `<p class="warn-line">${WARN_ICON}<span>${escapeHtml(humanizeModelSlugs(w))}</span></p>`).join("");
  const note = typeof p.note === "string" && p.note && !p.note.startsWith("API-based usage") ? `<p class="quiet-note">${escapeHtml(humanizeModelSlugs(p.note))}</p>` : "";
  const credits = p.codexCredits ? `<p class="quiet-note">Extra credits available</p>` : "";

  return `
    ${warnings}
    <dl class="facts facts-grid">${facts.map(([k, v]) => `<div><dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd></div>`).join("")}</dl>
    ${groups || extras ? `<div class="quota-groups">${groups}${extras}</div>` : ""}
    ${models ? `<div class="chips" role="group" aria-label="Active models">${models}</div>` : ""}
    ${note}${credits}
  `;
}

function extraRow(ex) {
  const left = Number.isFinite(ex.usedPercent) ? clampPct(100 - ex.usedPercent) : null;
  return `
    <div class="mini-meter">
      <span title="${escapeHtml(ex.label)}">${escapeHtml(humanizeModelSlugs(ex.label))}</span>
      ${meterHtml(left, String(ex.label ?? "Limit"))}
      <span class="tabular">${left === null ? "—" : `${Math.round(left)}%`}</span>
      <span class="muted"></span>
    </div>
  `;
}

/** A row with no reading, no account and no recorded usage is an agent that node does not run. */
function isIdleRow(p) {
  const ws = p.windowStats || {};
  if (p.billingKind === "api") return !finiteNum(ws.last30dTurns) && !p.refreshing;
  return !String(p.agent).startsWith(AGY_PROFILE_PREFIX)
    && !p.fiveHour?.available && !p.weekly?.available
    && !p.account && !p.staleError && !p.refreshing
    && !finiteNum(ws.last30dTurns) && !finiteNum(ws.last7dTurns);
}

function renderQuotas(payload) {
  const grid = document.getElementById("quota-grid");
  const apiWrap = document.getElementById("quota-api");
  const sub = document.getElementById("quota-subtitle");
  sub.hidden = Boolean(payload.liveProbesEnabled);
  sub.textContent = payload.liveProbesEnabled ? "" : "Live checks are off. Showing local log estimates only.";
  renderSynced();

  const nodes = payload.nodes || [];
  const roles = nodes.map((n) => n.role);
  const nodeName = (p) => shortNodeName(p.nodeName, p.nodeRole, roles);
  const providers = asList(payload.providers).filter(Boolean).sort((a, b) => quotaOrder(a) - quotaOrder(b));
  // Idle rows collapse into one note, unless that would leave nothing at all to show
  let idle = providers.filter(isIdleRow);
  if (idle.length === providers.length) idle = [];
  const api = providers.filter((p) => p.billingKind === "api" && !idle.includes(p));
  const plans = providers.filter((p) => p.billingKind !== "api" && !idle.includes(p));

  const rows = plans.map((p, i) => {
    const id = String(p.id);
    const open = state.openQuotas.has(id);
    const title = quotaTitle(p);
    const fresh = quotaFreshness(p, nodes);
    const subline = [nodeName(p), fresh, accountLabel(p)].filter(Boolean).join(" · ");
    // An exhausted week blocks the short window too
    const fiveHour = allowanceLeft(p.weekly) === 0 && p.fiveHour?.available
      ? { ...p.fiveHour, usedPercent: 100, remainingPercent: 0 }
      : p.fiveHour;
    return `
      <tbody class="quota-item${open ? " is-open" : ""}">
        <tr class="quota-row" data-quota="${escapeHtml(id)}">
          <th scope="row">
            <button type="button" class="quota-toggle" aria-expanded="${open}" aria-controls="quota-detail-${i}" data-fk="quota:${escapeHtml(id)}">
              ${brandIcon(p.agent)}
              <span class="quota-id">
                <span class="quota-title">${escapeHtml(title)}</span>
                <span class="quota-sub" title="${escapeHtml(accountTip(p))}">${escapeHtml(subline)}${p.staleError || p.error ? `<span class="quota-flag" title="Probe warning, expand for details">${WARN_ICON}<span class="sr-only">Has a probe warning</span></span>` : ""}</span>
              </span>
              ${CHEVRON}
            </button>
          </th>
          ${quotaCell("5h left", fiveHour, title)}
          ${quotaCell("Weekly left", p.weekly, title)}
        </tr>
        <tr class="quota-detail" id="quota-detail-${i}"${open ? "" : " hidden"}>
          <td colspan="3">${open ? quotaDetailHtml(p, fiveHour) : ""}</td>
        </tr>
      </tbody>
    `;
  }).join("");

  const idleNote = idle.length
    ? `<p class="quiet-note">No account or activity yet: ${escapeHtml(idle.map((p) => `${agentLabel(p.agent)} on ${nodeName(p)}`).join(", "))}.</p>`
    : "";
  swapHtml(grid, plans.length
    ? `<div class="panel">
        <table class="quota-table">
          <caption class="sr-only">Subscription quota remaining per account</caption>
          <thead><tr><th scope="col">Account</th><th scope="col">5h left</th><th scope="col">Weekly left</th></tr></thead>
          ${rows}
        </table>
      </div>${idleNote}`
    : `<div class="panel empty-state">No subscription accounts detected on this node filter.</div>`);

  swapHtml(apiWrap, api.length ? apiUsageHtml(api, nodeName) : "");
}

/** API / BYOK harnesses have no quota window, so they report usage only. */
function apiUsageHtml(api, nodeName) {
  return `
    <div class="api-usage">
      <h2>API &amp; BYOK usage</h2>
      <div class="panel">
        <table class="api-table">
          <thead><tr><th scope="col">Account</th><th scope="col">Spend</th><th scope="col">Tokens &amp; turns</th><th scope="col">Top models</th></tr></thead>
          <tbody>
            ${api.map((p) => {
              const ws = p.windowStats || {};
              const scope = ws.apiScope === "all" ? "All-time" : "30d";
              const providers = asList(ws.activeProviders).map(fmtProvider).join(", ");
              const models = (Array.isArray(ws.topModels) ? ws.topModels.slice(0, 3) : []);
              const subline = [nodeName(p), accountLabel(p), providers].filter(Boolean).join(" · ");
              return `
                <tr>
                  <th scope="row">
                    <span class="api-account">
                      ${brandIcon(p.agent)}
                      <span class="quota-id">
                        <span class="quota-title">${escapeHtml(quotaTitle(p))}</span>
                        <span class="quota-sub" title="${escapeHtml(accountTip(p))}">${escapeHtml(subline)}</span>
                      </span>
                    </span>
                  </th>
                  <td data-label="${scope} spend"><strong>${fmtUsd(ws.last30dCostUsd)}</strong></td>
                  <td data-label="${scope} tokens"><span class="api-metric"><strong>${fmtCompact(ws.last30dTokens)}</strong><span class="muted">${plural(ws.last30dTurns, "turn")}</span></span></td>
                  <td data-label="Top models">
                    <span class="chips">${models.length
                      ? models.map((m) => `<button type="button" class="chip" data-jump-model="${escapeHtml(String(m.model).toLowerCase())}" data-fk="chip:${escapeHtml(`${p.id}:${m.model}`)}" title="${escapeHtml(m.model)}">${modelHtml(m.model)}</button>`).join("")
                      : `<span class="muted">None recorded</span>`}</span>
                  </td>
                </tr>
              `;
            }).join("")}
          </tbody>
        </table>
      </div>
    </div>
  `;
}

// ---------------------------------------------------------------------------
// Rendering: Usage (billing split, activity, budget, device split)
// ---------------------------------------------------------------------------
function renderActiveFilters() {
  const nodes = state.dashboard?.nodes || [];
  const node = nodes.find((n) => n.id === state.node);
  const nodeName = node ? shortNodeName(node.name, node.role, nodes.map((n) => n.role)) : state.node;
  const chips = [
    state.node === "all" ? null : ["node", `Node: ${nodeName}`],
    state.agent === "all" ? null : ["agent", `Agent: ${agentLabel(state.agent)}`],
    state.model === "all" ? null : ["model", `Model: ${modelText(state.model)}`],
  ].filter(Boolean);
  document.querySelectorAll("[data-active-filters]").forEach((el) => {
    swapHtml(el, chips.map(([key, text]) => `
      <button type="button" class="filter-chip" data-clear="${key}" data-fk="clear:${key}">${escapeHtml(text)}<span aria-hidden="true">✕</span><span class="sr-only">, remove filter</span></button>
    `).join(""));
  });
  const count = chips.length
    + (state.interval === "auto" ? 0 : 1)
    + (state.metric === "tokens" ? 0 : 1)
    + (state.chartStyle === "single" ? 0 : 1);
  const badge = document.getElementById("filters-badge");
  badge.hidden = !count;
  badge.textContent = count ? String(count) : "";
}

function renderKpis(totals, budget, byNode) {
  const unpriced = finiteNum(totals.unpricedTurns);
  swapHtml(document.getElementById("kpi-grid"), `
    <div class="hero-split">
      <div class="hero-cell">
        <span class="hero-label">API billed</span>
        <span class="hero-value">${fmtUsd(totals.billedCostUsd)}</span>
      </div>
      <div class="hero-cell">
        <span class="hero-label">Plan equivalent</span>
        <span class="hero-value">${fmtUsd(totals.planEquivalentUsd)}</span>
        <span class="hero-note">Estimated API value only</span>
        ${unpriced > 0
          ? `<span class="hero-warn">${WARN_ICON}${plural(unpriced, "unpriced turn")}</span>`
          : `<span class="hero-note">All active models priced</span>`}
      </div>
    </div>
    <div class="activity-row">
      <div>
        <span class="hero-label">Total tokens</span>
        <span class="activity-value" title="${fmtExact(totals.totalTokens)} tokens">${fmtCompact(totals.totalTokens)}</span>
      </div>
      <div class="activity-facts">
        <span>${plural(totals.turns, "turn")} · ${plural(totals.sessions, "session")}</span>
        <span class="muted" title="${escapeHtml(`${fmtExact(totals.allInputTokens)} input (${fmtExact(totals.inputTokens)} fresh, ${fmtExact(totals.cacheReadTokens)} cache read, ${fmtExact(totals.cacheWriteTokens)} cache write) · ${fmtExact(totals.reasoningTokens)} reasoning`)}">${clampPct(totals.cacheHitPercent)}% cache hit · ${fmtCompact(totals.outputTokens)} output</span>
      </div>
    </div>
  `);

  // Budget meters
  const bWrap = document.getElementById("budget-bar-container");
  const items = [];
  if (budget?.monthly?.limitUsd) items.push({ title: "Month to date", ...budget.monthly });
  if (budget?.daily?.limitUsd) items.push({ title: "Today", ...budget.daily });
  bWrap.hidden = !items.length;
  swapHtml(bWrap, items.map((b) => {
    const tone = b.state === "reached" ? "tone-danger" : b.state === "near" ? "tone-warn" : "tone-neutral";
    const stateText = b.state === "reached" ? " · budget reached" : b.state === "near" ? " · near budget" : "";
    const barPct = clampPct(b.percent);
    const shownPct = finiteNum(b.rawPercent ?? b.percent);
    return `
      <div class="budget-item">
        <div class="budget-top">
          <span><strong>${escapeHtml(b.title)}</strong>${stateText}</span>
          <span class="tabular">${fmtUsd(b.spentUsd)} of ${fmtUsd(b.limitUsd)} (${shownPct}%)</span>
        </div>
        <div class="meter ${tone}" role="meter" aria-label="${escapeHtml(b.title)} budget" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(barPct)}"><i style="width:${barPct}%"></i></div>
      </div>
    `;
  }).join(""));

  // Device split: always computed across every node, so it doubles as the node filter
  const splitEl = document.getElementById("node-split-container");
  const devices = [...(byNode || [])].sort((a, b) => finiteNum(b.totalTokens) - finiteNum(a.totalTokens));
  const grand = devices.reduce((acc, n) => acc + finiteNum(n.totalTokens), 0);
  const selected = devices.find((n) => n.key === state.node);
  const roles = devices.map((n) => n.subtitle);
  const deviceName = (n) => shortNodeName(n.name, n.subtitle, roles);
  splitEl.hidden = !devices.length;
  swapHtml(splitEl, devices.length ? `
    <div class="split-head"><h2>Device split</h2><span class="muted">Share of tokens</span></div>
    <ul class="device-list">
      ${devices.map((n) => {
        const pct = grand > 0 ? (finiteNum(n.totalTokens) / grand) * 100 : 0;
        const info = `${fmtCompact(n.totalTokens)} tokens · ${fmtUsd(n.costUsd)}`;
        return `
          <li>
            <button type="button" class="device-row" data-device="${escapeHtml(n.key)}" data-fk="device:${escapeHtml(n.key)}" aria-pressed="${state.node === n.key}" title="${escapeHtml(`${n.name}: ${info}`)}">
              <span class="device-name">${escapeHtml(deviceName(n))}</span>
              <span class="bar-track" aria-hidden="true">${barFill(pct)}</span>
              <span class="device-pct">${fmtShare(pct)}</span>
              <span class="sr-only">${escapeHtml(info)}</span>
            </button>
          </li>
        `;
      }).join("")}
    </ul>
    ${selected ? `<p class="quiet-note">Showing ${escapeHtml(deviceName(selected))} only: ${fmtCompact(selected.totalTokens)} tokens · ${fmtUsd(selected.costUsd)}. <button type="button" class="link-btn" data-device="all" data-fk="device:all">Show all nodes</button></p>` : ""}
  ` : "");

  renderActiveFilters();
}

// ---------------------------------------------------------------------------
// Rendering: Models (ranked bars + selected model breakdown)
// ---------------------------------------------------------------------------
const COMPOSITION = [
  ["Fresh input", "inputTokens", "fresh"],
  ["Cache read", "cacheReadTokens", "read"],
  ["Cache write", "cacheWriteTokens", "write"],
  ["Output", "outputTokens", "output"],
];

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

function modelSeries(models) {
  return models.map((m) => ({ key: m.key, label: m.name }));
}

function renderModelInsights(byModel, byProvider, availableModels) {
  // Colours come from the unfiltered model list so filtering never repaints
  modelColorMap = familyColors(availableModels, (m) => m.key, (m) => modelFamily(m.key));

  const qualifiers = seriesQualifiers(modelSeries(availableModels));
  const optionText = (m) => `${modelText(m.name)}${qualifiers.has(m.key) ? ` (${qualifiers.get(m.key)})` : ""}`;
  const options = availableModels
    .map((m) => `<option value="${escapeHtml(m.key)}" title="${escapeHtml(m.name)}">${escapeHtml(optionText(m))}</option>`)
    .join("");

  const filterSel = document.getElementById("select-model-filter");
  const missing = state.model !== "all" && !availableModels.some((m) => m.key === state.model);
  swapHtml(filterSel, `<option value="all">All models</option>${options}${missing ? `<option value="${escapeHtml(state.model)}">${escapeHtml(modelText(state.model))}</option>` : ""}`);
  filterSel.value = state.model;
  const detailSel = document.getElementById("select-model");
  swapHtml(detailSel, `<option value="">Filter by model</option>${options}`);
  detailSel.value = "";

  const list = document.getElementById("model-bars-list");
  const detail = document.getElementById("model-detail");
  const isCost = state.metric === "cost";
  const valOf = (m) => finiteNum(isCost ? m.costUsd : m.totalTokens);
  const ranked = [...byModel].sort((a, b) => valOf(b) - valOf(a) || finiteNum(b.totalTokens) - finiteNum(a.totalTokens));
  const total = ranked.reduce((acc, m) => acc + valOf(m), 0);

  if (!ranked.length) {
    swapHtml(list, `<div class="panel empty-state">No model usage recorded for this filter.</div>`);
    detail.hidden = true;
    return;
  }

  const has = (key) => ranked.some((m) => m.key === key);
  const selectedKey = [state.selectedModel, state.model].find(has) ?? ranked[0].key;

  // Top models + Other; a selected model from the tail keeps its own row
  let shown = ranked;
  let rest = [];
  if (!state.showAllModels && ranked.length > TOP_MODELS + 1) {
    shown = ranked.slice(0, TOP_MODELS);
    rest = ranked.slice(TOP_MODELS);
    const picked = rest.find((m) => m.key === selectedKey);
    if (picked) {
      shown = [...shown, picked];
      rest = rest.filter((m) => m !== picked);
    }
  }
  const otherVal = rest.reduce((acc, m) => acc + valOf(m), 0);
  const row = (val, nameHtml, attrs, title) => {
    const share = total > 0 ? (val / total) * 100 : 0;
    return `
      <li>
        <button type="button" class="model-row" ${attrs} title="${escapeHtml(title)}">
          <span class="model-label">${nameHtml}</span>
          <span class="bar-track" aria-hidden="true">${barFill(share)}</span>
          <span class="model-pct">${fmtWholeShare(share)}</span>
        </button>
      </li>
    `;
  };

  swapHtml(list, `
    ${isCost && total <= 0 ? `<p class="quiet-note">No priced spend in this window. Switch to Tokens to compare models.</p>` : ""}
    <ul class="model-list">
      ${shown.map((m) => row(
        valOf(m),
        `${modelHtml(m.name)}${qualifiers.has(m.key) ? `<span class="muted">${escapeHtml(qualifiers.get(m.key))}</span>` : ""}`,
        `data-model="${escapeHtml(m.key)}" data-fk="model:${escapeHtml(m.key)}" aria-pressed="${m.key === selectedKey}"`,
        `${m.name} — ${fmtCompact(m.totalTokens)} tokens · ${fmtUsd(m.costUsd)}`,
      )).join("")}
      ${rest.length ? row(otherVal, `<span class="model-name">Other</span>`, `data-model-toggle data-fk="model-toggle"`, `${rest.length} more models`) : ""}
    </ul>
    ${ranked.length > TOP_MODELS + 1 ? `<button type="button" class="link-btn" data-model-toggle data-fk="model-toggle-all">${state.showAllModels ? `Show top ${TOP_MODELS}` : `Show all ${ranked.length} models`}</button>` : ""}
  `);

  renderModelDetail(ranked.find((m) => m.key === selectedKey), qualifiers);
}

function renderModelDetail(m, qualifiers) {
  const detail = document.getElementById("model-detail");
  detail.hidden = false;
  detail.dataset.model = m.key;
  const label = formatModelLabel(m.name);
  const parts = COMPOSITION.map(([name, field, cls]) => ({ name, cls, tokens: finiteNum(m[field]) }));
  const sum = parts.reduce((acc, p) => acc + p.tokens, 0);
  for (const p of parts) p.pct = sum > 0 ? (p.tokens / sum) * 100 : 0;
  const unavailable = state.selectedModel && state.selectedModel !== m.key
    ? `<p class="quiet-note">${escapeHtml(modelText(state.selectedModel))} has no usage in this range.</p>`
    : "";
  const meta = [
    `${fmtUsd(m.costUsd)} est.`,
    plural(m.turns, "turn"),
    m.subtitle ? fmtProvider(m.subtitle) : "",
    qualifiers.get(m.key) || "",
  ].filter(Boolean).join(" · ");

  swapHtml(document.getElementById("model-detail-title"), `
    <h2 title="${escapeHtml(m.name)}">${escapeHtml(label.name)}${modelTags(label)}</h2>
    <p class="quiet-note">${escapeHtml(meta)}</p>
  `);
  swapHtml(document.getElementById("model-detail-body"), `
    ${unavailable}
    <div class="comp-bar" role="img" aria-label="${escapeHtml(`Token composition: ${parts.map((p) => `${p.name} ${fmtWholeShare(p.pct)}`).join(", ")}`)}">
      ${parts.filter((p) => p.pct > 0).map((p) => `<span class="comp-seg comp-${p.cls}${p.pct < 5 ? " seg-xs" : p.pct < 8 ? " seg-sm" : ""}" style="flex-grow:${p.pct.toFixed(3)}" title="${p.name}: ${fmtExact(p.tokens)}"><span>${fmtWholeShare(p.pct)}</span></span>`).join("")}
    </div>
    <table class="comp-table">
      <caption class="sr-only">Token breakdown for ${escapeHtml(label.name)}</caption>
      <thead><tr><th scope="col">Type</th><th scope="col">Tokens</th><th scope="col">Share</th></tr></thead>
      <tbody>
        ${parts.map((p) => `<tr><th scope="row"><span class="swatch comp-${p.cls}" aria-hidden="true"></span>${p.name}</th><td class="comp-tokens">${fmtExact(p.tokens)}</td><td class="comp-share">${fmtWholeShare(p.pct)}</td></tr>`).join("")}
      </tbody>
      <tfoot><tr><th scope="row">Total</th><td class="comp-tokens">${fmtExact(sum)}</td><td class="comp-share">${sum > 0 ? "100%" : "0%"}</td></tr></tfoot>
    </table>
  `);
}

// ---------------------------------------------------------------------------
// Rendering: History chart (zero external chart library)
// ---------------------------------------------------------------------------
const INTERVAL_NAMES = { hour: "Hourly", day: "Daily", week: "Weekly", month: "Monthly" };
const TICK_STRIDES = { hour: [1, 2, 3, 4, 6, 8, 12, 24], day: [1, 2, 7, 14, 28], week: [1, 2, 4, 8, 13], month: [1, 2, 3, 6, 12] };
let chartWidth = 0;
let chartFocus = 0;

function niceStep(max, count) {
  const raw = max / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const unit = raw / mag;
  return (unit <= 1 ? 1 : unit <= 2 ? 2 : unit <= 2.5 ? 2.5 : unit <= 5 ? 5 : 10) * mag;
}

function renderChart(periods) {
  const stage = document.getElementById("chart-stage");
  const legend = document.getElementById("chart-legend");
  const tooltip = document.getElementById("chart-tooltip");
  const hadFocus = stage.contains(document.activeElement);
  tooltip.hidden = true;

  const series = periods?.series || [];
  const buckets = periods?.buckets || [];
  const interval = periods?.interval || "day";
  const isCost = state.metric === "cost";
  const stacked = state.chartStyle === "stacked";
  const groupBy = state.dashboard?.filters?.groupBy || state.groupBy;
  const colors = series.map((s, idx) => seriesColor(s.key, idx, groupBy));
  const qualifiers = groupBy === "model" ? seriesQualifiers(series) : new Map();
  const labelHtml = (s) => {
    if (groupBy !== "model") return escapeHtml(s.label);
    const q = qualifiers.get(s.key);
    return `${modelHtml(s.label)}${q ? `<span class="muted">${escapeHtml(q)}</span>` : ""}`;
  };
  const totalOf = (b) => finiteNum(isCost ? b.totalCostUsd : b.totalTokens);
  const partsOf = (b) => [
    ...series.map((s, i) => ({ html: labelHtml(s), color: colors[i], val: finiteNum((isCost ? b.costUsd : b.tokens)?.[s.key]) })),
    { html: "Other", color: OTHER_COLOR, val: finiteNum(isCost ? b.otherCostUsd : b.otherTokens) },
  ].filter((p) => p.val > 0);
  const fmtVal = (v) => (isCost ? fmtUsd(v) : fmtCompact(v));

  document.getElementById("chart-title").textContent = `${own(INTERVAL_NAMES, interval, "Daily")} ${isCost ? "spend" : "tokens"}`;

  const hasOther = buckets.some((b) => (isCost ? b.otherCostUsd : b.otherTokens) > 0);
  legend.hidden = !stacked || !series.length;
  legend.innerHTML = stacked
    ? [
      ...series.map((s, idx) => `<span class="legend-item" title="${escapeHtml(s.label)}"><span class="swatch" style="background:${colors[idx]}"></span>${labelHtml(s)}</span>`),
      ...(hasOther ? [`<span class="legend-item"><span class="swatch" style="background:${OTHER_COLOR}"></span>Other</span>`] : []),
    ].join("")
    : "";

  // Recorded even for an empty chart, so the resize observer only reacts to real width changes
  chartWidth = Math.round(stage.clientWidth) || 960;

  if (!buckets.length || buckets.every((b) => totalOf(b) === 0)) {
    stage.innerHTML = `<div class="empty-state">No usage events in this time window.</div>`;
    return;
  }

  // Draw at the real pixel width so axis text is never stretched
  const width = Math.max(260, chartWidth);
  const height = width < 500 ? 196 : 280;
  const padL = isCost ? 58 : 46;
  const padR = 8;
  const padT = 10;
  const padB = 28;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  const maxVal = Math.max(...buckets.map(totalOf), 1e-6);
  const step = niceStep(maxVal, width < 500 ? 3 : 5);
  const tickCount = Math.ceil(maxVal / step - 1e-9);
  const top = step * tickCount;

  const n = buckets.length;
  const barStep = plotW / n;
  const barW = Math.max(1.5, Math.min(40, barStep * 0.72));
  const maxLabels = Math.max(2, Math.floor(plotW / 58));
  // Longer daily ranges read best in whole weeks
  const strides = interval === "day" && n > 14 ? [7, 14, 28] : own(TICK_STRIDES, interval, TICK_STRIDES.day);
  const stride = strides.find((s) => Math.ceil(n / s) <= maxLabels) ?? Math.ceil(n / maxLabels);
  chartFocus = Math.min(chartFocus, n - 1);

  const yAxis = Array.from({ length: tickCount + 1 }, (_, i) => {
    const val = step * i;
    const y = finiteNum(padT + plotH * (1 - val / top), padT + plotH);
    const lbl = isCost ? usdAxisFmt.format(val) : fmtCompact(val);
    return `
      <line x1="${padL}" y1="${y}" x2="${width - padR}" y2="${y}" class="chart-grid-line"/>
      <text x="${padL - 8}" y="${y + 4}" text-anchor="end" class="chart-axis-text">${escapeHtml(lbl)}</text>
    `;
  }).join("");

  const xAxis = buckets.map((b, i) => {
    if (i % stride !== 0) return "";
    const cx = padL + i * barStep + barStep / 2;
    const anchor = cx + 26 > width ? "end" : "middle";
    return `
      <line x1="${cx.toFixed(1)}" y1="${padT}" x2="${cx.toFixed(1)}" y2="${padT + plotH}" class="chart-grid-line"/>
      <text x="${cx.toFixed(1)}" y="${height - 8}" text-anchor="${anchor}" class="chart-axis-text">${escapeHtml(formatBucketLabel(b.start, interval))}</text>
    `;
  }).join("");

  const bars = buckets.map((b, i) => {
    const x = padL + i * barStep + (barStep - barW) / 2;
    let y = padT + plotH;
    const segs = stacked ? partsOf(b) : [{ color: "var(--accent)", val: totalOf(b) }];
    return segs.map((seg) => {
      if (seg.val <= 0) return "";
      const h = Math.max(1, finiteNum((seg.val / top) * plotH));
      y = finiteNum(y - h, padT);
      return `<rect class="chart-mark" x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" fill="${seg.color}"/>`;
    }).join("");
  }).join("");

  const hits = buckets.map((b, i) => `<rect class="chart-bar-hit" data-bidx="${i}" x="${(padL + i * barStep).toFixed(1)}" y="${padT}" width="${barStep.toFixed(1)}" height="${plotH}" tabindex="${i === chartFocus ? 0 : -1}" role="img" aria-label="${escapeHtml(`${formatBucketLabel(b.start, interval)}: ${fmtVal(totalOf(b))}${isCost ? "" : " tokens"}, ${plural(b.turns, "turn")}`)}"/>`).join("");

  stage.innerHTML = `
    <svg class="chart-svg" viewBox="0 0 ${width} ${height}" style="height:${height}px" role="group" aria-label="Usage history bar chart. Use arrow keys to move between bars.">
      ${yAxis}${xAxis}
      <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${padT + plotH}" class="chart-baseline"/>
      ${bars}
      <line x1="${padL}" y1="${padT + plotH}" x2="${width - padR}" y2="${padT + plotH}" class="chart-baseline"/>
      ${hits}
    </svg>
  `;

  const block = stage.closest(".chart-block");
  const show = (rect, point) => {
    const b = buckets[Number(rect.dataset.bidx)];
    const rows = partsOf(b).sort((x, y) => y.val - x.val);
    tooltip.innerHTML = `
      <div class="tooltip-title">${escapeHtml(formatBucketLabel(b.start, interval))} · ${plural(b.turns, "turn")}</div>
      ${rows.map((r) => `
        <div class="tooltip-row">
          <span class="legend-item">${stacked ? `<span class="swatch" style="background:${r.color}"></span>` : ""}${r.html}</span>
          <span class="tabular">${fmtVal(r.val)}</span>
        </div>
      `).join("")}
      <div class="tooltip-row tooltip-total">
        <span>Total</span>
        <span class="tabular">${fmtVal(totalOf(b))}</span>
      </div>
    `;
    tooltip.hidden = false;
    positionTooltip(point, tooltip, block.getBoundingClientRect());
  };
  const rects = [...stage.querySelectorAll(".chart-bar-hit")];
  const focusBar = (idx) => {
    rects[chartFocus]?.setAttribute("tabindex", "-1");
    chartFocus = Math.max(0, Math.min(rects.length - 1, idx));
    rects[chartFocus].setAttribute("tabindex", "0");
    rects[chartFocus].focus();
  };
  rects.forEach((rect, i) => {
    rect.addEventListener("pointerenter", (ev) => show(rect, ev));
    rect.addEventListener("pointermove", (ev) => positionTooltip(ev, tooltip, block.getBoundingClientRect()));
    rect.addEventListener("pointerleave", () => { tooltip.hidden = true; });
    rect.addEventListener("focus", () => {
      const box = rect.getBoundingClientRect();
      show(rect, { clientX: box.left + box.width / 2, clientY: box.top + 20 });
    });
    rect.addEventListener("blur", () => { tooltip.hidden = true; });
    rect.addEventListener("keydown", (ev) => {
      const next = { ArrowLeft: i - 1, ArrowRight: i + 1, Home: 0, End: rects.length - 1 }[ev.key];
      if (ev.key === "Escape") tooltip.hidden = true;
      if (next === undefined) return;
      ev.preventDefault();
      focusBar(next);
    });
  });
  if (hadFocus) rects[chartFocus]?.focus({ preventScroll: true });
}

function positionTooltip(ev, tooltip, box) {
  const relX = ev.clientX - box.left;
  const relY = ev.clientY - box.top;
  const left = relX + 14 + tooltip.offsetWidth > box.width ? Math.max(0, relX - tooltip.offsetWidth - 14) : relX + 14;
  const top = Math.max(0, Math.min(box.height - tooltip.offsetHeight - 8, relY - 12));
  tooltip.style.left = `${left}px`;
  tooltip.style.top = `${top}px`;
}

// ---------------------------------------------------------------------------
// Rendering: Sortable, searchable, paginated breakdown
// ---------------------------------------------------------------------------
const GROUP_NOUNS = {
  project: ["Project", "Projects"],
  agent: ["Agent", "Agents"],
  model: ["Model", "Models"],
  node: ["Node", "Nodes"],
};

function pageList(page, pages) {
  if (pages <= 7) return Array.from({ length: pages }, (_, i) => i + 1);
  if (page <= 4) return [1, 2, 3, 4, 5, "…", pages];
  if (page >= pages - 3) return [1, "…", pages - 4, pages - 3, pages - 2, pages - 1, pages];
  return [1, "…", page - 1, page, page + 1, "…", pages];
}

function rowDetailHtml(g, groupBy, wholeTokens) {
  const allIn = finiteNum(g.inputTokens) + finiteNum(g.cacheReadTokens) + finiteNum(g.cacheWriteTokens);
  const topModels = asList(g.topModels);
  const facts = [
    ["Agents", asList(g.agents).map(agentLabel).join(", ")],
    ["Nodes", asList(g.nodes).map((x) => String(x).toUpperCase()).join(", ")],
    ["Cache hit", `${clampPct(g.cacheHitPercent)}%`],
    ["Input", `${fmtCompact(allIn)} (${fmtCompact(g.inputTokens)} fresh)`],
    ["Output", fmtCompact(g.outputTokens)],
    ["Share of tokens", fmtShare(wholeTokens > 0 ? (finiteNum(g.totalTokens) / wholeTokens) * 100 : 0)],
    ["API billed", fmtUsd(g.billedCostUsd)],
    ["Plan equivalent", fmtUsd(g.planEquivalentUsd)],
    groupBy === "model"
      ? ["Average per turn", fmtCompact(g.avgTokensPerTurn)]
      : ["Top models", topModels.map(modelText).join(", ") || "None recorded"],
  ];
  return `<dl class="facts facts-grid">${facts.map(([k, v]) => `<div><dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd></div>`).join("")}</dl>`;
}

function renderTable(groups = [], totals = {}) {
  // Label rows by the grouping the data was fetched with
  const groupBy = state.dashboard?.filters?.groupBy || state.groupBy;
  const [noun, nouns] = own(GROUP_NOUNS, groupBy, GROUP_NOUNS.project);
  const displayName = (g) => (groupBy === "model" ? modelText(g.name) : g.name);
  const query = state.search.trim().toLowerCase();
  const matches = query
    ? groups.filter((g) => [displayName(g), g.name, ...asList(g.agents).map(agentLabel), ...asList(g.topModels).map(modelText)]
      .some((v) => String(v).toLowerCase().includes(query)))
    : groups;

  document.getElementById("table-title").textContent = `${nouns} (${fmtExact(matches.length)})`;
  document.getElementById("col-name").textContent = noun;
  document.getElementById("search-label").textContent = `Search ${nouns.toLowerCase()}`;
  document.getElementById("input-search").placeholder = `Search ${nouns.toLowerCase()}…`;

  const sorted = [...matches].sort((a, b) => {
    const dir = state.sortDir === "asc" ? 1 : -1;
    if (state.sortBy === "name") return displayName(a).localeCompare(displayName(b), undefined, { numeric: true }) * dir;
    return (finiteNum(a[state.sortBy]) - finiteNum(b[state.sortBy])) * dir;
  });
  const pages = Math.max(1, Math.ceil(sorted.length / PAGE_SIZE));
  state.page = Math.min(Math.max(1, state.page), pages);
  const start = (state.page - 1) * PAGE_SIZE;
  const visible = sorted.slice(start, start + PAGE_SIZE);

  // Stacked chart swatches follow server rank (default spend order)
  const swatches = state.chartStyle === "stacked"
    ? new Map(groups.slice(0, 5).map((g, idx) => [g.key, seriesColor(g.key, idx, groupBy)]))
    : new Map();
  const qualifiers = groupBy === "model" ? seriesQualifiers(modelSeries(groups)) : new Map();
  const wholeTokens = finiteNum(totals.totalTokens);
  // Phones have no column headers: the sorted metric leads each row (Est. value when sorted by name)
  const primary = state.sortBy === "name" ? "costUsd" : state.sortBy;
  const secondary = ["turns", "totalTokens", "costUsd"].filter((k) => k !== primary);
  const metricClass = (k) => (k === primary ? "m-primary" : `m-sec${secondary.indexOf(k) + 1}`);

  swapHtml(document.getElementById("breakdown-tbody"), visible.length ? visible.map((g, i) => {
    const key = `${groupBy}:${g.key}`;
    const open = state.openRows.has(key);
    const sw = swatches.get(g.key);
    const tip = groupBy === "model" ? g.name : g.subtitle || g.name;
    return `
      <tr class="data-row${open ? " is-open" : ""}" data-row="${escapeHtml(key)}">
        <th scope="row" title="${escapeHtml(tip)}">
          <button type="button" class="row-toggle" aria-expanded="${open}" aria-controls="row-detail-${i}" data-fk="row:${escapeHtml(key)}">
            ${sw ? `<span class="swatch" style="background:${sw}"></span>` : ""}
            <span class="row-name">${groupBy === "model" ? modelHtml(g.name) : escapeHtml(g.name)}</span>
            ${qualifiers.has(g.key) ? `<span class="muted">${escapeHtml(qualifiers.get(g.key))}</span>` : ""}
          </button>
        </th>
        <td class="num cell-turns ${metricClass("turns")}">${fmtExact(g.turns)}</td>
        <td class="num cell-tokens ${metricClass("totalTokens")}" title="${fmtExact(g.totalTokens)}">${fmtCompact(g.totalTokens)}</td>
        <td class="num cell-value ${metricClass("costUsd")}" title="Plan-equiv ${fmtUsd(g.planEquivalentUsd)} · API ${fmtUsd(g.billedCostUsd)}">${fmtUsd(g.costUsd)}</td>
      </tr>
      <tr class="row-detail" id="row-detail-${i}"${open ? "" : " hidden"}>
        <td colspan="4">${open ? rowDetailHtml(g, groupBy, wholeTokens) : ""}</td>
      </tr>
    `;
  }).join("") : `<tr class="row-empty"><td colspan="4"><div class="empty-state">No matching ${nouns.toLowerCase()} for the current filter.</div></td></tr>`);

  const pageBtn = (target, text, label, extra = "") => `<button type="button" class="page-btn" data-page="${target}" data-fk="page:${label}" aria-label="${label}" ${extra}>${text}</button>`;
  swapHtml(document.getElementById("pagination"), sorted.length ? `
    <span class="page-range" role="status">${fmtExact(start + 1)}–${fmtExact(start + visible.length)} of ${fmtExact(sorted.length)}</span>
    ${pages > 1 ? `
      <nav class="page-buttons" aria-label="Table pages">
        ${pageBtn(state.page - 1, "‹", "Previous page", state.page === 1 ? "disabled" : "")}
        ${pageList(state.page, pages).map((p) => (p === "…"
          ? `<span class="page-gap" aria-hidden="true">…</span>`
          : pageBtn(p, p, `Page ${p}`, p === state.page ? 'aria-current="page"' : ""))).join("")}
        ${pageBtn(state.page + 1, "›", "Next page", state.page === pages ? "disabled" : "")}
      </nav>
    ` : ""}
  ` : "");
}

const SORT_LABELS = { costUsd: "Est. value", totalTokens: "Tokens", turns: "Turns", name: "Name" };

/** Keep the column headers (desktop) and the sort select (phones) on the same state. */
function syncSortControls() {
  document.querySelectorAll("#breakdown-table th[aria-sort]").forEach((th) => th.removeAttribute("aria-sort"));
  document.querySelector(`#breakdown-table [data-sort="${state.sortBy}"]`)?.closest("th")
    .setAttribute("aria-sort", state.sortDir === "desc" ? "descending" : "ascending");
  const sel = document.getElementById("select-sort");
  swapHtml(sel, Object.entries(SORT_LABELS).map(([key, label]) => {
    const dir = key === state.sortBy ? state.sortDir : key === "name" ? "asc" : "desc";
    const order = key === "name" ? (dir === "asc" ? "A–Z" : "Z–A") : (dir === "asc" ? "low–high" : "high–low");
    return `<option value="${key}:${dir}">Sort: ${label} (${order})</option>`;
  }).join(""));
  sel.value = `${state.sortBy}:${state.sortDir}`;
}

function rerenderTable() {
  if (state.dashboard) renderTable(state.dashboard.groups, state.dashboard.totals);
}

// ---------------------------------------------------------------------------
// Settings (Budget + Remote nodes), persisted through /api/settings
// ---------------------------------------------------------------------------
const settingsForm = document.getElementById("settings-form");
let settingsSeq = 0;

function setSettingsStatus(text) {
  document.getElementById("settings-save-status").textContent = text;
}

function markDirty() {
  state.settingsDirty = true;
  state.settingsDraftRev += 1;
  setSettingsStatus("Unsaved changes");
}

/** Put the editable fields back to the last committed snapshot. Works offline. */
function restoreDraft() {
  const cfg = structuredClone(state.committedSettings);
  document.getElementById("cfg-monthly-usd").value = cfg.budget?.monthlyUsd ?? "";
  document.getElementById("cfg-daily-usd").value = cfg.budget?.dailyUsd ?? "";
  document.getElementById("cfg-warn-pct").value = cfg.budget?.warnAtPercent ?? 80;
  state.draftNodes = asList(cfg.remoteNodes).map((n) => ({ ...n, token: "" }));
  state.savedNodeIds = state.draftNodes.map((n) => n.id);
  renderNodeStrip(state.dashboard?.nodes || []);
}

function applySettings(cfg) {
  state.committedSettings = structuredClone(cfg);
  state.settingsLoaded = true;
  document.getElementById("live-probes-switch").checked = Boolean(cfg.liveProbesEnabled);
  document.getElementById("btn-logout").hidden = !cfg.authEnabled;
  for (const id of ["cfg-monthly-usd", "cfg-daily-usd", "cfg-warn-pct", "btn-save-settings"]) {
    document.getElementById(id).disabled = false;
  }
  restoreDraft();
}

/** Resolves true when the server's settings were applied to the form. */
async function loadSettingsDraft() {
  const seq = ++settingsSeq;
  const rev = state.settingsDraftRev;
  try {
    const cfg = await apiJson("/api/settings");
    // never overwrite typed input or race an in-flight save
    const unsaved = state.settingsDirty && state.settingsLoaded;
    if (seq !== settingsSeq || rev !== state.settingsDraftRev || state.settingsSaving || unsaved) return false;
    state.settingsDirty = false;
    applySettings(cfg);
    return true;
  } catch (err) {
    setSettingsStatus(`Could not load settings: ${err.message}`);
    return false;
  }
}

function clearAddNodeForm() {
  for (const id of ["new-node-name", "new-node-url", "new-node-token"]) document.getElementById(id).value = "";
  document.getElementById("node-test-result").textContent = "";
}

function showAddNodeForm(open) {
  document.getElementById("add-node-form").hidden = !open;
  document.getElementById("btn-show-add-node").setAttribute("aria-expanded", String(open));
}

function selectSettingsTab(tab) {
  const tabs = [...document.querySelectorAll('#settings-tabs [role="tab"]')];
  for (const t of tabs) {
    const active = t === tab;
    t.setAttribute("aria-selected", String(active));
    t.tabIndex = active ? 0 : -1;
    document.getElementById(t.getAttribute("aria-controls")).hidden = !active;
  }
  // Live quota settings apply immediately, so that tab has nothing to save or cancel
  document.getElementById("settings-actions").hidden = tab.id === "tab-live";
}

/** A new remote node never shares an ID with a local node, nor inherits a token saved for another URL. */
function uniqueNodeId(base, url) {
  const trim = (u) => String(u || "").replace(/\/+$/, "");
  const committed = asList(state.committedSettings?.remoteNodes);
  const taken = (id) => {
    if (id === "all" || id === state.committedSettings?.nodeId) return true;
    if (state.draftNodes.some((n) => n.id === id)) return true;
    const oldUrl = committed.find((n) => n.id === id)?.url ?? state.retiredNodes.get(id);
    if (oldUrl !== undefined && trim(oldUrl) !== trim(url)) return true;
    // Re-adding a removed remote node at the same URL may keep its ID
    return (state.dashboard?.nodes || []).some((n) => n.id === id && (n.local || n.push || oldUrl === undefined));
  };
  let id = base;
  for (let i = 2; taken(id); i += 1) id = `${base}-${i}`;
  return id;
}

function addDraftNode() {
  const name = document.getElementById("new-node-name").value.trim() || "VPS";
  const role = document.getElementById("new-node-role").value;
  const url = document.getElementById("new-node-url").value.trim().replace(/\/+$/, "");
  const token = document.getElementById("new-node-token").value.trim();
  const out = document.getElementById("node-test-result");
  if (!state.settingsLoaded) return;
  if (!url.startsWith("http://") && !url.startsWith("https://")) {
    out.textContent = "URL must start with http:// or https://";
    return;
  }
  const slug = name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || `node-${Date.now()}`;
  const id = uniqueNodeId(slug, url);
  state.draftNodes.push({ id, name, role, url, token, enabled: true, hasToken: Boolean(token) });
  clearAddNodeForm();
  out.textContent = `Added "${name}"${id === slug ? "" : ` as ${id}`}. Click Save changes to apply.`;
  markDirty();
  renderNodeStrip(state.dashboard?.nodes || []);
}

async function saveSettings() {
  if (!state.settingsLoaded || state.settingsSaving) return;
  const inputs = ["cfg-monthly-usd", "cfg-daily-usd", "cfg-warn-pct"].map((id) => document.getElementById(id));
  const invalid = inputs.find((el) => !el.validity.valid);
  if (invalid) {
    selectSettingsTab(document.getElementById("tab-budget"));
    setSettingsStatus("Check the highlighted budget value.");
    invalid.focus();
    return;
  }
  const [monthly, daily, warn] = inputs.map((el) => el.value);
  const payload = {
    budget: {
      monthlyUsd: monthly || null,
      dailyUsd: daily || null,
      warnAtPercent: Number(warn) || 80,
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
  const fieldset = document.getElementById("settings-fieldset");
  const rev = state.settingsDraftRev;
  let res;
  state.settingsSaving = true;
  fieldset.disabled = true; // nothing can be edited while the request is in flight
  setSettingsStatus("Saving…");
  try {
    res = await apiJson("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch (err) {
    setSettingsStatus(`Save failed: ${err.message}`);
    return;
  } finally {
    state.settingsSaving = false;
    fieldset.disabled = false;
    // Disabling the fieldset drops keyboard focus: hand it back
    if (document.activeElement === document.body) document.getElementById("btn-save-settings").focus({ preventScroll: true });
  }
  settingsSeq += 1; // loads started before this save are stale
  if (rev === state.settingsDraftRev) {
    state.settingsDirty = false;
    if (res.settings) applySettings(res.settings);
    else await loadSettingsDraft();
    setSettingsStatus("Saved.");
  }
  await loadDashboard({ refresh: true });
  await loadQuotas({ refresh: false });
}

// ---------------------------------------------------------------------------
// Hash routing
// ---------------------------------------------------------------------------
function currentView() {
  const view = location.hash.slice(1);
  return VIEWS.includes(view) ? view : "quotas";
}

function applyRoute({ navigated = false } = {}) {
  const view = currentView();
  document.querySelectorAll(".view").forEach((s) => { s.hidden = s.id !== `view-${view}`; });
  document.querySelectorAll("#primary-nav a, #nav-settings").forEach((a) => {
    if (a.getAttribute("href") === `#${view}`) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  const section = document.getElementById(`view-${view}`);
  document.title = `${section.dataset.title} — OpenBill`;
  document.getElementById("chart-tooltip").hidden = true;
  document.querySelectorAll("[popover]:popover-open").forEach((p) => p.hidePopover());
  if (view === "settings" && !(state.settingsDirty && state.settingsLoaded)) void loadSettingsDraft();
  if (navigated) {
    window.scrollTo(0, 0);
    section.querySelector("h1").focus({ preventScroll: true });
  }
}

// ---------------------------------------------------------------------------
// Event Wiring
// ---------------------------------------------------------------------------
function syncPressed(containerId, attr, value) {
  document.querySelectorAll(`#${containerId} button`).forEach((b) => {
    b.setAttribute("aria-pressed", String(b.dataset[attr] === value));
  });
}

function setNode(node) {
  state.node = node;
  state.page = 1;
  document.querySelectorAll("select.select-node").forEach((sel) => { sel.value = node; });
  renderActiveFilters();
  void loadDashboard();
  void loadQuotas();
}

function setFilter(key, value) {
  state[key] = value;
  state.page = 1;
  renderActiveFilters();
  void loadDashboard();
  void loadQuotas();
}

function redrawMetric() {
  syncPressed("metric-group", "metric", state.metric);
  syncPressed("model-metric-group", "metric", state.metric);
  renderActiveFilters();
  if (state.dashboard) {
    renderModelInsights(state.dashboard.byModel || [], state.dashboard.byProvider || [], state.dashboard.availableModels || []);
    renderChart(state.dashboard.periods);
  }
}

function setChartStyle(style) {
  state.chartStyle = style;
  syncPressed("chart-style-group", "style", style);
  renderActiveFilters();
  if (state.dashboard) renderChart(state.dashboard.periods);
  rerenderTable();
}

function rerenderModels() {
  const d = state.dashboard;
  if (d) renderModelInsights(d.byModel || [], d.byProvider || [], d.availableModels || []);
}

window.addEventListener("hashchange", () => applyRoute({ navigated: true }));

document.getElementById("skip-link").addEventListener("click", (e) => {
  e.preventDefault();
  document.getElementById("main").focus();
});

document.getElementById("btn-theme").addEventListener("click", toggleTheme);
document.querySelectorAll('input[name="appearance"]').forEach((radio) => {
  radio.addEventListener("change", () => setScheme(radio.value));
});

document.getElementById("btn-logout").addEventListener("click", async () => {
  try {
    await fetch("/api/auth/logout", { method: "POST" });
  } finally {
    window.location.replace("/login");
  }
});

document.querySelectorAll("select.select-node").forEach((sel) => {
  sel.addEventListener("change", () => setNode(sel.value));
});

document.querySelectorAll("select.js-range").forEach((sel) => {
  sel.addEventListener("change", () => {
    document.querySelectorAll("select.js-range").forEach((other) => { other.value = sel.value; });
    document.getElementById("select-interval").value = "auto";
    state.interval = "auto";
    setFilter("range", sel.value);
  });
});

document.getElementById("btn-refresh-quotas").addEventListener("click", () => {
  // Dashboard first: quota cards older than it are ignored by the agent filter
  void loadDashboard({ refresh: true });
  void loadQuotas({ refresh: true });
});

document.getElementById("view-quotas").addEventListener("click", (e) => {
  const chip = e.target.closest("[data-jump-model]");
  if (chip) {
    state.selectedModel = chip.dataset.jumpModel;
    rerenderModels();
    location.hash = "#models";
    return;
  }
  const row = e.target.closest("tr.quota-row");
  if (!row) return;
  const id = row.dataset.quota;
  if (!state.openQuotas.delete(id)) state.openQuotas.add(id);
  if (state.quotas) renderQuotas(state.quotas);
});

document.getElementById("main").addEventListener("click", (e) => {
  const clear = e.target.closest("[data-clear]");
  if (clear) {
    if (clear.dataset.clear === "node") setNode("all");
    else setFilter(clear.dataset.clear, "all");
    if (clear.dataset.clear === "agent") document.getElementById("select-agent").value = "all";
    if (clear.dataset.clear === "model") document.getElementById("select-model-filter").value = "all";
    return;
  }
  const device = e.target.closest("[data-device]");
  if (device) {
    setNode(state.node === device.dataset.device ? "all" : device.dataset.device);
  }
});

document.getElementById("model-bars-list").addEventListener("click", (e) => {
  if (e.target.closest("[data-model-toggle]")) {
    state.showAllModels = !state.showAllModels;
  } else {
    const row = e.target.closest("[data-model]");
    if (!row) return;
    state.selectedModel = row.dataset.model;
  }
  rerenderModels();
});

document.getElementById("select-model").addEventListener("change", (e) => {
  if (!e.target.value) return;
  state.selectedModel = e.target.value;
  rerenderModels();
});

document.getElementById("btn-view-history").addEventListener("click", () => {
  const model = document.getElementById("model-detail").dataset.model;
  if (!model) return;
  setFilter("model", model);
  document.getElementById("select-model-filter").value = model;
  location.hash = "#history";
});

document.getElementById("model-metric-group").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-metric]");
  if (!btn) return;
  state.metric = btn.dataset.metric;
  redrawMetric();
});

document.getElementById("metric-group").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-metric]");
  if (!btn) return;
  state.metric = btn.dataset.metric;
  redrawMetric();
});

document.getElementById("chart-style-group").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-style]");
  if (btn) setChartStyle(btn.dataset.style);
});

document.getElementById("select-agent").addEventListener("change", (e) => setFilter("agent", e.target.value));
document.getElementById("select-model-filter").addEventListener("change", (e) => setFilter("model", e.target.value));
document.getElementById("select-interval").addEventListener("change", (e) => setFilter("interval", e.target.value));

document.getElementById("btn-reset-filters").addEventListener("click", () => {
  Object.assign(state, { agent: "all", model: "all", interval: "auto", metric: "tokens" });
  document.getElementById("select-agent").value = "all";
  document.getElementById("select-model-filter").value = "all";
  document.getElementById("select-interval").value = "auto";
  setChartStyle("single");
  redrawMetric();
  setNode("all");
});

document.getElementById("groupby-group").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-groupby]");
  if (!btn) return;
  state.search = "";
  document.getElementById("input-search").value = "";
  syncPressed("groupby-group", "groupby", btn.dataset.groupby);
  setFilter("groupBy", btn.dataset.groupby);
});

document.getElementById("input-search").addEventListener("input", (e) => {
  state.search = e.target.value;
  state.page = 1;
  rerenderTable();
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
  state.page = 1;
  syncSortControls();
  rerenderTable();
});

document.getElementById("select-sort").addEventListener("change", (e) => {
  [state.sortBy, state.sortDir] = e.target.value.split(":");
  state.page = 1;
  syncSortControls();
  rerenderTable();
});

document.getElementById("breakdown-tbody").addEventListener("click", (e) => {
  const row = e.target.closest("tr.data-row");
  if (!row) return;
  const key = row.dataset.row;
  if (!state.openRows.delete(key)) state.openRows.add(key);
  rerenderTable();
});

document.getElementById("pagination").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-page]");
  if (!btn || btn.disabled) return;
  state.page = Number(btn.dataset.page);
  rerenderTable();
  // Arrows disable at either end: keep keyboard focus inside the pager
  if (document.activeElement === document.body) {
    document.querySelector('#pagination [aria-current="page"]')?.focus({ preventScroll: true });
  }
});

document.getElementById("settings-tabs").addEventListener("click", (e) => {
  const tab = e.target.closest('[role="tab"]');
  if (tab) selectSettingsTab(tab);
});

document.getElementById("settings-tabs").addEventListener("keydown", (e) => {
  const tabs = [...e.currentTarget.querySelectorAll('[role="tab"]')];
  const at = tabs.indexOf(e.target);
  const next = { ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: tabs.length - 1 }[e.key];
  if (at < 0 || next === undefined) return;
  e.preventDefault();
  const tab = tabs[(next + tabs.length) % tabs.length];
  selectSettingsTab(tab);
  tab.focus();
});

document.getElementById("live-probes-switch").addEventListener("change", async (e) => {
  const enabled = e.target.checked;
  try {
    await apiJson("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ liveProbesEnabled: enabled }),
    });
    if (state.committedSettings) state.committedSettings.liveProbesEnabled = enabled;
    await loadQuotas({ refresh: enabled, liveOverride: enabled });
  } catch (err) {
    e.target.checked = !enabled;
    showError(`Could not update live quota mode: ${err.message}`);
  }
});

for (const id of ["cfg-monthly-usd", "cfg-daily-usd", "cfg-warn-pct"]) {
  document.getElementById(id).addEventListener("input", markDirty);
}

document.getElementById("btn-show-add-node").addEventListener("click", () => {
  showAddNodeForm(true);
  document.getElementById("new-node-name").focus();
});

// Enter inside the add-node fields adds the node rather than saving the whole form
document.getElementById("add-node-form").addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.target.tagName !== "INPUT") return;
  e.preventDefault();
  addDraftNode();
});

document.getElementById("btn-add-node").addEventListener("click", addDraftNode);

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

document.getElementById("remote-nodes-list").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-remove-node]");
  if (!btn || !state.settingsLoaded) return;
  btn.closest("[popover]")?.hidePopover();
  const gone = state.draftNodes.find((n) => n.id === btn.dataset.removeNode);
  if (gone) state.retiredNodes.set(gone.id, gone.url);
  state.draftNodes = state.draftNodes.filter((n) => n.id !== btn.dataset.removeNode);
  markDirty();
  renderNodeStrip(state.dashboard?.nodes || []);
});

document.getElementById("btn-cancel-settings").addEventListener("click", async () => {
  clearAddNodeForm();
  showAddNodeForm(false);
  state.settingsDraftRev += 1;
  if (state.committedSettings) {
    restoreDraft();
    state.settingsDirty = false;
    setSettingsStatus("Changes discarded.");
    return;
  }
  // No snapshot yet: the server is the only source, and a failed reload keeps the draft dirty
  state.settingsDirty = true;
  if (await loadSettingsDraft()) setSettingsStatus("Changes discarded.");
});

settingsForm.addEventListener("submit", (e) => {
  e.preventDefault();
  void saveSettings();
});

// Popovers sit in the top layer: place each one under the button that opened it
document.addEventListener("toggle", (e) => {
  const pop = e.target;
  if (!(pop instanceof HTMLElement) || !pop.classList.contains("popover") || e.newState !== "open") return;
  pop.style.top = "";
  pop.style.left = "";
  if (pop.classList.contains("filters-popover") && window.matchMedia("(max-width: 768px)").matches) return; // bottom sheet
  const invoker = document.querySelector(`[popovertarget="${CSS.escape(pop.id)}"]`);
  if (!invoker) return;
  const box = invoker.getBoundingClientRect();
  const below = box.bottom + 8;
  const fits = below + pop.offsetHeight <= window.innerHeight - 8;
  pop.style.top = `${fits ? below : Math.max(8, box.top - pop.offsetHeight - 8)}px`;
  pop.style.left = `${Math.max(8, Math.min(box.right - pop.offsetWidth, window.innerWidth - pop.offsetWidth - 8))}px`;
}, true);

// Redraw on the next frame: resizing inside the observer callback triggers its loop warning
let resizeFrame = 0;
new ResizeObserver(() => {
  if (resizeFrame) return;
  resizeFrame = requestAnimationFrame(() => {
    resizeFrame = 0;
    const next = Math.round(document.getElementById("chart-stage").clientWidth);
    if (next && state.dashboard && Math.abs(next - chartWidth) > 4) renderChart(state.dashboard.periods);
  });
}).observe(document.getElementById("chart-stage"));

// Live countdown tick every 30s + quiet periodic refresh every 60s
setInterval(() => {
  if (document.visibilityState === "hidden") return;
  if (state.quotas) renderQuotas(state.quotas);
}, 30_000);

setInterval(() => {
  if (document.visibilityState === "hidden") return;
  void loadDashboard();
  void loadQuotas();
}, 60_000);

// Initial parallel boot: fast usage first, live quotas asynchronously
syncAppearance();
syncSortControls();
applyRoute();
void loadDashboard();
void loadQuotas();
