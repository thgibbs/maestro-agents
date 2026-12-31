import type { ControllerCredential, MaestroApiToken, PageBase } from "../types/branded.ts";
import { parseBase } from "../lib/urls.ts";

export const TOKEN_KEY = "maestro-ui-token";
export const TOKEN_HASH_RE = /(?:^#|&)t=([A-Za-z0-9_\-]+)/;
export const TOKEN_VALUE_RE = /^[A-Za-z0-9_\-]+$/;

/**
 * The release controller authenticates through the page's same-origin tailnet identity
 * (`credentials: "same-origin"`), never with `MaestroApiToken`.
 */
export const CONTROLLER_CREDENTIAL: ControllerCredential = "same-origin" as ControllerCredential;

export interface AuthLocationLike {
  readonly hash?: string | null | undefined;
  readonly pathname: string;
  readonly protocol?: string | undefined;
  replace?: ((url: string) => void) | undefined;
}

export interface AuthHistoryLike {
  replaceState(data: unknown, unused: string, url?: string | URL | null): void;
}

export interface AuthStorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface AuthPageElementLike {
  getAttribute?: ((name: string) => string | null) | undefined;
}

export interface AuthStoreOptions {
  readonly location?: AuthLocationLike | undefined;
  readonly history?: AuthHistoryLike | null | undefined;
  readonly storage?: AuthStorageLike | null | undefined;
  readonly pageElement?: AuthPageElementLike | null | undefined;
  readonly dataBase?: string | null | undefined;
}

export interface AuthSnapshot {
  readonly apiToken: MaestroApiToken | null;
  readonly controllerCredential: ControllerCredential;
  readonly base: PageBase;
  readonly protocol: string;
  readonly redirected: boolean;
}

export interface AuthStore {
  getSnapshot(): AuthSnapshot;
  subscribe(listener: () => void): () => void;
  getApiToken(): MaestroApiToken | null;
  getControllerCredential(): ControllerCredential;
  getBase(): PageBase;
}

/** Validate a Maestro page API token string into the branded `MaestroApiToken` type. */
export function parseMaestroToken(value: unknown): MaestroApiToken | null {
  return typeof value === "string" && TOKEN_VALUE_RE.test(value) ? (value as MaestroApiToken) : null;
}

function defaultStorage(): AuthStorageLike | null {
  try {
    return typeof sessionStorage !== "undefined" ? sessionStorage : null;
  } catch {
    return null;
  }
}

function defaultLocation(): AuthLocationLike {
  return typeof location !== "undefined" ? location : { hash: "", pathname: "/", protocol: "http:" };
}

function defaultHistory(): AuthHistoryLike | null {
  return typeof history !== "undefined" ? history : null;
}

function defaultPageElement(): AuthPageElementLike | null {
  return typeof document !== "undefined" && typeof document.getElementById === "function"
    ? document.getElementById("page")
    : null;
}

/** Keep `apiToken` and `controllerCredential` as separate branded types so transports never mix credentials. */
export function createAuthStore(options: AuthStoreOptions = {}): AuthStore {
  const loc = options.location ?? defaultLocation();
  const hist = options.history !== undefined ? options.history : defaultHistory();
  const storage = options.storage !== undefined ? options.storage : defaultStorage();

  const pageEl = options.pageElement !== undefined ? options.pageElement : defaultPageElement();
  const rawBase =
    options.dataBase !== undefined
      ? options.dataBase
      : pageEl && typeof pageEl.getAttribute === "function"
        ? pageEl.getAttribute("data-base")
        : null;
  const base = parseBase(rawBase);
  // Projects' pages on one port (#1658) share this storage, and each page has a token of its own.
  const tokenKey = TOKEN_KEY + base;

  let apiToken: MaestroApiToken | null = null;
  const match = TOKEN_HASH_RE.exec(loc.hash || "");
  if (match && match[1]) {
    apiToken = match[1] as MaestroApiToken;
    try {
      storage?.setItem(tokenKey, apiToken);
    } catch {
      /* storage blocked: the token stays in memory */
    }
    if (hist && typeof hist.replaceState === "function") {
      // Preserve a route hash such as #stats while scrubbing the loopback token from the address bar.
      const rest = (loc.hash || "")
        .replace(/^#/, "")
        .split("&")
        .filter((part) => part && !/^t=[A-Za-z0-9_\-]+$/.test(part))
        .join("&");
      hist.replaceState(null, "", rest ? loc.pathname + "#" + rest : loc.pathname);
    }
  } else {
    try {
      apiToken = parseMaestroToken(storage?.getItem(tokenKey));
    } catch {
      apiToken = null;
    }
  }

  let redirected = false;
  // tailscale serve may strip the mount, so this page answers `/` and `/<project>` too: move to its own address.
  if (base && loc.pathname !== base + "/") {
    if (typeof loc.replace === "function") {
      loc.replace(base + "/");
    }
    redirected = true;
  }

  const snapshot: AuthSnapshot = Object.freeze({
    apiToken,
    controllerCredential: CONTROLLER_CREDENTIAL,
    base,
    protocol: loc.protocol || "",
    redirected,
  });

  const listeners = new Set<() => void>();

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
    getApiToken() {
      return snapshot.apiToken;
    },
    getControllerCredential() {
      return snapshot.controllerCredential;
    },
    getBase() {
      return snapshot.base;
    },
  };
}
