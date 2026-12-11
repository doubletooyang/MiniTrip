"use client";

import React, { useEffect, useRef, useState } from "react";
import { useEditor, EditorContent } from "@tiptap/react";
import StarterKit from "@tiptap/starter-kit";
import TaskList from "@tiptap/extension-task-list";
import TaskItem from "@tiptap/extension-task-item";
import Placeholder from "@tiptap/extension-placeholder";
import { Bold, Code, Strikethrough, Heading2, CheckSquare, List, Plus } from "lucide-react";
import { markdownToTiptapHtml, tiptapJsonToMarkdown } from "@/lib/markdownBridge";
import { tr, useAppLang } from "@/lib/i18n";

const CHECK_SVG = `<svg viewBox="0 0 14 14" fill="none" xmlns="http://www.w3.org/2000/svg" class="task-check-icon"><path d="M2.75 7.3L5.6 10.15L11.25 4.25" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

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
  dayId: number;
  markdown: string;
  onChangeMarkdown: (md: string) => void;
}

export default function TiptapDayEditor({ dayId, markdown, onChangeMarkdown }: Props) {
  const lang = useAppLang();
  const t = (en: string, zh: string) => tr(lang, en, zh);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const isHydratingRef = useRef(false);
  const lastDayIdRef = useRef<number>(dayId);
  const lastMdRef = useRef<string>(markdown);
  const [bubblePos, setBubblePos] = useState<{ top: number; left: number } | null>(null);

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
        placeholder: t(
          "Write your day plan here, or ask in chat to fill it in…",
          "在这里输入当天安排，或在对话中直接补充…"
        ),
      }),
    ],
    content: markdownToTiptapHtml(markdown),
    onUpdate: ({ editor: ed }) => {
      if (isHydratingRef.current) return;
      const md = tiptapJsonToMarkdown(ed.getJSON());
      lastMdRef.current = md;
      onChangeMarkdown(md);
    },
    onSelectionUpdate: ({ editor: ed }) => {
      const { empty, from, to } = ed.state.selection;
      if (empty || to - from < 1 || !wrapRef.current) {
        setBubblePos(null);
        return;
      }
      try {
        const start = ed.view.coordsAtPos(from);
        const end = ed.view.coordsAtPos(to);
        const box = wrapRef.current.getBoundingClientRect();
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
    if (!editor) return;
    const daySwitched = lastDayIdRef.current !== dayId;
    const changedExternally = !editor.isFocused && markdown.trim() !== lastMdRef.current.trim();
    if (daySwitched || changedExternally) {
      isHydratingRef.current = true;
      editor.commands.setContent(markdownToTiptapHtml(markdown));
      isHydratingRef.current = false;
      lastDayIdRef.current = dayId;
      lastMdRef.current = markdown;
      setBubblePos(null);
    }
  }, [dayId, markdown, editor]);

  return (
    <div ref={wrapRef} className="relative">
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
            title={t("Bold", "加粗")}
          >
            <Bold className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => editor.chain().focus().toggleCode().run()}
            className={`rounded-lg p-1.5 hover:bg-white/15 cursor-pointer ${
              editor.isActive("code") ? "bg-white/20 text-[#F5C79E]" : ""
            }`}
            title={t("Inline code", "行内标注")}
          >
            <Code className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => editor.chain().focus().toggleStrike().run()}
            className={`rounded-lg p-1.5 hover:bg-white/15 cursor-pointer ${
              editor.isActive("strike") ? "bg-white/20 text-[#F5C79E]" : ""
            }`}
            title={t("Strikethrough", "删除线")}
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
            title={t("Heading", "小节标题")}
          >
            <Heading2 className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => editor.chain().focus().toggleTaskList().run()}
            className={`rounded-lg p-1.5 hover:bg-white/15 cursor-pointer ${
              editor.isActive("taskList") ? "bg-white/20 text-[#A7DFCA]" : ""
            }`}
            title={t("Checklist", "复选框待办")}
          >
            <CheckSquare className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => editor.chain().focus().toggleBulletList().run()}
            className={`rounded-lg p-1.5 hover:bg-white/15 cursor-pointer ${
              editor.isActive("bulletList") ? "bg-white/20 text-[#F5C79E]" : ""
            }`}
            title={t("Bullet list", "无序列表")}
          >
            <List className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      <div className="notion-canvas">
        <EditorContent editor={editor} />
      </div>

      {editor && (
        <button
          type="button"
          onClick={() => {
            const doc = editor.state.doc;
            const lastChild = doc.lastChild;
            if (doc.childCount === 1 && lastChild?.type.name === "paragraph" && doc.textContent.trim() === "") {
              editor.chain().focus().toggleTaskList().run();
              return;
            }
            if (lastChild && lastChild.type.name === "taskList") {
              const insertPos = doc.content.size - 1;
              editor
                .chain()
                .insertContentAt(insertPos, {
                  type: "taskItem",
                  attrs: { checked: false },
                  content: [{ type: "paragraph" }],
                })
                .setTextSelection(insertPos + 2)
                .focus()
                .run();
              return;
            }
            const insertPos = doc.content.size;
            editor
              .chain()
              .insertContentAt(insertPos, {
                type: "taskList",
                content: [
                  {
                    type: "taskItem",
                    attrs: { checked: false },
                    content: [{ type: "paragraph" }],
                  },
                ],
              })
              .setTextSelection(insertPos + 3)
              .focus()
              .run();
          }}
          className="mt-3 inline-flex items-center gap-1.5 rounded-xl border border-dashed border-[#DFD4C5] px-3 py-1.5 text-xs font-semibold text-[#786D62] hover:border-[#C96A3B] hover:text-[#C96A3B] hover:bg-[#FDFBF7] transition cursor-pointer"
        >
          <Plus className="h-3.5 w-3.5" />
          {t("Add item", "添加一项")}
        </button>
      )}
    </div>
  );
}
