import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { NONE_OF_THESE, blocked, options, reasonProblem, recommended, selected, stale, summary } from "../stores/answerStore.ts";
import { itemKey } from "../stores/itemsSeenStore.ts";
import { ID_POLLS, ID_POLL_MS } from "../stores/overlayStore.ts";
import type { IdCardResponse, OpenItem, StateResponse } from "../types/api.ts";
import type { AttachmentRow } from "../types/media.ts";
import { useAppStores } from "./AppContext.tsx";
import { AttachmentTile } from "./AttachmentsSection.tsx";
import { StaleNote } from "./StaleNote.tsx";
import { useTrakkerName } from "./TrakkerName.tsx";

export function useBoard(state: StateResponse | null) {
  const store = useAppStores().uiStore.answers;
  const scope = JSON.stringify([location.pathname, state?.project]);
  const board = useSyncExternalStore(store.subscribe, () => store.read(scope));
  const rows = state?.open_items?.filter(item => {
    const draft = board.drafts[item.id];
    return draft?.status !== "saved" || draft.revision !== item.revision;
  });
  return {store, scope, board, rows, label:"Open items (" + (rows?.length ?? "?") + ")"};
}

/** How many of the board's open items the list hasn't shown yet (#1248). */
export function useUnseen(state: StateResponse | null) {
  const store = useAppStores().uiStore.itemsSeen;
  const {rows, scope} = useBoard(state);
  const seen = useSyncExternalStore(store.subscribe, () => store.read(scope));
  const keys = rows?.map(itemKey) ?? null;
  return {store, scope, keys, unseen: keys ? keys.filter(key => !seen.has(key)).length : 0};
}

export function AnswerResults({state}: {state:StateResponse | null}) {
  const {uiStore, overlayBridge} = useAppStores();
  const {board, rows} = useBoard(state);
  const first = useRef<HTMLButtonElement>(null);
  const sending = useRef(false);
  useEffect(() => {
    if (sending.current && !board.busy) first.current?.focus();
    sending.current = board.busy;
  }, [board.busy]);
  const errors = Object.values(board.drafts).filter(draft => {
    if (!rows || draft.status === "saved" || draft.status === "sending") return false;
    const item = rows.find(row => row.id === draft.item);
    return draft.error || !item || stale(item, draft) || blocked(item);
  });
  return <div className="answer-results">
    <span role="status">{summary(board)}</span>
    {errors.map((draft,i) => {
      const item = rows?.find(row => row.id === draft.item);
      return <button key={draft.item} type="button" className="linkish" ref={i === 0 ? first : null}
        onClick={() => {
          overlayBridge?.leaveEngagement();
          uiStore.openQueueItem(draft.item);
          overlayBridge?.resetDetailScroll();
        }}>{draft.item} · {!item ? "No longer open" : draft.error || "Decision changed"}</button>;
    })}
  </div>;
}

export function SubmitAnswers({state}: {state:StateResponse | null}) {
  const {apiClient, streamStore} = useAppStores();
  const {board, rows, store, scope} = useBoard(state);
  const count = selected(rows, board).length;
  return <button type="button" className="item-submit" disabled={board.busy || !count}
    onClick={async () => {
      await store.submit(scope, rows, apiClient);
      streamStore.check();
    }}>Submit {count} {count === 1 ? "answer" : "answers"}</button>;
}

function source(item: OpenItem, trakker: string) {
  return [item.kind === "trakker_ask" ? "From " + trakker : item.nickname, item.id, item.urgency === "now" ? "Urgent" : null].filter(Boolean).join(" · ");
}

function decision(item: OpenItem) {
  if (item.advice) return [item.label, item.advice.context, item.advice.question];
  return [item.label, item.briefing, item.prompt].filter(Boolean).filter((s, i, all) => all.indexOf(s) === i);
}

export function OpenItemsList({ state }: { state: StateResponse | null }) {
  const trakker = useTrakkerName();
  const { uiStore, overlayBridge, streamStore } = useAppStores();
  const ui = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const {rows} = useBoard(state);
  const {store, scope, keys} = useUnseen(state);
  // On a phone the list is on screen only while the drawer is open.
  const visible = ui.view === "console" && (!ui.isPhone || ui.drawer);
  const shown = keys ? JSON.stringify(keys) : null;
  useEffect(() => {
    // Never clear marks while the queue is unknown: its return would light the dot for everything.
    if (!visible || shown === null) return;
    const mark = () => {
      if (document.visibilityState !== "hidden") store.mark(scope, JSON.parse(shown) as string[]);
    };
    mark();
    document.addEventListener("visibilitychange", mark);
    return () => document.removeEventListener("visibilitychange", mark);
  }, [visible, shown, scope, store]);
  if (!rows) return <div className="empty">Queue unavailable
    <button className="linkish" type="button" onClick={() => streamStore.open()}>Refresh</button>
  </div>;
  if (!rows.length) return <><StaleNote state={state} read="queue" /><div className="empty">No open items.</div></>;

  return <><StaleNote state={state} read="queue" />{rows.map(item => (
    <button key={item.id} type="button" className="initiative-row open-item-row"
      aria-pressed={ui.openItem === item.id}
      onClick={() => {
        overlayBridge?.leaveEngagement();
        uiStore.openQueueItem(item.id);
        overlayBridge?.resetDetailScroll();
      }}>
      <small>{source(item, trakker)}</small>
      {decision(item).map((text, i) =>
        <span key={i} className={i === 0 ? "initiative-title" : i === 1 ? "item-context" : undefined}>{text}</span>)}
    </button>
  ))}</>;
}

export function OpenItemDetail({ state, id }: { state: StateResponse | null; id: string | null }) {
  const trakker = useTrakkerName();
  const { overlayBridge, apiClient } = useAppStores();
  const {board, rows, store, scope:project} = useBoard(state);
  const scope = project + id;
  if (id === "history") return <History key={scope} />;
  if (!state?.open_items) return <div className="empty">Queue unavailable</div>;
  if (!id) return <div className="empty">Select an open item to see its details.</div>;
  const item = rows?.find(row => row.id === id);
  const draft = board.drafts[id];
  const receipt = state.item_receipts?.[id] ?? (draft?.status === "saved" ? draft : null);
  const previous = draft && draft.status !== "saved" && draft.status !== "sending" &&
    (!item || stale(item, draft) || blocked(item)) ? <section className="warn">
      {item && <h3>Decision changed · pick again</h3>}
      <p>Previous answer · {draft.label}</p>
      {draft.words && <p>{draft.words}</p>}
      {!item && draft.status === "changed" && draft.error && <p>{draft.error}</p>}
      {board.results[id]?.status === "failed" && board.results[id]?.revision === draft.revision && <>
        <p role="status">{draft.error}</p>
        <button className="linkish" type="button" onClick={() => store.checkHistory(project,draft,apiClient)}>Check History</button>
      </>}
      <button className="linkish" type="button" onClick={() => store.discard(project,id)}>Discard previous answer</button>
    </section> : null;
  if (!item) return <div className={"open-item-detail" + (receipt ? " empty" : "")}>
    <StaleNote state={state} read="queue" />
    {receipt ? <p role="status">{id + " · Saved · " + receipt.label + ". See History for delivery."}</p>
      : <KnownItem key={scope} id={id} />}
    {previous}
  </div>;
  const agent = state.agents.find(row => row.questions?.some(q => q.id === id));
  const sid = agent?.session_id;
  const lines = decision(item);
  const [title, ...body] = lines;
  const advice = item.advice;
  const question = item.kind === "question" && item.waiting_prompt?.trim();
  const showQuestion = question && !lines.some(line => line?.includes(question));
  return (
    <div className="initiative-detail open-item-detail">
      <StaleNote state={state} read="queue" />
      <div className="initiative-context">{source(item, trakker)}</div>
      <h2>{title}</h2>
      {body.map((text, i) => <p key={i} className={i === 1 ? "decision-prompt" : undefined}>{text}</p>)}
      {showQuestion && <p className="held-question">{question}</p>}
      {!item.briefing && item.weight === "substantial" ? <p>Briefing unavailable.</p> : null}
      {item.blocks.length ? <p>Blocks {item.blocks.join(", ")}</p> : null}
      {previous}
      {item.attachments?.length ? <OpenItemAttachments itemId={item.id} rows={item.attachments} /> : null}
      {advice && item.revision ? <Answer key={scope + item.revision} state={state} item={item} advice={advice} /> : <section>
        <h3>Recommendation</h3>
        <p>{item.recommendation || `Awaiting ${trakker}’s recommendation`}</p>
        {item.rationale ? <p>{item.rationale}</p> : null}
        {item.unsure ? <p>Unsure · {item.unsure}</p> : null}
        {item.recommendation && <small>Awaiting {trakker}’s options</small>}
      </section>}
      <Source key={scope} id={item.id} />
      {sid && item.kind !== "trakker_ask" && <button className="initiative-entry" type="button"
        onClick={() => {
          overlayBridge?.openAgent(sid, id);
          setTimeout(() => document.querySelector<HTMLElement>('#detail [data-question="' + id + '"]')
            ?.scrollIntoView?.({ block: "start" }), 0);
        }}>View {id} in Agents ›</button>}
    </div>
  );
}

/** What the queue holds of an item that isn't in the open list: settled, parked, or of a kind answered elsewhere. */
function KnownItem({ id }: { readonly id: string }) {
  const { apiClient, overlayBridge } = useAppStores();
  const [answer, setAnswer] = useState<IdCardResponse>({ state: "loading" });
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    let active = true;
    let polls = 0;
    const read = async () => {
      const next = await apiClient.request<IdCardResponse>("/api/id?ref=" + encodeURIComponent(id))
        .catch((e: unknown): IdCardResponse => ({ state: "failed", error: e instanceof Error ? e.message : String(e) }));
      if (!active) return;
      if (next?.state !== "loading") setAnswer(next ?? { state: "failed", error: "no answer" });
      else if (++polls < ID_POLLS) timer = setTimeout(() => void read(), ID_POLL_MS);
      else setAnswer({ state: "failed", error: "Maestro didn't answer in time" });
    };
    void read();
    return () => { active = false; clearTimeout(timer); };
  }, [apiClient, id]);
  if (answer.state === "loading") return <p className="empty" role="status">Looking up {id}…</p>;
  if (answer.state === "not_found") return <p className="empty" role="status">{id} isn’t in the queue.</p>;
  if (answer.state === "failed") return <p className="empty" role="status">{id} is no longer open. Couldn’t look it up: {answer.error.replace(/\.+$/, "")}.</p>;
  const card = answer.card;
  const sid = card.link?.agent;
  return <div className="initiative-detail">
    <div className="initiative-context" role="status">{[id, card.state, ...card.who].filter(Boolean).join(" · ")}</div>
    <h2>{card.title}</h2>
    {[card.text, card.prompt].filter((s, i, all) => s && s !== card.title && all.indexOf(s) === i)
      .map(s => <p key={s}>{s}</p>)}
    {card.recommendation && <section>
      <h3>Recommendation</h3>
      <p>{card.recommendation}</p>
      {card.rationale && <p>{card.rationale}</p>}
      {card.unsure && <p>Unsure · {card.unsure}</p>}
    </section>}
    {sid && card.link && <button className="initiative-entry" type="button"
      onClick={() => overlayBridge?.openAgent(sid)}>{card.link.label} ›</button>}
  </div>;
}

/** The arrows under an open item, and on the last one the list's Submit (#1577). It stays mounted from item
    to item, so an arrow keeps focus and an item that closes keeps its place. */
export function OpenItemNav({state, id}: {state: StateResponse | null; id: string | null}) {
  const {uiStore, overlayBridge} = useAppStores();
  const {isPhone} = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const {rows} = useBoard(state);
  const ids = rows?.map(row => row.id) ?? [];
  // The list as it was when it last held this item: where a closed one sat.
  const [order, setOrder] = useState<string[]>([]);
  const at = id ? ids.indexOf(id) : -1;
  if (at >= 0 && JSON.stringify(ids) !== JSON.stringify(order)) setOrder(ids);
  if (!rows || !id || id === "history") return null;
  const before = at >= 0 ? at - 1
    : ids.indexOf(order.slice(0, Math.max(order.indexOf(id), 0)).filter(key => ids.includes(key)).at(-1) ?? "");
  const previous = ids[before];
  const next = ids[at >= 0 ? at + 1 : before + 1];
  const last = at >= 0 && !next;
  // aria-disabled, not disabled: the arrow keeps focus on reaching either end.
  const arrow = (name: string, sign: string, to: string | undefined) =>
    <button type="button" className="item-arrow" aria-label={name + " open item"} aria-disabled={!to}
      onClick={() => {
        if (!to) return;
        uiStore.openQueueItem(to);
        overlayBridge?.resetDetailScroll();
      }}>{sign}</button>;
  return <div className="item-nav">
    {/* On a phone the list, with its results, is behind the item. */}
    {isPhone && (last || at < 0) && <AnswerResults state={state} />}
    {ids.length > 0 && <div className="item-nav-row">
      {arrow("Previous", "←", previous)}
      <span role="status">{at >= 0 && (at + 1) + " of " + ids.length}</span>
      {last && <SubmitAnswers state={state} />}
      {arrow("Next", "→", next)}
    </div>}
  </div>;
}

type Message = { state: string; text?: string; author?: string; at?: string };

function OpenItemAttachments({
  itemId,
  rows,
}: {
  readonly itemId: string;
  readonly rows: readonly AttachmentRow[];
}) {
  const seen = new Map<string, number>();
  return (
    <section className="att open-item-attachments" aria-label="Attachments">
      <h3>Attachments ({rows.length})</h3>
      <div className="tiles">
        {rows.map((row) => {
          const occ = seen.get(row.id) ?? 0;
          seen.set(row.id, occ + 1);
          return <AttachmentTile key={`open-item:${itemId}|${row.id}|${occ}`} row={row} showMeta />;
        })}
      </div>
    </section>
  );
}

function Source({id}: {id: string}) {
  const {apiClient} = useAppStores();
  const [message, setMessage] = useState<Message | null>(null);
  const generation = useRef(0);
  async function loadSource() {
    const current = ++generation.current;
    try {
      const value = await apiClient.request<Message>("/api/open-items/source?id=" + encodeURIComponent(id));
      if (generation.current === current) setMessage(value);
    } catch {
      if (generation.current === current) setMessage({state:"unavailable"});
    }
  }
  return <section><details>
    <summary onClick={ev => {
      if (!ev.currentTarget.parentElement?.hasAttribute("open")) void loadSource();
    }}>Source message</summary>
    {!message ? <p>Loading…</p> : message.state === "ok" ? <>
      <small>{message.author}{message.at && " · " + new Date(message.at).toLocaleString()}</small>
      <p>{message.text}</p>
    </> : <p>{message.state === "pending" ? "Waiting for source message" : "Source message unavailable"}</p>}
  </details></section>;
}

type Advice = NonNullable<OpenItem["advice"]>;

function Answer({item, advice, state}: {item: OpenItem; advice: Advice; state:StateResponse}) {
  const trakker = useTrakkerName();
  const {streamStore} = useAppStores();
  const {board, store, scope} = useBoard(state);
  const draft = board.drafts[item.id];
  const current = draft && !stale(item, draft) ? draft : null;
  const choice = current?.choice ?? "";
  const words = current?.words ?? "";
  const reasonError = reasonProblem(item, choice, words);
  const reasonErrorId = "reason-error-" + item.id;
  const review = advice.review;
  const busy = draft?.status === "sending";
  const pick = recommended(advice);
  return <section>
    {pick !== null && <><h3>{trakker} recommends</h3><p>{pick} · {advice.why}</p></>}
    {review && <p>v{review.number} · round {review.round} · {review.head.slice(0, 8)}
      {review.pr && <> · PR #{review.pr}. Ready lets {trakker} take the PR out of draft on GitHub. It gives no train approval.</>}</p>}
    <fieldset disabled={busy}>
      <legend>Your answer</legend>
      {options(advice).map(([key, label]) => <label key={key} className="item-option">
        <input type="radio" name="decision" checked={choice === key} onChange={() => store.edit(scope,item,key,words)} />
        {label}
      </label>)}
      {choice && <>
        <button type="button" className="linkish" onClick={() => store.edit(scope,item,"","")}>Clear selection</button>
        <label>{choice === NONE_OF_THESE ? "What do you want instead? (optional)"
          : review && choice === "fix" ? "Reason (optional: name findings to fix)" : "Reason (optional)"}<textarea rows={2} value={words}
          aria-invalid={reasonError ? true : undefined} aria-describedby={reasonError ? reasonErrorId : undefined}
          onChange={ev => store.edit(scope,item,choice,ev.target.value)} /></label>
        {reasonError && <p id={reasonErrorId} className="reason-error" role="alert">{reasonError}</p>}
      </>}
    </fieldset>
    {draft?.status === "changed" &&
      <button type="button" className="linkish" onClick={() => streamStore.open()}>Refresh decision</button>}
    <p role="status">{busy ? (board.retrying ? "Retrying…" : "Saving…") : draft?.error}</p>
  </section>;
}

type HistoryPage = {
  items: Array<{id:string; label:string; nickname?:string; briefing:string; prompt?:string;
    answers:Array<{response:string; label:string; advice:Advice; words:string; outcome?:string; reason?:string; github?:string; delivery?:string}>;
    settled?:{how:string; reasoning:string; words?:string}}>;
  more:boolean;
};

function History() {
  const {apiClient} = useAppStores();
  const [page, move] = useState(0);
  const [result, show] = useState<HistoryPage | null | "error">(null);
  useEffect(() => {
    let active = true;
    apiClient.request<HistoryPage>("/api/open-items/history?id=" + page)
      .then(data => { if (active) show(data); })
      .catch(() => { if (active) show("error"); });
    return () => { active = false; };
  }, [page, apiClient]);
  return <div className="initiative-detail open-item-detail">
    <h2>History</h2>
    {!result ? "Loading…" : result === "error" ? "History unavailable" : <>
      {!result.items.length && <p>No answers yet.</p>}
      {result.items.map(row => <section key={row.id}>
        <h3>{row.nickname} · {row.id}</h3>
        <b>{row.label}</b>
        {row.answers.map(answer => <article key={answer.response}>
          <p>{answer.advice.context}</p><p>{answer.advice.question}</p>
          <p>{answer.label} · {answer.outcome || (answer.delivery ? "Saved" : "Saved · delivery pending")}</p>
          {answer.words && <p>{answer.words}</p>}
          {answer.reason && <p>{answer.reason}</p>}
          {answer.github && <p>GitHub · {answer.github}</p>}
          {answer.delivery && <p>Relay · {answer.delivery}</p>}
        </article>)}
        {!row.answers.length && <><p>{row.briefing}</p><p>{row.prompt}</p>
          <p>{row.settled?.how} · {row.settled?.reasoning}</p><p>{row.settled?.words}</p></>}
      </section>)}
      {result.more && <button className="initiative-entry" onClick={() => move(page + 20)}>Older</button>}
    </>}
    {page > 0 && <button className="initiative-entry" onClick={() => move(page - 20)}>Newer</button>}
  </div>;
}
