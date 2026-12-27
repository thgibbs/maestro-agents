export type VisibleToken =
  | { readonly kind: "text"; readonly value: string }
  | { readonly kind: "escape"; readonly value: string };

const HIDDEN_CHAR = /[\p{C}\p{Z}]/u;

/** Escape every control/format/separator code point (except `\n` and ASCII space) as `\u{XXXX}` so nothing hides in write review. */
export function tokenizeVisible(s: string): VisibleToken[] {
  const tokens: VisibleToken[] = [];
  let run = "";
  for (const ch of s) {
    if (ch !== "\n" && ch !== " " && HIDDEN_CHAR.test(ch)) {
      if (run) {
        tokens.push({ kind: "text", value: run });
        run = "";
      }
      const cp = ch.codePointAt(0);
      tokens.push({ kind: "escape", value: "\\u{" + (cp !== undefined ? cp.toString(16).toUpperCase() : "FFFD") + "}" });
    } else {
      run += ch;
    }
  }
  if (run) {
    tokens.push({ kind: "text", value: run });
  }
  return tokens;
}
