import { ApiError } from "../lib/apiClient.ts";
import type { ApiClient } from "../lib/apiClient.ts";
import type { EngagementKeptAttachment, EngagementResponse } from "../types/api.ts";

export const ENG_POLLS = 14;
export const ENG_POLL_MS = 1500;

export type EngagementView = Record<string, unknown> & {
  kept?: EngagementKeptAttachment[];
};

export interface EngagementSnapshot {
  readonly id: string | null;
  /** Where a dependency link or Back opened the engagement (#475, #1080): a task id, whose checklist row takes focus,
   * or the engagement's own id, for its heading. */
  readonly focus: string | null;
  /** Bumped on each in-place jump, so a task jumped to again re-opens. */
  readonly focusSeq: number;
  /** The task whose screen is open over the engagement (#1080), or null for the engagement itself. */
  readonly task: string | null;
  /** #1102: the agent whose task row opened the engagement, named on its Back, which returns there. */
  readonly from: string | null;
  /** The task a row or link opened the engagement for. */
  readonly fromTask: string | null;
  readonly opens: number;
  readonly view: EngagementView | null;
  readonly wait: string | null;
  readonly note: string;
  readonly re: string | null;
  readonly busy: boolean;
  readonly unknownOutcome: boolean;
  readonly said: string | null;
  /** Bumped whenever the rendered engagement pane DOM should be rebuilt (never on `setNote`). */
  readonly paneDirtySeq: number;
  /** Bumped on `leave()` so cached pane DOM is dropped without forcing an extra detail render. */
  readonly leaveSeq: number;
}

export interface EngagementStoreConfig {
  readonly apiClient: ApiClient;
  readonly maxPolls?: number | undefined;
  readonly pollMs?: number | undefined;
  readonly setTimeoutFn?: ((fn: () => void, ms: number) => ReturnType<typeof setTimeout>) | undefined;
  readonly clearTimeoutFn?: ((id: ReturnType<typeof setTimeout>) => void) | undefined;
}

export interface EngagementWriteResponse {
  readonly ok?: boolean | undefined;
  readonly line?: string | undefined;
  readonly error?: string | undefined;
}

export interface EngagementStore {
  getSnapshot(): EngagementSnapshot;
  subscribe(listener: () => void): () => void;
  /** focusOn: a task or the engagement to focus. #1102: from names the agent whose task/engagement row (focusOn) opened it,
   * seen the task/engagement state that row showed, since the engagement's latest activity timestamp, and rev its freshness
   * digest over task states and open questions (#1242). */
  open(
    eid: string,
    focusOn?: string | null,
    from?: string | null,
    seen?: string | null,
    since?: string | null,
    rev?: string | null,
  ): Promise<void>;
  /** Jump to a task of the engagement already open, keeping its note draft and reply (#475). */
  focusTask(task: string): void;
  /** Open a task's screen over the engagement already open, keeping its draft (#1080). */
  openTask(task: string): void;
  /** Back from the task screen to the engagement, with that task's row focused. */
  closeTask(): void;
  /** Back from an engagement an agent's task row opened: to that agent, with the row focused (#1102). */
  backToAgent(): void;
  /** With no engagement open, forget the row to focus: the agent's page that Back returned to has gone (#1083). */
  dropFocus(): void;
  /** Leave silently without requesting a detail pane redraw. */
  leave(): void;
  /** Leave and request a detail pane redraw (`‹ Back`). */
  close(): void;
  /** Update the note draft text without bumping `paneDirtySeq`. */
  setNote(text: string): void;
  setReplyTo(noteId: string | null): void;
  addNote(eid: string): Promise<void>;
  refresh(eid: string): Promise<void>;
}

/**
 * Engagement view and write store. Write completion checks both engagement id and open generation
 * (`id === eid && opens === openGen`) so closing and reopening the same engagement mid-flight never clobbers a new draft.
 */
export function createEngagementStore(config: EngagementStoreConfig): EngagementStore {
  const apiClient = config.apiClient;
  const maxPolls = config.maxPolls ?? ENG_POLLS;
  const pollMs = config.pollMs ?? ENG_POLL_MS;
  const setTimer = config.setTimeoutFn ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
  const clearTimer = config.clearTimeoutFn ?? ((timerId: ReturnType<typeof setTimeout>) => clearTimeout(timerId));

  let id: string | null = null;
  let focus: string | null = null;
  let focusSeq = 0;
  let task: string | null = null;
  let from: string | null = null;
  let fromFocus: string | null = null;
  let fromTask: string | null = null;
  // The state/rev/activity_at the agent's row showed: the server reads again if its kept read is stale.
  let seen: string | null = null;
  let seenSince: string | null = null;
  let seenRev: string | null = null;
  let opens = 0;
  let view: EngagementView | null = null;
  let wait: string | null = null;
  let note = "";
  let re: string | null = null;
  let busy = false;
  let unknownOutcome = false;
  let said: string | null = null;
  let paneDirtySeq = 0;
  let leaveSeq = 0;

  // Each engagement's unsaved note and reply, kept while another is open and restored on return (#475).
  const drafts = new Map<string, { readonly note: string; readonly re: string | null }>();

  function stashDraft(): void {
    if (id === null) return;
    if (note || re) drafts.set(id, { note, re });
    else drafts.delete(id);
  }

  let activeWriteId = 0;
  let writeSeq = 0;
  const activeSleeps = new Set<() => void>();

  const listeners = new Set<() => void>();

  function buildSnapshot(): EngagementSnapshot {
    return Object.freeze({
      id,
      focus,
      focusSeq,
      task,
      from,
      fromTask,
      opens,
      view,
      wait,
      note,
      re,
      busy,
      unknownOutcome,
      said,
      paneDirtySeq,
      leaveSeq,
    });
  }

  let snapshot: EngagementSnapshot = buildSnapshot();

  function emit(): void {
    snapshot = buildSnapshot();
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function cancelSleeps(): void {
    for (const cancel of Array.from(activeSleeps)) {
      cancel();
    }
    activeSleeps.clear();
  }

  function sleepPoll(): Promise<void> {
    return new Promise((resolve) => {
      let settled = false;
      const done = () => {
        if (settled) return;
        settled = true;
        activeSleeps.delete(cancel);
        resolve();
      };
      const timer = setTimer(done, pollMs);
      const cancel = () => {
        clearTimer(timer);
        done();
      };
      activeSleeps.add(cancel);
    });
  }

  async function load(eid: string, openGen: number): Promise<boolean> {
    const here = () => id === eid && opens === openGen;
    for (let n = 0; n < maxPolls; n++) {
      let answer: EngagementResponse;
      try {
        // #1083: naming the task has the server read the engagement again if its kept read lacks it.
        answer = await apiClient.request<EngagementResponse>(
          "/api/engagement?id=" + encodeURIComponent(eid) +
            (fromTask !== null ? "&task=" + encodeURIComponent(fromTask) : "") +
            (seen !== null ? "&state=" + encodeURIComponent(seen) : "") +
            (seenSince !== null ? "&since=" + encodeURIComponent(seenSince) : "") +
            (seenRev !== null ? "&rev=" + encodeURIComponent(seenRev) : ""),
        );
      } catch (e: unknown) {
        const msg = e instanceof Error ? e.message : String(e);
        answer = { state: "failed", error: msg };
      }
      if (!here()) return false;
      if (answer && answer.state === "ok" && answer.engagement) {
        view = answer.engagement;
        const tasks = Array.isArray(view.tasks) ? (view.tasks as ReadonlyArray<{ readonly id?: unknown }>) : [];
        // Gone from the engagement: its screen closes.
        if (task !== null && !tasks.some((t) => t && t.id === task)) task = null;
        wait = null;
        paneDirtySeq += 1;
        emit();
        return true;
      }
      if (answer && answer.state === "not_found") {
        wait = eid + " isn't an engagement Maestro has.";
        paneDirtySeq += 1;
        emit();
        return false;
      }
      if (!answer || answer.state !== "loading") {
        const rawErr =
          answer && "error" in answer && answer.error !== undefined && answer.error !== null
            ? String(answer.error)
            : "no answer";
        wait = "Couldn't read " + eid + ": " + rawErr.replace(/\.+$/, "") + ".";
        if (view) {
          said = (said ? said + " " : "") + wait + " What shows is from before.";
        }
        paneDirtySeq += 1;
        emit();
        return false;
      }
      await sleepPoll();
      if (!here()) return false;
    }
    if (!here()) return false;
    wait = "Maestro didn't answer in time.";
    paneDirtySeq += 1;
    emit();
    return false;
  }

  function open(
    eid: string,
    focusOn: string | null = null,
    origin: string | null = null,
    taskState: string | null = null,
    activityAt: string | null = null,
    rev: string | null = null,
  ): Promise<void> {
    cancelSleeps();
    stashDraft();
    id = eid;
    focus = focusOn;
    task = null;
    const isTaskFocus = focusOn !== null && focusOn.includes(".");
    from = origin;
    fromFocus = origin !== null ? focusOn : null;
    fromTask = isTaskFocus ? focusOn : null;
    seen = origin !== null ? taskState : null;
    seenSince = origin !== null && !isTaskFocus ? activityAt : null;
    seenRev = origin !== null && !isTaskFocus ? rev : null;
    opens += 1;
    const openGen = opens;
    view = null;
    wait = "Reading " + eid + "…";
    note = drafts.get(eid)?.note ?? "";
    re = drafts.get(eid)?.re ?? null;
    unknownOutcome = false;
    said = null;
    paneDirtySeq += 1;
    emit();
    return load(eid, openGen).then(() => undefined);
  }

  function focusTask(taskId: string): void {
    focus = taskId;
    focusSeq += 1;
    task = null;
    emit();
  }

  function openTask(taskId: string): void {
    task = taskId;
    emit();
  }

  function closeTask(): void {
    if (task === null) return;
    const back = task;
    focus = back;
    focusSeq += 1;
    task = null;
    emit();
  }

  function backToAgent(): void {
    if (from === null) return;
    const back = fromFocus;
    // The engagement closes, and the agent's pane focuses the row that opened it.
    close();
    focus = back;
    focusSeq += 1;
    emit();
  }

  function dropFocus(): void {
    if (id !== null || focus === null) return;
    focus = null;
    emit();
  }

  function leave(): void {
    cancelSleeps();
    stashDraft();
    id = null;
    focus = null;
    task = null;
    from = null;
    fromFocus = null;
    fromTask = null;
    seen = null;
    seenSince = null;
    view = null;
    wait = null;
    unknownOutcome = false;
    said = null;
    opens += 1;
    leaveSeq += 1;
    emit();
  }

  function close(): void {
    cancelSleeps();
    stashDraft();
    id = null;
    focus = null;
    task = null;
    from = null;
    fromFocus = null;
    fromTask = null;
    seen = null;
    seenSince = null;
    view = null;
    wait = null;
    unknownOutcome = false;
    said = null;
    opens += 1;
    leaveSeq += 1;
    paneDirtySeq += 1;
    emit();
  }

  function setNote(text: string): void {
    note = text;
    // Intentionally does NOT bump paneDirtySeq so typing never rebuilds/blurs `#engnote`.
    emit();
  }

  function setReplyTo(noteId: string | null): void {
    re = noteId;
    paneDirtySeq += 1;
    emit();
  }

  async function write(
    path: string,
    body: Record<string, unknown>,
    onSuccessSameOpen?: () => void,
    onSuccess?: () => void,
  ): Promise<void> {
    if (busy || id === null) return;
    const eid = id;
    const openGen = opens;
    const reqId = ++writeSeq;
    activeWriteId = reqId;
    busy = true;
    said = null;
    paneDirtySeq += 1;
    emit();

    let nextSaid: string;
    let succeeded = false;
    let unknown = false;
    try {
      const answer = await apiClient.request<EngagementWriteResponse>(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      nextSaid = answer && answer.line ? String(answer.line) : "Done.";
      succeeded = true;
    } catch (e: unknown) {
      const raw = e instanceof Error ? e.message : String(e);
      const status =
        e instanceof ApiError
          ? e.status
          : typeof (e as { status?: unknown })?.status === "number"
            ? (e as { status: number }).status
            : null;
      if (status === 504) {
        unknown = true;
        nextSaid = "Status unknown: " + raw.replace(/\.+$/, "") + ". Refresh notes before adding again.";
      } else {
        nextSaid = "Not written: " + raw.replace(/\.+$/, "") + ".";
      }
    }

    if (activeWriteId === reqId) {
      busy = false;
    }
    if (succeeded && onSuccess) onSuccess();

    const sameOpen = id === eid && opens === openGen;
    if (!sameOpen) {
      // Closed, switched, or reopened (even to the same engagement id): do not touch the new view's draft/said
      // or start a stale reload, but redraw if an engagement is open so its buttons re-enable.
      if (id !== null) {
        paneDirtySeq += 1;
      }
      emit();
      return;
    }

    if (succeeded && onSuccessSameOpen) {
      onSuccessSameOpen();
    }
    unknownOutcome = unknown;
    said = nextSaid;
    cancelSleeps();
    opens += 1;
    const reloadGen = opens;
    paneDirtySeq += 1;
    emit();
    await load(eid, reloadGen);
  }

  function addNote(eid: string): Promise<void> {
    if (unknownOutcome) return Promise.resolve();
    const text = note.trim();
    if (!text) return Promise.resolve();
    const body: Record<string, unknown> = { id: eid, text };
    if (re) body.re = re;
    return write(
      "/api/engagement/note",
      body,
      () => {
        note = "";
        re = null;
      },
      () => drafts.delete(eid),
    );
  }

  async function refresh(eid: string): Promise<void> {
    if (id !== eid) return;
    cancelSleeps();
    opens += 1;
    const reloadGen = opens;
    paneDirtySeq += 1;
    emit();
    const ok = await load(eid, reloadGen);
    if (ok && id === eid && opens === reloadGen) {
      unknownOutcome = false;
      said = null;
      paneDirtySeq += 1;
      emit();
    }
  }

  return {
    getSnapshot() {
      return snapshot;
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    open,
    focusTask,
    openTask,
    closeTask,
    backToAgent,
    dropFocus,
    leave,
    close,
    setNote,
    setReplyTo,
    addNote,
    refresh,
  };
}
