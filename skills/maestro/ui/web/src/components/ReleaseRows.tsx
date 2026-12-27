import { useSyncExternalStore } from "react";
import {
  releaseActions,
  releaseKey,
  type ParsedRelease,
  type ParsedReleasePr,
  type ReleaseAction,
  type ReleaseState,
} from "../lib/controllerParse.ts";
import { span } from "../lib/format.ts";
import type { ControllerSnapshot } from "../stores/controllerStore.ts";
import { useAppStores } from "./AppContext.tsx";

const STATES: Readonly<Record<ReleaseState, { readonly pill: string; readonly words: string }>> = {
  failed: { pill: "s-blocked", words: "Failed" },
  "no-answer": { pill: "s-dead", words: "No recent answer" },
  working: { pill: "s-work", words: "Working" },
  quiet: { pill: "s-dead", words: "Quiet" },
};

const HOLD_WORDS = { held: "Deploys held", holding: "Hold sent", releasing: "Release sent", off: null } as const;

/** Worst first. */
const ORDER: readonly ReleaseState[] = ["failed", "no-answer", "working", "quiet"];

/** The worst state of any repo, and the icon's words for it: the tooltip and the screen reader's label only. */
export function releasesAtAGlance(rows: readonly ParsedRelease[]): { readonly state: ReleaseState; readonly label: string } {
  const state = ORDER.find((s) => rows.some((row) => row.state === s)) ?? "quiet";
  const repos = rows.filter((row) => row.state === state).map((row) => row.repo).join(", ");
  const words =
    state === "quiet" ? "all quiet" : state === "no-answer" ? "no recent answer from " + repos : repos + " " + state;
  return { state, label: "Releases: " + words };
}

/** Whether the old train's strip has something to show. */
export function oldTrainShows(ctl: ControllerSnapshot): boolean {
  return ctl.controller.train !== null || ctl.controller.stranded !== null || ctl.trainNote !== null;
}

function ago(at: number): string {
  return span((Date.now() - at) / 1000) + " ago";
}

function Log({ log }: { readonly log: string | null }) {
  if (!log) return null;
  return (
    <>
      {" · "}
      {log.startsWith("https://") ? (
        <a href={log} target="_blank" rel="noopener noreferrer">
          log
        </a>
      ) : (
        "log: " + log
      )}
    </>
  );
}

function stateWords(entry: { readonly state: string; readonly detail: string | null; readonly reason: string | null }): string {
  if (entry.reason) return entry.state + ": " + entry.reason;
  return entry.state + (entry.detail ? ", " + entry.detail : "");
}

function TapButton({ action, label, sentence }: { readonly action: ReleaseAction; readonly label: string; readonly sentence: string }) {
  const { controllerStore } = useAppStores();
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const key = releaseKey(action);
  const armed = ctl.releaseArm?.key === key;
  const sending = ctl.releaseSending === key;
  return (
    <button
      className={"approve short" + (action.route === "try-again" ? "" : " plain") + (armed ? " armed" : "")}
      type="button"
      disabled={ctl.writing}
      onClick={() => controllerStore.releaseTap(action)}
      title={armed ? "Confirm: " + sentence : undefined}
      aria-label={sending ? "Sending: " + sentence : armed ? "Confirm: " + sentence : label + ": " + sentence}
      data-size={label}
    >
      <span className="lab">{sending ? "Sending…" : armed ? "Confirm" : label}</span>
    </button>
  );
}

function PrLine({ repo, pr, action }: { readonly repo: string; readonly pr: ParsedReleasePr; readonly action: ReleaseAction | undefined }) {
  return (
    <div className="relpr">
      <span className={pr.state === "failed" ? "bad" : undefined}>
        <b>{"#" + pr.pr}</b>
        {" " + stateWords(pr) + (pr.state === "merged" && pr.since !== null ? " " + ago(pr.since) : "")}
        <Log log={pr.log} />
      </span>
      {action ? <TapButton action={action} label="Try again" sentence={"try " + repo + "#" + pr.pr + " again"} /> : null}
    </div>
  );
}

function ReleaseRow({ row, failure }: { readonly row: ParsedRelease; readonly failure: string | null }) {
  const { repo, deploy, hold } = row;
  const actions = releaseActions(row);
  const look = STATES[row.state];
  const holds = actions.hold?.body.on === true;
  const holdWords = hold ? HOLD_WORDS[hold] : null;
  return (
    <div className="relrow">
      <div className="relhd">
        <b className="relname">{repo}</b>
        <span className={"pill " + look.pill}>
          <span className="dot" />
          {look.words}
        </span>
        {holdWords ? <span className="relheld">{holdWords}</span> : null}
        {actions.hold ? (
          <span className="relhold">
            <TapButton
              action={actions.hold}
              label={holds ? "Hold deploys" : "Release"}
              sentence={(holds ? "hold " : "release ") + repo + "'s deploys"}
            />
          </span>
        ) : null}
      </div>
      {row.late ? (
        <div className="relline m">
          {(row.answeredAt === null ? "No good answer yet." : "Last good answer " + ago(row.answeredAt) + ".") +
            (row.problem ? " The newer one was refused: " + row.problem : "")}
        </div>
      ) : null}
      {deploy || row.refused ? (
        <div className="relline">
          <span className="relkey">Latest deploy</span>
          <div className="relprs">
            {deploy ? (
              <div className="relpr">
                <span className={deploy.state === "failed" || deploy.state === "unknown" ? "bad" : undefined}>
                  {stateWords(deploy)}
                  <Log log={deploy.log} />
                </span>
                {actions.retry ? (
                  <TapButton action={actions.retry} label="Try again" sentence={"try " + repo + "'s deploy again"} />
                ) : null}
              </div>
            ) : null}
            {row.refused ? <div className="bad">{repo + " refused the last request: " + row.refused}</div> : null}
          </div>
        </div>
      ) : null}
      {row.prs.length > 0 ? (
        <div className="relline">
          <span className="relkey">Not live yet</span>
          <div className="relprs">
            {row.prs.map((pr) => (
              <PrLine key={pr.pr} repo={repo} pr={pr} action={actions.prs.get(pr.pr)} />
            ))}
            {actions.request ? (
              <div>
                <TapButton action={actions.request} label="Request deploy" sentence={"deploy " + repo + "'s merged work"} />
              </div>
            ) : null}
          </div>
        </div>
      ) : null}
      {failure ? (
        <div className="apnote bad" role="alert">
          {failure}
        </div>
      ) : null}
    </div>
  );
}

/** The repos that release with their own command (#1591), one row each, above the old train's strip. */
export function ReleaseRows() {
  const { controllerStore } = useAppStores();
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const rows = ctl.controller.releases;
  if (!ctl.trainShown || rows.length === 0) return null;
  return (
    <>
      <section id="releases" className="releases" aria-label="Releases">
        <div className="lbl">Releases</div>
        {rows.map((row) => (
          <ReleaseRow
            key={row.repo}
            row={row}
            failure={ctl.releaseFailure?.repo === row.repo ? ctl.releaseFailure.text : null}
          />
        ))}
      </section>
      {oldTrainShows(ctl) ? <div className="oldtrain">Old train</div> : null}
    </>
  );
}
