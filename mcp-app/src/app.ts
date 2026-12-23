import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
  type McpUiDisplayMode,
  type McpUiHostCapabilities,
  type McpUiHostContext,
} from "./mcpClient";
import {
  buildInAppMapEmbedUrl,
  buildProviderSearchUrl,
  detectMapProvider,
  isSafeHttpUrl,
  parseMapUrl,
  type MapEmbedEngine,
  type MapProvider,
} from "./mapEmbed";
import { dayEditorController } from "./dayEditor";

interface TaskItem {
  line_index: number;
  checked: boolean;
  text: string;
  raw?: string;
}

interface DayItem {
  id: number;
  day_number: number;
  date_str?: string | null;
  title: string;
  is_completed: boolean;
  map_provider?: string | null;
  map_url?: string | null;
  updated_at?: string | null;
  tasks: TaskItem[];
  content_md?: string;
  excerpt?: string;
}

interface QuoteItem {
  platform?: string;
  platform_code?: string;
  price?: number | null;
  currency?: string;
  url?: string | null;
  booking_url?: string | null;
  status?: string;
  note?: string;
  is_lowest?: boolean;
  member_tier?: string;
  source_type?: string;
  math_verified?: boolean;
  verification_confidence?: string;
}

interface WatchPoint {
  t: string;
  p: number;
  plat?: string | null;
}

interface WatchItem {
  id: number;
  day_number?: number | null;
  category: string;
  watch_mode?: string;
  name: string;
  check_in?: string | null;
  check_out?: string | null;
  currency: string;
  last_price?: number | null;
  lowest_price?: number | null;
  target_price?: number | null;
  last_platform?: string | null;
  last_platform_code?: string | null;
  last_platform_url?: string | null;
  booking_url?: string | null;
  status?: string;
  last_error?: string | null;
  is_available?: boolean | null;
  last_state_text?: string | null;
  trend_dir?: "up" | "down" | "flat";
  trend_pct?: number | null;
  platform_quotes: QuoteItem[];
  extra_params?: Record<string, unknown>;
  points: WatchPoint[];
}

interface SettlementItem {
  from: string;
  to: string;
  amount: number;
  currency: string;
}

interface MemberBalanceItem {
  member: string;
  paid: number;
  share: number;
  net: number;
}

interface ExpenseItem {
  id: number;
  day_number?: number | null;
  category: string;
  title: string;
  amount: number;
  currency: string;
  paid_by: string;
  split_between: string[];
  split_shares?: Record<string, number>;
  is_booked: boolean;
  notes?: string | null;
}

interface ReceiptItem {
  id: number;
  day_number?: number | null;
  original_filename: string;
  uploaded_by: string;
  note?: string | null;
  thumb_data_uri?: string | null;
  created_at: string;
}

interface TripSummary {
  id: number;
  title: string;
  destination: string;
  start_date?: string | null;
  end_date?: string | null;
  base_currency: string;
  local_currency?: string | null;
  total_budget?: number;
  days_total: number;
  days_completed: number;
}

interface FxRefInfo {
  base_currency: string;
  local_currency: string;
  rate: number;
  inverse_rate: number;
  display_text: string;
}

interface ActiveTrip {
  id: number;
  title: string;
  destination: string;
  start_date?: string | null;
  end_date?: string | null;
  base_currency: string;
  local_currency?: string | null;
  total_budget: number;
  total_spent_base?: number;
  booked_spent_base?: number;
  remaining_base?: number;
  members: string[];
  prioritized_currencies?: string[];
  map_provider?: string | null;
  map_url?: string | null;
  fx_display?: string | null;
  fx_ref?: FxRefInfo | null;
  offline_pwa_url?: string | null;
  days: DayItem[];
  watches: WatchItem[];
  totals_by_currency: Record<string, number>;
  booked_by_currency: Record<string, number>;
  by_category_by_currency?: Record<string, Record<string, number>>;
  balances_by_currency?: Record<string, MemberBalanceItem[]>;
  settlements: SettlementItem[];
  expenses: ExpenseItem[];
  pending_receipts: ReceiptItem[];
}

interface UpdateInfo {
  current_version?: string;
  latest_version?: string;
  has_update?: boolean;
  update_required?: boolean;
  update_level?: "none" | "optional" | "required" | string;
  summary?: string;
}

interface PlatformPrefs {
  configured?: boolean;
  domestic_hotel?: string[];
  domestic_flight?: string[];
  intl_hotel?: string[];
  intl_flight?: string[];
  loyalty_notes?: string;
}

interface WorkspaceSnapshot {
  state_rev?: string;
  view?: "itinerary" | "map" | "monitor" | "ledger" | string;
  surface_hint?: string;
  highlight_watch_id?: number | null;
  bricks?: {
    app?: { name?: string; title?: string; language?: string; default_currency?: string };
    bricks?: Record<
      string,
      {
        enabled?: boolean;
        label?: string;
        default_provider?: string;
        mode?: string;
        platform_prefs?: PlatformPrefs;
      }
    >;
  };
  update_info?: UpdateInfo;
  trips: TripSummary[];
  active_trip: ActiveTrip | null;
  last_action?: Record<string, unknown>;
}

type ActiveTab = "itinerary" | "map" | "monitor" | "ledger";

interface PendingConfirm {
  kind: "delete-trip" | "delete-day";
  tripId: number;
  dayId?: number;
  title: string;
}

const CAT_LABELS_ZH: Record<string, string> = {
  hotel: "酒店住宿",
  flight: "机票航班",
  transit: "当地交通",
  ticket: "景点门票",
  food: "餐饮美食",
  shopping: "购物补给",
  other: "其他杂项",
};

const CAT_LABELS_EN: Record<string, string> = {
  hotel: "Hotels",
  flight: "Flights",
  transit: "Transit",
  ticket: "Tickets",
  food: "Dining",
  shopping: "Shopping",
  other: "Other",
};

const DONUT_COLORS = ["#C96A3B", "#2F6F5E", "#D99B43", "#4A7C9B", "#8E6B9E", "#B84A39", "#786D62"];

// Inline crisp SVG icons (zero external font/CDN dependencies)
const ICONS = {
  calendar: `<svg class="mt-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>`,
  map: `<svg class="mt-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="3 6 9 3 15 6 21 3 21 18 15 21 9 18 3 21"/><line x1="9" y1="3" x2="9" y2="18"/><line x1="15" y1="6" x2="15" y2="21"/></svg>`,
  radar: `<svg class="mt-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 12l5-5"/><circle cx="12" cy="12" r="2"/></svg>`,
  wallet: `<svg class="mt-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 7H5a2 2 0 0 1 0-4h14v4z"/><path d="M3 5v14a2 2 0 0 0 2 2h15a1 1 0 0 0 1-1v-4"/><path d="M18 12a2 2 0 0 0 0 4h4v-4z"/></svg>`,
  trash: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>`,
  grip: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="6" r="1"/><circle cx="9" cy="12" r="1"/><circle cx="9" cy="18" r="1"/><circle cx="15" cy="6" r="1"/><circle cx="15" cy="12" r="1"/><circle cx="15" cy="18" r="1"/></svg>`,
  circle: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/></svg>`,
  checkCircle: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M9 12l2 2 4-4"/></svg>`,
  edit: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>`,
  refresh: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>`,
  external: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>`,
  plus: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`,
  pin: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg>`,
  archive: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="5" rx="1"/><path d="M4 9v9a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9"/><path d="M10 13h4"/></svg>`,
  phone: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="6" y="2" width="12" height="20" rx="2"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg>`,
};

const root = document.getElementById("app") as HTMLElement;

let snapshot: WorkspaceSnapshot | null = null;
let lastKnownRev = "";
let pendingLiveSnapshot: WorkspaceSnapshot | null = null;
let activeTab: ActiveTab = "itinerary";
let selectedDayId: number | null = null;

interface PendingDaySave {
  tripId: number;
  dayId: number;
  patch: { title?: string; content_md?: string };
}

// Inline editing & panel state
let pendingDaySave: PendingDaySave | null = null;
let daySaveTimer: number | null = null;
let saveBadgeTimer: number | null = null;
let isDaySaveInFlight = false;
let activeDaySavePromise: Promise<void> | null = null;
let editingBudget = false;
let showAddExpense = false;
let chartCurr: string | null = null;

// Map tab state
let mapScopeDayId: number | null = null; // null = Full Trip Map
let mapEngine: MapEmbedEngine | null = null;
let mapSelectedStop: string | null = null;

// Busy / modal / drag state
let busyWatchId: number | null = null;
let busyReceiptId: number | null = null;
let isSyncingNow = false;
let isPollInFlight = false;
let isMutating = false;
let pendingConfirm: PendingConfirm | null = null;
let dismissedOptionalVer: string | null = null;
let toastTimer: number | null = null;
let pollTimer: number | null = null;

// Drag-and-drop & horizontal pan state (prevents top day bar from ever jumping back to Day 1!)
let draggingDayId: number | null = null;
let dragOverDayId: number | null = null;
let savedStripScrollLeft = 0;
let savedRailScrollTop = 0;
let savedMapStripScrollLeft = 0;
let lastTripIdRendered: number | null = null;

// Mouse drag-to-pan state on top day bar
let panState: { active: boolean; moved: boolean; startX: number; startScroll: number; el: HTMLElement | null } = {
  active: false,
  moved: false,
  startX: 0,
  startScroll: 0,
  el: null,
};
let suppressClickUntil = 0;

// Touch pointer drag-to-reorder state for grip handle
let touchDragState: { active: boolean; sourceId: number | null; targetId: number | null } = {
  active: false,
  sourceId: null,
  targetId: null,
};

let hostCaps: McpUiHostCapabilities | undefined = undefined;
let currentDisplayMode: McpUiDisplayMode = "inline";
let availableDisplayModes: McpUiDisplayMode[] = [];
let isConnected = false;

const toastHost = document.createElement("div");
toastHost.id = "mt-toast-host";
toastHost.setAttribute("aria-live", "polite");
toastHost.style.position = "fixed";
toastHost.style.left = "50%";
toastHost.style.bottom = "16px";
toastHost.style.transform = "translateX(-50%)";
toastHost.style.zIndex = "9999";
toastHost.style.pointerEvents = "none";
document.body.appendChild(toastHost);

const app = new App(
  { name: "MiniTrip", version: "0.8.0" },
  { availableDisplayModes: ["inline", "fullscreen"] },
);

function esc(raw: unknown): string {
  return String(raw ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function isZh(): boolean {
  const lang = String(snapshot?.bricks?.app?.language || "en").trim().toLowerCase();
  return lang.startsWith("zh");
}

function t(en: string, zh: string): string {
  return isZh() ? zh : en;
}

function fmtNum(val: number | null | undefined, maxDecimals = 2): string {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  const n = Number(val);
  const loc = isZh() ? "zh-CN" : "en-US";
  return Number.isInteger(n)
    ? n.toLocaleString(loc)
    : n.toLocaleString(loc, { minimumFractionDigits: 0, maximumFractionDigits: maxDecimals });
}

function formatCurrencyMap(map: Record<string, number> | undefined, baseCurr: string): string {
  if (!map) return `0 ${baseCurr}`;
  const entries = Object.entries(map).filter(([, v]) => Math.abs(Number(v)) > 0.001);
  if (entries.length === 0) return `0 ${baseCurr}`;
  return entries.map(([c, v]) => `${fmtNum(v)} ${c}`).join(" + ");
}

function cleanDayTitle(title: string): string {
  return (title || "").replace(/^Day\s*\d+\s*[｜|·:\-—]?\s*/i, "").trim() || title;
}

function showToast(msg: string): void {
  toastHost.innerHTML = "";
  const pill = document.createElement("div");
  pill.className = "mt-toast";
  pill.textContent = msg;
  toastHost.appendChild(pill);
  if (toastTimer !== null) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toastHost.innerHTML = "";
    toastTimer = null;
  }, 3000);
}

function isUserEditingForm(): boolean {
  const ae = document.activeElement;
  if (ae && (ae.tagName === "INPUT" || ae.tagName === "TEXTAREA" || ae.tagName === "SELECT")) {
    return true;
  }
  if (dayEditorController.isFocused()) {
    return true;
  }
  return (
    pendingDaySave !== null ||
    isDaySaveInFlight ||
    editingBudget ||
    showAddExpense ||
    pendingConfirm !== null
  );
}

function autoResizeTextarea(ta: HTMLTextAreaElement): void {
  ta.style.height = "auto";
  ta.style.height = `${Math.max(24, ta.scrollHeight)}px`;
}

function syncInlineTextareas(): void {
  const resizeAll = () => {
    root.querySelectorAll<HTMLTextAreaElement>(".mt-day-heading-input").forEach((ta) => {
      autoResizeTextarea(ta);
    });
  };
  resizeAll();
  window.requestAnimationFrame(resizeAll);
}

function captureScrollPositions(): void {
  const strip = root.querySelector<HTMLElement>(".mt-day-strip-bar");
  if (strip) savedStripScrollLeft = strip.scrollLeft;
  const rail = root.querySelector<HTMLElement>(".mt-day-rail-desktop");
  if (rail) savedRailScrollTop = rail.scrollTop;
  const mapStrip = root.querySelector<HTMLElement>(".mt-map-scope-strip");
  if (mapStrip) savedMapStripScrollLeft = mapStrip.scrollLeft;
}

function restoreScrollPositions(): void {
  const strip = root.querySelector<HTMLElement>(".mt-day-strip-bar");
  if (strip && savedStripScrollLeft > 0) strip.scrollLeft = savedStripScrollLeft;
  const rail = root.querySelector<HTMLElement>(".mt-day-rail-desktop");
  if (rail && savedRailScrollTop > 0) rail.scrollTop = savedRailScrollTop;
  const mapStrip = root.querySelector<HTMLElement>(".mt-map-scope-strip");
  if (mapStrip && savedMapStripScrollLeft > 0) mapStrip.scrollLeft = savedMapStripScrollLeft;
}

function applyContext(ctx?: McpUiHostContext | null): void {
  if (!ctx) return;
  let shouldRerender = false;
  if (ctx.theme) {
    applyDocumentTheme(ctx.theme);
  }
  if (ctx.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
  if (ctx.displayMode && ctx.displayMode !== currentDisplayMode) {
    currentDisplayMode = ctx.displayMode;
    shouldRerender = true;
  }
  if (Array.isArray(ctx.availableDisplayModes)) {
    availableDisplayModes = ctx.availableDisplayModes;
    shouldRerender = true;
  }
  if (ctx.safeAreaInsets) {
    const docStyle = document.documentElement.style;
    docStyle.setProperty("--mt-safe-top", `${Math.max(0, ctx.safeAreaInsets.top || 0)}px`);
    docStyle.setProperty("--mt-safe-right", `${Math.max(0, ctx.safeAreaInsets.right || 0)}px`);
    docStyle.setProperty("--mt-safe-bottom", `${Math.max(0, ctx.safeAreaInsets.bottom || 0)}px`);
    docStyle.setProperty("--mt-safe-left", `${Math.max(0, ctx.safeAreaInsets.left || 0)}px`);
  }
  if (shouldRerender && snapshot) {
    render();
  }
}

function normalizeTab(view?: string): ActiveTab {
  if (view === "map") return "map";
  if (view === "monitor" || view === "radar") return "monitor";
  if (view === "ledger" || view === "budget") return "ledger";
  return "itinerary";
}

function isBrickEnabled(key: string): boolean {
  const b = snapshot?.bricks?.bricks?.[key];
  return b ? b.enabled !== false : true;
}

function applySnapshot(next: WorkspaceSnapshot, preserveLocalView = false): void {
  captureScrollPositions();
  const prevTripId = snapshot?.active_trip?.id ?? null;
  const nextTripId = next.active_trip?.id ?? null;

  snapshot = next;
  if (next.state_rev) {
    lastKnownRev = next.state_rev;
  }
  pendingLiveSnapshot = null;
  document.documentElement.lang = isZh() ? "zh-CN" : "en";

  if (!preserveLocalView && next.view) {
    activeTab = normalizeTab(next.view);
  }

  if (prevTripId !== nextTripId) {
    savedStripScrollLeft = 0;
    savedRailScrollTop = 0;
    savedMapStripScrollLeft = 0;
    mapScopeDayId = null;
    mapSelectedStop = null;
    mapEngine = null;
    if (daySaveTimer !== null) {
      window.clearTimeout(daySaveTimer);
      daySaveTimer = null;
    }
    pendingDaySave = null;
    editingBudget = false;
    showAddExpense = false;
    chartCurr = null;
    lastTripIdRendered = nextTripId;
  }

  const days = next.active_trip?.days || [];
  if (days.length > 0) {
    const exists = selectedDayId !== null && days.some((d) => d.id === selectedDayId);
    if (!exists) {
      const firstActive = days.find((d) => !d.is_completed) || days[0];
      selectedDayId = firstActive.id;
    }
    if (mapScopeDayId !== null && !days.some((d) => d.id === mapScopeDayId)) {
      mapScopeDayId = null;
    }
  } else {
    selectedDayId = null;
    mapScopeDayId = null;
  }

  render();
}

// ============================================================================
// Tab 1: Itinerary (Responsive Desktop Left Rail + Narrow Top Scrollable Strip)
// ============================================================================
function renderDayDetailCard(_trip: ActiveTrip, currentDay: DayItem, canCall: boolean): string {
  const mapBtn = isBrickEnabled("map")
    ? `<button type="button" class="mt-btn sm" data-action="goto-map" data-day-id="${currentDay.id}">${ICONS.pin} ${t("Day Map", "当日地图")}</button>`
    : "";

  return `
    <div class="mt-day-card">
      <div class="mt-day-topbar">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <span class="mt-day-badge ${currentDay.is_completed ? "done" : ""}">DAY ${currentDay.day_number}</span>
          ${currentDay.date_str ? `<span class="mt-day-date">${esc(currentDay.date_str)}</span>` : ""}
          <span id="mt-save-badge" class="mt-save-badge"></span>
        </div>
        <div class="mt-day-actions">
          ${mapBtn}
        </div>
      </div>
      <textarea
        class="mt-day-heading-input"
        rows="1"
        data-inline-title="true"
        data-day-id="${currentDay.id}"
        placeholder="${t("Enter day title…", "输入当天标题…")}"
        ${canCall ? "" : "readonly"}
      >${esc(currentDay.title)}</textarea>
      <div id="mt-tiptap-mount" data-day-id="${currentDay.id}"></div>
    </div>
  `;
}

function renderFxStrip(trip: ActiveTrip): string {
  if (trip.fx_ref) {
    return `
      <div class="mt-fx-strip">
        <span>${t("Reference FX today: ", "今日参考汇率：")}<strong style="color:var(--mt-text)">${esc(trip.fx_ref.display_text)}</strong></span>
        <span style="font-variant-numeric:tabular-nums">1 ${esc(trip.fx_ref.base_currency)} ≈ ${esc(trip.fx_ref.inverse_rate)} ${esc(trip.fx_ref.local_currency)}</span>
      </div>
    `;
  }
  if (trip.fx_display) {
    return `<div class="mt-fx-strip"><span>${t("Reference FX today: ", "今日参考汇率：")}<strong style="color:var(--mt-text)">${esc(trip.fx_display)}</strong></span></div>`;
  }
  return "";
}

function renderItineraryTab(trip: ActiveTrip): string {
  const days = trip.days || [];
  if (days.length === 0) {
    return `
      <div class="mt-empty">
        <div class="mt-empty-title">${t("No daily plans yet", "还没有按天行程")}</div>
        <div class="mt-empty-desc">${t("Share your destination and trip length in chat—your day-by-day checklist will appear here automatically.", "在对话中说出目的地和天数，规划好的每日行程会自动同步到这里。")}</div>
      </div>
    `;
  }

  const canCall = !isConnected || Boolean(hostCaps?.serverTools);
  const canDeleteDay = canCall && days.length > 1;
  const activeDays = days.filter((d) => !d.is_completed);
  const completedDays = days.filter((d) => d.is_completed);
  const currentDay = days.find((d) => d.id === selectedDayId) || activeDays[0] || days[0];

  // Desktop Left Sidebar Rail (matches offline web version 1:1)
  const desktopActiveItems = activeDays
    .map((d, idx) => {
      const isSelected = d.id === currentDay.id;
      const cls = [
        "mt-rail-item",
        isSelected ? "active" : "",
        draggingDayId === d.id ? "dragging" : "",
        dragOverDayId === d.id && draggingDayId !== d.id ? "drag-over" : "",
      ]
        .filter(Boolean)
        .join(" ");
      return `
        <div
          class="${cls}"
          data-action="select-day"
          data-day-id="${d.id}"
          data-reorder-item="rail"
          draggable="${canCall ? "true" : "false"}"
        >
          <div class="mt-rail-top">
            <span class="mt-rail-left">
              ${canCall ? `<span class="mt-drag-handle" data-drag-handle="${d.id}" title="${t("Drag to reorder", "拖拽调整顺序")}">${ICONS.grip}</span>` : ""}
              <button
                type="button"
                class="mt-rail-check-btn"
                data-action="toggle-day-complete"
                data-day-id="${d.id}"
                title="${t("Mark day completed", "标记这一天已完成")}"
              >${ICONS.circle}</button>
              <span>Day ${d.day_number}</span>
              ${idx === 0 ? `<span class="mt-current-tag">${t("Current", "当前")}</span>` : ""}
            </span>
            <span class="mt-rail-right">
              ${d.date_str ? `<span class="mt-rail-date">${esc(d.date_str.slice(5))}</span>` : ""}
              ${
                canDeleteDay
                  ? `<button type="button" class="mt-rail-del-btn" data-action="ask-delete-day" data-day-id="${d.id}" data-day-title="${esc(d.title)}" title="${t("Delete this day", "删除这一天")}">${ICONS.trash}</button>`
                  : ""
              }
            </span>
          </div>
          <div class="mt-rail-title">${esc(cleanDayTitle(d.title))}</div>
        </div>
      `;
    })
    .join("");

  const desktopCompletedSection =
    completedDays.length > 0
      ? `
        <div class="mt-rail-divider">
          <div class="mt-rail-divider-title">${ICONS.archive} ${t(`Completed (${completedDays.length})`, `已完成 (${completedDays.length})`)}</div>
          <div class="mt-rail-list">
            ${completedDays
              .map((d) => {
                const isSelected = d.id === currentDay.id;
                return `
                  <div class="mt-rail-item done ${isSelected ? "active" : ""}" data-action="select-day" data-day-id="${d.id}">
                    <div class="mt-rail-top">
                      <span class="mt-rail-left">
                        <button
                          type="button"
                          class="mt-rail-check-btn"
                          data-action="toggle-day-complete"
                          data-day-id="${d.id}"
                          title="${t("Reopen day", "恢复进行中")}"
                        >${ICONS.checkCircle}</button>
                        <span>Day ${d.day_number}</span>
                      </span>
                      <span class="mt-rail-right">
                        ${d.date_str ? `<span class="mt-rail-date">${esc(d.date_str.slice(5))}</span>` : ""}
                        ${
                          canDeleteDay
                            ? `<button type="button" class="mt-rail-del-btn" data-action="ask-delete-day" data-day-id="${d.id}" data-day-title="${esc(d.title)}" title="${t("Delete this day", "删除这一天")}">${ICONS.trash}</button>`
                            : ""
                        }
                      </span>
                    </div>
                    <div class="mt-rail-title">${esc(cleanDayTitle(d.title))}</div>
                  </div>
                `;
              })
              .join("")}
          </div>
        </div>
      `
      : "";

  // Narrow / Mobile Top Horizontal Day Bar (supports drag-reorder via grip + delete + scroll preservation!)
  const mobileDayChips = [...activeDays, ...completedDays]
    .map((d) => {
      const isSelected = d.id === currentDay.id;
      const cls = [
        "mt-day-chip",
        isSelected ? "active" : "",
        d.is_completed ? "done" : "",
        draggingDayId === d.id ? "dragging" : "",
        dragOverDayId === d.id && draggingDayId !== d.id ? "drag-over" : "",
      ]
        .filter(Boolean)
        .join(" ");
      return `
        <div
          class="${cls}"
          data-action="select-day"
          data-day-id="${d.id}"
          data-reorder-item="${d.is_completed ? "done" : "strip"}"
          draggable="false"
        >
          <div class="mt-day-chip-top">
            <span class="mt-day-chip-num">
              ${
                canCall && !d.is_completed
                  ? `<span class="mt-drag-handle" data-drag-handle="${d.id}" title="${t("Drag handle to reorder", "按住拖拽调序")}">${ICONS.grip}</span>`
                  : ""
              }
              <button
                type="button"
                class="mt-day-chip-check"
                data-action="toggle-day-complete"
                data-day-id="${d.id}"
                title="${d.is_completed ? t("Reopen day", "恢复进行中") : t("Mark day completed", "点击完成这一天")}"
                ${canCall ? "" : "disabled"}
              >${d.is_completed ? ICONS.checkCircle : ICONS.circle}</button>
              <span>Day ${d.day_number}</span>
            </span>
            ${
              canDeleteDay
                ? `<button type="button" class="mt-day-chip-del" data-action="ask-delete-day" data-day-id="${d.id}" data-day-title="${esc(d.title)}" title="${t("Delete this day", "删除这一天")}">${ICONS.trash}</button>`
                : ""
            }
          </div>
          <div class="mt-day-chip-title">${esc(cleanDayTitle(d.title))}</div>
        </div>
      `;
    })
    .join("");

  return `
    <div class="mt-itin-layout">
      <aside class="mt-day-rail-desktop">
        <div class="mt-rail-head">
          <span>${t(`Days (${activeDays.length})`, `日程 (${activeDays.length})`)}</span>
          ${canCall && activeDays.length > 1 ? `<span class="mt-rail-hint">${t("Drag to reorder", "可拖拽调序")}</span>` : ""}
        </div>
        <div class="mt-rail-list">${desktopActiveItems}</div>
        ${desktopCompletedSection}
      </aside>

      <div style="min-width:0">
        <div class="mt-day-strip-mobile-wrap">
          <div class="mt-day-strip-bar" id="mt-day-strip-bar">${mobileDayChips}</div>
        </div>
        ${renderFxStrip(trip)}
        <div id="mt-day-canvas-slot">
          ${renderDayDetailCard(trip, currentDay, canCall)}
        </div>
      </div>
    </div>
  `;
}

// ============================================================================
// Tab 2: In-Plugin Interactive Embedded Map (matches offline web MapPanel.tsx)
// ============================================================================
function renderMapTab(trip: ActiveTrip): string {
  const canCall = !isConnected || Boolean(hostCaps?.serverTools);
  const canLink = !isConnected || Boolean(hostCaps?.openLinks);
  const lang: "zh" | "en" = isZh() ? "zh" : "en";

  const scopedDay = mapScopeDayId !== null ? trip.days.find((d) => d.id === mapScopeDayId) || null : null;
  const isInheriting = Boolean(scopedDay && !scopedDay.map_url && trip.map_url);
  const effectiveUrl = scopedDay?.map_url || trip.map_url || "";
  const rawBoundUrl = scopedDay ? scopedDay.map_url || "" : trip.map_url || "";
  const effectiveProv = ((scopedDay?.map_url ? scopedDay.map_provider : trip.map_provider) || "google") as MapProvider;

  // Choose sensible default embedded map engine
  const defaultEngine: MapEmbedEngine =
    effectiveProv === "amap" || snapshot?.bricks?.bricks?.map?.default_provider === "amap"
      ? "amap"
      : "google";
  const currentEngine: MapEmbedEngine = mapEngine || defaultEngine;

  const parsed = parseMapUrl(effectiveUrl, effectiveProv);
  const fallbackQuery = scopedDay
    ? `${trip.destination || trip.title} ${cleanDayTitle(scopedDay.title)}`.trim()
    : (trip.destination || trip.title || "").trim();

  const embedUrl = buildInAppMapEmbedUrl({
    engine: currentEngine,
    url: effectiveUrl,
    fallbackQuery,
    selectedStop: mapSelectedStop,
    lang,
  });

  const externalOpenUrl = isSafeHttpUrl(effectiveUrl)
    ? effectiveUrl
    : buildProviderSearchUrl(currentEngine === "amap" ? "amap" : effectiveProv, mapSelectedStop || fallbackQuery);

  const scopePills = `
    <button type="button" class="mt-scope-pill ${mapScopeDayId === null ? "active" : ""}" data-action="map-scope" data-day-id="">
      ${t("Full Trip Map", "总行程地图")}
    </button>
    ${trip.days
      .map(
        (d) => `
      <button type="button" class="mt-scope-pill ${mapScopeDayId === d.id ? "active" : ""}" data-action="map-scope" data-day-id="${d.id}">
        <span>Day ${d.day_number}</span>
        ${d.map_url ? `<span class="mt-scope-dot"></span>` : ""}
      </button>
    `,
      )
      .join("")}
  `;

  const engineSwitcher = `
    <div class="mt-seg" role="group" aria-label="${t("Map view engine", "地图视图切换")}">
      <button type="button" class="mt-seg-btn ${currentEngine === "google" ? "active" : ""}" data-action="map-engine" data-engine="google">${t("Google", "Google 地图")}</button>
      <button type="button" class="mt-seg-btn ${currentEngine === "amap" ? "active" : ""}" data-action="map-engine" data-engine="amap">${t("Amap", "高德地图")}</button>
      ${
        parsed.coords
          ? `<button type="button" class="mt-seg-btn ${currentEngine === "osm" ? "active" : ""}" data-action="map-engine" data-engine="osm">OSM</button>`
          : ""
      }
    </div>
  `;

  const stopsHtml =
    parsed.stops.length > 1
      ? `
        <div class="mt-map-stops">
          <button type="button" class="mt-stop-chip ${mapSelectedStop === null ? "active" : ""}" data-action="map-stop" data-stop="">
            ${t("Full Route", "全程路线")}
          </button>
          ${parsed.stops
            .map(
              (st, idx) => `
            <button type="button" class="mt-stop-chip ${mapSelectedStop === st ? "active" : ""}" data-action="map-stop" data-stop="${esc(st)}">
              <span>${idx + 1}. ${esc(st)}</span>
            </button>
          `,
            )
            .join("")}
        </div>
      `
      : "";

  const formHtml = canCall
    ? `
      <form class="mt-input-row" data-form="save-map-url" style="margin-top:10px">
        <input
          class="mt-input grow"
          name="map_url"
          value="${esc(rawBoundUrl)}"
          placeholder="${t("Paste Google Maps / Amap / Baidu link…", "粘贴 Google 地图 / 高德地图 / 百度地图分享链接…")}"
        />
        <button type="submit" class="mt-btn primary">
          ${scopedDay ? t(`Bind Day ${scopedDay.day_number}`, `绑定到 Day ${scopedDay.day_number}`) : t("Save Trip Map", "保存总地图")}
        </button>
        ${
          rawBoundUrl
            ? `<button type="button" class="mt-btn icon-only danger-ghost" data-action="clear-map-url" title="${t("Clear map link", "清除地图链接")}">${ICONS.trash}</button>`
            : ""
        }
      </form>
    `
    : "";

  const inheritHint = isInheriting
    ? `<div class="mt-watch-sub" style="margin-top:6px">${t(`Day ${scopedDay!.day_number} inherits the Full Trip Map. You can bind a dedicated link above.`, `Day ${scopedDay!.day_number} 当前沿用总行程地图，也可在上方绑定当天专属链接。`)}</div>`
    : "";

  const frameLabel = `${scopedDay && !isInheriting ? `Day ${scopedDay.day_number}` : t("Full Trip", "总行程")} · ${
    currentEngine === "amap" ? t("Amap", "高德地图") : currentEngine === "osm" ? "OpenStreetMap" : t("Google Maps", "Google 地图")
  }${mapSelectedStop ? ` · ${mapSelectedStop}` : ""}`;

  const iframeBody = embedUrl
    ? `
      <div class="mt-map-frame-card">
        <div class="mt-map-frame-bar">
          <strong>${esc(frameLabel)}</strong>
          <div style="display:flex;align-items:center;gap:6px">
            ${
              canLink && isSafeHttpUrl(externalOpenUrl)
                ? `<button type="button" class="mt-btn sm" data-action="open-link" data-url="${esc(externalOpenUrl)}">${t("Open External", "外部打开")} ${ICONS.external}</button>`
                : ""
            }
          </div>
        </div>
        <iframe
          class="mt-map-iframe"
          src="${esc(embedUrl)}"
          loading="lazy"
          sandbox="allow-scripts allow-same-origin allow-popups allow-forms"
          referrerpolicy="no-referrer"
          title="${t("Trip Map", "行程地图")}"
        ></iframe>
      </div>
    `
    : `
      <div class="mt-empty">
        <div class="mt-empty-title">${t("No map preview available", "暂未生成地图预览")}</div>
        <div class="mt-empty-desc">${t("Paste a map link above or switch map provider to preview directly here.", "在上方粘贴地图链接，或切换地图引擎即可直接在此查看。")}</div>
      </div>
    `;

  return `
    <div class="mt-card">
      <div class="mt-map-controls">
        <div class="mt-map-scope-strip">${scopePills}</div>
        ${engineSwitcher}
      </div>
      ${stopsHtml}
      ${formHtml}
      ${inheritHint}
    </div>
    ${iframeBody}
  `;
}

// ============================================================================
// Tab 3: Price & Slot Monitor
// ============================================================================
function renderSparkline(watch: WatchItem): string {
  const pts = (watch.points || []).filter((pt) => typeof pt.p === "number" && Number.isFinite(pt.p));
  if (pts.length < 2) return "";

  const vals = pts.map((p) => p.p);
  if (watch.target_price && watch.target_price > 0) vals.push(watch.target_price);
  const minV = Math.min(...vals);
  const maxV = Math.max(...vals);
  const span = Math.max(maxV - minV, maxV * 0.05, 1);
  const padMin = minV - span * 0.12;
  const padMax = maxV + span * 0.12;

  const W = 280;
  const H = 54;
  const xAt = (i: number) => (pts.length === 1 ? W / 2 : 6 + (i / (pts.length - 1)) * (W - 12));
  const yAt = (v: number) => H - 6 - ((v - padMin) / (padMax - padMin)) * (H - 12);

  const coords = pts.map((pt, i) => `${xAt(i).toFixed(1)},${yAt(pt.p).toFixed(1)}`);
  const linePath = `M ${coords.join(" L ")}`;
  const areaPath = `${linePath} L ${xAt(pts.length - 1).toFixed(1)},${H - 3} L ${xAt(0).toFixed(1)},${H - 3} Z`;

  let targetLine = "";
  if (watch.target_price && watch.target_price > 0) {
    const ty = yAt(watch.target_price).toFixed(1);
    targetLine = `<line x1="4" y1="${ty}" x2="${W - 4}" y2="${ty}" stroke="#C96A3B" stroke-width="1.2" stroke-dasharray="4 3" opacity="0.85" />`;
  }

  const lastPt = pts[pts.length - 1];
  const lx = xAt(pts.length - 1).toFixed(1);
  const ly = yAt(lastPt.p).toFixed(1);
  const strokeColor = watch.trend_dir === "up" ? "#B84A39" : "#2F6F5E";
  const fillColor = watch.trend_dir === "up" ? "rgba(184,74,57,0.12)" : "rgba(47,111,94,0.14)";

  return `
    <div class="mt-sparkline-wrap">
      <svg class="mt-sparkline-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-label="${t("Price trend", "价格趋势图")}">
        <path d="${areaPath}" fill="${fillColor}" />
        ${targetLine}
        <path d="${linePath}" fill="none" stroke="${strokeColor}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
        <circle cx="${lx}" cy="${ly}" r="3.2" fill="${strokeColor}" />
      </svg>
      <div class="mt-sparkline-legend">
        <span>${esc(pts[0].t)} · ${t("Low", "低")} ${fmtNum(Math.min(...pts.map((p) => p.p)))}</span>
        <span>${watch.target_price ? `${t("Target", "目标")} ${fmtNum(watch.target_price)} · ` : ""}${t("High", "高")} ${fmtNum(Math.max(...pts.map((p) => p.p)))}</span>
      </div>
    </div>
  `;
}

function formatPlatformName(code: string): string {
  const mapZh: Record<string, string> = {
    ctrip: "携程",
    trip: "Trip.com",
    booking: "Booking",
    agoda: "Agoda",
    fliggy: "飞猪",
    qunar: "去哪儿",
    tongcheng: "同程",
    meituan: "美团",
    expedia: "Expedia",
    hotels: "Hotels.com",
    skyscanner: "Skyscanner",
    google_flights: "Google Flights",
    train_12306: "12306",
    airline_official: "航司官网",
    hotel_official: "酒店官网",
    official: "官网",
  };
  const mapEn: Record<string, string> = {
    ctrip: "Ctrip",
    trip: "Trip.com",
    booking: "Booking",
    agoda: "Agoda",
    fliggy: "Fliggy",
    qunar: "Qunar",
    tongcheng: "Tongcheng",
    meituan: "Meituan",
    expedia: "Expedia",
    hotels: "Hotels.com",
    skyscanner: "Skyscanner",
    google_flights: "Google Flights",
    train_12306: "12306",
    airline_official: "Airline Direct",
    hotel_official: "Hotel Direct",
    official: "Official",
  };
  const key = (code || "").trim().toLowerCase();
  return (isZh() ? mapZh[key] : mapEn[key]) || code;
}

function renderMonitorPrefsBar(trip: ActiveTrip, canMsg: boolean): string {
  const monCfg = snapshot?.bricks?.bricks?.monitor;
  const prefs = monCfg?.platform_prefs;
  const domH = (prefs?.domestic_hotel?.length ? prefs.domestic_hotel : ["ctrip"]).map(formatPlatformName).join("/");
  const intlH = (prefs?.intl_hotel?.length ? prefs.intl_hotel : ["trip", "booking"]).map(formatPlatformName).join("/");
  const loyalty = (prefs?.loyalty_notes || "").trim();
  const hasWatches = (trip.watches || []).length > 0;

  return `
    <div class="mt-fx-strip" style="margin-bottom:10px;gap:8px">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0">
        <span>
          ${t("Preferred platforms: ", "查价偏好：")}
          <strong style="color:var(--mt-text)">${t(`Domestic ${domH}`, `国内 ${domH}`)}</strong>
          ·
          <strong style="color:var(--mt-text)">${t(`Intl ${intlH}`, `国际 ${intlH}`)}</strong>
        </span>
        ${loyalty ? `<span class="mt-pill green" style="padding:1px 7px;font-size:10.5px">${esc(loyalty)}</span>` : ""}
      </div>
      ${
        canMsg
          ? `<div style="display:flex;align-items:center;gap:6px;flex-shrink:0">
              ${
                hasWatches
                  ? `<button type="button" class="mt-btn sm" data-action="host-verify-all">${t("Verify All", "全部实时核验")}</button>`
                  : ""
              }
              <button type="button" class="mt-btn sm" data-action="edit-platform-prefs">${t("Platforms", "调整偏好")}</button>
            </div>`
          : ""
      }
    </div>
  `;
}

function renderMonitorTab(trip: ActiveTrip): string {
  const watches = trip.watches || [];
  const canCall = !isConnected || Boolean(hostCaps?.serverTools);
  const canLink = !isConnected || Boolean(hostCaps?.openLinks);
  const canMsg = Boolean(hostCaps?.message);
  const prefsBar = renderMonitorPrefsBar(trip, canMsg);

  if (watches.length === 0) {
    return `
      ${prefsBar}
      <div class="mt-empty">
        <div class="mt-empty-title">${t("No price or slot watches yet", "暂无价格 / 放位监控")}</div>
        <div class="mt-empty-desc">${t("Ask in chat to track hotels, flights, or timed reservations—verified tax-included quotes and drop alerts will sync here automatically.", "在对话中说出想关注的酒店、机票或预约放位（也可直接发手机 App 报价截图），精准含税核验价与降价提醒会自动同步到这里。")}</div>
      </div>
    `;
  }

  const hlId = snapshot?.highlight_watch_id;

  const cards = watches
    .map((w) => {
      const isAvail = w.watch_mode === "availability";
      const isChecking = busyWatchId === w.id;
      const dateStr = [w.check_in, w.check_out].filter(Boolean).join(" → ");
      const extra = (w.extra_params || {}) as Record<string, unknown>;
      const execMode = String(extra.execution_mode || (isAvail ? "script" : "agent_browser")).toLowerCase();
      const isAgentFirst = !isAvail && execMode !== "script";
      const regionTag =
        extra.region === "domestic"
          ? t("Domestic", "国内")
          : extra.region === "intl"
            ? t("Intl", "国际")
            : "";
      const memberTier = typeof extra.last_member_tier === "string" ? extra.last_member_tier.trim() : "";
      const sourceType = typeof extra.last_source_type === "string" ? extra.last_source_type : "";
      const prefPlats = Array.isArray(extra.platforms)
        ? (extra.platforms as string[]).map((p) => formatPlatformName(String(p))).join(" / ")
        : "";

      let priceBlock = "";
      if (isAvail) {
        const badgeCls = w.is_available ? "green" : "amber";
        const label = w.is_available ? t("Available", "已放位") : w.last_state_text || t("Watching", "监控中");
        priceBlock = `<div class="mt-price-box"><span class="mt-pill ${badgeCls}">${esc(label)}</span></div>`;
      } else {
        const trendText =
          w.trend_dir === "down" && w.trend_pct
            ? `↓ ${w.trend_pct}%`
            : w.trend_dir === "up" && w.trend_pct
              ? `↑ ${w.trend_pct}%`
              : w.lowest_price
                ? `${t("All-time low", "史低")} ${fmtNum(w.lowest_price)}`
                : t("Pending check", "待首次核验");
        priceBlock = `
          <div class="mt-price-box">
            <div class="mt-price-val">${w.last_price !== null && w.last_price !== undefined ? `${esc(w.currency)} ${fmtNum(w.last_price)}` : t("Pending", "待核验")}</div>
            <div class="mt-price-meta ${esc(w.trend_dir || "flat")}">${esc(trendText)}</div>
          </div>
        `;
      }

      const quotes = (w.platform_quotes || []).filter((q) => q.price !== null && q.price !== undefined);
      const quotesHtml =
        quotes.length > 0
          ? `
            <div class="mt-quotes-row">
              ${quotes
                .map((q) => {
                  const bestCls = q.is_lowest ? "best" : "";
                  const clickHref = q.booking_url || q.url;
                  const clickAttr = clickHref && canLink ? `data-action="open-link" data-url="${esc(clickHref)}"` : "";
                  const tierSuffix = q.member_tier ? ` · ${q.member_tier}` : "";
                  const verifiedSuffix = q.math_verified ? (isZh() ? " · 含税核验" : " · Tax verified") : "";
                  return `<button type="button" class="mt-quote-chip ${bestCls}" ${clickAttr} ${clickAttr ? "" : "disabled"}>
                    <span>${esc((q.platform || q.platform_code || "OTA") + tierSuffix + verifiedSuffix)}</span>
                    <strong>${esc(q.currency || w.currency)} ${fmtNum(q.price)}</strong>
                  </button>`;
                })
                .join("")}
            </div>
          `
          : "";

      const errHtml = w.last_error
        ? `<div class="mt-pill rose" style="margin-bottom:8px;width:100%;border-radius:9px;">${esc(w.last_error)}</div>`
        : "";

      const openUrl = w.booking_url || w.last_platform_url;
      const openBtn =
        openUrl && canLink
          ? `<button type="button" class="mt-btn sm" data-action="open-link" data-url="${esc(openUrl)}">${t("Book", "去预订页")} ${ICONS.external}</button>`
          : "";

      const badgesHtml = [
        regionTag ? `<span class="mt-pill" style="padding:1px 7px;font-size:10.5px">${esc(regionTag)}</span>` : "",
        memberTier ? `<span class="mt-pill green" style="padding:1px 7px;font-size:10.5px">${esc(memberTier)}</span>` : "",
        sourceType === "app_screenshot"
          ? `<span class="mt-pill amber" style="padding:1px 7px;font-size:10.5px">${t("App Screenshot", "手机截图")}</span>`
          : "",
      ]
        .filter(Boolean)
        .join("");

      const primaryCheckBtn =
        isAgentFirst && canMsg
          ? `<button
              type="button"
              class="mt-btn sm primary"
              data-action="host-verify-watch"
              data-watch-id="${w.id}"
              data-watch-mode="${esc(w.watch_mode || "price")}"
              data-watch-name="${esc(w.name)}"
            >${t("Check Now", "立即核验")}</button>`
          : `<button
              type="button"
              class="mt-btn sm primary"
              data-action="check-watch"
              data-watch-id="${w.id}"
              ${!canCall || isChecking ? "disabled" : ""}
            >${isChecking ? t("Checking…", "查价中…") : t("Check Now", "立即查价")}</button>`;

      const extraVerifyBtn =
        !isAgentFirst &&
        canMsg &&
        (w.status === "paused_verification" || w.status === "error" || w.status === "sold_out")
          ? `<button type="button" class="mt-btn sm" data-action="host-verify-watch" data-watch-id="${w.id}" data-watch-mode="${esc(w.watch_mode || "price")}" data-watch-name="${esc(w.name)}">${t("Verify Live", "实时核验")}</button>`
          : "";

      return `
        <div class="mt-card ${hlId === w.id ? "highlighted" : ""}">
          <div class="mt-watch-top">
            <div style="min-width:0">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <div class="mt-watch-name">${esc(w.name)}</div>
                ${badgesHtml}
              </div>
              <div class="mt-watch-sub">${esc(dateStr || prefPlats || w.last_platform || t("Verified price monitor", "精准含税监控"))}${prefPlats && dateStr ? ` · ${esc(prefPlats)}` : ""}${w.target_price ? ` · ${t("Target", "目标")} ≤ ${esc(w.currency)} ${fmtNum(w.target_price)}` : ""}</div>
            </div>
            ${priceBlock}
          </div>
          ${!isAvail ? renderSparkline(w) : ""}
          ${quotesHtml}
          ${errHtml}
          <div class="mt-watch-foot">
            <span class="mt-watch-sub">${esc(w.last_platform ? `${t("Verified", "最新来源")}: ${w.last_platform}` : t("Tax-included full-stay total", "含税整段总价口径"))}</span>
            <div style="display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end">
              ${extraVerifyBtn}
              ${openBtn}
              ${primaryCheckBtn}
            </div>
          </div>
        </div>
      `;
    })
    .join("");

  return `${prefsBar}<div class="mt-watch-grid">${cards}</div>`;
}

// ============================================================================
// Tab 4: Ledger (4 KPI Cards incl. 20,000 Total Budget, Donut, AA, Expenses)
// ============================================================================
function renderDonutSvg(catMap: Record<string, number>, curr: string): string {
  const entries = Object.entries(catMap).filter(([, v]) => Number(v) > 0);
  if (entries.length === 0) return "";
  const total = entries.reduce((acc, [, v]) => acc + Number(v), 0);
  const catLabels = isZh() ? CAT_LABELS_ZH : CAT_LABELS_EN;
  const r = 42;
  const c = 2 * Math.PI * r;
  let offset = 0;

  const rings = entries
    .map(([, val], idx) => {
      const frac = Number(val) / total;
      const dash = frac * c;
      const color = DONUT_COLORS[idx % DONUT_COLORS.length];
      const seg = `<circle cx="56" cy="56" r="${r}" fill="none" stroke="${color}" stroke-width="14" stroke-dasharray="${dash.toFixed(2)} ${(c - dash).toFixed(2)}" stroke-dashoffset="${(-offset).toFixed(2)}" transform="rotate(-90 56 56)" />`;
      offset += dash;
      return seg;
    })
    .join("");

  const legend = entries
    .map(([k, val], idx) => {
      const color = DONUT_COLORS[idx % DONUT_COLORS.length];
      const pct = Math.round((Number(val) / total) * 100);
      return `
        <div class="mt-legend-row">
          <span style="display:inline-flex;align-items:center;gap:6px">
            <span class="mt-legend-dot" style="background:${color}"></span>
            <span>${esc(catLabels[k] || k)}</span>
          </span>
          <span style="font-weight:700;font-variant-numeric:tabular-nums">${fmtNum(val)} ${esc(curr)} <span style="color:var(--mt-muted);font-weight:500">(${pct}%)</span></span>
        </div>
      `;
    })
    .join("");

  return `
    <div class="mt-donut-wrap">
      <svg width="112" height="112" viewBox="0 0 112 112" style="flex-shrink:0">
        <circle cx="56" cy="56" r="${r}" fill="none" stroke="var(--mt-subtle)" stroke-width="14" />
        ${rings}
        <text x="56" y="54" text-anchor="middle" font-size="11" font-weight="700" fill="var(--mt-text)">${esc(curr)}</text>
        <text x="56" y="68" text-anchor="middle" font-size="11" font-weight="600" fill="var(--mt-muted)">${fmtNum(total, 0)}</text>
      </svg>
      <div class="mt-donut-legend">${legend}</div>
    </div>
  `;
}

function renderLedgerTab(trip: ActiveTrip): string {
  const canCall = !isConnected || Boolean(hostCaps?.serverTools);
  const canMsg = Boolean(hostCaps?.message);
  const baseCurr = trip.base_currency || (isZh() ? "CNY" : "USD");
  const catLabels = isZh() ? CAT_LABELS_ZH : CAT_LABELS_EN;

  const totalBudget = Number(trip.total_budget ?? 0);
  const totalSpentBase =
    trip.total_spent_base !== undefined
      ? Number(trip.total_spent_base)
      : Number(trip.totals_by_currency?.[baseCurr] ?? 0);
  const remainingBase =
    trip.remaining_base !== undefined ? Number(trip.remaining_base) : Math.round((totalBudget - totalSpentBase) * 100) / 100;

  const unconvertedForeign = Object.entries(trip.totals_by_currency || {}).filter(
    ([c, v]) => c !== baseCurr && Math.abs(Number(v)) > 0.001,
  );

  // Reference FX bar (identical to Itinerary tab & web version)
  const fxStrip = renderFxStrip(trip);

  // Card 1: Total Budget (inline editable!)
  const budgetCardBody = editingBudget
    ? `
      <form class="mt-input-row" data-form="save-budget" style="margin-top:6px">
        <input class="mt-input grow" name="total_budget" type="number" step="1" min="0" value="${esc(totalBudget)}" required autofocus />
        <button type="submit" class="mt-btn sm green">${t("Save", "保存")}</button>
        <button type="button" class="mt-btn sm" data-action="cancel-edit-budget">✕</button>
      </form>
    `
    : `
      <div class="mt-kpi-val">
        ${fmtNum(totalBudget, 0)}<span class="mt-kpi-curr">${esc(baseCurr)}</span>
      </div>
    `;

  const totalLoggedStr = formatCurrencyMap(trip.totals_by_currency, baseCurr);
  const bookedStr = formatCurrencyMap(trip.booked_by_currency, baseCurr);

  const kpiGrid = `
    <div class="mt-kpi-grid">
      <div class="mt-kpi">
        <div class="mt-kpi-head">
          <span>${t("Trip Budget", "行程总预算")}</span>
          ${
            canCall && !editingBudget
              ? `<button type="button" class="mt-budget-edit-btn" data-action="start-edit-budget">${ICONS.edit} ${t("Edit", "修改")}</button>`
              : ""
          }
        </div>
        ${budgetCardBody}
      </div>

      <div class="mt-kpi">
        <div class="mt-kpi-head"><span>${t("Total Logged", "当前总花费")}</span></div>
        <div class="mt-kpi-val accent ${totalLoggedStr.length > 14 ? "sm-val" : ""}">${esc(totalLoggedStr)}</div>
      </div>

      <div class="mt-kpi">
        <div class="mt-kpi-head"><span>${t("Paid / Booked", "已实际支出")}</span></div>
        <div class="mt-kpi-val green ${bookedStr.length > 14 ? "sm-val" : ""}">${esc(bookedStr)}</div>
      </div>

      <div class="mt-kpi">
        <div class="mt-kpi-head"><span>${remainingBase >= 0 ? t("Remaining", "预算结余") : t("Over Budget", "超出预算")}</span></div>
        <div class="mt-kpi-val ${remainingBase >= 0 ? "green" : "accent"}">
          ${fmtNum(Math.abs(remainingBase), 0)}<span class="mt-kpi-curr">${esc(baseCurr)}</span>
        </div>
        ${
          unconvertedForeign.length > 0
            ? `<div class="mt-kpi-sub">${t("Plus ", "另含 ")}${unconvertedForeign.map(([c, v]) => `${fmtNum(v)} ${c}`).join(" + ")}</div>`
            : ""
        }
      </div>
    </div>
  `;

  // Category Donut & AA Balances Grid
  const catByCurr = trip.by_category_by_currency || {};
  const presentCurrs = Object.keys(catByCurr);
  const activeChartCurr = (chartCurr && presentCurrs.includes(chartCurr) ? chartCurr : presentCurrs[0]) || baseCurr;
  const hasCatData = presentCurrs.length > 0 && Object.keys(catByCurr[activeChartCurr] || {}).length > 0;

  const balancesMap = trip.balances_by_currency || {};
  const hasBalances = Object.keys(balancesMap).length > 0 || trip.settlements.length > 0;

  let analyticsGrid = "";
  if (hasCatData || hasBalances) {
    const donutCard = hasCatData
      ? `
        <div class="mt-card" style="margin-bottom:0">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px">
            <strong style="font-size:13px">${t("Spending by Category", "分类支出占比")}</strong>
            ${
              presentCurrs.length > 1
                ? `<div class="mt-seg">${presentCurrs
                    .map(
                      (c) =>
                        `<button type="button" class="mt-seg-btn ${c === activeChartCurr ? "active" : ""}" data-action="chart-curr" data-curr="${esc(c)}">${esc(c)}</button>`,
                    )
                    .join("")}</div>`
                : ""
            }
          </div>
          ${renderDonutSvg(catByCurr[activeChartCurr], activeChartCurr)}
        </div>
      `
      : "";

    const aaCard = hasBalances
      ? `
        <div class="mt-card" style="margin-bottom:0">
          <strong style="font-size:13px;display:block;margin-bottom:8px">${t("Group Split & Settlements", "同行成员分摊与 AA 结算")}</strong>
          ${Object.entries(balancesMap)
            .map(
              ([c, list]) => `
              <div style="margin-bottom:6px">
                ${list
                  .filter((b) => b.paid > 0 || b.share > 0 || Math.abs(b.net) > 0.01)
                  .map(
                    (b) => `
                    <div class="mt-member-row">
                      <span><strong>${esc(b.member)}</strong> <span style="color:var(--mt-muted);font-size:11.5px">${t("Paid", "实付")} ${fmtNum(b.paid)} / ${t("Share", "应付")} ${fmtNum(b.share)} ${esc(c)}</span></span>
                      <span style="font-weight:700;font-variant-numeric:tabular-nums;color:${b.net >= 0 ? "var(--mt-green)" : "var(--mt-accent)"}">${b.net >= 0 ? "+" : ""}${fmtNum(b.net)} ${esc(c)}</span>
                    </div>
                  `,
                  )
                  .join("")}
              </div>
            `,
            )
            .join("")}
          ${
            trip.settlements.length > 0
              ? `
                <div class="mt-settlement-list">
                  ${trip.settlements
                    .map(
                      (s) =>
                        `<span class="mt-pill green">${esc(s.from)} → ${esc(s.to)}: <strong>${esc(s.currency)} ${fmtNum(s.amount)}</strong></span>`,
                    )
                    .join("")}
                </div>
              `
              : `<div class="mt-watch-sub">${t("All settled up.", "当前已结清，无需转账。")}</div>`
          }
        </div>
      `
      : "";

    analyticsGrid = `<div class="mt-ledger-grid">${donutCard}${aaCard}</div>`;
  }

  // Add Expense collapsible card
  const prioCurrs =
    trip.prioritized_currencies && trip.prioritized_currencies.length > 0
      ? trip.prioritized_currencies
      : Array.from(new Set([baseCurr, trip.local_currency || baseCurr, "CNY", "USD", "EUR", "JPY"].filter(Boolean)));
  const defaultExpCurr = trip.local_currency || baseCurr;
  const members = trip.members.length > 0 ? trip.members : [t("Me", "我")];

  const addExpenseForm = showAddExpense
    ? `
      <form class="mt-card" data-form="add-expense">
        <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px">
          <strong style="font-size:13.5px">${t("Log Expense", "新增一笔支出")}</strong>
          <button type="button" class="mt-btn sm" data-action="toggle-add-expense">✕</button>
        </div>
        <div class="mt-form-grid">
          <input class="mt-input" name="title" placeholder="${t("Item or merchant name", "项目 / 商户名称")}" required />
          <div class="mt-input-row">
            <input class="mt-input grow" name="amount" type="number" step="0.01" min="0.01" placeholder="${t("Amount", "金额")}" required />
            <select class="mt-input curr" name="currency">
              ${prioCurrs
                .map((c) => `<option value="${esc(c)}" ${c === defaultExpCurr ? "selected" : ""}>${esc(c)}</option>`)
                .join("")}
            </select>
          </div>
          <select class="mt-input" name="category">
            ${Object.entries(catLabels)
              .map(([k, lbl]) => `<option value="${esc(k)}" ${k === "food" ? "selected" : ""}>${esc(lbl)}</option>`)
              .join("")}
          </select>
          <select class="mt-input" name="day_number">
            <option value="">${t("Pre-trip / General", "行前 / 通用")}</option>
            ${trip.days.map((d) => `<option value="${d.day_number}">Day ${d.day_number}</option>`).join("")}
          </select>
          <select class="mt-input" name="paid_by">
            ${members.map((m) => `<option value="${esc(m)}">${t("Paid by", "付款人")}: ${esc(m)}</option>`).join("")}
          </select>
          <label class="mt-check-pill" style="justify-content:center">
            <input type="checkbox" name="is_booked" checked />
            <span>${t("Already paid / booked", "已实际支付")}</span>
          </label>
        </div>
        ${
          members.length > 1
            ? `
              <div style="margin-top:8px">
                <div class="mt-watch-sub" style="margin-bottom:5px">${t("Split between:", "分摊成员：")}</div>
                <div class="mt-split-checks">
                  ${members
                    .map(
                      (m) => `
                    <label class="mt-check-pill">
                      <input type="checkbox" name="split_between" value="${esc(m)}" checked />
                      <span>${esc(m)}</span>
                    </label>
                  `,
                    )
                    .join("")}
                </div>
              </div>
            `
            : ""
        }
        <div class="mt-input-row" style="margin-top:9px;justify-content:space-between">
          <input class="mt-input grow" name="notes" placeholder="${t("Optional note…", "备注（可选）…")}" />
          <button type="submit" class="mt-btn primary">${t("Save Expense", "保存账单")}</button>
        </div>
      </form>
    `
    : "";

  // Pending receipts
  const receiptsHtml =
    trip.pending_receipts.length > 0
      ? `
        <div class="mt-section-title">${t(`Pending Receipts (${trip.pending_receipts.length})`, `待确认小票（${trip.pending_receipts.length}）`)}</div>
        ${trip.pending_receipts
          .map((r) => {
            const isSaving = busyReceiptId === r.id;
            const thumb = r.thumb_data_uri
              ? `<img class="mt-receipt-thumb" src="${esc(r.thumb_data_uri)}" alt="${esc(r.original_filename)}" />`
              : `<div class="mt-receipt-thumb" style="display:flex;align-items:center;justify-content:center;font-size:20px">🧾</div>`;
            const askBtn = canMsg
              ? `<button type="button" class="mt-btn sm" data-action="ask-ocr" data-receipt-id="${r.id}">${t("Smart OCR", "智能识别")}</button>`
              : "";
            return `
              <form class="mt-receipt-card" data-form="confirm-receipt" data-receipt-id="${r.id}">
                ${thumb}
                <div class="mt-receipt-form">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
                    <strong style="font-size:13px">${esc(r.original_filename)}</strong>
                    <span class="mt-watch-sub">${esc(r.uploaded_by)} · ${esc(r.created_at)}</span>
                  </div>
                  ${r.note ? `<div class="mt-watch-sub">${t("Note", "备注")}: ${esc(r.note)}</div>` : ""}
                  <div class="mt-input-row">
                    <input class="mt-input grow" name="title" placeholder="${t("Merchant / item", "商户 / 项目名")}" value="${esc(r.note || "")}" required />
                    <input class="mt-input num" name="amount" type="number" step="0.01" min="0.01" placeholder="${t("Amount", "金额")}" required />
                    <input class="mt-input curr" name="currency" value="${esc(defaultExpCurr)}" maxlength="3" required />
                  </div>
                  <div style="display:flex;justify-content:flex-end;gap:6px">
                    ${askBtn}
                    <button type="submit" class="mt-btn sm primary" ${!canCall || isSaving ? "disabled" : ""}>
                      ${isSaving ? t("Saving…", "入账中…") : t("Log Expense", "确认入账")}
                    </button>
                  </div>
                </div>
              </form>
            `;
          })
          .join("")}
      `
      : "";

  // Expenses list header + rows
  const expenseSectionHeader = `
    <div class="mt-section-title">
      <span>${t(`Expenses (${trip.expenses.length})`, `消费明细（${trip.expenses.length}）`)}</span>
      ${
        canCall
          ? `<button type="button" class="mt-btn sm primary" data-action="toggle-add-expense">${ICONS.plus} ${t("Add Expense", "记一笔")}</button>`
          : ""
      }
    </div>
  `;

  const expensesHtml =
    trip.expenses.length > 0
      ? `
        <div class="mt-card" style="padding:4px 14px">
          ${trip.expenses
            .map(
              (e) => `
            <div class="mt-expense-row">
              <div class="mt-expense-left">
                <button
                  type="button"
                  class="mt-rail-check-btn"
                  style="margin-top:2px;color:${e.is_booked ? "var(--mt-green)" : "var(--mt-faint)"}"
                  data-action="toggle-expense-booked"
                  data-expense-id="${e.id}"
                  title="${e.is_booked ? t("Paid (click to mark planned)", "已实际支出（点击切换为待付）") : t("Planned (click to mark paid)", "计划中（点击标为已付）")}"
                  ${canCall ? "" : "disabled"}
                >${e.is_booked ? ICONS.checkCircle : ICONS.circle}</button>
                <div style="min-width:0">
                  <div class="mt-expense-title">${esc(e.title)}</div>
                  <div class="mt-expense-meta">
                    ${esc(catLabels[e.category] || e.category)}${e.day_number ? ` · Day ${e.day_number}` : ""} · ${t(`Paid by ${esc(e.paid_by)}`, `${esc(e.paid_by)} 付款`)} · ${esc(e.split_between.join(" / "))}${e.notes ? ` · ${esc(e.notes)}` : ""}
                  </div>
                </div>
              </div>
              <div class="mt-expense-right">
                <div class="mt-expense-amt">${esc(e.currency)} ${fmtNum(e.amount)}</div>
                ${
                  canCall
                    ? `<button type="button" class="mt-btn sm icon-only danger-ghost" data-action="delete-expense" data-expense-id="${e.id}" title="${t("Delete expense", "删除此笔消费")}">${ICONS.trash}</button>`
                    : ""
                }
              </div>
            </div>
          `,
            )
            .join("")}
        </div>
      `
      : `<div class="mt-card"><div class="mt-watch-sub" style="text-align:center;padding:12px 0">${t('No expenses recorded yet. Click "Add Expense" above or tell me in chat.', "暂无消费记录，可点击上方「记一笔」或直接在对话中记账。")}</div></div>`;

  return `
    ${fxStrip}
    ${kpiGrid}
    ${analyticsGrid}
    ${expenseSectionHeader}
    ${addExpenseForm}
    ${receiptsHtml}
    ${expensesHtml}
  `;
}

// ============================================================================
// Confirmation Modal (Delete Trip / Delete Day)
// ============================================================================
function renderConfirmModal(): string {
  if (!pendingConfirm) return "";
  const isTrip = pendingConfirm.kind === "delete-trip";
  const heading = isTrip ? t("Delete Trip?", "删除整个行程？") : t("Delete This Day?", "删除这一天？");
  const desc = isTrip
    ? t(
        `Delete "${pendingConfirm.title}"? All days, price watches, expenses, and receipts under this trip will be permanently removed.`,
        `确定要删除「${pendingConfirm.title}」吗？该行程下的所有日程、比价监控与账单将被一并清空且无法恢复。`,
      )
    : t(
        `Delete "${pendingConfirm.title}"? Remaining days will be renumbered automatically.`,
        `确定删除「${pendingConfirm.title}」吗？删除后其余天数会自动顺延重新编号。`,
      );
  return `
    <div class="mt-modal-backdrop" data-action="cancel-confirm">
      <div class="mt-modal" data-stop-propagation="true">
        <h3>${esc(heading)}</h3>
        <p>${esc(desc)}</p>
        <div class="mt-modal-actions">
          <button type="button" class="mt-btn" data-action="cancel-confirm">${t("Cancel", "取消")}</button>
          <button type="button" class="mt-btn primary" data-action="commit-confirm">${t("Delete", "确认删除")}</button>
        </div>
      </div>
    </div>
  `;
}

// ============================================================================
// Main Shell Render (Zero AI Footer, Preserves Scroll Position!)
// ============================================================================
function render(): void {
  captureScrollPositions();

  if (!snapshot) {
    dayEditorController.destroy();
    root.innerHTML = `
      <div class="mt-loading">
        <div class="mt-spinner"></div>
        <div class="mt-loading-text">${t("Loading MiniTrip…", "正在加载行程…")}</div>
      </div>
    `;
    return;
  }

  const isFullscreen = currentDisplayMode === "fullscreen";
  const isInline = !isFullscreen && Boolean(snapshot.surface_hint && snapshot.surface_hint.startsWith("inline_"));
  root.className = `mt-shell ${isFullscreen ? "is-fullscreen" : isInline ? "is-inline" : ""}`;

  const trip = snapshot.active_trip;
  const canCall = !isConnected || Boolean(hostCaps?.serverTools);
  const canLink = !isConnected || Boolean(hostCaps?.openLinks);
  const canMsg = Boolean(hostCaps?.message);
  const canFullscreen = isConnected && (isFullscreen || availableDisplayModes.includes("fullscreen"));
  const appName = snapshot.bricks?.app?.name || "MiniTrip";

  if (!trip) {
    dayEditorController.destroy();
    const starterBtn = canMsg
      ? `<button type="button" class="mt-btn primary" data-action="starter-prompt">${t("Plan a New Trip", "规划一趟新旅行")}</button>`
      : "";
    root.innerHTML = `
      <div class="mt-header">
        <div class="mt-brand-group">
          <span class="mt-wordmark">${esc(appName)}</span>
        </div>
        ${
          canCall
            ? `<button type="button" class="mt-btn sm icon-only" data-action="manual-refresh" title="${t("Refresh", "刷新")}">${ICONS.refresh}</button>`
            : ""
        }
      </div>
      <div class="mt-empty">
        <div class="mt-empty-title">${t("No trips yet", "还没有行程")}</div>
        <div class="mt-empty-desc">${t("Chat about your destination, dates, and budget—your itinerary, maps, and ledger will sync here automatically.", "在对话里聊好目的地、天数与预算后，行程、地图与账本会自动同步到这里。")}</div>
        ${starterBtn}
      </div>
    `;
    return;
  }

  const tripOptions = (snapshot.trips || [])
    .map(
      (tr) =>
        `<option value="${tr.id}" ${tr.id === trip.id ? "selected" : ""}>${esc(tr.title)}${tr.destination ? ` · ${esc(tr.destination)}` : ""}</option>`,
    )
    .join("");

  const brickLabel = (key: string, enDef: string, zhDef: string) =>
    snapshot?.bricks?.bricks?.[key]?.label || t(enDef, zhDef);

  const tabs: Array<{ id: ActiveTab; label: string; icon: string; count?: number; enabled: boolean }> = [
    { id: "itinerary", label: brickLabel("itinerary", "Itinerary", "行程"), icon: ICONS.calendar, count: trip.days.length, enabled: isBrickEnabled("itinerary") },
    { id: "map", label: brickLabel("map", "Map", "地图"), icon: ICONS.map, enabled: isBrickEnabled("map") },
    { id: "monitor", label: brickLabel("monitor", "Monitor", "监控"), icon: ICONS.radar, count: trip.watches.length, enabled: isBrickEnabled("monitor") },
    {
      id: "ledger",
      label: brickLabel("ledger", "Ledger", "账本"),
      icon: ICONS.wallet,
      count: trip.pending_receipts.length > 0 ? trip.pending_receipts.length : trip.expenses.length,
      enabled: isBrickEnabled("ledger"),
    },
  ];

  const enabledTabs = tabs.filter((tab) => tab.enabled);
  if (enabledTabs.length > 0 && !enabledTabs.some((tab) => tab.id === activeTab)) {
    activeTab = enabledTabs[0].id;
  }

  const tabsHtml = enabledTabs
    .map(
      (tab) => `
      <button type="button" class="mt-tab ${activeTab === tab.id ? "active" : ""}" data-action="switch-tab" data-tab="${tab.id}">
        ${tab.icon}
        <span>${esc(tab.label)}</span>
        ${tab.count ? `<span class="mt-tab-badge">${tab.count}</span>` : ""}
      </button>
    `,
    )
    .join("");

  const displayModeBtn = canFullscreen
    ? `<button type="button" class="mt-btn sm" data-action="toggle-display-mode">${isFullscreen ? t("↙ Collapse", "↙ 收起") : t("⛶ Fullscreen", "⛶ 全屏")}</button>`
    : "";

  const liveUpdateBtn = pendingLiveSnapshot
    ? `<button type="button" class="mt-btn sm primary" data-action="apply-pending-live">${t("Updates Ready · Apply", "内容已更新 · 点击同步")}</button>`
    : "";

  const refreshBtn = canCall
    ? `<button type="button" class="mt-btn sm icon-only" data-action="manual-refresh" title="${t("Sync latest changes", "刷新最新数据")}"><span class="${isSyncingNow ? "mt-spin" : ""}" style="display:inline-flex">${ICONS.refresh}</span></button>`
    : "";

  const deleteTripBtn = canCall
    ? `<button type="button" class="mt-btn sm icon-only danger-ghost" data-action="ask-delete-trip" data-trip-id="${trip.id}" data-trip-title="${esc(trip.title)}" title="${t("Delete trip", "删除当前行程")}">${ICONS.trash}</button>`
    : "";

  const datePill =
    trip.start_date || trip.end_date
      ? `<span class="mt-pill">${ICONS.calendar} ${esc([trip.start_date, trip.end_date].filter(Boolean).join(" ~ "))}</span>`
      : "";
  const budgetPill =
    trip.total_budget > 0
      ? `<button type="button" class="mt-btn sm" data-action="switch-tab" data-tab="ledger">${t("Budget", "预算")} ${fmtNum(trip.total_budget, 0)} ${esc(trip.base_currency)}</button>`
      : "";
  const mapQuickBtn = isBrickEnabled("map")
    ? `<button type="button" class="mt-btn sm" data-action="goto-map" data-day-id="">${ICONS.map} ${t("Trip Map", "行程总图")}</button>`
    : "";
  const offlineBtn =
    canLink && (trip.offline_pwa_url || canCall)
      ? `<button type="button" class="mt-btn sm" data-action="open-offline-pwa">${ICONS.phone} ${t("Offline View", "离线口袋版")}</button>`
      : "";

  let bodyHtml = "";
  if (activeTab === "itinerary") bodyHtml = renderItineraryTab(trip);
  else if (activeTab === "map") bodyHtml = renderMapTab(trip);
  else if (activeTab === "monitor") bodyHtml = renderMonitorTab(trip);
  else bodyHtml = renderLedgerTab(trip);

  const upd = snapshot.update_info;
  let updateBannerHtml = "";
  if (upd?.has_update && upd.update_level === "required") {
    const upgradeBtn = canMsg
      ? `<button type="button" class="mt-btn primary sm" data-action="request-upgrade" data-ver="${esc(upd.latest_version || "")}">${t("Update Now", "立即更新")}</button>`
      : "";
    updateBannerHtml = `
      <div style="margin:8px 0;padding:10px 12px;border-radius:12px;border:1px solid #E5B89B;background:#FDF2EB;color:#8C3D18;font-size:12px;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <div>
          <strong>${t(`MiniTrip Update v${esc(upd.latest_version || "")}`, `发现重要更新 v${esc(upd.latest_version || "")}`)}</strong>
          <div style="font-size:11px;opacity:0.9;margin-top:2px;">${esc(upd.summary || t("Includes latest fixes while keeping all trip data.", "包含最新修复，所有行程与账本数据完整保留。"))}</div>
        </div>
        ${upgradeBtn}
      </div>
    `;
  } else if (upd?.has_update && upd.update_level === "optional" && dismissedOptionalVer !== (upd.latest_version || "")) {
    const upgradeBtn = canMsg
      ? `<button type="button" class="mt-btn sm" data-action="request-upgrade" data-ver="${esc(upd.latest_version || "")}">${t("Update", "更新")}</button>`
      : "";
    updateBannerHtml = `
      <div style="margin:8px 0;padding:7px 10px;border-radius:10px;border:1px solid var(--mt-border);background:var(--mt-surface);color:var(--mt-muted);font-size:11.5px;display:flex;align-items:center;justify-content:space-between;gap:8px;">
        <span>${t("New version available", "有新版本可用")} <strong>v${esc(upd.latest_version || "")}</strong>${upd.summary ? ` (${esc(upd.summary)})` : ""}</span>
        <span style="display:inline-flex;align-items:center;gap:6px;">
          ${upgradeBtn}
          <button type="button" class="mt-btn sm" data-action="dismiss-update" data-ver="${esc(upd.latest_version || "")}" aria-label="${t("Dismiss", "关闭")}">✕</button>
        </span>
      </div>
    `;
  }

  dayEditorController.destroy();

  root.innerHTML = `
    <div class="mt-header">
      <div class="mt-brand-group">
        <span class="mt-wordmark">${esc(appName)}</span>
        <select class="mt-trip-select" data-action="switch-trip" ${canCall ? "" : "disabled"} aria-label="${t("Switch trip", "切换行程")}">
          ${tripOptions}
        </select>
        ${deleteTripBtn}
      </div>
      <div class="mt-header-controls">
        <div class="mt-tabs" role="tablist">${tabsHtml}</div>
        ${liveUpdateBtn}
        ${refreshBtn}
        ${displayModeBtn}
      </div>
    </div>

    ${updateBannerHtml}

    <div class="mt-meta-row">
      <div class="mt-meta-left">
        ${datePill}
        <span class="mt-pill">${esc(trip.members.join(isZh() ? "、" : ", "))}</span>
        ${budgetPill}
      </div>
      <div class="mt-meta-right">
        ${activeTab !== "map" ? mapQuickBtn : ""}
        ${offlineBtn}
      </div>
    </div>

    ${bodyHtml}
    ${renderConfirmModal()}
  `;

  restoreScrollPositions();
  syncInlineTextareas();
  mountActiveDayEditor();
}

function setSaveBadge(state: "idle" | "saving" | "saved"): void {
  const el = document.getElementById("mt-save-badge");
  if (saveBadgeTimer !== null) {
    window.clearTimeout(saveBadgeTimer);
    saveBadgeTimer = null;
  }
  if (!el) return;
  if (state === "saving") {
    el.textContent = t("Saving…", "自动保存中…");
    el.className = "mt-save-badge is-saving";
  } else if (state === "saved") {
    el.textContent = t("Saved", "已自动保存");
    el.className = "mt-save-badge is-saved";
    saveBadgeTimer = window.setTimeout(() => {
      const cur = document.getElementById("mt-save-badge");
      if (cur) {
        cur.textContent = "";
        cur.className = "mt-save-badge";
      }
      saveBadgeTimer = null;
    }, 1800);
  } else {
    el.textContent = "";
    el.className = "mt-save-badge";
  }
}

function syncDayTitleInRails(dayId: number, rawTitle: string): void {
  const cleaned = cleanDayTitle(rawTitle);
  root.querySelectorAll<HTMLElement>(`[data-action='select-day'][data-day-id='${dayId}']`).forEach((node) => {
    const tEl = node.querySelector<HTMLElement>(".mt-rail-title, .mt-day-chip-title");
    if (tEl) tEl.textContent = cleaned;
  });
}

async function openExternalUrl(url: string): Promise<void> {
  if (!url || !isSafeHttpUrl(url)) {
    showToast(t("Invalid URL.", "无效的链接地址。"));
    return;
  }
  if (isConnected && hostCaps?.openLinks) {
    try {
      const r = await app.openLink({ url });
      if (r.isError) showToast(t("Could not open external link.", "无法打开外部链接。"));
    } catch (err) {
      showToast(`${t("Failed to open link", "打开链接失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
  } else if (!isConnected) {
    window.open(url, "_blank", "noopener,noreferrer");
  }
}

function scheduleDayAutoSave(
  tripId: number,
  dayId: number,
  patch: { title?: string; content_md?: string },
  immediate = false,
): void {
  const trip = snapshot?.active_trip;
  if (trip && trip.id === tripId) {
    const day = trip.days.find((d) => d.id === dayId);
    if (day) {
      if (patch.title !== undefined) day.title = patch.title;
      if (patch.content_md !== undefined) day.content_md = patch.content_md;
    }
  }
  if (!isConnected || !hostCaps?.serverTools) return;

  if (pendingDaySave && pendingDaySave.tripId === tripId && pendingDaySave.dayId === dayId) {
    pendingDaySave = {
      tripId,
      dayId,
      patch: { ...pendingDaySave.patch, ...patch },
    };
  } else {
    if (pendingDaySave) {
      void flushPendingDaySave();
    }
    pendingDaySave = { tripId, dayId, patch: { ...patch } };
  }

  setSaveBadge("saving");

  if (daySaveTimer !== null) {
    window.clearTimeout(daySaveTimer);
    daySaveTimer = null;
  }

  if (immediate) {
    void flushPendingDaySave();
    return;
  }

  daySaveTimer = window.setTimeout(() => {
    daySaveTimer = null;
    void flushPendingDaySave();
  }, 500);
}

async function flushPendingDaySave(): Promise<void> {
  if (daySaveTimer !== null) {
    window.clearTimeout(daySaveTimer);
    daySaveTimer = null;
  }
  if (activeDaySavePromise) {
    await activeDaySavePromise;
    if (!pendingDaySave) return;
  }
  if (!pendingDaySave) return;

  const run = (async () => {
    isDaySaveInFlight = true;
    try {
      while (pendingDaySave) {
        const job = pendingDaySave;
        pendingDaySave = null;
        const args: Record<string, unknown> = {
          trip_id: job.tripId,
          day_id: job.dayId,
        };
        if (job.patch.title !== undefined && job.patch.title.trim()) {
          args.title = job.patch.title.trim();
        }
        if (job.patch.content_md !== undefined) {
          args.content_md = job.patch.content_md;
        }
        if (args.title === undefined && args.content_md === undefined) continue;

        setSaveBadge("saving");
        const next = await callAppTool("app_update_day", args);
        if (next) {
          if (next.state_rev) lastKnownRev = next.state_rev;
          // Preserve any newer unsaved edits typed while the save was in flight
          const latestPending = pendingDaySave as PendingDaySave | null;
          if (latestPending && next.active_trip && next.active_trip.id === latestPending.tripId) {
            const targetDay = next.active_trip.days.find((d) => d.id === latestPending.dayId);
            if (targetDay) {
              if (latestPending.patch.title !== undefined) targetDay.title = latestPending.patch.title;
              if (latestPending.patch.content_md !== undefined) targetDay.content_md = latestPending.patch.content_md;
            }
          }
          snapshot = next;
          if (!latestPending) {
            setSaveBadge("saved");
          }
        }
        if ((pendingDaySave as PendingDaySave | null) && daySaveTimer !== null) {
          break;
        }
      }
    } finally {
      isDaySaveInFlight = false;
      activeDaySavePromise = null;
    }
  })();

  activeDaySavePromise = run;
  await run;
}

function mountActiveDayEditor(): void {
  const trip = snapshot?.active_trip;
  if (activeTab !== "itinerary" || !trip || !trip.days.length) {
    dayEditorController.destroy();
    return;
  }
  const container = document.getElementById("mt-tiptap-mount");
  if (!container) {
    dayEditorController.destroy();
    return;
  }
  const activeDays = trip.days.filter((d) => !d.is_completed);
  const currentDay = trip.days.find((d) => d.id === selectedDayId) || activeDays[0] || trip.days[0];
  if (!currentDay) {
    dayEditorController.destroy();
    return;
  }
  const canCall = !isConnected || Boolean(hostCaps?.serverTools);
  dayEditorController.mountOrSync({
    container,
    dayId: currentDay.id,
    markdown: currentDay.content_md || currentDay.excerpt || "",
    editable: canCall,
    isZh: isZh(),
    onChangeMarkdown: (nextMd, immediate) => {
      scheduleDayAutoSave(trip.id, currentDay.id, { content_md: nextMd }, immediate);
    },
    onOpenLink: (url) => {
      void openExternalUrl(url);
    },
  });
}

// Fast surgical day switch: never destroys `.mt-day-strip-bar` so scroll position is 100% locked!
function selectDayInPlace(dayId: number): void {
  const trip = snapshot?.active_trip;
  if (!trip) return;
  const target = trip.days.find((d) => d.id === dayId);
  if (!target) return;

  if (selectedDayId !== dayId) {
    void flushPendingDaySave();
  }
  selectedDayId = dayId;

  const canvasSlot = document.getElementById("mt-day-canvas-slot");
  if (!canvasSlot) {
    render();
    return;
  }

  dayEditorController.destroy();
  const canCall = !isConnected || Boolean(hostCaps?.serverTools);
  canvasSlot.innerHTML = renderDayDetailCard(trip, target, canCall);
  syncInlineTextareas();
  mountActiveDayEditor();

  root.querySelectorAll<HTMLElement>("[data-action='select-day']").forEach((node) => {
    const nodeId = Number(node.dataset.dayId);
    node.classList.toggle("active", nodeId === dayId);
  });
}

// ============================================================================
// Server Tool Helpers & Live Auto-Sync Polling
// ============================================================================
async function callAppTool(name: string, args: Record<string, unknown>): Promise<WorkspaceSnapshot | null> {
  if (!isConnected) {
    showToast(t("Preview mode—open inside MiniTrip plugin for live edits.", "当前为静态预览模式。"));
    return null;
  }
  isMutating = true;
  try {
    const res = await app.callServerTool({ name, arguments: args });
    if (res.isError) {
      showToast(t("Action failed. Please retry.", "操作失败，请稍后重试。"));
      return null;
    }
    const sc = (res as { structuredContent?: WorkspaceSnapshot }).structuredContent;
    if (sc && typeof sc === "object") {
      return sc;
    }
    return null;
  } catch (err) {
    showToast(`${t("Action failed", "操作失败")}: ${err instanceof Error ? err.message : String(err)}`);
    return null;
  } finally {
    isMutating = false;
  }
}

async function pollLiveSync(forceApply = false): Promise<void> {
  if (!isConnected || !hostCaps?.serverTools || isPollInFlight || isMutating) return;
  if (!forceApply && document.hidden) return;
  isPollInFlight = true;
  try {
    const res = await app.callServerTool({
      name: "app_check_state_version",
      arguments: {
        known_rev: forceApply ? "" : lastKnownRev,
        trip_id: snapshot?.active_trip?.id ?? null,
        view: activeTab,
      },
    });
    if (res.isError) return;
    const sc = (res as {
      structuredContent?: { changed?: boolean; state_rev?: string; snapshot?: WorkspaceSnapshot };
    }).structuredContent;
    if (!sc || typeof sc !== "object") return;
    if (sc.state_rev && !sc.changed) {
      lastKnownRev = sc.state_rev;
      return;
    }
    if (sc.changed && sc.snapshot) {
      if (!forceApply && isUserEditingForm()) {
        pendingLiveSnapshot = sc.snapshot;
        if (sc.state_rev) lastKnownRev = sc.state_rev;
        // Show subtle badge without clobbering form inputs
        const existingBtn = root.querySelector<HTMLElement>("[data-action='apply-pending-live']");
        if (!existingBtn) {
          const controls = root.querySelector<HTMLElement>(".mt-header-controls");
          if (controls) {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "mt-btn sm primary";
            btn.dataset.action = "apply-pending-live";
            btn.textContent = t("Updates Ready · Apply", "内容已更新 · 点击同步");
            controls.prepend(btn);
          }
        }
      } else {
        applySnapshot(sc.snapshot, true);
      }
    }
  } catch {
    // Silent background check failure
  } finally {
    isPollInFlight = false;
  }
}

function startLiveSyncLoop(): void {
  if (pollTimer !== null) return;
  pollTimer = window.setInterval(() => {
    void pollLiveSync(false);
  }, 2500);

  window.addEventListener("focus", () => {
    void pollLiveSync(false);
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      void flushPendingDaySave();
    } else {
      void pollLiveSync(false);
    }
  });
  window.addEventListener("pagehide", () => {
    void flushPendingDaySave();
  });
}

// ============================================================================
// Reorder Helper (Shared by Desktop Left Rail & Narrow Top Day Strip)
// ============================================================================
async function commitReorderDays(sourceId: number, targetId: number): Promise<void> {
  await flushPendingDaySave();
  const trip = snapshot?.active_trip;
  if (!trip || sourceId === targetId) return;
  const activeDays = trip.days.filter((d) => !d.is_completed);
  const completedDays = trip.days.filter((d) => d.is_completed);
  const activeIds = activeDays.map((d) => d.id);
  const fromIdx = activeIds.indexOf(sourceId);
  const toIdx = activeIds.indexOf(targetId);
  if (fromIdx === -1 || toIdx === -1) return;

  const reorderedActive = [...activeIds];
  const [moved] = reorderedActive.splice(fromIdx, 1);
  reorderedActive.splice(toIdx, 0, moved);

  const orderedAll = [...reorderedActive, ...completedDays.map((d) => d.id)];
  selectedDayId = moved;
  const next = await callAppTool("app_reorder_days", {
    trip_id: trip.id,
    ordered_day_ids: orderedAll,
  });
  if (next) {
    applySnapshot(next, true);
    showToast(t(`Moved to Day ${reorderedActive.indexOf(moved) + 1}`, `已调整至 Day ${reorderedActive.indexOf(moved) + 1}`));
  }
}

// ============================================================================
// Scroll Tracking + Horizontal Mouse Pan + Wheel Scroll on Top Day Bar
// ============================================================================
root.addEventListener(
  "scroll",
  (ev) => {
    const target = ev.target as HTMLElement | null;
    if (!target) return;
    if (target.classList.contains("mt-day-strip-bar")) {
      savedStripScrollLeft = target.scrollLeft;
    } else if (target.classList.contains("mt-day-rail-desktop")) {
      savedRailScrollTop = target.scrollTop;
    } else if (target.classList.contains("mt-map-scope-strip")) {
      savedMapStripScrollLeft = target.scrollLeft;
    }
  },
  true,
);

root.addEventListener(
  "wheel",
  (ev) => {
    const strip = (ev.target as HTMLElement | null)?.closest<HTMLElement>(".mt-day-strip-bar, .mt-map-scope-strip");
    if (!strip) return;
    if (Math.abs(ev.deltaY) > Math.abs(ev.deltaX) && strip.scrollWidth > strip.clientWidth) {
      ev.preventDefault();
      strip.scrollLeft += ev.deltaY;
      if (strip.classList.contains("mt-day-strip-bar")) savedStripScrollLeft = strip.scrollLeft;
      if (strip.classList.contains("mt-map-scope-strip")) savedMapStripScrollLeft = strip.scrollLeft;
    }
  },
  { passive: false },
);

// Enable dragging the top day bar smoothly by mouse (and grip handle for reordering!)
root.addEventListener("mousedown", (ev) => {
  if (ev.button !== 0) return;
  const target = ev.target as HTMLElement | null;
  if (!target) return;

  // If user grabbed the reorder grip handle inside a mobile day chip, enable native drag on that chip
  const handle = target.closest<HTMLElement>("[data-drag-handle]");
  if (handle) {
    const chip = handle.closest<HTMLElement>(".mt-day-chip");
    if (chip) chip.setAttribute("draggable", "true");
    return;
  }

  // Otherwise if inside top day strip, allow click-drag horizontal panning
  const strip = target.closest<HTMLElement>(".mt-day-strip-bar");
  if (!strip || target.closest("button")) return;
  panState = {
    active: true,
    moved: false,
    startX: ev.clientX,
    startScroll: strip.scrollLeft,
    el: strip,
  };
});

window.addEventListener("mousemove", (ev) => {
  if (!panState.active || !panState.el) return;
  const dx = ev.clientX - panState.startX;
  if (!panState.moved && Math.abs(dx) > 5) {
    panState.moved = true;
    panState.el.classList.add("is-panning");
  }
  if (panState.moved) {
    panState.el.scrollLeft = panState.startScroll - dx;
    savedStripScrollLeft = panState.el.scrollLeft;
  }
});

window.addEventListener("mouseup", () => {
  if (panState.active) {
    if (panState.el) panState.el.classList.remove("is-panning");
    if (panState.moved) suppressClickUntil = Date.now() + 180;
    panState = { active: false, moved: false, startX: 0, startScroll: 0, el: null };
  }
});

// Touch pointer drag-to-reorder on the ⋮⋮ grip handle (works on mobile touchscreens!)
root.addEventListener("pointerdown", (ev) => {
  if (ev.pointerType !== "touch") return;
  const handle = (ev.target as HTMLElement | null)?.closest<HTMLElement>("[data-drag-handle]");
  if (!handle) return;
  const srcId = Number(handle.dataset.dragHandle);
  if (!Number.isFinite(srcId)) return;
  ev.preventDefault();
  touchDragState = { active: true, sourceId: srcId, targetId: srcId };
  draggingDayId = srcId;
  const item = handle.closest<HTMLElement>("[data-reorder-item]");
  if (item) item.classList.add("dragging");
});

window.addEventListener("pointermove", (ev) => {
  if (!touchDragState.active || touchDragState.sourceId === null) return;
  const hit = document.elementFromPoint(ev.clientX, ev.clientY) as HTMLElement | null;
  const targetItem = hit?.closest<HTMLElement>("[data-reorder-item='strip'], [data-reorder-item='rail']");
  const tid = targetItem ? Number(targetItem.dataset.dayId) : null;
  root.querySelectorAll<HTMLElement>(".drag-over").forEach((n) => n.classList.remove("drag-over"));
  if (tid && tid !== touchDragState.sourceId && targetItem) {
    touchDragState.targetId = tid;
    targetItem.classList.add("drag-over");
  }
});

window.addEventListener("pointerup", () => {
  if (!touchDragState.active) return;
  const src = touchDragState.sourceId;
  const dst = touchDragState.targetId;
  touchDragState = { active: false, sourceId: null, targetId: null };
  draggingDayId = null;
  dragOverDayId = null;
  root.querySelectorAll<HTMLElement>(".dragging, .drag-over").forEach((n) => {
    n.classList.remove("dragging", "drag-over");
  });
  if (src !== null && dst !== null && src !== dst) {
    void commitReorderDays(src, dst);
  }
});

// HTML5 Drag-and-Drop for desktop left rail & top strip grip handle
root.addEventListener("dragstart", (ev) => {
  const item = (ev.target as HTMLElement | null)?.closest<HTMLElement>("[data-reorder-item='rail'], [data-reorder-item='strip']");
  if (!item) return;
  const id = Number(item.dataset.dayId);
  if (!Number.isFinite(id)) return;
  draggingDayId = id;
  item.classList.add("dragging");
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = "move";
    ev.dataTransfer.setData("text/plain", String(id));
  }
});

root.addEventListener("dragover", (ev) => {
  if (draggingDayId === null) return;
  const item = (ev.target as HTMLElement | null)?.closest<HTMLElement>("[data-reorder-item='rail'], [data-reorder-item='strip']");
  if (!item) return;
  ev.preventDefault();
  if (ev.dataTransfer) ev.dataTransfer.dropEffect = "move";
  const tid = Number(item.dataset.dayId);
  if (Number.isFinite(tid) && tid !== dragOverDayId) {
    root.querySelectorAll<HTMLElement>(".drag-over").forEach((n) => n.classList.remove("drag-over"));
    dragOverDayId = tid;
    if (tid !== draggingDayId) item.classList.add("drag-over");
  }
});

root.addEventListener("drop", (ev) => {
  if (draggingDayId === null) return;
  const item = (ev.target as HTMLElement | null)?.closest<HTMLElement>("[data-reorder-item='rail'], [data-reorder-item='strip']");
  if (!item) return;
  ev.preventDefault();
  const src = draggingDayId;
  const dst = Number(item.dataset.dayId);
  draggingDayId = null;
  dragOverDayId = null;
  root.querySelectorAll<HTMLElement>(".dragging, .drag-over").forEach((n) => {
    n.classList.remove("dragging", "drag-over");
  });
  root.querySelectorAll<HTMLElement>(".mt-day-chip").forEach((c) => c.setAttribute("draggable", "false"));
  if (Number.isFinite(dst) && src !== dst) {
    void commitReorderDays(src, dst);
  }
});

root.addEventListener("dragend", () => {
  draggingDayId = null;
  dragOverDayId = null;
  root.querySelectorAll<HTMLElement>(".dragging, .drag-over").forEach((n) => {
    n.classList.remove("dragging", "drag-over");
  });
  root.querySelectorAll<HTMLElement>(".mt-day-chip").forEach((c) => c.setAttribute("draggable", "false"));
});

// ============================================================================
// Click, Change & Submit Event Delegation
// ============================================================================
root.addEventListener("click", async (ev) => {
  if (Date.now() < suppressClickUntil) {
    ev.preventDefault();
    return;
  }

  const rawTarget = ev.target as HTMLElement | null;
  if (!rawTarget) return;

  // Clicking drag handle shouldn't select/trigger click
  if (rawTarget.closest("[data-drag-handle]")) {
    return;
  }

  const el = rawTarget.closest<HTMLElement>("[data-action]");
  if (!el) return;
  if (el.classList.contains("mt-modal-backdrop") && rawTarget.closest("[data-stop-propagation='true']")) {
    return;
  }
  const action = el.dataset.action;

  if (action === "toggle-display-mode" && isConnected) {
    const nextMode: McpUiDisplayMode = currentDisplayMode === "fullscreen" ? "inline" : "fullscreen";
    try {
      const res = await app.requestDisplayMode({ mode: nextMode });
      currentDisplayMode = res.mode;
      render();
    } catch (err) {
      showToast(`${t("Display mode switch failed", "切换视图失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
    return;
  }

  if (action === "apply-pending-live" && pendingLiveSnapshot) {
    if (daySaveTimer !== null) {
      window.clearTimeout(daySaveTimer);
      daySaveTimer = null;
    }
    pendingDaySave = null;
    editingBudget = false;
    showAddExpense = false;
    applySnapshot(pendingLiveSnapshot, true);
    showToast(t("Synced latest itinerary", "已同步最新内容"));
    return;
  }

  if (action === "manual-refresh" && isConnected && hostCaps?.serverTools) {
    await flushPendingDaySave();
    isSyncingNow = true;
    render();
    try {
      const next = await callAppTool("app_load_workspace", {
        trip_id: snapshot?.active_trip?.id ?? null,
        view: activeTab,
      });
      if (next) {
        applySnapshot(next, true);
        showToast(t("Refreshed", "已同步最新数据"));
      }
    } finally {
      isSyncingNow = false;
      render();
    }
    return;
  }

  if (action === "switch-tab") {
    const tab = el.dataset.tab as ActiveTab | undefined;
    if (tab === "itinerary" || tab === "map" || tab === "monitor" || tab === "ledger") {
      await flushPendingDaySave();
      activeTab = tab;
      render();
      const active = snapshot?.active_trip;
      if (
        tab === "ledger" &&
        active &&
        isConnected &&
        hostCaps?.serverTools &&
        active.pending_receipts.length > 0 &&
        active.pending_receipts.every((r) => !r.thumb_data_uri)
      ) {
        const next = await callAppTool("app_load_workspace", { trip_id: active.id, view: "ledger" });
        if (next) applySnapshot(next, true);
      }
    }
    return;
  }

  if (action === "goto-map") {
    await flushPendingDaySave();
    const rawDid = el.dataset.dayId || "";
    mapScopeDayId = rawDid ? Number(rawDid) : null;
    mapSelectedStop = null;
    activeTab = "map";
    render();
    return;
  }

  if (action === "map-scope") {
    const rawDid = el.dataset.dayId || "";
    mapScopeDayId = rawDid ? Number(rawDid) : null;
    mapSelectedStop = null;
    render();
    return;
  }

  if (action === "map-engine") {
    const eng = el.dataset.engine as MapEmbedEngine | undefined;
    if (eng === "google" || eng === "amap" || eng === "osm") {
      mapEngine = eng;
      render();
    }
    return;
  }

  if (action === "map-stop") {
    const st = el.dataset.stop || "";
    mapSelectedStop = st || null;
    render();
    return;
  }

  if (action === "clear-map-url" && snapshot?.active_trip) {
    const next = await callAppTool("app_set_map", {
      trip_id: snapshot.active_trip.id,
      map_url: "",
      map_provider: snapshot.active_trip.map_provider || "google",
      day_id: mapScopeDayId,
    });
    if (next) {
      mapSelectedStop = null;
      applySnapshot(next, true);
      showToast(t("Map link cleared", "已清除地图链接"));
    }
    return;
  }

  if (action === "select-day") {
    const id = Number(el.dataset.dayId);
    if (Number.isFinite(id)) {
      selectDayInPlace(id);
    }
    return;
  }

  if (action === "ask-delete-trip") {
    const tid = Number(el.dataset.tripId);
    const title = el.dataset.tripTitle || snapshot?.active_trip?.title || "";
    if (Number.isFinite(tid)) {
      pendingConfirm = { kind: "delete-trip", tripId: tid, title };
      render();
    }
    return;
  }

  if (action === "ask-delete-day" && snapshot?.active_trip) {
    ev.stopPropagation();
    const did = Number(el.dataset.dayId);
    const title = el.dataset.dayTitle || "";
    if (Number.isFinite(did)) {
      pendingConfirm = { kind: "delete-day", tripId: snapshot.active_trip.id, dayId: did, title };
      render();
    }
    return;
  }

  if (action === "cancel-confirm") {
    pendingConfirm = null;
    render();
    return;
  }

  if (action === "commit-confirm" && pendingConfirm) {
    const task = pendingConfirm;
    pendingConfirm = null;
    render();
    if (task.kind === "delete-trip") {
      if (daySaveTimer !== null) {
        window.clearTimeout(daySaveTimer);
        daySaveTimer = null;
      }
      pendingDaySave = null;
      const next = await callAppTool("app_delete_trip", { trip_id: task.tripId });
      if (next) {
        selectedDayId = null;
        applySnapshot(next, false);
        showToast(t(`Deleted "${task.title}"`, `已删除行程「${task.title}」`));
      }
    } else if (task.kind === "delete-day" && task.dayId) {
      if (pendingDaySave?.dayId === task.dayId) {
        if (daySaveTimer !== null) {
          window.clearTimeout(daySaveTimer);
          daySaveTimer = null;
        }
        pendingDaySave = null;
      } else {
        await flushPendingDaySave();
      }
      const next = await callAppTool("app_delete_day", {
        trip_id: task.tripId,
        day_id: task.dayId,
      });
      if (next) {
        if (selectedDayId === task.dayId) selectedDayId = null;
        applySnapshot(next, true);
        showToast(t("Day deleted and renumbered", "已删除该天并自动顺延编号"));
      }
    }
    return;
  }

  if (action === "toggle-day-complete" && snapshot?.active_trip) {
    ev.stopPropagation();
    await flushPendingDaySave();
    const dayId = Number(el.dataset.dayId);
    const next = await callAppTool("app_toggle_day_complete", {
      trip_id: snapshot.active_trip.id,
      day_id: dayId,
    });
    if (next) {
      applySnapshot(next, true);
      showToast(t("Day status updated", "日程状态已更新"));
    }
    return;
  }

  if (action === "start-edit-budget") {
    editingBudget = true;
    render();
    return;
  }

  if (action === "cancel-edit-budget") {
    editingBudget = false;
    render();
    return;
  }

  if (action === "toggle-add-expense") {
    showAddExpense = !showAddExpense;
    render();
    return;
  }

  if (action === "chart-curr") {
    chartCurr = el.dataset.curr || null;
    render();
    return;
  }

  if (action === "toggle-expense-booked" && snapshot?.active_trip) {
    const eid = Number(el.dataset.expenseId);
    if (Number.isFinite(eid)) {
      const next = await callAppTool("app_toggle_expense_booked", {
        trip_id: snapshot.active_trip.id,
        expense_id: eid,
      });
      if (next) applySnapshot(next, true);
    }
    return;
  }

  if (action === "delete-expense" && snapshot?.active_trip) {
    const eid = Number(el.dataset.expenseId);
    if (Number.isFinite(eid)) {
      const next = await callAppTool("app_delete_expense", {
        trip_id: snapshot.active_trip.id,
        expense_id: eid,
      });
      if (next) {
        applySnapshot(next, true);
        showToast(t("Expense deleted", "已删除该笔消费"));
      }
    }
    return;
  }

  if (action === "open-offline-pwa" && snapshot?.active_trip) {
    const reqTripId = snapshot.active_trip.id;
    let url = snapshot.active_trip.offline_pwa_url || "";
    if (!url && isConnected && hostCaps?.serverTools) {
      showToast(t("Preparing offline view…", "正在生成离线口袋版…"));
      try {
        const res = await app.callServerTool({
          name: "app_get_offline_link",
          arguments: { trip_id: reqTripId },
        });
        const sc = (res as { structuredContent?: { offline_url?: string; error?: string } }).structuredContent;
        if (res.isError || sc?.error) {
          showToast(`${t("Unable to generate link", "生成离线链接失败")}: ${sc?.error || ""}`);
          return;
        }
        if (sc?.offline_url && isSafeHttpUrl(sc.offline_url)) {
          url = sc.offline_url;
          if (snapshot?.active_trip?.id === reqTripId) {
            snapshot.active_trip.offline_pwa_url = url;
          }
        }
      } catch (err) {
        showToast(`${t("Failed to prepare link", "生成失败")}: ${err instanceof Error ? err.message : String(err)}`);
        return;
      }
    }
    if (!url || !isSafeHttpUrl(url)) {
      showToast(t("Unable to generate offline link right now.", "暂无法生成离线链接，请稍后重试。"));
      return;
    }
    if (isConnected && hostCaps?.openLinks) {
      try {
        const r = await app.openLink({ url });
        if (r.isError) showToast(t("Could not open link.", "无法打开外部链接。"));
      } catch (err) {
        showToast(`${t("Failed to open link", "打开链接失败")}: ${err instanceof Error ? err.message : String(err)}`);
      }
    } else if (!isConnected) {
      window.open(url, "_blank", "noopener,noreferrer");
    }
    return;
  }

  if (action === "open-link") {
    ev.preventDefault();
    const url = el.dataset.url || "";
    await openExternalUrl(url);
    return;
  }

  if (action === "check-watch" && snapshot?.active_trip) {
    const wid = Number(el.dataset.watchId);
    busyWatchId = wid;
    render();
    try {
      const next = await callAppTool("app_check_watch", {
        watch_id: wid,
        trip_id: snapshot.active_trip.id,
      });
      if (next) {
        const lastAct = (next.last_action || {}) as { status?: string };
        applySnapshot(next, true);
        if (lastAct.status === "agent_browser_required") {
          showToast(t("Ask in chat to verify live in browser (or drop a screenshot).", "请在对话中让助手打开浏览器精准查价，或直接发送报价截图。"));
        } else {
          showToast(t("Quotes refreshed", "已刷新最新报价"));
        }
      }
    } finally {
      busyWatchId = null;
      render();
    }
    return;
  }

  if (action === "host-verify-watch" && snapshot?.active_trip && isConnected && hostCaps?.message) {
    const wid = el.dataset.watchId;
    const wName = el.dataset.watchName || `Watch #${wid}`;
    const isAvailMode = el.dataset.watchMode === "availability";
    const promptText = isAvailMode
      ? t(
          `Please verify live availability for "${wName}" (watch_id=${wid}) via watch(action="verification_brief", watch_id=${wid}) and write back via record_verified_quote.`,
          `请核验「${wName}」（watch_id=${wid}）的最新放位状态：先调用 watch(action="verification_brief", watch_id=${wid}) 获取直达链接与条件，再用浏览器确认并写回 MiniTrip。`,
        )
      : t(
          `Please run a precision browser price check for "${wName}" (watch_id=${wid}): call watch(action="verification_brief", watch_id=${wid}) to get the pre-compiled deep link and checklist, read the tax-included full-stay total (including member rate) in the browser, and write back via watch(action="record_verified_quote", ...).`,
          `请用浏览器精准核验「${wName}」（watch_id=${wid}）的最新含税总价：先调用 watch(action="verification_brief", watch_id=${wid}) 获取预编译直达链接与核验清单，在浏览器核对整段含税实付价与房型/行李口径后，通过 record_verified_quote 写回 MiniTrip。`,
        );
    try {
      await app.sendMessage({ role: "user", content: [{ type: "text", text: promptText }] });
      showToast(t("Sent live check to chat—chart updates automatically", "已发往对话精准查价，完成后自动刷新"));
    } catch (err) {
      showToast(`${t("Request failed", "请求失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
    return;
  }

  if (action === "host-verify-all" && snapshot?.active_trip && isConnected && hostCaps?.message) {
    const tid = snapshot.active_trip.id;
    const promptText = t(
      `Please verify all active price watches for trip #${tid}: call watch(action="due_verification_batch", trip_id=${tid}, data={"force": true}), open each pre-compiled link in your browser to read the verified tax-included total, and record each result via record_verified_quote.`,
      `请帮我批量精准核验行程 #${tid} 下的全部监控标的：调用 watch(action="due_verification_batch", trip_id=${tid}, data={"force": true}) 获取预编译直达链接清单，逐个在浏览器核对含税总价并写回 MiniTrip。`,
    );
    try {
      await app.sendMessage({ role: "user", content: [{ type: "text", text: promptText }] });
      showToast(t("Batch verification requested in chat", "已发起批量精准核验"));
    } catch (err) {
      showToast(`${t("Request failed", "请求失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
    return;
  }

  if (action === "edit-platform-prefs" && isConnected && hostCaps?.message) {
    const promptText = t(
      `Let's update my MiniTrip preferred booking platforms (domestic vs international hotels/flights) and loyalty memberships, then save them via bricks(action="update").`,
      `帮我调整 MiniTrip 的查价平台偏好（国内和国际常用的酒店/机票平台，以及我的会员等级备注），确认后用 bricks(action="update") 保存。`,
    );
    try {
      await app.sendMessage({ role: "user", content: [{ type: "text", text: promptText }] });
      showToast(t("Preference update opened in chat", "已在对话中发起平台偏好设置"));
    } catch (err) {
      showToast(`${t("Request failed", "请求失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
    return;
  }

  if (action === "ask-ocr" && snapshot?.active_trip && isConnected && hostCaps?.message) {
    const rid = el.dataset.receiptId;
    const ocrPrompt = t(
      `Please read pending receipt #${rid} for trip #${snapshot.active_trip.id} via ledger(action="get_receipt") and log the expense.`,
      `请识别行程 #${snapshot.active_trip.id} 的待确认小票 #${rid} 并记入账本。`,
    );
    try {
      await app.sendMessage({ role: "user", content: [{ type: "text", text: ocrPrompt }] });
      showToast(t("Sent receipt for recognition", "已发送小票识别请求"));
    } catch (err) {
      showToast(`${t("Request failed", "发送失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
    return;
  }

  if (action === "starter-prompt" && isConnected && hostCaps?.message) {
    try {
      await app.sendMessage({
        role: "user",
        content: [
          {
            type: "text",
            text: t(
              "Help me plan a trip in chat first, then write the confirmed itinerary into MiniTrip.",
              "帮我先在对话中规划一趟旅行，确认后再写入 MiniTrip。",
            ),
          },
        ],
      });
    } catch (err) {
      showToast(`${t("Request failed", "发送失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
    return;
  }

  if (action === "dismiss-update") {
    dismissedOptionalVer = el.dataset.ver || "";
    render();
    return;
  }

  if (action === "request-upgrade" && isConnected && hostCaps?.message) {
    const ver = el.dataset.ver ? ` v${el.dataset.ver}` : "";
    try {
      await app.sendMessage({
        role: "user",
        content: [
          {
            type: "text",
            text: t(
              `Please upgrade MiniTrip to the latest version${ver} while preserving all local data.`,
              `请帮我更新 MiniTrip 到最新版本${ver}（保留本地行程和账本数据）。`,
            ),
          },
        ],
      });
      showToast(t("Upgrade requested", "已发送更新请求"));
    } catch (err) {
      showToast(`${t("Request failed", "发送失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
  }
});

root.addEventListener("change", async (ev) => {
  const sel = ev.target as HTMLSelectElement | null;
  if (!sel || sel.dataset.action !== "switch-trip") return;
  const tid = Number(sel.value);
  if (!Number.isFinite(tid)) return;
  await flushPendingDaySave();
  const next = await callAppTool("app_load_workspace", { trip_id: tid, view: activeTab });
  if (next) applySnapshot(next, true);
});

root.addEventListener("input", (ev) => {
  const ta = ev.target as HTMLTextAreaElement | null;
  if (!ta || ta.tagName !== "TEXTAREA") return;
  if (ta.dataset.inlineTitle === "true") {
    autoResizeTextarea(ta);
    const dayId = Number(ta.dataset.dayId);
    const trip = snapshot?.active_trip;
    if (trip && Number.isFinite(dayId)) {
      const cleaned = ta.value.replace(/\r?\n+/g, " ");
      syncDayTitleInRails(dayId, cleaned);
      if (cleaned.trim()) {
        scheduleDayAutoSave(trip.id, dayId, { title: cleaned.trim() }, false);
      }
    }
  }
});

root.addEventListener("keydown", (ev) => {
  const ta = ev.target as HTMLTextAreaElement | null;
  if (!ta || ta.tagName !== "TEXTAREA" || ta.dataset.inlineTitle !== "true") return;

  if (ev.key === "Enter") {
    ev.preventDefault();
    ta.blur();
  } else if (ev.key === "Escape") {
    ev.preventDefault();
    const day = snapshot?.active_trip?.days.find((d) => d.id === Number(ta.dataset.dayId));
    if (day) {
      ta.value = day.title;
      syncDayTitleInRails(day.id, day.title);
    }
    ta.blur();
  }
});

root.addEventListener("focusout", (ev) => {
  const ta = ev.target as HTMLTextAreaElement | null;
  if (!ta || ta.tagName !== "TEXTAREA" || ta.dataset.inlineTitle !== "true") return;
  const dayId = Number(ta.dataset.dayId);
  const trip = snapshot?.active_trip;
  if (!trip || !Number.isFinite(dayId)) return;
  const day = trip.days.find((d) => d.id === dayId);
  const cleaned = ta.value.replace(/\r?\n+/g, " ").trim();
  if (!cleaned && day) {
    ta.value = day.title;
    syncDayTitleInRails(day.id, day.title);
    autoResizeTextarea(ta);
    return;
  }
  if (cleaned) {
    void flushPendingDaySave();
  }
});

root.addEventListener("submit", async (ev) => {
  const form = ev.target as HTMLFormElement | null;
  if (!form || !snapshot?.active_trip) return;
  const kind = form.dataset.form;
  if (!kind) return;
  ev.preventDefault();
  const fd = new FormData(form);

  if (kind === "save-map-url") {
    const rawUrl = String(fd.get("map_url") || "").trim();
    const prov = detectMapProvider(rawUrl) || (mapEngine === "amap" ? "amap" : "google");
    const next = await callAppTool("app_set_map", {
      trip_id: snapshot.active_trip.id,
      map_url: rawUrl,
      map_provider: prov,
      day_id: mapScopeDayId,
    });
    if (next) {
      mapSelectedStop = null;
      if (prov === "amap") mapEngine = "amap";
      else if (prov === "google") mapEngine = "google";
      applySnapshot(next, true);
      showToast(t("Map link saved", "地图链接已保存"));
    }
    return;
  }

  if (kind === "save-budget") {
    const val = Number(fd.get("total_budget"));
    if (!Number.isFinite(val) || val < 0) {
      showToast(t("Enter a valid non-negative budget.", "请输入有效的预算金额。"));
      return;
    }
    const next = await callAppTool("app_update_budget", {
      trip_id: snapshot.active_trip.id,
      total_budget: val,
    });
    if (next) {
      editingBudget = false;
      applySnapshot(next, true);
      showToast(t("Budget updated", "总预算已更新"));
    }
    return;
  }

  if (kind === "add-expense") {
    const title = String(fd.get("title") || "").trim();
    const amount = Number(fd.get("amount"));
    const currency = String(fd.get("currency") || snapshot.active_trip.base_currency || "CNY").trim().toUpperCase();
    const category = String(fd.get("category") || "other");
    const dayRaw = String(fd.get("day_number") || "").trim();
    const dayNumber = dayRaw ? Number(dayRaw) : null;
    const paidBy = String(fd.get("paid_by") || snapshot.active_trip.members[0] || (isZh() ? "我" : "Me"));
    const checkedSplit = fd.getAll("split_between").map((v) => String(v)).filter(Boolean);
    const splitBetween = checkedSplit.length > 0 ? checkedSplit : snapshot.active_trip.members;
    const isBooked = fd.get("is_booked") !== null;
    const notes = String(fd.get("notes") || "").trim();

    if (!title || !Number.isFinite(amount) || amount <= 0) {
      showToast(t("Please enter an item name and valid amount.", "请填写消费项目与有效金额。"));
      return;
    }
    const next = await callAppTool("app_add_expense", {
      trip_id: snapshot.active_trip.id,
      title,
      amount,
      currency,
      category,
      day_number: dayNumber,
      paid_by: paidBy,
      split_between: splitBetween,
      is_booked: isBooked,
      notes,
    });
    if (next) {
      showAddExpense = false;
      applySnapshot(next, true);
      showToast(`${t("Logged", "已入账")}: ${title} (${currency} ${fmtNum(amount)})`);
    }
    return;
  }

  if (kind === "confirm-receipt") {
    const rid = Number(form.dataset.receiptId);
    const title = String(fd.get("title") || "").trim();
    const amount = Number(fd.get("amount"));
    const currency = String(fd.get("currency") || (isZh() ? "CNY" : "USD")).trim().toUpperCase();
    if (!title || !Number.isFinite(amount) || amount <= 0) {
      showToast(t("Please enter a merchant name and valid amount.", "请填写完整项目名与有效金额。"));
      return;
    }
    busyReceiptId = rid;
    render();
    try {
      const next = await callAppTool("app_confirm_receipt", {
        trip_id: snapshot.active_trip.id,
        receipt_id: rid,
        title,
        amount,
        currency,
        paid_by: snapshot.active_trip.members[0] || (isZh() ? "我" : "Me"),
        split_between: snapshot.active_trip.members,
      });
      if (next) {
        applySnapshot(next, true);
        showToast(`${t("Logged", "已入账")}: ${title} (${currency} ${fmtNum(amount)})`);
      }
    } finally {
      busyReceiptId = null;
      render();
    }
  }
});

// ============================================================================
// Register all MCP Apps SDK handlers BEFORE calling app.connect()
// ============================================================================
app.ontoolinput = (params) => {
  const args = (params?.arguments || {}) as Record<string, unknown>;
  if (typeof args.view === "string") {
    activeTab = normalizeTab(args.view);
  }
};

app.ontoolresult = (result) => {
  const sc = (result as { structuredContent?: WorkspaceSnapshot } | null)?.structuredContent;
  if (sc && typeof sc === "object" && "trips" in sc) {
    applySnapshot(sc, false);
  }
};

app.onhostcontextchanged = (ctx) => {
  applyContext(ctx);
};

async function boot(): Promise<void> {
  const win = window as unknown as { __MINITRIP_PREVIEW_SNAPSHOT__?: WorkspaceSnapshot };
  if (win.__MINITRIP_PREVIEW_SNAPSHOT__) {
    applySnapshot(win.__MINITRIP_PREVIEW_SNAPSHOT__, false);
    return;
  }
  if (window.parent === window) {
    applySnapshot({ trips: [], active_trip: null, view: "itinerary", surface_hint: "workspace" }, false);
    return;
  }

  try {
    await app.connect();
    isConnected = true;
    hostCaps = app.getHostCapabilities();
    applyContext(app.getHostContext());

    // Start live auto-sync loop so Agent changes appear automatically without restarting host!
    startLiveSyncLoop();

    // If host opened the pane without pushing an initial toolresult, fetch workspace eagerly
    window.setTimeout(async () => {
      if (!snapshot && hostCaps?.serverTools) {
        const loaded = await callAppTool("app_load_workspace", { view: activeTab });
        if (loaded) applySnapshot(loaded, false);
      }
    }, 350);
  } catch (err) {
    console.warn("MiniTrip connect fallback:", err);
    if (!snapshot) {
      applySnapshot({ trips: [], active_trip: null, view: "itinerary", surface_hint: "workspace" }, false);
    }
  }
}

void boot();
