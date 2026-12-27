import type { ParsedControllerState, ParsedProductionWrite } from "./controllerParse.ts";
import {
  listRows as projectListRows,
  type OrphanRow,
  type SyntheticOtherRow,
} from "./projections.ts";
import type { UiStore } from "../stores/uiStore.ts";
import type {
  StateAgentRow,
  StateResponse,
} from "../types/api.ts";

export type VisibleLeftPaneRow = StateAgentRow | OrphanRow | SyntheticOtherRow;

export function membershipFailed(state: StateResponse): boolean {
  return state.initiatives === null || !!state.initiatives?.errors.some(e =>
    /membership|status|engagements|decisions and agent waits/i.test(e));
}

export function agentTitles(state: StateResponse, slugs?: readonly string[]): string {
  return membershipFailed(state) ? "Initiatives unavailable" :
    state.initiatives?.rows.filter(t => slugs?.includes(t.slug)).map(t => t.title).join(" · ") ?? "";
}

export function visibleAgentRows(
  state: StateResponse,
  controller: ParsedControllerState,
  writesRead: readonly ParsedProductionWrite[],
  initiativeKeys: readonly string[] = [],
): VisibleLeftPaneRow[] {
  const allRows = projectListRows(state, controller, writesRead);
  if (!initiativeKeys.length || !state.initiatives || membershipFailed(state)) return allRows;
  return allRows.filter(row => {
    if ("other" in row || "orphans" in row) return true;
    const tasks = (row.tasks ?? []).filter(t => t.state !== "done" && t.state !== "dropped");
    if (!tasks.length) return initiativeKeys.includes("-");
    return tasks.some(t => t.initiatives?.length ? t.initiatives.some(k => initiativeKeys.includes(k)) : initiativeKeys.includes("-"));
  });
}

/**
 * Run all `uiStore` reconciliations outside render whenever state, controller, or filter changes.
 * Every state transition emits immediately so React subscribers stay in sync without render-time mutations.
 */
export function reconcileUiWithState(
  uiStore: UiStore,
  state: StateResponse | null,
  controller: ParsedControllerState,
  writesRead: readonly ParsedProductionWrite[],
  opts?: { readonly engagementOpen?: boolean | undefined },
): void {
  if (!state) return;
  if (!state.loaded) {
    // #1306: a restarted server's loading snapshot lists no roster yet, so what the user has open stays until a loaded
    // one; with nothing selected, a row a pending write adds can still be picked.
    if (!uiStore.getSnapshot().selected) {
      const rows = visibleAgentRows(state, controller, writesRead, uiStore.getSnapshot().initiativeKeys);
      uiStore.reconcileVisibleAgents(rows.map((row) => row.session_id ?? null));
    }
    return;
  }
  // What an open engagement covers is checked once it closes.
  if (!opts?.engagementOpen && Array.isArray(state.waits)) {
    uiStore.reconcileOpenWait(state.waits.map((wait) => wait.id));
  }
  const keys = uiStore.getSnapshot().initiativeKeys;
  if (state.initiatives && !membershipFailed(state)) {
    const kept = keys.filter(k => k === "-" || state.initiatives?.rows.some(t => t.slug === k));
    if (kept.length !== keys.length) uiStore.setInitiatives(kept);
  }
  // An engagement opened from the chat isn't the selected agent's: that agent leaving mustn't close it.
  if (opts?.engagementOpen && uiStore.getSnapshot().chatLink === "engagement") return;
  const rows = visibleAgentRows(state, controller, writesRead, uiStore.getSnapshot().initiativeKeys);
  uiStore.reconcileVisibleAgents(rows.map((row) => row.session_id ?? null));
}
