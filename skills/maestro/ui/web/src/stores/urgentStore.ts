import type { ApiClient } from "../lib/apiClient.ts";
import { scrollBehavior } from "../lib/motion.ts";
import type { ChatEntry } from "../types/chat.ts";

export const SEEN_PREFIX = "maestro-ui-urgent-seen:";
export const OLD_SEEN_KEY = "maestro-ui-urgent-seen";
export const DWELL_MS = 1000;
export const FLASH_MS = 2000;
export const BACKLOG_WINDOW_MS = 24 * 3600 * 1000;

export interface UrgentStorageLike {
  readonly length: number;
  key(index: number): string | null;
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

export interface UrgentNodeLike {
  className: string;
  scrollIntoView?(options?: ScrollIntoViewOptions): void;
}

export interface IntersectionEntryLike {
  readonly target: unknown;
  readonly isIntersecting: boolean;
  readonly intersectionRatio: number;
}

export interface IntersectionObserverLike {
  observe(target: unknown): void;
  unobserve?(target: unknown): void;
  disconnect(): void;
}

export type IntersectionObserverCtor = new (
  callback: (entries: readonly IntersectionEntryLike[], observer: IntersectionObserverLike) => void,
  options?: { readonly root: null; readonly threshold: readonly number[] },
) => IntersectionObserverLike;

export interface UrgentChatSource {
  readonly order: readonly string[];
  readonly byId: ReadonlyMap<string, ChatEntry>;
}

export interface UrgentSnapshot {
  readonly unseenIds: readonly string[];
  readonly unseenCount: number;
  readonly title: string;
  readonly flashId: string | null;
  readonly seenCount: number;
}

export interface UrgentStoreConfig {
  readonly getChat: () => UrgentChatSource;
  readonly isTabVisible?: (() => boolean) | undefined;
  readonly isCovered?: (() => boolean) | undefined;
  readonly storage?: UrgentStorageLike | null | undefined;
  readonly apiClient?: ApiClient | null | undefined;
  readonly IntersectionObserverImpl?: IntersectionObserverCtor | null | undefined;
  readonly now?: (() => number) | undefined;
  readonly setTimeoutImpl?: ((fn: () => void, ms: number) => unknown) | undefined;
  readonly clearTimeoutImpl?: ((id: unknown) => void) | undefined;
  readonly prefersReducedMotion?: (() => boolean) | undefined;
}

export interface UrgentStore {
  getSnapshot(): UrgentSnapshot;
  subscribe(listener: () => void): () => void;
  /** Migrate single-key seen storage and prune marks older than the load-time backlog cutoff. */
  init(): void;
  syncNodes(nodes: ReadonlyMap<string, UrgentNodeLike>): void;
  refresh(): void;
  handleVisibility(visible: boolean): void;
  handleCoverageChange(covered: boolean): void;
  /** Merge server-persisted seen marks and migrate legacy localStorage marks once (#925). */
  applyServerSeen(seenMap: Readonly<Record<string, number | null>> | null | undefined): void;
  handleStorageEvent(key: string | null): void;
  jumpToOldest(): void;
  dispose(): void;
}

export function isUrgentEntry(e: ChatEntry | null | undefined): boolean {
  return Boolean(e && e.kind === "push" && e.push === "urgent");
}

export function parseEntryAtMs(iso: unknown): number | null {
  const t = typeof iso === "string" ? new Date(iso).getTime() : NaN;
  return Number.isNaN(t) ? null : t;
}

function defaultStorage(): UrgentStorageLike | null {
  try {
    return typeof localStorage !== "undefined" ? localStorage : null;
  } catch {
    return null;
  }
}

function defaultTabVisible(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "visible";
}

function defaultIntersectionObserverCtor(): IntersectionObserverCtor | null {
  return typeof IntersectionObserver === "function"
    ? (IntersectionObserver as unknown as IntersectionObserverCtor)
    : null;
}

/** Tracks unseen urgent pushes across tabs using a 1 s visible dwell and a load-time 24 h backlog cutoff. */
export function createUrgentStore(config: UrgentStoreConfig): UrgentStore {
  const now = config.now ?? (() => Date.now());
  const schedule = config.setTimeoutImpl ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
  const cancelTimer =
    config.clearTimeoutImpl ?? ((id: unknown) => clearTimeout(id as ReturnType<typeof setTimeout>));
  const isTabVisible = config.isTabVisible ?? defaultTabVisible;
  const isCovered = config.isCovered ?? (() => false);

  const backlogBefore = now() - BACKLOG_WINDOW_MS;

  const seen = new Map<string, number | null>();
  const pendingSeen = new Map<string, number | null>();
  const pendingLegacyKeys = new Map<string, string>();
  const pendingOldKeyIds = new Set<string>();
  let oldKeyCanDelete = false;
  let flushingSeen = false;
  const visible = new Set<string>();
  const timers = new Map<string, unknown>();
  let nodes = new Map<string, UrgentNodeLike>();
  let targetToId = new Map<unknown, string>();
  let observer: IntersectionObserverLike | null = null;
  let flashId: string | null = null;
  let flashTimer: unknown = null;
  let serverSeenKnown = false;
  let lastServerSeenIds = new Set<string>();

  const listeners = new Set<() => void>();

  function getStorage(): UrgentStorageLike | null {
    return config.storage !== undefined ? config.storage : defaultStorage();
  }

  function computeUnseenIds(): string[] {
    const { order, byId } = config.getChat();
    const out: string[] = [];
    for (const id of order) {
      const e = byId.get(id);
      if (!isUrgentEntry(e) || seen.has(id)) continue;
      const at = parseEntryAtMs(e?.at);
      if (at !== null && at < backlogBefore) continue;
      out.push(id);
    }
    return out;
  }

  function buildSnapshot(): UrgentSnapshot {
    const unseenIds = computeUnseenIds();
    const unseenCount = unseenIds.length;
    return Object.freeze({
      unseenIds: Object.freeze(unseenIds),
      unseenCount,
      title: unseenCount > 0 ? "(" + unseenCount + ") Maestro" : "Maestro",
      flashId,
      seenCount: seen.size,
    });
  }

  let snapshot: UrgentSnapshot = buildSnapshot();

  function emit(): void {
    snapshot = buildSnapshot();
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function writeSeen(id: string, at: number | null): void {
    try {
      const st = getStorage();
      st?.setItem(SEEN_PREFIX + id, at === null ? "" : String(at));
    } catch {
      /* kept in memory for this tab */
    }
  }

  function migrateSeen(): void {
    let data: unknown = null;
    try {
      const st = getStorage();
      if (!st) return;
      const raw = st.getItem(OLD_SEEN_KEY);
      if (raw === null) return;
      data = JSON.parse(raw);
    } catch {
      data = null;
    }
    if (
      data &&
      typeof data === "object" &&
      (data as { v?: unknown }).v === 1 &&
      (data as { seen?: unknown }).seen &&
      typeof (data as { seen?: unknown }).seen === "object" &&
      !Array.isArray((data as { seen?: unknown }).seen)
    ) {
      const seenObj = (data as { seen: Record<string, unknown> }).seen;
      for (const id of Object.keys(seenObj)) {
        writeSeen(id, typeof seenObj[id] === "number" ? (seenObj[id] as number) : null);
      }
    }
    try {
      getStorage()?.removeItem(OLD_SEEN_KEY);
    } catch {
      /* tried again on the next load */
    }
  }

  function readSeen(prune: boolean): void {
    const old: string[] = [];
    try {
      const st = getStorage();
      if (!st) return;
      const keys: Array<string | null> = [];
      for (let i = 0; i < st.length; i++) keys.push(st.key(i));
      for (const key of keys) {
        if (typeof key !== "string" || !key.startsWith(SEEN_PREFIX)) continue;
        const raw = st.getItem(key);
        const at = raw === null || raw === "" || !Number.isFinite(Number(raw)) ? null : Number(raw);
        if (prune && at !== null && at < backlogBefore) {
          old.push(key);
          continue;
        }
        const id = key.slice(SEEN_PREFIX.length);
        if (!seen.has(id)) seen.set(id, at);
      }
    } catch {
      return;
    }
    for (const key of old) {
      try {
        getStorage()?.removeItem(key);
      } catch {
        /* stays until a later load */
      }
    }
  }

  function stopDwell(id: string): void {
    if (!timers.has(id)) return;
    cancelTimer(timers.get(id));
    timers.delete(id);
  }

  function stopAllDwell(): void {
    for (const id of Array.from(timers.keys())) {
      stopDwell(id);
    }
  }

  function postSeen(entries: ReadonlyArray<{ readonly id: string; readonly at: number | null }>): Promise<boolean> {
    if (!config.apiClient || entries.length === 0) return Promise.resolve(true);
    return config.apiClient
      .request("/api/urgent/seen", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ entries }),
      })
      .then(() => true)
      .catch(() => false);
  }

  function removeStorageKey(key: string): void {
    try {
      getStorage()?.removeItem(key);
    } catch {
      /* ignore */
    }
  }

  function clearConfirmedLegacy(id: string): void {
    const key = pendingLegacyKeys.get(id);
    if (key !== undefined) {
      pendingLegacyKeys.delete(id);
      removeStorageKey(key);
    }
    if (pendingOldKeyIds.delete(id) && pendingOldKeyIds.size === 0 && oldKeyCanDelete) {
      oldKeyCanDelete = false;
      removeStorageKey(OLD_SEEN_KEY);
    }
  }

  function flushPendingSeen(): void {
    if (!config.apiClient || flushingSeen || pendingSeen.size === 0) return;
    flushingSeen = true;
    const batch = Array.from(pendingSeen.entries())
      .slice(0, 200)
      .map(([id, at]) => ({ id, at }));
    void postSeen(batch).then((ok) => {
      flushingSeen = false;
      if (ok) {
        for (const item of batch) {
          pendingSeen.delete(item.id);
          lastServerSeenIds.add(item.id);
          clearConfirmedLegacy(item.id);
        }
        if (pendingSeen.size > 0) flushPendingSeen();
      }
    });
  }

  function migrateMatchingLegacy(): boolean {
    if (!config.apiClient || !serverSeenKnown) return false;
    const { byId } = config.getChat();
    let changed = false;
    let queued = false;
    try {
      const st = getStorage();
      if (!st) return false;

      // Legacy v1 blob (`maestro-ui-urgent-seen`): only upload entries that belong to this project's chat.
      const rawOld = st.getItem(OLD_SEEN_KEY);
      if (rawOld !== null) {
        let parsed: unknown = null;
        try {
          parsed = JSON.parse(rawOld);
        } catch {
          parsed = null;
        }
        if (
          parsed &&
          typeof parsed === "object" &&
          (parsed as { v?: unknown }).v === 1 &&
          (parsed as { seen?: unknown }).seen &&
          typeof (parsed as { seen?: unknown }).seen === "object" &&
          !Array.isArray((parsed as { seen?: unknown }).seen)
        ) {
          const obj = (parsed as { seen: Record<string, unknown> }).seen;
          let hasUnmatchedActive = false;
          for (const id of Object.keys(obj)) {
            const at = typeof obj[id] === "number" && Number.isFinite(obj[id] as number) ? (obj[id] as number) : null;
            if (at !== null && at < backlogBefore) continue;
            if (!byId.has(id)) {
              hasUnmatchedActive = true;
              continue;
            }
            if (!seen.has(id)) {
              seen.set(id, at);
              stopDwell(id);
              changed = true;
            }
            if (!lastServerSeenIds.has(id)) {
              pendingSeen.set(id, at);
              pendingOldKeyIds.add(id);
              queued = true;
            }
          }
          oldKeyCanDelete = !hasUnmatchedActive;
          if (oldKeyCanDelete && pendingOldKeyIds.size === 0) {
            oldKeyCanDelete = false;
            removeStorageKey(OLD_SEEN_KEY);
          }
        } else {
          removeStorageKey(OLD_SEEN_KEY);
        }
      }

      // Per-entry legacy keys (`maestro-ui-urgent-seen:<id>`): prune expired keys and migrate only this project's chat entries.
      const keys: Array<string | null> = [];
      for (let i = 0; i < st.length; i++) keys.push(st.key(i));
      for (const key of keys) {
        if (typeof key !== "string" || !key.startsWith(SEEN_PREFIX)) continue;
        const id = key.slice(SEEN_PREFIX.length);
        const raw = st.getItem(key);
        const at = raw === null || raw === "" || !Number.isFinite(Number(raw)) ? null : Number(raw);
        if (!id || (at !== null && at < backlogBefore)) {
          removeStorageKey(key);
          continue;
        }
        if (!byId.has(id)) continue;
        if (!seen.has(id)) {
          seen.set(id, at);
          stopDwell(id);
          changed = true;
        }
        if (lastServerSeenIds.has(id)) {
          removeStorageKey(key);
        } else {
          pendingSeen.set(id, at);
          pendingLegacyKeys.set(id, key);
          queued = true;
        }
      }
    } catch {
      /* ignore storage errors */
    }
    if (queued) flushPendingSeen();
    return changed;
  }

  function markSeen(id: string): void {
    if (seen.has(id)) return;
    const e = config.getChat().byId.get(id);
    const at = e ? parseEntryAtMs(e.at) : null;
    seen.set(id, at);
    if (config.apiClient) {
      pendingSeen.set(id, at);
      flushPendingSeen();
    } else {
      writeSeen(id, at);
    }
    emit();
  }

  function armDwell(): void {
    if (!isTabVisible() || isCovered()) return;
    for (const id of visible) {
      if (timers.has(id) || seen.has(id)) continue;
      timers.set(
        id,
        schedule(() => {
          timers.delete(id);
          markSeen(id);
        }, DWELL_MS),
      );
    }
  }

  function onIntersect(entries: readonly IntersectionEntryLike[]): void {
    for (const en of entries) {
      const id = targetToId.get(en.target);
      if (id === undefined) continue;
      if (en.isIntersecting && en.intersectionRatio >= 0.5) {
        visible.add(id);
      } else {
        visible.delete(id);
        stopDwell(id);
      }
    }
    armDwell();
  }

  function unflashInternal(): void {
    if (flashTimer !== null) {
      cancelTimer(flashTimer);
      flashTimer = null;
    }
    const node = flashId === null ? null : nodes.get(flashId) ?? null;
    if (node) {
      node.className = node.className.replace(/ flash\b/g, "");
    }
    flashId = null;
  }

  function init(): void {
    if (!config.apiClient) {
      migrateSeen();
      readSeen(true);
    }
    emit();
  }

  function applyServerSeen(seenMap: Readonly<Record<string, number | null>> | null | undefined): void {
    let changed = false;
    serverSeenKnown = true;
    lastServerSeenIds = new Set(seenMap && typeof seenMap === "object" ? Object.keys(seenMap) : []);
    if (seenMap && typeof seenMap === "object") {
      for (const [id, rawAt] of Object.entries(seenMap)) {
        pendingSeen.delete(id);
        clearConfirmedLegacy(id);
        const at = typeof rawAt === "number" && Number.isFinite(rawAt) ? rawAt : null;
        if (at !== null && at < backlogBefore) continue;
        if (!seen.has(id)) {
          seen.set(id, at);
          stopDwell(id);
          changed = true;
        }
      }
    }
    if (migrateMatchingLegacy()) changed = true;
    if (changed) emit();
    if (config.apiClient && pendingSeen.size > 0) flushPendingSeen();
  }

  function syncNodes(nextNodes: ReadonlyMap<string, UrgentNodeLike>): void {
    migrateMatchingLegacy();
    nodes = new Map(nextNodes);
    for (const id of Array.from(visible)) {
      if (!nodes.has(id)) visible.delete(id);
    }
    for (const id of Array.from(timers.keys())) {
      if (!visible.has(id)) stopDwell(id);
    }

    const IOCtor =
      config.IntersectionObserverImpl !== undefined
        ? config.IntersectionObserverImpl
        : defaultIntersectionObserverCtor();
    if (typeof IOCtor === "function") {
      if (!observer) observer = new IOCtor(onIntersect, { root: null, threshold: [0.5] });
      observer.disconnect();
      targetToId = new Map();
      for (const [id, node] of nodes) {
        if (seen.has(id)) continue;
        targetToId.set(node, id);
        observer.observe(node);
      }
    }
    emit();
  }

  function refresh(): void {
    migrateMatchingLegacy();
    emit();
  }

  function handleVisibility(tabVisible: boolean): void {
    if (tabVisible) {
      armDwell();
      if (config.apiClient && pendingSeen.size > 0) flushPendingSeen();
      return;
    }
    stopAllDwell();
  }

  function handleCoverageChange(covered: boolean): void {
    if (covered) {
      stopAllDwell();
    } else {
      armDwell();
    }
  }

  function handleStorageEvent(key: string | null): void {
    if (key === null || (typeof key === "string" && key.startsWith(SEEN_PREFIX))) {
      readSeen(false);
      emit();
    }
  }

  function jumpToOldest(): void {
    const id = computeUnseenIds()[0];
    if (id === undefined) return;
    const node = nodes.get(id) ?? null;
    if (!node) return;
    node.scrollIntoView?.({
      block: "center",
      behavior: scrollBehavior(config.prefersReducedMotion ? config.prefersReducedMotion() : undefined),
    });
    unflashInternal();
    flashId = id;
    node.className += " flash";
    flashTimer = schedule(() => {
      unflashInternal();
      emit();
    }, FLASH_MS);
    emit();
  }

  function dispose(): void {
    stopAllDwell();
    unflashInternal();
    if (observer) {
      observer.disconnect();
      observer = null;
    }
    listeners.clear();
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
    init,
    syncNodes,
    refresh,
    handleVisibility,
    handleCoverageChange,
    applyServerSeen,
    handleStorageEvent,
    jumpToOldest,
    dispose,
  };
}
