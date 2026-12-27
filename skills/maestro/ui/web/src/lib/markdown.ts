import type { GitHubUrl } from "../types/branded.ts";
import { prUrl } from "./urls.ts";

export interface FenceBlock {
  readonly code: string;
  readonly end: number;
}

export type RichNode =
  | { readonly kind: "text"; readonly value: string }
  | { readonly kind: "code"; readonly value: string }
  | { readonly kind: "bold"; readonly value: string };

export type ChatBlockNode =
  | { readonly kind: "rich"; readonly nodes: RichNode[] }
  | { readonly kind: "code"; readonly code: string }
  | { readonly kind: "heading"; readonly level: HeadingLevel; readonly nodes: RichNode[] }
  | { readonly kind: "table"; readonly headers: RichNode[][]; readonly rows: RichNode[][][] };

export type InlineNode =
  | { readonly kind: "text"; readonly value: string }
  | { readonly kind: "code"; readonly value: string }
  | { readonly kind: "bold"; readonly value: string }
  | { readonly kind: "em"; readonly value: string }
  | { readonly kind: "link"; readonly label: string; readonly href: GitHubUrl }
  | { readonly kind: "muted_link"; readonly label: string; readonly rawUrl: string };

export type HeadingLevel = 1 | 2 | 3 | 4 | 5 | 6;

/** `checked` (task-list marks, null for a plain item) and `nested` (lists and code under each item) appear only when used. */
export interface ListBlock {
  readonly kind: "list";
  readonly ordered: boolean;
  readonly items: InlineNode[][];
  readonly checked?: (boolean | null)[];
  readonly nested?: MarkdownBlock[][];
}

export type MarkdownBlock =
  | { readonly kind: "code"; readonly code: string }
  | { readonly kind: "heading"; readonly level: HeadingLevel; readonly children: InlineNode[] }
  | { readonly kind: "hr" }
  | { readonly kind: "table"; readonly headers: InlineNode[][]; readonly rows: InlineNode[][][] }
  | ListBlock
  | { readonly kind: "blockquote"; readonly children: InlineNode[] }
  | { readonly kind: "paragraph"; readonly children: InlineNode[] };

const RICH_SPLIT = /(`[^`\n]+`|\*\*[^*\n]+\*\*)/;
// Bounded link pattern so a long run of "[" with no "]" costs linear time, not quadratic rescanning.
const MD_INLINE = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\s][^*\n]*\*|!?\[[^\]\n]{1,300}\]\([^()\s]{1,2000}\))/;
const COMMENT_STOP = /[`<\\]/g;
const FENCE_OPEN = /^( {0,3})(`{3,}(?=[^`]*$)|~{3,})/;
/** Inside a list, a fence may sit as deep as its item's content. */
const LIST_FENCE_INDENT = 40;
const LIST_ITEM = /^( *)([-*+]|\d{1,9}[.)])\s+([\s\S]*)$/;
const MD_LINK = /^(!?)\[([^\]\n]{1,300})\]\(([^()\s]{1,2000})\)$/;

/**
 * Detect a fenced code block opening at `lines[i]`, returning its code (without fence lines or language tag,
 * with opening-fence indent stripped from each code line) and the index of its closing fence (or `lines.length`
 * when unclosed), or `null`.
 */
export function fenceAt(lines: readonly string[], i: number, maxIndent = 3): FenceBlock | null {
  const opening = lines[i];
  if (opening === undefined) return null;
  const fence = (maxIndent === 3 ? FENCE_OPEN : new RegExp("^( {0," + maxIndent + "})(`{3,}(?=[^`]*$)|~{3,})")).exec(opening);
  if (!fence) return null;
  const spaces = fence[1] ?? "";
  const marker = fence[2] ?? "";
  const indent = new RegExp("^ {0," + spaces.length + "}");
  const code: string[] = [];
  let j = i + 1;
  for (; j < lines.length; j++) {
    const line = lines[j];
    if (line === undefined || line.trim().startsWith(marker)) break;
    code.push(line.replace(indent, ""));
  }
  return { code: code.join("\n"), end: j };
}

/**
 * Strip optional closing `#`s from a heading (`## Title ##`) when preceded by whitespace or start of string.
 * Trimmed manually from the end to avoid quadratic regex backtracking on long runs of spaces.
 */
export function headingText(text: string): string {
  let end = text.trimEnd();
  let hashes = end.length;
  while (hashes > 0 && end[hashes - 1] === "#") hashes--;
  if (hashes < end.length && (hashes === 0 || /\s/.test(end[hashes - 1] ?? ""))) {
    end = end.slice(0, hashes);
  }
  return end.trim();
}

/** Check a pipe-table separator row (`| --- | :-: |`) cell by cell in linear time. */
export function tableRule(text: string): boolean {
  let row = text.trim();
  if (row.startsWith("|")) row = row.slice(1);
  if (row.endsWith("|")) row = row.slice(0, -1);
  const cells = row.split("|");
  return cells.every((cell) => /^:?-+:?$/.test(cell.trim()));
}

/** Split a pipe-table row into trimmed cells, preserving escaped `\|` inside cells. */
export function tableCells(line: string): string[] {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|") && !s.endsWith("\\|")) s = s.slice(0, -1);
  const cells: string[] = [];
  let cell = "";
  for (let i = 0; i < s.length; i++) {
    if (s[i] === "\\" && s[i + 1] === "|") {
      cell += "|";
      i++;
    } else if (s[i] === "|") {
      cells.push(cell.trim());
      cell = "";
    } else {
      cell += s[i] ?? "";
    }
  }
  cells.push(cell.trim());
  return cells;
}

/** Parse chat/briefing rich text: inline `` `code` `` and `**bold**` only. */
export function parseRich(text: string | null | undefined): RichNode[] {
  const nodes: RichNode[] = [];
  for (const part of String(text || "").split(RICH_SPLIT)) {
    if (!part) continue;
    if (part.length > 2 && part[0] === "`" && part[part.length - 1] === "`") {
      nodes.push({ kind: "code", value: part.slice(1, -1) });
    } else if (part.length > 4 && part.startsWith("**") && part.endsWith("**")) {
      nodes.push({ kind: "bold", value: part.slice(2, -2) });
    } else {
      nodes.push({ kind: "text", value: part });
    }
  }
  return nodes;
}

/**
 * Parse a chat message into alternating rich-text and block nodes (fenced code, and optionally
 * headings and pipe tables for Trakker replies). Blank lines adjacent to a block are stripped.
 */
export function parseChatBlocks(
  text: string | null | undefined,
  options?: { readonly headingsAndTables?: boolean | undefined },
): ChatBlockNode[] {
  const headingsAndTables = Boolean(options?.headingsAndTables);
  const lines = String(text || "").replace(/\r\n?/g, "\n").split("\n");
  const out: ChatBlockNode[] = [];
  let start = 0;
  let blocks = 0;
  const pushBetween = (from: number, to: number): void => {
    let part = lines.slice(from, to).join("\n");
    if (blocks) part = part.replace(/^\n+/, "");
    if (to < lines.length) part = part.replace(/\n+$/, "");
    if (part) out.push({ kind: "rich", nodes: parseRich(part) });
  };
  for (let i = 0; i < lines.length; i++) {
    const block = fenceAt(lines, i);
    if (block) {
      pushBetween(start, i);
      out.push({ kind: "code", code: block.code });
      blocks++;
      i = block.end;
      start = i + 1;
      continue;
    }
    if (!headingsAndTables) continue;
    const line = lines[i] ?? "";
    const head = /^ {0,3}(#{1,6})\s+([\s\S]*)$/.exec(line);
    if (head) {
      pushBetween(start, i);
      const level = Math.min(6, Math.max(1, (head[1] ?? "#").length)) as HeadingLevel;
      out.push({ kind: "heading", level, nodes: parseRich(headingText(head[2] ?? "")) });
      blocks++;
      start = i + 1;
      continue;
    }
    const next = lines[i + 1];
    if (line.includes("|") && next !== undefined && next.includes("-") && tableRule(next)) {
      const headerCells = tableCells(line);
      if (tableCells(next).length === headerCells.length) {
        pushBetween(start, i);
        const headers = headerCells.map(parseRich);
        const rows: RichNode[][][] = [];
        for (i += 2; i < lines.length; i++) {
          const rowLine = lines[i];
          if (
            rowLine === undefined ||
            !rowLine.includes("|") ||
            !rowLine.trim() ||
            fenceAt(lines, i) !== null ||
            /^ {0,3}#{1,6}\s/.test(rowLine)
          ) {
            break;
          }
          rows.push(tableCells(rowLine).map(parseRich));
        }
        i--;
        out.push({ kind: "table", headers, rows });
        blocks++;
        start = i + 1;
      }
    }
  }
  pushBetween(start, lines.length);
  return out;
}

/**
 * Parse inline markdown: `` `code` ``, `**bold**`, `*em*`, and `[label](url)`.
 * Only validated GitHub URLs become `"link"` nodes; any other link, and any image, becomes `"muted_link"`.
 */
export function parseInline(text: string): InlineNode[] {
  const out: InlineNode[] = [];
  for (const part of String(text).split(MD_INLINE)) {
    if (!part) continue;
    const link = MD_LINK.exec(part);
    if (part.length > 2 && part[0] === "`" && part[part.length - 1] === "`") {
      out.push({ kind: "code", value: part.slice(1, -1) });
    } else if (part.length > 4 && part.startsWith("**") && part.endsWith("**")) {
      out.push({ kind: "bold", value: part.slice(2, -2) });
    } else if (part.length > 2 && part[0] === "*" && part[part.length - 1] === "*") {
      out.push({ kind: "em", value: part.slice(1, -1) });
    } else if (link) {
      const label = link[2] ?? "";
      const rawUrl = link[3] ?? "";
      const href = link[1] ? null : prUrl(rawUrl);
      if (href) out.push({ kind: "link", label, href });
      else out.push({ kind: "muted_link", label, rawUrl });
    } else {
      out.push({ kind: "text", value: part });
    }
  }
  return out;
}

function appendNodes(target: InlineNode[], nodes: readonly InlineNode[]): void {
  for (const node of nodes) target.push(node);
}

type OpenList = { -readonly [K in keyof ListBlock]: ListBlock[K] };

function newList(ordered: boolean): OpenList {
  return { kind: "list", ordered, items: [] };
}

function addItem(list: OpenList, text: string): void {
  const task = /^\[([ xX])\]\s+([\s\S]*)$/.exec(text);
  if (task && !list.checked) list.checked = list.items.map(() => null);
  if (list.checked) list.checked.push(task ? task[1] !== " " : null);
  if (list.nested) list.nested.push([]);
  list.items.push(parseInline(task ? (task[2] ?? "") : text));
}

/** Put `block` under the last item of `parent`. */
function blockUnder(parent: OpenList, block: MarkdownBlock): void {
  if (!parent.nested) parent.nested = parent.items.map(() => []);
  parent.nested[parent.nested.length - 1]?.push(block);
}

/** A new list under the last item of `parent`. */
function nestUnder(parent: OpenList, ordered: boolean): OpenList {
  const child = newList(ordered);
  blockUnder(parent, child);
  return child;
}

function leadingSpaces(line: string): number {
  return line.length - line.trimStart().length;
}

/**
 * Remove `<!-- -->` comments from one line, leaving inline code spans as they are; `open` says a comment from an
 * earlier line is still running. A backtick run length that found no closer is never searched for again, so a line
 * of unmatched backticks costs linear time.
 */
function stripComments(line: string, open: boolean): { line: string; open: boolean } {
  if (!open && !line.includes("<!--")) return { line, open: false };
  const unclosed = new Set<number>();
  let kept = "";
  let inside = open;
  let i = 0;
  while (i < line.length) {
    if (inside) {
      const end = line.indexOf("-->", i);
      if (end < 0) return { line: kept, open: true };
      i = end + 3;
      inside = false;
    } else if (line[i] === "\\" && i + 1 < line.length) {
      kept += line.slice(i, i + 2);
      i += 2;
    } else if (line[i] === "`") {
      let run = 1;
      while (line[i + run] === "`") run++;
      const close = unclosed.has(run) ? -1 : line.indexOf("`".repeat(run), i + run);
      if (close < 0) unclosed.add(run);
      const to = close < 0 ? i + run : close + run;
      kept += line.slice(i, to);
      i = to;
    } else if (line.startsWith("<!--", i)) {
      inside = true;
      i += 4;
    } else {
      COMMENT_STOP.lastIndex = i + 1;
      const to = COMMENT_STOP.exec(line)?.index ?? line.length;
      kept += line.slice(i, to);
      i = to;
    }
  }
  return { line: kept, open: inside };
}

/**
 * Parse block markdown (headings, paragraphs, lists with nesting and task marks, blockquotes, fenced code, rules,
 * pipe tables) into an AST. HTML comments outside code are left out.
 */
export function parseMarkdown(text: string): MarkdownBlock[] {
  const blocks: MarkdownBlock[] = [];
  const lines = String(text).replace(/\r\n?/g, "\n").split("\n");
  let para: string[] = [];
  let lists: { list: OpenList; indent: number }[] = [];
  let quote: InlineNode[] | null = null;
  let comment = false;
  // A blank line kept the list open; the item paragraph that started after one, for its next lines.
  let gap = false;
  let itemPara: InlineNode[] | null = null;

  const flush = (): void => {
    if (para.length) blocks.push({ kind: "paragraph", children: parseInline(para.join(" ")) });
    para = [];
    lists = [];
    quote = null;
    gap = false;
    itemPara = null;
  };

  for (let i = 0; i < lines.length; i++) {
    const block = comment ? null : fenceAt(lines, i, lists.length ? LIST_FENCE_INDENT : 3);
    if (block) {
      // A fence indented past a list item's marker belongs to that item.
      const indent = leadingSpaces(lines[i] ?? "");
      while (lists.length > 1 && indent < (lists[lists.length - 1]?.indent ?? 0) + 2) lists.pop();
      const owner = lists[lists.length - 1];
      if (owner && indent >= owner.indent + 2 && owner.list.items.length) {
        blockUnder(owner.list, { kind: "code", code: block.code });
        gap = false;
        itemPara = null;
      } else {
        flush();
        blocks.push({ kind: "code", code: block.code });
      }
      i = block.end;
      continue;
    }
    const raw = lines[i] ?? "";
    const stripped = stripComments(raw, comment);
    comment = stripped.open;
    const line = stripped.line;
    if (line !== raw && !line.trim()) continue;
    lines[i] = line;
    if (!line.trim()) {
      // A blank line inside a list keeps it open when the next line with text is another item (a loose list), or a
      // fence or paragraph indented to an item's content.
      let next = i + 1;
      while (next < lines.length && !(lines[next] ?? "").trim()) next++;
      const after = lines[next] ?? "";
      const underItem = !!after.trim() && leadingSpaces(after) >= (lists[0]?.indent ?? 0) + 2;
      if (lists.length && (LIST_ITEM.test(after) || underItem)) {
        gap = true;
        itemPara = null;
      } else {
        flush();
      }
      continue;
    }
    const head = /^ {0,3}(#{1,6})\s+([\s\S]*)$/.exec(line);
    if (head) {
      flush();
      const level = Math.min(6, Math.max(1, (head[1] ?? "#").length)) as HeadingLevel;
      blocks.push({ kind: "heading", level, children: parseInline(headingText(head[2] ?? "")) });
      continue;
    }
    if (/^ {0,3}([-*_])( *\1){2,} *$/.test(line)) {
      flush();
      blocks.push({ kind: "hr" });
      continue;
    }
    const next = lines[i + 1];
    if (line.includes("|") && next !== undefined && next.includes("-") && tableRule(next)) {
      flush();
      const headers = tableCells(line).map(parseInline);
      const rows: InlineNode[][][] = [];
      for (i += 2; i < lines.length; i++) {
        const rowLine = lines[i];
        if (rowLine === undefined || !rowLine.includes("|") || !rowLine.trim()) break;
        const cut = stripComments(rowLine, false);
        rows.push(tableCells(cut.line).map(parseInline));
        if (cut.open) {
          comment = true;
          i++;
          break;
        }
      }
      i--;
      blocks.push({ kind: "table", headers, rows });
      continue;
    }
    const item = LIST_ITEM.exec(line);
    const indent = (item?.[1] ?? "").length;
    if (item && (lists.length ? !para.length && !quote : indent <= 3)) {
      const ordered = /\d/.test((item[2] ?? "")[0] ?? "");
      while (lists.length > 1 && indent < (lists[lists.length - 1]?.indent ?? 0)) lists.pop();
      const top = lists[lists.length - 1];
      if (top && indent >= top.indent + 2 && top.list.items.length) {
        lists.push({ list: nestUnder(top.list, ordered), indent });
      } else if (top && top.list.ordered !== ordered && lists.length > 1) {
        const parent = lists[lists.length - 2];
        if (parent) lists[lists.length - 1] = { list: nestUnder(parent.list, ordered), indent };
      } else if (!top || top.list.ordered !== ordered) {
        flush();
        const list = newList(ordered);
        blocks.push(list);
        lists = [{ list, indent }];
      }
      const open = lists[lists.length - 1];
      const text = item[3] ?? "";
      // A fence opening on the marker line is read from the item's content column, as the item's code.
      const column = line.length - text.length;
      lines[i] = " ".repeat(column) + text;
      const fence = FENCE_OPEN.test(text) ? fenceAt(lines, i, column) : null;
      if (open && fence) {
        addItem(open.list, "");
        blockUnder(open.list, { kind: "code", code: fence.code });
        i = fence.end;
      } else if (open) {
        addItem(open.list, text);
      }
      gap = false;
      itemPara = null;
      continue;
    }
    const q = /^ {0,3}>\s?([\s\S]*)$/.exec(line);
    if (q) {
      if (!quote) {
        flush();
        quote = [];
        blocks.push({ kind: "blockquote", children: quote });
      } else {
        quote.push({ kind: "text", value: " " });
      }
      appendNodes(quote, parseInline(q[1] ?? ""));
      continue;
    }
    if (lists.length && /^\s/.test(line) && gap) {
      // A paragraph after a blank line belongs to the item whose content it's indented to.
      const at = leadingSpaces(line);
      while (lists.length > 1 && at < (lists[lists.length - 1]?.indent ?? 0) + 2) lists.pop();
      const owner = lists[lists.length - 1];
      if (owner) {
        itemPara = parseInline(line.trim());
        blockUnder(owner.list, { kind: "paragraph", children: itemPara });
      }
      gap = false;
      continue;
    }
    if (itemPara && /^\s/.test(line)) {
      itemPara.push({ kind: "text", value: " " });
      appendNodes(itemPara, parseInline(line.trim()));
      continue;
    }
    const list = lists[lists.length - 1]?.list;
    if (list && /^\s/.test(line)) {
      const lastItem = list.items[list.items.length - 1];
      if (lastItem) {
        lastItem.push({ kind: "text", value: " " });
        appendNodes(lastItem, parseInline(line.trim()));
      }
      continue;
    }
    if (lists.length || quote) flush();
    para.push(line.trim());
  }
  flush();
  return blocks;
}
