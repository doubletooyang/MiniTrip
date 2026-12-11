import type { BricksConfig, BudgetSummary, Expense, PriceWatch, ProviderInfo, ReceiptPhoto, TripDetail, TripFxInfo } from "@/lib/api";

export interface StoredOfflineBundle {
  trip: TripDetail;
  expenses: Expense[];
  receipts: ReceiptPhoto[];
  budgetSummary: BudgetSummary | null;
  watches: PriceWatch[];
  providers: ProviderInfo[];
  fxInfo: TripFxInfo | null;
}

export interface StoredSnapshotRecord {
  id: string; // "latest" | `server_${tripId}` | `snap_${tripId}` | `snap_ext_${string}`
  tripId: number;
  updatedAt: string;
  source: "hash" | "file" | "server";
  tripFingerprint?: string | null;
  isolatedCopy?: boolean;
  bricks: BricksConfig | null;
  bundle: StoredOfflineBundle;
}

export interface PendingOfflineExpense {
  client_id: string;
  trip_id: number;
  origin_scope?: "server" | "snapshot";
  snapshot_key?: string | null;
  title: string;
  amount: number;
  currency: string;
  category: string;
  day_number: number | null;
  paid_by: string;
  split_between: string[];
  is_booked: boolean;
  notes: string;
  created_at: string;
}

export interface PendingOfflineReceipt {
  client_id: string;
  trip_id: number;
  origin_scope?: "server" | "snapshot";
  snapshot_key?: string | null;
  day_number: number | null;
  uploaded_by: string;
  note: string;
  file_name: string;
  mime_type: string;
  blob: Blob;
  created_at: string;
}

export interface QueueScopeFilter {
  originScope?: "server" | "snapshot";
  snapshotKey?: string | null;
}

const DB_NAME = "minitrip_offline_v1";
const DB_VERSION = 1;
const STORE_SNAPSHOTS = "snapshots";
const STORE_EXPENSES = "pendingExpenses";
const STORE_RECEIPTS = "pendingReceipts";

let dbPromise: Promise<IDBDatabase | null> | null = null;

function openDb(): Promise<IDBDatabase | null> {
  if (typeof window === "undefined" || typeof window.indexedDB === "undefined") {
    return Promise.resolve(null);
  }
  if (dbPromise) return dbPromise;

  dbPromise = new Promise<IDBDatabase | null>((resolve) => {
    try {
      const req = window.indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(STORE_SNAPSHOTS)) {
          db.createObjectStore(STORE_SNAPSHOTS, { keyPath: "id" });
        }
        if (!db.objectStoreNames.contains(STORE_EXPENSES)) {
          const expStore = db.createObjectStore(STORE_EXPENSES, { keyPath: "client_id" });
          expStore.createIndex("trip_id", "trip_id", { unique: false });
        }
        if (!db.objectStoreNames.contains(STORE_RECEIPTS)) {
          const recStore = db.createObjectStore(STORE_RECEIPTS, { keyPath: "client_id" });
          recStore.createIndex("trip_id", "trip_id", { unique: false });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => resolve(null);
      req.onblocked = () => resolve(null);
    } catch {
      resolve(null);
    }
  });

  return dbPromise;
}

function reqToPromise<T>(req: IDBRequest<T>): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export function generateClientId(prefix = "mt"): string {
  const rand =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID().replace(/-/g, "").slice(0, 12)
      : `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
  return `${prefix}_${rand}`;
}

export function makeSnapshotStorageKey(
  source: "hash" | "file" | "server",
  tripId: number,
  isolatedId?: string
): string {
  if (source === "server") return `server_${tripId}`;
  if (isolatedId) return `snap_ext_${isolatedId}`;
  return `snap_${tripId}`;
}

export async function saveSnapshotToIdb(
  record: Omit<StoredSnapshotRecord, "id"> & { id?: string },
  opts?: { updateLatest?: boolean }
): Promise<StoredSnapshotRecord> {
  const storageId = record.id || makeSnapshotStorageKey(record.source, record.tripId);
  const fullRecord: StoredSnapshotRecord = { ...record, id: storageId };
  const db = await openDb();
  if (!db) return fullRecord;
  try {
    const tx = db.transaction(STORE_SNAPSHOTS, "readwrite");
    const store = tx.objectStore(STORE_SNAPSHOTS);
    store.put(fullRecord);
    if (opts?.updateLatest !== false) {
      store.put({ ...fullRecord, id: "latest", _latestTargetId: storageId } as StoredSnapshotRecord & { _latestTargetId?: string });
    }
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
      tx.onabort = () => reject(tx.error);
    });
  } catch {
    // Graceful no-op in restricted browser contexts
  }
  return fullRecord;
}

export async function loadLatestSnapshotFromIdb(): Promise<StoredSnapshotRecord | null> {
  const db = await openDb();
  if (!db) return null;
  try {
    const tx = db.transaction(STORE_SNAPSHOTS, "readonly");
    const rec = (await reqToPromise(tx.objectStore(STORE_SNAPSHOTS).get("latest"))) as
      | (StoredSnapshotRecord & { _latestTargetId?: string })
      | undefined;
    if (!rec) return null;
    const realId =
      rec._latestTargetId ||
      makeSnapshotStorageKey(rec.source || "hash", rec.tripId);
    return { ...rec, id: realId };
  } catch {
    return null;
  }
}

export async function loadSnapshotByIdFromIdb(storageId: string): Promise<StoredSnapshotRecord | null> {
  const db = await openDb();
  if (!db) return null;
  try {
    const tx = db.transaction(STORE_SNAPSHOTS, "readonly");
    const rec = await reqToPromise(tx.objectStore(STORE_SNAPSHOTS).get(storageId));
    return (rec as StoredSnapshotRecord | undefined) || null;
  } catch {
    return null;
  }
}

export async function loadTripSnapshotFromIdb(tripId: number): Promise<StoredSnapshotRecord | null> {
  const db = await openDb();
  if (!db) return null;
  try {
    const tx = db.transaction(STORE_SNAPSHOTS, "readonly");
    const store = tx.objectStore(STORE_SNAPSHOTS);
    for (const key of [`snap_${tripId}`, `server_${tripId}`, `trip_${tripId}`]) {
      const rec = await reqToPromise(store.get(key));
      if (rec) return rec as StoredSnapshotRecord;
    }
    return null;
  } catch {
    return null;
  }
}

export async function listStoredSnapshotsFromIdb(): Promise<StoredSnapshotRecord[]> {
  const db = await openDb();
  if (!db) return [];
  try {
    const tx = db.transaction(STORE_SNAPSHOTS, "readonly");
    const all = (await reqToPromise(tx.objectStore(STORE_SNAPSHOTS).getAll())) as StoredSnapshotRecord[];
    return all
      .filter((r) => r && r.id !== "latest" && r.bundle?.trip)
      .sort((a, b) => (b.updatedAt || "").localeCompare(a.updatedAt || ""));
  } catch {
    return [];
  }
}

function matchesScopeFilter(
  item: { origin_scope?: "server" | "snapshot"; snapshot_key?: string | null },
  filter?: QueueScopeFilter
): boolean {
  if (!filter) return true;
  const scope = item.origin_scope || "server";
  if (filter.originScope && scope !== filter.originScope) return false;
  if (filter.originScope === "snapshot" && filter.snapshotKey !== undefined) {
    return (item.snapshot_key || null) === (filter.snapshotKey || null);
  }
  return true;
}

export async function saveOfflineExpense(item: PendingOfflineExpense): Promise<void> {
  const db = await openDb();
  if (!db) return;
  try {
    const tx = db.transaction(STORE_EXPENSES, "readwrite");
    tx.objectStore(STORE_EXPENSES).put(item);
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    // ignore
  }
}

export async function listOfflineExpenses(
  tripId?: number,
  filter?: QueueScopeFilter
): Promise<PendingOfflineExpense[]> {
  const db = await openDb();
  if (!db) return [];
  try {
    const tx = db.transaction(STORE_EXPENSES, "readonly");
    const store = tx.objectStore(STORE_EXPENSES);
    const items = (
      tripId !== undefined
        ? await reqToPromise(store.index("trip_id").getAll(tripId))
        : await reqToPromise(store.getAll())
    ) as PendingOfflineExpense[];
    return items
      .filter((item) => matchesScopeFilter(item, filter))
      .sort((a, b) => b.created_at.localeCompare(a.created_at));
  } catch {
    return [];
  }
}

export async function removeOfflineExpense(clientId: string): Promise<void> {
  const db = await openDb();
  if (!db) return;
  try {
    const tx = db.transaction(STORE_EXPENSES, "readwrite");
    tx.objectStore(STORE_EXPENSES).delete(clientId);
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    // ignore
  }
}

export async function saveOfflineReceiptBlob(item: PendingOfflineReceipt): Promise<void> {
  const db = await openDb();
  if (!db) return;
  try {
    const tx = db.transaction(STORE_RECEIPTS, "readwrite");
    tx.objectStore(STORE_RECEIPTS).put(item);
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    // ignore
  }
}

export async function listOfflineReceiptBlobs(
  tripId?: number,
  filter?: QueueScopeFilter
): Promise<PendingOfflineReceipt[]> {
  const db = await openDb();
  if (!db) return [];
  try {
    const tx = db.transaction(STORE_RECEIPTS, "readonly");
    const store = tx.objectStore(STORE_RECEIPTS);
    const items = (
      tripId !== undefined
        ? await reqToPromise(store.index("trip_id").getAll(tripId))
        : await reqToPromise(store.getAll())
    ) as PendingOfflineReceipt[];
    return items
      .filter((item) => matchesScopeFilter(item, filter))
      .sort((a, b) => b.created_at.localeCompare(a.created_at));
  } catch {
    return [];
  }
}

export async function removeOfflineReceiptBlob(clientId: string): Promise<void> {
  const db = await openDb();
  if (!db) return;
  try {
    const tx = db.transaction(STORE_RECEIPTS, "readwrite");
    tx.objectStore(STORE_RECEIPTS).delete(clientId);
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    // ignore
  }
}

export async function deleteSnapshotFromIdb(storageId: string, tripId?: number): Promise<StoredSnapshotRecord[]> {
  const db = await openDb();
  if (!db) return [];
  try {
    const tx = db.transaction([STORE_SNAPSHOTS, STORE_EXPENSES, STORE_RECEIPTS], "readwrite");
    const snapStore = tx.objectStore(STORE_SNAPSHOTS);
    snapStore.delete(storageId);

    const allSnaps = (await reqToPromise(snapStore.getAll())) as Array<
      StoredSnapshotRecord & { _latestTargetId?: string }
    >;
    const remaining = allSnaps
      .filter((r) => r && r.id !== "latest" && r.id !== storageId && r.bundle?.trip)
      .sort((a, b) => (b.updatedAt || "").localeCompare(a.updatedAt || ""));

    const latestRec = allSnaps.find((r) => r && r.id === "latest");
    if (latestRec && (latestRec._latestTargetId === storageId || (tripId !== undefined && latestRec.tripId === tripId))) {
      if (remaining.length > 0) {
        snapStore.put({ ...remaining[0], id: "latest", _latestTargetId: remaining[0].id });
      } else {
        snapStore.delete("latest");
      }
    }

    const expStore = tx.objectStore(STORE_EXPENSES);
    const allExps = (await reqToPromise(expStore.getAll())) as PendingOfflineExpense[];
    for (const e of allExps) {
      if (e.origin_scope === "snapshot" && e.snapshot_key === storageId) {
        expStore.delete(e.client_id);
      }
    }

    const recStore = tx.objectStore(STORE_RECEIPTS);
    const allRecs = (await reqToPromise(recStore.getAll())) as PendingOfflineReceipt[];
    for (const r of allRecs) {
      if (r.origin_scope === "snapshot" && r.snapshot_key === storageId) {
        recStore.delete(r.client_id);
      }
    }

    await new Promise<void>((resolve) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
    });
    return remaining;
  } catch {
    return [];
  }
}

export async function clearServerSnapshotsFromIdb(): Promise<void> {
  const db = await openDb();
  if (!db) return;
  try {
    const tx = db.transaction(STORE_SNAPSHOTS, "readwrite");
    const store = tx.objectStore(STORE_SNAPSHOTS);
    const all = (await reqToPromise(store.getAll())) as Array<
      StoredSnapshotRecord & { _latestTargetId?: string }
    >;
    for (const rec of all) {
      if (!rec) continue;
      if (rec.source === "server" || rec.id.startsWith("server_")) {
        store.delete(rec.id);
      } else if (rec.id === "latest" && (rec._latestTargetId || "").startsWith("server_")) {
        store.delete("latest");
      }
    }
    await new Promise<void>((resolve) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
    });
  } catch {
    // ignore
  }
}

export async function clearAllIdbData(): Promise<void> {
  const db = await openDb();
  if (!db) return;
  try {
    const tx = db.transaction([STORE_SNAPSHOTS, STORE_EXPENSES, STORE_RECEIPTS], "readwrite");
    tx.objectStore(STORE_SNAPSHOTS).clear();
    tx.objectStore(STORE_EXPENSES).clear();
    tx.objectStore(STORE_RECEIPTS).clear();
    await new Promise<void>((resolve) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
    });
  } catch {
    // ignore
  }
}
