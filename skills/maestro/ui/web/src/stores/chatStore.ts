import type { ChatEntry, ChatResponse, OutboxEntry, StatusPost } from "../types/chat.ts";
import type { ApiClient } from "../lib/apiClient.ts";
import { UPLOAD_ID_RE } from "../lib/urls.ts";
import { isUrgentEntry, parseEntryAtMs } from "./urgentStore.ts";

export type ChatTab = "chat" | "status";

export interface ChatSnapshot {
  readonly seq: number;
  readonly boot: string | null | undefined;
  readonly sessionId: string | null | undefined;
  readonly byId: ReadonlyMap<string, ChatEntry>;
  readonly order: readonly string[];
  readonly outbox: readonly OutboxEntry[];
  readonly working: boolean;
  /** Trakker's status updates, oldest first (#1665). */
  readonly posts: readonly StatusPost[];
  /** How far the owner has seen each tab, on any device, as newestMark counts. */
  readonly tabSeen: Readonly<Record<ChatTab, number>>;
  readonly unavailable: string | null;
  readonly photoUrls: Readonly<Record<string, string>>;
  readonly shownIds: ReadonlySet<string>;
  readonly loaded: boolean;
  readonly failed: boolean;
  readonly error: string | null;
  /** Bumped when the conversation needs a full rebuild (boot change, unavailable toggle, photo URL relink, shownId toggle). */
  readonly fullRenderSeq: number;
  /** Bumped on incremental conversation updates. */
  readonly updateRenderSeq: number;
  /** Bumped when a chat poll fails so health banner can show the latest error. */
  readonly errorSeq: number;
}

export interface ChatStoreConfig {
  readonly apiClient: ApiClient;
}

export interface ChatStore {
  getSnapshot(): ChatSnapshot;
  subscribe(listener: () => void): () => void;
  /** Single-flight coalescing GET /api/chat poll. */
  poll(): Promise<void>;
  toggleShownId(id: string): void;
  /** The owner has seen a tab up to this mark: saved for every device. */
  markSeen(tab: ChatTab, mark: number): void;
  /** Cancel or dismiss an outbox message, then poll. Returns error text or null. */
  cancel(id: string): Promise<string | null>;
}

/** Chat shows an agent's push only when it's urgent (#1665). */
export function shownInChat(entry: ChatEntry): boolean {
  return entry.kind === "owner" || entry.kind === "reply" || entry.kind === "shell" || isUrgentEntry(entry);
}

/** The newest message in a tab that isn't the owner's own: its time in epoch ms in Chat, its id in Status. 0 with none. */
export function newestMark(chat: Pick<ChatSnapshot, "byId" | "posts">, tab: ChatTab): number {
  if (tab === "status") return chat.posts.at(-1)?.id ?? 0;
  let newest = 0;
  for (const entry of chat.byId.values()) {
    if (entry.kind !== "owner" && shownInChat(entry)) newest = Math.max(newest, parseEntryAtMs(entry.at) ?? 0);
  }
  return newest;
}

/** Extract only valid photo-id -> URL string mappings from a `/api/chat` response. */
export function photoUrlsOf(view: { readonly photo_urls?: unknown } | null | undefined): Record<string, string> {
  const urls =
    view && view.photo_urls && typeof view.photo_urls === "object"
      ? (view.photo_urls as Record<string, unknown>)
      : {};
  const out: Record<string, string> = {};
  for (const id of Object.keys(urls)) {
    if (UPLOAD_ID_RE.test(id) && typeof urls[id] === "string") {
      out[id] = urls[id];
    }
  }
  return out;
}

/** Single-flight chat poller with monotonic `seq` ordering and `boot` change reset. */
export function createChatStore(config: ChatStoreConfig): ChatStore {
  const apiClient = config.apiClient;

  let seq = 0;
  let boot: string | null | undefined = null;
  let sessionId: string | null | undefined;
  let byId = new Map<string, ChatEntry>();
  let order: readonly string[] = [];
  let outbox: readonly OutboxEntry[] = [];
  let working = false;
  let posts: readonly StatusPost[] = [];
  let tabSeen: Readonly<Record<ChatTab, number>> = { chat: 0, status: 0 };
  let savingSeen = false;
  let unavailable: string | null = null;
  let photoUrls: Record<string, string> = {};
  let shownIds = new Set<string>();
  let loaded = false;
  let failed = false;
  let error: string | null = null;
  let fullRenderSeq = 0;
  let updateRenderSeq = 0;
  let errorSeq = 0;

  let chatBusy: Promise<void> | null = null;
  let chatAgain = false;
  let awaitingBootSync = false;

  const listeners = new Set<() => void>();

  function buildSnapshot(): ChatSnapshot {
    return Object.freeze({
      seq,
      boot,
      sessionId,
      byId,
      order,
      outbox,
      working,
      posts,
      tabSeen,
      unavailable,
      photoUrls,
      shownIds,
      loaded,
      failed,
      error,
      fullRenderSeq,
      updateRenderSeq,
      errorSeq,
    });
  }

  let snapshot: ChatSnapshot = buildSnapshot();

  function emit(): void {
    snapshot = buildSnapshot();
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function applyStatus(view: ChatResponse): void {
    const last = posts.at(-1)?.id ?? 0;
    const added = (Array.isArray(view.posts) ? view.posts : []).filter((post) => post.id > last);
    const saved = { chat: view.tab_seen?.chat ?? 0, status: view.tab_seen?.status ?? 0 };
    const seen = { chat: Math.max(tabSeen.chat, saved.chat), status: Math.max(tabSeen.status, saved.status) };
    if (added.length || seen.chat !== tabSeen.chat || seen.status !== tabSeen.status) {
      if (added.length) posts = [...posts, ...added];
      tabSeen = seen;
      emit();
    }
    // A mark whose save failed goes again with the next read.
    if (!savingSeen) for (const tab of ["chat", "status"] as const) if (tabSeen[tab] > saved[tab]) void saveSeen(tab);
  }

  async function saveSeen(tab: ChatTab): Promise<void> {
    savingSeen = true;
    try {
      await apiClient.request("/api/chat/seen", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tab, mark: tabSeen[tab] }),
      });
    } catch {
      // The next read tries again.
    } finally {
      savingSeen = false;
    }
  }

  function markSeen(tab: ChatTab, mark: number): void {
    if (mark <= tabSeen[tab]) return;
    tabSeen = { ...tabSeen, [tab]: mark };
    emit();
    void saveSeen(tab);
  }

  async function pollOnce(): Promise<void> {
    try {
      const asked = seq;
      const lastPost = posts.at(-1)?.id;
      const view = await apiClient.request<ChatResponse>(
        "/api/chat?after=" + asked + "&boot=" + encodeURIComponent(boot || "") +
          (lastPost ? "&posts=" + lastPost : ""),
      );
      const recovered = failed;
      const firstLoad = !loaded;
      loaded = true;
      failed = false;
      error = null;
      applyStatus(view);

      const bootChanged = Boolean(boot && view.boot !== boot);
      if (bootChanged) {
        // #1252: a restarted server numbers from scratch. Keep showing the existing chat while reconnecting
        // instead of blanking the pane, then swap atomically once the restarted server's snapshot arrives.
        boot = view.boot;
        seq = 0;
        awaitingBootSync = true;
        if (view.loading && order.length > 0) {
          const nextOutbox = Array.isArray(view.outbox) ? view.outbox : [];
          const nextWorking = Boolean(view.working);
          const metaChanged =
            JSON.stringify(nextOutbox) !== JSON.stringify(outbox) || nextWorking !== working;
          outbox = nextOutbox;
          working = nextWorking;
          if (recovered || metaChanged) emit();
          return;
        }
        if (asked !== 0) {
          chatAgain = true;
          if (recovered) emit();
          return;
        }
      } else if (!boot) {
        boot = view.boot;
      }

      if (awaitingBootSync && view.loading && order.length > 0) {
        const nextOutbox = Array.isArray(view.outbox) ? view.outbox : [];
        const nextWorking = Boolean(view.working);
        const metaChanged =
          JSON.stringify(nextOutbox) !== JSON.stringify(outbox) || nextWorking !== working;
        outbox = nextOutbox;
        working = nextWorking;
        if (recovered || metaChanged) emit();
        return;
      }

      const completingBootSync = awaitingBootSync;
      const switchedSession = view.session_id !== undefined && view.session_id !== sessionId;
      if (switchedSession) sessionId = view.session_id;

      if (view.unavailable) {
        awaitingBootSync = false;
        // bin/maestro changed: the server shows no rows at all. Start over from a full read once it's back.
        const nextOutbox = Array.isArray(view.outbox) ? view.outbox : [];
        const nextWorking = Boolean(view.working);
        const changed =
          switchedSession || unavailable !== view.unavailable ||
          asked !== 0 ||
          JSON.stringify(nextOutbox) !== JSON.stringify(outbox) ||
          nextWorking !== working;
        seq = 0;
        byId = new Map();
        order = [];
        unavailable = view.unavailable;
        outbox = nextOutbox;
        working = nextWorking;
        photoUrls = photoUrlsOf(view);
        if (changed) {
          fullRenderSeq += 1;
          emit();
        } else if (recovered) {
          emit();
        }
        return;
      }

      if (unavailable) {
        unavailable = null;
        fullRenderSeq += 1;
        emit();
      }

      if (typeof view.seq !== "number" || view.seq < seq) {
        if (switchedSession || recovered || firstLoad) emit();
        return; // stale: applied state is newer
      }

      const nextOrder = Array.isArray(view.order) ? view.order : [];
      const nextEntries = Array.isArray(view.entries) ? view.entries : [];
      const nextOutbox = Array.isArray(view.outbox) ? view.outbox : [];
      const nextWorking = Boolean(view.working);

      const orderChanged = JSON.stringify(nextOrder) !== JSON.stringify(order);
      const nextById = completingBootSync ? new Map<string, ChatEntry>() : new Map(byId);
      for (const e of nextEntries) {
        nextById.set(e.id, e);
      }
      const keep = new Set(nextOrder);
      for (const id of Array.from(nextById.keys())) {
        if (!keep.has(id)) nextById.delete(id);
      }

      const urls = photoUrlsOf(view);
      const relink = JSON.stringify(urls) !== JSON.stringify(photoUrls);
      const changed =
        completingBootSync ||
        switchedSession || orderChanged ||
        nextEntries.length > 0 ||
        view.seq !== seq ||
        JSON.stringify(nextOutbox) !== JSON.stringify(outbox) ||
        nextWorking !== working ||
        relink;

      awaitingBootSync = false;
      byId = nextById;
      order = nextOrder;
      seq = view.seq;
      outbox = nextOutbox;
      working = nextWorking;
      photoUrls = urls;

      if (relink || completingBootSync) {
        fullRenderSeq += 1;
        emit();
      } else if (changed) {
        updateRenderSeq += 1;
        emit();
      } else if (recovered || firstLoad) {
        emit();
      }
    } catch (e) {
      failed = true;
      error = e instanceof Error ? e.message : String(e);
      errorSeq += 1;
      emit();
    }
  }

  function poll(): Promise<void> {
    if (chatBusy) {
      chatAgain = true;
      return chatBusy;
    }
    chatBusy = (async () => {
      do {
        chatAgain = false;
        await pollOnce();
      } while (chatAgain);
    })().finally(() => {
      chatBusy = null;
    });
    return chatBusy;
  }

  function toggleShownId(id: string): void {
    const next = new Set(shownIds);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    shownIds = next;
    fullRenderSeq += 1;
    emit();
  }

  async function cancel(id: string): Promise<string | null> {
    let errMsg: string | null = null;
    try {
      await apiClient.request("/api/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id }),
      });
    } catch (e) {
      errMsg = e instanceof Error ? e.message : String(e);
    }
    void poll();
    return errMsg;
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
    poll,
    toggleShownId,
    markSeen,
    cancel,
  };
}
