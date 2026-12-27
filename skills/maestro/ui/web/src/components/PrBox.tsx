import { useState } from "react";
import { TRAIN, type ControllerMessage, type ParsedCaution, type ParsedCheckFailed, type ParsedControllerItem, type ParsedMergeHold } from "../lib/controllerParse.ts";
import { useTrakkerName } from "./TrakkerName.tsx";

export interface PrBoxItem {
  readonly ref: string;
  readonly state?: string | null | undefined;
  readonly train_state?: string | null | undefined;
  readonly title?: string | null | undefined;
  readonly title_placeholder?: boolean | undefined;
  readonly url?: string | null | undefined;
  readonly body?: string | null | undefined;
}

export function PrCaution({ caution }: { readonly caution: ParsedCaution | null }) {
  const trakker = useTrakkerName();
  if (!caution) return null;
  return (
    <div className="caution" title={trakker + "'s caution on this merge: advice, not a block"}>
      <span className="cicon" aria-hidden="true">
        {"\u26a0"}
      </span>
      <span>{trakker + ": " + caution.reason}</span>
    </div>
  );
}

/** What a push since the owner's approval changed: the head approved, and the one it carries to. Null with no such push. */
export function carriedText(item: Pick<ParsedControllerItem, "carriedFrom" | "head"> | null): string | null {
  return item?.carriedFrom && item.head && item.carriedFrom !== item.head
    ? "approved at " + item.carriedFrom.slice(0, 7) + " · carries to " + item.head.slice(0, 7)
    : null;
}

const HOLD_REASON_MAX = 200; // ledger.py's CAUTION_REASON_MAX

/** The owner's Hold on an approved PR (#1591). The first tap asks for a reason, which may stay empty; the second sends. */
export function PrHoldButton({
  refName,
  sending,
  disabled,
  onHold,
}: {
  readonly refName: string;
  readonly sending: boolean;
  readonly disabled: boolean;
  readonly onHold: (reason: string) => void;
}) {
  const [openedAt, setOpenedAt] = useState<number | null>(null);
  const [reason, setReason] = useState("");
  const close = () => {
    setOpenedAt(null);
    setReason("");
  };
  if (openedAt === null) {
    return (
      <button
        className="approve short"
        type="button"
        disabled={disabled}
        onClick={() => setOpenedAt(Date.now())}
        aria-label={(sending ? "Holding " : "Hold ") + refName}
        data-size="Sending…"
      >
        <span className="lab">{sending ? "Sending…" : "Hold"}</span>
      </button>
    );
  }
  return (
    <div className="holdform">
      <input
        className="field"
        type="text"
        maxLength={HOLD_REASON_MAX}
        autoComplete="off"
        placeholder="Optional reason"
        aria-label={"Optional reason for holding " + refName}
        value={reason}
        onChange={(ev) => setReason(ev.target.value)}
      />
      <button
        className="approve short armed"
        type="button"
        disabled={disabled}
        aria-label={"Confirm: hold " + refName}
        data-size="Confirm"
        onClick={() => {
          if (Date.now() - openedAt < TRAIN.graceMs) return; // the second half of a double tap
          onHold(reason.trim());
          close();
        }}
      >
        <span className="lab">Confirm</span>
      </button>
      <button className="linkish" type="button" onClick={close}>
        Cancel
      </button>
    </div>
  );
}

/** #505: the hold on an approved PR, Trakker's or the owner's own, its reason, and the owner's Merge anyway: two taps, as Merge & deploy is. */
export function PrHold({
  refName,
  hold,
  carried,
  armed,
  lifting,
  disabled,
  onTap,
}: {
  readonly refName: string;
  readonly hold: ParsedMergeHold | null;
  readonly carried: string | null;
  readonly armed: boolean;
  readonly lifting: boolean;
  readonly disabled: boolean;
  readonly onTap: () => void;
}) {
  const trakker = useTrakkerName();
  if (!hold) return null;
  const sentence = "Confirm: lift " + (hold.byOwner ? "your" : trakker + "'s") + " hold and let " + refName + " merge";
  return (
    <>
    {carried ? <div className="prstop">{carried}</div> : null}
    <div className="prhold">
      <div className="caution" title="It stays approved, and won't merge until the hold is lifted">
        <span className="cicon" aria-hidden="true">
          {"\u26a0"}
        </span>
        <span>{(hold.byOwner ? "Held by you: " : "Held by " + trakker + ": ") + hold.reason}</span>
      </div>
      <button
        className={"approve short" + (armed ? " armed" : "")}
        type="button"
        disabled={disabled}
        onClick={onTap}
        title={armed ? sentence : undefined}
        aria-label={lifting ? "Lifting the hold on " + refName : armed ? sentence : "Merge anyway " + refName}
        data-size="Merge anyway"
      >
        <span className="lab">{lifting ? "Sending…" : armed ? "Confirm" : "Merge anyway"}</span>
      </button>
    </div>
    </>
  );
}

/** Merge & deploy in the agent pane and on the Approvals page, or Merge in a project that never deploys. Armed, it reads "Confirm", the PR and head in its title
 * and name; data-size keeps the "Merge & deploy" width in every state, so the second tap lands where the first did. */
export function PrApproveButton({
  refName,
  head,
  armed,
  approving,
  disabled,
  mergesOnly,
  onTap,
}: {
  readonly refName: string;
  readonly head: string | null;
  readonly armed: boolean;
  readonly approving: boolean;
  readonly disabled: boolean;
  readonly mergesOnly: boolean;
  readonly onTap: () => void;
}) {
  const label = mergesOnly ? "Merge" : "Merge & deploy";
  const sentence = (mergesOnly ? "Confirm: merge " : "Confirm: merge and deploy ") + refName + " at " + (head ?? "").slice(0, 7);
  return (
    <button
      className={"approve short" + (armed ? " armed" : "")}
      type="button"
      disabled={disabled}
      onClick={onTap}
      title={armed ? sentence : undefined}
      aria-label={approving ? "Sending approval for " + refName : armed ? sentence : label + " " + refName}
      data-size="Merge & deploy"
    >
      <span className="lab">{approving ? "Sending…" : armed ? "Confirm" : label}</span>
    </button>
  );
}

export function PrApproveNote({ note }: { readonly note: ControllerMessage | undefined }) {
  if (!note) return null;
  return (
    <div className={"apnote" + (note.bad ? " bad" : "")} role={note.bad ? "alert" : "status"}>
      {note.text}
    </div>
  );
}

export function checkFailedWhy(check: ParsedCheckFailed): string {
  if (check.tests.length > 0) return ": " + check.tests.join(", ");
  return check.why ? ": " + check.why : "";
}

/** #981: the PR's failed pre-merge check at its current head, its full log's path in the title. */
export function PrCheckFailed({ check }: { readonly check: ParsedCheckFailed | null }) {
  if (!check) return null;
  return (
    <div className="checkfailed" title={check.log ? "the check's full log: " + check.log : undefined}>
      {"check failed at " + check.head.slice(0, 7) + checkFailedWhy(check)}
    </div>
  );
}
