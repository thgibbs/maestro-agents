import type { StateAgentRow } from "../types/api.ts";

export interface MentionToken {
  /** Index of the `@` in the box's text. */
  readonly start: number;
  /** What follows the `@`, up to the caret. */
  readonly query: string;
}

/**
 * The `@name` being typed at the caret: the last `@` before it, at the start or after whitespace or `(`. The query may
 * hold spaces (`@Mary A` for Mary Ann); whether any name still matches is `matchNames`' call, made against the
 * current roster, so an agent who joins later can match a query typed before.
 */
export function mentionAt(text: string, caret: number): MentionToken | null {
  const before = text.slice(0, caret);
  const start = before.lastIndexOf("@");
  // After whitespace or opening punctuation, `ask (@Eg`; never inside a word, `a@b`.
  if (start < 0 || (start > 0 && !/[\s([{"'\u201c\u2018]/.test(before[start - 1]!))) return null;
  const query = before.slice(start + 1);
  return { start, query };
}

/** The listed agents' names, in the page's order, once each. The "other open items" row is not an agent. */
export function agentNames(agents: readonly StateAgentRow[] | null | undefined): string[] {
  const seen = new Set<string>();
  for (const row of agents ?? []) {
    if ("other" in row || !row.nickname) continue;
    seen.add(row.nickname);
  }
  return [...seen];
}

/** Names matching `query`, case ignored: those it starts first, then those holding it elsewhere. */
export function matchNames(names: readonly string[], query: string): string[] {
  const q = query.toLowerCase();
  const prefix: string[] = [];
  const inner: string[] = [];
  for (const name of names) {
    const at = name.toLowerCase().indexOf(q);
    if (at === 0) prefix.push(name);
    else if (at > 0) inner.push(name);
  }
  return [...prefix, ...inner];
}

// No `-`: a dash after the caret is a separator, `@Eg|- please`, never more of the name.
const WORD = /[\p{L}\p{N}_]/u;

/**
 * The box's text with the mention at `start` completed to `@name`, and the caret after it. The token takes in what
 * after the caret goes on spelling the name (`@An|ne-M` for Anne-Marie, `@Mary| An`), then the rest of that word
 * (`@Eg|onzo`); punctuation and prose after it stay. A space follows the name unless one or punctuation already does.
 */
export function completeMention(text: string, start: number, caret: number, name: string): { text: string; caret: number } {
  const typed = text.slice(start + 1, caret).toLowerCase();
  const left = name.toLowerCase().startsWith(typed) ? name.slice(typed.length).toLowerCase() : "";
  let end = caret;
  while (end - caret < left.length && text[end]?.toLowerCase() === left[end - caret]) end += 1;
  while (end < text.length && WORD.test(text[end]!)) end += 1;
  const rest = text.slice(end);
  const space = /^[\s.,;:!?)\]}'"-]/.test(rest) ? "" : " ";
  const head = text.slice(0, start) + "@" + name + space;
  return { text: head + rest, caret: head.length + (/^\s/.test(rest) ? 1 : 0) };
}

/** How many `@` are in `text`. */
export function countAts(text: string): number {
  return text.split("@").length - 1;
}
