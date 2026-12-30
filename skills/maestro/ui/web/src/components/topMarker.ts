import { useEffect, useSyncExternalStore } from "react";
import type { ControllerSnapshot } from "../stores/controllerStore.ts";
import { itemKey } from "../stores/itemsSeenStore.ts";
import type { OpenItem, StateResponse } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { waitingApprovals } from "./ApprovalsList.tsx";

/** The project whose marks and answers this page keeps. */
export function boardScope(state: StateResponse | null): string {
  return JSON.stringify([location.pathname, state?.project]);
}

/** What the Approvals page lists as waiting. New commits on a PR are something new to approve. */
export function approvalKeys(ctl: ControllerSnapshot, prs: "readyPrs" | "actionablePrs"): string[] {
  const waiting = waitingApprovals(ctl);
  return [...waiting.waitingWrites.map((write) => "write:" + write.id),
    ...waiting[prs].map((pr) => pr.item + "@" + (pr.head ?? ""))];
}

/** How many of the things that need the owner no page has shown yet (#1655): rows (the Open items list), approvals and
 * production writes, and the commands, runs and permissions only their agent's view shows. */
export function useNewCount(state: StateResponse | null, rows: readonly OpenItem[] | undefined, ctl: ControllerSnapshot): number {
  const store = useAppStores().uiStore.itemsSeen;
  const seen = useSyncExternalStore(store.subscribe, () => store.read(boardScope(state)));
  if (!state) return 0;
  const listed = new Set(state.open_items?.map((item) => item.id));
  const cards = state.open_items === null ? [] : state.agents.flatMap((agent) => agent.questions ?? [])
    .flatMap(({ id }) => id && !listed.has(id) && !state.item_receipts?.[id] ? [id] : []);
  const keys = new Set([...(rows ?? []).map(itemKey), ...cards, ...approvalKeys(ctl, "actionablePrs")]);
  return Array.from(keys).filter((key) => !seen.has(key)).length;
}

/** Marks what a list or the detail pane shows as seen, while it's really on screen: on a phone each has to be
 * open, and on a tablet the chat can take the detail pane's place, which only the stylesheet knows. */
export function useMarkSeen(place: "drawer" | "detail", keys: readonly string[]): void {
  const { uiStore, streamStore } = useAppStores();
  const { state } = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const visible = ui.view === "console" && (!ui.isPhone || ui[place]);
  const scope = boardScope(state);
  const shown = JSON.stringify(keys);
  const store = uiStore.itemsSeen;
  useEffect(() => {
    if (!visible) return;
    const mark = () => {
      const pane = document.getElementById(place);
      if (document.visibilityState !== "hidden" && pane && getComputedStyle(pane).display !== "none")
        store.mark(scope, JSON.parse(shown) as string[]);
    };
    mark();
    document.addEventListener("visibilitychange", mark);
    window.addEventListener("resize", mark);
    return () => {
      document.removeEventListener("visibilitychange", mark);
      window.removeEventListener("resize", mark);
    };
  }, [visible, ui.tabletChat, place, shown, scope, store]);
}
