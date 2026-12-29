import { useSyncExternalStore } from "react";
import { knownToDeploy, type ParsedControllerItem } from "../lib/controllerParse.ts";
import { APPROVED_TRAIN_STATES, prStandingOf, trainStateOf } from "../lib/projections.ts";
import { readyFailure, reviewsOf } from "../lib/review.ts";
import { prUrl } from "../lib/urls.ts";
import { offerWasApproved } from "../stores/controllerStore.ts";
import type { StateResponse } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { FoldButton } from "./FoldButton.tsx";
import { carriedText, checkFailedWhy, PrApproveButton, PrApproveNote, PrCaution, PrHold, PrHoldButton, type PrBoxItem } from "./PrBox.tsx";
import { useTrakkerName } from "./TrakkerName.tsx";

type Dev = "building" | "blocked" | "draft" | "reviewing" | "ready";

const TRAIN_SHOWN = new Set(["approved", "waiting", "merging", "merged", "deploying", "deployed", "failed", "held"]);

/** Within a repo, -1 puts the highest PR number first (newest first); 1 flips it to oldest first. */
const PR_NUMBER_ORDER = -1;

function repoAndNumber(ref: string): { repo: string; num: number } {
  const at = ref.lastIndexOf("#");
  const digits = at < 0 ? "" : ref.slice(at + 1);
  return { repo: at < 0 ? ref : ref.slice(0, at), num: /^\d+$/.test(digits) ? Number(digits) : Number.NaN };
}

/** Repo name A to Z, then the PR number as an integer in PR_NUMBER_ORDER; a ref with no number goes last in its repo. */
export function comparePrRefs(a: string, b: string): number {
  const x = repoAndNumber(a);
  const y = repoAndNumber(b);
  const rx = x.repo.toLowerCase();
  const ry = y.repo.toLowerCase();
  if (rx !== ry) return rx < ry ? -1 : 1;
  const xn = Number.isNaN(x.num);
  const yn = Number.isNaN(y.num);
  if (xn || yn) return xn && yn ? (a < b ? -1 : a > b ? 1 : 0) : xn ? 1 : -1;
  return (x.num - y.num) * PR_NUMBER_ORDER;
}

/** Dev status: the ledger's state, and for a PR still open, its newest Maestro review. */
export function devStatusOf(pr: PrBoxItem, state: StateResponse | null | undefined): Dev {
  if (pr.state === "ready" || pr.state === "merged" || pr.state === "deployed") return "ready";
  if (pr.state === "building") return "building";
  if (pr.state === "blocked") return "blocked";
  const newest = reviewsOf(state, pr.ref)[0];
  if (newest?.state === "finished") return "ready";
  if (newest?.state === "open" || newest?.state === "capped") return "reviewing";
  return "draft";
}

/** The line under a PR, from the release controller: in red what stops it, or in grey why a ready PR can't be approved. */
function stopLine(
  pr: PrBoxItem,
  ctl: ParsedControllerItem | null,
  ts: string | null | undefined,
  dev: Dev,
): { text: string; bad: boolean; title?: string | undefined } | null {
  if (!ctl) return null;
  if ((ts === "held" || ts === "failed") && ctl.holdReason) return { text: ctl.holdReason, bad: true };
  if (!ctl.canApprove && /^(full run not finished at|review) /.test(ctl.reason ?? "")) {
    return { text: ctl.reason ?? "", bad: false };
  }
  if (ctl.checkFailed && ts !== "merged" && ts !== "deploying" && ts !== "deployed") {
    const c = ctl.checkFailed;
    const title = c.log ? "the check's full log: " + c.log : undefined;
    return { text: "check failed at " + c.head.slice(0, 7) + checkFailedWhy(c), bad: true, title };
  }
  if (ctl.reason === "GitHub status is unknown") return { text: ctl.reason, bad: true };
  if (dev === "ready" && (!ts || ts === "none") && !ctl.canApprove && ctl.reason && ctl.reason !== "it is " + pr.state) {
    return { text: ctl.reason, bad: false };
  }
  return null;
}

function WrenchIcon() {
  return (
    <svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" aria-hidden="true">
      <path d="M10.6 1.9a3.4 3.4 0 0 0-3.2 4.5L2.2 11.6a1.4 1.4 0 0 0 2 2l5.2-5.2a3.4 3.4 0 0 0 4.5-3.2l-2 2-1.9-.4-.4-1.9z" />
    </svg>
  );
}

function TrainGlyph() {
  return (
    <svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" aria-hidden="true">
      <rect x="3.5" y="1.5" width="9" height="10" rx="2" />
      <path d="M3.5 6.5h9M5.6 11.5 4 14.5m6.4-3 1.6 3" />
      <circle cx="6" cy="9" r=".5" fill="currentColor" />
      <circle cx="10" cy="9" r=".5" fill="currentColor" />
    </svg>
  );
}

function PrRow({ pr, stateNow }: { readonly pr: PrBoxItem; readonly stateNow: StateResponse | null | undefined }) {
  const trakker = useTrakkerName();
  const { controllerStore, overlayStore } = useAppStores();
  const snap = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const ctlNow = snap.controller;
  const ctl = ctlNow.ok ? (ctlNow.items.get(pr.ref) ?? null) : null;
  // #1089: a PR the train can't take shows held, and why in red, by the left pane chip's own rule.
  const standing = prStandingOf(pr, ctlNow, stateNow);
  const stuck = standing.stuck;
  const held = standing.group === "held" && ctl?.hold ? ctl.hold : null;
  const ts = stuck || held ? "held" : trainStateOf(pr, ctlNow);
  const dev = devStatusOf(pr, stateNow);
  const stop = stuck ? { text: stuck, bad: true, title: undefined } : stopLine(pr, ctl, ts, dev);
  const carriedCue =
    standing.group === "approved" && ts && APPROVED_TRAIN_STATES.has(ts) ? carriedText(ctl) : null;
  const failedWaveCue =
    standing.group === "approved" &&
    ts === "approved" &&
    ctlNow.ok &&
    ctlNow.train?.state === "failed" &&
    ctlNow.train.wave !== null &&
    !ctlNow.train.items.includes(pr.ref)
      ? "waiting on failed wave " + String(ctlNow.train.wave)
      : null;
  const mergesOnly = ctlNow.ok && ctlNow.request?.mergesOnly === true;
  const trainLabel = knownToDeploy(ctlNow) ? "deploy status" : "train status";
  const canApprove = Boolean(ctl && ctl.canApprove && !offerWasApproved(snap.approvedOffers, ctl));
  const newest = reviewsOf(stateNow, pr.ref)[0];
  const notMarked = newest ? readyFailure(newest) : null;
  const checking = ctlNow.ok && ctlNow.train?.checking?.items.includes(pr.ref) ? ctlNow.train.checking : null;
  const info = {
    ref: pr.ref,
    title: ctl?.title || pr.title || null,
    titlePlaceholder: !ctl?.title && pr.title_placeholder === true,
    url: ctl?.url || prUrl(pr.url),
    body: ctl?.body || (typeof pr.body === "string" && pr.body.trim() ? pr.body : null),
  };
  return (
    <li className="pritem">
      <button className="prref" type="button" onClick={() => overlayStore.openPrPop(info)}>
        {pr.ref}
      </button>
      {info.title ? <div className="prtitle">{info.title}</div> : null}
      <div className="prsts">
        <span className={"prchip dev d-" + dev} title="dev status">
          <WrenchIcon />
          <span className="sr-only">dev status: </span>
          {dev}
        </span>
        {canApprove && ctl ? (
          <PrApproveButton
            refName={pr.ref}
            head={ctl.head}
            armed={snap.approveArm !== null && snap.approveArm.item === pr.ref}
            approving={snap.approving === pr.ref}
            disabled={snap.writing || snap.refreshWaits.has(pr.ref)}
            mergesOnly={mergesOnly}
            onTap={() => controllerStore.approveTap(pr.ref)}
          />
        ) : null}
        {ts && TRAIN_SHOWN.has(ts) ? (
          <span className={"prchip tstate t-" + ts} title={trainLabel}>
            <TrainGlyph />
            <span className="sr-only">{trainLabel + ": "}</span>
            {ts}
          </span>
        ) : null}
        {ctl && !ctl.hold && ctl.state === "ready" && (ts === "approved" || ts === "waiting") ? (
          <PrHoldButton
            key={snap.mount}
            refName={pr.ref}
            sending={snap.holding === pr.ref}
            disabled={snap.writing}
            onHold={(reason) => controllerStore.holdPr(pr.ref, reason)}
          />
        ) : null}
      </div>
      {stop ? <div className={"prstop" + (stop.bad ? " bad" : "")} title={stop.title}>
          {stop.text}
        </div> : null}
      {carriedCue ? <div className="prstop">{carriedCue}</div> : null}
      {failedWaveCue ? <div className="prstop">{failedWaveCue}</div> : null}
      {notMarked ? <div className="prstop">{notMarked}</div> : null}
      {ctl?.shipWhenReady?.fired ? <div className="prstop">approved by you, via {trakker}</div> : null}
      {checking ? <div className="prstop prchecking">{"checking " + checking.items.join(", ")}</div> : null}
      <PrCaution caution={ctl ? ctl.caution : null} />
      <PrHold
        refName={pr.ref}
        hold={ctl ? ctl.hold : null}
        carried={carriedText(ctl)}
        armed={snap.liftArm?.item === pr.ref}
        lifting={snap.lifting === pr.ref}
        disabled={snap.writing}
        onTap={() => controllerStore.liftTap(pr.ref)}
      />
      <PrApproveNote note={snap.approveNotes.get(pr.ref)} />
    </li>
  );
}

/** The PRs, with the deployed ones under a collapsed "Deployed · N" fold below the rest; deployedFoldKey keeps it open
 * or closed across renders. */
export function PrList({ prs, deployedFoldKey }: { readonly prs: readonly PrBoxItem[]; readonly deployedFoldKey: string }) {
  const { streamStore, controllerStore } = useAppStores();
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const ctlNow = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot).controller;
  const sorted = [...prs].sort((a, b) => comparePrRefs(a.ref, b.ref));
  const deployed = sorted.filter((pr) => trainStateOf(pr, ctlNow) === "deployed");
  const rest = sorted.filter((pr) => !deployed.includes(pr));
  const list = (some: readonly PrBoxItem[]) => (
    <ul className="prlist">
      {some.map((pr) => (
        <PrRow key={pr.ref} pr={pr} stateNow={stream.state} />
      ))}
    </ul>
  );
  return (
    <>
      {rest.length > 0 ? list(rest) : null}
      {deployed.length > 0 ? (
        <div className="deployed">
          <FoldButton title={"Deployed · " + deployed.length} foldKey={deployedFoldKey} startsOpen={false}>
            {list(deployed)}
          </FoldButton>
        </div>
      ) : null}
    </>
  );
}
