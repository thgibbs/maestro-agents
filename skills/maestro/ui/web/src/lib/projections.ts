import type { StateResponse } from "../types/api.ts";
import type { GitHubUrl } from "../types/branded.ts";
import type {
  ParsedControllerItem,
  ParsedControllerState,
  ParsedProductionWrite,
} from "./controllerParse.ts";
import { reviewsOf } from "./review.ts";

export const ORPHAN_ID = "__orphans__";
export const OTHER_ID = "__other__";
export const ORPHAN_MOVING = ["approved", "waiting", "merging", "deploying", "held", "failed"] as const;

export interface OrphanPrBox {
  readonly ref: string;
  readonly state: string;
  readonly source: "release controller";
  readonly train_state: string;
  readonly title: string | null;
  readonly url: GitHubUrl | null;
  readonly body: string | null;
}

export interface OrphanRow {
  readonly session_id: typeof ORPHAN_ID;
  readonly orphans: true;
  readonly nickname: "Orphaned PRs";
  readonly emoji: "";
  readonly open_count: number;
  readonly description: "PRs on the release train whose agent has ended";
  readonly key: string;
  readonly second: null;
  readonly second_due: null;
  readonly prs: OrphanPrBox[];
}

export interface SyntheticOtherRow {
  readonly session_id: typeof OTHER_ID;
  readonly other: true;
  readonly nickname: "Other open items";
  readonly emoji: "";
  readonly state: null;
  readonly open_count: 0;
  readonly description: "Queue items whose session isn't in the list";
  readonly key: string;
  readonly second: null;
  readonly second_due: null;
  readonly questions: [];
  readonly parked: [];
}

export interface WorkingOnPrLike {
  readonly ref: string;
  readonly state?: string | null | undefined;
  readonly train_state?: string | null | undefined;
  readonly github?: string | null | undefined;
  readonly is_draft?: boolean | null | undefined;
  readonly mergeable?: string | null | undefined;
  readonly train_excluded?: boolean | undefined;
  readonly train_excluded_reason?: string | null | undefined;
  readonly base_ref?: string | null | undefined;
  readonly merge_terminal?: boolean | undefined;
}

export interface AgentRowLike {
  readonly session_id?: string | null | undefined;
  readonly other?: boolean | undefined;
  readonly orphans?: boolean | undefined;
  readonly open_count?: number | undefined;
  readonly working_on?:
    | { readonly prs?: readonly WorkingOnPrLike[] | null; readonly hidden_prs?: readonly string[] | null }
    | null
    | undefined;
}

export interface StateForProjections<TRow extends AgentRowLike = AgentRowLike> {
  readonly loaded?: unknown;
  readonly agents: readonly TRow[];
}

export function trainStateOf(
  pr: WorkingOnPrLike,
  controller: ParsedControllerState,
): string | null | undefined {
  const ctl = controller.ok ? controller.items.get(pr.ref) || null : null;
  if (!ctl) return pr.train_state;
  const ts = ctl.trainState;
  // The ledger can report a merge before the next controller poll. Keep any real deploy stop.
  if (pr.state === "deployed") return "deployed";
  if (ts === "deployed" || ts === "deploying" || (ts && STOPPED_TRAIN_STATES.has(ts))) return ts;
  return ctl.state === "merged" || hasMerged(pr) ? "merged" : ts;
}

function hasMerged(pr: WorkingOnPrLike): boolean {
  if (pr.state === "merged") return true;
  // A stacked PR merged into its parent still awaits reconciliation with main.
  if (pr.merge_terminal && pr.base_ref !== "main") return false;
  return pr.github === "merged" || pr.github === "merged-undeployed";
}

export function mergeFinal(
  pr: { readonly ref: string; readonly merge_terminal?: boolean | undefined; readonly train_state?: string | null | undefined },
  controller: ParsedControllerState,
): boolean {
  return pr.merge_terminal === true && trainStateOf(pr, controller) === "merged";
}

/** Production writes shown on an agent's screen (matched by `proposerSession`) or on Other open items (`null` / `other`). */
export function writesFor(
  agent: { readonly session_id?: string | null | undefined; readonly other?: boolean | undefined } | null | undefined,
  state: StateForProjections | null | undefined,
  writesRead: readonly ParsedProductionWrite[],
): ParsedProductionWrite[] {
  const listed = new Set<string | null | undefined>();
  if (state && state.loaded === true) {
    for (const x of state.agents) {
      if (!x.other) listed.add(x.session_id);
    }
  }
  if (!agent || agent.other) return writesRead.filter((w) => !listed.has(w.proposerSession));
  return listed.has(agent.session_id) ? writesRead.filter((w) => w.proposerSession === agent.session_id) : [];
}

/** Controller PR items shown under no listed agent that are approvable, moving, or in the active wave. */
export function orphanPrs(
  controller: ParsedControllerState,
  state: StateForProjections | null | undefined,
): ParsedControllerItem[] {
  if (!controller.ok || !state || state.loaded !== true) return [];
  const shown = new Set<string>();
  for (const a of state.agents) {
    if (a.other) continue;
    for (const pr of (a.working_on && a.working_on.prs) || []) shown.add(pr.ref);
    for (const ref of (a.working_on && a.working_on.hidden_prs) || []) shown.add(ref);
  }
  const wave = controller.train ? controller.train.items : [];
  return Array.from(controller.items.values()).filter(
    (it) =>
      !shown.has(it.item) &&
      (it.canApprove === true ||
        (ORPHAN_MOVING as readonly string[]).includes(it.trainState) ||
        ((it.trainState === "merged" || it.trainState === "deployed") && wave.includes(it.item))),
  );
}

export function orphanPr(it: ParsedControllerItem): OrphanPrBox {
  return {
    ref: it.item,
    state: it.state || "no ledger state",
    source: "release controller",
    train_state: it.trainState,
    title: it.title,
    url: it.url,
    body: it.body,
  };
}

/** Left-pane rows: listed agents, Orphaned PRs (before Other open items when present), and Other open items. */
export function listRows<TRow extends AgentRowLike>(
  state: StateForProjections<TRow>,
  controller: ParsedControllerState,
  writesRead: readonly ParsedProductionWrite[],
): Array<TRow | OrphanRow | SyntheticOtherRow> {
  const orphans = orphanPrs(controller, state);
  let rows: Array<TRow | OrphanRow | SyntheticOtherRow> = state.agents.slice();
  if (orphans.length) {
    const row: OrphanRow = {
      session_id: ORPHAN_ID,
      orphans: true,
      nickname: "Orphaned PRs",
      emoji: "",
      open_count: orphans.filter((it) => it.canApprove === true).length,
      description: "PRs on the release train whose agent has ended",
      key: orphans.slice(0, 3).map((it) => it.item).join(", ") + (orphans.length > 3 ? " +" + (orphans.length - 3) : ""),
      second: null,
      second_due: null,
      prs: orphans.map(orphanPr),
    };
    const at = state.agents.findIndex((a) => a.other);
    rows.splice(at < 0 ? rows.length : at, 0, row);
  }
  const stray = writesFor(null, state, writesRead);
  if (stray.length && !rows.some((a) => "other" in a && a.other)) {
    const synthetic: SyntheticOtherRow = {
      session_id: OTHER_ID,
      other: true,
      nickname: "Other open items",
      emoji: "",
      state: null,
      open_count: 0,
      description: "Queue items whose session isn't in the list",
      key: stray.slice(0, 3).map((w) => "Write " + w.id).join(", ") + (stray.length > 3 ? " +" + (stray.length - 3) : ""),
      second: null,
      second_due: null,
      questions: [],
      parked: [],
    };
    rows = rows.concat([synthetic]);
  }
  return rows;
}

/** Red badge count ("needs you"): open queue items plus proposed production writes attributed to the row. */
export function needsYou(
  row: AgentRowLike,
  state: StateForProjections | null | undefined,
  writesRead: readonly ParsedProductionWrite[],
): number {
  const queued = typeof row.open_count === "number" && Number.isInteger(row.open_count) && row.open_count > 0 ? row.open_count : 0;
  return queued + writesFor(row, state, writesRead).filter((w) => w.state === "proposed").length;
}

/** A row PR chip's group (#1014): held or blocked, needs the owner's approval, or approved and not yet deployed. */
export type PrGroup = "held" | "ask" | "approved";

export interface PrGroupCount {
  readonly group: PrGroup;
  readonly count: number;
}

const PR_GROUP_ORDER: readonly PrGroup[] = ["held", "ask", "approved"];
const GONE_PR_STATES: ReadonlySet<string> = new Set(["building", "deployed", "dropped"]);
const STOPPED_TRAIN_STATES: ReadonlySet<string> = new Set(["held", "failed"]);
export const APPROVED_TRAIN_STATES: ReadonlySet<string> = new Set(["approved", "waiting", "merging"]);
const LANDED_TRAIN_STATES: ReadonlySet<string> = new Set(["merged", "deploying"]);
// The ledger's PR item shape (release/train_lib PR_ITEM); a bare worktree name isn't a PR.
const PR_REF = /^[A-Za-z0-9]+#[0-9]+$/;
// approve_offer's refusals that stop an otherwise approvable PR: a bare item at its worktree holds it
// (ledger.hold_text), or no worktree is recorded. Matched on the reason until the controller gives a structured one.
const WORKTREE_HOLD = / at its worktree is [^ ,]+, so approving would override it|^no worktree recorded, so a merge would block it/;

// The train's word for a conflict skip (release/train_lib/waves.py CONFLICT_SKIP); a merge step adds the PR head it read.
const CONFLICT_SKIP = "conflicts with main";
const CONFLICT_SKIP_AT = /^conflicts with main at ([0-9a-f]{7,40})\b/;

// Only the PR's own check exclusion can be superseded by its live check result.
function trainExcludes(pr: WorkingOnPrLike, ctl: ParsedControllerItem | null): boolean {
  if (!pr.train_excluded) return false;
  if (!ctl?.head || !/^its pre-merge check failed at [0-9a-f]{7,40}\b/.test(pr.train_excluded_reason ?? "")) return true;
  return !!ctl.checkFailed || ctl.polledExclusion !== pr.train_excluded_reason;
}

/** v141 f1: the merge step's conflict skip of this PR in the current train, unless the PR has moved past the head it
 * skipped. Other skips (an unread or moved head) the train retries itself. */
function conflictSkip(pr: WorkingOnPrLike, controller: ParsedControllerState): string | null {
  if (!controller.ok || !controller.train) return null;
  const reason = controller.train.skipped.find((e) => e.item === pr.ref)?.reason ?? null;
  if (!reason || !reason.startsWith(CONFLICT_SKIP)) return null;
  const at = CONFLICT_SKIP_AT.exec(reason)?.[1];
  const head = controller.items.get(pr.ref)?.head ?? null;
  return at && head && !head.startsWith(at) ? null : reason;
}

/** Why the train can't take a PR: it leaves it out or skipped it (in its own words), or GitHub reads it conflicting with
 * its base, named only when known (v141 f2). */
function stuckWhy(pr: WorkingOnPrLike, controller: ParsedControllerState): string {
  if (trainExcludes(pr, controller.ok ? controller.items.get(pr.ref) ?? null : null))
    return pr.train_excluded_reason || "the train leaves it out";
  const skipped = conflictSkip(pr, controller);
  if (skipped) return skipped;
  if (pr.base_ref === "main") return "conflicts with main: the worker merges main and pushes";
  return pr.base_ref ? "conflicts with " + pr.base_ref + ", and targets it, not main" : "conflicts with its base branch";
}

/** #1089: a PR's chip group, and when it is held because the train can't take it, why. One rule for the left pane's
 * chip and the agent view's PR row, so they can't disagree. */
export function prStandingOf(
  pr: WorkingOnPrLike,
  controller: ParsedControllerState,
  state: StateResponse | null | undefined,
): { readonly group: PrGroup | null; readonly stuck: string | null } {
  const group = prGroupOf(pr, controller, state);
  return { group: group === STUCK ? "held" : group, stuck: group === STUCK ? stuckWhy(pr, controller) : null };
}

// prGroupOf's held for a PR the train can't take, told apart from its other helds for prStandingOf.
const STUCK = "stuck";

function prGroupOf(
  pr: WorkingOnPrLike,
  controller: ParsedControllerState,
  state: StateResponse | null | undefined,
): PrGroup | typeof STUCK | null {
  if (!PR_REF.test(pr.ref)) return null;
  const ctl = controller.ok ? (controller.items.get(pr.ref) ?? null) : null;
  const ledger = ctl?.state ?? pr.state ?? null;
  const ts = trainStateOf(pr, controller);
  if ((ledger && GONE_PR_STATES.has(ledger)) || ts === "deployed") return null;
  if (pr.github === "closed-unmerged" || pr.github === "deployed") return null;
  const merged = ledger === "merged" || hasMerged(pr);
  // In a repo that doesn't deploy, merging is the end, even if its wave's deploy stops elsewhere.
  if (pr.merge_terminal === true && (merged || mergeFinal(pr, controller))) return null;
  // A stopped deploy is red even once its PR has merged; so is a block, unless a retry is deploying it.
  if (ts && STOPPED_TRAIN_STATES.has(ts)) return "held";
  if (merged || (ts && LANDED_TRAIN_STATES.has(ts))) {
    // An unclean wave's pin won't deploy until someone fixes it.
    const train = controller.ok ? controller.train : null;
    if (train?.state === "unclean" && train.items.includes(pr.ref)) return "held";
    // Stranded with no deployable repo entry: the controller won't offer its deploy.
    const stranded = controller.ok ? controller.stranded : null;
    if (stranded?.items.includes(pr.ref) && !stranded.repos.some((r) => r.items.includes(pr.ref))) return "held";
    return ledger === "blocked" && ts !== "deploying" ? "held" : "approved";
  }
  if (pr.is_draft === true) return null;
  if (reviewsOf(state, pr.ref).some((r) => r.state === "open" || r.state === "capped")) return null;
  if (ledger === "blocked" || ctl?.checkFailed || WORKTREE_HOLD.test(ctl?.reason ?? ""))
    return "held";
  let group: PrGroup | null = null;
  if (ts && APPROVED_TRAIN_STATES.has(ts)) {
    if (ctl?.hold) return "held"; // #505: Trakker's hold has its own line, so the train's reason isn't repeated
    // An approved PR the controller now refuses for another reason (back to draft, closed) shows nothing, unless the
    // train says it leaves it out.
    if (trainExcludes(pr, ctl) && pr.github === "open") return STUCK;
    group = !ctl || !ctl.reason || ctl.reason === "already approved" ? "approved" : null;
  } else if (ctl) {
    group = ctl.canApprove ? "ask" : null;
  } else if (!controller.ok) {
    const marked = reviewsOf(state, pr.ref).some((r) => r.state === "finished" && r.ready === "marked");
    const liveOpen = pr.github === "open" && pr.is_draft === false;
    group = ledger === "ready" || marked || ((ledger === "pr-open" || ledger === "ready") && liveOpen) ? "ask" : null;
  }
  if (group && (pr.mergeable === "CONFLICTING" || trainExcludes(pr, ctl) || conflictSkip(pr, controller))) return STUCK;
  return group;
}

/** A row's PRs sorted into chip groups, in display order, leaving out empty groups; the controller's facts come first. */
export function prGroups(
  row: AgentRowLike,
  controller: ParsedControllerState,
  state?: StateResponse | null,
): PrGroupCount[] {
  if (row.other || row.orphans) return [];
  const counts = new Map<PrGroup, number>();
  for (const pr of (row.working_on && row.working_on.prs) || []) {
    const { group } = prStandingOf(pr, controller, state);
    if (group) counts.set(group, (counts.get(group) ?? 0) + 1);
  }
  return PR_GROUP_ORDER.filter((g) => counts.has(g)).map((group) => ({ group, count: counts.get(group) ?? 0 }));
}

/** #1635: whether the agent needs the owner now, so its portrait moves: blocked, an open item or a proposed write, or a
 * PR waiting for approval. The facts its row's pill, badge and PR chip show. */
export function waitsOnOwner(
  row: AgentRowLike & { readonly state?: string | null | undefined },
  controller: ParsedControllerState,
  state: StateResponse,
  writesRead: readonly ParsedProductionWrite[],
): boolean {
  return row.state === "blocked" || needsYou(row, state, writesRead) > 0 ||
    prGroups(row, controller, state).some(({ group }) => group === "ask");
}

/** A PR chip's title and aria-label: its count and state. deploys: the project is known to deploy (knownToDeploy, #1543). */
export function prGroupLabel(group: PrGroup, count: number, deploys: boolean): string {
  const prs = count + (count === 1 ? " PR" : " PRs");
  if (group === "ask") return prs + (count === 1 ? " needs approval" : " need approval");
  if (group === "approved") return prs + (deploys ? " approved, not deployed" : " approved");
  return prs + " held or blocked";
}
