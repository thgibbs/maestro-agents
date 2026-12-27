import { flushSync } from "react-dom";
import { createRoot, type Root } from "react-dom/client";
import { App } from "./components/App.tsx";
import { AppStoresProvider, type AppStores } from "./components/AppContext.tsx";
import { nearBottom } from "./components/ChatPane.tsx";
import { statusLoaded } from "./components/StatusLoading.tsx";
import { createApiClient } from "./lib/apiClient.ts";
import { reconcileUiWithState, visibleAgentRows } from "./lib/leftPaneState.ts";
import { createTrainClient } from "./lib/trainClient.ts";
import { createAttachmentsStore, pauseVideosIn } from "./stores/attachmentsStore.ts";
import { createAuthStore } from "./stores/auth.ts";
import { createChatStore } from "./stores/chatStore.ts";
import { createClockStore } from "./stores/clockStore.ts";
import { createComposerStore } from "./stores/composerStore.ts";
import { createControllerStore, type TrainReasonKind } from "./stores/controllerStore.ts";
import { createEngagementStore } from "./stores/engagementStore.ts";
import { createOverlayStore } from "./stores/overlayStore.ts";
import { createSettingsStore } from "./stores/settingsStore.ts";
import { createStatsStore } from "./stores/statsStore.ts";
import { createStreamStore } from "./stores/streamStore.ts";
import { createToolStore } from "./stores/toolStore.ts";
import { createTrakkerRestartStore } from "./stores/trakkerRestartStore.ts";
import { createUiStore } from "./stores/uiStore.ts";
import { createUrgentStore } from "./stores/urgentStore.ts";
import type { AgentRow, QuestionItem, StateResponse } from "./types/api.ts";

function ensureAppRoot(doc: Document): HTMLElement {
  const existing = doc.getElementById("root");
  if (existing) return existing;
  // Mixed-version deploy safety: an older cached index.html without #root still holds the static shell.
  doc.body.textContent = "";
  const host = doc.createElement("div");
  host.id = "root";
  doc.body.appendChild(host);
  return host;
}

export function mountApp(
  stores: AppStores,
  handlers: {
    readonly onCloseDrawer: () => void;
    readonly onBackToDrawer: () => void;
    readonly onCloseDetail: () => void;
  },
  doc: Document = document,
): Root {
  const host = ensureAppRoot(doc);
  const root = createRoot(host);
  // Flush the initial mount synchronously so DOMContentLoaded leaves no empty shell before store init.
  flushSync(() => {
    root.render(
      <AppStoresProvider stores={stores}>
        <App
          onCloseDrawer={handlers.onCloseDrawer}
          onBackToDrawer={handlers.onBackToDrawer}
          onCloseDetail={handlers.onCloseDetail}
        />
      </AppStoresProvider>,
    );
  });
  return root;
}

export function bootstrap(doc: Document = document): void {
  const byId = <T extends HTMLElement = HTMLElement>(id: string): T | null =>
    doc.getElementById(id) as T | null;

  const auth = createAuthStore({ pageElement: byId("page") });
  if (auth.getSnapshot().redirected) return;
  const base = auth.getBase();
  const apiClient = createApiClient({ base, getToken: () => auth.getApiToken() });
  const trainClient = createTrainClient({ credential: auth.getControllerCredential() });
  const streamStore = createStreamStore({ base, getToken: () => auth.getApiToken() });
  const clockStore = createClockStore();
  const overlayStore = createOverlayStore({ apiClient });
  const settingsStore = createSettingsStore({ apiClient });
  const toolStore = createToolStore({ apiClient });
  const trakkerRestartStore = createTrakkerRestartStore({ apiClient });
  let state: StateResponse | null = null;

  const chatStore = createChatStore({ apiClient });
  const engagementStore = createEngagementStore({ apiClient });
  const statsStore = createStatsStore({ apiClient });
  const uiStore = createUiStore({
    base,
    onPhoneSync(snap) {
      const page = byId("page");
      if (page) page.className = snap.pageClass;
      urgentStore.handleCoverageChange(snap.chatCovered);
    },
    onBeforeCloseDetail() {
      engagementStore.leave();
    },
    onViewportChange(apply) {
      const log = byId("log");
      const stick = log ? nearBottom(log) : false;
      apply();
      if (stick && log) log.scrollTop = log.scrollHeight;
    },
  });
  const urgentStore = createUrgentStore({
    apiClient,
    getChat: () => chatStore.getSnapshot(),
    isCovered: () => uiStore.chatCovered(),
  });
  const attachmentsStore = createAttachmentsStore({
    apiClient,
    base,
    getSelectedSessionId: () => uiStore.getSnapshot().selected,
    getSelectedAgent: (): AgentRow | null => {
      const sel = uiStore.getSnapshot().selected;
      if (!state || !sel) return null;
      const found = state.agents.find((x) => x.session_id === sel);
      return found && !("other" in found && found.other) ? (found as AgentRow) : null;
    },
  });
  const composerStore = createComposerStore({
    apiClient,
    base,
    onSent(sentText, source) {
      // Clear the chat box only while it still holds what went.
      const box = source instanceof HTMLTextAreaElement ? source : byId<HTMLTextAreaElement>("box");
      const cleared = Boolean(box && box.value === sentText);
      if (cleared && box) box.value = "";
      // Ask for a refresh without holding the send guard on the poll loop.
      void chatStore.poll().then(() => {
        const log = byId("log");
        if (log) log.scrollTop = log.scrollHeight;
      });
      return cleared;
    },
  });

  const activeTrainInputs: Record<TrainReasonKind, HTMLInputElement | null> = {
    override: null,
    abandon: null,
  };
  let activeRejectInput: HTMLInputElement | null = null;
  let activeFillCommand: ((item: QuestionItem) => void) | null = null;

  const controllerStore = createControllerStore({
    trainClient,
    apiClient,
    // A hidden page reads the controller once it's visible again (#1302).
    mayReadAgain: () => doc.visibilityState === "visible",
    isTrainReasonActive(kind) {
      const field = activeTrainInputs[kind];
      return Boolean(field && (doc.activeElement === field || field.value.length > 0));
    },
    isWriteReasonActive() {
      return Boolean(
        activeRejectInput &&
          (doc.activeElement === activeRejectInput || activeRejectInput.value.length > 0),
      );
    },
    onTrainDisarm(kind) {
      if ((kind === "override" || kind === "abandon") && activeTrainInputs[kind]) {
        activeTrainInputs[kind]!.value = "";
      }
    },
  });

  function selectAgent(sid: string, questionId?: string): void {
    const ctl = controllerStore.getSnapshot();
    const hiddenByFilter = Boolean(
      uiStore.getSnapshot().initiativeKeys.length &&
        state &&
        !visibleAgentRows(state, ctl.controller, ctl.writesRead, uiStore.getSnapshot().initiativeKeys).some(
          (a) => a.session_id === sid && (!questionId || ("questions" in a && a.questions?.some(q => q.id === questionId))),
        ),
    );
    uiStore.selectAgentByName(sid, hiddenByFilter);
    engagementStore.leave();
    const detail = byId("detail");
    if (uiStore.isPhone() && detail) detail.scrollTop = 0;
  }

  function openLinked(ref: string): void {
    // On a phone with nothing over the chat, the link was tapped there, and Back returns to it.
    const inChat = !uiStore.chatCovered();
    const isEngagement = /^e\d+(\.t\d+)?$/.test(ref);
    if (isEngagement) {
      uiStore.showTabletChat(false);
      uiStore.openDetailOverlay();
      void engagementStore.open(ref.split(".")[0]!, ref);
    } else if (/^q\d+$/.test(ref)) {
      // Leaving an engagement checks what's behind it, which must be the item by then, not what the link left.
      uiStore.pickPane("open-items");
      uiStore.openQueueItem(ref);
      engagementStore.leave();
    } else {
      const sid = state?.agents.find((a) => !("other" in a && a.other) && a.nickname === ref)?.session_id;
      if (!sid) return;
      uiStore.pickPane("agents");
      selectAgent(sid);
    }
    const detail = byId("detail");
    if (detail) detail.scrollTop = 0;
    if (inChat) uiStore.markChatLink(isEngagement ? "engagement" : "pane");
  }

  function closeDrawer(): void {
    uiStore.closeDrawer();
  }
  function closeDetail(): void {
    uiStore.closeDetail();
  }
  function backToDrawer(): void {
    const uiSnap = uiStore.getSnapshot();
    const engSnap = engagementStore.getSnapshot();
    if (engSnap.id !== null && engSnap.task !== null) {
      engagementStore.closeTask();
      return;
    }
    if (engSnap.id !== null && engSnap.from !== null) {
      engagementStore.backToAgent();
      return;
    }
    if (uiSnap.chatLink === "engagement") {
      closeDetail();
      return;
    }
    if (engSnap.id !== null && (uiSnap.initiative || uiSnap.wait !== null || uiSnap.selected)) {
      engagementStore.close();
      return;
    }
    engagementStore.leave();
    if (uiSnap.initiative) uiStore.backInitiative();
    else if (uiSnap.chatLink) closeDetail();
    else uiStore.backToDrawer();
  }

  let prevUi = uiStore.getSnapshot();
  let inReconcileUi = false;
  function reconcileUi(): void {
    if (!state || inReconcileUi) return;
    inReconcileUi = true;
    try {
      const ctlSnap = controllerStore.getSnapshot();
      reconcileUiWithState(uiStore, state, ctlSnap.controller, ctlSnap.writesRead, {
        engagementOpen: engagementStore.getSnapshot().id !== null,
      });
    } finally {
      inReconcileUi = false;
    }
  }
  uiStore.subscribe(() => {
    const next = uiStore.getSnapshot();
    const prev = prevUi;
    prevUi = next;
    if (!state || inReconcileUi) return;
    const filterChanged = next.filterSeq !== prev.filterSeq;
    if (filterChanged) reconcileUi();
    const after = uiStore.getSnapshot();
    if (
      filterChanged ||
      after.selected !== prev.selected ||
      after.pane !== prev.pane
    ) {
      void attachmentsStore.sync();
    }
  });

  let prevCtl = controllerStore.getSnapshot();
  controllerStore.subscribe(() => {
    const next = controllerStore.getSnapshot();
    const prev = prevCtl;
    prevCtl = next;
    if (state && (next.controllerChangeSeq !== prev.controllerChangeSeq || next.writesRead !== prev.writesRead)) {
      const was = uiStore.getSnapshot().selected;
      reconcileUi();
      if (uiStore.getSnapshot().selected !== was) void attachmentsStore.sync();
    }
  });

  let prevEng = engagementStore.getSnapshot();
  engagementStore.subscribe(() => {
    const next = engagementStore.getSnapshot();
    const prev = prevEng;
    prevEng = next;
    // A link followed out of the engagement the chat opened: the pane it leads to is what Back closes to the chat now.
    if (next.id === null && uiStore.getSnapshot().chatLink === "engagement") uiStore.markChatLink("pane");
    if (next.id === null && prev.id !== null && state) {
      reconcileUi();
    }
  });

  // The controller is read under the release loop's lock (#1302): a hidden page leaves it alone. On becoming
  // visible the stream reopens whole (#1301) and its fresh state reads it once; failing that, the next tick does.
  // Nothing the hidden tab's title shows comes from it.
  const pageVisible = () => doc.visibilityState === "visible";
  function pollController(): void {
    if (pageVisible()) void controllerStore.poll();
  }

  function onVisibility(): void {
    const visible = pageVisible();
    streamStore.handleVisibility(visible);
    urgentStore.handleVisibility(visible);
  }

  let firstRoster = true;
  function applyState(next: StateResponse): void {
    state = next;
    if (next.loaded) statusLoaded();
    // v267 r4 f1: an Approvals link needs no roster, so it opens while status is still loading.
    else if (firstRoster) uiStore.startListLink();
    if (firstRoster && next.loaded) {
      firstRoster = false;
      if (next.initiatives !== undefined) uiStore.startInitiatives();
    }
    urgentStore.applyServerSeen(state.urgent_seen);
    reconcileUi();
    void attachmentsStore.sync();
    controllerStore.syncMount(state);
    controllerStore.applyServerDismissed(state.dismissed_writes);
    pollController();
  }

  let prevStream = streamStore.getSnapshot();
  streamStore.subscribe(() => {
    const next = streamStore.getSnapshot();
    const prev = prevStream;
    prevStream = next;
    if (next.unsupported && !prev.unsupported) return;
    if (next.state !== prev.state && next.state !== null) {
      applyState(next.state);
    }
    if (next.chatEvents !== prev.chatEvents) {
      void chatStore.poll();
    }
    if (next.urgentSeen !== prev.urgentSeen && next.urgentSeen !== null) {
      urgentStore.applyServerSeen(next.urgentSeen);
    }
  });

  function tick(): void {
    streamStore.check();
    if (chatStore.getSnapshot().failed) void chatStore.poll();
    clockStore.bump();
    pollController();
  }

  const start = () => {
    mountApp(
      {
        auth,
        apiClient,
        streamStore,
        chatStore,
        composerStore,
        controllerStore,
        urgentStore,
        uiStore,
        clockStore,
        attachmentsStore,
        engagementStore,
        overlayStore,
        settingsStore,
        statsStore,
        toolStore,
        trakkerRestartStore,
        overlayBridge: {
          openAgent(agentSid, questionId) {
            engagementStore.leave();
            uiStore.pickPane("agents");
            selectAgent(agentSid, questionId);
          },
          openLinked,
          pauseInlineVideos() {
            const detail = byId("detail");
            if (detail) pauseVideosIn(detail);
          },
          registerRejectInput(input) {
            activeRejectInput = input;
          },
          registerTrainReasonInput(kind, input) {
            activeTrainInputs[kind] = input;
          },
          leaveEngagement() {
            engagementStore.leave();
          },
          resetDetailScroll() {
            const detail = byId("detail");
            if (detail) detail.scrollTop = 0;
          },
          fillCommand(item) {
            activeFillCommand?.(item);
          },
          registerFillCommand(fn) {
            activeFillCommand = fn;
          },
        },
      },
      {
        onCloseDrawer: closeDrawer,
        onBackToDrawer: backToDrawer,
        onCloseDetail: closeDetail,
      },
      doc,
    );

    doc.addEventListener("visibilitychange", onVisibility);
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("storage", (ev) => {
        urgentStore.handleStorageEvent(ev.key);
        controllerStore.handleStorageEvent(ev.key);
      });
    }
    urgentStore.init();
    uiStore.init();
    doc.addEventListener("keydown", (ev) => {
      uiStore.handleKeydown(ev, {
        isLightboxOpen: () => attachmentsStore.getSnapshot().lightbox.open,
        closeLightbox: () => attachmentsStore.closeLightbox(),
        isIdPopOpen: () => overlayStore.getSnapshot().idCard.open,
        closeIdPop: () => overlayStore.closeIdCard(),
        isPrPopOpen: () => overlayStore.getSnapshot().prPop.open,
        closePrPop: () => overlayStore.closePrPop(),
        isWritePopOpen: () => controllerStore.getSnapshot().writeOpen !== null,
        closeWritePop: () => controllerStore.closeWrite(),
        isRequestPopOpen: () => controllerStore.getSnapshot().request.open,
        closeRequestPop: () => controllerStore.closeRequest(),
        isSettingsPopOpen: () => settingsStore.getSnapshot().open,
        closeSettingsPop: () => settingsStore.close(),
        isToolPopOpen: () => toolStore.getSnapshot().name !== null,
        closeToolPop: () => toolStore.close(),
        isLastSaidPopOpen: () => overlayStore.getSnapshot().lastSaid.open,
        closeLastSaidPop: () => overlayStore.closeLastSaid(),
        backToDrawer,
        closeDetail,
        closeDrawer,
      });
    });
    // A page loaded hidden (a background tab) takes one state, then chat only until it's visible (#1301).
    streamStore.handleVisibility(doc.visibilityState === "visible");
    streamStore.open();
    setInterval(tick, 5000);
  };

  doc.addEventListener("DOMContentLoaded", start);
}
