import { useSyncExternalStore } from "react";
import { hasDir, runnable } from "../lib/shell.ts";
import { itemKey } from "../stores/itemsSeenStore.ts";
import type { QuestionItem } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { QuestionThumbs } from "./AttachmentsSection.tsx";
import { LinkedText, RichText } from "./RichText.tsx";
import { useMarkSeen } from "./topMarker.ts";

// Only link the project page at the end of expiry_action, never URLs in arbitrary questions or rationales.
const expiryPage = /^Writes [0-9, -]+ expired and never ran\. Still needed\? Ask the proposer to file replacements and review them on (the Maestro page|https:\/\/[A-Za-z0-9.-]+(?::[0-9]+)?\/[A-Za-z0-9][A-Za-z0-9_-]*\/)$/;

export function QuestionCard({
  item,
  owner,
}: {
  readonly item: QuestionItem;
  readonly owner: string | null;
}) {
  const { overlayBridge, streamStore, uiStore } = useAppStores();
  const { state } = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const { isPhone } = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  // A wider page can show an agent the owner didn't pick, so there an item the Open items list holds waits to be seen in it.
  const listed = state?.open_items?.find((row) => row.id === item.id);
  useMarkSeen("detail", listed ? (isPhone ? [itemKey(listed)] : []) : item.id ? [item.id] : []);

  const isRunnable = runnable(item);
  const body = item.briefing || item.prompt;
  const page = item.recommendation?.match(expiryPage)?.[1];
  const recText = item.recommendation
    ? item.recommendation +
      (item.rationale
        ? ". " + item.rationale.charAt(0).toUpperCase() + item.rationale.slice(1) + "."
        : "")
    : null;

  return (
    <div data-question={item.id} className={"q" + (isRunnable ? " run" : "")}>
      <div className="t">
        <LinkedText text={(item.id ?? "") + " · " + (item.label ?? "")} />
      </div>
      {owner ? <div className="who2">{owner}</div> : null}
      {body ? (
        <div className="b">
          <RichText text={body} />
        </div>
      ) : null}
      {isRunnable ? (
        <>
          <button
            className="cmd run"
            type="button"
            title="Put it in the send box as a ! command. Nothing is sent."
            onClick={() => overlayBridge?.fillCommand(item)}
          >
            {item.command}
          </button>
          {hasDir(item) ? <div className="from">{"Run from " + item.run_from}</div> : null}
        </>
      ) : item.command ? (
        <div className="cmd">{item.command + (item.run_from ? "\n(from " + item.run_from + ")" : "")}</div>
      ) : null}
      {item.needed_for ? <div className="b">{"Needed for: " + item.needed_for}</div> : null}
      {recText ? (
        <div className="rec">
          <b>Recommend: </b>
          {page && item.recommendation ? (
            <>
              <RichText text={item.recommendation.slice(0, -page.length)} />
              <a href={page === "the Maestro page" ? window.location.pathname : page}>{page}</a>
              <RichText text={recText.slice(item.recommendation.length)} />
            </>
          ) : <RichText text={recText} />}
        </div>
      ) : null}
      {item.unsure ? <div className="uns">{"Unsure: " + item.unsure}</div> : null}
      <div className="f">
        <span>{"kind: " + item.kind}</span>
        <span>{"urgency: " + (item.urgency || "soon")}</span>
        {(item.blocks || []).map((b, index) => (
          <span key={index}>{"blocks " + b}</span>
        ))}
      </div>
      {!owner ? <QuestionThumbs itemId={item.id} /> : null}
    </div>
  );
}
