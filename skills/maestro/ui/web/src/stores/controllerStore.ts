import type { TrainMount } from "../types/branded.ts";
import type { PageMode } from "../types/api.ts";
import type { AgentRowLike } from "../lib/projections.ts";
import type { ApiClient } from "../lib/apiClient.ts";
import { parseMount } from "../lib/urls.ts";
import {
  LOOPBACK_LINE,
  OPEN_WRITE_STATES,
  TRAIN,
  approveWords,
  noController,
  parseTrainState,
  parseSeriesFileShow,
  parseWriteShow,
  releaseKey,
  releaseOffered,
  trainWords,
  writeIsJob,
  writeNeedsDismissal,
  writeViewable,
  type ControllerMessage,
  type ParsedControllerItem,
  type ParsedControllerState,
  type ParsedLiveUpdate,
  type ParsedProductionWrite,
  type ReleaseAction,
} from "../lib/controllerParse.ts";
import { TRAIN_READ_MS, type TrainClient, type TrainWriteRoute } from "../lib/trainClient.ts";

export type TrainStripAction = "retry-pin" | "deploy-now" | "publish-consent" | "override" | "abandon";
export type TrainReasonKind = "override" | "abandon";
export type TrainWriteKind = TrainStripAction | "request" | "stranded" | "live-update";
export type WriteActionKind = "approve" | "reject";

export const WRITE_SUCCESS_MS = 4000;
export const WRITE_EXPIRY_MS = 60000;
export const DISMISSED_WRITES_KEY_PREFIX = "maestro-ui-dismissed-writes:";
const MAX_DISMISSED_WRITES = 200;

export interface ControllerStorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem?(key: string): void;
}

export interface ControllerAppState {
  readonly agents?: readonly AgentRowLike[];
  readonly mode?: PageMode | string | null | undefined;
  readonly train_mount?: unknown;
  readonly live_train_mount?: unknown;
  readonly train_mount_problem?: unknown;
}

export interface MountResolution {
  readonly mount: TrainMount | null;
  readonly why?: string | undefined;
  readonly line?: string | undefined;
}

export interface ApproveArm {
  readonly item: string;
  readonly head: string;
  readonly mark: string;
  readonly mount: TrainMount;
  readonly at: number;
}

/** #505: the hold a first tap on Merge anyway armed; hold is its id. */
export interface LiftArm {
  readonly item: string;
  readonly hold: number;
  readonly mount: TrainMount;
  readonly armedAt: number;
}

/** #1591: the Releases panel's button a first tap armed, by releaseKey. */
export interface ReleaseArm {
  readonly key: string;
  readonly mount: TrainMount;
  readonly at: number;
}

export interface RefreshWait {
  readonly item: string;
  readonly head: string;
  readonly mark: string;
  readonly mount: TrainMount;
  readonly asOf: number;
  readonly until: number;
}

export interface TrainArm {
  readonly kind: TrainStripAction;
  readonly wave: number | null;
  readonly pin: string | null;
  readonly token: string | null;
  readonly repo?: string | null;
  readonly sha?: string | null;
  readonly mount: TrainMount;
  readonly at: number;
}

export interface StrandedArm {
  readonly repos: readonly string[];
  readonly items: readonly string[];
  readonly shas: Readonly<Record<string, string>>;
  readonly signature: string;
  readonly mount: TrainMount;
  readonly at: number;
}

export interface LiveUpdateArm {
  readonly repo: string;
  readonly sha: string;
  readonly mount: TrainMount;
  readonly at: number;
}

export interface LiveUpdateOverrideArm {
  readonly wave: number;
  readonly pin: string;
  readonly sha: string;
  readonly mount: TrainMount;
  readonly at: number;
}

interface StrandedStaleWait {
  readonly mount: TrainMount;
  readonly asOf: number | null;
  readonly signature: string;
}

type ApprovedOffers = ReadonlyMap<string, ReadonlySet<string>>;
type ApproveNote = ControllerMessage & { readonly approvedMark?: string };

export function offerWasApproved(offers: ApprovedOffers | undefined, item: ParsedControllerItem): boolean {
  return item.mark !== null && (offers?.get(item.item)?.has(item.mark) ?? false);
}

export interface WriteArm {
  readonly kind: WriteActionKind;
  readonly id: number;
  readonly hash: string;
  readonly mount: TrainMount;
  readonly at: number;
}

export interface WriteNote {
  readonly id: number;
  readonly bad: boolean;
  readonly text: string;
}

/** One file of the open write's series, read when the owner asks to see it (#1104). */
export interface SeriesFileView {
  readonly id: number;
  readonly index: number;
  /** Its text; null while it's read, or when it can't be shown. */
  readonly text: string | null;
  readonly why: string | null;
}

/** The open write read in full (#1107): state lists summaries, so the overlay reads the one it shows. */
export interface WriteDetail {
  readonly id: number;
  /** The write in full, its hash state's; null while it's read, or when it can't be shown. */
  readonly write: ParsedProductionWrite | null;
  /** Why it can't be shown, or null. */
  readonly why: string | null;
}

export interface RequestDraft {
  readonly open: boolean;
  readonly mount: TrainMount | null;
  readonly picked: readonly string[];
  readonly reason: string;
}

export interface ApproveFailure {
  readonly text: string;
  readonly reason: string | null;
}

export interface ControllerSnapshot {
  readonly mount: TrainMount | null;
  readonly controller: ParsedControllerState;
  /** Visible writes, including outcomes this page has not cleared. */
  readonly writesRead: readonly ParsedProductionWrite[];
  readonly approveArm: ApproveArm | null;
  readonly approving: string | null;
  readonly liftArm: LiftArm | null;
  readonly lifting: string | null;
  /** The PR whose Hold is being sent (#1591). */
  readonly holding: string | null;
  readonly releaseArm: ReleaseArm | null;
  /** The releaseKey of the button being sent. */
  readonly releaseSending: string | null;
  /** Why the last button in a repo's row did nothing. One that worked shows in the row itself. */
  readonly releaseFailure: { readonly repo: string; readonly text: string } | null;
  readonly approveNotes: ReadonlyMap<string, ControllerMessage>;
  readonly approveFailures: ReadonlyMap<string, ApproveFailure>;
  readonly approvedOffers: ApprovedOffers;
  readonly refreshWaits: ReadonlyMap<string, RefreshWait>;
  readonly trainArm: TrainArm | null;
  readonly strandedArm: StrandedArm | null;
  readonly strandedWaitingRefresh: boolean;
  readonly liveMount: TrainMount | null;
  readonly liveUpdate: ParsedLiveUpdate | null;
  readonly liveUpdateArm: LiveUpdateArm | null;
  readonly liveUpdateOverrideArm: LiveUpdateOverrideArm | null;
  readonly liveUpdateNote: ControllerMessage | null;
  readonly trainReasons: Readonly<Record<TrainReasonKind, string>>;
  readonly trainSending: TrainWriteKind | null;
  readonly trainNote: ControllerMessage | null;
  /** The banner under the live line, shown from the top bar's train icon. */
  readonly trainShown: boolean;
  /** The list of production writes under way, shown from the top bar's running icon (#1638). */
  readonly jobsShown: boolean;
  readonly request: RequestDraft;
  readonly writeArm: WriteArm | null;
  readonly writeReason: string;
  readonly writeSending: string | null;
  readonly writeNote: WriteNote | null;
  readonly writeOpen: number | null;
  readonly writeDetail: WriteDetail | null;
  /** The series file the overlay shows, one at a time (#1104). */
  readonly seriesFile: SeriesFileView | null;
  readonly writing: boolean;
  /** Bumped whenever `controller.ok`, `controller.why`, or `controller.raw` changes. */
  readonly controllerChangeSeq: number;
  /** Bumped whenever detail-pane controller state (items, arms, notes, refresh waits, writes) changes. */
  readonly detailDirtySeq: number;
  /** Bumped whenever Request deploy's draft is cleared (mount change or successful request). */
  readonly reqClearSeq: number;
}

export interface ControllerStoreConfig {
  readonly trainClient: TrainClient;
  readonly apiClient?: ApiClient | null | undefined;
  readonly storage?: ControllerStorageLike | null | undefined;
  readonly now?: (() => number) | undefined;
  readonly setTimeoutImpl?: ((fn: () => void, ms: number) => unknown) | undefined;
  readonly clearTimeoutImpl?: ((id: unknown) => void) | undefined;
  /** Optional hook to detect focus/text on an armed train reason input. */
  readonly isTrainReasonActive?: ((kind: TrainReasonKind) => boolean) | undefined;
  /** Optional hook to detect focus/text on an armed production-write reject input. */
  readonly isWriteReasonActive?: (() => boolean) | undefined;
  /** Called synchronously when a train strip action disarms (e.g. to clear an uncontrolled input). */
  readonly onTrainDisarm?: ((kind: TrainStripAction) => void) | undefined;
  /** Whether a read queued behind one in flight may still start (#1302: not once the page is hidden). */
  readonly mayReadAgain?: (() => boolean) | undefined;
}

export interface SendRequestOverride {
  readonly repos?: readonly string[] | undefined;
  readonly reason?: string | undefined;
}

export interface ControllerStore {
  getSnapshot(): ControllerSnapshot;
  subscribe(listener: () => void): () => void;
  /** Sync mount immediately from `/api/state`, dropping old project state even if a read is stalled. */
  syncMount(appState: ControllerAppState | null): MountResolution;
  /** Single-flight coalescing controller state read. */
  poll(): Promise<void>;
  /** Two-tap PR approve (500 ms grace, 10 s disarm, 409 stale auto-refresh/resend). */
  approveTap(ref: string): void;
  /** Two-tap Merge anyway: lifts Trakker's hold on an approved PR (#505). */
  liftTap(ref: string): void;
  /** The owner's Hold on an approved PR (#1591), after its second tap. */
  holdPr(ref: string, reason: string): void;
  /** Two-tap button in the Releases panel. */
  releaseTap(action: ReleaseAction): void;
  dismissApproveFailure(ref: string): void;
  trainTap(kind: TrainStripAction): void;
  trainConfirm(kind: TrainStripAction, reasonOverride?: string): void;
  setTrainReason(kind: TrainReasonKind, value: string): void;
  /** Keeps the 10 s disarm timer alive while the reason input is focused. */
  setTrainReasonFocused(kind: TrainReasonKind, focused: boolean): void;
  disarmTrain(): void;
  /** Show or hide the train banner; hiding disarms its actions. */
  toggleTrain(): void;
  /** Show or hide the list of production writes under way. */
  toggleJobs(): void;
  /** Two-tap deploy for stranded merged work pinned to the SHAs shown on the page. */
  strandedTap(): void;
  /** Two-tap update for a local live checkout behind origin/main, pinned to the shown SHA. */
  liveUpdateTap(): void;
  /** Two-tap Deploy now override when the live update is held on another train (#1361). */
  liveUpdateOverrideTap(): void;
  disarmLiveUpdate(): void;
  dismissLiveUpdateNote(): void;
  dismissTrainNote(): void;
  reqTap(): void;
  /** Close the Request deploy picker while preserving its draft for the current mount. */
  closeRequest(): void;
  /** Close the Request deploy picker and drop its draft. */
  clearRequest(): void;
  toggleRequestRepo(repo: string, checked: boolean): void;
  setRequestReason(value: string): void;
  sendRequest(override?: SendRequestOverride): void;
  openWrite(id: number): void;
  /** Show one file of the open write's series, or hide it when it's the one shown (#1104). */
  toggleSeriesFile(id: number, index: number): void;
  closeWrite(): void;
  dismissWrite(id: number): void;
  /** Merge server-persisted dismissed write tokens and migrate legacy localStorage once (#925). */
  applyServerDismissed(dismissedMap: Readonly<Record<string, readonly string[]>> | null | undefined): void;
  handleStorageEvent(key: string | null): void;
  writeTap(kind: WriteActionKind, id: number, reasonOverride?: string): void;
  writeConfirm(reasonOverride?: string): void;
  setWriteReason(value: string): void;
  setWriteReasonFocused(focused: boolean): void;
  dispose(): void;
}

function nonEmptyText(v: unknown): string | null {
  return typeof v === "string" && v ? v : null;
}

/** Resolve the release controller mount named by `/api/state`. */
export function mountOfState(appState: ControllerAppState | null): MountResolution {
  if (!appState || appState.mode !== "tailnet") {
    return { mount: null, why: "loopback page", line: LOOPBACK_LINE };
  }
  const mount = parseMount(appState.train_mount);
  if (!mount) {
    return {
      mount: null,
      why: nonEmptyText(appState.train_mount_problem) || "this page was given no release controller mount",
    };
  }
  return { mount };
}

/** Release controller store enforcing mount isolation and a single in-flight write lock. */
export function createControllerStore(config: ControllerStoreConfig): ControllerStore {
  const trainClient = config.trainClient;
  const now = config.now ?? (() => Date.now());
  const schedule = config.setTimeoutImpl ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
  const cancelTimer =
    config.clearTimeoutImpl ?? ((id: unknown) => clearTimeout(id as ReturnType<typeof setTimeout>));

  let lastAppState: ControllerAppState | null = null;
  let currentMount: TrainMount | null = null;
  let controller: ParsedControllerState = noController("release controller not read yet");
  let writesRead: readonly ParsedProductionWrite[] = [];

  let approveArm: ApproveArm | null = null;
  let approveArmTimer: unknown = null;
  let approving: string | null = null;
  let liftArm: LiftArm | null = null;
  let liftArmTimer: unknown = null;
  let lifting: string | null = null;
  let holding: string | null = null;
  let releaseArm: ReleaseArm | null = null;
  let releaseArmTimer: unknown = null;
  let releaseSending: string | null = null;
  let releaseFailure: { readonly repo: string; readonly text: string } | null = null;
  let approveNotes = new Map<string, ApproveNote>();
  let approveFailures = new Map<string, ApproveFailure>();
  const approvedByMount = new Map<TrainMount, Map<string, ReadonlySet<string>>>();
  let refreshWaits = new Map<string, RefreshWait>();

  let trainArm: TrainArm | null = null;
  let trainArmTimer: unknown = null;
  let strandedArm: StrandedArm | null = null;
  let strandedArmTimer: unknown = null;
  let strandedStaleWait: StrandedStaleWait | null = null;
  let liveMount: TrainMount | null = null;
  let liveUpdate: ParsedLiveUpdate | null = null;
  let liveUpdateArm: LiveUpdateArm | null = null;
  let liveUpdateOverrideArm: LiveUpdateOverrideArm | null = null;
  let liveUpdateArmTimer: unknown = null;
  let liveUpdateNote: ControllerMessage | null = null;
  let trainReasons: Record<TrainReasonKind, string> = { override: "", abandon: "" };
  let trainReasonFocused: TrainReasonKind | null = null;
  let trainSending: TrainWriteKind | null = null;
  let trainNote: ControllerMessage | null = null;
  let trainShown = false;
  let jobsShown = false;
  let trainReadable = false; // whether the last emit could read the controller
  let trainNoteUnread = false; // a write's answer no good read has followed yet

  let reqOpen = false;
  let reqMount: TrainMount | null = null;
  let reqPicked = new Set<string>();
  let reqReason = "";
  let reqClearSeq = 0;

  let writeArm: WriteArm | null = null;
  let writeArmTimer: unknown = null;
  let writeReason = "";
  let writeReasonFocused = false;
  let writeSending: string | null = null;
  let writeNote: WriteNote | null = null;
  let writeOpen: number | null = null;
  let writeDetail: WriteDetail | null = null;
  let writeDetailRead = 0; // bumped for each read, so an answer to an older one is dropped
  let seriesFile: SeriesFileView | null = null;
  let seriesFileRead = 0;
  const writeSuccessTimers = new Map<number, unknown>();
  const writeExpiryTimers = new Map<number, unknown>();
  // Remember timed-out IDs only while the controller still lists them, so polls cannot revive them.
  const fadedExpiries = new Set<number>();
  const dismissedWrites = new Map<TrainMount, Set<string>>();
  const pendingDismissed = new Map<TrainMount, Set<string>>();
  const pendingLegacyMounts = new Map<TrainMount, Set<string>>();
  const flushingDismissed = new Set<TrainMount>();
  const migratedMounts = new Set<TrainMount>();

  // A slow Update owner must not hold up the open project's release controls.
  const polling = new Map<TrainMount, Promise<void>>();
  const pollAgain = new Set<TrainMount>();

  // Monotonic counters bumped when controller state or detail views change.
  let controllerChangeSeq = 0;
  let detailDirtySeq = 0;

  const listeners = new Set<() => void>();

  function isWriting(): boolean {
    return approving !== null || lifting !== null || holding !== null || releaseSending !== null ||
      trainSending !== null || writeSending !== null;
  }

  function currentPickedRepos(): readonly string[] {
    const r = controller.ok ? controller.request : null;
    if (!r) return Array.from(reqPicked);
    return r.repos.filter((repo) => reqPicked.has(repo));
  }

  function approvedOffers(): ApprovedOffers | undefined {
    return currentMount === null ? undefined : approvedByMount.get(currentMount);
  }

  function buildSnapshot(): ControllerSnapshot {
    return Object.freeze({
      mount: currentMount,
      controller,
      writesRead,
      approveArm,
      approving,
      liftArm,
      lifting,
      holding,
      releaseArm,
      releaseSending,
      releaseFailure,
      approveNotes: new Map(approveNotes),
      approveFailures: new Map(approveFailures),
      approvedOffers: new Map(approvedOffers()),
      refreshWaits: new Map(refreshWaits),
      trainArm,
      strandedArm,
      strandedWaitingRefresh: strandedStaleWait !== null,
      liveMount,
      liveUpdate,
      liveUpdateArm,
      liveUpdateOverrideArm,
      liveUpdateNote,
      trainReasons: Object.freeze({ ...trainReasons }),
      trainSending,
      trainNote,
      trainShown,
      jobsShown,
      request: Object.freeze({
        open: reqOpen,
        mount: reqMount,
        picked: Object.freeze(currentPickedRepos()),
        reason: reqReason,
      }),
      writeArm,
      writeReason,
      writeSending,
      writeNote,
      writeOpen,
      writeDetail,
      seriesFile,
      writing: isWriting(),
      controllerChangeSeq,
      detailDirtySeq,
      reqClearSeq,
    });
  }

  let snapshot: ControllerSnapshot = buildSnapshot();

  function emit(): void {
    // The banner goes with the icon, so the next train starts hidden. An unreadable controller hides the icon too, but
    // closes the banner only as reads start failing, and not over a write's unread answer: either shows on recovery.
    const lostRead = trainReadable && !controller.ok && !(trainNoteUnread && trainNote !== null);
    trainReadable = controller.ok;
    const nothingToShow = controller.ok && !somethingToShow();
    if (trainShown && trainSending === null && (lostRead || nothingToShow)) {
      trainShown = false;
    }
    if (!writesRead.some(writeIsJob)) jobsShown = false;
    snapshot = buildSnapshot();
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function somethingToShow(): boolean {
    return controller.train !== null || controller.stranded !== null || trainNote !== null || controller.releases.length > 0;
  }

  function fromMount(words: ControllerMessage, mount: TrainMount): ControllerMessage {
    return mount === currentMount ? words : { bad: words.bad, text: "from " + mount + ": " + words.text };
  }


  function clearApproveTimer(): void {
    if (approveArmTimer !== null) {
      cancelTimer(approveArmTimer);
      approveArmTimer = null;
    }
  }

  function clearLiveUpdateTimer(): void {
    if (liveUpdateArmTimer !== null) {
      cancelTimer(liveUpdateArmTimer);
      liveUpdateArmTimer = null;
    }
  }

  function disarmLiveUpdateInternal(): void {
    liveUpdateArm = null;
    liveUpdateOverrideArm = null;
    clearLiveUpdateTimer();
  }

  function armLiveUpdateTimer(): void {
    clearLiveUpdateTimer();
    liveUpdateArmTimer = schedule(() => {
      liveUpdateArmTimer = null;
      if (!liveUpdateArm && !liveUpdateOverrideArm) return;
      disarmLiveUpdateInternal();
      emit();
    }, TRAIN.confirmMs);
  }

  function disarmApproveInternal(): void {
    approveArm = null;
    clearApproveTimer();
  }


  function disarmLiftInternal(): void {
    liftArm = null;
    if (liftArmTimer !== null) {
      cancelTimer(liftArmTimer);
      liftArmTimer = null;
    }
  }

  function disarmReleaseInternal(): void {
    releaseArm = null;
    if (releaseArmTimer !== null) {
      cancelTimer(releaseArmTimer);
      releaseArmTimer = null;
    }
  }

  function clearTrainTimer(): void {
    if (trainArmTimer !== null) {
      cancelTimer(trainArmTimer);
      trainArmTimer = null;
    }
  }

  function disarmTrainInternal(): void {
    if (trainArm) {
      const kind = trainArm.kind;
      if (kind === "override" || kind === "abandon") {
        trainReasons = { ...trainReasons, [kind]: "" };
        if (trainReasonFocused === kind) trainReasonFocused = null;
      }
      config.onTrainDisarm?.(kind);
    }
    trainArm = null;
    clearTrainTimer();
  }

  function armTrainTimer(): void {
    clearTrainTimer();
    trainArmTimer = schedule(() => {
      trainArmTimer = null;
      if (!trainArm) return;
      if (trainArm.kind === "override" || trainArm.kind === "abandon") {
        const active = config.isTrainReasonActive
          ? config.isTrainReasonActive(trainArm.kind)
          : trainReasonFocused === trainArm.kind || trainReasons[trainArm.kind].length > 0;
        if (active) {
          armTrainTimer();
          return;
        }
      }
      disarmTrainInternal();
      emit();
    }, TRAIN.confirmMs);
  }

  function clearStrandedTimer(): void {
    if (strandedArmTimer !== null) {
      cancelTimer(strandedArmTimer);
      strandedArmTimer = null;
    }
  }

  function disarmStrandedInternal(): void {
    strandedArm = null;
    clearStrandedTimer();
  }

  function armStrandedTimer(): void {
    clearStrandedTimer();
    strandedArmTimer = schedule(() => {
      strandedArmTimer = null;
      if (!strandedArm) return;
      disarmStrandedInternal();
      emit();
    }, TRAIN.confirmMs);
  }


  function clearRequestInternal(): void {
    reqOpen = false;
    reqMount = null;
    reqPicked = new Set<string>();
    reqReason = "";
    reqClearSeq += 1;
  }


  function clearWriteTimer(): void {
    if (writeArmTimer !== null) {
      cancelTimer(writeArmTimer);
      writeArmTimer = null;
    }
  }

  function disarmWriteInternal(): void {
    writeArm = null;
    writeReason = "";
    writeReasonFocused = false;
    clearWriteTimer();
  }

  function armWriteTimer(): void {
    clearWriteTimer();
    writeArmTimer = schedule(() => {
      writeArmTimer = null;
      if (!writeArm) return;
      if (writeArm.kind === "reject") {
        const active = config.isWriteReasonActive
          ? config.isWriteReasonActive()
          : writeReasonFocused || writeReason.length > 0;
        if (active) {
          armWriteTimer();
          return;
        }
      }
      disarmWriteInternal();
      emit();
    }, TRAIN.confirmMs);
  }

  function writeOf(id: number): ParsedProductionWrite | null {
    return controller.ok ? controller.writes.find((w) => w.id === id) ?? null : null;
  }

  function shownWrites(): ParsedProductionWrite[] {
    return writesRead.filter(writeViewable);
  }

  function removeWriteRow(id: number): void {
    writesRead = writesRead.filter((w) => w.id !== id);
    detailDirtySeq += 1;
    emit();
  }

  function showExpiry(id: number): void {
    if (writeExpiryTimers.has(id) || fadedExpiries.has(id)) return;
    writeExpiryTimers.set(id, schedule(() => {
      writeExpiryTimers.delete(id);
      if (!writesRead.some((w) => w.id === id && w.state === "expired")) return;
      if (writeOf(id)?.state === "expired") fadedExpiries.add(id);
      if (writeOpen !== id) removeWriteRow(id);
    }, WRITE_EXPIRY_MS));
  }

  // A batch can fill the five recent outcomes between polls. Check missing approvals
  // one at a time, keeping only their summaries and never inferring expiry from absence.
  let checkingOutcomes = false;
  async function checkOutcomes(): Promise<void> {
    if (checkingOutcomes) return;
    checkingOutcomes = true;
    try {
      for (const row of writesRead) {
        if (!currentMount || row.state !== "checking outcome" || !writesRead.includes(row)) continue;
        let answer;
        try {
          answer = await trainClient.readWrite(currentMount, row.id, TRAIN_READ_MS);
        } catch {
          continue; // retry on the next poll without blocking the rest of the batch
        }
        if (!writesRead.includes(row)) continue; // another poll or mount superseded this read
        const { write } = parseWriteShow(answer, row.id);
        if (!write) continue;
        if (write.state === "expired" && write.hash === row.hash) {
          showExpiry(row.id);
          writesRead = writesRead.map((w) => w === row
            ? { ...row, state: "expired", reason: write.reason, endedAt: write.endedAt }
            : w);
          detailDirtySeq += 1;
          emit();
        } else {
          if (writeOpen === row.id) closeWriteInternal();
          removeWriteRow(row.id);
        }
      }
    } finally {
      checkingOutcomes = false;
    }
  }

  function updateWriteRows(next: readonly ParsedProductionWrite[]): void {
    const previous = new Map(writesRead.map((w) => [w.id, w]));
    const seen = new Set<number>();
    const dismissed = currentMount && dismissedWrites.get(currentMount);
    const visible = next.filter((w) => {
      seen.add(w.id);
      if (writeNeedsDismissal(w.state)) return !dismissed || !dismissed.has(writeDismissalToken(w));
      if (w.state === "expired") {
        if (!w.approvedAt || (fadedExpiries.has(w.id) && writeOpen !== w.id)) return false;
        if (previous.get(w.id)?.state !== "expired") showExpiry(w.id);
        return true;
      }
      if (w.state !== "succeeded") return OPEN_WRITE_STATES.has(w.state);
      if (writeSuccessTimers.has(w.id)) return true;
      const before = previous.get(w.id);
      if (!before || !OPEN_WRITE_STATES.has(before.state)) return false;
      writeSuccessTimers.set(w.id, schedule(() => {
        writeSuccessTimers.delete(w.id);
        if (writesRead.some((row) => row.id === w.id && row.state === "succeeded")) removeWriteRow(w.id);
      }, WRITE_SUCCESS_MS));
      return true;
    });
    for (const id of fadedExpiries) if (!seen.has(id)) fadedExpiries.delete(id);
    // A newer result can push an outcome out of the controller's recent window before the owner sees it.
    const retained: ParsedProductionWrite[] = [];
    for (const w of writesRead) {
      if (seen.has(w.id)) continue;
      if (w.state === "approved" && w.expiresAt) {
        retained.push({ ...w, state: "checking outcome", reason: null, canApprove: false, canReject: false });
      } else if (w.state === "expired" || w.state === "checking outcome" || writeNeedsDismissal(w.state) ||
          (w.state === "succeeded" && writeSuccessTimers.has(w.id))) {
        retained.push(w);
      }
    }
    writesRead = [...visible, ...retained];
    void checkOutcomes();
  }

  function clearWriteOutcomeTimers(): void {
    for (const timer of writeSuccessTimers.values()) cancelTimer(timer);
    writeSuccessTimers.clear();
    for (const timer of writeExpiryTimers.values()) cancelTimer(timer);
    writeExpiryTimers.clear();
    fadedExpiries.clear();
  }

  function checkWriteArmInternal(): void {
    if (!writeArm) return;
    if (
      !controller.ok &&
      writeArm.kind === "reject" &&
      currentMount === writeArm.mount &&
      writesRead.some((x) => x.id === writeArm!.id && x.hash === writeArm!.hash)
    ) {
      return;
    }
    const w = writeOf(writeArm.id);
    const offered = Boolean(w && (writeArm.kind === "approve" ? w.canApprove && shownInFull(w) : w.canReject));
    if (!offered || !w || w.hash !== writeArm.hash || currentMount !== writeArm.mount) {
      disarmWriteInternal();
    }
  }

  /** Whether the overlay shows this write in full, as state lists it now: what Approve needs (#1107). */
  function shownInFull(w: ParsedProductionWrite): boolean {
    const full = writeDetail && writeDetail.id === w.id ? writeDetail.write : null;
    return full !== null && full.hash !== null && full.hash === w.hash;
  }

  /** GET write-show for the open write; the answer counts only while that write is still open on this mount. */
  async function readWriteDetail(id: number): Promise<void> {
    const mount = currentMount;
    if (!mount) {
      emit();
      return;
    }
    const read = ++writeDetailRead;
    writeDetail = { id, write: null, why: null };
    emit();
    let answer;
    try {
      answer = await trainClient.readWrite(mount, id, TRAIN_READ_MS);
    } catch {
      answer = { mount, status: 0, body: null };
    }
    if (read !== writeDetailRead || writeOpen !== id || currentMount !== mount) return;
    const parsed = parseWriteShow(answer, id);
    const listed = writeOf(id);
    if (parsed.write && listed && parsed.write.hash !== listed.hash) {
      writeDetail = { id, write: null, why: "write " + id + " changed while this page read it: read it again" };
    } else {
      writeDetail = { id, write: parsed.write, why: parsed.why };
    }
    checkWriteArmInternal();
    detailDirtySeq += 1;
    emit();
  }

  function closeWriteInternal(): void {
    if (writeOpen !== null && !writeExpiryTimers.has(writeOpen)) {
      writesRead = writesRead.filter((w) => w.id !== writeOpen || w.state !== "expired");
    }
    writeOpen = null;
    writeDetail = null;
    writeDetailRead += 1;
    seriesFile = null;
    seriesFileRead += 1;
    disarmWriteInternal();
  }


  function getStorage(): ControllerStorageLike | null {
    if (config.storage !== undefined) return config.storage;
    try {
      return typeof localStorage !== "undefined" ? localStorage : null;
    } catch {
      return null;
    }
  }

  function dismissedKey(mount: TrainMount): string {
    return DISMISSED_WRITES_KEY_PREFIX + mount;
  }

  function writeDismissalToken(w: Pick<ParsedProductionWrite, "id" | "proposedAt" | "hash">): string {
    return JSON.stringify([w.id, w.proposedAt ?? "", w.hash ?? ""]);
  }

  function readDismissed(mount: TrainMount): Set<string> {
    const existing = dismissedWrites.get(mount) ?? new Set<string>();
    try {
      const raw = getStorage()?.getItem(dismissedKey(mount));
      if (raw) {
        const parsed: unknown = JSON.parse(raw);
        if (Array.isArray(parsed)) {
          for (const v of parsed) {
            if (typeof v === "string" && v.length > 0) existing.add(v);
          }
        }
      }
    } catch {
      /* keep in-memory dismissals for this tab */
    }
    dismissedWrites.set(mount, existing);
    return existing;
  }

  function writeDismissed(mount: TrainMount, dismissed: ReadonlySet<string>): void {
    try {
      const tokens = Array.from(dismissed).slice(-MAX_DISMISSED_WRITES);
      getStorage()?.setItem(dismissedKey(mount), JSON.stringify(tokens));
    } catch {
      /* kept in memory for this tab */
    }
  }

  function postDismissed(mount: TrainMount, ids: readonly string[]): Promise<boolean> {
    if (!config.apiClient || ids.length === 0) return Promise.resolve(true);
    return config.apiClient
      .request("/api/writes/dismiss", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mount, ids }),
      })
      .then(() => true)
      .catch(() => false);
  }

  function clearLegacyMountIfConfirmed(mount: TrainMount, confirmedIds: Iterable<string>): void {
    const legacy = pendingLegacyMounts.get(mount);
    if (!legacy) return;
    for (const id of confirmedIds) legacy.delete(id);
    if (legacy.size === 0) {
      pendingLegacyMounts.delete(mount);
      try {
        getStorage()?.removeItem?.(dismissedKey(mount));
      } catch {
        /* ignore */
      }
    }
  }

  function flushPendingDismissed(mount: TrainMount): void {
    if (!config.apiClient || flushingDismissed.has(mount)) return;
    const pending = pendingDismissed.get(mount);
    if (!pending || pending.size === 0) return;
    flushingDismissed.add(mount);
    const batch = Array.from(pending).slice(-MAX_DISMISSED_WRITES);
    void postDismissed(mount, batch).then((ok) => {
      flushingDismissed.delete(mount);
      if (ok) {
        const currentPending = pendingDismissed.get(mount);
        if (currentPending) {
          for (const id of batch) currentPending.delete(id);
          if (currentPending.size === 0) pendingDismissed.delete(mount);
        }
        clearLegacyMountIfConfirmed(mount, batch);
        if (pendingDismissed.has(mount)) {
          flushPendingDismissed(mount);
        }
      }
    });
  }

  function setMountInternal(mount: TrainMount | null): void {
    if (mount === currentMount) return;
    currentMount = mount;
    if (mount && !config.apiClient) readDismissed(mount);
    approveNotes = new Map<string, ApproveNote>();
    approveFailures = new Map<string, ApproveFailure>();
    refreshWaits = new Map<string, RefreshWait>();
    trainNote = null;
    releaseFailure = null;
    strandedStaleWait = null;
    disarmStrandedInternal();
    writeNote = null;
    clearWriteOutcomeTimers();
    writesRead = [];
    closeWriteInternal();
    clearRequestInternal();
  }

  function settleRefreshInternal(): boolean {
    let changed = false;
    for (const r of Array.from(refreshWaits.values())) {
      if (r.mount !== currentMount) {
        refreshWaits.delete(r.item);
        changed = true;
        continue;
      }
      // The bound first: a tab asleep past it never sends the approval when it wakes, whatever the facts say.
      if (now() >= r.until) {
        refreshWaits.delete(r.item);
        const msg = "the refresh from GitHub didn't finish, so nothing was approved";
        approveNotes.set(r.item, { bad: true, text: msg });
        approveFailures.set(r.item, { text: msg, reason: null });
        changed = true;
        continue;
      }
      if (!(controller.ok && controller.asOf !== null && controller.asOf > r.asOf)) continue;
      const it = controller.items.get(r.item);
      const resend = Boolean(it && it.canApprove && it.head === r.head && it.mark === r.mark
        && !offerWasApproved(approvedOffers(), it));
      if (resend && isWriting()) continue; // another write is out: the read after it settles this one
      refreshWaits.delete(r.item);
      changed = true;
      if (resend) {
        void sendApprove(r, true); // the commit he saw, still offered as he saw it: his approval stands
      } else if (it && it.head && it.head !== r.head) {
        const msg = "the PR changed since you looked: approve again";
        approveNotes.set(r.item, { bad: true, text: msg });
        approveFailures.set(r.item, { text: msg, reason: it.reason });
      } else if (it && it.canApprove && !offerWasApproved(approvedOffers(), it)) {
        approveNotes.delete(r.item);
        approveFailures.set(r.item, {
          text: "the PR offer changed since you looked: review and approve again",
          reason: null,
        });
      } else {
        approveNotes.delete(r.item); // the state's own reason shows, as for any PR it can't offer
        if (!it) {
          approveFailures.set(r.item, {
            text: "Not approved: the PR is no longer on the release board",
            reason: null,
          });
        } else if (!offerWasApproved(approvedOffers(), it)) {
          approveFailures.set(r.item, { text: "Not approved.", reason: it.reason });
        }
      }
    }
    return changed;
  }

  function applyLiveUpdate(next: ParsedControllerState): void {
    liveUpdate = next.liveUpdate;
    if (liveUpdateArm && (
      !liveUpdate?.canUpdate ||
      liveUpdate.repo !== liveUpdateArm.repo ||
      liveUpdate.target !== liveUpdateArm.sha ||
      liveMount !== liveUpdateArm.mount
    )) {
      disarmLiveUpdateInternal();
    }
    if (liveUpdateOverrideArm && (
      !liveUpdate?.holdOverride ||
      liveUpdate.holdOverride.wave !== liveUpdateOverrideArm.wave ||
      liveUpdate.holdOverride.pin !== liveUpdateOverrideArm.pin ||
      liveUpdate.holdOverride.sha !== liveUpdateOverrideArm.sha ||
      liveMount !== liveUpdateOverrideArm.mount
    )) {
      disarmLiveUpdateInternal();
    }
    if (next.ok && next.liveUpdate === null && liveUpdateNote && !liveUpdateNote.bad) {
      liveUpdateNote = null;
    }
  }

  function applyController(next: ParsedControllerState): void {
    const armedBefore = approveArm;
    if (approveArm) {
      const it = next.ok ? next.items.get(approveArm.item) ?? null : null;
      if (
        !it ||
        !it.canApprove ||
        offerWasApproved(approvedOffers(), it) ||
        it.head !== approveArm.head ||
        it.mark !== approveArm.mark ||
        currentMount !== approveArm.mount
      ) {
        disarmApproveInternal();
      }
    }
    if (liftArm) {
      const hold = next.ok ? next.items.get(liftArm.item)?.hold : null;
      if (hold?.id !== liftArm.hold || currentMount !== liftArm.mount) disarmLiftInternal();
    }
    if (releaseArm && (!releaseOffered(next.releases, releaseArm.key) || currentMount !== releaseArm.mount)) {
      disarmReleaseInternal();
    }
    if (trainArm) {
      const t = next.ok ? next.train : null;
      if (
        !t ||
        !t[trainArm.kind].can ||
        t.wave !== trainArm.wave ||
        t.pin !== trainArm.pin ||
        t.token !== trainArm.token ||
        currentMount !== trainArm.mount
      ) {
        disarmTrainInternal();
      }
    }
    if (strandedArm) {
      const s = next.ok && next.train === null ? next.stranded : null;
      if (!s || !s.canDeploy || s.signature !== strandedArm.signature || currentMount !== strandedArm.mount) {
        disarmStrandedInternal();
      }
    }
    if (strandedStaleWait) {
      if (currentMount !== strandedStaleWait.mount) {
        strandedStaleWait = null;
      } else if (next.ok) {
        const s = next.train === null ? next.stranded : null;
        const fresher =
          next.asOf !== null &&
          (strandedStaleWait.asOf === null || next.asOf > strandedStaleWait.asOf);
        if (next.train !== null || !s || s.signature !== strandedStaleWait.signature || fresher) {
          strandedStaleWait = null;
        }
      }
    }
    const changed = next.ok !== controller.ok || next.why !== controller.why || next.raw !== controller.raw;
    controller = next;
    if (next.ok) {
      trainNoteUnread = false;
      updateWriteRows(next.writes);
      for (const [ref, note] of approveNotes) {
        const offer = next.items.get(ref);
        if (note.approvedMark && offer?.canApprove && !offerWasApproved(approvedOffers(), offer)) {
          approveNotes.delete(ref);
        }
      }
    }
    checkWriteArmInternal();
    if (writeOpen !== null && !shownWrites().some((w) => w.id === writeOpen)) {
      closeWriteInternal();
    }
    const hasRequest = Boolean(next.ok && lastAppState && lastAppState.mode === "tailnet" && next.request);
    if (!hasRequest && reqOpen) {
      reqOpen = false;
    }
    if (changed) controllerChangeSeq += 1;
    const settled = settleRefreshInternal();
    if (changed || settled || approveArm !== armedBefore) detailDirtySeq += 1;
    emit();
    // State lists the open write with another hash: what the overlay shows isn't it any more, so read it again.
    const listed = writeOpen !== null ? writeOf(writeOpen) : null;
    if (listed && writeDetail?.write && writeDetail.write.hash !== listed.hash) {
      void readWriteDetail(listed.id);
    }
  }

  function syncMount(appState: ControllerAppState | null): MountResolution {
    lastAppState = appState;
    const m = mountOfState(appState);
    // Older pages only advertised their own controller. An explicit null means no unique owner.
    const owner = appState?.mode !== "tailnet" ? null
      : appState.live_train_mount === undefined ? m.mount : parseMount(appState.live_train_mount);
    if (owner !== liveMount || m.mount !== currentMount) {
      liveMount = owner;
      liveUpdate = null;
      liveUpdateNote = null;
      disarmLiveUpdateInternal();
      if (m.mount === currentMount) emit();
    }
    if (m.mount === currentMount) return m;
    setMountInternal(m.mount);
    applyController(
      m.mount ? noController("reading the release controller at " + m.mount) : noController(m.why || "no mount", m.line),
    );
    return m;
  }

  async function pollOnce(mount: TrainMount): Promise<void> {
    const local = currentMount;
    const owner = liveMount;
    if (!lastAppState || (mount !== local && mount !== owner)) return;
    // An in-flight poll cannot clear a failure first seen in a later stream update.
    const exclusions = new Map<string, string>();
    for (const agent of lastAppState.agents ?? []) {
      for (const pr of agent.working_on?.prs ?? []) {
        if (pr.train_excluded && pr.train_excluded_reason) exclusions.set(pr.ref, pr.train_excluded_reason);
      }
    }
    const answer = await trainClient.readState(mount, TRAIN_READ_MS);
    if (answer.mount !== mount || currentMount !== local || liveMount !== owner) return;
    const next = parseTrainState(answer, mount === local ? exclusions : undefined);
    if (mount === owner) applyLiveUpdate(next);
    if (mount === local) applyController(next);
    else emit();
  }

  function pollMount(mount: TrainMount): Promise<void> {
    const busy = polling.get(mount);
    if (busy) {
      pollAgain.add(mount);
      return busy;
    }
    const pending = (async () => {
      try {
        do {
          await pollOnce(mount);
        } while (pollAgain.delete(mount) && (config.mayReadAgain?.() ?? true));
      } finally {
        polling.delete(mount);
        pollAgain.delete(mount);
      }
    })();
    polling.set(mount, pending);
    return pending;
  }

  async function poll(): Promise<void> {
    if (!lastAppState) return;
    const m = syncMount(lastAppState);
    if (!m.mount) applyController(noController(m.why || "no mount", m.line));
    await Promise.all([
      m.mount && pollMount(m.mount),
      liveMount && liveMount !== m.mount && pollMount(liveMount),
    ]);
  }

  async function sendApprove(a: Pick<ApproveArm, "item" | "head" | "mark" | "mount">, resend: boolean): Promise<void> {
    const sent = { item: a.item, head: a.head, mark: a.mark };
    const mount = a.mount;
    if (!mount) return;
    const asOf = controller.asOf;
    const mergesOnly = controller.ok && controller.request?.mergesOnly === true;
    approving = sent.item;
    approveFailures.delete(sent.item);
    if (!resend) disarmApproveInternal();
    detailDirtySeq += 1;
    emit();

    let answer;
    try {
      answer = await trainClient.post(mount, "approve", sent);
    } finally {
      approving = null;
    }

    const b = answer.body as { stale?: unknown } | null;
    if (!resend && answer.status === 409 && b && b.stale === true && answer.mount === currentMount && asOf !== null) {
      refreshWaits.set(sent.item, {
        item: sent.item,
        head: sent.head,
        mark: sent.mark,
        mount,
        asOf,
        until: now() + TRAIN.refreshMs,
      });
      approveNotes.set(sent.item, { bad: false, text: "Refreshing from GitHub…" });
    } else {
      const words = approveWords(answer, sent, mergesOnly);
      if (!words.bad) {
        // A poll can still return the accepted mark. A different mark is a new ledger offer.
        const offers = approvedByMount.get(mount) ?? new Map<string, ReadonlySet<string>>();
        offers.set(sent.item, new Set([...(offers.get(sent.item) ?? []), sent.mark]));
        approvedByMount.set(mount, offers);
      }
      const note = fromMount(words, answer.mount);
      approveNotes.set(sent.item, !words.bad && answer.mount === currentMount ? { ...note, approvedMark: sent.mark } : note);
      if (words.bad) {
        approveFailures.set(sent.item, { text: note.text, reason: null });
      } else {
        approveFailures.delete(sent.item);
      }
    }
    detailDirtySeq += 1;
    emit();
    void poll();
  }

  async function sendTrain(
    kind: TrainWriteKind,
    body: Record<string, unknown>,
    mount: TrainMount,
  ): Promise<void> {
    trainSending = kind;
    disarmTrainInternal();
    detailDirtySeq += 1;
    emit();

    let answer;
    try {
      answer = await trainClient.post(mount, kind as TrainWriteRoute, body);
    } finally {
      trainSending = null;
    }

    const words = trainWords(answer);
    if (kind === "request") {
      trainNote = fromMount({ bad: words.bad, text: "Request deploy: " + words.text }, answer.mount);
      trainNoteUnread = true;
      // The picker closes on success, so the banner opens to show the owner the answer to their own request.
      trainShown = true;
      if (!words.bad && answer.mount === currentMount) clearRequestInternal();
    } else {
      trainNote = fromMount(words, answer.mount);
      trainNoteUnread = true;
    }
    detailDirtySeq += 1;
    emit();
    void poll();
  }

  async function sendStranded(arm: StrandedArm): Promise<void> {
    const asOf = controller.asOf;
    const summary = arm.items.join(", ") || arm.repos.join(", ");
    const reason = ("deploy stranded merged work: " + summary).slice(0, TRAIN.reasonMax);
    const body = { repos: [...arm.repos], reason, shas: { ...arm.shas } };
    trainSending = "stranded";
    disarmStrandedInternal();
    detailDirtySeq += 1;
    emit();

    let answer;
    try {
      answer = await trainClient.post(arm.mount, "request", body);
    } finally {
      trainSending = null;
    }

    const parsedBody = answer.body as { stale?: unknown } | null;
    const isStale = answer.status === 409 && Boolean(parsedBody && parsedBody.stale === true);
    // Never auto-resend a stale SHA-pinned deploy; wait for fresh facts so the owner reviews any new commits.
    if (isStale && answer.mount === currentMount) {
      strandedStaleWait = { mount: arm.mount, asOf, signature: arm.signature };
    }
    trainNote = fromMount(trainWords(answer), answer.mount);
    trainNoteUnread = true;
    detailDirtySeq += 1;
    emit();
    void poll();
  }

  async function sendLiveUpdate(arm: LiveUpdateArm): Promise<void> {
    trainSending = "live-update";
    disarmLiveUpdateInternal();
    emit();

    let answer;
    try {
      answer = await trainClient.post(arm.mount, "live-update", { repo: arm.repo, sha: arm.sha });
    } finally {
      trainSending = null;
    }

    if (answer.mount === liveMount) liveUpdateNote = trainWords(answer);
    emit();
    void poll();
  }

  async function sendLiveUpdateOverride(arm: LiveUpdateOverrideArm): Promise<void> {
    trainSending = "live-update";
    disarmLiveUpdateInternal();
    emit();

    let answer;
    try {
      answer = await trainClient.post(arm.mount, "override", {
        wave: arm.wave,
        pin: arm.pin,
        reason: "Deploy now from live update",
        window_only: true,
      });
    } finally {
      trainSending = null;
    }

    if (answer.mount === liveMount) liveUpdateNote = trainWords(answer);
    emit();
    void poll();
  }

  async function sendWrite(
    kind: WriteActionKind,
    body: Record<string, unknown> & { readonly id: number },
    mount: TrainMount,
  ): Promise<void> {
    writeSending = kind + ":" + body.id;
    disarmWriteInternal();
    detailDirtySeq += 1;
    emit();

    let answer;
    try {
      answer = await trainClient.post(mount, kind === "approve" ? "write-approve" : "write-reject", body);
    } finally {
      writeSending = null;
    }

    const words = fromMount(trainWords(answer), answer.mount);
    writeNote = { id: body.id, bad: words.bad, text: words.text };
    detailDirtySeq += 1;
    emit();
    void poll();
  }


  function approveTap(ref: string): void {
    if (isWriting() || refreshWaits.has(ref)) return;
    const it = controller.ok ? controller.items.get(ref) ?? null : null;
    if (!it || !it.canApprove || !it.head || !it.mark || !currentMount || offerWasApproved(approvedOffers(), it)) return;
    const t = now();
    if (
      !approveArm ||
      approveArm.item !== ref ||
      approveArm.head !== it.head ||
      approveArm.mark !== it.mark ||
      approveArm.mount !== currentMount
    ) {
      disarmApproveInternal();
      approveArm = { item: ref, head: it.head, mark: it.mark, mount: currentMount, at: t };
      approveNotes.delete(ref);
      approveArmTimer = schedule(() => {
        approveArmTimer = null;
        approveArm = null;
        detailDirtySeq += 1;
        emit();
      }, TRAIN.confirmMs);
      detailDirtySeq += 1;
      emit();
      return;
    }
    if (t - approveArm.at < TRAIN.graceMs) return; // the second half of a double tap only arms
    void sendApprove(approveArm, false);
  }

  function liftTap(ref: string): void {
    if (isWriting()) return;
    const hold = controller.ok ? controller.items.get(ref)?.hold : null;
    if (!hold || !currentMount) return;
    const t = now();
    if (!liftArm || liftArm.item !== ref || liftArm.hold !== hold.id || liftArm.mount !== currentMount) {
      disarmLiftInternal();
      liftArm = { item: ref, hold: hold.id, mount: currentMount, armedAt: t };
      approveNotes.delete(ref);
      liftArmTimer = schedule(() => {
        disarmLiftInternal();
        detailDirtySeq += 1;
        emit();
      }, TRAIN.confirmMs);
      detailDirtySeq += 1;
      emit();
      return;
    }
    if (t - liftArm.armedAt < TRAIN.graceMs) return; // the second half of a double tap only arms
    void sendLift(liftArm);
  }

  async function sendLift(arm: LiftArm): Promise<void> {
    lifting = arm.item;
    disarmLiftInternal();
    detailDirtySeq += 1;
    emit();
    let answer;
    try {
      answer = await trainClient.post(arm.mount, "lift-hold", { item: arm.item, hold: arm.hold });
    } finally {
      lifting = null;
    }
    approveNotes.set(arm.item, fromMount(trainWords(answer), answer.mount));
    detailDirtySeq += 1;
    emit();
    void poll();
  }

  function holdPr(ref: string, reason: string): void {
    if (isWriting() || !currentMount || !controller.ok || !controller.items.has(ref)) return;
    void sendHold(ref, reason, currentMount);
  }

  async function sendHold(ref: string, reason: string, mount: TrainMount): Promise<void> {
    holding = ref;
    approveNotes.delete(ref);
    detailDirtySeq += 1;
    emit();
    let answer;
    try {
      answer = await trainClient.post(mount, "hold", { item: ref, reason });
    } finally {
      holding = null;
    }
    approveNotes.set(ref, fromMount(trainWords(answer), answer.mount));
    detailDirtySeq += 1;
    emit();
    void poll();
  }

  function releaseTap(action: ReleaseAction): void {
    const key = releaseKey(action);
    if (isWriting() || !currentMount || !releaseOffered(controller.releases, key)) return;
    const t = now();
    if (releaseArm?.key === key && releaseArm.mount === currentMount) {
      if (t - releaseArm.at < TRAIN.graceMs) return; // the second half of a double tap only arms
      void sendRelease(action, currentMount);
      return;
    }
    disarmReleaseInternal();
    releaseArm = { key, mount: currentMount, at: t };
    releaseFailure = null;
    releaseArmTimer = schedule(() => {
      disarmReleaseInternal();
      emit();
    }, TRAIN.confirmMs);
    emit();
  }

  async function sendRelease(action: ReleaseAction, mount: TrainMount): Promise<void> {
    releaseSending = releaseKey(action);
    disarmReleaseInternal();
    emit();
    let answer;
    try {
      answer = await trainClient.post(mount, action.route, { ...action.body });
    } finally {
      releaseSending = null;
    }
    const words = trainWords(answer);
    if (words.bad && answer.mount === currentMount) releaseFailure = { repo: action.body.repo, text: words.text };
    emit();
    void poll();
  }

  function dismissApproveFailure(ref: string): void {
    const removedFailure = approveFailures.delete(ref);
    const note = approveNotes.get(ref);
    const removedNote = Boolean(note?.bad && approveNotes.delete(ref));
    if (!removedFailure && !removedNote) return;
    detailDirtySeq += 1;
    emit();
  }

  function trainTap(kind: TrainStripAction): void {
    if (isWriting()) return;
    const t = controller.ok ? controller.train : null;
    if (!t || !t[kind].can || !currentMount) return;
    const pc = kind === "publish-consent" ? t.publishConsent : null;
    if (
      trainArm &&
      trainArm.kind === kind &&
      trainArm.wave === t.wave &&
      trainArm.pin === t.pin &&
      trainArm.token === t.token &&
      trainArm.mount === currentMount &&
      (kind !== "publish-consent" || (trainArm.repo === pc?.repo && trainArm.sha === pc?.sha))
    ) {
      if (kind === "deploy-now" || kind === "retry-pin" || kind === "publish-consent") trainConfirm(kind);
      return;
    }
    disarmTrainInternal();
    trainArm = {
      kind,
      wave: t.wave,
      pin: t.pin,
      token: t.token,
      repo: pc?.repo ?? null,
      sha: pc?.sha ?? null,
      mount: currentMount,
      at: now(),
    };
    trainNote = null;
    armTrainTimer();
    emit();
  }

  function trainConfirm(kind: TrainStripAction, reasonOverride?: string): void {
    if (isWriting() || !trainArm || trainArm.kind !== kind || !trainArm.mount) return;
    if (now() - trainArm.at < TRAIN.graceMs) return; // the second half of a double tap only arms
    let body: Record<string, unknown>;
    if (kind === "deploy-now" || kind === "retry-pin") {
      body = { wave: trainArm.wave, pin: trainArm.pin };
    } else if (kind === "publish-consent") {
      if (!trainArm.wave || !trainArm.repo || !trainArm.sha) return;
      body = { wave: trainArm.wave, repo: trainArm.repo, sha: trainArm.sha };
    } else {
      const raw = reasonOverride !== undefined ? reasonOverride : trainReasons[kind];
      const reason = raw.trim(); // #1290: optional; the server records "no reason given"
      body =
        kind === "override"
          ? { wave: trainArm.wave, pin: trainArm.pin, reason }
          : { wave: trainArm.wave, train: trainArm.token, reason };
    }
    void sendTrain(kind, body, trainArm.mount);
  }

  function setTrainReason(kind: TrainReasonKind, value: string): void {
    if (trainReasons[kind] === value) return;
    trainReasons = { ...trainReasons, [kind]: value };
    emit();
  }

  function setTrainReasonFocused(kind: TrainReasonKind, focused: boolean): void {
    if (focused) {
      trainReasonFocused = kind;
    } else if (trainReasonFocused === kind) {
      trainReasonFocused = null;
    }
  }

  function disarmTrain(): void {
    if (!trainArm && trainArmTimer === null && !strandedArm && strandedArmTimer === null) return;
    disarmTrainInternal();
    disarmStrandedInternal();
    emit();
  }

  function toggleTrain(): void {
    if (trainShown) {
      trainShown = false;
      releaseFailure = null;
      disarmReleaseInternal();
      disarmTrainInternal();
      disarmStrandedInternal();
    } else if (somethingToShow()) {
      trainShown = true;
    } else {
      return;
    }
    emit();
  }

  function toggleJobs(): void {
    jobsShown = !jobsShown;
    emit();
  }

  function strandedTap(): void {
    if (isWriting() || strandedStaleWait !== null) return;
    const s = controller.ok && controller.train === null ? controller.stranded : null;
    if (!s || !s.canDeploy || s.repos.length === 0 || !currentMount) return;
    const t = now();
    if (strandedArm && strandedArm.signature === s.signature && strandedArm.mount === currentMount) {
      if (t - strandedArm.at < TRAIN.graceMs) return; // the second half of a double tap only arms
      void sendStranded(strandedArm);
      return;
    }
    disarmTrainInternal();
    disarmStrandedInternal();
    const shas: Record<string, string> = {};
    const repos: string[] = [];
    const items: string[] = [];
    for (const r of s.repos) {
      repos.push(r.repo);
      shas[r.repo] = r.mainSha;
      for (const item of r.items) {
        if (!items.includes(item)) items.push(item);
      }
    }
    strandedArm = {
      repos: Object.freeze(repos),
      items: Object.freeze(items),
      shas: Object.freeze(shas),
      signature: s.signature,
      mount: currentMount,
      at: t,
    };
    trainNote = null;
    armStrandedTimer();
    emit();
  }

  function liveUpdateTap(): void {
    if (isWriting()) return;
    const u = liveUpdate;
    if (!u || !u.canUpdate || !liveMount) return;
    const t = now();
    if (
      liveUpdateArm &&
      liveUpdateArm.repo === u.repo &&
      liveUpdateArm.sha === u.target &&
      liveUpdateArm.mount === liveMount
    ) {
      if (t - liveUpdateArm.at < TRAIN.graceMs) return; // the second half of a double tap only arms
      void sendLiveUpdate(liveUpdateArm);
      return;
    }
    disarmLiveUpdateInternal();
    liveUpdateArm = { repo: u.repo, sha: u.target, mount: liveMount, at: t };
    liveUpdateNote = null;
    armLiveUpdateTimer();
    emit();
  }

  function liveUpdateOverrideTap(): void {
    if (isWriting()) return;
    const ho = liveUpdate?.holdOverride;
    if (!ho || !liveMount) return;
    const t = now();
    if (
      liveUpdateOverrideArm &&
      liveUpdateOverrideArm.wave === ho.wave &&
      liveUpdateOverrideArm.pin === ho.pin &&
      liveUpdateOverrideArm.sha === ho.sha &&
      liveUpdateOverrideArm.mount === liveMount
    ) {
      if (t - liveUpdateOverrideArm.at < TRAIN.graceMs) return; // the second half of a double tap only arms
      void sendLiveUpdateOverride(liveUpdateOverrideArm);
      return;
    }
    disarmLiveUpdateInternal();
    liveUpdateOverrideArm = { wave: ho.wave, pin: ho.pin, sha: ho.sha, mount: liveMount, at: t };
    liveUpdateNote = null;
    armLiveUpdateTimer();
    emit();
  }

  function disarmLiveUpdate(): void {
    if (!liveUpdateArm && !liveUpdateOverrideArm && liveUpdateArmTimer === null) return;
    disarmLiveUpdateInternal();
    emit();
  }

  function dismissLiveUpdateNote(): void {
    if (liveUpdateNote === null) return;
    liveUpdateNote = null;
    emit();
  }

  function dismissTrainNote(): void {
    if (trainNote === null) return;
    trainNote = null;
    emit();
  }

  function reqTap(): void {
    const r = controller.ok ? controller.request : null;
    if (reqOpen) {
      closeRequest();
      return;
    }
    if (!r || !r.can || !currentMount) return;
    reqOpen = true;
    reqMount = currentMount;
    emit();
  }

  function closeRequest(): void {
    if (!reqOpen) return;
    reqOpen = false;
    emit();
  }

  function clearRequest(): void {
    clearRequestInternal();
    emit();
  }

  function toggleRequestRepo(repo: string, checked: boolean): void {
    const had = reqPicked.has(repo);
    if (checked === had) return;
    const next = new Set(reqPicked);
    if (checked) next.add(repo);
    else next.delete(repo);
    reqPicked = next;
    emit();
  }

  function setRequestReason(value: string): void {
    if (reqReason === value) return;
    reqReason = value;
    emit();
  }

  function sendRequest(override?: SendRequestOverride): void {
    const r = controller.ok ? controller.request : null;
    const picked =
      override?.repos !== undefined
        ? r
          ? r.repos.filter((repo) => override.repos!.includes(repo))
          : []
        : currentPickedRepos();
    const rawReason = override?.reason !== undefined ? override.reason : reqReason;
    const reason = rawReason.trim();
    if (
      isWriting() ||
      !reqOpen ||
      !r ||
      !r.can ||
      !picked.length ||
      !currentMount ||
      reqMount !== currentMount
    ) {
      return;
    }
    void sendTrain("request", { repos: picked, reason }, reqMount);
  }

  function openWrite(id: number): void {
    if (writeOpen !== id) closeWriteInternal();
    writeOpen = id;
    // Read it in full on opening, and again when asked after a read that failed (#1107).
    if (writeDetail === null || writeDetail.id !== id || writeDetail.why !== null) {
      void readWriteDetail(id);
      return;
    }
    emit();
  }

  async function readSeriesFile(id: number, index: number): Promise<void> {
    const mount = currentMount;
    const entry = writeDetail && writeDetail.id === id ? writeDetail.write?.series[index - 1] : undefined;
    if (!mount || !entry) return;
    const read = ++seriesFileRead;
    seriesFile = { id, index, text: null, why: null };
    emit();
    let answer;
    try {
      answer = await trainClient.readWrite(mount, id, TRAIN_READ_MS, index);
    } catch {
      answer = { mount, status: 0, body: null };
    }
    if (read !== seriesFileRead || writeOpen !== id || currentMount !== mount) return;
    const parsed = parseSeriesFileShow(answer, entry);
    seriesFile = { id, index, text: parsed.text, why: parsed.why };
    emit();
  }

  function toggleSeriesFile(id: number, index: number): void {
    if (writeOpen !== id) return;
    if (seriesFile && seriesFile.id === id && seriesFile.index === index && seriesFile.why === null) {
      seriesFile = null;
      seriesFileRead += 1;
      emit();
      return;
    }
    void readSeriesFile(id, index);
  }

  function closeWrite(): void {
    if (writeOpen === null && writeArm === null && writeArmTimer === null) return;
    closeWriteInternal();
    emit();
  }

  function dismissWrite(id: number): void {
    const target = writesRead.find((w) => w.id === id && writeNeedsDismissal(w.state));
    if (!currentMount || !target) return;
    const token = writeDismissalToken(target);
    const dismissed = config.apiClient
      ? (dismissedWrites.get(currentMount) ?? new Set<string>())
      : readDismissed(currentMount);
    dismissed.add(token);
    dismissedWrites.set(currentMount, dismissed);
    if (config.apiClient) {
      const pending = pendingDismissed.get(currentMount) ?? new Set<string>();
      pending.add(token);
      pendingDismissed.set(currentMount, pending);
      flushPendingDismissed(currentMount);
    } else {
      writeDismissed(currentMount, dismissed);
    }
    removeWriteRow(id);
  }

  function applyServerDismissed(
    dismissedMap: Readonly<Record<string, readonly string[]>> | null | undefined,
  ): void {
    if (dismissedMap && typeof dismissedMap === "object") {
      for (const [mount, ids] of Object.entries(dismissedMap)) {
        if (!Array.isArray(ids)) continue;
        const set = dismissedWrites.get(mount as TrainMount) ?? new Set<string>();
        const pending = pendingDismissed.get(mount as TrainMount);
        const serverConfirmed: string[] = [];
        for (const v of ids) {
          if (typeof v === "string" && v.length > 0) {
            set.add(v);
            pending?.delete(v);
            serverConfirmed.push(v);
          }
        }
        if (pending && pending.size === 0) pendingDismissed.delete(mount as TrainMount);
        clearLegacyMountIfConfirmed(mount as TrainMount, serverConfirmed);
        dismissedWrites.set(mount as TrainMount, set);
      }
    }
    if (config.apiClient && currentMount && !migratedMounts.has(currentMount)) {
      const mount = currentMount;
      migratedMounts.add(mount);
      const key = dismissedKey(mount);
      let hadLegacy = false;
      const legacyTokens: string[] = [];
      try {
        const raw = getStorage()?.getItem(key);
        if (raw !== null && raw !== undefined) {
          hadLegacy = true;
          const parsed: unknown = JSON.parse(raw);
          if (Array.isArray(parsed)) {
            for (const v of parsed) {
              if (typeof v === "string" && v.length > 0) legacyTokens.push(v);
            }
          }
        }
      } catch {
        /* ignore storage errors */
      }
      const set = dismissedWrites.get(mount) ?? new Set<string>();
      for (const tok of legacyTokens) set.add(tok);
      dismissedWrites.set(mount, set);
      const serverTokens = new Set(
        dismissedMap && Array.isArray(dismissedMap[mount]) ? dismissedMap[mount] : [],
      );
      const toUpload = Array.from(new Set(legacyTokens))
        .filter((tok) => !serverTokens.has(tok))
        .slice(-MAX_DISMISSED_WRITES);
      if (toUpload.length > 0) {
        const pending = pendingDismissed.get(mount) ?? new Set<string>();
        const legacy = pendingLegacyMounts.get(mount) ?? new Set<string>();
        for (const tok of toUpload) {
          pending.add(tok);
          legacy.add(tok);
        }
        pendingDismissed.set(mount, pending);
        pendingLegacyMounts.set(mount, legacy);
        flushPendingDismissed(mount);
      } else if (hadLegacy) {
        try {
          getStorage()?.removeItem?.(key);
        } catch {
          /* ignore */
        }
      }
    }
    if (currentMount) {
      const dismissed = dismissedWrites.get(currentMount);
      if (dismissed && dismissed.size > 0) {
        const next = writesRead.filter((w) => !(writeNeedsDismissal(w.state) && dismissed.has(writeDismissalToken(w))));
        if (next.length !== writesRead.length) {
          writesRead = next;
          detailDirtySeq += 1;
          emit();
        }
      }
      if (config.apiClient && pendingDismissed.has(currentMount)) {
        flushPendingDismissed(currentMount);
      }
    }
  }

  function handleStorageEvent(key: string | null): void {
    if (!currentMount) return;
    if (key !== null && key !== dismissedKey(currentMount)) return;
    const dismissed = readDismissed(currentMount);
    const next = writesRead.filter((w) => !(writeNeedsDismissal(w.state) && dismissed.has(writeDismissalToken(w))));
    if (next.length !== writesRead.length) {
      writesRead = next;
      detailDirtySeq += 1;
      emit();
    }
  }

  function writeTap(kind: WriteActionKind, id: number, reasonOverride?: string): void {
    if (isWriting()) return;
    const w = writeOf(id);
    if (!w || !(kind === "approve" ? w.canApprove && shownInFull(w) : w.canReject) || !w.hash || !currentMount) return;
    if (
      writeArm &&
      writeArm.kind === kind &&
      writeArm.id === id &&
      writeArm.hash === w.hash &&
      writeArm.mount === currentMount
    ) {
      writeConfirm(reasonOverride);
      return;
    }
    disarmWriteInternal();
    writeArm = { kind, id, hash: w.hash, mount: currentMount, at: now() };
    if (writeNote) {
      writeNote = null;
      detailDirtySeq += 1;
    }
    armWriteTimer();
    emit();
  }

  function writeConfirm(reasonOverride?: string): void {
    if (isWriting() || !writeArm || !writeArm.mount || !controller.ok) return;
    if (now() - writeArm.at < TRAIN.graceMs) return; // the second half of a double tap only arms
    let body: Record<string, unknown> & { readonly id: number };
    if (writeArm.kind === "approve") {
      const shown = writeDetail?.write;
      if (!shown || shown.id !== writeArm.id || shown.hash !== writeArm.hash) return;
      body = { id: writeArm.id, hash: writeArm.hash };
      if (shown.seriesSeenRequired && shown.series.length) body.series_seen = shown.series.length;
    } else {
      const raw = reasonOverride !== undefined ? reasonOverride : writeReason;
      const reason = raw.trim(); // #1290: optional; the server records "no reason given"
      body = { id: writeArm.id, reason: reason.slice(0, TRAIN.reasonMax) };
    }
    void sendWrite(writeArm.kind, body, writeArm.mount);
  }

  function setWriteReason(value: string): void {
    if (writeReason === value) return;
    writeReason = value;
    emit();
  }

  function setWriteReasonFocused(focused: boolean): void {
    writeReasonFocused = focused;
  }

  function dispose(): void {
    disarmReleaseInternal();
    clearApproveTimer();
    clearTrainTimer();
    clearStrandedTimer();
    clearLiveUpdateTimer();
    clearWriteTimer();
    clearWriteOutcomeTimers();
    listeners.clear();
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
    syncMount,
    poll,
    approveTap,
    liftTap,
    holdPr,
    releaseTap,
    dismissApproveFailure,
    trainTap,
    trainConfirm,
    setTrainReason,
    setTrainReasonFocused,
    disarmTrain,
    toggleTrain,
    toggleJobs,
    strandedTap,
    liveUpdateTap,
    liveUpdateOverrideTap,
    disarmLiveUpdate,
    dismissLiveUpdateNote,
    dismissTrainNote,
    reqTap,
    closeRequest,
    clearRequest,
    toggleRequestRepo,
    setRequestReason,
    sendRequest,
    openWrite,
    toggleSeriesFile,
    closeWrite,
    dismissWrite,
    applyServerDismissed,
    handleStorageEvent,
    writeTap,
    writeConfirm,
    setWriteReason,
    setWriteReasonFocused,
    dispose,
  };
}
