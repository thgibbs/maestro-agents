import { useSyncExternalStore } from "react";
import { span } from "../lib/format.ts";
import { LIMIT_TOOLS, type LimitAsks } from "../stores/statsStore.ts";
import type { LimitRow, LimitWindow } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";

/** #1295: the history line spans the last seven days, one point per hour the watch read. */
const HISTORY_HOURS = 7 * 24;
const DAY_MS = 24 * 3600 * 1000;

/** #1688: the rows to refresh before any reading, when the page's state has none. */
const TOOLS: readonly LimitRow[] = LIMIT_TOOLS.map(([tool, label]) => ({ tool, label, windows: [], history: [] }));
const SPARK_W = 168;
const SPARK_H = 36;

function resetWords(iso: string): string {
  const when = new Date(iso);
  if (Number.isNaN(when.getTime())) return "";
  return (
    "resets " +
    when.toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" })
  );
}

/** #1402: with a live weekly window the line spans that week, from resets_at minus seven days to resets_at, and
 * carries one mark a day at the even pace: day k of 7 at k/7 of 100%. Above the marks is ahead of pace, below behind.
 * Without one it spans the last seven days of history, unmarked. */
function Sparkline({ row, weekly, hotAt }: {
  readonly row: LimitRow;
  readonly weekly: LimitWindow | undefined;
  readonly hotAt: number;
}) {
  const resets = weekly && !weekly.reset ? Date.parse(weekly.resets_at) : NaN;
  const paced = !Number.isNaN(resets);
  const last = row.history.length ? Date.parse(row.history[row.history.length - 1]!.hour) : NaN;
  const end = paced ? resets : last;
  const start = paced ? resets - 7 * DAY_MS : last - HISTORY_HOURS * 3600 * 1000;
  const shown = row.history.filter((p) => Date.parse(p.hour) >= start);
  if (!paced && shown.length < 2) return null;
  const x = (ms: number) => ((ms - start) / (end - start)) * SPARK_W;
  const y = (used: number) => SPARK_H - (Math.min(used, 100) / 100) * SPARK_H;
  const points = shown.map((p) => `${x(Date.parse(p.hour)).toFixed(1)},${y(p.used).toFixed(1)}`).join(" ");
  const marks = paced ? [0, 1, 2, 3, 4, 5, 6, 7].map((k) => ({ x: (k / 7) * SPARK_W, y: y((k / 7) * 100) })) : [];
  return (
    <svg
      className="lim-spark"
      viewBox={`0 0 ${SPARK_W} ${SPARK_H}`}
      preserveAspectRatio="none"
      role="img"
      aria-label={paced
        ? `${row.label} weekly use since the reset, against an even pace marked each day`
        : `${row.label} weekly use over the last 7 days`}
    >
      <line className="lim-spark-hot" x1={0} x2={SPARK_W} y1={y(hotAt)} y2={y(hotAt)} />
      {marks.map((m, k) => (
        <line key={k} className="lim-spark-pace" x1={m.x.toFixed(1)} x2={m.x.toFixed(1)} y1={m.y.toFixed(1)}
          y2={m.y.toFixed(1)} />
      ))}
      {shown.length >= 2 ? <polyline className="lim-spark-line" points={points} /> : null}
    </svg>
  );
}

function Weekly({ row, window }: { readonly row: LimitRow; readonly window: LimitWindow }) {
  if (window.reset) {
    return <div className="lim-weekly"><span className="lim-pct">Weekly reset</span></div>;
  }
  const used = window.used ?? 0;
  return (
    <div className="lim-weekly">
      <div
        className={"lim-bar" + (window.hot ? " hot" : "")}
        role="meter"
        aria-label={`${row.label} weekly limit used`}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={used}
      >
        <span className="lim-fill" style={{ width: `${Math.min(used, 100)}%` }} />
      </div>
      <span className={"lim-pct mono" + (window.hot ? " hot" : "")}>{Math.round(used)}%</span>
    </div>
  );
}

/** How old a reading is, counted from seen_at on the page's own clock (v259 r2 f2): `5m`, `2h 30m`. */
function ageOf(window: LimitWindow, nowMs: number): string {
  const seen = Date.parse(window.seen_at);
  return Number.isNaN(seen) ? "?" : span((nowMs - seen) / 1000);
}

/** The line under the bar: each live window's reset, and how old the readings are. Windows read at different times
 * each say their own age (v259 r2 f3); otherwise one age closes the line. */
function subLine(weekly: LimitWindow | undefined, hours: LimitWindow | undefined, nowMs: number): string {
  const live = [weekly, hours].filter((w): w is LimitWindow => !!w && !w.reset);
  const ages = live.map((w) => ageOf(w, nowMs));
  const each = ages.length === 2 && ages[0] !== ages[1];
  const parts: string[] = [];
  if (weekly && !weekly.reset) parts.push(resetWords(weekly.resets_at) + (each ? ", as of " + ageOf(weekly, nowMs) + " ago" : ""));
  if (hours) {
    parts.push(hours.reset
      ? "5-hour reset"
      : `5-hour ${Math.round(hours.used ?? 0)}%, ${resetWords(hours.resets_at)}` +
        (each ? ", as of " + ageOf(hours, nowMs) + " ago" : ""));
  }
  const newest = live[0] ?? weekly ?? hours;
  if (!each && newest) parts.push("as of " + ageOf(newest, nowMs) + " ago");
  return parts.join(" · ");
}

function Row({ row, hotAt, ask }: {
  readonly row: LimitRow;
  readonly hotAt: number;
  readonly ask: LimitAsks[string] | undefined;
}) {
  const { clockStore } = useAppStores();
  useSyncExternalStore(clockStore.subscribe, clockStore.getSnapshot);  // the ages count on with the page's clock
  const weekly = row.windows.find((w) => w.name === "seven_day");
  const hours = row.windows.find((w) => w.name === "five_hour");
  const newest = weekly ?? hours;
  const hoursHot = !!hours && hours.hot;
  return (
    <div className="lim-row" role="group" aria-label={row.label} aria-busy={!!ask?.asking}>
      <div className="lim-name">
        {row.label}
        {ask?.asking ? <span className="lim-ask st-muted">Refreshing…</span> : null}
        {ask?.problem ? <span className="lim-ask lim-problem" role="status">Not refreshed: {ask.problem}</span> : null}
      </div>
      {newest ? (
        <>
          <div className="lim-main">
            {weekly ? <Weekly row={row} window={weekly} /> : <div className="lim-weekly st-muted">No weekly reading</div>}
            <div className={"lim-sub st-muted" + (hoursHot ? " hours-hot" : "")}>
              {subLine(weekly, hours, Date.now())}
            </div>
          </div>
          <Sparkline row={row} weekly={weekly} hotAt={hotAt} />
        </>
      ) : (
        <div className="lim-main st-muted">No reading yet</div>
      )}
    </div>
  );
}

export function LimitsCard() {
  const { statsStore, streamStore } = useAppStores();
  const asks = useSyncExternalStore(statsStore.subscribe, statsStore.getSnapshot).limitAsks;
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const state = stream.state;
  if (!state?.loaded) return null;
  const limits = state.limits ?? null;
  const asking = Object.values(asks).some((ask) => ask.asking);
  const rows = limits?.rows ?? (Object.keys(asks).length ? TOOLS : null);

  return (
    <section className="card st-panel lim-card" aria-label="Usage limits">
      <div className="st-card-hd">
        <h2>Limits</h2>
        <span className="st-muted lim-note">
          {limits ? `Highlighted at ${limits.hot_at}% · one point an hour · dots: an even week's pace` : null}
        </span>
        <button type="button" className="st-btn lim-refresh" disabled={asking} onClick={() => statsStore.refreshLimits()}>
          {asking ? "Refreshing…" : "Refresh"}
        </button>
      </div>
      {rows ? (
        rows.map((row) => <Row key={row.tool} row={row} hotAt={limits?.hot_at ?? 100} ask={asks[row.tool]} />)
      ) : (
        <p className="st-muted lim-empty">
          No usage readings yet. Claude Code&apos;s come from Maestro&apos;s status line once <code>maestro setup</code>{" "}
          has run and a session replies; Codex&apos;s from its session logs. Refresh asks each tool now.
        </p>
      )}
    </section>
  );
}
