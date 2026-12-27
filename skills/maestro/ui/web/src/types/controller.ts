/** Ledger state of a PR item (`docs/owner-api.md`). */
export type LedgerItemState =
  | "building"
  | "pr-open"
  | "ready"
  | "blocked"
  | "merged"
  | "deployed"
  | "dropped";

/** Release train state of a PR item (`docs/owner-api.md`, `data.TRAIN_STATES`). */
export type TrainItemState =
  | "approved"
  | "merging"
  | "merged"
  | "deploying"
  | "deployed"
  | "failed"
  | "held"
  | "none";

export type TrainWaveState =
  | "merging"
  | "merged"
  | "unclean"
  | "pinned"
  | "held"
  | "deploying"
  | "failed";

export type ProductionWriteState =
  | "proposed"
  | "approved"
  | "launching"
  | "running"
  | "succeeded"
  | "failed"
  | "unknown"
  | "rejected"
  | "expired"
  | "withdrawn"
  | "superseded";

export interface ControllerShipWhenReadyWire {
  at: string;
  fired: boolean;
}

export interface ControllerCautionWire {
  reason: string;
  at?: string;
}

/** #505: Trakker's hold on an approved PR's merge. */
export interface ControllerMergeHoldWire {
  id: number;
  reason: string;
  at: string;
}

export interface ControllerItemWire {
  item: string;
  head: string | null;
  mark: string | null;
  can_approve: boolean;
  reason: string | null;
  title: string | null;
  url: string | null;
  body: string | null;
  state: LedgerItemState | string | null;
  train_state: TrainItemState | string | null;
  hold_reason: string | null;
  approval_carried_from: string | null;
  ship_when_ready: ControllerShipWhenReadyWire | null;
  caution: ControllerCautionWire | null;
  hold?: ControllerMergeHoldWire | null;
  /** #981: the PR's failed pre-merge check, while its head is the one that failed. */
  check_failed?: ControllerCheckFailedWire | null;
}

export interface ControllerCheckFailedWire {
  head: string;
  tests: string[];
  log: string | null;
  why: string | null;
}

export interface ControllerCheckingWire {
  item: string;
  items?: string[];
  since: string | null;
}

export interface ControllerLeftOutWire {
  item: string;
  reason: string | null;
}

export interface ControllerHoldWire {
  repo: string;
  reason: string;
  until: string | null;
  window: string | null;
  waiting_on?: string[];
}

export interface ControllerPublishConsentWire {
  wave: number;
  repo: string;
  sha: string;
}

export interface ControllerTrainWire {
  wave: number;
  pin: string | null;
  token: string;
  state: TrainWaveState | string;
  items: string[];
  blocked: ControllerLeftOutWire[];
  skipped: ControllerLeftOutWire[];
  requested: boolean;
  failed_repo: string | null;
  failure_reason: string | null;
  failure_url: string | null;
  failure_event: string | null;
  holds: ControllerHoldWire[];
  can_retry_pin?: boolean;
  can_deploy_now: boolean;
  deploy_now_reason: string | null;
  can_override: boolean;
  override_reason: string | null;
  publish_consent?: ControllerPublishConsentWire | null;
  can_abandon: boolean;
  abandon_reason: string | null;
  /** #981: the PR whose pre-merge check runs now. */
  checking?: ControllerCheckingWire | null;
}

export interface ControllerLastAbandonWire {
  wave: number;
  by: "owner" | "maestro" | "captain" | string;
  reason: string | null;
  ts: string | null;
}

export interface ParsedLastAbandon {
  wave: number;
  who: string;
  reason: string | null;
  ts: string | null;
}

export interface ControllerRequestWire {
  can_request: boolean;
  reason: string | null;
  repos: string[];
}

export interface ControllerStrandedRiderWire {
  item: string;
  author: string | null;
  title: string | null;
}

export interface ControllerStrandedRepoWire {
  repo: string;
  prod_sha: string | null;
  main_sha: string;
  ahead_by: number | null;
  items: string[];
  riders: ControllerStrandedRiderWire[];
  unattributed: number;
}

export interface ControllerStrandedWire {
  can_deploy: boolean;
  reason: string | null;
  repos: ControllerStrandedRepoWire[];
  items: string[];
  waiting: string[];
  problems: string[];
}

export interface ControllerLiveCommitWire {
  commit: string;
  pr: number | null;
  subject: string | null;
}

export interface ControllerLiveHoldOverrideWire {
  wave: number;
  pin: string;
  sha: string;
  window: string;
  reason: string;
  wait_until: string | null;
  behind?: number | null;
  newer_behind?: number | null;
}

export interface ControllerLiveUpdateWire {
  repo: string;
  head: string;
  target: string;
  behind: number;
  ahead: number;
  commits: ControllerLiveCommitWire[];
  can_update: boolean;
  reason: string | null;
  hold_override?: ControllerLiveHoldOverrideWire | null;
}

export interface ControllerHaltedWire {
  reason: string;
  record: string;
  since: string;
}

export interface ProductionWriteFileWire {
  name: string;
  sha256: string;
  text: string;
}

export interface ProductionWriteWire {
  id: number;
  state: ProductionWriteState | string;
  command: string;
  cwd: string | null;
  files: ProductionWriteFileWire[];
  bound: ProductionWriteFileWire[];
  why: string | null;
  ref: string | null;
  proposer: string | null;
  proposer_session: string | null;
  hash: string | null;
  replaces: number | null;
  proposed_at: string | null;
  approved_at: string | null;
  started_at: string | null;
  ended_at: string | null;
  expires_at: string | null;
  start_at?: string | null;
  end_at?: string | null;
  waiting?: boolean;
  age_s: number | null;
  exit_code: number | null;
  reason: string | null;
  output: string | null;
  pid: number | null;
  can_approve: boolean;
  approve_reason: string | null;
  can_reject: boolean;
  reject_reason: string | null;
}

/** Response from `GET <mount>/api/state` (`docs/owner-api.md`). */
export interface ControllerStateWire {
  ok?: boolean;
  version: number;
  ts: string;
  facts_age_s: number | null;
  items: ControllerItemWire[];
  train: ControllerTrainWire | null;
  last_abandon?: ControllerLastAbandonWire | null;
  stranded?: ControllerStrandedWire | null;
  live_update?: ControllerLiveUpdateWire | null;
  request: ControllerRequestWire | null;
  writes?: ProductionWriteWire[];
  problems?: string[];
  halted?: ControllerHaltedWire | null;
  error?: string;
}

/** Response from controller `POST <mount>/api/*` writes (`docs/owner-api.md`). */
export type ControllerWriteResponse =
  | { ok: true; already: boolean; message: string }
  | { ok: false; error: string; stale?: boolean };
