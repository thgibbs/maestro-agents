import { clock, dayLabel } from "../lib/format.ts";
import type { OpenWait, StateResponse } from "../types/api.ts";
import { AgentPortrait } from "./AgentIdentity.tsx";
import { LinkedText } from "./RichText.tsx";

function WaitTime({ at }: { readonly at: string }) {
  return <time dateTime={at}>{dayLabel(at)}{" · "}{clock(at)}</time>;
}

export function WaitsList({ state, selected, onOpen }: {
  readonly state: StateResponse | null;
  readonly selected: string | null;
  readonly onOpen: (id: string) => void;
}) {
  if (!Array.isArray(state?.waits)) {
    return <div className="ag empty">{state?.loaded ? "Waits aren’t available." : "Loading waits…"}</div>;
  }
  if (!state.waits.length) return <div className="ag empty">No open waits.</div>;
  return state.waits.map((wait) => (
    <button key={wait.id} type="button" className={"ag wait-row" + (selected === wait.id ? " sel" : "")}
      aria-pressed={selected === wait.id} onClick={() => onOpen(wait.id)}>
      <span className="nm">{wait.title}</span>
      {wait.initiatives?.length ? <span className="ds">{wait.initiatives.map((t) => t.title).join(" · ")}</span> : null}
    </button>
  ));
}

export function WaitDetail({ wait, onOpenInitiative }: {
  readonly wait: OpenWait;
  readonly onOpenInitiative: (slug: string) => void;
}) {
  const initiatives = Array.isArray(wait.initiatives) ? wait.initiatives : [];
  return (
    <div className="wait-detail">
      <h2>{wait.title}</h2>
      <div className="sub">{wait.id} · {wait.kind}</div>
      <div className="sec">
        <h3>Description</h3>
        {wait.description ? <div className="wdesc"><LinkedText text={wait.description} /></div> :
          <div className="nothing">No description</div>}
      </div>
      <div className="sec">
        <h3>When it notifies</h3>
        {wait.kind === "timer" && wait.at ? <WaitTime at={wait.at} /> : <div>{wait.condition}</div>}
        {wait.deadline ? <div>Deadline <WaitTime at={wait.deadline} /></div> : null}
      </div>
      <div className="sec">
        <h3>Who gets notified</h3>
        {wait.recipient ? <div className="wait-recipient"><AgentPortrait agent={wait.recipient} />
          <span>{wait.recipient.nickname}</span></div> : <div className="nothing">No confirmed holder</div>}
      </div>
      <div className="sec">
        <h3>{initiatives.length > 1 ? "Initiatives" : "Initiative"}</h3>
        <div className="wait-location">
          {!initiatives.length ? <span className="nothing">No initiative</span> : null}
          {initiatives.map((initiative) => <button key={initiative.slug} type="button" className="linkish"
            onClick={() => onOpenInitiative(initiative.slug)}>
            {initiative.title}
          </button>)}
        </div>
      </div>
      <div className="sec">
        <h3>Added</h3>
        <div><WaitTime at={wait.added_at} /> by {wait.added_by}</div>
      </div>
    </div>
  );
}
