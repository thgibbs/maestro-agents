// #1080's task checklist, shared by the engagement view and an agent's Working on (#1083).
import { useCallback, useLayoutEffect, useRef, useSyncExternalStore } from "react";
import { useAppStores } from "./AppContext.tsx";
import { FoldButton } from "./FoldButton.tsx";

export interface ChecklistTask {
  readonly id: string;
  readonly title: string;
  readonly state: string;
}

const TASK_STATES = new Map<string, { readonly glyph: string; readonly words: string }>([
  ["open", { glyph: "○", words: "open" }],
  ["in_progress", { glyph: "◐", words: "in progress" }],
  ["waiting_owner", { glyph: "!", words: "needs you" }],
  ["blocked", { glyph: "‖", words: "blocked" }],
  ["done", { glyph: "✓", words: "done" }],
  ["dropped", { glyph: "–", words: "dropped" }],
]);

export function taskState(state: string): { readonly glyph: string; readonly words: string } {
  return TASK_STATES.get(state) ?? { glyph: "·", words: String(state || "").replace(/_/g, " ") };
}

export function taskFinished(task: { readonly state: string }): boolean {
  return task.state === "done" || task.state === "dropped";
}

function glyphTone(state: string): string {
  if (state === "in_progress") return " g-work";
  if (state === "waiting_owner" || state === "blocked") return " g-wait";
  if (state === "done") return " g-fin";
  return "";
}

function TaskRow({
  task,
  aside,
  focusRef,
  onOpen,
}: {
  readonly task: ChecklistTask;
  readonly aside: string | null;
  /** The row a jump or a Back landed on, highlighted while it's the one to focus. */
  readonly focusRef: ((el: HTMLButtonElement | null) => void) | undefined;
  readonly onOpen: (taskId: string) => void;
}) {
  const st = taskState(task.state);
  return (
    <li>
      <button
        type="button"
        className={"tl" + (taskFinished(task) ? " fin" : "") + (focusRef ? " hit" : "")}
        ref={focusRef}
        onClick={() => onOpen(task.id)}
      >
        <span className={"tl-g" + glyphTone(task.state)} aria-hidden="true">
          {st.glyph}
        </span>
        <span className="tl-ttl">{task.title}</span>
        <span className="sr-only">{st.words}</span>
        {aside ? <span className="tl-who">{aside}</span> : null}
        <span className="tl-go" aria-hidden="true">
          ›
        </span>
      </button>
    </li>
  );
}

/** Open tasks, then the finished ones under a "Done · N" fold, closed until opened. aside is a row's right-hand text:
 * who works on it in an engagement, its engagement on an agent's page. */
export function TaskList<T extends ChecklistTask>({
  tasks,
  foldKey,
  aside,
  focusId,
  focusSeq,
  onOpen,
}: {
  readonly tasks: readonly T[];
  readonly foldKey: string;
  readonly aside: (task: T) => string | null;
  readonly focusId: string | null;
  readonly focusSeq: number;
  readonly onOpen: (taskId: string) => void;
}) {
  const { attachmentsStore } = useAppStores();
  useSyncExternalStore(attachmentsStore.subscribe, attachmentsStore.getSnapshot);
  const open = tasks.filter((t) => !taskFinished(t));
  const finished = tasks.filter(taskFinished);
  const focusFinished = focusId !== null && finished.some((t) => t.id === focusId);
  // Each jump focuses its row once; a row remounted by the Done fold later leaves focus where it is.
  const focusedSeq = useRef<number | null>(null);
  const focusRow = useCallback(
    (el: HTMLButtonElement | null) => {
      if (!el || focusedSeq.current === focusSeq) return;
      focusedSeq.current = focusSeq;
      if (typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "center" });
      el.focus({ preventScroll: true });
    },
    [focusSeq],
  );
  // Back to, or a jump to, a finished task opens the Done fold so its row can take focus.
  useLayoutEffect(() => {
    if (focusFinished && !attachmentsStore.isFoldOpen(foldKey, false)) attachmentsStore.toggleFold(foldKey);
  }, [focusFinished, focusSeq, foldKey, attachmentsStore]);
  const row = (t: T) => (
    <TaskRow
      key={t.id + (focusId === t.id ? ":" + focusSeq : "")}
      task={t}
      aside={aside(t)}
      focusRef={focusId === t.id ? focusRow : undefined}
      onOpen={onOpen}
    />
  );
  return (
    <>
      {open.length > 0 ? <ul className="tl-list">{open.map(row)}</ul> : null}
      {finished.length > 0 ? (
        <FoldButton
          title={"Done · " + finished.length}
          foldKey={foldKey}
          buttonClassName="tl-fold"
          bodyClassName="tl-done"
          unmountWhenClosed
        >
          <ul className="tl-list">{finished.map(row)}</ul>
        </FoldButton>
      ) : null}
    </>
  );
}
