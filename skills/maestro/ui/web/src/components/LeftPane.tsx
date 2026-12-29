import { useEffect, useRef, useSyncExternalStore } from "react";
import { agentTitles, visibleAgentRows } from "../lib/leftPaneState.ts";
import { knownToDeploy } from "../lib/controllerParse.ts";
import {
  needsYou as projectNeedsYou,
  prGroupLabel,
  prGroups,
  waitsOnOwner,
} from "../lib/projections.ts";
import { splitIdRefs } from "../lib/idRefs.ts";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import type { LeftPaneTab } from "../stores/uiStore.ts";
import type {
  OpenWait,
  WaitingRow,
} from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { AgentIdentity } from "./AgentIdentity.tsx";
import { ApprovalsList, approvalsLabel } from "./ApprovalsList.tsx";
import { InitiativeList, InitiativeMenu } from "./Initiatives.tsx";
import { OpenItemsList, AnswerResults, SubmitAnswers, useBoard } from "./OpenItems.tsx";
import { StaleNote } from "./StaleNote.tsx";
import { StatusLoading } from "./StatusLoading.tsx";
import { WaitsList } from "./WaitsPane.tsx";

const AGENT_PILL: Readonly<Record<string, string>> = {
  blocked: "s-blocked",
  working: "s-work",
  compacting: "s-work",
  background: "s-work",
  finished: "s-wait",
  idle: "s-fin",
  unknown: "s-dead",
  dead: "s-dead",
};

const KIND_SYMBOLS: Readonly<Record<string, readonly [string, string]>> = {
  claude: ["Cl", "Claude"],
  codex: ["Cx", "Codex"],
  gemini: ["Ge", "Gemini"],
};

function agentPillClass(stateName: string | null | undefined): string {
  const key = stateName || "unknown";
  return Object.prototype.hasOwnProperty.call(AGENT_PILL, key)
    ? AGENT_PILL[key]!
    : "s-dead";
}

function needsLabel(count: number): string {
  return count === 1 ? "1 item needs you" : count + " items need you";
}

function kindSymbolOf(kind: unknown): readonly [string, string] | null {
  if (
    typeof kind !== "string" ||
    !Object.prototype.hasOwnProperty.call(KIND_SYMBOLS, kind)
  ) {
    return null;
  }
  return KIND_SYMBOLS[kind]!;
}

/** The first open wait the agent waits on, from its Waiting on rows, as the Waits list has it. */
function rowWait(
  waiting: unknown,
  waits: readonly OpenWait[] | null | undefined,
): OpenWait | null {
  if (!Array.isArray(waiting) || !Array.isArray(waits)) return null;
  for (const entry of waiting as readonly WaitingRow[]) {
    const found = entry.wait_id
      ? waits.find((wait) => wait.id === entry.wait_id)
      : undefined;
    if (found) return found;
  }
  return null;
}

interface RowReview {
  readonly key: string;
  readonly text: string;
  readonly ref: string | null;
}

/** #995: each review the agent's review waits are for, from its Waiting on rows, at its newest open round ("In review:
 * maestro#989 v84, round 4"), with the PR or issue whose card it opens, when its label is one. */
function rowReviews(waiting: unknown, idPattern: RegExp): RowReview[] {
  if (!Array.isArray(waiting)) return [];
  const newest = new Map<string, NonNullable<WaitingRow["review"]>>();
  for (const entry of waiting as readonly WaitingRow[]) {
    const review = entry && typeof entry === "object" ? entry.review : null;
    if (!review || typeof review.review !== "string" || !review.review)
      continue;
    const seen = newest.get(review.review);
    if (!seen || (review.round ?? 0) > (seen.round ?? 0))
      newest.set(review.review, review);
  }
  return Array.from(newest, ([id, review]) => {
    const label =
      typeof review.label === "string" && review.label ? review.label : null;
    const round =
      typeof review.round === "number" ? ", round " + review.round : "";
    const parts = label ? splitIdRefs(label, idPattern) : [];
    const ref = parts.length === 1 && parts[0]?.ref === label ? label : null;
    return {
      key: id,
      text: "In review: " + (label ? label + " " : "") + id + round,
      ref,
    };
  });
}

function waitLinkText(wait: OpenWait): string {
  return wait.title.split(/\s+/).includes(wait.id)
    ? wait.title
    : wait.id + " " + wait.title;
}

export function LeftPane() {
  const { streamStore, controllerStore, uiStore, overlayStore, overlayBridge } =
    useAppStores();
  const stream = useSyncExternalStore(
    streamStore.subscribe,
    streamStore.getSnapshot,
  );
  const ctl = useSyncExternalStore(
    controllerStore.subscribe,
    controllerStore.getSnapshot,
  );
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);

  const drawerRef = useRef<HTMLDivElement | null>(null);
  const drawerCloseRef = useRef<HTMLButtonElement | null>(null);
  const agentsBoxRef = useRef<HTMLDivElement | null>(null);

  useDialogFocus({
    open: ui.drawer && ui.isPhone,
    containerRef: drawerRef,
    initialFocusRef: drawerCloseRef,
    restoreFocus: !ui.detail,
  });

  const state = stream.state;
  const {board, rows:openRows, label:itemsLabel, store:answers, scope} = useBoard(state);
  const approvalsText = approvalsLabel(ctl);
  useEffect(() => {
    answers.reconcile(scope, state?.item_receipts);
  }, [answers, scope, state?.item_receipts, board.drafts]);
  const unsaved = Object.values(board.drafts).some(draft => draft.status !== "saved");
  useEffect(() => {
    if (!unsaved) return;
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload",warn);
    return () => window.removeEventListener("beforeunload",warn);
  },[unsaved]);
  const idPattern = stream.idPattern;
  const approvalsOn = ui.pane === "approvals";
  const itemsOn = ui.pane === "open-items";
  const waitsOn = ui.pane === "waits";
  const modern = state?.initiatives !== undefined;
  const initiativesOn = ui.pane === "initiatives";
  const activePane: LeftPaneTab = initiativesOn ? "initiatives" :
    itemsOn || approvalsOn || waitsOn ? ui.pane : "agents";
  const showFilter = modern && !approvalsOn && !waitsOn && !itemsOn;

  const handlePickPane = (pane: LeftPaneTab) => {
    overlayBridge?.leaveEngagement();
    uiStore.pickPane(pane);
    if (agentsBoxRef.current) agentsBoxRef.current.scrollTop = 0;
  };

  const handleSelectAgent = (sid: string) => {
    overlayBridge?.leaveEngagement();
    uiStore.selectAgentRow(sid);
    if (uiStore.isPhone()) overlayBridge?.resetDetailScroll();
  };

  const handleOpenWait = (id: string) => {
    overlayBridge?.leaveEngagement();
    uiStore.openWait(id);
    overlayBridge?.resetDetailScroll();
  };

  const deploys = knownToDeploy(ctl.controller);
  const rows = state ? visibleAgentRows(state, ctl.controller, ctl.writesRead, ui.initiativeKeys) : [];
  const hiddenNeeds = state && ui.initiativeKeys.length ?
    visibleAgentRows(state, ctl.controller, ctl.writesRead)
      .reduce((sum, row) => sum + projectNeedsYou(row, state, ctl.writesRead), 0)
      - rows.reduce((sum, row) => sum + projectNeedsYou(row, state, ctl.writesRead), 0) : 0;

  const content = (
    <>
      <div className={itemsOn || showFilter ? "hd initiative-tools" : "hd"} data-list={activePane}>
        <label htmlFor="panepick" className="sr-only">
          List
        </label>
        <select
          id="panepick"
          className="panepick"
          aria-controls="agents"
          value={activePane}
          onChange={(ev) =>
            handlePickPane(ev.currentTarget.value as LeftPaneTab)
          }
        >
          <option value="agents">Agents</option>
          {modern ? <option value="initiatives">Initiatives</option> : null}
          {state?.open_items !== undefined || itemsOn ? <option value="open-items">{itemsLabel}</option> : null}
          <option value="approvals">{approvalsText}</option>
          <option value="waits">Waits</option>
        </select>
        <span
          id="hsort"
          className="hsort"
          hidden={itemsOn || modern || approvalsOn || waitsOn}
        >
          sort: needs you first
        </span>
        {state && showFilter ? <InitiativeMenu state={state} /> : null}
        <button
          ref={drawerCloseRef}
          id="drawerclose"
          className="xbtn"
          type="button"
          aria-label={
            initiativesOn || itemsOn ? "Back to chat" : waitsOn ? "Close the waits list" : "Close the agents list"
          }
          onClick={() => uiStore.closeDrawer()}
        >
          ×
        </button>
      </div>
      {itemsOn && <div className="initiative-summary">
        <strong>{openRows?.length ?? "?"} open {openRows?.length === 1 ? "item" : "items"}</strong>
        <button type="button" className="linkish" onClick={() => {
          overlayBridge?.leaveEngagement();
          uiStore.openQueueItem("history");
          overlayBridge?.resetDetailScroll();
        }}>History</button>
        <AnswerResults state={state} />
      </div>}
      <div id="agents" className="scroll" ref={agentsBoxRef}>
        {itemsOn ? <OpenItemsList state={state} /> : approvalsOn ? (
          <ApprovalsList state={state} />
        ) : waitsOn ? (
          <WaitsList
            state={state}
            selected={ui.wait}
            onOpen={(id) => {
              overlayBridge?.leaveEngagement();
              uiStore.openWait(id);
              overlayBridge?.resetDetailScroll();
            }}
          />
        ) : state ? (
          <>
            {modern && ui.initiativeKeys.length ? <div className="initiative-filter-info">
              {hiddenNeeds > 0 ? hiddenNeeds + " need you outside the filter" : "Filtered"}
              <button className="linkish" onClick={() => uiStore.setInitiatives([])}>Clear</button>
            </div> : null}
            {initiativesOn ? <InitiativeList state={state} /> : (
              <>
                <StaleNote state={state} read="status" />
                {!state.loaded ? (
                  // #1306: above any row a pending write adds, in one place so its slow timer keeps running
                  <div className="empty loadnote">
                    <StatusLoading state={state} />
                  </div>
                ) : null}
                {rows.length === 0 ? (
                  !state.loaded ? null : <div className="ag empty">
                    {ui.initiativeKeys.length ? (
                      <button className="linkish" onClick={() => uiStore.setInitiatives([])}>
                        No matches · Clear filter
                      </button>
                    ) : (
                      "No agents."
                    )}
                  </div>
                ) : (
                  rows.map((row, index) => {
                    const needs = projectNeedsYou(row, state, ctl.writesRead);
                    const prChips = prGroups(row, ctl.controller, state);
                    const kind =
                      "agent" in row ? kindSymbolOf(row.agent) : null;
                    const isSpecial = Boolean(
                      ("other" in row && row.other) ||
                      ("orphans" in row && row.orphans),
                    );
                    const stateName = "state" in row ? row.state : null;
                    const rowKey = row.session_id ?? `row-${index}`;
                    const selected = row.session_id === ui.selected;
                    const seat = state.seats?.seats.find(
                      (candidate) =>
                        candidate.holder?.session_id === row.session_id,
                    );
                    const profile = "rex" in row ? row : null;
                    // #995: a review wait shows as its review; a wait of the agent's own keeps its link below it.
                    const reviews = isSpecial
                      ? []
                      : rowReviews(
                          "waiting" in row ? row.waiting : null,
                          idPattern,
                        );
                    const wait = isSpecial
                      ? null
                      : rowWait(
                          "waiting" in row ? row.waiting : null,
                          state.waits,
                        );
                    // The old detail line only when no wait link says what it's on; it leads with "not watched".
                    const unwatched = "watched" in row && row.watched === false;
                    const meta =
                      !wait && !reviews.length && row.second
                        ? row.second +
                          (row.second_due ? " · " + row.second_due : "")
                        : unwatched
                          ? "not watched"
                          : "";
                    const button = (
                      <button
                        key={rowKey}
                        type="button"
                        className={
                          "ag" +
                          (selected ? " sel" : "")
                        }
                        aria-current={selected ? "true" : undefined}
                        onClick={() => {
                          if (row.session_id) handleSelectAgent(row.session_id);
                        }}
                      >
                        <span className="r1">
                          {row.emoji && !profile ? (
                            <span className="em">{row.emoji}</span>
                          ) : null}
                          <span className="nm">{row.nickname}</span>
                          {kind ? (
                            <span
                              className="kind"
                              data-k={kind[0]}
                              role="img"
                              aria-label={kind[1]}
                              title={kind[1]}
                            />
                          ) : null}
                          {needs && isSpecial ? (
                            <span className="badge">{needs}</span>
                          ) : null}
                          {!isSpecial ? (
                            <span
                              className={"pill " + agentPillClass(stateName)}
                            >
                              <span className="dot" />
                              <span className="pt">
                                {stateName || "unknown"}
                              </span>
                            </span>
                          ) : null}
                        </span>
                        {(needs && !isSpecial) || prChips.length ? (
                          <span className="agchips">
                            {needs && !isSpecial ? (
                              <span
                                className="badge needs"
                                role="img"
                                title={needsLabel(needs)}
                                aria-label={needsLabel(needs)}
                              >
                                {needs}
                                <span className="needsq">?</span>
                              </span>
                            ) : null}
                            {prChips.map(({ group, count }) => (
                              <span
                                key={group}
                                className={"badge prs prs-" + group}
                                role="img"
                                title={prGroupLabel(group, count, deploys)}
                                aria-label={prGroupLabel(group, count, deploys)}
                              >
                                {count + " PR"}
                              </span>
                            ))}
                          </span>
                        ) : null}
                        {isSpecial ? (
                          <>
                            {row.description ? (
                              <span className="ds">{row.description}</span>
                            ) : null}
                            {("key" in row && row.key) || row.second ? (
                              <span className="meta">
                                {"key" in row && row.key ? (
                                  <span>{row.key}</span>
                                ) : null}
                                {row.second ? (
                                  <span>
                                    {row.second +
                                      (row.second_due
                                        ? " · " + row.second_due
                                        : "")}
                                  </span>
                                ) : null}
                              </span>
                            ) : null}
                          </>
                        ) : (
                          <>
                            {modern ? <span className="agent-initiatives">{agentTitles(state, "initiatives" in row ? row.initiatives : [])}</span> : null}
                            {meta ? <span className="meta">{meta}</span> : null}
                          </>
                        )}
                      </button>
                    );
                    if (!profile && !wait && !reviews.length) return button;
                    return (
                      <div
                        key={rowKey}
                        className={
                          "agent-row" + (profile ? " with-identity" : "")
                        }
                      >
                        {profile ? (
                          <AgentIdentity agent={profile} seat={seat}
                            playing={waitsOnOwner(profile, ctl.controller, state, ctl.writesRead)} />
                        ) : null}
                        {button}
                        {reviews.map((review) =>
                          review.ref ? (
                            <button
                              key={review.key}
                              type="button"
                              className="agwait"
                              onClick={() =>
                                overlayStore.openIdCard(review.ref!)
                              }
                            >
                              {review.text}
                            </button>
                          ) : (
                            <span key={review.key} className="agwait">
                              {review.text}
                            </span>
                          ),
                        )}
                        {wait ? (
                          <button
                            type="button"
                            className="agwait"
                            onClick={() => handleOpenWait(wait.id)}
                          >
                            {waitLinkText(wait)}
                          </button>
                        ) : null}
                      </div>
                    );
                  })
                )}
              </>
            )}
          </>
        ) : null}
      </div>
      {itemsOn && <SubmitAnswers state={state} />}
    </>
  );

  return (
    <div
      ref={drawerRef}
      className="card list"
      id="drawer"
      tabIndex={ui.drawer && ui.isPhone ? -1 : undefined}
      role={ui.drawer && ui.isPhone ? "dialog" : undefined}
      aria-modal={ui.drawer && ui.isPhone ? "true" : undefined}
      aria-label={
        ui.drawer && ui.isPhone
          ? approvalsOn
            ? approvalsText
            : itemsOn ? itemsLabel : initiativesOn ? "Initiatives" : "Agents"
          : undefined
      }
    >
      {content}
    </div>
  );
}
