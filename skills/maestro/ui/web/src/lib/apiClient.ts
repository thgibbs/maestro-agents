import type { MaestroApiToken, MediaUrl, PageBase } from "../types/branded.ts";
import { ATT_PREFIX, parseBase } from "./urls.ts";

export interface ApiRequestHeaders {
  readonly "Content-Type"?: string | undefined;
  readonly Accept?: string | undefined;
  readonly Range?: string | undefined;
  readonly "X-Maestro-Filename"?: string | undefined;
}

export interface ApiRequestOptions {
  readonly signal?: AbortSignal;
  readonly method?: "GET" | "POST" | undefined;
  readonly headers?: ApiRequestHeaders | undefined;
  readonly body?: BodyInit | null | undefined;
}

export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export interface ApiClientConfig {
  readonly base: PageBase;
  readonly getToken: () => MaestroApiToken | null;
  readonly fetchImpl?: FetchLike | undefined;
}

export class ApiError extends Error {
  readonly status: number;
  readonly body: unknown;

  constructor(status: number, body: unknown, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }
}

export interface ApiClient {
  request<T = unknown>(path: string, opts?: ApiRequestOptions): Promise<T>;
  fetchMediaText(url: MediaUrl, rangeBytes: number): Promise<string>;
}

const ALLOWED_API_HEADERS = new Set(["content-type", "accept", "range", "x-maestro-filename"]);

const TRAVERSAL_RE = /(?:^|\/)\.\.?(?:\/|$)|%2e|%2f|%5c|\\/i;

function assertPageBase(base: PageBase): PageBase {
  if (base === "" || parseBase(base) === base) return base;
  throw new TypeError(`apiClient requires a valid PageBase, got: ${String(base)}`);
}

/**
 * Guard that `path` targets only Maestro's own same-origin `/api/*` routes (never `/train/*`,
 * never a cross-origin URL, and never a path traversal out of `/api/`).
 */
export function assertApiPath(path: string): void {
  if (typeof path !== "string" || !path.startsWith("/api/")) {
    throw new TypeError(`apiClient only allows /api/* paths, got: ${String(path)}`);
  }
  const pathname = path.split(/[?#]/, 1)[0] ?? "";
  if (pathname.startsWith("//") || pathname.includes("://") || TRAVERSAL_RE.test(pathname)) {
    throw new TypeError(`apiClient rejected unsafe path: ${path}`);
  }
}

/**
 * Guard that a media URL targets only Maestro's own same-origin `<base>/api/attachment/...` route.
 */
export function assertMediaUrl(url: MediaUrl, base: PageBase): void {
  const prefix = base + ATT_PREFIX;
  if (typeof url !== "string" || !url.startsWith(prefix)) {
    throw new TypeError(`apiClient media fetch requires a ${prefix}* URL, got: ${String(url)}`);
  }
  const pathname = url.split(/[?#]/, 1)[0] ?? "";
  if (pathname.startsWith("//") || pathname.includes("://") || TRAVERSAL_RE.test(pathname)) {
    throw new TypeError(`apiClient rejected unsafe media URL: ${url}`);
  }
}

function buildApiHeaders(
  token: MaestroApiToken | null,
  extra?: ApiRequestHeaders,
): Record<string, string> {
  const headers: Record<string, string> = {};
  if (token) {
    headers["X-Maestro-Token"] = token;
  }
  if (extra) {
    for (const [key, value] of Object.entries(extra)) {
      if (value === undefined) continue;
      if (!ALLOWED_API_HEADERS.has(key.toLowerCase())) {
        throw new TypeError(`apiClient refuses non-allowlisted header: ${key}`);
      }
      headers[key] = value;
    }
  }
  return headers;
}

function errorMessageFrom(status: number, body: unknown): string {
  if (body && typeof body === "object" && "error" in body) {
    const err = (body as { error?: unknown }).error;
    if (err) return String(err);
  }
  return "HTTP " + status;
}

/**
 * Maestro page API client.
 *
 * Accepts only `PageBase` and `MaestroApiToken | null` (never `ControllerCredential` or
 * `TrainMount`). Sends `X-Maestro-Token` solely to same-origin `<base>/api/*` routes.
 */
export function createApiClient(config: ApiClientConfig): ApiClient {
  const base = assertPageBase(config.base);
  const runFetch: FetchLike = config.fetchImpl ?? ((input, init) => fetch(input, init));

  return {
    async request<T = unknown>(path: string, opts?: ApiRequestOptions): Promise<T> {
      assertApiPath(path);
      const headers = buildApiHeaders(config.getToken(), opts?.headers);
      const init: RequestInit = { headers, cache: "no-store" };
      if (opts?.signal) init.signal = opts.signal;
      if (opts?.method !== undefined) init.method = opts.method;
      if (opts?.body !== undefined) init.body = opts.body;
      const res = await runFetch(base + path, init);
      let body: unknown = null;
      try {
        body = await res.json();
      } catch {
        body = null;
      }
      if (!res.ok) {
        throw new ApiError(res.status, body, errorMessageFrom(res.status, body));
      }
      return body as T;
    },

    async fetchMediaText(url: MediaUrl, rangeBytes: number): Promise<string> {
      assertMediaUrl(url, base);
      if (!Number.isInteger(rangeBytes) || rangeBytes <= 0) {
        throw new RangeError(`rangeBytes must be a positive integer, got: ${String(rangeBytes)}`);
      }
      const headers = buildApiHeaders(config.getToken(), {
        Range: `bytes=0-${rangeBytes - 1}`,
      });
      const res = await runFetch(url, { headers, cache: "no-store" });
      if (!res.ok) {
        throw new ApiError(res.status, null, "HTTP " + res.status);
      }
      return await res.text();
    },
  };
}
