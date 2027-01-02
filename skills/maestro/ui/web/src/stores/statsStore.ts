import type { ApiClient } from "../lib/apiClient.ts";
import type { StatsApiEnvelope, StatsModelOption, StatsResponse } from "../types/api.ts";

export type StatsWindow = "1" | "7" | "30" | "all";
export type StatsRuntimeFilter = "all" | "claude" | "codex" | "gemini";
export type StatsRoleFilter = "all" | "worker" | "coordinator";
export type StatsProviderFilter = "all" | "anthropic" | "openai" | "google" | "other";
export type StatsTab = "agent" | "provider" | "model" | "engagement" | "issue" | "day";
export type StatsReviewGroupBy = "model" | "provider" | "reviewer";
export type StatsChartMetric = "fresh" | "cache_read";
export type StatsSortColumn = "fresh" | "cache_read" | "output" | "calls";
export type StatsSortDir = "desc" | "asc";

// Cover the backend's 60s STATS_TIMEOUT_SECONDS plus completion margin (130 * 500ms = 65s).
export const STATS_MAX_POLLS = 130;
export const STATS_POLL_MS = 500;
export const STATS_CLIENT_FRESH_MS = 25_000;
const STATS_CLIENT_MAX_CACHE = 24;

/** #1688: the tools the Limits card's Refresh asks. */
export const LIMIT_TOOLS = [["claude", "Claude Code"], ["codex", "Codex"], ["agy", "agy (Gemini)"]] as const;

/** How each tool's refresh stands: asking, or why it failed. A tool that answered has neither; none is empty. */
export type LimitAsks = Readonly<Record<string, { readonly asking: boolean; readonly problem?: string }>>;

export interface StatsSnapshot {
  readonly days: StatsWindow;
  readonly runtime: StatsRuntimeFilter;
  readonly role: StatsRoleFilter;
  readonly provider: StatsProviderFilter;
  readonly model: string;
  readonly availableModels: readonly StatsModelOption[];
  readonly tab: StatsTab;
  readonly reviewGroupBy: StatsReviewGroupBy;
  readonly chartMetric: StatsChartMetric;
  readonly sortBy: StatsSortColumn;
  readonly sortDir: StatsSortDir;
  readonly expandedAgent: string | null;
  readonly showChartTable: boolean;
  readonly selectedDay: string | null;
  readonly state: "idle" | "loading" | "ok" | "failed";
  readonly refreshing: boolean;
  readonly data: StatsResponse | null;
  readonly error: string | null;
  readonly limitAsks: LimitAsks;
}

export interface StatsStoreConfig {
  readonly apiClient: ApiClient;
  readonly maxPolls?: number | undefined;
  readonly pollMs?: number | undefined;
  readonly freshMs?: number | undefined;
  readonly now?: (() => number) | undefined;
  readonly setTimeoutFn?: ((fn: () => void, ms: number) => ReturnType<typeof setTimeout>) | undefined;
  readonly clearTimeoutFn?: ((id: ReturnType<typeof setTimeout>) => void) | undefined;
}

export interface StatsStore {
  getSnapshot(): StatsSnapshot;
  subscribe(listener: () => void): () => void;
  ensureLoaded(): Promise<void>;
  refresh(): Promise<void>;
  /** #1688: ask every tool for its usage now. Does nothing while any is still being asked. */
  refreshLimits(): void;
  setDays(days: StatsWindow): Promise<void>;
  setRuntime(runtime: StatsRuntimeFilter): Promise<void>;
  setRole(role: StatsRoleFilter): Promise<void>;
  setProvider(provider: StatsProviderFilter): Promise<void>;
  setModel(model: string): Promise<void>;
  setTab(tab: StatsTab): void;
  setReviewGroupBy(groupBy: StatsReviewGroupBy): void;
  setChartMetric(metric: StatsChartMetric): void;
  setSort(col: StatsSortColumn): void;
  toggleAgentExpanded(agentKey: string): void;
  toggleChartTable(): void;
  selectDay(day: string | null): void;
  dispose(): void;
}

/** External store for /api/stats; fetches on view open, filter change, or manual refresh (never on SSE ticks). */
export function createStatsStore(config: StatsStoreConfig): StatsStore {
  const apiClient = config.apiClient;
  const maxPolls = config.maxPolls ?? STATS_MAX_POLLS;
  const pollMs = config.pollMs ?? STATS_POLL_MS;
  const freshMs = config.freshMs ?? STATS_CLIENT_FRESH_MS;
  const now = config.now ?? (() => Date.now());
  const setTimer = config.setTimeoutFn ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
  const clearTimer = config.clearTimeoutFn ?? ((id: ReturnType<typeof setTimeout>) => clearTimeout(id));

  let disposed = false;
  let reqSeq = 0;
  let inFlight = false;
  let days: StatsWindow = "7";
  let runtime: StatsRuntimeFilter = "all";
  let role: StatsRoleFilter = "all";
  let provider: StatsProviderFilter = "all";
  let model = "all";
  let availableModels: readonly StatsModelOption[] = Object.freeze([]);
  let tab: StatsTab = "agent";
  let reviewGroupBy: StatsReviewGroupBy = "model";
  let chartMetric: StatsChartMetric = "fresh";
  let sortBy: StatsSortColumn = "fresh";
  let sortDir: StatsSortDir = "desc";
  let expandedAgent: string | null = null;
  let showChartTable = false;
  let selectedDay: string | null = null;
  let state: StatsSnapshot["state"] = "idle";
  let refreshing = false;
  let data: StatsResponse | null = null;
  let error: string | null = null;
  let limitAsks: LimitAsks = {};

  const cache = new Map<string, { readonly data: StatsResponse; readonly at: number }>();
  const listeners = new Set<() => void>();
  const activeSleeps = new Set<() => void>();

  function currentQueryKey(): string {
    return `${days}|${runtime}|${role}|${provider}|${model}`;
  }

  function rememberCache(key: string, stats: StatsResponse): void {
    cache.delete(key);
    cache.set(key, { data: stats, at: now() });
    while (cache.size > STATS_CLIENT_MAX_CACHE) {
      const oldest = cache.keys().next().value;
      if (oldest === undefined) break;
      cache.delete(oldest);
    }
  }

  function buildSnapshot(): StatsSnapshot {
    return Object.freeze({
      days,
      runtime,
      role,
      provider,
      model,
      availableModels,
      tab,
      reviewGroupBy,
      chartMetric,
      sortBy,
      sortDir,
      expandedAgent,
      showChartTable,
      selectedDay,
      state,
      refreshing,
      data,
      error,
      limitAsks,
    });
  }

  let snapshot: StatsSnapshot = buildSnapshot();

  function emit(): void {
    snapshot = buildSnapshot();
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function cancelSleeps(): void {
    for (const cancel of Array.from(activeSleeps)) {
      cancel();
    }
    activeSleeps.clear();
  }

  function sleepPoll(): Promise<void> {
    return new Promise((resolve) => {
      let settled = false;
      const done = () => {
        if (settled) return;
        settled = true;
        activeSleeps.delete(cancel);
        resolve();
      };
      const timer = setTimer(done, pollMs);
      const cancel = () => {
        clearTimer(timer);
        done();
      };
      activeSleeps.add(cancel);
    });
  }

  async function fetchStats(forceRefresh: boolean): Promise<void> {
    if (disposed) return;
    reqSeq += 1;
    const mySeq = reqSeq;
    const qKey = currentQueryKey();
    cancelSleeps();
    inFlight = true;

    const cached = cache.get(qKey) ?? null;
    data = cached ? cached.data : null;
    if (data !== null) {
      state = "ok";
      refreshing = true;
      error = null;
    } else {
      state = "loading";
      refreshing = false;
      error = null;
    }
    emit();

    try {
      for (let n = 0; n < maxPolls; n++) {
        if (disposed || mySeq !== reqSeq) return;
        const qs =
          "?days=" +
          encodeURIComponent(days) +
          "&runtime=" +
          encodeURIComponent(runtime) +
          "&role=" +
          encodeURIComponent(role) +
          "&provider=" +
          encodeURIComponent(provider) +
          "&model=" +
          encodeURIComponent(model) +
          (forceRefresh && n === 0 ? "&refresh=1" : "");

        let answer: StatsApiEnvelope;
        try {
          answer = await apiClient.request<StatsApiEnvelope>("/api/stats" + qs);
        } catch (e: unknown) {
          const msg = e instanceof Error ? e.message : String(e);
          answer = { state: "failed", stats: null, error: msg };
        }
        if (disposed || mySeq !== reqSeq) return;

        if (answer && answer.state === "ok" && answer.stats) {
          rememberCache(qKey, answer.stats);
          data = answer.stats;
          if (Array.isArray(answer.stats.models)) {
            availableModels = Object.freeze([...answer.stats.models]);
          }
          state = "ok";
          refreshing = false;
          error = null;
          if (selectedDay && !data.by_day.some((d) => d.key === selectedDay)) {
            selectedDay = null;
          }
          emit();
          return;
        }

        if (answer && answer.state === "loading") {
          if (answer.stats && !data) {
            data = answer.stats;
            refreshing = true;
            emit();
          }
          await sleepPoll();
          continue;
        }

        const rawErr = answer && answer.error ? String(answer.error) : "Could not load stats";
        if (answer && answer.stats) {
          data = answer.stats;
        }
        state = data ? "ok" : "failed";
        refreshing = false;
        error = rawErr.replace(/\.+$/, "");
        emit();
        return;
      }

      if (disposed || mySeq !== reqSeq) return;
      state = data ? "ok" : "failed";
      refreshing = false;
      error = "Stats read timed out";
      emit();
    } finally {
      if (mySeq === reqSeq) {
        inFlight = false;
      }
    }
  }

  async function ensureLoaded(): Promise<void> {
    if (inFlight) return;
    const cached = cache.get(currentQueryKey()) ?? null;
    if (state === "idle" || state === "failed" || !cached) {
      await fetchStats(false);
      return;
    }
    if (now() - cached.at >= freshMs) {
      await fetchStats(false);
    }
  }

  async function refresh(): Promise<void> {
    await fetchStats(true);
  }

  async function askLimits(tool: string): Promise<void> {
    let problem: string | undefined;
    try {
      await apiClient.request("/api/limits/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tool }),
      });
    } catch (e: unknown) {
      problem = e instanceof Error ? e.message : String(e);
    }
    if (disposed) return;
    limitAsks = { ...limitAsks, [tool]: { asking: false, ...(problem ? { problem } : {}) } };
    emit();
  }

  function refreshLimits(): void {
    if (Object.values(limitAsks).some((ask) => ask.asking)) return;
    limitAsks = Object.fromEntries(LIMIT_TOOLS.map(([tool]) => [tool, { asking: true }]));
    emit();
    for (const [tool] of LIMIT_TOOLS) void askLimits(tool);
  }

  async function setDays(next: StatsWindow): Promise<void> {
    if (days === next && state === "ok" && !error) return;
    days = next;
    selectedDay = null;
    await fetchStats(false);
  }

  async function setRuntime(next: StatsRuntimeFilter): Promise<void> {
    if (runtime === next && state === "ok" && !error) return;
    runtime = next;
    if (model !== "all" && next !== "all") {
      const m = availableModels.find((opt) => opt.id === model);
      if (!m || !m.runtimes.includes(next)) {
        model = "all";
      }
    }
    await fetchStats(false);
  }

  async function setRole(next: StatsRoleFilter): Promise<void> {
    if (role === next && state === "ok" && !error) return;
    role = next;
    await fetchStats(false);
  }

  async function setProvider(next: StatsProviderFilter): Promise<void> {
    if (provider === next && state === "ok" && !error) return;
    provider = next;
    if (model !== "all" && next !== "all") {
      const m = availableModels.find((opt) => opt.id === model);
      if (!m || m.provider !== next) {
        model = "all";
      }
    }
    await fetchStats(false);
  }

  async function setModel(next: string): Promise<void> {
    const clean = next.trim() || "all";
    if (model === clean && state === "ok" && !error) return;
    model = clean;
    await fetchStats(false);
  }

  function setTab(next: StatsTab): void {
    if (tab === next) return;
    tab = next;
    expandedAgent = null;
    emit();
  }

  function setReviewGroupBy(next: StatsReviewGroupBy): void {
    if (reviewGroupBy === next) return;
    reviewGroupBy = next;
    emit();
  }

  function setChartMetric(next: StatsChartMetric): void {
    if (chartMetric === next) return;
    chartMetric = next;
    emit();
  }

  function setSort(col: StatsSortColumn): void {
    if (sortBy === col) {
      sortDir = sortDir === "desc" ? "asc" : "desc";
    } else {
      sortBy = col;
      sortDir = "desc";
    }
    emit();
  }

  function toggleAgentExpanded(agentKey: string): void {
    expandedAgent = expandedAgent === agentKey ? null : agentKey;
    emit();
  }

  function toggleChartTable(): void {
    showChartTable = !showChartTable;
    emit();
  }

  function selectDay(day: string | null): void {
    selectedDay = selectedDay === day ? null : day;
    emit();
  }

  function dispose(): void {
    disposed = true;
    cancelSleeps();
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
    ensureLoaded,
    refresh,
    refreshLimits,
    setDays,
    setRuntime,
    setRole,
    setProvider,
    setModel,
    setTab,
    setReviewGroupBy,
    setChartMetric,
    setSort,
    toggleAgentExpanded,
    toggleChartTable,
    selectDay,
    dispose,
  };
}
