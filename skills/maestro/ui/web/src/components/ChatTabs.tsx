import { useEffect, useRef, useSyncExternalStore } from "react";
import { clock, dayLabel } from "../lib/format.ts";
import { useModalOpen } from "../lib/useDialogFocus.ts";
import { newestMark, type ChatTab } from "../stores/chatStore.ts";
import { useAppStores } from "./AppContext.tsx";
import { useFollowNewest } from "./ChatPane.tsx";
import { LinkedText } from "./RichText.tsx";
import { TrakkerPortrait, useTrakkerName } from "./TrakkerName.tsx";

const TABS: readonly ChatTab[] = ["chat", "status"];

/** Marks the open tab's newest message as seen while its window is the one in use (#1665). A page left open behind another
 * window, or a pane that a dialog, the phone's drawer or the tablet's details cover, has shown the owner nothing. */
function useMarkTabSeen(tab: ChatTab, newest: number): void {
  const { chatStore, uiStore } = useAppStores();
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const modal = useModalOpen();
  const open = !ui.chatCovered && !modal;
  useEffect(() => {
    if (!open) return;
    const mark = () => {
      const tabs = document.getElementById("chattabs")?.closest(".chat");
      // A phone shows one window at a time, so a visible page is the one in use. ui.isPhone is only the layout: a narrow
      // window on a computer has it too, and needs the focus.
      const phone = ui.isPhone && window.matchMedia?.("(pointer: coarse)").matches === true;
      if (document.visibilityState !== "hidden" && (phone || document.hasFocus())
          && tabs && getComputedStyle(tabs).display !== "none") chatStore.markSeen(tab, newest);
    };
    mark();
    document.addEventListener("visibilitychange", mark);
    window.addEventListener("focus", mark);
    window.addEventListener("resize", mark);
    return () => {
      document.removeEventListener("visibilitychange", mark);
      window.removeEventListener("focus", mark);
      window.removeEventListener("resize", mark);
    };
    // ui.tabletChat and ui.pane: on a tablet they decide whether the chat is on screen.
  }, [open, ui.isPhone, ui.tabletChat, ui.pane, tab, newest, chatStore]);
}

export function ChatTabs() {
  const { chatStore, uiStore } = useAppStores();
  const chat = useSyncExternalStore(chatStore.subscribe, chatStore.getSnapshot);
  const open = useSyncExternalStore(uiStore.subscribe, () => uiStore.getSnapshot().chatTab);
  const trakker = useTrakkerName();
  useMarkTabSeen(open, newestMark(chat, open));
  return (
    <div id="chattabs" className="chattabs" role="group" aria-label="Messages">
      {TABS.map((tab) => {
        const label = tab === "chat" ? trakker : "Status";
        const unseen = tab !== open && newestMark(chat, tab) > chat.tabSeen[tab];
        return (
          <button key={tab} type="button" title={label} aria-pressed={tab === open} onClick={() => uiStore.pickChatTab(tab)}>
            <span className="tabname">
              {tab === "chat" ? <TrakkerPortrait /> : null}
              <span className="tabtext">{label}</span>
              {unseen ? <span className="newdot"><span className="sr-only">, new messages</span></span> : null}
            </span>
          </button>
        );
      })}
    </div>
  );
}

/** The updates Trakker posts with `maestro post`, oldest first. */
export function StatusPane() {
  const { chatStore, clockStore } = useAppStores();
  const posts = useSyncExternalStore(chatStore.subscribe, () => chatStore.getSnapshot().posts);
  useSyncExternalStore(clockStore.subscribe, () => new Date().toDateString()); // keeps Today and Yesterday current
  const logRef = useRef<HTMLDivElement | null>(null);
  const onScroll = useFollowNewest(logRef, [posts]);

  let day = "";
  return (
    <div ref={logRef} id="statuslog" className="statuslog" onScroll={onScroll}>
      {posts.map((post) => {
        const label = dayLabel(post.at) ?? "";
        const newDay = label !== day;
        day = label;
        // "#1664 is ready" already opens with what it's about: say it once. "#1664" doesn't open with "#166": the name
        // has to end there, as buildIdPattern ends one.
        const rest = post.text.slice(post.about.length);
        const led = post.text.startsWith(post.about) && !/^(?:[\w-]|\.\w|#\d)/.test(rest);
        return (
          <div key={post.id}>
            {newDay ? <div className="day">{label}</div> : null}
            <div className="stpost">
              <span className="sttype">{post.type}</span>
              <span className="sttext">
                <b><LinkedText text={post.about} /></b>
                {led ? "" : " "}
                <LinkedText text={led ? rest : post.text} />
              </span>
              <time dateTime={post.at}>{clock(post.at)}</time>
            </div>
          </div>
        );
      })}
      {posts.length ? null : <div className="day">No status updates yet.</div>}
    </div>
  );
}
