import { Editor } from "@tiptap/core";
import StarterKit from "@tiptap/starter-kit";
import TaskList from "@tiptap/extension-task-list";
import TaskItem from "@tiptap/extension-task-item";
import Placeholder from "@tiptap/extension-placeholder";
import { markdownToTiptapHtml, tiptapJsonToMarkdown } from "./markdownBridge";

const CHECK_SVG = `<svg viewBox="0 0 14 14" fill="none" xmlns="http://www.w3.org/2000/svg" class="task-check-icon"><path d="M2.75 7.3L5.6 10.15L11.25 4.25" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

const BUBBLE_ICONS = {
  bold: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6 4h8a4 4 0 0 1 4 4 4 4 0 0 1-4 4H6z"/><path d="M6 12h9a4 4 0 0 1 4 4 4 4 0 0 1-4 4H6z"/></svg>`,
  code: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>`,
  strike: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 4H9a3 3 0 0 0-2.83 4"/><path d="M14 12a4 4 0 0 1 0 8H6"/><line x1="4" y1="12" x2="20" y2="12"/></svg>`,
  heading: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 12h8"/><path d="M4 18V6"/><path d="M12 18V6"/><path d="M21 18h-4c0-4 4-3 4-6 0-1.5-2-2.5-4-1"/></svg>`,
  task: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 11 12 14 22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/></svg>`,
  list: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>`,
  plus: `<svg class="mt-svg sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`,
};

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
        if (!editor.isEditable) return;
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
        tr.setMeta("mt-checkbox-toggle", true);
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

export interface DayEditorMountOpts {
  container: HTMLElement;
  dayId: number;
  markdown: string;
  editable: boolean;
  isZh: boolean;
  onChangeMarkdown: (nextMd: string, immediate: boolean) => void;
  onOpenLink?: (url: string) => void;
}

class VanillaDayEditorController {
  private editor: Editor | null = null;
  private dayId: number | null = null;
  private lastMd = "";
  private isHydrating = false;
  private wrapEl: HTMLDivElement | null = null;
  private bubbleEl: HTMLDivElement | null = null;

  public isFocused(): boolean {
    return Boolean(this.editor?.isFocused);
  }

  public getMountedDayId(): number | null {
    return this.dayId;
  }

  public destroy(): void {
    if (this.editor) {
      this.editor.destroy();
      this.editor = null;
    }
    this.dayId = null;
    this.lastMd = "";
    this.wrapEl = null;
    this.bubbleEl = null;
  }

  public mountOrSync(opts: DayEditorMountOpts): void {
    const { container, dayId, markdown, editable, isZh, onChangeMarkdown, onOpenLink } = opts;
    const t = (en: string, zh: string) => (isZh ? zh : en);

    // If the existing editor is already mounted inside THIS container for THIS day, sync gently without destroying focus!
    if (this.editor && this.dayId === dayId && this.wrapEl && container.contains(this.wrapEl)) {
      if (this.editor.isEditable !== editable) {
        this.editor.setEditable(editable);
      }
      if (!this.editor.isFocused && (markdown || "").trim() !== this.lastMd.trim()) {
        this.isHydrating = true;
        this.editor.commands.setContent(markdownToTiptapHtml(markdown || ""));
        this.isHydrating = false;
        this.lastMd = markdown || "";
      }
      return;
    }

    this.destroy();
    container.innerHTML = "";

    const wrap = document.createElement("div");
    wrap.className = "mt-editor-wrap";
    this.wrapEl = wrap;

    const bubble = document.createElement("div");
    bubble.className = "mt-bubble-toolbar";
    bubble.style.display = "none";
    bubble.addEventListener("mousedown", (e) => e.preventDefault());
    this.bubbleEl = bubble;

    const makeBubbleBtn = (iconHtml: string, title: string, key: string, onClick: () => void) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "mt-bubble-btn";
      btn.dataset.fmt = key;
      btn.title = title;
      btn.innerHTML = iconHtml;
      btn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        onClick();
        updateBubble();
      });
      return btn;
    };

    const canvas = document.createElement("div");
    canvas.className = "notion-canvas";

    const editorHost = document.createElement("div");
    canvas.appendChild(editorHost);

    // Clicking links inside the editor (with Ctrl/Cmd or plain click on <a>) opens via MCP host
    editorHost.addEventListener("click", (ev) => {
      const a = (ev.target as HTMLElement | null)?.closest<HTMLAnchorElement>("a[href]");
      if (a && a.href && onOpenLink && (ev.metaKey || ev.ctrlKey || !editable)) {
        ev.preventDefault();
        onOpenLink(a.href);
      }
    });

    wrap.appendChild(bubble);
    wrap.appendChild(canvas);
    container.appendChild(wrap);

    const editor = new Editor({
      element: editorHost,
      editable,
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
            "在这里输入当天安排，或在对话中直接补充…",
          ),
        }),
      ],
      content: markdownToTiptapHtml(markdown || ""),
      onUpdate: ({ editor: ed, transaction }) => {
        if (this.isHydrating) return;
        const md = tiptapJsonToMarkdown(ed.getJSON());
        this.lastMd = md;
        const isCheckboxToggle = Boolean(transaction.getMeta("mt-checkbox-toggle"));
        onChangeMarkdown(md, isCheckboxToggle);
      },
      onSelectionUpdate: () => {
        updateBubble();
      },
      onBlur: () => {
        if (this.bubbleEl) this.bubbleEl.style.display = "none";
      },
    });

    const updateBubble = () => {
      if (!this.bubbleEl || !this.wrapEl || !editor.isEditable) return;
      const { empty, from, to } = editor.state.selection;
      if (empty || to - from < 1) {
        this.bubbleEl.style.display = "none";
        return;
      }
      try {
        const start = editor.view.coordsAtPos(from);
        const end = editor.view.coordsAtPos(to);
        const box = this.wrapEl.getBoundingClientRect();
        const midX = (start.left + end.right) / 2 - box.left;
        const topY = start.top - box.top - 42;
        this.bubbleEl.style.top = `${Math.max(2, topY)}px`;
        this.bubbleEl.style.left = `${Math.min(Math.max(104, midX), Math.max(120, box.width - 104))}px`;
        this.bubbleEl.style.display = "flex";

        const activeMap: Record<string, boolean> = {
          bold: editor.isActive("bold"),
          code: editor.isActive("code"),
          strike: editor.isActive("strike"),
          heading: editor.isActive("heading", { level: 2 }),
          task: editor.isActive("taskList"),
          list: editor.isActive("bulletList"),
        };
        this.bubbleEl.querySelectorAll<HTMLButtonElement>(".mt-bubble-btn").forEach((b) => {
          const k = b.dataset.fmt || "";
          b.classList.toggle("active", Boolean(activeMap[k]));
        });
      } catch {
        this.bubbleEl.style.display = "none";
      }
    };

    bubble.appendChild(makeBubbleBtn(BUBBLE_ICONS.bold, t("Bold", "加粗"), "bold", () => editor.chain().focus().toggleBold().run()));
    bubble.appendChild(makeBubbleBtn(BUBBLE_ICONS.code, t("Inline highlight", "行内标注"), "code", () => editor.chain().focus().toggleCode().run()));
    bubble.appendChild(makeBubbleBtn(BUBBLE_ICONS.strike, t("Strikethrough", "删除线"), "strike", () => editor.chain().focus().toggleStrike().run()));
    const sep = document.createElement("span");
    sep.className = "mt-bubble-sep";
    bubble.appendChild(sep);
    bubble.appendChild(makeBubbleBtn(BUBBLE_ICONS.heading, t("Heading", "小节标题"), "heading", () => editor.chain().focus().toggleHeading({ level: 2 }).run()));
    bubble.appendChild(makeBubbleBtn(BUBBLE_ICONS.task, t("Checklist", "复选框待办"), "task", () => editor.chain().focus().toggleTaskList().run()));
    bubble.appendChild(makeBubbleBtn(BUBBLE_ICONS.list, t("Bullet list", "无序列表"), "list", () => editor.chain().focus().toggleBulletList().run()));

    if (editable) {
      const addBtn = document.createElement("button");
      addBtn.type = "button";
      addBtn.className = "mt-add-item-btn";
      addBtn.innerHTML = `${BUBBLE_ICONS.plus} <span>${t("Add item", "添加一项")}</span>`;
      addBtn.addEventListener("click", () => {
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
      });
      wrap.appendChild(addBtn);
    }

    this.editor = editor;
    this.dayId = dayId;
    this.lastMd = markdown || "";
  }
}

export const dayEditorController = new VanillaDayEditorController();
