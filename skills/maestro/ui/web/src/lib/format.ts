export const DOC_WORDS: Readonly<Record<string, string>> = { md: "Markdown", pdf: "PDF", html: "HTML" };

export function span(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "?";
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s / 60) + "m";
  if (s < 86400) {
    const h = Math.floor(s / 3600);
    const mm = Math.floor((s % 3600) / 60);
    return h < 10 && mm ? h + "h " + mm + "m" : h + "h";
  }
  return Math.floor(s / 86400) + "d";
}

/** Count an age from `/api/state` onward from `stateAt` (ms) using `nowMs` (defaults to `Date.now()`). */
export function aged(seconds: number, stateAt: number, nowMs?: number): number;
export function aged(seconds: number | null | undefined, stateAt: number, nowMs?: number): number | null | undefined;
export function aged(seconds: unknown, stateAt: number, nowMs: number = Date.now()): unknown {
  return typeof seconds === "number" ? seconds + Math.max(0, (nowMs - stateAt) / 1000) : seconds;
}

export function clock(iso: string | null | undefined): string {
  const d = iso ? new Date(iso) : null;
  if (!d || Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
}

/** A write's time in the viewer's zone, or timeZone: "7:00 PM CST", with "Wed, Dec 9, " ahead of it when it
 * isn't on nowMs's day there. */
export function writeWhen(iso: string, nowMs: number = Date.now(), timeZone?: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const day = (t: Date) => t.toLocaleDateString("en-CA", { timeZone });
  const time = d.toLocaleTimeString("en-US", { timeZone, hour: "numeric", minute: "2-digit", timeZoneName: "short" });
  if (day(d) === day(new Date(nowMs))) return time;
  return d.toLocaleDateString("en-US", { timeZone, weekday: "short", month: "short", day: "numeric" }) + ", " + time;
}

/** "Runs from 7:00 PM CST (01:00 UTC), until 11:25 PM CST (05:25 UTC)", or null for a write with no start. The end
 * gives its day only when it isn't the start's. */
export function writeWindow(
  startAt: string | null,
  endAt: string | null,
  nowMs: number = Date.now(),
  timeZone?: string,
): string | null {
  if (!startAt) return null;
  const both = (iso: string, dayOf: number) =>
    writeWhen(iso, dayOf, timeZone) + " (" + new Date(iso).toISOString().slice(11, 16) + " UTC)";
  return "Runs from " + both(startAt, nowMs) + (endAt ? ", until " + both(endAt, Date.parse(startAt)) : "");
}

/** A write's state as its pill reads. */
export function writeStateLabel(
  w: { readonly state: string; readonly waiting: boolean; readonly startAt: string | null },
  nowMs: number = Date.now(),
  timeZone?: string,
): string {
  if (w.state === "approved") {
    return w.waiting && w.startAt ? "approved, waiting until " + writeWhen(w.startAt, nowMs, timeZone) : "queued to run";
  }
  return w.state === "unknown" ? "outcome unknown" : w.state;
}

/** "running for 4m", or "ran for 4m" once it ended; null before it started, or when its outcome is unknown. */
export function writeRan(
  w: { readonly state: string; readonly startedAt: string | null; readonly endedAt: string | null },
  nowMs: number = Date.now(),
): string | null {
  const running = w.state === "running";
  if (!running && w.state !== "succeeded" && w.state !== "failed") return null;
  const seconds = ((running ? nowMs : Date.parse(w.endedAt ?? "")) - Date.parse(w.startedAt ?? "")) / 1000;
  return Number.isNaN(seconds) ? null : (running ? "running for " : "ran for ") + span(seconds);
}

export function utcClock(nowMs: number = Date.now()): string {
  return new Date(nowMs).toISOString().slice(11, 16) + " UTC";
}

export function dayLabel(iso: string | number | Date, now: Date = new Date()): string | null {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  const today = new Date(now.getTime());
  const y = new Date(now.getTime());
  y.setDate(today.getDate() - 1);
  if (d.toDateString() === today.toDateString()) return "Today";
  if (d.toDateString() === y.toDateString()) return "Yesterday";
  return d.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
}

export function sizeWords(n: unknown): string | null {
  if (typeof n !== "number") return null;
  if (n < 1024) return n + " bytes";
  if (n < 1048576) return Math.round(n / 1024) + " KB";
  return (n / 1048576).toFixed(1) + " MB";
}

export function docExt(row: { id?: unknown }): string | null {
  return typeof row.id === "string" ? row.id.slice(row.id.lastIndexOf(".") + 1) : null;
}

/** Decide by the id's extension, never the row's kind: a `.pdf` is never handed to a `<video>` element. */
export function isDoc(row: { id?: unknown }): boolean {
  const ext = docExt(row);
  return ext !== null && Object.prototype.hasOwnProperty.call(DOC_WORDS, ext);
}

export function sizeLine(row: {
  id?: unknown;
  bytes?: number | null | undefined;
  width?: number | null | undefined;
  height?: number | null | undefined;
  duration_s?: number | null | undefined;
  kind?: string | null | undefined;
  codec?: string | null | undefined;
}): string {
  const ext = docExt(row);
  const docWord = ext !== null && Object.prototype.hasOwnProperty.call(DOC_WORDS, ext) ? (DOC_WORDS[ext] ?? null) : null;
  const parts: Array<string | null> = [docWord, sizeWords(row.bytes)];
  if (row.width && row.height) parts.push(row.width + "×" + row.height);
  if (typeof row.duration_s === "number") parts.push(Math.round(row.duration_s * 10) / 10 + "s");
  if (row.kind === "video" && row.codec) parts.push(row.codec);
  return parts.filter((p): p is string => Boolean(p)).join(" · ");
}

/** `[text, failed]` describing the last fetch of `origin/main` for the live bar. */
export function liveFetch(
  live: { fetched_at?: unknown; fetch_age?: unknown; fetch_failed?: unknown; fetch_error?: unknown },
  stateAt: number,
  nowMs: number = Date.now(),
): [string, boolean] {
  const at = typeof live.fetched_at === "string" ? clock(live.fetched_at) : "";
  const age = typeof live.fetch_age === "number" ? " (" + span(aged(live.fetch_age, stateAt, nowMs)) + " ago)" : "";
  const failed = live.fetch_failed === true;
  const words = failed && typeof live.fetch_error === "string" && live.fetch_error ? ": " + live.fetch_error : "";
  if (!at) return ["no fetch has worked yet" + (failed ? "; the last try failed" + words : ""), failed];
  if (failed) return ["the last fetch failed" + words + "; main as fetched " + at + age, true];
  return ["fetched " + at + age, false];
}

export function lastAbandonLine(
  a: { wave: number; who: string; reason?: string | null | undefined; ts?: string | null | undefined },
  now: Date = new Date(),
): string {
  const day = a.ts ? dayLabel(a.ts, now) : null;
  const t = a.ts ? clock(a.ts) : "";
  const at = a.ts && t ? " · " + (day && day !== "Today" ? day + " " : "") + t : "";
  return "Wave " + a.wave + " abandoned by " + a.who + (a.reason ? ": " + a.reason : "") + at;
}

export function ownerWords(x: { nickname?: string | null | undefined; session_state: string }): string {
  return "session: " + (x.nickname || "none") + " (" + x.session_state + ")";
}

export function noteLine(
  note: { by: string; age?: number | null | undefined },
  stateAt: number,
  nowMs: number = Date.now(),
): string {
  return "Where it stands (" + note.by + (typeof note.age === "number" ? ", " + span(aged(note.age, stateAt, nowMs)) : "") + "): ";
}

export function engagementLine(e: {
  id: string;
  title?: string | null | undefined;
  done?: number | undefined;
  total?: number | undefined;
  dropped?: number | undefined;
  waiting_owner?: number | undefined;
  blocked?: number | undefined;
}): string {
  const parts = [e.id + " " + (e.title || "")];
  if (e.total) parts.push((e.done ?? 0) + " of " + e.total + " done");
  if (e.dropped) parts.push(e.dropped + " dropped");
  if (e.waiting_owner) parts.push(e.waiting_owner + (e.waiting_owner === 1 ? " waits" : " wait") + " on you");
  if (e.blocked) parts.push(e.blocked + " blocked");
  return parts.join(" · ");
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

export function shortDay(iso: string | null | undefined): string {
  if (!iso || typeof iso !== "string") return "";
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) return "";
  const d = new Date(ms);
  return d.getUTCDate() + " " + MONTHS[d.getUTCMonth()];
}
