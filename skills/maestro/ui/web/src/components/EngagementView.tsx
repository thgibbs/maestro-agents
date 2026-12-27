import { useLayoutEffect, useRef, useSyncExternalStore } from "react";
import { prUrl } from "../lib/urls.ts";
import type { EngagementKeptAttachment } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";
import { TaskList, taskFinished, taskState } from "./TaskChecklist.tsx";
import { useTrakkerName } from "./TrakkerName.tsx";
import { WaitDescription } from "./WaitDescription.tsx";

interface FactTime {
  readonly at?: string | null | undefined;
}

interface ReportCheckPr {
  readonly ref: string;
  readonly engagement?: boolean | undefined;
  readonly this_task?: boolean | null | undefined;
}

interface ReportCheckCommit {
  readonly sha: string;
  readonly matches?: string | null | undefined;
}

interface ReportChecks {
  readonly prs?: readonly ReportCheckPr[] | undefined;
  readonly commits?: readonly ReportCheckCommit[] | null | undefined;
}

interface ReportRevision {
  readonly version?: number | undefined;
  readonly by: string;
  readonly who: string;
  readonly at?: FactTime | null | undefined;
  readonly text: string;
}

interface ReportRevised {
  readonly by: string;
  readonly who: string;
  readonly at?: FactTime | null | undefined;
}

interface EngagementReport {
  readonly id: string;
  readonly by: string;
  readonly who: string;
  readonly at?: FactTime | null | undefined;
  readonly text: string;
  readonly revised?: ReportRevised | null | undefined;
  readonly revisions?: readonly ReportRevision[] | undefined;
  readonly checks?: ReportChecks | null | undefined;
}

interface ReleaseFact {
  readonly item: string;
  readonly state: string;
}

interface TaskDecision {
  readonly id: string;
  readonly label: string;
  readonly words?: string | null | undefined;
  readonly how?: string | null | undefined;
  readonly settled?: FactTime | null | undefined;
}

interface EngagementWait {
  readonly id: string;
  readonly kind?: string | undefined;
  readonly state: string;
  readonly what?: string | null | undefined;
  readonly description?: string | null | undefined;
  readonly message?: string | null | undefined;
  readonly words?: string | null | undefined;
  readonly accepted?: { readonly by?: string | null; readonly at?: string | null } | null | undefined;
  readonly ended?: { readonly words?: string | null; readonly at?: string | null } | null | undefined;
}

interface ReportSummary {
  readonly id: string;
  readonly by: string;
  readonly who?: string | undefined;
  readonly at?: FactTime | null | undefined;
  readonly text?: string | undefined;
  readonly revised?: ReportRevised | null | undefined;
  readonly revisions?: readonly ReportRevision[] | undefined;
}

interface TaskDependency {
  readonly task: string;
  readonly title: string;
  readonly state: string;
  readonly met?: boolean | undefined;
}

interface EngagementTask {
  readonly id: string;
  readonly title: string;
  readonly state: string;
  readonly depends_on?: readonly TaskDependency[] | undefined;
  readonly needed_by?: readonly TaskDependency[] | undefined;
  readonly agents?: readonly { readonly nickname?: string | null; readonly process: string }[] | undefined;
  readonly release?: readonly ReleaseFact[] | undefined;
  readonly waits?: readonly EngagementWait[] | undefined;
  readonly decisions?: readonly TaskDecision[] | undefined;
}

interface EngagementNote {
  readonly id: string;
  readonly by: string;
  readonly who: string;
  readonly words?: string | null | undefined;
  readonly re?: string | null | undefined;
  readonly at?: FactTime | null | undefined;
  readonly text: string;
}

interface EngagementMention {
  readonly ref: string;
  readonly why: string;
}

interface EngagementData {
  readonly id: string;
  readonly title: string;
  readonly ask: string;
  readonly state: string;
  readonly ended?: boolean | undefined;
  readonly created?: FactTime | null | undefined;
  readonly state_changed?: FactTime | null | undefined;
  readonly issues?: readonly string[] | undefined;
  readonly mentions?: readonly EngagementMention[] | undefined;
  readonly issue_links?: Readonly<Record<string, string | null>> | undefined;
  readonly prs?: readonly string[] | undefined;
  readonly pr_links?: Readonly<Record<string, string | null>> | undefined;
  readonly release?: readonly ReleaseFact[] | undefined;
  readonly report?: EngagementReport | null | undefined;
  readonly reports?: readonly ReportSummary[] | undefined;
  readonly tasks?: readonly EngagementTask[] | undefined;
  readonly depends_on?: readonly string[] | undefined;
  readonly needed_by?: readonly string[] | undefined;
  readonly notes?: readonly EngagementNote[] | undefined;
  readonly kept?: readonly EngagementKeptAttachment[] | undefined;
  readonly kept_over?: { readonly count?: number | undefined } | null | undefined;
}

function formatWhen(fact: FactTime | null | undefined): string {
  return fact && fact.at ? String(fact.at).replace(/:\d\dZ$/, "Z").replace("T", " ") : "";
}

function attachmentTimeMs(at: string | null | undefined): number {
  if (!at) return Number.NEGATIVE_INFINITY;
  const parsed = Date.parse(at);
  return Number.isNaN(parsed) ? Number.NEGATIVE_INFINITY : parsed;
}

function sortAttachmentsNewestFirst(rows: readonly EngagementKeptAttachment[]): EngagementKeptAttachment[] {
  return [...rows].sort((a, b) => {
    const ta = attachmentTimeMs(a.at);
    const tb = attachmentTimeMs(b.at);
    if (ta === tb) return 0;
    return tb > ta ? 1 : -1;
  });
}

function StatePill({ state }: { readonly state: string }) {
  const words = String(state || "").replace(/_/g, " ");
  const cls =
    state === "done"
      ? "s-fin"
      : state === "dropped"
        ? "s-dead"
        : state === "waiting_owner" || state === "blocked"
          ? "s-wait"
          : "s-work";
  return (
    <span className={"pill " + cls}>
      <span className="dot" />
      {words}
    </span>
  );
}

function EngLink({
  refLabel,
  url,
}: {
  readonly refLabel: string;
  readonly url: string | null | undefined;
}) {
  const href = prUrl(url);
  if (href) {
    return (
      <a href={href} target="_blank" rel="noopener noreferrer" title="open on GitHub">
        {refLabel + " ↗"}
      </a>
    );
  }
  return <span>{refLabel}</span>;
}

type WrittenBlock =
  | { readonly kind: "h"; readonly text: string }
  | { readonly kind: "ul"; readonly items: string[] }
  | { readonly kind: "p"; readonly text: string };

function parseWrittenText(text: string): WrittenBlock[] {
  const blocks: WrittenBlock[] = [];
  let list: string[] | null = null;
  for (const line of String(text || "").split("\n")) {
    if (line.startsWith("## ")) {
      list = null;
      blocks.push({ kind: "h", text: line.slice(3) });
      continue;
    }
    if (/^\s*[-*] /.test(line)) {
      if (!list) {
        list = [];
        blocks.push({ kind: "ul", items: list });
      }
      list.push(line.replace(/^\s*[-*] /, ""));
      continue;
    }
    list = null;
    if (line.trim()) blocks.push({ kind: "p", text: line });
  }
  return blocks;
}

function WrittenText({ text }: { readonly text: string }) {
  const blocks = parseWrittenText(text);
  return (
    <div className="wtext">
      {blocks.map((block, index) => {
        if (block.kind === "h") {
          return (
            <div key={index} className="rh">
              {block.text}
            </div>
          );
        }
        if (block.kind === "ul") {
          return (
            <ul key={index}>
              {block.items.map((item, ii) => (
                <li key={ii}>{item}</li>
              ))}
            </ul>
          );
        }
        return <p key={index}>{block.text}</p>;
      })}
    </div>
  );
}

function CheckLine({ checks }: { readonly checks: ReportChecks }) {
  const parts: Array<readonly [string, boolean | null]> = [];
  const prs = Array.isArray(checks.prs) ? checks.prs : [];
  if (prs.length) {
    const mine = prs.filter((c) => (c.this_task === null || c.this_task === undefined ? c.engagement : c.this_task));
    parts.push([prs.length + (prs.length === 1 ? " PR named" : " PRs named"), mine.length === prs.length]);
    const stray = prs.filter((c) => !mine.includes(c)).map((c) => c.ref);
    if (stray.length) parts.push(["no match: " + stray.join(" "), false]);
  }
  if (checks.commits === null) {
    parts.push(["commits unchecked: the ledger's events weren't read", null]);
  }
  const commits = Array.isArray(checks.commits) ? checks.commits : [];
  if (commits.length) {
    const hit = commits.filter((c) => c.matches);
    parts.push([
      hit.length + " of " + commits.length + (commits.length === 1 ? " commit matches" : " commits match"),
      hit.length === commits.length,
    ]);
  }
  return (
    <div className="by">
      {parts.map(([words, ok], index) => (
        <span key={index} className={ok === false ? "no" : undefined}>
          {words + (ok === true ? " " : "")}
          {ok === true ? <span className="ok">✓</span> : null}
        </span>
      ))}
    </div>
  );
}

function ReportBox({
  report,
  others,
}: {
  readonly report: EngagementReport;
  readonly others: readonly ReportSummary[];
}) {
  const trakker = useTrakkerName();
  const kind = report.by === "worker" ? "" : report.by === "trakker" ? " trk" : " asm";
  const revisions = Array.isArray(report.revisions) ? report.revisions : [];
  return (
    <div className={"rpt" + kind}>
      <WrittenText text={report.text} />
      <div className="by">
        <span>
          {report.id +
            " · " +
            report.who +
            " · " +
            formatWhen(report.at) +
            (report.revised
              ? " · revised " + formatWhen(report.revised.at) + " (" + report.revised.who + ")"
              : "")}
        </span>
      </div>
      {report.checks ? <CheckLine checks={report.checks} /> : null}
      {revisions.length > 0 ? (
        <details className="rpt-history">
          <summary>{"Earlier versions (" + revisions.length + ")"}</summary>
          {revisions.map((rev, index) => (
            <div className="rpt-rev" key={rev.version ?? index}>
              <div className="by">
                {"v" + (rev.version ?? index + 1) + " · " + rev.who + " · " + formatWhen(rev.at)}
              </div>
              <WrittenText text={rev.text} />
            </div>
          ))}
        </details>
      ) : null}
      {others.length > 0 ? (
        <details className="rpt-others">
          <summary>{"Other reports: " + others.map((r) => r.id + " (" + (r.by === "trakker" ? trakker : r.by) + ")").join(", ")}</summary>
          {others.map((other) => (
            <div className="rpt-rev" key={other.id}>
              <div className="by">
                {other.id +
                  (other.who ? " · " + other.who : " (" + (other.by === "trakker" ? trakker : other.by) + ")") +
                  (other.at ? " · " + formatWhen(other.at) : "") +
                  (other.revised
                    ? " · revised " + formatWhen(other.revised.at) + " (" + other.revised.who + ")"
                    : "")}
              </div>
              {other.text ? <WrittenText text={other.text} /> : null}
              {Array.isArray(other.revisions) && other.revisions.length > 0
                ? other.revisions.map((rev, index) => (
                    <div className="rpt-rev" key={rev.version ?? index}>
                      <div className="by">
                        {other.id + " v" + (rev.version ?? index + 1) + " · " + rev.who + " · " + formatWhen(rev.at)}
                      </div>
                      <WrittenText text={rev.text} />
                    </div>
                  ))
                : null}
            </div>
          ))}
        </details>
      ) : null}
    </div>
  );
}

function PrChips({
  facts,
  links,
}: {
  readonly facts: readonly ReleaseFact[];
  readonly links: Readonly<Record<string, string | null>>;
}) {
  return (
    <div className="issue">
      {facts.map((f, index) => (
        <div key={f.item + ":" + index} className="chip prbox">
          <span className="k">PR</span>
          <div className="prline">
            <EngLink refLabel={f.item} url={links[f.item]} />
            {" · " + f.state}
          </div>
        </div>
      ))}
    </div>
  );
}

type OpenEngagement = (eid: string, task?: string | null) => void;

function engagementOf(taskId: string): string {
  return taskId.split(".")[0] ?? taskId;
}

function focusHeading(el: HTMLHeadingElement | null) {
  el?.focus();
}

function DependencyRows({
  rows,
  onOpen,
}: {
  readonly rows: readonly TaskDependency[];
  readonly onOpen: OpenEngagement;
}) {
  return (
    <>
      {rows.map((d) => (
        <div key={d.task} className="dep" data-met={d.met === undefined ? undefined : String(d.met)}>
          <button
            className="linkish"
            type="button"
            aria-label={"Open " + d.task + " " + d.title}
            onClick={() => onOpen(engagementOf(d.task), d.task)}
          >
            {d.task}
          </button>
          <span className="dttl">{d.title}</span>
          <StatePill state={d.state} />
          {d.met === undefined ? null : <span className="dmet">{d.met ? "met" : "waiting on it"}</span>}
        </div>
      ))}
    </>
  );
}

// As maestro_cli's AGENT_GONE: neither process works on its task any more.
const AGENT_GONE = new Set(["ended", "dead"]);

/** Who works on a task, for its checklist row: none on a finished one, nor one whose process has gone. */
function workingOn(task: EngagementTask): string | null {
  if (taskFinished(task)) return null;
  const who = (Array.isArray(task.agents) ? task.agents : [])
    .filter((a) => !AGENT_GONE.has(a.process))
    .map((a) => a.nickname || "an agent");
  return who.length ? who.join(", ") : null;
}

function TaskScreen({
  engagement,
  task,
  prLinks,
  kept,
  onBack,
  onOpen,
}: {
  readonly engagement: EngagementData;
  readonly task: EngagementTask;
  readonly prLinks: Readonly<Record<string, string | null>>;
  readonly kept: readonly EngagementKeptAttachment[];
  readonly onBack: () => void;
  readonly onOpen: OpenEngagement;
}) {
  const { attachmentsStore, uiStore } = useAppStores();
  const isPhone = useSyncExternalStore(uiStore.subscribe, () => uiStore.getSnapshot().isPhone);
  const backRef = useRef<HTMLButtonElement | null>(null);
  useLayoutEffect(() => {
    const pane = typeof document !== "undefined" ? document.getElementById("detail") : null;
    if (pane) pane.scrollTop = 0;
    // A phone has no in-pane Back: the header's Back stands in for it.
    const target = isPhone ? document.getElementById("detback") : backRef.current;
    target?.focus({ preventScroll: true });
  }, [task.id, isPhone]);

  const agents = (Array.isArray(task.agents) ? task.agents : []).map(
    (a) => (a.nickname || "an agent") + " · " + a.process,
  );
  const release = Array.isArray(task.release) ? task.release : [];
  const waits = Array.isArray(task.waits) ? task.waits : [];
  const decisions = Array.isArray(task.decisions) ? task.decisions : [];
  const dependsOn = Array.isArray(task.depends_on) ? task.depends_on : [];
  const neededBy = Array.isArray(task.needed_by) ? task.needed_by : [];
  const files = kept.filter((k) => k.task === task.id);
  const empty = !release.length && !dependsOn.length && !neededBy.length && !waits.length && !decisions.length &&
    !files.length;

  return (
    <div className="tscr">
      {isPhone ? null : (
        <button ref={backRef} type="button" className="td-bk" onClick={onBack}>
          {"← " + engagement.id + " " + engagement.title}
        </button>
      )}
      <h2 className="td-h">{task.title}</h2>
      <div className="td-meta">
        {task.id + " · " + taskState(task.state).words}
      </div>
      <div className="tm">{agents.length ? agents.join(", ") : "No agent"}</div>
      {release.length > 0 ? (
        <div className="sec">
          <h3>{"PRs · " + release.length}</h3>
          <PrChips facts={release} links={prLinks} />
        </div>
      ) : null}
      {dependsOn.length > 0 ? (
        <div className="sec">
          <h3>{"Depends on · " + dependsOn.length}</h3>
          <DependencyRows rows={dependsOn} onOpen={onOpen} />
        </div>
      ) : null}
      {neededBy.length > 0 ? (
        <div className="sec">
          <h3>{"Needed by · " + neededBy.length}</h3>
          <DependencyRows rows={neededBy} onOpen={onOpen} />
        </div>
      ) : null}
      {waits.length > 0 ? (
        <div className="sec">
          <h3>{"Waits · " + waits.length}</h3>
          {waits.map((w) => {
            const head =
              w.state === "resolved" && w.ended?.words
                ? w.ended.words
                : w.words || "Wait " + w.id + (w.what ? ": " + w.what : "");
            const pill = w.state === "resolved" && !w.accepted ? "awaiting acceptance" : w.state;
            const desc = w.description ?? w.message ?? null;
            return (
              <div key={w.id} className="ewait">
                <div className="ewait-h">
                  <span className="ewait-t">{head}</span>
                  <StatePill state={pill} />
                </div>
                <WaitDescription text={desc} />
              </div>
            );
          })}
        </div>
      ) : null}
      {decisions.length > 0 ? (
        <div className="sec">
          <h3>{"Your decisions · " + decisions.length}</h3>
          {decisions.map((d, index) => (
            <div key={d.id + ":" + index} className="q done">
              <div className="t">{d.id + " · " + d.label}</div>
              <div className="words">
                {d.words ? (
                  <>
                    <b>You: </b>
                    {"“" + d.words + "” "}
                  </>
                ) : null}
                {(d.how ? d.how + " · " : "") + "settled " + formatWhen(d.settled)}
              </div>
            </div>
          ))}
        </div>
      ) : null}
      {files.length > 0 ? (
        <div className="sec">
          <h3>{"Attachments · " + files.length}</h3>
          {files.map((k, index) => {
            const href = attachmentsStore.mediaUrl(k);
            const label = k.caption || k.title || k.id.slice(0, 12);
            return (
              <div key={k.id + ":" + index} className="keptrow">
                {href ? (
                  <a href={href} target="_blank" rel="noopener noreferrer">
                    {label}
                  </a>
                ) : (
                  <span>{label}</span>
                )}
                <span className="st">{" · " + k.kind + " · " + formatWhen({ at: k.at })}</span>
              </div>
            );
          })}
        </div>
      ) : null}
      {empty ? <div className="nothing">Nothing recorded on this task yet.</div> : null}
    </div>
  );
}

function NoteBox({
  note,
  isReply,
  onReply,
}: {
  readonly note: EngagementNote;
  readonly isReply: boolean;
  readonly onReply: (noteId: string) => void;
}) {
  return (
    <div className={"enote" + (note.by === "trakker" ? " trk" : "") + (isReply ? " re" : "")}>
      <div className="nt">{note.text}</div>
      <div className="nb">
        <span className="nid">{note.id + (note.re ? " · re " + note.re : "")}</span>
        <span>{note.who + " · " + formatWhen(note.at)}</span>
        {note.words ? <span className="ow">{"you: “" + note.words + "”"}</span> : null}
        <button type="button" onClick={() => onReply(note.id)}>
          Reply
        </button>
      </div>
    </div>
  );
}

function groupNoteThreads(notes: readonly EngagementNote[]): Array<{ note: EngagementNote; isReply: boolean }> {
  const root: Record<string, string> = {};
  const threads: Record<string, EngagementNote[]> = {};
  for (const n of notes) {
    const r = n.re ? (root[n.re] || n.re) : n.id;
    root[n.id] = r;
    (threads[r] ??= []).push(n);
  }
  const ordered: Array<{ note: EngagementNote; isReply: boolean }> = [];
  for (const n of notes) {
    if (root[n.id] !== n.id) continue;
    ordered.push({ note: n, isReply: false });
    for (const reply of (threads[n.id] || []).slice(1)) {
      ordered.push({ note: reply, isReply: true });
    }
  }
  return ordered;
}

export function EngagementView() {
  const { engagementStore, attachmentsStore, uiStore, overlayBridge } = useAppStores();
  const eng = useSyncExternalStore(engagementStore.subscribe, engagementStore.getSnapshot);
  const noteInputRef = useRef<HTMLTextAreaElement | null>(null);
  const backFocusedFor = useRef<number | null>(null);

  const e = eng.view as unknown as EngagementData | null;
  // #1102: an engagement opened from an agent's task row goes Back to the agent, even before it reads.
  const toAgent = eng.from !== null;
  // Focus follows the tapped row here at once, before the first read answers: the task's row takes it then. A reload
  // after a note write keeps the view and leaves focus where it is.
  const focusPaneBack = (el: HTMLButtonElement | null) => {
    if (el && toAgent && eng.view === null && backFocusedFor.current !== eng.opens && !uiStore.isPhone()) {
      backFocusedFor.current = eng.opens;
      el.focus();
    }
  };
  const paneBack = (
    <div className="enghd">
      <button
        ref={focusPaneBack}
        className="linkish"
        type="button"
        onClick={() => (toAgent ? engagementStore.backToAgent() : engagementStore.close())}
      >
        {toAgent ? "← " + eng.from : "‹ Back"}
      </button>
    </div>
  );

  if (!e) {
    return (
      <div>
        {paneBack}
        <div className="empty">{eng.wait || "Reading…"}</div>
      </div>
    );
  }

  const openEngagement: OpenEngagement = (eid, task = null) => {
    if (task && eid === e.id) {
      engagementStore.focusTask(task);
      return;
    }
    void engagementStore.open(eid, task ?? eid);
    if (!task && uiStore.isPhone()) overlayBridge?.resetDetailScroll();
  };
  const engDeps = (
    [
      ["depends on", Array.isArray(e.depends_on) ? e.depends_on : []],
      ["needed by", Array.isArray(e.needed_by) ? e.needed_by : []],
    ] as const
  ).filter(([, ids]) => ids.length > 0);
  const tasks = Array.isArray(e.tasks) ? e.tasks : [];
  const prs = Array.isArray(e.prs) ? e.prs : [];
  const subParts = [
    "opened " + formatWhen(e.created),
    e.ended ? e.state + " " + formatWhen(e.state_changed) : null,
    prs.length + (prs.length === 1 ? " PR" : " PRs"),
  ].filter(Boolean);
  const issueLinks = e.issue_links || {};
  const prLinks = e.pr_links || {};
  const issues = Array.isArray(e.issues) ? e.issues : [];
  const mentions = Array.isArray(e.mentions) ? e.mentions : [];
  const onTasks = new Set(
    tasks.flatMap((t) => (Array.isArray(t.release) ? t.release : []).map((f: ReleaseFact) => f.item)),
  );
  const loosePrs = (Array.isArray(e.release) ? e.release : []).filter((f) => !onTasks.has(f.item));
  const notes = Array.isArray(e.notes) ? e.notes : [];
  const threadedNotes = groupNoteThreads(notes);
  const kept = sortAttachmentsNewestFirst(Array.isArray(e.kept) ? e.kept : []);
  const overCount = e.kept_over?.count ?? 0;
  const shownTask = eng.task === null ? null : (tasks.find((t) => t.id === eng.task) ?? null);

  const missingRow = eng.fromTask !== null && !tasks.some((t) => t.id === eng.fromTask) ? eng.fromTask : null;

  if (shownTask) {
    return (
      <TaskScreen
        engagement={e}
        task={shownTask}
        prLinks={prLinks}
        kept={kept}
        onBack={() => engagementStore.closeTask()}
        onOpen={openEngagement}
      />
    );
  }

  return (
    <div>
      {paneBack}
      <h2 tabIndex={-1} ref={eng.focus === e.id ? focusHeading : undefined}>
        <span>{e.id + " " + e.title}</span>
        <StatePill state={e.state} />
      </h2>
      <div className="sub">{subParts.join(" · ")}</div>
      {engDeps.length > 0 ? (
        <div className="engdeps">
          {engDeps.map(([words, ids], gi) => (
            <span key={words}>
              {(gi > 0 ? " · " : "") + words + " "}
              {ids.map((eid, ii) => (
                <span key={eid}>
                  {ii > 0 ? ", " : null}
                  <button className="linkish" type="button" aria-label={"Open " + eid} onClick={() => openEngagement(eid)}>
                    {eid}
                  </button>
                </span>
              ))}
            </span>
          ))}
        </div>
      ) : null}
      {eng.said ? <div className="engsaid" role="status">{eng.said}</div> : null}
      {missingRow !== null ? (
        <div className="engsaid" role="status">{missingRow + " isn't in Maestro's read of " + e.id + " yet."}</div>
      ) : null}

      <div className="sec">
        <h3>The ask</h3>
        <div className="ask">{e.ask}</div>
      </div>

      {issues.length > 0 || mentions.length > 0 ? (
        <div className="sec iss">
          <h3>{"Issues · " + (issues.length + mentions.length)}</h3>
          {issues.map((ref, index) => (
            <EngLink key={"iss:" + ref + ":" + index} refLabel={ref} url={issueLinks[ref]} />
          ))}
          {mentions.map((m, index) => (
            <EngLink key={"ml:" + m.ref + ":" + index} refLabel={m.ref} url={issueLinks[m.ref]} />
          ))}
          {mentions.map((m, index) => (
            <div key={"m:" + m.ref + ":" + index} className="mention">
              {m.ref + ": " + m.why + "."}
            </div>
          ))}
        </div>
      ) : null}

      {e.report ? (
        <div className="sec">
          <h3>The engagement&apos;s report</h3>
          <ReportBox
            report={e.report}
            others={(Array.isArray(e.reports) ? e.reports : []).filter((r) => r.id !== e.report!.id)}
          />
        </div>
      ) : null}

      <div className="sec">
        <h3>{"Tasks · " + tasks.length}</h3>
        <TaskList
          tasks={tasks}
          foldKey={"engdone:" + e.id}
          aside={workingOn}
          focusId={eng.focus}
          focusSeq={eng.focusSeq}
          onOpen={(taskId) => engagementStore.openTask(taskId)}
        />
        {!tasks.length ? <div className="nothing">No tasks.</div> : null}
      </div>

      {loosePrs.length > 0 ? (
        <div className="sec">
          <h3>{"PRs on no task · " + loosePrs.length}</h3>
          <PrChips facts={loosePrs} links={prLinks} />
        </div>
      ) : null}

      <div className="sec">
        <h3>{"Your notes · " + notes.length}</h3>
        {threadedNotes.map(({ note, isReply }) => (
          <NoteBox
            key={note.id}
            note={note}
            isReply={isReply}
            onReply={(noteId) => {
              engagementStore.setReplyTo(noteId);
              if (noteInputRef.current && typeof noteInputRef.current.focus === "function") {
                noteInputRef.current.focus();
              }
            }}
          />
        ))}
        <div className="addnote">
          <label htmlFor="engnote" className="sr-only">
            {eng.re ? "Reply to " + eng.re : "Add a note to " + e.id}
          </label>
          <textarea
            ref={noteInputRef}
            id="engnote"
            maxLength={8192}
            placeholder={eng.re ? "Reply to " + eng.re + "…" : "Add a note to " + e.id + "…"}
            value={eng.note}
            onChange={(ev) => engagementStore.setNote(ev.target.value)}
          />
          <button
            type="button"
            disabled={eng.busy || eng.unknownOutcome}
            onClick={() => {
              void engagementStore.addNote(e.id);
            }}
          >
            {eng.busy ? "Adding…" : "Add"}
          </button>
        </div>
        {eng.unknownOutcome ? (
          <div className="nhint">
            {"Refresh notes to check whether your note landed before adding again. "}
            <button className="linkish" type="button" onClick={() => void engagementStore.refresh(e.id)}>
              Refresh notes
            </button>
          </div>
        ) : null}
        {eng.re ? (
          <div className="nhint">
            {"A reply to " + eng.re + "."}
            <button className="linkish" type="button" onClick={() => engagementStore.setReplyTo(null)}>
              Not a reply
            </button>
          </div>
        ) : null}
      </div>

      <div className="sec">
        <h3>{"Kept with the engagement · " + kept.length}</h3>
        {kept.map((k, index) => {
          const href = attachmentsStore.mediaUrl(k);
          const label = k.caption || k.title || k.id.slice(0, 12);
          return (
            <div key={k.id + ":" + index} className="keptrow">
              {href ? (
                <a href={href} target="_blank" rel="noopener noreferrer">
                  {label}
                </a>
              ) : (
                <span>{label}</span>
              )}
              <span className="st">
                {" · " +
                  k.kind +
                  " · " +
                  (k.nickname || "") +
                  " · " +
                  formatWhen({ at: k.at }) +
                  (k.report ? " · with " + k.report : "")}
              </span>
            </div>
          );
        })}
        {!kept.length ? <div className="nothing">Nothing kept.</div> : null}
        {overCount > 0 ? (
          <div className="nothing">{overCount + " more past its 100 MB, not kept."}</div>
        ) : null}
      </div>
    </div>
  );
}
