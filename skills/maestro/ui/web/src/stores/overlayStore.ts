import type { ApiClient } from "../lib/apiClient.ts";
import { prUrl } from "../lib/urls.ts";
import type { GitHubUrl } from "../types/branded.ts";

export const PR_BODY_POLLS = 30;
export const PR_BODY_POLL_MS = 1000;
// A bare ref can wait for the board (30 s) before starting its GitHub read (20 s).
export const ID_POLLS = 36;
export const ID_POLL_MS = 1500;

export interface PrPopInfo {
  readonly ref: string;
  readonly title: string | null;
  /** #1048: title is only the list's fallback, so a successful read of the PR replaces it. */
  readonly titlePlaceholder?: boolean | undefined;
  readonly url: GitHubUrl | null;
  readonly body: string | null;
}

export interface PrPopState {
  readonly open: boolean;
  readonly ref: string | null;
  readonly title: string | null;
  readonly url: GitHubUrl | null;
  readonly text: string;
  /** True when `text` is the PR's own description, rendered as Markdown; false for the pop-up's own notes. */
  readonly markdown: boolean;
}

export interface IdCardLink {
  readonly label?: unknown;
  readonly href?: unknown;
}

export interface IdCardChoice {
  readonly ref?: unknown;
}

export interface IdCardData {
  readonly ref?: unknown;
  readonly kind?: unknown;
  readonly title?: unknown;
  readonly state?: unknown;
  readonly at?: unknown;
  readonly text?: unknown;
  readonly context?: unknown;
  readonly who?: unknown;
  readonly choices?: unknown;
  readonly link?: IdCardLink | null | undefined;
}

export interface IdCardView {
  readonly wait?: string | undefined;
  readonly missing?: boolean | undefined;
  readonly card?: IdCardData | undefined;
  readonly link?: IdCardLink | null | undefined;
}

export interface IdCardState {
  readonly open: boolean;
  readonly ref: string | null;
  readonly view: IdCardView | null;
}

/** #1069: the agent pane's last message popped out, by the agent's session; the page's roster supplies the text. */
export interface LastSaidPopState {
  readonly open: boolean;
  readonly sessionId: string | null;
}

export interface OverlaySnapshot {
  readonly prPop: PrPopState;
  readonly idCard: IdCardState;
  readonly lastSaid: LastSaidPopState;
}

export interface OverlayStoreConfig {
  readonly apiClient: ApiClient;
  readonly setTimeoutImpl?: ((fn: () => void, ms: number) => unknown) | undefined;
  readonly clearTimeoutImpl?: ((id: unknown) => void) | undefined;
}

export interface OverlayStore {
  getSnapshot(): OverlaySnapshot;
  subscribe(listener: () => void): () => void;
  openPrPop(info: PrPopInfo): void;
  closePrPop(): void;
  openIdCard(ref: string): void;
  closeIdCard(): void;
  openLastSaid(sessionId: string): void;
  closeLastSaid(): void;
  dispose(): void;
}

const CLOSED_PR_POP: PrPopState = Object.freeze({
  open: false,
  ref: null,
  title: null,
  url: null,
  text: "",
  markdown: false,
});

const CLOSED_LAST_SAID: LastSaidPopState = Object.freeze({ open: false, sessionId: null });

const CLOSED_ID_CARD: IdCardState = Object.freeze({
  open: false,
  ref: null,
  view: null,
});

interface PrBodyApiResponse {
  readonly state?: unknown;
  readonly title?: unknown;
  readonly url?: unknown;
  readonly body?: unknown;
  readonly error?: unknown;
}

interface IdCardApiResponse {
  readonly state?: unknown;
  readonly card?: IdCardData | null | undefined;
  readonly link?: IdCardLink | null | undefined;
  readonly error?: unknown;
}

export function createOverlayStore(config: OverlayStoreConfig): OverlayStore {
  const apiClient = config.apiClient;
  const schedule = config.setTimeoutImpl ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
  const cancelTimer =
    config.clearTimeoutImpl ?? ((id: unknown) => clearTimeout(id as ReturnType<typeof setTimeout>));

  let prPop: PrPopState = CLOSED_PR_POP;
  let prOpens = 0;
  let prTimer: unknown = null;
  let prWake: (() => void) | null = null;

  let idCard: IdCardState = CLOSED_ID_CARD;
  let idOpens = 0;
  let idTimer: unknown = null;
  let idWake: (() => void) | null = null;

  let lastSaid: LastSaidPopState = CLOSED_LAST_SAID;

  const listeners = new Set<() => void>();

  function buildSnapshot(): OverlaySnapshot {
    return Object.freeze({ prPop, idCard, lastSaid });
  }

  let snapshot: OverlaySnapshot = buildSnapshot();

  function emit(): void {
    snapshot = buildSnapshot();
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function clearPrSleep(): void {
    if (prTimer !== null) {
      cancelTimer(prTimer);
      prTimer = null;
    }
    if (prWake) {
      const wake = prWake;
      prWake = null;
      wake();
    }
  }

  function clearIdSleep(): void {
    if (idTimer !== null) {
      cancelTimer(idTimer);
      idTimer = null;
    }
    if (idWake) {
      const wake = idWake;
      idWake = null;
      wake();
    }
  }

  function sleepPr(ms: number): Promise<void> {
    clearPrSleep();
    return new Promise<void>((resolve) => {
      prWake = resolve;
      prTimer = schedule(() => {
        prTimer = null;
        prWake = null;
        resolve();
      }, ms);
    });
  }

  function sleepId(ms: number): Promise<void> {
    clearIdSleep();
    return new Promise<void>((resolve) => {
      idWake = resolve;
      idTimer = schedule(() => {
        idTimer = null;
        idWake = null;
        resolve();
      }, ms);
    });
  }

  async function loadPrBody(info: PrPopInfo, openGen: number): Promise<void> {
    const here = () => prPop.open && prPop.ref === info.ref && prOpens === openGen;
    for (let n = 0; n < PR_BODY_POLLS; n++) {
      let answer: PrBodyApiResponse | null;
      try {
        answer = await apiClient.request<PrBodyApiResponse>("/api/pr-body?ref=" + encodeURIComponent(info.ref));
      } catch (e: unknown) {
        const message = e instanceof Error ? e.message : String(e ?? "");
        answer = { state: "failed", error: message };
      }
      if (!here()) return;
      if (answer && answer.state === "ok") {
        const fetched = typeof answer.title === "string" && answer.title ? answer.title : null;
        const nextTitle = info.titlePlaceholder ? fetched || info.title : info.title || fetched;
        const nextUrl = info.url || prUrl(answer.url);
        const body = typeof answer.body === "string" && answer.body ? answer.body : null;
        const nextText = body ?? "This PR has no description.";
        prPop = Object.freeze({ open: true, ref: info.ref, title: nextTitle, url: nextUrl, text: nextText, markdown: !!body });
        emit();
        return;
      }
      if (!answer || answer.state !== "loading") {
        const err = String((answer && answer.error) || "no answer").replace(/\.+$/, "");
        prPop = Object.freeze({
          open: true,
          ref: info.ref,
          title: info.title,
          url: info.url,
          text: "Couldn't read the description from GitHub: " + err + ".",
          markdown: false,
        });
        emit();
        return;
      }
      await sleepPr(PR_BODY_POLL_MS);
      if (!here()) return;
    }
    if (!here()) return;
    prPop = Object.freeze({
      open: true,
      ref: info.ref,
      title: info.title,
      url: info.url,
      text: "GitHub didn't answer in time.",
      markdown: false,
    });
    emit();
  }

  async function loadIdCard(ref: string, openGen: number): Promise<void> {
    const here = () => idCard.open && idCard.ref === ref && idOpens === openGen;
    for (let n = 0; n < ID_POLLS; n++) {
      let answer: IdCardApiResponse | null;
      try {
        answer = await apiClient.request<IdCardApiResponse>("/api/id?ref=" + encodeURIComponent(ref));
      } catch (e: unknown) {
        const message = e instanceof Error ? e.message : String(e ?? "");
        answer = { state: "failed", error: message };
      }
      if (!here()) return;
      const problem =
        typeof answer?.error === "string" && answer.error
          ? "Couldn't look it up: " + answer.error.replace(/\.+$/, "") + "."
          : undefined;
      if (answer && answer.state === "ok" && answer.card) {
        const resolvedRef = typeof answer.card.ref === "string" ? answer.card.ref : ref;
        idCard = Object.freeze({ open: true, ref: resolvedRef, view: Object.freeze({ card: answer.card, wait: problem }) });
        emit();
        return;
      }
      if (answer && answer.state === "not_found") {
        idCard = Object.freeze({
          open: true,
          ref,
          view: Object.freeze({ missing: true, link: answer.link ?? null }),
        });
        emit();
        return;
      }
      if (!answer || answer.state !== "loading") {
        idCard = Object.freeze({
          open: true,
          ref,
          view: Object.freeze({ wait: problem ?? "Couldn't look it up: no answer.", link: answer?.link ?? null }),
        });
        emit();
        return;
      }
      await sleepId(ID_POLL_MS);
      if (!here()) return;
    }
    if (!here()) return;
    idCard = Object.freeze({
      open: true,
      ref,
      view: Object.freeze({ wait: "Maestro didn't answer in time." }),
    });
    emit();
  }

  function openPrPop(info: PrPopInfo): void {
    clearPrSleep();
    prOpens += 1;
    const openGen = prOpens;
    const text = info.body || "Reading the description from GitHub…";
    prPop = Object.freeze({
      open: true,
      ref: info.ref,
      title: info.title,
      url: info.url,
      text,
      markdown: !!info.body,
    });
    emit();
    if (!info.body) {
      void loadPrBody(info, openGen);
    }
  }

  function closePrPop(): void {
    clearPrSleep();
    prOpens += 1;
    if (!prPop.open) return;
    prPop = CLOSED_PR_POP;
    emit();
  }

  function openIdCard(ref: string): void {
    clearIdSleep();
    idOpens += 1;
    const openGen = idOpens;
    idCard = Object.freeze({
      open: true,
      ref,
      view: Object.freeze({ wait: "Looking it up…" }),
    });
    emit();
    void loadIdCard(ref, openGen);
  }

  function closeIdCard(): void {
    clearIdSleep();
    idOpens += 1;
    if (!idCard.open) return;
    idCard = CLOSED_ID_CARD;
    emit();
  }

  function openLastSaid(sessionId: string): void {
    lastSaid = Object.freeze({ open: true, sessionId });
    emit();
  }

  function closeLastSaid(): void {
    if (!lastSaid.open) return;
    lastSaid = CLOSED_LAST_SAID;
    emit();
  }

  function dispose(): void {
    clearPrSleep();
    clearIdSleep();
    prOpens += 1;
    idOpens += 1;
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
    openPrPop,
    closePrPop,
    openIdCard,
    closeIdCard,
    openLastSaid,
    closeLastSaid,
    dispose,
  };
}
