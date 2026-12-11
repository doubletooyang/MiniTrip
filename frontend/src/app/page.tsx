"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import dynamic from "next/dynamic";
import {
  CalendarDays,
  Map as MapIcon,
  Radar,
  Wallet,
  Bell,
  Plus,
  CheckCircle2,
  Circle,
  Archive,
  Camera,
  GripVertical,
  Trash2,
  Lock,
  LogOut,
  WifiOff,
  CloudOff,
  RefreshCw,
  Smartphone,
  Share2,
  Upload,
  Copy,
  Check,
  X,
} from "lucide-react";
import {
  api,
  ApiError,
  BricksConfig,
  BudgetSummary,
  Expense,
  PriceWatch,
  ProviderInfo,
  ReceiptPhoto,
  setSnapshotReadOnlyGuard,
  TripDetail,
  TripFxInfo,
  TripSummary,
  VersionStatus,
} from "@/lib/api";
import {
  applyPendingEditsToTrip,
  clearPendingDayEdits,
  countPendingDayEdits,
  enqueuePendingDayEdit,
  flushPendingDayEdits,
  flushPendingExpensesAndReceipts,
  getPendingQueueSummary,
  readPendingDayEdits,
  removePendingDayEdit,
} from "@/lib/offlineQueue";
import {
  clearServerSnapshotsFromIdb,
  deleteSnapshotFromIdb,
  generateClientId,
  listOfflineExpenses,
  listOfflineReceiptBlobs,
  listStoredSnapshotsFromIdb,
  loadLatestSnapshotFromIdb,
  loadSnapshotByIdFromIdb,
  loadTripSnapshotFromIdb,
  makeSnapshotStorageKey,
  PendingOfflineExpense,
  PendingOfflineReceipt,
  removeOfflineExpense,
  removeOfflineReceiptBlob,
  saveOfflineExpense,
  saveOfflineReceiptBlob,
  saveSnapshotToIdb,
  StoredSnapshotRecord,
} from "@/lib/idbStore";
import {
  buildAgentSyncPayload,
  computeLocalBudgetSummary,
  decodeSnapshotToken,
  hydrateOfflineSnapshot,
  RawOfflineSnapshot,
} from "@/lib/snapshotCodec";
import { compressReceiptImage, shareReceiptFilesToAgent } from "@/lib/imageCompress";
import { LangContext, resolveAppLang, tr } from "@/lib/i18n";
import ItineraryView from "@/components/ItineraryView";
import type { OfflineExpenseDraftInput } from "@/components/BudgetPanel";

const MapPanel = dynamic(() => import("@/components/MapPanel"), { ssr: false });
const PriceRadarPanel = dynamic(() => import("@/components/PriceRadarPanel"), { ssr: false });
const BudgetPanel = dynamic(() => import("@/components/BudgetPanel"), { ssr: false });
const SettingsModal = dynamic(() => import("@/components/SettingsModal"), { ssr: false });
const PhonePairModal = dynamic(() => import("@/components/PhonePairModal"), { ssr: false });

type ActiveTab = "itinerary" | "map" | "radar" | "budget";

const NAV_ITEMS: {
  id: ActiveTab;
  label: string;
  zhLabel: string;
  icon: React.ComponentType<{ className?: string }>;
}[] = [
  { id: "itinerary", label: "Itinerary", zhLabel: "行程", icon: CalendarDays },
  { id: "map", label: "Map", zhLabel: "地图", icon: MapIcon },
  { id: "radar", label: "Monitor", zhLabel: "监控", icon: Radar },
  { id: "budget", label: "Ledger", zhLabel: "账本", icon: Wallet },
];

const OFFLINE_CACHE_KEY = "minitrip_offline_cache_v1";

interface OfflineTripBundle {
  trip: TripDetail;
  expenses: Expense[];
  receipts: ReceiptPhoto[];
  budgetSummary: BudgetSummary | null;
  watches: PriceWatch[];
  providers: ProviderInfo[];
  fxInfo: TripFxInfo | null;
}

interface OfflineCachePayload {
  updatedAt: string;
  bricks: BricksConfig | null;
  trips: TripSummary[];
  activeTripId: number | null;
  bundles: Record<string, OfflineTripBundle>;
}

function readOfflineCache(): OfflineCachePayload | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem(OFFLINE_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as OfflineCachePayload;
    if (!parsed || typeof parsed !== "object" || !Array.isArray(parsed.trips)) return null;
    return parsed;
  } catch {
    return null;
  }
}

function writeOfflineCache(updater: (prev: OfflineCachePayload) => OfflineCachePayload): void {
  if (typeof window === "undefined") return;
  try {
    const prev: OfflineCachePayload = readOfflineCache() || {
      updatedAt: new Date().toISOString(),
      bricks: null,
      trips: [],
      activeTripId: null,
      bundles: {},
    };
    const next = updater(prev);
    next.updatedAt = new Date().toISOString();
    window.localStorage.setItem(OFFLINE_CACHE_KEY, JSON.stringify(next));
  } catch {
    // Ignore storage quota or private-mode errors gracefully
  }
}

function clearOfflineCacheAndSw(clearDrafts = false): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.removeItem(OFFLINE_CACHE_KEY);
  } catch {
    // ignore
  }
  // Always purge server-cached trips from IndexedDB on 401/Logout so protected backend data
  // cannot be read offline without authentication, while keeping user-imported `#s=` snapshots intact.
  void clearServerSnapshotsFromIdb();
  // Only discard server-mode unsynced offline edits on explicit user Logout; NEVER wipe `#s=` snapshot drafts!
  if (clearDrafts) {
    clearPendingDayEdits({ originScope: "server" });
  }
  try {
    if ("caches" in window) {
      window.caches.keys().then((keys) => {
        keys.forEach((k) => {
          if (k.startsWith("minitrip-pwa-")) {
            window.caches.delete(k).catch(() => {});
          }
        });
      }).catch(() => {});
    }
  } catch {
    // ignore
  }
}

export default function MiniTripWorkspace() {
  const [bricks, setBricks] = useState<BricksConfig | null>(null);
  const [trips, setTrips] = useState<TripSummary[]>([]);
  const [activeTripId, setActiveTripId] = useState<number | null>(null);
  const [trip, setTrip] = useState<TripDetail | null>(null);
  const [selectedDayId, setSelectedDayId] = useState<number | null>(null);
  const [activeTab, setActiveTab] = useState<ActiveTab>("itinerary");

  const [expenses, setExpenses] = useState<Expense[]>([]);
  const [receipts, setReceipts] = useState<ReceiptPhoto[]>([]);
  const [budgetSummary, setBudgetSummary] = useState<BudgetSummary | null>(null);
  const [watches, setWatches] = useState<PriceWatch[]>([]);
  const [providers, setProviders] = useState<ProviderInfo[]>([]);
  const [fxInfo, setFxInfo] = useState<TripFxInfo | null>(null);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [authRequired, setAuthRequired] = useState(false);
  const [authLocked, setAuthLocked] = useState(false);
  const [trustedLocal, setTrustedLocal] = useState(false);
  const [canPairPhone, setCanPairPhone] = useState(false);
  const [passwordLoginEnabled, setPasswordLoginEnabled] = useState(false);
  const [authTokenInput, setAuthTokenInput] = useState("");
  const [authError, setAuthError] = useState<string | null>(null);
  const [authSubmitting, setAuthSubmitting] = useState(false);
  const [showPhonePair, setShowPhonePair] = useState(false);
  const [isOffline, setIsOffline] = useState(false);
  const [isSnapshotMode, setIsSnapshotMode] = useState(false);
  const [activeSnapshotKey, setActiveSnapshotKey] = useState<string | null>(null);
  const [activeSnapshotRecord, setActiveSnapshotRecord] = useState<StoredSnapshotRecord | null>(null);
  const [storedSnapshots, setStoredSnapshots] = useState<StoredSnapshotRecord[]>([]);
  const [pendingSnapshotConflict, setPendingSnapshotConflict] = useState<{
    raw: RawOfflineSnapshot;
    source: "hash" | "file";
    incoming: ReturnType<typeof hydrateOfflineSnapshot>;
    existingTitle: string;
    existingDest: string;
    existingDates: string;
    existingSource: "server" | "hash" | "file";
  } | null>(null);
  const [noBackendLanding, setNoBackendLanding] = useState(false);
  const [offlineSyncedAt, setOfflineSyncedAt] = useState<string | null>(null);
  const [pendingEditCount, setPendingEditCount] = useState(0);
  const [pendingOfflineExpenses, setPendingOfflineExpenses] = useState<PendingOfflineExpense[]>([]);
  const [pendingOfflineReceipts, setPendingOfflineReceipts] = useState<
    Array<PendingOfflineReceipt & { objectUrl: string }>
  >([]);
  const [syncingOfflineEdits, setSyncingOfflineEdits] = useState(false);
  const [showSyncModal, setShowSyncModal] = useState(false);
  const [syncModalText, setSyncModalText] = useState("");
  const [syncChangeCount, setSyncChangeCount] = useState(0);
  const [syncCopied, setSyncCopied] = useState(false);
  const [pasteSnapshotInput, setPasteSnapshotInput] = useState("");
  const [pasteSnapshotError, setPasteSnapshotError] = useState<string | null>(null);
  const [versionInfo, setVersionInfo] = useState<VersionStatus | null>(null);
  const [dismissedOptionalVer, setDismissedOptionalVer] = useState<string | null>(null);
  const [quickToast, setQuickToast] = useState<string | null>(null);
  const [draggingDayId, setDraggingDayId] = useState<number | null>(null);
  const [dragOverDayId, setDragOverDayId] = useState<number | null>(null);
  const mobileStripRef = React.useRef<HTMLDivElement | null>(null);
  const stripPanRef = React.useRef<{ active: boolean; moved: boolean; startX: number; startScroll: number }>({
    active: false,
    moved: false,
    startX: 0,
    startScroll: 0,
  });
  const suppressStripClickUntilRef = React.useRef<number>(0);
  const touchReorderRef = React.useRef<{ active: boolean; sourceId: number | null; targetId: number | null }>({
    active: false,
    sourceId: null,
    targetId: null,
  });

  const [showSettings, setShowSettings] = useState(false);
  const [showDeleteTrip, setShowDeleteTrip] = useState(false);
  const [deletingTrip, setDeletingTrip] = useState(false);
  const [offlineBannerDismissed, setOfflineBannerDismissed] = useState(false);

  const lang = useMemo(() => resolveAppLang(bricks), [bricks]);
  const t = useCallback((en: string, zh: string) => tr(lang, en, zh), [lang]);

  useEffect(() => {
    if (typeof document !== "undefined") {
      document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
    }
  }, [lang]);

  const receiptObjectUrlsRef = React.useRef<string[]>([]);

  const replacePendingOfflineReceipts = useCallback((rawList: PendingOfflineReceipt[]) => {
    for (const u of receiptObjectUrlsRef.current) {
      URL.revokeObjectURL(u);
    }
    const next = rawList.map((item) => {
      const objectUrl = URL.createObjectURL(item.blob);
      return { ...item, objectUrl };
    });
    receiptObjectUrlsRef.current = next.map((x) => x.objectUrl);
    setPendingOfflineReceipts(next);
  }, []);

  useEffect(() => {
    return () => {
      for (const u of receiptObjectUrlsRef.current) {
        URL.revokeObjectURL(u);
      }
      receiptObjectUrlsRef.current = [];
    };
  }, []);

  const mergeExpensesForSummary = useCallback(
    (baseExpenses: Expense[], pending: PendingOfflineExpense[]): Expense[] => {
      const synthetic: Expense[] = pending.map((p, idx) => ({
        id: -(idx + 1),
        trip_id: p.trip_id,
        day_number: p.day_number,
        category: p.category,
        title: p.title,
        amount: p.amount,
        currency: p.currency,
        paid_by: p.paid_by,
        split_between: p.split_between,
        split_shares: {},
        amount_in_base: p.amount,
        is_booked: p.is_booked,
        receipt_id: null,
        receipt_image_url: null,
        notes: p.notes,
        created_at: p.created_at,
      }));
      return [...synthetic, ...baseExpenses];
    },
    []
  );

  const hydrateOfflineQueuesForTrip = useCallback(
    async (
      tripObj: TripDetail,
      baseExpenses: Expense[],
      fallbackSummary: BudgetSummary | null,
      forceLocalSummary: boolean,
      scopeFilter?: { originScope: "server" | "snapshot"; snapshotKey?: string | null }
    ) => {
      const effectiveFilter = scopeFilter ?? { originScope: "server" as const };
      const [offExps, offRecs] = await Promise.all([
        listOfflineExpenses(tripObj.id, effectiveFilter),
        listOfflineReceiptBlobs(tripObj.id, effectiveFilter),
      ]);
      setPendingOfflineExpenses(offExps);
      replacePendingOfflineReceipts(offRecs);
      if (forceLocalSummary || offExps.length > 0 || !fallbackSummary) {
        setBudgetSummary(
          computeLocalBudgetSummary(tripObj, mergeExpensesForSummary(baseExpenses, offExps))
        );
      } else {
        setBudgetSummary(fallbackSummary);
      }
    },
    [mergeExpensesForSummary, replacePendingOfflineReceipts]
  );

  const enterSnapshotRecord = useCallback(
    async (rec: StoredSnapshotRecord, keepSelectedDayId?: number | null) => {
      const recLang = resolveAppLang(rec.bricks ?? bricks);
      const isoSuffix = tr(recLang, " (Isolated Copy)", "（独立副本）");
      const snapScope = { originScope: "snapshot" as const, snapshotKey: rec.id };
      const mergedTrip = applyPendingEditsToTrip(rec.bundle.trip, snapScope);
      const storedList = await listStoredSnapshotsFromIdb();
      setStoredSnapshots(storedList);
      const summaryList: TripSummary[] = storedList.map((s) => {
        const tripItem = s.bundle.trip;
        return {
          id: tripItem.id,
          title: s.isolatedCopy ? `${tripItem.title}${isoSuffix}` : tripItem.title,
          destination: tripItem.destination,
          start_date: tripItem.start_date,
          end_date: tripItem.end_date,
          base_currency: tripItem.base_currency,
          local_currency: tripItem.local_currency ?? null,
          total_budget: tripItem.total_budget,
          summary_md: tripItem.summary_md,
          map_provider: tripItem.map_provider,
          map_url: tripItem.map_url,
          members: tripItem.members,
          day_count: tripItem.days.length,
          completed_day_count: tripItem.days.filter((d) => d.is_completed).length,
          active_watch_count: (s.bundle.watches || []).filter((w) => w.is_active).length,
          pending_receipt_count: 0,
        };
      });
      if (!summaryList.some((x) => x.id === mergedTrip.id)) {
        summaryList.unshift({
          id: mergedTrip.id,
          title: rec.isolatedCopy ? `${mergedTrip.title}${isoSuffix}` : mergedTrip.title,
          destination: mergedTrip.destination,
          start_date: mergedTrip.start_date,
          end_date: mergedTrip.end_date,
          base_currency: mergedTrip.base_currency,
          local_currency: mergedTrip.local_currency ?? null,
          total_budget: mergedTrip.total_budget,
          summary_md: mergedTrip.summary_md,
          map_provider: mergedTrip.map_provider,
          map_url: mergedTrip.map_url,
          members: mergedTrip.members,
          day_count: mergedTrip.days.length,
          completed_day_count: mergedTrip.days.filter((d) => d.is_completed).length,
          active_watch_count: (rec.bundle.watches || []).filter((w) => w.is_active).length,
          pending_receipt_count: 0,
        });
      }

      if (rec.bricks) setBricks(rec.bricks);
      setTrips(summaryList);
      setActiveTripId(mergedTrip.id);
      setActiveSnapshotKey(rec.id);
      setActiveSnapshotRecord(rec);
      setTrip(mergedTrip);
      setExpenses(rec.bundle.expenses || []);
      setReceipts(rec.bundle.receipts || []);
      setWatches(rec.bundle.watches || []);
      setProviders(rec.bundle.providers || []);
      setFxInfo(rec.bundle.fxInfo || null);
      setIsSnapshotMode(true);
      setSnapshotReadOnlyGuard(true);
      setNoBackendLanding(false);
      setIsOffline(true);
      setAuthLocked(false);
      setError(null);
      setOfflineSyncedAt(rec.updatedAt || null);
      setPendingEditCount(countPendingDayEdits(snapScope));
      await hydrateOfflineQueuesForTrip(
        mergedTrip,
        rec.bundle.expenses || [],
        rec.bundle.budgetSummary || null,
        true,
        snapScope
      );
      if (mergedTrip.days.length > 0) {
        const stillExists =
          keepSelectedDayId && mergedTrip.days.some((d) => d.id === keepSelectedDayId);
        setSelectedDayId(stillExists ? keepSelectedDayId! : mergedTrip.days[0].id);
      } else {
        setSelectedDayId(null);
      }
    },
    [bricks, hydrateOfflineQueuesForTrip]
  );

  const loadTripBundle = useCallback(async (tripId: number, keepSelectedDayId?: number | null) => {
    const serverScope = { originScope: "server" as const };
    const [detail, expList, recList, budSum, watchList, provRes, fxRes] = await Promise.all([
      api.getTrip(tripId),
      api.listExpenses(tripId),
      api.listReceipts(tripId),
      api.getBudgetSummary(tripId),
      api.listWatches(tripId),
      api.listProviders(),
      api.getTripFxRate(tripId).catch(() => null),
    ]);
    const mergedDetail = applyPendingEditsToTrip(detail, serverScope);
    setTrip(mergedDetail);
    setExpenses(expList);
    setReceipts(recList);
    setWatches(watchList);
    setProviders(provRes.providers);
    setFxInfo(fxRes);
    setIsSnapshotMode(false);
    setSnapshotReadOnlyGuard(false);
    setActiveSnapshotKey(null);
    setActiveSnapshotRecord(null);
    setNoBackendLanding(false);
    setOfflineSyncedAt(null);
    setPendingEditCount(countPendingDayEdits(serverScope));
    await hydrateOfflineQueuesForTrip(mergedDetail, expList, budSum, false, serverScope);

    const bundleObj = {
      trip: mergedDetail,
      expenses: expList,
      receipts: recList,
      budgetSummary: budSum,
      watches: watchList,
      providers: provRes.providers,
      fxInfo: fxRes,
    };

    writeOfflineCache((prev) => ({
      ...prev,
      activeTripId: tripId,
      bundles: {
        ...prev.bundles,
        [String(tripId)]: bundleObj,
      },
    }));
    void saveSnapshotToIdb({
      id: makeSnapshotStorageKey("server", tripId),
      tripId,
      updatedAt: new Date().toISOString(),
      source: "server",
      isolatedCopy: false,
      bricks: bricks,
      bundle: bundleObj,
    });

    if (mergedDetail.days.length > 0) {
      const stillExists = keepSelectedDayId && mergedDetail.days.some((d) => d.id === keepSelectedDayId);
      setSelectedDayId(stillExists ? keepSelectedDayId! : mergedDetail.days[0].id);
    } else {
      setSelectedDayId(null);
    }
  }, [bricks, hydrateOfflineQueuesForTrip]);

  const commitImportedSnapshot = useCallback(
    async (
      hydrated: ReturnType<typeof hydrateOfflineSnapshot>,
      source: "hash" | "file",
      mode: "replace_snapshot" | "isolated_copy"
    ) => {
      const isolated = mode === "isolated_copy";
      const storageKey = isolated
        ? makeSnapshotStorageKey(source, hydrated.bundle.trip.id, generateClientId("copy"))
        : makeSnapshotStorageKey(source, hydrated.bundle.trip.id);
      const saved = await saveSnapshotToIdb({
        id: storageKey,
        tripId: hydrated.bundle.trip.id,
        updatedAt: hydrated.exportedAt,
        source,
        tripFingerprint: hydrated.tripFingerprint,
        isolatedCopy: isolated,
        bricks: hydrated.bricks,
        bundle: hydrated.bundle,
      });
      // H3: When replacing an existing snapshot with a refreshed Agent link, purge stale localStorage
      // day drafts older than or equal to the incoming snapshot's `exportedAt` (and already-merged expenses)
      // so stale local drafts never silently overwrite freshly synced Agent edits!
      if (!isolated) {
        const incomingTs = Date.parse(hydrated.exportedAt || "");
        const allDrafts = readPendingDayEdits();
        for (const de of Object.values(allDrafts)) {
          if (
            de.originScope === "snapshot" &&
            de.snapshotKey === storageKey &&
            de.tripId === hydrated.bundle.trip.id
          ) {
            const draftTs = Date.parse(de.updatedAt || "");
            if (!Number.isFinite(incomingTs) || !Number.isFinite(draftTs) || draftTs <= incomingTs) {
              removePendingDayEdit(de.tripId, de.dayId, {
                originScope: "snapshot",
                snapshotKey: storageKey,
              });
            }
          }
        }
        const incomingNotesBlob = (hydrated.bundle.expenses || [])
          .map((e) => e.notes || "")
          .join("\n");
        const snapOffExps = await listOfflineExpenses(hydrated.bundle.trip.id, {
          originScope: "snapshot",
          snapshotKey: storageKey,
        });
        for (const pe of snapOffExps) {
          if (incomingNotesBlob.includes(`[sync:${pe.client_id}]`)) {
            await removeOfflineExpense(pe.client_id);
          }
        }
      }
      await enterSnapshotRecord(saved, null);
    },
    [enterSnapshotRecord]
  );

  const importRawSnapshot = useCallback(
    async (raw: RawOfflineSnapshot, source: "hash" | "file"): Promise<"imported" | "conflict"> => {
      const hydrated = hydrateOfflineSnapshot(raw);
      const incomingTrip = hydrated.bundle.trip;
      const existingList = await listStoredSnapshotsFromIdb();
      const cached = readOfflineCache();

      // Detect any existing local trip sharing the same numeric `trip.id` (server cache OR prior snapshot)
      const existingServer = existingList.find(
        (r) => r.source === "server" && r.tripId === incomingTrip.id
      );
      const cachedServerBundle = cached?.bundles?.[String(incomingTrip.id)];
      const existingSnap = existingList.find(
        (r) => r.id === `snap_${incomingTrip.id}` || r.id === `trip_${incomingTrip.id}`
      );

      const collidingServerTrip = existingServer?.bundle?.trip || cachedServerBundle?.trip || null;
      const collidingSnapTrip = existingSnap?.bundle?.trip || null;

      // Only allow silent update when refreshing the EXACT same previously imported snapshot
      // (matching non-empty fingerprint + same title) and NO differently titled server trip collides.
      const sameExistingSnap =
        Boolean(existingSnap) &&
        Boolean(hydrated.tripFingerprint) &&
        existingSnap?.tripFingerprint === hydrated.tripFingerprint &&
        collidingSnapTrip?.title === incomingTrip.title;

      const serverTripDiffers =
        Boolean(collidingServerTrip) &&
        (collidingServerTrip!.title !== incomingTrip.title ||
          (collidingServerTrip!.destination || "") !== (incomingTrip.destination || ""));

      if (collidingServerTrip && (serverTripDiffers || !sameExistingSnap)) {
        setPendingSnapshotConflict({
          raw,
          source,
          incoming: hydrated,
          existingTitle: collidingServerTrip.title,
          existingDest: collidingServerTrip.destination || "",
          existingDates: [collidingServerTrip.start_date, collidingServerTrip.end_date]
            .filter(Boolean)
            .join(" ~ "),
          existingSource: "server",
        });
        return "conflict";
      }

      if (existingSnap && !sameExistingSnap) {
        setPendingSnapshotConflict({
          raw,
          source,
          incoming: hydrated,
          existingTitle: collidingSnapTrip?.title || t(`Trip #${incomingTrip.id}`, `行程 #${incomingTrip.id}`),
          existingDest: collidingSnapTrip?.destination || "",
          existingDates: [collidingSnapTrip?.start_date, collidingSnapTrip?.end_date]
            .filter(Boolean)
            .join(" ~ "),
          existingSource: existingSnap.source,
        });
        return "conflict";
      }

      await commitImportedSnapshot(hydrated, source, "replace_snapshot");
      return "imported";
    },
    [commitImportedSnapshot, t]
  );

  const bootstrap = useCallback(async () => {
    setLoading(true);
    setError(null);
    setPendingEditCount(countPendingDayEdits({ originScope: "server" }));
    try {
      // Priority 1: Zero-Server `#s=v1.<deflate-raw>` offline pocket link (NEVER hits any backend!)
      if (typeof window !== "undefined" && window.location.hash) {
        const hashRaw = window.location.hash.replace(/^#/, "");
        const hashParams = new URLSearchParams(hashRaw);
        const snapToken = hashParams.get("s");
        if (snapToken) {
          window.history.replaceState(null, "", window.location.pathname + window.location.search);
          try {
            const decoded = await decodeSnapshotToken(snapToken);
            const snapLang = resolveAppLang((decoded.bricks as BricksConfig | null) ?? bricks);
            const outcome = await importRawSnapshot(decoded, "hash");
            if (outcome === "imported") {
              setQuickToast(
                tr(
                  snapLang,
                  "✅ Offline pocket trip opened (view, check off & log expenses anytime, even offline)",
                  "✅ 已打开离线口袋行程（断网也可随时看攻略、打钩与记账）"
                )
              );
              setTimeout(() => setQuickToast(null), 3600);
              setLoading(false);
              return;
            }
            // Conflict detected: keep existing local view visible behind the confirmation dialog!
          } catch (snapErr) {
            setError(
              t(
                `Failed to parse offline trip link: ${(snapErr as Error).message}`,
                `离线行程链接解析失败：${(snapErr as Error).message}`
              )
            );
            setLoading(false);
            return;
          }
        }

        // Priority 2: Auto-claim one-time `#pair=<code...>` fragment from phone QR scan
        const pairCode = hashParams.get("pair");
        if (pairCode) {
          window.history.replaceState(null, "", window.location.pathname + window.location.search);
          try {
            await api.claimPhonePair(pairCode);
            setAuthError(null);
            setQuickToast(
              t(
                "✅ Phone paired — signed in for 30 days",
                "✅ 手机配对成功，已为你记住 30 天免登录"
              )
            );
            setTimeout(() => setQuickToast(null), 3400);
          } catch (pairErr) {
            setAuthError(
              (pairErr as Error).message ||
                t(
                  "Pairing link expired or already used. Please scan a new QR code on your computer.",
                  "配对链接已失效或已使用，请在电脑端重新扫码"
                )
            );
          }
        }
      }

      const auth = await api.authStatus().catch(() => null);
      if (auth) {
        setAuthRequired(Boolean(auth.auth_required));
        setTrustedLocal(Boolean(auth.trusted_local));
        setCanPairPhone(Boolean(auth.can_pair_phone));
        setPasswordLoginEnabled(Boolean(auth.password_login_enabled));
      }
      if (auth && auth.auth_required && !auth.authenticated) {
        clearOfflineCacheAndSw(false);
        setPendingEditCount(countPendingDayEdits({ originScope: "server" }));
        setAuthLocked(true);
        setLoading(false);
        return;
      }
      setAuthLocked(false);

      // Flush ONLY server-origin offline-queued edits, expenses & receipts BEFORE fetching canonical server data.
      // Edits created inside imported `#s=` / file snapshots NEVER auto-flush onto real server trips!
      const serverScope = { originScope: "server" as const };
      const [queuedExps, queuedRecs] = await Promise.all([
        listOfflineExpenses(undefined, serverScope),
        listOfflineReceiptBlobs(undefined, serverScope),
      ]);
      if (countPendingDayEdits(serverScope) > 0 || queuedExps.length > 0 || queuedRecs.length > 0) {
        setSyncingOfflineEdits(true);
        try {
          const [flushRes, ledgerRes] = await Promise.all([
            flushPendingDayEdits(),
            flushPendingExpensesAndReceipts(),
          ]);
          setPendingEditCount(countPendingDayEdits(serverScope));
          if (flushRes.authError || ledgerRes.authError) {
            clearOfflineCacheAndSw(false);
            setAuthRequired(true);
            setAuthLocked(true);
            setLoading(false);
            return;
          }
          const syncedParts: string[] = [];
          if (flushRes.synced > 0) {
            syncedParts.push(t(`${flushRes.synced} day edit(s)`, `${flushRes.synced} 处行程修改`));
          }
          if (ledgerRes.syncedExpenses > 0) {
            syncedParts.push(
              t(`${ledgerRes.syncedExpenses} offline expense(s)`, `${ledgerRes.syncedExpenses} 笔离线账单`)
            );
          }
          if (ledgerRes.syncedReceipts > 0) {
            syncedParts.push(
              t(`${ledgerRes.syncedReceipts} receipt(s)`, `${ledgerRes.syncedReceipts} 张小票`)
            );
          }
          if (flushRes.conflicts > 0) {
            setQuickToast(
              t(
                `⚠️ ${flushRes.conflicts} offline edit(s) conflict with the server version — open the day to choose which to keep`,
                `⚠️ 有 ${flushRes.conflicts} 处离线修改与服务端最新版本存在冲突，请在对应日程中选择保留版本`
              )
            );
            setTimeout(() => setQuickToast(null), 4500);
          } else if (syncedParts.length > 0) {
            setQuickToast(
              t(
                `✅ Auto-synced ${syncedParts.join(", ")} from offline`,
                `✅ 已自动同步离线期间的 ${syncedParts.join("、")}`
              )
            );
            setTimeout(() => setQuickToast(null), 3400);
          }
        } finally {
          setSyncingOfflineEdits(false);
        }
      }

      const [bricksCfg, list] = await Promise.all([
        api.getBricks().catch(() => null),
        api.listTrips(),
      ]);
      if (bricksCfg) setBricks(bricksCfg);
      setTrips(list);
      setIsOffline(false);
      setIsSnapshotMode(false);
      setNoBackendLanding(false);
      setOfflineSyncedAt(null);
      api.getVersionStatus().then((v) => {
        if (v) setVersionInfo(v);
      }).catch(() => {});
      writeOfflineCache((prev) => ({
        ...prev,
        bricks: bricksCfg ?? prev.bricks,
        trips: list,
      }));
      if (list.length > 0) {
        const urlParams = typeof window !== "undefined" ? new URLSearchParams(window.location.search) : null;
        const paramTripId = urlParams ? Number(urlParams.get("trip")) : NaN;
        const paramTab = urlParams?.get("tab");
        if (paramTab === "itinerary" || paramTab === "map" || paramTab === "radar" || paramTab === "budget") {
          setActiveTab(paramTab);
        }
        const targetId =
          (Number.isFinite(paramTripId) && list.some((t) => t.id === paramTripId) ? paramTripId : null) ??
          (activeTripId && list.some((t) => t.id === activeTripId) ? activeTripId : list[0].id);
        setActiveTripId(targetId);
        await loadTripBundle(targetId, selectedDayId);
      } else {
        setActiveTripId(null);
        setTrip(null);
        setSelectedDayId(null);
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        clearOfflineCacheAndSw(false);
        setPendingEditCount(countPendingDayEdits({ originScope: "server" }));
        setAuthRequired(true);
        setAuthLocked(true);
      } else {
        const cached = readOfflineCache();
        if (cached && cached.trips.length > 0) {
          if (cached.bricks) setBricks(cached.bricks);
          setTrips(cached.trips);
          const fallbackId =
            (activeTripId && cached.bundles[String(activeTripId)] ? activeTripId : null) ??
            (cached.activeTripId && cached.bundles[String(cached.activeTripId)] ? cached.activeTripId : null) ??
            cached.trips[0].id;
          setActiveTripId(fallbackId);
          const bundle = cached.bundles[String(fallbackId)];
          const serverScope = { originScope: "server" as const };
          if (bundle) {
            const mergedCachedTrip = applyPendingEditsToTrip(bundle.trip, serverScope);
            setTrip(mergedCachedTrip);
            setExpenses(bundle.expenses || []);
            setReceipts(bundle.receipts || []);
            setWatches(bundle.watches || []);
            setProviders(bundle.providers || []);
            setFxInfo(bundle.fxInfo || null);
            setSelectedDayId(mergedCachedTrip.days[0]?.id ?? null);
            await hydrateOfflineQueuesForTrip(
              mergedCachedTrip,
              bundle.expenses || [],
              bundle.budgetSummary || null,
              false,
              serverScope
            );
          }
          setIsOffline(true);
          setIsSnapshotMode(false);
          setOfflineSyncedAt(cached.updatedAt);
          setPendingEditCount(countPendingDayEdits(serverScope));
          setError(null);
        } else {
          const idbRec = await loadLatestSnapshotFromIdb();
          if (idbRec && idbRec.bundle?.trip) {
            await enterSnapshotRecord(idbRec, selectedDayId);
          } else {
            // Friendly zero-server pocket landing (works cleanly on GitHub Pages without scary error)
            setNoBackendLanding(true);
            setIsSnapshotMode(true);
            setIsOffline(true);
            setError(null);
          }
        }
      }
    } finally {
      setLoading(false);
    }
  }, [activeTripId, bricks, enterSnapshotRecord, hydrateOfflineQueuesForTrip, importRawSnapshot, loadTripBundle, selectedDayId, t]);

  useEffect(() => {
    bootstrap();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const handleOnline = () => {
      if (isSnapshotMode) return;
      setIsOffline(false);
      void bootstrap();
    };
    const handleOffline = () => setIsOffline(true);
    if (!isSnapshotMode) {
      setIsOffline(!navigator.onLine);
    }
    window.addEventListener("online", handleOnline);
    window.addEventListener("offline", handleOffline);
    return () => {
      window.removeEventListener("online", handleOnline);
      window.removeEventListener("offline", handleOffline);
    };
  }, [bootstrap, isSnapshotMode]);

  // Periodically probe `/api/health` while offline in server mode so transient backend restarts recover
  // automatically (disabled in zero-server Snapshot Mode to avoid useless network errors on static hosts).
  useEffect(() => {
    if (!isOffline || isSnapshotMode || authLocked || typeof window === "undefined") return;
    let cancelled = false;
    const probe = async () => {
      if (cancelled || document.hidden || navigator.onLine === false) return;
      try {
        await api.healthCheck();
        if (!cancelled) {
          setIsOffline(false);
          void bootstrap();
        }
      } catch {
        // Still offline; wait for next probe
      }
    };
    const timer = window.setInterval(probe, 15000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [isOffline, isSnapshotMode, authLocked, bootstrap]);

  const handleRetryConnection = async () => {
    try {
      await api.healthCheck();
      setIsOffline(false);
      await bootstrap();
    } catch {
      setQuickToast(
        t(
          "Backend is still unreachable — your offline edits are safely stored locally",
          "后端仍无法连接，你的离线编辑已安全保存在本地"
        )
      );
      setTimeout(() => setQuickToast(null), 2600);
    }
  };

  const handleUnlockSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!authTokenInput.trim()) return;
    setAuthSubmitting(true);
    setAuthError(null);
    try {
      await api.authLogin(authTokenInput.trim());
      setAuthTokenInput("");
      setAuthLocked(false);
      await bootstrap();
    } catch (err) {
      setAuthError((err as Error).message || t("Invalid access token", "访问口令不正确"));
    } finally {
      setAuthSubmitting(false);
    }
  };

  useEffect(() => {
    setSnapshotReadOnlyGuard(isSnapshotMode);
  }, [isSnapshotMode]);

  const handleRefresh = async () => {
    if (isSnapshotMode || !activeTripId) return;
    const list = await api.listTrips();
    setTrips(list);
    await loadTripBundle(activeTripId, selectedDayId);
  };

  const handleLocalDayChange = useCallback(
    (dayId: number, patch: { title?: string; content_md?: string }) => {
      setTrip((prev) => {
        if (!prev) return prev;
        const nextDays = prev.days.map((d) =>
          d.id === dayId
            ? {
                ...d,
                title: patch.title !== undefined ? patch.title : d.title,
                content_md: patch.content_md !== undefined ? patch.content_md : d.content_md,
              }
            : d
        );
        const nextTrip = { ...prev, days: nextDays };
        // Security isolation: NEVER mutate the localStorage server offline cache while in Snapshot Mode!
        if (!isSnapshotMode) {
          writeOfflineCache((cache) => {
            const existing = cache.bundles[String(prev.id)];
            if (!existing) return cache;
            return {
              ...cache,
              bundles: {
                ...cache.bundles,
                [String(prev.id)]: { ...existing, trip: nextTrip },
              },
            };
          });
        }
        return nextTrip;
      });
    },
    [isSnapshotMode]
  );

  const handleManualSyncQueue = async () => {
    if (syncingOfflineEdits) return;
    setSyncingOfflineEdits(true);
    try {
      const [res, ledgerRes] = await Promise.all([
        flushPendingDayEdits({ includeFailed: true }),
        flushPendingExpensesAndReceipts(),
      ]);
      setPendingEditCount(countPendingDayEdits({ originScope: "server" }));
      if (res.authError || ledgerRes.authError) {
        clearOfflineCacheAndSw(false);
        setAuthRequired(true);
        setAuthLocked(true);
        return;
      }
      const syncedParts: string[] = [];
      if (res.synced > 0) syncedParts.push(t(`${res.synced} day edit(s)`, `${res.synced} 处行程修改`));
      if (ledgerRes.syncedExpenses > 0) {
        syncedParts.push(
          t(`${ledgerRes.syncedExpenses} offline expense(s)`, `${ledgerRes.syncedExpenses} 笔离线账单`)
        );
      }
      if (ledgerRes.syncedReceipts > 0) {
        syncedParts.push(
          t(`${ledgerRes.syncedReceipts} receipt(s)`, `${ledgerRes.syncedReceipts} 张小票`)
        );
      }

      if (res.conflicts > 0) {
        setQuickToast(
          t(
            `⚠️ ${res.conflicts} day edit(s) have version conflicts — open the day to keep either local or server version`,
            `⚠️ 有 ${res.conflicts} 处日程存在版本冲突，请点开对应日程选择保留本机或服务端版本`
          )
        );
        setTimeout(() => setQuickToast(null), 4200);
        if (activeTripId) {
          await loadTripBundle(activeTripId, selectedDayId).catch(() => {});
        }
      } else if (syncedParts.length > 0) {
        setQuickToast(t(`✅ Synced ${syncedParts.join(", ")}`, `✅ 已同步 ${syncedParts.join("、")}`));
        setTimeout(() => setQuickToast(null), 3000);
        if (activeTripId) {
          await loadTripBundle(activeTripId, selectedDayId).catch(() => {});
        }
      } else if (res.failed > 0 || ledgerRes.failed > 0) {
        setQuickToast(
          t(
            `⚠️ Sync failed: ${res.lastError || ledgerRes.lastError || "network unavailable"} — changes kept locally`,
            `⚠️ 同步失败：${res.lastError || ledgerRes.lastError || "网络未就绪"}，修改已保留在本地`
          )
        );
        setTimeout(() => setQuickToast(null), 3200);
      }
    } finally {
      setSyncingOfflineEdits(false);
    }
  };

  const handleSwitchTrip = async (idOrKey: number | string) => {
    if (isSnapshotMode) {
      const rec =
        typeof idOrKey === "string"
          ? await loadSnapshotByIdFromIdb(idOrKey)
          : await loadTripSnapshotFromIdb(idOrKey);
      if (rec) {
        await enterSnapshotRecord(rec, null);
      }
      return;
    }
    const id = Number(idOrKey);
    setActiveTripId(id);
    try {
      await loadTripBundle(id, null);
    } catch {
      const cached = readOfflineCache();
      const bundle = cached?.bundles?.[String(id)];
      if (bundle) {
        const serverScope = { originScope: "server" as const };
        const merged = applyPendingEditsToTrip(bundle.trip, serverScope);
        setTrip(merged);
        setExpenses(bundle.expenses || []);
        setReceipts(bundle.receipts || []);
        setWatches(bundle.watches || []);
        setProviders(bundle.providers || []);
        setFxInfo(bundle.fxInfo || null);
        setSelectedDayId(merged.days[0]?.id ?? null);
        setIsOffline(true);
        setOfflineSyncedAt(cached?.updatedAt || null);
        setPendingEditCount(countPendingDayEdits(serverScope));
        await hydrateOfflineQueuesForTrip(
          merged,
          bundle.expenses || [],
          bundle.budgetSummary || null,
          false,
          serverScope
        );
        setQuickToast(
          t(
            "Currently offline — switched to locally cached trip (edits auto-save locally)",
            "当前离线，已切换到本地缓存行程（可继续编辑并自动暂存）"
          )
        );
        setTimeout(() => setQuickToast(null), 2600);
      }
    }
  };

  const handleConfirmDeleteTrip = async () => {
    if (!trip) return;
    setDeletingTrip(true);
    try {
      const deletedId = trip.id;
      const deletedTitle = trip.title;
      if (isSnapshotMode) {
        const keyToDelete = activeSnapshotKey || makeSnapshotStorageKey("hash", deletedId);
        clearPendingDayEdits({ originScope: "snapshot", snapshotKey: keyToDelete });
        const remaining = await deleteSnapshotFromIdb(keyToDelete, deletedId);
        setShowDeleteTrip(false);
        setStoredSnapshots(remaining);
        if (remaining.length > 0) {
          await enterSnapshotRecord(remaining[0], null);
        } else {
          setTrips([]);
          setActiveTripId(null);
          setActiveSnapshotKey(null);
          setActiveSnapshotRecord(null);
          setTrip(null);
          setSelectedDayId(null);
          setExpenses([]);
          setReceipts([]);
          setBudgetSummary(null);
          setWatches([]);
          setPendingOfflineExpenses([]);
          replacePendingOfflineReceipts([]);
          setNoBackendLanding(true);
        }
        setQuickToast(t(`Deleted trip "${deletedTitle}"`, `已删除行程「${deletedTitle}」`));
        setTimeout(() => setQuickToast(null), 2200);
        return;
      }

      await api.deleteTrip(deletedId);
      setShowDeleteTrip(false);
      const list = await api.listTrips();
      setTrips(list);
      writeOfflineCache((prev) => {
        const nextBundles = { ...prev.bundles };
        delete nextBundles[String(deletedId)];
        return { ...prev, trips: list, bundles: nextBundles };
      });
      if (list.length > 0) {
        setActiveTripId(list[0].id);
        await loadTripBundle(list[0].id, null);
      } else {
        setActiveTripId(null);
        setTrip(null);
        setSelectedDayId(null);
        setExpenses([]);
        setReceipts([]);
        setBudgetSummary(null);
        setWatches([]);
      }
      setQuickToast(t(`Deleted trip "${deletedTitle}"`, `已删除行程「${deletedTitle}」`));
      setTimeout(() => setQuickToast(null), 2200);
    } finally {
      setDeletingTrip(false);
    }
  };

  const handleAddDay = async () => {
    if (!trip || isSnapshotMode) return;
    const nextNum = Math.max(0, ...trip.days.map((d) => d.day_number)) + 1;
    const created = await api.createDay(trip.id, {
      day_number: nextNum,
      title: t(`Day ${nextNum} · New Day`, `Day ${nextNum}｜新行程日`),
      content_md: t(`- [ ] **09:00 - 11:30 · To be planned**\n`, `- [ ] **09:00 - 11:30 ｜ 待安排**\n`),
    });
    await loadTripBundle(trip.id, created.id);
    setActiveTab("itinerary");
  };

  const handleToggleDayComplete = async (dayId: number) => {
    if (!trip) return;
    const offlineNow =
      isSnapshotMode ||
      isOffline ||
      (typeof navigator !== "undefined" && navigator.onLine === false);
    if (offlineNow) {
      const target = trip.days.find((d) => d.id === dayId);
      if (!target) return;
      const nextCompleted = !target.is_completed;
      const qScope = isSnapshotMode
        ? { originScope: "snapshot" as const, snapshotKey: activeSnapshotKey || `snap_${trip.id}` }
        : { originScope: "server" as const, snapshotKey: null };
      enqueuePendingDayEdit(trip.id, dayId, { is_completed: nextCompleted }, {
        baseUpdatedAt: target.updated_at ?? null,
        originScope: qScope.originScope,
        snapshotKey: qScope.snapshotKey,
      });
      setPendingEditCount(countPendingDayEdits(qScope));
      setTrip((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          days: prev.days.map((d) => (d.id === dayId ? { ...d, is_completed: nextCompleted } : d)),
        };
      });
      setQuickToast(
        nextCompleted
          ? t("✓ Marked day as completed locally", "✓ 已在本地标记该天完成")
          : t("↩ Restored to active", "↩ 已恢复为进行中")
      );
      setTimeout(() => setQuickToast(null), 2000);
      return;
    }
    await api.toggleDayComplete(trip.id, dayId);
    await handleRefresh();
  };

  const persistSnapshotTripDays = async (nextDays: TripDetail["days"]) => {
    if (!trip) return;
    const nextTrip: TripDetail = { ...trip, days: nextDays };
    setTrip(nextTrip);
    if (isSnapshotMode && activeSnapshotRecord) {
      const updatedRec: StoredSnapshotRecord = {
        ...activeSnapshotRecord,
        updatedAt: new Date().toISOString(),
        bundle: {
          ...activeSnapshotRecord.bundle,
          trip: nextTrip,
        },
      };
      setActiveSnapshotRecord(updatedRec);
      await saveSnapshotToIdb(updatedRec, { updateLatest: true });
    }
  };

  const renumberLocalDays = (ordered: TripDetail["days"]): TripDetail["days"] => {
    const prefixRe = /^(Day|DAY)\s*\d+(\s*[｜|·:\-—]?\s*)/;
    const startMs = trip?.start_date ? Date.parse(trip.start_date) : NaN;
    return ordered.map((d, idx) => {
      const num = idx + 1;
      let nextTitle = d.title;
      if (prefixRe.test(nextTitle)) {
        nextTitle = nextTitle.replace(prefixRe, (_, _p, sep) => `Day ${num}${sep}`);
      }
      let nextDate = d.date_str;
      if (Number.isFinite(startMs)) {
        const dt = new Date(startMs + idx * 86400_000);
        nextDate = dt.toISOString().slice(0, 10);
      }
      return { ...d, day_number: num, title: nextTitle, date_str: nextDate };
    });
  };

  const handleDeleteDay = async (targetDay: { id: number; day_number: number; title: string }) => {
    if (!trip || trip.days.length <= 1) return;
    const confirmed = window.confirm(
      t(
        `Delete "${targetDay.title}"? Remaining days will be renumbered automatically.`,
        `确定删除「${targetDay.title}」吗？删除后其余天数会自动顺延编号。`
      )
    );
    if (!confirmed) return;
    if (isSnapshotMode || isOffline) {
      const remaining = renumberLocalDays(trip.days.filter((d) => d.id !== targetDay.id));
      await persistSnapshotTripDays(remaining);
      if (selectedDayId === targetDay.id) {
        setSelectedDayId(remaining[0]?.id ?? null);
      }
      setQuickToast(t("Day deleted and renumbered", "已删除该日程并重新排序"));
      setTimeout(() => setQuickToast(null), 2000);
      return;
    }
    const updatedTrip = await api.deleteDay(trip.id, targetDay.id);
    const nextFocusId =
      selectedDayId === targetDay.id ? updatedTrip.days[0]?.id ?? null : selectedDayId;
    await loadTripBundle(trip.id, nextFocusId);
    setQuickToast(t("Day deleted and reordered", "已删除该日程并重新排序"));
    setTimeout(() => setQuickToast(null), 2000);
  };

  const handleDropReorder = async (sourceId: number, targetId: number) => {
    setDraggingDayId(null);
    setDragOverDayId(null);
    if (!trip || sourceId === targetId) return;

    const currentActiveIds = activeDays.map((d) => d.id);
    const fromIdx = currentActiveIds.indexOf(sourceId);
    const toIdx = currentActiveIds.indexOf(targetId);
    if (fromIdx === -1 || toIdx === -1) return;

    const reorderedActive = [...currentActiveIds];
    const [moved] = reorderedActive.splice(fromIdx, 1);
    reorderedActive.splice(toIdx, 0, moved);

    const fullOrderedIds = [...reorderedActive, ...completedDays.map((d) => d.id)];
    if (isSnapshotMode || isOffline) {
      const byId = new Map(trip.days.map((d) => [d.id, d]));
      const orderedObjs = fullOrderedIds.map((id) => byId.get(id)).filter((d): d is TripDetail["days"][number] => Boolean(d));
      const renumbered = renumberLocalDays(orderedObjs);
      await persistSnapshotTripDays(renumbered);
      setSelectedDayId(moved);
      setQuickToast(t(`Moved to Day ${reorderedActive.indexOf(moved) + 1}`, `已移至 Day ${reorderedActive.indexOf(moved) + 1}`));
      setTimeout(() => setQuickToast(null), 1800);
      return;
    }

    const updatedTrip = await api.reorderDays(trip.id, fullOrderedIds);
    setTrip(updatedTrip);
    setSelectedDayId(moved);
    setQuickToast(t(`Moved to Day ${reorderedActive.indexOf(moved) + 1}`, `已移至 Day ${reorderedActive.indexOf(moved) + 1}`));
    setTimeout(() => setQuickToast(null), 1800);
  };

  const handleLocalAddExpense = useCallback(
    async (payload: OfflineExpenseDraftInput) => {
      if (!trip) return;
      const qScope = isSnapshotMode
        ? { originScope: "snapshot" as const, snapshotKey: activeSnapshotKey || `snap_${trip.id}` }
        : { originScope: "server" as const, snapshotKey: null };
      const item: PendingOfflineExpense = {
        client_id: generateClientId("exp"),
        trip_id: trip.id,
        origin_scope: qScope.originScope,
        snapshot_key: qScope.snapshotKey,
        title: payload.title,
        amount: payload.amount,
        currency: payload.currency,
        category: payload.category,
        day_number: payload.day_number,
        paid_by: payload.paid_by,
        split_between: payload.split_between,
        is_booked: payload.is_booked,
        notes: payload.notes,
        created_at: new Date().toISOString(),
      };
      await saveOfflineExpense(item);
      await hydrateOfflineQueuesForTrip(trip, expenses, budgetSummary, isSnapshotMode, qScope);
      setQuickToast(
        isSnapshotMode
          ? activeSnapshotRecord?.isolatedCopy
            ? t(
                "💾 Saved locally in isolated copy (will never write back to your real trip)",
                "💾 已保存在独立副本本地（不会回写你的真实行程）"
              )
            : t(
                '💾 Logged offline (tap "Sync Updates" to send back)',
                "💾 已离线入账（点「同步更新」可一键回传）"
              )
          : t(
              "💾 Offline: expense queued locally and will auto-sync when online",
              "💾 当前离线：账单已暂存本地，联网后自动同步"
            )
      );
      setTimeout(() => setQuickToast(null), 3000);
    },
    [trip, expenses, budgetSummary, isSnapshotMode, activeSnapshotKey, activeSnapshotRecord, hydrateOfflineQueuesForTrip, t]
  );

  const handleLocalDeleteOfflineExpense = useCallback(
    async (clientId: string) => {
      if (!trip) return;
      const qScope = isSnapshotMode
        ? { originScope: "snapshot" as const, snapshotKey: activeSnapshotKey || `snap_${trip.id}` }
        : { originScope: "server" as const, snapshotKey: null };
      await removeOfflineExpense(clientId);
      await hydrateOfflineQueuesForTrip(trip, expenses, budgetSummary, isSnapshotMode, qScope);
    },
    [trip, expenses, budgetSummary, isSnapshotMode, activeSnapshotKey, hydrateOfflineQueuesForTrip]
  );

  const handleLocalQueueReceipt = useCallback(
    async (
      file: File,
      opts: { day_number?: number | null; uploaded_by?: string; note?: string; alreadyCompressed?: boolean }
    ) => {
      if (!trip) return;
      const compressed = opts.alreadyCompressed ? file : await compressReceiptImage(file);
      const qScope = isSnapshotMode
        ? { originScope: "snapshot" as const, snapshotKey: activeSnapshotKey || `snap_${trip.id}` }
        : { originScope: "server" as const, snapshotKey: null };
      const item: PendingOfflineReceipt = {
        client_id: generateClientId("rcpt"),
        trip_id: trip.id,
        origin_scope: qScope.originScope,
        snapshot_key: qScope.snapshotKey,
        day_number: opts.day_number ?? null,
        uploaded_by: opts.uploaded_by || trip.members?.[0] || t("Me", "我"),
        note: opts.note || "",
        file_name: compressed.name || "receipt.jpg",
        mime_type: compressed.type || "image/jpeg",
        blob: compressed,
        created_at: new Date().toISOString(),
      };
      await saveOfflineReceiptBlob(item);
      await hydrateOfflineQueuesForTrip(trip, expenses, budgetSummary, isSnapshotMode, qScope);
      setQuickToast(
        isSnapshotMode
          ? t(
              '📸 Receipt compressed and saved locally (tap "Sync Updates" to share)',
              "📸 小票已自动压缩并暂存在手机本地（点「同步更新」可一键分享发图）"
            )
          : t(
              "📸 Offline: receipt compressed and queued locally — will auto-upload when online",
              "📸 当前离线：小票已压缩并暂存本地，联网后将自动上传"
            )
      );
      setTimeout(() => setQuickToast(null), 3000);
    },
    [trip, expenses, budgetSummary, isSnapshotMode, activeSnapshotKey, hydrateOfflineQueuesForTrip, t]
  );

  const handleLocalDeleteOfflineReceipt = useCallback(
    async (clientId: string) => {
      if (!trip) return;
      const qScope = isSnapshotMode
        ? { originScope: "snapshot" as const, snapshotKey: activeSnapshotKey || `snap_${trip.id}` }
        : { originScope: "server" as const, snapshotKey: null };
      await removeOfflineReceiptBlob(clientId);
      await hydrateOfflineQueuesForTrip(trip, expenses, budgetSummary, isSnapshotMode, qScope);
    },
    [trip, expenses, budgetSummary, isSnapshotMode, activeSnapshotKey, hydrateOfflineQueuesForTrip]
  );

  const handleLocalUpdateBudget = useCallback(
    async (nextBudget: number) => {
      if (!trip) return;
      const nextTrip: TripDetail = { ...trip, total_budget: nextBudget };
      setTrip(nextTrip);
      const qScope = isSnapshotMode
        ? { originScope: "snapshot" as const, snapshotKey: activeSnapshotKey || `snap_${trip.id}` }
        : { originScope: "server" as const, snapshotKey: null };
      if (isSnapshotMode && activeSnapshotRecord) {
        const updatedRec: StoredSnapshotRecord = {
          ...activeSnapshotRecord,
          updatedAt: new Date().toISOString(),
          bundle: {
            ...activeSnapshotRecord.bundle,
            trip: nextTrip,
          },
        };
        setActiveSnapshotRecord(updatedRec);
        await saveSnapshotToIdb(updatedRec, { updateLatest: true });
      }
      await hydrateOfflineQueuesForTrip(nextTrip, expenses, budgetSummary, true, qScope);
      setQuickToast(t("Total budget updated locally", "已在本地更新总预算"));
      setTimeout(() => setQuickToast(null), 2200);
    },
    [trip, expenses, budgetSummary, isSnapshotMode, activeSnapshotKey, activeSnapshotRecord, hydrateOfflineQueuesForTrip, t]
  );

  const handleOpenAgentSyncModal = () => {
    if (!trip) return;
    if (activeSnapshotRecord?.isolatedCopy) {
      setQuickToast(
        t(
          "🔒 Isolated copy — sync back is disabled to protect your real trip",
          "🔒 当前为独立隔离副本，已禁用回传以免误改你的真实行程"
        )
      );
      setTimeout(() => setQuickToast(null), 3200);
      return;
    }
    const allDayEdits = Object.values(readPendingDayEdits());
    const { text, changeCount } = buildAgentSyncPayload(trip, allDayEdits, pendingOfflineExpenses, {
      tripFingerprint: activeSnapshotRecord?.tripFingerprint ?? null,
      snapshotKey: activeSnapshotKey,
      lang,
    });
    setSyncModalText(text);
    setSyncChangeCount(changeCount);
    setSyncCopied(false);
    setShowSyncModal(true);
  };

  const handleCopySyncPayload = async () => {
    try {
      await navigator.clipboard.writeText(syncModalText);
      setSyncCopied(true);
      setQuickToast(
        t(
          "Sync message copied — paste it back in chat to merge updates",
          "已复制同步内容，直接粘贴发回对话即可合并更新"
        )
      );
      setTimeout(() => setQuickToast(null), 3200);
    } catch {
      setQuickToast(t("Please select all and copy from the text box below", "请手动全选下方文本框复制"));
      setTimeout(() => setQuickToast(null), 2600);
    }
  };

  const handleShareSyncPayload = async () => {
    if (typeof navigator !== "undefined" && typeof navigator.share === "function") {
      try {
        await navigator.share({
          title: t(`MiniTrip Offline Sync · ${trip?.title || ""}`, `MiniTrip 离线同步 · ${trip?.title || ""}`),
          text: syncModalText,
        });
        return;
      } catch {
        // user cancelled or share unavailable -> fallback to copy
      }
    }
    await handleCopySyncPayload();
  };

  const handleClearSyncedLocalQueue = async () => {
    if (!trip) return;
    const qScope = isSnapshotMode
      ? { originScope: "snapshot" as const, snapshotKey: activeSnapshotKey || `snap_${trip.id}` }
      : { originScope: "server" as const, snapshotKey: null };
    clearPendingDayEdits(qScope);
    for (const exp of pendingOfflineExpenses) {
      await removeOfflineExpense(exp.client_id);
    }
    setPendingEditCount(0);
    await hydrateOfflineQueuesForTrip(trip, expenses, budgetSummary, isSnapshotMode, qScope);
    setShowSyncModal(false);
    setQuickToast(t("✅ Cleared local pending sync queue", "✅ 已清空本机待同步队列"));
    setTimeout(() => setQuickToast(null), 2400);
  };

  const handleImportSnapshotFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const txt = await file.text();
      const parsed = JSON.parse(txt) as RawOfflineSnapshot;
      const snapLang = resolveAppLang((parsed.bricks as BricksConfig | null) ?? bricks);
      const outcome = await importRawSnapshot(parsed, "file");
      if (outcome === "imported") {
        setQuickToast(tr(snapLang, "✅ Offline trip file imported", "✅ 已导入离线行程文件"));
        setTimeout(() => setQuickToast(null), 2800);
      }
    } catch (err) {
      setQuickToast(t(`Import failed: ${(err as Error).message}`, `导入失败：${(err as Error).message}`));
      setTimeout(() => setQuickToast(null), 3400);
    } finally {
      e.target.value = "";
    }
  };

  const handleLoadPastedSnapshot = async (e: React.FormEvent) => {
    e.preventDefault();
    setPasteSnapshotError(null);
    const raw = pasteSnapshotInput.trim();
    if (!raw) return;
    try {
      const decoded = raw.startsWith("{")
        ? (JSON.parse(raw) as RawOfflineSnapshot)
        : await decodeSnapshotToken(raw);
      const snapLang = resolveAppLang((decoded.bricks as BricksConfig | null) ?? bricks);
      const outcome = await importRawSnapshot(decoded, "hash");
      setPasteSnapshotInput("");
      if (outcome === "imported") {
        setQuickToast(tr(snapLang, "✅ Offline pocket trip imported", "✅ 已导入离线口袋行程"));
        setTimeout(() => setQuickToast(null), 3000);
      }
    } catch (err) {
      setPasteSnapshotError(
        (err as Error).message ||
          t(
            "Unable to parse offline link — please make sure the complete #s=v1... link was pasted",
            "无法解析离线链接，请确认完整粘贴了 #s=v1... 链接"
          )
      );
    }
  };

  const handleMobileQuickReceipt = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file || !trip) return;
    const opts = {
      day_number: selectedDay?.day_number ?? 1,
      uploaded_by: trip.members?.[0] || t("Me", "我"),
      note: t("Quick phone snap", "手机随手拍"),
    };
    const offlineNow =
      isSnapshotMode ||
      isOffline ||
      (typeof navigator !== "undefined" && navigator.onLine === false);
    try {
      if (offlineNow) {
        await handleLocalQueueReceipt(file, opts);
      } else {
        const compressed = await compressReceiptImage(file);
        try {
          await api.uploadReceipt(trip.id, compressed, opts);
          await handleRefresh();
          setQuickToast(
            t(
              "📸 Receipt compressed and saved to inbox — ask your Agent to parse & log it",
              "📸 小票已压缩并收入待识别箱，回来让 Agent 一键记账"
            )
          );
          setTimeout(() => setQuickToast(null), 2600);
        } catch (err) {
          const isNetErr = !(err instanceof ApiError) || err.status >= 500;
          if (isNetErr) {
            await handleLocalQueueReceipt(compressed, { ...opts, alreadyCompressed: true });
          } else {
            throw err;
          }
        }
      }
    } catch (err) {
      setQuickToast(
        t(`⚠️ Upload failed: ${(err as Error).message}`, `⚠️ 拍照上传失败：${(err as Error).message}`)
      );
      setTimeout(() => setQuickToast(null), 3000);
    } finally {
      e.target.value = "";
    }
  };

  const activeDays = useMemo(() => (trip?.days || []).filter((d) => !d.is_completed), [trip]);
  const completedDays = useMemo(() => (trip?.days || []).filter((d) => d.is_completed), [trip]);
  const selectedDay = useMemo(
    () => trip?.days.find((d) => d.id === selectedDayId) || trip?.days[0] || null,
    [trip, selectedDayId]
  );
  const pendingReceiptCount = useMemo(
    () => receipts.filter((r) => r.status === "pending").length + pendingOfflineReceipts.length,
    [receipts, pendingOfflineReceipts.length]
  );
  const totalUnsyncedChanges =
    pendingEditCount + pendingOfflineExpenses.length + pendingOfflineReceipts.length;

  const visibleNavItems = useMemo(() => {
    const localizedDefaults = NAV_ITEMS.map((item) => ({
      ...item,
      label: lang === "zh" ? item.zhLabel : item.label,
    }));
    if (!bricks) return localizedDefaults;
    const cfgMap: Record<ActiveTab, { enabled: boolean; label: string }> = {
      itinerary: bricks.bricks.itinerary,
      map: bricks.bricks.map,
      radar: bricks.bricks.monitor,
      budget: bricks.bricks.ledger,
    };
    const filtered = localizedDefaults
      .filter((item) => cfgMap[item.id]?.enabled !== false)
      .map((item) => ({
        ...item,
        label: cfgMap[item.id]?.label || item.label,
      }));
    return filtered.length > 0 ? filtered : localizedDefaults;
  }, [bricks, lang]);

  const appDisplayName = bricks?.app?.name || "MiniTrip";
  const customIconUrl = bricks?.app?.icon_url || "";
  const highlightStyle = bricks?.bricks?.itinerary?.inline_highlight_style || "notion-red-gray";
  const receiptInboxEnabled = bricks?.bricks?.ledger?.enable_receipt_inbox !== false;
  const groupSplitEnabled = bricks?.bricks?.ledger?.enable_group_split !== false;

  return (
    <LangContext.Provider value={lang}>
    <div
      data-highlight-style={highlightStyle}
      className="min-h-screen bg-[#FBF8F3] text-[#2C2621] pb-[calc(5.2rem+env(safe-area-inset-bottom))] md:pb-8"
    >
      {quickToast && (
        <div className="fixed bottom-[calc(5.2rem+env(safe-area-inset-bottom))] md:top-16 md:bottom-auto left-1/2 -translate-x-1/2 z-50 max-w-[calc(100vw-2rem)] rounded-xl bg-[#3A312A]/95 px-4 py-2 text-center text-xs font-semibold text-[#FBF8F3] shadow-xl backdrop-blur-sm">
          {quickToast}
        </div>
      )}

      {/* Warm Sunlit Minimalist Header — Brand Wordmark Only (NO dark icon box!) */}
      <header className="sticky top-0 z-30 border-b border-[#E8DFD1] bg-[#FBF8F3]/92 backdrop-blur-md pt-[env(safe-area-inset-top)]">
        <div className="mx-auto flex max-w-[1360px] items-center justify-between gap-1.5 sm:gap-2 px-3.5 py-2.5 sm:px-6">
          {/* Left: Clean Brand Wordmark + Trip Switcher */}
          <div className="flex items-center gap-2 min-w-0 flex-1 md:flex-initial">
            {customIconUrl && (
              // eslint-disable-next-line @next/next/no-img-element
              <img
                src={customIconUrl}
                alt={appDisplayName}
                className="h-7 w-7 shrink-0 rounded-lg object-cover"
              />
            )}
            <span className="whitespace-nowrap text-base font-extrabold tracking-tight text-[#C96A3B]">
              {appDisplayName}
            </span>

            {isSnapshotMode && trip ? (
              <span className="inline-flex shrink-0 items-center gap-1 rounded-full border border-[#CBE4DB] bg-[#ECF6F2] px-2 py-0.5 text-[10px] font-bold text-[#2F6F5E]">
                {t("Offline", "离线版")}
              </span>
            ) : (
              isOffline && (
                <button
                  type="button"
                  onClick={handleRetryConnection}
                  className="inline-flex shrink-0 items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-800 hover:bg-amber-100 cursor-pointer"
                  title={
                    offlineSyncedAt
                      ? t(
                          `Offline cache synced at ${new Date(offlineSyncedAt).toLocaleString()} (click to reconnect now; auto-retries every 15s)`,
                          `离线缓存同步于 ${new Date(offlineSyncedAt).toLocaleString()}（点击立即尝试重连，每 15 秒也会自动重连）`
                        )
                      : t(
                          "Offline editing mode: click to retry connection; changes are saved locally",
                          "离线编辑模式：点击立即尝试重连，修改已自动暂存本地"
                        )
                  }
                >
                  <WifiOff className="h-3 w-3" />
                  {t("Offline · Reconnect", "离线编辑中 · 重连")}
                </button>
              )
            )}

            {isSnapshotMode && storedSnapshots.length > 0 ? (
              <select
                value={activeSnapshotKey ?? ""}
                onChange={(e) => handleSwitchTrip(e.target.value)}
                className="min-w-0 flex-1 sm:flex-initial sm:max-w-[260px] truncate rounded-xl border border-[#E8DFD1] bg-white px-2.5 py-1.5 text-xs font-semibold text-[#2C2621] focus:border-[#C96A3B] focus:outline-none"
              >
                {storedSnapshots.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.isolatedCopy
                      ? t(`🔒 ${s.bundle.trip.title} (Isolated Copy)`, `🔒 ${s.bundle.trip.title}（独立副本）`)
                      : s.source === "server"
                      ? t(`💾 ${s.bundle.trip.title} (Local Cache)`, `💾 ${s.bundle.trip.title}（本机缓存）`)
                      : s.bundle.trip.title}
                  </option>
                ))}
              </select>
            ) : (
              <select
                value={activeTripId ?? ""}
                onChange={(e) => handleSwitchTrip(Number(e.target.value))}
                className="min-w-0 max-w-[148px] sm:max-w-[240px] truncate rounded-xl border border-[#E8DFD1] bg-white px-2.5 py-1.5 text-xs font-semibold text-[#2C2621] focus:border-[#C96A3B] focus:outline-none"
              >
                {trips.length === 0 ? (
                  <option value="">{t("No trips yet", "暂无行程")}</option>
                ) : (
                  trips.map((trItem) => (
                    <option key={trItem.id} value={trItem.id}>
                      {trItem.title}
                    </option>
                  ))
                )}
              </select>
            )}

            {trip && (
              <button
                onClick={() => setShowDeleteTrip(true)}
                className="inline-flex shrink-0 items-center justify-center rounded-xl border border-[#E8DFD1] bg-white p-1.5 text-[#9A8A78] hover:border-[#E7C2B0] hover:bg-[#FDF0E9] hover:text-[#C96A3B] transition cursor-pointer"
                title={t(`Delete trip "${trip.title}"`, `删除行程「${trip.title}」`)}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          {/* Center (Desktop): Warm Sunlit Single-Line Nav */}
          {trip && (
            <nav className="hidden md:flex shrink-0 items-center gap-1 rounded-xl bg-[#F3ECE1] p-1">
              {visibleNavItems.map(({ id, label, icon: Icon }) => (
                <button
                  key={id}
                  onClick={() => setActiveTab(id)}
                  className={`relative inline-flex shrink-0 whitespace-nowrap items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-semibold transition cursor-pointer ${
                    activeTab === id
                      ? "bg-white text-[#C96A3B] shadow-xs"
                      : "text-[#6B5F54] hover:text-[#2C2621]"
                  }`}
                >
                  <Icon className="h-3.5 w-3.5 shrink-0" />
                  <span>{label}</span>
                  {id === "budget" && receiptInboxEnabled && pendingReceiptCount > 0 && (
                    <span className="ml-0.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-[#C96A3B] px-1 text-[9px] font-bold text-white">
                      {pendingReceiptCount}
                    </span>
                  )}
                </button>
              ))}
            </nav>
          )}

          {/* Right: Snapshot Actions OR Phone QR Pairing + Notifications + Optional Logout */}
          <div className="flex items-center gap-1.5 shrink-0">
            {isSnapshotMode && trip ? (
              <>
                <label
                  className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl border border-[#E8DFD1] bg-white px-2.5 py-1.5 text-xs font-semibold text-[#5C4D40] hover:bg-[#F3ECE1] transition cursor-pointer"
                  title={t("Import offline trip file", "导入离线包")}
                >
                  <Upload className="h-3.5 w-3.5 text-[#2F6F5E]" />
                  <span className="hidden sm:inline">{t("Import File", "导入离线包")}</span>
                  <input
                    type="file"
                    accept=".json,.minitrip.json,application/json"
                    onChange={handleImportSnapshotFile}
                    className="hidden"
                  />
                </label>
                {totalUnsyncedChanges > 0 && (
                  <button
                    type="button"
                    onClick={handleOpenAgentSyncModal}
                    className="relative inline-flex items-center gap-1 whitespace-nowrap rounded-xl bg-[#C96A3B] px-2.5 sm:px-3 py-1.5 text-xs font-semibold text-white hover:bg-[#B2562A] transition cursor-pointer"
                  >
                    <Share2 className="h-3.5 w-3.5" />
                    <span className="hidden sm:inline">{t("Sync Updates", "同步更新")}</span>
                    <span className="rounded-full bg-white/25 px-1.5 py-0.5 text-[10px] font-bold">
                      {totalUnsyncedChanges}
                    </span>
                  </button>
                )}
              </>
            ) : (
              <>
                {canPairPhone && !authLocked && !isOffline && (
                  <button
                    type="button"
                    onClick={() => setShowPhonePair(true)}
                    title={t("Generate one-time QR code to open on phone without a password", "生成一次性二维码，手机扫码免密打开")}
                    className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl border border-[#E8DFD1] bg-white px-2.5 py-1.5 text-xs font-semibold text-[#5C4D40] hover:bg-[#F3ECE1] transition cursor-pointer"
                  >
                    <Smartphone className="h-3.5 w-3.5 text-[#C96A3B]" />
                    <span className="hidden sm:inline">{t("Open on Phone", "手机打开")}</span>
                  </button>
                )}
                {!noBackendLanding && (
                  <button
                    onClick={() => setShowSettings(true)}
                    className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl bg-[#2F6F5E] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[#24594B] transition cursor-pointer"
                  >
                    <Bell className="h-3.5 w-3.5" />
                    <span>{t("Alerts", "消息通知")}</span>
                  </button>
                )}
              </>
            )}
            {authRequired && !trustedLocal && !authLocked && (
              <button
                onClick={async () => {
                  const unsynced = countPendingDayEdits({ originScope: "server" });
                  if (
                    unsynced > 0 &&
                    !window.confirm(
                      t(
                        `You have ${unsynced} unsynced local offline itinerary edit(s). Signing out will clear these drafts. Continue?`,
                        `当前还有 ${unsynced} 处未同步的本地离线行程修改，退出登录将会清除这些草稿，确定继续吗？`
                      )
                    )
                  ) {
                    return;
                  }
                  try {
                    await api.authLogout();
                  } catch {
                    // ignore
                  }
                  clearOfflineCacheAndSw(true);
                  setPendingEditCount(0);
                  setTrips([]);
                  setTrip(null);
                  setActiveTripId(null);
                  setAuthLocked(true);
                }}
                title={t("Sign out and clear local offline cache", "退出登录并清除本地离线缓存")}
                aria-label={t("Sign out", "退出登录")}
                className="inline-flex items-center justify-center rounded-xl border border-[#E8DFD1] bg-white p-1.5 text-[#786D62] hover:border-[#E7C2B0] hover:bg-[#FDF0E9] hover:text-[#C96A3B] transition cursor-pointer"
              >
                <LogOut className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>

        {/* Mobile / Narrow Horizontal Day Strip (Warm Card Style + Drag Pan + Grip Reorder + Delete Day, Zero Scroll Jump) */}
        {trip && activeTab === "itinerary" && (
          <div
            ref={mobileStripRef}
            onMouseDown={(e) => {
              if (e.button !== 0) return;
              const target = e.target as HTMLElement;
              if (target.closest("[data-grip-handle]") || target.closest("button")) return;
              const el = mobileStripRef.current;
              if (!el) return;
              stripPanRef.current = { active: true, moved: false, startX: e.clientX, startScroll: el.scrollLeft };
            }}
            onMouseMove={(e) => {
              if (!stripPanRef.current.active || !mobileStripRef.current) return;
              const dx = e.clientX - stripPanRef.current.startX;
              if (!stripPanRef.current.moved && Math.abs(dx) > 5) {
                stripPanRef.current.moved = true;
              }
              if (stripPanRef.current.moved) {
                mobileStripRef.current.scrollLeft = stripPanRef.current.startScroll - dx;
              }
            }}
            onMouseUp={() => {
              if (stripPanRef.current.moved) {
                suppressStripClickUntilRef.current = Date.now() + 180;
              }
              stripPanRef.current.active = false;
              stripPanRef.current.moved = false;
            }}
            onMouseLeave={() => {
              stripPanRef.current.active = false;
              stripPanRef.current.moved = false;
            }}
            onWheel={(e) => {
              const el = mobileStripRef.current;
              if (!el) return;
              if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && el.scrollWidth > el.clientWidth) {
                el.scrollLeft += e.deltaY;
              }
            }}
            className="lg:hidden flex items-center gap-2 overflow-x-auto no-scrollbar border-t border-[#EFE7DB] px-3.5 py-2.5 select-none cursor-grab active:cursor-grabbing [-webkit-overflow-scrolling:touch]"
          >
            {[...activeDays, ...completedDays].map((d) => {
              const active = selectedDay?.id === d.id;
              const isDragTarget = dragOverDayId === d.id && draggingDayId !== d.id;
              const cleanSub = d.title.replace(/^Day\s*\d+\s*[｜|·:\-—]?\s*/i, "").trim();
              return (
                <div
                  key={d.id}
                  data-strip-day-id={d.id}
                  onDragStart={(e) => {
                    if (d.is_completed) {
                      e.preventDefault();
                      return;
                    }
                    setDraggingDayId(d.id);
                    e.dataTransfer.effectAllowed = "move";
                    e.dataTransfer.setData("text/plain", String(d.id));
                  }}
                  onDragOver={(e) => {
                    if (d.is_completed) return;
                    e.preventDefault();
                    e.dataTransfer.dropEffect = "move";
                    if (dragOverDayId !== d.id) setDragOverDayId(d.id);
                  }}
                  onDragLeave={() => {
                    if (dragOverDayId === d.id) setDragOverDayId(null);
                  }}
                  onDrop={(e) => {
                    if (d.is_completed) return;
                    e.preventDefault();
                    const src = draggingDayId ?? Number(e.dataTransfer.getData("text/plain"));
                    (e.currentTarget as HTMLElement).draggable = false;
                    if (src) void handleDropReorder(src, d.id);
                  }}
                  onDragEnd={(e) => {
                    (e.currentTarget as HTMLElement).draggable = false;
                    setDraggingDayId(null);
                    setDragOverDayId(null);
                  }}
                  onClick={() => {
                    if (Date.now() < suppressStripClickUntilRef.current) return;
                    setSelectedDayId(d.id);
                  }}
                  className={`shrink-0 min-w-[134px] max-w-[172px] rounded-xl border px-2.5 py-2 text-left transition cursor-pointer ${
                    d.is_completed
                      ? active
                        ? "border-[#2F6F5E] bg-[#2F6F5E] text-white"
                        : "border-[#E8DFD1] bg-[#F2ECE2] text-[#8C7E70]"
                      : active
                      ? "border-[#C96A3B] bg-[#C96A3B] text-white shadow-xs"
                      : "border-[#E8DFD1] bg-white text-[#2C2621]"
                  } ${draggingDayId === d.id ? "opacity-45 scale-[0.98]" : ""} ${
                    isDragTarget ? "ring-2 ring-[#2F6F5E] ring-offset-1" : ""
                  }`}
                >
                  <div className="flex items-center justify-between gap-1">
                    <span className={`inline-flex items-center gap-1 text-[11.5px] font-bold ${d.is_completed ? "line-through" : ""}`}>
                      {!d.is_completed && (
                        <span
                          data-grip-handle="true"
                          onMouseDown={(e) => {
                            const card = (e.currentTarget as HTMLElement).closest<HTMLElement>("[data-strip-day-id]");
                            if (card) card.draggable = true;
                          }}
                          onPointerDown={(e) => {
                            if (e.pointerType !== "touch") return;
                            e.preventDefault();
                            e.stopPropagation();
                            try {
                              (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
                            } catch {
                              // ignore
                            }
                            touchReorderRef.current = { active: true, sourceId: d.id, targetId: d.id };
                            setDraggingDayId(d.id);
                          }}
                          onPointerMove={(e) => {
                            if (!touchReorderRef.current.active) return;
                            e.preventDefault();
                            const hit = document.elementFromPoint(e.clientX, e.clientY) as HTMLElement | null;
                            const card = hit?.closest<HTMLElement>("[data-strip-day-id]");
                            const tid = card ? Number(card.dataset.stripDayId) : null;
                            if (tid && tid !== touchReorderRef.current.sourceId) {
                              touchReorderRef.current.targetId = tid;
                              setDragOverDayId(tid);
                            }
                          }}
                          onPointerUp={() => {
                            if (!touchReorderRef.current.active) return;
                            const { sourceId, targetId } = touchReorderRef.current;
                            touchReorderRef.current = { active: false, sourceId: null, targetId: null };
                            setDraggingDayId(null);
                            setDragOverDayId(null);
                            if (sourceId && targetId && sourceId !== targetId) {
                              void handleDropReorder(sourceId, targetId);
                            }
                          }}
                          onPointerCancel={() => {
                            touchReorderRef.current = { active: false, sourceId: null, targetId: null };
                            setDraggingDayId(null);
                            setDragOverDayId(null);
                          }}
                          className="inline-flex cursor-grab touch-none p-0.5 -ml-0.5 opacity-75 hover:opacity-100"
                          title={t("Drag to reorder", "按住拖拽调序")}
                        >
                          <GripVertical className="h-3.5 w-3.5" />
                        </span>
                      )}
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleToggleDayComplete(d.id);
                        }}
                        title={d.is_completed ? t("Reopen day", "恢复进行中") : t("Mark day completed", "点击完成这一天")}
                        className={`inline-flex items-center justify-center rounded-full p-0.5 transition cursor-pointer ${
                          active
                            ? "text-white/85 hover:text-white hover:bg-white/20"
                            : d.is_completed
                            ? "text-[#2F6F5E] hover:bg-[#2F6F5E]/15"
                            : "text-[#C96A3B]/70 hover:text-[#2F6F5E] hover:bg-[#EBF5F0]"
                        }`}
                      >
                        {d.is_completed ? (
                          <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
                        ) : (
                          <Circle className="h-3.5 w-3.5 shrink-0" />
                        )}
                      </button>
                      Day {d.day_number}
                    </span>
                    {trip.days.length > 1 && (
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleDeleteDay(d);
                        }}
                        className={`rounded p-0.5 transition cursor-pointer ${
                          active
                            ? "text-white/80 hover:text-white hover:bg-white/15"
                            : "text-[#B0A496] hover:text-[#C96A3B]"
                        }`}
                        title={t("Delete this day", "删除这一天")}
                      >
                        <Trash2 className="h-3 w-3" />
                      </button>
                    )}
                  </div>
                  <div className={`mt-0.5 truncate text-[11px] ${active ? "text-white/90" : "text-[#6B5F54]"}`}>
                    {cleanSub || d.title}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </header>

      {/* Main Content */}
      <main className="mx-auto max-w-[1360px] px-3.5 py-3.5 sm:px-6 sm:py-5">
        {isSnapshotMode && trip && !authLocked && !offlineBannerDismissed && activeTab === "itinerary" && (
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-[#CBE4DB] bg-[#ECF6F2]/85 px-3.5 py-2.5 text-[11.5px] leading-relaxed text-[#235648] shadow-[0_1px_2px_rgba(44,38,33,0.03)]">
            <span className="font-medium flex-1 min-w-[200px]">
              {t(
                "Offline Pocket Mode: your itinerary and ledger are saved in this browser—browse, check off, log expenses, and snap receipts even without internet.",
                "离线口袋模式：行程与账本已保存在本机浏览器，断网也能随时看攻略、打钩、记账与拍小票。"
              )}
            </span>
            <div className="flex items-center gap-1.5 shrink-0">
              <button
                type="button"
                onClick={handleOpenAgentSyncModal}
                className="inline-flex items-center gap-1 rounded-xl bg-[#2F6F5E] px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-[#24594B] cursor-pointer"
              >
                <Share2 className="h-3 w-3" />
                {t("Sync Updates", "同步更新")}
                {totalUnsyncedChanges > 0 ? ` (${totalUnsyncedChanges})` : ""}
              </button>
              <button
                type="button"
                onClick={() => setOfflineBannerDismissed(true)}
                className="rounded-lg p-1 text-[#235648]/60 hover:bg-[#D7ECE4] hover:text-[#235648] cursor-pointer"
                aria-label={t("Dismiss notice", "收起提示")}
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        )}

        {!isSnapshotMode &&
          (pendingEditCount > 0 || pendingOfflineExpenses.length > 0 || pendingOfflineReceipts.length > 0) &&
          !authLocked && (() => {
          const qs = getPendingQueueSummary({ originScope: "server" });
          const totalItems = qs.total + pendingOfflineExpenses.length + pendingOfflineReceipts.length;
          return (
            <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-amber-200 bg-amber-50/90 px-4 py-2.5 text-xs text-amber-900 shadow-[0_1px_2px_rgba(44,38,33,0.03)]">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <CloudOff className="h-3.5 w-3.5 shrink-0 text-amber-700" />
                {qs.conflict > 0
                  ? t(
                      `${qs.conflict} offline day edit(s) conflict with the server version — open the day to choose which version to keep.`,
                      `有 ${qs.conflict} 处离线日程与服务端最新版本冲突，请打开对应日程选择保留版本。`
                    )
                  : qs.failed > 0 && qs.pending === 0 && pendingOfflineExpenses.length === 0 && pendingOfflineReceipts.length === 0
                  ? t(
                      `${qs.failed} offline draft(s) were rejected by the server (auto-retry paused) — open the day to review and retry or discard.`,
                      `有 ${qs.failed} 处离线草稿被服务端拒绝（已停止自动重试），可在对应日程查看原因并重试或放弃。`
                    )
                  : isOffline
                  ? t(
                      `Offline: ${totalItems} pending edit(s)/expense(s)/receipt(s) saved locally — will auto-sync once reconnected.`,
                      `当前离线：已为你暂存 ${totalItems} 项离线修改/记账/小票到本地，恢复连接后将自动同步。`
                    )
                  : t(
                      `${totalItems} locally queued offline edit(s)/expense(s)/receipt(s) waiting to sync.`,
                      `检测到 ${totalItems} 项本地暂存的离线修改/记账/小票待同步。`
                    )}
              </span>
              {!isOffline && (qs.pending + qs.failed + pendingOfflineExpenses.length + pendingOfflineReceipts.length) > 0 && (
                <button
                  type="button"
                  disabled={syncingOfflineEdits}
                  onClick={handleManualSyncQueue}
                  className="inline-flex items-center gap-1 rounded-xl bg-amber-700 px-3 py-1 text-[11px] font-semibold text-white hover:bg-amber-800 disabled:opacity-50 cursor-pointer"
                >
                  <RefreshCw className={`h-3 w-3 ${syncingOfflineEdits ? "animate-spin" : ""}`} />
                  {syncingOfflineEdits
                    ? t("Syncing…", "同步中…")
                    : qs.failed > 0
                    ? t("Retry Sync", "重试同步")
                    : t("Sync Now", "立即同步")}
                </button>
              )}
            </div>
          );
        })()}

        {!isOffline && versionInfo?.has_update && versionInfo.update_level === "required" && (
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-[#E5B89B] bg-[#FDF2EB] px-4 py-3 text-xs text-[#8C3D18] shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
            <div className="space-y-0.5">
              <div className="font-bold">
                {t(
                  `⚠️ Important MiniTrip update available: v${versionInfo.latest_version} (current v${versionInfo.current_version})`,
                  `⚠️ MiniTrip 发布了重要更新 v${versionInfo.latest_version}（当前 v${versionInfo.current_version}）`
                )}
              </div>
              <div className="text-[11px] opacity-90">
                {versionInfo.summary ? `${versionInfo.summary} · ` : ""}
                {t(
                  'Say "Update MiniTrip" in chat to update while keeping all trip & ledger data.',
                  "在对话中说「更新 MiniTrip」即可升级（行程与账本数据完整保留）。"
                )}
              </div>
            </div>
          </div>
        )}

        {!isOffline &&
          versionInfo?.has_update &&
          versionInfo.update_level === "optional" &&
          dismissedOptionalVer !== versionInfo.latest_version && (
            <div className="mb-4 flex items-center justify-between gap-2 rounded-xl border border-[#E8DFD1] bg-[#FAF6F0] px-3.5 py-2 text-[11px] text-[#6B5F54]">
              <span>
                {t("✨ New version available ", "✨ 发现新版本 ")}
                <strong className="text-[#2C2621]">v{versionInfo.latest_version}</strong>
                {versionInfo.summary ? ` (${versionInfo.summary})` : ""} ·{" "}
                {t(
                  'Tell your Agent "Update MiniTrip" for a lossless upgrade',
                  "对你的 Agent 说「帮我更新 MiniTrip」即可无损升级"
                )}
              </span>
              <button
                type="button"
                onClick={() => setDismissedOptionalVer(versionInfo.latest_version)}
                className="shrink-0 rounded-md px-1.5 py-0.5 text-[#9A8A78] hover:bg-[#EFE7DB] hover:text-[#2C2621] cursor-pointer"
                aria-label={t("Dismiss update notice", "关闭更新提示")}
              >
                ✕
              </button>
            </div>
          )}

        {loading && (
          <div className="flex h-64 items-center justify-center text-sm text-[#786D62]">
            {t("Loading…", "加载中…")}
          </div>
        )}

        {error && (
          <div className="rounded-2xl border border-[#E7C2B0] bg-[#FDF0E9] p-5 text-sm text-[#9A4720]">
            {error}
          </div>
        )}

        {authLocked && (
          <div className="mx-auto mt-16 max-w-sm rounded-2xl border border-[#E8DFD1] bg-white p-6 shadow-sm">
            {passwordLoginEnabled ? (
              <>
                <div className="flex items-center gap-2 text-base font-bold text-[#2C2621]">
                  <Lock className="h-4 w-4 text-[#C96A3B]" />
                  {t("Enter Access Token", "输入访问口令")}
                </div>
                <p className="mt-1.5 text-xs text-[#786D62]">
                  {t(
                    'This instance requires an access token. Enter the ACCESS_TOKEN from your .env file to unlock (remembered for 30 days), or scan the QR code from "Open on Phone" on a signed-in device.',
                    "当前实例已开启口令保护，输入你在 `.env` 中设置的 `ACCESS_TOKEN` 即可解锁（记住 30 天），也可在已登录设备上点「手机打开」扫码连入。"
                  )}
                </p>
                <form onSubmit={handleUnlockSubmit} className="mt-4 space-y-3">
                  <input
                    type="password"
                    autoFocus
                    required
                    placeholder={t("Access token", "访问口令")}
                    value={authTokenInput}
                    onChange={(e) => setAuthTokenInput(e.target.value)}
                    className="w-full rounded-xl border border-[#DFD3C3] bg-[#FBF8F3] px-3.5 py-2.5 text-sm focus:border-[#C96A3B] focus:outline-none"
                  />
                  {authError && <div className="text-xs font-medium text-[#C96A3B]">{authError}</div>}
                  <button
                    type="submit"
                    disabled={authSubmitting}
                    className="w-full rounded-xl bg-[#C96A3B] py-2.5 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer disabled:opacity-50"
                  >
                    {authSubmitting ? t("Verifying…", "验证中…") : t("Unlock", "解锁进入")}
                  </button>
                </form>
              </>
            ) : (
              <>
                <div className="flex items-center gap-2 text-base font-bold text-[#2C2621]">
                  <Smartphone className="h-4 w-4 text-[#C96A3B]" />
                  {t("Pair via QR Code on Desktop", "请在电脑端扫码配对")}
                </div>
                <p className="mt-2 text-xs leading-relaxed text-[#786D62]">
                  {lang === "zh" ? (
                    <>
                      为防止酒店或公共 Wi-Fi 上的陌生设备误入，局域网设备需要先配对一次：请打开电脑上的 MiniTrip（本机免登录），点击右上角 <strong>「手机打开」</strong> 用手机扫描一次性二维码即可免密连入并记住 30 天。
                    </>
                  ) : (
                    <>
                      To protect your trips on shared or hotel Wi-Fi, LAN devices must pair once: open MiniTrip on your computer (no login needed locally), click <strong>&quot;Open on Phone&quot;</strong> in the top right, and scan the one-time QR code to stay signed in for 30 days.
                    </>
                  )}
                </p>
                <p className="mt-2 text-[11px] text-[#9A8A78]">
                  {t(
                    "For remote VPS / Docker deployments, set ACCESS_TOKEN in .env and refresh to unlock with a token.",
                    "如果是 VPS / Docker 远端部署，请在 `.env` 中设置 `ACCESS_TOKEN` 后刷新即可口令登录。"
                  )}
                </p>
                {authError && (
                  <div className="mt-3 rounded-xl border border-[#E7C2B0] bg-[#FDF0E9] px-3 py-2 text-xs font-medium text-[#9A4720]">
                    {authError}
                  </div>
                )}
              </>
            )}
            {pendingEditCount > 0 && (
              <div className="mt-4 rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] font-medium text-amber-900">
                {t(
                  `💾 Your ${pendingEditCount} offline itinerary draft(s) are safely preserved locally and will auto-sync after signing back in.`,
                  `💾 你离线期间写的 ${pendingEditCount} 处行程草稿已安全保留在本地，重新登录后会自动同步，不会丢失。`
                )}
              </div>
            )}
          </div>
        )}

        {!loading && !error && !authLocked && !trip && noBackendLanding && (
          <div className="mx-auto mt-10 max-w-lg rounded-2xl border border-[#E8DFD1] bg-white p-6 sm:p-8 shadow-[0_1px_4px_rgba(44,38,33,0.05)] space-y-5">
            <div className="space-y-1.5 text-center">
              <span className="inline-flex items-center gap-1 rounded-full bg-[#ECF6F2] px-3 py-1 text-[11px] font-bold text-[#2F6F5E]">
                {t("MiniTrip Offline Pocket", "MiniTrip 离线口袋版")}
              </span>
              <h2 className="text-lg font-extrabold text-[#2C2621]">
                {t(
                  "Carry Your Trip Plan Anywhere",
                  "把旅行行程装进口袋，随时离线查看"
                )}
              </h2>
              <p className="text-xs leading-relaxed text-[#786D62]">
                {t(
                  "Paste an offline trip link or import a .minitrip.json file below to open your itinerary locally.",
                  "在下方粘贴离线行程链接，或导入 .minitrip.json 行程文件，即可直接在本地浏览、打钩与记账。"
                )}
              </p>
            </div>

            <form onSubmit={handleLoadPastedSnapshot} className="space-y-2.5">
              <input
                value={pasteSnapshotInput}
                onChange={(e) => setPasteSnapshotInput(e.target.value)}
                placeholder={t(
                  "Paste the #s=v1... offline link or JSON snapshot from your Agent",
                  "粘贴 Agent 生成的 #s=v1... 离线链接或快照文本"
                )}
                className="w-full rounded-xl border border-[#DFD4C5] bg-[#FBF8F3] px-3.5 py-2.5 text-xs focus:border-[#C96A3B] focus:outline-none"
              />
              {pasteSnapshotError && (
                <div className="text-xs font-medium text-[#C96A3B]">{pasteSnapshotError}</div>
              )}
              <div className="flex flex-wrap items-center justify-between gap-2">
                <label className="inline-flex items-center gap-1.5 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-3.5 py-2 text-xs font-semibold text-[#5C4D40] hover:bg-[#F3ECE1] cursor-pointer">
                  <Upload className="h-3.5 w-3.5 text-[#2F6F5E]" />
                  {t("Import .minitrip.json", "导入 .minitrip.json 文件")}
                  <input
                    type="file"
                    accept=".json,.minitrip.json,application/json"
                    onChange={handleImportSnapshotFile}
                    className="hidden"
                  />
                </label>
                <button
                  type="submit"
                  className="rounded-xl bg-[#C96A3B] px-5 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer"
                >
                  {t("Open Offline Trip", "打开离线行程")}
                </button>
              </div>
            </form>

            <div className="border-t border-[#F2ECE2] pt-3 text-center text-[11px] text-[#9A8A78]">
              {t(
                "Running the MiniTrip backend on your computer? Make sure it is started, then ",
                "如果你正在本地电脑运行 MiniTrip 后端服务，请确认服务已启动后 "
              )}
              <button
                type="button"
                onClick={() => void bootstrap()}
                className="font-semibold text-[#C96A3B] underline cursor-pointer"
              >
                {t("reconnect", "点击重新连接")}
              </button>
            </div>
          </div>
        )}

        {!loading && !error && !authLocked && !trip && !noBackendLanding && (
          <div className="mx-auto mt-12 max-w-md rounded-2xl border border-dashed border-[#DFD4C5] bg-white p-8 text-center shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
            <div className="text-base font-bold text-[#2C2621]">{t("No trips yet", "还没有行程")}</div>
            <p className="mt-1.5 text-xs text-[#786D62]">
              {t(
                "Plan your trip in chat and it will appear here automatically.",
                "在对话里聊好目的地、天数和预算后，确认好的行程会自动同步到这里。"
              )}
            </p>
          </div>
        )}

        {!loading && !error && !authLocked && trip && (
          <>
            {activeTab === "itinerary" && (
              <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
                {/* Desktop Left Day Rail (Warm Sunlit Style + Drag Reorder + Delete) */}
                <aside className="hidden lg:block lg:col-span-3">
                  <div className="sticky top-20 rounded-2xl border border-[#E8DFD1] bg-white p-3.5 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
                    <div className="mb-2.5 flex items-center justify-between">
                      <span className="text-xs font-bold tracking-wide text-[#786D62]">
                        {t(`Days (${activeDays.length})`, `日程 (${activeDays.length})`)}
                      </span>
                      {!isSnapshotMode && (
                        <button
                          onClick={handleAddDay}
                          className="inline-flex items-center gap-1 rounded-lg border border-[#E8DFD1] bg-[#FBF8F3] px-2 py-1 text-[11px] font-semibold text-[#2C2621] hover:bg-[#F3ECE1] cursor-pointer"
                        >
                          <Plus className="h-3 w-3" />
                          {t("Add Day", "加一天")}
                        </button>
                      )}
                    </div>

                    <div className="space-y-1.5">
                      {activeDays.map((d, idx) => {
                        const isSelected = selectedDay?.id === d.id;
                        const isDragTarget = dragOverDayId === d.id && draggingDayId !== d.id;
                        return (
                          <div
                            key={d.id}
                            draggable={true}
                            onDragStart={(e) => {
                              setDraggingDayId(d.id);
                              e.dataTransfer.effectAllowed = "move";
                              e.dataTransfer.setData("text/plain", String(d.id));
                            }}
                            onDragOver={(e) => {
                              e.preventDefault();
                              e.dataTransfer.dropEffect = "move";
                              if (dragOverDayId !== d.id) setDragOverDayId(d.id);
                            }}
                            onDragLeave={() => {
                              if (dragOverDayId === d.id) setDragOverDayId(null);
                            }}
                            onDrop={(e) => {
                              e.preventDefault();
                              const src =
                                draggingDayId ?? Number(e.dataTransfer.getData("text/plain"));
                              if (src) handleDropReorder(src, d.id);
                            }}
                            onDragEnd={() => {
                              setDraggingDayId(null);
                              setDragOverDayId(null);
                            }}
                            onClick={() => setSelectedDayId(d.id)}
                            className={`group relative w-full rounded-xl border p-3 text-left transition cursor-pointer select-none ${
                              isSelected
                                ? "border-[#C96A3B] bg-[#C96A3B] text-white shadow-xs"
                                : "border-[#EFE7DB] bg-[#FDFBF7] text-[#2C2621] hover:border-[#DECBB5]"
                            } ${draggingDayId === d.id ? "opacity-45" : ""} ${
                              isDragTarget ? "ring-2 ring-[#2F6F5E] ring-offset-1" : ""
                            }`}
                          >
                            <div className="flex items-center justify-between gap-1.5">
                              <span className="flex items-center gap-1.5 text-xs font-bold min-w-0">
                                <GripVertical
                                  className={`h-3.5 w-3.5 shrink-0 cursor-grab ${
                                    isSelected
                                      ? "text-white/70"
                                      : "text-[#D4C6B4] group-hover:text-[#9A8A78]"
                                  }`}
                                />
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    handleToggleDayComplete(d.id);
                                  }}
                                  title={t("Mark this day as completed", "点击划掉并完成这一天")}
                                  className={`inline-flex items-center justify-center rounded-full p-0.5 transition cursor-pointer ${
                                    isSelected
                                      ? "text-[#FBE5D2] hover:text-white hover:bg-white/20"
                                      : "text-[#C96A3B]/65 hover:text-[#2F6F5E] hover:bg-[#EBF5F0]"
                                  }`}
                                >
                                  <Circle className="h-3.5 w-3.5 shrink-0" />
                                </button>
                                Day {d.day_number}
                                {idx === 0 && (
                                  <span
                                    className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${
                                      isSelected
                                        ? "bg-white/20 text-white"
                                        : "bg-[#FDF0E9] text-[#C96A3B]"
                                    }`}
                                  >
                                    {t("Current", "当前")}
                                  </span>
                                )}
                              </span>

                              <div className="flex items-center gap-1.5 shrink-0">
                                {d.date_str && (
                                  <span
                                    className={`tabular-nums text-[10px] ${
                                      isSelected ? "text-white/85" : "text-[#9A8A78]"
                                    }`}
                                  >
                                    {d.date_str.slice(5)}
                                  </span>
                                )}
                                {trip.days.length > 1 && (
                                  <button
                                    type="button"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      handleDeleteDay(d);
                                    }}
                                    className={`rounded p-0.5 opacity-0 group-hover:opacity-100 transition cursor-pointer ${
                                      isSelected
                                        ? "text-white/80 hover:text-white"
                                        : "text-[#B0A496] hover:text-[#C96A3B]"
                                    }`}
                                    title={t("Delete this day", "删除这一天")}
                                  >
                                    <Trash2 className="h-3 w-3" />
                                  </button>
                                )}
                              </div>
                            </div>
                            <div
                              className={`mt-1 pl-5 line-clamp-1 text-xs ${
                                isSelected ? "text-white/90" : "text-[#6B5F54]"
                              }`}
                            >
                              {d.title.replace(/^Day\s*\d+\s*[｜|·:-]?\s*/i, "")}
                            </div>
                          </div>
                        );
                      })}
                    </div>

                    {completedDays.length > 0 && (
                      <div className="mt-4 border-t border-dashed border-[#E8DFD1] pt-3">
                        <div className="mb-2 flex items-center gap-1.5 text-[11px] font-bold text-[#786D62]">
                          <Archive className="h-3.5 w-3.5 text-[#2F6F5E]" />
                          {t(`Completed (${completedDays.length})`, `已完成 (${completedDays.length})`)}
                        </div>
                        <div className="space-y-1.5">
                          {completedDays.map((d) => {
                            const isSelected = selectedDay?.id === d.id;
                            return (
                              <div
                                key={d.id}
                                role="button"
                                tabIndex={0}
                                onClick={() => setSelectedDayId(d.id)}
                                className={`w-full rounded-xl border p-2.5 text-left transition cursor-pointer ${
                                  isSelected
                                    ? "border-[#2F6F5E] bg-[#ECF6F2] text-[#235648]"
                                    : "border-[#F2ECE2] bg-[#FAF6F0] text-[#9A8A78] hover:bg-[#F3ECE1]"
                                }`}
                              >
                                <div className="flex items-center justify-between text-xs font-semibold">
                                  <span className="flex items-center gap-1.5 line-through decoration-[#2F6F5E]/60">
                                    <button
                                      type="button"
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        handleToggleDayComplete(d.id);
                                      }}
                                      title={t("Mark as active again", "点击取消完成并恢复")}
                                      className="inline-flex items-center justify-center rounded-full p-0.5 text-[#2F6F5E] hover:bg-[#2F6F5E]/15 cursor-pointer"
                                    >
                                      <CheckCircle2 className="h-3.5 w-3.5" />
                                    </button>
                                    Day {d.day_number}
                                  </span>
                                  <span className="tabular-nums text-[10px]">
                                    {d.date_str?.slice(5)}
                                  </span>
                                </div>
                                <div className="mt-0.5 line-clamp-1 text-[11px] opacity-80">
                                  {d.title.replace(/^Day\s*\d+\s*[｜|·:-]?\s*/i, "")}
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      </div>
                    )}
                  </div>
                </aside>

                <section className="lg:col-span-9 space-y-3">
                  {fxInfo?.reference && (
                    <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[#EFE7DB] bg-white/85 px-3.5 py-2 text-xs text-[#6B5F54]">
                      <span className="tabular-nums font-medium">
                        {t("Reference FX today: ", "今日参考汇率：")}
                        <strong className="text-[#2C2621]">{fxInfo.reference.display_text}</strong>
                      </span>
                      <span className="tabular-nums text-[11px] text-[#A89B8D]">
                        1 {fxInfo.reference.base_currency} ≈ {fxInfo.reference.inverse_rate} {fxInfo.reference.local_currency}
                      </span>
                    </div>
                  )}
                  {selectedDay ? (
                    <ItineraryView
                      tripId={trip.id}
                      day={selectedDay}
                      canDelete={trip.days.length > 1}
                      isOffline={isOffline || isSnapshotMode}
                      isSnapshotMode={isSnapshotMode}
                      snapshotKey={activeSnapshotKey}
                      onRefresh={handleRefresh}
                      onOpenDayMap={() => setActiveTab("map")}
                      onDeleteDay={handleDeleteDay}
                      onToggleComplete={handleToggleDayComplete}
                      onLocalDayChange={handleLocalDayChange}
                      onPendingQueueChange={() =>
                        setPendingEditCount(
                          countPendingDayEdits(
                            isSnapshotMode
                              ? { originScope: "snapshot", snapshotKey: activeSnapshotKey || `snap_${trip.id}` }
                              : { originScope: "server" }
                          )
                        )
                      }
                      onAuthExpired={() => {
                        clearOfflineCacheAndSw(false);
                        setPendingEditCount(countPendingDayEdits({ originScope: "server" }));
                        setAuthRequired(true);
                        setAuthLocked(true);
                      }}
                    />
                  ) : (
                    <div className="rounded-2xl border border-dashed border-[#DFD4C5] bg-white p-12 text-center text-sm text-[#786D62]">
                      {t('Click "Add Day" to start building your itinerary.', "点击「加一天」开始你的行程。")}
                    </div>
                  )}
                </section>
              </div>
            )}

            {activeTab === "map" && (
              <MapPanel
                trip={trip}
                activeDayNumber={selectedDay?.day_number ?? null}
                isSnapshotMode={isSnapshotMode}
                isOffline={isOffline}
                onRefresh={handleRefresh}
              />
            )}

            {activeTab === "radar" && (
              <PriceRadarPanel
                tripId={trip.id}
                days={trip.days}
                watches={watches}
                providers={providers}
                isSnapshotMode={isSnapshotMode}
                isOffline={isOffline}
                onRefresh={handleRefresh}
              />
            )}

            {activeTab === "budget" && (
              <BudgetPanel
                tripId={trip.id}
                days={trip.days}
                expenses={expenses}
                receipts={receipts}
                summary={budgetSummary}
                fxInfo={fxInfo}
                members={trip.members || [t("Me", "我")]}
                activeDayNumber={selectedDay?.day_number ?? null}
                enableGroupSplit={groupSplitEnabled}
                enableReceiptInbox={receiptInboxEnabled}
                isOffline={isOffline}
                isSnapshotMode={isSnapshotMode}
                pendingOfflineExpenses={pendingOfflineExpenses}
                pendingOfflineReceipts={pendingOfflineReceipts}
                onLocalAddExpense={handleLocalAddExpense}
                onLocalDeleteOfflineExpense={handleLocalDeleteOfflineExpense}
                onLocalQueueReceipt={handleLocalQueueReceipt}
                onLocalDeleteOfflineReceipt={handleLocalDeleteOfflineReceipt}
                onLocalUpdateBudget={handleLocalUpdateBudget}
                onRefresh={handleRefresh}
              />
            )}
          </>
        )}
      </main>

      {/* Mobile Floating Quick Receipt Camera Button (Warm Terracotta) */}
      {trip && receiptInboxEnabled && activeTab !== "budget" && (
        <label
          className="md:hidden fixed bottom-[calc(4.75rem+env(safe-area-inset-bottom))] right-4 z-30 flex h-12 w-12 items-center justify-center rounded-full bg-[#C96A3B] text-white shadow-lg active:scale-95 transition cursor-pointer"
          title={t("Snap receipt", "随手拍小票")}
        >
          <Camera className="h-5 w-5" />
          <input
            type="file"
            accept="image/*"
            capture="environment"
            onChange={handleMobileQuickReceipt}
            className="hidden"
          />
        </label>
      )}

      {/* Mobile Fixed Bottom Dynamic Brick App Bar (iPhone safe-area aware) */}
      {trip && (
        <nav
          style={{ gridTemplateColumns: `repeat(${visibleNavItems.length}, minmax(0, 1fr))` }}
          className="md:hidden fixed bottom-0 inset-x-0 z-30 grid border-t border-[#E8DFD1] bg-[#FBF8F3]/95 backdrop-blur-md px-2 pt-1.5 pb-[calc(0.45rem+env(safe-area-inset-bottom))]"
        >
          {visibleNavItems.map(({ id, label, icon: Icon }) => {
            const active = activeTab === id;
            return (
              <button
                key={id}
                onClick={() => setActiveTab(id)}
                className={`relative flex flex-col items-center justify-center gap-0.5 rounded-xl py-1.5 text-[11px] font-semibold transition cursor-pointer ${
                  active ? "text-[#C96A3B]" : "text-[#9A8A78]"
                }`}
              >
                <Icon className={`h-5 w-5 ${active ? "text-[#C96A3B]" : ""}`} />
                <span>{label}</span>
                {id === "budget" && receiptInboxEnabled && pendingReceiptCount > 0 && (
                  <span className="absolute right-4 top-1 flex h-4 min-w-4 items-center justify-center rounded-full bg-[#C96A3B] px-1 text-[9px] font-bold text-white">
                    {pendingReceiptCount}
                  </span>
                )}
              </button>
            );
          })}
        </nav>
      )}

      {/* Modals */}
      <SettingsModal open={showSettings} onClose={() => setShowSettings(false)} />

      {showDeleteTrip && trip && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-[#2C2621]/35 p-4 backdrop-blur-[2px]">
          <div className="w-full max-w-sm space-y-3 rounded-2xl border border-[#E8DFD1] bg-white p-5 shadow-2xl">
            <h3 className="text-base font-bold text-[#2C2621]">{t("Delete Entire Trip?", "删除整个行程？")}</h3>
            <p className="text-xs leading-relaxed text-[#6B5F54]">
              {lang === "zh" ? (
                <>
                  确定要删除 <span className="font-bold text-[#2C2621]">「{trip.title}」</span> 吗？
                  该行程下的所有日程、价格/放位监控、账单与小票将一并清空，且无法恢复。
                </>
              ) : (
                <>
                  Are you sure you want to delete <span className="font-bold text-[#2C2621]">&quot;{trip.title}&quot;</span>?
                  All days, price/availability watches, expenses, and receipts under this trip will be permanently removed.
                </>
              )}
            </p>
            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                disabled={deletingTrip}
                onClick={() => setShowDeleteTrip(false)}
                className="rounded-xl border border-[#E8DFD1] px-4 py-2 text-xs font-medium text-[#6B5F54] hover:bg-[#FBF8F3] cursor-pointer"
              >
                {t("Cancel", "取消")}
              </button>
              <button
                type="button"
                disabled={deletingTrip}
                onClick={handleConfirmDeleteTrip}
                className="rounded-xl bg-[#C96A3B] px-4 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer disabled:opacity-50"
              >
                {deletingTrip ? t("Deleting...", "删除中...") : t("Delete", "确认删除")}
              </button>
            </div>
          </div>
        </div>
      )}

      {showSyncModal && trip && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-[#2C2621]/40 p-4 backdrop-blur-[2px]">
          <div className="w-full max-w-lg space-y-3 rounded-2xl border border-[#E8DFD1] bg-white p-5 shadow-2xl">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-base font-bold text-[#2C2621]">
                {t("Sync Offline Updates", "同步离线更新")}
              </h3>
              <button
                type="button"
                onClick={() => setShowSyncModal(false)}
                className="rounded-lg p-1 text-[#A89B8D] hover:bg-[#F3ECE1] cursor-pointer"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <p className="text-xs leading-relaxed text-[#6B5F54]">
              {syncChangeCount > 0 ? (
                lang === "zh" ? (
                  <>
                    检测到 <strong>{syncChangeCount}</strong> 项离线修改/新记账（重复粘贴不会重复入账）。复制后直接发回对话即可自动合并。
                  </>
                ) : (
                  <>
                    Found <strong>{syncChangeCount}</strong> offline edit(s)/expense(s) (safe to paste twice without duplicates). Copy and send back in chat to merge.
                  </>
                )
              ) : (
                t(
                  "No pending offline itinerary edits or expenses yet (you can check off items, edit notes, or log an expense anytime).",
                  "当前还没有待同步的离线行程修改或新增账单（你随时可以直接打钩、改笔记或记一笔）。"
                )
              )}
            </p>

            {pendingOfflineReceipts.length > 0 && (
              <div className="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] text-amber-900">
                {lang === "zh" ? (
                  <>
                    另有 <strong>{pendingOfflineReceipts.length}</strong> 张离线拍的小票保存在本机，回到对话发送图片即可识别入账。
                  </>
                ) : (
                  <>
                    You also have <strong>{pendingOfflineReceipts.length}</strong> offline receipt photo(s) saved locally — send them in chat to parse and log.
                  </>
                )}
              </div>
            )}

            <textarea
              readOnly
              rows={8}
              value={syncModalText}
              onFocus={(e) => e.currentTarget.select()}
              className="w-full rounded-xl border border-[#DFD4C5] bg-[#FBF8F3] p-3 font-mono text-[11px] text-[#2C2621] focus:outline-none"
            />

            {pendingOfflineReceipts.length > 0 && (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/70 px-3 py-2.5 text-xs text-amber-900">
                <span>
                  {lang === "zh" ? (
                    <>
                      本机还有 <strong>{pendingOfflineReceipts.length}</strong> 张离线暂存小票照片，可一键分享：
                    </>
                  ) : (
                    <>
                      <strong>{pendingOfflineReceipts.length}</strong> queued receipt photo(s) ready to share:
                    </>
                  )}
                </span>
                <button
                  type="button"
                  onClick={async () => {
                    const outcome = await shareReceiptFilesToAgent(
                      pendingOfflineReceipts,
                      trip?.title || "MiniTrip",
                      lang
                    );
                    if (outcome === "shared") {
                      setQuickToast(t("✅ Opened system share sheet for receipts", "✅ 已调起系统分享发送小票给 Agent"));
                      setTimeout(() => setQuickToast(null), 2600);
                    } else if (outcome === "downloaded") {
                      setQuickToast(
                        t(
                          "💾 Exported compressed receipt image(s) — drop them into Agent chat",
                          "💾 已导出压缩后的小票图片，可直接拖给 Agent 识图"
                        )
                      );
                      setTimeout(() => setQuickToast(null), 2800);
                    }
                  }}
                  className="inline-flex items-center gap-1 rounded-lg bg-[#2F6F5E] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[#25594B] cursor-pointer"
                >
                  <Share2 className="h-3.5 w-3.5" />
                  {t("Share Receipts", "一键分享小票")}
                </button>
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
              {syncChangeCount > 0 ? (
                <button
                  type="button"
                  onClick={() => void handleClearSyncedLocalQueue()}
                  className="rounded-xl border border-[#E8DFD1] px-3 py-2 text-xs font-medium text-[#786D62] hover:bg-[#FBF8F3] cursor-pointer"
                >
                  {t("Sent · Clear Pending Queue", "已发送 · 清空待同步标记")}
                </button>
              ) : (
                <span />
              )}
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => void handleCopySyncPayload()}
                  className="inline-flex items-center gap-1.5 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-3.5 py-2 text-xs font-semibold text-[#2C2621] hover:bg-[#F3ECE1] cursor-pointer"
                >
                  {syncCopied ? <Check className="h-3.5 w-3.5 text-[#2F6F5E]" /> : <Copy className="h-3.5 w-3.5" />}
                  {syncCopied ? t("Copied", "已复制") : t("Copy", "一键复制")}
                </button>
                <button
                  type="button"
                  onClick={() => void handleShareSyncPayload()}
                  className="inline-flex items-center gap-1.5 rounded-xl bg-[#C96A3B] px-4 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer"
                >
                  <Share2 className="h-3.5 w-3.5" />
                  {t("Share Updates", "一键分享更新")}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {pendingSnapshotConflict && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-[#2C2621]/50 p-4 backdrop-blur-[2px]">
          <div className="w-full max-w-md space-y-3.5 rounded-2xl border border-[#E8DFD1] bg-white p-5 shadow-2xl">
            <div className="flex items-start justify-between gap-2">
              <div>
                <h3 className="text-base font-bold text-[#2C2621]">
                  {t("⚠️ Matching Local Trip ID Detected", "⚠️ 检测到同编号本地行程，请确认导入方式")}
                </h3>
                <p className="mt-1 text-xs leading-relaxed text-[#6B5F54]">
                  {lang === "zh" ? (
                    <>
                      这个离线快照链接携带的行程编号为{" "}
                      <strong className="font-mono">#{pendingSnapshotConflict.incoming.bundle.trip.id}</strong>
                      ，与你本机已有的行程编号相同。为防止外部链接覆盖你的个人行程，请确认打开方式：
                    </>
                  ) : (
                    <>
                      This offline snapshot has trip ID{" "}
                      <strong className="font-mono">#{pendingSnapshotConflict.incoming.bundle.trip.id}</strong>
                      , which matches an existing local trip. To prevent external links from overwriting your personal trip, choose how to open it:
                    </>
                  )}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setPendingSnapshotConflict(null)}
                className="rounded-lg p-1 text-[#A89B8D] hover:bg-[#F3ECE1] cursor-pointer"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="grid grid-cols-1 gap-2 rounded-xl border border-[#EFE7DB] bg-[#FBF8F3] p-3 text-xs">
              <div>
                <div className="text-[11px] font-semibold text-[#786D62]">
                  {t(
                    `Existing local trip (${pendingSnapshotConflict.existingSource === "server" ? "Local Server Cache" : "Local Offline Snapshot"})`,
                    `本机已有行程（${pendingSnapshotConflict.existingSource === "server" ? "服务端本机缓存" : "本地离线快照"}）`
                  )}
                </div>
                <div className="mt-0.5 font-bold text-[#2C2621]">{pendingSnapshotConflict.existingTitle}</div>
                {(pendingSnapshotConflict.existingDest || pendingSnapshotConflict.existingDates) && (
                  <div className="text-[11px] text-[#786D62]">
                    {[pendingSnapshotConflict.existingDest, pendingSnapshotConflict.existingDates].filter(Boolean).join(" · ")}
                  </div>
                )}
              </div>
              <div className="border-t border-dashed border-[#E8DFD1] pt-2">
                <div className="text-[11px] font-semibold text-[#C96A3B]">
                  {t("Incoming Snapshot", "即将导入的新快照")}
                </div>
                <div className="mt-0.5 font-bold text-[#2C2621]">
                  {pendingSnapshotConflict.incoming.bundle.trip.title}
                </div>
                <div className="text-[11px] text-[#786D62]">
                  {[
                    pendingSnapshotConflict.incoming.bundle.trip.destination,
                    [
                      pendingSnapshotConflict.incoming.bundle.trip.start_date,
                      pendingSnapshotConflict.incoming.bundle.trip.end_date,
                    ]
                      .filter(Boolean)
                      .join(" ~ "),
                  ]
                    .filter(Boolean)
                    .join(" · ") || t("No dates set", "无日期信息")}
                </div>
              </div>
            </div>

            <div className="flex flex-col gap-2 pt-1">
              <button
                type="button"
                onClick={async () => {
                  const item = pendingSnapshotConflict;
                  setPendingSnapshotConflict(null);
                  await commitImportedSnapshot(item.incoming, item.source, "isolated_copy");
                  setQuickToast(
                    t(
                      "🔒 Opened as an isolated copy (will not overwrite or sync back)",
                      "🔒 已作为独立隔离副本打开（不覆盖原行程、绝不回写服务端）"
                    )
                  );
                  setTimeout(() => setQuickToast(null), 3600);
                }}
                className="w-full rounded-xl bg-[#2F6F5E] px-4 py-2.5 text-xs font-semibold text-white hover:bg-[#25594B] cursor-pointer"
              >
                {t(
                  "Open as Isolated Copy (Recommended · safe, no overwrite or writeback)",
                  "以独立副本打开（推荐 · 不覆盖原行程、不回写服务端）"
                )}
              </button>
              <button
                type="button"
                onClick={async () => {
                  const item = pendingSnapshotConflict;
                  setPendingSnapshotConflict(null);
                  await commitImportedSnapshot(item.incoming, item.source, "replace_snapshot");
                  setQuickToast(
                    t(
                      "✅ Offline snapshot updated (local server cache remains safe)",
                      "✅ 已更新离线快照（本机服务端缓存仍安全保留）"
                    )
                  );
                  setTimeout(() => setQuickToast(null), 3200);
                }}
                className="w-full rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-4 py-2 text-xs font-semibold text-[#2C2621] hover:bg-[#F3ECE1] cursor-pointer"
              >
                {t("This is my own updated trip · Replace offline snapshot", "这是我自己的最新行程 · 更新离线快照")}
              </button>
              <button
                type="button"
                onClick={() => setPendingSnapshotConflict(null)}
                className="w-full rounded-xl px-4 py-1.5 text-xs font-medium text-[#786D62] hover:bg-[#F3ECE1] cursor-pointer"
              >
                {t("Cancel Import", "取消导入")}
              </button>
            </div>
          </div>
        </div>
      )}

      <PhonePairModal open={showPhonePair} onClose={() => setShowPhonePair(false)} />
    </div>
    </LangContext.Provider>
  );
}
