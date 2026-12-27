export type IdRefPart =
  | { readonly text: string; readonly ref?: undefined }
  | { readonly ref: string; readonly text?: undefined };

export interface IdPatternOptions {
  readonly idRepos?: readonly unknown[] | null | undefined;
  readonly agentNames?: readonly unknown[] | null | undefined;
}

const REPO_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;

function escapeRegExp(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Build the global regex matching clickable Maestro IDs in text:
 * queue items (`qN`), engagements/tasks (`eN`, `eN.tM`), repo refs (`repo#N`) and bare `#N` when repos are known,
 * and listed agent nicknames (longest first, case as written).
 */
export function buildIdPattern(options: IdPatternOptions = {}): RegExp {
  const repos = Array.isArray(options.idRepos)
    ? options.idRepos.filter((r): r is string => typeof r === "string" && REPO_NAME_RE.test(r))
    : [];
  const names = Array.isArray(options.agentNames)
    ? options.agentNames.filter((n): n is string => typeof n === "string" && n.length > 1 && n.length < 60)
    : [];
  const alts = ["q[1-9]\\d{0,6}", "e[1-9]\\d{0,5}(?:\\.t[1-9]\\d{0,3})?"];
  if (repos.length) {
    alts.push("(?:" + repos.map(escapeRegExp).join("|") + ")#[1-9]\\d{0,8}", "(?<![/&])#[1-9]\\d{0,8}");
  }
  if (names.length) {
    const sorted = names.slice().sort((a, b) => b.length - a.length);
    alts.push("(?:" + sorted.map(escapeRegExp).join("|") + ")");
  }
  return new RegExp("(?<![\\w#.-])(" + alts.join("|") + ")(?![\\w-]|\\.\\w|#\\d)", "g");
}

/** Split `text` into alternating plain `{ text }` and `{ ref }` segments using a pattern from `buildIdPattern`. */
export function splitIdRefs(text: string, pattern: RegExp): IdRefPart[] {
  const re = pattern.global ? pattern : new RegExp(pattern.source, pattern.flags + "g");
  const out: IdRefPart[] = [];
  let last = 0;
  let m: RegExpExecArray | null;
  re.lastIndex = 0;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) out.push({ text: text.slice(last, m.index) });
    const ref = m[1];
    if (ref !== undefined) out.push({ ref });
    last = m.index + m[0].length;
    if (m[0].length === 0) re.lastIndex++;
  }
  if (last < text.length) out.push({ text: text.slice(last) });
  return out;
}
