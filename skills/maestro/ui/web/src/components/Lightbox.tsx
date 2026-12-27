import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { docExt, isDoc, sizeWords } from "../lib/format.ts";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import { docFileName, HEVC_NOTE, MD_FETCH_BYTES } from "../stores/attachmentsStore.ts";
import type { MediaUrl } from "../types/branded.ts";
import type { AttachmentRow } from "../types/media.ts";
import { useAppStores } from "./AppContext.tsx";
import { MarkdownView } from "./MarkdownView.tsx";

function LightboxVideo({ row, url }: { readonly row: AttachmentRow; readonly url: MediaUrl }) {
  const [errored, setErrored] = useState(false);
  return (
    <>
      <video controls tabIndex={0} preload="metadata" src={url} onError={() => setErrored(true)} />
      {row.caption ? <div className="cap">{row.caption}</div> : null}
      {row.hevc ? <div className="cap">{HEVC_NOTE}</div> : null}
      {errored ? (
        <a className="dl" href={url} download="">
          Can&apos;t play it here: download it
        </a>
      ) : null}
    </>
  );
}

export function Lightbox() {
  const { attachmentsStore, overlayBridge } = useAppStores();
  const att = useSyncExternalStore(attachmentsStore.subscribe, attachmentsStore.getSnapshot);
  const lbRef = useRef<HTMLDivElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const bodyRef = useRef<HTMLDivElement | null>(null);

  const lb = att.lightbox;
  const attachmentRow = lb.open && lb.kind === "attachment" ? lb.row : null;
  const attachmentUrl = attachmentRow ? attachmentsStore.mediaUrl(attachmentRow) : null;
  const isMdDoc = Boolean(attachmentRow && isDoc(attachmentRow) && docExt(attachmentRow) === "md");
  const isBlockedDoc = Boolean(attachmentRow && isDoc(attachmentRow) && docExt(attachmentRow) !== "md");

  const visible =
    lb.open && (lb.kind === "photo" || (attachmentRow !== null && attachmentUrl !== null && !isBlockedDoc));

  useDialogFocus({ open: visible, containerRef: lbRef, initialFocusRef: closeBtnRef });

  useEffect(() => {
    if (attachmentRow && attachmentUrl && !isBlockedDoc) {
      overlayBridge?.pauseInlineVideos();
    }
  }, [attachmentRow, attachmentUrl, isBlockedDoc, overlayBridge]);

  // Fetch markdown out of render so loadMarkdown emits "loading" cleanly to subscribers.
  useEffect(() => {
    if (attachmentRow && attachmentUrl && isMdDoc) {
      attachmentsStore.loadMarkdown(attachmentRow, attachmentUrl);
    }
  }, [attachmentsStore, lb, attachmentRow, attachmentUrl, isMdDoc]);

  const doc = attachmentRow && isMdDoc ? (att.docs.get(attachmentRow.id) ?? null) : null;

  const card = (
    <div className="lbcard">
      <button
        ref={closeBtnRef}
        id="lbclose"
        type="button"
        aria-label="Close"
        onClick={() => attachmentsStore.closeLightbox()}
      >
        ×
      </button>
      <div id="lbbody" className="lbbody" ref={bodyRef}>
        {visible && lb.kind === "photo" ? <img alt="photo" src={lb.photoUrl} /> : null}
        {visible && attachmentRow && attachmentUrl && isMdDoc ? (
          <>
            <div className="lbdoc">
              {!doc || doc.state === "loading" ? (
                <div className="mdwait">Loading…</div>
              ) : doc.state === "error" ? (
                <div className="mdwait">{"Can't read it just now: " + doc.error}</div>
              ) : (
                <>
                  <MarkdownView text={doc.text ?? ""} />
                  {doc.clipped ? (
                    <div className="mdclip">
                      {"This shows the first " +
                        sizeWords(MD_FETCH_BYTES) +
                        " of " +
                        sizeWords(attachmentRow.bytes) +
                        ". "}
                      <a href={attachmentUrl} download={docFileName(attachmentRow)}>
                        Download it all
                      </a>
                    </div>
                  ) : null}
                </>
              )}
            </div>
            {attachmentRow.caption ? <div className="cap">{attachmentRow.caption}</div> : null}
          </>
        ) : null}
        {visible && attachmentRow && attachmentUrl && !isMdDoc && attachmentRow.kind === "image" ? (
          <>
            <img alt={attachmentRow.caption || "attachment"} src={attachmentUrl} />
            {attachmentRow.caption ? <div className="cap">{attachmentRow.caption}</div> : null}
            {attachmentRow.hevc ? <div className="cap">{HEVC_NOTE}</div> : null}
          </>
        ) : null}
        {visible && attachmentRow && attachmentUrl && !isMdDoc && attachmentRow.kind !== "image" ? (
          <LightboxVideo key={`${attachmentRow.id}:${attachmentUrl}`} row={attachmentRow} url={attachmentUrl} />
        ) : null}
      </div>
    </div>
  );

  return (
    <div
      ref={lbRef}
      id="lightbox"
      className="lb"
      hidden={!visible}
      role="dialog"
      aria-modal="true"
      aria-label="Attachment"
      tabIndex={-1}
      onClick={(ev) => {
        const target = ev.target;
        if (
          target === ev.currentTarget ||
          target === bodyRef.current ||
          (target instanceof HTMLElement && target.className === "lbcard")
        ) {
          attachmentsStore.closeLightbox();
        }
      }}
    >
      {card}
    </div>
  );
}
