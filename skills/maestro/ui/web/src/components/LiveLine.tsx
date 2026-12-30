import { useRef, useState, useSyncExternalStore } from "react";
import { liveFetch as formatLiveFetch } from "../lib/format.ts";
import type { LiveEntry, LiveView } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { ForwarderBanner } from "./ForwarderBanner.tsx";
import { NEW_VERSION, SelfUpdateBanner, SelfUpdateOffer } from "./SelfUpdate.tsx";
import { TopBar } from "./TopBar.tsx";
import { TrakkerRestartBanner } from "./TrakkerRestartBanner.tsx";

const LIVE_STATES = new Set(["behind", "ahead", "diverged"]);
const LIVE_NAMED = 3;

interface ParsedLiveEntry {
  readonly commit: string;
  readonly pr: number | null;
  readonly name: string | null;
  readonly subject: string | null;
}

interface ParsedLiveModel {
  readonly words: string;
  readonly fetchWords: string;
  readonly failed: boolean;
  readonly behind: number;
  readonly ahead: number;
  readonly lacks: readonly ParsedLiveEntry[];
  readonly extra: readonly ParsedLiveEntry[];
  readonly checkout: string | null;
}

function liveCount(n: unknown): number | null {
  return typeof n === "number" && Number.isInteger(n) && n >= 0 ? n : null;
}

function liveEntries(list: unknown): ParsedLiveEntry[] {
  if (!Array.isArray(list)) return [];
  const out: ParsedLiveEntry[] = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const raw = item as Partial<LiveEntry>;
    if (typeof raw.commit !== "string") continue;
    out.push({
      commit: raw.commit,
      pr: typeof raw.pr === "number" && Number.isInteger(raw.pr) ? raw.pr : null,
      name: typeof raw.name === "string" && raw.name ? raw.name : null,
      subject: typeof raw.subject === "string" && raw.subject ? raw.subject : null,
    });
  }
  return out;
}

function liveName(entry: ParsedLiveEntry): string {
  if (entry.name) return entry.name;
  return entry.pr !== null ? "#" + entry.pr : entry.commit;
}

function liveNames(entries: readonly ParsedLiveEntry[], count: number): string {
  const shown = entries.slice(0, LIVE_NAMED).map(liveName);
  const more = count - shown.length;
  return shown.join(", ") + (shown.length && more > 0 ? ", +" + more + " more" : "");
}

function parseLiveModel(live: unknown, stateAt: number): ParsedLiveModel | null {
  if (!live || typeof live !== "object") return null;
  const raw = live as Partial<LiveView>;
  const behind = liveCount(raw.behind);
  const ahead = liveCount(raw.ahead);
  if (typeof raw.state !== "string" || !LIVE_STATES.has(raw.state) || behind === null || ahead === null) {
    return null;
  }
  const lacks = liveEntries(raw.lacks);
  const extra = liveEntries(raw.extra);
  let words: string;
  if (raw.state === "behind") {
    const names = liveNames(lacks, behind);
    words = "Live Maestro is " + behind + " behind main" + (names ? ": " + names : "");
  } else if (raw.state === "ahead") {
    const names = liveNames(extra, ahead);
    words = "Live Maestro is " + ahead + " ahead of main" + (names ? ": " + names : "");
  } else {
    const names = liveNames(lacks, behind);
    words =
      "Live Maestro has diverged from main: it lacks " +
      behind +
      (names ? " (" + names + ")" : "") +
      " and has " +
      ahead +
      " of its own";
  }
  const [fetchWords, failed] = formatLiveFetch(raw as LiveView, stateAt);
  const checkout = typeof raw.checkout === "string" && raw.checkout ? raw.checkout : null;
  return { words, fetchWords, failed, behind, ahead, lacks, extra, checkout };
}

function LiveSide({
  heading,
  entries,
  count,
}: {
  readonly heading: string;
  readonly entries: readonly ParsedLiveEntry[];
  readonly count: number;
}) {
  if (!count) return null;
  return (
    <>
      <div className="lh">
        {heading} ({count})
      </div>
      {entries.map((entry, index) => (
        <div
          key={`${entry.commit}-${index}`}
          className="le"
          {...(entry.subject ? { title: entry.subject } : {})}
        >
          {liveName(entry)}
          <span className="lc">{entry.commit}</span>
        </div>
      ))}
      {count > entries.length ? <div className="lf">+{count - entries.length} more not listed</div> : null}
    </>
  );
}

export function LiveHeader() {
  const { streamStore, clockStore, controllerStore } = useAppStores();
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  useSyncExternalStore(clockStore.subscribe, clockStore.getSnapshot);
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);

  const model = parseLiveModel(stream.state?.top?.live, stream.stateAt);
  const { liveUpdate } = ctl;

  const updateEntries: ParsedLiveEntry[] = liveUpdate
    ? liveUpdate.commits.map((c) => ({ commit: c.commit, pr: c.pr, name: null, subject: c.subject }))
    : [];
  // When the release controller offers an Update pinned to a target SHA, drive the banner count and
  // commit list from that controller snapshot so the PR list always matches what Update will deploy.
  const updateWords = liveUpdate
    ? "Live Maestro is " +
      liveUpdate.behind +
      " behind main" +
      (updateEntries.length ? ": " + liveNames(updateEntries, liveUpdate.behind) : "")
    : null;

  const own = stream.state?.self_update ?? null; // #1650: here `maestro update` moves the checkout
  const behind = own
    ? model !== null && model.behind > 0 && own.run?.state !== "running"
    : liveUpdate
    ? liveUpdate.ahead === 0
    : model !== null && stream.state?.top?.live?.state === "behind";
  const [shown, setShown] = useState(false);
  const icon = useRef<HTMLButtonElement>(null);
  // A later spell of drift starts closed, even if the previous one ended while open.
  if (!behind && shown) setShown(false);
  const visible = behind ? shown : model !== null || liveUpdate !== null;
  function toggle() {
    if (shown) {
      controllerStore.disarmLiveUpdate();
      icon.current?.focus();
    }
    setShown(!shown);
  }
  const summaryWords = own ? NEW_VERSION : (updateWords ?? model?.words ?? "");
  const summaryTitle = model
    ? summaryWords + " · " + model.fetchWords
    : summaryWords;

  const armed = Boolean(
    liveUpdate &&
      ctl.liveUpdateArm &&
      ctl.liveUpdateArm.repo === liveUpdate.repo &&
      ctl.liveUpdateArm.sha === liveUpdate.target &&
      ctl.liveUpdateArm.mount === ctl.liveMount,
  );
  const holdOverride = liveUpdate?.holdOverride ?? null;
  const overrideArmed = Boolean(
    holdOverride &&
      ctl.liveUpdateOverrideArm &&
      ctl.liveUpdateOverrideArm.wave === holdOverride.wave &&
      ctl.liveUpdateOverrideArm.pin === holdOverride.pin &&
      ctl.liveUpdateOverrideArm.sha === holdOverride.sha &&
      ctl.liveUpdateOverrideArm.mount === ctl.liveMount,
  );
  const sending = ctl.trainSending === "live-update";
  const targetShort = liveUpdate ? liveUpdate.target.slice(0, 7) : "";
  const overrideShort = holdOverride ? holdOverride.sha.slice(0, 7) : "";
  const isOlderPin = Boolean(liveUpdate && holdOverride && holdOverride.sha !== liveUpdate.target);
  const pinIndex = isOlderPin ? updateEntries.findIndex((entry) => entry.commit === overrideShort) : -1;
  const splitOlderPin = isOlderPin && pinIndex > 0;
  const newerEntries = splitOlderPin ? updateEntries.slice(0, pinIndex) : [];
  const pinEntries = splitOlderPin ? updateEntries.slice(pinIndex) : [];
  const pinCount = splitOlderPin
    ? (holdOverride?.behind ?? Math.max(0, (liveUpdate?.behind ?? 0) - newerEntries.length))
    : 0;
  const newerCount = splitOlderPin ? (holdOverride?.newerBehind ?? newerEntries.length) : 0;

  const banner = (
    <details
      id="live"
      className={"live" + (behind || liveUpdate ? " has-update" : "")}
      hidden={!visible}
      open={behind && shown}
    >
      <summary id="livesum" className="livesum" title={summaryTitle}>
        {behind ? (
          <button id="liveclose" type="button" aria-label="Close update details" onClick={(event) => {
            event.preventDefault();
            toggle();
          }} />
        ) : null}
        {summaryWords ? (
          <>
            <span className="lw">{summaryWords}</span>
            {model ? (
              <>
                <span className="lf">{" · "}</span>
                <span className={model.failed ? "lerr" : "lf"}>{model.fetchWords}</span>
              </>
            ) : null}
          </>
        ) : null}
      </summary>
      <div id="livebody" className="livebody">
        {liveUpdate ? (
          <>
            {splitOlderPin ? (
              <>
                <LiveSide heading={`Deploy now ships (${overrideShort})`} entries={pinEntries} count={pinCount} />
                <LiveSide
                  heading={`Newer on main (not in ${overrideShort})`}
                  entries={newerEntries}
                  count={newerCount}
                />
              </>
            ) : (
              <LiveSide
                heading={isOlderPin ? `Main has, live lacks (through ${targetShort})` : "Main has, live lacks"}
                entries={updateEntries}
                count={liveUpdate.behind}
              />
            )}
            {model ? (
              <>
                <LiveSide heading="Live has, main lacks" entries={model.extra} count={model.ahead} />
                <div className={model.failed ? "lerr" : "lf"}>origin/main: {model.fetchWords}</div>
                <div className="lf">
                  {(model.checkout ? "Checkout " + model.checkout + ". " : "") +
                    "This page shows the last fetch; Maestro fetches when a maestro PR merges, and on text status."}
                </div>
              </>
            ) : null}
          </>
        ) : model ? (
          <>
            <LiveSide heading="Main has, live lacks" entries={model.lacks} count={model.behind} />
            <LiveSide heading="Live has, main lacks" entries={model.extra} count={model.ahead} />
            <div className={model.failed ? "lerr" : "lf"}>origin/main: {model.fetchWords}</div>
            <div className="lf">
              {(model.checkout ? "Checkout " + model.checkout + ". " : "") +
                "This page shows the last fetch; Maestro fetches when a maestro PR merges, and on text status."}
            </div>
          </>
        ) : null}
        {liveUpdate ? (
          <div className="live-act">
            {liveUpdate.canUpdate ? (
              <>
                <button
                  type="button"
                  className={"approve" + (armed ? " armed" : "")}
                  disabled={ctl.writing}
                  onClick={() => controllerStore.liveUpdateTap()}
                >
                  {sending ? "Updating..." : armed ? `Confirm: update to ${targetShort}` : "Update"}
                </button>
                {armed ? (
                  <button
                    type="button"
                    className="abtn"
                    disabled={ctl.writing}
                    onClick={() => controllerStore.disarmLiveUpdate()}
                  >
                    Cancel
                  </button>
                ) : null}
                <span className="lf">
                  Deploys {targetShort} (restarts controllers, page, and forwarders).
                </span>
              </>
            ) : holdOverride ? (
              <>
                <div className="livewhy">{holdOverride.reason}</div>
                {isOlderPin ? (
                  <div className="livewhy">
                    Deploy now ships {overrideShort}; newer commits on main (through {targetShort}) will remain
                    undeployed.
                  </div>
                ) : null}
                <button
                  type="button"
                  className={"approve" + (overrideArmed ? " armed" : "")}
                  disabled={ctl.writing}
                  onClick={() => controllerStore.liveUpdateOverrideTap()}
                >
                  {sending ? "Deploying..." : overrideArmed ? `Confirm: deploy ${overrideShort} now` : "Deploy now"}
                </button>
                {overrideArmed ? (
                  <>
                    <button
                      type="button"
                      className="abtn"
                      disabled={ctl.writing}
                      onClick={() => controllerStore.disarmLiveUpdate()}
                    >
                      Cancel
                    </button>
                    <div className="livewhy">
                      Deploys {overrideShort} now: immediately restarts Maestro page servers and forwarders; busy
                      release controllers keep their old code until their wave closes, then restart (new subprocesses
                      see the updated checkout).
                    </div>
                  </>
                ) : null}
              </>
            ) : liveUpdate.reason ? (
              <div className="livewhy">{liveUpdate.reason}</div>
            ) : null}
            {ctl.liveUpdateNote ? (
              <div className={ctl.liveUpdateNote.bad ? "lerr" : "lf"}>{ctl.liveUpdateNote.text}</div>
            ) : null}
          </div>
        ) : null}
      </div>
    </details>
  );

  return (
    <>
      <TopBar>
        {behind ? (
          <button
            id="updateicon"
            ref={icon}
            className="trainicon s-wait"
            type="button"
            aria-label="Live Maestro update details"
            title={summaryWords}
            aria-controls="live"
            aria-expanded={shown}
            onClick={toggle}
          >
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
              strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M12 16V8m-4 4 4-4 4 4M21 12a9 9 0 1 1-9-9c3 0 6 1.5 8 4m0-5v5h-5" />
            </svg>
          </button>
        ) : null}
      </TopBar>
      <ForwarderBanner />
      <TrakkerRestartBanner />
      <SelfUpdateBanner />
      {own ? behind && shown ? <SelfUpdateOffer canUpdate={own.can_update} /> : null : banner}
    </>
  );
}
