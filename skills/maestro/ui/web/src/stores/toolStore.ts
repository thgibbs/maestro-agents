import { ApiError, type ApiClient } from "../lib/apiClient.ts";

/** #1555: a project tool's run, as the server's project_tools.py reports it. */
export interface ToolRun {
  readonly name: string;
  readonly state: "running" | "ok" | "failed" | "timeout";
  readonly at: string;
  /** The tool's time limit, in seconds. */
  readonly timeout: number;
  readonly seconds?: number;
  readonly exit?: number | null;
  /** Why it never started. */
  readonly error?: string | null;
  readonly output?: string;
  readonly stderr?: string;
  readonly cut?: boolean;
}

export interface ToolSnapshot {
  readonly name: string | null;
  /** Null until the server answers. */
  readonly run: ToolRun | null;
  readonly error: string | null;
}

export interface ToolStore {
  getSnapshot(): ToolSnapshot;
  subscribe(listener: () => void): () => void;
  /** Open the view on this tool and run it. Does nothing while the view's own run is going. */
  run(name: string): Promise<void>;
  close(): void;
}

const STATES: ReadonlySet<unknown> = new Set(["running", "ok", "failed", "timeout"]);

function parseRun(raw: unknown): ToolRun | null {
  if (!raw || typeof raw !== "object") return null;
  const run = raw as Record<string, unknown>;
  return typeof run.name === "string" && STATES.has(run.state) ? (raw as ToolRun) : null;
}

export function createToolStore({
  apiClient,
  pollMs = 1000,
}: {
  readonly apiClient: ApiClient;
  readonly pollMs?: number | undefined;
}): ToolStore {
  const listeners = new Set<() => void>();
  let snapshot: ToolSnapshot = { name: null, run: null, error: null };
  // Each opening or closing takes the next number: an answer for an earlier one is dropped, and its polling ends.
  let turn = 0;

  function emit(next: ToolSnapshot) {
    snapshot = next;
    for (const listener of listeners) listener();
  }

  async function follow(name: string, mine: number, first: unknown) {
    let run = parseRun(first);
    for (;;) {
      if (mine !== turn) return;
      if (!run) return emit({ name, run: null, error: "The page sent a reply this view can't read." });
      emit({ name, run, error: null });
      if (run.state !== "running") return;
      await new Promise((resolve) => setTimeout(resolve, pollMs));
      if (mine !== turn) return;
      try {
        run = parseRun(await apiClient.request("/api/tools/run?name=" + encodeURIComponent(name)));
      } catch (err) {
        // A dropped connection or a page mid-restart is asked again; a refusal is the answer.
        if (!(err instanceof ApiError) || err.status >= 500) continue;
        if (mine === turn) emit({ name, run: null, error: err.message });
        return;
      }
    }
  }

  return {
    getSnapshot: () => snapshot,
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    async run(name) {
      if (snapshot.name === name && !snapshot.error && (!snapshot.run || snapshot.run.state === "running")) return;
      const mine = ++turn;
      emit({ name, run: null, error: null });
      let first: unknown;
      try {
        first = await apiClient.request("/api/tools/run", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name }),
        });
      } catch (err) {
        // Already running, from this view closed earlier or from another page: show that run.
        const going = err instanceof ApiError ? parseRun((err.body as { run?: unknown } | null)?.run) : null;
        if (!going) {
          if (mine === turn) emit({ name, run: null, error: err instanceof Error ? err.message : String(err) });
          return;
        }
        first = going;
      }
      await follow(name, mine, first);
    },
    close() {
      turn += 1;
      emit({ name: null, run: null, error: null });
    },
  };
}
