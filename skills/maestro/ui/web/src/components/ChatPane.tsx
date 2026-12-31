import { Fragment, memo, useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type RefObject } from "react";
import { flushSync } from "react-dom";
import { clock, dayLabel } from "../lib/format.ts";
import { parseChatBlocks } from "../lib/markdown.ts";
import { UPLOAD_ID_RE, isImageUpload, photoUrl as buildPhotoUrl, uploadFileName } from "../lib/urls.ts";
import { shownInChat } from "../stores/chatStore.ts";
import { isUrgentEntry } from "../stores/urgentStore.ts";
import type { ChatEntry, OutboxEntry } from "../types/chat.ts";
import { useAppStores } from "./AppContext.tsx";
import { LinkedText, RichNodes } from "./RichText.tsx";
import { TrakkerIdentity, useTrakkerName, withName } from "./TrakkerName.tsx";

const COPY_ICONS = {
  copy: ["M5.5 5.5h8v8h-8z", "M10.5 5.5v-3h-8v8h3"],
  check: ["M3 8.5 6.5 12 13 4.5"],
} as const;

const OUT_WORDS: Readonly<Record<string, string>> = {
  waiting: "waiting",
  sending: "pasting into Trakker…",
  sent: "sent, waiting for Trakker's transcript",
  written_unconfirmed: "written, unconfirmed: it may or may not have gone, and it won't be sent again",
  failed: "the paste may or may not have gone, and it won't be sent again",
  typed_not_sent: "typed, not sent",
  refused: "not sent",
  not_seen:
    "sent, not seen in Trakker's transcript yet: it may still run after Trakker's turn, and it won't be sent again",
};

const STUCK_STATES = new Set(["written_unconfirmed", "typed_not_sent", "failed", "refused", "not_seen"]);

export function nearBottom(log: HTMLElement): boolean {
  return log.scrollHeight - log.scrollTop - log.clientHeight < 40;
}

/** Keeps a list that's following its newest message at the bottom, and one the owner scrolled up where it was. A list
 * behind another tab, list or view has no height or scroll position, so what it had is kept, and put back as it returns:
 * before useMarkTabSeen counts its newest message as seen (#1665). Returns the list's onScroll. */
export function useFollowNewest(logRef: RefObject<HTMLElement | null>, changes: readonly unknown[]): () => void {
  const { uiStore } = useAppStores();
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const was = useRef({ stick: true, top: 0, hidden: false });
  const sample = () => {
    const log = logRef.current;
    if (log?.scrollHeight) was.current = { ...was.current, stick: nearBottom(log), top: log.scrollTop };
  };
  sample(); // before React commits the new rows
  const follow = () => {
    const log = logRef.current;
    if (!log?.scrollHeight) {
      was.current.hidden = true;
      return;
    }
    if (was.current.stick) log.scrollTop = log.scrollHeight;
    else if (was.current.hidden) log.scrollTop = was.current.top;
    was.current.hidden = false;
  };
  // eslint-disable-next-line react-hooks/exhaustive-deps -- new messages, and what can bring the list back on screen
  useLayoutEffect(follow, [...changes, ui.view, ui.pane, ui.tabletChat, ui.chatTab, ui.isPhone]);
  useLayoutEffect(() => {
    window.addEventListener("resize", follow);
    return () => window.removeEventListener("resize", follow);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- follow reads only refs
  }, []);
  return sample;
}

function CodeBlock({ code }: { readonly code: string }) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) clearTimeout(timerRef.current);
    };
  }, []);

  const onCopy = () => {
    void navigator.clipboard.writeText(code).then(
      () => {
        flushSync(() => setCopied(true));
        if (timerRef.current !== null) clearTimeout(timerRef.current);
        timerRef.current = setTimeout(() => {
          timerRef.current = null;
          flushSync(() => setCopied(false));
        }, 1500);
      },
      () => {},
    );
  };

  const word = copied ? "Copied" : "Copy";
  const paths = copied ? COPY_ICONS.check : COPY_ICONS.copy;
  return (
    <div className="codeblk">
      <pre>
        <code>{code}</code>
      </pre>
      <button type="button" className="copy" aria-label={word} title={word} onClick={onCopy}>
        <svg
          viewBox="0 0 16 16"
          width="16"
          height="16"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          {paths.map((d, index) => (
            <path key={index} d={d} />
          ))}
        </svg>
      </button>
    </div>
  );
}

const ChatText = memo(function ChatText({
  text,
  headingsAndTables = false,
}: {
  readonly text: string;
  readonly headingsAndTables?: boolean | undefined;
}) {
  const blocks = parseChatBlocks(text, headingsAndTables ? { headingsAndTables: true } : undefined);
  return (
    <>
      {blocks.map((block, index) => {
        if (block.kind === "code") return <CodeBlock key={index} code={block.code} />;
        if (block.kind === "heading") {
          return (
            <div key={index} className={`mh mh${block.level}`}>
              <RichNodes nodes={block.nodes} />
            </div>
          );
        }
        if (block.kind === "table") {
          return (
            <div key={index} className="mt">
              <table>
                <tbody>
                  <tr>
                    {block.headers.map((cell, ci) => (
                      <th key={ci}>
                        <RichNodes nodes={cell} />
                      </th>
                    ))}
                  </tr>
                  {block.rows.map((row, ri) => {
                    const cols = Math.max(block.headers.length, row.length);
                    return (
                      <tr key={ri}>
                        {Array.from({ length: cols }, (_, ci) => {
                          const cell = row[ci];
                          return (
                            <td key={ci}>
                              {cell ? <RichNodes nodes={cell} /> : null}
                            </td>
                          );
                        })}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          );
        }
        return <RichNodes key={index} nodes={block.nodes} />;
      })}
    </>
  );
});

function fileExtBadge(name: string): string {
  const dot = name.lastIndexOf(".");
  if (dot <= 0 || dot === name.length - 1) return "FILE";
  const ext = name.slice(dot + 1).toUpperCase();
  return ext.length <= 5 ? ext : "FILE";
}

function PhotoThumbs({ ids }: { readonly ids: readonly string[] }) {
  const { auth, chatStore, attachmentsStore } = useAppStores();
  const urls = useSyncExternalStore(chatStore.subscribe, () => chatStore.getSnapshot().photoUrls);
  const base = auth.getBase();

  return (
    <div className="qthumbs">
      {ids.map((id, index) => {
        const raw = UPLOAD_ID_RE.test(id) && Object.prototype.hasOwnProperty.call(urls, id) ? urls[id] : null;
        const url = raw ? buildPhotoUrl(id, raw, base) : null;
        const fileName = uploadFileName(id);
        if (!url) {
          return (
            <div key={id + ":" + index} className={fileName ? "qfile gone" : "qt gone"} title={fileName ?? undefined}>
              {fileName ? `${fileName} (removed)` : "removed"}
            </div>
          );
        }
        if (isImageUpload(id)) {
          return (
            <button
              key={id + ":" + index}
              type="button"
              className="qt"
              title="photo"
              onClick={() => attachmentsStore.openPhotoLightbox(url)}
            >
              <img alt="photo" src={url} />
            </button>
          );
        }
        const label = fileName ?? "file";
        return (
          <a key={id + ":" + index} className="qfile" href={url} download={label} title={label}>
            <span className="qfile-ext" aria-hidden="true">
              {fileExtBadge(label)}
            </span>
            <span className="qfile-name">{label}</span>
          </a>
        );
      })}
    </div>
  );
}

const OutboxBubble = memo(function OutboxBubble({
  entry,
  onCancel,
}: {
  readonly entry: OutboxEntry;
  readonly onCancel: (id: string) => void;
}) {
  const trakker = useTrakkerName();
  const stuck = STUCK_STATES.has(entry.state);
  const hasPhotos = Array.isArray(entry.photos) && entry.photos.length > 0;
  return (
    <div className={"msg me pending" + (stuck ? " stuck" : "")}>
      {entry.text || null}
      {hasPhotos ? <PhotoThumbs ids={entry.photos!} /> : null}
      <span className="ts">
        {withName(OUT_WORDS[entry.state] || entry.state, trakker)}
        {entry.reason ? ": " + entry.reason : null}
        {entry.state === "typed_not_sent"
          ? `. It may be in ${trakker}'s box: press Enter or clear it there.`
          : null}
        {entry.state === "waiting" || stuck ? (
          <button type="button" className="act" onClick={() => onCancel(entry.id)}>
            {entry.state === "waiting" ? "Cancel" : "Dismiss"}
          </button>
        ) : null}
      </span>
    </div>
  );
});

const ChatEntryBubble = memo(function ChatEntryBubble({
  entry,
  shownId,
  flashing,
  onToggleId,
  bindNode,
}: {
  readonly entry: ChatEntry;
  readonly shownId: boolean;
  readonly flashing: boolean;
  readonly onToggleId: (id: string) => void;
  readonly bindNode: (id: string, isUrgent: boolean, node: HTMLDivElement | null) => void;
}) {
  const trakker = useTrakkerName();
  const refCb = useCallback(
    (node: HTMLDivElement | null) => {
      bindNode(entry.id, isUrgentEntry(entry), node);
    },
    [bindNode, entry],
  );

  if (entry.kind === "owner") {
    const hasPhotos = Array.isArray(entry.photos) && entry.photos.length > 0;
    return (
      <div ref={refCb} className={"msg me" + (flashing ? " flash" : "")}>
        {entry.text ? <ChatText text={entry.text} /> : null}
        {hasPhotos ? <PhotoThumbs ids={entry.photos!} /> : null}
        <span className="ts">{clock(entry.at)}</span>
      </div>
    );
  }

  if (entry.kind === "reply") {
    const cls = "msg mae" + (flashing ? " flash" : "");
    return (
      <div ref={refCb} className={cls}>
        <span className="who"><TrakkerIdentity />{trakker}</span>
        <ChatText text={entry.text} headingsAndTables />
        <button
          type="button"
          className="ts tap"
          aria-expanded={shownId ? "true" : "false"}
          title={shownId ? "Hide this reply's id" : "Show this reply's id"}
          onClick={() => onToggleId(entry.id)}
        >
          {clock(entry.at) + (shownId ? " · " + entry.id : "")}
        </button>
      </div>
    );
  }

  if (entry.kind === "shell") {
    return (
      <div ref={refCb} className={"msg shell" + (flashing ? " flash" : "")}>
        <span className="who">shell</span>
        {entry.text}
        <span className="ts">{clock(entry.at)}</span>
      </div>
    );
  }

  if (entry.kind === "push") {
    return (
      <div ref={refCb} className={"push urgent" + (flashing ? " flash" : "")}>
        <span className="tt">
          <LinkedText text={entry.text} />
        </span>
        <span className="tm">{clock(entry.at)}</span>
      </div>
    );
  }

  return null;
});

export function ChatPane() {
  const trakker = useTrakkerName();
  const { clockStore, chatStore, composerStore, uiStore, urgentStore } = useAppStores();
  const chat = useSyncExternalStore(chatStore.subscribe, chatStore.getSnapshot);
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const flashId = useSyncExternalStore(urgentStore.subscribe, () => urgentStore.getSnapshot().flashId);

  const logRef = useRef<HTMLDivElement | null>(null);
  const urgentNodesRef = useRef(new Map<string, HTMLDivElement>());

  // Keep Today/Yesterday current even when the transcript is idle.
  useSyncExternalStore(clockStore.subscribe, () => new Date().toDateString());

  const open = ui.chatTab === "chat";
  const onScroll = useFollowNewest(logRef, [chat.fullRenderSeq, chat.updateRenderSeq, chat.order, chat.byId]);

  const bindNode = useCallback((id: string, isUrgent: boolean, node: HTMLDivElement | null) => {
    if (node && isUrgent) urgentNodesRef.current.set(id, node);
    else urgentNodesRef.current.delete(id);
  }, []);

  // Sync urgent IntersectionObserver targets only on chat commits.
  useLayoutEffect(() => {
    urgentStore.syncNodes(urgentNodesRef.current);
  }, [
    chat.fullRenderSeq,
    chat.updateRenderSeq,
    chat.order,
    chat.byId,
    ui.tabletChat,
    ui.view,
    open,
    urgentStore,
  ]);

  const handleToggleId = useCallback(
    (id: string) => {
      chatStore.toggleShownId(id);
    },
    [chatStore],
  );

  const handleCancel = useCallback(
    (id: string) => {
      void chatStore.cancel(id).then((err) => {
        if (err) composerStore.setSendError(err);
      });
    },
    [chatStore, composerStore],
  );

  const items: Array<
    | { readonly kind: "day"; readonly key: string; readonly label: string }
    | { readonly kind: "entry"; readonly entry: ChatEntry }
  > = [];
  let lastDay: string | null = null;
  let drew = false;
  const dayCounts = new Map<string, number>();

  for (const id of chat.order) {
    const entry = chat.byId.get(id);
    if (!entry) continue;
    if (!shownInChat(entry)) continue;

    const day = entry.at ? dayLabel(entry.at) : null;
    if (day && day !== lastDay) {
      const n = dayCounts.get(day) ?? 0;
      dayCounts.set(day, n + 1);
      items.push({ kind: "day", key: `day:${day}:${n}`, label: day });
      lastDay = day;
    }
    items.push({ kind: "entry", entry });
    drew = true;
  }

  const showLoading =
    !chat.loaded && !chat.order.length && !chat.outbox.length && !chat.unavailable && !chat.failed;
  const showEmpty = !showLoading && !chat.outbox.length && !drew;

  const content = (
    <>
      {chat.unavailable ? (
        <div key="unavailable" className="day">
          {chat.unavailable}
        </div>
      ) : null}
      {items.map((item) => {
        if (item.kind === "day") {
          return (
            <div key={item.key} className="day">
              {item.label}
            </div>
          );
        }
        const entry = item.entry;
        const flashing =
          isUrgentEntry(entry) && flashId === entry.id;
        return (
          <Fragment key={"e:" + entry.id}>
            <ChatEntryBubble
              entry={entry}
              shownId={chat.shownIds.has(entry.id)}
              flashing={flashing}
              onToggleId={handleToggleId}
              bindNode={bindNode}
            />
          </Fragment>
        );
      })}
      {chat.outbox.map((o) => (
        <OutboxBubble key={"o:" + o.id} entry={o} onCancel={handleCancel} />
      ))}
      {chat.working ? (
        <div key="typing" className="typing">
          {trakker} is working…
        </div>
      ) : null}
      {showLoading ? (
        <div key="loading" className="day" role="status">
          Loading conversation…
        </div>
      ) : null}
      {showEmpty ? (
        <div key="empty" className="day">
          No conversation yet.
        </div>
      ) : null}
    </>
  );

  return (
    <div ref={logRef} id="log" className="log" hidden={!open} onScroll={onScroll}>
      {content}
    </div>
  );
}
