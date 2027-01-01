import { useCallback, useEffect, useLayoutEffect, useRef, useSyncExternalStore } from "react";
import { flushSync } from "react-dom";
import { OPEN_WRITE_STATES, writeNeedsDismissal, writeViewable, type ParsedProductionWrite } from "../lib/controllerParse.ts";
import { ownerWords, span, writeRan, writeStateLabel, writeWindow } from "../lib/format.ts";
import { InitiativeDetail, revisit } from "./Initiatives.tsx";
import { membershipFailed, visibleAgentRows } from "../lib/leftPaneState.ts";
import {
  mergeFinal as projectMergeFinal,
  trainStateOf as projectTrainStateOf,
  waitsOnOwner,
  writesFor as projectWritesFor,
  type OrphanRow,
  type SyntheticOtherRow,
} from "../lib/projections.ts";
import { prUrl } from "../lib/urls.ts";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import type { AgentRow, OtherItemsRow, StateResponse } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { StaleNote } from "./StaleNote.tsx";
import { StatusLoading } from "./StatusLoading.tsx";
import { AttachmentsSection } from "./AttachmentsSection.tsx";
import { EngagementView } from "./EngagementView.tsx";
import { LastSaid } from "./LastSaid.tsx";
import { PrList } from "./PrList.tsx";
import { QuestionCard } from "./QuestionCard.tsx";
import { AgentIdentity } from "./AgentIdentity.tsx";
import { UnblockSection } from "./UnblockSection.tsx";
import { LinkedText, RichText } from "./RichText.tsx";
import { WaitDescription } from "./WaitDescription.tsx";
import { OpenItemDetail, OpenItemNav, useBoard } from "./OpenItems.tsx";
import { WaitDetail } from "./WaitsPane.tsx";
import { useTrakkerName } from "./TrakkerName.tsx";

function WaitIcon({ kind }: { readonly kind: string }) {
  return (
    <svg
      viewBox="0 0 16 16"
      width="14"
      height="14"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {kind === "park" ? (
        <path d="M5.5 3.5v9M10.5 3.5v9" />
      ) : kind === "mech" ? (
        <>
          <circle cx="8" cy="8" r="5.5" />
          <path d="M8 5v3.25l2 1.25" />
        </>
      ) : kind === "dep" ? (
        <path d="M6.5 9.5 9.5 6.5M5.25 7.25 4 8.5a2.5 2.5 0 0 0 3.5 3.5l1.25-1.25M10.75 8.75 12 7.5A2.5 2.5 0 0 0 8.5 4L7.25 5.25" />
      ) : (
        <circle cx="8" cy="8" r="2" fill="currentColor" stroke="none" />
      )}
    </svg>
  );
}

const WRITE_PILL: Readonly<Record<string, string>> = {
  proposed: "s-wait",
  approved: "s-work",
  launching: "s-work",
  running: "s-work",
  succeeded: "s-fin",
  failed: "s-blocked",
  unknown: "s-blocked",
};

/** One production write: on its proposer's screen, and in the top bar's list of those under way (#1638). */
export function WriteRow({ w, onDismissed }: { readonly w: ParsedProductionWrite; readonly onDismissed?: () => void }) {
  const { controllerStore } = useAppStores();
  const snap = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const viewable = writeViewable(w);
  const open = OPEN_WRITE_STATES.has(w.state);
  const dismissible = writeNeedsDismissal(w.state);
  const pillCls = Object.prototype.hasOwnProperty.call(WRITE_PILL, w.state)
    ? WRITE_PILL[w.state]!
    : "s-dead";
  const since = [
    writeRan(w),
    w.proposer ? "by " + w.proposer : null,
    w.proposedAt ? "proposed " + w.proposedAt : null,
    w.ref,
    open && w.expiresAt ? "expires " + w.expiresAt : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const result = !open
    ? [w.reason || (w.exitCode !== null ? "Exit code " + w.exitCode : null), w.endedAt].filter(Boolean).join(" · ")
    : "";
  return (
    <div className={"went " + w.state}>
      <div className="l1">
        <span className="wid">{"Write " + w.id}</span>
        <span className={"pill " + pillCls}>
          <span className="dot" />
          <span className="pt" role="status">
            {writeStateLabel(w)}
          </span>
        </span>
        <span className="since">{since}</span>
        {viewable ? (
          <button className="wview" type="button" onClick={() => controllerStore.openWrite(w.id)}>
            View
          </button>
        ) : dismissible ? (
          <button
            className="wdismiss"
            type="button"
            aria-label={"Dismiss write " + w.id}
            onClick={() => {
              flushSync(() => controllerStore.dismissWrite(w.id));
              onDismissed?.();
            }}
          >
            Dismiss
          </button>
        ) : null}
      </div>
      {w.why ? <div className="wwhy">{w.why}</div> : null}
      {w.seriesCount > 0 ? (
        <div className="wsn">{"A series of " + w.seriesCount + " files, run in order with one approval"}</div>
      ) : null}
      {open && w.startAt ? <div className="wwin">{writeWindow(w.startAt, w.endAt)}</div> : null}
      {result ? <div className="wend">{result}</div> : null}
      {viewable && snap.writeNote?.id === w.id ? (
        <div
          className={"apnote" + (snap.writeNote.bad ? " bad" : "")}
          role={snap.writeNote.bad ? "alert" : "status"}
        >
          {snap.writeNote.text}
        </div>
      ) : null}
    </div>
  );
}

function WritesSection({
  agent,
  state,
}: {
  readonly agent: { readonly session_id?: string | null; readonly other?: boolean };
  readonly state: StateResponse;
}) {
  const { controllerStore } = useAppStores();
  const snap = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const list = projectWritesFor(agent, state, snap.writesRead);
  if (!list.length) return null;

  return (
    <div className="sec">
      <h3>
        {"Production writes · " + list.length}
        <span className="src">
          {"release controller: writes[] " +
            (agent.other ? "no listed agent proposed" : "by proposer_session")}
        </span>
      </h3>
      {!snap.controller.ok ? (
        <div className="ctlnote" role="alert">{"Showing the last read: " + snap.controller.why}</div>
      ) : null}
      {list.map((w) => <WriteRow key={w.id} w={w} />)}
    </div>
  );
}

function OrphansView({ row }: { readonly row: OrphanRow }) {
  const { controllerStore } = useAppStores();
  const snap = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const ctlNow = snap.controller;

  return (
    <>
      <h2>{row.nickname}</h2>
      <div className="sub">
        Approvable or still moving on the release train, and shown under no listed agent: the agent has ended and left
        the roster, or no session holds the PR
      </div>
      <div className="sec">
        <h3>
          {"PRs · " + row.prs.length}
          <span className="src">
            {"release controller: approvable or moving items no listed agent shows" +
              (ctlNow.factsAge !== null ? " · facts " + span(ctlNow.factsAge) + " old" : "")}
          </span>
        </h3>
        <PrList prs={row.prs} deployedFoldKey={row.session_id + ":deployed"} />
      </div>
    </>
  );
}

function OtherItemsView({
  row,
  state,
}: {
  readonly row: OtherItemsRow | SyntheticOtherRow;
  readonly state: StateResponse;
}) {
  return (
    <>
      <h2>{row.nickname}</h2>
      <div className="sub">
        {row.description + ": no session, a session that has left the roster, or Maestro's own"}
      </div>
      {/* #1306: before status loads, only the controller's writes are known here */}
      {!state.loaded ? <div className="empty"><StatusLoading state={state} /></div> : null}
      {/* v267 r4 f3: the queue isn't read yet, so its open and parked counts would read as empty. */}
      {state.loaded ? <div className="sec">
        <h3>
          {"Open · " + row.questions.length}
          <span className="src">queue: items whose session_id isn&apos;t a listed agent</span>
        </h3>
        {row.questions.map((it, index) => (
          <QuestionCard
            key={(it.id ?? "") + ":" + index}
            item={it}
            owner={ownerWords({
              nickname: it.nickname,
              session_state: it.session_state ?? "unknown",
            })}
          />
        ))}
        {!row.questions.length ? (
          <div className="nothing">None open.</div>
        ) : null}
      </div> : null}
      <WritesSection agent={row} state={state} />
      {state.loaded ? <div className="sec">
        <h3>
          {"Parked · " + row.parked.length}
          <span className="src">queue: parked</span>
        </h3>
        {row.parked.map((p, index) => (
          <div key={(p.id ?? "") + ":" + index} className="w">
            <div className="ic park">⏸</div>
            <div>
              <div className="t">
                <LinkedText text={(p.id ?? "") + " · " + (p.label ?? "")} />
                {p.due ? (
                  <span className={"due" + (p.overdue ? " over" : "")}>{p.due}</span>
                ) : null}
              </div>
              <div className="s">
                {p.condition +
                  " · " +
                  ownerWords({
                    nickname: p.nickname,
                    session_state: p.session_state ?? "unknown",
                  })}
              </div>
            </div>
          </div>
        ))}
        {!row.parked.length ? <div className="nothing">None parked.</div> : null}
      </div> : null}
    </>
  );
}

function AgentDetailView({
  agent,
  state,
  stateAt,
}: {
  readonly agent: AgentRow;
  readonly state: StateResponse;
  readonly stateAt: number;
}) {
  const trakker = useTrakkerName();
  const { auth, controllerStore, uiStore, engagementStore, clockStore, overlayBridge } = useAppStores();
  const ctlSnap = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const credentials = useSyncExternalStore(auth.subscribe, auth.getSnapshot);
  useSyncExternalStore(clockStore.subscribe, clockStore.getSnapshot);
  const ownerConsole = agent.session_id && ui.view === "console"
    && (!ui.isPhone || ui.detail) && (state.mode === "tailnet" || (state.mode === "loopback" && credentials.apiToken));
  const canUnblock = agent.unblockable && ownerConsole;
  // A blocked agent the screen can't reach, such as Claude Code outside Rex, still shows it's blocked.
  const showBlocked = agent.state === "blocked" && ownerConsole;

  const ctlNow = ctlSnap.controller;

  const seat = state.seats?.seats.find((candidate) => candidate.holder?.session_id === agent.session_id);
  const issue = agent.working_on.issue;
  const issueHref = issue ? prUrl(issue.url) : null;
  const prs = agent.working_on.prs.filter((pr) => !projectMergeFinal(pr, ctlNow));
  const engagements = (Array.isArray(agent.engagements) ? agent.engagements : [])
    .filter((e) => e.state !== "done" && e.state !== "dropped");
  const eng = useSyncExternalStore(engagementStore.subscribe, engagementStore.getSnapshot);
  // Back focuses a row once: shown afresh later, after another pane or agent, this page takes no focus.
  useEffect(() => () => engagementStore.dropFocus(), [engagementStore]);
  const focusId = eng.id === null ? eng.focus : null;
  const focusedSeq = useRef<number | null>(null);
  const focusRow = useCallback(
    (el: HTMLButtonElement | null) => {
      if (!el || focusedSeq.current === eng.focusSeq) return;
      focusedSeq.current = eng.focusSeq;
      if (typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "center" });
      el.focus({ preventScroll: true });
    },
    [eng.focusSeq],
  );

  // #1242: one tap opens the engagement page; its Back returns here, to that engagement's row.
  const openAgentEngagement = (
    eid: string,
    engState?: string | null,
    activityAt?: string | null,
    rev?: string | null,
  ) => {
    uiStore.openDetailOverlay();
    void engagementStore.open(eid, eid, agent.nickname, engState ?? null, activityAt ?? null, rev ?? null);
    if (uiStore.isPhone()) overlayBridge?.resetDetailScroll();
  };

  const engStateLabel = (st: string) =>
    st === "waiting_owner" ? "waiting on you" : String(st || "open").replace(/_/g, " ");
  const engStatePill = (st: string) =>
    st === "waiting_owner" ? "s-wait" : st === "blocked" ? "s-blocked" : "s-work";

  return (
    <>
      <StaleNote state={state} read="status" />
      <div className="agent-heading">
        <AgentIdentity agent={agent} seat={seat}
          playing={waitsOnOwner(agent, ctlNow, state, ctlSnap.writesRead)} />
        <h2><span>{agent.nickname}</span></h2>
        {showBlocked ? <span className="pill s-blocked"><span className="dot" />blocked</span> : null}
      </div>
      {issue ? (
        // The owner's design (#1083): the agent's issue first, a plain link with no box.
        <div className="sec">
          <h3>Issues</h3>
          <div className="agissue">
          {issueHref ? (
            <a href={issueHref} target="_blank" rel="noopener noreferrer" title={"from " + issue.source + " · open on GitHub"}>
              {issue.ref}
            </a>
          ) : (
            <span title={"from " + issue.source}>{issue.ref}</span>
          )}
          {issue.inferred ? <span className="inf">{" · inferred"}</span> : null}
          </div>
        </div>
      ) : null}

      {canUnblock && agent.session_id ? (
        <UnblockSection key={agent.session_id} session={agent.session_id} name={agent.nickname} state={agent.state} auth={auth} />
      ) : null}

      {membershipFailed(state) ? <div className="sec">Initiatives unavailable</div> :
        !!agent.initiatives?.length && state.initiatives && <div className="sec">
        <h3>Initiatives</h3>
        {state.initiatives.rows.filter(t => agent.initiatives?.includes(t.slug)).map(t =>
          <button key={t.slug} id={"agent-"+t.slug} className="initiative-entry agent-initiative-link"
            onClick={() => uiStore.openInitiative(t.slug)}>
            <b>{t.title}</b><small className="initiative-state">{[t.state, revisit(t)].filter(Boolean).join(" · ")} ›</small>
          </button>)}
      </div>}
      <div className="sec">
        <h3>Engagements</h3>
        {engagements.length > 0 ? (
          <ul className="engl">
            {engagements.map((e) => {
              const hit = focusId === e.id;
              return (
                <li key={e.id + (hit ? ":" + eng.focusSeq : "")}>
                  <button
                    type="button"
                    className={"engm" + (hit ? " hit" : "")}
                    ref={hit ? focusRow : undefined}
                    onClick={() => openAgentEngagement(e.id, e.state, e.activity_at, e.rev)}
                  >
                    <span className="engm-id">{e.id}</span>
                    <span className="engm-ttl">{e.title}</span>
                    <span className="engm-meta">
                      <span className={"pill " + engStatePill(e.state)}>
                        <span className="dot" />
                        {engStateLabel(e.state)}
                      </span>
                      {(Array.isArray(e.prs) ? e.prs : []).filter((pr) => {
                        const ctl = ctlNow.ok ? (ctlNow.items.get(pr.ref) ?? null) : null;
                        const ts = projectTrainStateOf(pr, ctlNow);
                        if (pr.state === "deployed" || pr.state === "dropped" || pr.state === "abandoned") return false;
                        if (pr.train_state === "deployed") return false;
                        if (pr.github === "closed-unmerged" || pr.github === "deployed") return false;
                        if (ctl?.state === "deployed" || ctl?.state === "dropped" || ctl?.state === "abandoned") return false;
                        if (ts === "deployed" || ts === "dropped" || ts === "abandoned") return false;
                        if (projectMergeFinal(pr, ctlNow)) return false;
                        return true;
                      }).map((pr) => {
                        const ts = projectTrainStateOf(pr, ctlNow);
                        const shownTs = ts && ts !== "none" ? ts : null;
                        return (
                          <span key={pr.ref} className="engm-pr">
                            <span className="engm-pr-ref">{pr.ref}</span>
                            {shownTs ? <span className={"engm-pr-st ts-" + shownTs}>{shownTs}</span> : null}
                          </span>
                        );
                      })}
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
        ) : (
          <div className="nothing">No engagements.</div>
        )}
      </div>

      {prs.length > 0 ? (
        <div className="sec">
          <h3>PRs</h3>
          <PrList prs={prs} deployedFoldKey={(agent.session_id ?? "") + ":deployed"} />
          {!ctlNow.ok ? <div className="ctlnote" role="alert">{ctlNow.line}</div> : null}
        </div>
      ) : null}

      <div className="sec">
        <h3>{"Open questions · " + agent.questions.length}</h3>
        {agent.blocked_prompt ? (
          <div className="q">
            <div className="t">Blocked on a prompt</div>
            <div className="cmd">{agent.blocked_prompt}</div>
            <div className="f">
              {"roster: blocked_prompt · " +
                (agent.open_question
                  ? "tell " + trakker + " your answer, or answer it in the agent's Rex block"
                  : "answer it in the agent's Rex block")}
            </div>
          </div>
        ) : null}
        {agent.open_question ? (
          <div className="q">
            <div className="t">Asking in a dialog</div>
            <div className="b">{agent.open_question}</div>
            <div className="f">roster: open_question</div>
          </div>
        ) : null}
        {agent.questions.map((it, index) => (
          <QuestionCard key={(it.id ?? "") + ":" + index} item={it} owner={null} />
        ))}
        {!agent.questions.length && !agent.blocked_prompt && !agent.open_question ? (
          <div className="nothing">Nothing open for you.</div>
        ) : null}
      </div>

      <WritesSection agent={agent} state={state} />

      <div className="sec">
        <h3>Waiting on</h3>
        {agent.waiting.map((w, index) => (
          <div key={index} className="w">
            <div className={"ic " + w.icon}>
              <WaitIcon kind={w.icon} />
            </div>
            <div>
              <div className="t">
                <LinkedText text={w.title} />
                {w.due ? (
                  <span className={"due" + (w.overdue ? " over" : "")}>{w.due}</span>
                ) : null}
              </div>
              {w.sub ? (
                <div className="s">
                  <LinkedText text={w.sub} />
                </div>
              ) : null}
              <WaitDescription text={w.description} />
            </div>
          </div>
        ))}
        {!agent.waiting.length ? (
          <div className="nothing">
            Nothing: no parked item, no mechanical wait, no ledger dependency.
          </div>
        ) : null}
      </div>

      <AttachmentsSection agent={agent} />

      <LastSaid sessionId={agent.session_id} last={agent.last} stateAt={stateAt} popOut />
    </>
  );
}

export function DetailHeader({
  onBack,
  onClose,
}: {
  readonly onBack: () => void;
  readonly onClose: () => void;
}) {
  const { uiStore, engagementStore, streamStore } = useAppStores();
  const { state } = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const {label:itemsLabel} = useBoard(state);
  const trakker = useTrakkerName();
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const eng = useSyncExternalStore(engagementStore.subscribe, engagementStore.getSnapshot);
  const headerRef = useRef<HTMLDivElement | null>(null);
  const backBtnRef = useRef<HTMLButtonElement | null>(null);
  const phoneDetailOpen = ui.detail && ui.isPhone;
  const getDetailContainers = useCallback(
    () => [typeof document !== "undefined" ? document.getElementById("detail") : null],
    [],
  );
  const canRestoreTo = useCallback((el: HTMLElement) => !el.closest("#drawer"), []);
  const getRestoreFallback = useCallback(
    () => (typeof document !== "undefined" ? document.getElementById("menu") : null),
    [],
  );

  useDialogFocus({
    open: phoneDetailOpen,
    containerRef: headerRef,
    initialFocusRef: backBtnRef,
    extraContainers: getDetailContainers,
    restoreFocus: !ui.drawer,
    canRestoreTo,
    restoreFallback: getRestoreFallback,
  });

  let backLabel: string;
  if (eng.id !== null && eng.task !== null) {
    backLabel = "\u2190 " + eng.id;
  } else if (eng.id !== null && eng.from !== null) {
    backLabel = "\u2190 " + eng.from;
  } else if (ui.chatLink === "engagement" || (ui.chatLink && eng.id === null && !ui.initiative)) {
    backLabel = "‹ " + (ui.chatTab === "status" ? "Status" : trakker);
  } else if (eng.id !== null) {
    backLabel = "‹ Back";
  } else if (ui.initiative) {
    backLabel = ui.pane === "initiatives" ? "‹ Initiatives" : "‹ Back";
  } else if (ui.pane === "open-items") {
    backLabel = "‹ " + itemsLabel;
  } else if (ui.pane === "waits") {
    backLabel = "‹ Waits";
  } else {
    backLabel = "‹ Agents";
  }

  return (
    <div
      ref={headerRef}
      id="dethd"
      className="dethd"
      tabIndex={phoneDetailOpen ? -1 : undefined}
      role={phoneDetailOpen ? "dialog" : undefined}
      aria-modal={phoneDetailOpen ? "true" : undefined}
      aria-label={phoneDetailOpen ? "Details" : undefined}
    >
      <button ref={backBtnRef} id="detback" type="button" onClick={onBack}>
        <span className="bk-t">{backLabel}</span>
      </button>
      <button id="detclose" className="xbtn" type="button" aria-label="Back to the chat" onClick={onClose}>
        ×
      </button>
    </div>
  );
}

export function DetailPane() {
  const { streamStore, controllerStore, uiStore, engagementStore, overlayBridge } = useAppStores();
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const eng = useSyncExternalStore(engagementStore.subscribe, engagementStore.getSnapshot);
  const detailRef = useRef<HTMLDivElement | null>(null);

  const state = stream.state;
  const selectedWait = state?.waits?.find((wait) => wait.id === ui.wait);
  const waitId = selectedWait?.id;
  const rows = state ? visibleAgentRows(state, ctl.controller, ctl.writesRead, ui.initiativeKeys) : [];
  const selectedRow = state ? (rows.find((row) => row.session_id === ui.selected) ?? null) : null;

  // On a tablet the Waits page scrolls as a whole: bring a wait, or the initiative opened from it, back into view.
  const waitsTarget = waitId ?? (ui.pane === "waits" ? ui.initiative : null);
  useLayoutEffect(() => {
    if (!waitsTarget || !window.matchMedia?.("(600px < width <= 900px)").matches) return;
    detailRef.current?.querySelector<HTMLElement>(".wait-detail > h2, .initiative-detail")?.scrollIntoView?.({ block: "start" });
  }, [waitsTarget]);

  const openEngagement = (eid: string) => {
    uiStore.openDetailOverlay();
    void engagementStore.open(eid);
    if (uiStore.isPhone()) overlayBridge?.resetDetailScroll();
  };

  let content;
  if (eng.id !== null) {
    content = <EngagementView />;
  } else if (ui.initiative && state && !state.loaded) {
    // v267 r4 f2: a loading snapshot lists no initiatives; the open one waits for status rather than reading as gone.
    content = <div className="empty"><StatusLoading state={state} /></div>;
  } else if (ui.initiative && state) {
    content = <InitiativeDetail key={ui.initiative} slug={ui.initiative} state={state}/>;
  } else if (ui.pane === "open-items") {
    content = <><OpenItemDetail state={state} id={ui.openItem} /><OpenItemNav state={state} id={ui.openItem} /></>;
  } else if (selectedWait) {
    content = <WaitDetail wait={selectedWait} onOpenInitiative={(slug) => uiStore.openInitiative(slug)} />;
  } else if (ui.pane === "waits") {
    content = <div className="empty">{ui.wait ? "Wait details aren’t available." : "No wait selected."}</div>;
  } else if (ui.pane === "initiatives" && state && !state.loaded) {
    content = <div className="empty"><StatusLoading state={state} /></div>;
  } else if (ui.pane === "initiatives" && state) {
    content = <><h2>Owner inbox</h2>
      {state.agents.flatMap(a => a.questions ?? []).map(it =>
        <QuestionCard key={it.id} item={it} owner={null} />)}
      {!state.agents.some(a => a.questions?.length) && <div className="nothing">Nothing open for you.</div>}
      <p className="sub">Select an initiative to see its plan and notes.</p></>;
  } else if (!selectedRow || !state) {
    content = (
      <div className="empty">
        {state && state.loaded ? "No agent selected." : <StatusLoading state={state} />}
      </div>
    );
  } else if ("orphans" in selectedRow && selectedRow.orphans) {
    content = <OrphansView row={selectedRow} />;
  } else if ("other" in selectedRow && selectedRow.other) {
    content = <OtherItemsView row={selectedRow} state={state} />;
  } else {
    content = (
      <AgentDetailView agent={selectedRow as AgentRow} state={state} stateAt={stream.stateAt} />
    );
  }

  return (
    <div ref={detailRef} className="card det" id="detail">
      {content}
    </div>
  );
}
