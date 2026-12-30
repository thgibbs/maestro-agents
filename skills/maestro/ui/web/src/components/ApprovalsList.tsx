import { useSyncExternalStore } from "react";
import type { ParsedControllerItem, ParsedProductionWrite } from "../lib/controllerParse.ts";
import { writeWindow } from "../lib/format.ts";
import { APPROVED_TRAIN_STATES } from "../lib/projections.ts";
import { prUrl } from "../lib/urls.ts";
import { offerWasApproved, type ApproveFailure, type ControllerSnapshot } from "../stores/controllerStore.ts";
import { NO_EVENT_SOURCE_TEXT } from "../stores/streamStore.ts";
import type { PrChip, StateResponse } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { approvalKeys, useMarkSeen } from "./topMarker.ts";
import { carriedText, PrApproveButton, PrApproveNote, PrCaution, PrCheckFailed, PrHold } from "./PrBox.tsx";

interface PrContext {
  readonly owner: string | null;
  readonly pr: PrChip | null;
}

function indexPrContext(state: StateResponse | null): Map<string, PrContext> {
  const map = new Map<string, PrContext>();
  if (!state) return map;
  for (const row of state.agents) {
    if ("other" in row && row.other) continue;
    const prs = row.working_on?.prs ?? [];
    for (const pr of prs) {
      if (!map.has(pr.ref)) {
        map.set(pr.ref, { owner: row.nickname || null, pr });
      }
    }
  }
  return map;
}

function describeApprovalPr(it: ParsedControllerItem, ctx: PrContext | undefined) {
  const pr = ctx?.pr;
  return {
    ref: it.item,
    title: it.title || pr?.title || null,
    url: it.url || prUrl(pr?.url),
    body: it.body || (typeof pr?.body === "string" && pr.body.trim() ? pr.body : null),
  };
}

export function isControllerLoading(why: string): boolean {
  return why === "release controller not read yet" || why.startsWith("reading the release controller");
}

/** What the Approvals view lists as waiting on the owner: proposed writes plus approvable PRs. */
export function waitingApprovals(ctl: ControllerSnapshot): {
  readonly waitingWrites: readonly ParsedProductionWrite[];
  readonly readyPrs: readonly ParsedControllerItem[];
  readonly actionablePrs: readonly ParsedControllerItem[];
  /** #505: approved PRs held by Trakker or the owner, each with the owner's Merge anyway. */
  readonly heldPrs: readonly ParsedControllerItem[];
} {
  const waitingWrites = ctl.writesRead.filter((w) => w.state === "proposed");
  const readyPrs = ctl.controller.ok
    ? Array.from(ctl.controller.items.values()).filter(
        (it) => it.canApprove && !offerWasApproved(ctl.approvedOffers, it),
      )
    : [];
  const actionablePrs = readyPrs.filter(
    (it) => it.item !== ctl.approving && !ctl.refreshWaits.has(it.item),
  );
  const heldPrs = ctl.controller.ok
    ? Array.from(ctl.controller.items.values()).filter((it) => it.hold && APPROVED_TRAIN_STATES.has(it.trainState))
    : [];
  return { waitingWrites, readyPrs, actionablePrs, heldPrs };
}

/** Label for the Approvals view in the left-pane picker: plain "Approvals" at 0 or when loading/unavailable. */
export function approvalsLabel(ctl: ControllerSnapshot): string {
  if (!ctl.controller.ok) return "Approvals";
  const { waitingWrites, actionablePrs } = waitingApprovals(ctl);
  const count = waitingWrites.length + actionablePrs.length;
  return count > 0 ? "Approvals (" + count + ")" : "Approvals";
}

function FailureRows({
  failures,
  items,
  onDismiss,
}: {
  readonly failures: ReadonlyArray<readonly [string, ApproveFailure]>;
  readonly items: ReadonlyMap<string, ParsedControllerItem>;
  readonly onDismiss: (ref: string) => void;
}) {
  if (failures.length === 0) return null;
  return (
    <>
      {failures.map(([ref, failure]) => {
        const reason = items.get(ref)?.reason ?? failure.reason;
        return (
          <div key={"note-" + ref} className="aprow apfail">
            <div className="aptop">
              <div className="aptitle">
                <b>{ref}</b>
              </div>
              <button
                className="wdismiss"
                type="button"
                aria-label={"Dismiss feedback for " + ref}
                onClick={() => onDismiss(ref)}
              >
                Dismiss
              </button>
            </div>
            {reason ? <div className="apreason">{reason}</div> : null}
            <div className="apnote bad" role="alert">
              {failure.text}
            </div>
          </div>
        );
      })}
    </>
  );
}

export function ApprovalsList({ state }: { readonly state: StateResponse | null }) {
  const { streamStore, controllerStore, overlayStore } = useAppStores();
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  useMarkSeen("drawer", approvalKeys(ctl, "readyPrs"));

  if (!ctl.controller.ok && isControllerLoading(ctl.controller.why)) {
    if (stream.state === null && (stream.downVisible || stream.unsupported)) {
      return (
        <div className="ag aperr" role="alert">
          {"Couldn't load approvals: " +
            (stream.unsupported ? NO_EVENT_SOURCE_TEXT : "lost connection to Maestro.")}
        </div>
      );
    }
    return (
      <div className="ag empty" role="status">
        Loading approvals…
      </div>
    );
  }

  const { waitingWrites, readyPrs, actionablePrs, heldPrs } = waitingApprovals(ctl);

  if (!ctl.controller.ok) {
    const reason =
      ctl.controller.why === "loopback page" ? ctl.controller.line : ctl.controller.why;
    const failures = Array.from(ctl.approveFailures.entries());
    return (
      <>
        <div className="ag aperr" role="alert">
          {"Couldn't load approvals: " + reason}
        </div>
        <FailureRows
          failures={failures}
          items={ctl.controller.items}
          onDismiss={(ref) => controllerStore.dismissApproveFailure(ref)}
        />
        {waitingWrites.length > 0 ? (
          <>
            <div className="apsechd">{"Production writes · " + waitingWrites.length}</div>
            {waitingWrites.map((w) => {
              const meta = [writeWindow(w.startAt, w.endAt), w.ref, w.expiresAt ? "expires " + w.expiresAt : null]
                .filter(Boolean)
                .join(" · ");
              return (
                <div key={w.id} className="aprow apwrite">
                  <div className="aptop">
                    <div className="apinfo">
                      <div className="aptitle">
                        <span className="wid">{"Write " + w.id}</span>
                        {w.proposer ? <span className="apby">{" · " + w.proposer}</span> : null}
                      </div>
                      {w.why ? <div className="apsub">{w.why}</div> : null}
                      {meta ? <div className="apmeta">{meta}</div> : null}
                    </div>
                    <button
                      className="wview"
                      type="button"
                      onClick={() => controllerStore.openWrite(w.id)}
                    >
                      View
                    </button>
                  </div>
                  {ctl.writeNote?.id === w.id ? (
                    <div
                      className={"apnote" + (ctl.writeNote.bad ? " bad" : "")}
                      role={ctl.writeNote.bad ? "alert" : "status"}
                    >
                      {ctl.writeNote.text}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </>
        ) : null}
      </>
    );
  }

  const readyRefs = new Set(readyPrs.map((it) => it.item));
  const failures = Array.from(ctl.approveFailures.entries()).filter(([ref]) => !readyRefs.has(ref));
  const pendingRefreshes = Array.from(ctl.refreshWaits.keys()).filter((ref) => !readyRefs.has(ref));
  const halted = ctl.controller.halted;
  const unlisted = ctl.controller.writesUnlisted;

  if (
    !halted &&
    waitingWrites.length === 0 &&
    unlisted === 0 &&
    readyPrs.length === 0 &&
    heldPrs.length === 0 &&
    failures.length === 0 &&
    pendingRefreshes.length === 0
  ) {
    return <div className="ag empty">Nothing waiting for approval.</div>;
  }

  const prIndex = indexPrContext(state);

  return (
    <>
      {halted ? (
        <div className="ag aperr" role="alert">
          {"Couldn't load PR approvals (controller halted): " + halted}
        </div>
      ) : null}
      <FailureRows
        failures={failures}
        items={ctl.controller.items}
        onDismiss={(ref) => controllerStore.dismissApproveFailure(ref)}
      />
      {pendingRefreshes.map((ref) => (
        <div key={"refresh-" + ref} id={"approval-" + ref} tabIndex={-1} className="aprow appr">
          <div className="aptitle">
            <b>{ref}</b>
          </div>
          <div className="apnote" role="status">
            {ctl.approveNotes.get(ref)?.text ?? "Refreshing from GitHub…"}
          </div>
        </div>
      ))}
      {waitingWrites.length > 0 || unlisted > 0 ? (
        <>
          <div className="apsechd">{"Production writes · " + waitingWrites.length}</div>
          {waitingWrites.map((w) => {
            const meta = [writeWindow(w.startAt, w.endAt), w.ref, w.expiresAt ? "expires " + w.expiresAt : null]
              .filter(Boolean)
              .join(" · ");
            return (
              <div key={w.id} className="aprow apwrite">
                <div className="aptop">
                  <div className="apinfo">
                    <div className="aptitle">
                      <span className="wid">{"Write " + w.id}</span>
                      {w.proposer ? <span className="apby">{" · " + w.proposer}</span> : null}
                    </div>
                    {w.why ? <div className="apsub">{w.why}</div> : null}
                    {meta ? <div className="apmeta">{meta}</div> : null}
                  </div>
                  <button
                    className="wview"
                    type="button"
                    onClick={() => controllerStore.openWrite(w.id)}
                  >
                    View
                  </button>
                </div>
                {ctl.writeNote?.id === w.id ? (
                  <div
                    className={"apnote" + (ctl.writeNote.bad ? " bad" : "")}
                    role={ctl.writeNote.bad ? "alert" : "status"}
                  >
                    {ctl.writeNote.text}
                  </div>
                ) : null}
              </div>
            );
          })}
          {unlisted > 0 ? (
            <div className="aprow apwrite apmore" role="status">
              {unlisted === 1
                ? "1 more open write isn't listed: it shows here once a listed one is approved, rejected or run."
                : unlisted + " more open writes aren't listed: they show here as the listed ones are approved, rejected or run."}
            </div>
          ) : null}
        </>
      ) : null}
      {readyPrs.length > 0 ? (
        <>
          <div className="apsechd">{"Ready to merge · " + actionablePrs.length}</div>
          {readyPrs.map((it) => {
            const ctx = prIndex.get(it.item);
            const info = describeApprovalPr(it, ctx);
            const armed = ctl.approveArm !== null && ctl.approveArm.item === it.item;
            const refreshing = ctl.refreshWaits.has(it.item);
            const failure = ctl.approveFailures.get(it.item);
            const note =
              ctl.approveNotes.get(it.item) ??
              (refreshing
                ? { bad: false, text: "Refreshing from GitHub…" }
                : failure
                  ? { bad: true, text: failure.text }
                  : undefined);
            return (
              <div key={it.item} id={"approval-"+it.item} tabIndex={-1} className="aprow appr">
                <div className="aptop">
                  <div className="apinfo">
                    <div className="aptitle">
                      <button
                        className="prref"
                        type="button"
                        aria-label={"PR description for " + it.item}
                        onClick={() => overlayStore.openPrPop(info)}
                      >
                        {it.item}
                      </button>
                      {ctx?.owner ? <span className="apby">{" · " + ctx.owner}</span> : null}
                    </div>
                    {info.title ? <div className="apsub">{info.title}</div> : null}
                  </div>
                  {refreshing ? null : (
                    <PrApproveButton
                      refName={it.item}
                      head={it.head}
                      armed={armed}
                      approving={ctl.approving === it.item}
                      disabled={ctl.writing}
                      mergesOnly={ctl.controller.ok && ctl.controller.request?.mergesOnly === true}
                      onTap={() => controllerStore.approveTap(it.item)}
                    />
                  )}
                </div>
                <PrCaution caution={it.caution} />
                <PrHold
                  refName={it.item}
                  hold={it.hold}
                  carried={carriedText(it)}
                  armed={ctl.liftArm?.item === it.item}
                  lifting={ctl.lifting === it.item}
                  disabled={ctl.writing}
                  onTap={() => controllerStore.liftTap(it.item)}
                />
                <PrCheckFailed check={it.checkFailed} />
                <PrApproveNote note={note} />
              </div>
            );
          })}
        </>
      ) : null}
      {heldPrs.length > 0 ? (
        <>
          <div className="apsechd">{"Approved, held · " + heldPrs.length}</div>
          {heldPrs.map((it) => {
            const ctx = prIndex.get(it.item);
            const info = describeApprovalPr(it, ctx);
            return (
              <div key={it.item} className="aprow appr">
                <div className="apinfo">
                  <div className="aptitle">
                    <button
                      className="prref"
                      type="button"
                      aria-label={"PR description for " + it.item}
                      onClick={() => overlayStore.openPrPop(info)}
                    >
                      {it.item}
                    </button>
                    {ctx?.owner ? <span className="apby">{" · " + ctx.owner}</span> : null}
                  </div>
                  {info.title ? <div className="apsub">{info.title}</div> : null}
                </div>
                <PrHold
                  refName={it.item}
                  hold={it.hold}
                  carried={carriedText(it)}
                  armed={ctl.liftArm?.item === it.item}
                  lifting={ctl.lifting === it.item}
                  disabled={ctl.writing}
                  onTap={() => controllerStore.liftTap(it.item)}
                />
                <PrApproveNote note={ctl.approveNotes.get(it.item)} />
              </div>
            );
          })}
        </>
      ) : null}
    </>
  );
}
