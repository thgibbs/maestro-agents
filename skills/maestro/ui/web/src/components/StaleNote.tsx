import { useSyncExternalStore } from "react";
import { aged, span } from "../lib/format.ts";
import type { StateResponse } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";

/** #1508: the page's last status or queue read failed, so what's shown is the last good one's. Nothing before one. */
export function StaleNote({ state, read }: { state: StateResponse | null; read: "status" | "queue" }) {
  const { clockStore, streamStore } = useAppStores();
  useSyncExternalStore(clockStore.subscribe, clockStore.getSnapshot);
  const { stateAt } = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const age = state?.ages?.[read];
  if (!state?.errors?.[read] || typeof age !== "number") return null;
  return <p className="stale-note">May be out of date · last read {span(aged(age, stateAt))} ago</p>;
}
