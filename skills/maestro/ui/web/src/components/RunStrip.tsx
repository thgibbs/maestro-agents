import { useSyncExternalStore } from "react";
import { writeIsJob, writeNeedsDismissal } from "../lib/controllerParse.ts";
import { writeStateLabel } from "../lib/format.ts";
import { useAppStores } from "./AppContext.tsx";
import { WriteRow } from "./DetailPane.tsx";

function useJobs() {
  const { controllerStore } = useAppStores();
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const jobs = ctl.writesRead.filter(writeIsJob);
  return { controllerStore, ctl, jobs, failed: jobs.some((w) => writeNeedsDismissal(w.state)) };
}

/** #1638: a running man while an approved production write is under way, red once one fails until it's dismissed. */
export function RunIcon() {
  const { controllerStore, ctl, jobs, failed } = useJobs();
  if (jobs.length === 0) return null;
  const pill = failed ? "s-blocked" : jobs.every((w) => w.state === "succeeded") ? "s-fin" : "s-work";
  const moving = ctl.controller.ok && jobs.some((w) => w.state === "launching" || w.state === "running");
  const label = "Production writes" + (ctl.controller.ok ? ": " : ", from the last read: ") +
    jobs.map((w) => "write " + w.id + " " + writeStateLabel(w)).join(", ");
  return (
    <button
      id="runicon"
      className={"trainicon " + pill + (moving ? " moving" : "")}
      type="button"
      aria-label={label}
      title={label}
      aria-controls="runs"
      aria-expanded={ctl.jobsShown}
      onClick={() => controllerStore.toggleJobs()}
    >
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
        strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
        <circle cx="15.5" cy="3.8" r="2.3" fill="currentColor" stroke="none" />
        <path d="M13 8.5 10.5 14M6 11.5 8.5 8.5H13l3 3.5h3.5M10.5 14l4 2.5-1 5M10.5 14 8.5 18.5H4" />
      </svg>
      {jobs.length > 1 ? <span className="badge">{jobs.length}</span> : null}
    </button>
  );
}

/** What the running icon shows and hides, under the release train's strip. */
export function RunStrip() {
  const { ctl, jobs, failed } = useJobs();
  const { clockStore } = useAppStores();
  useSyncExternalStore(clockStore.subscribe, clockStore.getSnapshot); // the running times count up
  // The dismissed row takes its button with it, and the last one takes the icon too.
  const refocus = () => (document.getElementById("runicon") ?? document.querySelector<HTMLElement>(".brand-button"))?.focus();
  if (!ctl.jobsShown) return null;
  return (
    <div id="runs" className={"train" + (failed ? " failed" : "")}>
      <div className="lbl">Production writes</div>
      {!ctl.controller.ok ? (
        <div className="ctlnote" role="alert">{"Showing the last read: " + ctl.controller.why}</div>
      ) : null}
      {jobs.map((w) => <WriteRow key={w.id} w={w} onDismissed={refocus} />)}
    </div>
  );
}
