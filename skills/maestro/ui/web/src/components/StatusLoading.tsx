import { useEffect, useState } from "react";
import type { StateResponse } from "../types/api.ts";

/** #1306: page time before a first status read that hasn't landed counts as slow. */
export const STILL_TRYING_MS = 10_000;

/** When the page began waiting for status: shared by every loading view, so switching panes keeps "still trying". */
let pendingSince: number | null = null;

/** A loaded state ends the wait; the next loading period starts its own 10 s. */
export function statusLoaded(): void {
  pendingSince = null;
}

/** What the page says before its first status read lands: a restarted server saves nothing, so it loads until then,
 *  and says it's still trying, with why when it knows, once that read fails or is slow. */
export function StatusLoading({ state }: { state: StateResponse | null }) {
  const since = (pendingSince ??= Date.now());
  const [slow, setSlow] = useState(() => Date.now() - since >= STILL_TRYING_MS);
  useEffect(() => {
    const timer = window.setTimeout(() => setSlow(true), Math.max(0, since + STILL_TRYING_MS - Date.now()));
    return () => window.clearTimeout(timer);
  }, [since]);
  const error = state?.errors?.status ?? null;
  if (!error && !slow) return <span role="status">Loading Maestro's status…</span>;
  return <span role="status">{`Still trying to read Maestro's status${error ? ` (${error})` : ""}…`}</span>;
}
