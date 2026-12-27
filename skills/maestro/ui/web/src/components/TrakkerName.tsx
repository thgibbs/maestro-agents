import { useSyncExternalStore } from "react";
import type { StreamStore } from "../stores/streamStore.ts";
import { AgentIdentity } from "./AgentIdentity.tsx";
import { useAppStores } from "./AppContext.tsx";

function trakkerName(streamStore: StreamStore): string {
  return streamStore.getSnapshot().state?.trakker?.name || "Trakker";
}

/** #936: the name the owner chose for this project's Trakker, or Trakker. */
export function useTrakkerName(): string {
  const { streamStore } = useAppStores();
  return useSyncExternalStore(streamStore.subscribe, () => trakkerName(streamStore));
}

/** Maestro's own words with Trakker called by the chosen name. Never for what a person or an agent wrote. */
export function withName(text: string, name: string): string {
  return text.replace(/\bTrakker\b/g, () => name);
}

/** A chosen name's picture or emoji, with its card. Nothing while Trakker goes by its own name. */
export function TrakkerIdentity() {
  const { streamStore } = useAppStores();
  const trakker = useSyncExternalStore(streamStore.subscribe, () => streamStore.getSnapshot().state?.trakker);
  if (!trakker?.emoji) return null;
  const { name, emoji, image_url: image, pronouns } = trakker;
  return <AgentIdentity agent={{ nickname: name, emoji, ...(image ? { image_url: image } : {}),
    ...(pronouns ? { pronouns } : {}) }} />;
}
