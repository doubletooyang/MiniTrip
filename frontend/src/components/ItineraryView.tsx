"use client";

import React, { useEffect, useRef, useState } from "react";
import dynamic from "next/dynamic";
import { CloudOff, AlertCircle, RefreshCw, MapPin } from "lucide-react";
import { api, ApiError, TripDay } from "@/lib/api";
import {
  enqueuePendingDayEdit,
  forceOverwritePendingDayEdit,
  getPendingDayEdit,
  PendingDayEdit,
  removePendingDayEdit,
} from "@/lib/offlineQueue";
import { tr, useAppLang } from "@/lib/i18n";

const TiptapDayEditor = dynamic(() => import("@/components/TiptapDayEditor"), {
  ssr: false,
  loading: () => (
    <div className="rounded-xl border border-dashed border-[#E8DFD1] bg-[#FBF8F3] py-8 text-center text-xs text-[#8C7E70]">
      Loading…
    </div>
  ),
});

interface Props {
  tripId: number;
  day: TripDay;
  canDelete?: boolean;
  isOffline?: boolean;
  isSnapshotMode?: boolean;
  snapshotKey?: string | null;
  onRefresh: () => Promise<void>;
  onOpenDayMap?: (dayNumber: number) => void;
  onDeleteDay?: (day: TripDay) => Promise<void>;
  onToggleComplete?: (dayId: number) => Promise<void>;
  onLocalDayChange?: (dayId: number, patch: { title?: string; content_md?: string }) => void;
  onPendingQueueChange?: () => void;
  onAuthExpired?: () => void;
}

export default function ItineraryView({
  tripId,
  day,
  isOffline = false,
  isSnapshotMode = false,
  snapshotKey = null,
  onRefresh,
  onOpenDayMap,
  onLocalDayChange,
  onPendingQueueChange,
  onAuthExpired,
}: Props) {
  const lang = useAppLang();
  const t = (en: string, zh: string) => tr(lang, en, zh);
  const queueScope = isSnapshotMode
    ? ({ originScope: "snapshot", snapshotKey: snapshotKey || `snap_${tripId}` } as const)
    : ({ originScope: "server" } as const);
  const queueScopeRef = useRef(queueScope);
  queueScopeRef.current = queueScope;

  const initialDraft =
    typeof window !== "undefined" ? getPendingDayEdit(tripId, day.id, queueScope) : null;
  const [title, setTitle] = useState(initialDraft?.title ?? day.title);
  const [contentMd, setContentMd] = useState(initialDraft?.content_md ?? day.content_md ?? "");
  const [saveState, setSaveState] = useState<"idle" | "saving" | "saved" | "queued" | "error">(
    initialDraft
      ? initialDraft.syncStatus === "conflict" || initialDraft.syncStatus === "failed"
        ? "error"
        : "queued"
      : "idle"
  );
  const [saveError, setSaveError] = useState<string | null>(initialDraft?.lastError ?? null);
  const [draftIssue, setDraftIssue] = useState<PendingDayEdit | null>(
    initialDraft && (initialDraft.syncStatus === "conflict" || initialDraft.syncStatus === "failed")
      ? initialDraft
      : null
  );
  const [resolvingIssue, setResolvingIssue] = useState(false);

  const titleAreaRef = useRef<HTMLTextAreaElement | null>(null);
  const saveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pendingBufferRef = useRef<{
    tripId: number;
    dayId: number;
    baseUpdatedAt: string | null;
    patch: { title?: string; content_md?: string };
  } | null>(null);
  const lastDayIdRef = useRef<number>(day.id);
  const dayUpdatedAtRef = useRef<string | null>(day.updated_at ?? null);
  const lastSavedMdRef = useRef<string>(initialDraft?.content_md ?? day.content_md ?? "");

  const persistPatch = async (
    targetTripId: number,
    targetDayId: number,
    patch: { title?: string; content_md?: string },
    baseUpdatedAt: string | null = dayUpdatedAtRef.current
  ) => {
    const offlineNow =
      isSnapshotMode || isOffline || (typeof navigator !== "undefined" && navigator.onLine === false);

    if (offlineNow) {
      enqueuePendingDayEdit(targetTripId, targetDayId, patch, {
        baseUpdatedAt,
        originScope: queueScopeRef.current.originScope,
        snapshotKey:
          queueScopeRef.current.originScope === "snapshot"
            ? queueScopeRef.current.snapshotKey
            : null,
      });
      if (patch.content_md !== undefined && targetDayId === lastDayIdRef.current) {
        lastSavedMdRef.current = patch.content_md;
      }
      onPendingQueueChange?.();
      if (targetDayId === lastDayIdRef.current) {
        setSaveError(null);
        setDraftIssue(null);
        setSaveState("queued");
      }
      return;
    }

    if (targetDayId === lastDayIdRef.current) {
      setSaveState("saving");
      setSaveError(null);
    }

    try {
      const updated = await api.updateDay(targetTripId, targetDayId, patch);
      removePendingDayEdit(targetTripId, targetDayId, queueScopeRef.current);
      onPendingQueueChange?.();
      if (targetDayId === lastDayIdRef.current) {
        if (updated?.updated_at) {
          dayUpdatedAtRef.current = updated.updated_at;
        }
        if (patch.content_md !== undefined) {
          lastSavedMdRef.current = patch.content_md;
        }
        setSaveError(null);
        setDraftIssue(null);
        setSaveState("saved");
        setTimeout(() => setSaveState((s) => (s === "saved" ? "idle" : s)), 1400);
      }
    } catch (err) {
      const isNetworkOrServer = !(err instanceof ApiError) || err.status >= 500;
      const isNotFound = err instanceof ApiError && err.status === 404;
      const isPermanentClientErr =
        err instanceof ApiError &&
        err.status >= 400 &&
        err.status < 500 &&
        err.status !== 401 &&
        err.status !== 404 &&
        err.status !== 408 &&
        err.status !== 429;

      if (!isNotFound) {
        enqueuePendingDayEdit(targetTripId, targetDayId, patch, {
          baseUpdatedAt,
          syncStatus: isPermanentClientErr ? "failed" : "pending",
          lastError: (err as Error).message || null,
          originScope: queueScopeRef.current.originScope,
          snapshotKey:
            queueScopeRef.current.originScope === "snapshot"
              ? queueScopeRef.current.snapshotKey
              : null,
        });
        onPendingQueueChange?.();
      }
      if (err instanceof ApiError && err.status === 401) {
        onAuthExpired?.();
        return;
      }
      if (targetDayId === lastDayIdRef.current) {
        if (patch.content_md !== undefined) {
          lastSavedMdRef.current = patch.content_md;
        }
        if (isNetworkOrServer) {
          setSaveError(null);
          setDraftIssue(null);
          setSaveState("queued");
        } else {
          setSaveError((err as Error).message || t("Save failed; draft kept locally", "保存失败，内容已暂存本地"));
          setDraftIssue(getPendingDayEdit(targetTripId, targetDayId, queueScopeRef.current));
          setSaveState("error");
        }
      }
    }
  };

  const flushBufferedNow = () => {
    if (saveTimerRef.current) {
      clearTimeout(saveTimerRef.current);
      saveTimerRef.current = null;
    }
    const buf = pendingBufferRef.current;
    if (!buf) return;
    pendingBufferRef.current = null;
    void persistPatch(buf.tripId, buf.dayId, buf.patch, buf.baseUpdatedAt);
  };

  const scheduleAutoSave = (nextPatch: { title?: string; content_md?: string }) => {
    onLocalDayChange?.(day.id, nextPatch);

    const prev = pendingBufferRef.current;
    if (prev && prev.tripId === tripId && prev.dayId === day.id) {
      pendingBufferRef.current = {
        tripId,
        dayId: day.id,
        baseUpdatedAt: prev.baseUpdatedAt,
        patch: { ...prev.patch, ...nextPatch },
      };
    } else {
      if (prev) {
        void persistPatch(prev.tripId, prev.dayId, prev.patch, prev.baseUpdatedAt);
      }
      pendingBufferRef.current = {
        tripId,
        dayId: day.id,
        baseUpdatedAt: dayUpdatedAtRef.current,
        patch: { ...nextPatch },
      };
    }

    if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
    setSaveError(null);
    setDraftIssue(null);

    const offlineNow =
      isSnapshotMode || isOffline || (typeof navigator !== "undefined" && navigator.onLine === false);
    if (offlineNow) {
      const buf = pendingBufferRef.current;
      pendingBufferRef.current = null;
      setSaveState("queued");
      if (buf) {
        void persistPatch(buf.tripId, buf.dayId, buf.patch, buf.baseUpdatedAt);
      }
      return;
    }

    setSaveState("saving");
    saveTimerRef.current = setTimeout(() => {
      saveTimerRef.current = null;
      const buf = pendingBufferRef.current;
      if (!buf) return;
      pendingBufferRef.current = null;
      void persistPatch(buf.tripId, buf.dayId, buf.patch, buf.baseUpdatedAt);
    }, 500);
  };

  const handleRetrySave = async () => {
    const draft = getPendingDayEdit(tripId, day.id, queueScopeRef.current);
    const patch: { title?: string; content_md?: string } = {
      title: draft?.title ?? title,
      content_md: draft?.content_md ?? contentMd,
    };
    await persistPatch(tripId, day.id, patch, draft?.baseUpdatedAt ?? dayUpdatedAtRef.current);
  };

  const handleForceOverwriteConflict = async () => {
    setResolvingIssue(true);
    try {
      await forceOverwritePendingDayEdit(tripId, day.id);
      setDraftIssue(null);
      setSaveError(null);
      setSaveState("saved");
      onPendingQueueChange?.();
      await onRefresh();
    } catch (err) {
      setSaveError((err as Error).message || t("Overwrite save failed", "覆盖保存失败"));
      setSaveState("error");
    } finally {
      setResolvingIssue(false);
    }
  };

  const handleDiscardLocalDraft = async () => {
    setResolvingIssue(true);
    try {
      removePendingDayEdit(tripId, day.id, queueScopeRef.current);
      setDraftIssue(null);
      setSaveError(null);
      setSaveState("idle");
      lastSavedMdRef.current = "";
      onPendingQueueChange?.();
      await onRefresh();
    } finally {
      setResolvingIssue(false);
    }
  };

  useEffect(() => {
    const isDaySwitched = lastDayIdRef.current !== day.id;
    if (isDaySwitched) {
      flushBufferedNow();
    }
    if (day.updated_at) {
      dayUpdatedAtRef.current = day.updated_at;
    }

    if (!isDaySwitched && pendingBufferRef.current?.dayId === day.id) {
      return;
    }

    const draft = getPendingDayEdit(tripId, day.id, queueScopeRef.current);
    const effectiveTitle = draft?.title ?? day.title;
    const effectiveMd = draft?.content_md ?? day.content_md ?? "";

    setTitle(effectiveTitle);
    if (draft && (draft.syncStatus === "conflict" || draft.syncStatus === "failed")) {
      setDraftIssue(draft);
      setSaveError(draft.lastError ?? null);
      setSaveState("error");
    } else if (!draft) {
      setDraftIssue(null);
      if ((saveState === "queued" || saveState === "error") && !pendingBufferRef.current) {
        setSaveState("idle");
        setSaveError(null);
      }
    } else if (draft && isDaySwitched) {
      setDraftIssue(null);
      setSaveState("queued");
      setSaveError(null);
    }

    if (isDaySwitched || effectiveMd.trim() !== lastSavedMdRef.current.trim()) {
      setContentMd(effectiveMd);
      lastDayIdRef.current = day.id;
      lastSavedMdRef.current = effectiveMd;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tripId, day.id, day.title, day.content_md, day.updated_at]);

  useEffect(() => {
    if (titleAreaRef.current) {
      titleAreaRef.current.style.height = "auto";
      titleAreaRef.current.style.height = `${titleAreaRef.current.scrollHeight}px`;
    }
  }, [title, day.id]);

  useEffect(() => {
    const handlePageHide = () => {
      const buf = pendingBufferRef.current;
      if (buf) {
        enqueuePendingDayEdit(buf.tripId, buf.dayId, buf.patch, {
          baseUpdatedAt: buf.baseUpdatedAt,
          originScope: queueScopeRef.current.originScope,
          snapshotKey:
            queueScopeRef.current.originScope === "snapshot"
              ? queueScopeRef.current.snapshotKey
              : null,
        });
      }
    };
    window.addEventListener("pagehide", handlePageHide);
    return () => {
      window.removeEventListener("pagehide", handlePageHide);
      flushBufferedNow();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <div className="relative rounded-2xl border border-[#E8DFD1] bg-white px-4 py-5 sm:px-9 sm:py-8 shadow-[0_1px_3px_rgba(44,38,33,0.04)]">
      {/* Minimal Top Meta Strip (Day badge + date + auto-save indicator + Day Map shortcut) */}
      <div className="flex flex-wrap items-center justify-between gap-2 pb-3.5 sm:pb-4 border-b border-[#F2ECE2]">
        <div className="flex items-center gap-2.5 flex-wrap">
          <span
            className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-bold tracking-wide ${
              day.is_completed
                ? "bg-[#E6F3EE] text-[#2F6F5E] ring-1 ring-[#BCE0D4]"
                : "bg-[#C96A3B] text-white"
            }`}
          >
            DAY {day.day_number}
          </span>
          {day.date_str && (
            <span className="tabular-nums text-xs font-medium text-[#786D62]">{day.date_str}</span>
          )}
          {saveState === "saving" && (
            <span className="text-[11px] text-[#A89B8D]">{t("Saving…", "自动保存中…")}</span>
          )}
          {saveState === "saved" && (
            <span className="text-[11px] text-[#2F6F5E]">{t("Saved", "已自动保存")}</span>
          )}
          {saveState === "queued" && (
            <span className="inline-flex items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-800">
              <CloudOff className="h-3 w-3" />
              {t("Saved locally", "已暂存本地")}
            </span>
          )}
          {saveState === "error" && (
            <span className="inline-flex items-center gap-1.5 rounded-full border border-[#E7C2B0] bg-[#FDF0E9] px-2.5 py-0.5 text-[10px] font-semibold text-[#9A4720]">
              <AlertCircle className="h-3 w-3 shrink-0" />
              <span>{saveError || t("Save failed (kept locally)", "保存失败（已暂存本地）")}</span>
              <button
                type="button"
                onClick={handleRetrySave}
                className="inline-flex items-center gap-0.5 underline hover:text-[#6B2D10] cursor-pointer"
              >
                <RefreshCw className="h-2.5 w-2.5" />
                {t("Retry", "重试")}
              </button>
            </span>
          )}
        </div>
        {onOpenDayMap && (
          <button
            type="button"
            onClick={() => onOpenDayMap(day.day_number)}
            className="inline-flex items-center gap-1 rounded-xl border border-[#E8DFD1] bg-white px-2.5 py-1 text-xs font-semibold text-[#2C2621] hover:border-[#D7C7B2] hover:bg-[#F3ECE1] transition cursor-pointer"
          >
            <MapPin className="h-3.5 w-3.5 text-[#C96A3B]" />
            {t("Day Map", "当日地图")}
          </button>
        )}
      </div>

      {draftIssue && (
        <div className="mt-4 rounded-xl border border-[#E7C2B0] bg-[#FDF5EF] p-3.5 text-xs text-[#8C3D18] space-y-2">
          <div className="font-bold">
            {draftIssue.syncStatus === "conflict"
              ? t(
                  "Version conflict: this day was updated elsewhere while offline",
                  "检测到版本冲突：离线期间这一天在其他端也被修改过"
                )
              : t(
                  "Offline draft failed to sync",
                  "离线草稿未能同步到服务端"
                )}
          </div>
          {draftIssue.lastError && <div className="text-[11px] opacity-90">{draftIssue.lastError}</div>}
          {draftIssue.syncStatus === "conflict" && draftIssue.serverConflict && (
            <div className="rounded-lg border border-[#E8DFD1] bg-white/80 p-2.5 text-[11px] text-[#5C4D40]">
              <div className="font-semibold text-[#2C2621]">
                {t("Latest title: ", "服务端最新版标题：")}
                {draftIssue.serverConflict.title}
              </div>
              <div className="mt-1 line-clamp-3 whitespace-pre-wrap opacity-85">
                {draftIssue.serverConflict.content_md || t("(Empty)", "（无正文）")}
              </div>
            </div>
          )}
          <div className="flex flex-wrap items-center gap-2 pt-0.5">
            <button
              type="button"
              disabled={resolvingIssue}
              onClick={
                draftIssue.syncStatus === "conflict" ? handleForceOverwriteConflict : handleRetrySave
              }
              className="rounded-lg bg-[#C96A3B] px-3 py-1.5 text-[11px] font-semibold text-white hover:bg-[#B2562A] disabled:opacity-50 cursor-pointer"
            >
              {draftIssue.syncStatus === "conflict"
                ? t("Keep local edit", "保留本机修改")
                : t("Retry save", "重试保存")}
            </button>
            <button
              type="button"
              disabled={resolvingIssue}
              onClick={handleDiscardLocalDraft}
              className="rounded-lg border border-[#DFD3C3] bg-white px-3 py-1.5 text-[11px] font-semibold text-[#5C4D40] hover:bg-[#F3ECE1] disabled:opacity-50 cursor-pointer"
            >
              {draftIssue.syncStatus === "conflict"
                ? t("Use server version", "使用服务端最新版")
                : t("Discard draft", "放弃此条草稿")}
            </button>
          </div>
        </div>
      )}

      {/* Auto-Wrapping Directly Editable Day Title */}
      <textarea
        ref={titleAreaRef}
        rows={1}
        value={title}
        onChange={(e) => {
          const v = e.target.value.replace(/\n/g, "");
          setTitle(v);
          scheduleAutoSave({ title: v });
        }}
        placeholder={t("Enter day title…", "输入当天行程标题…")}
        className="mt-5 mb-4 w-full resize-none overflow-hidden bg-transparent text-xl sm:text-2xl font-bold leading-snug tracking-tight text-[#2C2621] placeholder:text-[#C7B9A8] focus:outline-none"
      />

      {/* Always-Direct Notion-Style Editor: tap checkbox to complete, tap any text to edit immediately */}
      <TiptapDayEditor
        dayId={day.id}
        markdown={contentMd}
        onChangeMarkdown={(nextMd) => {
          setContentMd(nextMd);
          scheduleAutoSave({ content_md: nextMd });
        }}
      />
    </div>
  );
}
