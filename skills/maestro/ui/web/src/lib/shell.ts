export const RUN_KINDS = ["owner_command", "production_run"] as const;

export function runnable(it: { kind?: unknown; command?: unknown }): boolean {
  return (
    typeof it.kind === "string" &&
    (RUN_KINDS as readonly string[]).includes(it.kind) &&
    typeof it.command === "string" &&
    it.command.trim() !== ""
  );
}

export function hasDir(it: { run_from?: unknown }): it is { run_from: string } {
  return typeof it.run_from === "string" && it.run_from.trim() !== "";
}

/**
 * Quote a directory as one shell word: single-quoted, with each `'` written `'\''`.
 * A leading `~` or `~/` stays unquoted so the shell still expands it to `$HOME`.
 */
export function shellDir(dir: string): string {
  const quote = (s: string): string => "'" + s.replace(/'/g, "'\\''") + "'";
  if (dir === "~" || dir === "~/") return dir;
  if (dir.startsWith("~/")) return "~/" + quote(dir.slice(2));
  return quote(dir);
}

/**
 * Whether a shell comment starts somewhere in a one-line command: a `#` at the start of a word
 * (start of line, after whitespace, or after `; & | ( ) < >`) outside quotes and backslash escapes.
 */
export function hasComment(line: string): boolean {
  let quote: "'" | '"' | null = null;
  let boundary = true;
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (c === undefined) continue;
    if (quote === "'") {
      if (c === "'") quote = null;
      boundary = false;
      continue;
    }
    if (quote === '"') {
      if (c === "\\") i++;
      else if (c === '"') quote = null;
      boundary = false;
      continue;
    }
    if (c === "\\") {
      i++;
      boundary = false;
      continue;
    }
    if (c === "'" || c === '"') {
      quote = c;
      boundary = false;
      continue;
    }
    if (c === "#" && boundary) return true;
    boundary = /[\s;&|()<>]/.test(c);
  }
  return false;
}

/** Build the `!` send-box text for an `owner_command` / `production_run` item. */
export function commandText(it: { command: string; run_from?: string | null | undefined }): string {
  if (!hasDir(it)) return "! " + it.command;
  const command = it.command.replace(/\s+$/, "");
  const own = command.includes("\n") || hasComment(command);
  return "! ( cd " + shellDir(it.run_from) + " || exit 1; " + command + (own ? "\n)" : " )");
}
