import type { ApiClient } from "../lib/apiClient.ts";
import { docExt, isDoc } from "../lib/format.ts";
import { mediaUrl as buildMediaUrl } from "../lib/urls.ts";
import type { MediaUrl, PageBase, PhotoUrl } from "../types/branded.ts";
import type { AttachmentBrief, AttachmentGroup, AttachmentRow, AttachmentsResponse } from "../types/media.ts";

export const HEVC_NOTE = "HEVC: may not play in Chrome; Safari plays it";
/** Server forgets a session's rows after 600 s; renew interest at least every 3 minutes. */
export const ATT_RENEW_MS = 3 * 60 * 1000;
export const MD_FETCH_BYTES = 256 * 1024;
export const MD_PREVIEW_CHARS = 1200;
export const MD_RETRY_MS = 60 * 1000;

export type AttachmentsAvailableView = Extract<AttachmentsResponse, { available: true }>;

/** Attachments made more than this long ago go under the Older fold (#1063). */
const OLDER_AFTER_MS = 3 * 24 * 3_600_000;

/** Split a section, earlier versions included, by each attachment's own time; one with no readable time stays recent. */
export function splitByAge(group: AttachmentGroup, nowMs: number) {
  const isOld = (row: AttachmentRow) => {
    const t = Date.parse(row.at ?? "");
    return !Number.isNaN(t) && nowMs - t > OLDER_AFTER_MS;
  };
  const half = (old: boolean): AttachmentGroup | null => {
    const rows = group.rows.filter((row) => isOld(row) === old);
    const earlier = (group.earlier ?? [])
      .map((e) => ({ ...e, rows: e.rows.filter((row) => isOld(row) === old) }))
      .filter((e) => e.rows.length > 0);
    return rows.length > 0 || earlier.length > 0 ? { ...group, rows, earlier } : null;
  };
  return { recent: half(false), older: half(true) };
}

export interface MarkdownDocEntry {
  readonly state: "loading" | "ok" | "error";
  readonly text: string | null;
  readonly clipped: boolean;
  readonly error: string | null;
  readonly at: number;
}

export type LightboxState =
  | { readonly open: false; readonly kind: "none"; readonly row: null; readonly photoUrl: null }
  | { readonly open: true; readonly kind: "attachment"; readonly row: AttachmentRow; readonly photoUrl: null }
  | { readonly open: true; readonly kind: "photo"; readonly row: null; readonly photoUrl: PhotoUrl };

export interface AttachmentsSnapshot {
  readonly sid: string | null;
  readonly key: string | null;
  readonly view: AttachmentsAvailableView | null;
  readonly at: number;
  readonly docs: ReadonlyMap<string, MarkdownDocEntry>;
  readonly failed: ReadonlySet<string>;
  readonly folds: ReadonlySet<string>;
  readonly attStarts: ReadonlyMap<string, boolean>;
  readonly lightbox: LightboxState;
  readonly detailDirtySeq: number;
  readonly lightboxDirtySeq: number;
}

export interface AgentWithAttachments {
  readonly session_id: string | null;
  readonly attachments?: AttachmentBrief | null | undefined;
}

export interface AttachmentsStoreConfig {
  readonly apiClient: ApiClient;
  readonly base: PageBase;
  readonly getSelectedSessionId: () => string | null;
  readonly getSelectedAgent: () => AgentWithAttachments | null;
  readonly now?: (() => number) | undefined;
  readonly renewMs?: number | undefined;
  readonly mdFetchBytes?: number | undefined;
  readonly mdRetryMs?: number | undefined;
}

export interface PauseableNodeLike {
  readonly tagName?: string | undefined;
  readonly tag?: string | undefined;
  readonly paused?: boolean | undefined;
  readonly pause?: (() => void) | undefined;
  readonly children?: ArrayLike<PauseableNodeLike> | undefined;
}

export interface AttachmentsStore {
  getSnapshot(): AttachmentsSnapshot;
  subscribe(listener: () => void): () => void;
  mediaUrl(row: { readonly id?: unknown; readonly present?: unknown; readonly url?: unknown } | null | undefined): MediaUrl | null;
  currentView(sid: string | null): AttachmentsAvailableView | null;
  /** Single-flight coalescing poller for `GET /api/attachments?session=...`. */
  sync(): Promise<void>;
  /** Range-fetch up to 256 KB of a markdown attachment (60 s error retry, trailing U+FFFD strip). */
  loadMarkdown(row: Pick<AttachmentRow, "id" | "bytes">, url: MediaUrl): MarkdownDocEntry;
  markFailed(id: string): void;
  isFoldOpen(key: string, startsOpen: boolean): boolean;
  toggleFold(key: string): void;
  /** Move each open `from` fold (all start shut) onto `to`, leaving `to` open, in one update. */
  carryFolds(moves: ReadonlyArray<{ readonly from: string; readonly to: string; readonly toStartsOpen: boolean }>): void;
  /** The store's clock (ms), the page's own outside tests. */
  now(): number;
  /** Open the lightbox for an image, video, or markdown row (PDFs open via download only). */
  openAttachmentLightbox(row: AttachmentRow): MediaUrl | null;
  openPhotoLightbox(url: PhotoUrl): void;
  closeLightbox(): void;
}

const CLOSED_LIGHTBOX: LightboxState = Object.freeze({
  open: false,
  kind: "none",
  row: null,
  photoUrl: null,
});

/** Build the cache key from an agent's `/api/state` attachments summary. */
export function attKey(agent: AgentWithAttachments | null | undefined): string | null {
  const x = agent && agent.attachments;
  return x ? [agent.session_id, x.total, x.latest, x.rev].join("|") : null;
}

/**
 * Re-sign preservation guard: keep an existing media element when its URL is unchanged OR
 * when it is a currently playing `<video>` (so hourly signed-URL rotation never interrupts playback).
 */
export function shouldReuseMediaNode(
  knownUrl: string,
  nextUrl: string,
  isVideo: boolean,
  isPaused: boolean | undefined,
): boolean {
  return knownUrl === nextUrl || (isVideo && isPaused === false);
}

/** Pause every playing `<video>` element in `node`'s subtree (used when shutting folds or moving to earlier versions). */
export function pauseVideosIn(node: PauseableNodeLike | null | undefined): void {
  if (!node) return;
  const isVideo = node.tagName === "VIDEO" || node.tag === "video";
  if (isVideo && node.paused === false && typeof node.pause === "function") {
    node.pause();
  }
  const kids = node.children;
  if (kids) {
    for (const child of Array.from(kids)) {
      pauseVideosIn(child);
    }
  }
}

/** Download filename for a document attachment (`attachment-<12hex>.<ext>`). */
export function docFileName(row: { readonly id: string }): string {
  return "attachment-" + row.id.slice(0, 12) + "." + (docExt(row) ?? "");
}

/**
 * Framework-agnostic attachments, document cache, fold state, and lightbox store.
 */
export function createAttachmentsStore(config: AttachmentsStoreConfig): AttachmentsStore {
  const apiClient = config.apiClient;
  const base = config.base;
  const now = config.now ?? (() => Date.now());
  const renewMs = config.renewMs ?? ATT_RENEW_MS;
  const mdFetchBytes = config.mdFetchBytes ?? MD_FETCH_BYTES;
  const mdRetryMs = config.mdRetryMs ?? MD_RETRY_MS;

  let sid: string | null = null;
  let key: string | null = null;
  let view: AttachmentsAvailableView | null = null;
  let at = 0;
  let docs = new Map<string, MarkdownDocEntry>();
  let failed = new Set<string>();
  let folds = new Set<string>();
  let attStarts = new Map<string, boolean>();
  const visibleSectionsBySid = new Map<string, Set<string>>();
  let lightbox: LightboxState = CLOSED_LIGHTBOX;
  let detailDirtySeq = 0;
  let lightboxDirtySeq = 0;

  let busy: Promise<void> | null = null;
  let again = false;

  const listeners = new Set<() => void>();

  function buildSnapshot(): AttachmentsSnapshot {
    return Object.freeze({
      sid,
      key,
      view,
      at,
      docs,
      failed,
      folds,
      attStarts,
      lightbox,
      detailDirtySeq,
      lightboxDirtySeq,
    });
  }

  let snapshot: AttachmentsSnapshot = buildSnapshot();

  function emit(): void {
    snapshot = buildSnapshot();
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function mediaUrl(
    row: { readonly id?: unknown; readonly present?: unknown; readonly url?: unknown } | null | undefined,
  ): MediaUrl | null {
    return buildMediaUrl(row, base);
  }

  function currentView(targetSid: string | null): AttachmentsAvailableView | null {
    return view && targetSid !== null && sid === targetSid ? view : null;
  }

  async function syncLoop(): Promise<void> {
    do {
      again = false;
      const agent = config.getSelectedAgent();
      const nextKey = attKey(agent);
      if (!nextKey || !agent || !agent.session_id) {
        if (view) {
          view = null;
          sid = null;
          key = null;
          emit();
        }
        continue;
      }
      const targetSid = agent.session_id;
      if (nextKey === key && sid === targetSid && now() - at < renewMs) {
        continue;
      }
      let nextView: AttachmentsResponse | null = null;
      try {
        nextView = await apiClient.request<AttachmentsResponse>(
          "/api/attachments?session=" + encodeURIComponent(targetSid),
        );
      } catch {
        nextView = null;
      }
      if (config.getSelectedSessionId() !== targetSid) {
        again = true;
        continue;
      }
      const prevView = sid === targetSid ? view : null;
      sid = targetSid;
      view = nextView && nextView.available ? nextView : null;
      if (prevView && view) {
        carryIntoSplits(targetSid, prevView, view);
      }
      key = nextView ? nextKey : null; // failed read tries again on next state poll
      at = now();
      if (view) {
        seedGroupStartsForView(targetSid, view);
      }
      detailDirtySeq += 1;
      emit();
    } while (again);
  }

  function sync(): Promise<void> {
    if (busy) {
      again = true;
      return busy;
    }
    busy = syncLoop().finally(() => {
      busy = null;
    });
    return busy;
  }

  function loadMarkdown(row: Pick<AttachmentRow, "id" | "bytes">, url: MediaUrl): MarkdownDocEntry {
    const known = docs.get(row.id);
    if (known && !(known.state === "error" && now() - known.at > mdRetryMs)) {
      return known;
    }
    const loadingEntry: MarkdownDocEntry = Object.freeze({
      state: "loading",
      text: null,
      clipped: false,
      error: null,
      at: now(),
    });
    docs = new Map(docs);
    docs.set(row.id, loadingEntry);
    // Emit immediately so subscribers show "Loading…" while the fetch is pending.
    emit();

    void apiClient
      .fetchMediaText(url, mdFetchBytes)
      .then((text): MarkdownDocEntry => {
        const clipped = typeof row.bytes === "number" && row.bytes > mdFetchBytes;
        return Object.freeze({
          state: "ok",
          text: clipped ? text.replace(/\uFFFD$/, "") : text, // strip a trailing character cut in two by Range
          clipped,
          error: null,
          at: now(),
        });
      })
      .catch((e: unknown): MarkdownDocEntry => {
        const msg = e instanceof Error ? e.message : e && typeof e === "object" && "message" in e ? String((e as { message?: unknown }).message ?? "") : String(e ?? "");
        return Object.freeze({
          state: "error",
          text: null,
          clipped: false,
          error: msg || "can't read it",
          at: now(),
        });
      })
      .then((settled) => {
        docs = new Map(docs);
        docs.set(row.id, settled);
        detailDirtySeq += 1;
        if (lightbox.open && lightbox.kind === "attachment" && lightbox.row.id === row.id) {
          lightboxDirtySeq += 1;
        }
        emit();
      });

    return loadingEntry;
  }

  function markFailed(id: string): void {
    if (failed.has(id)) return;
    const next = new Set(failed);
    next.add(id);
    failed = next;
    detailDirtySeq += 1;
    emit();
  }

  // When a new or retitled top-level section appears for an agent, open only the newest and minimize the rest.
  function seedGroupStartsForView(targetSid: string, nextView: AttachmentsAvailableView): void {
    const groups = Array.isArray(nextView.groups) ? nextView.groups : [];
    if (!groups.length) return;
    const grpPrefix = targetSid + ":grp:";
    const versPrefix = targetSid + ":vers:";
    const topKeys = groups.map((g) => grpPrefix + (g.turn || ""));
    const topSigs = groups.map((g) => (g.turn || "") + "\0" + (g.title || ""));
    const prevVisible = visibleSectionsBySid.get(targetSid);
    const hasNewSection = !prevVisible || topSigs.some((sig) => !prevVisible.has(sig));
    visibleSectionsBySid.set(targetSid, new Set(topSigs));
    if (!hasNewSection) return;

    const newestKey = topKeys[0]!;
    const nextStarts = new Map(attStarts);
    for (const existingKey of nextStarts.keys()) {
      if (existingKey.startsWith(grpPrefix)) {
        nextStarts.set(existingKey, false);
      }
    }
    for (let i = 0; i < groups.length; i += 1) {
      nextStarts.set(topKeys[i]!, i === 0);
      const earlier = groups[i]?.earlier;
      if (Array.isArray(earlier)) {
        for (const e of earlier) {
          nextStarts.set(grpPrefix + (e.turn || ""), false);
        }
      }
    }
    nextStarts.set(newestKey, true);
    attStarts = nextStarts;

    let nextFolds: Set<string> | null = null;
    for (const foldKey of folds) {
      if (foldKey.startsWith(grpPrefix) || foldKey.startsWith(versPrefix)) {
        if (!nextFolds) nextFolds = new Set(folds);
        nextFolds.delete(foldKey);
      }
    }
    if (nextFolds) {
      folds = nextFolds;
    }
  }

  /** When a fresh upload splits a wholly old section, its old half takes the section's open folds, so it stays as it was. */
  function carryIntoSplits(targetSid: string, prev: AttachmentsAvailableView, next: AttachmentsAvailableView): void {
    const nowMs = now();
    const p = targetSid + ":";
    let nextFolds: Set<string> | null = null;
    prev.groups.forEach((g, groupIndex) => {
      const turnId = g.turn || "";
      const before = splitByAge(g, nowMs);
      const match = next.groups.find((n) => (n.turn || "") === turnId);
      const after = match ? splitByAge(match, nowMs) : null;
      if (before.recent || !before.older || !after?.recent || !after.older) return;
      const keys: Array<[string, boolean]> = [
        [p + "grp:" + turnId, attStarts.get(p + "grp:" + turnId) ?? groupIndex === 0],
        [p + "vers:" + turnId, false],
        ...(after.older.earlier ?? []).map((e): [string, boolean] => [p + "grp:" + (e.turn || ""), false]),
      ];
      for (const [foldKey, startsOpen] of keys) {
        const cur: Set<string> = nextFolds ?? folds;
        if (cur.has(foldKey) !== startsOpen && !cur.has(foldKey + ":older")) {
          nextFolds ??= new Set(folds);
          nextFolds.add(foldKey + ":older");
        }
      }
    });
    if (nextFolds) folds = nextFolds;
  }

  function isFoldOpen(foldKey: string, startsOpen: boolean): boolean {
    return folds.has(foldKey) !== Boolean(startsOpen);
  }

  function carryFolds(
    moves: ReadonlyArray<{ readonly from: string; readonly to: string; readonly toStartsOpen: boolean }>,
  ): void {
    let next: Set<string> | null = null;
    for (const { from, to, toStartsOpen } of moves) {
      if (!(next ?? folds).has(from)) continue;
      next ??= new Set(folds);
      next.delete(from);
      if (next.has(to) === toStartsOpen) {
        if (toStartsOpen) next.delete(to);
        else next.add(to);
      }
    }
    if (next) {
      folds = next;
      detailDirtySeq += 1;
      emit();
    }
  }

  function toggleFold(foldKey: string): void {
    const next = new Set(folds);
    if (next.has(foldKey)) next.delete(foldKey);
    else next.add(foldKey);
    folds = next;
    detailDirtySeq += 1;
    emit();
  }

  function openAttachmentLightbox(row: AttachmentRow): MediaUrl | null {
    const url = mediaUrl(row);
    if (!url) return null;
    if (isDoc(row) && docExt(row) !== "md") return null; // PDFs open in their own tab, never here
    lightbox = Object.freeze({
      open: true,
      kind: "attachment",
      row,
      photoUrl: null,
    });
    lightboxDirtySeq += 1;
    emit();
    return url;
  }

  function openPhotoLightbox(url: PhotoUrl): void {
    lightbox = Object.freeze({
      open: true,
      kind: "photo",
      row: null,
      photoUrl: url,
    });
    lightboxDirtySeq += 1;
    emit();
  }

  function closeLightbox(): void {
    if (!lightbox.open) return;
    lightbox = CLOSED_LIGHTBOX;
    lightboxDirtySeq += 1;
    emit();
  }

  return {
    getSnapshot() {
      return snapshot;
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    mediaUrl,
    currentView,
    sync,
    loadMarkdown,
    markFailed,
    isFoldOpen,
    carryFolds,
    now,
    toggleFold,
    openAttachmentLightbox,
    openPhotoLightbox,
    closeLightbox,
  };
}
