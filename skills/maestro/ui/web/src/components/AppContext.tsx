import { createContext, useContext, type ReactNode } from "react";
import type { ApiClient } from "../lib/apiClient.ts";
import type { AttachmentsStore } from "../stores/attachmentsStore.ts";
import type { AuthStore } from "../stores/auth.ts";
import type { ChatStore } from "../stores/chatStore.ts";
import type { ClockStore } from "../stores/clockStore.ts";
import type { ComposerStore } from "../stores/composerStore.ts";
import type { ControllerStore, TrainReasonKind } from "../stores/controllerStore.ts";
import type { EngagementStore } from "../stores/engagementStore.ts";
import type { OverlayStore } from "../stores/overlayStore.ts";
import type { SettingsStore } from "../stores/settingsStore.ts";
import type { StatsStore } from "../stores/statsStore.ts";
import type { StreamStore } from "../stores/streamStore.ts";
import type { ToolStore } from "../stores/toolStore.ts";
import type { TrakkerRestartStore } from "../stores/trakkerRestartStore.ts";
import type { UiStore } from "../stores/uiStore.ts";
import type { UrgentStore } from "../stores/urgentStore.ts";
import type { QuestionItem } from "../types/api.ts";

export interface OverlayBridge {
  readonly openAgent: (agentSid: string, questionId?: string) => void;
  /** Open a linked agent, engagement, task or queue item in its normal view in the detail pane. */
  readonly openLinked: (ref: string) => void;
  readonly pauseInlineVideos: () => void;
  readonly registerRejectInput: (input: HTMLInputElement | null) => void;
  readonly registerTrainReasonInput: (kind: TrainReasonKind, input: HTMLInputElement | null) => void;
  readonly leaveEngagement: () => void;
  readonly resetDetailScroll: () => void;
  readonly fillCommand: (item: QuestionItem) => void;
  readonly registerFillCommand?: ((fn: ((item: QuestionItem) => void) | null) => void) | undefined;
}

export interface AppStores {
  readonly apiClient: ApiClient;
  readonly auth: AuthStore;
  readonly streamStore: StreamStore;
  readonly chatStore: ChatStore;
  readonly composerStore: ComposerStore;
  readonly controllerStore: ControllerStore;
  readonly urgentStore: UrgentStore;
  readonly uiStore: UiStore;
  readonly clockStore: ClockStore;
  readonly attachmentsStore: AttachmentsStore;
  readonly engagementStore: EngagementStore;
  readonly overlayStore: OverlayStore;
  readonly settingsStore: SettingsStore;
  readonly statsStore: StatsStore;
  readonly toolStore: ToolStore;
  readonly trakkerRestartStore: TrakkerRestartStore;
  readonly overlayBridge?: OverlayBridge | undefined;
}

const AppStoresContext = createContext<AppStores | null>(null);

export function AppStoresProvider({
  stores,
  children,
}: {
  readonly stores: AppStores;
  readonly children: ReactNode;
}) {
  return <AppStoresContext.Provider value={stores}>{children}</AppStoresContext.Provider>;
}

export function useAppStores(): AppStores {
  const stores = useContext(AppStoresContext);
  if (!stores) {
    throw new Error("useAppStores must be used inside AppStoresProvider");
  }
  return stores;
}
