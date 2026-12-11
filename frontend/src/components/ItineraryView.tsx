"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import dynamic from "next/dynamic";
import {
  CheckCircle2,
  RotateCcw,
  Trash2,
  CloudOff,
  AlertCircle,
  RefreshCw,
  Pencil,
  Check,
} from "lucide-react";
import { api, ApiError, isSafeHttpUrl, TripDay } from "@/lib/api";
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
      Loading editor…
    </div>
  ),
});

interface Props {
  tripId: number;
  day: TripDay;
  canDelete: boolean;
  isOffline?: boolean;
  isSnapshotMode?: boolean;
  snapshotKey?: string | null;
  onRefresh: () => Promise<void>;
  onDeleteDay: (day: TripDay) => Promise<void>;
  onToggleComplete?: (dayId: number) => Promise<void>;
  onLocalDayChange?: (dayId: number, patch: { title?: string; content_md?: string }) => void;
  onPendingQueueChange?: () => void;
  onAuthExpired?: () => void;
}

const TASK_LINE_RE = /^(\s*)([-*]\s+\[)([ xX])(\]\s+)(.*)$/;
const BULLET_LINE_RE = /^(\s*)[-*•]\s+(.*)$/;
const ORDERED_LINE_RE = /^(\s*)\d+\.\s+(.*)$/;

function renderInlineMarkdown(text: string, depth = 0): React.ReactNode[] {
  if (!text || depth > 3) return [text];
  const nodes: React.ReactNode[] = [];
  // Matches `code`, **bold**, ~~strike~~, [label](url), or *italic* (lookbehind-free for older iOS WebViews)
  const tokenRe = /(`[^`]+`|\*\*(?:[^*]|\*(?!\*))+\*\*|~~[^~]+~~|\[[^\]]+\]\([^)]+\)|\*[^\s*](?:[^*\n]*[^\s*])?\*)/g;
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let keyIdx = 0;

  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIdx) {
      nodes.push(text.slice(lastIdx, match.index));
    }
    const tok = match[0];
    if (tok.startsWith("`") && tok.endsWith("`")) {
      nodes.push(<code key={keyIdx++}>{tok.slice(1, -1)}</code>);
    } else if (tok.startsWith("**") && tok.endsWith("**")) {
      nodes.push(<strong key={keyIdx++}>{renderInlineMarkdown(tok.slice(2, -2), depth + 1)}</strong>);
    } else if (tok.startsWith("~~") && tok.endsWith("~~")) {
      nodes.push(<s key={keyIdx++}>{renderInlineMarkdown(tok.slice(2, -2), depth + 1)}</s>);
    } else if (tok.startsWith("*") && tok.endsWith("*") && tok.length > 2) {
      nodes.push(<em key={keyIdx++}>{renderInlineMarkdown(tok.slice(1, -1), depth + 1)}</em>);
    } else if (tok.startsWith("[")) {
      const mLink = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(tok);
      if (mLink && isSafeHttpUrl(mLink[2])) {
        nodes.push(
          <a
            key={keyIdx++}
            href={mLink[2]}
            target="_blank"
            rel="noopener noreferrer"
            className="text-[#2F6F5E] underline underline-offset-2 hover:text-[#C96A3B]"
          >
            {renderInlineMarkdown(mLink[1], depth + 1)}
          </a>
        );
      } else {
        nodes.push(tok);
      }
    } else {
      nodes.push(tok);
    }
    lastIdx = match.index + tok.length;
  }
  if (lastIdx < text.length) {
    nodes.push(text.slice(lastIdx));
  }
  return nodes;
}

type MdBlock =
  | { type: "heading"; level: 1 | 2 | 3 | 4; text: string; key: string }
  | { type: "hr"; key: string }
  | { type: "code"; lang: string; text: string; key: string }
  | { type: "quote"; lines: string[]; key: string }
  | { type: "tasks"; items: Array<{ lineIdx: number; checked: boolean; text: string; indent: number }>; key: string }
  | { type: "bullets"; items: Array<{ text: string; indent: number }>; key: string }
  | { type: "ordered"; items: Array<{ text: string; indent: number }>; key: string }
  | { type: "paragraph"; lines: string[]; key: string };

function calcIndentLevel(leadingWs: string): number {
  const expanded = leadingWs.replace(/\t/g, "  ").length;
  return Math.min(3, Math.floor(expanded / 2));
}

function parseMarkdownBlocks(md: string): MdBlock[] {
  const rawLines = (md || "").split(/\r?\n/);
  const blocks: MdBlock[] = [];
  let i = 0;

  while (i < rawLines.length) {
    const raw = rawLines[i];
    const trimmed = raw.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }

    if (trimmed.startsWith("```")) {
      const start = i;
      const lang = trimmed.slice(3).trim();
      const codeLines: string[] = [];
      i += 1;
      while (i < rawLines.length && !rawLines[i].trim().startsWith("```")) {
        codeLines.push(rawLines[i]);
        i += 1;
      }
      if (i < rawLines.length && rawLines[i].trim().startsWith("```")) {
        i += 1;
      }
      blocks.push({ type: "code", lang, text: codeLines.join("\n"), key: `code-${start}` });
      continue;
    }

    const hMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
    if (hMatch) {
      blocks.push({
        type: "heading",
        level: Math.min(4, hMatch[1].length) as 1 | 2 | 3 | 4,
        text: hMatch[2].trim(),
        key: `h-${i}`,
      });
      i += 1;
      continue;
    }

    if (/^([-*_]){3,}$/.test(trimmed)) {
      blocks.push({ type: "hr", key: `hr-${i}` });
      i += 1;
      continue;
    }

    if (TASK_LINE_RE.test(raw)) {
      const start = i;
      const items: Array<{ lineIdx: number; checked: boolean; text: string; indent: number }> = [];
      while (i < rawLines.length && TASK_LINE_RE.test(rawLines[i])) {
        const m = TASK_LINE_RE.exec(rawLines[i])!;
        items.push({
          lineIdx: i,
          checked: m[3].toLowerCase() === "x",
          text: m[5].trim(),
          indent: calcIndentLevel(m[1]),
        });
        i += 1;
      }
      blocks.push({ type: "tasks", items, key: `tk-${start}` });
      continue;
    }

    if (BULLET_LINE_RE.test(raw)) {
      const start = i;
      const items: Array<{ text: string; indent: number }> = [];
      while (
        i < rawLines.length &&
        BULLET_LINE_RE.test(rawLines[i]) &&
        !TASK_LINE_RE.test(rawLines[i])
      ) {
        const m = BULLET_LINE_RE.exec(rawLines[i])!;
        items.push({ text: m[2].trim(), indent: calcIndentLevel(m[1]) });
        i += 1;
      }
      blocks.push({ type: "bullets", items, key: `ul-${start}` });
      continue;
    }

    if (ORDERED_LINE_RE.test(raw)) {
      const start = i;
      const items: Array<{ text: string; indent: number }> = [];
      while (i < rawLines.length && ORDERED_LINE_RE.test(rawLines[i])) {
        const m = ORDERED_LINE_RE.exec(rawLines[i])!;
        items.push({ text: m[2].trim(), indent: calcIndentLevel(m[1]) });
        i += 1;
      }
      blocks.push({ type: "ordered", items, key: `ol-${start}` });
      continue;
    }

    if (/^>\s?/.test(trimmed)) {
      const start = i;
      const qLines: string[] = [];
      while (i < rawLines.length && /^>\s?/.test(rawLines[i].trim())) {
        qLines.push(rawLines[i].trim().replace(/^>\s?/, ""));
        i += 1;
      }
      blocks.push({ type: "quote", lines: qLines, key: `q-${start}` });
      continue;
    }

    const start = i;
    const pLines: string[] = [];
    while (
      i < rawLines.length &&
      rawLines[i].trim() !== "" &&
      !rawLines[i].trim().startsWith("```") &&
      !/^(#{1,4})\s+/.test(rawLines[i].trim()) &&
      !/^([-*_]){3,}$/.test(rawLines[i].trim()) &&
      !TASK_LINE_RE.test(rawLines[i]) &&
      !BULLET_LINE_RE.test(rawLines[i]) &&
      !ORDERED_LINE_RE.test(rawLines[i]) &&
      !/^>\s?/.test(rawLines[i].trim())
    ) {
      pLines.push(rawLines[i].trim());
      i += 1;
    }
    blocks.push({ type: "paragraph", lines: pLines, key: `p-${start}` });
  }
  return blocks;
}

export default function ItineraryView({
  tripId,
  day,
  canDelete,
  isOffline = false,
  isSnapshotMode = false,
  snapshotKey = null,
  onRefresh,
  onDeleteDay,
  onToggleComplete,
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
  const [isEditingBody, setIsEditingBody] = useState(false);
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
      // H3: Zero network cost in offline/snapshot mode — write immediately to localStorage so tapping
      // "同步给 Agent" right after toggling a checkbox never loses the last edit!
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

  const handleToggleMarkdownCheckbox = (lineIdx: number) => {
    const lines = (contentMd || "").split(/\r?\n/);
    if (lineIdx < 0 || lineIdx >= lines.length) return;
    const m = TASK_LINE_RE.exec(lines[lineIdx]);
    if (!m) return;
    const nextMark = m[3].toLowerCase() === "x" ? " " : "x";
    lines[lineIdx] = `${m[1]}${m[2]}${nextMark}${m[4]}${m[5]}`;
    const nextMd = lines.join("\n");
    setContentMd(nextMd);
    scheduleAutoSave({ content_md: nextMd });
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
      setIsEditingBody(false);
    }
    if (day.updated_at) {
      dayUpdatedAtRef.current = day.updated_at;
    }

    // Do NOT overwrite active in-flight keystrokes/checkbox toggles on the same day from stale
    // localStorage draft during the 500ms debounce window!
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

  const handleToggleComplete = async () => {
    try {
      setSaveError(null);
      if (onToggleComplete) {
        await onToggleComplete(day.id);
        return;
      }
      await api.toggleDayComplete(tripId, day.id);
      await onRefresh();
    } catch (err) {
      setSaveError(
        isOffline || (typeof navigator !== "undefined" && navigator.onLine === false)
          ? t("Toggling day completion requires a connection.", "离线状态暂不支持切换整天完成状态，请联网后再试")
          : `${t("Status update failed", "状态更新失败")}: ${(err as Error).message}`
      );
      setSaveState("error");
    }
  };

  const blocks = useMemo(() => parseMarkdownBlocks(contentMd), [contentMd]);

  return (
    <div className="relative rounded-2xl border border-[#E8DFD1] bg-white px-5 py-6 sm:px-9 sm:py-8 shadow-[0_1px_3px_rgba(44,38,33,0.04)]">
      {/* Warm Minimalist Top Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 pb-4 border-b border-[#F2ECE2]">
        <div className="flex items-center gap-2.5">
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
              {isSnapshotMode
                ? t("Saved locally · Sync to Agent above", "已存本地 · 可点上方同步给 Agent")
                : t("Queued offline · Auto-syncs when online", "已暂存本地 · 联网自动同步")}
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

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => {
              if (isEditingBody) flushBufferedNow();
              setIsEditingBody((v) => !v);
            }}
            className={`inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-semibold transition cursor-pointer ${
              isEditingBody
                ? "border border-[#C96A3B] bg-[#FDF0E9] text-[#C96A3B]"
                : "border border-[#E8DFD1] bg-[#FBF8F3] text-[#2C2621] hover:bg-[#F3ECE1]"
            }`}
          >
            {isEditingBody ? (
              <>
                <Check className="h-3.5 w-3.5" />
                {t("Done", "完成编辑")}
              </>
            ) : (
              <>
                <Pencil className="h-3.5 w-3.5 text-[#C96A3B]" />
                {t("Edit", "编辑正文")}
              </>
            )}
          </button>

          <button
            onClick={handleToggleComplete}
            className={`inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-semibold transition cursor-pointer ${
              day.is_completed
                ? "border border-[#E8DFD1] bg-[#FBF8F3] text-[#2C2621] hover:bg-[#F3ECE1]"
                : "bg-[#2F6F5E] text-white hover:bg-[#24594B]"
            }`}
          >
            {day.is_completed ? (
              <>
                <RotateCcw className="h-3.5 w-3.5" />
                {t("Reopen", "恢复进行中")}
              </>
            ) : (
              <>
                <CheckCircle2 className="h-3.5 w-3.5" />
                {t("Mark Done", "标记已完成")}
              </>
            )}
          </button>

          {canDelete && (
            <button
              onClick={() => onDeleteDay(day)}
              className="inline-flex items-center justify-center rounded-xl border border-[#E8DFD1] bg-white p-1.5 text-[#B0A496] hover:border-[#E7C2B0] hover:bg-[#FDF0E9] hover:text-[#C96A3B] transition cursor-pointer"
              title={t("Delete day", "删除这一天")}
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </div>

      {draftIssue && (
        <div className="mt-4 rounded-xl border border-[#E7C2B0] bg-[#FDF5EF] p-3.5 text-xs text-[#8C3D18] space-y-2">
          <div className="font-bold">
            {draftIssue.syncStatus === "conflict"
              ? t(
                  "⚠️ Version conflict: this day was also edited on desktop or by your Agent while offline",
                  "⚠️ 检测到版本冲突：你离线期间电脑端或 Agent 也修改了这一天"
                )
              : t(
                  "⚠️ Offline draft failed to sync (auto-retry paused)",
                  "⚠️ 离线草稿未能同步到服务端（已停止自动重试）"
                )}
          </div>
          {draftIssue.lastError && <div className="text-[11px] opacity-90">{draftIssue.lastError}</div>}
          {draftIssue.syncStatus === "conflict" && draftIssue.serverConflict && (
            <div className="rounded-lg border border-[#E8DFD1] bg-white/80 p-2.5 text-[11px] text-[#5C4D40]">
              <div className="font-semibold text-[#2C2621]">
                {t("Server latest title: ", "服务端最新版标题：")}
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
                ? t("Keep local edit (overwrite server)", "保留本机修改（覆盖服务端）")
                : t("Retry save", "重试保存")}
            </button>
            <button
              type="button"
              disabled={resolvingIssue}
              onClick={handleDiscardLocalDraft}
              className="rounded-lg border border-[#DFD3C3] bg-white px-3 py-1.5 text-[11px] font-semibold text-[#5C4D40] hover:bg-[#F3ECE1] disabled:opacity-50 cursor-pointer"
            >
              {draftIssue.syncStatus === "conflict"
                ? t("Discard local draft (use server)", "放弃本地草稿（使用服务端最新版）")
                : t("Discard draft", "放弃此条草稿")}
            </button>
          </div>
        </div>
      )}

      {/* Auto-Wrapping Editable Day Title */}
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

      {/* Default: Ultra-light zero-Tiptap interactive Markdown reader; click Edit to lazy-load Tiptap */}
      {isEditingBody ? (
        <TiptapDayEditor
          dayId={day.id}
          markdown={contentMd}
          onChangeMarkdown={(nextMd) => {
            setContentMd(nextMd);
            scheduleAutoSave({ content_md: nextMd });
          }}
        />
      ) : (
        <div className="notion-canvas">
          {blocks.length === 0 ? (
            <button
              type="button"
              onClick={() => setIsEditingBody(true)}
              className="w-full rounded-xl border border-dashed border-[#E8DFD1] bg-[#FDFBF7] py-10 text-center text-sm text-[#A89B8D] hover:border-[#C96A3B]/50 hover:text-[#6B5F54] transition cursor-pointer"
            >
              {t(
                "Blank page: ask your Personal Agent to write your itinerary, or click here to start editing…",
                "这是一张白纸：让你的 Personal Agent 写入行程，或者点击这里开始编辑…"
              )}
            </button>
          ) : (
            <div className="ProseMirror space-y-2.5">
              {blocks.map((blk) => {
                if (blk.type === "heading") {
                  if (blk.level === 1) return <h1 key={blk.key}>{renderInlineMarkdown(blk.text)}</h1>;
                  if (blk.level === 2) return <h2 key={blk.key}>{renderInlineMarkdown(blk.text)}</h2>;
                  if (blk.level === 3) return <h3 key={blk.key}>{renderInlineMarkdown(blk.text)}</h3>;
                  return (
                    <h4 key={blk.key} className="text-sm font-bold text-[#2C2621] mt-2">
                      {renderInlineMarkdown(blk.text)}
                    </h4>
                  );
                }
                if (blk.type === "hr") {
                  return <hr key={blk.key} className="my-3 border-[#EFE7DB]" />;
                }
                if (blk.type === "code") {
                  return (
                    <pre
                      key={blk.key}
                      className="overflow-x-auto rounded-xl border border-[#EFE7DB] bg-[#FBF8F3] p-3 text-xs text-[#2C2621]"
                    >
                      <code>{blk.text}</code>
                    </pre>
                  );
                }
                if (blk.type === "quote") {
                  return (
                    <blockquote key={blk.key}>
                      {blk.lines.map((ln, idx) => (
                        <p key={idx}>{renderInlineMarkdown(ln)}</p>
                      ))}
                    </blockquote>
                  );
                }
                if (blk.type === "tasks") {
                  return (
                    <ul key={blk.key} data-type="taskList">
                      {blk.items.map((item) => (
                        <li
                          key={item.lineIdx}
                          data-type="taskItem"
                          data-checked={String(item.checked)}
                          style={item.indent > 0 ? { marginLeft: `${item.indent * 18}px` } : undefined}
                        >
                          <label className="task-check-wrap">
                            <button
                              type="button"
                              role="checkbox"
                              aria-checked={item.checked}
                              aria-label="完成此项"
                              onClick={() => handleToggleMarkdownCheckbox(item.lineIdx)}
                              className="task-check-btn cursor-pointer"
                            >
                              {item.checked ? (
                                <svg
                                  viewBox="0 0 14 14"
                                  fill="none"
                                  xmlns="http://www.w3.org/2000/svg"
                                  className="task-check-icon"
                                >
                                  <path
                                    d="M2.75 7.3L5.6 10.15L11.25 4.25"
                                    stroke="currentColor"
                                    strokeWidth="2.1"
                                    strokeLinecap="round"
                                    strokeLinejoin="round"
                                  />
                                </svg>
                              ) : null}
                            </button>
                          </label>
                          <div>
                            <p>{renderInlineMarkdown(item.text)}</p>
                          </div>
                        </li>
                      ))}
                    </ul>
                  );
                }
                if (blk.type === "bullets") {
                  return (
                    <ul key={blk.key}>
                      {blk.items.map((item, idx) => (
                        <li
                          key={idx}
                          style={item.indent > 0 ? { marginLeft: `${item.indent * 18}px` } : undefined}
                        >
                          <p>{renderInlineMarkdown(item.text)}</p>
                        </li>
                      ))}
                    </ul>
                  );
                }
                if (blk.type === "ordered") {
                  return (
                    <ol key={blk.key} className="list-decimal pl-5 space-y-1">
                      {blk.items.map((item, idx) => (
                        <li
                          key={idx}
                          style={item.indent > 0 ? { marginLeft: `${item.indent * 18}px` } : undefined}
                        >
                          <p>{renderInlineMarkdown(item.text)}</p>
                        </li>
                      ))}
                    </ol>
                  );
                }
                return (
                  <p key={blk.key}>
                    {blk.lines.map((ln, idx) => (
                      <React.Fragment key={idx}>
                        {idx > 0 && <br />}
                        {renderInlineMarkdown(ln)}
                      </React.Fragment>
                    ))}
                  </p>
                );
              })}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
