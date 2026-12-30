import { flushSync } from "react-dom";
import { type ReactNode, useEffect, useSyncExternalStore } from "react";
import { utcClock } from "../lib/format.ts";
import { listRows as projectListRows, needsYou as projectNeedsYou } from "../lib/projections.ts";
import { formatStreamDown, NO_EVENT_SOURCE_TEXT } from "../stores/streamStore.ts";
import { isControllerLoading } from "./ApprovalsList.tsx";
import { useAppStores } from "./AppContext.tsx";
import { useBoard } from "./OpenItems.tsx";
import { BrandMenu } from "./BrandMenu.tsx";
import { RunIcon } from "./RunStrip.tsx";
import { useNewCount } from "./topMarker.ts";
import { TrainIcon } from "./TrainStrip.tsx";

export function TopBar({ children }: { readonly children?: ReactNode }) {
  const { auth, streamStore, chatStore, controllerStore, urgentStore, uiStore, clockStore } = useAppStores();
  const authSnap = useSyncExternalStore(auth.subscribe, auth.getSnapshot);
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const chat = useSyncExternalStore(chatStore.subscribe, chatStore.getSnapshot);
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const urgent = useSyncExternalStore(urgentStore.subscribe, urgentStore.getSnapshot);
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  useSyncExternalStore(clockStore.subscribe, clockStore.getSnapshot);

  useEffect(() => {
    if (document.title !== urgent.title) {
      document.title = urgent.title;
    }
  }, [urgent.title]);

  const state = stream.state;
  const top = state?.top ?? null;
  const alerts = top?.alerts ?? [];
  const firstAlert = alerts[0];
  const mstateClass =
    "pill " + (firstAlert && (firstAlert.kind === "blocked" || firstAlert.kind === "dead") ? "s-blocked" : "s-wait");
  const mstateText = alerts.map((a) => a.text).join(" · ");

  let healthText = "";
  if (stream.unsupported) {
    healthText = NO_EVENT_SOURCE_TEXT;
  } else if (state) {
    const problems: string[] = [];
    if (state.chat_error) problems.push(state.chat_error);
    if (state.sender_error) problems.push("sender: " + state.sender_error);
    if (stream.downVisible) problems.push(formatStreamDown(stream.stateAt));
    if (chat.failed && chat.error !== null) problems.push("chat: " + chat.error);
    healthText = problems.join(" · ");
  } else if (stream.downVisible) {
    healthText = formatStreamDown(stream.stateAt, {
      hasToken: authSnap.apiToken !== null,
      protocol: authSnap.protocol,
      hasState: false,
    });
  } else if (chat.failed && chat.error !== null) {
    healthText = "chat: " + chat.error;
  }
  // Only a page with a controller mount has a train to lose track of.
  const ctlWhy = ctl.mount === null || ctl.controller.ok ? null : ctl.controller.why;
  const trainProblem = ctlWhy !== null && !isControllerLoading(ctlWhy) ? ctlWhy : null;

  let needsYou = 0;
  if (state) {
    const rows = projectListRows(state, ctl.controller, ctl.writesRead);
    for (const row of rows) {
      needsYou += projectNeedsYou(row, state, ctl.writesRead);
    }
  }

  const hasItems = state?.open_items !== undefined;
  const { label: itemsLabel, rows: openRows } = useBoard(state);
  const newCount = useNewCount(state, openRows, ctl);
  const menuLabel = hasItems ? "Lists · " + itemsLabel : ui.pane === "initiatives" ? "Initiatives" : "Agents";
  const showMenuBadge = ui.isPhone && newCount > 0;
  return (
    <header className="top">
      <BrandMenu needsYou={needsYou} unseen={ui.isPhone ? 0 : newCount} />
      <span id="utcclock" className="m">
        {utcClock()}
      </span>
      <button
        id="urgent"
        className="urgcount"
        type="button"
        hidden={urgent.unseenCount === 0}
        onClick={() => {
          flushSync(() => {
            if (ui.drawer || ui.detail) uiStore.closePhoneOverlays();
            uiStore.showTabletChat(true);
          });
          if (ui.view !== "console") {
            uiStore.setView("console");
            const jump = () => urgentStore.jumpToOldest();
            if (typeof requestAnimationFrame === "function") {
              requestAnimationFrame(jump);
            } else {
              setTimeout(jump, 0);
            }
          } else {
            urgentStore.jumpToOldest();
          }
        }}
      >
        {urgent.unseenCount} urgent
      </button>
      <TrainIcon problem={trainProblem} />
      <RunIcon />
      {children}
      <button
        id="menu"
        className="menu"
        type="button"
        hidden={ui.view === "stats"}
        aria-label={menuLabel + (showMenuBadge ? ", " + newCount + " new" : "")}
        aria-controls="drawer"
        aria-expanded={ui.drawer ? "true" : "false"}
        onClick={() => uiStore.toggleDrawer()}
      >
        <span className="burger" aria-hidden="true" />
        <span id="menubadge" className="badge" hidden={!showMenuBadge}>
          {showMenuBadge ? String(newCount) : ""}
        </span>
      </button>
      <div className="top-status">
        <span id="mstate" className={mstateClass} hidden={alerts.length === 0}>
          <span className="dot" />
          <span className="pt">{mstateText}</span>
        </span>
        <span id="health" className="m warn" role="alert">
          {healthText}
        </span>
      </div>
    </header>
  );
}
