import type { ReviewSummary, StateResponse } from "../types/api.ts";

/** A Maestro-run review's id, as `maestro review show` takes it. */
export const REVIEW_ID = /^v[1-9][0-9]{0,8}$/;

/** The reviews of one PR from `/api/state`, newest first, each with a usable id: the store is one a worker may write. */
export function reviewsOf(state: StateResponse | null | undefined, ref: string): ReviewSummary[] {
  const all = state?.reviews;
  if (!all || typeof all !== "object" || Array.isArray(all)) return [];
  const mine = (all as Record<string, unknown>)[ref];
  if (!Array.isArray(mine)) return [];
  return mine.filter(
    (r): r is ReviewSummary => Boolean(r) && typeof r === "object" && typeof r.review === "string" && REVIEW_ID.test(r.review),
  );
}

/** Why Maestro couldn't mark the PR ready on GitHub after a finished review, or null when it did or hasn't tried yet. */
export function readyFailure(r: Pick<ReviewSummary, "state" | "ready" | "ready_tries" | "ready_error">): string | null {
  if (r.state !== "finished" || r.ready === "marked" || r.ready === "closed") return null;
  const tries = typeof r.ready_tries === "number" && Number.isFinite(r.ready_tries) ? r.ready_tries : 0;
  if (tries <= 0) return null;
  return "PR not marked ready yet: " + (typeof r.ready_error === "string" && r.ready_error ? r.ready_error : "no reason given");
}
