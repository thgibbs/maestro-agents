import { useSyncExternalStore } from "react";
import { useAppStores } from "./AppContext.tsx";
import { useTrakkerName, withName } from "./TrakkerName.tsx";

/** #1095: across the top of the page while the forwarder runs but isn't reading. Built from status, not the chat, so it
 * shows with no live Trakker too. */
export function ForwarderBanner() {
  const trakker = useTrakkerName();
  const { streamStore } = useAppStores();
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const banner = stream.state?.forwarder_banner ?? null;
  if (!banner) return null;
  return (
    <div id="fwdbanner" className="sevbanner" role="alert">
      {withName(banner.text, trakker)}
    </div>
  );
}
