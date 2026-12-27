import type { ControllerCredential, TrainMount } from "../types/branded.ts";
import { parseMount } from "./urls.ts";

/** Controller state read timeout: past it, nothing answered, and the next poll runs (#377). */
export const TRAIN_READ_MS = 10000;

export type TrainRoute =
  | "state"
  | "approve"
  | "lift-hold"
  | "hold"
  | "try-again"
  | "release-deploy"
  | "hold-deploys"
  | "retry-pin"
  | "deploy-now"
  | "publish-consent"
  | "override"
  | "abandon"
  | "request"
  | "live-update"
  | "write-approve"
  | "write-reject"
  | "write-show";

/** The reads: each may carry a timeout, and none changes anything. */
export type TrainReadRoute = "state" | "write-show";
export type TrainWriteRoute = Exclude<TrainRoute, TrainReadRoute>;

/** A write's number, as the owner API's write-show takes it (owner_api.read_fields' "id"). */
const WRITE_ID_MAX = 999999999;

const ALLOWED_ROUTES = new Set<string>([
  "state",
  "approve",
  "lift-hold",
  "hold",
  "try-again",
  "release-deploy",
  "hold-deploys",
  "retry-pin",
  "deploy-now",
  "publish-consent",
  "override",
  "abandon",
  "request",
  "live-update",
  "write-approve",
  "write-reject",
  "write-show",
]);

const ALLOWED_HEADERS = new Set(["accept", "content-type"]);

export interface TrainRequestHeaders {
  readonly Accept?: string | undefined;
  readonly "Content-Type"?: string | undefined;
}

export interface TrainCallOptions {
  readonly method?: "GET" | "POST" | undefined;
  readonly headers?: TrainRequestHeaders | undefined;
  readonly body?: string | undefined;
}

export interface TrainCallAnswer {
  readonly mount: TrainMount;
  readonly status: number;
  readonly body: unknown;
  /** #788: a state read this page stopped waiting for after its timeout, as opposed to one that failed. */
  readonly timedOut?: boolean;
}

export type TrainFetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export interface TrainClientConfig {
  readonly credential: ControllerCredential;
  readonly fetchImpl?: TrainFetchLike | undefined;
  readonly createAbortController?: (() => AbortController) | undefined;
  readonly setTimeoutImpl?: ((fn: () => void, ms: number) => unknown) | undefined;
  readonly clearTimeoutImpl?: ((id: unknown) => void) | undefined;
}

export interface TrainClient {
  call(
    mount: TrainMount,
    route: TrainRoute,
    opts?: TrainCallOptions,
    timeoutMs?: number,
  ): Promise<TrainCallAnswer>;
  readState(mount: TrainMount, timeoutMs?: number): Promise<TrainCallAnswer>;
  /** One production write in full (#1107): GET write-show?id=N; with file, that file of its series (#1104). */
  readWrite(mount: TrainMount, id: number, timeoutMs?: number, file?: number): Promise<TrainCallAnswer>;
  post(mount: TrainMount, route: TrainWriteRoute, body: Record<string, unknown>): Promise<TrainCallAnswer>;
}

/**
 * Build and validate a same-origin controller URL (`/train/<slug>/api/<route>`).
 * Rejects invalid mounts, unknown routes, query/fragment injection, or cross-origin paths.
 */
export function trainUrl(mount: TrainMount, route: TrainRoute): string {
  const validMount = parseMount(mount);
  if (!validMount) {
    throw new TypeError(`trainClient rejected invalid mount: ${String(mount)}`);
  }
  if (typeof route !== "string" || !ALLOWED_ROUTES.has(route)) {
    throw new TypeError(`trainClient rejected invalid route: ${String(route)}`);
  }
  return `${validMount}/api/${route}`;
}

function sanitizeTrainHeaders(extra?: TrainRequestHeaders): Record<string, string> | undefined {
  if (!extra) return undefined;
  const out: Record<string, string> = {};
  let count = 0;
  for (const [key, value] of Object.entries(extra)) {
    if (value === undefined) continue;
    if (!ALLOWED_HEADERS.has(key.toLowerCase())) {
      throw new TypeError(`trainClient refuses non-allowlisted header: ${key}`);
    }
    out[key] = value;
    count += 1;
  }
  return count > 0 ? out : undefined;
}

/**
 * Release controller client (same-origin cookie only; never sends `X-Maestro-Token`).
 * `timeoutMs` applies to reads only: writes must never carry a timeout or `AbortSignal` so outcomes aren't left unknown.
 */
export function createTrainClient(config: TrainClientConfig): TrainClient {
  if (config.credential !== "same-origin") {
    throw new TypeError(`trainClient requires ControllerCredential ("same-origin")`);
  }
  const credential = config.credential;
  const runFetch: TrainFetchLike = config.fetchImpl ?? ((input, init) => fetch(input, init));
  const makeAbort = config.createAbortController ?? (() => new AbortController());
  const schedule = config.setTimeoutImpl ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
  const cancelTimer =
    config.clearTimeoutImpl ?? ((id: unknown) => clearTimeout(id as ReturnType<typeof setTimeout>));

  /** `query` is only ever readWrite's own `?id=N[&file=K]`, built from checked numbers: `call` takes none. */
  async function send(
    mount: TrainMount,
    route: TrainRoute,
    opts?: TrainCallOptions,
    timeoutMs?: number,
    query?: string,
  ): Promise<TrainCallAnswer> {
    const url = trainUrl(mount, route) + (query ?? "");
    const headers = sanitizeTrainHeaders(opts?.headers);
    const validTimeoutMs = typeof timeoutMs === "number" && timeoutMs > 0 ? timeoutMs : null;
    if (validTimeoutMs !== null && route !== "state" && route !== "write-show") {
      throw new RangeError(`trainClient refuses a timeout on write route "${route}" (#377)`);
    }
    const abort = validTimeoutMs !== null ? makeAbort() : null;
    const timer = abort && validTimeoutMs !== null ? schedule(() => abort.abort(), validTimeoutMs) : null;

    const init: RequestInit = {
      cache: "no-store",
      credentials: credential,
    };
    if (opts?.method !== undefined) init.method = opts.method;
    if (headers !== undefined) init.headers = headers;
    if (opts?.body !== undefined) init.body = opts.body;
    if (abort) init.signal = abort.signal;

    try {
      let res: Response;
      try {
        res = await runFetch(url, init);
      } catch {
        return abort && abort.signal.aborted ? { mount, status: 0, body: null, timedOut: true } : { mount, status: 0, body: null };
      }
      let body: unknown = null;
      try {
        body = await res.json();
      } catch {
        body = null;
      }
      if (abort && abort.signal.aborted) {
        return { mount, status: 0, body: null, timedOut: true };
      }
      return { mount, status: res.status, body };
    } finally {
      if (timer !== null) cancelTimer(timer);
    }
  }

  function call(
    mount: TrainMount,
    route: TrainRoute,
    opts?: TrainCallOptions,
    timeoutMs?: number,
  ): Promise<TrainCallAnswer> {
    return send(mount, route, opts, timeoutMs);
  }

  return {
    call,
    readState(mount: TrainMount, timeoutMs: number = TRAIN_READ_MS): Promise<TrainCallAnswer> {
      return call(mount, "state", { headers: { Accept: "application/json" } }, timeoutMs);
    },
    readWrite(
      mount: TrainMount,
      id: number,
      timeoutMs: number = TRAIN_READ_MS,
      file?: number,
    ): Promise<TrainCallAnswer> {
      if (!Number.isSafeInteger(id) || id < 1 || id > WRITE_ID_MAX) {
        return Promise.reject(new TypeError(`trainClient rejected invalid write id: ${String(id)}`));
      }
      if (file !== undefined && (!Number.isSafeInteger(file) || file < 1 || file > WRITE_ID_MAX)) {
        return Promise.reject(new TypeError(`trainClient rejected invalid series file: ${String(file)}`));
      }
      const query = `?id=${id}` + (file !== undefined ? `&file=${file}` : "");
      return send(mount, "write-show", { headers: { Accept: "application/json" } }, timeoutMs, query);
    },
    post(mount: TrainMount, route: TrainWriteRoute, body: Record<string, unknown>): Promise<TrainCallAnswer> {
      return call(mount, route, {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify(body),
      });
    },
  };
}
