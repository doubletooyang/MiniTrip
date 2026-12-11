import { api, ApiError, TripDetail } from "@/lib/api";
import {
  listOfflineExpenses,
  listOfflineReceiptBlobs,
  removeOfflineExpense,
  removeOfflineReceiptBlob,
} from "@/lib/idbStore";

export const OFFLINE_DAY_QUEUE_KEY = "minitrip_offline_day_queue_v1";

export interface ServerDayConflictSnapshot {
  title: string;
  content_md: string;
  updated_at: string;
}

export interface PendingDayEdit {
  tripId: number;
  dayId: number;
  originScope?: "server" | "snapshot";
  snapshotKey?: string | null;
  title?: string;
  content_md?: string;
  is_completed?: boolean;
  baseUpdatedAt?: string | null;
  updatedAt: string;
  syncStatus?: "pending" | "failed" | "conflict";
  lastError?: string | null;
  serverConflict?: ServerDayConflictSnapshot | null;
}

export interface DayQueueScope {
  originScope?: "server" | "snapshot";
  snapshotKey?: string | null;
}

export interface PendingQueueSummary {
  total: number;
  pending: number;
  failed: number;
  conflict: number;
  items: PendingDayEdit[];
}

export interface FlushQueueResult {
  synced: number;
  failed: number;
  conflicts: number;
  authError: boolean;
  lastError: string | null;
}

function makeKey(tripId: number, dayId: number, scope?: DayQueueScope): string {
  if (scope?.originScope === "snapshot") {
    const sk = scope.snapshotKey || `snap_${tripId}`;
    return `snap:${sk}:${tripId}:${dayId}`;
  }
  return `${tripId}:${dayId}`;
}

function itemMatchesScope(item: PendingDayEdit, scope?: DayQueueScope): boolean {
  if (!scope) return true;
  const effScope = item.originScope || "server";
  if (scope.originScope && effScope !== scope.originScope) return false;
  if (scope.originScope === "snapshot" && scope.snapshotKey !== undefined) {
    return (item.snapshotKey || null) === (scope.snapshotKey || null);
  }
  return true;
}

export function readPendingDayEdits(): Record<string, PendingDayEdit> {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.localStorage.getItem(OFFLINE_DAY_QUEUE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    return parsed as Record<string, PendingDayEdit>;
  } catch {
    return {};
  }
}

function writePendingDayEdits(queue: Record<string, PendingDayEdit>): void {
  if (typeof window === "undefined") return;
  try {
    const keys = Object.keys(queue);
    if (keys.length === 0) {
      window.localStorage.removeItem(OFFLINE_DAY_QUEUE_KEY);
    } else {
      window.localStorage.setItem(OFFLINE_DAY_QUEUE_KEY, JSON.stringify(queue));
    }
  } catch {
    // Ignore storage quota or private-mode errors gracefully
  }
}

export function getPendingDayEdit(
  tripId: number,
  dayId: number,
  scope?: DayQueueScope
): PendingDayEdit | null {
  const queue = readPendingDayEdits();
  return queue[makeKey(tripId, dayId, scope)] || null;
}

export function enqueuePendingDayEdit(
  tripId: number,
  dayId: number,
  patch: { title?: string; content_md?: string; is_completed?: boolean },
  opts?: {
    baseUpdatedAt?: string | null;
    syncStatus?: "pending" | "failed" | "conflict";
    lastError?: string | null;
    serverConflict?: ServerDayConflictSnapshot | null;
    originScope?: "server" | "snapshot";
    snapshotKey?: string | null;
  }
): Record<string, PendingDayEdit> {
  const queue = readPendingDayEdits();
  const originScope = opts?.originScope || "server";
  const snapshotKey = originScope === "snapshot" ? (opts?.snapshotKey || `snap_${tripId}`) : null;
  const key = makeKey(tripId, dayId, { originScope, snapshotKey });
  const existing = queue[key];
  const next: PendingDayEdit = {
    tripId,
    dayId,
    originScope,
    snapshotKey,
    title: patch.title !== undefined ? patch.title : existing?.title,
    content_md: patch.content_md !== undefined ? patch.content_md : existing?.content_md,
    is_completed: patch.is_completed !== undefined ? patch.is_completed : existing?.is_completed,
    // Keep original baseline timestamp so conflict detection compares against the version user edited from
    baseUpdatedAt: existing?.baseUpdatedAt ?? opts?.baseUpdatedAt ?? null,
    updatedAt: new Date().toISOString(),
    syncStatus: opts?.syncStatus ?? "pending",
    lastError: opts?.lastError ?? null,
    serverConflict: opts?.serverConflict ?? null,
  };
  queue[key] = next;
  writePendingDayEdits(queue);
  return queue;
}

export function removePendingDayEdit(
  tripId: number,
  dayId: number,
  scope?: DayQueueScope
): Record<string, PendingDayEdit> {
  const queue = readPendingDayEdits();
  const key = makeKey(tripId, dayId, scope);
  if (key in queue) {
    delete queue[key];
    writePendingDayEdits(queue);
  }
  return queue;
}

export function clearPendingDayEdits(scope?: DayQueueScope): void {
  if (typeof window === "undefined") return;
  try {
    if (!scope) {
      window.localStorage.removeItem(OFFLINE_DAY_QUEUE_KEY);
      return;
    }
    const queue = readPendingDayEdits();
    const next: Record<string, PendingDayEdit> = {};
    for (const [k, item] of Object.entries(queue)) {
      if (!itemMatchesScope(item, scope)) {
        next[k] = item;
      }
    }
    writePendingDayEdits(next);
  } catch {
    // ignore
  }
}

export function countPendingDayEdits(scope?: DayQueueScope): number {
  const items = Object.values(readPendingDayEdits());
  if (!scope) return items.length;
  return items.filter((item) => itemMatchesScope(item, scope)).length;
}

export function getPendingQueueSummary(scope?: DayQueueScope): PendingQueueSummary {
  const items = Object.values(readPendingDayEdits())
    .filter((item) => itemMatchesScope(item, scope))
    .sort((a, b) => a.updatedAt.localeCompare(b.updatedAt));
  let pending = 0;
  let failed = 0;
  let conflict = 0;
  for (const item of items) {
    if (item.syncStatus === "conflict") conflict += 1;
    else if (item.syncStatus === "failed") failed += 1;
    else pending += 1;
  }
  return { total: items.length, pending, failed, conflict, items };
}

export function applyPendingEditsToTrip(trip: TripDetail, scope?: DayQueueScope): TripDetail {
  const queue = readPendingDayEdits();
  if (Object.keys(queue).length === 0) return trip;
  const effScope: DayQueueScope = scope ?? { originScope: "server" };
  let changed = false;
  const nextDays = trip.days.map((d) => {
    const draft = queue[makeKey(trip.id, d.id, effScope)];
    if (!draft) return d;
    changed = true;
    return {
      ...d,
      title: draft.title !== undefined ? draft.title : d.title,
      content_md: draft.content_md !== undefined ? draft.content_md : d.content_md,
      is_completed: draft.is_completed !== undefined ? draft.is_completed : d.is_completed,
    };
  });
  return changed ? { ...trip, days: nextDays } : trip;
}

function extractConflictSnapshot(rawDetail: unknown): ServerDayConflictSnapshot | null {
  if (!rawDetail || typeof rawDetail !== "object") return null;
  const obj = rawDetail as { server_day?: unknown };
  if (!obj.server_day || typeof obj.server_day !== "object") return null;
  const sd = obj.server_day as { title?: unknown; content_md?: unknown; updated_at?: unknown };
  if (typeof sd.title !== "string" || typeof sd.content_md !== "string") return null;
  return {
    title: sd.title,
    content_md: sd.content_md,
    updated_at: typeof sd.updated_at === "string" ? sd.updated_at : "",
  };
}

function updateQueueItemStatus(
  tripId: number,
  dayId: number,
  expectedUpdatedAt: string,
  status: "pending" | "failed" | "conflict",
  lastError: string | null,
  serverConflict: ServerDayConflictSnapshot | null = null
): void {
  const queue = readPendingDayEdits();
  const key = makeKey(tripId, dayId);
  const current = queue[key];
  if (!current || current.updatedAt !== expectedUpdatedAt) return;
  queue[key] = {
    ...current,
    syncStatus: status,
    lastError,
    serverConflict,
  };
  writePendingDayEdits(queue);
}

let inFlightFlush: Promise<FlushQueueResult> | null = null;

export async function flushPendingDayEdits(options?: {
  includeFailed?: boolean;
}): Promise<FlushQueueResult> {
  if (inFlightFlush) return inFlightFlush;
  const includeFailed = Boolean(options?.includeFailed);

  inFlightFlush = (async (): Promise<FlushQueueResult> => {
    const initial = readPendingDayEdits();
    // Security isolation: NEVER auto-flush edits created inside imported `#s=` / file snapshots
    // onto real backend server trips! Only flush edits originating from server mode.
    const entries = Object.values(initial)
      .filter((item) => (item.originScope || "server") === "server")
      .sort((a, b) => a.updatedAt.localeCompare(b.updatedAt));
    if (entries.length === 0) {
      return { synced: 0, failed: 0, conflicts: 0, authError: false, lastError: null };
    }

    let synced = 0;
    let failed = 0;
    let conflicts = 0;
    let authError = false;
    let lastError: string | null = null;

    for (const item of entries) {
      // Never auto-retry permanent 4xx rejections or unresolved conflicts unless explicitly retried
      if (item.syncStatus === "conflict") {
        conflicts += 1;
        continue;
      }
      if (item.syncStatus === "failed" && !includeFailed) {
        failed += 1;
        continue;
      }

      const payload: {
        title?: string;
        content_md?: string;
        is_completed?: boolean;
        expected_updated_at?: string;
      } = {};
      if (item.title !== undefined) payload.title = item.title;
      if (item.content_md !== undefined) payload.content_md = item.content_md;
      if (item.is_completed !== undefined) payload.is_completed = item.is_completed;
      if (item.baseUpdatedAt) payload.expected_updated_at = item.baseUpdatedAt;

      if (
        payload.title === undefined &&
        payload.content_md === undefined &&
        payload.is_completed === undefined
      ) {
        removePendingDayEdit(item.tripId, item.dayId);
        continue;
      }

      try {
        await api.updateDay(item.tripId, item.dayId, payload);
        // Only remove if no newer local edit superseded this entry while in flight
        const latest = getPendingDayEdit(item.tripId, item.dayId);
        if (!latest || latest.updatedAt === item.updatedAt) {
          removePendingDayEdit(item.tripId, item.dayId);
        }
        synced += 1;
      } catch (err) {
        if (err instanceof ApiError && err.status === 404) {
          // Day or trip was deleted remotely; drop stale draft cleanly
          removePendingDayEdit(item.tripId, item.dayId);
          continue;
        }
        if (err instanceof ApiError && err.status === 401) {
          // Preserve ALL drafts safely until the user signs back in!
          authError = true;
          failed += 1;
          lastError = err.message || "登录态已失效，重新登录后将自动同步本地草稿";
          break;
        }
        if (err instanceof ApiError && err.status === 409) {
          const snap = extractConflictSnapshot(err.rawDetail);
          updateQueueItemStatus(
            item.tripId,
            item.dayId,
            item.updatedAt,
            "conflict",
            err.message || "服务端已有更新版本的行程",
            snap
          );
          conflicts += 1;
          lastError = err.message;
          continue;
        }
        // Permanent 4xx client rejection (400/403/422 etc., excluding 408/429): stop infinite retries
        if (
          err instanceof ApiError &&
          err.status >= 400 &&
          err.status < 500 &&
          err.status !== 408 &&
          err.status !== 429
        ) {
          updateQueueItemStatus(
            item.tripId,
            item.dayId,
            item.updatedAt,
            "failed",
            err.message || `服务端拒绝了本次修改 (${err.status})`
          );
          failed += 1;
          lastError = err.message;
          continue;
        }
        // Transient network / 5xx error: keep as pending so next reconnect retries
        updateQueueItemStatus(
          item.tripId,
          item.dayId,
          item.updatedAt,
          "pending",
          (err as Error).message || "网络未就绪"
        );
        failed += 1;
        lastError = (err as Error).message || "同步失败";
      }
    }

    return { synced, failed, conflicts, authError, lastError };
  })();

  try {
    return await inFlightFlush;
  } finally {
    inFlightFlush = null;
  }
}

export async function forceOverwritePendingDayEdit(tripId: number, dayId: number): Promise<void> {
  const item = getPendingDayEdit(tripId, dayId);
  if (!item) return;
  const payload: { title?: string; content_md?: string; is_completed?: boolean } = {};
  if (item.title !== undefined) payload.title = item.title;
  if (item.content_md !== undefined) payload.content_md = item.content_md;
  if (item.is_completed !== undefined) payload.is_completed = item.is_completed;
  await api.updateDay(tripId, dayId, payload);
  const latest = getPendingDayEdit(tripId, dayId);
  if (!latest || latest.updatedAt === item.updatedAt) {
    removePendingDayEdit(tripId, dayId);
  }
}

export interface FlushLedgerQueueResult {
  syncedExpenses: number;
  syncedReceipts: number;
  failed: number;
  authError: boolean;
  lastError: string | null;
}

export async function flushPendingExpensesAndReceipts(
  tripId?: number
): Promise<FlushLedgerQueueResult> {
  let syncedExpenses = 0;
  let syncedReceipts = 0;
  let failed = 0;
  let authError = false;
  let lastError: string | null = null;

  // Security isolation: ONLY flush server-mode offline expenses & receipts to the backend REST API.
  // Items created inside imported `#s=` / file snapshots stay strictly isolated for manual Agent sync.
  const pendingExpenses = await listOfflineExpenses(tripId, { originScope: "server" });
  for (const exp of pendingExpenses) {
    const syncTag = `[sync:${exp.client_id}]`;
    const mergedNotes = exp.notes.includes(syncTag)
      ? exp.notes
      : `${exp.notes ? `${exp.notes} ` : ""}${syncTag}`.trim();
    try {
      await api.createExpense(exp.trip_id, {
        title: exp.title,
        amount: exp.amount,
        currency: exp.currency,
        category: exp.category,
        day_number: exp.day_number,
        paid_by: exp.paid_by,
        split_between: exp.split_between,
        is_booked: exp.is_booked,
        client_sync_id: exp.client_id,
        notes: mergedNotes,
      });
      await removeOfflineExpense(exp.client_id);
      syncedExpenses += 1;
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        authError = true;
        failed += 1;
        lastError = err.message || "登录态已失效，离线账单已安全保留在本地";
        return { syncedExpenses, syncedReceipts, failed, authError, lastError };
      }
      if (err instanceof ApiError && err.status === 404) {
        await removeOfflineExpense(exp.client_id);
        continue;
      }
      failed += 1;
      lastError = (err as Error).message || "离线账单同步失败";
    }
  }

  const pendingReceipts = await listOfflineReceiptBlobs(tripId, { originScope: "server" });
  for (const rec of pendingReceipts) {
    try {
      const file = new File([rec.blob], rec.file_name || "receipt.jpg", {
        type: rec.mime_type || rec.blob.type || "image/jpeg",
      });
      await api.uploadReceipt(rec.trip_id, file, {
        day_number: rec.day_number,
        uploaded_by: rec.uploaded_by,
        note: rec.note,
      });
      await removeOfflineReceiptBlob(rec.client_id);
      syncedReceipts += 1;
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        authError = true;
        failed += 1;
        lastError = err.message || "登录态已失效，离线小票已安全保留在本地";
        return { syncedExpenses, syncedReceipts, failed, authError, lastError };
      }
      if (err instanceof ApiError && err.status === 404) {
        await removeOfflineReceiptBlob(rec.client_id);
        continue;
      }
      failed += 1;
      lastError = (err as Error).message || "离线小票上传失败";
    }
  }

  return { syncedExpenses, syncedReceipts, failed, authError, lastError };
}
