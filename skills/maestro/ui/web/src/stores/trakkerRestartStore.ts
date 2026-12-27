import type { ApiClient } from "../lib/apiClient.ts";
import type { TrakkerRestartMode } from "../types/api.ts";

export interface TrakkerRestartSnapshot {
  readonly sending: boolean;
  readonly requestError: string | null;
  readonly requestKind?: "restart" | "start";
}

export interface TrakkerRestartStore {
  getSnapshot(): TrakkerRestartSnapshot;
  subscribe(listener: () => void): () => void;
  start(mode: Exclude<TrakkerRestartMode, "start">): Promise<boolean>;
  /** #1476: start a Trakker when none runs, on the saved model and effort. */
  launch(): Promise<boolean>;
  dismiss(): Promise<void>;
  clearError(): void;
}

export function createTrakkerRestartStore({ apiClient }: { readonly apiClient: ApiClient }): TrakkerRestartStore {
  const listeners = new Set<() => void>();
  let snapshot: TrakkerRestartSnapshot = { sending: false, requestError: null };

  function emit(next: Partial<TrakkerRestartSnapshot>) {
    snapshot = { ...snapshot, ...next };
    for (const listener of listeners) listener();
  }

  async function post(path: string, body: string, kind: "restart" | "start") {
    if (snapshot.sending) return false;
    emit({ sending: true, requestError: null, requestKind: kind });
    try {
      await apiClient.request(path, { method: "POST", headers: { "Content-Type": "application/json" }, body });
      emit({ sending: false, requestError: null });
      return true;
    } catch (err) {
      emit({ sending: false, requestError: err instanceof Error ? err.message : String(err) });
      return false;
    }
  }

  return {
    getSnapshot: () => snapshot,
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    start: (mode) => post("/api/trakker/restart", JSON.stringify({ mode }), "restart"),
    launch: () => post("/api/trakker/start", "{}", "start"),
    async dismiss() {
      emit({ requestError: null });
      try {
        await apiClient.request("/api/trakker/restart/dismiss", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
      } catch (err) {
        emit({ requestError: err instanceof Error ? err.message : String(err) });
      }
    },
    clearError() {
      if (snapshot.requestError !== null) emit({ requestError: null });
    },
  };
}
