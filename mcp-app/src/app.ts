import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
  type McpUiDisplayMode,
  type McpUiHostCapabilities,
  type McpUiHostContext,
} from "./mcpClient";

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

interface ExpenseItem {
  id: number;
  day_number?: number | null;
  category: string;
  title: string;
  amount: number;
  currency: string;
  paid_by: string;
  split_between: string[];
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
  days_total: number;
  days_completed: number;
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
  members: string[];
  map_provider?: string | null;
  map_url?: string | null;
  fx_display?: string | null;
  offline_pwa_url?: string | null;
  days: DayItem[];
  watches: WatchItem[];
  totals_by_currency: Record<string, number>;
  booked_by_currency: Record<string, number>;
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

interface WorkspaceSnapshot {
  view?: "itinerary" | "monitor" | "ledger" | string;
  surface_hint?: string;
  highlight_watch_id?: number | null;
  bricks?: {
    app?: { name?: string; title?: string; language?: string; default_currency?: string };
    bricks?: Record<string, { enabled?: boolean; label?: string }>;
  };
  update_info?: UpdateInfo;
  trips: TripSummary[];
  active_trip: ActiveTrip | null;
  last_action?: Record<string, unknown>;
}

const root = document.getElementById("app") as HTMLElement;

let snapshot: WorkspaceSnapshot | null = null;
let activeTab: "itinerary" | "monitor" | "ledger" = "itinerary";
let selectedDayId: number | null = null;
let busyWatchId: number | null = null;
let busyReceiptId: number | null = null;
let dismissedOptionalVer: string | null = null;
let toastTimer: number | null = null;
let hostCaps: McpUiHostCapabilities | undefined = undefined;
let currentDisplayMode: McpUiDisplayMode = "inline";
let availableDisplayModes: McpUiDisplayMode[] = [];
let isConnected = false;

const toastHost = document.createElement("div");
toastHost.id = "mt-toast-host";
toastHost.setAttribute("aria-live", "polite");
toastHost.style.position = "fixed";
toastHost.style.left = "50%";
toastHost.style.bottom = "14px";
toastHost.style.transform = "translateX(-50%)";
toastHost.style.zIndex = "9999";
toastHost.style.pointerEvents = "none";
document.body.appendChild(toastHost);

const app = new App(
  { name: "MiniTrip", version: "0.6.1" },
  { availableDisplayModes: ["inline", "fullscreen"] },
);

function isSafeHttpUrl(raw: unknown): boolean {
  if (typeof raw !== "string" || !raw.trim()) return false;
  try {
    const parsed = new URL(raw.trim());
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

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

function fmtNum(val: number | null | undefined): string {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  const n = Number(val);
  const loc = isZh() ? "zh-CN" : "en-US";
  return Number.isInteger(n)
    ? n.toLocaleString(loc)
    : n.toLocaleString(loc, { minimumFractionDigits: 0, maximumFractionDigits: 2 });
}

function showToast(msg: string): void {
  // Update isolated toast container directly without calling `render()`,
  // so half-typed receipt forms or scroll positions are NEVER wiped.
  toastHost.innerHTML = "";
  const pill = document.createElement("div");
  pill.className = "mt-toast";
  const span = document.createElement("span");
  span.textContent = msg;
  pill.appendChild(span);
  toastHost.appendChild(pill);
  if (toastTimer !== null) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toastHost.innerHTML = "";
    toastTimer = null;
  }, 3200);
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

function normalizeTab(view?: string): "itinerary" | "monitor" | "ledger" {
  if (view === "monitor" || view === "radar") return "monitor";
  if (view === "ledger" || view === "budget") return "ledger";
  return "itinerary";
}

function isBrickEnabled(key: string): boolean {
  const b = snapshot?.bricks?.bricks?.[key];
  return b ? b.enabled !== false : true;
}

function applySnapshot(next: WorkspaceSnapshot, preserveLocalView = false): void {
  snapshot = next;
  document.documentElement.lang = isZh() ? "zh-CN" : "en";
  if (!preserveLocalView && next.view) {
    activeTab = normalizeTab(next.view);
  }
  const days = next.active_trip?.days || [];
  if (days.length > 0) {
    const exists = selectedDayId !== null && days.some((d) => d.id === selectedDayId);
    if (!exists) {
      const firstActive = days.find((d) => !d.is_completed) || days[0];
      selectedDayId = firstActive.id;
    }
  } else {
    selectedDayId = null;
  }
  render();
}

function renderMarkdownNotes(md: string): string {
  if (!md || !md.trim()) return "";
  const lines = md.split(/\r?\n/);
  const out: string[] = [];
  let inList = false;

  const closeList = () => {
    if (inList) {
      out.push("</ul>");
      inList = false;
    }
  };

  const inlineFormat = (txt: string) =>
    esc(txt)
      .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/`([^`]+)`/g, "<code>$1</code>");

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      closeList();
      continue;
    }
    // Skip checklist lines because they are rendered as interactive checkboxes above
    if (/^[-*]\s+\[[ xX]\]\s+/.test(line)) {
      closeList();
      continue;
    }
    const hMatch = line.match(/^#{1,4}\s+(.+)$/);
    if (hMatch) {
      closeList();
      out.push(`<h4>${inlineFormat(hMatch[1])}</h4>`);
      continue;
    }
    const liMatch = line.match(/^[-*•]\s+(.+)$/);
    if (liMatch) {
      if (!inList) {
        out.push("<ul>");
        inList = true;
      }
      out.push(`<li>${inlineFormat(liMatch[1])}</li>`);
      continue;
    }
    closeList();
    out.push(`<p>${inlineFormat(line)}</p>`);
  }
  closeList();
  return out.join("");
}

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
      <svg class="mt-sparkline-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-label="${t("Price trend chart", "价格趋势图")}">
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

function renderItineraryTab(trip: ActiveTrip): string {
  const days = trip.days || [];
  if (days.length === 0) {
    return `
      <div class="mt-empty">
        <div class="mt-empty-icon">🧭</div>
        <div class="mt-empty-title">${t("No daily plans yet", "还没有按天行程")}</div>
        <div class="mt-empty-desc">${t("Tell your Personal Agent where you're heading and for how many days—your day-by-day checklist will sync here automatically.", "直接告诉你的 Personal Agent 想去哪里玩几天，它会自动把按天攻略与勾选清单同步到这里。")}</div>
      </div>
    `;
  }

  const currentDay = days.find((d) => d.id === selectedDayId) || days[0];
  const dayChips = days
    .map((d) => {
      const cls = [
        "mt-day-chip",
        d.id === currentDay.id ? "active" : "",
        d.is_completed ? "done" : "",
      ]
        .filter(Boolean)
        .join(" ");
      return `
        <button class="${cls}" data-action="select-day" data-day-id="${d.id}">
          <div class="mt-day-chip-num">Day ${d.day_number}${d.is_completed ? " ✓" : ""}</div>
          <div class="mt-day-chip-title">${esc(d.title)}</div>
        </button>
      `;
    })
    .join("");

  const canCall = !isConnected || Boolean(hostCaps?.serverTools);
  const canLink = !isConnected || Boolean(hostCaps?.openLinks);

  const tasksHtml =
    currentDay.tasks.length > 0
      ? `
        <div class="mt-task-list">
          ${currentDay.tasks
            .map(
              (tk) => `
            <button
              class="mt-task-item ${tk.checked ? "done" : ""}"
              data-action="toggle-task"
              data-day-id="${currentDay.id}"
              data-line="${tk.line_index}"
              ${canCall ? "" : "disabled"}
            >
              <span class="mt-task-box">${tk.checked ? "✓" : ""}</span>
              <span class="mt-task-text">${esc(tk.text)}</span>
            </button>
          `,
            )
            .join("")}
        </div>
      `
      : "";

  const notesBody = renderMarkdownNotes(currentDay.content_md || currentDay.excerpt || "");
  const notesHtml = notesBody ? `<div class="mt-notes">${notesBody}</div>` : "";
  const mapBtn =
    currentDay.map_url && canLink
      ? `<button class="mt-btn sm" data-action="open-link" data-url="${esc(currentDay.map_url)}">${t("📍 Open Map", "📍 打开地图")}</button>`
      : "";

  return `
    <div class="mt-day-strip">${dayChips}</div>
    <div class="mt-card">
      <div class="mt-day-header">
        <div>
          <div class="mt-day-heading">Day ${currentDay.day_number} · ${esc(currentDay.title)}</div>
          ${currentDay.date_str ? `<div class="mt-day-date">${esc(currentDay.date_str)}</div>` : ""}
        </div>
        <div class="mt-day-actions">
          ${mapBtn}
          <button
            class="mt-btn sm ${currentDay.is_completed ? "" : "green"}"
            data-action="toggle-day-complete"
            data-day-id="${currentDay.id}"
            ${canCall ? "" : "disabled"}
          >
            ${currentDay.is_completed ? t("↩ Reopen Day", "↩ 恢复进行中") : t("✓ Mark Done", "✓ 标为已完成")}
          </button>
        </div>
      </div>
      ${tasksHtml}
      ${notesHtml || (!tasksHtml ? `<div class="mt-watch-sub">${t("No detailed notes for this day yet.", "当天暂无详细笔记。")}</div>` : "")}
    </div>
  `;
}

function renderMonitorTab(trip: ActiveTrip): string {
  const watches = trip.watches || [];
  if (watches.length === 0) {
    return `
      <div class="mt-empty">
        <div class="mt-empty-icon">📡</div>
        <div class="mt-empty-title">${t("No price or slot watches yet", "暂无价格 / 放位监控")}</div>
        <div class="mt-empty-desc">${t("Ask your Personal Agent to track hotels, flights, or reservation drops—multi-platform quotes and drop alerts will appear here.", "在对话中告诉我你想盯的酒店、机票或预约放位，我会自动帮你多平台同步比价并在降价时提醒。")}</div>
      </div>
    `;
  }

  const canCall = !isConnected || Boolean(hostCaps?.serverTools);
  const canLink = !isConnected || Boolean(hostCaps?.openLinks);
  const canMsg = Boolean(hostCaps?.message);
  const hlId = snapshot?.highlight_watch_id;

  const cards = watches
    .map((w) => {
      const icon = w.category === "flight" ? "✈️" : w.category === "hotel" ? "🏨" : "🎟️";
      const isAvail = w.watch_mode === "availability";
      const isChecking = busyWatchId === w.id;
      const dateStr = [w.check_in, w.check_out].filter(Boolean).join(" → ");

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
                : t("Pending check", "待首次查价");
        priceBlock = `
          <div class="mt-price-box">
            <div class="mt-price-val">${w.last_price !== null && w.last_price !== undefined ? `${esc(w.currency)} ${fmtNum(w.last_price)}` : t("Pending", "待查价")}</div>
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
                  return `<button class="mt-quote-chip ${bestCls}" ${clickAttr} ${clickAttr ? "" : "disabled"}>
                    <span>${esc(q.platform || q.platform_code || "OTA")}</span>
                    <strong>${esc(q.currency || w.currency)} ${fmtNum(q.price)}</strong>
                  </button>`;
                })
                .join("")}
            </div>
          `
          : "";

      const errHtml = w.last_error
        ? `<div class="mt-pill rose" style="margin-bottom:8px;width:100%;border-radius:8px;">⚠️ ${esc(w.last_error)}</div>`
        : "";

      const openUrl = w.booking_url || w.last_platform_url;
      const openBtn =
        openUrl && canLink
          ? `<button class="mt-btn sm" data-action="open-link" data-url="${esc(openUrl)}">${t("↗ Book", "↗ 去预订页")}</button>`
          : "";
      const needsHostVerify =
        canMsg &&
        (w.status === "paused_verification" || w.status === "error" || w.status === "sold_out");
      const hostVerifyBtn = needsHostVerify
        ? `<button class="mt-btn sm" data-action="host-verify-watch" data-watch-id="${w.id}" data-watch-mode="${esc(w.watch_mode || "price")}" data-watch-name="${esc(w.name)}">${t("✨ Cloud Verify", "✨ 云浏览器核验")}</button>`
        : "";

      return `
        <div class="mt-card ${hlId === w.id ? "highlighted" : ""}">
          <div class="mt-watch-top">
            <div style="min-width:0">
              <div class="mt-watch-name">${icon} ${esc(w.name)}</div>
              <div class="mt-watch-sub">${esc(dateStr || w.last_platform || t("Multi-platform monitor", "多平台监控"))}${w.target_price ? ` · ${t("Target", "目标")} ≤ ${esc(w.currency)} ${fmtNum(w.target_price)}` : ""}</div>
            </div>
            ${priceBlock}
          </div>
          ${!isAvail ? renderSparkline(w) : ""}
          ${quotesHtml}
          ${errHtml}
          <div class="mt-watch-foot">
            <span class="mt-watch-sub">${esc(w.last_platform ? `${t("Lowest", "最低来源")}: ${w.last_platform}` : t("All-in tax-included tracking", "含税总价追踪"))}</span>
            <div style="display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end">
              ${hostVerifyBtn}
              ${openBtn}
              <button
                class="mt-btn sm primary"
                data-action="check-watch"
                data-watch-id="${w.id}"
                ${!canCall || isChecking ? "disabled" : ""}
              >
                ${isChecking ? t("Checking…", "查价中…") : t("↻ Check Now", "↻ 立即查价")}
              </button>
            </div>
          </div>
        </div>
      `;
    })
    .join("");

  return `<div class="mt-watch-grid">${cards}</div>`;
}

function renderLedgerTab(trip: ActiveTrip): string {
  const canCall = !isConnected || Boolean(hostCaps?.serverTools);
  const canMsg = Boolean(hostCaps?.message);

  const curEntries = Object.entries(trip.totals_by_currency || {});
  const kpiCards =
    curEntries.length > 0
      ? curEntries
          .map(([curr, total]) => {
            const booked = trip.booked_by_currency?.[curr] || 0;
            return `
              <div class="mt-kpi">
                <div class="mt-kpi-label">${esc(curr)} ${t("Total Spend", "累计消费")}</div>
                <div class="mt-kpi-val">${esc(curr)} ${fmtNum(total)}</div>
                <div class="mt-kpi-sub">${t("Paid", "已付")} ${fmtNum(booked)} · ${t("Unpaid", "待付")} ${fmtNum(Math.max(0, total - booked))}</div>
              </div>
            `;
          })
          .join("")
      : `
        <div class="mt-kpi">
          <div class="mt-kpi-label">${esc(trip.base_currency)} ${t("Ledger Total", "账本总计")}</div>
          <div class="mt-kpi-val">${esc(trip.base_currency)} 0</div>
          <div class="mt-kpi-sub">${t("Tracked in original currencies—no fake FX conversion", "按原币种独立记账，不强行折算")}</div>
        </div>
      `;

  const settlementsHtml =
    trip.settlements.length > 0
      ? `
        <div class="mt-section-title">${t("Group Split Settlements (By Currency)", "AA 清算建议（分币种）")}</div>
        <div class="mt-settlement-list">
          ${trip.settlements
            .map(
              (s) =>
                `<span class="mt-pill green">${esc(s.from)} → ${esc(s.to)}: <strong>${esc(s.currency)} ${fmtNum(s.amount)}</strong></span>`,
            )
            .join("")}
        </div>
      `
      : "";

  const receiptsHtml =
    trip.pending_receipts.length > 0
      ? `
        <div class="mt-section-title">${t(`Pending Receipts (${trip.pending_receipts.length})`, `待确认小票（${trip.pending_receipts.length}）`)}</div>
        ${trip.pending_receipts
          .map((r) => {
            const isSaving = busyReceiptId === r.id;
            const defaultCurr = trip.local_currency || trip.base_currency || "USD";
            const thumb = r.thumb_data_uri
              ? `<img class="mt-receipt-thumb" src="${esc(r.thumb_data_uri)}" alt="${esc(r.original_filename)}" />`
              : `<div class="mt-receipt-thumb" style="display:flex;align-items:center;justify-content:center;font-size:22px">🧾</div>`;
            const askBtn = canMsg
              ? `<button type="button" class="mt-btn sm" data-action="ask-ocr" data-receipt-id="${r.id}">${t("✨ Ask Agent OCR", "✨ 让 Agent 识图")}</button>`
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
                    <input class="mt-input curr" name="currency" value="${esc(defaultCurr)}" maxlength="3" required />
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

  const expensesHtml =
    trip.expenses.length > 0
      ? `
        <div class="mt-section-title">${t(`Recent Expenses (${trip.expenses.length})`, `近期明细（${trip.expenses.length}）`)}</div>
        <div class="mt-card" style="padding:2px 12px">
          ${trip.expenses
            .map(
              (e) => `
            <div class="mt-expense-row">
              <div style="min-width:0">
                <div class="mt-expense-title">${esc(e.title)}</div>
                <div class="mt-expense-meta">${t(`Paid by ${esc(e.paid_by)}`, `${esc(e.paid_by)} 付款`)} · ${esc(e.split_between.join(" / "))}${e.is_booked ? t(" · Paid", " · 已付") : ""}</div>
              </div>
              <div class="mt-expense-amt">${esc(e.currency)} ${fmtNum(e.amount)}</div>
            </div>
          `,
            )
            .join("")}
        </div>
      `
      : `<div class="mt-card"><div class="mt-watch-sub" style="text-align:center;padding:10px 0">${t('No expenses yet—tell your Agent "log lunch 28 EUR" or upload a receipt.', '暂无消费记录，可以直接对 Agent 说“记一笔午餐 3200 JPY”或上传小票。')}</div></div>`;

  return `
    <div class="mt-kpi-grid">${kpiCards}</div>
    ${settlementsHtml}
    ${receiptsHtml}
    ${expensesHtml}
  `;
}

function render(): void {
  if (!snapshot) {
    root.innerHTML = `
      <div class="mt-loading">
        <div class="mt-spinner"></div>
        <div class="mt-loading-text">${t("Connecting to MiniTrip workspace…", "正在连接 MiniTrip 工作台…")}</div>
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
  const displayModeBtn = canFullscreen
    ? `<button class="mt-btn sm" data-action="toggle-display-mode" title="${isFullscreen ? t("Collapse to chat", "收起回聊天流") : t("Expand fullscreen", "展开全屏视图")}">${isFullscreen ? t("↙ Collapse", "↙ 收起") : t("⛶ Fullscreen", "⛶ 全屏")}</button>`
    : "";

  if (!trip) {
    const starterBtn = canMsg
      ? `<button class="mt-btn primary" data-action="starter-prompt">${t("✨ Plan a New Trip", "✨ 帮我规划一趟新旅行")}</button>`
      : "";
    root.innerHTML = `
      <div class="mt-header">
        <div class="mt-brand-group">
          <div class="mt-logo">MT</div>
          <strong>${t("MiniTrip · Personal Agent Travel Workspace", "MiniTrip · Personal Agent 旅行组件")}</strong>
        </div>
      </div>
      <div class="mt-empty">
        <div class="mt-empty-icon">🧳</div>
        <div class="mt-empty-title">${t("No trips yet", "还没有任何行程")}</div>
        <div class="mt-empty-desc">${t("Chat with your Personal Agent about destination, dates, and budget—your itinerary, price monitors, and multi-currency ledger will appear here once confirmed.", "直接和你的 Personal Agent 聊目的地、预算与天数，行程、多平台酒店/机票比价监控、分币种账本都会实时呈现在这个小程序面板里。")}</div>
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

  const tabs: Array<{ id: "itinerary" | "monitor" | "ledger"; label: string; count?: number; enabled: boolean }> = [
    { id: "itinerary", label: brickLabel("itinerary", "Itinerary", "行程"), count: trip.days.length, enabled: isBrickEnabled("itinerary") },
    { id: "monitor", label: brickLabel("monitor", "Monitor", "监控"), count: trip.watches.length, enabled: isBrickEnabled("monitor") },
    {
      id: "ledger",
      label: brickLabel("ledger", "Ledger", "账本"),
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
      <button class="mt-tab ${activeTab === tab.id ? "active" : ""}" data-action="switch-tab" data-tab="${tab.id}">
        <span>${esc(tab.label)}</span>
        ${tab.count ? `<span class="mt-tab-badge">${tab.count}</span>` : ""}
      </button>
    `,
    )
    .join("");

  const datePill =
    trip.start_date || trip.end_date
      ? `<span class="mt-pill">📅 ${esc([trip.start_date, trip.end_date].filter(Boolean).join(" ~ "))}</span>`
      : "";
  const fxPill = trip.fx_display ? `<span class="mt-pill accent">💱 ${esc(trip.fx_display)}</span>` : "";
  const mapPill =
    trip.map_url && canLink
      ? `<button class="mt-btn sm" data-action="open-link" data-url="${esc(trip.map_url)}">${t("🗺️ Trip Map", "🗺️ 行程总图")}</button>`
      : "";
  const offlinePwaBtn = canLink && (trip.offline_pwa_url || canCall)
    ? `<button class="mt-btn sm" data-action="open-offline-pwa">${t("📱 Offline Pocket", "📱 离线大屏版")}</button>`
    : "";

  let bodyHtml = "";
  if (activeTab === "itinerary") bodyHtml = renderItineraryTab(trip);
  else if (activeTab === "monitor") bodyHtml = renderMonitorTab(trip);
  else bodyHtml = renderLedgerTab(trip);

  const upd = snapshot.update_info;
  let updateBannerHtml = "";
  if (upd?.has_update && upd.update_level === "required") {
    const upgradeBtn = canMsg
      ? `<button class="mt-btn primary sm" data-action="request-upgrade" data-ver="${esc(upd.latest_version || "")}">${t("⚡ Upgrade Now", "⚡ 一键无损升级")}</button>`
      : "";
    updateBannerHtml = `
      <div style="margin:8px 0;padding:10px 12px;border-radius:12px;border:1px solid #E5B89B;background:#FDF2EB;color:#8C3D18;font-size:12px;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <div>
          <strong>⚠️ ${t(`MiniTrip Required Update v${esc(upd.latest_version || "")}`, `MiniTrip 重要更新 v${esc(upd.latest_version || "")}`)}</strong>
          <div style="font-size:11px;opacity:0.9;margin-top:2px;">${esc(upd.summary || t("Recommended update with latest pricing & booking fixes", "建议立即更新以获取最新比价与预订支持"))}${t(" (all trip & ledger data preserved)", "（行程与账本数据完全保留）")}</div>
        </div>
        ${upgradeBtn}
      </div>
    `;
  } else if (upd?.has_update && upd.update_level === "optional" && dismissedOptionalVer !== (upd.latest_version || "")) {
    const upgradeBtn = canMsg
      ? `<button class="mt-btn sm" data-action="request-upgrade" data-ver="${esc(upd.latest_version || "")}">${t("Upgrade", "升级")}</button>`
      : "";
    updateBannerHtml = `
      <div style="margin:8px 0;padding:7px 10px;border-radius:10px;border:1px solid #E8DFD1;background:#FAF6F0;color:#6B5F54;font-size:11px;display:flex;align-items:center;justify-content:space-between;gap:8px;">
        <span>✨ ${t("Update available", "发现新版本")} <strong>v${esc(upd.latest_version || "")}</strong>${upd.summary ? ` (${esc(upd.summary)})` : ""}</span>
        <span style="display:inline-flex;align-items:center;gap:6px;">
          ${upgradeBtn}
          <button class="mt-btn sm" data-action="dismiss-update" data-ver="${esc(upd.latest_version || "")}" aria-label="${t("Dismiss", "关闭")}">✕</button>
        </span>
      </div>
    `;
  }

  root.innerHTML = `
    <div class="mt-header">
      <div class="mt-brand-group">
        <div class="mt-logo">MT</div>
        <select class="mt-trip-select" data-action="switch-trip" ${canCall ? "" : "disabled"} aria-label="${t("Switch trip", "切换行程")}">
          ${tripOptions}
        </select>
      </div>
      <div class="mt-header-controls">
        <div class="mt-tabs" role="tablist">${tabsHtml}</div>
        ${displayModeBtn}
      </div>
    </div>

    ${updateBannerHtml}

    <div class="mt-meta-row">
      ${datePill}
      <span class="mt-pill">👥 ${esc(trip.members.join(isZh() ? "、" : ", "))}</span>
      ${fxPill}
      ${mapPill}
      ${offlinePwaBtn}
    </div>

    ${bodyHtml}

    <div class="mt-footer">
      <span>${t("MiniTrip MCP App · Live sync to local SQLite", "MiniTrip MCP App · 交互状态实时写入 SQLite")}</span>
      <span>${t("Fullscreen & Zero-Server Offline PWA Ready", "支持全屏展开与零服务器离线 PWA")}</span>
    </div>
  `;
}

async function callAppTool(name: string, args: Record<string, unknown>): Promise<WorkspaceSnapshot | null> {
  if (!isConnected) {
    showToast(t("Static preview mode—connect an MCP host for live writes.", "当前为静态预览模式，连接 MCP Host 后可实时写入。"));
    return null;
  }
  try {
    const res = await app.callServerTool({ name, arguments: args });
    if (res.isError) {
      showToast(t("Action returned an error. Please retry.", "操作返回异常，请稍后重试。"));
      return null;
    }
    const sc = (res as { structuredContent?: WorkspaceSnapshot }).structuredContent;
    if (sc && typeof sc === "object") {
      return sc;
    }
    return null;
  } catch (err) {
    showToast(`${t("Call failed", "调用失败")}: ${err instanceof Error ? err.message : String(err)}`);
    return null;
  }
}

// Event delegation for crisp zero-leak interactions
root.addEventListener("click", async (ev) => {
  const el = (ev.target as HTMLElement | null)?.closest<HTMLElement>("[data-action]");
  if (!el) return;
  const action = el.dataset.action;

  if (action === "toggle-display-mode" && isConnected) {
    const nextMode: McpUiDisplayMode = currentDisplayMode === "fullscreen" ? "inline" : "fullscreen";
    try {
      const res = await app.requestDisplayMode({ mode: nextMode });
      currentDisplayMode = res.mode;
      render();
    } catch (err) {
      showToast(`${t("Display mode switch failed", "切换全屏失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
    return;
  }

  if (action === "switch-tab") {
    const tab = el.dataset.tab;
    if (tab === "itinerary" || tab === "monitor" || tab === "ledger") {
      activeTab = tab;
      render();
      // Lazily hydrate receipt thumbnails when switching to ledger tab from a lean inline snapshot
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

  if (action === "select-day") {
    const id = Number(el.dataset.dayId);
    if (Number.isFinite(id)) {
      selectedDayId = id;
      render();
    }
    return;
  }

  if (action === "open-offline-pwa" && snapshot?.active_trip) {
    const reqTripId = snapshot.active_trip.id;
    let url = snapshot.active_trip.offline_pwa_url || "";
    if (!url && isConnected && hostCaps?.serverTools) {
      showToast(t("Generating zero-server offline link…", "正在生成零服务器离线链接…"));
      try {
        const res = await app.callServerTool({
          name: "app_get_offline_link",
          arguments: { trip_id: reqTripId },
        });
        const sc = (res as { structuredContent?: { offline_url?: string; error?: string } }).structuredContent;
        if (res.isError || sc?.error) {
          showToast(`${t("Offline link failed", "生成离线链接失败")}: ${sc?.error || t("Server error", "服务端返回异常")}`);
          return;
        }
        if (sc?.offline_url && isSafeHttpUrl(sc.offline_url)) {
          url = sc.offline_url;
          if (snapshot?.active_trip?.id === reqTripId) {
            snapshot.active_trip.offline_pwa_url = url;
          }
        }
      } catch (err) {
        showToast(`${t("Offline link failed", "生成离线链接失败")}: ${err instanceof Error ? err.message : String(err)}`);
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
        if (r.isError) showToast(t("Host blocked external link navigation.", "宿主拦截了外链跳转。"));
      } catch (err) {
        showToast(`${t("Failed to open offline link", "打开离线链接失败")}: ${err instanceof Error ? err.message : String(err)}`);
      }
    } else if (!isConnected) {
      window.open(url, "_blank", "noopener,noreferrer");
    } else {
      showToast(`${t("Open manually", "请手动访问")}: ${url}`);
    }
    return;
  }

  if (action === "open-link") {
    const url = el.dataset.url;
    if (!url || !isSafeHttpUrl(url)) {
      showToast(t("Blocked unsafe non-http(s) URL.", "已拦截不安全的非 http/https 链接。"));
      return;
    }
    if (isConnected && hostCaps?.openLinks) {
      try {
        const r = await app.openLink({ url });
        if (r.isError) showToast(t("Host blocked external link navigation.", "宿主拦截了外链跳转。"));
      } catch (err) {
        showToast(`${t("Failed to open link", "打开链接失败")}: ${err instanceof Error ? err.message : String(err)}`);
      }
    } else if (!isConnected) {
      window.open(url, "_blank", "noopener,noreferrer");
    } else {
      showToast(`${t("Open manually", "请手动访问")}: ${url}`);
    }
    return;
  }

  if (action === "toggle-task" && snapshot?.active_trip) {
    const dayId = Number(el.dataset.dayId);
    const lineIdx = Number(el.dataset.line);
    // Optimistic UI toggle so checkbox sinks smoothly right away
    const day = snapshot.active_trip.days.find((d) => d.id === dayId);
    const tk = day?.tasks.find((item) => item.line_index === lineIdx);
    if (tk) {
      tk.checked = !tk.checked;
      render();
    }
    const next = await callAppTool("app_toggle_task", {
      trip_id: snapshot.active_trip.id,
      day_id: dayId,
      line_index: lineIdx,
    });
    if (next) applySnapshot(next, true);
    return;
  }

  if (action === "toggle-day-complete" && snapshot?.active_trip) {
    const dayId = Number(el.dataset.dayId);
    const next = await callAppTool("app_toggle_day_complete", {
      trip_id: snapshot.active_trip.id,
      day_id: dayId,
    });
    if (next) {
      applySnapshot(next, true);
      showToast(t("Day status synced", "日程完成状态已同步"));
    }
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
        applySnapshot(next, true);
        showToast(t("Live quotes refreshed", "已刷新多平台实时报价"));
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
          `Please call watch(action="verification_brief", watch_id=${wid}) to inspect "${wName}", verify live availability in your read-only cloud browser, and write back via watch(action="record_verified_quote", watch_id=${wid}, data={"is_available": true|false, "state_text": "..."}).`,
          `请调用 watch(action="verification_brief", watch_id=${wid}) 获取「${wName}」的核验链接，用你的只读云浏览器核验实时放位状态后，通过 watch(action="record_verified_quote", watch_id=${wid}, data={"is_available": true|false, "state_text": "..."}) 写回 MiniTrip。`,
        )
      : t(
          `Please call watch(action="verification_brief", watch_id=${wid}) to get exact filters and URLs for "${wName}", verify the true tax-included total in your read-only cloud browser, and write back via watch(action="record_verified_quote", watch_id=${wid}, ...).`,
          `请调用 watch(action="verification_brief", watch_id=${wid}) 获取「${wName}」的精准筛选口径与目标链接，用你的云端登录浏览器核验真实含税总价后，通过 watch(action="record_verified_quote", watch_id=${wid}, ...) 写回 MiniTrip。`,
        );
    try {
      await app.sendMessage({
        role: "user",
        content: [{ type: "text", text: promptText }],
      });
      showToast(t("Sent verification request to Agent", "已通知 Personal Agent 接力核验"));
    } catch (err) {
      showToast(`${t("Failed to notify Agent", "通知 Agent 失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
    return;
  }

  if (action === "ask-ocr" && snapshot?.active_trip && isConnected && hostCaps?.message) {
    const rid = el.dataset.receiptId;
    const ocrPrompt = t(
      `Please call ledger(action="get_receipt", trip_id=${snapshot.active_trip.id}, data={"receipt_id": ${rid}}) to read pending receipt #${rid} for trip #${snapshot.active_trip.id}, extract merchant, amount, and original currency, and log the expense.`,
      `请调用 ledger(action="get_receipt", trip_id=${snapshot.active_trip.id}, data={"receipt_id": ${rid}}) 读取行程 #${snapshot.active_trip.id} 里待确认的小票 #${rid} 图像，识别商户与原币种金额并帮我入账。`,
    );
    try {
      await app.sendMessage({
        role: "user",
        content: [{ type: "text", text: ocrPrompt }],
      });
      showToast(t("Sent receipt to Personal Agent for OCR", "已发送给 Personal Agent 识图"));
    } catch (err) {
      showToast(`${t("OCR request failed", "发送识图请求失败")}: ${err instanceof Error ? err.message : String(err)}`);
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
              "Help me plan a 5-day trip in chat first, then load the confirmed itinerary into MiniTrip with maps and price monitors.",
              "先在聊天里帮我规划一趟 5 天旅行，确认后再写入 MiniTrip 并附上地图与比价监控。",
            ),
          },
        ],
      });
    } catch (err) {
      showToast(`${t("Request failed", "发送请求失败")}: ${err instanceof Error ? err.message : String(err)}`);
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
              `Please run a lossless MiniTrip upgrade to the latest version${ver} (keep data/ and .env untouched).`,
              `请帮我无损更新 MiniTrip 到最新版本${ver}并重启服务（保留 data/ 与 .env）。`,
            ),
          },
        ],
      });
      showToast(t("Sent lossless upgrade request to Agent", "已通知 Personal Agent 执行无损升级"));
    } catch (err) {
      showToast(`${t("Upgrade request failed", "发送升级请求失败")}: ${err instanceof Error ? err.message : String(err)}`);
    }
  }
});

root.addEventListener("change", async (ev) => {
  const sel = ev.target as HTMLSelectElement | null;
  if (!sel || sel.dataset.action !== "switch-trip") return;
  const tid = Number(sel.value);
  if (!Number.isFinite(tid)) return;
  const next = await callAppTool("app_load_workspace", { trip_id: tid, view: activeTab });
  if (next) applySnapshot(next, true);
});

root.addEventListener("submit", async (ev) => {
  const form = ev.target as HTMLFormElement | null;
  if (!form || form.dataset.form !== "confirm-receipt" || !snapshot?.active_trip) return;
  ev.preventDefault();
  const rid = Number(form.dataset.receiptId);
  const fd = new FormData(form);
  const title = String(fd.get("title") || "").trim();
  const amount = Number(fd.get("amount"));
  const currency = String(fd.get("currency") || (isZh() ? "CNY" : "USD")).trim().toUpperCase();
  if (!title || !Number.isFinite(amount) || amount <= 0) {
    showToast(t("Please enter a merchant name and valid amount.", "请填写完整项目名与有效金额"));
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
  // Support direct standalone preview if opened outside an MCP iframe
  const win = window as unknown as { __MINITRIP_PREVIEW_SNAPSHOT__?: WorkspaceSnapshot };
  if (window.parent === window) {
    if (win.__MINITRIP_PREVIEW_SNAPSHOT__) {
      applySnapshot(win.__MINITRIP_PREVIEW_SNAPSHOT__, false);
      return;
    }
    applySnapshot({ trips: [], active_trip: null, view: "itinerary", surface_hint: "workspace" }, false);
    return;
  }

  try {
    await app.connect();
    isConnected = true;
    hostCaps = app.getHostCapabilities();
    applyContext(app.getHostContext());

    // If host opened the pane without pushing an initial toolresult, fetch workspace eagerly
    window.setTimeout(async () => {
      if (!snapshot && hostCaps?.serverTools) {
        const loaded = await callAppTool("app_load_workspace", { view: activeTab });
        if (loaded) applySnapshot(loaded, false);
      }
    }, 600);
  } catch (err) {
    console.warn("MiniTrip MCP App connect fallback:", err);
    if (!snapshot) {
      applySnapshot({ trips: [], active_trip: null, view: "itinerary", surface_hint: "workspace" }, false);
    }
  }
}

void boot();
