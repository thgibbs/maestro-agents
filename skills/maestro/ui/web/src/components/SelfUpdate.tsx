import { useState, useSyncExternalStore } from "react";
import type { SelfUpdateRun } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";

export const NEW_VERSION = "A new version of Maestro is available";
const COMMAND = "~/.claude/skills/maestro/bin/maestro update";

function heading(run: SelfUpdateRun): string {
  if (run.state === "running") return "Maestro is updating";
  if (run.state === "done") return "Maestro is updated";
  if (run.state === "refused") return "The update changed nothing";
  if (run.state === "attention") return "The update left something for you to do";
  return "The update stopped before it finished. To finish it, run " + COMMAND;
}

/** A press and why it failed. Each banner keeps its own, so both go when it closes. */
function usePost(path: string) {
  const { apiClient } = useAppStores();
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function post() {
    setSending(true);
    setError(null);
    try {
      await apiClient.request(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
    setSending(false);
  }
  return { sending, error, post };
}

/** #1650: an update of this computer's Maestro while it runs, and how it ended until it's dismissed. */
export function SelfUpdateBanner() {
  const { streamStore } = useAppStores();
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const run = stream.state?.self_update?.run;
  return run ? <SelfUpdateResult key={run.state} run={run} /> : null;
}

function SelfUpdateResult({ run }: { readonly run: SelfUpdateRun }) {
  const { sending, error, post } = usePost("/api/self-update/dismiss");
  const running = run.state === "running";
  const failed = !running && run.state !== "done";
  return (
    <div
      id="self-update"
      className={"tr-banner" + (running ? " is-running" : failed ? " is-failed" : " is-done")}
      role={failed ? "alert" : "status"}
    >
      <div className="tr-row">
        <span className="tr-summary">{heading(run)}</span>
        {running ? null : (
          <button
            type="button"
            className="abtn tr-dismiss"
            disabled={sending}
            onClick={() => { void post(); }}
          >
            Dismiss
          </button>
        )}
      </div>
      {running ? <div className="tr-detail">This page restarts partway and comes back by itself.</div> : null}
      {run.text ? (
        <details className="su-log" open={failed}>
          <summary>What it said</summary>
          <pre>{run.text}</pre>
        </details>
      ) : null}
      {error ? <div className="tr-detail">{error}</div> : null}
    </div>
  );
}

/** A new version, and the button, or the command where the page couldn't come back to show the result. */
export function SelfUpdateOffer({ canUpdate }: { readonly canUpdate: boolean }) {
  const { sending, error, post } = usePost("/api/self-update");
  return (
    <div id="live" className="live has-update">
      <div className="live-act su-offer">
        <span className="lw">{NEW_VERSION}</span>
        {canUpdate ? (
          <button
            type="button"
            className="approve"
            disabled={sending}
            onClick={() => { void post(); }}
          >
            {sending ? "Updating..." : "Update"}
          </button>
        ) : (
          <span className="lf">To update, run {COMMAND} in a terminal.</span>
        )}
        {error ? <span className="lerr">{error}</span> : null}
      </div>
    </div>
  );
}
