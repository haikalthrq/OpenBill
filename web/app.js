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
const CODEX_PROFILE_PREFIX = "codex:";
const FAMILY_SHADES = 5;
const OTHER_COLOR = "var(--chart-other)";
const TOP_MODELS = 5;
const DONUT_SLICES = 6;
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
const VIEWS = ["quotas", "usage", "models", "history", "diagnostics", "settings"];
const desktopMq = window.matchMedia("(min-width: 769px)");
const narrowQuotaMq = window.matchMedia("(min-width: 769px) and (max-width: 1023px)");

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
const EFFORT_LABELS = { none: "None", minimal: "Minimal", low: "Low", medium: "Medium", high: "High", xhigh: "xHigh", max: "Max" };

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

// Isolated profiles (`codex:<name>`, `agy:<name>`) share their provider family, one shade each
let profileColorMap = new Map();

function agentLabel(ag) {
  if (typeof ag !== "string") return "";
  if (ag.startsWith(AGY_PROFILE_PREFIX)) return `${AGENT_NAMES.agy} (${ag.slice(AGY_PROFILE_PREFIX.length)})`;
  if (ag.startsWith(CODEX_PROFILE_PREFIX)) return `${AGENT_NAMES.codex} (${ag.slice(CODEX_PROFILE_PREFIX.length)})`;
  return Object.hasOwn(AGENT_NAMES, ag) ? AGENT_NAMES[ag] : ag;
}

function agentColor(ag) {
  if (typeof ag !== "string") return undefined;
  if (ag.startsWith(AGY_PROFILE_PREFIX)) return profileColorMap.get(ag) ?? "var(--fam-google-2)";
  if (ag.startsWith(CODEX_PROFILE_PREFIX)) return profileColorMap.get(ag) ?? "var(--fam-openai-2)";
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
  dashboardNode: null,
  quotas: null,
  quotasNode: null,
  knownNodes: [],
  errors: { dashboard: "", quotas: "", diagnostics: "", general: "" },
  diagnostics: null,
  diagnosticsKey: null,
  diagnosticsLoading: false,
  diagnosticsSeq: 0,
  latestDiagnosticsSeq: 0,
  draftNodes: [],
  savedNodeIds: [],
  retiredNodes: new Map(), // id -> URL of remote nodes removed in this session
  committedSettings: null, // last settings known to be on the server
  settingsDraftRev: 0,
  settingsSaving: false,
  settingsLoaded: false,
  settingsDirty: false,
  liveSaving: false,
  liveProbesEnabled: null, // authoritative server setting; null until first read
  liveMutationRev: 0, // bumped when a Live Quotas toggle starts and when it ends
  lastView: "quotas", // where the Settings view returns to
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

const nonNegative = (v) => Math.max(0, finiteNum(v));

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

function isFullyUnpriced(row) {
  if (!row || !Number.isFinite(row.unpricedTurns) || row.unpricedTurns <= 0) return false;
  const turns = finiteNum(row.turns);
  return turns > 0 && row.unpricedTurns >= turns;
}

function fmtRowUsd(row, field = "costUsd") {
  if (isFullyUnpriced(row)) return "Unpriced";
  const base = fmtUsd(nonNegative(row?.[field]));
  if (Number.isFinite(row?.unpricedTurns) && row.unpricedTurns > 0) return `${base}*`;
  return base;
}

function unpricedTooltipSuffix(row) {
  if (!row || !Number.isFinite(row.unpricedTurns) || row.unpricedTurns <= 0) return "";
  if (isFullyUnpriced(row)) return ` · ${fmtExact(row.unpricedTurns)} unpriced (no catalog rate)`;
  return ` · ${fmtExact(row.unpricedTurns)} unpriced turns excluded`;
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

/** Window burn estimates: whole dollars once cents stop mattering. */
function fmtUsdShort(n) {
  const v = finiteNum(n);
  return v >= 10 ? `$${fmtExact(Math.round(v))}` : fmtUsd(v);
}

/** Largest Remainder integers summing cleanly to `units` (or all 0 if total <= 0). */
function largestRemainderPcts(values, units = 100) {
  const total = values.reduce((a, v) => a + Math.max(0, finiteNum(v)), 0);
  if (total <= 0) return values.map(() => 0);
  const exact = values.map((v) => (Math.max(0, finiteNum(v)) / total) * units);
  const floors = exact.map((x) => Math.floor(x));
  const rem = units - floors.reduce((a, x) => a + x, 0);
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
  const d = new Date(typeof isoStr === "number" ? parseTimestampMs(isoStr) : isoStr);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleString("en-US", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23", ...(withZone ? { timeZoneName: "short" } : {}) });
}

function formatClock(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZoneName: "short" });
}

// Same epoch bounds as openbill/pacing.py
const MIN_VALID_TS_MS = 1_577_836_800_000; // 2020-01-01 UTC
const MAX_VALID_TS_MS = 4_102_444_800_000; // 2100-01-01 UTC

/** ISO string or numeric epoch (seconds or ms) to epoch ms; NaN when malformed or out of bounds. */
function parseTimestampMs(raw) {
  let ms = NaN;
  const text = typeof raw === "string" ? raw.trim() : "";
  if (typeof raw === "number" || /^\d+$/.test(text)) {
    const num = Number(raw);
    ms = num >= 1e9 && num < 1e11 ? num * 1000 : num;
  } else if (text) {
    // A stamp without a zone is UTC, as on the server
    ms = Date.parse(/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?$/.test(text) ? `${text}Z` : text);
  }
  return ms >= MIN_VALID_TS_MS && ms <= MAX_VALID_TS_MS ? ms : NaN;
}

/** Time remaining until an ISO reset timestamp, as its two largest units: "1d 4h", "2h 14m". */
function formatResetCountdown(isoStr, now = Date.now()) {
  const targetMs = parseTimestampMs(isoStr);
  if (!Number.isFinite(targetMs)) return null;
  const left = targetMs - now;
  if (left <= 0) return { due: true, text: "Reset due", targetMs };
  return { due: false, text: formatDuration(left), targetMs };
}

/** A positive number of milliseconds as its two largest units. */
function formatDuration(left) {
  const mins = Math.max(1, Math.floor(left / 60_000));
  const days = Math.floor(mins / 1440);
  const hours = Math.floor((mins % 1440) / 60);
  const parts = days > 0
    ? [`${days}d`, hours ? `${hours}h` : ""]
    : [hours ? `${hours}h` : "", mins % 60 ? `${mins % 60}m` : ""];
  return parts.filter(Boolean).join(" ");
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
const ACCT_ALIAS_RE = /^acct:[a-f0-9]{8}$/i;

function normalizeEmail(raw) {
  if (typeof raw !== "string") return "";
  const e = raw.trim().toLowerCase();
  return EMAIL_RE.test(e) ? e : "";
}

function normalizeAccountKey(raw) {
  const email = normalizeEmail(raw);
  if (email) return email;
  if (typeof raw !== "string") return "";
  const trimmed = raw.trim().toLowerCase();
  return ACCT_ALIAS_RE.test(trimmed) ? trimmed : "";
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

function currentDashboard() {
  return state.dashboard && state.dashboardNode === state.node ? state.dashboard : null;
}

function currentQuotas() {
  return state.quotas && state.quotasNode === state.node ? state.quotas : null;
}

function knownNodes() {
  return state.dashboard?.nodes || state.knownNodes || [];
}

function renderQuotaPlaceholder(text) {
  const verdict = document.getElementById("quota-verdict");
  if (verdict) { verdict.hidden = true; swapHtml(verdict, ""); }
  const grid = document.getElementById("quota-grid");
  if (grid) swapHtml(grid, `<div class="panel empty-state">${escapeHtml(text)}</div>`);
  const apiWrap = document.getElementById("quota-api");
  if (apiWrap) swapHtml(apiWrap, "");
}

function renderDashboardPlaceholder(text) {
  const brandSub = document.getElementById("brand-sub");
  if (brandSub) { brandSub.textContent = ""; brandSub.title = ""; }
  const kpi = document.getElementById("kpi-grid");
  if (kpi) swapHtml(kpi, `<div class="kpi-card"><span class="kpi-label">Usage</span><span class="kpi-note">${escapeHtml(text)}</span></div>`);
  const bWrap = document.getElementById("budget-bar-container");
  if (bWrap) { bWrap.hidden = true; swapHtml(bWrap, ""); }
  const mix = document.getElementById("provider-mix");
  if (mix) { mix.hidden = true; swapHtml(mix, ""); }
  const donut = document.getElementById("model-donut");
  if (donut) swapHtml(donut, `<div class="empty-state">${escapeHtml(text)}</div>`);
  const mList = document.getElementById("model-bars-list");
  if (mList) swapHtml(mList, `<div class="empty-state">${escapeHtml(text)}</div>`);
  const mDetail = document.getElementById("model-detail");
  if (mDetail) mDetail.hidden = true;
  const legend = document.getElementById("chart-legend");
  if (legend) { legend.hidden = true; legend.innerHTML = ""; }
  const stage = document.getElementById("chart-stage");
  if (stage) stage.innerHTML = `<div class="empty-state">${escapeHtml(text)}</div>`;
  const summary = document.getElementById("chart-summary");
  if (summary) { summary.hidden = true; summary.textContent = ""; }
  const titleEl = document.getElementById("table-title");
  if (titleEl) titleEl.textContent = own(GROUP_NOUNS, state.groupBy, GROUP_NOUNS.project)[1];
  const cols = narrowTableMq.matches ? 4 : 8;
  const tbody = document.getElementById("breakdown-tbody");
  if (tbody) swapHtml(tbody, `<tr><td colspan="${cols}" class="empty-state">${escapeHtml(text)}</td></tr>`);
  const pag = document.getElementById("pagination");
  if (pag) swapHtml(pag, "");
}

function showError(msg, channel = "general") {
  state.errors[channel] = msg || "";
  if (channel === "quotas" && msg && !currentQuotas()) {
    renderQuotaPlaceholder("Quota data unavailable for this node.");
  }
  if (channel === "dashboard" && msg && !currentDashboard()) {
    renderDashboardPlaceholder("Telemetry unavailable for this node.");
  }
  const el = document.getElementById("error-banner");
  const active = Object.values(state.errors).filter(Boolean);
  if (!active.length) {
    el.hidden = true;
    el.textContent = "";
  } else {
    el.hidden = false;
    el.textContent = active.join(" · ");
  }
}

function renderAgentOptions(availableAgents) {
  const sel = document.getElementById("select-agent");
  if (!sel || !availableAgents?.length) return;
  const options = availableAgents.filter((a) => typeof a?.key === "string");
  // Idle remote/pushed profiles may only be known from their quota cards. Cards requested before
  // the current dashboard or for another node are ignored, so they cannot leak across scopes.
  const staleQuotas = state.quotasSeq < state.dashboardSeq
    || (state.quotasNode != null && state.quotasNode !== state.node);
  for (const card of (!staleQuotas && state.quotas?.providers) || []) {
    const agent = card?.agent;
    if (typeof agent !== "string") continue;
    const prefix = [CODEX_PROFILE_PREFIX, AGY_PROFILE_PREFIX].find((p) => agent.startsWith(p));
    if (!prefix || options.some((a) => a.key === agent)) continue;
    const after = options.reduce(
      (at, a, i) => (a.key === prefix.slice(0, -1) || a.key.startsWith(prefix) ? i : at),
      options.length - 1,
    );
    options.splice(after + 1, 0, { key: agent, name: agentLabel(agent) });
  }
  profileColorMap = new Map(
    [[CODEX_PROFILE_PREFIX, "openai"], [AGY_PROFILE_PREFIX, "google"]].flatMap(([prefix, family]) =>
      options
        .filter((a) => a.key.startsWith(prefix))
        .map((a, i) => [a.key, `var(--fam-${family}-${(i % (FAMILY_SHADES - 1)) + 2})`]),
    ),
  );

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
  const tzOffset = -new Date().getTimezoneOffset();
  let tzName = "";
  try {
    tzName = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    tzName = "";
  }
  const params = new URLSearchParams({
    node: state.node,
    range: state.range,
    agent: state.agent,
    model: state.model,
    tz: String(tzOffset),
  });
  if (tzName) params.set("tzName", tzName);
  document.getElementById("btn-export-csv").href = `/api/export.csv?${params}`;
}

async function loadDashboard({ refresh = false } = {}) {
  const tzOffset = -new Date().getTimezoneOffset();
  let tzName = "";
  try {
    tzName = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    tzName = "";
  }
  const reqNode = state.node;
  const params = new URLSearchParams({
    node: reqNode,
    range: state.range,
    interval: state.interval,
    groupBy: state.groupBy,
    agent: state.agent,
    model: state.model,
    tz: String(tzOffset),
    refresh: refresh ? "1" : "0",
  });
  if (tzName) params.set("tzName", tzName);
  updateExportLink();
  const reqLiveRev = state.liveMutationRev;
  const seq = ++state.requestSeq;
  state.latestDashboardSeq = seq;
  try {
    const data = await apiJson(`/api/dashboard?${params}`);
    if (seq < state.latestDashboardSeq || reqNode !== state.node) return; // a newer request or scope owns the view
    state.dashboard = data;
    state.dashboardNode = reqNode;
    state.dashboardSeq = seq;
    showError("", "dashboard");
    renderSyncStatus(data);
    renderNodeTabs(data.nodes || []);
    renderNodeStrip(data.nodes || []);
    renderKpis(data.totals, data.budget, data.byNode);
    renderAgentOptions(data.availableAgents);
    renderModelInsights(data.byModel || [], data.byProvider || [], data.availableModels || []);
    renderChart(data.periods);
    renderTable(data.groups, data.totals);
    if (data.settings) renderSettingsFlags(data.settings, reqLiveRev);
  } catch (err) {
    if (seq < state.latestDashboardSeq || reqNode !== state.node) return;
    showError(`Failed to load dashboard telemetry: ${err.message}`, "dashboard");
  }
}

let quotaPollTimer = null;

async function loadQuotas({ refresh = false, liveOverride = null } = {}) {
  clearTimeout(quotaPollTimer);
  const btn = document.getElementById("btn-refresh-quotas");
  const label = document.getElementById("refresh-quotas-label");
  const reqNode = state.node;
  const reqLiveRev = state.liveMutationRev;
  const seq = ++state.requestSeq;
  state.latestQuotasSeq = seq;
  try {
    const params = new URLSearchParams({
      node: reqNode,
      refresh: refresh ? "1" : "0",
      async: "1",
    });
    if (liveOverride !== null) params.set("live", liveOverride ? "1" : "0");
    const data = await apiJson(`/api/quotas?${params}`);
    if (seq < state.latestQuotasSeq || reqNode !== state.node) return; // a newer request or scope owns the view
    state.quotas = data;
    state.quotasNode = reqNode;
    state.quotasSeq = seq;
    showError("", "quotas");
    // A response requested before (or during) a toggle must not undo it
    if (!state.liveSaving && reqLiveRev === state.liveMutationRev && typeof data.liveProbesEnabled === "boolean") {
      state.liveProbesEnabled = data.liveProbesEnabled;
    }
    renderAgentOptions(state.dashboardNode === reqNode ? state.dashboard?.availableAgents : null);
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
    if (seq < state.latestQuotasSeq || reqNode !== state.node) return;
    btn.disabled = false;
    label.textContent = "Refresh";
    showError(`Failed to load quota data: ${err.message}`, "quotas");
  }
}

// ---------------------------------------------------------------------------
// Diagnostics: Lazy fetching & deterministic rendering
// ---------------------------------------------------------------------------
function diagnosticsScopeKey() {
  return `${state.node}|${state.range}|${state.agent}`;
}

function syncDiagnosticsRangePills() {
  document.querySelectorAll("#diag-range-pills [data-diag-range]").forEach((btn) => {
    const active = btn.dataset.diagRange === state.range;
    btn.setAttribute("aria-pressed", String(active));
    btn.classList.toggle("active", active);
  });
}

const DIAG_PANEL_IDS = [
  "diag-advisor-body",
  "diag-loops-storms-body",
  "diag-cache-context-body",
  "diag-anomalies-integrity-body",
  "diag-tools-tiers-body",
  "diag-quota-attr-body",
  "diag-descriptive-body",
];

const DIAG_EVIDENCE_LABELS = {
  minRepeatsThreshold: "Min repeats",
  contextCritUtilPctThreshold: "Threshold",
  maxUtilizationPct: "Peak util",
  postFirstTurnCacheHitPercent: "Post-T1 hit",
  loopCount: "Loops",
  loopTokens: "Loop tokens",
  stormCount: "Storms",
  errorTurnTokens: "Error tokens",
  criticalUtilizationTurns: "Critical turns",
  longContextCliffTurns: "Cliff turns",
  idleGap5mMisses: "Idle >5m misses",
  idleGap1hMisses: "Idle >1h misses",
};

function invalidateDiagnostics() {
  state.diagnostics = null;
  state.diagnosticsKey = null;
  state.latestDiagnosticsSeq = ++state.diagnosticsSeq;
  state.diagnosticsLoading = false;
  const btn = document.getElementById("btn-diag-refresh");
  if (btn) btn.disabled = false;
}

function diagFormatEvidenceKey(key) {
  if (Object.hasOwn(DIAG_EVIDENCE_LABELS, key)) return DIAG_EVIDENCE_LABELS[key];
  const spaced = String(key || "")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/[_-]+/g, " ")
    .trim();
  return spaced ? spaced[0].toUpperCase() + spaced.slice(1).toLowerCase() : String(key || "");
}

function diagFormatEvidenceVal(key, val) {
  if (typeof val === "number" && Number.isFinite(val)) {
    const lk = String(key || "").toLowerCase();
    if (lk.includes("pct") || lk.includes("percent")) return `${val.toFixed(1)}%`;
    if (lk.includes("token") && Math.abs(val) >= 1000) return fmtCompact(val);
    if (lk.includes("usd") || lk.includes("cost")) return fmtUsd(val);
    return Number.isInteger(val) ? fmtExact(val) : val.toFixed(2);
  }
  return String(val ?? "—");
}

function diagFmtLatency(bucket) {
  if (!bucket || bucket.count === 0 || bucket.medianMs == null) return "—";
  const med = `${Math.round(finiteNum(bucket.medianMs))}ms`;
  const p95 = bucket.p95Ms != null ? `${Math.round(finiteNum(bucket.p95Ms))}ms` : "—";
  return `${med} / ${p95}`;
}

function clearDiagnosticsPanels(message) {
  const subtitle = document.getElementById("diag-subtitle");
  if (subtitle) subtitle.textContent = message;
  const advBadge = document.getElementById("diag-advisor-badge");
  if (advBadge) advBadge.textContent = "—";
  const emptyHtml = `<div class="diag-empty">${escapeHtml(message)}</div>`;
  for (const id of DIAG_PANEL_IDS) {
    const el = document.getElementById(id);
    if (el) swapHtml(el, emptyHtml);
  }
}

function renderDiagnosticsLoading() {
  const kpi = document.getElementById("diag-kpi-grid");
  if (kpi) {
    swapHtml(kpi, Array.from({ length: 5 }, () => (
      `<div class="kpi-card diag-skeleton"><span class="kpi-label">Loading…</span><span class="kpi-value">—</span><span class="kpi-note">Analyzing local telemetry</span></div>`
    )).join(""));
  }
  clearDiagnosticsPanels("Loading diagnostics…");
  const banner = document.getElementById("diag-status-banner");
  if (banner) {
    banner.hidden = true;
    banner.textContent = "";
  }
}

function ensureDiagnosticsLoaded() {
  if (!state.diagnostics || state.diagnosticsKey !== diagnosticsScopeKey()) {
    void loadDiagnostics();
  }
}

async function loadDiagnostics({ refresh = false } = {}) {
  const scopeKey = diagnosticsScopeKey();
  const params = new URLSearchParams({
    range: state.range,
    node: state.node,
    agent: state.agent,
  });
  if (refresh) params.set("refresh", "1");

  const seq = ++state.diagnosticsSeq;
  state.latestDiagnosticsSeq = seq;
  state.diagnosticsLoading = true;
  syncDiagnosticsRangePills();

  const btn = document.getElementById("btn-diag-refresh");
  if (btn) btn.disabled = true;
  if (!state.diagnostics || state.diagnosticsKey !== scopeKey) {
    renderDiagnosticsLoading();
  }

  try {
    const data = await apiJson(`/api/diagnostics?${params}`);
    if (seq < state.latestDiagnosticsSeq) return;
    state.diagnostics = data;
    state.diagnosticsKey = scopeKey;
    state.diagnosticsLoading = false;
    state.errors.diagnostics = "";
    const banner = document.getElementById("diag-status-banner");
    if (banner) {
      banner.hidden = true;
      banner.textContent = "";
    }
    renderDiagnostics(data);
  } catch (err) {
    if (seq < state.latestDiagnosticsSeq) return;
    state.diagnosticsLoading = false;
    state.errors.diagnostics = err.message;
    const kpi = document.getElementById("diag-kpi-grid");
    if (kpi) {
      swapHtml(kpi, `<div class="kpi-card"><span class="kpi-label">Diagnostics</span><span class="kpi-value">—</span><span class="kpi-note">Unavailable</span></div>`);
    }
    clearDiagnosticsPanels("Diagnostics unavailable for this scope.");
    const banner = document.getElementById("diag-status-banner");
    if (banner) {
      banner.hidden = false;
      banner.textContent = `Failed to load diagnostics: ${err.message}`;
    }
  } finally {
    if (seq >= state.latestDiagnosticsSeq && btn) btn.disabled = false;
  }
}

function diagFmtPct(val) {
  return Number.isFinite(val) ? `${val.toFixed(1)}%` : "—";
}

function diagEpistemic(text) {
  return text ? `<p class="diag-epistemic">${escapeHtml(text)}</p>` : "";
}

function diagKv(label, value, sub = "") {
  return `<div class="diag-kv"><span class="diag-kv-label">${escapeHtml(label)}</span><strong class="diag-kv-value tabular">${escapeHtml(value)}</strong>${sub ? `<span class="diag-kv-sub">${escapeHtml(sub)}</span>` : ""}</div>`;
}

function renderDiagnostics(data) {
  if (!data) return;
  syncDiagnosticsRangePills();

  const summary = data.summary || {};
  const cache = data.cache || {};
  const ctxGrowth = data.contextGrowth || {};
  const p2 = data.phase2 || {};
  const p3 = data.phase3 || {};
  const advisor = p3.advisor || {};
  const loops = p3.loopDetector || {};
  const retryErr = p2.retryAndError || {};
  const sidecarCov = p2.sidecarCoverage || {};
  const ctxUtil = p2.contextUtilization || {};
  const anomalies = data.anomalies || {};
  const integrity = data.dataIntegrity || {};
  const toolOverhead = p2.toolOverhead || {};
  const pricingTier = p2.pricingTier || {};
  const quotaAttr = data.quotaAttribution || {};
  const cohorts = data.descriptiveCohorts || {};
  const subagent = p2.subagentProfiler || {};

  // 1. Subtitle
  const subtitle = document.getElementById("diag-subtitle");
  if (subtitle) {
    const scope = state.node === "all" ? "All nodes" : state.node;
    const stamp = formatClock(data.generatedAt);
    subtitle.textContent = [
      scope,
      `${fmtExact(summary.totalTurns ?? 0)} turns`,
      stamp ? `generated ${stamp}` : "",
      "Zero-LLM deterministic analysis",
    ].filter(Boolean).join(" · ");
  }

  // 2. KPI Strip (5 cards)
  const recs = asList(advisor.recommendations);
  const loopCount = finiteNum(loops.loopCount, asList(loops.loops).length);
  const stormCount = finiteNum(retryErr.totalStormCount, asList(retryErr.storms).length);
  const cliffTurns = finiteNum(ctxGrowth.longContextCliffTurns, 0);
  const critTurns = finiteNum(ctxUtil.criticalUtilizationTurns, 0);
  const advisorStatus = String(advisor.status || "enabled");
  let advBadgeText = "all clear";
  let advBadgeTone = "tone-ok";
  if (advisorStatus === "disabled") {
    advBadgeText = "disabled";
    advBadgeTone = "tone-muted";
  } else if (recs.some((r) => r.severity === "critical")) {
    advBadgeText = "critical";
    advBadgeTone = "tone-danger";
  } else if (recs.some((r) => r.severity === "warn")) {
    advBadgeText = "warnings";
    advBadgeTone = "tone-warn";
  } else if (recs.length > 0) {
    advBadgeText = "info";
    advBadgeTone = "tone-normal";
  } else if (advisorStatus === "insufficient_data") {
    advBadgeText = "low sample";
    advBadgeTone = "tone-muted";
  }

  const kpi = document.getElementById("diag-kpi-grid");
  if (kpi) {
    swapHtml(kpi, `
      <div class="kpi-card">
        <span class="kpi-label">Turns Analyzed</span>
        <span class="kpi-value tabular">${fmtCompact(summary.totalTurns ?? 0)}</span>
        <span class="kpi-note">${escapeHtml(diagFmtPct(sidecarCov.coveragePct))} sidecar coverage</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">Advisor Findings</span>
        <span class="kpi-value tabular">${fmtExact(advisor.recommendationCount ?? recs.length)}</span>
        <span class="kpi-note"><span class="status-pill ${advBadgeTone}">${escapeHtml(advBadgeText)}</span></span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">Loops &amp; Storms</span>
        <span class="kpi-value tabular">${fmtExact(loopCount + stormCount)}</span>
        <span class="kpi-note">${escapeHtml(plural(loopCount, "loop"))} · ${escapeHtml(plural(stormCount, "storm"))}</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">Cache Hit (Post-T1)</span>
        <span class="kpi-value tabular">${escapeHtml(diagFmtPct(cache.postFirstTurnCacheHitPercent))}</span>
        <span class="kpi-note">${fmtExact(cache.idleGap5mMisses ?? 0)} idle misses</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">Context Pressure</span>
        <span class="kpi-value tabular">${fmtExact(critTurns)}</span>
        <span class="kpi-note">${escapeHtml(plural(cliffTurns, "cliff turn"))} · ${escapeHtml(plural(critTurns, "turn"))} at ≥90% window</span>
      </div>
    `);
  }

  // 3. Rule-Based Advisor
  const advBadge = document.getElementById("diag-advisor-badge");
  const advBody = document.getElementById("diag-advisor-body");
  if (advBadge) {
    advBadge.textContent = advisorStatus === "disabled"
      ? "Disabled"
      : `${plural(recs.length, "finding")}`;
  }
  if (advBody) {
    let html = "";
    if (advisorStatus === "disabled") {
      html = `<div class="diag-empty">Rule-based advisor is disabled. <a href="#settings">Re-enable in Settings</a>.</div>`;
    } else if (!recs.length) {
      html = advisorStatus === "insufficient_data"
        ? `<div class="diag-empty">Insufficient data to evaluate advisor rules for this scope.</div>`
        : `<div class="diag-empty diag-ok">No rule thresholds triggered for this window.</div>`;
    } else {
      html = `<div class="diag-rec-list">${recs.map((rec) => {
        const sev = ["critical", "warn", "info"].includes(rec.severity) ? rec.severity : "info";
        const ev = rec.evidence && typeof rec.evidence === "object"
          ? Object.entries(rec.evidence).map(([k, v]) => `<span class="diag-chip">${escapeHtml(diagFormatEvidenceKey(k))}: <strong>${escapeHtml(diagFormatEvidenceVal(k, v))}</strong></span>`).join("")
          : "";
        const limList = typeof rec.limitations === "string"
          ? (rec.limitations.trim() ? [rec.limitations.trim()] : [])
          : asList(rec.limitations);
        const lims = limList.map((l) => `<li>${escapeHtml(l)}</li>`).join("");
        return `
          <article class="diag-rec-card sev-${sev}">
            <div class="diag-rec-head">
              <span class="sev-badge sev-${sev === "critical" ? "danger" : sev === "warn" ? "warn" : "ok"}">${escapeHtml(sev)}</span>
              <h4 class="diag-rec-title">${escapeHtml(rec.title || rec.id || "Finding")}</h4>
            </div>
            <p>${escapeHtml(rec.summary || "")}</p>
            ${ev ? `<div class="diag-chip-row">${ev}</div>` : ""}
            <details class="diag-inline-details">
              <summary>Cost basis &amp; limitations</summary>
              ${rec.costBasisNote ? `<p>${escapeHtml(rec.costBasisNote)}</p>` : ""}
              ${lims ? `<ul>${lims}</ul>` : ""}
            </details>
          </article>
        `;
      }).join("")}</div>`;
    }
    html += diagEpistemic(advisor.epistemicNote);
    swapHtml(advBody, html);
  }

  // 4. Agent Loops & Retry/Error Storms
  const loopsBody = document.getElementById("diag-loops-storms-body");
  if (loopsBody) {
    const loopRows = asList(loops.loops);
    const stormRows = asList(retryErr.storms);
    const errCats = retryErr.errorCategories && typeof retryErr.errorCategories === "object"
      ? Object.entries(retryErr.errorCategories)
      : [];
    const statsHtml = `<div class="diag-kv-grid">
      ${diagKv("Loop Count", fmtExact(loopCount))}
      ${diagKv("Affected Sessions", fmtExact(loops.affectedSessions ?? 0))}
      ${diagKv("Loop Tokens", fmtCompact(loops.loopTokens ?? 0))}
      ${diagKv("Error Turns", fmtExact(retryErr.errorTurns ?? 0))}
      ${diagKv("Aborted Turns", fmtExact(retryErr.abortedTurns ?? 0))}
      ${diagKv("Denied Turns", fmtExact(retryErr.deniedTurns ?? 0))}
      ${diagKv("Error-Turn Tokens", fmtCompact(retryErr.errorTurnTokens ?? 0))}
    </div>`;
    const loopTable = loopRows.length ? `
      <div class="table-wrapper diag-table-wrap" tabindex="0" role="region" aria-label="Detected agent loops">
        <table class="diag-table">
          <thead><tr><th>Session</th><th>Agent</th><th>Pattern</th><th>Repeats</th><th>Tools</th><th>Signals</th><th>Tokens</th></tr></thead>
          <tbody>${loopRows.map((l) => `<tr>
            <td title="${escapeHtml(l.sessionId || "")}">${escapeHtml(String(l.sessionId || "").slice(0, 14) || "—")}</td>
            <td>${escapeHtml(l.agent ? agentLabel(l.agent) : "—")}</td>
            <td>${escapeHtml(l.pattern || "—")}</td>
            <td class="tabular">${fmtExact(l.repeatCount ?? 0)}</td>
            <td>${escapeHtml(asList(l.tools).join(", ") || "—")}</td>
            <td>${escapeHtml(asList(l.distressSignals).join(", ") || "—")}</td>
            <td class="tabular">${fmtCompact(l.tokens ?? 0)}</td>
          </tr>`).join("")}</tbody>
        </table>
      </div>` : "";
    const stormTable = stormRows.length ? `
      <div class="table-wrapper diag-table-wrap" tabindex="0" role="region" aria-label="Detected retry and error storms">
        <table class="diag-table">
          <thead><tr><th>Session</th><th>Agent</th><th>Errors</th><th>Category</th><th>Tokens</th></tr></thead>
          <tbody>${stormRows.map((s) => `<tr>
            <td title="${escapeHtml(s.sessionId || "")}">${escapeHtml(String(s.sessionId || "").slice(0, 14) || "—")}</td>
            <td>${escapeHtml(s.agent ? agentLabel(s.agent) : "—")}</td>
            <td class="tabular">${fmtExact(s.errorCount ?? 0)}</td>
            <td>${escapeHtml(s.dominantCategory || "—")}</td>
            <td class="tabular">${fmtCompact(s.tokens ?? 0)}</td>
          </tr>`).join("")}</tbody>
        </table>
      </div>` : "";
    const catChips = errCats.length
      ? `<div class="diag-chip-row">${errCats.map(([k, v]) => `<span class="diag-chip">${escapeHtml(k)}: <strong>${fmtExact(v)}</strong></span>`).join("")}</div>`
      : "";
    const emptyMsg = !loopRows.length && !stormRows.length
      ? `<div class="diag-empty">No loops or error storms detected.</div>`
      : "";
    swapHtml(loopsBody, `${statsHtml}${catChips}${loopTable}${stormTable}${emptyMsg}${diagEpistemic(loops.epistemicNote || retryErr.epistemicNote)}`);
  }

  // 5. Cache Efficiency & Context Pressure
  const cacheBody = document.getElementById("diag-cache-context-body");
  if (cacheBody) {
    const frag = asList(cache.fragmentedProjects);
    const byModel = asList(ctxUtil.byModel).slice(0, 5);
    const kvHtml = `<div class="diag-kv-grid">
      ${diagKv("Post-Turn-1 Cache Hit", diagFmtPct(cache.postFirstTurnCacheHitPercent))}
      ${diagKv("Overall Cache Hit", diagFmtPct(cache.overallCacheHitPercent))}
      ${diagKv("Excluded Unreported", fmtExact(cache.excludedUnreportedTurns ?? 0))}
      ${diagKv("Idle >5m / >1h Misses", `${fmtExact(cache.idleGap5mMisses ?? 0)} / ${fmtExact(cache.idleGap1hMisses ?? 0)}`)}
      ${diagKv("Short-Session 1h TTL", fmtExact(cache.shortSession1hTtlCount ?? 0))}
      ${diagKv("Long-Context Cliff", fmtExact(cliffTurns))}
      ${diagKv("Max Context Util", diagFmtPct(ctxUtil.maxUtilizationPct))}
      ${diagKv("Critical (>=90%) Turns", fmtExact(critTurns))}
    </div>`;
    const fragHtml = frag.length
      ? `<div class="diag-subblock"><h4>Fragmented Projects</h4><ul class="diag-list">${frag.map((item) => {
        if (typeof item === "string") return `<li>${escapeHtml(item)}</li>`;
        const name = escapeHtml(item.projectName || item.projectKey || "unknown");
        const shortCount = fmtExact(item.shortSessions ?? 0);
        const totalCount = fmtExact(item.totalSessions ?? 0);
        const ratio = fmtShare((item.shortSessionRatio || 0) * 100);
        const coldStart = fmtCompact(item.coldStartInputTokens || 0);
        return `<li><span class="diag-chip"><strong>${name}</strong> · ${shortCount}/${totalCount} short sessions (${ratio}) · ${coldStart} cold-start input tok</span></li>`;
      }).join("")}</ul></div>`
      : "";
    const modelHtml = byModel.length
      ? `<div class="diag-subblock"><h4>Top Models by Context Utilization</h4><div class="table-wrapper diag-table-wrap" tabindex="0" role="region" aria-label="Top models by context utilization"><table class="diag-table"><thead><tr><th>Model</th><th>Max</th><th>Median</th></tr></thead><tbody>${byModel.map((m) => `<tr><td>${escapeHtml(modelText(m.model || ""))}</td><td class="tabular">${escapeHtml(diagFmtPct(m.maxUtilizationPct ?? m.maxPct))}</td><td class="tabular">${escapeHtml(diagFmtPct(m.medianUtilizationPct ?? m.medianPct))}</td></tr>`).join("")}</tbody></table></div></div>`
      : "";
    swapHtml(cacheBody, `${kvHtml}${fragHtml}${modelHtml}${diagEpistemic(cache.epistemicNote || ctxUtil.epistemicNote)}`);
  }

  // 6. Adaptive Anomalies & Data Integrity
  const anomBody = document.getElementById("diag-anomalies-integrity-body");
  if (anomBody) {
    const sessAnoms = asList(anomalies.sessions?.items);
    const dailyAnoms = asList(anomalies.daily?.items);
    const anomRows = [
      ...sessAnoms.map((a) => ({
        scope: a.sessionId || "—",
        agent: a.agent ? agentLabel(a.agent) : (a.nodeId || "—"),
        label: a.indication || "elevated_consumption",
        median: a.baselineMedian,
        robustZ: a.robustZ,
        observed: a.observed,
        metric: a.metric,
      })),
      ...dailyAnoms.map((a) => ({
        scope: a.key || "—",
        agent: "Daily",
        label: a.indication || "elevated_consumption",
        median: a.baselineMedian,
        robustZ: a.robustZ,
        observed: a.observed,
        metric: a.metric,
      })),
    ];
    const anomHtml = anomalies.status === "insufficient_data"
      ? `<div class="diag-empty">Anomalies: insufficient data (requires at least ${fmtExact(anomalies.minSamplesRequired ?? 0)} samples).</div>`
      : anomRows.length
        ? `<div class="table-wrapper diag-table-wrap" tabindex="0" role="region" aria-label="Adaptive anomalies"><table class="diag-table"><thead><tr><th>Scope</th><th>Source</th><th>Label</th><th>Baseline</th><th>Robust Z</th><th>Observed</th></tr></thead><tbody>${anomRows.map((a) => `<tr>
            <td title="${escapeHtml(a.scope)}">${escapeHtml(String(a.scope).slice(0, 14) || "—")}</td>
            <td>${escapeHtml(a.agent)}</td>
            <td><span class="diag-chip">${escapeHtml(a.label)}</span></td>
            <td class="tabular">${a.metric === "costUsd" ? fmtUsd(a.median ?? 0) : fmtCompact(a.median ?? 0)}</td>
            <td class="tabular">${Number.isFinite(a.robustZ) ? a.robustZ.toFixed(2) : "—"}</td>
            <td class="tabular">${a.metric === "costUsd" ? fmtUsd(a.observed ?? 0) : fmtCompact(a.observed ?? 0)}</td>
          </tr>`).join("")}</tbody></table></div>`
        : `<div class="diag-empty">No adaptive anomalies detected.</div>`;

    const costBasis = integrity.costBasis || {};
    const flags = integrity.flagCounts && typeof integrity.flagCounts === "object"
      ? Object.entries(integrity.flagCounts)
      : [];
    const costGrid = `<div class="diag-kv-grid">
      ${diagKv("Actual Billed", fmtUsd(costBasis.actualBilledUsd ?? 0))}
      ${diagKv("API Estimated", fmtUsd(costBasis.apiEstimatedUsd ?? 0))}
      ${diagKv("Plan Equivalent", fmtUsd(costBasis.planEquivalentUsd ?? 0))}
      ${diagKv("Plan Reported", fmtUsd(costBasis.planReportedUsd ?? 0))}
      ${diagKv("Unpriced Turns", fmtExact(costBasis.unpricedTurns ?? 0))}
      ${diagKv("Unknown Billing", fmtExact(costBasis.unknownBillingTurns ?? 0))}
    </div>`;
    const flagChips = flags.length
      ? `<div class="diag-chip-row">${flags.map(([k, v]) => `<span class="diag-chip">${escapeHtml(k)}: <strong>${fmtExact(v)}</strong></span>`).join("")}</div>`
      : "";
    swapHtml(anomBody, `${anomHtml}<div class="diag-subblock"><h4>Cost Basis &amp; Data Integrity</h4>${costGrid}${flagChips}</div>${diagEpistemic(anomalies.epistemicNote || integrity.epistemicNote)}`);
  }

  // 7. Tool / MCP Overhead & Pricing Tiers
  const toolsBody = document.getElementById("diag-tools-tiers-body");
  if (toolsBody) {
    const topTools = asList(toolOverhead.topTools);
    const topMcp = asList(toolOverhead.topMcpServers);
    const highToolSessions = asList(toolOverhead.highToolSessions);
    const tiers = asList(pricingTier.tiers || pricingTier.rows);
    const renderBars = (items, title) => {
      if (!items.length) return "";
      const max = Math.max(1, ...items.map((x) => finiteNum(x.calls ?? x.count, 0)));
      return `<div class="diag-subblock"><h4>${escapeHtml(title)}</h4><div class="diag-bars">${items.map((x) => {
        const count = finiteNum(x.calls ?? x.count, 0);
        const pct = Math.min(100, (count / max) * 100);
        return `<div class="diag-bar-row"><span class="diag-bar-name">${escapeHtml(x.name || "—")}</span><span class="diag-bar-track"><span class="diag-bar-fill" style="width:${pct.toFixed(1)}%"></span></span><span class="diag-bar-val tabular">${fmtExact(count)}</span></div>`;
      }).join("")}</div></div>`;
    };
    const toolKv = (toolOverhead.totalToolCalls || toolOverhead.turnsWithTools)
      ? `<div class="diag-kv-grid">${diagKv("Total Tool Calls", fmtExact(toolOverhead.totalToolCalls ?? 0))}${diagKv("Turns With Tools", fmtExact(toolOverhead.turnsWithTools ?? 0))}${diagKv("High-Tool Sessions", fmtExact(highToolSessions.length))}</div>`
      : "";
    const toolsHtml = (sidecarCov.coveragePct === 0 || (!topTools.length && !topMcp.length))
      ? `<div class="diag-empty">No tool or MCP sidecar data recorded for this window.</div>`
      : `${toolKv}${renderBars(topTools, "Top Tools")}${renderBars(topMcp, "Top MCP Servers")}`;
    const tierHtml = tiers.length
      ? `<div class="diag-subblock"><h4>Pricing Tiers <span class="status-pill status-muted">Descriptive Only</span></h4><div class="table-wrapper diag-table-wrap" tabindex="0" role="region" aria-label="Pricing tiers"><table class="diag-table"><thead><tr><th>Speed</th><th>Service Tier</th><th>Geo</th><th>Turns</th><th>Tokens</th><th>Est. Value</th></tr></thead><tbody>${tiers.map((t) => `<tr>
          <td>${escapeHtml(t.speed || "—")}</td>
          <td>${escapeHtml(t.serviceTier || "—")}</td>
          <td>${escapeHtml(t.inferenceGeo || "—")}</td>
          <td class="tabular">${fmtExact(t.turns ?? 0)}</td>
          <td class="tabular">${fmtCompact(t.totalTokens ?? 0)}</td>
          <td class="tabular">${fmtUsd(t.costUsd ?? 0)}</td>
        </tr>`).join("")}</tbody></table></div></div>`
      : "";
    swapHtml(toolsBody, `${toolsHtml}${tierHtml}${diagEpistemic(toolOverhead.epistemicNote || pricingTier.epistemicNote)}`);
  }

  // 8. Shared-Pool Quota Attribution
  const qaBody = document.getElementById("diag-quota-attr-body");
  if (qaBody) {
    const rule = `<div class="diag-epistemic-rule"><strong>Measured Pool Delta</strong> · <strong>Estimated Attribution</strong> · <strong>Unexplained Portion</strong> — shared quota pools cannot be attributed 100% exactly.</div>`;
    const windows = asList(quotaAttr.windows);
    const table = windows.length
      ? `<div class="table-wrapper diag-table-wrap" tabindex="0" role="region" aria-label="Shared-pool quota attribution"><table class="diag-table">
          <thead><tr><th>Account</th><th>Window</th><th>Measured Delta</th><th>Attribution by Project</th><th>Unexplained</th><th>Confidence</th></tr></thead>
          <tbody>${windows.map((w) => {
            const proj = asList(w.estimatedAttribution).map((p) => `${escapeHtml(p.projectName || "?")}: ${escapeHtml(diagFmtPct(p.shareEstimatedPct))}`).join(", ") || "—";
            const unexpPct = w.unexplainedPortion?.unexplainedPct;
            const unexpNote = w.unexplainedPortion?.reason ? ` title="${escapeHtml(w.unexplainedPortion.reason)}"` : "";
            return `<tr>
              <td>${escapeHtml(w.accountAlias || w.accountKey || "—")}</td>
              <td>${escapeHtml(w.windowKind || "—")}</td>
              <td class="tabular">${escapeHtml(diagFmtPct(w.measuredPoolDeltaPct))}</td>
              <td>${proj}</td>
              <td class="tabular"${unexpNote}>${escapeHtml(diagFmtPct(unexpPct))}</td>
              <td>${escapeHtml(w.attributionConfidence || "—")}</td>
            </tr>`;
          }).join("")}</tbody>
        </table></div>`
      : `<div class="diag-empty">No shared-pool quota attribution windows available.</div>`;
    swapHtml(qaBody, `${rule}${table}${diagEpistemic(quotaAttr.epistemicNote)}`);
  }

  // 9. Descriptive-Only Cohorts & Subagent Profiler
  const descBody = document.getElementById("diag-descriptive-body");
  if (descBody) {
    const modelCohorts = asList(cohorts.modelCohorts);
    const reasonCohorts = asList(cohorts.reasoningCohorts);
    const latency = subagent.latency || {};
    const mHtml = modelCohorts.length
      ? `<div class="diag-subblock"><h4>Model Cohorts <span class="status-pill status-muted">Descriptive</span></h4><div class="table-wrapper diag-table-wrap" tabindex="0" role="region" aria-label="Model cohorts"><table class="diag-table"><thead><tr><th>Model</th><th>Turns</th><th>Median Tok/Turn</th><th>Cache Hit</th><th>Billed / Equiv.</th></tr></thead><tbody>${modelCohorts.map((m) => `<tr><td>${escapeHtml(modelText(m.model || ""))}</td><td class="tabular">${fmtExact(m.turns ?? 0)}</td><td class="tabular">${fmtCompact(m.medianTokensPerTurn ?? 0)}</td><td class="tabular">${m.cacheHitPercent != null ? fmtShare(m.cacheHitPercent) : "—"}</td><td class="tabular">${fmtUsd((m.actualBilledUsd || 0) + (m.apiEstimatedUsd || 0) + (m.planEquivalentUsd || 0))}</td></tr>`).join("")}</tbody></table></div></div>`
      : "";
    const exclNote = cohorts.excludedTurns != null ? ` <span class="diag-kv-sub">(${fmtExact(cohorts.excludedTurns)} excluded turns without reasoning data)</span>` : "";
    const rHtml = reasonCohorts.length
      ? `<div class="diag-subblock"><h4>Reasoning Cohorts <span class="status-pill status-muted">Descriptive</span>${exclNote}</h4><div class="table-wrapper diag-table-wrap" tabindex="0" role="region" aria-label="Reasoning cohorts"><table class="diag-table"><thead><tr><th>Model</th><th>Effort</th><th>Turns</th><th>Median Tok/Turn</th><th>Reasoning Share</th></tr></thead><tbody>${reasonCohorts.map((r) => `<tr><td>${escapeHtml(modelText(r.model || ""))}</td><td>${escapeHtml(r.reasoningEffort || "—")}</td><td class="tabular">${fmtExact(r.turns ?? 0)}</td><td class="tabular">${fmtCompact(r.medianTokensPerTurn ?? 0)}</td><td class="tabular">${r.medianReasoningRatio != null ? fmtShare(r.medianReasoningRatio * 100) : "—"}</td></tr>`).join("")}</tbody></table></div></div>`
      : "";
    const subHtml = `<div class="diag-subblock"><h4>Subagent Profiler</h4><div class="diag-kv-grid">
      ${diagKv("Primary Turns", fmtExact(subagent.primaryTurns ?? 0))}
      ${diagKv("Sidechain Turns", fmtExact(subagent.sidechainTurns ?? 0), diagFmtPct(subagent.sidechainSharePct))}
      ${diagKv("Duration p50 / p95", diagFmtLatency(latency.durationMs))}
      ${diagKv("TTFT p50 / p95", diagFmtLatency(latency.ttftMs))}
      ${diagKv("Thinking p50 / p95", diagFmtLatency(latency.thinkingDurationMs))}
    </div></div>`;
    swapHtml(descBody, `${mHtml}${rHtml}${subHtml}${diagEpistemic(cohorts.epistemicNote || subagent.epistemicNote)}`);
  }
}

// ---------------------------------------------------------------------------
// Rendering: Sync status, node selectors, connected nodes
// ---------------------------------------------------------------------------
function renderSynced() {
  const el = document.getElementById("sync-status");
  const stamp = currentQuotas()?.fetchedAt || currentDashboard()?.generatedAt;
  const clock = formatClock(stamp);
  el.textContent = clock ? `Updated ${clock}` : "";
}

function renderSyncStatus(data) {
  renderSynced();
  const ms = data.syncStats?.elapsedMs;
  const nodes = (data.nodes || []).length;
  const synced = formatClock(data.generatedAt);
  const el = document.getElementById("brand-sub");
  el.textContent = [
    `${fmtCompact(data.totals?.turns)} turns`,
    plural(nodes, "node"),
    synced ? `synced ${synced.split(" ")[0]}` : "",
  ].filter(Boolean).join(" · ");
  el.title = `${plural(data.totals?.turns ?? 0, "turn")} in view${ms != null ? ` · indexed in ${finiteNum(ms)}ms` : ""}`;
}

function setLiveControls() {
  const on = state.liveProbesEnabled === true;
  const locked = state.liveSaving || state.liveProbesEnabled === null;
  const pill = document.getElementById("btn-live");
  pill.disabled = locked;
  pill.setAttribute("aria-checked", String(on));
  const sw = document.getElementById("live-probes-switch");
  sw.disabled = locked;
  sw.checked = on;
}

function renderSettingsFlags(settings, reqLiveRev) {
  if (!state.liveSaving && reqLiveRev === state.liveMutationRev && typeof settings.liveProbesEnabled === "boolean") {
    state.liveProbesEnabled = settings.liveProbesEnabled;
  }
  setLiveControls();
  document.getElementById("btn-logout").hidden = !settings.authEnabled;
  document.getElementById("btn-logout-top").hidden = !settings.authEnabled;
}

/** A lone WSL node reads as "WSL"; its distro name only matters when there are several. */
function shortNodeName(name, role, roles) {
  const isOnlyWsl = String(role).toLowerCase() === "wsl"
    && roles.filter((r) => String(r).toLowerCase() === "wsl").length <= 1;
  return isOnlyWsl ? "WSL" : String(name || role || "Local");
}

/** Online, Cached (offline with history) or Offline. */
function nodeHealth(n) {
  if (n?.online) return { cls: "dot-ok", label: "Online" };
  if (n?.push || finiteNum(n?.eventCount) > 0) return { cls: "dot-cached", label: "Cached" };
  return { cls: "dot-off", label: "Offline" };
}

function statusDot(n) {
  const h = nodeHealth(n);
  return `<span class="dot ${h.cls}" aria-hidden="true"></span><span class="sr-only">${h.label}: </span>`;
}

/** The selected node stays listed, marked unavailable, when a response no longer reports it. */
function withSelectedNode(nodes) {
  if (state.node === "all" || nodes.some((n) => String(n.id) === state.node)) return nodes;
  return [...nodes, { id: state.node, name: `${state.node} (unavailable)`, role: "", online: false, unavailable: true }];
}

/** Populate the topbar scope tabs and every node selector. */
function renderNodeTabs(nodes) {
  if (nodes.length) state.knownNodes = nodes;
  const roles = nodes.map((n) => n.role);
  const options = withSelectedNode(nodes).map((n) => ({ id: String(n.id), name: shortNodeName(n.name, n.role, roles), node: n }));
  const html = [
    `<option value="all">All nodes</option>`,
    ...options.map((o) => `<option value="${escapeHtml(o.id)}">${escapeHtml(o.name)}</option>`),
  ].join("");
  document.querySelectorAll("select.select-node").forEach((sel) => {
    swapHtml(sel, html);
    sel.value = state.node;
  });

  const tabs = [{ id: "all", name: "All Nodes", node: null }, ...options];
  swapHtml(document.getElementById("node-tablist"), tabs.map((t) => {
    const selected = state.node === t.id;
    return `<button type="button" role="tab" data-node="${escapeHtml(t.id)}" data-fk="tab:${escapeHtml(t.id)}" aria-selected="${selected}" tabindex="${selected ? 0 : -1}">${t.node ? statusDot(t.node) : ""}<span>${escapeHtml(t.name)}</span></button>`;
  }).join(""));
}

/** One-row live health of every node; each chip toggles the node filter. */
function renderNodeStrip(nodes) {
  renderNodeList(nodes);
  const roles = nodes.map((n) => n.role);
  swapHtml(document.getElementById("node-strip"), withSelectedNode(nodes).map((n) => {
    const name = shortNodeName(n.name, n.role, roles);
    const role = String(n.role || "").toUpperCase();
    const uniqueRole = role && roles.filter((r) => String(r || "").toUpperCase() === role).length === 1;
    const shortName = (uniqueRole && compactNodeLabel(name)) || name;
    const age = formatRelativeAge(n.lastSyncAt);
    const health = nodeHealth(n);
    const sync = n.unavailable
      ? "unavailable"
      : n.local
      ? "local"
      : n.push
        ? `${n.online ? "pushed" : "offline"} ${age}`.trim()
        : n.online ? `synced ${age}`.trim() : "offline";
    const latency = !n.local && !n.push && n.online && n.latencyMs != null ? `${Math.round(finiteNum(n.latencyMs))} ms` : "";
    return `
      <button type="button" class="node-chip" data-node-chip="${escapeHtml(n.id)}" data-fk="chip-node:${escapeHtml(n.id)}" aria-pressed="${state.node === String(n.id)}" title="${escapeHtml([n.name, health.label, n.error].filter(Boolean).join(" · "))}">
        ${statusDot(n)}
        <strong><span class="node-label-full">${escapeHtml(name)}</span><span class="node-label-short">${escapeHtml(shortName)}</span></strong>
        ${!role || name.toUpperCase() === role ? "" : `<span class="role-badge">${escapeHtml(role)}</span>`}
        ${n.unavailable ? "" : `<span class="node-chip-meta node-chip-events">${fmtExact(n.eventCount)} events</span>`}
        <span class="node-chip-meta">${escapeHtml(sync)}</span>
        ${latency ? `<span class="node-chip-meta node-chip-latency">${latency}</span>` : ""}
      </button>
    `;
  }).join(""));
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
function renderNodeList(nodes) {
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
  const order = ["claude", "codex", "codex:", "agy", "agy:", "opencode", "ohmypi"];
  const prefix = [CODEX_PROFILE_PREFIX, AGY_PROFILE_PREFIX].find((x) => agent.startsWith(x));
  const at = order.indexOf(prefix ?? agent);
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
  // Events-only pushes advance lastSyncAt without refreshing quotas, so it never dates a pushed snapshot
  if (node?.push) {
    for (const candidate of [p?.windowStatsAt, p?.windowStats?.computedAt, p?.observedAt, p?.fetchedAt]) {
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
    ? { ...p.fiveHour, usedPercent: 100, remainingPercent: 0, blockedByWeekly: true }
    : p.fiveHour;
}

function quotaUrgencySummary(p, now = Date.now()) {
  const windows = accountWindows(p, now);
  const rated = windows.filter((w) => w.pacing).sort((a, b) => compareWindows(a, b, now));
  const rank = rated.length ? TIER_RANK[rated[0].pacing.tier] : UNREPORTED_RANK;
  const worst = rated.filter((w) => TIER_RANK[w.pacing.tier] === rank);
  const lowest = (list, pick) => Math.min(Infinity, ...list.map(pick));
  const resets = windows
    .filter((w) => w.win?.available && !w.win?.resetDue)
    .map((w) => parseTimestampMs(w.win.resetsAt))
    .filter((ms) => Number.isFinite(ms) && ms > now);
  return {
    rank,
    worst: rated[0] ?? null,
    runway: lowest(worst, (w) => windowRunway(w, now)),
    coverage: lowest(worst, windowCoverage),
    projected: lowest(worst, (w) => w.pacing.projectedLeftAtReset ?? Infinity),
    minLeft: lowest(rated, (w) => w.pacing.left),
    nextReset: resets.length ? Math.min(...resets) : Infinity,
  };
}

function compareUrgency(a, b, now = Date.now()) {
  const x = quotaUrgencySummary(a, now);
  const y = quotaUrgencySummary(b, now);
  const keys = x.rank <= TIER_RANK.low
    ? ["rank", "runway", "coverage", "minLeft"]
    : ["rank", "projected", "minLeft", "nextReset"];
  for (const key of keys) {
    const diff = compareNum(x[key], y[key]);
    if (diff) return diff;
  }
  return quotaOrder(a) - quotaOrder(b) || String(a.id).localeCompare(String(b.id));
}

function isLiveSource(source) {
  return source && source !== "estimated" && source !== "local-est" && source !== "local_log";
}

function normalizeMergeAgent(agent) {
  const raw = String(agent ?? "").trim();
  const prefix = [CODEX_PROFILE_PREFIX, AGY_PROFILE_PREFIX].find((p) => raw.startsWith(p));
  if (prefix) return `${prefix}${raw.slice(prefix.length).trim()}`;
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

// ---------------------------------------------------------------------------
// Quota pacing: mirrors evaluate_window_pacing in openbill/pacing.py
// ---------------------------------------------------------------------------
const MAX_WINDOW_DURATION_SEC = 366 * 86400;
const RECENT_LOOKBACK_MS = { "5h": 90 * 60_000, weekly: 24 * 3600_000 };
const HYBRID_MAX_WEIGHT = { "5h": 0.55, weekly: 0.40 };
const WARMUP_MS = { "5h": 15 * 60_000, weekly: 2 * 3600_000 };
const TIER_RANK = { critical: 0, low: 1, normal: 2, safe: 3 };
const UNREPORTED_RANK = 4;
const TIER_INFO = {
  critical: { label: "Critical", cls: "sev-danger", tone: "tone-danger" },
  low: { label: "Low", cls: "sev-warn", tone: "tone-warn" },
  normal: { label: "Normal", cls: "sev-normal", tone: "tone-normal" },
  safe: { label: "Safe", cls: "sev-ok", tone: "tone-ok" },
};

function staticTier(left) {
  if (left < 20) return "critical";
  if (left < 50) return "low";
  if (left < 75) return "normal";
  return "safe";
}

/** Full-window runway verdict for one actionable window; rates are percent of the window per hour. */
function evaluateWindowPacing(win, kind, observedIso, now = Date.now()) {
  const status = windowStatus(win, now);
  if (status.state !== "actionable") return null;
  const left = status.left;
  const used = 100 - left;
  const result = {
    tier: "critical", method: "static", left, used, blocked: false, idealLeftPct: null, pace: null,
    avgRate: null, recentRate: null, recent: null, effectiveRate: null, budgetRatePerHour: null,
    projectedLeftAtReset: null, willLastFull: null, runwayMs: null, coverageRatio: null,
    emptyAtMs: null, resetsAtMs: null, elapsedMs: null,
  };
  if (win.blockedByWeekly) return { ...result, blocked: true };

  const durationSec = win.windowDurationSec;
  const wholeSec = Number.isFinite(durationSec) && durationSec > 0 && durationSec <= MAX_WINDOW_DURATION_SEC
    ? Math.trunc(durationSec)
    : 0;
  const durationMs = wholeSec ? wholeSec * 1000 : kind === "5h" ? FIVE_HOUR_MS : SEVEN_DAY_MS;
  const resetsAtMs = parseTimestampMs(win.resetsAt);
  const obsMs = parseTimestampMs(observedIso);
  // Anchor at the reading time: a cached snapshot says nothing about consumption since then
  const refMs = Number.isFinite(obsMs) ? Math.min(now, obsMs) : now;

  let remainingMs = null;
  let remAtRefMs = null;
  if (Number.isFinite(resetsAtMs) && resetsAtMs > now) {
    remainingMs = resetsAtMs - now;
    remAtRefMs = resetsAtMs - refMs;
    result.resetsAtMs = resetsAtMs;
    result.elapsedMs = Math.min(durationMs, Math.max(0, refMs - (resetsAtMs - durationMs)));
    result.idealLeftPct = clampPct((remAtRefMs / durationMs) * 100);
    if (result.elapsedMs > 0 && (result.elapsedMs >= WARMUP_MS[kind] || used >= 15)) {
      result.avgRate = used / (result.elapsedMs / 3_600_000);
    }
  }

  let weight = 0;
  const burn = win.recentBurn;
  if (burn && Number.isFinite(burn.ratePerHour) && burn.ratePerHour >= 0
    && Number.isFinite(burn.spanMs) && burn.spanMs > 0
    && Number.isFinite(burn.toMs) && now - burn.toMs <= 2 * RECENT_LOOKBACK_MS[kind]) {
    weight = Math.min(HYBRID_MAX_WEIGHT[kind], (burn.spanMs / RECENT_LOOKBACK_MS[kind]) * HYBRID_MAX_WEIGHT[kind]);
    result.recentRate = burn.ratePerHour;
    result.recent = burn;
  }

  const { avgRate, recentRate, elapsedMs } = result;
  if (remAtRefMs !== null) {
    if (recentRate !== null && avgRate !== null) {
      result.effectiveRate = weight * recentRate + (1 - weight) * avgRate;
      result.method = "hybrid";
    } else if (recentRate !== null) {
      result.effectiveRate = recentRate;
      result.method = "recent";
    } else if (avgRate !== null) {
      result.effectiveRate = avgRate;
      result.method = "window";
    }
    const remAtRefHours = remAtRefMs / 3_600_000;
    result.budgetRatePerHour = left / remAtRefHours;
    const rate = result.effectiveRate;
    if (rate !== null) {
      result.pace = rate / (100 / (durationMs / 3_600_000));
      result.projectedLeftAtReset = left - rate * remAtRefHours;
      result.willLastFull = result.projectedLeftAtReset >= 0;
      result.runwayMs = rate > 0 ? (left / rate) * 3_600_000 : Infinity;
      result.coverageRatio = rate > 0 ? result.runwayMs / remAtRefMs : Infinity;
      if (rate > 0 && !result.willLastFull) result.emptyAtMs = refMs + result.runwayMs;
    }
  }

  const { pace, projectedLeftAtReset: projected, runwayMs, coverageRatio } = result;
  if (left <= 0 || (left <= 5 && remainingMs !== null && remainingMs > 15 * 60_000)) {
    result.tier = "critical";
  } else if (used === 0) {
    result.tier = "safe";
    result.method = "early";
  } else if (elapsedMs !== null && elapsedMs < WARMUP_MS[kind] && used < 15 && recentRate === null) {
    result.tier = left >= 70 ? "safe" : left >= 50 ? "normal" : staticTier(left);
    result.method = "early";
  } else if (result.effectiveRate === null) {
    result.tier = staticTier(left);
    result.method = "static";
  } else if (projected >= 0) {
    if (left <= 10 && projected < 5) result.tier = "low";
    else result.tier = projected >= 20 && pace <= 0.85 ? "safe" : "normal";
  } else {
    const shortRunway = runwayMs < (kind === "5h" ? 45 * 60_000 : 12 * 3600_000);
    result.tier = coverageRatio < 0.60 || pace > 1.50 || shortRunway ? "critical" : "low";
  }
  return result;
}

/** Each window is evaluated against the reading time of the node that contributed it. */
function windowObservedAt(p, kind) {
  return readingTimestamp((kind === "5h" ? p._fhMember : p._wkMember) || p);
}

function accountWindows(p, now = Date.now()) {
  return [["5h", "5h", effectiveFiveHour(p, now)], ["Weekly", "weekly", p.weekly]].map(([name, kind, win]) => (
    { name, kind, win, pacing: evaluateWindowPacing(win, kind, windowObservedAt(p, kind), now) }
  ));
}

function compareNum(a, b) {
  return a === b ? 0 : a < b ? -1 : 1;
}

const isExhausted = (w) => w.pacing.blocked || w.pacing.left <= 0;
/** Runway left as of `now`; a cached reading's depletion time keeps counting down. */
const windowRunway = (w, now) => {
  if (isExhausted(w)) return 0;
  const emptyAt = w.pacing.emptyAtMs;
  if (Number.isFinite(emptyAt)) return Math.max(0, emptyAt - now);
  return w.pacing.runwayMs ?? Infinity;
};
const windowCoverage = (w) => (isExhausted(w) ? 0 : w.pacing.coverageRatio ?? Infinity);

/** Riskiest window first. On a tie the later reset wins, so a weekly block outranks the 5h it blocks. */
function compareWindows(a, b, now = Date.now()) {
  const rank = TIER_RANK[a.pacing.tier] - TIER_RANK[b.pacing.tier];
  if (rank) return rank;
  const atRisk = TIER_RANK[a.pacing.tier] <= TIER_RANK.low;
  const diff = atRisk
    ? compareNum(windowRunway(a, now), windowRunway(b, now)) || compareNum(windowCoverage(a), windowCoverage(b))
    : compareNum(a.pacing.projectedLeftAtReset ?? Infinity, b.pacing.projectedLeftAtReset ?? Infinity);
  return diff
    || compareNum(a.pacing.left, b.pacing.left)
    // The exhausted source window outranks the one it blocks
    || compareNum(Number(a.pacing.blocked), Number(b.pacing.blocked))
    || compareNum(parseTimestampMs(b.win.resetsAt) || 0, parseTimestampMs(a.win.resetsAt) || 0);
}

/** Duration as its two largest units; callers pass a positive number of milliseconds. */
function fmtSpan(ms) {
  return ms > 0 ? formatDuration(ms) : "1m";
}

function fmtRateNum(v) {
  if (v > 0 && v < 0.1) return "<0.1";
  return v >= 100 ? fmtExact(Math.round(v)) : v.toFixed(1).replace(/\.0$/, "");
}

/** 5h windows read per hour; weekly reads per day unless that would exceed 100%. */
function fmtBurnRate(perHour, kind) {
  if (kind === "weekly" && perHour * 24 < 100) return `${fmtRateNum(perHour * 24)}%/d`;
  return `${fmtRateNum(perHour)}%/h`;
}

function fmtPace(pace) {
  return `${pace.toFixed(pace >= 10 ? 1 : 2)}×`;
}

function fmtEstClock(ms, now) {
  const stamp = formatLocalStamp(new Date(ms).toISOString());
  return new Date(ms).toDateString() === new Date(now).toDateString() ? stamp.split(", ").at(-1) : stamp;
}

/** Compact burn and full-window prediction shown under a quota meter. */
function burnPrediction(pacing, win, kind, now) {
  const { left, used, method, effectiveRate, emptyAtMs, elapsedMs } = pacing;
  const riskCls = pacing.tier === "critical" ? "pred-danger" : "pred-warn";
  if (pacing.blocked) return { rate: "", outlook: "Blocked by weekly limit", cls: "pred-danger pred-wrap", tip: "The weekly limit is used up, so this window cannot be spent" };
  if (left <= 0) {
    const cd = formatResetCountdown(win?.resetsAt, now);
    return { rate: "", outlook: "Exhausted", tail: cd && !cd.due ? `resets in ${cd.text}` : "", cls: "pred-danger", tip: "Allowance used up for this window" };
  }

  const tips = [];
  if (method === "hybrid") tips.push(`Hybrid: recent ${fmtBurnRate(pacing.recentRate, kind)} · window avg ${fmtBurnRate(pacing.avgRate, kind)}`);
  else if (method === "recent") tips.push(`Recent burn ${fmtBurnRate(effectiveRate, kind)}`);
  else if (method === "window") tips.push(`Window average ${fmtBurnRate(effectiveRate, kind)}`);
  else if (method === "early") tips.push("Early window: too little history to project");
  else tips.push("No burn data: severity follows the remaining allowance");
  if (pacing.budgetRatePerHour !== null) tips.push(`Budget ${fmtBurnRate(pacing.budgetRatePerHour, kind)} to last until reset`);

  let rate = "";
  let outlook;
  let tail = "";
  let cls = "";
  let spare = null;
  if (used === 0) {
    rate = fmtBurnRate(0, kind);
    outlook = "Idle";
    tail = pacing.resetsAtMs === null ? "" : "lasts to reset";
  } else if (method === "early") {
    rate = elapsedMs > 0 ? fmtBurnRate(used / (elapsedMs / 3_600_000), kind) : "";
    outlook = "Early window";
  } else if (pacing.willLastFull === true) {
    rate = fmtBurnRate(effectiveRate, kind);
    outlook = "Lasts to reset";
    spare = Math.floor(pacing.projectedLeftAtReset);
    tips.push(`~${spare}% spare at reset`);
  } else if (pacing.willLastFull === false) {
    rate = fmtBurnRate(effectiveRate, kind);
    outlook = emptyAtMs > now ? `Empty ~${fmtSpan(emptyAtMs - now)}` : "Empty by now";
    cls = riskCls;
    tips.push(`Estimated empty ${fmtEstClock(emptyAtMs, now)}`);
  } else {
    outlook = "No pace data";
  }
  return { rate, outlook, tail, cls, spare, tip: tips.join(" · ") };
}

/** Full pacing breakdown lines for the expanded window card. */
function pacingDetailLines(pacing, kind, now) {
  const { left, used, method, effectiveRate, budgetRatePerHour, emptyAtMs, recent } = pacing;
  if (pacing.blocked) return [{ text: "Blocked by weekly limit", cls: "pred-danger" }];
  const lines = [];
  if (left <= 0) lines.push({ text: "Exhausted until reset", cls: "pred-danger" });
  else if (used === 0) lines.push({ text: pacing.resetsAtMs === null ? "Idle" : "Idle · lasts full window" });
  else if (method === "early") lines.push({ text: "Early window — collecting baseline" });
  else if (pacing.willLastFull === true) lines.push({ text: `Lasts full window (~${Math.floor(pacing.projectedLeftAtReset)}% spare at reset)` });
  else if (pacing.willLastFull === false) {
    const lead = emptyAtMs > now ? `Runs out in ~${fmtSpan(emptyAtMs - now)}` : "Likely empty by now";
    lines.push({
      text: `${lead} (est. ${fmtEstClock(emptyAtMs, now)} · ${fmtSpan(pacing.resetsAtMs - emptyAtMs)} before reset)`,
      cls: pacing.tier === "critical" ? "pred-danger" : "pred-warn",
    });
  } else lines.push({ text: "Not enough data to project" });

  const budget = budgetRatePerHour === null || left <= 0 ? "" : `budget ${fmtBurnRate(budgetRatePerHour, kind)}`;
  if (effectiveRate !== null) {
    const facts = [pacing.pace > 0 ? `${fmtPace(pacing.pace)} pace` : "", budget].filter(Boolean).join(" · ");
    lines.push({ text: `Burn: ${fmtBurnRate(effectiveRate, kind)}${facts ? ` (${facts})` : ""}` });
  } else if (budget && left > 0) {
    lines.push({ text: `To last until reset: ${budget}` });
  }

  if (method === "hybrid" || method === "recent") {
    const span = [
      fmtSpan(recent.spanMs),
      Number.isFinite(recent.sampleCount) ? `${recent.sampleCount} pts` : "",
    ].filter(Boolean).join(", ");
    const scope = recent.scope === "account" || recent.scope === "node" ? ` · ${recent.scope} history` : "";
    const avg = method === "hybrid" ? ` · avg ${fmtBurnRate(pacing.avgRate, kind)}` : "";
    lines.push({ text: `${method === "hybrid" ? "Hybrid: recent" : "Recent:"} ${fmtBurnRate(pacing.recentRate, kind)} (${span})${avg}${scope}`, cls: "muted" });
  } else if (method === "window") {
    lines.push({ text: "Window avg (collecting recent history…)", cls: "muted" });
  }
  return lines;
}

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

/** Whether a node's usage snapshot is too old to count toward a trailing window. */
function isSnapshotStale(m, nodeById, maxAgeMs, now) {
  const snapMs = memberSnapshotMs(m, nodeById);
  if (Number.isFinite(snapMs)) return now - snapMs > maxAgeMs;
  const node = nodeById.get(String(m.nodeId));
  return Boolean(node?.push) || node?.online === false;
}

/** Order-independent, conflict-proof dedupe of subscription rows sharing (agent, email) in All nodes view. */
function dedupeQuotaRows(plans, nodes, nodeNameFn, now = Date.now()) {
  const nodeById = new Map(nodes.map((n) => [String(n.id), n]));
  if (state.node !== "all") return plans.map((p) => ({ ...p, _members: [p], _nodeLabel: nodeNameFn(p) }));

  const bucketsByKey = new Map();
  const singletons = [];
  for (let idx = 0; idx < plans.length; idx += 1) {
    const p = plans[idx];
    const email = normalizeAccountKey(p.account?.email);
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

    const isStaleMember = (m, maxAgeMs) => isSnapshotStale(m, nodeById, maxAgeMs, now);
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

function meterHtml(left, label, muted = false, toneOverride = "", idealLeftPct = null, pace = null) {
  const rounded = quotaPct(left);
  const tone = muted ? "tone-muted" : toneOverride || toneForLeft(rounded);
  const mark = !muted && Number.isFinite(idealLeftPct) && idealLeftPct >= 5 && idealLeftPct <= 95
    ? `<span class="meter-pace-mark" style="left:${idealLeftPct.toFixed(1)}%" aria-hidden="true"></span>`
    : "";
  const tip = mark && rounded !== null
    ? ` title="${rounded}% remaining vs ${Math.round(idealLeftPct)}% expected at even pace${pace > 0 ? ` (${fmtPace(pace)})` : ""}"`
    : "";
  return `<div class="meter ${tone}${mark ? " has-pace" : ""}"${tip} role="meter" aria-label="${escapeHtml(label)}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${rounded ?? 0}" aria-valuetext="${rounded === null ? "Not reported" : `${rounded}% left`}"><i style="width:${rounded ?? 0}%"></i>${mark}</div>`;
}

/** Trailing 5h / 7d usage; snapshot freshness is judged before any token count. */
function windowUsage(p, nodeById, now = Date.now()) {
  const ws = p.windowStats || {};
  const members = asList(p._members);
  return [["5h", "last5h", FIVE_HOUR_MS], ["7d", "last7d", SEVEN_DAY_MS]].map(([label, key, maxAge]) => {
    const fresh = members.filter((m) => !isSnapshotStale(m, nodeById, maxAge, now));
    const reporting = fresh.filter((m) => Number.isFinite(m.windowStats?.[`${key}Tokens`]) && m.windowStats[`${key}Tokens`] >= 0);
    const tok = finiteNum(ws[`${key}Tokens`]);
    let status = "zero";
    if (!fresh.length) status = "stale";
    else if (!reporting.length) status = "missing";
    else if (tok > 0) status = "value";
    return {
      label, status, tok, cost: ws[`${key}CostUsd`],
      partial: reporting.length > 0 && reporting.length < members.length,
      hasStale: fresh.length < members.length,
      hasMissing: reporting.length < fresh.length,
    };
  });
}

/** Why a merged total is incomplete, or "" when every node contributed. */
function partialNote(windows) {
  const partial = windows.filter((w) => w.partial);
  if (!partial.length) return "";
  const stale = partial.some((w) => w.hasStale);
  const missing = partial.some((w) => w.hasMissing);
  if (stale && missing) return "Partial: incomplete node data";
  return stale ? "Partial: stale node data excluded" : "Partial: missing node data";
}

/** Trailing-window average: tokens per hour over 5h, per day over 7d. */
function fmtTokenRate(w) {
  return w.label === "5h" ? `${fmtCompact(w.tok / 5)}/h` : `${fmtCompact(w.tok / 7)}/d`;
}

function quotaBurnLine(p, nodeById, now = Date.now()) {
  const windows = windowUsage(p, nodeById, now);
  const parts = windows
    .filter((w) => w.status === "value")
    .map((w) => `${w.label}: ${fmtCompact(w.tok)} tok · ${fmtTokenRate(w)}`);
  if (!parts.length) {
    if (windows.every((w) => w.status === "stale")) parts.push("Usage unavailable · stale");
    else if (windows.some((w) => w.status !== "zero")) parts.push("Usage unavailable");
  }
  const partial = partialNote(windows);
  if (partial) parts.push(partial);
  const poolCount = asList(p.groups).filter(Boolean).length;
  if (poolCount > 1) parts.push(`${poolCount} pools`);
  return parts.join(" · ");
}

/** Dedicated "Window usage" column: trailing 5h / 7d burn plus pool count. */
function quotaUsageCell(p, nodeById, now = Date.now()) {
  const windows = windowUsage(p, nodeById, now);
  const note = (text) => `<span class="use-line muted">${text}</span>`;
  const gapText = (status) => (status === "stale" ? "unavailable · stale" : "unavailable");
  let lines;
  if (windows.some((w) => w.status === "value")) {
    lines = windows.filter((w) => w.status !== "zero").map((w) => (w.status === "value"
      ? `<span class="use-line"><span class="use-key">${w.label}:</span> <strong>${fmtCompact(w.tok)}</strong> tok <span class="use-rate">· ${fmtTokenRate(w)}</span>${Number.isFinite(w.cost) && w.cost > 0 ? ` <span class="use-equiv">(~${fmtUsdShort(w.cost)} equiv.)</span>` : ""}</span>`
      : note(`${w.label}: ${gapText(w.status)}`)));
  } else if (windows.every((w) => w.status === "stale")) {
    lines = [note("Usage unavailable · stale")];
  } else if (windows.some((w) => w.status !== "zero")) {
    lines = [note("Usage unavailable")];
  } else {
    lines = [note("No usage recorded")];
  }
  const partial = partialNote(windows);
  if (partial) lines.push(note(partial));
  const pools = asList(p.groups).filter(Boolean).length;
  if (pools > 1) lines.push(note(`${pools} pools`));
  return `<td class="quota-usage-cell" data-label="Window usage">${lines.join("")}</td>`;
}

/** Where the identity came from: plan auth mode, isolated profile or WSL distro. */
function authSourceTag(p) {
  const agent = String(p.agent ?? "");
  const prefix = [CODEX_PROFILE_PREFIX, AGY_PROFILE_PREFIX].find((x) => agent.startsWith(x));
  if (prefix) return `Profile ${agent.slice(prefix.length)}`;
  if (String(p.nodeRole).toLowerCase() === "wsl") return firstNonEmpty(p.account?.source, p.nodeName, "WSL");
  return firstNonEmpty(p.account?.authMode);
}

/** One badge per node behind a row, each with its live status dot. */
function quotaNodeBadges(p, nodeById, nodeNameFn) {
  const seen = new Set();
  return asList(p._members).filter((m) => {
    const key = String(m.nodeId);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  }).map((m) => `<span class="node-token">${statusDot(nodeById.get(String(m.nodeId)))}${escapeHtml(nodeNameFn(m))}</span>`).join("");
}

function quotaCell(label, win, title, now, kind, observedIso) {
  const st = windowStatus(win, now);
  const pacing = evaluateWindowPacing(win, kind, observedIso, now);
  const tier = pacing ? TIER_INFO[pacing.tier] : null;
  let burnHtml = "";
  if (pacing) {
    const pred = burnPrediction(pacing, win, kind, now);
    const rate = pred.rate ? `<span class="pred-rate">${escapeHtml(pred.rate)} ·</span> ` : "";
    const outlook = `<span class="pred-runway${pred.cls ? ` ${pred.cls}` : ""}">${escapeHtml(pred.outlook)}</span>`;
    const tail = pred.tail ? ` <span class="pred-tail">· ${escapeHtml(pred.tail)}</span>` : "";
    const spare = pred.spare === null || pred.spare === undefined ? "" : ` <span class="pred-spare">· ~${pred.spare}% spare</span>`;
    burnHtml = `<span class="quota-burn-pred" title="${escapeHtml(pred.tip)}">${rate}${outlook}${tail}${spare}</span>`;
  }
  let resetHtml = `<span class="status-pill status-muted" title="Provider or node did not report this window">Not reported</span>`;
  if (st.state === "elapsed") {
    resetHtml = `<span class="status-pill status-warn" title="Reset window elapsed; awaiting next live check">Reset due</span>`;
  } else if (st.cd) {
    const stamp = formatLocalStamp(win.resetsAt);
    const absolute = label === "5h left" ? stamp.split(", ").at(-1) : stamp;
    resetHtml = `${escapeHtml(st.estimatedReset ? `~${st.cd.text} est.` : `Resets in ${st.cd.text}`)} <span class="quota-reset-at">${escapeHtml(absolute)}</span>`;
  } else if (st.state === "actionable") {
    resetHtml = "No reset time";
  }
  return `
    <td class="quota-window-cell" data-label="${label}">
      <span class="quota-pct-row">
        <span class="quota-pct">${st.pct === null ? "—" : `${st.pct}%`}</span>
        ${tier ? `<span class="sev-badge ${tier.cls}">${tier.label}</span>` : ""}
        ${pacing?.pace > 0 ? `<span class="quota-pace-tag" title="Burn pace: 1× spends the window evenly">${fmtPace(pacing.pace)}</span>` : ""}
      </span>
      ${meterHtml(st.left, `${title} ${label}`, st.state !== "actionable", tier?.tone, pacing?.idealLeftPct, pacing?.pace)}
      <span class="quota-reset">${resetHtml}</span>
      ${burnHtml}
    </td>
  `;
}

function quotaWindowCardHtml(title, win, usage, staleNodes, groupList, now, kind, observedIso) {
  const st = windowStatus(win, now);
  const pacing = evaluateWindowPacing(win, kind, observedIso, now);
  const tier = pacing ? TIER_INFO[pacing.tier] : null;
  const paceLines = pacing
    ? pacingDetailLines(pacing, kind, now).map((l) => `<span class="${l.cls || ""}">${escapeHtml(l.text)}</span>`).join("")
    : "";
  const usageFacts = usage.status === "value"
    ? [
      `${fmtTokenRate(usage)} trailing ${usage.label}`,
      Number.isFinite(usage.cost) && usage.cost > 0 ? `~${fmtUsd(usage.cost)} equiv.` : "",
    ].filter(Boolean).join(" · ")
    : "";
  const scope = win?.meter && groupList.length ? humanizeModelSlugs(win.meter) : "";
  const resetText = st.state === "elapsed"
    ? "Reset due (awaiting live check)"
    : st.cd
      ? `${st.estimatedReset ? `Est. reset ~${st.cd.text}` : `Resets in ${st.cd.text}`} · ${formatLocalStamp(win.resetsAt, true)}`
      : st.state === "actionable" ? "No reset time reported" : "Not reported";
  const usageText = usage.status === "stale"
    ? "Unavailable · stale"
    : usage.status === "missing"
      ? "Unavailable"
      : usage.status === "zero"
        ? "No usage recorded"
        : `${fmtCompact(usage.tok)} tok (${usageFacts})`;
  const staleNote = [
    usage.partial && asList(staleNodes).length ? `Excludes stale snapshot from ${staleNodes.join(", ")}` : "",
    usage.partial && usage.hasMissing ? "Some nodes did not report usage" : "",
  ].filter(Boolean).join(" · ");
  const badgeHtml = tier
    ? `<span class="sev-badge ${tier.cls}">${tier.label}</span>`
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
      ${meterHtml(st.left, title, st.state !== "actionable", tier?.tone, pacing?.idealLeftPct, pacing?.pace)}
      <div class="quota-window-meta">
        ${paceLines}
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
  const [usage5h, usage7d] = windowUsage(p, nodeById, now);

  const windowCards = `
    <div class="quota-window-cards">
      ${quotaWindowCardHtml("5-hour window", fiveHour, usage5h, p._stale5hNodes, groupList, now, "5h", windowObservedAt(p, "5h"))}
      ${quotaWindowCardHtml("Weekly window", p.weekly, usage7d, p._stale7dNodes, groupList, now, "weekly", windowObservedAt(p, "weekly"))}
    </div>
  `;

  const fmtNodeUsage = (tok, cost, stale) => {
    if (!Number.isFinite(tok)) return stale ? "Unavailable · stale" : "—";
    const costPart = Number.isFinite(cost) && cost > 0 ? ` (~${fmtUsd(cost)} equiv.)` : "";
    return `${fmtCompact(tok)} tok${costPart}${stale ? " · stale" : ""}`;
  };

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
                    <td class="num">${escapeHtml(fmtNodeUsage(mws.last5hTokens, mws.last5hCostUsd, s5))}</td>
                    <td class="num">${escapeHtml(fmtNodeUsage(mws.last7dTokens, mws.last7dCostUsd, s7))}</td>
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
    && !String(p.agent).startsWith(CODEX_PROFILE_PREFIX)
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
  if (!el) return;
  const active = plans.map((p) => {
    const fh = effectiveFiveHour(p, now);
    const fhSt = windowStatus(fh, now);
    const wkSt = windowStatus(p.weekly, now);
    const fhAct = fhSt.state === "actionable" ? fhSt.left : null;
    const wkAct = wkSt.state === "actionable" ? wkSt.left : null;
    const rated = accountWindows(p, now).filter((w) => w.pacing);
    const lefts = rated.map((w) => w.pacing.left);
    const minLeft = lefts.length ? Math.min(...lefts) : null;
    const avgLeft = lefts.length ? lefts.reduce((a, v) => a + v, 0) / lefts.length : null;
    const worstRank = rated.length ? Math.min(...rated.map((w) => TIER_RANK[w.pacing.tier])) : UNREPORTED_RANK;
    // Without a projection (early or static reading) the remaining allowance is the only headroom known
    const headroom = rated.length ? Math.min(...rated.map((w) => w.pacing.projectedLeftAtReset ?? w.pacing.left)) : null;
    const freshRank = quotaFreshnessRank(p, nodeById, now);
    const bothKnown = fhAct !== null && wkAct !== null;

    const resetCandidates = [];
    for (const [winName, win, st] of [["5h", fh, fhSt], ["Weekly", p.weekly, wkSt]]) {
      if (st.state === "elapsed" || !st.cd || st.cd.due) continue;
      resetCandidates.push({ windowName: winName, cd: st.cd, estimated: st.estimatedReset, p });
    }
    const anyDue = fhSt.state === "elapsed" || wkSt.state === "elapsed";
    const onTrack = rated.length === 2 && rated.every((w) => w.pacing.willLastFull === true);
    return { p, onTrack, fhAct, wkAct, bothKnown, minLeft, avgLeft, worstRank, headroom, freshRank, resetCandidates, anyDue };
  });

  // Include ALL subscription rows with actionable readings for constraint detection (matches Urgency table)
  const withAnyPct = active.filter((x) => x.minLeft !== null);
  const withLivePct = withAnyPct.filter((x) => isLiveSource(x.p.source));
  const allResets = active.flatMap((x) => x.resetCandidates);
  if (!withAnyPct.length && !allResets.length && !active.some((x) => x.anyDue)) {
    el.hidden = true;
    swapHtml(el, "");
    return;
  }

  const byId = (a, b) => String(a.p.id).localeCompare(String(b.p.id));
  // Share exact urgency tie-breaker with Urgency sort
  const lowest = [...withAnyPct].sort((a, b) => compareUrgency(a.p, b.p, now))[0];
  const constrained = lowest && lowest.worstRank <= TIER_RANK.low ? lowest : null;
  const worstWin = constrained ? quotaUrgencySummary(constrained.p, now).worst : null;
  const sev = worstWin ? TIER_INFO[worstWin.pacing.tier] : null;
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
    if (b.worstRank !== a.worstRank) return b.worstRank - a.worstRank;
    if (b.headroom !== a.headroom) return b.headroom - a.headroom;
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

  let constrainedOutlook = "";
  if (worstWin) {
    const { left, emptyAtMs } = worstWin.pacing;
    const cd = formatResetCountdown(worstWin.win?.resetsAt, now);
    if (left > 0 && emptyAtMs !== null) constrainedOutlook = emptyAtMs > now ? `empty ~${fmtSpan(emptyAtMs - now)}` : "empty by now";
    else if (cd && !cd.due) constrainedOutlook = `resets ${cd.text}`;
  }
  const constrainedPct = worstWin ? quotaPct(worstWin.pacing.left) : null;
  const constrainedTip = worstWin
    ? [`${verdictShortName(constrained.p)} · ${worstWin.name} ${constrainedPct}% ${sev.label}`, constrainedOutlook].filter(Boolean).join(" · ")
    : "";

  const healthyLabel = incompleteCount > 0
    ? `All on track (${incompleteCount} incomplete)`
    : anyCachedOrLocal
      ? "All on track (cached)"
      : "All on track";

  const constrainedHtml = !withAnyPct.length
    ? itemBtn("Most constrained", "Constrained", `<span class="muted">No live reading</span>`, null)
    : constrained
      ? itemBtn(
        "Most constrained",
        "Constrained",
        `<span class="verdict-name">${escapeHtml(verdictShortName(constrained.p))}</span> <span class="verdict-win">· ${escapeHtml(worstWin.name)}</span> <strong class="tabular">${constrainedPct}%</strong> <span class="sev-badge ${sev.cls}">${sev.label}</span>${constrainedOutlook ? ` <span class="verdict-win muted">· ${escapeHtml(constrainedOutlook)}</span>` : ""}`,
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
    ? `<span class="verdict-windows tabular">${best.fhAct !== null ? `5h <strong>${quotaPct(best.fhAct)}%</strong>` : `5h <span class="muted">n/a</span>`} <span class="muted">·</span> ${best.wkAct !== null ? `7d <strong>${quotaPct(best.wkAct)}%</strong>` : `7d <span class="muted">n/a</span>`}</span>${best.freshRank < 2 ? ` <span class="status-pill status-cached">Cached</span>` : ""}${best.onTrack ? ` <span class="verdict-win muted">· <span class="vl-full">lasts to reset</span><span class="vl-short">on track</span></span>` : ""}`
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
}

function renderQuotas(payload) {
  const now = Date.now();
  const grid = document.getElementById("quota-grid");
  const apiWrap = document.getElementById("quota-api");
  const sub = document.getElementById("quota-subtitle");
  const sortSel = document.getElementById("select-quota-sort");
  setLiveControls();
  if (sortSel) sortSel.value = state.quotaSort;
  const liveOff = state.liveProbesEnabled === false;
  sub.hidden = !liveOff;
  sub.textContent = liveOff ? "Live checks are off. Showing local log estimates only." : "";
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
    const burn = quotaBurnLine(p, nodeById, now);
    const source = authSourceTag(p);
    const freshPill = fresh
      ? `<span class="status-pill status-${fresh.kind}" title="${escapeHtml(fresh.tooltip)}">${escapeHtml(fresh.text)}</span>`
      : "";
    const fiveHour = effectiveFiveHour(p, now);
    return `
      <tbody class="quota-item${open ? " is-open" : ""}${highlighted ? " is-highlighted" : ""}" data-quota-body="${escapeHtml(id)}">
        <tr class="quota-row" data-quota="${escapeHtml(id)}">
          <th scope="row">
            <button type="button" class="quota-toggle" aria-expanded="${open}" aria-controls="quota-detail-${i}" data-fk="quota:${escapeHtml(id)}">
              ${brandIcon(p.agent)}
              <span class="quota-id">
                <span class="quota-title">${escapeHtml(title)}</span>
                <span class="quota-sub" title="${escapeHtml(accountTip(p))}">
                  <span class="quota-nodes">${quotaNodeBadges(p, nodeById, nodeName)}</span>
                  ${freshPill}
                  ${p.staleError || p.error ? `<span class="quota-flag" title="Probe warning, expand for details">${WARN_ICON}<span class="sr-only">Has a probe warning</span></span>` : ""}
                </span>
                ${acctFull || source ? `<span class="quota-acct" title="${escapeHtml(accountTip(p))}">${acctFull ? `<span class="acct-full">${escapeHtml(acctFull)}</span>` : ""}${source && source !== acctFull ? `<span class="source-tag">${escapeHtml(source)}</span>` : ""}</span>` : ""}
                ${burn ? `<span class="quota-burn">${escapeHtml(burn)}</span>` : ""}
              </span>
              ${CHEVRON}
            </button>
          </th>
          ${quotaCell("5h left", fiveHour, title, now, "5h", windowObservedAt(p, "5h"))}
          ${quotaCell("Weekly left", p.weekly, title, now, "weekly", windowObservedAt(p, "weekly"))}
          ${quotaUsageCell(p, nodeById, now)}
        </tr>
        <tr class="quota-detail" id="quota-detail-${i}"${open ? "" : " hidden"}>
          <td colspan="${narrowQuotaMq.matches ? 3 : 4}">${open ? quotaDetailHtml(p, fiveHour, nodeName, nodeById, now) : ""}</td>
        </tr>
      </tbody>
    `;
  }).join("");

  const idleNote = idle.length
    ? `<p class="quiet-note">No account or activity yet: ${escapeHtml(idle.map((p) => `${agentLabel(p.agent)} on ${nodeName(p)}`).join(", "))}.</p>`
    : "";
  swapHtml(grid, plans.length
    ? `<div class="panel">
        ${rows.includes("meter-pace-mark") ? `<p class="pace-legend-row"><span class="pace-legend"><i class="pace-legend-tick" aria-hidden="true"></i>Bar tick = expected remaining at even pace</span></p>` : ""}
        <table class="quota-table">
          <caption class="sr-only">Subscription quota remaining per account</caption>
          <thead><tr><th scope="col">Account</th><th scope="col">5h left</th><th scope="col">Weekly left</th><th scope="col" class="quota-usage-head">Window usage</th></tr></thead>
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
        <h3>API &amp; BYOK usage</h3>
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
              const billedTurns = finiteNum(ws.last30dBilledTurns);
              const billedUnpriced = finiteNum(ws.last30dBilledUnpricedTurns);
              const unknownBilling = finiteNum(ws.last30dUnknownBillingTurns);
              const hasBilledField = Number.isFinite(ws.last30dBilledCostUsd);
              const billedVal = hasBilledField ? finiteNum(ws.last30dBilledCostUsd) : finiteNum(ws.last30dCostUsd);
              const planVal = finiteNum(ws.last30dPlanEquivalentUsd);
              const allApiUnpriced = hasBilledField && (
                (billedTurns > 0 && billedUnpriced >= billedTurns)
                || (billedTurns === 0 && unknownBilling > 0)
              );
              const partialApiUnpriced = billedUnpriced > 0 || unknownBilling > 0;
              const apiCostDisplay = allApiUnpriced
                ? "Unpriced"
                : `${fmtUsd(billedVal)}${partialApiUnpriced ? "*" : ""}`;
              const apiSubNote = planVal > 0 ? `${scope} · ~${fmtUsd(planVal)} plan` : scope;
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
                  <td data-label="${scope} API-mode cost"><span class="api-metric"><strong>${escapeHtml(apiCostDisplay)}</strong><span class="muted">${escapeHtml(apiSubNote)}</span></span></td>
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
  const nodes = knownNodes();
  const node = nodes.find((n) => n.id === state.node);
  const nodeName = node ? shortNodeName(node.name, node.role, nodes.map((n) => n.role)) : state.node;
  const chips = [
    state.node === "all" ? null : ["node", `Node: ${nodeName}`],
    state.agent === "all" ? null : ["agent", `Agent: ${agentLabel(state.agent)}`],
    state.model === "all" ? null : ["model", `Model: ${modelText(state.model)}`],
  ].filter(Boolean);
  document.querySelectorAll("[data-active-filters]").forEach((el) => {
    const only = el.dataset.activeFilters;
    swapHtml(el, chips.filter(([key]) => !only || key === only).map(([key, text]) => `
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
  document.getElementById("btn-reset-filters").hidden = !count;
}

function renderKpis(totals, budget, byNode) {
  const turns = Math.max(0, finiteNum(totals.turns));
  const hasCoverageField = Number.isFinite(totals.unpricedTurns) && totals.unpricedTurns >= 0 && totals.unpricedTurns <= turns;
  const unpriced = hasCoverageField ? totals.unpricedTurns : 0;
  const pricedTurns = hasCoverageField ? Math.max(0, turns - unpriced) : 0;
  const pricedCoveragePct = turns > 0 && hasCoverageField ? ((pricedTurns / turns) * 100).toFixed(1) : "0.0";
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

  const coverageNote = turns <= 0
    ? "No turns recorded"
    : !hasCoverageField
      ? "Pricing coverage unavailable"
      : `${pricedCoveragePct}% priced${unpriced > 0 ? ` · ${fmtExact(unpriced)} unpriced excluded` : ""}`;

  swapHtml(document.getElementById("kpi-grid"), `
    <div class="kpi-card">
      <span class="kpi-label">Total tokens</span>
      <span class="kpi-value" title="${fmtExact(totalTok)} tokens">${fmtCompact(totalTok)}</span>
      <span class="kpi-note">${plural(turns, "turn")} · ${plural(totals.sessions, "session")} · ${plural(totals.projects, "project")}</span>
    </div>
    <div class="kpi-card">
      <span class="kpi-label">Input &amp; cache efficiency</span>
      <span class="kpi-value" title="${fmtExact(allIn)} input tokens">${fmtCompact(allIn)}${cacheHitPct !== null ? ` <span class="eff-pill">${cacheHitPct.toFixed(1)}% cache hit</span>` : ""}</span>
      <span class="kpi-note">${fmtCompact(freshIn)} fresh · ${fmtCompact(cacheWrite)} write · ${fmtCompact(cacheRead)} read${cacheConsistent ? "" : " · ratio unavailable"}</span>
    </div>
    <div class="kpi-card">
      <span class="kpi-label">Output &amp; reasoning</span>
      <span class="kpi-value" title="${fmtExact(output)} output tokens">${fmtCompact(output)}</span>
      <span class="kpi-note">${reasoning > 0 ? `${fmtCompact(reasoning)} reasoning` : "No reasoning tokens"} · ${turns > 0 ? `${fmtCompact(avgTok)} tok/turn` : "no turns"}${avgCost > 0 ? ` · ~${fmtUsd(avgCost)}/${unpriced > 0 ? "priced turn" : "turn"}` : ""}</span>
    </div>
    <div class="kpi-card">
      <span class="kpi-label">API-mode cost</span>
      <span class="kpi-value">${escapeHtml(fmtGroupApiCost(totals))}</span>
      <span class="kpi-note">Direct / est.</span>
      <span class="kpi-sub kpi-plan"><span>Plan equivalent</span><strong>${fmtGroupPlanCost(totals) === "Unpriced" ? "Unpriced" : `~${escapeHtml(fmtGroupPlanCost(totals))}`}</strong></span>
      <span class="kpi-note">Est. · Not billed</span>
      <span class="kpi-note${unpriced > 0 ? " is-warn" : ""}">${coverageNote}</span>
    </div>
  `);

  // Budget meters (API-billed spend; unknown/partial coverage qualified explicitly)
  const bWrap = document.getElementById("budget-bar-container");
  const items = [];
  if (budget?.monthly?.limitUsd) items.push({ title: "Month to date · API spend", ...budget.monthly });
  if (budget?.daily?.limitUsd) items.push({ title: "Today · API spend", ...budget.daily });
  bWrap.hidden = !items.length;
  swapHtml(bWrap, items.map((b) => {
    const isUnknown = b.state === "unknown" || b.spentUsd === null;
    const unpCnt = finiteNum(b.unpricedTurns);
    const unkBillCnt = finiteNum(b.unknownBillingTurns);
    const missingCnt = unpCnt + unkBillCnt;
    const isPartial = !isUnknown && (b.coverageComplete === false || missingCnt > 0);
    const missingLabel = unpCnt > 0 && unkBillCnt > 0
      ? `${fmtExact(unpCnt)} unpriced, ${fmtExact(unkBillCnt)} unknown billing`
      : unkBillCnt > 0
        ? `${fmtExact(unkBillCnt)} unknown billing`
        : `${fmtExact(unpCnt)} unpriced`;
    const tone = b.state === "reached" ? "tone-danger" : (b.state === "near" || isUnknown || isPartial) ? "tone-warn" : "tone-neutral";
    const stateText = isUnknown
      ? ` · spend unknown (${missingLabel})`
      : b.state === "reached"
        ? " · budget reached"
        : b.state === "near"
          ? " · near budget"
          : isPartial
            ? ` · partial (${missingLabel})`
            : "";
    const barPct = isUnknown ? 0 : clampPct(b.percent);
    const shownPct = isUnknown ? null : finiteNum(b.rawPercent ?? b.percent);
    const planNote = finiteNum(b.planEquivalentUsd) > 0 ? ` · ~${fmtUsd(b.planEquivalentUsd)} plan-equiv` : "";
    const rightSummary = isUnknown
      ? `Unpriced of ${fmtUsd(b.limitUsd)}${planNote}`
      : `${fmtUsd(b.spentUsd)}${isPartial ? "*" : ""} of ${fmtUsd(b.limitUsd)} (${shownPct}%)${planNote}`;
    return `
      <div class="budget-item">
        <div class="budget-top">
          <span><strong>${escapeHtml(b.title)}</strong>${stateText}</span>
          <span class="tabular">${rightSummary}</span>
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
  const liveNodes = knownNodes();
  const liveNode = (n) => liveNodes.find((x) => String(x.id) === String(n.key)) || liveNodes.find((x) => x.role === n.subtitle);
  const deviceName = (n) => shortNodeName(n.name, n.subtitle, roles);
  splitEl.hidden = !devices.length;
  swapHtml(splitEl, devices.length ? `
    <div class="split-head"><h3>Device split</h3><span class="muted">Tokens, est. value &amp; share · click to filter</span></div>
    <ul class="device-list">
      ${devices.map((n) => {
        const pct = grand > 0 ? (finiteNum(n.totalTokens) / grand) * 100 : 0;
        const nCost = fmtRowUsd(n);
        const info = `${fmtCompact(n.totalTokens)} tokens · ${nCost}${unpricedTooltipSuffix(n)}`;
        return `
          <li>
            <button type="button" class="device-row" data-device="${escapeHtml(n.key)}" data-fk="device:${escapeHtml(n.key)}" aria-pressed="${state.node === n.key}" title="${escapeHtml(`Filter to ${n.name}: ${info} (${fmtShare(pct)})`)}">
              <span class="device-name">${statusDot(liveNode(n))}${escapeHtml(deviceName(n))}</span>
              <span class="bar-track" aria-hidden="true">${barFill(pct)}</span>
              <span class="device-meta tabular">${fmtCompact(n.totalTokens)} <span class="muted">· ${escapeHtml(nCost)}</span></span>
              <span class="device-pct">${fmtShare(pct)}</span>
            </button>
          </li>
        `;
      }).join("")}
    </ul>
    ${selected ? `<p class="quiet-note">Showing ${escapeHtml(deviceName(selected))} only: ${fmtCompact(selected.totalTokens)} tokens · ${escapeHtml(fmtRowUsd(selected))}. <button type="button" class="link-btn" data-device="all" data-fk="device:all">Show all nodes</button></p>` : ""}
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

/** Share label from tenths of a percent; a non-zero value never reads as zero. */
function tenthsLabel(units, val) {
  return val > 0 && units === 0 ? "<0.1%" : `${(units / 10).toFixed(1)}%`;
}

function compositionBar(m) {
  const parts = COMPOSITION.map(([name, field, cls]) => ({ name, cls, tokens: nonNegative(own(m, field, 0)) }));
  const sum = parts.reduce((acc, p) => acc + p.tokens, 0);
  const label = parts.map((p) => `${p.name} ${fmtCompact(p.tokens)}${sum > 0 ? ` (${fmtShare((p.tokens / sum) * 100)})` : ""}`).join(" · ");
  return `<span class="comp-mini" role="img" aria-label="${escapeHtml(label)}" title="${escapeHtml(label)}">${
    parts.filter((p) => p.tokens > 0).map((p) => `<span class="comp-${p.cls}" style="flex-grow:${((p.tokens / sum) * 100).toFixed(3)}"></span>`).join("")
  }</span>`;
}

function renderDonut(ranked, shares, valOf, isCost, qualifiers) {
  const host = document.getElementById("model-donut");
  const total = ranked.reduce((acc, m) => acc + nonNegative(valOf(m)), 0);
  if (total <= 0) {
    const message = !ranked.length
      ? "No model activity in this window."
      : isCost
        ? "No priced spend in this window."
        : "No token usage in this window.";
    swapHtml(host, `<div class="empty-state">${message}</div>`);
    return;
  }
  const fmtVal = (v) => (isCost ? fmtUsd(v) : fmtCompact(v));
  const fmtBucketTotal = (b) => {
    if (!isCost) return fmtCompact(totalOf(b));
    const unp = finiteNum(b?.unpricedTurns);
    const val = totalOf(b);
    const priced = Number.isFinite(Number(b?.pricedTurns))
      ? finiteNum(b.pricedTurns)
      : Math.max(0, finiteNum(b?.turns) - unp);
    if (unp > 0 && priced === 0) return "Unpriced";
    return unp > 0 ? `${fmtUsd(val)}*` : fmtUsd(val);
  };
  const top = ranked.slice(0, DONUT_SLICES);
  let rest = ranked.slice(DONUT_SLICES);
  // A filtered model from the tail gets its own slice, taken out of Other
  const picked = rest.find((m) => m.key === state.model && valOf(m) > 0);
  if (picked) {
    top.push(picked);
    rest = rest.filter((m) => m !== picked);
  }
  const slices = top.map((m) => {
    const q = qualifiers.get(m.key);
    return {
      key: m.key,
      html: `${modelHtml(m.name)}${q ? ` <span class="muted">${escapeHtml(q)}</span>` : ""}`,
      text: `${modelText(m.name)}${q ? ` (${q})` : ""}`,
      tip: m.name, val: valOf(m), units: shares.get(m.key), color: modelColor(m.key),
    };
  }).filter((x) => x.val > 0);
  const restVal = rest.reduce((acc, m) => acc + valOf(m), 0);
  if (restVal > 0) {
    const text = `Other (${rest.length})`;
    slices.push({
      key: null, html: `<span class="model-name">${text}</span>`, text, tip: rest.map((m) => m.name).join(", "),
      val: restVal, units: rest.reduce((acc, m) => acc + shares.get(m.key), 0), color: OTHER_COLOR,
    });
  }

  const active = slices.find((x) => x.key !== null && x.key === state.model);
  const center = active
    ? { val: fmtVal(active.val), label: active.text, sub: tenthsLabel(active.units, active.val) }
    : { val: fmtVal(total), label: isCost ? "Total est. value" : "Total tokens", sub: plural(ranked.length, "model") };
  const attrs = (x) => `data-slice="${escapeHtml(x.key ?? "")}" data-val="${escapeHtml(fmtVal(x.val))}" data-label="${escapeHtml(x.text)}" data-sub="${escapeHtml(tenthsLabel(x.units, x.val))}"`;
  const state_ = (x) => (state.model === "all" ? "" : x.key === state.model ? " is-active" : " is-dimmed");

  let offset = 0;
  const arcs = slices.map((x) => {
    const pct = (x.val / total) * 100;
    const gap = slices.length > 1 ? Math.min(0.5, pct * 0.25) : 0;
    const dash = Math.max(0, pct - gap);
    const at = -offset;
    offset += pct;
    return `<circle class="donut-slice${state_(x)}" ${attrs(x)} cx="92" cy="92" r="72" fill="none" stroke="${x.color}" stroke-width="22" pathLength="100" stroke-dasharray="${dash.toFixed(6)} 100" stroke-dashoffset="${at.toFixed(6)}" transform="rotate(-90 92 92)"/>`;
  }).join("");

  swapHtml(host, `
    <div class="donut-layout">
      <div class="donut-wrap">
        <svg class="donut-svg" viewBox="0 0 184 184" aria-hidden="true">${arcs}</svg>
        <div class="donut-center" data-val="${escapeHtml(center.val)}" data-label="${escapeHtml(center.label)}" data-sub="${escapeHtml(center.sub)}">
          <strong class="donut-val">${escapeHtml(center.val)}</strong>
          <span class="donut-lbl">${escapeHtml(center.label)}</span>
          <span class="donut-sub">${escapeHtml(center.sub)}</span>
        </div>
      </div>
      <ul class="donut-legend">
        ${slices.map((x) => `
          <li><button type="button" class="donut-row${state_(x)}" ${attrs(x)} data-fk="slice:${escapeHtml(x.key ?? "other")}" aria-label="${escapeHtml(`${x.text}: ${fmtVal(x.val)}, ${tenthsLabel(x.units, x.val)}`)}" title="${escapeHtml(x.key === null ? x.tip : `Filter dashboard by ${x.tip}`)}"${x.key === null ? " disabled" : ` aria-pressed="${state.model === x.key}"`}>
            <span class="swatch" style="background:${x.color}" aria-hidden="true"></span>
            <span class="donut-name">${x.html}</span>
            <span class="tabular">${fmtVal(x.val)}</span>
            <span class="donut-pct tabular">${tenthsLabel(x.units, x.val)}</span>
          </button></li>
        `).join("")}
      </ul>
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
  const valOf = (m) => nonNegative(isCost ? m.costUsd : m.totalTokens);
  const ranked = [...byModel].sort((a, b) => valOf(b) - valOf(a) || nonNegative(b.totalTokens) - nonNegative(a.totalTokens));
  // One apportionment over every model, so the donut and the list agree and sum to 100.0%
  const units = largestRemainderPcts(ranked.map(valOf), 1000);
  const shares = new Map(ranked.map((m, i) => [m.key, units[i]]));

  renderProviderMix(byProvider, ranked, isCost);
  renderDonut(ranked, shares, valOf, isCost, qualifiers);

  if (!ranked.length) {
    swapHtml(list, `<div class="empty-state">No model usage recorded for this filter.</div>`);
    detail.hidden = true;
    return;
  }

  const has = (key) => ranked.some((m) => m.key === key);
  const selectedKey = [state.model, state.selectedModel].find(has) ?? ranked[0].key;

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
  const sumRest = (field) => rest.reduce((acc, m) => acc + nonNegative(m[field]), 0);
  const row = (m, share, val, nameHtml, attrs, title, itemCls = "") => `
    <li${itemCls ? ` class="${itemCls}"` : ""}>
      <button type="button" class="model-row" ${attrs} title="${escapeHtml(title)}">
        <span class="model-label">${nameHtml}</span>
        <span class="model-bars">
          ${compositionBar(m)}
        </span>
        <span class="model-num model-tokens tabular">${fmtCompact(nonNegative(m.totalTokens))}</span>
        <span class="model-num model-cost tabular">${fmtRowUsd(m)}</span>
        <span class="model-pct tabular">${tenthsLabel(share, val)}</span>
      </button>
    </li>
  `;
  const other = rest.length
    ? Object.fromEntries(["turns", "pricedTurns", "unpricedTurns", "totalTokens", "costUsd", ...COMPOSITION.map(([, f]) => f)].map((f) => [f, sumRest(f)]))
    : null;

  swapHtml(list, `
    ${isCost && ranked.every((m) => valOf(m) <= 0) ? `<p class="quiet-note">No priced spend in this window. Switch to Tokens to compare models.</p>` : ""}
    <div class="model-col-head" aria-hidden="true">
      <span>Model</span>
      <span>Composition</span>
      <span class="num">Tokens</span>
      <span class="num">Est. value</span>
      <span class="num">Share</span>
    </div>
    <ul class="model-list">
      ${shown.map((m) => row(
        m,
        shares.get(m.key),
        valOf(m),
        `<span class="swatch" style="background:${modelColor(m.key)}" aria-hidden="true"></span>${modelHtml(m.name)}${qualifiers.has(m.key) ? `<span class="muted">${escapeHtml(qualifiers.get(m.key))}</span>` : ""}`,
        `data-model="${escapeHtml(m.key)}" data-fk="model:${escapeHtml(m.key)}" aria-pressed="${m.key === selectedKey}"`,
        `${m.name} — ${fmtCompact(m.totalTokens)} tokens · ${fmtRowUsd(m)}${unpricedTooltipSuffix(m)}`,
      )).join("")}
      ${other ? row(
        other,
        rest.reduce((acc, m) => acc + shares.get(m.key), 0),
        rest.reduce((acc, m) => acc + valOf(m), 0),
        `<span class="model-name">Other <span class="muted">(${rest.length} ${rest.length === 1 ? "model" : "models"})</span></span>`,
        `data-model-toggle data-fk="model-toggle"`,
        `${rest.length} more models — ${fmtCompact(other.totalTokens)} tokens · ${fmtRowUsd(other)}${unpricedTooltipSuffix(other)}`,
        "model-item-other",
      ) : ""}
    </ul>
    ${ranked.length > TOP_MODELS + 1 ? `<button type="button" class="link-btn" data-model-toggle data-fk="model-toggle-all">${state.showAllModels ? `Show top ${TOP_MODELS}` : `Show all ${ranked.length} models`}</button>` : ""}
  `);

  renderModelDetail(ranked.find((m) => m.key === selectedKey), qualifiers);
}

const EFFORT_ORDER = ["none", "minimal", "low", "medium", "high", "xhigh", "max"];

function effortRank(raw) {
  const key = String(raw || "").trim().toLowerCase();
  const idx = EFFORT_ORDER.indexOf(key);
  return idx === -1 ? EFFORT_ORDER.length : idx;
}

function formatEffortLabel(raw) {
  const text = String(raw || "").trim();
  const key = text.toLowerCase();
  if (own(EFFORT_LABELS, key)) return EFFORT_LABELS[key];
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : "Unknown";
}

function renderModelDetail(m, qualifiers) {
  const detail = document.getElementById("model-detail");
  detail.hidden = false;
  detail.dataset.model = m.key;
  const label = formatModelLabel(m.name);
  const parts = COMPOSITION.map(([name, field, cls]) => ({ name, cls, tokens: nonNegative(own(m, field, 0)) }));
  const sum = parts.reduce((acc, p) => acc + p.tokens, 0);
  for (const p of parts) p.pct = sum > 0 ? (p.tokens / sum) * 100 : 0;
  const efforts = asList(m.efforts)
    .filter((effort) => effort && typeof effort === "object")
    .slice()
    .sort((a, b) => {
      const ra = effortRank(a.effort);
      const rb = effortRank(b.effort);
      if (ra !== rb) return ra - rb;
      return String(a.effort || "").toLowerCase().localeCompare(String(b.effort || "").toLowerCase());
    });
  const unavailable = state.selectedModel && state.selectedModel !== m.key
    ? `<p class="quiet-note">${escapeHtml(modelText(state.selectedModel))} has no usage in this range.</p>`
    : "";
  const costLabel = isFullyUnpriced(m)
    ? "Unpriced (no catalog rate)"
    : `${fmtUsd(nonNegative(m.costUsd))} est. API equiv.${Number.isFinite(m.unpricedTurns) && m.unpricedTurns > 0 ? ` (${fmtExact(m.unpricedTurns)} unpriced excluded)` : ""}`;
  const meta = [
    costLabel,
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
    <h3 title="${escapeHtml(m.name)}">${escapeHtml(label.name)}${modelTags(label)}</h3>
    <p class="quiet-note">${escapeHtml(meta)}</p>
  `);
  swapHtml(document.getElementById("model-detail-body"), `
    <div class="model-detail-comp">
      ${unavailable}
      <table class="comp-table">
        <caption class="sr-only">Token breakdown for ${escapeHtml(label.name)}</caption>
        <thead><tr><th scope="col">Type</th><th scope="col">Tokens</th><th scope="col">Share</th></tr></thead>
        <tbody>
          ${parts.map((p) => `<tr><th scope="row"><span class="swatch comp-${p.cls}" aria-hidden="true"></span>${p.name}</th><td class="comp-tokens">${fmtExact(p.tokens)}</td><td class="comp-share">${fmtShare(p.pct)}</td></tr>`).join("")}
        </tbody>
        <tfoot><tr><th scope="row">Total</th><td class="comp-tokens">${fmtExact(sum)}</td><td class="comp-share">${sum > 0 ? "100%" : "0%"}</td></tr></tfoot>
      </table>
    </div>
    ${efforts.length ? `
      <section class="effort-breakdown" aria-labelledby="reasoning-effort-title">
        <h4 id="reasoning-effort-title">Reasoning effort breakdown</h4>
        <div class="effort-table-wrap">
          <table class="effort-table">
            <caption class="sr-only">Reasoning effort breakdown for ${escapeHtml(label.name)}</caption>
            <thead>
              <tr>
                <th scope="col">Effort</th>
                <th scope="col" class="num">Turns</th>
                <th scope="col" class="num">Total</th>
                <th scope="col" class="num">Input</th>
                <th scope="col" class="num">Cache read</th>
                <th scope="col" class="num">Cache write</th>
                <th scope="col" class="num">Output</th>
                <th scope="col" class="num">Reasoning</th>
                <th scope="col" class="num">Est. value</th>
              </tr>
            </thead>
            <tbody>
              ${efforts.map((effort) => {
                const unpriced = nonNegative(effort.unpricedTurns);
                const effortKey = String(effort.effort || "").trim().toLowerCase();
                const pillClass = EFFORT_ORDER.includes(effortKey) ? effortKey : "custom";
                return `
                  <tr class="effort-row">
                    <th scope="row" class="effort-cell-head">
                      <span class="effort-pill effort-pill-${escapeHtml(pillClass)}">${escapeHtml(formatEffortLabel(effort.effort))}</span>
                      <span class="effort-turns-mobile">${plural(effort.turns, "turn")}</span>
                    </th>
                    <td class="num effort-cell-turns" data-label="Turns">${fmtExact(nonNegative(effort.turns))}</td>
                    <td class="num effort-cell-total" data-label="Total">${fmtExact(nonNegative(effort.totalTokens))}</td>
                    <td class="num effort-stat effort-stat-in" data-label="Input">${fmtExact(nonNegative(effort.inputTokens))}</td>
                    <td class="num effort-stat effort-stat-cread" data-label="Cache read">${fmtExact(nonNegative(effort.cacheReadTokens))}</td>
                    <td class="num effort-stat effort-stat-cwrite" data-label="Cache write">${fmtExact(nonNegative(effort.cacheWriteTokens))}</td>
                    <td class="num effort-stat effort-stat-out" data-label="Output">${fmtExact(nonNegative(effort.outputTokens))}</td>
                    <td class="num effort-stat effort-stat-reason" data-label="Reasoning">${fmtExact(nonNegative(effort.reasoningTokens))}</td>
                    <td class="num effort-cell-cost" data-label="Est. value">
                      <span class="effort-cost-val">${fmtUsd(nonNegative(effort.costUsd))}</span>
                      ${unpriced ? `<span class="effort-unpriced">${fmtExact(unpriced)} unpriced</span>` : ""}
                    </td>
                  </tr>
                `;
              }).join("")}
            </tbody>
          </table>
        </div>
      </section>
    ` : ""}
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

function renderChartDetailSheet(sheet, idx, buckets, interval, partsOf, totalOf, fmtVal, stacked, fmtBucketTotal = null, isCost = false) {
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
  const unpriced = isCost ? finiteNum(b.unpricedTurns) : 0;
  const displayTotal = fmtBucketTotal ? fmtBucketTotal(b) : fmtVal(totalOf(b));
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
        <span class="detail-sheet-total tabular">${escapeHtml(displayTotal)}</span>
        <button type="button" class="icon-btn detail-sheet-nav" data-step-chart-detail="-1" data-fk="detail:prev" aria-label="Previous period"${atStart ? " disabled" : ""}>‹</button>
        <button type="button" class="icon-btn detail-sheet-nav" data-step-chart-detail="1" data-fk="detail:next" aria-label="Next period"${atEnd ? " disabled" : ""}>›</button>
        <button type="button" class="icon-btn detail-sheet-close" data-close-chart-detail data-fk="detail:close" aria-label="Close period details">✕</button>
      </div>
    </div>
    ${rows.length || unpriced > 0 ? `<div class="detail-sheet-rows">
      ${rows.map((r) => `
        <div class="detail-sheet-row">
          <span class="legend-item">${stacked ? `<span class="swatch" style="background:${r.color}"></span>` : ""}${r.html}</span>
          <span class="tabular">${fmtVal(r.val)}</span>
        </div>
      `).join("")}
      ${unpriced > 0 ? `
        <div class="detail-sheet-row muted">
          <span>Unpriced turns (excluded from cost)</span>
          <span class="tabular">${fmtExact(unpriced)}</span>
        </div>
      ` : ""}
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
  const fmtBucketTotal = (b) => {
    if (!isCost) return fmtCompact(totalOf(b));
    const unp = finiteNum(b?.unpricedTurns);
    const val = totalOf(b);
    const priced = Number.isFinite(Number(b?.pricedTurns))
      ? finiteNum(b.pricedTurns)
      : Math.max(0, finiteNum(b?.turns) - unp);
    if (unp > 0 && priced === 0) return "Unpriced";
    return unp > 0 ? `${fmtUsd(val)}*` : fmtUsd(val);
  };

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
    renderChartDetailSheet(sheet, null, buckets, interval, partsOf, totalOf, fmtVal, stacked, fmtBucketTotal, isCost);
    const hasTurns = buckets.some((b) => finiteNum(b.turns) > 0);
    const totalUnpriced = buckets.reduce((acc, b) => acc + finiteNum(b.unpricedTurns), 0);
    const emptyMsg = isCost && hasTurns
      ? (totalUnpriced > 0
        ? `No priced spend in this time window (${fmtExact(totalUnpriced)} unpriced turns excluded).`
        : "No priced spend in this time window.")
      : "No usage events in this time window.";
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
      `Peak ${fmtBucketTotal(buckets[peakIdx])} (${formatBucketDetailLabel(buckets[peakIdx].start, interval)})`,
      `${avgIsActiveOnly ? "Avg (active)" : "Avg"} ${fmtVal(avgVal)}`,
      todayIdx >= 0 ? `Today ${fmtBucketTotal(buckets[todayIdx])}` : "",
    ].filter(Boolean);
    summaryEl.textContent = parts.join(" · ");
    summaryEl.hidden = false;
  }

  let pinnedIdx = resolvePinnedIndex(buckets, interval, groupBy);
  lastChartCtx = { buckets, interval, groupBy };

  // Draw at the real pixel width so axis text is never stretched
  const width = Math.max(260, chartWidth);
  const height = width < 500 ? 196 : 240;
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
    const unp = isCost ? finiteNum(b.unpricedTurns) : 0;
    const unpNote = unp > 0 ? ` (${fmtExact(unp)} unpriced)` : "";
    return `<rect class="chart-bar-hit${pinned ? " is-pinned" : ""}" data-bidx="${i}" data-start="${escapeHtml(String(b.start || ""))}" x="${(padL + i * barStep).toFixed(1)}" y="${plotTop}" width="${barStep.toFixed(1)}" height="${plotH}" tabindex="${i === chartFocus ? 0 : -1}" role="button" aria-pressed="${pinned}" aria-label="${escapeHtml(`${formatBucketLabel(b.start, interval)}: ${fmtBucketTotal(b)}${isCost ? unpNote : " tokens"}, ${plural(b.turns, "turn")}. Press Enter or click for details.`)}"/>`;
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

  renderChartDetailSheet(sheet, pinnedIdx, buckets, interval, partsOf, totalOf, fmtVal, stacked, fmtBucketTotal, isCost);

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
    const unp = isCost ? finiteNum(b.unpricedTurns) : 0;
    tooltip.innerHTML = `
      <div class="tooltip-title">${escapeHtml(formatBucketDetailLabel(b.start, interval))} · ${plural(b.turns, "turn")}</div>
      ${rows.map((r) => `
        <div class="tooltip-row">
          <span class="legend-item">${stacked ? `<span class="swatch" style="background:${r.color}"></span>` : ""}${r.html}</span>
          <span class="tabular">${fmtVal(r.val)}</span>
        </div>
      `).join("")}
      ${unp > 0 ? `
        <div class="tooltip-row muted">
          <span>Unpriced turns</span>
          <span class="tabular">${fmtExact(unp)}</span>
        </div>
      ` : ""}
      <div class="tooltip-row tooltip-total">
        <span>Total</span>
        <span class="tabular">${escapeHtml(fmtBucketTotal(b))}</span>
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
    renderChartDetailSheet(sheet, pinnedIdx, buckets, interval, partsOf, totalOf, fmtVal, stacked, fmtBucketTotal, isCost);
  };
  stage.querySelector(".chart-svg")?.addEventListener("pointerleave", () => { tooltip.hidden = true; });
  rects.forEach((rect, i) => {
    if (canHover) {
      rect.addEventListener("pointerenter", (ev) => { if (ev.pointerType === "mouse" && allowTooltip()) show(rect, ev); });
      rect.addEventListener("pointermove", (ev) => { if (ev.pointerType === "mouse" && allowTooltip() && !tooltip.hidden) positionTooltip(ev, tooltip, block.getBoundingClientRect()); });
      rect.addEventListener("pointerleave", () => { tooltip.hidden = true; });
    }
    rect.addEventListener("click", () => {
      // A tap may not move focus, which would leave an outline on the previously focused bar
      const focused = document.activeElement;
      if (focused !== rect && rects.includes(focused)) focused.blur();
      togglePin(i);
    });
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

const compactPagerMq = window.matchMedia("(max-width: 480px)");

function pageList(page, pages) {
  // Phones: at most five slots, so the arrows stay on the same row
  if (compactPagerMq.matches && pages > 5) {
    if (page <= 3) return [1, 2, 3, "…", pages];
    if (page >= pages - 2) return [1, "…", pages - 2, pages - 1, pages];
    return [1, "…", page, "…", pages];
  }
  if (pages <= 7) return Array.from({ length: pages }, (_, i) => i + 1);
  if (page <= 4) return [1, 2, 3, 4, 5, "…", pages];
  if (page >= pages - 3) return [1, "…", pages - 4, pages - 3, pages - 2, pages - 1, pages];
  return [1, "…", page - 1, page, page + 1, "…", pages];
}

function fmtGroupApiCost(g) {
  if (isFullyUnpriced(g)) return "Unpriced";
  const bTurns = finiteNum(g.billedTurns);
  const bUnp = finiteNum(g.billedUnpricedTurns);
  const uTurns = finiteNum(g.unknownBillingTurns);
  if ((bTurns > 0 && bUnp >= bTurns) || (bTurns === 0 && uTurns > 0)) return "Unpriced";
  const suffix = bUnp > 0 || uTurns > 0 ? "*" : "";
  return `${fmtUsd(g.billedCostUsd)}${suffix}`;
}

function fmtGroupPlanCost(g) {
  if (isFullyUnpriced(g)) return "Unpriced";
  const pTurns = finiteNum(g.planTurns);
  const pUnp = finiteNum(g.planUnpricedTurns);
  if (pTurns > 0 && pUnp >= pTurns) return "Unpriced";
  return `${fmtUsd(g.planEquivalentUsd)}${pUnp > 0 ? "*" : ""}`;
}

function rowDetailHtml(g, groupBy, wholeTokens) {
  const allIn = finiteNum(g.inputTokens) + finiteNum(g.cacheReadTokens) + finiteNum(g.cacheWriteTokens);
  const topModels = asList(g.topModels);
  const facts = [
    ["Agents", asList(g.agents).map(agentLabel).join(", ")],
    ["Nodes", asList(g.nodes).map((x) => String(x).toUpperCase()).join(", ")],
    ["Cache hit", `${clampPct(g.cacheHitPercent)}%`],
    ["Input", `${fmtCompact(allIn)} (${fmtCompact(g.inputTokens)} fresh)`],
    ["Cache read / write", `${fmtCompact(g.cacheReadTokens)} / ${fmtCompact(g.cacheWriteTokens)}`],
    ["Output", fmtCompact(g.outputTokens)],
    ["Share of tokens", fmtShare(wholeTokens > 0 ? (finiteNum(g.totalTokens) / wholeTokens) * 100 : 0)],
    ["API-mode cost", fmtGroupApiCost(g)],
    ["Plan equivalent", fmtGroupPlanCost(g)],
    ...(Number.isFinite(g.unpricedTurns) && g.unpricedTurns > 0
      ? [["Pricing coverage", isFullyUnpriced(g) ? `0% priced (${fmtExact(g.unpricedTurns)} unpriced)` : `${fmtExact(Math.max(0, finiteNum(g.turns) - g.unpricedTurns))} priced · ${fmtExact(g.unpricedTurns)} unpriced excluded`]]
      : []),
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
  const columns = narrowTableMq.matches ? 4 : 8;
  const allInput = (g) => Math.max(finiteNum(g.allInputTokens), finiteNum(g.inputTokens) + finiteNum(g.cacheReadTokens) + finiteNum(g.cacheWriteTokens));
  const sortField = state.sortBy === "sharePct" ? "totalTokens" : state.sortBy;
  const sorted = [...matches].sort((a, b) => {
    const dir = state.sortDir === "asc" ? 1 : -1;
    if (state.sortBy === "name") return displayName(a).localeCompare(displayName(b), undefined, { numeric: true }) * dir;
    if (sortField === "allInputTokens") return (allInput(a) - allInput(b)) * dir;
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
        <td class="num col-wide" title="${fmtExact(allInput(g))}">${fmtCompact(allInput(g))}</td>
        <td class="num col-wide cell-cache">${clampPct(g.cacheHitPercent).toFixed(1)}%</td>
        <td class="num col-wide" title="${fmtExact(g.outputTokens)}">${fmtCompact(g.outputTokens)}</td>
        <td class="num cell-tokens ${metricClass("totalTokens")}" title="${fmtExact(g.totalTokens)}">${fmtCompact(g.totalTokens)}</td>
        <td class="num cell-value ${metricClass("costUsd")}" title="${escapeHtml(isFullyUnpriced(g) ? `All ${fmtExact(g.turns)} turns unpriced — excluded from USD totals` : `Plan-equiv ${fmtGroupPlanCost(g)} · API ${fmtGroupApiCost(g)}${unpricedTooltipSuffix(g)}`)}">${fmtRowUsd(g)}</td>
        <td class="num col-wide cell-share">${fmtShare(sharePct)}</td>
      </tr>
      <tr class="row-detail" id="row-detail-${i}"${open ? "" : " hidden"}>
        <td colspan="${columns}">${open ? rowDetailHtml(g, groupBy, wholeTokens) : ""}</td>
      </tr>
    `;
  }).join("") : `<tr class="row-empty"><td colspan="${columns}"><div class="empty-state">No matching ${nouns.toLowerCase()} for the current filter.</div></td></tr>`);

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
  allInputTokens: "Input",
  outputTokens: "Output",
  cacheHitPercent: "Cache hit",
  sharePct: "Share",
  name: "Name",
};

const WIDE_ONLY_SORTS = new Set(["allInputTokens", "cacheHitPercent", "outputTokens", "sharePct"]);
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
  swapHtml(sel, entries.flatMap(([key, label]) => {
    const dirs = key === "name" ? [["asc", "A–Z"], ["desc", "Z–A"]] : [["desc", "high–low"], ["asc", "low–high"]];
    return dirs.map(([dir, order]) => `<option value="${key}:${dir}">Sort: ${label} (${order})</option>`);
  }).join(""));
  sel.value = `${state.sortBy}:${state.sortDir}`;
}

function rerenderTable() {
  const d = currentDashboard();
  if (d) renderTable(d.groups, d.totals);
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
  const advEl = document.getElementById("set-advisor-enabled");
  if (advEl) advEl.checked = cfg.advisor?.enabled !== false;
  state.draftNodes = asList(cfg.remoteNodes).map((n) => ({ ...n, token: "" }));
  state.savedNodeIds = state.draftNodes.map((n) => n.id);
  renderNodeList(knownNodes());
}

function applySettings(cfg, reqLiveRev) {
  state.committedSettings = structuredClone(cfg);
  state.settingsLoaded = true;
  renderSettingsFlags(cfg, reqLiveRev);
  for (const id of ["cfg-monthly-usd", "cfg-daily-usd", "cfg-warn-pct", "btn-save-settings"]) {
    document.getElementById(id).disabled = false;
  }
  restoreDraft();
}

/** Resolves true when the server's settings were applied to the form. */
async function loadSettingsDraft() {
  const seq = ++settingsSeq;
  const rev = state.settingsDraftRev;
  const reqLiveRev = state.liveMutationRev;
  try {
    const cfg = await apiJson("/api/settings");
    // never overwrite typed input or race an in-flight save
    const unsaved = state.settingsDirty && state.settingsLoaded;
    if (seq !== settingsSeq || rev !== state.settingsDraftRev || state.settingsSaving || unsaved) return false;
    state.settingsDirty = false;
    applySettings(cfg, reqLiveRev);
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
    return knownNodes().some((n) => n.id === id && (n.local || n.push || oldUrl === undefined));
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
  renderNodeList(knownNodes());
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
    advisor: {
      enabled: Boolean(document.getElementById("set-advisor-enabled")?.checked ?? true),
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
  const reqLiveRev = state.liveMutationRev;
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
    if (res.settings) applySettings(res.settings, reqLiveRev);
    else await loadSettingsDraft();
    setSettingsStatus("Saved.");
  }
  invalidateDiagnostics();
  await loadDashboard({ refresh: true });
  await loadQuotas({ refresh: false });
  if (currentView() === "diagnostics") await loadDiagnostics({ refresh: true });
}

// ---------------------------------------------------------------------------
// Hash routing
// ---------------------------------------------------------------------------
function currentView() {
  const view = location.hash.slice(1);
  return VIEWS.includes(view) ? view : "quotas";
}

/** Desktop shows the four dashboard sections as one console; phones show one at a time. */
function applyRoute({ navigated = false } = {}) {
  const view = currentView();
  const desktop = desktopMq.matches;
  const settings = view === "settings";
  const diagnostics = view === "diagnostics";
  if (!settings) state.lastView = view;
  document.body.dataset.view = settings ? "settings" : diagnostics ? "diagnostics" : "dashboard";
  document.querySelectorAll(".view").forEach((s) => {
    const isSettings = s.id === "view-settings";
    const isDiag = s.id === "view-diagnostics";
    if (desktop) {
      if (settings) s.hidden = !isSettings;
      else if (diagnostics) s.hidden = !isDiag;
      else s.hidden = isSettings || isDiag;
    } else {
      s.hidden = s.id !== `view-${view}`;
    }
  });
  setCurrentSection(view);
  document.getElementById("link-back").href = `#${state.lastView}`;
  const section = document.getElementById(`view-${view}`);
  document.title = `${section.dataset.title} — OpenBill`;
  document.getElementById("chart-tooltip").hidden = true;
  if (settings || diagnostics || (!desktop && view !== "history")) clearPinnedBucket();
  document.querySelectorAll("[popover]:popover-open").forEach((p) => p.hidePopover());
  if (settings && !(state.settingsDirty && state.settingsLoaded)) void loadSettingsDraft();
  if (diagnostics) ensureDiagnosticsLoaded();
  if (navigated) {
    scrollToView(view);
    section.querySelector(".section-title").focus({ preventScroll: true });
  }
}

function setCurrentSection(view) {
  document.querySelectorAll("#primary-nav a, #nav-settings").forEach((a) => {
    if (a.getAttribute("href") === `#${view}`) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
}

// While set, scrolling is our own navigation and must not move the current section
let navScrollTimer = 0;
let bootSettled = false;
function holdScrollSpy() {
  clearTimeout(navScrollTimer);
  navScrollTimer = setTimeout(() => { navScrollTimer = 0; }, 200);
}

function scrollToView(view) {
  holdScrollSpy();
  const smooth = desktopMq.matches && !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const behavior = smooth ? "smooth" : "instant";
  if (!desktopMq.matches || view === "quotas" || view === "settings" || view === "diagnostics") window.scrollTo({ top: 0, behavior });
  else document.getElementById(`view-${view}`).scrollIntoView({ behavior, block: "start" });
}

/** Navigate to a section, even when the hash already names it. */
function goToView(view) {
  if (currentView() === view) applyRoute({ navigated: true });
  else location.hash = `#${view}`;
}

let scrollSpyFrame = 0;
window.addEventListener("scroll", () => {
  if (navScrollTimer) {
    holdScrollSpy();
    return;
  }
  if (scrollSpyFrame || !desktopMq.matches || currentView() === "settings" || currentView() === "diagnostics") return;
  scrollSpyFrame = requestAnimationFrame(() => {
    scrollSpyFrame = 0;
    if (!desktopMq.matches || currentView() === "settings" || currentView() === "diagnostics") return;
    let active = "quotas";
    for (const view of ["quotas", "usage", "models", "history"]) {
      if (document.getElementById(`view-${view}`).getBoundingClientRect().top <= 140) active = view;
    }
    setCurrentSection(active);
    state.lastView = active;
    // Until boot has honoured a deep link, leave the address alone
    if (bootSettled && currentView() !== active) history.replaceState(null, "", `#${active}`);
  });
}, { passive: true });

// Direct input takes over from a programmatic scroll
for (const type of ["wheel", "touchstart", "pointerdown"]) {
  window.addEventListener(type, () => {
    clearTimeout(navScrollTimer);
    navScrollTimer = 0;
  }, { passive: true });
}

// ---------------------------------------------------------------------------
// Event Wiring
// ---------------------------------------------------------------------------
function syncPressed(containerId, attr, value) {
  document.querySelectorAll(`#${containerId} button`).forEach((b) => {
    b.setAttribute("aria-pressed", String(b.dataset[attr] === value));
  });
}

/** Clear previously scoped telemetry so a node switch or failed fetch never mixes machines. */
function renderScopePending() {
  renderQuotaPlaceholder("Loading quotas…");
  renderDashboardPlaceholder("Loading telemetry…");
  renderSynced();
}

function setNode(node) {
  state.node = node;
  state.page = 1;
  state.dashboard = null;
  state.dashboardNode = null;
  state.quotas = null;
  state.quotasNode = null;
  invalidateDiagnostics();
  clearTimeout(quotaPollTimer);
  clearPinnedBucket();
  showError("", "dashboard");
  showError("", "quotas");
  const nodes = knownNodes();
  renderNodeTabs(nodes);
  renderNodeStrip(nodes);
  renderActiveFilters();
  renderScopePending();
  void loadDashboard();
  void loadQuotas();
  if (currentView() === "diagnostics") void loadDiagnostics();
}

function setFilter(key, value) {
  state[key] = value;
  if (key === "model") state.selectedModel = value === "all" ? null : value;
  if (key === "range" || key === "agent") {
    invalidateDiagnostics();
  }
  state.page = 1;
  clearPinnedBucket();
  renderActiveFilters();
  void loadDashboard();
  void loadQuotas();
  if ((key === "range" || key === "agent") && currentView() === "diagnostics") {
    void loadDiagnostics();
  }
}

function redrawMetric() {
  clearPinnedBucket();
  syncPressed("metric-group", "metric", state.metric);
  syncPressed("model-metric-group", "metric", state.metric);
  renderActiveFilters();
  const d = currentDashboard();
  if (d) {
    renderModelInsights(d.byModel || [], d.byProvider || [], d.availableModels || []);
    renderChart(d.periods);
  }
}

function setChartStyle(style) {
  state.chartStyle = style;
  clearPinnedBucket();
  syncPressed("chart-style-group", "style", style);
  renderActiveFilters();
  const d = currentDashboard();
  if (d) renderChart(d.periods);
  rerenderTable();
}

/** Inspect one model; with a model filter active the filter follows, so both always agree. */
function inspectModel(key) {
  if (state.model !== "all" && state.model !== key) {
    setFilter("model", key);
    document.getElementById("select-model-filter").value = key;
  } else {
    state.selectedModel = key;
  }
  rerenderModels();
}

function rerenderModels() {
  const d = currentDashboard();
  if (d) renderModelInsights(d.byModel || [], d.byProvider || [], d.availableModels || []);
}

window.addEventListener("hashchange", () => applyRoute({ navigated: true }));

document.addEventListener("keydown", (e) => {
  if (e.key === "Tab") document.getElementById("chart-stage").classList.remove("is-pointer");
});

document.getElementById("skip-link").addEventListener("click", (e) => {
  e.preventDefault();
  document.getElementById("main").focus();
});

document.getElementById("btn-theme").addEventListener("click", toggleTheme);
document.querySelectorAll('input[name="appearance"]').forEach((radio) => {
  radio.addEventListener("change", () => setScheme(radio.value));
});

async function signOut() {
  try {
    await fetch("/api/auth/logout", { method: "POST" });
  } finally {
    window.location.replace("/login");
  }
}
document.getElementById("btn-logout").addEventListener("click", signOut);
document.getElementById("btn-logout-top").addEventListener("click", signOut);

const nodeTabs = document.getElementById("node-tablist");
nodeTabs.addEventListener("click", (e) => {
  const tab = e.target.closest("[data-node]");
  if (tab && tab.dataset.node !== state.node) setNode(tab.dataset.node);
});
nodeTabs.addEventListener("keydown", (e) => {
  const tabs = [...nodeTabs.querySelectorAll('[role="tab"]')];
  const at = tabs.indexOf(e.target);
  const next = own({ ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: tabs.length - 1 }, e.key, undefined);
  if (at < 0 || next === undefined) return;
  e.preventDefault();
  const id = tabs[(next + tabs.length) % tabs.length].dataset.node;
  setNode(id);
  nodeTabs.querySelector(`[data-node="${CSS.escape(id)}"]`)?.focus();
});

document.getElementById("node-strip").addEventListener("click", (e) => {
  const chip = e.target.closest("[data-node-chip]");
  if (chip) setNode(state.node === chip.dataset.nodeChip ? "all" : chip.dataset.nodeChip);
});

document.querySelectorAll("[data-view-link]").forEach((a) => {
  a.addEventListener("click", (e) => {
    if (e.ctrlKey || e.metaKey || e.shiftKey || currentView() !== a.dataset.viewLink) return;
    e.preventDefault();
    applyRoute({ navigated: true });
  });
});

// The gear is a toggle: a second press returns to the console
document.getElementById("nav-settings").addEventListener("click", (e) => {
  if (currentView() !== "settings") return;
  e.preventDefault();
  goToView(state.lastView);
});

desktopMq.addEventListener("change", () => {
  const target = currentView();
  applyRoute();
  if (desktopMq.matches && !["quotas", "settings", "diagnostics"].includes(target)) {
    requestAnimationFrame(() => scrollToView(target));
  }
});
narrowQuotaMq.addEventListener("change", () => {
  const q = currentQuotas();
  if (q) renderQuotas(q);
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

function refreshAll() {
  invalidateDiagnostics();
  // Dashboard first: quota cards older than it are ignored by the agent filter
  void loadDashboard({ refresh: true });
  void loadQuotas({ refresh: true });
  if (currentView() === "diagnostics") void loadDiagnostics({ refresh: true });
}
document.getElementById("btn-refresh-quotas").addEventListener("click", refreshAll);
document.getElementById("btn-refresh").addEventListener("click", refreshAll);

document.getElementById("diag-range-pills")?.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-diag-range]");
  if (!btn) return;
  const nextRange = btn.dataset.diagRange;
  if (!nextRange || nextRange === state.range) return;
  document.querySelectorAll("select.js-range").forEach((sel) => { sel.value = nextRange; });
  state.interval = "auto";
  document.getElementById("select-interval").value = "auto";
  setFilter("range", nextRange);
});

document.getElementById("btn-diag-refresh")?.addEventListener("click", () => {
  void loadDiagnostics({ refresh: true });
});

document.getElementById("select-quota-sort").addEventListener("change", (e) => {
  const val = e.target.value === "account" ? "account" : "urgency";
  state.quotaSort = val;
  try { localStorage.setItem(QUOTA_SORT_KEY, val); } catch {}
  const q = currentQuotas();
  if (q) renderQuotas(q);
});

let highlightTimer = null;
document.getElementById("view-quotas").addEventListener("click", (e) => {
  const focusBtn = e.target.closest("[data-focus-quota]");
  if (focusBtn) {
    const id = focusBtn.dataset.focusQuota;
    state.openQuotas.add(id);
    state.highlightedQuotaId = id;
    const q = currentQuotas();
    if (q) renderQuotas(q);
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
    inspectModel(chip.dataset.jumpModel);
    goToView("models");
    return;
  }
  const row = e.target.closest("tr.quota-row");
  if (!row) return;
  const id = row.dataset.quota;
  if (!state.openQuotas.delete(id)) state.openQuotas.add(id);
  const q = currentQuotas();
  if (q) renderQuotas(q);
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
  const d = currentDashboard();
  if (d) renderChart(d.periods);
});

for (const [type, pointer] of [["pointerdown", true], ["keydown", false]]) {
  document.querySelector(".chart-block").addEventListener(type, () => {
    document.getElementById("chart-stage").classList.toggle("is-pointer", pointer);
  }, true);
}

document.querySelector(".chart-block").addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  document.getElementById("chart-tooltip").hidden = true;
  if (!state.pinnedBucket) return;
  e.preventDefault();
  clearPinnedBucket({ restoreFocus: true });
});

compactPagerMq.addEventListener("change", () => rerenderTable());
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
    rerenderModels();
    return;
  }
  const row = e.target.closest("[data-model]");
  if (row) inspectModel(row.dataset.model);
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
  goToView("history");
});

const donut = document.getElementById("model-donut");
function showDonutCenter(source) {
  const center = donut.querySelector(".donut-center");
  if (!center) return;
  const from = source || center;
  center.querySelector(".donut-val").textContent = from.dataset.val;
  center.querySelector(".donut-lbl").textContent = from.dataset.label;
  center.querySelector(".donut-sub").textContent = from.dataset.sub;
}
for (const type of ["pointerover", "focusin"]) {
  donut.addEventListener(type, (e) => showDonutCenter(e.target.closest("[data-slice]")));
}
for (const type of ["pointerleave", "focusout"]) {
  donut.addEventListener(type, () => showDonutCenter(null));
}
donut.addEventListener("click", (e) => {
  const key = e.target.closest("[data-slice]")?.dataset.slice;
  if (!key) return;
  const next = state.model === key ? "all" : key;
  setFilter("model", next);
  document.getElementById("select-model-filter").value = next;
  rerenderModels();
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
  Object.assign(state, { agent: "all", model: "all", selectedModel: null, interval: "auto", metric: "tokens" });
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

/** Live quota mode applies immediately, from the topbar pill or the Settings switch. */
async function setLiveProbes(enabled) {
  if (state.liveSaving) return;
  const previous = state.liveProbesEnabled;
  state.liveSaving = true;
  state.liveMutationRev += 1;
  state.liveProbesEnabled = enabled;
  setLiveControls();
  let failure = null;
  try {
    await apiJson("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ liveProbesEnabled: enabled }),
    });
    if (state.committedSettings) state.committedSettings.liveProbesEnabled = enabled;
  } catch (err) {
    failure = err;
    state.liveProbesEnabled = previous;
  }
  state.liveSaving = false;
  state.liveMutationRev += 1;
  setLiveControls();
  if (failure) showError(`Could not update live quota mode: ${failure.message}`, "general");
  else {
    showError("", "general");
    await loadQuotas({ refresh: enabled, liveOverride: enabled });
  }
}

document.getElementById("live-probes-switch").addEventListener("change", (e) => void setLiveProbes(e.target.checked));
document.getElementById("btn-live").addEventListener("click", (e) => {
  void setLiveProbes(e.currentTarget.getAttribute("aria-checked") !== "true");
});

for (const id of ["cfg-monthly-usd", "cfg-daily-usd", "cfg-warn-pct"]) {
  document.getElementById(id).addEventListener("input", markDirty);
}
document.getElementById("set-advisor-enabled")?.addEventListener("change", markDirty);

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
  renderNodeList(knownNodes());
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
    const d = currentDashboard();
    if (next && d && Math.abs(next - chartWidth) > 4) renderChart(d.periods);
  });
}).observe(document.getElementById("chart-stage"));

// Live countdown tick every 30s + quiet periodic refresh every 60s
setInterval(() => {
  if (document.visibilityState === "hidden") return;
  const q = currentQuotas();
  if (q) renderQuotas(q);
}, 30_000);

setInterval(() => {
  if (document.visibilityState === "hidden") return;
  invalidateDiagnostics();
  void loadDashboard();
  void loadQuotas();
  if (currentView() === "diagnostics") void loadDiagnostics();
}, 60_000);

// Initial parallel boot: fast usage first, live quotas asynchronously
syncAppearance();
syncSortControls();
document.getElementById("select-quota-sort").value = state.quotaSort;
applyRoute();
void Promise.all([loadDashboard(), loadQuotas()]).then(() => {
  // Sections grow as data arrives, so a deep link is honoured once both have rendered
  if (desktopMq.matches && !["quotas", "settings", "diagnostics"].includes(currentView()) && window.scrollY === 0) {
    holdScrollSpy();
    document.getElementById(`view-${currentView()}`).scrollIntoView({ block: "start" });
  }
  bootSettled = true;
});
