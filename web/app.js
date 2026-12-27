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
const QUOTA_SORT_KEY = "openbill.quota-sort";
const RANGE_LABELS = {
  "24h": "Last 24 hours",
  "7d": "Last 7 days",
  "30d": "Last 30 days",
  "90d": "Last 90 days",
  all: "All time",
};
const VIEWS = ["quotas", "usage", "models", "history", "settings"];

function loadQuotaSort() {
  try {
    const saved = localStorage.getItem(QUOTA_SORT_KEY);
    if (saved === "urgency" || saved === "account") return saved;
  } catch {}
  return "urgency";
}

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
    effort = own(EFFORT_LABELS, level.toLowerCase(), "");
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
    } else if (Object.hasOwn(MODEL_WORDS, low)) {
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
  const used = Object.create(null);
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
  quotaSort: loadQuotaSort(),
  pinnedBucket: null,
  highlightedQuotaId: null,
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

/** One fixed decimal; never shows a non-zero share as 0.0%. */
function fmtShare(pct) {
  const v = finiteNum(pct);
  if (v > 0 && v < 0.1) return "<0.1%";
  return `${v.toFixed(1)}%`;
}

function fmtWholeShare(pct) {
  const v = finiteNum(pct);
  if (v > 0 && v < 0.5) return "<1%";
  return `${Math.round(v)}%`;
}

/** Largest Remainder integer percentages summing cleanly to 100 (or all 0 if total <= 0). */
function largestRemainderPcts(values) {
  const total = values.reduce((a, v) => a + Math.max(0, finiteNum(v)), 0);
  if (total <= 0) return values.map(() => 0);
  const exact = values.map((v) => (Math.max(0, finiteNum(v)) / total) * 100);
  const floors = exact.map((x) => Math.floor(x));
  const rem = 100 - floors.reduce((a, x) => a + x, 0);
  const order = exact
    .map((x, i) => ({ i, frac: x - floors[i], val: finiteNum(values[i]) }))
    .sort((a, b) => b.frac - a.frac || b.val - a.val || a.i - b.i);
  for (let k = 0; k < rem && k < order.length; k += 1) {
    floors[order[k].i] += 1;
  }
  return floors;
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

function parseTimestampMs(raw) {
  if (!raw || typeof raw !== "string") return NaN;
  const ms = Date.parse(raw);
  return Number.isFinite(ms) ? ms : NaN;
}

/** Time remaining until an ISO reset timestamp, as its two largest units: "1d 4h", "2h 14m". */
function formatResetCountdown(isoStr, now = Date.now()) {
  const targetMs = parseTimestampMs(isoStr);
  if (!Number.isFinite(targetMs)) return null;
  const left = targetMs - now;
  if (left <= 0) return { due: true, text: "Reset due", targetMs };
  const mins = Math.max(1, Math.floor(left / 60_000));
  const days = Math.floor(mins / 1440);
  const hours = Math.floor((mins % 1440) / 60);
  const parts = days > 0
    ? [`${days}d`, hours ? `${hours}h` : ""]
    : [hours ? `${hours}h` : "", mins % 60 ? `${mins % 60}m` : ""];
  return { due: false, text: parts.filter(Boolean).join(" "), targetMs };
}

function formatRelativeAge(isoStr, now = Date.now()) {
  const ms = parseTimestampMs(isoStr);
  if (!Number.isFinite(ms)) return "";
  const diff = Math.max(0, now - ms);
  if (diff < 60_000) return "just now";
  const mins = Math.floor(diff / 60_000);
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.floor(mins / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

function localDateIso(d = new Date()) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

/** Single rounded integer % used consistently across text, severity badge, and meter tone. */
function quotaPct(left) {
  return left === null ? null : Math.round(clampPct(left));
}

function severityInfo(left) {
  const pct = quotaPct(left);
  if (pct === null) return null;
  if (pct < 20) return { label: "Critical", cls: "sev-danger" };
  if (pct < 50) return { label: "Low", cls: "sev-warn" };
  return { label: "Safe", cls: "sev-ok" };
}

const EMAIL_RE = /^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;

function normalizeEmail(raw) {
  if (typeof raw !== "string") return "";
  const e = raw.trim().toLowerCase();
  return EMAIL_RE.test(e) ? e : "";
}

function firstNonEmpty(...vals) {
  for (const v of vals) {
    if (typeof v === "string") {
      const s = v.trim();
      if (s) return s;
    }
  }
  return "";
}

function shortenEmailHandle(str) {
  return String(str ?? "").replace(/\b([^\s@]+)@[^\s@]+\.[^\s@]+\b/g, "$1");
}

function formatBucketLabel(start, interval) {
  if (!start) return "";
  if (interval === "hour") return start.slice(11, 16);
  const d = new Date(`${start.slice(0, 10)}T00:00:00Z`);
  if (Number.isNaN(d.getTime())) return start;
  if (interval === "month") return d.toLocaleDateString("en-US", { month: "short", year: "numeric", timeZone: "UTC" });
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
}

function formatBucketDetailLabel(start, interval) {
  if (!start) return "";
  if (interval === "hour") {
    const d = new Date(`${start.slice(0, 10)}T00:00:00Z`);
    const dayStr = Number.isNaN(d.getTime())
      ? start.slice(0, 10)
      : d.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
    return `${dayStr}, ${start.slice(11, 16)}`;
  }
  return formatBucketLabel(start, interval);
}

function allowanceLeft(win) {
  if (!win || !win.available) return null;
  if (Number.isFinite(win.remainingPercent)) return clampPct(win.remainingPercent);
  if (Number.isFinite(win.usedPercent)) return clampPct(100 - win.usedPercent);
  return null;
}

/** Shared window-status resolver used across rows, drawers, sorting, and verdict. */
function windowStatus(win, now = Date.now()) {
  const left = allowanceLeft(win);
  const cd = formatResetCountdown(win?.resetsAt, now);
  const elapsed = Boolean(win?.resetDue || cd?.due);
  if (elapsed) {
    return { state: "elapsed", left: null, rawLeft: left, pct: null, sev: null, cd, estimatedReset: false };
  }
  if (left !== null) {
    return { state: "actionable", left, rawLeft: left, pct: quotaPct(left), sev: severityInfo(left), cd, estimatedReset: false };
  }
  return { state: "unreported", left: null, rawLeft: null, pct: null, sev: null, cd, estimatedReset: Boolean(cd) };
}

/** Allowance % that is currently actionable (not reset-due and not past resetsAt). */
function actionableLeft(win, now = Date.now()) {
  const st = windowStatus(win, now);
  return st.state === "actionable" ? st.left : null;
}

function toneForLeft(left) {
  const pct = quotaPct(left);
  if (pct === null) return "tone-muted";
  if (pct >= 50) return "tone-ok";
  if (pct >= 20) return "tone-warn";
  return "tone-danger";
}

/** Proportional fill for a bar track; non-zero values stay visible. */
function barFill(pct, color = "") {
  const width = clampPct(pct);
  const bg = color ? `;background:${color}` : "";
  return width > 0 ? `<i style="width:${width}%;min-width:4px${bg}"></i>` : "";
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

function readingTimestamp(p) {
  const role = String(p?.nodeRole ?? "").toLowerCase();
  const candidates = role === "wsl" ? [p?.fetchedAt, p?.observedAt] : [p?.observedAt, p?.fetchedAt];
  for (const ts of candidates) {
    if (Number.isFinite(parseTimestampMs(ts))) return ts;
  }
  return null;
}

function memberSnapshotMs(p, nodeById) {
  const explicit = parseTimestampMs(p?.windowStatsAt ?? p?.windowStats?.computedAt);
  if (Number.isFinite(explicit)) return explicit;
  const node = nodeById?.get(String(p?.nodeId));
  // Pushed nodes only refresh quotas_json on full pushes (events-only chunks leave observedAt/fetchedAt old),
  // so prefer observedAt/fetchedAt when present on pushed nodes and fall back to lastSyncAt for estimated rows.
  if (node?.push) {
    for (const candidate of [p?.observedAt, p?.fetchedAt, node?.lastSyncAt]) {
      const ms = parseTimestampMs(candidate);
      if (Number.isFinite(ms)) return ms;
    }
    return NaN;
  }
  const candidates = node?.online === false
    ? [p?.observedAt, p?.fetchedAt]
    : [node?.lastSyncAt, p?.observedAt, p?.fetchedAt];
  for (const candidate of candidates) {
    const ms = parseTimestampMs(candidate);
    if (Number.isFinite(ms)) return ms;
  }
  return NaN;
}

function isMemberReadingStale(m, nodeById, now = Date.now()) {
  if (!m) return false;
  const offline = nodeById?.get(String(m.nodeId))?.online === false;
  const tsMs = parseTimestampMs(readingTimestamp(m));
  const missingOrOld = !Number.isFinite(tsMs) || (now - tsMs > 600_000);
  return m.source === "cached_cli" || offline || missingOrOld || Boolean(m.staleError);
}

function isStaleOrCachedLiveReading(p, nodeById, now = Date.now()) {
  const contributors = [];
  if (p._fhMember && windowStatus(p.fiveHour, now).state === "actionable") contributors.push(p._fhMember);
  if (p._wkMember && windowStatus(p.weekly, now).state === "actionable") contributors.push(p._wkMember);
  if (contributors.length) {
    return contributors.some((m) => !isLiveSource(m.source) || isMemberReadingStale(m, nodeById, now));
  }
  const winnerNodeId = String(p._winnerNodeId ?? p.nodeId);
  const winnerOffline = nodeById?.get(winnerNodeId)?.online === false;
  const winnerStaleErr = p._winnerNodeId !== undefined ? p._winnerStaleError : p.staleError;
  const tsMs = parseTimestampMs(readingTimestamp(p));
  const missingOrOld = !Number.isFinite(tsMs) || (now - tsMs > 600_000);
  return p.source === "cached_cli" || winnerOffline || missingOrOld || Boolean(winnerStaleErr);
}

/** 2 = fresh verified live reading, 1 = cached/stale/offline reading, 0 = local/estimated. */
function quotaFreshnessRank(p, nodeById, now = Date.now()) {
  if (!isLiveSource(p?.source)) return 0;
  return isStaleOrCachedLiveReading(p, nodeById, now) ? 1 : 2;
}

/** Freshness/status descriptor with plain-English tooltip. Empty text when live and recent. */
function quotaFreshnessInfo(p, nodeById, now = Date.now()) {
  if (p.billingKind === "api") return null;
  if (p.refreshing) {
    return { text: "Checking…", kind: "checking", tooltip: "Live quota check is currently running" };
  }
  if (p.source === "local_log") {
    return { text: "Local log", kind: "local", tooltip: "Estimated from local agent logs; live check not used" };
  }
  if (p.source === "local-est" || p.source === "estimated") {
    return { text: "No live reading", kind: "est", tooltip: "No live quota reading yet; showing local estimate only" };
  }
  if (isStaleOrCachedLiveReading(p, nodeById, now)) {
    const ts = readingTimestamp(p);
    const age = formatRelativeAge(ts, now);
    return {
      text: age ? `Cached · ${age}` : "Cached",
      kind: "cached",
      tooltip: "Last successful reading; live data has not refreshed yet",
    };
  }
  return null;
}

function accountLabel(p) {
  const label = p.account?.label;
  if (typeof label !== "string" || !label || (p.billingKind === "api" && label.startsWith("API / BYOK"))) return "";
  return label;
}

function accountTip(p) {
  const a = p.account || {};
  const emails = Array.isArray(a.emails) && a.emails.length ? a.emails.join(", ") : a.email;
  return [emails || a.label, a.org, a.workspace, a.subscription, a.authMode].filter(Boolean).join(" · ");
}

function effectiveFiveHour(p, now = Date.now()) {
  // Weekly exhaustion only blocks the 5h window when the weekly window itself is actionable and <= 0
  return actionableLeft(p.weekly, now) === 0 && p.fiveHour?.available
    ? { ...p.fiveHour, usedPercent: 100, remainingPercent: 0 }
    : p.fiveHour;
}

function quotaUrgencyTuple(p, now = Date.now()) {
  const fh = effectiveFiveHour(p, now);
  const lefts = [actionableLeft(fh, now), actionableLeft(p.weekly, now)].filter((v) => v !== null);
  const minLeft = lefts.length ? Math.min(...lefts) : Infinity;
  const resets = [fh, p.weekly]
    .filter((w) => w?.available && !w?.resetDue)
    .map((w) => parseTimestampMs(w.resetsAt))
    .filter((ms) => Number.isFinite(ms) && ms > now);
  const nextReset = resets.length ? Math.min(...resets) : Infinity;
  return [minLeft, nextReset, quotaOrder(p)];
}

function compareUrgency(a, b, now = Date.now()) {
  const [aMin, aRes, aOrd] = quotaUrgencyTuple(a, now);
  const [bMin, bRes, bOrd] = quotaUrgencyTuple(b, now);
  if (aMin !== bMin) return aMin - bMin;
  if (aRes !== bRes) return aRes - bRes;
  if (aOrd !== bOrd) return aOrd - bOrd;
  return String(a.id).localeCompare(String(b.id));
}

function isLiveSource(source) {
  return source && source !== "estimated" && source !== "local-est" && source !== "local_log";
}

function normalizeMergeAgent(agent) {
  const raw = String(agent ?? "").trim();
  if (raw.startsWith(AGY_PROFILE_PREFIX)) {
    return `${AGY_PROFILE_PREFIX}${raw.slice(AGY_PROFILE_PREFIX.length).trim()}`;
  }
  return raw.toLowerCase();
}

function accountMergeMeta(p) {
  const a = p?.account || {};
  const norm = (v) => (typeof v === "string" ? v.trim().toLowerCase() : "");
  return { org: norm(a.org), workspace: norm(a.workspace), subscription: norm(a.subscription) };
}

function mergeMetaSignature(meta) {
  if (!meta.org && !meta.workspace && !meta.subscription) return "";
  return JSON.stringify([meta.org, meta.workspace, meta.subscription]);
}

function metaFieldCount(meta) {
  return (meta.org ? 1 : 0) + (meta.workspace ? 1 : 0) + (meta.subscription ? 1 : 0);
}

function metaCompatible(clusterMeta, rowMeta) {
  for (const field of ["org", "workspace", "subscription"]) {
    if (clusterMeta[field] && rowMeta[field] && clusterMeta[field] !== rowMeta[field]) {
      return false;
    }
  }
  return true;
}

/** Tier for choosing the winning quota reading across merged nodes. Timestamp wins within tier 3. */
function readingTier(p, now) {
  const fh = effectiveFiveHour(p, now);
  const hasActionable = actionableLeft(fh, now) !== null || actionableLeft(p.weekly, now) !== null;
  const live = isLiveSource(p.source) && (p.fiveHour?.available || p.weekly?.available);
  if (live && hasActionable) return 3;
  if (p.source === "local_log" && hasActionable) return 2;
  if (live) return 1;
  return 0;
}

/** Per-window tier so a newer incomplete reading never conceals an older actionable/exhausted window. */
function windowReadingTier(m, field, now) {
  const win = m?.[field];
  const st = windowStatus(win, now);
  const live = isLiveSource(m?.source);
  if (live && st.state === "actionable") return 3;
  if (m?.source === "local_log" && st.state === "actionable") return 2;
  if (st.state === "elapsed" || Boolean(st.cd)) return 1;
  return 0;
}

function pickBestWindow(members, field, nodeById, now) {
  const ranked = [...members].sort((a, b) => {
    const tDiff = windowReadingTier(b, field, now) - windowReadingTier(a, field, now);
    if (tDiff !== 0) return tDiff;
    const ta = parseTimestampMs(readingTimestamp(a));
    const tb = parseTimestampMs(readingTimestamp(b));
    const aHasTs = Number.isFinite(ta);
    const bHasTs = Number.isFinite(tb);
    if (aHasTs && bHasTs && ta !== tb) return tb - ta;
    if (aHasTs !== bHasTs) return bHasTs ? 1 : -1;
    const fDiff = quotaFreshnessRank(b, nodeById, now) - quotaFreshnessRank(a, nodeById, now);
    if (fDiff !== 0) return fDiff;
    return quotaOrder(a) - quotaOrder(b) || String(a.id).localeCompare(String(b.id));
  });
  return { window: ranked[0]?.[field], member: ranked[0] || null };
}

const FIVE_HOUR_MS = 5 * 3600_000;
const SEVEN_DAY_MS = 7 * 86400_000;
const THIRTY_DAY_MS = 30 * 86400_000;

function mergeTopModels(members) {
  const map = new Map();
  for (const m of members) {
    for (const tm of asList(m.windowStats?.topModels)) {
      if (!tm || typeof tm.model !== "string") continue;
      const key = tm.model.trim().toLowerCase();
      if (!key) continue;
      const cur = map.get(key) || { model: tm.model, tokens: 0, turns: 0, costUsd: 0 };
      cur.tokens += finiteNum(tm.tokens);
      cur.turns += finiteNum(tm.turns);
      cur.costUsd += finiteNum(tm.costUsd);
      map.set(key, cur);
    }
  }
  return [...map.values()].sort((a, b) => b.tokens - a.tokens).slice(0, 6);
}

/** Order-independent, conflict-proof dedupe of subscription rows sharing (agent, email) in All nodes view. */
function dedupeQuotaRows(plans, nodes, nodeNameFn, now = Date.now()) {
  const nodeById = new Map(nodes.map((n) => [String(n.id), n]));
  if (state.node !== "all") return plans.map((p) => ({ ...p, _members: [p], _nodeLabel: nodeNameFn(p) }));

  const bucketsByKey = new Map();
  const singletons = [];
  for (let idx = 0; idx < plans.length; idx += 1) {
    const p = plans[idx];
    const email = normalizeEmail(p.account?.email);
    if (!email) {
      singletons.push({ order: idx, row: { ...p, _members: [p], _nodeLabel: nodeNameFn(p) } });
      continue;
    }
    const key = `${normalizeMergeAgent(p.agent)}::${email}`;
    let bucket = bucketsByKey.get(key);
    if (!bucket) {
      bucket = { firstOrder: idx, key, rows: [] };
      bucketsByKey.set(key, bucket);
    }
    bucket.rows.push({ order: idx, row: p, meta: accountMergeMeta(p) });
  }

  const META_FIELDS = ["org", "workspace", "subscription"];
  const orderedGroups = [...singletons.map((s) => ({ order: s.order, single: s.row }))];
  for (const bucket of bucketsByKey.values()) {
    // Identify discriminating fields (any field with 2+ distinct non-empty values in this bucket).
    // Grouping by exact values of all discriminating fields is mathematically commutative & associative:
    // conflicting orgs/workspaces/subscriptions can NEVER bridge through a partial row, and ambiguous rows stay isolated.
    const discriminating = META_FIELDS.filter((field) => {
      const distinct = new Set(bucket.rows.map((r) => r.meta[field]).filter(Boolean));
      return distinct.size > 1;
    });

    const clusterMap = new Map();
    for (const item of bucket.rows) {
      const missingDisc = discriminating.some((f) => !item.meta[f]);
      if (missingDisc) {
        // Row omits a field that distinguishes conflicting accounts in this bucket -> keep unambiguously isolated
        orderedGroups.push({
          order: item.order,
          single: { ...item.row, _members: [item.row], _nodeLabel: nodeNameFn(item.row) },
        });
        continue;
      }
      const sig = discriminating.length
        ? JSON.stringify(discriminating.map((f) => [f, item.meta[f]]))
        : "";
      let cl = clusterMap.get(sig);
      if (!cl) {
        cl = { sig, order: item.order, members: [] };
        clusterMap.set(sig, cl);
      }
      cl.order = Math.min(cl.order, item.order);
      cl.members.push(item.row);
    }

    for (const cl of clusterMap.values()) {
      const groupId = cl.sig ? `${bucket.key}::${cl.sig}` : bucket.key;
      orderedGroups.push({ order: cl.order, groupId, members: cl.members });
    }
  }

  orderedGroups.sort((a, b) => a.order - b.order);

  return orderedGroups.map((entry) => {
    if (entry.single) return entry.single;
    const members = [...entry.members].sort((a, b) => {
      const ra = ROLE_ORDER.indexOf(String(a.nodeRole).toLowerCase());
      const rb = ROLE_ORDER.indexOf(String(b.nodeRole).toLowerCase());
      const rd = (ra < 0 ? ROLE_ORDER.length : ra) - (rb < 0 ? ROLE_ORDER.length : rb);
      return rd || String(a.id).localeCompare(String(b.id));
    });
    if (members.length === 1) return { ...members[0], _members: members, _nodeLabel: nodeNameFn(members[0]) };

    const freshest = [...members].sort((a, b) => {
      const tDiff = readingTier(b, now) - readingTier(a, now);
      if (tDiff !== 0) return tDiff;
      const ta = parseTimestampMs(readingTimestamp(a));
      const tb = parseTimestampMs(readingTimestamp(b));
      const aHasTs = Number.isFinite(ta);
      const bHasTs = Number.isFinite(tb);
      if (aHasTs && bHasTs && ta !== tb) return tb - ta;
      if (aHasTs !== bHasTs) return bHasTs ? 1 : -1;
      const fDiff = quotaFreshnessRank(b, nodeById, now) - quotaFreshnessRank(a, nodeById, now);
      if (fDiff !== 0) return fDiff;
      return quotaOrder(a) - quotaOrder(b) || String(a.id).localeCompare(String(b.id));
    })[0];

    // Resolve fiveHour and weekly independently along with their contributing member provenance
    const fhPick = pickBestWindow(members, "fiveHour", nodeById, now);
    const wkPick = pickBestWindow(members, "weekly", nodeById, now);
    const mergedFiveHour = fhPick.window;
    const mergedWeekly = wkPick.window;

    const isStaleMember = (m, maxAgeMs) => {
      const snapMs = memberSnapshotMs(m, nodeById);
      const offline = nodeById.get(String(m.nodeId))?.online === false;
      if (Number.isFinite(snapMs) && (now - snapMs > maxAgeMs)) return true;
      return offline && !Number.isFinite(snapMs);
    };
    const stale5hIds = new Set(members.filter((m) => isStaleMember(m, FIVE_HOUR_MS)).map((m) => String(m.id)));
    const stale7dIds = new Set(members.filter((m) => isStaleMember(m, SEVEN_DAY_MS)).map((m) => String(m.id)));
    const stale30dIds = new Set(members.filter((m) => isStaleMember(m, THIRTY_DAY_MS)).map((m) => String(m.id)));
    const fresh5h = members.filter((m) => !stale5hIds.has(String(m.id)));
    const fresh7d = members.filter((m) => !stale7dIds.has(String(m.id)));
    const scope30d = members.filter((m) => m.windowStats?.apiScope !== "all" && !stale30dIds.has(String(m.id)));
    const scopeAll = members.filter((m) => m.windowStats?.apiScope === "all" && !stale30dIds.has(String(m.id)));
    const has30dMembers = members.some((m) => m.windowStats?.apiScope !== "all");
    const scopeMembers = has30dMembers ? scope30d : scopeAll;
    const sumFrom = (list, field) => list.reduce((acc, m) => acc + finiteNum(m.windowStats?.[field]), 0);
    const nodeLabels = [...new Set(members.map(nodeNameFn))];
    const warnings = [...new Set(members.flatMap((m) => [m.staleError, m.error].filter(Boolean).map((w) => `${nodeNameFn(m)}: ${w}`)))];
    return {
      ...freshest,
      fiveHour: mergedFiveHour,
      weekly: mergedWeekly,
      id: `merged:${entry.groupId}`,
      refreshing: members.some((m) => m.refreshing),
      staleError: warnings[0] || null,
      error: warnings.slice(1).join(" · ") || null,
      _winnerNodeId: freshest.nodeId,
      _winnerStaleError: freshest.staleError || null,
      _fhMember: fhPick.member,
      _wkMember: wkPick.member,
      _nodeLabel: nodeLabels.join(" · "),
      _nodeParts: nodeLabels,
      _members: members,
      _stale5hIds: stale5hIds,
      _stale7dIds: stale7dIds,
      _stale5hNodes: [...new Set(members.filter((m) => stale5hIds.has(String(m.id))).map(nodeNameFn))],
      _stale7dNodes: [...new Set(members.filter((m) => stale7dIds.has(String(m.id))).map(nodeNameFn))],
      windowStats: {
        ...(freshest.windowStats || {}),
        apiScope: has30dMembers ? "30d" : "all",
        last5hTokens: sumFrom(fresh5h, "last5hTokens"),
        last5hCostUsd: sumFrom(fresh5h, "last5hCostUsd"),
        last5hTurns: sumFrom(fresh5h, "last5hTurns"),
        last7dTokens: sumFrom(fresh7d, "last7dTokens"),
        last7dCostUsd: sumFrom(fresh7d, "last7dCostUsd"),
        last7dTurns: sumFrom(fresh7d, "last7dTurns"),
        last30dTokens: sumFrom(scopeMembers, "last30dTokens"),
        last30dCostUsd: sumFrom(scopeMembers, "last30dCostUsd"),
        last30dTurns: sumFrom(scopeMembers, "last30dTurns"),
        topModels: mergeTopModels(scopeMembers),
      },
    };
  });
}

function meterHtml(left, label, muted = false) {
  const rounded = quotaPct(left);
  const tone = muted ? "tone-muted" : toneForLeft(rounded);
  return `<div class="meter ${tone}" role="meter" aria-label="${escapeHtml(label)}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${rounded ?? 0}" aria-valuetext="${rounded === null ? "Not reported" : `${rounded}% left`}"><i style="width:${rounded ?? 0}%"></i></div>`;
}

function quotaBurnLine(p) {
  const ws = p.windowStats || {};
  const parts = [];
  if (finiteNum(ws.last5hTokens) > 0) {
    parts.push(`5h: ${fmtCompact(ws.last5hTokens)} tok`);
  }
  if (finiteNum(ws.last7dTokens) > 0) {
    parts.push(`7d: ${fmtCompact(ws.last7dTokens)} tok`);
  }
  const poolCount = asList(p.groups).filter(Boolean).length;
  if (poolCount > 1) parts.push(`${poolCount} pools`);
  return parts.join(" · ");
}

function quotaCell(label, win, title, now = Date.now()) {
  const st = windowStatus(win, now);
  let resetHtml = `<span class="status-pill status-muted" title="Provider or node did not report this window">Not reported</span>`;
  if (st.state === "elapsed") {
    resetHtml = `<span class="status-pill status-warn" title="Reset window elapsed; awaiting next live check">Reset due</span>`;
  } else if (st.cd) {
    resetHtml = escapeHtml(st.estimatedReset ? `~${st.cd.text} est.` : `Resets in ${st.cd.text}`);
  } else if (st.state === "actionable") {
    resetHtml = "No reset time";
  }
  return `
    <td data-label="${label}">
      <span class="quota-pct-row">
        <span class="quota-pct">${st.pct === null ? "—" : `${st.pct}%`}</span>
        ${st.sev ? `<span class="sev-badge ${st.sev.cls}">${st.sev.label}</span>` : ""}
      </span>
      ${meterHtml(st.left, `${title} ${label}`, st.state !== "actionable")}
      <span class="quota-reset">${resetHtml}</span>
    </td>
  `;
}

function quotaWindowCardHtml(title, win, tok, cost, staleNodes, groupList, now) {
  const st = windowStatus(win, now);
  const scope = win?.meter && groupList.length ? humanizeModelSlugs(win.meter) : "";
  const resetText = st.state === "elapsed"
    ? "Reset due (awaiting live check)"
    : st.cd
      ? `${st.estimatedReset ? `Est. reset ~${st.cd.text}` : `Resets in ${st.cd.text}`} · ${formatLocalStamp(win.resetsAt, true)}`
      : st.state === "actionable" ? "No reset time reported" : "Not reported";
  const usageText = `${fmtCompact(tok)} tok (~${fmtUsd(cost)} est.)`;
  const staleNote = asList(staleNodes).length
    ? `Excludes stale snapshot from ${staleNodes.join(", ")}`
    : "";
  const badgeHtml = st.sev
    ? `<span class="sev-badge ${st.sev.cls}">${st.sev.label}</span>`
    : st.state === "elapsed"
      ? `<span class="status-pill status-warn">Reset due</span>`
      : `<span class="status-pill status-muted">Not reported</span>`;
  return `
    <section class="quota-window-card" aria-label="${escapeHtml(title)}">
      <div class="quota-window-head">
        <span class="quota-window-title">${escapeHtml(title)}${scope ? ` <span class="quota-window-scope">(${escapeHtml(scope)})</span>` : ""}</span>
        ${badgeHtml}
      </div>
      <div class="quota-window-pct">
        <strong>${st.pct === null ? "—" : `${st.pct}%`}</strong>
        <span class="muted">${st.state === "elapsed" ? "window elapsed · awaiting refresh" : st.pct === null ? "remaining unavailable" : `left · ${100 - st.pct}% used`}</span>
      </div>
      ${meterHtml(st.left, title, st.state !== "actionable")}
      <div class="quota-window-meta">
        <span>${escapeHtml(resetText)}</span>
        <span>Usage: ${escapeHtml(usageText)}</span>
        ${staleNote ? `<span class="muted">${escapeHtml(staleNote)}</span>` : ""}
      </div>
    </section>
  `;
}

function quotaDetailHtml(p, fiveHour, nodeNameFn, nodeById, now = Date.now()) {
  const ws = p.windowStats || {};
  const groupList = asList(p.groups).filter(Boolean);
  const extraList = asList(p.extra).filter(Boolean);
  const members = asList(p._members);

  const windowCards = `
    <div class="quota-window-cards">
      ${quotaWindowCardHtml("5-hour window", fiveHour, ws.last5hTokens, ws.last5hCostUsd, p._stale5hNodes, groupList, now)}
      ${quotaWindowCardHtml("Weekly window", p.weekly, ws.last7dTokens, ws.last7dCostUsd, p._stale7dNodes, groupList, now)}
    </div>
  `;

  const nodeBreakdown = members.length > 1
    ? `<div class="quota-node-breakdown">
        <h3>Per-node breakdown</h3>
        <div class="node-breakdown-wrap">
          <table class="node-breakdown-table">
            <thead>
              <tr>
                <th scope="col">Node</th>
                <th scope="col" class="num">5h usage</th>
                <th scope="col" class="num">7d usage</th>
                <th scope="col" class="num">Checked</th>
              </tr>
            </thead>
            <tbody>
              ${members.map((m) => {
                const mws = m.windowStats || {};
                const snapMs = memberSnapshotMs(m, nodeById);
                const checked = Number.isFinite(snapMs) ? formatRelativeAge(new Date(snapMs).toISOString(), now) : "—";
                const s5 = p._stale5hIds?.has(String(m.id));
                const s7 = p._stale7dIds?.has(String(m.id));
                return `
                  <tr>
                    <th scope="row">${escapeHtml(nodeNameFn(m))}</th>
                    <td class="num">${escapeHtml(`${fmtCompact(mws.last5hTokens)} tok (~${fmtUsd(mws.last5hCostUsd)})${s5 ? " · stale" : ""}`)}</td>
                    <td class="num">${escapeHtml(`${fmtCompact(mws.last7dTokens)} tok (~${fmtUsd(mws.last7dCostUsd)})${s7 ? " · stale" : ""}`)}</td>
                    <td class="num">${escapeHtml(checked || "—")}</td>
                  </tr>
                `;
              }).join("")}
            </tbody>
          </table>
        </div>
      </div>`
    : "";

  const groups = groupList.map((g) => `
    <div class="quota-group">
      <h3>${escapeHtml(humanizeModelSlugs(g.name))}${g.account ? ` <span>${escapeHtml(g.account)}</span>` : ""}</h3>
      ${[["5h", g.fiveHour], ["7d", g.weekly]].filter(([, w]) => w?.available || w?.resetDue).map(([label, w]) => {
        const st = windowStatus(w, now);
        const resetLabel = st.state === "elapsed"
          ? "Reset due"
          : st.cd ? `resets in ${st.cd.text}` : "";
        return `
          <div class="mini-meter">
            <span>${label}</span>
            ${meterHtml(st.left, `${g.name} ${label}`, st.state !== "actionable")}
            <span class="tabular">${st.pct === null ? "—" : `${st.pct}%`}</span>
            <span class="muted">${escapeHtml(resetLabel)}</span>
          </div>
        `;
      }).join("")}
      ${asList(g.extra).filter(Boolean).slice(0, 3).map((ex) => extraRow(ex, now)).join("")}
    </div>
  `).join("");
  const extras = !groupList.length && extraList.length
    ? `<div class="quota-group"><h3>Other limits</h3>${extraList.slice(0, 4).map((ex) => extraRow(ex, now)).join("")}</div>`
    : "";

  const models = asList(ws.topModels).filter((m) => m && typeof m.model === "string").slice(0, 6).map((m) => `
    <button type="button" class="chip" data-jump-model="${escapeHtml(m.model.toLowerCase())}" data-fk="chip:${escapeHtml(`${p.id}:${m.model}`)}" title="${escapeHtml(`${m.model} — ${fmtCompact(m.tokens)} tokens · ${fmtExact(m.turns)} turns`)}">${modelHtml(m.model)}</button>
  `).join("");

  const ts = readingTimestamp(p);
  const footerMeta = [
    accountTip(p) ? `<span><strong>Account:</strong> ${escapeHtml(accountTip(p))}</span>` : "",
    ts && isLiveSource(p.source)
      ? `<span><strong>Freshness:</strong> ${escapeHtml(`${formatLocalStamp(ts)} (${formatRelativeAge(ts, now)})`)}</span>`
      : p.source === "local_log"
        ? `<span><strong>Source:</strong> Local agent logs</span>`
        : "",
  ].filter(Boolean).join("");

  const warnings = [p.staleError, p.error].filter(Boolean)
    .map((w) => `<p class="warn-line">${WARN_ICON}<span>${escapeHtml(humanizeModelSlugs(w))}</span></p>`).join("");
  const note = typeof p.note === "string" && p.note && !p.note.startsWith("API-based usage") ? `<p class="quiet-note">${escapeHtml(humanizeModelSlugs(p.note))}</p>` : "";
  const credits = p.codexCredits ? `<p class="quiet-note">Extra credits available</p>` : "";

  return `
    ${warnings}
    ${windowCards}
    ${nodeBreakdown}
    ${groups || extras ? `<div class="quota-groups">${groups}${extras}</div>` : ""}
    ${(footerMeta || models) ? `<div class="quota-detail-footer">
      ${footerMeta ? `<div class="quota-detail-meta">${footerMeta}</div>` : ""}
      ${models ? `<div class="chips" role="group" aria-label="Active models">${models}</div>` : ""}
    </div>` : ""}
    ${note}${credits}
  `;
}

function extraRow(ex, now = Date.now()) {
  const normalized = {
    available: Number.isFinite(ex?.remainingPercent) || Number.isFinite(ex?.usedPercent),
    remainingPercent: ex?.remainingPercent,
    usedPercent: ex?.usedPercent,
    resetDue: ex?.resetDue,
    resetsAt: ex?.resetsAt,
  };
  const st = windowStatus(normalized, now);
  return `
    <div class="mini-meter">
      <span title="${escapeHtml(ex.label)}">${escapeHtml(humanizeModelSlugs(ex.label))}</span>
      ${meterHtml(st.left, String(ex.label ?? "Limit"), st.state !== "actionable")}
      <span class="tabular">${st.pct === null ? "—" : `${st.pct}%`}</span>
      <span class="muted">${st.state === "elapsed" ? "Reset due" : ""}</span>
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

function compactNodeLabel(raw) {
  return String(raw ?? "")
    .split(" · ")
    .map((part) => part.replace(/\s*\([^)]*\)/g, "").trim())
    .filter(Boolean)
    .join(" + ");
}

function verdictShortName(p) {
  const base = agentLabel(p.agent) || String(p.name ?? "");
  if (state.node !== "all") return base;
  const node = compactNodeLabel(p._nodeLabel);
  if (!node || (p._members && p._members.length > 1)) return base;
  return `${base} · ${node}`;
}

function renderQuotaVerdict(plans, nodeById, now = Date.now()) {
  const el = document.getElementById("quota-verdict");
  const mobileResetEl = document.getElementById("quota-next-reset-mobile");
  if (!el) return;
  const active = plans.map((p) => {
    const fh = effectiveFiveHour(p, now);
    const fhSt = windowStatus(fh, now);
    const wkSt = windowStatus(p.weekly, now);
    const fhAct = fhSt.state === "actionable" ? fhSt.left : null;
    const wkAct = wkSt.state === "actionable" ? wkSt.left : null;
    const actWindows = [
      fhAct !== null ? { name: "5h", left: fhAct, resetsAt: fh?.resetsAt } : null,
      wkAct !== null ? { name: "Weekly", left: wkAct, resetsAt: p.weekly?.resetsAt } : null,
    ].filter(Boolean);
    const constrainedWin = actWindows.length
      ? [...actWindows].sort((a, b) => {
        if (a.left !== b.left) return a.left - b.left;
        const ta = parseTimestampMs(a.resetsAt) || 0;
        const tb = parseTimestampMs(b.resetsAt) || 0;
        return tb - ta;
      })[0]
      : null;
    const minLeft = constrainedWin ? constrainedWin.left : null;
    const avgLeft = actWindows.length ? actWindows.reduce((a, w) => a + w.left, 0) / actWindows.length : null;
    const freshRank = quotaFreshnessRank(p, nodeById, now);
    const bothKnown = fhAct !== null && wkAct !== null;

    const resetCandidates = [];
    for (const [winName, win, st] of [["5h", fh, fhSt], ["Weekly", p.weekly, wkSt]]) {
      if (st.state === "elapsed" || !st.cd || st.cd.due) continue;
      resetCandidates.push({ windowName: winName, cd: st.cd, estimated: st.estimatedReset, p });
    }
    const anyDue = fhSt.state === "elapsed" || wkSt.state === "elapsed";
    return { p, fhAct, wkAct, bothKnown, constrainedWin, minLeft, avgLeft, freshRank, resetCandidates, anyDue };
  });

  // Include ALL subscription rows with actionable readings for constraint detection (matches Urgency table)
  const withAnyPct = active.filter((x) => x.minLeft !== null);
  const withLivePct = withAnyPct.filter((x) => isLiveSource(x.p.source));
  const allResets = active.flatMap((x) => x.resetCandidates);
  if (!withAnyPct.length && !allResets.length && !active.some((x) => x.anyDue)) {
    el.hidden = true;
    swapHtml(el, "");
    if (mobileResetEl) { mobileResetEl.hidden = true; swapHtml(mobileResetEl, ""); }
    return;
  }

  const byId = (a, b) => String(a.p.id).localeCompare(String(b.p.id));
  // Share exact urgency tie-breaker with Urgency sort
  const lowest = [...withAnyPct].sort((a, b) => compareUrgency(a.p, b.p, now))[0];
  const constrained = lowest && quotaPct(lowest.minLeft) < 50 ? lowest : null;
  const sev = constrained ? severityInfo(constrained.minLeft) : null;
  const incompleteCount = active.filter((x) => !x.bothKnown).length;
  const anyCachedOrLocal = withAnyPct.some((x) => x.freshRank < 2);

  const soonest = [...allResets].sort((a, b) => {
    if (a.estimated !== b.estimated) return a.estimated ? 1 : -1;
    if (a.cd.targetMs !== b.cd.targetMs) return a.cd.targetMs - b.cd.targetMs;
    return byId(a, b);
  })[0] || null;

  // Prefer fresh verified live accounts where BOTH 5h and Weekly are known and > 0
  const availableBest = withLivePct.filter((x) => x.minLeft > 0 && quotaPct(x.minLeft) > 0);
  const best = [...availableBest].sort((a, b) => {
    if (b.freshRank !== a.freshRank) return b.freshRank - a.freshRank;
    if (b.bothKnown !== a.bothKnown) return b.bothKnown ? 1 : -1;
    if (b.minLeft !== a.minLeft) return b.minLeft - a.minLeft;
    if ((b.avgLeft ?? 0) !== (a.avgLeft ?? 0)) return (b.avgLeft ?? 0) - (a.avgLeft ?? 0);
    return byId(a, b);
  })[0] || null;

  const itemBtn = (fullLabel, shortLabel, valueHtml, targetId, cls = "", tip = "") => targetId
    ? `<button type="button" class="verdict-item ${cls}" data-focus-quota="${escapeHtml(targetId)}" data-fk="verdict:${escapeHtml(fullLabel)}"${tip ? ` title="${escapeHtml(tip)}"` : ""}>
        <span class="verdict-label"><span class="vl-full">${fullLabel}</span><span class="vl-short">${shortLabel}</span></span>
        <span class="verdict-value">${valueHtml}</span>
      </button>`
    : `<div class="verdict-item ${cls}"${tip ? ` title="${escapeHtml(tip)}"` : ""}>
        <span class="verdict-label"><span class="vl-full">${fullLabel}</span><span class="vl-short">${shortLabel}</span></span>
        <span class="verdict-value">${valueHtml}</span>
      </div>`;

  const constrainedResetCd = constrained?.constrainedWin?.resetsAt
    ? formatResetCountdown(constrained.constrainedWin.resetsAt, now)
    : null;
  const constrainedResetInline = constrainedResetCd && !constrainedResetCd.due
    ? ` <span class="verdict-win muted">· resets ${escapeHtml(constrainedResetCd.text)}</span>`
    : "";
  const constrainedTip = constrained
    ? `${verdictShortName(constrained.p)} · ${constrained.constrainedWin.name} ${quotaPct(constrained.minLeft)}% ${sev.label}${constrainedResetCd && !constrainedResetCd.due ? ` · resets in ${constrainedResetCd.text}` : ""}`
    : "";

  const healthyLabel = incompleteCount > 0
    ? `Reported healthy (${incompleteCount} incomplete)`
    : anyCachedOrLocal
      ? "Reported healthy (cached)"
      : "All healthy";

  const constrainedHtml = !withAnyPct.length
    ? itemBtn("Most constrained", "Constrained", `<span class="muted">No live reading</span>`, null)
    : constrained
      ? itemBtn(
        "Most constrained",
        "Constrained",
        `<span class="verdict-name">${escapeHtml(verdictShortName(constrained.p))}</span> <span class="verdict-win">· ${escapeHtml(constrained.constrainedWin.name)}</span> <strong class="tabular">${quotaPct(constrained.minLeft)}%</strong> <span class="sev-badge ${sev.cls}">${sev.label}</span>${constrainedResetInline}`,
        String(constrained.p.id),
        "verdict-warn",
        constrainedTip,
      )
      : itemBtn(
        "Most constrained",
        "Constrained",
        `<span class="verdict-ok-text">${escapeHtml(healthyLabel)}</span>`,
        null,
        "verdict-ok",
      );

  const resetValueHtml = soonest
    ? `<span class="verdict-win">${escapeHtml(soonest.windowName)}</span> <strong class="tabular">${escapeHtml(soonest.estimated ? `~${soonest.cd.text} est.` : `in ${soonest.cd.text}`)}</strong> <span class="verdict-name muted">· ${escapeHtml(verdictShortName(soonest.p))}</span>`
    : `<span class="muted">None scheduled</span>`;
  const resetTip = soonest
    ? `${soonest.windowName} window ${soonest.estimated ? "estimated reset" : "resets"} in ${soonest.cd.text} (${verdictShortName(soonest.p)})`
    : "";
  const nextResetHtml = itemBtn(
    "Earliest reset",
    "Earliest reset",
    resetValueHtml,
    soonest ? String(soonest.p.id) : null,
    "verdict-reset-col",
    resetTip,
  );

  const bestWindowsHtml = best
    ? `<span class="verdict-windows tabular">${best.fhAct !== null ? `5h <strong>${quotaPct(best.fhAct)}%</strong>` : `5h <span class="muted">n/a</span>`} <span class="muted">·</span> ${best.wkAct !== null ? `7d <strong>${quotaPct(best.wkAct)}%</strong>` : `7d <span class="muted">n/a</span>`}</span>${best.freshRank < 2 ? ` <span class="status-pill status-cached">Cached</span>` : ""}`
    : "";
  const bestTip = best
    ? `${verdictShortName(best.p)} — ${best.fhAct !== null ? `5h ${quotaPct(best.fhAct)}%` : "5h unavailable"} · ${best.wkAct !== null ? `Weekly ${quotaPct(best.wkAct)}%` : "Weekly unavailable"}${best.freshRank < 2 ? " (cached reading)" : ""}`
    : "";
  const bestHtml = best
    ? itemBtn(
      "Best to use next",
      "Best next",
      `<span class="verdict-name">${escapeHtml(verdictShortName(best.p))}</span> <span class="verdict-sep" aria-hidden="true">—</span> ${bestWindowsHtml}`,
      String(best.p.id),
      "verdict-best-col",
      bestTip,
    )
    : !withLivePct.length
      ? itemBtn("Best to use next", "Best next", `<span class="muted">No live reading</span>`, null, "verdict-best-col")
      : itemBtn("Best to use next", "Best next", `<span class="tone-danger">No available account</span>`, null, "verdict-best-col");

  const html = [constrainedHtml, nextResetHtml, bestHtml].join("");
  el.hidden = false;
  swapHtml(el, html);

  if (mobileResetEl) {
    if (soonest) {
      mobileResetEl.hidden = false;
      swapHtml(mobileResetEl, `
        <button type="button" class="verdict-reset-bar" data-focus-quota="${escapeHtml(String(soonest.p.id))}" data-fk="verdict:mobile-reset" title="${escapeHtml(resetTip)}">
          <span class="verdict-label">Earliest reset</span>
          <span class="verdict-value">${resetValueHtml}</span>
        </button>
      `);
    } else {
      mobileResetEl.hidden = true;
      swapHtml(mobileResetEl, "");
    }
  }
}

function renderQuotas(payload) {
  const now = Date.now();
  const grid = document.getElementById("quota-grid");
  const apiWrap = document.getElementById("quota-api");
  const sub = document.getElementById("quota-subtitle");
  const sortSel = document.getElementById("select-quota-sort");
  if (sortSel) sortSel.value = state.quotaSort;
  sub.hidden = Boolean(payload.liveProbesEnabled);
  sub.textContent = payload.liveProbesEnabled ? "" : "Live checks are off. Showing local log estimates only.";
  renderSynced();

  const nodes = payload.nodes || [];
  const nodeById = new Map(nodes.map((n) => [String(n.id), n]));
  const roles = nodes.map((n) => n.role);
  const nodeName = (p) => shortNodeName(p.nodeName, p.nodeRole, roles);
  const providers = asList(payload.providers).filter(Boolean);
  // Idle rows collapse into one note, unless that would leave nothing at all to show
  let idle = providers.filter(isIdleRow);
  if (idle.length === providers.length) idle = [];
  const api = providers.filter((p) => p.billingKind === "api" && !idle.includes(p)).sort((a, b) => quotaOrder(a) - quotaOrder(b));
  const rawPlans = providers.filter((p) => p.billingKind !== "api" && !idle.includes(p));
  const mergedPlans = dedupeQuotaRows(rawPlans, nodes, nodeName, now);

  const plans = [...mergedPlans].sort((a, b) => {
    if (state.quotaSort === "account") return quotaOrder(a) - quotaOrder(b) || String(a.id).localeCompare(String(b.id));
    return compareUrgency(a, b, now);
  });

  renderQuotaVerdict(plans, nodeById, now);

  const rows = plans.map((p, i) => {
    const id = String(p.id);
    const open = state.openQuotas.has(id);
    const highlighted = state.highlightedQuotaId === id;
    const title = quotaTitle(p);
    const fresh = quotaFreshnessInfo(p, nodeById, now);
    const acctFull = accountLabel(p);
    const acctShort = shortenEmailHandle(acctFull);
    const burn = quotaBurnLine(p);
    const freshPill = fresh
      ? `<span class="status-pill status-${fresh.kind}" title="${escapeHtml(fresh.tooltip)}">${escapeHtml(fresh.text)}</span>`
      : "";
    const fiveHour = effectiveFiveHour(p, now);
    const nodeParts = asList(p._nodeParts).length ? p._nodeParts : [p._nodeLabel || nodeName(p)];
    const nodeHtml = nodeParts.map((part) => `<span class="node-token">${escapeHtml(part)}</span>`).join(`<span class="node-sep" aria-hidden="true">·</span>`);
    return `
      <tbody class="quota-item${open ? " is-open" : ""}${highlighted ? " is-highlighted" : ""}" data-quota-body="${escapeHtml(id)}">
        <tr class="quota-row" data-quota="${escapeHtml(id)}">
          <th scope="row">
            <button type="button" class="quota-toggle" aria-expanded="${open}" aria-controls="quota-detail-${i}" data-fk="quota:${escapeHtml(id)}">
              ${brandIcon(p.agent)}
              <span class="quota-id">
                <span class="quota-title">${escapeHtml(title)}</span>
                <span class="quota-sub" title="${escapeHtml(accountTip(p))}">
                  <span class="quota-nodes">${nodeHtml}</span>
                  ${freshPill}
                  ${p.staleError || p.error ? `<span class="quota-flag" title="Probe warning, expand for details">${WARN_ICON}<span class="sr-only">Has a probe warning</span></span>` : ""}
                </span>
                ${acctFull ? `<span class="quota-acct" title="${escapeHtml(accountTip(p))}"><span class="acct-full">${escapeHtml(acctFull)}</span><span class="acct-short">${escapeHtml(acctShort)}</span></span>` : ""}
                ${burn ? `<span class="quota-burn">${escapeHtml(burn)}</span>` : ""}
              </span>
              ${CHEVRON}
            </button>
          </th>
          ${quotaCell("5h left", fiveHour, title, now)}
          ${quotaCell("Weekly left", p.weekly, title, now)}
        </tr>
        <tr class="quota-detail" id="quota-detail-${i}"${open ? "" : " hidden"}>
          <td colspan="3">${open ? quotaDetailHtml(p, fiveHour, nodeName, nodeById, now) : ""}</td>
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
  const scopes = new Set(api.map((p) => (p.windowStats?.apiScope === "all" ? "All-time" : "30d")));
  const spendHeading = scopes.size === 1 ? `API-mode cost (${[...scopes][0]})` : "API-mode cost (30d / All-time)";
  return `
    <div class="api-usage">
      <div class="api-usage-head">
        <h2>API &amp; BYOK usage</h2>
        <p class="quiet-note">BYOK &amp; API-mode harnesses (may include catalog estimates); no subscription quota window</p>
      </div>
      <div class="panel">
        <table class="api-table">
          <thead><tr><th scope="col">Account</th><th scope="col">${escapeHtml(spendHeading)}</th><th scope="col">Tokens &amp; turns</th><th scope="col">Top models</th></tr></thead>
          <tbody>
            ${api.map((p) => {
              const ws = p.windowStats || {};
              const scope = ws.apiScope === "all" ? "All-time" : "30d";
              const providers = asList(ws.activeProviders).map(fmtProvider).join(", ");
              const models = asList(ws.topModels).filter((m) => m && typeof m.model === "string").slice(0, 3);
              const acctFull = accountLabel(p);
              const subline = [nodeName(p), acctFull, providers].filter(Boolean).join(" · ");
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
                  <td data-label="${scope} API-mode cost"><span class="api-metric"><strong>${fmtUsd(ws.last30dCostUsd)}</strong><span class="muted">${scope}</span></span></td>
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
  const turns = Math.max(0, finiteNum(totals.turns));
  const hasCoverageField = Number.isFinite(totals.unpricedTurns) && totals.unpricedTurns >= 0 && totals.unpricedTurns <= turns;
  const unpriced = hasCoverageField ? totals.unpricedTurns : 0;
  const pricedTurns = hasCoverageField ? Math.max(0, turns - unpriced) : 0;
  const pricedCoveragePct = turns > 0 && hasCoverageField ? ((pricedTurns / turns) * 100).toFixed(1) : "0.0";
  const coverageHtml = turns <= 0
    ? `<span class="hero-note">No turns recorded</span>`
    : !hasCoverageField
      ? `<span class="hero-note">Pricing coverage unavailable</span>`
      : unpriced > 0
        ? `<span class="hero-warn">${WARN_ICON}${plural(unpriced, "unpriced turn")} excluded (${pricedCoveragePct}% priced)</span>`
        : `<span class="hero-note">100% of active turns priced</span>`;
  const freshIn = finiteNum(totals.inputTokens);
  const cacheRead = finiteNum(totals.cacheReadTokens);
  const cacheWrite = finiteNum(totals.cacheWriteTokens);
  const derivedAllIn = freshIn + cacheRead + cacheWrite;
  const rawAllIn = Number.isFinite(totals.allInputTokens) ? Math.max(0, totals.allInputTokens) : null;
  const cacheConsistent = rawAllIn === null ? derivedAllIn >= cacheRead : rawAllIn >= cacheRead;
  const allIn = rawAllIn !== null ? Math.max(rawAllIn, derivedAllIn) : derivedAllIn;
  const output = finiteNum(totals.outputTokens);
  const reasoning = finiteNum(totals.reasoningTokens);
  const totalTok = Math.max(finiteNum(totals.totalTokens), allIn + output);
  const totalCost = finiteNum(totals.totalCostUsd);
  const avgTok = turns > 0 ? totalTok / turns : 0;
  const avgCost = hasCoverageField && pricedTurns > 0 && totalCost > 0 ? totalCost / pricedTurns : 0;
  const cacheHitPct = allIn > 0 && cacheConsistent ? clampPct((cacheRead / allIn) * 100) : null;

  swapHtml(document.getElementById("kpi-grid"), `
    <div class="hero-split">
      <div class="hero-cell">
        <span class="hero-label">API-mode cost <span class="hero-tag hero-tag-actual">Direct / est.</span></span>
        <span class="hero-value hero-value-actual">${fmtUsd(totals.billedCostUsd)}</span>
        <span class="hero-note">BYOK &amp; API harnesses (may include catalog estimates)</span>
      </div>
      <div class="hero-cell">
        <span class="hero-label">Plan equivalent <span class="hero-tag hero-tag-est">Est. · Not billed</span></span>
        <span class="hero-value hero-value-est"><span class="est-prefix" aria-hidden="true">~</span>${fmtUsd(totals.planEquivalentUsd)}</span>
        <span class="hero-note">Public API list-price equivalent · not charged</span>
        ${coverageHtml}
      </div>
    </div>
    <div class="activity-row">
      <div>
        <span class="hero-label">Total tokens</span>
        <span class="activity-value" title="${fmtExact(totalTok)} tokens">${fmtCompact(totalTok)}</span>
      </div>
      <div class="activity-facts">
        <span>${plural(turns, "turn")} · ${plural(totals.sessions, "session")}</span>
        <span class="muted">${plural(totals.projects, "project")} active</span>
      </div>
    </div>
    <div class="efficiency-strip" role="region" aria-label="Token efficiency breakdown">
      <div class="eff-cell">
        <span class="eff-label">Input tokens</span>
        <span class="eff-value tabular">${fmtCompact(allIn)}</span>
        <span class="eff-sub tabular">${fmtCompact(freshIn)} fresh · ${fmtCompact(cacheWrite)} write</span>
      </div>
      <div class="eff-cell">
        <span class="eff-label">Cache reads</span>
        <span class="eff-value tabular">${fmtCompact(cacheRead)}${cacheHitPct !== null ? ` <span class="eff-pill">${cacheHitPct.toFixed(1)}% of input</span>` : ""}</span>
        <span class="eff-sub">${cacheConsistent ? "Reused input context" : "Ratio unavailable"}</span>
      </div>
      <div class="eff-cell">
        <span class="eff-label">Output</span>
        <span class="eff-value tabular">${fmtCompact(output)}</span>
        <span class="eff-sub tabular">${reasoning > 0 ? `${fmtCompact(reasoning)} reasoning` : "No reasoning tokens"}</span>
      </div>
      <div class="eff-cell">
        <span class="eff-label">Per turn</span>
        <span class="eff-value tabular">${turns > 0 ? fmtCompact(avgTok) : "—"}</span>
        <span class="eff-sub tabular">${turns > 0 ? (avgCost > 0 ? `~${fmtUsd(avgCost)} / ${unpriced > 0 ? "priced turn" : "turn"} est.` : "Tokens per turn") : "No turns recorded"}</span>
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
    <div class="split-head"><h2>Device split</h2><span class="muted">Tokens, est. value &amp; share · click to filter</span></div>
    <ul class="device-list">
      ${devices.map((n) => {
        const pct = grand > 0 ? (finiteNum(n.totalTokens) / grand) * 100 : 0;
        const info = `${fmtCompact(n.totalTokens)} tokens · ${fmtUsd(n.costUsd)}`;
        return `
          <li>
            <button type="button" class="device-row" data-device="${escapeHtml(n.key)}" data-fk="device:${escapeHtml(n.key)}" aria-pressed="${state.node === n.key}" title="${escapeHtml(`Filter to ${n.name}: ${info} (${fmtShare(pct)})`)}">
              <span class="device-name">${escapeHtml(deviceName(n))}</span>
              <span class="bar-track" aria-hidden="true">${barFill(pct)}</span>
              <span class="device-meta tabular">${fmtCompact(n.totalTokens)} <span class="muted">· ${fmtUsd(n.costUsd)}</span></span>
              <span class="device-pct">${fmtShare(pct)}</span>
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

const PROVIDER_EXTRA_COLORS = {
  opencode: "var(--fam-other-1)",
  xai: "var(--fam-other-2)",
  nvidia: "var(--fam-openai-4)",
  moonshot: "var(--fam-other-3)",
  qwen: "var(--fam-deepseek-2)",
  meta: "var(--fam-google-3)",
};

function normalizeProviderKey(raw) {
  return String(raw ?? "").trim().toLowerCase() || "other";
}

function providerFamilyColor(providerKey) {
  const k = normalizeProviderKey(providerKey);
  if (k === "other") return "var(--chart-other)";
  if (k.includes("anthropic")) return "var(--fam-anthropic-1)";
  if (k.includes("openai")) return "var(--fam-openai-1)";
  if (k.includes("google")) return "var(--fam-google-1)";
  if (k.includes("deepseek")) return "var(--fam-deepseek-1)";
  return own(PROVIDER_EXTRA_COLORS, k, "var(--fam-other-1)");
}

function renderProviderMix(byProvider, byModel, isCost) {
  const mixEl = document.getElementById("provider-mix");
  if (!mixEl) return;
  const cleanModels = asList(byModel).filter((m) => m && typeof m === "object");
  const cleanProviders = asList(byProvider).filter((p) => p && typeof p === "object");
  const valOf = (p) => finiteNum(isCost ? p.costUsd : p.totalTokens);
  const modelCounts = new Map();
  for (const m of cleanModels) {
    const pk = normalizeProviderKey(firstNonEmpty(m.subtitle, m.provider));
    modelCounts.set(pk, (modelCounts.get(pk) || 0) + 1);
  }
  const source = cleanProviders.length
    ? cleanProviders
    : [...modelCounts.keys()].map((pk) => {
      const subset = cleanModels.filter((m) => normalizeProviderKey(firstNonEmpty(m.subtitle, m.provider)) === pk);
      return {
        provider: pk,
        modelsCount: modelCounts.get(pk) || 0,
        totalTokens: subset.reduce((a, m) => a + finiteNum(m.totalTokens), 0),
        costUsd: subset.reduce((a, m) => a + finiteNum(m.costUsd), 0),
      };
    });

  // Normalize and merge duplicate keys (including multiple "other" rows)
  const merged = new Map();
  for (const p of source) {
    const raw = firstNonEmpty(p.provider, p.key, p.name);
    const pk = normalizeProviderKey(raw);
    const val = valOf(p);
    if (val <= 0) continue;
    const count = finiteNum(p.modelsCount, modelCounts.get(pk) ?? 0);
    const cur = merged.get(pk) || { key: pk, val: 0, count: 0, hasBackendCount: false };
    cur.val += val;
    if (typeof p.modelsCount === "number" && Number.isFinite(p.modelsCount)) {
      cur.count = cur.hasBackendCount ? cur.count + p.modelsCount : p.modelsCount;
      cur.hasBackendCount = true;
    } else if (!cur.hasBackendCount) {
      cur.count = count;
    }
    merged.set(pk, cur);
  }

  const majors = [];
  let otherBucket = null;
  for (const entry of merged.values()) {
    if (entry.key === "other") {
      otherBucket = otherBucket
        ? { key: "other", val: otherBucket.val + entry.val, count: otherBucket.count + entry.count }
        : { key: "other", val: entry.val, count: entry.count };
    } else {
      majors.push(entry);
    }
  }
  majors.sort((a, b) => b.val - a.val || a.key.localeCompare(b.key));
  const MAX_MAJOR_PROVIDERS = 5;
  const shown = majors.slice(0, MAX_MAJOR_PROVIDERS);
  for (const overflow of majors.slice(MAX_MAJOR_PROVIDERS)) {
    otherBucket = otherBucket
      ? { key: "other", val: otherBucket.val + overflow.val, count: otherBucket.count + overflow.count }
      : { key: "other", val: overflow.val, count: overflow.count };
  }
  const ranked = [...shown, ...(otherBucket ? [otherBucket] : [])].map((entry) => ({
    key: entry.key,
    name: fmtProvider(entry.key),
    val: entry.val,
    count: entry.count,
    color: providerFamilyColor(entry.key),
  }));

  const total = ranked.reduce((a, p) => a + p.val, 0);
  if (!ranked.length || total <= 0) {
    mixEl.hidden = true;
    swapHtml(mixEl, "");
    return;
  }
  const pcts = largestRemainderPcts(ranked.map((p) => p.val));
  const pctLabel = (i) => (ranked[i].val > 0 && pcts[i] === 0 ? "<1%" : `${pcts[i]}%`);
  mixEl.hidden = false;
  swapHtml(mixEl, `
    <div class="provider-mix-head">
      <span class="provider-mix-title">Provider mix</span>
      <span class="muted">${plural(cleanModels.length, "model")} · by ${isCost ? "est. value" : "tokens"}</span>
    </div>
    <div class="provider-mix-bar" role="img" aria-label="${escapeHtml(ranked.map((p, i) => `${p.name} ${pctLabel(i)}`).join(", "))}">
      ${ranked.map((p, i) => `<span style="flex-grow:${Math.max(pcts[i], 0.5)};background:${p.color}" title="${escapeHtml(`${p.name}: ${pctLabel(i)}${p.count ? ` (${plural(p.count, "model")})` : ""}`)}"></span>`).join("")}
    </div>
    <div class="provider-mix-legend">
      ${ranked.map((p, i) => `<span class="legend-item"><span class="swatch" style="background:${p.color}"></span><span>${escapeHtml(p.name)} <strong class="tabular">${escapeHtml(pctLabel(i))}</strong>${p.count ? ` <span class="muted">(${p.count})</span>` : ""}</span></span>`).join("")}
    </div>
  `);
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

  const list = document.getElementById("model-bars-list");
  const detail = document.getElementById("model-detail");
  const isCost = state.metric === "cost";
  const valOf = (m) => finiteNum(isCost ? m.costUsd : m.totalTokens);
  const ranked = [...byModel].sort((a, b) => valOf(b) - valOf(a) || finiteNum(b.totalTokens) - finiteNum(a.totalTokens));
  const total = ranked.reduce((acc, m) => acc + valOf(m), 0);

  renderProviderMix(byProvider, ranked, isCost);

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
  const otherTokens = rest.reduce((acc, m) => acc + finiteNum(m.totalTokens), 0);
  const otherCost = rest.reduce((acc, m) => acc + finiteNum(m.costUsd), 0);
  const rowVals = [...shown.map((m) => valOf(m)), ...(rest.length ? [otherVal] : [])];
  const rowPcts = largestRemainderPcts(rowVals);
  const row = (val, pctWhole, tokens, cost, nameHtml, attrs, title, barColor = "", itemCls = "") => {
    const share = total > 0 ? (val / total) * 100 : 0;
    const pctText = share > 0 && pctWhole === 0 ? "<1%" : `${pctWhole}%`;
    return `
      <li${itemCls ? ` class="${itemCls}"` : ""}>
        <button type="button" class="model-row" ${attrs} title="${escapeHtml(title)}">
          <span class="model-label">${nameHtml}</span>
          <span class="bar-track" aria-hidden="true">${barFill(share, barColor)}</span>
          <span class="model-num model-tokens tabular">${fmtCompact(tokens)}</span>
          <span class="model-num model-cost tabular">${fmtUsd(cost)}</span>
          <span class="model-pct tabular">${pctText}</span>
        </button>
      </li>
    `;
  };

  swapHtml(list, `
    ${isCost && total <= 0 ? `<p class="quiet-note">No priced spend in this window. Switch to Tokens to compare models.</p>` : ""}
    <div class="model-col-head" aria-hidden="true">
      <span>Model</span>
      <span></span>
      <span class="num">Tokens</span>
      <span class="num">Est. value</span>
      <span class="num">Share</span>
    </div>
    <ul class="model-list">
      ${shown.map((m, idx) => row(
        valOf(m),
        rowPcts[idx],
        m.totalTokens,
        m.costUsd,
        `${modelHtml(m.name)}${qualifiers.has(m.key) ? `<span class="muted">${escapeHtml(qualifiers.get(m.key))}</span>` : ""}`,
        `data-model="${escapeHtml(m.key)}" data-fk="model:${escapeHtml(m.key)}" aria-pressed="${m.key === selectedKey}"`,
        `${m.name} — ${fmtCompact(m.totalTokens)} tokens · ${fmtUsd(m.costUsd)}`,
        providerFamilyColor(firstNonEmpty(m.subtitle, m.provider)),
      )).join("")}
      ${rest.length ? row(
        otherVal,
        rowPcts[shown.length],
        otherTokens,
        otherCost,
        `<span class="model-name">Other <span class="muted">(${rest.length} ${rest.length === 1 ? "model" : "models"})</span></span>`,
        `data-model-toggle data-fk="model-toggle"`,
        `${rest.length} more models — ${fmtCompact(otherTokens)} tokens · ${fmtUsd(otherCost)}`,
        "var(--chart-other)",
        "model-item-other",
      ) : ""}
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
  const parts = COMPOSITION.map(([name, field, cls]) => ({ name, cls, tokens: finiteNum(own(m, field, 0)) }));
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

  const filterBtn = document.getElementById("btn-filter-model");
  if (filterBtn) {
    const isActive = state.model === m.key;
    filterBtn.setAttribute("aria-pressed", String(isActive));
    filterBtn.textContent = isActive ? "Clear model filter ×" : `Filter dashboard by ${label.name}`;
  }

  swapHtml(document.getElementById("model-detail-title"), `
    <span class="model-detail-eyebrow">Selected model</span>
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

function fmtCostAxis(val, top) {
  if (val === 0) return "$0";
  if (top < 0.01) {
    return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 3, maximumFractionDigits: 4 }).format(val);
  }
  if (top < 0.2) {
    return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 3 }).format(val);
  }
  return usdAxisFmt.format(val);
}

function resolvePinnedIndex(buckets, interval, groupBy) {
  const pin = state.pinnedBucket;
  if (!pin) return null;
  if (pin.interval !== interval || pin.groupBy !== groupBy || pin.metric !== state.metric || pin.node !== state.node || pin.range !== state.range) {
    state.pinnedBucket = null;
    return null;
  }
  const idx = buckets.findIndex((b) => b.start === pin.start);
  if (idx < 0) {
    state.pinnedBucket = null;
    return null;
  }
  return idx;
}

let suppressNextFocusTooltip = false;

function clearPinnedBucket({ restoreFocus = false } = {}) {
  const prevStart = state.pinnedBucket?.start ?? null;
  state.pinnedBucket = null;
  const tooltip = document.getElementById("chart-tooltip");
  if (tooltip) tooltip.hidden = true;
  const sheet = document.getElementById("chart-detail-sheet");
  if (sheet) {
    sheet.hidden = true;
    sheet.innerHTML = "";
    sheet.dataset.rendered = "";
  }
  const stage = document.getElementById("chart-stage");
  if (stage) {
    stage.querySelectorAll(".chart-bar-hit").forEach((r) => {
      r.classList.remove("is-pinned");
      r.setAttribute("aria-pressed", "false");
    });
    stage.querySelectorAll(".chart-mark.is-selected").forEach((bar) => bar.classList.remove("is-selected"));
    stage.querySelectorAll(".chart-pin-col").forEach((col) => {
      col.style.display = "none";
      col.setAttribute("hidden", "hidden");
    });
    if (restoreFocus && prevStart) {
      const hits = [...stage.querySelectorAll(".chart-bar-hit")];
      const idx = hits.findIndex((r) => r.dataset.start === prevStart);
      if (idx >= 0) {
        hits.forEach((r, ri) => r.setAttribute("tabindex", ri === idx ? "0" : "-1"));
        chartFocus = idx;
        const target = hits[idx];
        if (document.activeElement !== target) {
          suppressNextFocusTooltip = true;
          target.focus({ preventScroll: true });
          suppressNextFocusTooltip = false;
        }
      }
    }
  }
}

function renderChartDetailSheet(sheet, idx, buckets, interval, partsOf, totalOf, fmtVal, stacked) {
  if (!sheet) return;
  if (idx === null || idx < 0 || idx >= buckets.length) {
    sheet.hidden = true;
    sheet.innerHTML = "";
    sheet.dataset.rendered = "";
    return;
  }
  const focusKey = sheet.contains(document.activeElement) ? document.activeElement.dataset.fk : null;
  const b = buckets[idx];
  const rows = partsOf(b).sort((x, y) => y.val - x.val);
  const atStart = idx === 0;
  const atEnd = idx === buckets.length - 1;
  sheet.hidden = false;
  sheet.innerHTML = `
    <div class="detail-sheet-head">
      <div class="detail-sheet-title">
        <span class="detail-sheet-tag">Selected</span>
        <strong>${escapeHtml(formatBucketDetailLabel(b.start, interval))}</strong>
        <span class="muted">· ${plural(b.turns, "turn")}</span>
      </div>
      <div class="detail-sheet-controls">
        <span class="detail-sheet-total tabular">${fmtVal(totalOf(b))}</span>
        <button type="button" class="icon-btn detail-sheet-nav" data-step-chart-detail="-1" data-fk="detail:prev" aria-label="Previous period"${atStart ? " disabled" : ""}>‹</button>
        <button type="button" class="icon-btn detail-sheet-nav" data-step-chart-detail="1" data-fk="detail:next" aria-label="Next period"${atEnd ? " disabled" : ""}>›</button>
        <button type="button" class="icon-btn detail-sheet-close" data-close-chart-detail data-fk="detail:close" aria-label="Close period details">✕</button>
      </div>
    </div>
    ${rows.length ? `<div class="detail-sheet-rows">
      ${rows.map((r) => `
        <div class="detail-sheet-row">
          <span class="legend-item">${stacked ? `<span class="swatch" style="background:${r.color}"></span>` : ""}${r.html}</span>
          <span class="tabular">${fmtVal(r.val)}</span>
        </div>
      `).join("")}
    </div>` : `<p class="quiet-note">No series breakdown for this period.</p>`}
  `;
  if (focusKey) {
    const target = sheet.querySelector(`[data-fk="${CSS.escape(focusKey)}"]`);
    if (target && !target.disabled) target.focus({ preventScroll: true });
    else sheet.querySelector('[data-fk="detail:close"]')?.focus({ preventScroll: true });
  }
}

let lastChartCtx = null;

function renderChart(periods) {
  const stage = document.getElementById("chart-stage");
  const legend = document.getElementById("chart-legend");
  const summaryEl = document.getElementById("chart-summary");
  const sheet = document.getElementById("chart-detail-sheet");
  const tooltip = document.getElementById("chart-tooltip");
  const hadStageFocus = stage.contains(document.activeElement);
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
  const partsOf = (b) => {
    const values = isCost ? b.costUsd : b.tokens;
    return [
      ...series.map((s, i) => ({ html: labelHtml(s), color: colors[i], val: finiteNum(own(values ?? {}, s.key, 0)) })),
      { html: "Other", color: OTHER_COLOR, val: finiteNum(isCost ? b.otherCostUsd : b.otherTokens) },
    ].filter((p) => p.val > 0);
  };
  const fmtVal = (v) => (isCost ? fmtUsd(v) : fmtCompact(v));

  document.getElementById("chart-title").textContent = `${own(INTERVAL_NAMES, interval, "Daily")} ${isCost ? "est. value" : "tokens"}`;

  const hasOther = buckets.some((b) => finiteNum(isCost ? b.otherCostUsd : b.otherTokens) > 0);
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
    if (summaryEl) { summaryEl.hidden = true; summaryEl.textContent = ""; }
    lastChartCtx = null;
    state.pinnedBucket = null;
    renderChartDetailSheet(sheet, null, buckets, interval, partsOf, totalOf, fmtVal, stacked);
    const hasTurns = buckets.some((b) => finiteNum(b.turns) > 0);
    const emptyMsg = isCost && hasTurns ? "No priced spend in this time window." : "No usage events in this time window.";
    stage.innerHTML = `<div class="empty-state">${emptyMsg}</div>`;
    return;
  }

  // Summary metrics: Peak, Avg (full bounded period count when backend caps empty buckets), and Today
  const vals = buckets.map(totalOf);
  let peakIdx = 0;
  for (let i = 1; i < vals.length; i += 1) {
    if (vals[i] > vals[peakIdx]) peakIdx = i;
  }
  const peakVal = vals[peakIdx];
  const totalSeriesVal = vals.reduce((a, v) => a + v, 0);
  const STEP_MS = { hour: 3600_000, day: 86400_000, week: 7 * 86400_000 };
  let avgDenom = vals.length;
  let avgIsActiveOnly = state.range === "all";
  const stepMs = own(STEP_MS, interval, 0);
  if (!avgIsActiveOnly && stepMs > 0 && buckets.length >= 2) {
    const firstMs = parseTimestampMs(buckets[0]?.start);
    const lastMs = parseTimestampMs(buckets[buckets.length - 1]?.start);
    const observedSpan = Number.isFinite(firstMs) && Number.isFinite(lastMs) && lastMs >= firstMs
      ? Math.round((lastMs - firstMs) / stepMs) + 1
      : vals.length;
    avgDenom = Math.max(vals.length, observedSpan);
  }
  const avgVal = avgDenom > 0 ? totalSeriesVal / avgDenom : 0;
  const todayIso = localDateIso();
  const todayIdx = interval === "day" ? buckets.findIndex((b) => String(b.start || "").slice(0, 10) === todayIso) : -1;
  if (summaryEl) {
    const parts = [
      `Peak ${fmtVal(peakVal)} (${formatBucketDetailLabel(buckets[peakIdx].start, interval)})`,
      `${avgIsActiveOnly ? "Avg (active)" : "Avg"} ${fmtVal(avgVal)}`,
      todayIdx >= 0 ? `Today ${fmtVal(vals[todayIdx])}` : "",
    ].filter(Boolean);
    summaryEl.textContent = parts.join(" · ");
    summaryEl.hidden = false;
  }

  let pinnedIdx = resolvePinnedIndex(buckets, interval, groupBy);
  lastChartCtx = { buckets, interval, groupBy };

  // Draw at the real pixel width so axis text is never stretched
  const width = Math.max(260, chartWidth);
  const height = width < 500 ? 196 : 280;
  const padL = isCost ? 58 : 46;
  const wideAvgPill = width >= 540;
  const avgLabelText = wideAvgPill ? `Avg ${fmtVal(avgVal)}` : "Avg";
  const padR = wideAvgPill ? Math.min(108, Math.max(66, avgLabelText.length * 6.8 + 14)) : 46;
  const padT = 16;
  const padB = 28;
  const plotW = Math.max(120, width - padL - padR);
  const plotH = height - padT - padB;
  const plotTop = padT;
  const plotBottom = padT + plotH;

  const maxVal = Math.max(...vals, 1e-6);
  const step = niceStep(maxVal, width < 500 ? 3 : 5);
  const tickCount = Math.ceil(maxVal / step - 1e-9);
  const top = step * tickCount;

  const n = buckets.length;
  const barStep = plotW / n;
  const barW = Math.min(40, Math.max(Math.min(1.5, barStep), barStep * 0.72));
  const maxLabels = Math.max(2, Math.floor(plotW / 58));
  // Longer daily ranges read best in whole weeks
  const strides = interval === "day" && n > 14 ? [7, 14, 28] : own(TICK_STRIDES, interval, TICK_STRIDES.day);
  const stride = strides.find((s) => Math.ceil(n / s) <= maxLabels) ?? Math.ceil(n / maxLabels);
  chartFocus = Math.min(Math.max(0, chartFocus), n - 1);

  const yAxis = Array.from({ length: tickCount + 1 }, (_, i) => {
    const val = step * i;
    const y = finiteNum(plotTop + plotH * (1 - val / top), plotBottom);
    const lbl = isCost ? fmtCostAxis(val, top) : fmtCompact(val);
    return `
      <line x1="${padL}" y1="${y}" x2="${padL + plotW}" y2="${y}" class="chart-grid-line"/>
      <text x="${padL - 8}" y="${y + 4}" text-anchor="end" class="chart-axis-text">${escapeHtml(lbl)}</text>
    `;
  }).join("");

  const xAxis = buckets.map((b, i) => {
    if (i % stride !== 0) return "";
    const cx = padL + i * barStep + barStep / 2;
    const anchor = cx + 26 > padL + plotW ? "end" : "middle";
    return `
      <line x1="${cx.toFixed(1)}" y1="${plotTop}" x2="${cx.toFixed(1)}" y2="${plotBottom}" class="chart-grid-line"/>
      <text x="${cx.toFixed(1)}" y="${height - 8}" text-anchor="${anchor}" class="chart-axis-text">${escapeHtml(formatBucketLabel(b.start, interval))}</text>
    `;
  }).join("");

  const pinCols = buckets.map((_, i) => (
    `<rect class="chart-pin-col" data-pincol="${i}" x="${(padL + i * barStep).toFixed(1)}" y="${plotTop}" width="${barStep.toFixed(1)}" height="${plotH}"${pinnedIdx === i ? "" : ' hidden="hidden" style="display:none"'}/>`
  )).join("");

  const avgY = Math.max(plotTop, Math.min(plotBottom, finiteNum(plotTop + plotH * (1 - avgVal / top), plotBottom)));
  const avgPillY = Math.max(plotTop + 8, Math.min(plotBottom - 8, avgY));
  const avgPillW = Math.max(39, padR - 6);
  const avgLine = avgVal > 0
    ? `<line x1="${padL}" y1="${avgY.toFixed(1)}" x2="${padL + plotW + 2}" y2="${avgY.toFixed(1)}" class="chart-avg-line"/>
       <rect x="${(padL + plotW + 3).toFixed(1)}" y="${(avgPillY - 8.5).toFixed(1)}" width="${avgPillW.toFixed(1)}" height="17" rx="4" class="chart-avg-pill"/>
       <text x="${(padL + plotW + 3 + avgPillW / 2).toFixed(1)}" y="${(avgPillY + 3.8).toFixed(1)}" text-anchor="middle" class="chart-avg-label">${escapeHtml(avgLabelText)}</text>`
    : "";

  const bars = buckets.map((b, i) => {
    const x = padL + i * barStep + (barStep - barW) / 2;
    const dispTotal = totalOf(b);
    let rawSegs = stacked ? partsOf(b) : [{ color: "var(--accent)", val: dispTotal }];
    let posSum = rawSegs.reduce((acc, s) => acc + Math.max(0, s.val), 0);
    if (stacked && dispTotal > 0 && posSum <= 0) {
      rawSegs = [{ color: OTHER_COLOR, val: dispTotal }];
      posSum = dispTotal;
    }
    const scale = posSum > 0 && dispTotal > 0 ? dispTotal / posSum : 1;
    let y = plotBottom;
    const selCls = pinnedIdx === i ? " is-selected" : "";
    const rects = rawSegs.map((seg) => {
      if (seg.val <= 0) return "";
      const rawH = Math.max(0, finiteNum(((seg.val * scale) / top) * plotH));
      const avail = Math.max(0, y - plotTop);
      const h = Math.min(avail, rawH > 0 ? Math.max(1, rawH) : 0);
      if (h <= 0) return "";
      y = Math.max(plotTop, y - h);
      return `<rect class="chart-mark${selCls}" data-bar-idx="${i}" x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" fill="${seg.color}"/>`;
    }).join("");
    const cx = padL + i * barStep + barStep / 2;
    const dotY = Math.max(plotTop - 6, y - 6);
    const marker = i === peakIdx && peakVal > 0
      ? `<circle class="chart-peak-dot" cx="${cx.toFixed(1)}" cy="${dotY.toFixed(1)}" r="3"/>`
      : (i === todayIdx && vals[i] > 0
        ? `<circle class="chart-today-dot" cx="${cx.toFixed(1)}" cy="${dotY.toFixed(1)}" r="2.75"/>`
        : "");
    return `${rects}${marker}`;
  }).join("");

  const hits = buckets.map((b, i) => {
    const pinned = pinnedIdx === i;
    return `<rect class="chart-bar-hit${pinned ? " is-pinned" : ""}" data-bidx="${i}" data-start="${escapeHtml(String(b.start || ""))}" x="${(padL + i * barStep).toFixed(1)}" y="${plotTop}" width="${barStep.toFixed(1)}" height="${plotH}" tabindex="${i === chartFocus ? 0 : -1}" role="button" aria-pressed="${pinned}" aria-label="${escapeHtml(`${formatBucketLabel(b.start, interval)}: ${fmtVal(totalOf(b))}${isCost ? "" : " tokens"}, ${plural(b.turns, "turn")}. Press Enter or click for details.`)}"/>`;
  }).join("");

  stage.innerHTML = `
    <svg class="chart-svg" viewBox="0 0 ${width} ${height}" style="height:${height}px" role="group" aria-label="Usage history bar chart. Use arrow keys to move between bars and Enter to pin details.">
      ${yAxis}${xAxis}${pinCols}
      <line x1="${padL}" y1="${plotTop}" x2="${padL}" y2="${plotBottom}" class="chart-baseline"/>
      ${bars}
      ${avgLine}
      <line x1="${padL}" y1="${plotBottom}" x2="${padL + plotW}" y2="${plotBottom}" class="chart-baseline"/>
      ${hits}
    </svg>
  `;

  renderChartDetailSheet(sheet, pinnedIdx, buckets, interval, partsOf, totalOf, fmtVal, stacked);

  const canHover = window.matchMedia("(hover: hover)").matches && window.innerWidth > 768;
  const block = stage.closest(".chart-block");
  const allowTooltip = () => canHover && window.innerWidth > 768 && state.pinnedBucket === null;
  const show = (rect, point) => {
    if (!allowTooltip()) {
      tooltip.hidden = true;
      return;
    }
    const b = buckets[Number(rect.dataset.bidx)];
    const rows = partsOf(b).sort((x, y) => y.val - x.val);
    tooltip.innerHTML = `
      <div class="tooltip-title">${escapeHtml(formatBucketDetailLabel(b.start, interval))} · ${plural(b.turns, "turn")}</div>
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
  const syncPinVisuals = (activeIdx) => {
    rects.forEach((r, ri) => {
      const active = activeIdx === ri;
      r.classList.toggle("is-pinned", active);
      r.setAttribute("aria-pressed", String(active));
    });
    stage.querySelectorAll(".chart-pin-col").forEach((col) => {
      const active = Number(col.dataset.pincol) === activeIdx;
      col.style.display = active ? "" : "none";
      if (active) col.removeAttribute("hidden");
      else col.setAttribute("hidden", "hidden");
    });
    stage.querySelectorAll(".chart-mark").forEach((bar) => {
      bar.classList.toggle("is-selected", Number(bar.dataset.barIdx) === activeIdx);
    });
  };
  const setFocusIdx = (idx) => {
    const clamped = Math.max(0, Math.min(rects.length - 1, idx));
    rects[chartFocus]?.setAttribute("tabindex", "-1");
    chartFocus = clamped;
    rects[chartFocus]?.setAttribute("tabindex", "0");
    return clamped;
  };
  const focusBar = (idx) => {
    const clamped = setFocusIdx(idx);
    rects[clamped]?.focus();
  };
  const togglePin = (idx) => {
    setFocusIdx(idx);
    const b = buckets[idx];
    const currentIdx = resolvePinnedIndex(buckets, interval, groupBy);
    pinnedIdx = currentIdx === idx ? null : idx;
    state.pinnedBucket = pinnedIdx === null
      ? null
      : { start: b.start, interval, groupBy, metric: state.metric, node: state.node, range: state.range };
    tooltip.hidden = true;
    syncPinVisuals(pinnedIdx);
    renderChartDetailSheet(sheet, pinnedIdx, buckets, interval, partsOf, totalOf, fmtVal, stacked);
  };
  stage.querySelector(".chart-svg")?.addEventListener("pointerleave", () => { tooltip.hidden = true; });
  rects.forEach((rect, i) => {
    if (canHover) {
      rect.addEventListener("pointerenter", (ev) => { if (ev.pointerType === "mouse" && allowTooltip()) show(rect, ev); });
      rect.addEventListener("pointermove", (ev) => { if (ev.pointerType === "mouse" && allowTooltip() && !tooltip.hidden) positionTooltip(ev, tooltip, block.getBoundingClientRect()); });
      rect.addEventListener("pointerleave", () => { tooltip.hidden = true; });
    }
    rect.addEventListener("click", () => togglePin(i));
    rect.addEventListener("focus", () => {
      if (suppressNextFocusTooltip) {
        suppressNextFocusTooltip = false;
        tooltip.hidden = true;
        return;
      }
      if (!allowTooltip()) {
        tooltip.hidden = true;
        return;
      }
      const box = rect.getBoundingClientRect();
      show(rect, { clientX: box.left + box.width / 2, clientY: box.top + 20 });
    });
    rect.addEventListener("blur", () => { tooltip.hidden = true; });
    rect.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        togglePin(i);
        return;
      }
      const next = own({ ArrowLeft: i - 1, ArrowRight: i + 1, Home: 0, End: rects.length - 1 }, ev.key, undefined);
      if (next === undefined) return;
      ev.preventDefault();
      focusBar(next);
    });
  });
  if (hadStageFocus) {
    suppressNextFocusTooltip = true;
    rects[chartFocus]?.focus({ preventScroll: true });
  }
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
    ["API-mode cost", fmtUsd(g.billedCostUsd)],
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

  const rangeTag = own(RANGE_LABELS, state.range, "");
  document.getElementById("table-title").textContent = `${nouns} (${fmtExact(matches.length)})${rangeTag ? ` · ${rangeTag}` : ""}`;
  document.getElementById("col-name").textContent = noun;
  document.getElementById("search-label").textContent = `Search ${nouns.toLowerCase()}`;
  document.getElementById("input-search").placeholder = `Search ${nouns.toLowerCase()}…`;

  const wholeTokens = finiteNum(totals.totalTokens);
  const sortField = state.sortBy === "sharePct" ? "totalTokens" : state.sortBy;
  const sorted = [...matches].sort((a, b) => {
    const dir = state.sortDir === "asc" ? 1 : -1;
    if (state.sortBy === "name") return displayName(a).localeCompare(displayName(b), undefined, { numeric: true }) * dir;
    return (finiteNum(own(a, sortField, 0)) - finiteNum(own(b, sortField, 0))) * dir;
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
  // Phones have no column headers: the sorted metric leads each row (Est. value when sorted by name or wide-only cols)
  const primary = ["turns", "totalTokens", "costUsd"].includes(state.sortBy) ? state.sortBy : "costUsd";
  const secondary = ["turns", "totalTokens", "costUsd"].filter((k) => k !== primary);
  const metricClass = (k) => (k === primary ? "m-primary" : `m-sec${secondary.indexOf(k) + 1}`);

  swapHtml(document.getElementById("breakdown-tbody"), visible.length ? visible.map((g, i) => {
    const key = `${groupBy}:${g.key}`;
    const open = state.openRows.has(key);
    const sw = swatches.get(g.key);
    const tip = groupBy === "model" ? g.name : g.subtitle || g.name;
    const sharePct = wholeTokens > 0 ? (finiteNum(g.totalTokens) / wholeTokens) * 100 : 0;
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
        <td class="num col-wide cell-cache">${clampPct(g.cacheHitPercent)}%</td>
        <td class="num col-wide cell-share">${fmtShare(sharePct)}</td>
        <td class="num cell-value ${metricClass("costUsd")}" title="Plan-equiv ${fmtUsd(g.planEquivalentUsd)} · API ${fmtUsd(g.billedCostUsd)}">${fmtUsd(g.costUsd)}</td>
      </tr>
      <tr class="row-detail" id="row-detail-${i}"${open ? "" : " hidden"}>
        <td colspan="6">${open ? rowDetailHtml(g, groupBy, wholeTokens) : ""}</td>
      </tr>
    `;
  }).join("") : `<tr class="row-empty"><td colspan="6"><div class="empty-state">No matching ${nouns.toLowerCase()} for the current filter.</div></td></tr>`);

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

const SORT_LABELS = {
  costUsd: "Est. value",
  totalTokens: "Tokens",
  turns: "Turns",
  cacheHitPercent: "Cache hit",
  sharePct: "Share",
  name: "Name",
};

const WIDE_ONLY_SORTS = new Set(["cacheHitPercent", "sharePct"]);
const narrowTableMq = window.matchMedia("(max-width: 1099px)");

/** Keep the column headers (desktop) and the sort select (phones) on the same state. */
function syncSortControls() {
  const isNarrow = narrowTableMq.matches;
  if (isNarrow && WIDE_ONLY_SORTS.has(state.sortBy)) {
    state.sortBy = "costUsd";
    state.sortDir = "desc";
  }
  document.querySelectorAll("#breakdown-table th[aria-sort]").forEach((th) => th.removeAttribute("aria-sort"));
  document.querySelector(`#breakdown-table [data-sort="${state.sortBy}"]`)?.closest("th")
    .setAttribute("aria-sort", state.sortDir === "desc" ? "descending" : "ascending");
  const sel = document.getElementById("select-sort");
  const entries = Object.entries(SORT_LABELS).filter(([key]) => !isNarrow || !WIDE_ONLY_SORTS.has(key));
  swapHtml(sel, entries.map(([key, label]) => {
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
  if (view !== "history") clearPinnedBucket();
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
  clearPinnedBucket();
  document.querySelectorAll("select.select-node").forEach((sel) => { sel.value = node; });
  renderActiveFilters();
  void loadDashboard();
  void loadQuotas();
}

function setFilter(key, value) {
  state[key] = value;
  state.page = 1;
  clearPinnedBucket();
  renderActiveFilters();
  void loadDashboard();
  void loadQuotas();
}

function redrawMetric() {
  clearPinnedBucket();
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
  clearPinnedBucket();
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

document.getElementById("select-quota-sort").addEventListener("change", (e) => {
  const val = e.target.value === "account" ? "account" : "urgency";
  state.quotaSort = val;
  try { localStorage.setItem(QUOTA_SORT_KEY, val); } catch {}
  if (state.quotas) renderQuotas(state.quotas);
});

let highlightTimer = null;
document.getElementById("view-quotas").addEventListener("click", (e) => {
  const focusBtn = e.target.closest("[data-focus-quota]");
  if (focusBtn) {
    const id = focusBtn.dataset.focusQuota;
    state.openQuotas.add(id);
    state.highlightedQuotaId = id;
    if (state.quotas) renderQuotas(state.quotas);
    const target = document.querySelector(`[data-quota-body="${CSS.escape(id)}"]`);
    if (target) {
      const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      target.scrollIntoView({ behavior: reduceMotion ? "instant" : "smooth", block: "center" });
      target.querySelector(".quota-toggle")?.focus({ preventScroll: true });
      clearTimeout(highlightTimer);
      highlightTimer = setTimeout(() => {
        if (state.highlightedQuotaId === id) {
          state.highlightedQuotaId = null;
          document.querySelector(`[data-quota-body="${CSS.escape(id)}"]`)?.classList.remove("is-highlighted");
        }
      }, 2200);
    }
    return;
  }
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

document.getElementById("chart-detail-sheet").addEventListener("click", (e) => {
  if (e.target.closest("[data-close-chart-detail]")) {
    clearPinnedBucket({ restoreFocus: true });
    return;
  }
  const stepBtn = e.target.closest("[data-step-chart-detail]");
  if (!stepBtn || !lastChartCtx) return;
  const { buckets, interval, groupBy } = lastChartCtx;
  const curIdx = resolvePinnedIndex(buckets, interval, groupBy);
  if (curIdx === null) return;
  const nextIdx = Math.max(0, Math.min(buckets.length - 1, curIdx + Number(stepBtn.dataset.stepChartDetail)));
  if (nextIdx === curIdx) return;
  chartFocus = nextIdx;
  state.pinnedBucket = {
    start: buckets[nextIdx].start,
    interval,
    groupBy,
    metric: state.metric,
    node: state.node,
    range: state.range,
  };
  if (state.dashboard) renderChart(state.dashboard.periods);
});

document.querySelector(".chart-block").addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  document.getElementById("chart-tooltip").hidden = true;
  if (!state.pinnedBucket) return;
  e.preventDefault();
  clearPinnedBucket({ restoreFocus: true });
});

narrowTableMq.addEventListener("change", () => {
  syncSortControls();
  rerenderTable();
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

document.getElementById("btn-filter-model").addEventListener("click", () => {
  const model = document.getElementById("model-detail").dataset.model;
  if (!model) return;
  const next = state.model === model ? "all" : model;
  setFilter("model", next);
  document.getElementById("select-model-filter").value = next;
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
  const next = own({ ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: tabs.length - 1 }, e.key, undefined);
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
  if ((pop.classList.contains("filters-popover") || pop.classList.contains("guide-popover"))
    && window.matchMedia("(max-width: 768px)").matches) return; // bottom sheet
  const candidates = [...document.querySelectorAll(`[popovertarget="${CSS.escape(pop.id)}"]`)];
  const invoker = (e.source instanceof HTMLElement ? e.source : null)
    || candidates.find((el) => el.getClientRects().length > 0)
    || candidates[0];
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
document.getElementById("select-quota-sort").value = state.quotaSort;
applyRoute();
void loadDashboard();
void loadQuotas();
