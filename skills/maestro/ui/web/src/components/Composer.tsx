import { flushSync } from "react-dom";
import {
  useCallback,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type KeyboardEvent,
} from "react";
import { agentNames, completeMention, countAts, matchNames, mentionAt, type MentionToken } from "../lib/mentions.ts";
import { classifyComposerKeydown, type RunnableCommandItem } from "../stores/composerStore.ts";
import { useAppStores } from "./AppContext.tsx";
import { useTrakkerName } from "./TrakkerName.tsx";

function syncCommandOutline(box: HTMLTextAreaElement) {
  if (box.id === "box") box.classList.toggle("command", box.value.trimStart().startsWith("!"));
}

function PaperclipIcon() {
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
      <path d="M14 7.55l-5.75 5.75a3.75 3.75 0 0 1-5.3-5.3l5.75-5.75a2.5 2.5 0 0 1 3.54 3.54l-5.75 5.75a1.25 1.25 0 0 1-1.77-1.77l5.3-5.3" />
    </svg>
  );
}

export function Composer() {
  const trakker = useTrakkerName();
  const { composerStore, uiStore, overlayBridge, streamStore } = useAppStores();
  const ids = { box: "box", send: "send", attach: "attach", input: "photoinput", photos: "photos", err: "senderr", note: "boxnote", mentions: "mentions" };
  const composer = useSyncExternalStore(composerStore.subscribe, composerStore.getSnapshot);
  const agents = useSyncExternalStore(streamStore.subscribe, () => streamStore.getSnapshot().state?.agents);
  const chatOpen = useSyncExternalStore(uiStore.subscribe, () => uiStore.getSnapshot().chatTab === "chat");
  const names = useMemo(() => agentNames(agents), [agents]);

  // The `@name` being typed at the caret and the highlighted match. Esc's dismissal names its `@` by how many come
  // before it, so edits elsewhere keep it; `total` is how many the box held then, and a change in it ends the dismissal.
  const [mention, setMention] = useState<(MentionToken & { readonly ord: number }) | null>(null);
  // By name, so a roster update that reorders the matches keeps the same agent highlighted.
  const [activeName, setActiveName] = useState<string | null>(null);
  const [dismissed, setDismissed] = useState<{ readonly ord: number; readonly total: number } | null>(null);
  const matches = mention && dismissed?.ord !== mention.ord ? matchNames(names, mention.query) : [];
  const listOpen = matches.length > 0;
  const active = activeName === null ? 0 : Math.max(0, matches.indexOf(activeName));
  const optionId = (i: number) => `${ids.mentions}-${i}`;

  const boxRef = useRef<HTMLTextAreaElement | null>(null);
  const listRef = useRef<HTMLUListElement | null>(null);
  const photoInputRef = useRef<HTMLInputElement | null>(null);

  const focusBox = useCallback(() => {
    const box = boxRef.current;
    // On a phone the agent's pane and the drawer cover the chat: close them so the box is on screen.
    uiStore.closePhoneOverlays();
    if (!box) return;
    syncCommandOutline(box);
    if (typeof box.focus === "function") box.focus();
    if (typeof box.setSelectionRange === "function") {
      box.setSelectionRange(box.value.length, box.value.length);
    }
  }, [uiStore]);

  const fillCommand = useCallback(
    (item: RunnableCommandItem) => {
      const box = boxRef.current;
      if (!box) return;
      // A command is filled by a click. Commit the visible chat before focusing its input.
      flushSync(() => {
        uiStore.closePhoneOverlays();
        uiStore.showTabletChat(true);
      });
      const result = composerStore.fillCommand(item, box.value);
      if (result.changed) box.value = result.text;
      focusBox();
    },
    [composerStore, focusBox, uiStore],
  );

  const restoreDraft = useCallback(() => {
    const box = boxRef.current;
    if (!box) return;
    const restored = composerStore.restoreDraft(box.value);
    if (restored !== null) box.value = restored;
    focusBox();
  }, [composerStore, focusBox]);

  useLayoutEffect(() => {
    const register = overlayBridge?.registerFillCommand;
    if (!register) return;
    register((item) => {
      if (item.command) {
        fillCommand({ command: item.command, run_from: item.run_from });
      }
    });
    return () => {
      register(null);
    };
  }, [overlayBridge, fillCommand]);

  const handleSend = useCallback(async () => {
    const box = boxRef.current;
    await composerStore.send(box?.value ?? "", box);
    if (box) syncCommandOutline(box);
  }, [composerStore]);

  useLayoutEffect(() => {
    const el = listOpen ? listRef.current?.children[active] : undefined;
    if (el && typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "nearest" });
  }, [listOpen, active]);

  // Fit the list in what its clipping ancestor (the chat card) shows above the composer, so no name is cut off, and
  // again whenever the viewport (the phone keyboard), the card or the composer changes size while it is open.
  useLayoutEffect(() => {
    const list = listRef.current;
    if (!list || typeof getComputedStyle !== "function") return;
    let clip = list.parentElement?.parentElement ?? null;
    while (clip && (getComputedStyle(clip).overflowY === "visible" || getComputedStyle(clip).display === "contents")) {
      clip = clip.parentElement;
    }
    const fit = () => {
      const room = list.getBoundingClientRect().bottom - (clip ? clip.getBoundingClientRect().top : 0) - 4;
      list.style.maxHeight = room > 0 ? `${Math.min(200, Math.floor(room))}px` : "";
      // A shorter list must still show the highlighted name, the one Tab picks.
      const sel = list.querySelector("[aria-selected='true']");
      if (sel && typeof sel.scrollIntoView === "function") sel.scrollIntoView({ block: "nearest" });
    };
    fit();
    const vv = window.visualViewport;
    window.addEventListener("resize", fit);
    vv?.addEventListener("resize", fit);
    const ro = typeof ResizeObserver === "function" ? new ResizeObserver(fit) : null;
    if (clip) ro?.observe(clip);
    if (list.parentElement) ro?.observe(list.parentElement);
    return () => {
      window.removeEventListener("resize", fit);
      vv?.removeEventListener("resize", fit);
      ro?.disconnect();
    };
  }, [listOpen]);

  /** `typed` is what an edit put in the box; a caret move passes none, and never reopens a list Esc closed. */
  const syncMention = (typed?: string | null) => {
    const box = boxRef.current;
    if (!box) return;
    const next = mentionAt(box.value, box.selectionStart ?? box.value.length);
    if (typed !== undefined && dismissed && (typed?.includes("@") || countAts(box.value) !== dismissed.total)) {
      setDismissed(null);
    }
    if (next?.start === mention?.start && next?.query === mention?.query) return;
    setMention(next && { ...next, ord: countAts(box.value.slice(0, next.start)) });
    setActiveName(null);
  };

  const pickName = (name: string) => {
    const box = boxRef.current;
    if (!box || !mention) return;
    const done = completeMention(box.value, mention.start, box.selectionStart ?? box.value.length, name);
    box.value = done.text;
    box.setSelectionRange(done.caret, done.caret);
    setMention(null);
  };

  /** Arrows, Tab and Esc while the list is open; true when the key was the list's. */
  const onListKey = (ev: KeyboardEvent<HTMLTextAreaElement>): boolean => {
    if (!listOpen || ev.nativeEvent.isComposing || (ev.keyCode || ev.nativeEvent.keyCode) === 229) return false;
    const modified = ev.shiftKey || ev.altKey || ev.ctrlKey || ev.metaKey;
    if ((ev.key === "ArrowDown" || ev.key === "ArrowUp") && !modified) {
      const step = ev.key === "ArrowDown" ? 1 : -1;
      setActiveName(matches[(active + step + matches.length) % matches.length]!);
    } else if (ev.key === "Tab" && !modified) {
      pickName(matches[active]!);
    } else if (ev.key === "Escape") {
      setDismissed({ ord: mention!.ord, total: countAts(boxRef.current?.value ?? "") });
      ev.stopPropagation(); // the page's Esc would close the agent pane or the drawer too
    } else {
      return false;
    }
    ev.preventDefault();
    return true;
  };

  const onBoxKeyDown = (ev: KeyboardEvent<HTMLTextAreaElement>) => {
    if (onListKey(ev)) return;
    const decision = classifyComposerKeydown({
      key: ev.key,
      isComposing: ev.nativeEvent.isComposing,
      keyCode: ev.keyCode || ev.nativeEvent.keyCode,
      shiftKey: ev.shiftKey,
      repeat: ev.repeat,
    });
    if (!decision.prevent) return;
    ev.preventDefault();
    if (decision.send) void handleSend();
  };

  const fill = composer.fill;
  const hasBoxNote = fill.blocked || fill.lines || fill.draft !== null;

  const content = (
    <>
      {listOpen ? (
        <ul ref={listRef} id={ids.mentions} className="mentions" role="listbox" aria-label="Agents">
          {matches.map((name, i) => (
            <li
              key={name}
              id={optionId(i)}
              role="option"
              aria-selected={i === active}
              // Keep focus in the box, so the pick lands at its caret.
              onMouseDown={(ev) => ev.preventDefault()}
              onClick={() => pickName(name)}
            >
              @{name}
            </li>
          ))}
        </ul>
      ) : null}
      <div id={ids.photos} className="photos" hidden={!composer.picked.length}>
        {composer.picked.map((p) => {
          const isFile = p.state === "ready" && p.isImage === false;
          const label = p.name || "file";
          return (
            <div key={p.n} className={"pk " + p.state + (isFile ? " file" : "")}>
              {p.state === "ready" && p.url ? (
                isFile ? (
                  <span className="pkf" title={label}>
                    {label}
                  </span>
                ) : (
                  <img alt="photo" src={p.url} />
                )
              ) : (
                <span className="pkw">{p.state === "uploading" ? "uploading…" : "failed"}</span>
              )}
              <button
                type="button"
                className="pkx"
                aria-label={p.name ? "Remove " + p.name : "Remove this file"}
                onClick={() => composerStore.removePicked(p.n)}
              >
                ×
              </button>
            </div>
          );
        })}
      </div>
      <div className="cmp">
        <button
          id={ids.attach}
          className="attach"
          type="button"
          aria-label="Attach a file"
          title="Attach a file"
          onClick={() => {
            const input = photoInputRef.current;
            if (input && typeof input.click === "function") input.click();
          }}
        >
          <PaperclipIcon />
        </button>
        <input
          ref={photoInputRef}
          id={ids.input}
          type="file"
          multiple
          hidden
          onChange={(ev) => {
            const input = ev.currentTarget;
            const files = Array.from(input.files || []);
            input.value = "";
            composerStore.pickPhotos(files);
          }}
        />
        <label htmlFor={ids.box} className="sr-only">
          Message to {trakker}
        </label>
        <textarea
          ref={boxRef}
          id={ids.box}
          name="trakker-reply"
          placeholder={"Answer " + trakker + "…"}
          autoComplete="off"
          spellCheck="true"
          enterKeyHint="send"
          data-form-type="other"
          data-lpignore="true"
          data-1p-ignore=""
          aria-autocomplete="list"
          aria-controls={listOpen ? ids.mentions : undefined}
          aria-activedescendant={listOpen ? optionId(active) : undefined}
          onKeyDown={onBoxKeyDown}
          onInput={(ev) => {
            syncCommandOutline(ev.currentTarget);
            syncMention((ev.nativeEvent as InputEvent).data ?? null);
          }}
          onSelect={() => syncMention()}
          onBlur={() => setMention(null)}
        />
        <button id={ids.send} type="button" disabled={composer.inFlight} onClick={() => void handleSend()}>
          Send
        </button>
      </div>
      <div id={ids.err} className="senderr" role="alert">
        {composer.sendError}
      </div>
      <div id={ids.note} className="boxnote" aria-live="polite" hidden={!hasBoxNote}>
        {fill.blocked ? (
          <span>Your box holds a draft and another is set aside: send or clear the box first.</span>
        ) : null}
        {fill.lines ? (
          <span>Several lines: Send takes a ! command as one line, so join them or run it in a terminal.</span>
        ) : null}
        {fill.draft !== null ? (
          <>
            <span>Your draft is set aside.</span>
            <button type="button" className="putback" onClick={restoreDraft}>
              Put it back
            </button>
          </>
        ) : null}
      </div>
    </>
  );

  // Kept in the page behind the Status tab, so a draft stays in the box.
  return <div className="cmpw" hidden={!chatOpen}>{content}</div>;
}
