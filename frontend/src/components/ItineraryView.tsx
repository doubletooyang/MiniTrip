"use client";

import React, { useEffect, useRef, useState } from "react";
import { useEditor, EditorContent } from "@tiptap/react";
import StarterKit from "@tiptap/starter-kit";
import TaskList from "@tiptap/extension-task-list";
import TaskItem from "@tiptap/extension-task-item";
import Placeholder from "@tiptap/extension-placeholder";
import {
  CheckCircle2,
  RotateCcw,
  Trash2,
  Bold,
  Code,
  Strikethrough,
  Heading2,
  CheckSquare,
  List,
  CloudOff,
  AlertCircle,
  RefreshCw,
} from "lucide-react";
import { api, ApiError, TripDay } from "@/lib/api";
import { markdownToTiptapHtml, tiptapJsonToMarkdown } from "@/lib/markdownBridge";
import {
  enqueuePendingDayEdit,
  forceOverwritePendingDayEdit,
  getPendingDayEdit,
  PendingDayEdit,
  removePendingDayEdit,
} from "@/lib/offlineQueue";

const CHECK_SVG = `<svg viewBox="0 0 14 14" fill="none" xmlns="http://www.w3.org/2000/svg" class="task-check-icon"><path d="M2.75 7.3L5.6 10.15L11.25 4.25" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

/**
 * Custom Tiptap TaskItem:
 * 1) Uses a non-input <button role="checkbox"> inside contenteditable="false" with ProseMirror
 *    `stopEvent` isolation so tapping a checkbox on mobile NEVER pops up the virtual keyboard.
 * 2) Preserves exact chronological document order in Markdown; visual sinking to bottom is handled
 *    by CSS flex `order: 1` on `[data-checked="true"]` so unchecking ALWAYS restores exact original position!
 */
const AutoSinkTaskItem = TaskItem.extend({
  addNodeView() {
    return ({ node, HTMLAttributes, getPos, editor }) => {
      let currentNode = node;

      const listItem = document.createElement("li");
      Object.entries(HTMLAttributes).forEach(([k, v]) => {
        if (v !== undefined && v !== null) listItem.setAttribute(k, String(v));
      });
      listItem.setAttribute("data-type", "taskItem");
      listItem.setAttribute("data-checked", String(Boolean(currentNode.attrs.checked)));

      const checkboxWrapper = document.createElement("label");
      checkboxWrapper.contentEditable = "false";
      checkboxWrapper.className = "task-check-wrap";

      const checkboxBtn = document.createElement("button");
      checkboxBtn.type = "button";
      checkboxBtn.tabIndex = -1;
      checkboxBtn.setAttribute("role", "checkbox");
      checkboxBtn.setAttribute("aria-label", "完成此项");
      checkboxBtn.className = "task-check-btn";

      const syncVisual = (checked: boolean) => {
        listItem.setAttribute("data-checked", String(checked));
        checkboxBtn.setAttribute("aria-checked", String(checked));
        checkboxBtn.innerHTML = checked ? CHECK_SVG : "";
      };
      syncVisual(Boolean(currentNode.attrs.checked));

      const preventFocus = (e: Event) => {
        e.preventDefault();
        e.stopPropagation();
      };
      checkboxBtn.addEventListener("mousedown", preventFocus);
      checkboxBtn.addEventListener("pointerdown", (e) => {
        e.stopPropagation();
      });

      const handleToggle = (e: Event) => {
        e.preventDefault();
        e.stopPropagation();
        const pos = typeof getPos === "function" ? getPos() : undefined;
        if (typeof pos !== "number") return;

        // Ensure mobile soft keyboard stays closed
        if (document.activeElement instanceof HTMLElement && editor.view.dom.contains(document.activeElement)) {
          document.activeElement.blur();
        }

        const { state, view } = editor;
        const nextChecked = !currentNode.attrs.checked;
        const tr = state.tr.setNodeMarkup(pos, undefined, {
          ...currentNode.attrs,
          checked: nextChecked,
        });
        view.dispatch(tr);
      };

      checkboxBtn.addEventListener("click", handleToggle);
      checkboxWrapper.appendChild(checkboxBtn);

      const content = document.createElement("div");
      listItem.appendChild(checkboxWrapper);
      listItem.appendChild(content);

      return {
        dom: listItem,
        contentDOM: content,
        update(updatedNode) {
          if (updatedNode.type !== currentNode.type) return false;
          currentNode = updatedNode;
          syncVisual(Boolean(updatedNode.attrs.checked));
          return true;
        },
        stopEvent(event) {
          return checkboxWrapper.contains(event.target as Node);
        },
        ignoreMutation(mutation) {
          if (checkboxWrapper.contains(mutation.target)) return true;
          if (mutation.type === "attributes" && mutation.target === listItem) return true;
          return false;
        },
      };
    };
  },
});

interface Props {
  tripId: number;
  day: TripDay;
  canDelete: boolean;
  isOffline?: boolean;
  onRefresh: () => Promise<void>;
  onDeleteDay: (day: TripDay) => Promise<void>;
  onLocalDayChange?: (dayId: number, patch: { title?: string; content_md?: string }) => void;
  onPendingQueueChange?: () => void;
  onAuthExpired?: () => void;
}

interface FloatingPos {
  top: number;
  left: number;
}

export default function ItineraryView({
  tripId,
  day,
  canDelete,
  isOffline = false,
  onRefresh,
  onDeleteDay,
  onLocalDayChange,
  onPendingQueueChange,
  onAuthExpired,
}: Props) {
  const initialDraft = typeof window !== "undefined" ? getPendingDayEdit(tripId, day.id) : null;
  const [title, setTitle] = useState(initialDraft?.title ?? day.title);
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
  const [bubblePos, setBubblePos] = useState<FloatingPos | null>(null);

  const canvasWrapRef = useRef<HTMLDivElement | null>(null);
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
  const isHydratingRef = useRef<boolean>(false);

  const persistPatch = async (
    targetTripId: number,
    targetDayId: number,
    patch: { title?: string; content_md?: string },
    baseUpdatedAt: string | null = dayUpdatedAtRef.current
  ) => {
    const offlineNow =
      isOffline || (typeof navigator !== "undefined" && navigator.onLine === false);

    if (offlineNow) {
      enqueuePendingDayEdit(targetTripId, targetDayId, patch, { baseUpdatedAt });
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
      removePendingDayEdit(targetTripId, targetDayId);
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
        });
        onPendingQueueChange?.();
      }
      if (err instanceof ApiError && err.status === 401) {
        onAuthExpired?.();
        return;
      }
      if (targetDayId === lastDayIdRef.current) {
        if (isNetworkOrServer) {
          if (patch.content_md !== undefined) {
            lastSavedMdRef.current = patch.content_md;
          }
          setSaveError(null);
          setDraftIssue(null);
          setSaveState("queued");
        } else {
          setSaveError((err as Error).message || "保存失败，内容已暂存本地");
          setDraftIssue(getPendingDayEdit(targetTripId, targetDayId));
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
    // Keep parent state and offline cache updated immediately so switching days never loses typing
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
        // Flush any buffered edit from a previous day before replacing buffer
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
    setSaveState(
      isOffline || (typeof navigator !== "undefined" && navigator.onLine === false)
        ? "queued"
        : "saving"
    );

    saveTimerRef.current = setTimeout(() => {
      saveTimerRef.current = null;
      const buf = pendingBufferRef.current;
      if (!buf) return;
      pendingBufferRef.current = null;
      void persistPatch(buf.tripId, buf.dayId, buf.patch, buf.baseUpdatedAt);
    }, 500);
  };

  const handleRetrySave = async () => {
    const draft = getPendingDayEdit(tripId, day.id);
    const patch: { title?: string; content_md?: string } = {
      title: draft?.title ?? title,
      content_md:
        draft?.content_md ?? (editor ? tiptapJsonToMarkdown(editor.getJSON()) : day.content_md),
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
      setSaveError((err as Error).message || "覆盖保存失败");
      setSaveState("error");
    } finally {
      setResolvingIssue(false);
    }
  };

  const handleDiscardLocalDraft = async () => {
    setResolvingIssue(true);
    try {
      removePendingDayEdit(tripId, day.id);
      setDraftIssue(null);
      setSaveError(null);
      setSaveState("idle");
      editor?.commands.blur();
      lastSavedMdRef.current = "";
      onPendingQueueChange?.();
      await onRefresh();
    } finally {
      setResolvingIssue(false);
    }
  };

  const editor = useEditor({
    immediatelyRender: false,
    extensions: [
      StarterKit.configure({
        heading: { levels: [1, 2, 3] },
        link: {
          openOnClick: false,
          autolink: true,
        },
      }),
      TaskList,
      AutoSinkTaskItem.configure({ nested: true }),
      Placeholder.configure({
        placeholder: "这是一张白纸：让你的 Personal Agent 写入行程，或者直接点击这里输入与微调…",
      }),
    ],
    content: markdownToTiptapHtml(initialDraft?.content_md ?? day.content_md ?? ""),
    onUpdate: ({ editor: ed }) => {
      if (isHydratingRef.current) return;
      const md = tiptapJsonToMarkdown(ed.getJSON());
      scheduleAutoSave({ content_md: md });
    },
    onSelectionUpdate: ({ editor: ed }) => {
      const { empty, from, to } = ed.state.selection;
      if (empty || to - from < 1 || !canvasWrapRef.current) {
        setBubblePos(null);
        return;
      }
      try {
        const start = ed.view.coordsAtPos(from);
        const end = ed.view.coordsAtPos(to);
        const box = canvasWrapRef.current.getBoundingClientRect();
        const midX = (start.left + end.right) / 2 - box.left;
        const topY = start.top - box.top - 44;
        setBubblePos({
          top: Math.max(4, topY),
          left: Math.min(Math.max(100, midX), Math.max(120, box.width - 110)),
        });
      } catch {
        setBubblePos(null);
      }
    },
  });

  useEffect(() => {
    const isDaySwitched = lastDayIdRef.current !== day.id;
    if (isDaySwitched) {
      flushBufferedNow();
    }
    if (day.updated_at) {
      dayUpdatedAtRef.current = day.updated_at;
    }

    const draft = getPendingDayEdit(tripId, day.id);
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

    if (!editor) return;

    const incomingMd = effectiveMd.trim();
    const changedExternally = !editor.isFocused && incomingMd !== lastSavedMdRef.current.trim();

    if (isDaySwitched || changedExternally) {
      isHydratingRef.current = true;
      editor.commands.setContent(markdownToTiptapHtml(effectiveMd));
      isHydratingRef.current = false;
      lastDayIdRef.current = day.id;
      lastSavedMdRef.current = effectiveMd;
      setBubblePos(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tripId, day.id, day.title, day.content_md, day.updated_at, editor]);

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
      await api.toggleDayComplete(tripId, day.id);
      await onRefresh();
    } catch (err) {
      setSaveError(
        isOffline || (typeof navigator !== "undefined" && navigator.onLine === false)
          ? "离线状态暂不支持切换整天完成状态，请联网后再试"
          : `状态更新失败：${(err as Error).message}`
      );
      setSaveState("error");
    }
  };

  return (
    <div
      ref={canvasWrapRef}
      className="relative rounded-2xl border border-[#E8DFD1] bg-white px-5 py-6 sm:px-9 sm:py-8 shadow-[0_1px_3px_rgba(44,38,33,0.04)]"
    >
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
            <span className="text-[11px] text-[#A89B8D]">自动保存中…</span>
          )}
          {saveState === "saved" && (
            <span className="text-[11px] text-[#2F6F5E]">已自动保存</span>
          )}
          {saveState === "queued" && (
            <span className="inline-flex items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-800">
              <CloudOff className="h-3 w-3" />
              已暂存本地 · 联网自动同步
            </span>
          )}
          {saveState === "error" && (
            <span className="inline-flex items-center gap-1.5 rounded-full border border-[#E7C2B0] bg-[#FDF0E9] px-2.5 py-0.5 text-[10px] font-semibold text-[#9A4720]">
              <AlertCircle className="h-3 w-3 shrink-0" />
              <span>{saveError || "保存失败（已暂存本地）"}</span>
              <button
                type="button"
                onClick={handleRetrySave}
                className="inline-flex items-center gap-0.5 underline hover:text-[#6B2D10] cursor-pointer"
              >
                <RefreshCw className="h-2.5 w-2.5" />
                重试
              </button>
            </span>
          )}
        </div>

        <div className="flex items-center gap-2">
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
                恢复进行中
              </>
            ) : (
              <>
                <CheckCircle2 className="h-3.5 w-3.5" />
                标记已完成
              </>
            )}
          </button>

          {canDelete && (
            <button
              onClick={() => onDeleteDay(day)}
              className="inline-flex items-center justify-center rounded-xl border border-[#E8DFD1] bg-white p-1.5 text-[#B0A496] hover:border-[#E7C2B0] hover:bg-[#FDF0E9] hover:text-[#C96A3B] transition cursor-pointer"
              title="删除这一天"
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
              ? "⚠️ 检测到版本冲突：你离线期间电脑端或 Agent 也修改了这一天"
              : "⚠️ 离线草稿未能同步到服务端（已停止自动重试）"}
          </div>
          {draftIssue.lastError && <div className="text-[11px] opacity-90">{draftIssue.lastError}</div>}
          {draftIssue.syncStatus === "conflict" && draftIssue.serverConflict && (
            <div className="rounded-lg border border-[#E8DFD1] bg-white/80 p-2.5 text-[11px] text-[#5C4D40]">
              <div className="font-semibold text-[#2C2621]">
                服务端最新版标题：{draftIssue.serverConflict.title}
              </div>
              <div className="mt-1 line-clamp-3 whitespace-pre-wrap opacity-85">
                {draftIssue.serverConflict.content_md || "（无正文）"}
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
              {draftIssue.syncStatus === "conflict" ? "保留本机修改（覆盖服务端）" : "重试保存"}
            </button>
            <button
              type="button"
              disabled={resolvingIssue}
              onClick={handleDiscardLocalDraft}
              className="rounded-lg border border-[#DFD3C3] bg-white px-3 py-1.5 text-[11px] font-semibold text-[#5C4D40] hover:bg-[#F3ECE1] disabled:opacity-50 cursor-pointer"
            >
              {draftIssue.syncStatus === "conflict" ? "放弃本地草稿（使用服务端最新版）" : "放弃此条草稿"}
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
        placeholder="输入当天行程标题…"
        className="mt-5 mb-4 w-full resize-none overflow-hidden bg-transparent text-xl sm:text-2xl font-bold leading-snug tracking-tight text-[#2C2621] placeholder:text-[#C7B9A8] focus:outline-none"
      />

      {/* Warm Espresso Floating Selection Toolbar */}
      {editor && bubblePos && (
        <div
          style={{ top: bubblePos.top, left: bubblePos.left, transform: "translateX(-50%)" }}
          onMouseDown={(e) => e.preventDefault()}
          className="absolute z-20 flex items-center gap-0.5 rounded-xl bg-[#3A312A] px-1.5 py-1 text-[#FBF8F3] shadow-xl"
        >
          <button
            type="button"
            onClick={() => editor.chain().focus().toggleBold().run()}
            className={`rounded-lg p-1.5 hover:bg-white/15 cursor-pointer ${
              editor.isActive("bold") ? "bg-white/20 text-[#F5C79E]" : ""
            }`}
            title="加粗"
          >
            <Bold className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => editor.chain().focus().toggleCode().run()}
            className={`rounded-lg p-1.5 hover:bg-white/15 cursor-pointer ${
              editor.isActive("code") ? "bg-white/20 text-[#F5C79E]" : ""
            }`}
            title="行内标注"
          >
            <Code className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => editor.chain().focus().toggleStrike().run()}
            className={`rounded-lg p-1.5 hover:bg-white/15 cursor-pointer ${
              editor.isActive("strike") ? "bg-white/20 text-[#F5C79E]" : ""
            }`}
            title="删除线"
          >
            <Strikethrough className="h-3.5 w-3.5" />
          </button>
          <span className="mx-0.5 h-4 w-px bg-white/20" />
          <button
            type="button"
            onClick={() => editor.chain().focus().toggleHeading({ level: 2 }).run()}
            className={`rounded-lg p-1.5 hover:bg-white/15 cursor-pointer ${
              editor.isActive("heading", { level: 2 }) ? "bg-white/20 text-[#F5C79E]" : ""
            }`}
            title="小节标题"
          >
            <Heading2 className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => editor.chain().focus().toggleTaskList().run()}
            className={`rounded-lg p-1.5 hover:bg-white/15 cursor-pointer ${
              editor.isActive("taskList") ? "bg-white/20 text-[#A7DFCA]" : ""
            }`}
            title="复选框待办"
          >
            <CheckSquare className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => editor.chain().focus().toggleBulletList().run()}
            className={`rounded-lg p-1.5 hover:bg-white/15 cursor-pointer ${
              editor.isActive("bulletList") ? "bg-white/20 text-[#F5C79E]" : ""
            }`}
            title="无序列表"
          >
            <List className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* Warm White-Canvas WYSIWYG Document */}
      <div className="notion-canvas">
        <EditorContent editor={editor} />
      </div>
    </div>
  );
}
