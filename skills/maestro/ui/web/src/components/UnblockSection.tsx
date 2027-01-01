import { Fragment, useCallback, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";
import { ApiError, createApiClient } from "../lib/apiClient.ts";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import type { AuthStore } from "../stores/auth.ts";
import { useAppStores } from "./AppContext.tsx";

const REPLY_RECHECK_MS = 10_000;
const KEYS = ["1", "2", "3", "4", "Enter", "Esc"] as const;
const ARROWS = { Left: "←", Up: "↑", Down: "↓", Right: "→" } as const;
type Key = (typeof KEYS)[number] | keyof typeof ARROWS;
type Action = { readonly key: Key } | { readonly text: string };
type Confirmation = "draft" | "unknown" | "unsure";

interface ScreenSpan {
  readonly text: string;
  readonly fg?: string;
  readonly bg?: string;
  readonly bold?: boolean;
  readonly dim?: boolean;
  readonly inverse?: boolean;
}
interface RemovedBlock {
  readonly before: number;
  readonly lines: readonly string[];
}
interface Snapshot {
  readonly at: string;
  readonly version: string | null;
  /** Its status is unknown and nothing confirms it blocked, so the server needs the owner's confirmation. */
  readonly unsure: boolean;
  readonly text_allowed: boolean;
  readonly lines: readonly (readonly ScreenSpan[])[];
  readonly truncation_notice?: string;
  readonly changed_lines?: readonly number[];
  readonly removed_lines?: readonly RemovedBlock[];
}
interface SendResponse {
  /** The agent was unsure at every read of this send. */
  readonly unsure?: boolean;
  readonly snapshot?: Snapshot;
  readonly confirmation?: Confirmation;
  readonly screen_changed?: boolean;
  readonly requires_fresh_review?: boolean;
  readonly error?: string;
}

function timeLabel(at: string): string {
  return at.slice(11, 19) + " UTC";
}

function TerminalSnapshot({
  snapshot,
  className = "unblock-screen",
}: {
  readonly snapshot: Snapshot | null;
  readonly className?: string;
}) {
  const scroll = useRef<HTMLDivElement>(null);
  const changed = useMemo(() => new Set(snapshot?.changed_lines ?? []), [snapshot]);
  const removedBefore = useMemo(() => {
    const map = new Map<number, string[]>();
    for (const block of snapshot?.removed_lines ?? []) {
      const list = map.get(block.before) ?? [];
      list.push(...block.lines);
      map.set(block.before, list);
    }
    return map;
  }, [snapshot]);

  useLayoutEffect(() => {
    const box = scroll.current;
    if (!box) return;
    box.scrollTop = box.scrollHeight;
    const marked = box.querySelector<HTMLElement>('.unblock-line[data-changed="true"], .unblock-line[data-removed="true"]');
    if (marked && marked.offsetTop < box.scrollTop) {
      box.scrollTop = Math.max(0, marked.offsetTop - 24);
    }
  }, [snapshot]);

  return (
    <div className={className} ref={scroll} role="region" aria-label="Terminal snapshot" tabIndex={0}>
      {snapshot ? (
        snapshot.lines.length || removedBefore.size ? (
          <pre>
            {snapshot.lines.map((line, row) => {
              const isChanged = changed.has(row);
              const removed = removedBefore.get(row);
              return (
                <Fragment key={row}>
                  {removed?.map((removedLine, idx) => (
                    <span key={`rem-${row}-${idx}`} className="unblock-line removed" data-removed="true">
                      {"- " + removedLine}
                    </span>
                  ))}
                  <span
                    className={isChanged ? "unblock-line changed" : "unblock-line"}
                    data-changed={isChanged ? "true" : undefined}
                  >
                    {line.map((span, column) => (
                      <span key={column} style={{
                        color: span.inverse ? span.bg ?? "var(--terminal-bg)" : span.fg,
                        backgroundColor: span.inverse ? span.fg ?? "var(--terminal-fg)" : span.bg,
                        fontWeight: span.bold ? 700 : undefined,
                        opacity: span.dim ? 0.72 : undefined,
                      }}>{span.text}</span>
                    ))}
                  </span>
                </Fragment>
              );
            })}
            {removedBefore.get(snapshot.lines.length)?.map((removedLine, idx) => (
              <span key={`rem-end-${idx}`} className="unblock-line removed" data-removed="true">
                {"- " + removedLine}
              </span>
            ))}
          </pre>
        ) : <p>The terminal screen is empty.</p>
      ) : null}
    </div>
  );
}

function FullscreenSnapshot({
  name,
  snapshot,
  busy,
  error,
  onRefresh,
  onClose,
}: {
  readonly name: string;
  readonly snapshot: Snapshot | null;
  readonly busy: "capture" | "send" | null;
  readonly error: string;
  readonly onRefresh: () => void;
  readonly onClose: () => void;
}) {
  const { uiStore } = useAppStores();
  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);

  useDialogFocus({ open: true, containerRef: dialogRef, initialFocusRef: closeRef });

  useEffect(() => {
    uiStore.setUnblockCloseHandler(onClose);
    return () => uiStore.setUnblockCloseHandler(null);
  }, [uiStore, onClose]);

  return createPortal(
    <div
      ref={dialogRef}
      className="unblock-fullscreen"
      role="dialog"
      aria-modal="true"
      aria-label={name + " terminal snapshot"}
    >
      <header className="unblock-fullscreen-head">
        <div>
          <strong>{name}</strong>
          {snapshot ? <span> · <time dateTime={snapshot.at}>{timeLabel(snapshot.at)}</time></span> : null}
        </div>
        <div className="unblock-head-actions">
          <button className="unblock-button" type="button" disabled={!!busy} onClick={onRefresh}>Refresh</button>
          <button
            ref={closeRef}
            className="unblock-button"
            type="button"
            aria-label="Close full-screen snapshot"
            onClick={onClose}
          >
            Close
          </button>
        </div>
      </header>
      {busy === "capture" ? <p className="unblock-fullscreen-status" role="status">Reading the terminal snapshot…</p> : null}
      {error ? <p className="unblock-fullscreen-error" role="alert">Snapshot may be stale: {error}</p> : null}
      {snapshot?.truncation_notice ? <p className="unblock-fullscreen-status" role="status">{snapshot.truncation_notice}</p> : null}
      <TerminalSnapshot snapshot={snapshot} className="unblock-screen unblock-screen-full" />
    </div>,
    document.body,
  );
}

export function UnblockSection({ session, name, state, auth }: {
  readonly session: string;
  readonly name: string;
  readonly state: string | null;
  readonly auth: AuthStore;
}) {
  const { uiStore } = useAppStores();
  const isPhone = useSyncExternalStore(uiStore.subscribe, uiStore.isPhone);
  const client = useMemo(() => createApiClient({ base: auth.getBase(), getToken: auth.getApiToken }), [auth]);
  const [{ snapshot, reviewedKeyVersion }, setSnapshotState] = useState<{
    snapshot: Snapshot | null;
    reviewedKeyVersion: string | null;
  }>({ snapshot: null, reviewedKeyVersion: null });
  // Once per open screen: it lasts while the agent's status is unknown and every read and send finds it unsure.
  const unsureConfirmed = useRef(false);
  useEffect(() => { if (state !== "unknown") unsureConfirmed.current = false; }, [state]);
  useEffect(() => {  // a hidden page isn't told of status changes, so it asks again
    const onVisibility = () => { if (document.visibilityState === "hidden") unsureConfirmed.current = false; };
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);
  const showSnapshot = useCallback((next: Snapshot | null, reviewKeys = true) => {
    setSnapshotState((previous) => ({
      snapshot: next,
      reviewedKeyVersion: reviewKeys ? next?.version ?? null : previous.reviewedKeyVersion,
    }));
  }, []);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState<"capture" | "send" | null>("capture");
  const inFlight = useRef(true);
  const [error, setError] = useState("");
  const [readError, setReadError] = useState("");
  const [screenChanged, setScreenChanged] = useState<false | "review" | "override">(false);
  const [sendAnyway, setSendAnyway] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [notice, setNotice] = useState("");
  const [pending, setPending] = useState<{
    action: Action;
    kind: Confirmation;
    screenChanging: boolean;
    allowScreenChange: boolean;
  } | null>(null);

  const read = useCallback(() => client.request<Snapshot>("/api/unblock?session=" + encodeURIComponent(session)),
    [client, session]);

  useEffect(() => {
    let active = true;
    void read().then(
      (next) => { if (active) showSnapshot(next); },
      (problem: unknown) => { if (active) setReadError(problem instanceof Error ? problem.message : "Couldn't read the screen."); },
    ).finally(() => {
      if (active) {
        inFlight.current = false;
        setBusy(null);
      }
    });
    return () => { active = false; };
  }, [read, showSnapshot]);

  async function refresh(mode: "manual" | "expand" | "poll" = "manual") {
    if (inFlight.current || (mode !== "manual" && (pending || screenChanged || error))) return;
    inFlight.current = true;
    setBusy("capture");
    if (mode === "manual") {
      setReadError("");
      setError("");
      setScreenChanged(false);
      setSendAnyway(false);
      setNotice("");
      setPending(null);
    }
    try {
      const next = await read();
      if (!next.unsure) unsureConfirmed.current = false;  // even when a poll's snapshot isn't shown
      // Keep a keys-only prompt on the reviewed version so a key can still get the server’s changed-screen check.
      if (mode !== "poll" || !snapshot?.version || snapshot.text_allowed || !next.version || next.text_allowed) {
        showSnapshot(next, mode !== "poll");
      }
      setReadError("");
    } catch (problem) {
      unsureConfirmed.current = false;
      if (mode !== "poll") setReadError(problem instanceof Error ? problem.message : "Couldn't refresh the snapshot.");
    } finally {
      inFlight.current = false;
      setBusy(null);
    }
  }

  const needsRecheck = Boolean(readError) || !snapshot?.version || !snapshot.text_allowed;
  const recheckReply = useEffectEvent(() => {
    if (document.visibilityState === "visible") void refresh("poll");
  });

  useEffect(() => {
    if (!isPhone || !needsRecheck) return;
    const interval = window.setInterval(() => recheckReply(), REPLY_RECHECK_MS);
    return () => window.clearInterval(interval);
  }, [isPhone, needsRecheck]);

  const keysNeedRefresh = Boolean(snapshot?.version && snapshot.version !== reviewedKeyVersion);

  async function send(action: Action, confirm?: Confirmation, allowScreenChangeOverride?: boolean) {
    if (inFlight.current || readError || !snapshot?.version
        || ("key" in action ? keysNeedRefresh : !snapshot.text_allowed)) return;
    inFlight.current = true;
    const allowScreenChange = allowScreenChangeOverride ?? sendAnyway;
    if (confirm === "unsure") unsureConfirmed.current = true;
    setBusy("send");
    setError("");
    setScreenChanged(false);
    setSendAnyway(false);
    setNotice("");
    setPending(null);
    try {
      const result = await client.request<SendResponse>("/api/unblock", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session,
          version: snapshot.version,
          ...action,
          confirm: confirm === "unsure" ? undefined : confirm,
          ...(unsureConfirmed.current ? { confirm_unsure: true } : {}),
          ...(allowScreenChange ? { allow_screen_change: true } : {}),
        }),
      });
      if (!result.unsure) unsureConfirmed.current = false;
      if ("text" in action) setText("");
      showSnapshot(result.snapshot ?? null);
      setNotice("key" in action ? "Sent " + action.key + "." : "Reply sent.");
      setReadError(result.error ?? "");
    } catch (problem) {
      const response = problem instanceof ApiError ? problem.body as SendResponse | null : null;
      if (!response?.snapshot?.unsure || !(response.confirmation || response.screen_changed)) unsureConfirmed.current = false;
      if (response?.snapshot) showSnapshot(response.snapshot);
      if (response?.confirmation) {
        const screenChanging = Boolean(
          allowScreenChange || response.snapshot?.changed_lines?.length || response.snapshot?.removed_lines?.length,
        );
        setPending({ action, kind: response.confirmation, screenChanging, allowScreenChange: false });
      } else {
        setScreenChanged(response?.screen_changed ? response.requires_fresh_review ? "review" : "override" : false);
        setError(problem instanceof Error ? problem.message : "Send not confirmed. Refresh before trying again.");
      }
    } finally {
      inFlight.current = false;
      setBusy(null);
    }
  }

  const pendingKey = pending && "key" in pending.action ? pending.action.key : null;
  const replyUnavailable = snapshot?.version
    ? snapshot.text_allowed ? null : keysNeedRefresh ? "No verified reply box."
      : "No verified reply box. Use the key buttons for this screen."
    : snapshot ? "Sending is unavailable because the agent isn’t confirmed blocked."
    : busy === "capture" ? "Reading the terminal snapshot…"
    : "Refresh the terminal snapshot to check whether you can reply.";
  const canSend = !!snapshot?.version && snapshot.lines.length > 0 && !busy && !pending && !readError && (!error || screenChanged);
  const canSubmit = canSend && replyUnavailable === null && !!text.trim();

  return (
    <section className="unblock" aria-labelledby="unblock-title">
      <header className="unblock-head">
        <div>
          <h3 id="unblock-title">Unblock</h3>
          <p>Screen snapshot {snapshot ? <span>· <time dateTime={snapshot.at}>{timeLabel(snapshot.at)}</time></span> : null}</p>
        </div>
        <div className="unblock-head-actions">
          <button className="unblock-button" type="button" disabled={!snapshot} onClick={() => {
            setExpanded(true);
            if (isPhone) void refresh("expand");
          }}>Expand</button>
          <button className="unblock-button" type="button" disabled={!!busy} onClick={() => void refresh()}>Refresh</button>
        </div>
      </header>
      <TerminalSnapshot snapshot={snapshot} />
      {snapshot?.truncation_notice ? <p role="status">{snapshot.truncation_notice}</p> : null}
      <form onSubmit={(ev) => { ev.preventDefault(); if (canSubmit) void send({ text }); }}>
        {replyUnavailable === null ? (
          <>
            <label htmlFor="unblock-text">Type into {name}’s terminal</label>
            <textarea id="unblock-text" rows={2} maxLength={4000} value={text} placeholder="Type a reply…"
              onChange={(ev) => setText(ev.currentTarget.value)} disabled={busy === "send" || !!pending} />
          </>
        ) : (
          <>
            <p role="status">{replyUnavailable}</p>
            {text ? <p className="unblock-draft"><strong>Unsent reply</strong>{"\n" + text}</p> : null}
          </>
        )}
        <div className="unblock-actions">
          <div className="unblock-keys" role="group" aria-label="Send one key press">
            {[KEYS, Object.keys(ARROWS) as (keyof typeof ARROWS)[]].map((keys, row) => (
              <div key={row}>
                {keys.map((key) => (
                  <button key={key} className="unblock-button" type="button" disabled={!canSend || keysNeedRefresh}
                    aria-label={"Send " + key} onClick={() => void send({ key })}>{key in ARROWS ? ARROWS[key as keyof typeof ARROWS] : key}</button>
                ))}
              </div>
            ))}
          </div>
          <button className="unblock-button primary" type="submit" disabled={!canSubmit}>Submit</button>
        </div>
      </form>
      {keysNeedRefresh ? <p role="status">The terminal changed. Refresh before sending a key.</p> : null}
      <p className="unblock-hint">Key buttons send one press. All sends are recorded.</p>
      {busy === "capture" && replyUnavailable === null ? <p role="status">Reading the terminal snapshot…</p> : null}
      {busy === "send" ? <p role="status">Sending and refreshing the snapshot…</p> : null}
      {notice ? <p className="unblock-notice" role="status">{notice}</p> : null}
      {readError ? <p className="unblock-error" role="alert">{readError}</p> : null}
      {screenChanged ? (
        <div className="unblock-changed" role="alert">
          <p className="unblock-error">{error}</p>
          {screenChanged === "override" ? <label className="unblock-override">
            <input
              type="checkbox"
              checked={sendAnyway}
              disabled={busy === "send"}
              onChange={(ev) => setSendAnyway(ev.currentTarget.checked)}
            />
            <span>Send anyway</span>
          </label> : null}
        </div>
      ) : error ? <p className="unblock-error" role="alert">{error}</p> : null}
      {pending ? (
        <div className="unblock-confirm">
          <strong>{pending.kind === "unsure" ? "Maestro isn’t sure " + name + " is waiting"
            : pending.kind === "draft" ? name + " already has a draft" : "The input box couldn't be verified"}</strong>
          <p>{pending.kind === "unsure"
            ? `Nothing was sent. ${pendingKey ? "A key" : "A reply"} could interrupt its work or land in its input box. Check the snapshot first. You’ll be asked once while this screen stays open.`
            : pending.kind === "draft"
            ? pendingKey ? "Nothing was sent. This key may change or submit the draft." : "Nothing was sent. Keep the draft or replace it with your reply."
            : "Nothing was sent. Check the snapshot for a draft before continuing."}</p>
          {pending.screenChanging ? (
            <label className="unblock-override">
              <input
                type="checkbox"
                checked={pending.allowScreenChange}
                onChange={(ev) => setPending({ ...pending, allowScreenChange: ev.currentTarget.checked })}
              />
              <span>Send anyway (screen is changing)</span>
            </label>
          ) : null}
          <div className="unblock-actions">
            <button className="unblock-button" type="button" onClick={() => setPending(null)}>
              {pending.kind === "draft" ? "Keep draft" : "Cancel"}
            </button>
            <button className="unblock-button primary" type="button" onClick={() => void send(pending.action, pending.kind, pending.allowScreenChange)}>
              {pendingKey ? "Send " + pendingKey : pending.kind === "draft" ? "Replace draft and submit" : "Submit anyway"}
            </button>
          </div>
        </div>
      ) : null}
      {expanded ? (
        <FullscreenSnapshot
          name={name}
          snapshot={snapshot}
          busy={busy}
          error={readError || error}
          onRefresh={() => void refresh()}
          onClose={() => setExpanded(false)}
        />
      ) : null}
    </section>
  );
}
