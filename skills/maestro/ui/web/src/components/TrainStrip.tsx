import { useLayoutEffect, useRef, useSyncExternalStore } from "react";
import {
  TRAIN,
  overrideWhat,
  type ControllerMessage,
  type ParsedTrain,
} from "../lib/controllerParse.ts";
import { lastAbandonLine, span } from "../lib/format.ts";
import type { TrainReasonKind, TrainStripAction } from "../stores/controllerStore.ts";
import { Toast, type ToastHandle } from "./Toast.tsx";
import { useAppStores } from "./AppContext.tsx";
import { oldTrainShows, releasesAtAGlance } from "./ReleaseRows.tsx";
import { useTrakkerName, withName } from "./TrakkerName.tsx";

const LABELS: Readonly<Record<TrainStripAction, string>> = {
  "retry-pin": "Retry pin",
  "deploy-now": "Deploy now",
  "publish-consent": "Publish release",
  override: "Override",
  abandon: "Abandon",
};

const ACTIONS: readonly TrainStripAction[] = ["retry-pin", "deploy-now", "publish-consent", "override", "abandon"];

const STRIP_PILL: Readonly<Record<string, string>> = {
  held: "s-blocked",
  failed: "s-blocked",
  unclean: "s-blocked",
  merging: "s-work",
  pinned: "s-work",
  deploying: "s-work",
  merged: "s-wait",
};

function pillClassFor(state: string): string {
  return Object.prototype.hasOwnProperty.call(STRIP_PILL, state) ? STRIP_PILL[state]! : "s-dead";
}

function TrainGlyph({ unknown = false }: { unknown?: boolean }) {
  const size = unknown ? 28 : 18;
  return (
    <svg viewBox={unknown ? "-7 -7 38 38" : "0 0 24 24"} width={size} height={size} aria-hidden="true" focusable="false">
      {/* A steam locomotive, facing left; evenodd cuts the cab window out. */}
      <path
        fill="currentColor"
        fillRule="evenodd"
        d="M13 4h9.5v2H21v10h-7V6h-1zM15.5 7.5h3.5v3.5h-3.5zM5.6 9H14v7H5.6a3.5 3.5 0 0 1 0-7zM5.4 9V5.6L4.2 3.5h5.4L8.4 5.6V9zM9.6 9a1.7 1.7 0 0 1 3.4 0zM2.2 16H22v1.6H2.2zM4.4 17.6 1.2 21.2h3.2z"
      />
      <g fill="currentColor">
        <circle cx="7.2" cy="20.2" r="2" />
        <circle cx="11.8" cy="20.2" r="2" />
        <circle cx="17.6" cy="19.6" r="2.8" />
      </g>
      {unknown && (
        <g fill="none" stroke="currentColor" strokeWidth="3">
          <circle cx="12" cy="12" r="17" />
          <path d="M1 1L23 23" stroke="var(--grybg)" strokeWidth="6" />
          <line x1="0" y1="0" x2="24" y2="24" />
        </g>
      )}
    </svg>
  );
}

function restoreTrainFocus() {
  const target = document.getElementById("trainicon") ?? document.querySelector<HTMLButtonElement>(".brand-button");
  target?.focus();
}

function unknownTrainRef(button: HTMLButtonElement | null) {
  if (!button) return;
  return () => {
    if (document.activeElement !== button) return;
    // Wait until the poll has committed before checking whether a train remains.
    queueMicrotask(() => {
      if (document.activeElement === document.body) restoreTrainFocus();
    });
  };
}

export function TrainIcon({ problem }: { problem: string | null }) {
  const { controllerStore } = useAppStores();
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const toast = useRef<ToastHandle>(null);
  if (problem !== null) {
    // The strip has no details or actions until a good read.
    const label = "Release train: status unknown: " + problem;
    return (
      <>
        <button
          type="button"
          id="trainicon"
          className="trainicon s-dead"
          aria-label={label}
          title={label}
          ref={unknownTrainRef}
          onClick={() => toast.current?.show(label, restoreTrainFocus)}
        >
          <TrainGlyph unknown />
        </button>
        <Toast key={label} ref={toast} />
      </>
    );
  }
  const t = ctl.controller.ok ? ctl.controller.train : null;
  const stranded = ctl.controller.ok && !t ? ctl.controller.stranded : null;

  // #1591: with a repo that releases with its own command, the icon shows the worst of those repos and the old train.
  const releases = ctl.controller.releases.length > 0 ? releasesAtAGlance(ctl.controller.releases) : null;

  let pill: string;
  let state: string;
  if (t) {
    const trouble = [
      t.blocked.length > 0 ? "blocked" : null,
      t.skipped.length > 0 ? "skipped" : null,
      t.holds.length > 0 ? "held" : null,
    ].filter((part): part is string => part !== null);
    pill = trouble.length > 0 ? "s-blocked" : pillClassFor(t.state);
    state = [t.state, ...trouble.filter((part) => part !== t.state)].join(", ");
  } else if (stranded) {
    pill = "s-wait";
    state = "stranded";
  } else if (releases || (ctl.controller.ok && (ctl.trainNote || ctl.trainShown))) {
    pill = "s-dead";
    state = "no train now";
  } else {
    return null;
  }

  let label = "Release train: " + state;
  let unknown = false;
  if (releases) {
    label = releases.label + (t || stranded ? ". Old train: " + state : "");
    // Worst first; an old train's amber comes after Working.
    const looks = [
      [releases.state === "failed" || pill === "s-blocked", "s-blocked"],
      [releases.state === "no-answer", "s-dead"],
      [releases.state === "working" || pill === "s-work", "s-work"],
      [pill === "s-wait", "s-wait"],
    ] as const;
    pill = looks.find(([shows]) => shows)?.[1] ?? "s-dead";
    unknown = pill === "s-dead" && releases.state === "no-answer";
  }
  return (
    <button
      id="trainicon"
      className={"trainicon " + pill}
      type="button"
      aria-label={label}
      title={label}
      aria-controls={releases ? "releases train" : "train"}
      aria-expanded={ctl.trainShown ? "true" : "false"}
      onClick={() => controllerStore.toggleTrain()}
    >
      <TrainGlyph unknown={unknown} />
    </button>
  );
}

function groupByRepo(items: readonly string[]): Array<readonly [string, string[]]> {
  const byRepo = new Map<string, string[]>();
  for (const item of items) {
    const repo = item.includes("#") ? item.slice(0, item.indexOf("#")) : item;
    let list = byRepo.get(repo);
    if (!list) {
      list = [];
      byRepo.set(repo, list);
    }
    list.push(item);
  }
  return Array.from(byRepo.entries());
}

function unofferedReasonFor(t: ParsedTrain): readonly [TrainStripAction, string] | null {
  // Show a reason only where the owner looks for that action: Abandon on a failed train, or Deploy now / Override on a held train offering neither.
  let why: readonly [TrainStripAction, string] | null = null;
  if (t.state === "failed" && !t.abandon.can && t.abandon.reason) {
    why = ["abandon", t.abandon.reason];
  }
  if (t.state === "held" && !t["deploy-now"].can && !t.override.can) {
    const kind = t["deploy-now"].reason ? "deploy-now" : t.override.reason ? "override" : null;
    if (kind && t[kind].reason) {
      why = [kind, t[kind].reason];
    }
  }
  return why;
}

function TrainNoteRow({
  note,
  onDismiss,
}: {
  readonly note: ControllerMessage;
  readonly onDismiss: () => void;
}) {
  return (
    <div className="trnote">
      <span className={"apnote" + (note.bad ? " bad" : "")} role={note.bad ? "alert" : "status"}>
        {note.text}
      </span>
      <button className="act" type="button" onClick={onDismiss}>
        Dismiss
      </button>
    </div>
  );
}

export function TrainStrip() {
  const trakker = useTrakkerName();
  const { controllerStore, overlayBridge } = useAppStores();
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);

  const overrideInputRef = useRef<HTMLInputElement | null>(null);
  const abandonInputRef = useRef<HTMLInputElement | null>(null);
  const prevArmedReasonKindRef = useRef<TrainReasonKind | null>(null);

  const t = ctl.controller.ok ? ctl.controller.train : null;
  const abandoned = ctl.controller.ok && !t ? ctl.controller.lastAbandon ?? null : null;
  const stranded = ctl.controller.ok && !t ? ctl.controller.stranded : null;
  // The store keeps trainShown only while there's a train, stranded work, a note, or a write out.
  const hidden = !ctl.trainShown || !ctl.controller.ok || (ctl.controller.releases.length > 0 && !oldTrainShows(ctl));
  const stripClass = hidden
    ? "train"
    : t
      ? "train " + t.state
      : stranded
        ? "train done stranded"
        : "train done";

  const armedReasonKind: TrainReasonKind | null =
    t && ctl.trainArm && (ctl.trainArm.kind === "override" || ctl.trainArm.kind === "abandon") && t[ctl.trainArm.kind].can
      ? ctl.trainArm.kind
      : null;

  useLayoutEffect(() => {
    const overrideEl = armedReasonKind === "override" ? overrideInputRef.current : null;
    const abandonEl = armedReasonKind === "abandon" ? abandonInputRef.current : null;
    overlayBridge?.registerTrainReasonInput("override", overrideEl);
    overlayBridge?.registerTrainReasonInput("abandon", abandonEl);
    const activeEl = armedReasonKind === "override" ? overrideEl : abandonEl;
    if (armedReasonKind && armedReasonKind !== prevArmedReasonKindRef.current && activeEl) {
      activeEl.focus();
    }
    prevArmedReasonKindRef.current = armedReasonKind;
    return () => {
      overlayBridge?.registerTrainReasonInput("override", null);
      overlayBridge?.registerTrainReasonInput("abandon", null);
    };
  }, [armedReasonKind, overlayBridge]);

  const confirmReasonAction = (kind: TrainReasonKind) => {
    const input = kind === "override" ? overrideInputRef.current : abandonInputRef.current;
    const raw = input ? input.value : ctl.trainReasons[kind];
    controllerStore.trainConfirm(kind, raw);
  };

  let content = null;
  if (!t) {
    if (!hidden) {
      const strandedArmed = Boolean(
        stranded && ctl.strandedArm !== null && ctl.strandedArm.signature === stranded.signature,
      );
      const strandedConfirmLabel = stranded
        ? "Confirm: deploy " +
          stranded.repos.map((r) => r.repo).join(", ") +
          " (" +
          stranded.repos.map((r) => r.mainSha.slice(0, 7)).join(", ") +
          ")"
        : "";
      const strandedCovered = new Set(stranded ? stranded.repos.flatMap((r) => r.items) : []);
      const strandedUncovered = stranded ? groupByRepo(stranded.items.filter((item) => !strandedCovered.has(item))) : [];
      content = (
        <>
          <div className="l1">
            <span className="lbl">Release train</span>
            {stranded ? (
              <>
                <span className="pill s-wait">
                  <span className="dot" />
                  <span className="pt">stranded</span>
                </span>
                <span className="since">merged, not deployed</span>
              </>
            ) : (
              <span className="since">no train now</span>
            )}
          </div>
          {abandoned ? <div className="abandoned">{lastAbandonLine({ ...abandoned, who: withName(abandoned.who, trakker) })}</div> : null}
          {stranded ? (
            <div className="stranded-box">
              {stranded.repos.length > 0 || strandedUncovered.length > 0 ? (
                <div className="stranded-repos">
                  {stranded.repos.map((r) => {
                    const details = [r.mainSha.slice(0, 7)];
                    if (r.riders.length > 0) {
                      details.push(
                        r.riders.length +
                          (r.riders.length === 1 ? " rider: " : " riders: ") +
                          r.riders.map((x) => x.item).join(", "),
                      );
                    }
                    if (r.unattributed > 0) {
                      details.push(r.unattributed + " unattributed");
                    }
                    return (
                      <span key={"stranded-" + r.repo} className="rp">
                        <b>{r.repo}</b>
                        {": " + r.items.join(", ") + " (" + details.join(", ") + ")"}
                      </span>
                    );
                  })}
                  {strandedUncovered.map(([repo, items]) => (
                    <span key={"stranded-blocked-" + repo} className="rp out blocked">
                      <b>{repo}</b>
                      {": " + items.join(", ")}
                    </span>
                  ))}
                </div>
              ) : null}
              {stranded.waiting.length > 0 ? (
                <div className="stranded-meta">
                  <b>Waiting: </b>
                  {stranded.waiting.join(", ")}
                </div>
              ) : null}
              {stranded.problems.length > 0 ? (
                <div className="stranded-prob">
                  {stranded.problems.map((problem, i) => (
                    <div key={"stranded-prob-" + i}>{problem}</div>
                  ))}
                </div>
              ) : null}
              <div className="acts">
                {stranded.canDeploy ? (
                  ctl.strandedWaitingRefresh ? (
                    <button className="approve" type="button" disabled>
                      Waiting for refreshed facts…
                    </button>
                  ) : (
                    <button
                      className={"approve" + (strandedArmed ? " armed" : "")}
                      type="button"
                      disabled={ctl.writing}
                      onClick={() => controllerStore.strandedTap()}
                    >
                      {ctl.trainSending === "stranded"
                        ? "Sending…"
                        : strandedArmed
                          ? strandedConfirmLabel
                          : "Deploy merged work"}
                    </button>
                  )
                ) : stranded.reason ? (
                  <span className="nr">{"No Deploy merged work: " + stranded.reason}</span>
                ) : null}
              </div>
            </div>
          ) : null}
          {ctl.trainNote ? (
            <TrainNoteRow note={ctl.trainNote} onDismiss={() => controllerStore.dismissTrainNote()} />
          ) : null}
        </>
      );
    }
  } else if (!hidden) {
    const byRepo = groupByRepo(t.items);
    const sinceParts = [t.pin ? "pin " + t.pin : null, t.requested ? "your Request deploy" : null].filter(
      (part): part is string => Boolean(part),
    );
    const hasWhy =
      t.state === "failed" || t.blocked.length > 0 || t.skipped.length > 0 || t.holds.length > 0;
    const why2 = unofferedReasonFor(t);

    const actionNodes = [];
    for (const kind of ACTIONS) {
      const offer = t[kind];
      if (!offer.can) {
        if (why2 && why2[0] === kind) {
          actionNodes.push(
            <span key={kind} className="nr">
              {"No " + LABELS[kind] + ": " + why2[1]}
            </span>,
          );
        }
        continue;
      }

      const armed = ctl.trainArm !== null && ctl.trainArm.kind === kind;
      if (kind === "deploy-now" || kind === "retry-pin") {
        actionNodes.push(
          <button
            key={kind}
            className={"approve" + (armed ? " armed" : "")}
            type="button"
            disabled={ctl.writing}
            onClick={() => controllerStore.trainTap(kind)}
          >
            {ctl.trainSending === kind
              ? "Sending…"
              : armed
                ? kind === "retry-pin"
                  ? "Confirm: retry wave " + t.wave + " pin"
                  : "Confirm: deploy wave " + t.wave + " now"
                : LABELS[kind]}
          </button>,
        );
        continue;
      }

      if (kind === "publish-consent") {
        const shortSha = t.publishConsent ? t.publishConsent.sha.slice(0, 12) : "";
        actionNodes.push(
          <button
            key={kind}
            className={"approve" + (armed ? " armed" : "")}
            type="button"
            disabled={ctl.writing}
            onClick={() => controllerStore.trainTap(kind)}
          >
            {ctl.trainSending === kind
              ? "Sending…"
              : armed
                ? "Confirm: publish release for " + shortSha + " and deploy its verified merge"
                : "Publish release for " + shortSha}
          </button>,
        );
        continue;
      }

      if (!armed) {
        actionNodes.push(
          <button
            key={kind}
            className="approve"
            type="button"
            disabled={ctl.writing}
            onClick={() => controllerStore.trainTap(kind)}
          >
            {ctl.trainSending === kind ? "Sending…" : LABELS[kind]}
          </button>,
        );
        continue;
      }

      const placeholder =
        kind === "override"
          ? "Optional reason for overriding " + overrideWhat(t)
          : "Optional reason for abandoning wave " + t.wave;
      const confirmLabel =
        kind === "override"
          ? "Confirm: override " + overrideWhat(t) + ", wave " + t.wave
          : "Confirm: abandon wave " + t.wave;
      const confirmDisabled = ctl.writing; // #1290: the reason is optional

      actionNodes.push(
        <div key={kind} className="arm">
          {/* Uncontrolled ref preserves typed reason and focus across controller polls and allows synchronous disarm clear. */}
          <label htmlFor={"train-reason-" + kind} className="sr-only">
            {placeholder}
          </label>
          <input
            id={"train-reason-" + kind}
            ref={kind === "override" ? overrideInputRef : abandonInputRef}
            className="field"
            type="text"
            maxLength={TRAIN.reasonMax}
            autoComplete="off"
            placeholder={placeholder}
            onChange={(ev) => controllerStore.setTrainReason(kind, ev.target.value)}
            onFocus={() => controllerStore.setTrainReasonFocused(kind, true)}
            onBlur={() => controllerStore.setTrainReasonFocused(kind, false)}
            onKeyDown={(ev) => {
              if (ev.key === "Enter" && !ev.nativeEvent.isComposing && ev.keyCode !== 229) {
                ev.preventDefault();
                confirmReasonAction(kind);
              }
            }}
          />
          <button
            className="approve armed"
            type="button"
            disabled={confirmDisabled}
            onClick={() => confirmReasonAction(kind)}
          >
            {confirmLabel}
          </button>
        </div>,
      );
    }

    content = (
      <>
        <div className="l1">
          <span className="lbl">Release train</span>
          <span className="wave">{"Wave " + (t.wave === null ? "?" : t.wave)}</span>
          <span className={"pill " + pillClassFor(t.state)}>
            <span className="dot" />
            <span className="pt">{t.state}</span>
          </span>
          {byRepo.map(([repo, items]) => (
            <span key={"repo-" + repo} className="rp">
              <b>{repo}</b>
              {": " + items.join(", ")}
            </span>
          ))}
          {t.blocked.length > 0 ? (
            <span className="rp out blocked">
              <b>blocked</b>
              {": " + t.blocked.map((e) => e.item).join(", ")}
            </span>
          ) : null}
          {t.skipped.length > 0 ? (
            <span className="rp out skipped">
              <b>skipped</b>
              {": " + t.skipped.map((e) => e.item).join(", ")}
            </span>
          ) : null}
          {t.checking ? (
            <span className="rp checking">
              {"checking " + t.checking.items.join(", ") + (t.checking.since === null ? "" : " · " + span((Date.now() - t.checking.since) / 1000))}
            </span>
          ) : null}
          {sinceParts.length > 0 ? <span className="since">{sinceParts.join(" · ")}</span> : null}
        </div>
        {hasWhy ? (
          <div className="why">
            {t.state === "failed" ? (
              <div>
                {(t.failedRepo || "a repo") + " deploy failed" + (t.failureReason ? ": " + t.failureReason : "")}
                {t.failureUrl ? (
                  <>
                    {" · "}
                    <a className="run" href={t.failureUrl} target="_blank" rel="noopener noreferrer">
                      the run
                    </a>
                  </>
                ) : null}
                {t.failureEvent ? (
                  <>
                    {" · "}
                    <span className="event">{t.failureEvent}</span>
                  </>
                ) : null}
              </div>
            ) : null}
            {t.blocked.map((e, i) => (
              <div key={"blocked-" + e.item + "-" + i} className="left blocked">
                {e.item + (e.reason ? ": " + e.reason : "")}
              </div>
            ))}
            {t.skipped.map((e, i) => (
              <div key={"skipped-" + e.item + "-" + i} className="left skipped">
                {e.item + (e.reason ? ": " + e.reason : "")}
              </div>
            ))}
            {t.holds.map((h, i) => (
              <div key={"hold-" + (h.repo ?? "") + "-" + i}>
                {h.reason || [h.repo || "a repo", "held", h.until ? "until " + h.until : null].filter(Boolean).join(" ")}
              </div>
            ))}
          </div>
        ) : null}
        {actionNodes.length > 0 ? <div className="acts">{actionNodes}</div> : null}
        {ctl.trainNote ? (
          <TrainNoteRow note={ctl.trainNote} onDismiss={() => controllerStore.dismissTrainNote()} />
        ) : null}
      </>
    );
  }

  return (
    <div id="train" className={stripClass} hidden={hidden}>
      {content}
    </div>
  );
}
