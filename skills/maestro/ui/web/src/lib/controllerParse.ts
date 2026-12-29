import type { GitHubUrl } from "../types/branded.ts";
import type { ParsedLastAbandon } from "../types/controller.ts";
import { prUrl } from "./urls.ts";

export const TRAIN = {
  version: 1,
  confirmMs: 10000,
  graceMs: 500,
  reasonMax: 300,
  refreshMs: 240000,
} as const;

export const TRAIN_WORDS: Readonly<Record<string, string | null>> = {
  approved: "approved, waiting for its train",
  merging: "merging",
  merged: "merged, not deployed",
  deploying: "deploying",
  deployed: "deployed",
  failed: "failed",
  held: "held",
  none: null,
};

// These lines show when the controller hasn't said whether the project deploys, so they promise no deploy (#1543).
export const LOOPBACK_LINE = "PRs are approved on the Tailscale page (not set up yet)";

const HEX40 = /^[0-9a-f]{40}$/;
const PIN = /^[0-9a-f]{8}$/;
const TOKEN = /^[0-9a-f]{16}$/;
const REPO = /^[A-Za-z0-9]+$/;
const WRITE_HASH = /^[0-9a-f]{64}$/;
const ABANDONED_BY: Readonly<Record<string, string>> = { maestro: "Trakker", owner: "you" };

export interface ControllerAnswer {
  readonly status: number;
  readonly body: unknown;
  readonly mount?: string | null | undefined;
  /** #788: the page gave up waiting (TRAIN_READ_MS) on a read the controller hadn't answered: slow, not unreachable. */
  readonly timedOut?: boolean | undefined;
}

export interface ControllerMessage {
  readonly bad: boolean;
  readonly text: string;
}

export interface ParsedOffer {
  readonly can: boolean;
  readonly reason: string | null;
}

export interface ParsedLeftOut {
  readonly item: string;
  readonly reason: string | null;
}

export interface ParsedHold {
  readonly repo: string | null;
  readonly reason: string | null;
  readonly until: string | null;
  readonly window: string | null;
}

export interface ParsedPublishConsent {
  readonly wave: number;
  readonly repo: string;
  readonly sha: string;
}

export interface ParsedTrain {
  readonly wave: number | null;
  readonly pin: string | null;
  readonly token: string | null;
  readonly state: string;
  readonly holds: ParsedHold[];
  readonly requested: boolean;
  readonly failedRepo: string | null;
  readonly failureReason: string | null;
  readonly failureUrl: GitHubUrl | null;
  /** #817: the failed deploy's event id, `event:N`, which train rerun takes (a local deploy names no run). */
  readonly failureEvent: string | null;
  readonly items: string[];
  readonly blocked: ParsedLeftOut[];
  readonly skipped: ParsedLeftOut[];
  /** #981: the PR whose pre-merge check runs now, and since when (ms), or null. */
  readonly checking: ParsedChecking | null;
  readonly "retry-pin": ParsedOffer;
  readonly "deploy-now": ParsedOffer;
  readonly "publish-consent": ParsedOffer;
  readonly publishConsent: ParsedPublishConsent | null;
  readonly override: ParsedOffer;
  readonly abandon: ParsedOffer;
}

export interface ParsedChecking {
  readonly item: string;
  readonly items: readonly string[];
  readonly since: number | null;
}

export interface ParsedCheckFailed {
  readonly head: string;
  readonly tests: string[];
  readonly log: string | null;
  readonly why: string | null;
}

export interface ParsedRequest {
  readonly can: boolean;
  readonly reason: string | null;
  readonly repos: string[];
  /** The project has no repo that deploys (#1543): the controller says so, or an older one sent an empty list, not a
   * missing or unreadable one. */
  readonly mergesOnly: boolean;
}

export interface ParsedStrandedRider {
  readonly item: string;
  readonly author: string | null;
  readonly title: string | null;
}

export interface ParsedStrandedRepo {
  readonly repo: string;
  readonly prodSha: string | null;
  readonly mainSha: string;
  readonly aheadBy: number | null;
  readonly items: string[];
  readonly riders: ParsedStrandedRider[];
  readonly unattributed: number;
}

export interface ParsedStranded {
  readonly canDeploy: boolean;
  readonly reason: string | null;
  readonly repos: ParsedStrandedRepo[];
  readonly items: string[];
  readonly waiting: string[];
  readonly problems: string[];
  readonly signature: string;
}

export interface ParsedShipWhenReady {
  readonly fired: boolean;
}

export interface ParsedCaution {
  readonly reason: string;
}

/** #505: Trakker's hold on an approved PR's merge; id names it when the owner lifts it. */
export interface ParsedMergeHold {
  readonly id: number;
  readonly reason: string;
  /** The owner's own (#1591), which Trakker can't lift, or Trakker's. */
  readonly byOwner: boolean;
}

/** A PR sent to a repo that releases with its own command, or merged there and not live (#1591). */
export interface ParsedReleasePr {
  readonly pr: number;
  readonly state: string;
  readonly detail: string | null;
  readonly reason: string | null;
  readonly log: string | null;
  readonly since: number | null;
  readonly tryAgain: boolean;
}

export type ReleaseState = "failed" | "no-answer" | "working" | "quiet";

/** One repo's row in the Releases panel. What a button sends is there only while the controller would take it. */
export interface ParsedRelease {
  readonly repo: string;
  readonly state: ReleaseState;
  readonly prs: readonly ParsedReleasePr[];
  /** The latest deploy, unless it's live; tryAgain is its commit. */
  readonly deploy: {
    readonly state: string;
    readonly detail: string | null;
    readonly reason: string | null;
    readonly log: string | null;
    readonly tryAgain: string | null;
  } | null;
  readonly refused: string | null;
  readonly requestDeploy: string | null;
  /** Null for a repo that never deploys. "holding" and "releasing" until the repo confirms. */
  readonly hold: "held" | "off" | "holding" | "releasing" | null;
  readonly answeredAt: number | null;
  readonly late: boolean;
  readonly problem: string | null;
}

/** What a button in the Releases panel sends. */
export interface ReleaseAction {
  readonly route: "try-again" | "release-deploy" | "hold-deploys";
  readonly body: { readonly repo: string; readonly pr?: number; readonly sha?: string; readonly on?: boolean };
}

export interface ParsedControllerItem {
  readonly item: string;
  readonly head: string | null;
  readonly mark: string | null;
  readonly canApprove: boolean;
  readonly reason: string | null;
  readonly state: string | null;
  readonly trainState: string;
  readonly holdReason: string | null;
  readonly carriedFrom: string | null;
  readonly shipWhenReady: ParsedShipWhenReady | null;
  readonly caution: ParsedCaution | null;
  readonly hold: ParsedMergeHold | null;
  readonly checkFailed: ParsedCheckFailed | null;
  readonly polledExclusion?: string | undefined;
  readonly title: string | null;
  readonly url: GitHubUrl | null;
  readonly body: string | null;
}

export interface ParsedWriteFile {
  readonly name: string;
  /** The whole file, or null in a summary: state lists names and checksums only (#1107). */
  readonly text: string | null;
  readonly sha256: string;
}

/** One file of a write's series (#1104), as write-show lists it: no text, which is read one file at a time. */
export interface ParsedSeriesFile {
  readonly index: number;
  readonly name: string;
  readonly sha256: string;
  readonly size: number;
}

export interface ParsedProductionWrite {
  readonly id: number;
  readonly state: string;
  /** null in a summary: the overlay reads it in full with write-show (#1107). */
  readonly command: string | null;
  readonly cwd: string | null;
  readonly files: ParsedWriteFile[];
  readonly bound: ParsedWriteFile[];
  /** How many files its series has: 0 for a write that runs its command once (#1104). */
  readonly seriesCount: number;
  readonly seriesSeenRequired: boolean;
  /** Its series in order, in write-show only: state gives the count. */
  readonly series: ParsedSeriesFile[];
  readonly why: string | null;
  readonly ref: string | null;
  readonly proposer: string | null;
  readonly proposerSession: string | null;
  readonly hash: string | null;
  readonly canApprove: boolean;
  readonly approveReason: string | null;
  readonly canReject: boolean;
  readonly rejectReason: string | null;
  readonly reason: string | null;
  readonly expiresAt: string | null;
  readonly startAt: string | null;
  readonly endAt: string | null;
  readonly waiting: boolean;
  readonly approvedAt: string | null;
  readonly startedAt: string | null;
  readonly proposedAt: string | null;
  readonly endedAt: string | null;
  readonly ageS: number | null;
  readonly exitCode: number | null;
  readonly output: string | null;
}

export const OPEN_WRITE_STATES: ReadonlySet<string> = new Set(["proposed", "approved", "launching", "running"]);

/** The writes the overlay shows: proposals, rejectable approvals and recently expired approvals. */
export function writeViewable(w: { readonly state: string; readonly canReject: boolean }): boolean {
  return w.state === "checking outcome" || w.state === "expired" || w.state === "proposed" ||
    (w.state === "approved" && w.canReject);
}

export function writeNeedsDismissal(state: string): boolean {
  return state === "failed" || state === "unknown";
}

/** The writes the top bar's running icon stands for (#1638): approved and due, running, or an outcome still shown. */
export function writeIsJob(w: { readonly state: string; readonly waiting: boolean }): boolean {
  return (w.state === "approved" && !w.waiting) || w.state === "launching" || w.state === "running" ||
    w.state === "succeeded" || writeNeedsDismissal(w.state);
}

export interface ParsedLiveCommit {
  readonly commit: string;
  readonly pr: number | null;
  readonly subject: string | null;
}

export interface ParsedLiveHoldOverride {
  readonly wave: number;
  readonly pin: string;
  readonly sha: string;
  readonly window: string;
  readonly reason: string;
  readonly waitUntil: string | null;
  readonly behind: number | null;
  readonly newerBehind: number | null;
}

export interface ParsedLiveUpdate {
  readonly repo: string;
  readonly head: string;
  readonly target: string;
  readonly behind: number;
  readonly ahead: number;
  readonly commits: readonly ParsedLiveCommit[];
  readonly canUpdate: boolean;
  readonly reason: string | null;
  readonly holdOverride: ParsedLiveHoldOverride | null;
}

export interface FailedControllerState {
  readonly ok: false;
  readonly why: string;
  readonly line: string;
  readonly items: Map<string, ParsedControllerItem>;
  readonly train: null;
  readonly stranded: null;
  readonly liveUpdate: null;
  readonly request: null;
  readonly releases: readonly ParsedRelease[];
  readonly factsAge: null;
  readonly asOf: null;
  readonly raw: null;
  readonly trainRaw: null;
  readonly writes: ParsedProductionWrite[];
  readonly halted: null;
}

export interface OkControllerState {
  readonly ok: true;
  readonly why: null;
  readonly items: Map<string, ParsedControllerItem>;
  readonly factsAge: number | null;
  readonly asOf: number | null;
  readonly train: ParsedTrain | null;
  readonly stranded: ParsedStranded | null;
  readonly liveUpdate: ParsedLiveUpdate | null;
  readonly request: ParsedRequest | null;
  /** Empty while no repo of the project releases with its own command. */
  readonly releases: readonly ParsedRelease[];
  readonly writes: ParsedProductionWrite[];
  /** Open writes state didn't list, past its budget (#1107): they're listed as the listed ones are handled. */
  readonly writesUnlisted: number;
  readonly raw: string;
  readonly trainRaw: string;
  readonly lastAbandon: ParsedLastAbandon | null;
  readonly halted: string | null;
}

export type ParsedControllerState = FailedControllerState | OkControllerState;

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function nonEmptyText(v: unknown): string | null {
  return typeof v === "string" && v ? v : null;
}

/** The controller answered, and the project has a repo that deploys. Until it answers, words must promise no deploy. */
export function knownToDeploy(controller: ParsedControllerState): boolean {
  return controller.ok && controller.request?.mergesOnly !== true;
}

export function noController(why: string, line?: string | null): FailedControllerState {
  return {
    ok: false,
    why,
    line: line || "Can't approve PRs: " + why,
    items: new Map(),
    train: null,
    stranded: null,
    liveUpdate: null,
    request: null,
    releases: [],
    factsAge: null,
    asOf: null,
    raw: null,
    trainRaw: null,
    writes: [],
    halted: null,
  };
}

function offer(can: unknown, reason: unknown, readable: boolean): ParsedOffer {
  if (can === true && readable) return { can: true, reason: null };
  if (can === true) return { can: false, reason: "the controller's wave, pin or train token can't be read" };
  return { can: false, reason: nonEmptyText(reason) };
}

function leftOut(list: unknown): ParsedLeftOut[] {
  if (!Array.isArray(list)) return [];
  const out: ParsedLeftOut[] = [];
  for (const e of list) {
    if (typeof e === "object" && e !== null && typeof (e as Record<string, unknown>).item === "string") {
      const rec = e as Record<string, unknown>;
      if (rec.item) out.push({ item: rec.item as string, reason: nonEmptyText(rec.reason) });
    }
  }
  return out;
}

export function parseTrain(t: unknown): ParsedTrain | null {
  if (!isRecord(t)) return null;
  const wave = typeof t.wave === "number" && Number.isInteger(t.wave) && t.wave >= 1 ? t.wave : null;
  const pin = typeof t.pin === "string" && PIN.test(t.pin) ? t.pin : null;
  const token = typeof t.token === "string" && TOKEN.test(t.token) ? t.token : null;
  const holds: ParsedHold[] = [];
  if (Array.isArray(t.holds)) {
    for (const h of t.holds) {
      if (isRecord(h)) {
        holds.push({
          repo: nonEmptyText(h.repo),
          reason: nonEmptyText(h.reason),
          until: nonEmptyText(h.until),
          window: nonEmptyText(h.window),
        });
      }
    }
  }
  let publishConsent: ParsedPublishConsent | null = null;
  if (isRecord(t.publish_consent)) {
    const pc = t.publish_consent;
    if (
      typeof pc.wave === "number" &&
      Number.isInteger(pc.wave) &&
      pc.wave === wave &&
      typeof pc.repo === "string" &&
      REPO.test(pc.repo) &&
      typeof pc.sha === "string" &&
      HEX40.test(pc.sha)
    ) {
      publishConsent = { wave: pc.wave, repo: pc.repo, sha: pc.sha };
    }
  }
  return {
    wave,
    pin,
    token,
    state: nonEmptyText(t.state) || "unknown",
    holds,
    requested: t.requested === true,
    failedRepo: nonEmptyText(t.failed_repo),
    failureReason: nonEmptyText(t.failure_reason),
    failureUrl: prUrl(t.failure_url),
    failureEvent: typeof t.failure_event === "string" && /^event:[1-9][0-9]{0,18}$/.test(t.failure_event)
      ? t.failure_event
      : null,
    items: (Array.isArray(t.items) ? t.items : []).filter((i): i is string => typeof i === "string" && i.length > 0),
    blocked: leftOut(t.blocked),
    skipped: leftOut(t.skipped),
    checking: checkingOf(t.checking),
    "retry-pin": offer(t.can_retry_pin, null, t.state === "unclean" && wave !== null && pin !== null),
    "deploy-now": offer(t.can_deploy_now, t.deploy_now_reason, wave !== null && pin !== null),
    "publish-consent": offer(publishConsent !== null, null, wave !== null),
    publishConsent,
    override: offer(t.can_override, t.override_reason, wave !== null && pin !== null),
    abandon: offer(t.can_abandon, t.abandon_reason, wave !== null && token !== null),
  };
}

function checkingOf(c: unknown): ParsedChecking | null {
  if (!isRecord(c)) return null;
  const rawItems = Array.isArray(c.items)
    ? c.items.map((x) => nonEmptyText(x)).filter((x): x is string => x !== null)
    : [];
  const item = rawItems[0] ?? nonEmptyText(c.item);
  if (!item) return null;
  const items = rawItems.length > 0 ? Array.from(new Set(rawItems)) : [item];
  const since = typeof c.since === "string" ? Date.parse(c.since) : NaN;
  return { item, items, since: Number.isFinite(since) ? since : null };
}

function checkFailedOf(c: unknown, head: string | null): ParsedCheckFailed | null {
  if (!isRecord(c) || typeof c.head !== "string" || !HEX40.test(c.head)) return null;
  if (head && c.head !== head) return null;
  const tests = (Array.isArray(c.tests) ? c.tests : []).filter((t): t is string => typeof t === "string" && t.length > 0);
  return { head: c.head, tests, log: nonEmptyText(c.log), why: nonEmptyText(c.why) };
}

export function parseRequest(r: unknown): ParsedRequest | null {
  if (!isRecord(r)) return null;
  const repos: string[] = [];
  if (Array.isArray(r.repos)) {
    for (const repo of r.repos) {
      if (typeof repo === "string" && REPO.test(repo) && !repos.includes(repo)) repos.push(repo);
    }
  }
  const can = r.can_request === true && repos.length > 0;
  return {
    can,
    reason: can ? null : nonEmptyText(r.reason) || (r.can_request === true ? "the controller names no repos" : "not offered now"),
    repos,
    mergesOnly: typeof r.deploys === "boolean" ? !r.deploys : Array.isArray(r.repos) && r.repos.length === 0,
  };
}

function uniqueStrings(list: unknown): string[] {
  if (!Array.isArray(list)) return [];
  const out: string[] = [];
  for (const v of list) {
    if (typeof v === "string" && v && !out.includes(v)) out.push(v);
  }
  return out;
}

export function parseStranded(s: unknown): ParsedStranded | null {
  if (!isRecord(s)) return null;
  const repos: ParsedStrandedRepo[] = [];
  const seenRepos = new Set<string>();
  const rawRepos = Array.isArray(s.repos) ? s.repos : [];
  let reposWhole = true;
  for (const entry of rawRepos) {
    if (!isRecord(entry)) {
      reposWhole = false;
      continue;
    }
    const repo = typeof entry.repo === "string" && REPO.test(entry.repo) ? entry.repo : null;
    const mainSha = typeof entry.main_sha === "string" && HEX40.test(entry.main_sha) ? entry.main_sha : null;
    const items = uniqueStrings(entry.items);
    if (!repo || !mainSha || items.length === 0 || seenRepos.has(repo)) {
      reposWhole = false;
      continue;
    }
    seenRepos.add(repo);
    const prodSha = typeof entry.prod_sha === "string" && HEX40.test(entry.prod_sha) ? entry.prod_sha : null;
    const aheadBy =
      typeof entry.ahead_by === "number" && Number.isInteger(entry.ahead_by) && entry.ahead_by >= 0
        ? entry.ahead_by
        : null;
    const riders: ParsedStrandedRider[] = [];
    if (Array.isArray(entry.riders)) {
      for (const r of entry.riders) {
        if (isRecord(r) && typeof r.item === "string" && r.item) {
          riders.push({
            item: r.item,
            author: nonEmptyText(r.author),
            title: nonEmptyText(r.title),
          });
        }
      }
    }
    const unattributed =
      typeof entry.unattributed === "number" && Number.isInteger(entry.unattributed) && entry.unattributed >= 0
        ? entry.unattributed
        : 0;
    repos.push({ repo, prodSha, mainSha, aheadBy, items, riders, unattributed });
  }
  const items = uniqueStrings(s.items);
  const waiting = uniqueStrings(s.waiting);
  const problems = uniqueStrings(s.problems);
  if (repos.length === 0 && items.length === 0 && problems.length === 0) return null;
  // Fail closed if any deployable repo entry was unreadable on the wire.
  const canDeploy = s.can_deploy === true && repos.length > 0 && reposWhole;
  const reason = canDeploy
    ? null
    : nonEmptyText(s.reason) ||
      problems[0] ||
      (s.can_deploy === true ? "the controller's stranded commits can't be read" : "not offered now");
  const signature = repos.map((r) => r.repo + "@" + r.mainSha).join(",");
  return { canDeploy, reason, repos, items, waiting, problems, signature };
}

function parseLiveHoldOverride(raw: unknown): ParsedLiveHoldOverride | null {
  if (!isRecord(raw)) return null;
  const wave = typeof raw.wave === "number" && Number.isInteger(raw.wave) && raw.wave >= 1 ? raw.wave : null;
  const pin = typeof raw.pin === "string" && PIN.test(raw.pin) ? raw.pin : null;
  const sha = typeof raw.sha === "string" && HEX40.test(raw.sha) ? raw.sha : null;
  const windowLabel = nonEmptyText(raw.window);
  const reason = nonEmptyText(raw.reason);
  if (wave === null || !pin || !sha || !windowLabel || !reason) return null;
  const waitUntil = nonEmptyText(raw.wait_until);
  const behind =
    typeof raw.behind === "number" && Number.isInteger(raw.behind) && raw.behind >= 0 ? raw.behind : null;
  const newerBehind =
    typeof raw.newer_behind === "number" && Number.isInteger(raw.newer_behind) && raw.newer_behind >= 0
      ? raw.newer_behind
      : null;
  return { wave, pin, sha, window: windowLabel, reason, waitUntil, behind, newerBehind };
}

export function parseLiveUpdate(u: unknown): ParsedLiveUpdate | null {
  if (!isRecord(u)) return null;
  const repo = typeof u.repo === "string" && REPO.test(u.repo) ? u.repo : null;
  const head = typeof u.head === "string" && HEX40.test(u.head) ? u.head : null;
  const target = typeof u.target === "string" && HEX40.test(u.target) ? u.target : null;
  const behind =
    typeof u.behind === "number" && Number.isInteger(u.behind) && u.behind >= 1 ? u.behind : null;
  const ahead =
    typeof u.ahead === "number" && Number.isInteger(u.ahead) && u.ahead >= 0 ? u.ahead : 0;
  if (!repo || !head || !target || behind === null) return null;
  const commits: ParsedLiveCommit[] = [];
  if (Array.isArray(u.commits)) {
    for (const entry of u.commits) {
      if (!isRecord(entry) || typeof entry.commit !== "string" || !entry.commit) continue;
      commits.push({
        commit: entry.commit,
        pr: typeof entry.pr === "number" && Number.isInteger(entry.pr) ? entry.pr : null,
        subject: nonEmptyText(entry.subject),
      });
    }
  }
  const canUpdate = u.can_update === true;
  const reason = canUpdate ? null : nonEmptyText(u.reason) || "not offered now";
  const holdOverride = canUpdate ? null : parseLiveHoldOverride(u.hold_override);
  return { repo, head, target, behind, ahead, commits, canUpdate, reason, holdOverride };
}

export function parseLastAbandon(a: unknown): ParsedLastAbandon | null {
  if (!isRecord(a) || typeof a.wave !== "number" || !Number.isInteger(a.wave) || a.wave < 1) return null;
  const who =
    typeof a.by === "string" && Object.prototype.hasOwnProperty.call(ABANDONED_BY, a.by)
      ? (ABANDONED_BY[a.by] ?? "the release controller")
      : "the release controller";
  return {
    wave: a.wave,
    who,
    reason: nonEmptyText(a.reason),
    ts: typeof a.ts === "string" ? a.ts : null,
  };
}

export function shipWhenReadyOf(s: unknown): ParsedShipWhenReady | null {
  if (!isRecord(s) || typeof s.at !== "string" || typeof s.fired !== "boolean") return null;
  return { fired: s.fired };
}

export function cautionOf(c: unknown): ParsedCaution | null {
  if (!isRecord(c) || typeof c.reason !== "string" || !c.reason.trim()) return null;
  return { reason: c.reason.slice(0, 200) };
}

export function mergeHoldOf(h: unknown): ParsedMergeHold | null {
  const caution = cautionOf(h);
  return caution && isRecord(h) && typeof h.id === "number"
    ? { id: h.id, reason: caution.reason, byOwner: h.by === "owner" }
    : null;
}

const RELEASE_STATES: readonly string[] = ["failed", "no-answer", "working", "quiet"];
const HOLD_STATES: readonly string[] = ["held", "off", "holding", "releasing"];

function timeOf(v: unknown): number | null {
  const at = typeof v === "string" ? Date.parse(v) : NaN;
  return Number.isNaN(at) ? null : at;
}

export function parseReleases(list: unknown): ParsedRelease[] {
  if (!Array.isArray(list)) return [];
  const out: ParsedRelease[] = [];
  for (const r of list) {
    if (!isRecord(r) || typeof r.repo !== "string" || !REPO.test(r.repo)) continue;
    const words = (e: Record<string, unknown>) => ({
      state: nonEmptyText(e.state) ?? "unknown",
      detail: nonEmptyText(e.detail),
      reason: nonEmptyText(e.reason),
      log: nonEmptyText(e.log),
    });
    const commit = (v: unknown) => (typeof v === "string" && HEX40.test(v) ? v : null);
    const prs: ParsedReleasePr[] = [];
    for (const e of Array.isArray(r.prs) ? r.prs : []) {
      if (!isRecord(e) || typeof e.pr !== "number") continue;
      prs.push({ ...words(e), pr: e.pr, since: timeOf(e.since), tryAgain: e.try_again === true });
    }
    out.push({
      repo: r.repo,
      state: RELEASE_STATES.includes(r.state as string) ? (r.state as ReleaseState) : "no-answer",
      prs,
      deploy: isRecord(r.deploy) ? { ...words(r.deploy), tryAgain: commit(r.deploy.try_again) } : null,
      refused: nonEmptyText(r.refused),
      requestDeploy: commit(r.request_deploy),
      hold: HOLD_STATES.includes(r.hold as string) ? (r.hold as ParsedRelease["hold"]) : null,
      answeredAt: timeOf(r.answered_at),
      late: r.late === true,
      problem: nonEmptyText(r.problem),
    });
  }
  return out;
}

/** The buttons a row offers, each as what it sends. */
export function releaseActions(row: ParsedRelease): {
  readonly prs: ReadonlyMap<number, ReleaseAction>;
  readonly retry: ReleaseAction | null;
  readonly request: ReleaseAction | null;
  readonly hold: ReleaseAction | null;
} {
  const { repo, deploy, requestDeploy, hold } = row;
  return {
    prs: new Map(row.prs.filter((e) => e.tryAgain).map((e) => [e.pr, { route: "try-again", body: { repo, pr: e.pr } }])),
    retry: deploy?.tryAgain ? { route: "try-again", body: { repo, sha: deploy.tryAgain } } : null,
    request: requestDeploy ? { route: "release-deploy", body: { repo, sha: requestDeploy } } : null,
    hold: hold ? { route: "hold-deploys", body: { repo, on: hold === "off" || hold === "releasing" } } : null,
  };
}

export function releaseKey(action: ReleaseAction): string {
  return action.route + " " + JSON.stringify(action.body);
}

/** Whether a row still offers what this button sends. */
export function releaseOffered(rows: readonly ParsedRelease[], key: string): boolean {
  return rows.some((row) => {
    const { prs, retry, request, hold } = releaseActions(row);
    return [...prs.values(), retry, request, hold].some((action) => action !== null && releaseKey(action) === key);
  });
}

export function parseFiles(list: unknown): ParsedWriteFile[] {
  if (!Array.isArray(list)) return [];
  const out: ParsedWriteFile[] = [];
  for (const f of list) {
    if (!isRecord(f)) continue;
    // A summary's file has no text; one whose text isn't a string isn't one this page can show.
    if (
      typeof f.name === "string" &&
      f.name &&
      (f.text === undefined || typeof f.text === "string") &&
      typeof f.sha256 === "string" &&
      WRITE_HASH.test(f.sha256)
    ) {
      out.push({ name: f.name, text: typeof f.text === "string" ? f.text : null, sha256: f.sha256 });
    }
  }
  return out;
}

export function parseSeries(list: unknown): ParsedSeriesFile[] {
  if (!Array.isArray(list)) return [];
  const out: ParsedSeriesFile[] = [];
  for (const f of list) {
    if (
      isRecord(f) &&
      f.index === out.length + 1 &&
      typeof f.name === "string" &&
      f.name &&
      typeof f.sha256 === "string" &&
      WRITE_HASH.test(f.sha256) &&
      typeof f.size === "number" &&
      Number.isInteger(f.size) &&
      f.size >= 0
    ) {
      out.push({ index: f.index, name: f.name, sha256: f.sha256, size: f.size });
    }
  }
  return out;
}

/** Whether a write is all there for the overlay to show before Approve: its command, every file's text, and its
 *  series listed whole (each series file's text is read when asked, #1104). */
export function writeComplete(w: ParsedProductionWrite): boolean {
  return (
    w.hash !== null &&
    w.command !== null &&
    [...w.files, ...w.bound].every((f) => f.text !== null) &&
    w.series.length === w.seriesCount
  );
}

export function parseWrites(list: unknown): ParsedProductionWrite[] {
  const out: ParsedProductionWrite[] = [];
  for (const w of Array.isArray(list) ? list : []) {
    if (typeof w !== "object" || w === null) continue;
    const rec = w as Record<string, unknown>;
    if (
      typeof rec.id !== "number" ||
      !Number.isInteger(rec.id) ||
      rec.id < 1 ||
      typeof rec.state !== "string" ||
      (rec.command !== undefined && typeof rec.command !== "string") ||
      out.some((x) => x.id === rec.id)
    ) {
      continue;
    }
    const hash = typeof rec.hash === "string" && WRITE_HASH.test(rec.hash) ? rec.hash : null;
    const files = parseFiles(rec.files);
    const bound = parseFiles(rec.bound);
    const whole =
      files.length === (Array.isArray(rec.files) ? rec.files.length : 0) &&
      bound.length === (Array.isArray(rec.bound) ? rec.bound.length : 0);
    let canApprove = rec.can_approve === true;
    let approveReason = nonEmptyText(rec.approve_reason);
    if (canApprove && (!hash || !whole)) {
      canApprove = false;
      approveReason = "this page can't read all of it";
    }
    out.push({
      id: rec.id,
      state: rec.state,
      command: typeof rec.command === "string" ? rec.command : null,
      cwd: nonEmptyText(rec.cwd),
      files,
      bound,
      seriesCount:
        typeof rec.series_count === "number" && Number.isInteger(rec.series_count) && rec.series_count >= 0
          ? rec.series_count
          : 0,
      seriesSeenRequired: rec.series_seen_required === true,
      series: parseSeries(rec.series),
      why: nonEmptyText(rec.why),
      ref: nonEmptyText(rec.ref),
      proposer: nonEmptyText(rec.proposer),
      proposerSession: nonEmptyText(rec.proposer_session),
      hash,
      canApprove,
      approveReason,
      canReject: rec.can_reject === true,
      rejectReason: nonEmptyText(rec.reject_reason),
      reason: nonEmptyText(rec.reason),
      expiresAt: nonEmptyText(rec.expires_at),
      startAt: nonEmptyText(rec.start_at),
      endAt: nonEmptyText(rec.end_at),
      waiting: rec.waiting === true,
      approvedAt: nonEmptyText(rec.approved_at),
      startedAt: nonEmptyText(rec.started_at),
      proposedAt: nonEmptyText(rec.proposed_at),
      endedAt: nonEmptyText(rec.ended_at),
      ageS: typeof rec.age_s === "number" && Number.isInteger(rec.age_s) ? rec.age_s : null,
      exitCode: typeof rec.exit_code === "number" && Number.isInteger(rec.exit_code) ? rec.exit_code : null,
      output: typeof rec.output === "string" ? rec.output : null,
    });
  }
  return out;
}

export interface ParsedWriteShow {
  /** The write in full, or null when this page can't show all of it. */
  readonly write: ParsedProductionWrite | null;
  /** Why not, for the owner, or null. */
  readonly why: string | null;
}

/** `GET <mount>/api/write-show?id=N` (#1107): write N in full, for the overlay to show before it offers Approve. */
export function parseWriteShow(answer: ControllerAnswer, id: number): ParsedWriteShow {
  const b = answer.body;
  const error = isRecord(b) && typeof b.error === "string" && b.error ? b.error : null;
  if (answer.status === 0) {
    return { write: null, why: answer.timedOut === true ? "the release controller didn't answer in time" : "release controller not reachable" };
  }
  if (isRecord(b) && b.too_large === true) return { write: null, why: error || "the controller's answer is too large" };
  if (answer.status !== 200 || !isRecord(b) || b.ok !== true) {
    return { write: null, why: error || "release controller answered HTTP " + answer.status };
  }
  const raw = isRecord(b.write) ? b.write : null;
  const [w] = parseWrites(raw ? [raw] : []);
  if (!raw || !w || w.id !== id) return { write: null, why: "this page can't read write " + id };
  const whole =
    Array.isArray(raw.files) && w.files.length === raw.files.length &&
    Array.isArray(raw.bound) && w.bound.length === raw.bound.length &&
    (w.seriesCount === 0 || (Array.isArray(raw.series) && w.series.length === raw.series.length));
  if (!whole || !writeComplete(w)) return { write: null, why: "this page can't read all of it" };
  return { write: w, why: null };
}

export interface ParsedSeriesFileShow {
  /** The file's text, or null when this page can't show it. */
  readonly text: string | null;
  readonly why: string | null;
}

/** `GET <mount>/api/write-show?id=N&file=K` (#1104): one file of write N's series, from its sealed copy. */
export function parseSeriesFileShow(answer: ControllerAnswer, entry: ParsedSeriesFile): ParsedSeriesFileShow {
  const b = answer.body;
  const error = isRecord(b) && typeof b.error === "string" && b.error ? b.error : null;
  if (answer.status === 0) {
    return { text: null, why: answer.timedOut === true ? "the release controller didn't answer in time" : "release controller not reachable" };
  }
  if (answer.status !== 200 || !isRecord(b) || b.ok !== true || !isRecord(b.file)) {
    return { text: null, why: error || "release controller answered HTTP " + answer.status };
  }
  const f = b.file;
  if (f.index !== entry.index || f.name !== entry.name || f.sha256 !== entry.sha256 || typeof f.text !== "string") {
    return { text: null, why: "this page can't read " + entry.name };
  }
  return { text: f.text, why: null };
}

/**
 * The single boundary parsing `GET <mount>/api/state`. Anything untrusted returns `noController(...)` with no buttons.
 */
export function parseTrainState(answer: ControllerAnswer, exclusions?: ReadonlyMap<string, string>): ParsedControllerState {
  const b = answer.body;
  const error =
    typeof b === "object" && b !== null && typeof (b as Record<string, unknown>).error === "string"
      ? ((b as Record<string, unknown>).error as string)
      : null;
  if (answer.status === 0 && answer.timedOut === true) {
    return noController("release controller slow: no answer yet, still asking");
  }
  if (answer.status === 0) return noController("release controller not reachable");
  if (answer.status === 403) {
    return noController("the release controller refused this page: " + (error || "not signed in as the owner"));
  }
  // The page server read more than it reads (#1107): the controller answered, so it isn't unreachable.
  if (isRecord(b) && b.too_large === true) return noController(error || "the controller's answer is too large");
  if (answer.status !== 200) {
    return noController("release controller not reachable (HTTP " + answer.status + (error ? ": " + error : "") + ")");
  }
  if (!isRecord(b)) return noController("release controller's answer isn't JSON");
  if ("ok" in b && b.ok !== true) return noController("release controller error: " + (error || "no reason given"));
  if (b.version !== TRAIN.version) {
    return noController(
      "release controller version " + JSON.stringify(b.version === undefined ? null : b.version) + " isn't one this page knows",
    );
  }
  if (!Array.isArray(b.items)) return noController("release controller's state has no items list");
  const items = new Map<string, ParsedControllerItem>();
  for (const rawItem of b.items) {
    if (typeof rawItem !== "object" || rawItem === null) continue;
    const it = rawItem as Record<string, unknown>;
    if (typeof it.item !== "string" || items.has(it.item)) continue;
    const head = typeof it.head === "string" && HEX40.test(it.head) ? it.head : null;
    const mark = typeof it.mark === "string" && it.mark.length > 0 && it.mark.length <= 200 ? it.mark : null;
    let canApprove = it.can_approve === true;
    let reason = nonEmptyText(it.reason);
    if (canApprove && (!head || !mark)) {
      canApprove = false;
      reason = "the controller's head or mark for this PR can't be read";
    }
    items.set(it.item, {
      item: it.item,
      head,
      mark,
      canApprove,
      reason,
      state: nonEmptyText(it.state),
      trainState: nonEmptyText(it.train_state) || "none",
      holdReason: nonEmptyText(it.hold_reason),
      carriedFrom: typeof it.approval_carried_from === "string" && HEX40.test(it.approval_carried_from) ? it.approval_carried_from : null,
      shipWhenReady: shipWhenReadyOf(it.ship_when_ready),
      caution: cautionOf(it.caution),
      hold: mergeHoldOf(it.hold),
      checkFailed: checkFailedOf(it.check_failed, head),
      polledExclusion: exclusions?.get(it.item),
      title: nonEmptyText(it.title),
      url: prUrl(it.url),
      body: typeof it.body === "string" && it.body.trim() ? it.body : null,
    });
  }
  const ts = typeof b.ts === "string" ? Date.parse(b.ts) : NaN;
  const asOf =
    Number.isFinite(ts) && typeof b.facts_age_s === "number" && Number.isInteger(b.facts_age_s) && b.facts_age_s >= 0
      ? ts - b.facts_age_s * 1000
      : null;
  const halted = isRecord(b.halted)
    ? nonEmptyText(b.halted.reason) || "release controller is halted"
    : null;
  return {
    ok: true,
    why: null,
    items,
    factsAge: typeof b.facts_age_s === "number" ? b.facts_age_s : null,
    asOf,
    train: parseTrain(b.train),
    stranded: parseStranded(b.stranded),
    liveUpdate: parseLiveUpdate(b.live_update),
    request: parseRequest(b.request),
    releases: parseReleases(b.releases),
    writes: parseWrites(b.writes),
    writesUnlisted:
      typeof b.writes_unlisted === "number" && Number.isSafeInteger(b.writes_unlisted) && b.writes_unlisted > 0
        ? b.writes_unlisted
        : 0,
    raw: JSON.stringify(b),
    trainRaw: JSON.stringify([
      b.train === undefined ? null : b.train,
      b.stranded === undefined ? null : b.stranded,
      b.request === undefined ? null : b.request,
    ]),
    lastAbandon: parseLastAbandon(b.last_abandon),
    halted,
  };
}

export function errorWords(answer: ControllerAnswer): ControllerMessage {
  const b = answer.body;
  const err =
    typeof b === "object" && b !== null && typeof (b as Record<string, unknown>).error === "string" && (b as Record<string, unknown>).error
      ? ((b as Record<string, unknown>).error as string)
      : null;
  if (answer.status === 403) return { bad: true, text: err || "not signed in as the owner" };
  if (err) return { bad: true, text: err };
  return { bad: true, text: "release controller answered HTTP " + answer.status + (b ? "" : " with no JSON") };
}

/** The page's words for an Approve's answer. mergesOnly: the project has no repo that deploys (#1543). */
export function approveWords(answer: ControllerAnswer, sent: { readonly head: string }, mergesOnly = false): ControllerMessage {
  const b = answer.body;
  const at = " at " + sent.head.slice(0, 7);
  if (answer.status === 200 && typeof b === "object" && b !== null && (b as Record<string, unknown>).ok === true) {
    const already = Boolean((b as Record<string, unknown>).already);
    const does = mergesOnly ? "merges it" : "merges and deploys it";
    return { bad: false, text: (already ? "Already approved" : "Approved") + at + ": the release controller " + does };
  }
  if (answer.status === 0) return { bad: true, text: "release controller not reachable: the approval may not have arrived" };
  return errorWords(answer);
}

export function trainWords(answer: ControllerAnswer): ControllerMessage {
  const b = answer.body;
  if (answer.status === 200 && typeof b === "object" && b !== null && (b as Record<string, unknown>).ok === true) {
    const rec = b as Record<string, unknown>;
    return { bad: false, text: nonEmptyText(rec.message) || (rec.already ? "Already recorded" : "Recorded") };
  }
  if (answer.status === 0) return { bad: true, text: "release controller not reachable: it may not have arrived" };
  return errorWords(answer);
}

export function overrideWhat(t: { readonly holds: readonly { readonly repo: string | null; readonly window: string | null }[] }): string {
  const h = t.holds.find((x) => x.window) || t.holds[0];
  if (!h || !h.repo) return "the hold";
  return h.repo + "'s " + (h.window ? h.window.replace(/^the /, "") : "hold");
}
