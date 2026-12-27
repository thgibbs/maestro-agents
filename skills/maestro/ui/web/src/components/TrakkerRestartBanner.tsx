import { useSyncExternalStore } from "react";
import type { TrakkerRestartStep } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { useTrakkerName, withName } from "./TrakkerName.tsx";

function stepWord(step: TrakkerRestartStep): string {
  if (step.status === "done") {
    if (step.name === "checkpoint") return "Saved";
    if (step.name === "clear") return "Cleared";
    if (step.name === "model" || step.name === "effort" || step.name === "header") return "Set";
    if (step.name === "launch") return "Started";
    return step.name === "maestro" ? "Typed" : "Done";
  }
  if (step.status === "failed") return "Stopped";
  if (step.status === "waiting") return "Held";
  if (step.status === "running") return "In progress";
  return "Pending";
}

/** #1376: live progress and outcome for owner-triggered Trakker restart sequences. */
export function TrakkerRestartBanner() {
  const trakker = useTrakkerName();
  const { streamStore, trakkerRestartStore } = useAppStores();
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const local = useSyncExternalStore(trakkerRestartStore.subscribe, trakkerRestartStore.getSnapshot);

  const restart = stream.state?.trakker_restart ?? null;
  const errorText = local.requestError && withName(local.requestError, trakker);

  if (!restart && !errorText) return null;

  const isFailed = restart?.state === "failed" || Boolean(errorText);
  // q746: Finish stays while the server can finish, whatever a refused request said; that error shows below it.
  const canFinish = Boolean(restart?.can_finish) && restart?.state === "failed";
  const isDone = !isFailed && restart?.state === "done";
  const isRunning = !isFailed && !isDone && restart?.state === "running";
  const tone = isFailed ? " is-failed" : isDone ? " is-done" : " is-running";
  const heading = errorText && !restart ? local.requestKind === "start" ? trakker + " start refused: " + errorText
    : trakker + " restart refused: " + errorText : withName(restart?.summary ?? "", trakker);

  return (
    <div id="trakker-restart" className={"tr-banner" + tone} role={isFailed ? "alert" : "status"} aria-live="polite">
      <div className="tr-row">
        <span className="tr-summary">{heading}</span>
        {restart ? (
          <ol className="tr-steps" aria-label={trakker + " restart steps"}>
            {restart.steps.map((step) => (
              <li key={step.name} className={"tr-step is-" + step.status} data-step={step.name}>
                <span className="tr-step-name">{step.label}</span>
                <span className="tr-step-state">{stepWord(step)}</span>
              </li>
            ))}
          </ol>
        ) : null}
        {canFinish ? (
          <button
            type="button"
            className="abtn tr-finish"
            disabled={local.sending}
            onClick={() => { void trakkerRestartStore.start("finish"); }}
          >
            Finish restart
          </button>
        ) : null}
        {!isRunning ? (
          <button
            type="button"
            className="abtn tr-dismiss"
            onClick={() => {
              // A request's own error goes first: dismissing the server's stopped restart would lose its Finish.
              if (errorText) {
                trakkerRestartStore.clearError();
              } else if (restart) {
                void trakkerRestartStore.dismiss();
              }
            }}
          >
            Dismiss
          </button>
        ) : null}
      </div>
      {restart?.hold && isRunning ? <div className="tr-detail">{withName(restart.hold, trakker)}</div> : null}
      {errorText && restart ? <div className="tr-detail">{errorText}</div> : null}
    </div>
  );
}
