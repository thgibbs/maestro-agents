import { useRef, useSyncExternalStore } from "react";
import { span } from "../lib/format.ts";
import { prUrl } from "../lib/urls.ts";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import type { IdCardChoice } from "../stores/overlayStore.ts";
import { useAppStores } from "./AppContext.tsx";

const KIND_WORDS: Readonly<Record<string, string>> = {
  pr: "Pull request",
  issue: "Issue",
  pick: "GitHub reference",
};

/** The preview of a PR or issue the page links, or the repos to pick from for a bare #N. */
export function IdCardPop() {
  const { overlayStore } = useAppStores();
  const { idCard } = useSyncExternalStore(overlayStore.subscribe, overlayStore.getSnapshot);
  const popRef = useRef<HTMLDivElement | null>(null);
  const closeButton = useRef<HTMLButtonElement>(null);

  useDialogFocus({ open: idCard.open, containerRef: popRef, initialFocusRef: closeButton });
  const ref = idCard.ref ?? "";
  const view = idCard.open ? idCard.view : null;
  const c = view?.card;
  const kindWord = c && typeof c.kind === "string" ? (KIND_WORDS[c.kind] ?? "") : "";
  const heading = idCard.open ? (c ? kindWord + " " + ref : ref) : "";

  const metaParts: string[] = [];
  if (c) {
    if (typeof c.state === "string" && c.state) metaParts.push(c.state);
    const parsedAt = typeof c.at === "string" && c.at ? Date.parse(c.at) : NaN;
    if (!Number.isNaN(parsedAt)) metaParts.push(span((Date.now() - parsedAt) / 1000) + " ago");
  }

  const whoList = c && Array.isArray(c.who) ? c.who.filter((w): w is string => typeof w === "string") : [];
  const choices = c && Array.isArray(c.choices) ? (c.choices as IdCardChoice[]) : [];
  const link = (c && c.link) || view?.link || null;
  const linkLabel = link && typeof link.label === "string" ? link.label : null;
  const linkHref = link ? prUrl(link.href) : null;

  const card = (
    <div className="popcard idcard">
      <div className="pophd">
        <b id="idpoptitle">{heading}</b>
        <button
          ref={closeButton}
          id="idpopclose"
          type="button"
          aria-label="Close"
          onClick={() => overlayStore.closeIdCard()}
        >
          ×
        </button>
      </div>
      <div id="idpopbody" className="idbody">
        {view ? (
          <>
            {view.wait ? <div className="idwait" role="status">{view.wait}</div> : null}
            {view.missing ? (
              <div className="idwait" role="status">
                {ref.includes("#") ? "GitHub didn't return this reference." : "Not found."}
              </div>
            ) : null}
            {c && typeof c.title === "string" && c.title && c.title !== ref ? (
              <div className="idtitle">{c.title}</div>
            ) : null}
            {metaParts.length > 0 ? <div className="idmeta">{metaParts.join(" · ")}</div> : null}
            {typeof c?.text === "string" && c.text ? (
              <div className="idtext">{c.text}</div>
            ) : !view.wait && (c?.kind === "issue" || c?.kind === "pr") ? (
              <div className="idmeta">No description to preview.</div>
            ) : null}
            {typeof c?.context === "string" && c.context ? <div className="idmeta">{c.context}</div> : null}
            {whoList.length > 0 ? <div className="idmeta">{"With " + whoList.join(", ")}</div> : null}
            {choices.map((ch) => {
              const choice = ch?.ref;
              return typeof choice === "string" ? (
                <button
                  key={choice}
                  className="idlink idref"
                  type="button"
                  onClick={() => {
                    closeButton.current?.focus();
                    overlayStore.openIdCard(choice);
                  }}
                >
                  {choice}
                </button>
              ) : null;
            })}
            {linkLabel && linkHref ? (
              <a className="idlink" href={linkHref} target="_blank" rel="noopener noreferrer">
                {linkLabel}
              </a>
            ) : null}
          </>
        ) : null}
      </div>
    </div>
  );

  return (
    <div
      ref={popRef}
      id="idpop"
      className="pop"
      hidden={!idCard.open}
      role="dialog"
      aria-modal="true"
      aria-labelledby="idpoptitle"
      tabIndex={-1}
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) overlayStore.closeIdCard();
      }}
    >
      {card}
    </div>
  );
}
