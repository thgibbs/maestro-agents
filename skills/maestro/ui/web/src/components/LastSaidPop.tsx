import { useCallback, useLayoutEffect, useRef, useSyncExternalStore } from "react";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import type { AgentRow } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { LastSaidCut, lastSaidAgo } from "./LastSaid.tsx";
import { MarkdownView } from "./MarkdownView.tsx";

/** #1069: an agent's last message whole, as markdown. It reads the roster, so a newer message replaces the shown one. */
export function LastSaidPop() {
  const { overlayStore, streamStore, uiStore } = useAppStores();
  const { lastSaid } = useSyncExternalStore(overlayStore.subscribe, overlayStore.getSnapshot);
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const popRef = useRef<HTMLDivElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);

  // Pop out goes when its agent leaves the roster: focus then goes to a control the view it returns to still shows.
  const restoreFallback = useCallback(() => {
    const ui = uiStore.getSnapshot();
    const selectors = ui.isPhone ? [ui.detail ? "#detback" : "#menu"] : ["#agents [aria-current='true']", "#box"];
    const doc = popRef.current?.ownerDocument ?? document;
    for (const selector of selectors) {
      const el = doc.querySelector<HTMLElement>(selector);
      if (el) return el;
    }
    return null;
  }, [uiStore]);

  useDialogFocus({ open: lastSaid.open, containerRef: popRef, initialFocusRef: closeBtnRef, restoreFallback });

  const agent = lastSaid.open
    ? ((stream.state?.agents.find((row) => row.session_id === lastSaid.sessionId && !("other" in row && row.other)) ??
        null) as AgentRow | null)
    : null;
  const last = agent?.last ?? null;
  const shownText = last?.text ?? null;

  // A newer message can remove the focused code block or table, and the browser drops focus to the page without an
  // event the trap sees: put it on the message so the keyboard still scrolls it.
  const seenRef = useRef<{ readonly open: boolean; readonly text: string | null }>({ open: false, text: null });
  useLayoutEffect(() => {
    const before = seenRef.current;
    seenRef.current = { open: lastSaid.open, text: shownText };
    const pop = popRef.current;
    if (!pop || !lastSaid.open || !before.open || before.text === shownText) return;
    const doc = pop.ownerDocument;
    if (doc.activeElement && doc.activeElement !== doc.body) return;
    pop.querySelector<HTMLElement>(".popbody")?.focus({ preventScroll: true });
  }, [lastSaid.open, shownText]);

  return (
    <div
      ref={popRef}
      id="lspop"
      className="pop"
      hidden={!lastSaid.open}
      role="dialog"
      aria-modal="true"
      aria-labelledby="lspoptitle"
      tabIndex={-1}
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) overlayStore.closeLastSaid();
      }}
    >
      <div className="popcard">
        <div className="pophd">
          <b id="lspoptitle">
            {(agent ? agent.nickname + " · " : "") + "Last thing it said"}
            {last ? <span className="src">{lastSaidAgo(last, stream.stateAt)}</span> : null}
          </b>
          <button
            ref={closeBtnRef}
            id="lspopclose"
            type="button"
            aria-label="Close"
            onClick={() => overlayStore.closeLastSaid()}
          >
            ×
          </button>
        </div>
        <div className="popbody" tabIndex={0} role="region" aria-label="Message">
          {last ? <MarkdownView text={last.text} focusableScrollers /> : <p className="popnote">Nothing yet.</p>}
          {last?.truncated ? <LastSaidCut last={last} /> : null}
        </div>
      </div>
    </div>
  );
}
