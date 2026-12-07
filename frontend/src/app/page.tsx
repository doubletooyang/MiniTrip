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
  TripDetail,
  TripFxInfo,
  TripSummary,
  VersionStatus,
} from "@/lib/api";
import {
  applyPendingEditsToTrip,
  clearPendingDayEdits,
  countPendingDayEdits,
  flushPendingDayEdits,
  getPendingQueueSummary,
} from "@/lib/offlineQueue";
import ItineraryView from "@/components/ItineraryView";

const MapPanel = dynamic(() => import("@/components/MapPanel"), { ssr: false });
const PriceRadarPanel = dynamic(() => import("@/components/PriceRadarPanel"), { ssr: false });
const BudgetPanel = dynamic(() => import("@/components/BudgetPanel"), { ssr: false });
const SettingsModal = dynamic(() => import("@/components/SettingsModal"), { ssr: false });
const PhonePairModal = dynamic(() => import("@/components/PhonePairModal"), { ssr: false });

type ActiveTab = "itinerary" | "map" | "radar" | "budget";

const NAV_ITEMS: {
  id: ActiveTab;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
}[] = [
  { id: "itinerary", label: "行程", icon: CalendarDays },
  { id: "map", label: "地图", icon: MapIcon },
  { id: "radar", label: "监控", icon: Radar },
  { id: "budget", label: "账本", icon: Wallet },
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
  // Only discard unsynced offline edits on explicit user Logout; NEVER delete them on 401 session expiry!
  if (clearDrafts) {
    clearPendingDayEdits();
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
  const [offlineSyncedAt, setOfflineSyncedAt] = useState<string | null>(null);
  const [pendingEditCount, setPendingEditCount] = useState(0);
  const [syncingOfflineEdits, setSyncingOfflineEdits] = useState(false);
  const [versionInfo, setVersionInfo] = useState<VersionStatus | null>(null);
  const [dismissedOptionalVer, setDismissedOptionalVer] = useState<string | null>(null);
  const [quickToast, setQuickToast] = useState<string | null>(null);
  const [draggingDayId, setDraggingDayId] = useState<number | null>(null);
  const [dragOverDayId, setDragOverDayId] = useState<number | null>(null);

  const [showSettings, setShowSettings] = useState(false);
  const [showNewTrip, setShowNewTrip] = useState(false);
  const [showDeleteTrip, setShowDeleteTrip] = useState(false);
  const [deletingTrip, setDeletingTrip] = useState(false);
  const [newTripForm, setNewTripForm] = useState({
    title: "",
    destination: "",
    start_date: "",
    end_date: "",
    base_currency: "CNY",
    total_budget: 10000,
  });

  const loadTripBundle = useCallback(async (tripId: number, keepSelectedDayId?: number | null) => {
    const [detail, expList, recList, budSum, watchList, provRes, fxRes] = await Promise.all([
      api.getTrip(tripId),
      api.listExpenses(tripId),
      api.listReceipts(tripId),
      api.getBudgetSummary(tripId),
      api.listWatches(tripId),
      api.listProviders(),
      api.getTripFxRate(tripId).catch(() => null),
    ]);
    const mergedDetail = applyPendingEditsToTrip(detail);
    setTrip(mergedDetail);
    setExpenses(expList);
    setReceipts(recList);
    setBudgetSummary(budSum);
    setWatches(watchList);
    setProviders(provRes.providers);
    setFxInfo(fxRes);
    setOfflineSyncedAt(null);
    setPendingEditCount(countPendingDayEdits());

    writeOfflineCache((prev) => ({
      ...prev,
      activeTripId: tripId,
      bundles: {
        ...prev.bundles,
        [String(tripId)]: {
          trip: mergedDetail,
          expenses: expList,
          receipts: recList,
          budgetSummary: budSum,
          watches: watchList,
          providers: provRes.providers,
          fxInfo: fxRes,
        },
      },
    }));

    if (mergedDetail.days.length > 0) {
      const stillExists = keepSelectedDayId && mergedDetail.days.some((d) => d.id === keepSelectedDayId);
      setSelectedDayId(stillExists ? keepSelectedDayId! : mergedDetail.days[0].id);
    } else {
      setSelectedDayId(null);
    }
  }, []);

  const bootstrap = useCallback(async () => {
    setLoading(true);
    setError(null);
    setPendingEditCount(countPendingDayEdits());
    try {
      // Auto-claim one-time `#pair=<code...>` fragment from phone QR scan (fragment is never sent in HTTP requests!)
      if (typeof window !== "undefined" && window.location.hash) {
        const hashRaw = window.location.hash.replace(/^#/, "");
        const hashParams = new URLSearchParams(hashRaw);
        const pairCode = hashParams.get("pair");
        if (pairCode) {
          window.history.replaceState(null, "", window.location.pathname + window.location.search);
          try {
            await api.claimPhonePair(pairCode);
            setAuthError(null);
            setQuickToast("✅ 手机配对成功，已为你记住 30 天免登录");
            setTimeout(() => setQuickToast(null), 3400);
          } catch (pairErr) {
            setAuthError((pairErr as Error).message || "配对链接已失效或已使用，请在电脑端重新扫码");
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
        setPendingEditCount(countPendingDayEdits());
        setAuthLocked(true);
        setLoading(false);
        return;
      }
      setAuthLocked(false);

      // Flush any offline-queued itinerary edits BEFORE fetching canonical server data
      if (countPendingDayEdits() > 0) {
        setSyncingOfflineEdits(true);
        try {
          const flushRes = await flushPendingDayEdits();
          setPendingEditCount(countPendingDayEdits());
          if (flushRes.authError) {
            clearOfflineCacheAndSw(false);
            setAuthRequired(true);
            setAuthLocked(true);
            setLoading(false);
            return;
          }
          if (flushRes.conflicts > 0) {
            setQuickToast(
              `⚠️ 有 ${flushRes.conflicts} 处离线修改与服务端最新版本存在冲突，请在对应日程中选择保留版本`
            );
            setTimeout(() => setQuickToast(null), 4500);
          } else if (flushRes.synced > 0) {
            setQuickToast(`✅ 已自动同步离线期间的 ${flushRes.synced} 处行程修改`);
            setTimeout(() => setQuickToast(null), 3200);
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
        setPendingEditCount(countPendingDayEdits());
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
          if (bundle) {
            const mergedCachedTrip = applyPendingEditsToTrip(bundle.trip);
            setTrip(mergedCachedTrip);
            setExpenses(bundle.expenses || []);
            setReceipts(bundle.receipts || []);
            setBudgetSummary(bundle.budgetSummary || null);
            setWatches(bundle.watches || []);
            setProviders(bundle.providers || []);
            setFxInfo(bundle.fxInfo || null);
            setSelectedDayId(mergedCachedTrip.days[0]?.id ?? null);
          }
          setIsOffline(true);
          setOfflineSyncedAt(cached.updatedAt);
          setPendingEditCount(countPendingDayEdits());
          setError(null);
        } else {
          setError(`无法连接后端服务 (${(err as Error).message})，请确认 MiniTrip 服务已启动。`);
        }
      }
    } finally {
      setLoading(false);
    }
  }, [activeTripId, loadTripBundle, selectedDayId]);

  useEffect(() => {
    bootstrap();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const handleOnline = () => {
      setIsOffline(false);
      void bootstrap();
    };
    const handleOffline = () => setIsOffline(true);
    setIsOffline(!navigator.onLine);
    window.addEventListener("online", handleOnline);
    window.addEventListener("offline", handleOffline);
    return () => {
      window.removeEventListener("online", handleOnline);
      window.removeEventListener("offline", handleOffline);
    };
  }, [bootstrap]);

  // Periodically probe `/api/health` while offline so transient backend restarts recover
  // automatically even when browser `navigator.onLine` never transitioned false -> true.
  useEffect(() => {
    if (!isOffline || authLocked || typeof window === "undefined") return;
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
  }, [isOffline, authLocked, bootstrap]);

  const handleRetryConnection = async () => {
    try {
      await api.healthCheck();
      setIsOffline(false);
      await bootstrap();
    } catch {
      setQuickToast("后端仍无法连接，你的离线编辑已安全保存在本地");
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
      setAuthError((err as Error).message || "访问口令不正确");
    } finally {
      setAuthSubmitting(false);
    }
  };

  const handleRefresh = async () => {
    if (!activeTripId) return;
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
        return nextTrip;
      });
    },
    []
  );

  const handleManualSyncQueue = async () => {
    if (syncingOfflineEdits) return;
    setSyncingOfflineEdits(true);
    try {
      const res = await flushPendingDayEdits({ includeFailed: true });
      setPendingEditCount(countPendingDayEdits());
      if (res.authError) {
        clearOfflineCacheAndSw(false);
        setAuthRequired(true);
        setAuthLocked(true);
        return;
      }
      if (res.conflicts > 0) {
        setQuickToast(`⚠️ 有 ${res.conflicts} 处日程存在版本冲突，请点开对应日程选择保留本机或服务端版本`);
        setTimeout(() => setQuickToast(null), 4200);
        if (activeTripId) {
          await loadTripBundle(activeTripId, selectedDayId).catch(() => {});
        }
      } else if (res.synced > 0) {
        setQuickToast(`✅ 已同步 ${res.synced} 处本地离线修改`);
        setTimeout(() => setQuickToast(null), 2800);
        if (activeTripId) {
          await loadTripBundle(activeTripId, selectedDayId).catch(() => {});
        }
      } else if (res.failed > 0) {
        setQuickToast(`⚠️ 同步失败：${res.lastError || "网络未就绪"}，修改已保留在本地`);
        setTimeout(() => setQuickToast(null), 3200);
      }
    } finally {
      setSyncingOfflineEdits(false);
    }
  };

  const handleSwitchTrip = async (id: number) => {
    setActiveTripId(id);
    try {
      await loadTripBundle(id, null);
    } catch {
      const cached = readOfflineCache();
      const bundle = cached?.bundles?.[String(id)];
      if (bundle) {
        const merged = applyPendingEditsToTrip(bundle.trip);
        setTrip(merged);
        setExpenses(bundle.expenses || []);
        setReceipts(bundle.receipts || []);
        setBudgetSummary(bundle.budgetSummary || null);
        setWatches(bundle.watches || []);
        setProviders(bundle.providers || []);
        setFxInfo(bundle.fxInfo || null);
        setSelectedDayId(merged.days[0]?.id ?? null);
        setIsOffline(true);
        setOfflineSyncedAt(cached?.updatedAt || null);
        setPendingEditCount(countPendingDayEdits());
        setQuickToast("当前离线，已切换到本地缓存行程（可继续编辑并自动暂存）");
        setTimeout(() => setQuickToast(null), 2600);
      }
    }
  };

  const handleCreateTrip = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newTripForm.title.trim()) return;
    const created = await api.createTrip({
      ...newTripForm,
      start_date: newTripForm.start_date || null,
      end_date: newTripForm.end_date || null,
    });
    setShowNewTrip(false);
    setNewTripForm({
      title: "",
      destination: "",
      start_date: "",
      end_date: "",
      base_currency: bricks?.app?.default_currency || "CNY",
      total_budget: 10000,
    });
    const list = await api.listTrips();
    setTrips(list);
    setActiveTripId(created.id);
    await loadTripBundle(created.id, null);
  };

  const handleConfirmDeleteTrip = async () => {
    if (!trip) return;
    setDeletingTrip(true);
    try {
      const deletedId = trip.id;
      const deletedTitle = trip.title;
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
      setQuickToast(`已删除行程「${deletedTitle}」`);
      setTimeout(() => setQuickToast(null), 2200);
    } finally {
      setDeletingTrip(false);
    }
  };

  const handleAddDay = async () => {
    if (!trip) return;
    const nextNum = Math.max(0, ...trip.days.map((d) => d.day_number)) + 1;
    const created = await api.createDay(trip.id, {
      day_number: nextNum,
      title: `Day ${nextNum}｜新行程日`,
      content_md: `- [ ] **09:00 - 11:30 ｜ 待安排**\n`,
    });
    await loadTripBundle(trip.id, created.id);
    setActiveTab("itinerary");
  };

  const handleToggleDayComplete = async (dayId: number) => {
    if (!trip) return;
    await api.toggleDayComplete(trip.id, dayId);
    await handleRefresh();
  };

  const handleDeleteDay = async (targetDay: { id: number; day_number: number; title: string }) => {
    if (!trip || trip.days.length <= 1) return;
    const confirmed = window.confirm(
      `确定删除「${targetDay.title}」吗？删除后其余天数会自动顺延编号。`
    );
    if (!confirmed) return;
    const updatedTrip = await api.deleteDay(trip.id, targetDay.id);
    const nextFocusId =
      selectedDayId === targetDay.id ? updatedTrip.days[0]?.id ?? null : selectedDayId;
    await loadTripBundle(trip.id, nextFocusId);
    setQuickToast("已删除该日程并重新排序");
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
    const updatedTrip = await api.reorderDays(trip.id, fullOrderedIds);
    setTrip(updatedTrip);
    setSelectedDayId(moved);
    setQuickToast(`已移至 Day ${reorderedActive.indexOf(moved) + 1}`);
    setTimeout(() => setQuickToast(null), 1800);
  };

  const handleMobileQuickReceipt = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file || !trip) return;
    await api.uploadReceipt(trip.id, file, {
      day_number: selectedDay?.day_number ?? 1,
      uploaded_by: trip.members?.[0] || "我",
      note: "手机随手拍",
    });
    e.target.value = "";
    await handleRefresh();
    setQuickToast("📸 小票已收入待识别箱，回来让 Agent 一键记账");
    setTimeout(() => setQuickToast(null), 2600);
  };

  const activeDays = useMemo(() => (trip?.days || []).filter((d) => !d.is_completed), [trip]);
  const completedDays = useMemo(() => (trip?.days || []).filter((d) => d.is_completed), [trip]);
  const selectedDay = useMemo(
    () => trip?.days.find((d) => d.id === selectedDayId) || trip?.days[0] || null,
    [trip, selectedDayId]
  );
  const pendingReceiptCount = useMemo(
    () => receipts.filter((r) => r.status === "pending").length,
    [receipts]
  );

  const visibleNavItems = useMemo(() => {
    if (!bricks) return NAV_ITEMS;
    const cfgMap: Record<ActiveTab, { enabled: boolean; label: string }> = {
      itinerary: bricks.bricks.itinerary,
      map: bricks.bricks.map,
      radar: bricks.bricks.monitor,
      budget: bricks.bricks.ledger,
    };
    const filtered = NAV_ITEMS.filter((item) => cfgMap[item.id]?.enabled !== false).map((item) => ({
      ...item,
      label: cfgMap[item.id]?.label || item.label,
    }));
    return filtered.length > 0 ? filtered : NAV_ITEMS;
  }, [bricks]);

  const appDisplayName = bricks?.app?.name || "MiniTrip";
  const customIconUrl = bricks?.app?.icon_url || "";
  const highlightStyle = bricks?.bricks?.itinerary?.inline_highlight_style || "notion-red-gray";
  const receiptInboxEnabled = bricks?.bricks?.ledger?.enable_receipt_inbox !== false;
  const groupSplitEnabled = bricks?.bricks?.ledger?.enable_group_split !== false;

  return (
    <div
      data-highlight-style={highlightStyle}
      className="min-h-screen bg-[#FBF8F3] text-[#2C2621] pb-20 md:pb-8"
    >
      {quickToast && (
        <div className="fixed top-16 left-1/2 -translate-x-1/2 z-50 rounded-xl bg-[#3A312A] px-4 py-2 text-xs font-semibold text-[#FBF8F3] shadow-xl">
          {quickToast}
        </div>
      )}

      {/* Warm Sunlit Minimalist Header — Brand Wordmark Only (NO dark icon box!) */}
      <header className="sticky top-0 z-30 border-b border-[#E8DFD1] bg-[#FBF8F3]/92 backdrop-blur-md">
        <div className="mx-auto flex max-w-[1360px] items-center justify-between gap-2 px-4 py-2.5 sm:px-6">
          {/* Left: Clean Brand Wordmark + Trip Switcher */}
          <div className="flex items-center gap-2.5 min-w-0">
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

            {isOffline && (
              <button
                type="button"
                onClick={handleRetryConnection}
                className="inline-flex shrink-0 items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-800 hover:bg-amber-100 cursor-pointer"
                title={
                  offlineSyncedAt
                    ? `离线缓存同步于 ${new Date(offlineSyncedAt).toLocaleString()}（点击立即尝试重连，每 15 秒也会自动重连）`
                    : "离线编辑模式：点击立即尝试重连，修改已自动暂存本地"
                }
              >
                <WifiOff className="h-3 w-3" />
                离线编辑中 · 重连
              </button>
            )}

            <select
              value={activeTripId ?? ""}
              onChange={(e) => handleSwitchTrip(Number(e.target.value))}
              className="min-w-0 max-w-[148px] sm:max-w-[240px] truncate rounded-xl border border-[#E8DFD1] bg-white px-2.5 py-1.5 text-xs font-semibold text-[#2C2621] focus:border-[#C96A3B] focus:outline-none"
            >
              {trips.length === 0 ? (
                <option value="">暂无行程</option>
              ) : (
                trips.map((t) => (
                  <option key={t.id} value={t.id}>
                    {t.title}
                  </option>
                ))
              )}
            </select>

            <button
              onClick={() => setShowNewTrip(true)}
              className="inline-flex shrink-0 items-center justify-center rounded-xl border border-[#E8DFD1] bg-white p-1.5 text-[#6B5F54] hover:bg-[#F3ECE1] cursor-pointer"
              title="新建行程"
            >
              <Plus className="h-4 w-4" />
            </button>

            {trip && (
              <button
                onClick={() => setShowDeleteTrip(true)}
                className="inline-flex shrink-0 items-center justify-center rounded-xl border border-[#E8DFD1] bg-white p-1.5 text-[#9A8A78] hover:border-[#E7C2B0] hover:bg-[#FDF0E9] hover:text-[#C96A3B] transition cursor-pointer"
                title={`删除行程「${trip.title}」`}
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

          {/* Right: Phone QR Pairing + Notifications + Optional Logout for Paired/Remote Sessions */}
          <div className="flex items-center gap-1.5 shrink-0">
            {canPairPhone && !authLocked && !isOffline && (
              <button
                type="button"
                onClick={() => setShowPhonePair(true)}
                title="生成一次性二维码，手机扫码免密打开"
                className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl border border-[#E8DFD1] bg-white px-2.5 py-1.5 text-xs font-semibold text-[#5C4D40] hover:bg-[#F3ECE1] transition cursor-pointer"
              >
                <Smartphone className="h-3.5 w-3.5 text-[#C96A3B]" />
                <span className="hidden sm:inline">手机打开</span>
              </button>
            )}
            <button
              onClick={() => setShowSettings(true)}
              className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl bg-[#2F6F5E] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[#24594B] transition cursor-pointer"
            >
              <Bell className="h-3.5 w-3.5" />
              <span>消息通知</span>
            </button>
            {authRequired && !trustedLocal && !authLocked && (
              <button
                onClick={async () => {
                  const unsynced = countPendingDayEdits();
                  if (
                    unsynced > 0 &&
                    !window.confirm(
                      `当前还有 ${unsynced} 处未同步的本地离线行程修改，退出登录将会清除这些草稿，确定继续吗？`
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
                title="退出登录并清除本地离线缓存"
                aria-label="退出登录"
                className="inline-flex items-center justify-center rounded-xl border border-[#E8DFD1] bg-white p-1.5 text-[#786D62] hover:border-[#E7C2B0] hover:bg-[#FDF0E9] hover:text-[#C96A3B] transition cursor-pointer"
              >
                <LogOut className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>

        {/* Mobile Horizontal Day Pill Strip */}
        {trip && activeTab === "itinerary" && (
          <div className="lg:hidden flex items-center gap-1.5 overflow-x-auto no-scrollbar border-t border-[#EFE7DB] px-4 py-2">
            {activeDays.map((d) => {
              const active = selectedDay?.id === d.id;
              return (
                <button
                  key={d.id}
                  onClick={() => setSelectedDayId(d.id)}
                  className={`shrink-0 rounded-full px-3 py-1 text-xs font-semibold transition cursor-pointer ${
                    active ? "bg-[#C96A3B] text-white" : "bg-[#F3ECE1] text-[#6B5F54]"
                  }`}
                >
                  Day {d.day_number}
                </button>
              );
            })}
            {completedDays.map((d) => {
              const active = selectedDay?.id === d.id;
              return (
                <button
                  key={d.id}
                  onClick={() => setSelectedDayId(d.id)}
                  className={`shrink-0 inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-xs font-medium transition cursor-pointer ${
                    active
                      ? "bg-[#2F6F5E] text-white"
                      : "bg-[#F2ECE2] text-[#A89B8D] line-through"
                  }`}
                >
                  <CheckCircle2 className="h-3 w-3" />
                  Day {d.day_number}
                </button>
              );
            })}
            <button
              onClick={handleAddDay}
              className="shrink-0 inline-flex items-center gap-0.5 rounded-full border border-dashed border-[#D8C7B2] px-2.5 py-1 text-xs font-medium text-[#786D62]"
            >
              <Plus className="h-3 w-3" />
            </button>
          </div>
        )}
      </header>

      {/* Main Content */}
      <main className="mx-auto max-w-[1360px] px-4 py-5 sm:px-6">
        {pendingEditCount > 0 && !authLocked && (() => {
          const qs = getPendingQueueSummary();
          return (
            <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-amber-200 bg-amber-50/90 px-4 py-2.5 text-xs text-amber-900 shadow-[0_1px_2px_rgba(44,38,33,0.03)]">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <CloudOff className="h-3.5 w-3.5 shrink-0 text-amber-700" />
                {qs.conflict > 0
                  ? `有 ${qs.conflict} 处离线日程与服务端最新版本冲突，请打开对应日程选择保留版本。`
                  : qs.failed > 0 && qs.pending === 0
                  ? `有 ${qs.failed} 处离线草稿被服务端拒绝（已停止自动重试），可在对应日程查看原因并重试或放弃。`
                  : isOffline
                  ? `当前离线：已为你暂存 ${qs.total} 处行程修改到本地，恢复连接后将自动同步。`
                  : `检测到 ${qs.total} 处本地暂存的行程修改待同步。`}
              </span>
              {!isOffline && qs.pending + qs.failed > 0 && (
                <button
                  type="button"
                  disabled={syncingOfflineEdits}
                  onClick={handleManualSyncQueue}
                  className="inline-flex items-center gap-1 rounded-xl bg-amber-700 px-3 py-1 text-[11px] font-semibold text-white hover:bg-amber-800 disabled:opacity-50 cursor-pointer"
                >
                  <RefreshCw className={`h-3 w-3 ${syncingOfflineEdits ? "animate-spin" : ""}`} />
                  {syncingOfflineEdits ? "同步中…" : qs.failed > 0 ? "重试同步" : "立即同步"}
                </button>
              )}
            </div>
          );
        })()}

        {!isOffline && versionInfo?.has_update && versionInfo.update_level === "required" && (
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-[#E5B89B] bg-[#FDF2EB] px-4 py-3 text-xs text-[#8C3D18] shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
            <div className="space-y-0.5">
              <div className="font-bold">
                ⚠️ MiniTrip 发布了重要更新 v{versionInfo.latest_version}（当前 v{versionInfo.current_version}）
              </div>
              <div className="text-[11px] opacity-90">
                {versionInfo.summary ? `${versionInfo.summary} · ` : ""}
                请对你的 Personal Agent 说「帮我更新 MiniTrip」进行 10 秒无损升级（行程与账本数据完全保留）。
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
                ✨ 发现新版本 <strong className="text-[#2C2621]">v{versionInfo.latest_version}</strong>
                {versionInfo.summary ? `（${versionInfo.summary}）` : ""} · 对你的 Agent 说「帮我更新 MiniTrip」即可无损升级
              </span>
              <button
                type="button"
                onClick={() => setDismissedOptionalVer(versionInfo.latest_version)}
                className="shrink-0 rounded-md px-1.5 py-0.5 text-[#9A8A78] hover:bg-[#EFE7DB] hover:text-[#2C2621] cursor-pointer"
                aria-label="关闭更新提示"
              >
                ✕
              </button>
            </div>
          )}

        {loading && (
          <div className="flex h-64 items-center justify-center text-sm text-[#786D62]">
            加载中…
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
                  输入访问口令
                </div>
                <p className="mt-1.5 text-xs text-[#786D62]">
                  当前实例已开启口令保护，输入你在 `.env` 中设置的 `ACCESS_TOKEN` 即可解锁（记住 30 天），也可在已登录设备上点「手机打开」扫码连入。
                </p>
                <form onSubmit={handleUnlockSubmit} className="mt-4 space-y-3">
                  <input
                    type="password"
                    autoFocus
                    required
                    placeholder="访问口令"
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
                    {authSubmitting ? "验证中…" : "解锁进入"}
                  </button>
                </form>
              </>
            ) : (
              <>
                <div className="flex items-center gap-2 text-base font-bold text-[#2C2621]">
                  <Smartphone className="h-4 w-4 text-[#C96A3B]" />
                  请在电脑端扫码配对
                </div>
                <p className="mt-2 text-xs leading-relaxed text-[#786D62]">
                  为防止酒店或公共 Wi-Fi 上的陌生设备误入，局域网设备需要先配对一次：请打开电脑上的 MiniTrip（本机免登录），点击右上角 <strong>「手机打开」</strong> 用手机扫描一次性二维码即可免密连入并记住 30 天。
                </p>
                <p className="mt-2 text-[11px] text-[#9A8A78]">
                  如果是 VPS / Docker 远端部署，请在 `.env` 中设置 `ACCESS_TOKEN` 后刷新即可口令登录。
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
                💾 你离线期间写的 {pendingEditCount} 处行程草稿已安全保留在本地，重新登录后会自动同步，不会丢失。
              </div>
            )}
          </div>
        )}

        {!loading && !error && !authLocked && !trip && (
          <div className="mx-auto mt-12 max-w-md rounded-2xl border border-dashed border-[#DFD4C5] bg-white p-8 text-center shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
            <div className="text-base font-bold text-[#2C2621]">还没有行程</div>
            <p className="mt-1.5 text-xs text-[#786D62]">
              你可以点击下方新建，或直接让你的 Personal Agent 规划完攻略后写入 MiniTrip。
            </p>
            <button
              onClick={() => setShowNewTrip(true)}
              className="mt-4 inline-flex items-center gap-1.5 rounded-xl bg-[#C96A3B] px-4 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer"
            >
              <Plus className="h-3.5 w-3.5" />
              新建行程
            </button>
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
                        日程 ({activeDays.length})
                      </span>
                      <button
                        onClick={handleAddDay}
                        className="inline-flex items-center gap-1 rounded-lg border border-[#E8DFD1] bg-[#FBF8F3] px-2 py-1 text-[11px] font-semibold text-[#2C2621] hover:bg-[#F3ECE1] cursor-pointer"
                      >
                        <Plus className="h-3 w-3" />
                        加一天
                      </button>
                    </div>

                    <div className="space-y-1.5">
                      {activeDays.map((d, idx) => {
                        const isSelected = selectedDay?.id === d.id;
                        const isDragTarget = dragOverDayId === d.id && draggingDayId !== d.id;
                        return (
                          <div
                            key={d.id}
                            draggable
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
                                  title="点击划掉并完成这一天"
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
                                    当前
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
                                    title="删除这一天"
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
                              {d.title.replace(/^Day\s*\d+\s*[｜|:-]?\s*/i, "")}
                            </div>
                          </div>
                        );
                      })}
                    </div>

                    {completedDays.length > 0 && (
                      <div className="mt-4 border-t border-dashed border-[#E8DFD1] pt-3">
                        <div className="mb-2 flex items-center gap-1.5 text-[11px] font-bold text-[#786D62]">
                          <Archive className="h-3.5 w-3.5 text-[#2F6F5E]" />
                          已完成 ({completedDays.length})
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
                                      title="点击取消完成并恢复"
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
                                  {d.title.replace(/^Day\s*\d+\s*[｜|:-]?\s*/i, "")}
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
                        今日参考汇率：<strong className="text-[#2C2621]">{fxInfo.reference.display_text}</strong>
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
                      isOffline={isOffline}
                      onRefresh={handleRefresh}
                      onDeleteDay={handleDeleteDay}
                      onLocalDayChange={handleLocalDayChange}
                      onPendingQueueChange={() => setPendingEditCount(countPendingDayEdits())}
                      onAuthExpired={() => {
                        clearOfflineCacheAndSw(false);
                        setPendingEditCount(countPendingDayEdits());
                        setAuthRequired(true);
                        setAuthLocked(true);
                      }}
                    />
                  ) : (
                    <div className="rounded-2xl border border-dashed border-[#DFD4C5] bg-white p-12 text-center text-sm text-[#786D62]">
                      点击「加一天」开始你的行程。
                    </div>
                  )}
                </section>
              </div>
            )}

            {activeTab === "map" && (
              <MapPanel
                trip={trip}
                activeDayNumber={selectedDay?.day_number ?? null}
                onRefresh={handleRefresh}
              />
            )}

            {activeTab === "radar" && (
              <PriceRadarPanel
                tripId={trip.id}
                days={trip.days}
                watches={watches}
                providers={providers}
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
                members={trip.members || ["我"]}
                activeDayNumber={selectedDay?.day_number ?? null}
                enableGroupSplit={groupSplitEnabled}
                enableReceiptInbox={receiptInboxEnabled}
                onRefresh={handleRefresh}
              />
            )}
          </>
        )}
      </main>

      {/* Mobile Floating Quick Receipt Camera Button (Warm Terracotta) */}
      {trip && receiptInboxEnabled && activeTab !== "budget" && (
        <label
          className="md:hidden fixed bottom-20 right-4 z-30 flex h-12 w-12 items-center justify-center rounded-full bg-[#C96A3B] text-white shadow-lg active:scale-95 transition cursor-pointer"
          title="随手拍小票"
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

      {/* Mobile Fixed Bottom Dynamic Brick App Bar */}
      {trip && (
        <nav
          style={{ gridTemplateColumns: `repeat(${visibleNavItems.length}, minmax(0, 1fr))` }}
          className="md:hidden fixed bottom-0 inset-x-0 z-30 grid border-t border-[#E8DFD1] bg-[#FBF8F3]/95 backdrop-blur-md px-2 py-1.5"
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
            <h3 className="text-base font-bold text-[#2C2621]">删除整个行程？</h3>
            <p className="text-xs leading-relaxed text-[#6B5F54]">
              确定要删除 <span className="font-bold text-[#2C2621]">「{trip.title}」</span> 吗？
              该行程下的所有日程、价格/放位监控、账单与小票将一并清空，且无法恢复。
            </p>
            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                disabled={deletingTrip}
                onClick={() => setShowDeleteTrip(false)}
                className="rounded-xl border border-[#E8DFD1] px-4 py-2 text-xs font-medium text-[#6B5F54] hover:bg-[#FBF8F3] cursor-pointer"
              >
                取消
              </button>
              <button
                type="button"
                disabled={deletingTrip}
                onClick={handleConfirmDeleteTrip}
                className="rounded-xl bg-[#C96A3B] px-4 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer disabled:opacity-50"
              >
                {deletingTrip ? "删除中..." : "确认删除"}
              </button>
            </div>
          </div>
        </div>
      )}

      {showNewTrip && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-[#2C2621]/35 p-4 backdrop-blur-[2px]">
          <form
            onSubmit={handleCreateTrip}
            className="w-full max-w-md space-y-3 rounded-2xl border border-[#E8DFD1] bg-white p-5 shadow-2xl"
          >
            <h3 className="text-base font-bold text-[#2C2621]">新建行程</h3>
            <input
              required
              placeholder="行程标题（如 2027 关西 10 日）"
              value={newTripForm.title}
              onChange={(e) => setNewTripForm({ ...newTripForm, title: e.target.value })}
              className="w-full rounded-xl border border-[#DFD4C5] bg-[#FBF8F3] px-3 py-2 text-sm"
            />
            <input
              placeholder="目的地（如 大阪 / 京都 / 奈良）"
              value={newTripForm.destination}
              onChange={(e) => setNewTripForm({ ...newTripForm, destination: e.target.value })}
              className="w-full rounded-xl border border-[#DFD4C5] bg-[#FBF8F3] px-3 py-2 text-sm"
            />
            <div className="grid grid-cols-2 gap-2">
              <input
                type="date"
                value={newTripForm.start_date}
                onChange={(e) => setNewTripForm({ ...newTripForm, start_date: e.target.value })}
                className="rounded-xl border border-[#DFD4C5] bg-[#FBF8F3] px-3 py-2 text-xs"
              />
              <input
                type="date"
                value={newTripForm.end_date}
                onChange={(e) => setNewTripForm({ ...newTripForm, end_date: e.target.value })}
                className="rounded-xl border border-[#DFD4C5] bg-[#FBF8F3] px-3 py-2 text-xs"
              />
            </div>
            <div className="grid grid-cols-2 gap-2">
              <input
                type="number"
                placeholder="总预算"
                value={newTripForm.total_budget}
                onChange={(e) =>
                  setNewTripForm({ ...newTripForm, total_budget: Number(e.target.value) })
                }
                className="rounded-xl border border-[#DFD4C5] bg-[#FBF8F3] px-3 py-2 text-xs"
              />
              <select
                value={newTripForm.base_currency}
                onChange={(e) => setNewTripForm({ ...newTripForm, base_currency: e.target.value })}
                className="rounded-xl border border-[#DFD4C5] bg-[#FBF8F3] px-3 py-2 text-xs"
              >
                {["CNY", "JPY", "USD", "EUR", "HKD", "SGD"].map((c) => (
                  <option key={c} value={c}>
                    币种：{c}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                onClick={() => setShowNewTrip(false)}
                className="rounded-xl border border-[#E8DFD1] px-4 py-2 text-xs font-medium text-[#6B5F54] cursor-pointer"
              >
                取消
              </button>
              <button
                type="submit"
                className="rounded-xl bg-[#C96A3B] px-4 py-2 text-xs font-semibold text-white cursor-pointer"
              >
                创建
              </button>
            </div>
          </form>
        </div>
      )}
      <PhonePairModal open={showPhonePair} onClose={() => setShowPhonePair(false)} />
    </div>
  );
}
