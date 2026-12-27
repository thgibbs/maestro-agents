import { Fragment, useLayoutEffect, useRef, useSyncExternalStore } from "react";
import { writeViewable, type ParsedProductionWrite } from "../lib/controllerParse.ts";
import { sizeWords, writeStateLabel, writeWhen, writeWindow } from "../lib/format.ts";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import { tokenizeVisible } from "../lib/visible.ts";
import { useAppStores } from "./AppContext.tsx";

const WRITE_OPEN = new Set(["proposed", "approved", "launching", "running"]);
const WRITE_PILL: Readonly<Record<string, string>> = {
  proposed: "s-wait",
  approved: "s-work",
  launching: "s-work",
  running: "s-work",
  succeeded: "s-fin",
  failed: "s-blocked",
  unknown: "s-blocked",
  rejected: "s-dead",
  withdrawn: "s-dead",
  expired: "s-dead",
  superseded: "s-dead",
};

function VisibleCode({
  className,
  text,
  dataKey,
}: {
  readonly className: string;
  readonly text: string;
  readonly dataKey: string;
}) {
  const tokens = tokenizeVisible(text);
  return (
    <pre className={className} data-k={dataKey}>
      {tokens.map((token, index) =>
        token.kind === "escape" ? (
          <span key={index} className="esc">
            {token.value}
          </span>
        ) : (
          <Fragment key={index}>{token.value}</Fragment>
        ),
      )}
    </pre>
  );
}

function WriteLine({ write }: { readonly write: ParsedProductionWrite }) {
  const open = WRITE_OPEN.has(write.state);
  const since = [
    write.proposer ? "by " + write.proposer : null,
    write.proposedAt ? "proposed " + write.proposedAt : null,
    write.ref,
    open && write.expiresAt ? "expires " + write.expiresAt : null,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <div className="l1">
      <span className="wid">{"Write " + write.id}</span>
      <span className={"pill " + (WRITE_PILL[write.state] || "s-dead")}>
        <span className="dot" />
        <span className="pt">{writeStateLabel(write)}</span>
      </span>
      <span className="since">{since}</span>
    </div>
  );
}

export function WriteOverlay() {
  const { controllerStore, overlayBridge } = useAppStores();
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const popRef = useRef<HTMLDivElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const rejectInputRef = useRef<HTMLInputElement | null>(null);
  const lastOpenedIdRef = useRef<number | null>(null);
  const prevRejectArmedRef = useRef(false);

  const activeWrite =
    ctl.writeOpen !== null
      ? (ctl.writesRead.find((w) => writeViewable(w) && w.id === ctl.writeOpen) ?? null)
      : null;

  useDialogFocus({ open: activeWrite !== null, containerRef: popRef, initialFocusRef: closeBtnRef });
  const armed =
    activeWrite && ctl.writeArm && ctl.writeArm.id === activeWrite.id ? ctl.writeArm.kind : null;
  const rejectArmed = Boolean(activeWrite && activeWrite.canReject && armed === "reject");

  useLayoutEffect(() => {
    const nextId = activeWrite ? activeWrite.id : null;
    if (nextId !== null && nextId !== lastOpenedIdRef.current && bodyRef.current) {
      bodyRef.current.scrollTop = 0;
    }
    lastOpenedIdRef.current = nextId;
  }, [activeWrite]);

  useLayoutEffect(() => {
    overlayBridge?.registerRejectInput(rejectArmed ? rejectInputRef.current : null);
    if (rejectArmed && !prevRejectArmedRef.current && rejectInputRef.current) {
      rejectInputRef.current.focus();
    }
    prevRejectArmedRef.current = rejectArmed;
    return () => {
      overlayBridge?.registerRejectInput(null);
    };
  }, [rejectArmed, overlayBridge]);

  const unread = !ctl.controller.ok;
  const open = activeWrite ? WRITE_OPEN.has(activeWrite.state) : false;
  // State lists a summary; the command and the files' text come from reading this write in full (#1107), and Approve
  // waits for them: the owner approves the text shown, whose hash is the one state lists.
  const detail = activeWrite && ctl.writeDetail && ctl.writeDetail.id === activeWrite.id ? ctl.writeDetail : null;
  const full = detail?.write && detail.write.hash === activeWrite?.hash ? detail.write : null;
  const readWhy = full ? null : (detail?.why ?? null);

  const endLine =
    activeWrite && (!open || activeWrite.reason)
      ? [
          activeWrite.reason,
          activeWrite.exitCode !== null ? "exit " + activeWrite.exitCode : null,
          activeWrite.endedAt,
        ]
          .filter(Boolean)
          .join(" · ")
      : null;

  // Offered but not shown in full: no Approve while it can't be read, and a disabled one while it's read.
  const unshown = Boolean(activeWrite?.canApprove && readWhy !== null);
  const showApproveBtn = Boolean(activeWrite?.canApprove) && !unshown;
  const showNoApprove =
    unshown ||
    Boolean(
      activeWrite && !activeWrite.canApprove && open && activeWrite.state === "proposed" && activeWrite.approveReason,
    );
  const showReject = Boolean(activeWrite?.canReject);
  const hasActions = showApproveBtn || showNoApprove || showReject;

  const confirmReject = () => {
    const value = rejectInputRef.current ? rejectInputRef.current.value : ctl.writeReason;
    controllerStore.writeConfirm(value);
  };

  let preIndex = 0;
  const nextPreKey = () => `${activeWrite?.id ?? 0}:${preIndex++}`;

  const card = (
    <div className="popcard">
      <div className="pophd">
        <b id="wpoptitle">{activeWrite ? "Production write " + activeWrite.id : ""}</b>
        <button
          ref={closeBtnRef}
          id="wpopclose"
          type="button"
          aria-label="Close"
          onClick={() => controllerStore.closeWrite()}
        >
          ×
        </button>
      </div>
      <div id="wpopbody" className="wpopbody" ref={bodyRef}>
        {activeWrite ? (
          <div key={activeWrite.id} className={"wr " + activeWrite.state}>
            <WriteLine write={activeWrite} />
            {activeWrite.why ? <div className="wwhy">{activeWrite.why}</div> : null}
            {activeWrite.startAt ? (
              <div className="wwin">{writeWindow(activeWrite.startAt, activeWrite.endAt)}</div>
            ) : null}
            {activeWrite.cwd ? <div className="wcwd">{"Runs from " + activeWrite.cwd}</div> : null}
            {full ? (
              <>
                <div className="wlbl">Command (run by /bin/sh -c, exactly as shown)</div>
                <VisibleCode className="wcode" text={full.command ?? ""} dataKey={nextPreKey()} />
                {full.seriesCount > 0 ? (
                  <div className="wseries">
                    <div className="wlbl">
                      {"Series of " +
                        full.seriesCount +
                        " files, run in this order: the command runs once for each, reading its sealed copy as " +
                        "$MAESTRO_FILE, and stops at the first that fails"}
                    </div>
                    <ol className="wslist">
                      {full.series.map((f) => {
                        const view =
                          ctl.seriesFile && ctl.seriesFile.id === activeWrite.id && ctl.seriesFile.index === f.index
                            ? ctl.seriesFile
                            : null;
                        const shownText = view && view.text !== null ? view.text : null;
                        return (
                          <li key={`series-${f.index}`} className="wsfile">
                            <div className="wsrow">
                              <span className="wsname">{f.index + ". " + f.name}</span>
                              <span className="wsmeta">
                                {"sha256 " + f.sha256.slice(0, 12) + " · " + (sizeWords(f.size) ?? "")}
                              </span>
                              <button
                                className="act"
                                type="button"
                                aria-expanded={shownText !== null}
                                aria-label={(shownText !== null ? "Hide " : "View ") + f.name}
                                onClick={() => controllerStore.toggleSeriesFile(activeWrite.id, f.index)}
                              >
                                {shownText !== null ? "Hide" : "View"}
                              </button>
                            </div>
                            {shownText !== null ? (
                              <VisibleCode className="wcode" text={shownText} dataKey={`series-${f.index}`} />
                            ) : view?.why ? (
                              <div className="wread bad" role="alert">
                                {"Can't show " + f.name + ": " + view.why}
                              </div>
                            ) : view ? (
                              <div className="wread" role="status">
                                {"Reading " + f.name + "…"}
                              </div>
                            ) : null}
                          </li>
                        );
                      })}
                    </ol>
                  </div>
                ) : null}
                {full.files.map((f, index) => (
                  <Fragment key={`sealed-${f.name}-${index}`}>
                    <div className="wlbl">
                      {"Sealed file " + f.name + " · sha256 " + f.sha256.slice(0, 12) + " · the command reads this copy"}
                    </div>
                    <VisibleCode className="wcode" text={f.text ?? ""} dataKey={nextPreKey()} />
                  </Fragment>
                ))}
                {full.bound.map((f, index) => (
                  <Fragment key={`bound-${f.name}-${index}`}>
                    <div className="wlbl">
                      {"Bound file " +
                        f.name +
                        " · sha256 " +
                        f.sha256.slice(0, 12) +
                        " · used in place, checked before it runs"}
                    </div>
                    <VisibleCode className="wcode" text={f.text ?? ""} dataKey={nextPreKey()} />
                  </Fragment>
                ))}
              </>
            ) : readWhy !== null ? (
              <div className="wread bad" role="alert">
                {"Can't show write " + activeWrite.id + " in full: " + readWhy + ". "}
                <button className="act" type="button" onClick={() => controllerStore.openWrite(activeWrite.id)}>
                  Read it again
                </button>
              </div>
            ) : (
              <div className="wread" role="status">
                {"Reading write " + activeWrite.id + " in full…"}
              </div>
            )}
            {open ? (
              <div className="wnote">
                Sealed and bound files are best effort: the command can still read files nobody named.
              </div>
            ) : null}
            {endLine !== null ? <div className="wend">{endLine}</div> : null}
            {full?.output ? (
              <>
                <div className="wlbl">Output</div>
                <VisibleCode className="wcode wout" text={full.output} dataKey={nextPreKey()} />
              </>
            ) : null}
            {unread ? (
              <div className="wstale" role="alert">
                {"Write state unknown, showing the last read: " + ctl.controller.why}
              </div>
            ) : null}
            {hasActions ? (
              <div className="acts">
                {showApproveBtn ? (
                  <button
                    className={"approve" + (armed === "approve" ? " armed" : "")}
                    type="button"
                    disabled={ctl.writing || unread || full === null}
                    onClick={() => controllerStore.writeTap("approve", activeWrite.id)}
                  >
                    {ctl.writeSending === "approve:" + activeWrite.id
                      ? "Sending…"
                      : armed === "approve"
                        ? activeWrite.waiting && activeWrite.startAt
                          ? "Confirm: approve write " + activeWrite.id + " to run at " + writeWhen(activeWrite.startAt)
                          : "Confirm: run write " + activeWrite.id + " now"
                        : "Approve"}
                  </button>
                ) : showNoApprove ? (
                  <span className="nr">
                    {"No Approve: " + (unshown ? "this page hasn't shown it in full" : activeWrite.approveReason)}
                  </span>
                ) : null}
                {showReject ? (
                  rejectArmed ? (
                    <>
                      {/* Uncontrolled ref keeps typed reason and focus intact across controller polls. */}
                      <label htmlFor="wrejectreason" className="sr-only">
                        Optional: why reject it (its proposer reads this)
                      </label>
                      <input
                        id="wrejectreason"
                        ref={rejectInputRef}
                        className="field reason"
                        type="text"
                        placeholder="Optional: why reject it (its proposer reads this)"
                        onChange={(ev) => controllerStore.setWriteReason(ev.target.value)}
                        onFocus={() => controllerStore.setWriteReasonFocused(true)}
                        onBlur={() => controllerStore.setWriteReasonFocused(false)}
                        onKeyDown={(ev) => {
                          if (ev.key === "Enter" && !ev.nativeEvent.isComposing && ev.keyCode !== 229) {
                            ev.preventDefault();
                            confirmReject();
                          }
                        }}
                      />
                      <button
                        className="act armed"
                        type="button"
                        disabled={ctl.writing || unread}
                        onClick={confirmReject}
                      >
                        {ctl.writeSending === "reject:" + activeWrite.id
                          ? "Sending…"
                          : "Confirm: reject write " + activeWrite.id}
                      </button>
                    </>
                  ) : (
                    <button
                      className="act"
                      type="button"
                      disabled={ctl.writing || unread}
                      onClick={() =>
                        controllerStore.writeTap(
                          "reject",
                          activeWrite.id,
                          rejectInputRef.current ? rejectInputRef.current.value : undefined,
                        )
                      }
                    >
                      Reject
                    </button>
                  )
                ) : null}
              </div>
            ) : null}
            {ctl.writeNote && ctl.writeNote.id === activeWrite.id ? (
              <div
                className={"apnote" + (ctl.writeNote.bad ? " bad" : "")}
                role={ctl.writeNote.bad ? "alert" : "status"}
              >
                {ctl.writeNote.text}
              </div>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );

  return (
    <div
      ref={popRef}
      id="wpop"
      className="pop"
      hidden={activeWrite === null}
      role="dialog"
      aria-modal="true"
      aria-labelledby="wpoptitle"
      tabIndex={-1}
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) controllerStore.closeWrite();
      }}
    >
      {card}
    </div>
  );
}
