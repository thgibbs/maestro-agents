import { useEffect, useLayoutEffect, useRef, useSyncExternalStore } from "react";
import { DOC_WORDS, clock, dayLabel, docExt, isDoc, sizeLine } from "../lib/format.ts";
import {
  HEVC_NOTE,
  MD_PREVIEW_CHARS,
  docFileName,
  shouldReuseMediaNode,
  splitByAge,
} from "../stores/attachmentsStore.ts";
import type { MediaUrl } from "../types/branded.ts";
import type { AgentRow } from "../types/api.ts";
import type { AttachmentGroup, AttachmentRow } from "../types/media.ts";
import { useAppStores } from "./AppContext.tsx";
import { FoldButton } from "./FoldButton.tsx";
import { MarkdownView } from "./MarkdownView.tsx";

const DOC_ICONS = {
  eye: [
    "M1 8s2.6-5 7-5 7 5 7 5-2.6 5-7 5-7-5-7-5z",
    "M8 5.75a2.25 2.25 0 1 0 0 4.5 2.25 2.25 0 1 0 0-4.5z",
  ],
  download: ["M8 2v8", "M4.5 6.5 8 10l3.5-3.5", "M2.5 11.5v2h11v-2"],
} as const;

function DocIcon({ name }: { readonly name: keyof typeof DOC_ICONS }) {
  return (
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
      {DOC_ICONS[name].map((d, index) => (
        <path key={index} d={d} />
      ))}
    </svg>
  );
}

/** Ref-managed `<video>` that updates `el.src` only on mount or while paused so signed-URL rotation never interrupts playback. */
export function AttachmentVideo({
  rowId,
  url,
  size,
  width,
  height,
}: {
  readonly rowId: string;
  readonly url: MediaUrl;
  readonly size: "full" | "thumb";
  readonly width?: number | null | undefined;
  readonly height?: number | null | undefined;
}) {
  const { attachmentsStore } = useAppStores();
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const lastUrlRef = useRef<string | null>(null);

  useLayoutEffect(() => {
    const el = videoRef.current;
    if (!el) return;
    if (lastUrlRef.current === null || !shouldReuseMediaNode(lastUrlRef.current, url, true, el.paused)) {
      el.src = url;
      lastUrlRef.current = url;
    }
  });

  useLayoutEffect(() => {
    const el = videoRef.current;
    return () => {
      if (el && el.paused === false && typeof el.pause === "function") {
        el.pause();
      }
    };
  }, []);

  return (
    <video
      ref={videoRef}
      preload="metadata"
      controls={size === "full"}
      muted={size !== "full"}
      width={width && width > 0 ? width : undefined}
      height={height && height > 0 ? height : undefined}
      onError={() => attachmentsStore.markFailed(rowId)}
    />
  );
}

function MarkdownPreview({
  row,
  url,
}: {
  readonly row: AttachmentRow;
  readonly url: MediaUrl;
}) {
  const { attachmentsStore, clockStore } = useAppStores();
  const att = useSyncExternalStore(attachmentsStore.subscribe, attachmentsStore.getSnapshot);
  const clockTick = useSyncExternalStore(clockStore.subscribe, clockStore.getSnapshot);
  const doc = att.docs.get(row.id);
  const retryTick = doc?.state === "error" ? clockTick : 0;

  useEffect(() => {
    attachmentsStore.loadMarkdown(row, url);
  }, [attachmentsStore, row, url, retryTick]);

  if (!doc || doc.state === "loading") {
    return <div className="mdwait">Loading…</div>;
  }
  if (doc.state === "error") {
    return <div className="mdwait">{"Can't read it just now: " + doc.error}</div>;
  }
  const text = doc.text ?? "";
  return (
    <MarkdownView
      text={text.length > MD_PREVIEW_CHARS ? text.slice(0, MD_PREVIEW_CHARS) : text}
      className="md mdpre"
    />
  );
}

function attachmentKindLabel(row: AttachmentRow): string {
  if (isDoc(row)) {
    const ext = docExt(row);
    return (ext !== null ? DOC_WORDS[ext] : null) ?? "Document";
  }
  return row.kind === "video" ? "Video" : "Image";
}

function attachmentTimeLabel(at: string | null): string {
  if (!at) return "";
  const day = dayLabel(at);
  const time = clock(at);
  if (day && time) return `${day} ${time}`;
  return time || day || "";
}

function TileMeta({ row }: { readonly row: AttachmentRow }) {
  const time = attachmentTimeLabel(row.at);
  return (
    <>
      <div className="tile-meta">
        <span className="tile-kind">{attachmentKindLabel(row)}</span>
        {time ? <span className="tile-time">{time}</span> : null}
      </div>
      {row.title ? <div className="tile-title">{row.title}</div> : null}
    </>
  );
}

function DocTile({
  row,
  url,
  showMeta,
}: {
  readonly row: AttachmentRow;
  readonly url: MediaUrl;
  readonly showMeta?: boolean;
}) {
  const { attachmentsStore } = useAppStores();
  const ext = docExt(row);
  const label = (ext !== null ? DOC_WORDS[ext] : null) ?? "Document";
  return (
    <div className={"tile doc " + (ext ?? "")}>
      {showMeta ? <TileMeta row={row} /> : null}
      {ext === "md" ? (
        <MarkdownPreview row={row} url={url} />
      ) : (
        <a
          className="face"
          href={url}
          target="_blank"
          rel="noopener noreferrer"
          title={ext === "html" ? "Open the HTML page in a new tab" : "Open the PDF in a new tab"}
        >
          <span className="ftype">{label}</span>
        </a>
      )}
      <div className="bar">
        {ext === "md" ? (
          <button
            type="button"
            aria-label="Read"
            title="Read"
            onClick={() => attachmentsStore.openAttachmentLightbox(row)}
          >
            <DocIcon name="eye" />
          </button>
        ) : (
          <a
            className="open"
            href={url}
            target="_blank"
            rel="noopener noreferrer"
            aria-label="Open"
            title="Open"
          >
            <DocIcon name="eye" />
          </a>
        )}
        <a
          className="save"
          href={url}
          download={docFileName(row)}
          aria-label="Download"
          title="Download"
        >
          <DocIcon name="download" />
        </a>
      </div>
      {row.caption ? <div className="cap">{row.caption}</div> : null}
      <div className="sz">{sizeLine(row)}</div>
    </div>
  );
}

export function AttachmentTile({
  row,
  showMeta = false,
}: {
  readonly row: AttachmentRow;
  readonly showMeta?: boolean;
}) {
  const { attachmentsStore } = useAppStores();
  const att = useSyncExternalStore(attachmentsStore.subscribe, attachmentsStore.getSnapshot);
  const url = attachmentsStore.mediaUrl(row);

  if (!url) {
    return (
      <div className="tile gone">
        {showMeta ? <TileMeta row={row} /> : null}
        <div className="rm">removed</div>
        {row.caption ? <div className="cap">{row.caption}</div> : null}
        <div className="sz">the file left the store; the row stays</div>
      </div>
    );
  }
  if (isDoc(row)) {
    return <DocTile row={row} url={url} showMeta={showMeta} />;
  }

  return (
    <div className="tile">
      {showMeta ? <TileMeta row={row} /> : null}
      {row.kind === "image" ? (
        <button
          type="button"
          className="tile-btn"
          aria-label={"Enlarge " + (row.caption || "attachment")}
          onClick={() => attachmentsStore.openAttachmentLightbox(row)}
        >
          <img
            alt={row.caption || "attachment"}
            loading="lazy"
            src={url}
            width={row.width && row.width > 0 ? row.width : undefined}
            height={row.height && row.height > 0 ? row.height : undefined}
          />
        </button>
      ) : (
        <AttachmentVideo
          rowId={row.id}
          url={url}
          size="full"
          width={row.width}
          height={row.height}
        />
      )}
      {row.kind === "video" ? (
        <>
          <div className="bar">
            <button type="button" onClick={() => attachmentsStore.openAttachmentLightbox(row)}>
              ⤢ Enlarge
            </button>
          </div>
          {row.hevc ? <div className="note">{HEVC_NOTE}</div> : null}
          {att.failed.has(row.id) ? (
            <a className="dl" href={url} download="">
              Can&apos;t play it here: download it
            </a>
          ) : null}
        </>
      ) : null}
      {row.caption ? <div className="cap">{row.caption}</div> : null}
      <div className="sz">{sizeLine(row)}</div>
    </div>
  );
}

function TileList({
  rows,
  place,
}: {
  readonly rows: readonly AttachmentRow[];
  readonly place: string;
}) {
  const seen = new Map<string, number>();
  return (
    <div className="tiles">
      {rows.map((row) => {
        const occ = seen.get(row.id) ?? 0;
        seen.set(row.id, occ + 1);
        return <AttachmentTile key={`${place}|${row.id}|${occ}`} row={row} />;
      })}
    </div>
  );
}


function countRows(group: AttachmentGroup): number {
  return group.rows.length + (group.earlier ?? []).reduce((n, e) => n + e.rows.length, 0);
}

function formatGroupWhen(iso: string | null | undefined): string | null {
  return iso ? [dayLabel(iso), clock(iso)].filter(Boolean).join(" ") : null;
}

export function QuestionThumbs({ itemId }: { readonly itemId: string | null }) {
  const { attachmentsStore, uiStore } = useAppStores();
  useSyncExternalStore(attachmentsStore.subscribe, attachmentsStore.getSnapshot);
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);

  if (!itemId) return null;
  const view = attachmentsStore.currentView(ui.selected);
  const rows =
    view && view.by_item && Object.prototype.hasOwnProperty.call(view.by_item, itemId)
      ? view.by_item[itemId]
      : null;
  if (!rows || !rows.length) return null;

  const seen = new Map<string, number>();
  return (
    <div className="qthumbs">
      {rows.map((row) => {
        const occ = seen.get(row.id) ?? 0;
        seen.set(row.id, occ + 1);
        const key = `q:${itemId}|${row.id}|${occ}`;
        const url = attachmentsStore.mediaUrl(row);
        if (!url) {
          return (
            <div key={key} className="qt gone">
              removed
            </div>
          );
        }
        const ext = docExt(row);
        if (ext === "pdf" || ext === "html") {
          const label = DOC_WORDS[ext] ?? ext.toUpperCase();
          return (
            <a
              key={key}
              className={"qt doc" + (ext === "html" ? " html" : "")}
              href={url}
              target="_blank"
              rel="noopener noreferrer"
              title={row.caption || label}
            >
              {label}
            </a>
          );
        }
        if (isDoc(row)) {
          return (
            <button
              key={key}
              className="qt doc"
              type="button"
              title={row.caption || "markdown"}
              onClick={() => attachmentsStore.openAttachmentLightbox(row)}
            >
              MD
            </button>
          );
        }
        return (
          <button
            key={key}
            className="qt"
            type="button"
            title={row.caption || (row.kind === "video" ? "video" : "image")}
            onClick={() => attachmentsStore.openAttachmentLightbox(row)}
          >
            {row.kind === "image" ? (
              <img alt={row.caption || "attachment"} loading="lazy" src={url} />
            ) : (
              <AttachmentVideo rowId={row.id} url={url} size="thumb" />
            )}
          </button>
        );
      })}
    </div>
  );
}

export function AttachmentsSection({ agent }: { readonly agent: AgentRow }) {
  const { attachmentsStore, clockStore } = useAppStores();
  const att = useSyncExternalStore(attachmentsStore.subscribe, attachmentsStore.getSnapshot);
  useSyncExternalStore(clockStore.subscribe, clockStore.getSnapshot);

  const brief = agent.attachments;
  const sid = agent.session_id;
  const view = brief && brief.total ? attachmentsStore.currentView(sid) : null;

  // Once a section is wholly old its old half's folds become the section's own, so one key opens and shuts it.
  useLayoutEffect(() => {
    if (!view) return;
    const nowMs = attachmentsStore.now();
    const p = (sid ?? "") + ":";
    const moves = view.groups.flatMap((g, groupIndex) => {
      const { recent, older } = splitByAge(g, nowMs);
      if (recent || !older) return [];
      const turnId = g.turn || "";
      return [
        { from: p + "grp:" + turnId + ":older", to: p + "grp:" + turnId,
          toStartsOpen: attachmentsStore.getSnapshot().attStarts.get(p + "grp:" + turnId) ?? groupIndex === 0 },
        { from: p + "vers:" + turnId + ":older", to: p + "vers:" + turnId, toStartsOpen: false },
        ...(older.earlier ?? []).map((e) => ({
          from: p + "grp:" + (e.turn || "") + ":older", to: p + "grp:" + (e.turn || ""), toStartsOpen: false,
        })),
      ];
    });
    if (moves.length) attachmentsStore.carryFolds(moves);
  });

  if (!brief || !brief.total) return null;

  const shownCount = view ? view.shown : 0;
  // Each list counts its own turns, so a half's React key holds when the other half leaves.
  const seenRecent = new Map<string, number>();
  const seenOlder = new Map<string, number>();
  const nowMs = attachmentsStore.now();
  const parts = view ? view.groups.map((g, groupIndex) => ({ groupIndex, ...splitByAge(g, nowMs) })) : [];
  const olderCount = parts.reduce((n, p) => n + (p.older ? countRows(p.older) : 0), 0);
  // A wholly old section keeps an opened old half's key until the layout effect above carries it over.
  const olderSuffix = (p: (typeof parts)[number]): "" | ":older" =>
    p.recent || att.folds.has((sid ?? "") + ":grp:" + (p.older?.turn || "") + ":older") ? ":older" : "";

  // `keySuffix` ":older" marks a section's old half, which folds on its own key and starts shut.
  const section = (g: AttachmentGroup, groupIndex: number, keySuffix: "" | ":older", seenTurns: Map<string, number>) => {
    const turnId = g.turn || "";
    const turnOcc = seenTurns.get(turnId) ?? 0;
    seenTurns.set(turnId, turnOcc + 1);
    const groupKey = (sid ?? "") + ":grp:" + turnId + keySuffix;
    const startsOpen = keySuffix ? false : (att.attStarts.get(groupKey) ?? groupIndex === 0);
    const firstAt = (g.rows[0] ?? g.earlier?.[0]?.rows[0])?.at;
    const head = g.title || formatGroupWhen(firstAt) || (g.turn ? "turn" : "No turn");
    const earlier = Array.isArray(g.earlier) ? g.earlier : [];
    // Keyed by turn, not position, so a version aging in above another doesn't remount it.
    const seenEarlier = new Map<string, number>();
    return (
      <div key={`grp:${turnId}:${turnOcc}`} className="grp">
        <FoldButton
          title={head}
          foldKey={groupKey}
          startsOpen={startsOpen}
          buttonClassName="gt"
          headClassName="gh"
          unmountWhenClosed={true}
        >
          <TileList rows={g.rows} place={"turn:" + turnId} />
          {earlier.length > 0 ? (
            <FoldButton
              title={"Earlier versions · " + earlier.length}
              foldKey={(sid ?? "") + ":vers:" + turnId + keySuffix}
              startsOpen={false}
              headClassName="vh"
              bodyClassName="vers"
              unmountWhenClosed={true}
            >
              {earlier.map((e) => {
                const eTurn = e.turn || "";
                const eOcc = seenEarlier.get(eTurn) ?? 0;
                seenEarlier.set(eTurn, eOcc + 1);
                return (
                  <FoldButton
                    key={`earlier:${eTurn}:${eOcc}`}
                    title={formatGroupWhen(e.rows.length ? e.rows[0]?.at : null) || "an earlier version"}
                    foldKey={(sid ?? "") + ":grp:" + eTurn + keySuffix}
                    startsOpen={false}
                    headClassName="vh"
                    unmountWhenClosed={true}
                  >
                    <TileList rows={e.rows} place={"turn:" + eTurn} />
                  </FoldButton>
                );
              })}
            </FoldButton>
          ) : null}
        </FoldButton>
      </div>
    );
  };

  return (
    <div className="sec att">
      <h3>{"Attachments · " + shownCount + " of " + brief.total}</h3>
      <div>
        {!view || (view.loading && !view.groups.length) ? (
          <div className="nothing">Loading…</div>
        ) : (
          <>
            {view.error ? (
              <div className="nothing">{"Can't read them just now: " + view.error}</div>
            ) : null}
            {parts.map((p) => (p.recent ? section(p.recent, p.groupIndex, "", seenRecent) : null))}
            {olderCount > 0 ? (
              <div className="older">
                <FoldButton
                  title={"Older · " + olderCount}
                  foldKey={(sid ?? "") + ":older"}
                  startsOpen={false}
                  bodyClassName="olderbody"
                  unmountWhenClosed={true}
                >
                  {parts.map((p) => (p.older ? section(p.older, p.groupIndex, olderSuffix(p), seenOlder) : null))}
                </FoldButton>
              </div>
            ) : null}
          </>
        )}
      </div>
    </div>
  );
}
