import type { MaestroApiToken, PageBase } from "../types/branded.ts";
import type { StateResponse } from "../types/api.ts";
import { buildIdPattern } from "../lib/idRefs.ts";
import { parseBase } from "../lib/urls.ts";

function validInitiatives(section: NonNullable<StateResponse["initiatives"]>): boolean {
  const strings = (list: unknown) => Array.isArray(list) && list.every(s => typeof s === "string");
  return typeof section?.as_of === "string" && typeof section.zone === "string" &&
    (section.day === null || typeof section.day === "string") &&
    (section.refresh_at === null || typeof section.refresh_at === "string") &&
    Number.isInteger(section.due_count) && Number.isInteger(section.done_count) && strings(section.errors) &&
    Array.isArray(section.rows) && section.rows.every(row => typeof row?.slug === "string" &&
      typeof row.title === "string" && ["active", "simmering", "waiting", "done"].includes(row.state) &&
      typeof row.waiting === "string" && strings(row.errors) &&
      strings(row.engagement_ids) && Array.isArray(row.observed) && row.observed.every(
        reason => typeof reason?.id === "string" && typeof reason.summary === "string" &&
          ["decision", "approval", "wait"].includes(reason.kind)));
}

/** A stream silent past this threshold (over two heartbeats) is treated as dead and reopened. */
export const STREAM_QUIET_MS = 40000;

/** Grace window (ms) before showing the disconnect banner on a first stream drop. */
export const STREAM_DOWN_GRACE_MS = 10000;

/** Reconnect delays (ms) when the browser closes the EventSource (`readyState === 2`). */
export const STREAM_RETRY_MS = [1000, 2000, 5000, 10000, 30000] as const;

export const NO_EVENT_SOURCE_TEXT = "this browser can't take the page's updates (no EventSource)";

export interface EventSourceLike {
  readonly readyState: number;
  addEventListener(type: string, listener: (ev: { readonly data?: unknown }) => void): void;
  close(): void;
}

export type EventSourceConstructor = new (url: string) => EventSourceLike;

export interface VisibilityDocumentLike {
  readonly visibilityState?: string | undefined;
  addEventListener(type: "visibilitychange", listener: () => void): void;
  removeEventListener?(type: "visibilitychange", listener: () => void): void;
}

export interface StreamStoreConfig {
  readonly base: PageBase;
  readonly getToken: () => MaestroApiToken | null;
  readonly EventSourceImpl?: EventSourceConstructor | null | undefined;
  /**
   * Optional document to bind `visibilitychange` automatically on `open()` and clean up on `close()`.
   * Omit when the caller coordinates a shared `visibilitychange` listener.
   */
  readonly document?: VisibilityDocumentLike | null | undefined;
  readonly now?: (() => number) | undefined;
  readonly setTimeoutImpl?: ((fn: () => void, ms: number) => unknown) | undefined;
  readonly clearTimeoutImpl?: ((id: unknown) => void) | undefined;
}

export interface StreamSnapshot {
  readonly state: StateResponse | null;
  readonly idPattern: RegExp;
  readonly stateAt: number;
  readonly down: boolean;
  readonly downVisible: boolean;
  readonly downCount: number;
  readonly since: number | null;
  readonly heardAt: number;
  readonly tries: number;
  readonly unsupported: boolean;
  readonly chatEvents: number;
  /** Urgent seen marks from a hidden page's chat-only stream (#1301); the whole stream has them in `state`. */
  readonly urgentSeen: Readonly<Record<string, number | null>> | null;
}

export interface StreamStore {
  getSnapshot(): StreamSnapshot;
  subscribe(listener: () => void): () => void;
  open(): void;
  check(): void;
  handleVisibility(visible: boolean): void;
  close(): void;
}

/**
 * Build the Maestro SSE stream URL (`<base>/api/events[?t=TOKEN][&only=chat]`); `chatOnly` is a hidden page's (#1301).
 * Accepts only `PageBase` and `MaestroApiToken | null`.
 */
export function streamUrl(base: PageBase, token: MaestroApiToken | null, chatOnly = false): string {
  if (base !== "" && parseBase(base) !== base) {
    throw new TypeError(`streamStore requires a valid PageBase, got: ${String(base)}`);
  }
  const query = [token ? "t=" + encodeURIComponent(token) : "", chatOnly ? "only=chat" : ""].filter(Boolean);
  return base + "/api/events" + (query.length ? "?" + query.join("&") : "");
}

/** Human-readable disconnect banner for the top bar health notice. */
export function formatStreamDown(
  stateAt: number,
  opts?: {
    readonly hasToken?: boolean | undefined;
    readonly protocol?: string | undefined;
    readonly hasState?: boolean | undefined;
  },
): string {
  const baseLine =
    "not connected: reconnecting" +
    (stateAt ? ", showing what came at " + new Date(stateAt).toLocaleTimeString() : "");
  if (opts?.hasState === false) {
    const needsHint = !opts.hasToken && opts.protocol !== "https:";
    return baseLine + (needsHint ? ": open the URL maestro-ui printed, with its #t= token" : "");
  }
  return baseLine;
}

function defaultEventSourceCtor(): EventSourceConstructor | null {
  return typeof EventSource === "function" ? (EventSource as unknown as EventSourceConstructor) : null;
}

/** SSE stream store over `/api/events` with reconnect backoff, 10 s disconnect grace, and 40 s quiet watchdog. */
export function createStreamStore(config: StreamStoreConfig): StreamStore {
  if (config.base !== "" && parseBase(config.base) !== config.base) {
    throw new TypeError(`streamStore requires a valid PageBase, got: ${String(config.base)}`);
  }
  const base = config.base;
  const now = config.now ?? (() => Date.now());
  const schedule = config.setTimeoutImpl ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
  const cancelTimer =
    config.clearTimeoutImpl ?? ((id: unknown) => clearTimeout(id as ReturnType<typeof setTimeout>));

  let activeEs: EventSourceLike | null = null;
  let retryTimer: unknown = null;
  let graceTimer: unknown = null;
  let visibilityBound = false;
  // Hidden page (#1301): its stream asks for chat only (the urgent title's source), once it has a state to show; the
  // whole stream, whose first event is the current state, comes back when the page is visible.
  let hidden = false;
  let activeChatOnly = false;

  let snapshot: StreamSnapshot = Object.freeze({
    state: null,
    idPattern: buildIdPattern(),
    stateAt: 0,
    down: false,
    downVisible: false,
    downCount: 0,
    since: null,
    heardAt: 0,
    tries: 0,
    unsupported: false,
    chatEvents: 0,
    urgentSeen: null,
  });

  const listeners = new Set<() => void>();

  function emit(patch: Partial<StreamSnapshot>): void {
    snapshot = Object.freeze({ ...snapshot, ...patch });
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function clearRetry(): void {
    if (retryTimer !== null) {
      cancelTimer(retryTimer);
      retryTimer = null;
    }
  }

  function clearGrace(): void {
    if (graceTimer !== null) {
      cancelTimer(graceTimer);
      graceTimer = null;
    }
  }

  function armGrace(): void {
    clearGrace();
    graceTimer = schedule(() => {
      graceTimer = null;
      if (snapshot.down && !snapshot.downVisible) {
        emit({ downVisible: true });
      }
    }, STREAM_DOWN_GRACE_MS);
  }

  function markDown(): void {
    const wasDown = snapshot.down;
    const since = wasDown ? snapshot.since : now();
    if (snapshot.downVisible) {
      clearGrace();
    } else if (graceTimer === null) {
      armGrace();
    }
    emit({
      down: true,
      downVisible: snapshot.downVisible,
      downCount: snapshot.downCount + 1,
      since,
    });
  }

  function heard(es: EventSourceLike, extra?: (t: number) => Partial<StreamSnapshot>): boolean {
    if (es !== activeEs) return false;
    const t = now();
    const wasDown = snapshot.down;
    if (wasDown) {
      clearGrace();
    }
    const extraPatch = extra ? extra(t) : undefined;
    const nextPatch: Partial<StreamSnapshot> = {
      heardAt: t,
      tries: 0,
      ...(wasDown ? { down: false, downVisible: false, since: null } : {}),
      ...extraPatch,
    };
    // Avoid notifying listeners on a routine ping while already healthy (only internal heardAt moves).
    if (!wasDown && !extraPatch) {
      snapshot = Object.freeze({ ...snapshot, ...nextPatch });
      return true;
    }
    emit(nextPatch);
    return true;
  }

  const onVisibilityEvent = (): void => {
    const doc = config.document;
    if (doc) handleVisibility(doc.visibilityState === "visible");
  };

  function bindVisibility(): void {
    if (visibilityBound || !config.document) return;
    config.document.addEventListener("visibilitychange", onVisibilityEvent);
    visibilityBound = true;
  }

  function unbindVisibility(): void {
    if (!visibilityBound || !config.document) return;
    if (typeof config.document.removeEventListener === "function") {
      config.document.removeEventListener("visibilitychange", onVisibilityEvent);
    }
    visibilityBound = false;
  }

  function open(): void {
    if (activeEs) {
      activeEs.close();
      activeEs = null;
    }
    clearRetry();
    snapshot = Object.freeze({ ...snapshot, heardAt: now() });

    const Ctor =
      config.EventSourceImpl !== undefined ? config.EventSourceImpl : defaultEventSourceCtor();
    if (typeof Ctor !== "function") {
      clearGrace();
      emit({ unsupported: true });
      return;
    }
    bindVisibility();

    const chatOnly = hidden && snapshot.state !== null;
    const url = streamUrl(base, config.getToken(), chatOnly);
    const es = new Ctor(url);
    activeEs = es;
    activeChatOnly = chatOnly;

    es.addEventListener("state", (ev) => {
      if (es !== activeEs) return;
      let next: unknown = null;
      try {
        next = typeof ev.data === "string" ? JSON.parse(ev.data) : null;
      } catch {
        next = null;
      }
      if (next && typeof next === "object" && "top" in next && (next as { top?: unknown }).top) {
        const state = next as StateResponse;
        if (state.initiatives != null && !validInitiatives(state.initiatives)) state.initiatives = null;
        // Every linked span shares this pattern. Keep its identity across
        // unrelated state changes so unchanged messages need no link processing.
        const agentNames = Array.isArray(state.agents)
          ? state.agents.filter((a) => a && typeof a === "object" && !("other" in a && a.other)).map((a) => a.nickname)
          : [];
        const pattern = buildIdPattern({ idRepos: state.id_repos, agentNames });
        const idPattern = pattern.source === snapshot.idPattern.source ? snapshot.idPattern : pattern;
        heard(es, (t) => ({ state, stateAt: t, idPattern }));
        // A page loaded hidden took its first state: from now on, chat only until it's visible.
        if (es === activeEs && hidden && !activeChatOnly) open();
      } else {
        heard(es);
      }
    });

    es.addEventListener("chat", () => {
      heard(es, () => ({ chatEvents: snapshot.chatEvents + 1 }));
    });

    es.addEventListener("seen", (ev) => {
      let next: unknown = null;
      try {
        next = typeof ev.data === "string" ? (JSON.parse(ev.data) as { urgent_seen?: unknown }).urgent_seen : null;
      } catch {
        next = null;
      }
      const marks =
        next && typeof next === "object" && !Array.isArray(next) &&
        Object.values(next).every((at) => at === null || typeof at === "number")
          ? (next as Record<string, number | null>)
          : null;
      if (marks) heard(es, () => ({ urgentSeen: marks }));
      else heard(es);
    });

    es.addEventListener("ping", () => {
      heard(es);
    });

    es.addEventListener("error", () => {
      if (es !== activeEs) return;
      const wasDown = snapshot.down;
      // An error while already down with no pending backoff retry means a reconnect attempt failed.
      const reconnectFailed = wasDown && retryTimer === null;
      // CONNECTING (0): browser retries itself. CLOSED (2): browser gave up, so we retry with backoff.
      let nextTries = snapshot.tries;
      if (es.readyState === 2 && retryTimer === null) {
        const wait = STREAM_RETRY_MS[Math.min(snapshot.tries, STREAM_RETRY_MS.length - 1)] ?? 30000;
        nextTries = snapshot.tries + 1;
        retryTimer = schedule(() => {
          retryTimer = null;
          open();
        }, wait);
      }
      const downVisible = snapshot.downVisible || reconnectFailed;
      if (downVisible) {
        clearGrace();
      } else if (graceTimer === null) {
        armGrace();
      }
      const since = wasDown ? snapshot.since : now();
      emit({
        down: true,
        downVisible,
        downCount: snapshot.downCount + 1,
        since,
        tries: nextTries,
      });
    });
  }

  function check(): void {
    if (activeEs && retryTimer === null && now() - snapshot.heardAt > STREAM_QUIET_MS) {
      markDown();
      open();
    }
  }

  function handleVisibility(visible: boolean): void {
    hidden = !visible;
    // A pending backoff retry opens the stream the page's visibility asks for when it fires.
    if (!activeEs || retryTimer !== null) return;
    if (visible && activeChatOnly) open();
    else if (!visible && !activeChatOnly && snapshot.state !== null) open();
    else if (visible) check();
  }

  function close(): void {
    unbindVisibility();
    clearRetry();
    clearGrace();
    if (activeEs) {
      activeEs.close();
      activeEs = null;
    }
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
    open,
    check,
    handleVisibility,
    close,
  };
}
