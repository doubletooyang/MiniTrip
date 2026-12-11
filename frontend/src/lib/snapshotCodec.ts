import type {
  BricksConfig,
  BudgetSummary,
  Expense,
  MapProvider,
  MemberBalance,
  PlatformQuote,
  PriceSnapshot,
  PriceWatch,
  SettlementTransfer,
  TripDay,
  TripDetail,
  TripFxInfo,
  TripSummary,
} from "@/lib/api";
import type { PendingOfflineExpense, StoredOfflineBundle } from "@/lib/idbStore";
import type { PendingDayEdit } from "@/lib/offlineQueue";
import type { AppLang } from "@/lib/i18n";

const SNAPSHOT_PREFIX = "v1.";
const MAX_DECOMPRESSED_BYTES = 5 * 1024 * 1024; // 5 MiB safety cap

export interface RawOfflineSnapshot {
  schema?: string;
  exported_at?: string;
  trip_fingerprint?: string | null;
  bricks?: BricksConfig | null;
  fx_ref?: TripFxInfo["reference"] | null;
  trip: {
    id: number;
    title: string;
    destination?: string;
    start_date?: string | null;
    end_date?: string | null;
    base_currency?: string;
    local_currency?: string | null;
    total_budget?: number;
    summary_md?: string;
    map_provider?: string;
    map_url?: string | null;
    members?: string[];
  };
  days?: Array<{
    id?: number;
    day_number: number;
    date_str?: string | null;
    title: string;
    summary?: string;
    content_md?: string;
    map_provider?: string | null;
    map_url?: string | null;
    is_completed?: boolean;
    updated_at?: string | null;
  }>;
  watches?: Array<Record<string, unknown>>;
  expenses?: Array<Record<string, unknown>>;
}

function b64urlToBytes(b64url: string): Uint8Array {
  let b64 = b64url.replace(/-/g, "+").replace(/_/g, "/");
  while (b64.length % 4 !== 0) b64 += "=";
  const bin = window.atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    out[i] = bin.charCodeAt(i);
  }
  return out;
}

export async function decodeSnapshotToken(rawInput: string): Promise<RawOfflineSnapshot> {
  let token = (rawInput || "").trim();
  const hashIdx = token.indexOf("#");
  if (hashIdx !== -1) {
    token = token.slice(hashIdx + 1);
  }
  if (token.startsWith("s=")) {
    token = token.slice(2);
  } else if (token.includes("&") || token.includes("=")) {
    const params = new URLSearchParams(token);
    const sVal = params.get("s");
    if (sVal) token = sVal;
  }

  if (!token.startsWith(SNAPSHOT_PREFIX)) {
    throw new Error("Unsupported offline snapshot link format (expected #s=v1.)");
  }
  if (typeof DecompressionStream === "undefined") {
    throw new Error("Your browser does not support native decompression (requires Safari 16.4+ / Chrome / Edge)");
  }

  const compressed = b64urlToBytes(token.slice(SNAPSHOT_PREFIX.length));
  const ds = new DecompressionStream("deflate-raw");
  const writer = ds.writable.getWriter();
  const writePromise = writer
    .write(compressed as unknown as BufferSource)
    .then(() => writer.close());

  const reader = ds.readable.getReader();
  const chunks: Uint8Array[] = [];
  let totalLen = 0;

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    if (value) {
      totalLen += value.byteLength;
      if (totalLen > MAX_DECOMPRESSED_BYTES) {
        await reader.cancel();
        throw new Error("离线快照超出安全大小限制");
      }
      chunks.push(value);
    }
  }
  await writePromise;

  const merged = new Uint8Array(totalLen);
  let offset = 0;
  for (const ch of chunks) {
    merged.set(ch, offset);
    offset += ch.byteLength;
  }

  const jsonText = new TextDecoder("utf-8").decode(merged);
  const parsed = JSON.parse(jsonText) as RawOfflineSnapshot;
  if (!parsed || typeof parsed !== "object" || !parsed.trip || typeof parsed.trip.title !== "string") {
    throw new Error("离线快照内容不完整或已损坏");
  }
  return parsed;
}

function allocateCentsByWeights(
  totalCents: number,
  weightedMembers: Array<[string, number]>
): Record<string, number> {
  const valid = weightedMembers.filter(([, w]) => Number.isFinite(w) && w > 0);
  if (totalCents <= 0 || valid.length === 0) return {};
  const totalWeight = valid.reduce((acc, [, w]) => acc + w, 0);
  if (totalWeight <= 0) return {};

  const floors = valid.map(([name, w], idx) => {
    const exact = (totalCents * w) / totalWeight;
    const baseCents = Math.floor(exact);
    return { name, baseCents, rem: exact - baseCents, idx };
  });
  const allocatedSum = floors.reduce((acc, f) => acc + f.baseCents, 0);
  const leftover = totalCents - allocatedSum;

  const order = floors
    .map((_, i) => i)
    .sort((a, b) => {
      const diff = floors[b].rem - floors[a].rem;
      if (Math.abs(diff) > 1e-12) return diff > 0 ? 1 : -1;
      return floors[a].idx - floors[b].idx;
    });

  const out: Record<string, number> = {};
  order.forEach((idx, rank) => {
    const f = floors[idx];
    out[f.name] = (out[f.name] || 0) + f.baseCents + (rank < leftover ? 1 : 0);
  });
  return out;
}

/**
 * Pure-TS multi-currency budget + Hamilton cent-exact AA & weighted split calculator,
 * matching `backend/app/services/split_calc.py` so offline & zero-server ledgers stay 100% accurate.
 */
export function computeLocalBudgetSummary(
  trip: Pick<TripDetail, "id" | "base_currency" | "local_currency" | "total_budget" | "members">,
  expenses: Expense[]
): BudgetSummary {
  const baseCurr = (trip.base_currency || "USD").toUpperCase();
  const members = trip.members && trip.members.length > 0 ? [...trip.members] : ["Me"];
  const memberSet = new Set<string>(members);

  const totalsByCurrency: Record<string, number> = {};
  const bookedByCurrency: Record<string, number> = {};
  const byCategory: Record<string, number> = {};
  const byCategoryByCurrency: Record<string, Record<string, number>> = {};
  const byDay: Record<string, number> = {};

  // Per-currency member paid/share in integer cents
  const paidCents: Record<string, Record<string, number>> = {};
  const shareCents: Record<string, Record<string, number>> = {};

  const ensureCurrMaps = (curr: string) => {
    if (!paidCents[curr]) {
      paidCents[curr] = {};
      shareCents[curr] = {};
    }
  };

  for (const exp of expenses) {
    const curr = (exp.currency || baseCurr).toUpperCase();
    const amt = Number(exp.amount) || 0;
    if (amt <= 0) continue;

    totalsByCurrency[curr] = Math.round(((totalsByCurrency[curr] || 0) + amt) * 100) / 100;
    if (exp.is_booked) {
      bookedByCurrency[curr] = Math.round(((bookedByCurrency[curr] || 0) + amt) * 100) / 100;
    }

    const cat = exp.category || "other";
    if (!byCategoryByCurrency[curr]) byCategoryByCurrency[curr] = {};
    byCategoryByCurrency[curr][cat] =
      Math.round(((byCategoryByCurrency[curr][cat] || 0) + amt) * 100) / 100;
    if (curr === baseCurr) {
      byCategory[cat] = Math.round(((byCategory[cat] || 0) + amt) * 100) / 100;
      const dayKey = exp.day_number ? `Day ${exp.day_number}` : "通用";
      byDay[dayKey] = Math.round(((byDay[dayKey] || 0) + amt) * 100) / 100;
    }

    ensureCurrMaps(curr);
    const payer = (exp.paid_by || "").trim() || members[0];
    memberSet.add(payer);
    const cents = Math.round(amt * 100);
    paidCents[curr][payer] = (paidCents[curr][payer] || 0) + cents;

    const customShares = exp.split_shares || {};
    const weightedEntries: Array<[string, number]> = [];
    for (const [rawName, rawVal] of Object.entries(customShares)) {
      const name = rawName.trim();
      const numVal = Number(rawVal);
      if (name && Number.isFinite(numVal) && numVal > 0) {
        memberSet.add(name);
        weightedEntries.push([name, numVal]);
      }
    }

    let alloc: Record<string, number>;
    if (weightedEntries.length > 0) {
      alloc = allocateCentsByWeights(cents, weightedEntries);
    } else {
      const cleanedSplit = (exp.split_between || [])
        .map((p) => String(p || "").trim())
        .filter(Boolean);
      const participants = cleanedSplit.length > 0 ? cleanedSplit : [payer];
      for (const p of participants) memberSet.add(p);
      alloc = allocateCentsByWeights(
        cents,
        participants.map((p) => [p, 1] as [string, number])
      );
    }

    for (const [mName, cVal] of Object.entries(alloc)) {
      shareCents[curr][mName] = (shareCents[curr][mName] || 0) + cVal;
    }
  }

  const allMembers = Array.from(memberSet);
  const balancesByCurrency: Record<string, MemberBalance[]> = {};
  const settlements: SettlementTransfer[] = [];

  const orderedCurrencies = [
    ...(paidCents[baseCurr] ? [baseCurr] : []),
    ...Object.keys(paidCents).filter((c) => c !== baseCurr),
  ];

  for (const curr of orderedCurrencies) {
    const balances: MemberBalance[] = [];
    const debtors: Array<{ name: string; cents: number }> = [];
    const creditors: Array<{ name: string; cents: number }> = [];

    for (const m of allMembers) {
      const p = paidCents[curr][m] || 0;
      const s = shareCents[curr][m] || 0;
      const net = p - s;
      balances.push({
        member: m,
        paid: p / 100,
        share: s / 100,
        net: net / 100,
      });
      if (net < 0) debtors.push({ name: m, cents: -net });
      else if (net > 0) creditors.push({ name: m, cents: net });
    }
    balancesByCurrency[curr] = balances;

    debtors.sort((a, b) => b.cents - a.cents);
    creditors.sort((a, b) => b.cents - a.cents);
    let i = 0;
    let j = 0;
    while (i < debtors.length && j < creditors.length) {
      const pay = Math.min(debtors[i].cents, creditors[j].cents);
      if (pay > 0) {
        settlements.push({
          from_member: debtors[i].name,
          to_member: creditors[j].name,
          amount: pay / 100,
          currency: curr,
        });
      }
      debtors[i].cents -= pay;
      creditors[j].cents -= pay;
      if (debtors[i].cents === 0) i += 1;
      if (creditors[j].cents === 0) j += 1;
    }
  }

  const totalSpentBase = totalsByCurrency[baseCurr] || 0;
  const bookedSpentBase = bookedByCurrency[baseCurr] || 0;
  const totalBudget = Number(trip.total_budget) || 0;

  const prioritized = Array.from(
    new Set([
      baseCurr,
      ...(trip.local_currency ? [trip.local_currency.toUpperCase()] : []),
      ...Object.keys(totalsByCurrency),
      "CNY",
      "JPY",
      "USD",
      "EUR",
      "GBP",
      "HKD",
      "SGD",
      "THB",
      "KRW",
    ])
  );

  return {
    trip_id: trip.id,
    base_currency: baseCurr,
    total_budget: totalBudget,
    total_spent: totalSpentBase,
    booked_spent: bookedSpentBase,
    planned_spent: Math.max(0, Math.round((totalSpentBase - bookedSpentBase) * 100) / 100),
    remaining: Math.round((totalBudget - totalSpentBase) * 100) / 100,
    members: allMembers,
    prioritized_currencies: prioritized,
    totals_by_currency: totalsByCurrency,
    booked_by_currency: bookedByCurrency,
    by_category: byCategory,
    by_category_by_currency: byCategoryByCurrency,
    by_day: byDay,
    member_balances: balancesByCurrency[baseCurr] || [],
    balances_by_currency: balancesByCurrency,
    settlements,
  };
}

export function hydrateOfflineSnapshot(raw: RawOfflineSnapshot): {
  tripSummary: TripSummary;
  bundle: StoredOfflineBundle;
  bricks: BricksConfig | null;
  exportedAt: string;
  tripFingerprint: string | null;
} {
  const tripId = Number(raw.trip.id) || 1;
  const isZhSnap = String(raw.bricks?.app?.language || "en").toLowerCase().startsWith("zh");
  const baseCurr = (raw.trip.base_currency || (isZhSnap ? "CNY" : "USD")).toUpperCase();
  const localCurr = raw.trip.local_currency ? raw.trip.local_currency.toUpperCase() : null;
  const members =
    Array.isArray(raw.trip.members) && raw.trip.members.length > 0
      ? raw.trip.members
      : [isZhSnap ? "我" : "Me"];
  const mapProv = (raw.trip.map_provider || "google") as MapProvider;

  const days: TripDay[] = (raw.days || []).map((d, idx) => ({
    id: Number(d.id) || idx + 1,
    trip_id: tripId,
    day_number: Number(d.day_number) || idx + 1,
    date_str: d.date_str ?? null,
    title: d.title || `Day ${idx + 1}`,
    summary: d.summary || "",
    content_md: d.content_md || "",
    map_provider: (d.map_provider as MapProvider | null) ?? null,
    map_url: d.map_url ?? null,
    is_completed: Boolean(d.is_completed),
    completed_at: null,
    updated_at: d.updated_at || undefined,
  }));

  const trip: TripDetail = {
    id: tripId,
    title: raw.trip.title,
    destination: raw.trip.destination || "",
    start_date: raw.trip.start_date ?? null,
    end_date: raw.trip.end_date ?? null,
    base_currency: baseCurr,
    local_currency: localCurr,
    total_budget: Number(raw.trip.total_budget) || 0,
    summary_md: raw.trip.summary_md || "",
    map_provider: mapProv,
    map_url: raw.trip.map_url ?? null,
    members,
    days,
  };

  const expenses: Expense[] = (raw.expenses || []).map((e, idx) => ({
    id: Number(e.id) || idx + 1,
    trip_id: tripId,
    day_number: e.day_number != null ? Number(e.day_number) : null,
    category: String(e.category || "other"),
    title: String(e.title || "消费"),
    amount: Number(e.amount) || 0,
    currency: String(e.currency || baseCurr).toUpperCase(),
    paid_by: String(e.paid_by || members[0]),
    split_between: Array.isArray(e.split_between)
      ? (e.split_between as string[])
      : [String(e.paid_by || members[0])],
    split_shares: (e.split_shares as Record<string, number>) || {},
    amount_in_base: Number(e.amount) || 0,
    is_booked: e.is_booked !== false,
    receipt_id: null,
    receipt_image_url: null,
    notes: String(e.notes || ""),
    created_at: String(e.created_at || new Date().toISOString()),
  }));

  const watches: PriceWatch[] = (raw.watches || []).map((w, idx) => {
    const rawSnaps = Array.isArray(w.snapshots) ? (w.snapshots as Array<Record<string, unknown>>) : [];
    const snapshots: PriceSnapshot[] = rawSnaps.map((s, sIdx) => ({
      id: Number(s.id) || sIdx + 1,
      watch_id: Number(w.id) || idx + 1,
      price: Number(s.price) || 0,
      currency: String(s.currency || w.currency || baseCurr),
      source_platform: String(s.source_platform || ""),
      platform_code: String(s.platform_code || ""),
      source_url: null,
      typical_low: null,
      typical_high: null,
      is_anomaly: Boolean(s.is_anomaly),
      note: String(s.note || ""),
      captured_at: String(s.captured_at || new Date().toISOString()),
    }));

    return {
      id: Number(w.id) || idx + 1,
      trip_id: tripId,
      day_number: w.day_number != null ? Number(w.day_number) : null,
      category: String(w.category || "hotel"),
      watch_mode: (w.watch_mode === "availability" ? "availability" : "price") as "price" | "availability",
      provider: String(w.provider || "google_hotels"),
      name: String(w.name || "价格监控"),
      city_or_route: String(w.city_or_route || ""),
      check_in: (w.check_in as string | null) ?? null,
      check_out: (w.check_out as string | null) ?? null,
      room_or_cabin: "",
      target_url: (w.last_platform_url as string | null) ?? (w.booking_url as string | null) ?? null,
      selector_hint: null,
      watch_keyword: "",
      trigger_when: "appears",
      extra_params: (w.extra_params as Record<string, unknown>) || {},
      currency: String(w.currency || baseCurr),
      baseline_price: w.baseline_price != null ? Number(w.baseline_price) : null,
      target_price: w.target_price != null ? Number(w.target_price) : null,
      drop_percent_threshold: 10,
      bug_deal_percent_threshold: 35,
      typical_low: null,
      typical_high: null,
      interval_minutes: 240,
      is_active: w.is_active !== false,
      status: String(w.status || "ok"),
      last_error: (w.last_error as string | null) ?? null,
      last_checked_at: snapshots.length ? snapshots[snapshots.length - 1].captured_at : null,
      last_price: w.last_price != null ? Number(w.last_price) : null,
      last_platform: (w.last_platform as string | null) ?? null,
      last_platform_code: (w.last_platform_code as string | null) ?? null,
      last_platform_url:
        (w.last_platform_url as string | null) ?? (w.booking_url as string | null) ?? null,
      lowest_price: w.lowest_price != null ? Number(w.lowest_price) : null,
      lowest_platform: (w.last_platform as string | null) ?? null,
      lowest_platform_url:
        (w.last_platform_url as string | null) ?? (w.booking_url as string | null) ?? null,
      booking_url: (w.booking_url as string | null) ?? null,
      platform_quotes: Array.isArray(w.platform_quotes)
        ? (w.platform_quotes as PlatformQuote[])
        : [],
      is_available: typeof w.is_available === "boolean" ? w.is_available : null,
      last_state_text: (w.last_state_text as string | null) ?? null,
      snapshots,
    };
  });

  const fxInfo: TripFxInfo | null = raw.fx_ref
    ? {
        trip_id: tripId,
        base_currency: baseCurr,
        local_currency: localCurr,
        reference: raw.fx_ref,
        rates_to_base:
          raw.fx_ref.local_currency && raw.fx_ref.rate_per_1
            ? { [raw.fx_ref.local_currency]: raw.fx_ref.rate_per_1 }
            : {},
      }
    : null;

  const budgetSummary = computeLocalBudgetSummary(trip, expenses);
  const completedCount = days.filter((d) => d.is_completed).length;

  const tripSummary: TripSummary = {
    id: tripId,
    title: trip.title,
    destination: trip.destination,
    start_date: trip.start_date,
    end_date: trip.end_date,
    base_currency: baseCurr,
    local_currency: localCurr,
    total_budget: trip.total_budget,
    summary_md: trip.summary_md,
    map_provider: mapProv,
    map_url: trip.map_url,
    members,
    day_count: days.length,
    completed_day_count: completedCount,
    active_watch_count: watches.filter((w) => w.is_active).length,
    pending_receipt_count: 0,
  };

  return {
    tripSummary,
    bundle: {
      trip,
      expenses,
      receipts: [],
      budgetSummary,
      watches,
      providers: [],
      fxInfo,
    },
    bricks: raw.bricks ?? null,
    exportedAt: raw.exported_at || new Date().toISOString(),
    tripFingerprint: typeof raw.trip_fingerprint === "string" ? raw.trip_fingerprint : null,
  };
}

export function buildAgentSyncPayload(
  trip: TripDetail,
  dayEdits: PendingDayEdit[],
  offlineExpenses: PendingOfflineExpense[],
  opts?: { tripFingerprint?: string | null; snapshotKey?: string | null; lang?: AppLang }
): { payload: Record<string, unknown>; text: string; changeCount: number } {
  const tripDayEdits = dayEdits.filter((d) => {
    if (d.tripId !== trip.id) return false;
    if (opts?.snapshotKey !== undefined && opts.snapshotKey !== null) {
      return d.originScope === "snapshot" && d.snapshotKey === opts.snapshotKey;
    }
    return true;
  });
  const dayMap = new Map(trip.days.map((d) => [d.id, d]));

  const formattedDays = tripDayEdits.map((de) => {
    const dayObj = dayMap.get(de.dayId);
    const out: Record<string, unknown> = {
      day_id: de.dayId,
      day_number: dayObj?.day_number,
    };
    if (de.title !== undefined) out.title = de.title;
    if (de.content_md !== undefined) out.content_md = de.content_md;
    if (de.is_completed !== undefined) out.is_completed = de.is_completed;
    return out;
  });

  const formattedExpenses = offlineExpenses
    .filter((e) => {
      if (e.trip_id !== trip.id) return false;
      if (opts?.snapshotKey !== undefined && opts.snapshotKey !== null) {
        return e.origin_scope === "snapshot" && e.snapshot_key === opts.snapshotKey;
      }
      return true;
    })
    .map((e) => ({
      client_id: e.client_id,
      title: e.title,
      amount: e.amount,
      currency: e.currency,
      category: e.category,
      day_number: e.day_number,
      paid_by: e.paid_by,
      split_between: e.split_between,
      is_booked: e.is_booked,
      notes: e.notes,
    }));

  const payload: Record<string, unknown> = {
    schema: "minitrip_sync_v1",
    trip_id: trip.id,
    trip_title: trip.title,
    synced_from: "minitrip_offline_pwa",
    exported_at: new Date().toISOString(),
    day_edits: formattedDays,
    new_expenses: formattedExpenses,
  };
  if (opts?.tripFingerprint) {
    payload.trip_fingerprint = opts.tripFingerprint;
  }

  const changeCount = formattedDays.length + formattedExpenses.length;
  const isZh = opts?.lang === "zh";
  const headerLine = isZh
    ? `请把我在 MiniTrip 离线口袋版里的更新同步回行程「${trip.title}」(#${trip.id})（调用 trip action="apply_offline_sync"）：`
    : `Please sync my MiniTrip Offline Pocket updates back into trip "${trip.title}" (#${trip.id}) using trip(action="apply_offline_sync"):`;
  const text = [
    headerLine,
    "```json",
    JSON.stringify(payload, null, 2),
    "```",
  ].join("\n");

  return { payload, text, changeCount };
}

function icsEscape(val: string): string {
  return val
    .replace(/\\/g, "\\\\")
    .replace(/\r\n|\r|\n/g, "\\n")
    .replace(/,/g, "\\,")
    .replace(/;/g, "\\;");
}

function addOneDayIso(dateStr: string): string | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(dateStr.trim());
  if (!m) return null;
  const dt = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]) + 1));
  return dt.toISOString().slice(0, 10).replace(/-/g, "");
}

function foldIcsLineUtf8(line: string, maxOctets = 75): string {
  const encoder = new TextEncoder();
  if (encoder.encode(line).length <= maxOctets) return line;
  const out: string[] = [];
  let buf = "";
  let curBytes = 0;
  for (const ch of line) {
    const chBytes = encoder.encode(ch).length;
    if (curBytes + chBytes > maxOctets && buf.length > 0) {
      out.push(buf);
      buf = " " + ch;
      curBytes = 1 + chBytes;
    } else {
      buf += ch;
      curBytes += chBytes;
    }
  }
  if (buf) out.push(buf);
  return out.join("\r\n");
}

export function buildClientIcs(trip: TripDetail, watches: PriceWatch[], lang: AppLang = "en"): string {
  const isZh = lang === "zh";
  const nowStamp = new Date().toISOString().replace(/[-:]/g, "").replace(/\.\d+Z$/, "Z");
  const lines = [
    "BEGIN:VCALENDAR",
    "VERSION:2.0",
    `PRODID:-//MiniTrip//Offline Pocket PWA//${isZh ? "ZH" : "EN"}`,
    "CALSCALE:GREGORIAN",
    "METHOD:PUBLISH",
    `X-WR-CALNAME:${icsEscape(trip.title)}`,
  ];

  let startUtc: Date | null = null;
  if (trip.start_date && /^\d{4}-\d{2}-\d{2}$/.test(trip.start_date)) {
    const [y, mo, da] = trip.start_date.split("-").map(Number);
    startUtc = new Date(Date.UTC(y, mo - 1, da));
  }

  let eventCount = 0;
  for (const d of trip.days) {
    let dateIso = d.date_str || "";
    if (!/^\d{4}-\d{2}-\d{2}$/.test(dateIso) && startUtc) {
      const dt = new Date(startUtc.getTime() + (d.day_number - 1) * 86400000);
      dateIso = dt.toISOString().slice(0, 10);
    }
    const endCompact = addOneDayIso(dateIso);
    if (!endCompact) continue;
    eventCount += 1;
    const startCompact = dateIso.replace(/-/g, "");
    const descParts: string[] = [];
    if (d.content_md) {
      descParts.push(
        d.content_md
          .replace(/\*\*(.+?)\*\*/g, "$1")
          .replace(/^[-*]\s+\[[ xX]\]\s+/gm, "• ")
          .slice(0, 1200)
      );
    }
    if (d.map_url) descParts.push(`${isZh ? "地图" : "Map"}: ${d.map_url}`);

    lines.push(
      "BEGIN:VEVENT",
      `UID:minitrip-${trip.id}-day-${d.day_number}@minitrip.local`,
      `DTSTAMP:${nowStamp}`,
      `DTSTART;VALUE=DATE:${startCompact}`,
      `DTEND;VALUE=DATE:${endCompact}`,
      `SUMMARY:${icsEscape(`Day ${d.day_number} · ${d.title}`)}`,
      ...(trip.destination ? [`LOCATION:${icsEscape(trip.destination)}`] : []),
      ...(descParts.length ? [`DESCRIPTION:${icsEscape(descParts.join("\n\n"))}`] : []),
      "END:VEVENT"
    );
  }

  for (const w of watches) {
    const until = String((w.extra_params?.active_until as string | undefined) || "").trim();
    const endCompact = addOneDayIso(until);
    if (!endCompact) continue;
    eventCount += 1;
    lines.push(
      "BEGIN:VEVENT",
      `UID:minitrip-${trip.id}-watch-${w.id}@minitrip.local`,
      `DTSTAMP:${nowStamp}`,
      `DTSTART;VALUE=DATE:${until.replace(/-/g, "")}`,
      `DTEND;VALUE=DATE:${endCompact}`,
      `SUMMARY:${icsEscape(isZh ? `⏰ 监控截止：${w.name}` : `⏰ Watch Deadline: ${w.name}`)}`,
      `DESCRIPTION:${icsEscape(
        w.last_price
          ? isZh
            ? `当前最低：${w.currency} ${w.last_price}`
            : `Latest lowest: ${w.currency} ${w.last_price}`
          : isZh
            ? "价格/放位监控节点"
            : "Price/slot watch reminder"
      )}`,
      "END:VEVENT"
    );
  }

  if (eventCount === 0) {
    throw new Error(
      isZh
        ? "该行程尚未设置出发日期或日程日期，暂无法生成有效 .ics 日历文件"
        : "This trip has no start date or day dates yet—add dates before exporting .ics."
    );
  }

  lines.push("END:VCALENDAR");
  return lines.map((ln) => foldIcsLineUtf8(ln)).join("\r\n") + "\r\n";
}

export function triggerTextDownload(filename: string, content: string, mimeType: string): void {
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
