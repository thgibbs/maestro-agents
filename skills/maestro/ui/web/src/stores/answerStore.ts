import { ApiError, type ApiClient } from "../lib/apiClient.ts";
import type { OpenItem, StateResponse } from "../types/api.ts";

type Payload = { item: string; revision: string; choice: string; words: string; response: string; batch: string };
type Draft = Payload & {
  label: string;
  status: "picked" | "sending" | "saved" | "failed" | "changed";
  error?: string;
};
type BatchResultItem = {
  item: string;
  response: string;
  status: "saved" | "changed" | "refused";
  receipt?: { response: string; label?: string };
  code?: string;
  error?: string;
};
type AnswerReply = {
  receipt?: { response: string; label?: string };
  results?: BatchResultItem[];
};
// Keep the last submitted snapshot separate from edits. A retry can bring
// its original batch back into view even after another submission.
type Board = { drafts: Record<string, Draft>; results: Record<string, Draft>; batches: string[]; busy: boolean; retrying: boolean };
const empty: Board = { drafts: {}, results: {}, batches: [], busy: false, retrying: false };

const ATTEMPT_TIMEOUT_MS = 30000;
const RETRY_DELAYS_MS = [1000, 2000, 4000];
const MAX_RETRY_WINDOW_MS = 45000;

export function summary(board: Board) {
  if (board.busy) return board.retrying ? "Retrying…" : "Saving…";
  const statuses = Object.values(board.results).filter(result => board.batches.includes(result.batch));
  if (!statuses.length) return "";
  const count = (status: Draft["status"]) => statuses.filter(value => value.status === status).length;
  return [count("saved") + " sent", count("changed") && count("changed") + " changed",
    count("failed") && count("failed") + " failed"].filter(Boolean).join(" · ");
}

function identical(a: Draft, b: Draft) {
  return a.item === b.item && a.revision === b.revision && a.choice === b.choice && a.words === b.words;
}

function randomId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");
}

/** Offered last on every question (#1548), never stored in its choices. BOARD_NONE in maestro_cli.py accepts it. */
export const NONE_OF_THESE = "none of these";
const NONE_LABEL = "None of these";

const saysNone = (label: string | undefined) => label?.trim().replace(/\s+/g, " ").toLowerCase() === NONE_OF_THESE;

/** Trakker's pick, or null on an older item that recommended its own None of these. */
export function recommended(advice: NonNullable<OpenItem["advice"]>) {
  const label = advice.choices[advice.recommended];
  return saysNone(label) ? null : label;
}

export function options(advice: NonNullable<OpenItem["advice"]>): Array<[string, string]> {
  const written = Object.entries(advice.choices).filter(([, label]) => !saysNone(label));
  return [...written, [NONE_OF_THESE, NONE_LABEL]];
}

export function blocked(item: OpenItem) {
  return !item.advice || !item.revision;
}

export function stale(item: OpenItem, draft: Draft) {
  return item.revision !== draft.revision || draft.status === "changed";
}

const REASON_LIMIT = 1000;

export function reasonProblem(item: OpenItem, choice: string, words: string) {
  if ([...words].length > REASON_LIMIT) return "Use 1,000 characters or fewer.";
  if (words.includes("\t")) return "Replace tabs with spaces.";
  if (/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Cs}\p{Co}\p{Cn}]/u.test(words.replaceAll("\n", ""))) {
    return "Remove unsupported control characters from the Reason.";
  }
  const relayed = !item.advice?.review || choice === "fix" || choice === "fix_recommended";
  // Match agy's whitespace-delimited slash command guard. The relay rechecks the actual target.
  if (relayed && item.reason_agent === "gemini" && /(?:^|\s)\/[a-zA-Z][\p{L}\p{N}_:-]*(?=\s|$)/u.test(words)) {
    return "Describe the slash command without using a bare command. agy could run it.";
  }
  return null;
}

export function selected(rows: OpenItem[] | null | undefined, board: Board) {
  const picks: Draft[] = [];
  for (const item of rows ?? []) {
    const draft = board.drafts[item.id];
    if (!draft || (draft.status !== "picked" && draft.status !== "failed") || blocked(item) || stale(item, draft)) continue;
    if (reasonProblem(item, draft.choice, draft.words)) return [];
    picks.push(draft);
  }
  return picks;
}

// The stream can confirm a response during either the POST or the History scan.
async function bounded<T>(ms: number, confirmed: AbortSignal | undefined, run: (signal: AbortSignal) => Promise<T>) {
  const controller = new AbortController();
  const stop = () => controller.abort();
  confirmed?.addEventListener("abort", stop);
  const timer = setTimeout(stop, ms);
  try {
    return await run(controller.signal);
  } finally {
    clearTimeout(timer);
    confirmed?.removeEventListener("abort", stop);
  }
}

function sleep(ms: number, signal?: AbortSignal) {
  if (signal?.aborted) return Promise.resolve();
  return new Promise<void>(resolve => {
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function isRetryableError(error: unknown) {
  if (error instanceof ApiError) {
    const code = (error.body as { code?: string } | null)?.code;
    if (code === "owner_key_unavailable") return false;
    if (code === "busy") return true;
    return error.status === 502 || error.status === 503 || error.status === 504;
  }
  return true;
}

// A missing HTTP reply can mean the queue committed. Even after settlement,
// History retains the response ID. A retry must reuse the entire original payload.
async function recordedBatch(api: ApiClient, payloads: Payload[], confirmed?: AbortSignal) {
  type Page = { items: { id: string; answers: { response: string }[] }[]; more: boolean };
  const remaining = new Map(payloads.map(p => [p.item, p.response]));
  const found = new Set<string>();
  let complete = false;
  try {
    await bounded(15000, confirmed, async signal => {
      for (let start = 0; remaining.size > 0; start += 20) {
        const page = await api.request<Page>("/api/open-items/history?id=" + start, { signal });
        for (const row of page.items) {
          const wanted = remaining.get(row.id);
          if (wanted !== undefined) {
            if (row.answers.some(answer => answer.response === wanted)) found.add(wanted);
            remaining.delete(row.id);
          }
        }
        if (!page.more) break;
      }
      complete = true;
    });
  } catch {
    // Preserve receipts already confirmed on earlier pages; complete stays false.
  }
  return { found, complete };
}

function toPayload(draft: Draft): Payload {
  const { item, revision, choice, words, response, batch } = draft;
  return { item, revision, choice, words, response, batch };
}

export function createAnswerStore() {
  const listeners = new Set<() => void>();
  const inFlight = new Map<Draft, AbortController>();
  const boards = new Map<string, Board>();
  function read(scope: string) { return boards.get(scope) ?? empty; }
  function update(scope: string, patch: Partial<Board>) {
    boards.set(scope, { ...read(scope), ...patch });
    listeners.forEach(notify => notify());
  }
  function put(scope: string, draft: Draft) {
    update(scope, { drafts: { ...read(scope).drafts, [draft.item]: draft } });
  }
  function discard(scope: string, id: string) {
    const drafts = { ...read(scope).drafts };
    if (drafts[id]?.status === "sending") return;
    delete drafts[id];
    update(scope, { drafts });
  }
  function settleMany(scope: string, pairs: Array<[Draft, Draft]>) {
    if (!pairs.length) return;
    const current = read(scope);
    let changed = false;
    const drafts = { ...current.drafts };
    const results = { ...current.results };
    for (const [sent, nextResult] of pairs) {
      if (current.drafts[sent.item] !== sent) continue;
      drafts[sent.item] = nextResult;
      results[sent.item] = nextResult;
      changed = true;
    }
    if (changed) update(scope, { drafts, results });
  }
  function releaseFlight(sent: Draft) {
    const controller = inFlight.get(sent);
    if (!controller) return;
    inFlight.delete(sent);
    for (const other of inFlight.values()) {
      if (other === controller) return;
    }
    controller.abort();
  }
  function confirm(scope: string, sent: Draft) {
    const { drafts, results } = read(scope);
    const draft = drafts[sent.item];
    if (results[sent.item] !== sent) return;
    const saved: Draft = { ...sent, words: "", status: "saved" };
    delete saved.error;
    const next = { ...drafts };
    if (draft?.revision === sent.revision) {
      next[sent.item] = identical(draft, sent) ? saved : {
        ...draft, status: "changed", error: "Earlier answer saved. Edits were not sent.",
      };
    }
    update(scope, {
      drafts: next,
      results: { ...results, [sent.item]: saved },
    });
    releaseFlight(sent);
  }
  return {
    discard,
    reconcile(scope: string, receipts: StateResponse["item_receipts"]) {
      if (!receipts) return;
      for (const sent of Object.values(read(scope).results)) {
        if ((sent.status === "failed" || sent.status === "sending") && receipts[sent.item]?.response === sent.response) {
          confirm(scope, sent);
        }
      }
    },
    async checkHistory(scope: string, draft: Draft, api: ApiClient) {
      const sent = read(scope).results[draft.item];
      if (sent?.status !== "failed") return;
      const { found, complete } = await recordedBatch(api, [sent]);
      if (found.has(sent.response)) return confirm(scope, sent);
      const error = complete ? "No matching receipt in History." : "History unavailable. Check again later.";
      if (read(scope).drafts[draft.item] === draft) put(scope, { ...draft, error });
    },
    subscribe(notify: () => void) {
      listeners.add(notify);
      return () => listeners.delete(notify);
    },
    read,
    edit(scope: string, item: OpenItem, choice: string, words: string) {
      if (read(scope).drafts[item.id]?.status === "sending") return;
      if (!choice) {
        discard(scope, item.id);
      } else if (!blocked(item)) {
        put(scope, {
          item: item.id, revision: item.revision!, choice, words,
          label: choice === NONE_OF_THESE ? NONE_LABEL : item.advice!.choices[choice]!,
          response: "", batch: "", status: "picked",
        });
      }
    },
    async submit(scope: string, rows: StateResponse["open_items"], api: ApiClient) {
      const board = read(scope);
      const picks = selected(rows, board);
      if (board.busy || !picks.length) return;
      const batch = randomId();
      const drafts = { ...board.drafts };
      const results = { ...board.results };
      const queue = picks.map(pick => {
        const last = results[pick.item];
        const retry = last?.status === "failed" && identical(last, pick) ? last : null;
        const draft: Draft = {
          ...pick, batch: retry?.batch ?? batch, response: retry?.response ?? randomId(), status: "sending",
        };
        delete draft.error;
        drafts[pick.item] = results[pick.item] = draft;
        return draft;
      });
      const batchAbort = new AbortController();
      for (const draft of queue) inFlight.set(draft, batchAbort);
      update(scope, { busy: true, retrying: false, drafts, results, batches: [...new Set(queue.map(draft => draft.batch))] });

      const startedAt = Date.now();
      let pending = [...queue];
      let attempt = 0;

      try {
        while (pending.length > 0) {
          pending = pending.filter(draft => read(scope).drafts[draft.item] === draft);
          if (!pending.length || batchAbort.signal.aborted) break;

          if (attempt > 0) {
            update(scope, { retrying: true });
            await sleep(RETRY_DELAYS_MS[attempt - 1]!, batchAbort.signal);
            pending = pending.filter(draft => read(scope).drafts[draft.item] === draft);
            if (!pending.length || batchAbort.signal.aborted) break;
          }

          const payload = { answers: pending.map(toPayload) };
          try {
            const reply = await bounded(ATTEMPT_TIMEOUT_MS, batchAbort.signal, signal =>
              api.request<AnswerReply>("/api/open-items/answer", {
                signal, method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
              })
            );
            const resolved: Array<[Draft, Draft]> = [];
            const unresolved: Draft[] = [];
            if (Array.isArray(reply.results)) {
              const byKey = new Map(reply.results.map(r => [`${r.item}:${r.response}`, r]));
              for (const draft of pending) {
                const entry = byKey.get(`${draft.item}:${draft.response}`);
                if (entry?.status === "saved" && entry.receipt?.response === draft.response) {
                  resolved.push([draft, { ...draft, words: "", status: "saved" }]);
                } else if (entry?.status === "changed" || entry?.code === "decision_changed") {
                  resolved.push([draft, { ...draft, status: "changed", error: entry.error || "Decision changed" }]);
                } else if (entry?.status === "refused") {
                  resolved.push([draft, { ...draft, status: "failed", error: entry.error || "Write refused" }]);
                } else {
                  unresolved.push(draft);
                }
              }
            } else if (pending.length === 1 && reply.receipt?.response === pending[0]!.response) {
              resolved.push([pending[0]!, { ...pending[0]!, words: "", status: "saved" }]);
            } else {
              unresolved.push(...pending);
            }
            for (const [sent] of resolved) releaseFlight(sent);
            settleMany(scope, resolved);
            if (!unresolved.length) break;
            pending = unresolved;
            throw new Error("Missing receipt");
          } catch (error) {
            pending = pending.filter(draft => read(scope).drafts[draft.item] === draft);
            if (!pending.length || batchAbort.signal.aborted) break;

            if (isRetryableError(error) && attempt < RETRY_DELAYS_MS.length && Date.now() - startedAt < MAX_RETRY_WINDOW_MS) {
              attempt++;
              continue;
            }

            const message = error instanceof ApiError ? error.message : "No receipt. Try again.";
            if (error instanceof ApiError && error.status === 409 &&
                (error.body as { code?: string } | null)?.code === "decision_changed") {
              settleMany(scope, pending.map(draft => [draft, { ...draft, status: "changed", error: message }]));
              break;
            }
            const { found, complete } = await recordedBatch(api, pending.map(toPayload), batchAbort.signal);
            pending = pending.filter(draft => read(scope).drafts[draft.item] === draft);
            if (!pending.length) break;
            const fallbackError = complete ? message : "Could not verify receipt.";
            settleMany(scope, pending.map(draft => [
              draft,
              found.has(draft.response)
                ? { ...draft, words: "", status: "saved" }
                : { ...draft, status: "failed", error: fallbackError },
            ]));
            break;
          }
        }
      } finally {
        for (const draft of queue) inFlight.delete(draft);
        update(scope, { busy: false, retrying: false });
      }
    },
  };
}
