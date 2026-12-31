import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import type { ProjectInitiative, StateResponse, InitiativeReason, InitiativeAttachment, IssueLink } from "../types/api.ts";
import { shortDay } from "../lib/format.ts";
import { prUrl } from "../lib/urls.ts";
import { membershipFailed } from "../lib/leftPaneState.ts";
import { useAppStores } from "./AppContext.tsx";
import { StatusLoading } from "./StatusLoading.tsx";
import { useTrakkerName } from "./TrakkerName.tsx";

type Entry = { id: string; title: string; state: string };
type Note = { id: string; at: string; by: string; re: string | null; text: string };
type LogEntry = { revision: number; at: string; by: string; changed: string[] };
type Detail = { plan: string | null; status: string | null; status_at: string | null;
  attachments: InitiativeAttachment[]; notes: Note[]; log?: LogEntry[]; engagements: Entry[]; earlier?: Entry[] };

function actorLabel(by: string | null | undefined, trakker: string): string {
  if (!by || by === "trakker") return trakker;
  if (by === "owner") return "You";
  return by;
}

function TrashIcon() {
  return (
    <svg
      width="15"
      height="15"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.9"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M3 6h18" />
      <path d="M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2" />
      <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" />
      <path d="M10 11v6" />
      <path d="M14 11v6" />
    </svg>
  );
}
type Draft = { text: string; re: string | null };
type Composer = {draft:Draft; sending:boolean; message:string; saved:number};
const empty: Composer = {draft:{text:"",re:null}, sending:false, message:"", saved:0};
const composers = new Map<string, Composer>();
const listeners = new Set<() => void>();
function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
function composer(key:string) { return composers.get(key) ?? empty; }
function update(key:string, patch:Partial<Composer>) {
  composers.set(key, {...composer(key), ...patch});
  listeners.forEach(listener => listener());
}

export function revisit(row: ProjectInitiative) {
  return row.due === "Today" ? row.due : [shortDay(row.revisit_on),
    row.due !== row.revisit_on ? row.due : null].filter(Boolean).join(" · ");
}

function InitiativesError({ state }: { state: StateResponse }) {
  const { streamStore } = useAppStores();
  return <div role="alert" className="initiative-error">Initiatives unavailable
    {state.initiatives?.as_of ? " · Last read " + new Date(state.initiatives.as_of).toLocaleString() : ""}{" "}
    <button className="linkish" onClick={() => { streamStore.close(); streamStore.open(); }}>Retry</button>
  </div>;
}

export function InitiativeMenu({ state }: { state: StateResponse }) {
  const { uiStore } = useAppStores();
  const {initiativeKeys: keys} = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const menu = useRef<HTMLDetailsElement>(null);
  const rows = state.initiatives?.rows ?? [];
  const label = keys.length === 1 ? (keys[0] === "-" ? "No initiative" : rows.find(r => r.slug === keys[0])?.title)
    : keys.length ? keys.length + " initiatives" : "All initiatives";
  useEffect(() => {
    function close(event: Event) {
      if (menu.current?.open && !menu.current.contains(event.target as Node)) menu.current.open = false;
    }
    document.addEventListener("click", close);
    return () => document.removeEventListener("click", close);
  }, []);
  const choice = (key: string, text: string) => <label key={key} className="initiative-choice">
    <input type="checkbox" checked={keys.includes(key)} onChange={e =>
      uiStore.setInitiatives(e.target.checked ? [...keys, key] : keys.filter(k => k !== key))} />{text}</label>;
  return <details ref={menu} className="initiative-menu" onKeyDown={e => {
    if (e.key === "Escape") {e.stopPropagation(); e.currentTarget.open = false; e.currentTarget.querySelector("summary")?.focus();}
  }}>
    <summary title="Initiatives and agents">{label ?? "Initiatives"} ▾</summary>
    <div className="initiative-options" role="group" aria-label="Initiatives and agents">
      <strong>Initiatives and agents</strong>
      {rows.filter(t => t.state !== "done").map(t => choice(t.slug, t.title))}
      {choice("-", "No initiative")}
      {rows.some(t => t.state === "done") && <strong>Done</strong>}
      {rows.filter(t => t.state === "done").map(t => choice(t.slug, t.title))}
      <button className="initiative-clear" onClick={() => uiStore.setInitiatives([])}>Clear</button>
    </div>
  </details>;
}

export function InitiativeList({state}: {state: StateResponse}) {
  const trakker = useTrakkerName();
  const {uiStore, engagementStore} = useAppStores();
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const section = state.initiatives;
  if (!state.loaded) return <div className="empty loadnote"><StatusLoading state={state} /></div>;
  if (!section) return <InitiativesError state={state} />;
  const keys = ui.initiativeKeys;
  const rows = section.rows.filter(t => !keys.length || keys.includes(t.slug));
  const open = rows.filter(r => r.state !== "done");
  const done = rows.filter(r => r.state === "done");
  const showLoose = keys.includes("-") && !membershipFailed(state);
  const loose = showLoose ? section.without_initiative ?? [] : [];
  const card = (row: ProjectInitiative) => <button key={row.slug} id={"list-" + row.slug} className="initiative-row"
    aria-pressed={ui.initiative === row.slug} onClick={() => {engagementStore.leave(); uiStore.openInitiative(row.slug);}}>
    <span className="initiative-title">{row.title}
      <span className={row.due?.includes("overdue") ? "initiative-late" : row.due === "Today" ? "initiative-today" : ""}>{revisit(row)}</span>
    </span>
    <span><b className="initiative-state">{row.state}</b> · {row.waiting}</span>
    {row.next && <span>{row.next}</span>}
    <small>{[row.grant ? "Updates: " + row.grant.nickname : "", row.note_count ? row.note_count + (row.note_count === 1 ? " note" : " notes") : ""].filter(Boolean).join(" · ")}</small>
  </button>;
  return <>
    {membershipFailed(state) && <InitiativesError state={state} />}
    <div className="initiative-summary" aria-live="polite"><strong>{open.filter(r => section.day && r.revisit_on && r.revisit_on <= section.day).length} to revisit</strong>
      <span>{shortDay(section.day) || "Date unavailable"} · {section.zone}</span></div>
    {!membershipFailed(state) && !section.rows.length && <div className="ag empty">No initiatives yet · Ask {trakker} to start one
      <p><button className="linkish" onClick={() => uiStore.pickPane("agents")}>Agents</button></p></div>}
    {open.map(card)}
    {!!done.length && <details className="initiative-group"><summary>Done ({done.length})</summary>{done.map(card)}</details>}
    {showLoose && <details className="initiative-group"><summary>No initiative ({loose.length})</summary>
      {loose.map(e => <button key={e.id} className="initiative-entry" onClick={() => {
        uiStore.openDetailOverlay(); void engagementStore.open(e.id);
      }}>{e.title}</button>)}</details>}
    {!rows.length && !loose.length && !!section.rows.length && !membershipFailed(state) &&
      <div className="ag empty">No matches · <button className="linkish" onClick={() => uiStore.setInitiatives([])}>Clear filter</button></div>}
  </>;
}

function InitiativeNotes({slug, notes, scope}: { slug: string; notes: Note[]; scope:string }) {
  const trakker = useTrakkerName();
  const {apiClient, streamStore} = useAppStores();
  const {draft, sending, message} = useSyncExternalStore(subscribe, () => composer(scope));
  const box = useRef<HTMLTextAreaElement>(null);
  function change(next: Draft) {
    if (!composer(scope).sending) update(scope, {draft:next, message:""});
  }
  async function save() {
    const current = composer(scope);
    if (current.sending || !current.draft.text.trim()) return;
    update(scope, {sending:true, message:""});
    try {
      await apiClient.request("/api/initiative/note", { method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({id:slug,...current.draft}) });
    } catch (error) {
      update(scope, {sending:false, message:error instanceof Error ? error.message : "Could not save note"});
      return;
    }
    update(scope, {draft:empty.draft, sending:false, message:"Note saved", saved:current.saved+1});
    streamStore.check();
  }
  return <section className="initiative-notes">
    <h3>Notes</h3>
    {notes.map(n => <article key={n.id} className={n.re ? "note-reply" : ""}>
      <p>{n.text}</p><small>{shortDay(n.at)} · {actorLabel(n.by, trakker)} · {n.id}
        {n.re && " ↪ " + n.re} · <button className="linkish" disabled={sending} onClick={() => {
          change({...draft, re:n.id}); box.current?.focus();
        }}>Reply</button></small></article>)}
    {draft.re && <p>Reply to {draft.re} <button className="linkish" disabled={sending}
      onClick={() => change({...draft, re:null})}>Cancel reply</button></p>}
    <textarea ref={box} aria-label="Add a note" placeholder="Add a note…" value={draft.text} disabled={sending}
      onChange={e => change({...draft, text:e.target.value})} />
    <div className="initiative-title"><span role="status">{message}</span>
      <button className="save-initiative-note" disabled={sending || !draft.text.trim()} onClick={() => void save()}>
        {sending ? "Saving…" : "Save"}</button></div>
  </section>;
}

function InitiativeIssues({ title, issues }: { title: string; issues: IssueLink[] | undefined }) {
  if (!issues?.length) return null;
  return <section>
    <h3>{title}</h3>
    <ul className="initiative-issues">{issues.map(issue => {
      const href = prUrl(issue.url);
      return <li key={issue.ref}>{href
        ? <a href={href} target="_blank" rel="noopener noreferrer">{issue.ref}</a>
        : issue.ref}</li>;
    })}</ul>
  </section>;
}

export function InitiativeDetail({slug,state}: {slug:string;state:StateResponse}) {
  const trakker = useTrakkerName();
  const {apiClient, uiStore, engagementStore, overlayBridge, attachmentsStore, streamStore} = useAppStores();
  const ui = useSyncExternalStore(uiStore.subscribe,uiStore.getSnapshot);
  const row = state.initiatives?.rows.find(r => r.slug === slug);
  const scope = JSON.stringify([location.pathname, state.project, slug]);
  const saved = useSyncExternalStore(subscribe, () => composer(scope).saved);
  // Loopback links rotate on the server's UTC hour, even without an initiative edit.
  const signingHour = state.mode === "loopback" ? state.now.slice(0,13) : null;
  const [detail,setDetail] = useState<Detail | null>(null);
  const [error,setError] = useState(false);
  const [readAt,setReadAt] = useState("");
  const [retry,setRetry] = useState(0);
  const [earlier,setEarlier] = useState(false);
  const [pinning,setPinning] = useState(false);
  const [armedId,setArmedId] = useState<string | null>(null);
  const [removingId,setRemovingId] = useState<string | null>(null);
  const [attError,setAttError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const activeSlugRef = useRef(slug);
  activeSlugRef.current = slug;
  const heading = useRef<HTMLHeadingElement>(null);
  const members = JSON.stringify([row?.engagement_ids, row?.engagement_revision]);
  const available = !!row;
  useEffect(() => {
    setArmedId(null);
    setRemovingId(null);
    setAttError(null);
    setPinning(false);
  }, [slug]);
  async function handlePinFile(file: File) {
    const targetSlug = slug;
    setPinning(true);
    setAttError(null);
    try {
      await apiClient.request(
        "/api/initiative/attachment?id=" + encodeURIComponent(targetSlug),
        {
          method: "POST",
          headers: {
            "Content-Type": "application/octet-stream",
            "X-Maestro-Filename": encodeURIComponent(file.name),
          },
          body: file,
        },
      );
      if (activeSlugRef.current !== targetSlug) return;
      setRetry(n => n + 1);
      streamStore.check();
    } catch (err) {
      if (activeSlugRef.current !== targetSlug) return;
      setAttError(err instanceof Error ? err.message : "Couldn't pin file.");
    } finally {
      if (activeSlugRef.current === targetSlug) setPinning(false);
    }
  }
  async function handleRemoveTap(file: InitiativeAttachment) {
    if (armedId !== file.id) {
      setArmedId(file.id);
      setAttError(null);
      return;
    }
    const targetSlug = slug;
    setArmedId(null);
    setRemovingId(file.id);
    setAttError(null);
    try {
      await apiClient.request("/api/initiative/attachment/remove", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slug: targetSlug, id: file.id }),
      });
      if (activeSlugRef.current !== targetSlug) return;
      setRetry(n => n + 1);
      streamStore.check();
    } catch (err) {
      if (activeSlugRef.current !== targetSlug) return;
      setAttError(err instanceof Error ? err.message : "Couldn't remove attachment.");
    } finally {
      if (activeSlugRef.current === targetSlug) setRemovingId(null);
    }
  }
  useLayoutEffect(() => {
    const panel = document.getElementById("detail");
    if (panel) panel.scrollTop = 0;
    heading.current?.focus({preventScroll:true});
  },[slug]);
  useEffect(() => {
    if (!available) return;
    let active = true;
    apiClient.request<Detail>("/api/initiative?id="+slug).then(next => {
      if (!active) return;
      if (!Array.isArray(next.engagements) || !Array.isArray(next.attachments) || !Array.isArray(next.notes)) throw Error();
      setDetail(next);
      setReadAt(new Date().toLocaleString());
      setError(false);
    }).catch(() => { if (active) setError(true); });
    return () => { active = false; };
  },[apiClient,slug,retry,saved,signingHour,available,members,row?.revision,row?.edited_at,row?.note_count,row?.attachment_revision,state.initiatives?.day]);
  function openReason(reason:InitiativeReason) {
    if (reason.kind === "decision") overlayBridge?.openLinked(reason.id);
    if (reason.kind === "approval") {
      uiStore.pickPane("approvals");
      if (ui.isPhone) uiStore.backToDrawer();
      setTimeout(() => document.getElementById("approval-"+reason.id)?.focus(),0);
    }
    if (reason.kind === "wait") { uiStore.pickPane("waits"); uiStore.openWait(reason.id); }
  }
  function ask() {
    if (!row) return;
    const box = document.querySelector<HTMLTextAreaElement>("#box");
    if (!box) return;
    if (ui.isPhone) uiStore.closeDetail();
    uiStore.showTabletChat(true);
    const prompt = "Please update " + row.title + " (" + row.slug + "). ";
    box.value = prompt + box.value;
    box.dispatchEvent(new Event("input", {bubbles:true}));
    setTimeout(() => box.focus(), 0);
    box.setSelectionRange(prompt.length, prompt.length);
  }
  if (!row) return <div className="empty">Initiative unavailable · <button className="linkish" onClick={() => uiStore.backInitiative()}>Back</button></div>;
  const entries = detail ? [...detail.engagements,...(earlier ? detail.earlier ?? [] : [])] : [];
  return <div className="initiative-detail">
    {!ui.isPhone && <button className="linkish" onClick={() => uiStore.backInitiative()}>‹ Back</button>}
    {membershipFailed(state) && <InitiativesError state={state}/>}
    <h2 tabIndex={-1} ref={heading}>{row.title}</h2>
    <div className="initiative-context"><b className="initiative-state">{row.state}</b>
      {revisit(row) && " · " + revisit(row)}
      {row.edited_at && <>{" · Last updated "}{shortDay(row.edited_at)}{row.edited_by ? " by " + actorLabel(row.edited_by, trakker) : ""}</>}</div>
    {row.grant && <div className="initiative-grant">Updates delegated to <strong>{row.grant.nickname}</strong></div>}
    <section><h3>Goal</h3><p>{row.description || "No goal recorded"}</p></section>
    <InitiativeIssues title="Linked issues" issues={row.issues}/>
    <InitiativeIssues title="Issues from engagements" issues={row.engagement_issues}/>
    {error ? <div role="alert">Initiative details unavailable{readAt && " · Last read " + readAt} · <button className="linkish" onClick={() => setRetry(n=>n+1)}>Retry</button></div>
      : !detail ? <p>Loading details…</p> : null}
    <section><h3>Most recent status</h3>
      {detail && <p>{detail.status || "No status recorded"}</p>}
      {detail?.status_at && <small>{shortDay(detail.status_at)}</small>}
      {row.next && <p><strong>Next:</strong> {row.next}{row.next_by && <small> · {actorLabel(row.next_by, trakker)}</small>}</p>}
    </section>
    <section><h3>Waiting on</h3>
      {row.observed.map(reason => <button key={reason.kind+reason.id} className="initiative-entry" onClick={() => openReason(reason)}>
        {reason.summary} ›</button>)}
      {row.waiting_on && <p>{row.waiting_on}</p>}
      {row.errors.map(message => <p key={message} role="status">{message}</p>)}
      {!row.waiting_on && !row.observed.length && !row.errors.length && <p>{row.waiting}</p>}
    </section>
    {detail && <>
      <section><h3>Full plan</h3><p>{detail.plan || "No plan recorded"}</p></section>
      <InitiativeNotes slug={slug} notes={detail.notes} scope={scope}/>
      <section>
        <div className="initiative-title"><h3>Attachments</h3>
          <div className="initiative-att-actions">
            {row.state !== "done" && <>
              <input
                ref={fileInputRef}
                type="file"
                accept=".png,.jpg,.jpeg,.webp,.gif,.mp4,.webm,.mov,.md,.pdf,.html,.htm"
                hidden
                onChange={(ev) => {
                  const picked = ev.target.files?.[0];
                  ev.target.value = "";
                  if (picked) void handlePinFile(picked);
                }}
              />
              <button
                type="button"
                className="linkish"
                disabled={pinning}
                onClick={() => fileInputRef.current?.click()}
              >
                {pinning ? "Pinning…" : "Pin file"}
              </button>
            </>}
            <button type="button" className="linkish" onClick={() => setRetry(n => n + 1)}>Refresh</button>
          </div>
        </div>
        {attError && <div className="initiative-att-err" role="alert">{attError}</div>}
        {!detail.attachments.length && <p>No attachments</p>}
        {detail.attachments.map(file => {
          const href = attachmentsStore.mediaUrl(file);
          const label = file.title || file.caption || file.filename || file.id;
          const isArmed = armedId === file.id;
          const isRemoving = removingId === file.id;
          return <div className="keptrow" key={file.id}>
            <span className="keptrow-main">
              {href ? <a href={href} target="_blank" rel="noopener noreferrer">{label}</a>
                : <span>{label} · unavailable</span>}
              <small> · {file.ext.toUpperCase()}{file.pinned ? " · Pinned" : ""}</small>
            </span>
            {file.pinned && (
              <button
                type="button"
                className={"initiative-att-rm" + (isArmed ? " armed" : "")}
                disabled={isRemoving}
                aria-label={isArmed ? "Confirm remove " + label : "Remove " + label}
                title={isArmed ? "Tap again to remove" : "Remove"}
                onClick={() => void handleRemoveTap(file)}
                onKeyDown={(ev) => {
                  if (ev.key === "Escape" && isArmed) {
                    ev.stopPropagation();
                    setArmedId(null);
                  }
                }}
                onBlur={() => {
                  if (isArmed) setArmedId(null);
                }}
              >
                {isRemoving ? "Removing..." : isArmed ? "Confirm remove" : <TrashIcon />}
              </button>
            )}
          </div>;
        })}
      </section>
      <details className="initiative-group"><summary>Engagements ({detail.engagements.length + (detail.earlier?.length ?? 0)})</summary>
        {entries.map(e => <button key={e.id} className="initiative-entry" onClick={() => void engagementStore.open(e.id)}>
          <span>› {e.title}</span>
          <small>{e.state}</small></button>)}
        {!entries.length && <p>No recent engagements</p>}
        {!!detail.earlier?.length && !earlier && <button className="linkish" onClick={() => setEarlier(true)}>Show earlier</button>}
      </details>
      {!!detail.log?.length && <details className="initiative-group"><summary>History ({detail.log.length})</summary>
        <ul className="initiative-history">
          {detail.log.map(entry => <li key={entry.revision}><small>{shortDay(entry.at)} · <strong>{actorLabel(entry.by, trakker)}</strong> · {entry.changed.join(", ")}</small></li>)}
        </ul>
      </details>}
      <button className="ask-initiative" onClick={ask}>Ask {trakker} to update</button>
    </>}
  </div>;
}
