import { useId, useState, type ReactNode } from "react";
import { aged, span } from "../lib/format.ts";
import type { AgentLastMessage } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { RichText } from "./RichText.tsx";

/** What the pane shows of a long message before Show all, in characters as Python counts them (code points). */
export const LAST_SAID_PREVIEW_CHARS = 1500;

export function lastSaidAgo(last: AgentLastMessage, stateAt: number): string {
  return span(aged(last.age, stateAt)) + " ago";
}

/** The note under a message Maestro cut. */
export function LastSaidCut({ last }: { readonly last: AgentLastMessage }) {
  return (
    <div className="nothing">
      {last.limit
        ? "Maestro keeps the first " + last.limit.toLocaleString("en-US") + " characters of a message. The rest is in the session."
        : "Maestro cut this message. The rest is in the session."}
    </div>
  );
}

/** A square with an arrow leaving its top-right corner. */
function PopOutIcon() {
  return (
    <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M7 2.5H3.5a1 1 0 0 0-1 1v9a1 1 0 0 0 1 1h9a1 1 0 0 0 1-1V9" />
      <path d="M9.5 2.5h4v4M13.5 2.5 7.5 8.5" />
    </svg>
  );
}

/** An agent's last message (#753): status sends it whole up to 20,000 characters, and the page cuts its own preview. */
export function LastSaid({
  sessionId,
  last,
  stateAt,
  popOut = false,
  children,
}: {
  readonly sessionId: string | null;
  readonly last: AgentLastMessage | null;
  readonly stateAt: number;
  /** The agent pane's copy only: an identity card is itself a dialog. */
  readonly popOut?: boolean;
  readonly children?: ReactNode;
}) {
  // The message it was opened for, by session, transcript id (else time) and text: another agent's or a newer one shows
  // cut again.
  const { overlayStore } = useAppStores();
  const [openFor, setOpenFor] = useState<string | null>(null);
  const bodyId = useId();
  const key = last === null ? null : [sessionId ?? "", last.id ?? last.at ?? "", last.text].join("\u0000");
  const chars = last === null ? [] : Array.from(last.text);
  const long = chars.length > LAST_SAID_PREVIEW_CHARS;
  const open = long && openFor === key;
  const whole = last !== null && (open || !long);
  const shown = last === null ? "" : whole ? last.text : chars.slice(0, LAST_SAID_PREVIEW_CHARS).join("");

  return (
    <div className="sec">
      <h3>
        Last thing it said
        {last ? <span className="src">{lastSaidAgo(last, stateAt)}</span> : null}
        {popOut && last && sessionId ? (
          <button
            className="lspopbtn"
            type="button"
            aria-label="Pop out"
            title="Pop out"
            onClick={(ev) => {
              // Safari doesn't focus a clicked button, and the dialog gives focus back to whatever had it.
              ev.currentTarget.focus();
              overlayStore.openLastSaid(sessionId);
            }}
          >
            <PopOutIcon />
          </button>
        ) : null}
      </h3>
      {last ? (
        <div className="last" id={bodyId}>
          <RichText text={shown + (!whole || last.truncated ? " …" : "")} />
        </div>
      ) : (
        <div className="nothing">Nothing yet.</div>
      )}
      {whole && last.truncated ? <LastSaidCut last={last} /> : null}
      {long ? (
        <button
          className="linkish"
          type="button"
          aria-controls={bodyId}
          aria-expanded={open ? "true" : "false"}
          onClick={() => setOpenFor(open ? null : key)}
        >
          {open ? "Show less" : "Show all"}
        </button>
      ) : null}
      {children}
    </div>
  );
}
