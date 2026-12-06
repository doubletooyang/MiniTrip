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
} from "lucide-react";
import { api, TripDay } from "@/lib/api";
import { markdownToTiptapHtml, tiptapJsonToMarkdown } from "@/lib/markdownBridge";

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
  onRefresh: () => Promise<void>;
  onDeleteDay: (day: TripDay) => Promise<void>;
}

interface FloatingPos {
  top: number;
  left: number;
}

export default function ItineraryView({
  tripId,
  day,
  canDelete,
  onRefresh,
  onDeleteDay,
}: Props) {
  const [title, setTitle] = useState(day.title);
  const [saveState, setSaveState] = useState<"idle" | "saving" | "saved">("idle");
  const [bubblePos, setBubblePos] = useState<FloatingPos | null>(null);

  const canvasWrapRef = useRef<HTMLDivElement | null>(null);
  const titleAreaRef = useRef<HTMLTextAreaElement | null>(null);
  const saveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastDayIdRef = useRef<number>(day.id);
  const lastSavedMdRef = useRef<string>(day.content_md || "");
  const isHydratingRef = useRef<boolean>(false);

  const scheduleAutoSave = (nextPatch: { title?: string; content_md?: string }) => {
    if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
    setSaveState("saving");
    saveTimerRef.current = setTimeout(async () => {
      try {
        if (nextPatch.content_md !== undefined) {
          lastSavedMdRef.current = nextPatch.content_md;
        }
        await api.updateDay(tripId, day.id, nextPatch);
        setSaveState("saved");
        setTimeout(() => setSaveState((s) => (s === "saved" ? "idle" : s)), 1400);
      } catch {
        setSaveState("idle");
      }
    }, 500);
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
    content: markdownToTiptapHtml(day.content_md || ""),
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
    setTitle(day.title);
    if (!editor) return;

    const incomingMd = (day.content_md || "").trim();
    const isDaySwitched = lastDayIdRef.current !== day.id;
    const changedExternally = !editor.isFocused && incomingMd !== lastSavedMdRef.current.trim();

    if (isDaySwitched || changedExternally) {
      isHydratingRef.current = true;
      editor.commands.setContent(markdownToTiptapHtml(day.content_md || ""));
      isHydratingRef.current = false;
      lastDayIdRef.current = day.id;
      lastSavedMdRef.current = day.content_md || "";
      setBubblePos(null);
    }
  }, [day.id, day.title, day.content_md, editor]);

  useEffect(() => {
    if (titleAreaRef.current) {
      titleAreaRef.current.style.height = "auto";
      titleAreaRef.current.style.height = `${titleAreaRef.current.scrollHeight}px`;
    }
  }, [title, day.id]);

  useEffect(() => {
    return () => {
      if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
    };
  }, []);

  const handleToggleComplete = async () => {
    await api.toggleDayComplete(tripId, day.id);
    await onRefresh();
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
