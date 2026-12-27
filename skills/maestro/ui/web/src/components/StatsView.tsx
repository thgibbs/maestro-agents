import { Fragment, useEffect, useSyncExternalStore } from "react";
import type {
  StatsAgentRow,
  StatsDayRow,
  StatsEngagementRow,
  StatsIssueRow,
  StatsModelRow,
  StatsProviderRow,
  StatsResponse,
  StatsReviewGroupRow,
  StatsReviewerRow,
  StatsTotals,
} from "../types/api.ts";
import type {
  StatsProviderFilter,
  StatsReviewGroupBy,
  StatsRoleFilter,
  StatsRuntimeFilter,
  StatsSortColumn,
  StatsSortDir,
  StatsTab,
  StatsWindow,
} from "../stores/statsStore.ts";
import { useAppStores } from "./AppContext.tsx";
import { LimitsCard } from "./LimitsCard.tsx";
import { useTrakkerName } from "./TrakkerName.tsx";

const WINDOW_OPTIONS: ReadonlyArray<readonly [StatsWindow, string]> = [
  ["1", "Today"],
  ["7", "7d"],
  ["30", "30d"],
  ["all", "All"],
];

const RUNTIME_OPTIONS: ReadonlyArray<readonly [StatsRuntimeFilter, string]> = [
  ["all", "All runtimes"],
  ["claude", "Claude"],
  ["codex", "Codex"],
  ["gemini", "agy"],
];

const PROVIDER_OPTIONS: ReadonlyArray<readonly [StatsProviderFilter, string]> = [
  ["all", "All providers"],
  ["anthropic", "Anthropic"],
  ["openai", "OpenAI"],
  ["google", "Google"],
];

const ROLE_OPTIONS: ReadonlyArray<readonly [StatsRoleFilter, string]> = [
  ["all", "All roles"],
  ["worker", "Workers"],
  ["coordinator", "Trakker"],
];

const TAB_OPTIONS: ReadonlyArray<readonly [StatsTab, string]> = [
  ["agent", "Agent"],
  ["provider", "Provider"],
  ["model", "Model"],
  ["engagement", "Engagement"],
  ["issue", "Issue"],
  ["day", "Day"],
];

export function formatTokens(n: number | null | undefined): string {
  if (n === null || n === undefined || Number.isNaN(n)) return "-";
  const abs = Math.abs(n);
  if (abs >= 1_000_000_000) return (n / 1_000_000_000).toFixed(2) + "B";
  if (abs >= 1_000_000) return (n / 1_000_000).toFixed(1) + "M";
  if (abs >= 1_000) return (n / 1_000).toFixed(1) + "k";
  return String(Math.round(n));
}

export function formatPct(ratio: number | null | undefined): string {
  if (ratio === null || ratio === undefined || Number.isNaN(ratio)) return "-";
  return (ratio * 100).toFixed(1) + "%";
}

export function formatSeconds(sec: number | null | undefined): string {
  if (sec === null || sec === undefined || Number.isNaN(sec)) return "-";
  if (sec < 60) return Math.round(sec) + "s";
  if (sec < 3600) return (sec / 60).toFixed(1) + "m";
  return (sec / 3600).toFixed(1) + "h";
}

function runtimeTag(kind: string): string {
  if (kind === "claude") return "Cl";
  if (kind === "codex") return "Cx";
  if (kind === "gemini") return "Ge";
  return kind.slice(0, 2);
}

function sortMetricValue(row: StatsTotals, col: StatsSortColumn): number {
  if (col === "cache_read") return row.cache_read_tokens;
  if (col === "output") return row.output_tokens;
  if (col === "calls") return row.calls;
  return row.fresh_tokens;
}

function sortRows<T extends StatsTotals & { key: string }>(
  rows: readonly T[],
  sortBy: StatsSortColumn,
  sortDir: StatsSortDir,
  pinSpecialLast = false,
): T[] {
  const dir = sortDir === "asc" ? 1 : -1;
  return [...rows].sort((a, b) => {
    if (pinSpecialLast) {
      const aSpec = a.key.startsWith("(") ? 1 : 0;
      const bSpec = b.key.startsWith("(") ? 1 : 0;
      if (aSpec !== bSpec) return aSpec - bSpec;
    }
    const diff = (sortMetricValue(a, sortBy) - sortMetricValue(b, sortBy)) * dir;
    if (diff !== 0) return diff;
    return a.key.localeCompare(b.key);
  });
}

function SortHeader({
  label,
  col,
  activeCol,
  dir,
  onSort,
}: {
  readonly label: string;
  readonly col: StatsSortColumn;
  readonly activeCol: StatsSortColumn;
  readonly dir: StatsSortDir;
  readonly onSort: (col: StatsSortColumn) => void;
}) {
  const active = activeCol === col;
  return (
    <th
      scope="col"
      className="num"
      aria-sort={active ? (dir === "asc" ? "ascending" : "descending") : "none"}
    >
      <button
        type="button"
        className={"st-sort" + (active ? " on" : "")}
        onClick={() => onSort(col)}
      >
        {label}
        {active ? (dir === "asc" ? " ▲" : " ▼") : ""}
      </button>
    </th>
  );
}

function DailyTrendCard({
  days,
  coordinatorName,
  metric,
  showTable,
  selectedDay,
  onMetric,
  onToggleTable,
  onSelectDay,
}: {
  readonly days: readonly StatsDayRow[];
  readonly coordinatorName: string;
  readonly metric: "fresh" | "cache_read";
  readonly showTable: boolean;
  readonly selectedDay: string | null;
  readonly onMetric: (m: "fresh" | "cache_read") => void;
  readonly onToggleTable: () => void;
  readonly onSelectDay: (day: string | null) => void;
}) {
  const values = days.map((d) => ({
    day: d,
    workers: metric === "fresh" ? d.workers_fresh : d.workers_cache_read,
    coord: metric === "fresh" ? d.coordinator_fresh : d.coordinator_cache_read,
    total:
      metric === "fresh"
        ? d.workers_fresh + d.coordinator_fresh
        : d.workers_cache_read + d.coordinator_cache_read,
  }));
  const maxVal = Math.max(1, ...values.map((v) => v.total));
  const focused =
    (selectedDay ? values.find((v) => v.day.key === selectedDay) : null) ??
    [...values].reverse().find((v) => v.total > 0) ??
    values[values.length - 1] ??
    null;

  const wideChart = days.length > 14;
  const chartW = Math.max(540, days.length * 36);
  const chartH = 156;
  const padL = 8;
  const padR = 8;
  const padT = 10;
  const padB = 22;
  const innerW = chartW - padL - padR;
  const innerH = chartH - padT - padB;
  const slotW = days.length > 0 ? innerW / days.length : innerW;
  const barW = Math.max(8, Math.min(34, slotW * 0.52));
  const labelEvery = days.length <= 10 ? 1 : days.length <= 21 ? 3 : 5;

  return (
    <section className="card st-panel st-trend" aria-labelledby="st-trend-title">
      <div className="st-card-hd">
        <div>
          <h2 id="st-trend-title">
            Daily {metric === "fresh" ? "fresh tokens" : "cache reads"}, Workers vs {coordinatorName}
          </h2>
          <div className="st-legend">
            <span className="st-leg-item">
              <span className="st-swatch st-swatch-work" aria-hidden="true" />
              Workers
            </span>
            <span className="st-leg-item">
              <span className="st-swatch st-swatch-coord" aria-hidden="true" />
              {coordinatorName}
            </span>
          </div>
        </div>
        <div className="st-hd-controls">
          <div className="st-seg" role="group" aria-label="Chart metric">
            <button
              type="button"
              className={"st-seg-btn" + (metric === "fresh" ? " on" : "")}
              aria-pressed={metric === "fresh"}
              onClick={() => onMetric("fresh")}
            >
              Fresh
            </button>
            <button
              type="button"
              className={"st-seg-btn" + (metric === "cache_read" ? " on" : "")}
              aria-pressed={metric === "cache_read"}
              onClick={() => onMetric("cache_read")}
            >
              Cache read
            </button>
          </div>
          <button
            type="button"
            className={"st-btn" + (showTable ? " on" : "")}
            aria-pressed={showTable}
            onClick={onToggleTable}
          >
            {showTable ? "Chart" : "Table"}
          </button>
        </div>
      </div>

      {days.length === 0 ? (
        <div className="st-empty-inline">No daily token buckets recorded in this window.</div>
      ) : showTable ? (
        <div className="st-table-wrap">
          <table className="st-table">
            <thead>
              <tr>
                <th scope="col">Date</th>
                <th scope="col" className="num">
                  Workers
                </th>
                <th scope="col" className="num">
                  {coordinatorName}
                </th>
                <th scope="col" className="num">
                  Total
                </th>
                <th scope="col" className="num">
                  PRs
                </th>
              </tr>
            </thead>
            <tbody>
              {values.map((v) => (
                <tr key={v.day.key}>
                  <td className="mono">{v.day.key}</td>
                  <td className="num mono">{formatTokens(v.workers)}</td>
                  <td className="num mono">{formatTokens(v.coord)}</td>
                  <td className="num mono">{formatTokens(v.total)}</td>
                  <td className="num mono">{v.day.prs_merged}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <>
          <div className="st-svg-wrap">
            <svg
              className={"st-svg" + (wideChart ? " st-svg-scroll" : "")}
              width={wideChart ? chartW : undefined}
              height={chartH}
              viewBox={`0 0 ${chartW} ${chartH}`}
              role="img"
              aria-label={`Daily ${metric === "fresh" ? "fresh token" : "cache read"} stacked bar chart`}
            >
              <line
                x1={padL}
                y1={padT + innerH}
                x2={chartW - padR}
                y2={padT + innerH}
                className="st-axis"
              />
              <line
                x1={padL}
                y1={padT + innerH / 2}
                x2={chartW - padR}
                y2={padT + innerH / 2}
                className="st-gridline"
              />
              {values.map((v, idx) => {
                const cx = padL + idx * slotW + slotW / 2;
                const x = cx - barW / 2;
                const wH = (v.workers / maxVal) * innerH;
                const cH = (v.coord / maxVal) * innerH;
                const wY = padT + innerH - wH;
                const cY = wY - cH;
                const isSel = focused?.day.key === v.day.key;
                const showTick = idx % labelEvery === 0 || idx === values.length - 1;
                return (
                  <g
                    key={v.day.key}
                    className={"st-bar-col" + (isSel ? " sel" : "")}
                    role="button"
                    tabIndex={0}
                    aria-label={`${v.day.key}: ${formatTokens(v.total)} total (${formatTokens(v.workers)} workers, ${formatTokens(v.coord)} ${coordinatorName})`}
                    onClick={() => onSelectDay(v.day.key)}
                    onKeyDown={(ev) => {
                      if (ev.key === "Enter" || ev.key === " ") {
                        ev.preventDefault();
                        onSelectDay(v.day.key);
                      }
                    }}
                  >
                    <rect
                      x={padL + idx * slotW}
                      y={padT}
                      width={slotW}
                      height={innerH}
                      className="st-bar-hit"
                    />
                    {wH > 0 ? (
                      <rect x={x} y={wY} width={barW} height={wH} rx="2" className="st-bar-work" />
                    ) : null}
                    {cH > 0 ? (
                      <rect x={x} y={cY} width={barW} height={cH} rx="2" className="st-bar-coord" />
                    ) : null}
                    {showTick ? (
                      <text x={cx} y={chartH - 5} textAnchor="middle" className="st-tick">
                        {v.day.key.slice(5)}
                      </text>
                    ) : null}
                  </g>
                );
              })}
            </svg>
          </div>
          {focused ? (
            <div className="st-day-readout" aria-live="polite">
              <strong className="mono">{focused.day.key}</strong>
              <span>
                Total <b className="mono">{formatTokens(focused.total)}</b>
              </span>
              <span>
                Workers <b className="mono">{formatTokens(focused.workers)}</b>
              </span>
              <span>
                {coordinatorName} <b className="mono">{formatTokens(focused.coord)}</b>
              </span>
              <span>
                Calls <b className="mono">{focused.day.calls}</b>
              </span>
              <span>
                PRs merged <b className="mono">{focused.day.prs_merged}</b>
              </span>
            </div>
          ) : null}
        </>
      )}
    </section>
  );
}

function CoordinatorSplitCard({ data }: { readonly data: StatsResponse }) {
  const trakker = useTrakkerName();
  const coord = data.split.coordinator;
  const work = data.split.workers;
  return (
    <section className="card st-panel st-split" aria-labelledby="st-split-title">
      <div className="st-card-hd">
        <h2 id="st-split-title">{trakker} vs Workers</h2>
        <span className="st-muted mono">{formatPct(coord.fresh_share)} of fresh</span>
      </div>
      <div className="st-table-wrap">
        <table className="st-table st-compact-table">
          <thead>
            <tr>
              <th scope="col">Metric</th>
              <th scope="col" className="num">
                Workers
              </th>
              <th scope="col" className="num">
                {trakker}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>Fresh tokens</td>
              <td className="num mono">
                <strong>{formatTokens(work.fresh_tokens)}</strong>
              </td>
              <td className="num mono">
                <strong>{formatTokens(coord.fresh_tokens)}</strong>
              </td>
            </tr>
            <tr>
              <td className="st-subrow">in / cw / out</td>
              <td className="num mono st-muted st-subval">
                {formatTokens(work.input_tokens)} / {formatTokens(work.cache_write_tokens)} /{" "}
                {formatTokens(work.output_tokens)}
              </td>
              <td className="num mono st-muted st-subval">
                {formatTokens(coord.input_tokens)} / {formatTokens(coord.cache_write_tokens)} /{" "}
                {formatTokens(coord.output_tokens)}
              </td>
            </tr>
            <tr>
              <td>Cache reads</td>
              <td className="num mono">{formatTokens(work.cache_read_tokens)}</td>
              <td className="num mono">{formatTokens(coord.cache_read_tokens)}</td>
            </tr>
            <tr>
              <td>Cache hit</td>
              <td className="num mono">{formatPct(work.cache_hit_ratio)}</td>
              <td className="num mono">{formatPct(coord.cache_hit_ratio)}</td>
            </tr>
            <tr>
              <td>Model calls</td>
              <td className="num mono">{work.calls}</td>
              <td className="num mono">{coord.calls}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div className="st-eff-list">
        <div className="st-eff-row">
          <span>{trakker} fresh / watch push</span>
          <strong className="mono">{formatTokens(coord.fresh_per_push)}</strong>
        </div>
        <div className="st-eff-row">
          <span>{trakker} fresh / turn triaged</span>
          <strong className="mono">{formatTokens(coord.fresh_per_triage)}</strong>
        </div>
      </div>
    </section>
  );
}

function BreakdownTable({
  data,
  tab,
  sortBy,
  sortDir,
  expandedAgent,
  onTab,
  onSort,
  onToggleAgent,
}: {
  readonly data: StatsResponse;
  readonly tab: StatsTab;
  readonly sortBy: StatsSortColumn;
  readonly sortDir: StatsSortDir;
  readonly expandedAgent: string | null;
  readonly onTab: (tab: StatsTab) => void;
  readonly onSort: (col: StatsSortColumn) => void;
  readonly onToggleAgent: (key: string) => void;
}) {
  const trakker = useTrakkerName();
  const agentRows: StatsAgentRow[] = sortRows(data.by_agent, sortBy, sortDir, false);
  const provRows: StatsProviderRow[] = sortRows(data.by_provider ?? [], sortBy, sortDir, false);
  const modelRows: StatsModelRow[] = sortRows(data.by_model, sortBy, sortDir, false);
  const engRows: StatsEngagementRow[] = sortRows(data.by_engagement, sortBy, sortDir, true);
  const issueRows: StatsIssueRow[] = sortRows(data.by_issue, sortBy, sortDir, true);
  const dayRows: StatsDayRow[] = [...data.by_day].reverse();

  return (
    <section className="card st-panel st-breakdown" aria-labelledby="st-breakdown-title">
      <div className="st-card-hd">
        <h2 id="st-breakdown-title">Token breakdowns</h2>
        <div className="tabs st-tabs" role="tablist" aria-label="Breakdown dimension">
          {TAB_OPTIONS.map(([key, label]) => (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={tab === key}
              className={"tab" + (tab === key ? " on" : "")}
              onClick={() => onTab(key)}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      <div className="st-table-wrap">
        {tab === "agent" ? (
          agentRows.length === 0 ? (
            <div className="st-empty-inline">No agent usage in this window.</div>
          ) : (
            <table className="st-table">
              <thead>
                <tr>
                  <th scope="col">Agent</th>
                  <SortHeader label="Fresh" col="fresh" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <SortHeader label="Cache read" col="cache_read" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <th scope="col" className="num">
                    Hit
                  </th>
                  <SortHeader label="Output" col="output" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <th scope="col" className="num">
                    In / CW
                  </th>
                  <SortHeader label="Calls" col="calls" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <th scope="col" className="num">
                    Sessions
                  </th>
                  <th scope="col" className="num">
                    Clr / Cmp
                  </th>
                </tr>
              </thead>
              <tbody>
                {agentRows.map((row) => {
                  const open = expandedAgent === row.key;
                  return (
                    <Fragment key={row.key}>
                      <tr className={open ? "st-row-open" : undefined}>
                        <td>
                          <button
                            type="button"
                            className="st-expand"
                            aria-expanded={open}
                            onClick={() => onToggleAgent(row.key)}
                          >
                            <span className="st-caret" aria-hidden="true">
                              {open ? "▾" : "▸"}
                            </span>
                            <span className="st-name">{row.role === "coordinator" ? trakker : row.label}</span>
                            {row.role === "coordinator" ? (
                              <span className="st-tag st-tag-coord">Coordinator</span>
                            ) : null}
                            {row.runtimes.map((rt) => (
                              <span key={rt} className="kind" data-k={runtimeTag(rt)} title={rt} />
                            ))}
                          </button>
                        </td>
                        <td className="num mono">
                          <strong>{formatTokens(row.fresh_tokens)}</strong>
                        </td>
                        <td className="num mono">{formatTokens(row.cache_read_tokens)}</td>
                        <td className="num mono">{formatPct(row.cache_hit_ratio)}</td>
                        <td className="num mono">{formatTokens(row.output_tokens)}</td>
                        <td className="num mono st-muted">
                          {formatTokens(row.input_tokens)} / {formatTokens(row.cache_write_tokens)}
                        </td>
                        <td className="num mono">{row.calls}</td>
                        <td className="num mono">{row.sessions}</td>
                        <td className="num mono st-muted">
                          {row.clears} / {row.compacts}
                        </td>
                      </tr>
                      {open
                        ? row.session_rows.map((sr) => (
                            <tr key={row.key + ":" + sr.agent + ":" + sr.session_id} className="st-subtr">
                              <td className="st-subcell mono">
                                {sr.session_id.slice(0, 8)}
                                <span className="kind" data-k={runtimeTag(sr.agent)} title={sr.agent} />
                                {sr.subagent_fresh_tokens > 0 || sr.subagent_cache_read_tokens > 0 ? (
                                  <span className="st-subnote">
                                    sub: {formatTokens(sr.subagent_fresh_tokens)} fresh /{" "}
                                    {formatTokens(sr.subagent_cache_read_tokens)} cache
                                  </span>
                                ) : null}
                              </td>
                              <td className="num mono">{formatTokens(sr.fresh_tokens)}</td>
                              <td className="num mono">{formatTokens(sr.cache_read_tokens)}</td>
                              <td className="num mono">{formatPct(sr.cache_hit_ratio)}</td>
                              <td className="num mono">{formatTokens(sr.output_tokens)}</td>
                              <td className="num mono st-muted">
                                {formatTokens(sr.input_tokens)} / {formatTokens(sr.cache_write_tokens)}
                              </td>
                              <td className="num mono">{sr.calls}</td>
                              <td className="num mono st-muted">1</td>
                              <td className="num mono st-muted">-</td>
                            </tr>
                          ))
                        : null}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          )
        ) : null}

        {tab === "provider" ? (
          provRows.length === 0 ? (
            <div className="st-empty-inline">No provider usage in this window.</div>
          ) : (
            <table className="st-table">
              <thead>
                <tr>
                  <th scope="col">Provider</th>
                  <SortHeader label="Fresh" col="fresh" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <th scope="col" className="num">
                    % Fresh
                  </th>
                  <SortHeader label="Cache read" col="cache_read" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <SortHeader label="Output" col="output" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <th scope="col" className="num">
                    In / CW
                  </th>
                  <th scope="col" className="num">
                    Models
                  </th>
                  <SortHeader label="Calls" col="calls" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                </tr>
              </thead>
              <tbody>
                {provRows.map((row) => (
                  <tr key={row.key}>
                    <td className="st-name">{row.label}</td>
                    <td className="num mono">
                      <strong>{formatTokens(row.fresh_tokens)}</strong>
                    </td>
                    <td className="num mono">{formatPct(row.fresh_share)}</td>
                    <td className="num mono">{formatTokens(row.cache_read_tokens)}</td>
                    <td className="num mono">{formatTokens(row.output_tokens)}</td>
                    <td className="num mono st-muted">
                      {formatTokens(row.input_tokens)} / {formatTokens(row.cache_write_tokens)}
                    </td>
                    <td className="num mono st-muted">{row.models}</td>
                    <td className="num mono">{row.calls}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )
        ) : null}

        {tab === "model" ? (
          modelRows.length === 0 ? (
            <div className="st-empty-inline">No model usage in this window.</div>
          ) : (
            <table className="st-table">
              <thead>
                <tr>
                  <th scope="col">Model</th>
                  <th scope="col">Provider</th>
                  <th scope="col">Family</th>
                  <SortHeader label="Fresh" col="fresh" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <th scope="col" className="num">
                    % Fresh
                  </th>
                  <th scope="col" className="num">
                    In / CW
                  </th>
                  <SortHeader label="Output" col="output" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <SortHeader label="Cache read" col="cache_read" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <SortHeader label="Calls" col="calls" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                </tr>
              </thead>
              <tbody>
                {modelRows.map((row) => (
                  <tr key={row.key}>
                    <td className="mono">{row.label}</td>
                    <td className="st-muted">{row.provider_label ?? "-"}</td>
                    <td className="st-muted">{row.family}</td>
                    <td className="num mono">
                      <strong>{formatTokens(row.fresh_tokens)}</strong>
                    </td>
                    <td className="num mono">{formatPct(row.fresh_share)}</td>
                    <td className="num mono st-muted">
                      {formatTokens(row.input_tokens)} / {formatTokens(row.cache_write_tokens)}
                    </td>
                    <td className="num mono">{formatTokens(row.output_tokens)}</td>
                    <td className="num mono">{formatTokens(row.cache_read_tokens)}</td>
                    <td className="num mono">{row.calls}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )
        ) : null}

        {tab === "engagement" ? (
          engRows.length === 0 ? (
            <div className="st-empty-inline">No engagement usage in this window.</div>
          ) : (
            <table className="st-table">
              <thead>
                <tr>
                  <th scope="col">Engagement</th>
                  <th scope="col">Agents</th>
                  <th scope="col" className="num">
                    PRs
                  </th>
                  <SortHeader label="Fresh" col="fresh" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <th scope="col" className="num">
                    % Fresh
                  </th>
                  <SortHeader label="Cache read" col="cache_read" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <SortHeader label="Calls" col="calls" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                </tr>
              </thead>
              <tbody>
                {engRows.map((row) => (
                  <tr key={row.key}>
                    <td>
                      {row.key.startsWith("(") ? (
                        <span className="st-muted">{row.label}</span>
                      ) : (
                        <>
                          <span className="mono st-id">{row.key}</span> {row.label}
                        </>
                      )}
                    </td>
                    <td className="st-muted">{row.key === "(coordinator)" ? trakker : row.agents.join(", ")}</td>
                    <td className="num mono">{row.prs_merged}</td>
                    <td className="num mono">
                      <strong>{formatTokens(row.fresh_tokens)}</strong>
                    </td>
                    <td className="num mono">{formatPct(row.fresh_share)}</td>
                    <td className="num mono">{formatTokens(row.cache_read_tokens)}</td>
                    <td className="num mono">{row.calls}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )
        ) : null}

        {tab === "issue" ? (
          issueRows.length === 0 ? (
            <div className="st-empty-inline">No issue usage in this window.</div>
          ) : (
            <table className="st-table">
              <thead>
                <tr>
                  <th scope="col">Issue</th>
                  <th scope="col">Agents</th>
                  <th scope="col" className="num">
                    PRs
                  </th>
                  <SortHeader label="Fresh" col="fresh" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <th scope="col" className="num">
                    % Fresh
                  </th>
                  <SortHeader label="Cache read" col="cache_read" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                  <SortHeader label="Calls" col="calls" activeCol={sortBy} dir={sortDir} onSort={onSort} />
                </tr>
              </thead>
              <tbody>
                {issueRows.map((row) => (
                  <tr key={row.key}>
                    <td className={row.key.startsWith("(") ? "st-muted" : "mono"}>{row.label}</td>
                    <td className="st-muted">{row.key === "(coordinator)" ? trakker : row.agents.join(", ")}</td>
                    <td className="num mono">{row.prs_merged}</td>
                    <td className="num mono">
                      <strong>{formatTokens(row.fresh_tokens)}</strong>
                    </td>
                    <td className="num mono">{formatPct(row.fresh_share)}</td>
                    <td className="num mono">{formatTokens(row.cache_read_tokens)}</td>
                    <td className="num mono">{row.calls}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )
        ) : null}

        {tab === "day" ? (
          dayRows.length === 0 ? (
            <div className="st-empty-inline">No daily rows in this window.</div>
          ) : (
            <table className="st-table">
              <thead>
                <tr>
                  <th scope="col">Date</th>
                  <th scope="col" className="num">
                    Fresh
                  </th>
                  <th scope="col" className="num">
                    In
                  </th>
                  <th scope="col" className="num">
                    Cache Write
                  </th>
                  <th scope="col" className="num">
                    Out
                  </th>
                  <th scope="col" className="num">
                    Cache Read
                  </th>
                  <th scope="col" className="num">
                    Calls
                  </th>
                  <th scope="col" className="num">
                    {trakker} %
                  </th>
                  <th scope="col" className="num">
                    PRs
                  </th>
                </tr>
              </thead>
              <tbody>
                {dayRows.map((row) => (
                  <tr key={row.key}>
                    <td className="mono">{row.key}</td>
                    <td className="num mono">
                      <strong>{formatTokens(row.fresh_tokens)}</strong>
                    </td>
                    <td className="num mono">{formatTokens(row.input_tokens)}</td>
                    <td className="num mono">{formatTokens(row.cache_write_tokens)}</td>
                    <td className="num mono">{formatTokens(row.output_tokens)}</td>
                    <td className="num mono">{formatTokens(row.cache_read_tokens)}</td>
                    <td className="num mono">{row.calls}</td>
                    <td className="num mono">{formatPct(row.coordinator_share)}</td>
                    <td className="num mono">{row.prs_merged}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )
        ) : null}
      </div>
    </section>
  );
}

function ReviewByModelCard({
  data,
  groupBy,
  onGroupBy,
}: {
  readonly data: StatsResponse;
  readonly groupBy: StatsReviewGroupBy;
  readonly onGroupBy: (next: StatsReviewGroupBy) => void;
}) {
  const rl = data.ops.review_loops;
  const rows: readonly StatsReviewGroupRow[] =
    groupBy === "provider" ? (rl.by_provider ?? []) : (rl.by_model ?? []);
  const reviewerRows: readonly StatsReviewerRow[] = rl.by_reviewer ?? [];

  return (
    <section className="card st-panel st-rev-model" aria-labelledby="st-rev-model-title">
      <div className="st-card-hd">
        <div>
          <h2 id="st-rev-model-title">Codex review rounds by developer</h2>
          <div className="st-legend">
            {groupBy === "reviewer"
              ? "Maestro-run reviews, grouped by reviewer model and effort"
              : "Grouped by implementing worker model"}
          </div>
        </div>
        <div className="st-seg" role="group" aria-label="Review grouping">
          <button
            type="button"
            className={"st-seg-btn" + (groupBy === "model" ? " on" : "")}
            aria-pressed={groupBy === "model"}
            onClick={() => onGroupBy("model")}
          >
            By model
          </button>
          <button
            type="button"
            className={"st-seg-btn" + (groupBy === "provider" ? " on" : "")}
            aria-pressed={groupBy === "provider"}
            onClick={() => onGroupBy("provider")}
          >
            By provider
          </button>
          <button
            type="button"
            className={"st-seg-btn" + (groupBy === "reviewer" ? " on" : "")}
            aria-pressed={groupBy === "reviewer"}
            onClick={() => onGroupBy("reviewer")}
          >
            By reviewer
          </button>
        </div>
      </div>

      {groupBy === "reviewer" ? (
        <ReviewerTable rows={reviewerRows} />
      ) : rows.length === 0 ? (
        <div className="st-empty-inline">No Codex review rounds recorded in this window.</div>
      ) : (
        <div className="st-table-wrap">
          <table className="st-table">
            <thead>
              <tr>
                <th scope="col">{groupBy === "provider" ? "Provider" : "Worker model"}</th>
                <th scope="col" className="num">
                  Avg rounds
                </th>
                <th scope="col" className="num">
                  Reviews
                </th>
                <th scope="col" className="num">
                  Clean R1
                </th>
                <th scope="col" className="num">
                  Hit cap
                </th>
                <th scope="col" className="num">
                  Fixed (avg)
                </th>
                <th scope="col" className="num">
                  Rounds
                </th>
                <th scope="col" className="num">
                  Unfinished
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.key}>
                  <td>
                    <span className={groupBy === "provider" ? "st-name" : "mono st-name"}>{row.label}</span>
                    {groupBy === "model" ? (
                      <span className="st-tag st-tag-prov">{row.provider_label}</span>
                    ) : row.models !== undefined ? (
                      <span className="st-subnote mono">{row.models} {row.models === 1 ? "model" : "models"}</span>
                    ) : null}
                  </td>
                  <td className="num mono">
                    <strong>{row.avg_rounds !== null ? row.avg_rounds.toFixed(2) : "-"}</strong>
                  </td>
                  <td className="num mono">{row.reviews_completed}</td>
                  <td className="num mono">
                    {row.clean_round_1} ({formatPct(row.clean_round_1_share)})
                  </td>
                  <td className="num mono">
                    {row.hit_cap_4} ({formatPct(row.hit_cap_4_share)})
                  </td>
                  <td className="num mono">
                    {row.findings_fixed} ({row.avg_findings_fixed !== null ? row.avg_findings_fixed.toFixed(2) : "-"})
                  </td>
                  <td className="num mono st-muted">{row.rounds_total}</td>
                  <td className="num mono st-muted">{row.unfinished}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

const SEVERITIES = ["P0", "P1", "P2", "P3"] as const;

/** Maestro-run reviews by reviewer model and effort (#737 PR 2); parsed rounds have no reviewer model. */
function ReviewerTable({ rows }: { readonly rows: readonly StatsReviewerRow[] }) {
  if (rows.length === 0) {
    return (
      <div className="st-empty-inline">
        No Maestro-run reviews in this window. Reviews asked for with maestro review request show here.
      </div>
    );
  }
  return (
    <div className="st-table-wrap">
      <table className="st-table">
        <thead>
          <tr>
            <th scope="col">Reviewer model</th>
            <th scope="col">Effort</th>
            <th scope="col" className="num">
              Reviews
            </th>
            <th scope="col" className="num">
              Rounds/review
            </th>
            <th scope="col" className="num">
              Clean R1
            </th>
            <th scope="col" className="num">
              Capped
            </th>
            <th scope="col" className="num">
              Findings P0/P1/P2/P3
            </th>
            <th scope="col" className="num">
              Fixed
            </th>
            <th scope="col" className="num">
              Min/round
            </th>
            <th scope="col" className="num">
              No verdict
            </th>
            <th scope="col" className="num">
              Tokens in/out
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.key}>
              <td>
                <span className="mono st-name">{row.model}</span>
              </td>
              <td className="mono">{row.effort}</td>
              <td className="num mono">
                {row.reviews_completed} of {row.reviews}
              </td>
              <td className="num mono">
                <strong>{row.avg_rounds !== null ? row.avg_rounds.toFixed(2) : "-"}</strong>
              </td>
              <td className="num mono">
                {row.clean_round_1} ({formatPct(row.clean_round_1_share)})
              </td>
              <td className="num mono">
                {row.capped} ({formatPct(row.capped_share)})
              </td>
              <td className="num mono">{SEVERITIES.map((level) => row.findings?.[level] ?? 0).join("/")}</td>
              <td className="num mono">{row.findings_fixed}</td>
              <td className="num mono">
                {row.avg_minutes_per_round !== null ? row.avg_minutes_per_round.toFixed(1) : "-"}
              </td>
              <td className="num mono">
                {row.no_verdict} ({formatPct(row.no_verdict_share)})
              </td>
              <td className="num mono st-muted">
                {row.tokens
                  ? `${formatTokens(row.tokens.input_tokens)}/${formatTokens(row.tokens.output_tokens)}`
                  : "-"}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function OpsCards({ data }: { readonly data: StatsResponse }) {
  const { watch_triage: wt, review_loops: rl, context_tidy: ct, delivery_queue: dq } = data.ops;
  const maestroSource = rl.by_source?.find((row) => row.source === "maestro");
  return (
    <section className="st-ops-grid" aria-label="Operational stats">
      <div className="card st-panel st-op">
        <h3>Watch &amp; Triage Health</h3>
        <dl className="st-kv">
          <div>
            <dt>Total pushes (turn share)</dt>
            <dd className="mono">
              {wt.total_pushes} ({formatPct(wt.turn_push_share)})
            </dd>
          </div>
          <div>
            <dt>Triaged --none vs --item</dt>
            <dd className="mono">
              {wt.triaged_none} ({formatPct(wt.triaged_none_share)}) / {wt.triaged_item}
            </dd>
          </div>
          <div>
            <dt>Filter drop rate (wrong drops)</dt>
            <dd className="mono">
              {formatPct(wt.filter_drop_rate)} ({wt.filter_wrong_drops})
            </dd>
          </div>
          <div>
            <dt>Watch action held / failed</dt>
            <dd className="mono">
              {wt.action_held} / {wt.action_failed}
            </dd>
          </div>
          <div>
            <dt>Median push-to-mark latency</dt>
            <dd className="mono">{formatSeconds(wt.median_push_to_mark_s)}</dd>
          </div>
          {data.ops.filtered && (wt.unattributed_pushes_excluded ?? 0) > 0 ? (
            <div className="st-op-note">
              <dt>Project-wide pushes excluded</dt>
              <dd className="mono">{wt.unattributed_pushes_excluded}</dd>
            </div>
          ) : null}
        </dl>
      </div>

      <div className="card st-panel st-op">
        <h3>Code Review Loops</h3>
        <dl className="st-kv">
          <div>
            <dt>Reviews completed</dt>
            <dd className="mono">{rl.reviews_completed}</dd>
          </div>
          {maestroSource && maestroSource.reviews_completed + maestroSource.rounds_total > 0 ? (
            <div>
              <dt>Maestro-run / parsed</dt>
              <dd className="mono">
                {maestroSource.reviews_completed} / {rl.reviews_completed - maestroSource.reviews_completed}
              </dd>
            </div>
          ) : null}
          <div>
            <dt>Avg rounds per PR</dt>
            <dd className="mono">{rl.avg_rounds !== null ? rl.avg_rounds.toFixed(2) : "-"}</dd>
          </div>
          <div>
            <dt>Clean round 1</dt>
            <dd className="mono">
              {rl.clean_round_1} ({formatPct(rl.clean_round_1_share)})
            </dd>
          </div>
          <div>
            <dt>Hit round cap</dt>
            <dd className="mono">
              {rl.hit_cap_4} ({formatPct(rl.hit_cap_4_share)})
            </dd>
          </div>
          <div>
            <dt>Findings fixed (avg / review)</dt>
            <dd className="mono">
              {rl.findings_fixed ?? 0} (
              {rl.avg_findings_fixed !== null && rl.avg_findings_fixed !== undefined
                ? rl.avg_findings_fixed.toFixed(2)
                : "-"}
              )
            </dd>
          </div>
          <div>
            <dt>Total rounds / unfinished</dt>
            <dd className="mono">
              {rl.rounds_total} / {rl.unfinished}
            </dd>
          </div>
        </dl>
      </div>

      <div className="card st-panel st-op">
        <h3>Context &amp; Tidy</h3>
        <dl className="st-kv">
          <div>
            <dt>/compact count</dt>
            <dd className="mono">{ct.compacts}</dd>
          </div>
          <div>
            <dt>/clear count</dt>
            <dd className="mono">{ct.clears}</dd>
          </div>
          <div>
            <dt>Median context at compaction</dt>
            <dd className="mono">{formatTokens(ct.median_compact_tokens)}</dd>
          </div>
          <div>
            <dt>Tidies held / failed</dt>
            <dd className="mono">
              {ct.tidies_held} / {ct.tidies_failed}
            </dd>
          </div>
          <div>
            <dt>API errors resumed / stuck</dt>
            <dd className="mono">
              {ct.api_errors_resumed} / {ct.api_errors_stuck}
            </dd>
          </div>
        </dl>
      </div>

      <div className="card st-panel st-op">
        <h3>Delivery &amp; Queue Throughput</h3>
        <dl className="st-kv">
          <div>
            <dt>PRs opened / merged / deployed</dt>
            <dd className="mono">
              {dq.train_available ? `${dq.prs_opened} / ${dq.prs_merged} / ${dq.prs_deployed}` : "No train ledger"}
            </dd>
          </div>
          <div>
            <dt>Engagements closed</dt>
            <dd className="mono">{dq.engagements_closed}</dd>
          </div>
          <div>
            <dt>Decisions opened / settled (median)</dt>
            <dd className="mono">
              {dq.items_opened} / {dq.items_settled} ({formatSeconds(dq.median_settle_s)})
            </dd>
          </div>
          <div>
            <dt>Relay success / held or failed</dt>
            <dd className="mono">
              {formatPct(dq.relays_ok_rate)} ({dq.relays_ok} / {dq.relays_held_or_failed})
            </dd>
          </div>
          <div>
            <dt>Clean shutdowns / dead exits</dt>
            <dd className="mono">
              {dq.shutdowns_clean} / {dq.shutdowns_dead}
            </dd>
          </div>
          {data.ops.filtered && (dq.prs_unattributed ?? 0) > 0 ? (
            <div className="st-op-note">
              <dt>Unattributed PRs excluded</dt>
              <dd className="mono">{dq.prs_unattributed}</dd>
            </div>
          ) : null}
        </dl>
      </div>
    </section>
  );
}

export function StatsView() {
  const trakker = useTrakkerName();
  const { statsStore, streamStore } = useAppStores();
  const snap = useSyncExternalStore(statsStore.subscribe, statsStore.getSnapshot);
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);

  useEffect(() => {
    void statsStore.ensureLoaded();
  }, [statsStore]);

  const projectName = snap.data?.project ?? stream.state?.project ?? "this project";
  const data = snap.data;

  const coverageSummary = (() => {
    if (!data) return "";
    const cov = data.coverage;
    const parts: string[] = [`${cov.sessions_with_usage}/${cov.sessions_tracked} sessions`];
    if (cov.sessions_missing_transcript > 0) parts.push(`${cov.sessions_missing_transcript} missing`);
    if (cov.sessions_unreadable > 0) parts.push(`${cov.sessions_unreadable} unreadable`);
    if (cov.unreported_fields.gemini?.includes("cache_write_tokens")) {
      parts.push("agy cache write N/A");
    }
    return parts.join(" · ");
  })();

  const modelChoices = snap.availableModels.filter((m) => {
    if (snap.provider !== "all" && m.provider !== snap.provider) return false;
    if (snap.runtime !== "all" && !m.runtimes.includes(snap.runtime)) return false;
    return true;
  });
  const providerButtons: ReadonlyArray<readonly [StatsProviderFilter, string]> =
    data?.providers?.includes("other") || snap.provider === "other"
      ? [...PROVIDER_OPTIONS, ["other", "Other"]]
      : PROVIDER_OPTIONS;

  return (
    <main id="stats-view" className="stats-main" aria-label="Project token and operational stats">
      <div className="st-wrap">
        <LimitsCard />
        <div className="st-toolbar card">
          <div className="st-filters">
            <div className="st-seg" role="group" aria-label="Time window">
              {WINDOW_OPTIONS.map(([val, label]) => (
                <button
                  key={val}
                  type="button"
                  className={"st-seg-btn" + (snap.days === val ? " on" : "")}
                  aria-pressed={snap.days === val}
                  onClick={() => void statsStore.setDays(val)}
                >
                  {label}
                </button>
              ))}
            </div>
            <div className="st-seg" role="group" aria-label="Runtime filter">
              {RUNTIME_OPTIONS.map(([val, label]) => (
                <button
                  key={val}
                  type="button"
                  className={"st-seg-btn" + (snap.runtime === val ? " on" : "")}
                  aria-pressed={snap.runtime === val}
                  onClick={() => void statsStore.setRuntime(val)}
                >
                  {label}
                </button>
              ))}
            </div>
            <div className="st-seg" role="group" aria-label="Role filter">
              {ROLE_OPTIONS.map(([val, label]) => (
                <button
                  key={val}
                  type="button"
                  className={"st-seg-btn" + (snap.role === val ? " on" : "")}
                  aria-pressed={snap.role === val}
                  onClick={() => void statsStore.setRole(val)}
                >
                  {val === "coordinator" ? trakker : label}
                </button>
              ))}
            </div>
            <div className="st-seg" role="group" aria-label="Provider filter">
              {providerButtons.map(([val, label]) => (
                <button
                  key={val}
                  type="button"
                  className={"st-seg-btn" + (snap.provider === val ? " on" : "")}
                  aria-pressed={snap.provider === val}
                  onClick={() => void statsStore.setProvider(val)}
                >
                  {label}
                </button>
              ))}
            </div>
            <select
              className="st-select mono"
              aria-label="Model filter"
              value={snap.model}
              onChange={(ev) => void statsStore.setModel(ev.target.value)}
            >
              <option value="all">All models</option>
              {snap.model !== "all" && !modelChoices.some((m) => m.id === snap.model) ? (
                <option value={snap.model}>{snap.model}</option>
              ) : null}
              {modelChoices.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.id}
                </option>
              ))}
            </select>
          </div>

          <div className="st-meta-bar">
            {coverageSummary ? <span className="st-cov mono">{coverageSummary}</span> : null}
            <button
              type="button"
              className="st-btn"
              disabled={snap.state === "loading" || snap.refreshing}
              onClick={() => void statsStore.refresh()}
            >
              {snap.refreshing ? "Refreshing..." : "Refresh"}
            </button>
          </div>
        </div>

        {snap.error && data ? (
          <div className="st-alert" role="alert">
            <span>Refresh failed: {snap.error}</span>
            <button type="button" className="st-btn" onClick={() => void statsStore.refresh()}>
              Retry
            </button>
          </div>
        ) : null}

        {snap.state === "loading" && !data ? (
          <div className="card st-state-box" role="status">
            <strong>Loading stats for {projectName}...</strong>
            <p className="st-muted">Reading persisted token buckets and operational metrics from maestro.db.</p>
          </div>
        ) : snap.state === "failed" && !data ? (
          <div className="card st-state-box st-state-err" role="alert">
            <strong>Could not load stats for {projectName}</strong>
            <p>{snap.error ?? "The stats endpoint returned an error."}</p>
            <button type="button" className="st-btn st-btn-pri" onClick={() => void statsStore.refresh()}>
              Retry
            </button>
          </div>
        ) : data ? (
          <>
            {data.totals.calls === 0 ? (
              <div className="card st-state-box">
                <strong>No token usage recorded for {data.project} in this window</strong>
                <p className="st-muted">
                  Run <code>maestro tokens backfill</code> to import existing transcripts, or broaden the time window.
                </p>
                {snap.days !== "all" ||
                snap.runtime !== "all" ||
                snap.role !== "all" ||
                snap.provider !== "all" ||
                snap.model !== "all" ? (
                  <button
                    type="button"
                    className="st-btn st-btn-pri"
                    onClick={() => {
                      void statsStore.setDays("all");
                    }}
                  >
                    Show all time
                  </button>
                ) : null}
              </div>
            ) : null}

            <section className="st-kpi-grid" aria-label="Key token totals">
              <div className="card st-kpi">
                <div className="st-kpi-lbl">Fresh tokens</div>
                <div className="st-kpi-val mono">{formatTokens(data.totals.fresh_tokens)}</div>
                <div className="st-kpi-sub mono">
                  in {formatTokens(data.totals.input_tokens)} · cw {formatTokens(data.totals.cache_write_tokens)} · out{" "}
                  {formatTokens(data.totals.output_tokens)}
                </div>
              </div>
              <div className="card st-kpi">
                <div className="st-kpi-lbl">Cache reads</div>
                <div className="st-kpi-val mono">{formatTokens(data.totals.cache_read_tokens)}</div>
                <div className="st-kpi-sub mono">
                  {formatPct(data.totals.cache_hit_ratio)} cache hit · {data.totals.calls} calls
                </div>
              </div>
              <div className="card st-kpi">
                <div className="st-kpi-lbl">{trakker} share</div>
                <div className="st-kpi-val mono">{formatPct(data.split.coordinator.fresh_share)}</div>
                <div className="st-kpi-sub mono">
                  fresh · {formatPct(data.split.coordinator.cache_read_share)} cache read
                </div>
              </div>
              <div className="card st-kpi">
                <div className="st-kpi-lbl">Output &amp; efficiency</div>
                <div className="st-kpi-val mono">
                  {data.ops.delivery_queue.train_available
                    ? `${data.ops.delivery_queue.prs_merged} PRs`
                    : `${data.ops.delivery_queue.engagements_closed} eng`}
                </div>
                <div className="st-kpi-sub mono">
                  {data.ops.delivery_queue.fresh_tokens_per_pr !== null
                    ? `${formatTokens(data.ops.delivery_queue.fresh_tokens_per_pr)} fresh / PR`
                    : data.ops.delivery_queue.train_available
                      ? "No PRs merged in window"
                      : "No train ledger"}
                </div>
              </div>
            </section>

            <div className="st-mid-grid">
              <DailyTrendCard
                days={data.by_day}
                coordinatorName={trakker}
                metric={snap.chartMetric}
                showTable={snap.showChartTable}
                selectedDay={snap.selectedDay}
                onMetric={(m) => statsStore.setChartMetric(m)}
                onToggleTable={() => statsStore.toggleChartTable()}
                onSelectDay={(d) => statsStore.selectDay(d)}
              />
              <CoordinatorSplitCard data={data} />
            </div>

            <BreakdownTable
              data={data}
              tab={snap.tab}
              sortBy={snap.sortBy}
              sortDir={snap.sortDir}
              expandedAgent={snap.expandedAgent}
              onTab={(t) => statsStore.setTab(t)}
              onSort={(c) => statsStore.setSort(c)}
              onToggleAgent={(k) => statsStore.toggleAgentExpanded(k)}
            />

            <ReviewByModelCard
              data={data}
              groupBy={snap.reviewGroupBy}
              onGroupBy={(g) => statsStore.setReviewGroupBy(g)}
            />

            <OpsCards data={data} />
          </>
        ) : null}
      </div>
    </main>
  );
}
