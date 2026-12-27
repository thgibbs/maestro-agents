import { useRef, useSyncExternalStore } from "react";
import { clock } from "../lib/format.ts";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import type { ToolRun } from "../stores/toolStore.ts";
import { useAppStores } from "./AppContext.tsx";
import { MarkdownView } from "./MarkdownView.tsx";

function problemWords(run: ToolRun): string | null {
  if (run.state === "timeout") return `Stopped at its ${run.timeout}-second limit, along with anything it started.`;
  if (run.state !== "failed") return null;
  if (run.error) return run.error;
  const exit = run.exit ?? 0;
  return exit < 0 ? `Failed: stopped by signal ${-exit}.` : `Failed with exit code ${exit}.`;
}

function ToolResult({ run }: { readonly run: ToolRun }) {
  const problem = problemWords(run);
  return (
    <>
      {problem ? <div className="settings-err" role="alert">{problem}</div> : null}
      {problem && run.stderr ? (
        <pre className="toolerr" tabIndex={0} role="region" aria-label="Error text">{run.stderr}</pre>
      ) : null}
      {run.output ? (
        <MarkdownView text={run.output} focusableScrollers />
      ) : problem ? null : (
        <p className="popnote">It printed nothing.</p>
      )}
      {run.cut ? <p className="popnote toolcut">The output was too long, so the rest was cut.</p> : null}
    </>
  );
}

/** #1555: a project tool's run, chosen from the Maestro menu: its output as Markdown, or what went wrong. */
export function ToolPop() {
  const { toolStore } = useAppStores();
  const { name, run, error } = useSyncExternalStore(toolStore.subscribe, toolStore.getSnapshot);
  const popRef = useRef<HTMLDivElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const open = name !== null;
  useDialogFocus({ open, containerRef: popRef, initialFocusRef: closeBtnRef });

  const busy = open && !error && (!run || run.state === "running");
  const status = busy
    ? "Running…"
    : run
      ? `Ran at ${clock(run.at)}, took ${run.seconds ?? 0}s`
      : "";

  return (
    <div
      ref={popRef}
      id="toolpop"
      className="pop"
      hidden={!open}
      role="dialog"
      aria-modal="true"
      aria-labelledby="toolpoptitle"
      tabIndex={-1}
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) toolStore.close();
      }}
    >
      <div className="popcard">
        <div className="pophd">
          <b id="toolpoptitle">{name}</b>
          <button ref={closeBtnRef} id="toolpopclose" type="button" aria-label="Close" onClick={() => toolStore.close()}>
            ×
          </button>
        </div>
        <div className="toolbar">
          <span role="status">{status}</span>
          {/* Never `disabled`: a disabled button drops the keyboard's focus as the run starts. */}
          <button
            type="button"
            aria-disabled={busy}
            onClick={() => {
              if (name !== null) void toolStore.run(name);
            }}
          >
            Run again
          </button>
        </div>
        <div className="popbody" tabIndex={0} role="region" aria-label="Result">
          {error ? <div className="settings-err" role="alert">{error}</div> : null}
          {run && !busy ? <ToolResult run={run} /> : null}
          {busy ? <p className="popnote">The result shows here when it ends.</p> : null}
        </div>
      </div>
    </div>
  );
}
