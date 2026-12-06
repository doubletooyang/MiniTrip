import MarkdownIt from "markdown-it";
import taskLists from "markdown-it-task-lists";
import type { JSONContent } from "@tiptap/core";

const mdParser = new MarkdownIt({
  html: true,
  linkify: true,
  breaks: false,
}).use(taskLists, { enabled: true });

/**
 * Normalizes and self-heals Markdown before parsing into Tiptap HTML:
 * 1) Heals any legacy corrupted lines ending in `\*\*` or stray `**` from older editors.
 * 2) Protects fenced code blocks and inline `code` spans untouched.
 * 3) Safely converts `**...**` (including CJK quotes/brackets and accidental inner spaces)
 *    into `<strong>...</strong>` so CommonMark flanking rules NEVER leave literal `**`.
 */
export function preprocessMarkdown(raw: string): string {
  if (!raw) return "";
  let text = raw.replace(/\r\n/g, "\n");

  // Heal legacy corrupted task/bullet lines ending in `\*\*` with missing opening `**`
  text = text.replace(
    /^(\s*[-*]\s+(?:\[[ xX]\]\s+)?)([^\n]+?)\\\*\\\*(\s*)$/gm,
    (_m, prefix: string, body: string, tail: string) => {
      const cleanBody = body.replace(/^\\\*\\\*/, "").trim();
      return cleanBody ? `${prefix}**${cleanBody}**${tail}` : `${prefix}${tail}`;
    }
  );

  // Protect code blocks and inline code spans before inline emphasis normalization
  const placeholders: string[] = [];
  const hold = (segment: string) => {
    const idx = placeholders.push(segment) - 1;
    return `\uE000CODE${idx}\uE001`;
  };
  text = text.replace(/```[\s\S]*?```/g, hold);
  text = text.replace(/`[^`\n]+`/g, hold);

  // Convert **...** reliably to <strong>...</strong> regardless of CJK punctuation adjacency
  text = text.replace(/\*\*((?:(?!\*\*)[^\n])+?)\*\*/g, (_m, inner: string) => {
    const lead = inner.match(/^\s*/)?.[0] ?? "";
    const trail = inner.match(/\s*$/)?.[0] ?? "";
    const core = inner.trim();
    if (!core) return inner;
    return `${lead}<strong>${core}</strong>${trail}`;
  });

  // Convert ~~...~~ reliably to <s>...</s> regardless of CJK punctuation adjacency
  text = text.replace(/~~((?:(?!~~)[^\n])+?)~~/g, (_m, inner: string) => {
    const lead = inner.match(/^\s*/)?.[0] ?? "";
    const trail = inner.match(/\s*$/)?.[0] ?? "";
    const core = inner.trim();
    if (!core) return inner;
    return `${lead}<s>${core}</s>${trail}`;
  });

  // Restore protected code blocks & inline code
  text = text.replace(/\uE000CODE(\d+)\uE001/g, (_m, idx) => placeholders[Number(idx)] ?? "");
  return text;
}

/**
 * Converts Markdown into clean Tiptap-compatible HTML, faithfully upgrading
 * GitHub task lists (including nested sub-lists) into Tiptap's `taskList` / `taskItem` DOM.
 */
export function markdownToTiptapHtml(markdown: string): string {
  const prepared = preprocessMarkdown(markdown || "");
  const html = mdParser.render(prepared);

  if (typeof window === "undefined" || typeof DOMParser === "undefined") {
    return html;
  }

  const doc = new DOMParser().parseFromString(html, "text/html");

  doc.querySelectorAll("ul.contains-task-list").forEach((ul) => {
    ul.setAttribute("data-type", "taskList");
    ul.removeAttribute("class");
  });

  doc.querySelectorAll("li.task-list-item").forEach((li) => {
    const checkbox = li.querySelector('input[type="checkbox"]') as HTMLInputElement | null;
    const isChecked = Boolean(checkbox?.checked);
    li.setAttribute("data-type", "taskItem");
    li.setAttribute("data-checked", isChecked ? "true" : "false");
    li.removeAttribute("class");
    checkbox?.remove();

    const firstChild = li.firstChild;
    if (firstChild && firstChild.nodeType === Node.TEXT_NODE) {
      firstChild.textContent = (firstChild.textContent || "").replace(/^\s+/, "");
      if (!firstChild.textContent) {
        firstChild.remove();
      }
    } else if (
      firstChild &&
      firstChild.nodeName === "P" &&
      firstChild.firstChild?.nodeType === Node.TEXT_NODE
    ) {
      firstChild.firstChild.textContent = (firstChild.firstChild.textContent || "").replace(
        /^\s+/,
        ""
      );
    }

    const hasLeadingBlock =
      li.firstElementChild &&
      ["P", "UL", "OL", "BLOCKQUOTE", "PRE", "H1", "H2", "H3"].includes(
        li.firstElementChild.tagName
      ) &&
      li.firstChild === li.firstElementChild;

    if (!hasLeadingBlock) {
      const p = doc.createElement("p");
      while (
        li.firstChild &&
        !(
          li.firstChild.nodeType === Node.ELEMENT_NODE &&
          ["UL", "OL", "BLOCKQUOTE", "PRE"].includes((li.firstChild as Element).tagName)
        )
      ) {
        p.appendChild(li.firstChild);
      }
      if (p.firstChild?.nodeType === Node.TEXT_NODE) {
        p.firstChild.textContent = (p.firstChild.textContent || "").replace(/^\s+/, "");
      }
      li.insertBefore(p, li.firstChild);
    }
  });

  return doc.body.innerHTML;
}

function wrapDelimiter(text: string, delim: string): string {
  if (!text) return "";
  const lead = text.match(/^\s*/)?.[0] ?? "";
  const trail = text.match(/\s*$/)?.[0] ?? "";
  const core = text.trim();
  if (!core) return text;
  return `${lead}${delim}${core}${delim}${trail}`;
}

function markSignature(node: JSONContent): string {
  const marks = node.marks || [];
  return marks
    .map((m) => `${m.type}:${m.attrs?.href || ""}`)
    .sort()
    .join("|");
}

function serializeInline(nodes?: JSONContent[]): string {
  if (!nodes || nodes.length === 0) return "";

  // Merge adjacent text nodes carrying identical marks so we never emit `**foo****bar**`
  const merged: JSONContent[] = [];
  for (const node of nodes) {
    const prev = merged[merged.length - 1];
    if (
      prev &&
      prev.type === "text" &&
      node.type === "text" &&
      markSignature(prev) === markSignature(node)
    ) {
      merged[merged.length - 1] = {
        ...prev,
        text: `${prev.text || ""}${node.text || ""}`,
      };
    } else {
      merged.push(node);
    }
  }

  let out = "";
  for (const node of merged) {
    if (node.type === "hardBreak") {
      out += "  \n";
      continue;
    }
    if (node.type !== "text") continue;

    let text = node.text || "";
    const marks = node.marks || [];
    const hasCode = marks.some((m) => m.type === "code");

    // Apply code innermost, then emphasis / strike / link outside so combinations round-trip cleanly
    if (hasCode) {
      const ticks = text.includes("`") ? "``" : "`";
      text = `${ticks}${text}${ticks}`;
    }
    for (const mark of marks) {
      if (mark.type === "bold") {
        text = wrapDelimiter(text, "**");
      } else if (mark.type === "italic") {
        text = wrapDelimiter(text, "*");
      } else if (mark.type === "strike") {
        text = wrapDelimiter(text, "~~");
      } else if (mark.type === "link" && mark.attrs?.href) {
        text = `[${text}](${mark.attrs.href})`;
      }
    }
    out += text;
  }
  return out;
}

function indentLines(block: string, spaces: number): string {
  const pad = " ".repeat(spaces);
  return block
    .split("\n")
    .map((line) => (line.trim() ? pad + line : line))
    .join("\n");
}

function serializeListItem(item: JSONContent, prefix: string): string {
  const children = item.content || [];
  if (children.length === 0) return prefix.trimEnd();

  const lines: string[] = [];
  children.forEach((child, idx) => {
    if (idx === 0 && child.type === "paragraph") {
      lines.push(`${prefix}${serializeInline(child.content)}`);
    } else if (
      child.type === "bulletList" ||
      child.type === "orderedList" ||
      child.type === "taskList"
    ) {
      const nested = serializeBlock(child);
      if (nested) {
        lines.push(indentLines(nested, 2));
      }
    } else {
      const rendered = serializeBlock(child);
      if (rendered) {
        lines.push(idx === 0 ? `${prefix}${rendered}` : indentLines(rendered, 2));
      }
    }
  });
  return lines.join("\n");
}

function serializeBlock(node: JSONContent): string {
  switch (node.type) {
    case "heading": {
      const level = Math.min(Math.max(Number(node.attrs?.level || 2), 1), 6);
      return `${"#".repeat(level)} ${serializeInline(node.content)}`;
    }
    case "paragraph":
      return serializeInline(node.content);
    case "horizontalRule":
      return "---";
    case "blockquote": {
      const inner = (node.content || []).map(serializeBlock).filter(Boolean).join("\n\n");
      return inner
        .split("\n")
        .map((line) => `> ${line}`)
        .join("\n");
    }
    case "codeBlock": {
      const lang = String(node.attrs?.language || "");
      const code = (node.content || []).map((c) => c.text || "").join("");
      return `\`\`\`${lang}\n${code}\n\`\`\``;
    }
    case "bulletList":
      return (node.content || []).map((item) => serializeListItem(item, "- ")).join("\n");
    case "orderedList": {
      const start = Number(node.attrs?.start || 1);
      return (node.content || [])
        .map((item, idx) => serializeListItem(item, `${start + idx}. `))
        .join("\n");
    }
    case "taskList":
      return (node.content || [])
        .map((item) => {
          const mark = item.attrs?.checked ? "- [x] " : "- [ ] ";
          return serializeListItem(item, mark);
        })
        .join("\n");
    default:
      return (node.content || []).map(serializeBlock).filter(Boolean).join("\n\n");
  }
}

/**
 * Serializes a Tiptap ProseMirror JSON document back into standard Markdown
 * with guaranteed zero delimiter corruption (`**` never turns into `\*\*`).
 */
export function tiptapJsonToMarkdown(doc: JSONContent): string {
  const blocks = (doc.content || [])
    .map(serializeBlock)
    .filter((b, idx, arr) => b.length > 0 || (idx > 0 && idx < arr.length - 1));
  return blocks.join("\n\n").replace(/\n{3,}/g, "\n\n").trim() + "\n";
}
