function resolveApiBase(): string {
  const envUrl = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");
  if (envUrl) return envUrl;
  // In single-process production mode (FastAPI serving static `frontend/out`), use same-origin relative URLs!
  if (typeof window !== "undefined") {
    const port = window.location.port;
    if (port === "3000" && (window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1")) {
      return "http://127.0.0.1:8000";
    }
    return "";
  }
  return "";
}

export const API_BASE = resolveApiBase();

export type MapProvider = "google" | "amap" | "baidu";

export interface VersionStatus {
  current_version: string;
  latest_version: string;
  min_required_version: string;
  has_update: boolean;
  update_required: boolean;
  update_level: "none" | "optional" | "required";
  summary: string;
  repo_url: string;
  checked_at: string;
}

export interface TripDay {
  id: number;
  trip_id: number;
  day_number: number;
  date_str: string | null;
  title: string;
  summary: string;
  content_md: string;
  map_provider: MapProvider | null;
  map_url: string | null;
  is_completed: boolean;
  completed_at: string | null;
  updated_at?: string;
}

export interface TripSummary {
  id: number;
  title: string;
  destination: string;
  start_date: string | null;
  end_date: string | null;
  base_currency: string;
  local_currency?: string | null;
  total_budget: number;
  summary_md: string;
  map_provider: MapProvider;
  map_url: string | null;
  members: string[];
  day_count: number;
  completed_day_count: number;
  active_watch_count: number;
  pending_receipt_count: number;
}

export interface TripFxInfo {
  trip_id: number;
  base_currency: string;
  local_currency: string | null;
  reference: {
    local_currency: string;
    base_currency: string;
    unit: number;
    rate_per_1: number;
    rate_per_unit: number;
    inverse_rate: number;
    display_text: string;
    updated_date: string;
    source: string;
  } | null;
  rates_to_base: Record<string, number>;
}

export interface TripDetail {
  id: number;
  title: string;
  destination: string;
  start_date: string | null;
  end_date: string | null;
  base_currency: string;
  local_currency?: string | null;
  total_budget: number;
  summary_md: string;
  map_provider: MapProvider;
  map_url: string | null;
  members: string[];
  days: TripDay[];
}

export interface ReceiptPhoto {
  id: number;
  trip_id: number;
  day_number: number | null;
  file_name: string;
  original_filename: string;
  mime_type: string;
  note: string;
  uploaded_by: string;
  status: "pending" | "processed";
  expense_id: number | null;
  ai_summary: string;
  image_url: string;
  created_at: string;
}

export interface Expense {
  id: number;
  trip_id: number;
  day_number: number | null;
  category: string;
  title: string;
  amount: number;
  currency: string;
  paid_by: string;
  split_between: string[];
  split_shares: Record<string, number>;
  amount_in_base: number;
  is_booked: boolean;
  receipt_id: number | null;
  receipt_image_url: string | null;
  notes: string;
  created_at: string;
}

export interface MemberBalance {
  member: string;
  paid: number;
  share: number;
  net: number;
}

export interface SettlementTransfer {
  from_member: string;
  to_member: string;
  amount: number;
  currency: string;
}

export interface BudgetSummary {
  trip_id: number;
  base_currency: string;
  total_budget: number;
  total_spent: number;
  booked_spent: number;
  planned_spent: number;
  remaining: number;
  members: string[];
  prioritized_currencies: string[];
  totals_by_currency: Record<string, number>;
  booked_by_currency: Record<string, number>;
  by_category: Record<string, number>;
  by_category_by_currency: Record<string, Record<string, number>>;
  by_day: Record<string, number>;
  member_balances: MemberBalance[];
  balances_by_currency: Record<string, MemberBalance[]>;
  settlements: SettlementTransfer[];
}

export interface PriceSnapshot {
  id: number;
  watch_id: number;
  price: number;
  currency: string;
  source_platform: string;
  platform_code: string;
  source_url: string | null;
  typical_low: number | null;
  typical_high: number | null;
  is_anomaly: boolean;
  note: string;
  captured_at: string;
}

export interface PlatformQuote {
  platform: string;
  platform_code: string;
  price: number | null;
  currency: string;
  orig_price?: number | null;
  orig_currency?: string | null;
  url?: string | null;
  booking_url?: string | null;
  status: string;
  note?: string;
  is_lowest?: boolean;
  member_tier?: string | null;
  source_type?: string | null;
  math_verified?: boolean;
  verification_confidence?: string | null;
}

export interface PriceWatch {
  id: number;
  trip_id: number;
  day_number: number | null;
  category: string;
  watch_mode: "price" | "availability";
  provider: string;
  name: string;
  city_or_route: string;
  check_in: string | null;
  check_out: string | null;
  room_or_cabin: string;
  target_url: string | null;
  selector_hint: string | null;
  watch_keyword: string;
  trigger_when: "appears" | "disappears" | "changed";
  extra_params?: Record<string, unknown>;
  currency: string;
  baseline_price: number | null;
  target_price: number | null;
  drop_percent_threshold: number;
  bug_deal_percent_threshold: number;
  typical_low: number | null;
  typical_high: number | null;
  interval_minutes: number;
  is_active: boolean;
  status: string;
  last_error: string | null;
  last_checked_at: string | null;
  last_price: number | null;
  last_platform: string | null;
  last_platform_code: string | null;
  last_platform_url: string | null;
  lowest_price: number | null;
  lowest_platform: string | null;
  lowest_platform_url: string | null;
  booking_url?: string | null;
  platform_quotes?: PlatformQuote[];
  is_available: boolean | null;
  last_state_text: string | null;
  snapshots: PriceSnapshot[];
}

export interface ProviderInfo {
  id: string;
  name: string;
  categories: string[];
  watch_modes: string[];
  recommended_interval_minutes: number;
  description: string;
  is_custom: boolean;
}

export interface NotificationChannel {
  id: number;
  name: string;
  channel_type: string;
  apprise_url: string;
  is_enabled: boolean;
  notify_on_drop: boolean;
  notify_on_bug_deal: boolean;
  notify_on_verification: boolean;
}

export interface ChannelTemplate {
  channel_type: string;
  label: string;
  example_url: string;
  hint: string;
}

export interface AlertLog {
  id: number;
  watch_id: number | null;
  severity: string;
  title: string;
  message: string;
  channels_sent: string;
  delivered: boolean;
  created_at: string;
}

export interface AgentMcpConfig {
  app_name: string;
  stdio_config: Record<string, unknown>;
  remote_http_example: Record<string, unknown>;
  agent_guide_md: string;
  tools: string[];
}

export interface BricksConfig {
  app: {
    name: string;
    subtitle: string;
    language?: string;
    default_currency: string;
    icon_url?: string;
    theme?: string;
  };
  bricks: {
    itinerary: {
      enabled: boolean;
      label: string;
      inline_highlight_style: "notion-red-gray" | "minimal-gray" | "teal" | "amber";
    };
    map: {
      enabled: boolean;
      label: string;
      default_provider: MapProvider;
    };
    monitor: {
      enabled: boolean;
      label: string;
      enabled_providers: string[];
    };
    ledger: {
      enabled: boolean;
      label: string;
      enable_group_split: boolean;
      enable_receipt_inbox: boolean;
    };
  };
}

export function fullAssetUrl(path: string | null | undefined): string | null {
  if (!path) return null;
  if (path.startsWith("http://") || path.startsWith("https://")) return path;
  return `${API_BASE}${path}`;
}

export function isSafeHttpUrl(raw: string | null | undefined): raw is string {
  if (!raw || raw.includes("\\")) return false;
  try {
    const parsed = new URL(raw.trim());
    return (
      (parsed.protocol === "http:" || parsed.protocol === "https:") &&
      !parsed.username &&
      !parsed.password
    );
  } catch {
    return false;
  }
}

export function escapeHtml(raw: unknown): string {
  return String(raw ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatApiErrorDetail(rawDetail: unknown, fallback: string): string {
  if (!rawDetail) return fallback;
  if (typeof rawDetail === "string") return rawDetail;
  if (Array.isArray(rawDetail)) {
    const msgs = rawDetail
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object") {
          const obj = item as { loc?: unknown[]; msg?: unknown };
          const field = Array.isArray(obj.loc) ? obj.loc.slice(1).join(".") : "";
          const msg = typeof obj.msg === "string" ? obj.msg : JSON.stringify(item);
          return field ? `${field}: ${msg}` : msg;
        }
        return String(item);
      })
      .filter(Boolean);
    return msgs.length > 0 ? msgs.join("；") : fallback;
  }
  if (typeof rawDetail === "object") {
    const obj = rawDetail as { message?: unknown; error?: unknown };
    if (typeof obj.message === "string") return obj.message;
    if (typeof obj.error === "string") return obj.error;
    try {
      return JSON.stringify(rawDetail);
    } catch {
      return fallback;
    }
  }
  return String(rawDetail);
}

export class ApiError extends Error {
  status: number;
  rawDetail?: unknown;
  constructor(message: string, status: number, rawDetail?: unknown) {
    super(message);
    this.status = status;
    this.rawDetail = rawDetail;
  }
}

let snapshotReadOnlyGuardEnabled = false;

export function setSnapshotReadOnlyGuard(enabled: boolean): void {
  snapshotReadOnlyGuardEnabled = Boolean(enabled);
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const method = (init?.method || "GET").toUpperCase();
  if (
    snapshotReadOnlyGuardEnabled &&
    method !== "GET" &&
    method !== "HEAD" &&
    !path.startsWith("/api/auth/")
  ) {
    throw new ApiError(
      "离线快照模式下已禁止直连修改服务端真实行程，请使用「同步给 Agent」安全回传",
      403
    );
  }
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    credentials: "include",
    headers: {
      ...(init?.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
      ...(init?.headers || {}),
    },
    cache: "no-store",
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    let rawDetail: unknown = undefined;
    try {
      const data = await res.json();
      rawDetail = data?.detail ?? data?.error;
      detail = formatApiErrorDetail(rawDetail, detail);
    } catch {
      // ignore
    }
    throw new ApiError(detail, res.status, rawDetail);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export const api = {
  // Optional Access Gate & One-Time QR Phone Pairing
  authStatus: () =>
    req<{
      auth_required: boolean;
      authenticated: boolean;
      trusted_local?: boolean;
      can_pair_phone?: boolean;
      lan_enabled?: boolean;
      password_login_enabled?: boolean;
      mcp_auth_required: boolean;
    }>("/api/auth/status"),
  authLogin: (token: string) =>
    req<{ authenticated: boolean; auth_required: boolean }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ token }),
    }),
  createPhonePair: () =>
    req<{
      pair_url: string;
      lan_url: string;
      lan_ip: string | null;
      lan_enabled: boolean;
      expires_in: number;
    }>("/api/auth/pair", { method: "POST" }),
  claimPhonePair: (code: string) =>
    req<{ authenticated: boolean; auth_required: boolean }>("/api/auth/pair/claim", {
      method: "POST",
      body: JSON.stringify({ code }),
    }),
  authLogout: () => req<{ authenticated: boolean }>("/api/auth/logout", { method: "POST" }),
  healthCheck: () => req<{ status: string; app?: string; version?: string }>("/api/health"),
  getVersionStatus: (force = false) =>
    req<VersionStatus>(`/api/version${force ? "?force=true" : ""}`),

  // Trips & Days
  listTrips: () => req<TripSummary[]>("/api/trips"),
  createTrip: (payload: Partial<TripSummary>) =>
    req<TripDetail>("/api/trips", { method: "POST", body: JSON.stringify(payload) }),
  getTrip: (tripId: number) => req<TripDetail>(`/api/trips/${tripId}`),
  getTripFxRate: (tripId: number) => req<TripFxInfo>(`/api/trips/${tripId}/fx-rate`),
  updateTrip: (tripId: number, payload: Partial<TripSummary>) =>
    req<TripDetail>(`/api/trips/${tripId}`, { method: "PATCH", body: JSON.stringify(payload) }),
  deleteTrip: (tripId: number) =>
    req<void>(`/api/trips/${tripId}`, { method: "DELETE" }),
  createDay: (tripId: number, payload: Partial<TripDay>) =>
    req<TripDay>(`/api/trips/${tripId}/days`, { method: "POST", body: JSON.stringify(payload) }),
  updateDay: (
    tripId: number,
    dayId: number,
    payload: Partial<TripDay> & { expected_updated_at?: string | null }
  ) =>
    req<TripDay>(`/api/trips/${tripId}/days/${dayId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  toggleDayComplete: (tripId: number, dayId: number) =>
    req<TripDay>(`/api/trips/${tripId}/days/${dayId}/toggle-complete`, { method: "POST" }),
  reorderDays: (tripId: number, orderedDayIds: number[]) =>
    req<TripDetail>(`/api/trips/${tripId}/days/reorder`, {
      method: "POST",
      body: JSON.stringify({ ordered_day_ids: orderedDayIds }),
    }),
  deleteDay: (tripId: number, dayId: number) =>
    req<TripDetail>(`/api/trips/${tripId}/days/${dayId}`, { method: "DELETE" }),
  exportMarkdown: (tripId: number) =>
    req<{ trip_id: number; title: string; markdown: string }>(
      `/api/trips/${tripId}/export/markdown`
    ),
  importMarkdown: (tripId: number, markdown: string, replaceExisting: boolean) =>
    req<TripDetail>(`/api/trips/${tripId}/import/markdown`, {
      method: "POST",
      body: JSON.stringify({ markdown, replace_existing_days: replaceExisting }),
    }),

  // Receipts Photo Inbox
  listReceipts: (tripId: number, status?: string) =>
    req<ReceiptPhoto[]>(
      `/api/trips/${tripId}/receipts${status ? `?status=${encodeURIComponent(status)}` : ""}`
    ),
  uploadReceipt: (
    tripId: number,
    file: File,
    opts?: { day_number?: number | null; uploaded_by?: string; note?: string }
  ) => {
    const fd = new FormData();
    fd.append("file", file);
    if (opts?.day_number != null) fd.append("day_number", String(opts.day_number));
    if (opts?.uploaded_by) fd.append("uploaded_by", opts.uploaded_by);
    if (opts?.note) fd.append("note", opts.note);
    return req<ReceiptPhoto>(`/api/trips/${tripId}/receipts`, { method: "POST", body: fd });
  },
  convertReceipt: (
    tripId: number,
    receiptId: number,
    payload: {
      title: string;
      amount: number;
      currency: string;
      category: string;
      day_number?: number | null;
      paid_by?: string;
      split_between?: string[];
      notes?: string;
    }
  ) =>
    req<Expense>(`/api/trips/${tripId}/receipts/${receiptId}/convert`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteReceipt: (tripId: number, receiptId: number) =>
    req<void>(`/api/trips/${tripId}/receipts/${receiptId}`, { method: "DELETE" }),
  clearPendingReceipts: (tripId: number) =>
    req<void>(`/api/trips/${tripId}/receipts`, { method: "DELETE" }),

  // Budget & Group Expenses
  listExpenses: (tripId: number) => req<Expense[]>(`/api/trips/${tripId}/expenses`),
  getBudgetSummary: (tripId: number) => req<BudgetSummary>(`/api/trips/${tripId}/expenses/summary`),
  renameMember: (tripId: number, oldName: string, newName: string) =>
    req<{ members: string[] }>(`/api/trips/${tripId}/expenses/rename-member`, {
      method: "POST",
      body: JSON.stringify({ old_name: oldName, new_name: newName }),
    }),
  createExpense: (tripId: number, payload: Partial<Expense> & { client_sync_id?: string }) =>
    req<Expense>(`/api/trips/${tripId}/expenses`, { method: "POST", body: JSON.stringify(payload) }),
  updateExpense: (tripId: number, expenseId: number, payload: Partial<Expense>) =>
    req<Expense>(`/api/trips/${tripId}/expenses/${expenseId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  deleteExpense: (tripId: number, expenseId: number) =>
    req<void>(`/api/trips/${tripId}/expenses/${expenseId}`, { method: "DELETE" }),

  // Price Monitor
  listProviders: () => req<{ providers: ProviderInfo[] }>("/api/providers"),
  listWatches: (tripId: number) => req<PriceWatch[]>(`/api/trips/${tripId}/watches`),
  createWatch: (tripId: number, payload: Partial<PriceWatch>) =>
    req<PriceWatch>(`/api/trips/${tripId}/watches`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateWatch: (watchId: number, payload: Partial<PriceWatch>) =>
    req<PriceWatch>(`/api/watches/${watchId}`, { method: "PATCH", body: JSON.stringify(payload) }),
  deleteWatch: (watchId: number) => req<void>(`/api/watches/${watchId}`, { method: "DELETE" }),
  checkWatchNow: (watchId: number) =>
    req<{
      watch_id: number;
      status: string;
      price: number | null;
      currency: string;
      platform: string | null;
      platform_url: string | null;
      is_available?: boolean | null;
      state_text?: string | null;
      alert_triggered: boolean;
      severity: string | null;
      message: string;
    }>(`/api/watches/${watchId}/check`, { method: "POST" }),

  // Notifications & Alerts
  listChannelTemplates: () => req<{ templates: ChannelTemplate[] }>("/api/notifications/templates"),
  listChannels: () => req<NotificationChannel[]>("/api/notifications/channels"),
  createChannel: (payload: Partial<NotificationChannel>) =>
    req<NotificationChannel>("/api/notifications/channels", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteChannel: (channelId: number) =>
    req<void>(`/api/notifications/channels/${channelId}`, { method: "DELETE" }),
  testChannel: (channelId: number) =>
    req<{ success: boolean; message: string }>(`/api/notifications/channels/${channelId}/test`, {
      method: "POST",
    }),
  listAlerts: () => req<AlertLog[]>("/api/notifications/alerts"),

  // Agent MCP & Bricks Config
  getMcpConfig: () => req<AgentMcpConfig>("/api/agent/mcp-config"),
  getBricks: () => req<BricksConfig>("/api/bricks"),
};
