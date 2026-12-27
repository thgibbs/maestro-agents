import { useRef, useSyncExternalStore } from "react";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import { useAppStores } from "./AppContext.tsx";
import { MarkdownView } from "./MarkdownView.tsx";

export function PrPop() {
  const { overlayStore } = useAppStores();
  const { prPop } = useSyncExternalStore(overlayStore.subscribe, overlayStore.getSnapshot);
  const popRef = useRef<HTMLDivElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);

  useDialogFocus({ open: prPop.open, containerRef: popRef, initialFocusRef: closeBtnRef });

  const title = prPop.ref ? prPop.ref + (prPop.title ? " · " + prPop.title : "") : "";

  return (
    <div
      ref={popRef}
      id="pop"
      className="pop"
      hidden={!prPop.open}
      role="dialog"
      aria-modal="true"
      aria-labelledby="poptitle"
      tabIndex={-1}
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) overlayStore.closePrPop();
      }}
    >
      <div className="popcard">
        <div className="pophd">
          <b id="poptitle">{title}</b>
          <button
            ref={closeBtnRef}
            id="popclose"
            type="button"
            aria-label="Close"
            onClick={() => overlayStore.closePrPop()}
          >
            ×
          </button>
        </div>
        <a
          id="poplink"
          className="poplink"
          target="_blank"
          rel="noopener noreferrer"
          hidden={!prPop.url}
          {...(prPop.url ? { href: prPop.url } : {})}
        >
          Open on GitHub
        </a>
        <div id="popbody" className="popbody">
          {prPop.markdown ? <MarkdownView text={prPop.text} /> : <p className="popnote">{prPop.text}</p>}
        </div>
      </div>
    </div>
  );
}
