import { createAnswerStore } from "./answerStore.ts";
import { createItemsSeenStore } from "./itemsSeenStore.ts";
import type { ChatTab } from "./chatStore.ts";
import type { PageBase } from "../types/branded.ts";

export const SELECT_KEY = "maestro-ui-selected";
export const PHONE_MEDIA_QUERY = "(max-width: 600px)";

/** Exact Escape close priority order from top overlay down to phone drawer. */
export const ESCAPE_LEVELS = [
  "lightbox",
  "idpop",
  "pop",
  "wpop",
  "reqpop",
  "settingspop",
  "toolpop",
  "lastsaid",
  "unblock",
  "detail",
  "drawer",
] as const;

export type EscapeLevel = (typeof ESCAPE_LEVELS)[number];
export type LeftPaneTab = "initiatives" | "agents" | "approvals" | "waits" | "open-items";
export type PageView = "console" | "stats";

export function parseViewFromHash(hash: string | null | undefined): PageView {
  if (typeof hash !== "string") return "console";
  const body = hash.replace(/^#/, "");
  const parts = body.split("&");
  return parts.some((p) => p === "stats" || p.startsWith("stats?")) ? "stats" : "console";
}

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface MediaQueryListLike {
  readonly matches: boolean;
  addEventListener?(type: string, listener: (ev?: unknown) => void): void;
  removeEventListener?(type: string, listener: (ev?: unknown) => void): void;
}

export interface VisualViewportLike {
  readonly scale: number;
  readonly height: number;
  readonly offsetTop: number;
  addEventListener?(type: string, listener: () => void): void;
  removeEventListener?(type: string, listener: () => void): void;
}

export interface RootElementLike {
  readonly style: {
    setProperty(name: string, value: string): void;
    removeProperty(name: string): void;
  };
  readonly classList: {
    add(token: string): void;
    remove(token: string): void;
  };
}

export interface ViewportPinState {
  readonly pinned: boolean;
  readonly height: number | null;
  readonly offsetTop: number | null;
}

export interface EscapeStackHandlers {
  readonly isLightboxOpen?: (() => boolean) | undefined;
  readonly closeLightbox?: (() => void) | undefined;
  readonly isIdPopOpen?: (() => boolean) | undefined;
  readonly closeIdPop?: (() => void) | undefined;
  readonly isPrPopOpen?: (() => boolean) | undefined;
  readonly closePrPop?: (() => void) | undefined;
  readonly isWritePopOpen?: (() => boolean) | undefined;
  readonly closeWritePop?: (() => void) | undefined;
  readonly isRequestPopOpen?: (() => boolean) | undefined;
  readonly closeRequestPop?: (() => void) | undefined;
  readonly isSettingsPopOpen?: (() => boolean) | undefined;
  readonly closeSettingsPop?: (() => void) | undefined;
  readonly isToolPopOpen?: (() => boolean) | undefined;
  readonly closeToolPop?: (() => void) | undefined;
  readonly isLastSaidPopOpen?: (() => boolean) | undefined;
  readonly closeLastSaidPop?: (() => void) | undefined;
  readonly backToDrawer?: (() => void) | undefined;
  readonly closeDetail?: (() => void) | undefined;
  readonly closeDrawer?: (() => void) | undefined;
}

export interface UiSnapshot {
  readonly view: PageView;
  readonly initiative: string | null;
  readonly tabletChat: boolean;
  /** Which of the chat pane's tabs is open (#1665). */
  readonly chatTab: ChatTab;
  readonly initiativeKeys: readonly string[];
  readonly selected: string | null;
  readonly drawer: boolean;
  readonly detail: boolean;
  readonly pane: LeftPaneTab;
  readonly openItem: string | null;
  readonly wait: string | null;
  readonly isPhone: boolean;
  readonly chatCovered: boolean;
  /** On a phone, what a link in the chat opened over it, until the detail closes: its Back returns to the chat. */
  readonly chatLink: "engagement" | "pane" | null;
  readonly pageClass: string;
  readonly viewport: ViewportPinState;
  /** Bumped when phone drawer/detail state changes or breakpoint crosses. */
  readonly phoneSyncSeq: number;
  /** Bumped when crossing the phone/desktop `matchMedia` breakpoint. */
  readonly breakpointSeq: number;
  /** Bumped when the initiative filter changes. */
  readonly filterSeq: number;
}

export interface UiStoreConfig {
  readonly base: PageBase;
  readonly storage?: StorageLike | null | undefined;
  readonly matchMedia?: ((query: string) => MediaQueryListLike) | null | undefined;
  readonly getVisualViewport?: (() => VisualViewportLike | null) | undefined;
  readonly getRootElement?: (() => RootElementLike | null) | undefined;
  /**
   * Called around applying `--vvh` / `--vvtop` / `.vv` so the view layer can check
   * bottom-scroll stickiness before the CSS variables change and re-stick after.
   */
  readonly onViewportChange?: ((apply: () => void, next: ViewportPinState) => void) | undefined;
  readonly onPhoneSync?: ((snap: UiSnapshot) => void) | undefined;
  readonly onBeforeCloseDetail?: (() => void) | undefined;
  readonly escapeHandlers?: EscapeStackHandlers | undefined;
  readonly getHash?: (() => string) | undefined;
  readonly setHash?: ((hash: string) => void) | undefined;
  readonly pushHistory?: ((state: unknown, hash: string) => void) | undefined;
  readonly replaceHistoryState?: ((state: unknown, hash?: string) => void) | undefined;
  readonly getHistoryState?: (() => unknown) | undefined;
}

export interface UiStore {
  readonly answers: ReturnType<typeof createAnswerStore>;
  readonly itemsSeen: ReturnType<typeof createItemsSeenStore>;
  getSnapshot(): UiSnapshot;
  subscribe(listener: () => void): () => void;
  /** Attach `matchMedia` and `visualViewport` listeners and run initial `fitViewport()`. Returns detach fn. */
  init(): () => void;
  isPhone(): boolean;
  chatCovered(): boolean;
  pageClass(): string;
  setInitiatives(keys: readonly string[]): void;
  startInitiatives(): void;
  startListLink(): void;
  /** Showing the chat opens its Chat tab: what asks for it fills the message box or points at a message. */
  showTabletChat(show: boolean): void;
  pickChatTab(tab: ChatTab): void;
  openInitiative(slug: string): void;
  backInitiative(): void;
  selectAgentRow(sid: string): void;
  selectAgentByName(sid: string, hiddenByFilter: boolean): void;
  /** Reconcile selection against visible pickable agent ids without writing fallback selection to storage. */
  reconcileVisibleAgents(pickableIds: readonly (string | null)[]): { selectionChanged: boolean; closedDetail: boolean };
  reconcileOpenWait(ids: readonly string[]): void;
  openWait(id: string): void;
  openQueueItem(id: string): void;
  markChatLink(kind: "engagement" | "pane"): void;
  /** Switch left pane tab. */
  pickPane(pane: LeftPaneTab): void;
  /** The top bar's open items pill: the console with Open items in the left pane, in the drawer on a phone. */
  showOpenItems(): void;
  setView(view: PageView): void;
  syncViewFromHash(hash?: string): void;
  openDrawer(): void;
  closeDrawer(): void;
  toggleDrawer(): void;
  openDetailOverlay(): void;
  closeDetail(): void;
  closePhoneOverlays(): void;
  backToDrawer(): void;
  handleBreakpointChange(): void;
  /** Sync `--vvh`, `--vvtop`, and `.vv` on `<html>` with `window.visualViewport`. */
  fitViewport(): boolean;
  handleEscape(overrides?: EscapeStackHandlers): EscapeLevel | null;
  handleKeydown(
    ev: { readonly key?: string | undefined; readonly isComposing?: boolean | undefined; readonly keyCode?: number | undefined } | null | undefined,
    overrides?: EscapeStackHandlers,
  ): EscapeLevel | null;
  setUnblockCloseHandler(handler: (() => void) | null): void;
}

/** Parse comma-joined filter keys from storage, deduplicating while preserving order. */
export function parseChosen(value: string | null | undefined): string[] {
  return typeof value === "string" && value ? Array.from(new Set(value.split(",").filter(Boolean))) : [];
}

function defaultStorage(): StorageLike | null {
  try {
    return typeof localStorage !== "undefined" ? localStorage : null;
  } catch {
    return null;
  }
}

function defaultMatchMedia(query: string): MediaQueryListLike | null {
  if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
    return window.matchMedia(query);
  }
  return null;
}

function defaultVisualViewport(): VisualViewportLike | null {
  if (typeof window !== "undefined" && window.visualViewport) {
    return window.visualViewport;
  }
  return null;
}

function defaultRootElement(): RootElementLike | null {
  if (typeof document !== "undefined" && document.documentElement) {
    return document.documentElement as unknown as RootElementLike;
  }
  return null;
}

/**
 * Framework-agnostic navigation, initiative filter, phone layout, Escape stack,
 * and iOS `visualViewport` store.
 */
export function createUiStore(config: UiStoreConfig): UiStore {
  function getStorage(): StorageLike | null {
    return config.storage !== undefined ? config.storage : defaultStorage();
  }

  function readStorage(key: string): string | null {
    try {
      const storage = getStorage();
      return storage ? storage.getItem(key) : null;
    } catch {
      return null;
    }
  }

  function writeStorage(key: string, value: string): void {
    try {
      const storage = getStorage();
      if (storage) storage.setItem(key, value);
    } catch {
      // Storage disabled or full: keep in memory for this tab.
    }
  }

  function queryMedia(): MediaQueryListLike | null {
    if (config.matchMedia !== undefined) {
      return config.matchMedia ? config.matchMedia(PHONE_MEDIA_QUERY) : null;
    }
    return defaultMatchMedia(PHONE_MEDIA_QUERY);
  }

  function isPhone(): boolean {
    const mq = queryMedia();
    return Boolean(mq && mq.matches);
  }

  function getVisualViewport(): VisualViewportLike | null {
    return config.getVisualViewport ? config.getVisualViewport() : defaultVisualViewport();
  }

  function getRootElement(): RootElementLike | null {
    return config.getRootElement ? config.getRootElement() : defaultRootElement();
  }

  function readHash(): string {
    if (config.getHash) return config.getHash();
    return typeof location !== "undefined" ? location.hash || "" : "";
  }

  function writeHash(nextHash: string): void {
    if (config.setHash) {
      config.setHash(nextHash);
      return;
    }
    if (typeof location === "undefined") return;
    if (nextHash) {
      if (location.hash !== nextHash) location.hash = nextHash;
    } else if (location.hash) {
      if (typeof history !== "undefined" && typeof history.pushState === "function") {
        history.pushState(null, "", location.pathname + location.search);
      } else {
        location.hash = "";
      }
    }
  }

  let view: PageView = parseViewFromHash(readHash());

  function historyState(): Record<string, unknown> | null {
    const state = config.getHistoryState ? config.getHistoryState() : typeof history !== "undefined" ? history.state : null;
    return state && typeof state === "object" ? (state as Record<string, unknown>) : null;
  }

  function markEntry(fields: Record<string, unknown>): void {
    const state = { ...(historyState() ?? {}), ...fields };
    if (config.replaceHistoryState) config.replaceHistoryState(state);
    else if (typeof history !== "undefined" && typeof history.replaceState === "function") history.replaceState(state, "");
  }
  let selected: string | null = readStorage(SELECT_KEY);
  const initiativeFilterKey = "maestro-initiatives:" + config.base;
  let initiativeKeys = parseChosen(readStorage(initiativeFilterKey));
  const initiativeHash = (hash: string) => /^#initiative=([a-z][a-z0-9-]{1,19})$/.exec(hash)?.[1] ?? null;
  let initiative = initiativeHash(readHash());
  let onInitiativesList = readHash() === "#initiatives";
  let tabletChat = readHash() === "#chat";
  let chatTab: ChatTab = "chat";
  type InitiativeOrigin = { wait?: string | null; id: string; scroll: number; detail: boolean; pane: LeftPaneTab; selected: string | null };
  function initiativeOrigin(slug: string): InitiativeOrigin | null {
    const entry = historyState();
    const from = entry?.initiativeOrigin as Partial<InitiativeOrigin> | undefined;
    if (entry?.maestroInitiative !== slug || !from || typeof from.id !== "string" ||
        typeof from.scroll !== "number" || typeof from.detail !== "boolean" ||
        !(from.wait == null || typeof from.wait === "string") ||
        !(from.selected === null || typeof from.selected === "string") ||
        !["initiatives","agents","approvals","waits"].includes(from.pane ?? "")) return null;
    return from as InitiativeOrigin;
  }
  let origin = initiative ? initiativeOrigin(initiative) : null;
  let drawer = false;
  let detail = !!initiative && isPhone();
  let pane: LeftPaneTab = initiative ? origin?.pane ?? "initiatives" : "agents";
  let panePicked = false;
  let openWaitIds: readonly string[] | null = null;
  let openItem: string | null = null;
  let chatLink: UiSnapshot["chatLink"] = null;
  let wait: string | null = null;
  let vvLastH: number | null = null;
  let vvLastTop: number | null = null;
  let vvPinned = false;
  let phoneSyncSeq = 0;
  let breakpointSeq = 0;
  let filterSeq = 0;

  const listeners = new Set<() => void>();

  function computePageClass(): string {
    return [drawer ? "drawer-open" : "", detail ? "detail-open" : "", view === "stats" ? "stats-open" : ""]
      .filter(Boolean)
      .join(" ");
  }

  function computeChatCovered(phoneNow: boolean): boolean {
    return view === "stats" || ((drawer || detail) && phoneNow);
  }

  function buildSnapshot(): UiSnapshot {
    const phoneNow = isPhone();
    return Object.freeze({
      view,
      selected,
      initiative, tabletChat, chatTab, initiativeKeys: Object.freeze([...initiativeKeys]),
      drawer,
      detail,
      pane,
      openItem,
      wait,
      isPhone: phoneNow,
      chatCovered: computeChatCovered(phoneNow),
      chatLink,
      pageClass: computePageClass(),
      viewport: Object.freeze({
        pinned: vvPinned,
        height: vvLastH,
        offsetTop: vvLastTop,
      }),
      phoneSyncSeq,
      breakpointSeq,
      filterSeq,
    });
  }

  let snapshot: UiSnapshot = buildSnapshot();

  function emit(): void {
    snapshot = buildSnapshot();
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function syncPhoneState(): void {
    if (!detail) chatLink = null;
    if (isPhone() && !detail && view === "console" && pane === "open-items" && !drawer) openItem = null;
    phoneSyncSeq += 1;
    snapshot = buildSnapshot();
    config.onPhoneSync?.(snapshot);
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function setInitiatives(keys: readonly string[]): void {
    initiativeKeys = Array.from(new Set(keys.filter(Boolean)));
    writeStorage(initiativeFilterKey, initiativeKeys.join(","));
    filterSeq += 1;
    emit();
  }

  function startInitiatives(): void {
    // A pane chosen while the first roster was pending supersedes startup navigation.
    if (panePicked) return;
    const raw = readHash();
    if (view !== "console" || raw === "#chat") return;
    if (initiative) {
      // A direct link initialized detail before the page class could be applied.
      syncPhoneState();
      return;
    }
    applyConsoleLink(raw);
  }

  function startListLink(): void {
    // #1306: an #approvals link opens before the first roster; startup navigation then leaves it as picked.
    if (panePicked || view !== "console" || readHash() !== "#approvals") return;
    applyConsoleLink("#approvals");
    panePicked = true;
  }

  function applyConsoleLink(raw: string): void {
    if (raw === "#chat") {
      pane = "agents";
      syncPhoneState();
      return;
    }
    const agent = /^#agent=([a-zA-Z0-9_.:-]+)$/.exec(raw)?.[1];
    const timer = /^#wait=(w[0-9]+)$/.exec(raw)?.[1];
    if (agent) {
      selectAgentByName(agent, true);
      return;
    }
    if (timer) {
      pane = "waits";
      openWait(timer);
      return;
    }
    pane = raw === "#open-items" ? "open-items" : raw === "#approvals" ? "approvals" : raw === "#agents" ? "agents" : "initiatives";
    // Only explicit list links open the drawer. Preserve any tap made while the roster loaded.
    if (raw === "#" + pane) drawer = isPhone();
    syncPhoneState();
  }

  function openInitiative(slug: string): void {
    if (!initiativeHash("#initiative=" + slug) || initiative === slug) return;
    if (!initiative) {
      // Switching to Waits or Agents can leave #initiatives in the address bar.
      if (onInitiativesList) markEntry({ maestroInitiativeSource: true });
      origin = { pane, selected, wait, id: typeof document === "undefined" ? "" : document.activeElement?.id ?? "",
        scroll: typeof document === "undefined" ? 0 : document.getElementById("detail")?.scrollTop ?? 0, detail: pane !== "initiatives" && detail };
    }
    const hash = "#initiative=" + slug;
    const entry = {maestroInitiative: slug, initiativeOrigin: origin};
    if (config.pushHistory) config.pushHistory(entry, hash);
    else if (typeof history !== "undefined") {
      if (initiative) history.replaceState(entry, "", hash);
      else history.pushState(entry, "", hash);
    }
    onInitiativesList = false; // pushState does not fire hashchange
    initiative = slug;
    wait = null;
    tabletChat = false;
    drawer = false;
    detail = isPhone();
    syncPhoneState();
  }

  function showTabletChat(show: boolean): void {
    const nextTab = show ? "chat" : chatTab;
    if (tabletChat === show && chatTab === nextTab) return;
    tabletChat = show;
    chatTab = nextTab;
    emit();
  }

  function pickChatTab(tab: ChatTab): void {
    if (chatTab === tab) return;
    chatTab = tab;
    emit();
  }

  function dropInitiative(): void {
    tabletChat = false;
    if (!initiative) return;
    initiative = null;
    if (initiativeHash(readHash())) {
      if (config.replaceHistoryState) config.replaceHistoryState(null, "");
      else if (typeof history !== "undefined") history.replaceState(null, "", location.pathname + location.search);
    }
  }

  function backInitiative(): void {
    if (!initiative) return;
    dropInitiative();
    const from = origin;
    origin = null;
    if (from) {
      pane = from.pane;
      wait = pane === "waits" && from.wait && (!openWaitIds || openWaitIds.includes(from.wait)) ? from.wait : null;
      selected = from.selected;
      writeStorage(SELECT_KEY, selected ?? "");
    }
    detail = isPhone() && !!from?.detail && (!from.wait || wait !== null);
    drawer = isPhone() && !detail;
    syncPhoneState();
    if (from && typeof document !== "undefined") setTimeout(() => {
      const panel = document.getElementById("detail");
      if (panel) panel.scrollTop = from.scroll;
      document.getElementById(from.id)?.focus({ preventScroll: true });
    }, 0);
  }

  function selectAgentRow(sid: string): void {
    dropInitiative();
    panePicked = true;  // #1306: a row opened before the first roster outlasts startup navigation, as a pane pick does
    wait = null;
    selected = sid;
    writeStorage(SELECT_KEY, sid);
    if (isPhone()) {
      drawer = false;
      detail = true;
      syncPhoneState();
    } else {
      emit();
    }
  }

  function selectAgentByName(sid: string, hiddenByFilter: boolean): void {
    dropInitiative();
    wait = null;
    pane = "agents";
    if (hiddenByFilter && initiativeKeys.length) setInitiatives([]);
    selected = sid;
    writeStorage(SELECT_KEY, sid);
    if (isPhone()) {
      drawer = false;
      detail = true;
      syncPhoneState();
    } else {
      emit();
    }
  }

  function closeDetail(): void {
    dropInitiative();
    config.onBeforeCloseDetail?.();
    wait = null;
    detail = false;
    syncPhoneState();
  }

  function reconcileVisibleAgents(
    pickableIds: readonly (string | null)[],
  ): { selectionChanged: boolean; closedDetail: boolean } {
    if (initiative) return { selectionChanged: false, closedDetail: false };
    if (!pickableIds.length) {
      if (detail && pane !== "open-items" && wait === null) {
        closeDetail();
        return { selectionChanged: false, closedDetail: true };
      }
      return { selectionChanged: false, closedDetail: false };
    }
    if (!selected || !pickableIds.includes(selected)) {
      selected = pickableIds[0] ?? null;
      if (detail && pane !== "open-items" && wait === null) {
        closeDetail();
        return { selectionChanged: true, closedDetail: true };
      }
      emit();
      return { selectionChanged: true, closedDetail: false };
    }
    return { selectionChanged: false, closedDetail: false };
  }

  function openQueueItem(id: string): void {
    openItem = id;
    tabletChat = false;
    if (isPhone()) openDetailOverlay();
    else emit();
  }

  function markChatLink(kind: "engagement" | "pane"): void {
    if (!isPhone() || !detail) return;
    chatLink = kind;
    emit();
  }

  function pickPane(nextPane: LeftPaneTab): void {
    dropInitiative();
    panePicked = true;
    pane = nextPane;
    openItem = null;
    if (nextPane !== "waits") wait = null;
    emit();
  }

  function showOpenItems(): void {
    if (view !== "console") setView("console");
    // Keep an open item's detail beside the list when the list is already showing.
    if (pane !== "open-items") pickPane("open-items");
    if (isPhone()) backToDrawer();
  }

  function openWait(id: string): void {
    dropInitiative();
    wait = id;
    if (isPhone()) openDetailOverlay();
    else emit();
  }

  function reconcileOpenWait(ids: readonly string[]): void {
    openWaitIds = ids;
    if (wait !== null && !ids.includes(wait)) closeDetail();
  }

  function openDrawer(): void {
    drawer = true;
    syncPhoneState();
  }

  function closeDrawer(): void {
    drawer = false;
    syncPhoneState();
  }

  function toggleDrawer(): void {
    drawer = !drawer;
    syncPhoneState();
  }

  function openDetailOverlay(): void {
    if (!isPhone()) return;
    drawer = false;
    detail = true;
    syncPhoneState();
  }

  function closePhoneOverlays(): void {
    if (!detail && !drawer) return;
    dropInitiative();
    detail = false;
    drawer = false;
    syncPhoneState();
  }

  function backToDrawer(): void {
    wait = null;
    detail = false;
    drawer = true;
    syncPhoneState();
  }

  function fitViewport(): boolean {
    const vv = getVisualViewport();
    if (!vv) return false;
    const pin = isPhone() && Math.abs(vv.scale - 1) < 0.01;
    const h = pin ? vv.height : null;
    const top = pin ? vv.offsetTop : null;
    if (h === vvLastH && top === vvLastTop) return false;
    vvLastH = h;
    vvLastTop = top;
    vvPinned = pin;

    const root = getRootElement();
    const apply = () => {
      if (!root) return;
      if (pin) {
        root.style.setProperty("--vvh", h + "px");
        root.style.setProperty("--vvtop", top + "px");
        root.classList.add("vv");
      } else {
        root.classList.remove("vv");
        root.style.removeProperty("--vvh");
        root.style.removeProperty("--vvtop");
      }
    };

    if (config.onViewportChange) {
      config.onViewportChange(apply, { pinned: pin, height: h, offsetTop: top });
    } else {
      apply();
    }
    emit();
    return true;
  }

  function handleBreakpointChange(): void {
    drawer = false;
    detail = (!!initiative || (pane === "open-items" && !!openItem)) && isPhone();
    if (!detail) chatLink = null;
    phoneSyncSeq += 1;
    breakpointSeq += 1;
    snapshot = buildSnapshot();
    config.onPhoneSync?.(snapshot);
    if (!fitViewport()) {
      emit();
    }
  }

  function init(): () => void {
    const cleanups: Array<() => void> = [];
    const mq = queryMedia();
    if (mq && typeof mq.addEventListener === "function") {
      const onChange = () => handleBreakpointChange();
      mq.addEventListener("change", onChange);
      if (typeof mq.removeEventListener === "function") {
        cleanups.push(() => mq.removeEventListener?.("change", onChange));
      }
    }
    const vv = getVisualViewport();
    if (vv && typeof vv.addEventListener === "function") {
      const onVv = () => {
        fitViewport();
      };
      vv.addEventListener("resize", onVv);
      vv.addEventListener("scroll", onVv);
      if (typeof vv.removeEventListener === "function") {
        cleanups.push(() => {
          vv.removeEventListener?.("resize", onVv);
          vv.removeEventListener?.("scroll", onVv);
        });
      }
      fitViewport();
    }
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      const onHash = () => syncViewFromHash();
      window.addEventListener("hashchange", onHash);
      window.addEventListener("popstate", onHash);
      cleanups.push(() => {
        window.removeEventListener("hashchange", onHash);
        window.removeEventListener("popstate", onHash);
      });
    }
    return () => {
      for (const fn of cleanups) fn();
    };
  }

  function setView(next: PageView): void {
    const changed = view !== next;
    view = next;
    if (next === "stats") {
      drawer = false;
      detail = false;
      writeHash("#stats");
    } else {
      onInitiativesList = false;
      writeHash("");
    }
    if (changed) syncPhoneState();
  }

  function syncViewFromHash(hash?: string): void {
    const raw = hash !== undefined ? hash : readHash();
    const next = parseViewFromHash(raw);
    const target = initiativeHash(raw);
    // A single traversal can fire both popstate and hashchange. Apply the list transition once.
    const list = raw === "#initiatives";
    const listChanged = next === "console" && list !== onInitiativesList;
    if (next === "console") onInitiativesList = list;
    if (listChanged || (initiative && target !== initiative && next === "console")) {
      config.onBeforeCloseDetail?.();
    }
    // Back to the marked entry restores the saved panel. A fresh list link has no mark.
    const restoreOrigin = list && initiative && origin && historyState()?.maestroInitiativeSource === true;
    if (listChanged && !target && !restoreOrigin) {
      dropInitiative();
      detail = false;
      drawer = false;
      wait = null;
      applyConsoleLink(raw);
    } else if (target && target !== initiative) {
      initiative = target;
      wait = null;
      origin = initiativeOrigin(target);
      pane = origin?.pane ?? "initiatives";
      if (origin) selected = origin.selected;
      tabletChat = false;
      detail = isPhone();
      drawer = false;
      syncPhoneState();
    } else if (!target && initiative && next === "console") backInitiative();
    if (next === view) return;
    view = next;
    if (next === "stats") {
      drawer = false;
      detail = false;
    }
    syncPhoneState();
  }

  let unblockCloseHandler: (() => void) | null = null;

  function handleEscape(overrides?: EscapeStackHandlers): EscapeLevel | null {
    const h = overrides ?? config.escapeHandlers;
    if (h?.isLightboxOpen?.()) {
      h.closeLightbox?.();
      return "lightbox";
    }
    if (h?.isIdPopOpen?.()) {
      h.closeIdPop?.();
      return "idpop";
    }
    if (h?.isPrPopOpen?.()) {
      h.closePrPop?.();
      return "pop";
    }
    if (h?.isWritePopOpen?.()) {
      h.closeWritePop?.();
      return "wpop";
    }
    if (h?.isRequestPopOpen?.()) {
      h.closeRequestPop?.();
      return "reqpop";
    }
    if (h?.isSettingsPopOpen?.()) {
      h.closeSettingsPop?.();
      return "settingspop";
    }
    if (h?.isToolPopOpen?.()) {
      h.closeToolPop?.();
      return "toolpop";
    }
    if (h?.isLastSaidPopOpen?.()) {
      h.closeLastSaidPop?.();
      return "lastsaid";
    }
    if (unblockCloseHandler) {
      unblockCloseHandler();
      return "unblock";
    }
    if (initiative) {
      if (h?.backToDrawer) h.backToDrawer();
      else backInitiative();
      return "detail";
    }
    if (detail || wait !== null) {
      if (h?.closeDetail) h.closeDetail();
      else closeDetail();
      return "detail";
    }
    if (drawer) {
      if (h?.closeDrawer) h.closeDrawer();
      else closeDrawer();
      return "drawer";
    }
    return null;
  }

  function handleKeydown(
    ev: { readonly key?: string | undefined; readonly isComposing?: boolean | undefined; readonly keyCode?: number | undefined } | null | undefined,
    overrides?: EscapeStackHandlers,
  ): EscapeLevel | null {
    if (!ev || ev.key !== "Escape" || ev.isComposing || ev.keyCode === 229) return null;
    return handleEscape(overrides);
  }

  return {
    answers: createAnswerStore(),
    itemsSeen: createItemsSeenStore(getStorage),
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
    isPhone,
    chatCovered: () => computeChatCovered(isPhone()),
    pageClass: computePageClass,
    setInitiatives, startInitiatives, startListLink, showTabletChat, pickChatTab, openInitiative, backInitiative,
    selectAgentRow,
    selectAgentByName,
    reconcileVisibleAgents,
    reconcileOpenWait,
    openWait,
    openQueueItem,
    markChatLink,
    pickPane,
    showOpenItems,
    setView,
    syncViewFromHash,
    openDrawer,
    closeDrawer,
    toggleDrawer,
    openDetailOverlay,
    closeDetail,
    closePhoneOverlays,
    backToDrawer,
    handleBreakpointChange,
    fitViewport,
    handleEscape,
    handleKeydown,
    setUnblockCloseHandler(handler) {
      unblockCloseHandler = handler;
    },
  };
}
