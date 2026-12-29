import { useSyncExternalStore } from "react";
import { useAppStores } from "./AppContext.tsx";
import { TrakkerIdentity, useTrakkerName } from "./TrakkerName.tsx";
import { ChatPane } from "./ChatPane.tsx";
import { Composer } from "./Composer.tsx";
import { DetailHeader, DetailPane } from "./DetailPane.tsx";
import { IdCardPop } from "./IdCardPop.tsx";
import { LastSaidPop } from "./LastSaidPop.tsx";
import { LeftPane } from "./LeftPane.tsx";
import { Lightbox } from "./Lightbox.tsx";
import { LiveHeader } from "./LiveLine.tsx";
import { PrPop } from "./PrPop.tsx";
import { SettingsDialog } from "./SettingsDialog.tsx";
import { StatsView } from "./StatsView.tsx";
import { ToolPop } from "./ToolPop.tsx";
import { ReleaseRows } from "./ReleaseRows.tsx";
import { RunStrip } from "./RunStrip.tsx";
import { TrainStrip } from "./TrainStrip.tsx";
import { WriteOverlay } from "./WriteOverlay.tsx";

export interface AppProps {
  readonly onCloseDrawer: () => void;
  readonly onBackToDrawer: () => void;
  readonly onCloseDetail: () => void;
}

export function App({ onCloseDrawer, onBackToDrawer, onCloseDetail }: AppProps) {
  const { uiStore } = useAppStores();
  const trakker = useTrakkerName();
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const isStats = ui.view === "stats";

  return (
    <>
      <LiveHeader />
      <ReleaseRows />
      <TrainStrip />
      <RunStrip />
      <main className="grid" data-tablet={ui.tabletChat ? "chat" : "detail"} hidden={isStats}>
        <LeftPane />
        <button className="tablet-switch linkish" onClick={() => uiStore.showTabletChat(!ui.tabletChat)}>
          {ui.tabletChat ? "‹ Details" : "Chat with " + trakker}
        </button>
        <div className="card chat">
          <div className="hd">
            <span><TrakkerIdentity />{trakker}</span>
            <span className="hs">{trakker}&apos;s transcript + watch pushes</span>
          </div>
          <ChatPane />
          <Composer />
        </div>
        <DetailPane />
      </main>
      {isStats ? <StatsView /> : null}
      <div id="scrim" className="scrim" onClick={onCloseDrawer} />
      <DetailHeader onBack={onBackToDrawer} onClose={onCloseDetail} />
      <LastSaidPop />
      <PrPop />
      <IdCardPop />
      <WriteOverlay />
      <SettingsDialog />
      <ToolPop />
      <Lightbox />
    </>
  );
}
