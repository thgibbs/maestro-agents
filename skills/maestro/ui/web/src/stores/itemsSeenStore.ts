import type { OpenItem } from "../types/api.ts";

/** Per-page, per-project marks for the open items (#1248) and approvals (#1655) this browser has already shown. */
export const ITEMS_SEEN_PREFIX = "maestro-ui-items-seen:";
/** The newest marks kept: far more than wait at once, so only long settled ones drop out. */
export const ITEMS_SEEN_MAX = 500;

export interface ItemsSeenStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

/** A new revision of an item is a new thing to see. */
export function itemKey(item: Pick<OpenItem, "id" | "revision">): string {
  return item.revision ? item.id + "@" + item.revision : item.id;
}

export function createItemsSeenStore(storage: () => ItemsSeenStorage | null) {
  const listeners = new Set<() => void>();
  const cache = new Map<string, ReadonlySet<string>>();

  function read(scope: string): ReadonlySet<string> {
    let seen = cache.get(scope);
    if (!seen) {
      let keys: string[] = [];
      try {
        const value: unknown = JSON.parse(storage()?.getItem(ITEMS_SEEN_PREFIX + scope) ?? "[]");
        if (Array.isArray(value)) keys = value.filter((key): key is string => typeof key === "string");
      } catch {
        // Unreadable marks: everything open counts as unseen.
      }
      seen = new Set(keys);
      cache.set(scope, seen);
    }
    return seen;
  }

  /** These are on screen now. Older marks stay, so what leaves a list and comes back unchanged isn't new. */
  function mark(scope: string, keys: readonly string[]): void {
    const seen = read(scope);
    if (keys.every((key) => seen.has(key))) return;
    const next = new Set([...new Set([...keys, ...seen])].slice(0, ITEMS_SEEN_MAX));
    cache.set(scope, next);
    try {
      storage()?.setItem(ITEMS_SEEN_PREFIX + scope, JSON.stringify([...next]));
    } catch {
      // Storage disabled or full: keep the marks for this tab.
    }
    for (const listener of Array.from(listeners)) listener();
  }

  return {
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    read,
    mark,
  };
}
