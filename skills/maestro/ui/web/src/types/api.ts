import type { TrainItemState } from "./controller.ts";
import type { AttachmentBrief, AttachmentRow } from "./media.ts";

export type PageMode = "tailnet" | "loopback";

export type AgentKind = "claude" | "codex" | "gemini";

export type AgentProcessState =
  | "blocked"
  | "finished"
  | "working"
  | "compacting"
  | "background"
  | "idle"
  | "unknown"
  | "dead";

export type LiveState = "behind" | "ahead" | "diverged";

export interface LiveEntry {
  commit: string;
  pr: number | null;
  subject: string | null;
  name: string | null;
}

/** Live checkout status against `origin/main` (`data.live_view`). */
export interface LiveView {
  state: LiveState;
  behind: number;
  ahead: number;
  lacks: LiveEntry[];
  extra: LiveEntry[];
  fetch_failed: boolean;
  fetch_error: string | null;
  fetched_at: string | null;
  fetch_age: number | null;
  checkout: string | null;
}

export interface TopAlert {
  kind: "blocked" | "dead" | "unknown" | "refresh";
  text: string;
}

export interface TopBarView {
  alerts: TopAlert[];
  agents: number;
  need_you: number;
  watch_age: number | null;
  live: LiveView | null;
}

export interface IssueChip {
  ref: string;
  inferred: boolean;
  source: string;
  url: string | null;
}

export interface PrChip {
  ref: string;
  state: string | null;
  source: string;
  train_state: TrainItemState;
  merge_terminal: boolean;
  title: string | null;
  /** #1048: the title came from the server's kept fallback read, so the popup's own read replaces it. */
  title_placeholder?: boolean;
  url: string | null;
  body: string | null;
  body_clipped: boolean;
  github?: string | null;
  is_draft?: boolean | null;
  mergeable?: string | null;
  train_excluded?: boolean;
  /** #1089: the train's own words for leaving it out. */
  train_excluded_reason?: string | null;
  /** #1089: the branch the PR targets. */
  base_ref?: string | null;
}

export interface QuestionItem {
  id: string | null;
  label: string | null;
  briefing: string | null;
  prompt: string | null;
  weight: string | null;
  recommendation: string | null;
  rationale: string | null;
  unsure: string | null;
  kind: string;
  urgency: string | null;
  briefed_age: number | null;
  state_age: number | null;
  blocks: string[];
  command: string | null;
  run_from: string | null;
  needed_for: string | null;
  waiting_prompt: string | null;
  // Present on items grouped under "Other open items".
  nickname?: string | null;
  session_state?: string;
}

export interface ParkedItemEntry {
  id: string | null;
  label: string | null;
  condition: string;
  due: string | null;
  overdue: boolean;
  // Present on items grouped under "Other open items".
  nickname?: string | null;
  session_state?: string;
  parked_age?: number | null;
}

export interface WaitingRow {
  icon: "park" | "mech" | "dep";
  title: string;
  sub: string;
  due?: string | null;
  overdue?: boolean;
  description?: string | null;
  wait_id?: string | null;
  /** #995: a review wait's review, shown as the review and never by its wait number. */
  review?: { review: string | null; round: number | null; label: string | null } | null;
}

export interface AgentLastMessage {
  text: string;
  truncated: boolean;
  age: number | null;
  /** #753: when it was said, its transcript message id, and the characters `status --full-last` kept. */
  at?: string | null;
  id?: string | null;
  limit?: number | null;
}

/** #1010: the last engagement the agent had, set only when it holds no open task. */
export interface AgentEngagementBrief {
  id: string;
  title: string;
  ended: boolean;
}

/** #1010: a task the agent holds, for its Working on list; #1083: finished ones too, with each one's state. */
export interface AgentTaskBrief {
  initiatives?: string[];
  id: string;
  engagement: string;
  title: string;
  state: string;
}

/** #1242: a PR shown under an engagement row on the agent detail pane. */
export interface AgentEngagementPr {
  ref: string;
  state: string | null;
  train_state: TrainItemState;
  merge_terminal?: boolean;
  github?: string | null;
  base_ref?: string | null;
}

/** #1242: an open engagement the agent holds an open task in, for the agent detail pane. */
export interface AgentEngagementRow {
  id: string;
  title: string;
  state: string;
  activity_at?: string | null;
  rev?: string | null;
  prs: AgentEngagementPr[];
}

/** One listed agent row from `/api/state` (`data.agent_view`). */
export interface AgentRow {
  initiatives?: string[];
  session_id: string | null;
  nickname: string;
  agent: AgentKind | null;
  codex_mark: string | null;
  gemini_mark: string | null;
  emoji: string;
  image_url?: string;
  /** The portrait's GIF, whose first frame is `image_url`'s picture (#1635). */
  motion_url?: string;
  pronouns?: string;
  model?: string | null;
  effort?: string | null;
  idle_policy?: string | null;
  state: AgentProcessState | string | null;
  state_words: string | null;
  open_count: number;
  description: string;
  second: string | null;
  second_due: string | null;
  watched: boolean;
  task_status: "working" | "blocked" | "open" | null;
  engagement: AgentEngagementBrief | null;
  rex: string;
  alive: boolean | null;
  /** Whether `/api/unblock` reaches this agent (`data.unblock_target`), so the page opens Unblock only then. */
  unblockable: boolean;
  idle_age: number | null;
  working_on: {
    issue: IssueChip | null;
    prs: PrChip[];
    /** #1048: refs the list leaves out (dropped, or deployed over 3 days ago): still this agent's, never orphaned. */
    hidden_prs?: string[];
  };
  questions: QuestionItem[];
  parked_items: ParkedItemEntry[];
  open_question: string | null;
  blocked_prompt: string | null;
  waiting: WaitingRow[];
  last: AgentLastMessage | null;
  attachments: AttachmentBrief | null;
  tasks: AgentTaskBrief[];
  /** #1242: open engagements where this agent holds an open task, newest activity first. */
  engagements?: AgentEngagementRow[];
  other?: false;
}

/** Synthetic row for queue items whose session is not listed (`data.other_view`). */
export interface OtherItemsRow {
  session_id: "__other__";
  other: true;
  nickname: string;
  emoji: string;
  state: null;
  state_words: null;
  open_count: number;
  description: string;
  key: string | null;
  second: string | null;
  second_due: null;
  questions: QuestionItem[];
  parked: ParkedItemEntry[];
}

export type StateAgentRow = AgentRow | OtherItemsRow;

export interface IssueLink {
  ref: string;
  url: string | null;
}

export interface InitiativeAttachment {
  id: string;
  kind: "image" | "video" | "document";
  mime: string;
  ext: string;
  bytes: number | null;
  width: number | null;
  height: number | null;
  duration_s: number | null;
  codec: string | null;
  hevc: boolean;
  filename: string | null;
  caption: string | null;
  title: string | null;
  at: string | null;
  present: boolean;
  url: string | null;
  pinned?: boolean;
  by?: "worker" | "trakker" | "owner" | null;
  nickname?: string | null;
}

export interface SeatHolder {
  nickname: string | null;
  session_id: string;
}

export interface SeatView {
  name: string;
  pair: string;
  idle: string | null;
  brief: string | null;
  assignment: string | null;
  vacancy: string | null;
  holder: SeatHolder | null;
  holder_unknown: string | null;
}

export interface SeatsView {
  seats: SeatView[];
  error: string | null;
}

export interface MaestroSessionSummary {
  session_id: string | null;
  nickname: string | null;
  how: string | null;
  block: Record<string, unknown> | null;
  /** #1476: the page shows no Trakker and has finished looking, so it offers Start Trakker. */
  can_start?: boolean;
}

export interface WaitLocation {
  slug: string;
  title: string;
}

export interface OpenWait {
  id: string;
  title: string;
  kind: "timer" | "check" | "run" | "file" | "review";
  description: string | null;
  condition: string | null;
  at: string | null;
  deadline: string | null;
  added_at: string;
  added_by: string;
  recipient: { session_id: string; nickname: string; emoji?: string | null; image_url?: string | null } | null;
  /** Every initiative of the wait's engagement (#1006). */
  initiatives?: WaitLocation[];
}

export interface InitiativeReason {
  kind: "decision" | "approval" | "wait";
  id: string;
  summary: string;
  holder: string | null;
  at: string | null;
}

export interface ProjectInitiative {
  revision?: number;
  slug: string;
  title: string;
  state: "active" | "waiting" | "simmering" | "done";
  description: string | null;
  next: string | null;
  next_at: string | null;
  next_by?: string | null;
  edited_at: string | null;
  edited_by: string | null;
  grant?: { nickname: string; granted_at: string | null } | null;
  revisit_on: string | null;
  due: string | null;
  waiting_on: string | null;
  waiting: string;
  observed: InitiativeReason[];
  errors: string[];
  engagement_ids: string[];
  issues?: IssueLink[];
  engagement_issues?: IssueLink[];
  note_count: number;
  attachment_revision?: string | null;
  /** Changes when one of its engagements starts, ends or changes state. */
  engagement_revision?: string | null;
}

export interface InitiativeBriefing {
  as_of: string;
  day: string | null;
  zone: string;
  refresh_at: string | null;
  due_count: number;
  done_count: number;
  errors: string[];
  rows: ProjectInitiative[];
  /** Open and recently ended engagements in no initiative. */
  without_initiative?: { id: string; title: string; state: string }[];
}

/** Response from `GET /api/state` and SSE `state` events (`server.App.state_view`). */
export type OpenItem = Omit<QuestionItem, "id"> & {
  id: string;
  revision?: string;
  reason_agent?: AgentKind | null;
  attachments?: AttachmentRow[];
  advice?: {
    context: string;
    question: string;
    choices: Record<string, string>;
    recommended: string;
    why: string;
    review?: { pr: number | null; head: string; number: number; round: number };
  } | null;
};

export interface StateResponse {
  /** Absent on older pages, null when queue data is unavailable. */
  open_items?: OpenItem[] | null;
  item_receipts?: Record<string, {label: string; response: string}>;
  initiatives?: InitiativeBriefing | null;
  now: string;
  top: TopBarView;
  mode: PageMode;
  train_mount: string | null;
  live_train_mount?: string | null;
  train_mount_problem: string | null;
  project: string | null;
  projects: string[];
  agents: StateAgentRow[];
  waits?: OpenWait[] | null;
  seats: SeatsView | null;
  id_repos: string[];
  maestro: MaestroSessionSummary;
  errors: { status: string | null; queue: string | null };
  ages: { status: number | null; queue: number | null };
  chat_error: string | null;
  sender_error: string | null;
  loaded: boolean;
  /** #1095: set while the forwarder runs but isn't reading, so no pushes reach Trakker. */
  forwarder_banner?: { text: string } | null;
  /** #1555: the project's tools for the Maestro menu, and why any entry is left out. */
  tools?: { names: string[]; problems: string[] } | null;
  /** #936: the name the page says for Trakker. The rest only when the owner chose the name. */
  trakker?: { name: string; emoji?: string | null; image_url?: string | null; pronouns?: string | null };
  /** #1376: owner-triggered Trakker restart progress and outcome. */
  trakker_restart?: TrakkerRestartView | null;
  /** #1650: set only where no Maestro project owns the checkout, so `maestro update` is what moves it. */
  self_update?: { can_update: boolean; run: SelfUpdateRun | null } | null;
  /** #1295: each tool's usage against its plan's limits, for the Stats view's Limits card. Null before any reading. */
  limits?: LimitsView | null;
  /** #737 PR 3: Maestro-run reviews of PRs, by the PR's ref, newest first. */
  reviews?: Record<string, ReviewSummary[]> | null;
  /** #925: seen urgent alert marks persisted in maestro.db ({entry_id: entry_at_ms | null}). */
  urgent_seen?: Record<string, number | null> | null;
  /** #925: dismissed production write tokens per train mount persisted in maestro.db. */
  dismissed_writes?: Record<string, string[]> | null;
}

/** #1650: the last `maestro update` the page ran. */
export interface SelfUpdateRun {
  state: "running" | "done" | "refused" | "attention" | "stopped";
  text: string;
}

export type TrakkerRestartMode = "checkpoint" | "restart" | "start" | "finish";
export type TrakkerRestartStepName = "checkpoint" | "clear" | "model" | "effort" | "launch" | "header" | "maestro";
export type TrakkerRestartStepStatus = "pending" | "waiting" | "running" | "done" | "failed";

export interface TrakkerRestartStep {
  name: TrakkerRestartStepName;
  label: string;
  status: TrakkerRestartStepStatus;
  detail: string | null;
}

export interface TrakkerRestartView {
  id: string;
  mode: TrakkerRestartMode;
  state: "running" | "done" | "failed";
  step: TrakkerRestartStepName;
  steps: TrakkerRestartStep[];
  started_at: string;
  updated_at: string;
  finished_at: string | null;
  summary: string;
  hold: string | null;
  error: string | null;
  stopped_at: TrakkerRestartStepName | null;
  /** q746: a restart stopped after /clear, which the page can finish (model, effort, /maestro). */
  can_finish?: boolean;
}

export interface IdCardLink {
  label: string;
  href?: string;
  agent?: string;
}

export interface IdCardChoice {
  ref: string;
}

export interface IdCard {
  ref: string;
  kind: "item" | "pr" | "issue" | "pick";
  title: string;
  text: string | null;
  context?: string | null;
  state: string | null;
  at: string | null;
  who: string[];
  link: IdCardLink | null;
  choices?: IdCardChoice[];
  prompt?: string;
  recommendation?: string;
  rationale?: string;
  unsure?: string;
}

export type IdCardResponse =
  | { state: "loading" }
  | { state: "ok"; card: IdCard; error?: string }
  | { state: "not_found"; link?: IdCardLink | null }
  | { state: "failed"; error: string; link?: IdCardLink | null };

export type PrBodyResponse =
  | { state: "loading" }
  | { state: "ok"; title: string | null; url: string | null; body: string | null; body_clipped: boolean }
  | { state: "failed"; error: string };

export interface EngagementKeptAttachment extends AttachmentRow {
  task: string | null;
  report: string | null;
  nickname: string | null;
}

export type EngagementResponse =
  | { state: "loading" }
  | { state: "not_found" }
  | { state: "failed"; error: string }
  | { state: "ok"; engagement: Record<string, unknown> & { kept?: EngagementKeptAttachment[] } };

export interface StatsTotals {
  calls: number;
  input_tokens: number;
  cache_write_tokens: number | null;
  cache_read_tokens: number;
  output_tokens: number;
  reasoning_tokens: number | null;
  subagent_fresh_tokens: number;
  subagent_cache_read_tokens: number;
  fresh_tokens: number;
  cache_hit_ratio: number | null;
  fresh_share?: number;
  cache_read_share?: number;
}

export interface StatsCoordinatorSplit extends StatsTotals {
  name: string;
  fresh_per_push: number | null;
  fresh_per_triage: number | null;
}

export interface StatsSessionRow extends StatsTotals {
  session_id: string;
  agent: string;
  started_at: string | null;
  models: string[];
}

export interface StatsAgentRow extends StatsTotals {
  key: string;
  label: string;
  role: "worker" | "coordinator";
  runtimes: string[];
  sessions: number;
  clears: number;
  compacts: number;
  models: string[];
  session_rows: StatsSessionRow[];
}

export interface StatsProviderRow extends StatsTotals {
  key: string;
  label: string;
  models: number;
  runtimes: string[];
  sessions: number;
}

export interface StatsModelOption {
  id: string;
  provider: string;
  provider_label: string;
  family: string;
  runtimes: string[];
}

export interface StatsModelRow extends StatsTotals {
  key: string;
  label: string;
  family: string;
  provider?: string;
  provider_label?: string;
  runtimes: string[];
  sessions: number;
}

export interface StatsEngagementRow extends StatsTotals {
  key: string;
  label: string;
  issues: string[];
  prs_merged: number;
  agents: string[];
}

export interface StatsIssueRow extends StatsTotals {
  key: string;
  label: string;
  prs_merged: number;
  agents: string[];
}

export interface StatsDayRow extends StatsTotals {
  key: string;
  label: string;
  coordinator_fresh: number;
  workers_fresh: number;
  coordinator_cache_read: number;
  workers_cache_read: number;
  coordinator_share: number;
  prs_merged: number;
}

export interface StatsCoverage {
  sessions_tracked: number;
  sessions_with_usage: number;
  sessions_missing_transcript: number;
  sessions_unreadable: number;
  unreported_fields: Record<string, string[]>;
  live_overlay_calls: number;
  last_ingested_at: string | null;
  backfilled_at: string | null;
}

export interface StatsReviewGroupRow {
  key: string;
  label: string;
  provider: string;
  provider_label: string;
  family?: string;
  models?: number;
  reviews_completed: number;
  rounds_total: number;
  avg_rounds: number | null;
  clean_round_1: number;
  clean_round_1_share: number | null;
  hit_cap_4: number;
  hit_cap_4_share: number | null;
  findings_fixed: number;
  avg_findings_fixed: number | null;
  unfinished: number;
}

export type StatsReviewSource = "parsed" | "maestro";

/** One Maestro-run reviewer model and effort (#737 PR 2). */
export interface StatsReviewerRow {
  key: string;
  model: string;
  effort: string;
  source: StatsReviewSource;
  reviews: number;
  reviews_completed: number;
  rounds_total: number;
  avg_rounds: number | null;
  clean_round_1: number;
  clean_round_1_share: number | null;
  capped: number;
  capped_share: number | null;
  findings?: Partial<Record<"P0" | "P1" | "P2" | "P3", number>>;
  findings_fixed: number;
  avg_minutes_per_round: number | null;
  attempts: number;
  no_verdict: number;
  no_verdict_share: number | null;
  tokens?: { input_tokens: number; output_tokens: number } | null;
}

export interface StatsReviewSourceRow {
  source: StatsReviewSource;
  reviews_completed: number;
  rounds_total: number;
  avg_rounds: number | null;
  clean_round_1: number;
  clean_round_1_share: number | null;
  hit_cap_4: number;
  hit_cap_4_share: number | null;
  findings_fixed: number;
  avg_findings_fixed: number | null;
  unfinished: number;
}

export interface StatsOps {
  filtered?: boolean;
  watch_triage: {
    total_pushes: number;
    turn_pushes: number;
    turn_push_share: number | null;
    triaged_total: number;
    triaged_none: number;
    triaged_item: number;
    triaged_none_share: number | null;
    filter_total: number;
    filter_dropped: number;
    filter_drop_rate: number | null;
    filter_wrong_drops: number;
    action_held: number;
    action_failed: number;
    median_push_to_mark_s: number | null;
    unattributed_pushes_excluded?: number;
  };
  review_loops: {
    reviews_completed: number;
    rounds_total: number;
    avg_rounds: number | null;
    clean_round_1: number;
    clean_round_1_share: number | null;
    hit_cap_4: number;
    hit_cap_4_share: number | null;
    findings_fixed?: number;
    avg_findings_fixed?: number | null;
    unfinished: number;
    by_provider?: StatsReviewGroupRow[];
    by_model?: StatsReviewGroupRow[];
    by_source?: StatsReviewSourceRow[];
    by_reviewer?: StatsReviewerRow[];
  };
  context_tidy: {
    compacts: number;
    clears: number;
    median_compact_tokens: number | null;
    tidies_held: number;
    tidies_failed: number;
    api_errors_resumed: number;
    api_errors_stuck: number;
  };
  delivery_queue: {
    train_available: boolean;
    prs_opened: number;
    prs_merged: number;
    prs_deployed: number;
    prs_unattributed?: number;
    engagements_closed: number;
    items_opened: number;
    items_settled: number;
    median_settle_s: number | null;
    relays_total: number;
    relays_ok: number;
    relays_held_or_failed: number;
    relays_ok_rate: number | null;
    shutdowns_clean: number;
    shutdowns_dead: number;
    fresh_tokens_per_pr: number | null;
  };
}

export interface StatsResponse {
  project: string;
  coordinator: string;
  generated_at: string;
  window: { since: string | null; until: string | null; days: number | null; all: boolean };
  filters: { runtime: string; role: string; provider?: string; model?: string };
  totals: StatsTotals;
  split: { coordinator: StatsCoordinatorSplit; workers: StatsTotals };
  coverage: StatsCoverage;
  runtimes: string[];
  providers?: string[];
  models?: StatsModelOption[];
  by_agent: StatsAgentRow[];
  by_provider?: StatsProviderRow[];
  by_model: StatsModelRow[];
  by_engagement: StatsEngagementRow[];
  by_issue: StatsIssueRow[];
  by_day: StatsDayRow[];
  ops: StatsOps;
}

export interface StatsApiEnvelope {
  state: "loading" | "ok" | "failed";
  stats: StatsResponse | null;
  error: string | null;
}

/** #737: a Maestro-run review's round, as it stands. */
export type ReviewRoundState = "queued" | "running" | "done";
export type ReviewVerdict = "clean" | "findings" | "no_verdict" | "refused" | "stopped";

/** One review as a PR card shows it (`status --json` reviews, maestro_cli.review_summary). */
export interface ReviewSummary {
  review: string;
  label: string;
  mode: string;
  state: string;
  finish: string | null;
  cap: number;
  rounds: number;
  pending: { round: number; attempt: number; state: ReviewRoundState; reviewer?: string; model?: string }[];
  last: { round: number; verdict: ReviewVerdict; head: string; findings: number; reviewer?: string; model: string } | null;
  ready: string | null;
  ready_tries: number;
  ready_error: string | null;
  updated_at: string | null;
}

/** #1295: one window of a tool's plan limit, as the page server reads it from the watch. */
export interface LimitWindow {
  readonly name: "seven_day" | "five_hour";
  readonly label: string;
  /** Percent used, or null once the window has reset. */
  readonly used: number | null;
  readonly reset: boolean;
  readonly hot: boolean;
  readonly resets_at: string;
  /** When the reading was taken; the page counts its age on its own clock. */
  readonly seen_at: string;
}

export interface LimitRow {
  readonly tool: string;
  readonly label: string;
  readonly windows: readonly LimitWindow[];
  /** The weekly window's hourly points, oldest first. */
  readonly history: readonly { readonly hour: string; readonly used: number }[];
}

export interface LimitsView {
  readonly rows: readonly LimitRow[];
  readonly hot_at: number;
}
