import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { TRAIN } from "../lib/controllerParse.ts";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import { useAppStores } from "./AppContext.tsx";

const REQ_NOTE_PREFIX = "Request deploy: ";

export function RequestDeploy({
  showTrigger = true,
  onOpen,
}: {
  readonly showTrigger?: boolean;
  readonly onOpen?: () => void;
}) {
  const { streamStore, controllerStore } = useAppStores();
  const stream = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const ctl = useSyncExternalStore(controllerStore.subscribe, controllerStore.getSnapshot);
  const wrapRef = useRef<HTMLSpanElement | null>(null);
  const popRef = useRef<HTMLDivElement | null>(null);
  const [revealWhyFor, setRevealWhyFor] = useState<string | null>(null);

  const offered =
    ctl.controller.ok && stream.state && stream.state.mode === "tailnet" ? ctl.controller.request : null;
  // With no repo the train deploys, there's nothing to request (#1543, #1591).
  const request = offered?.repos.length ? offered : null;
  const open = ctl.request.open;

  useDialogFocus({ open, containerRef: popRef });
  const btnDisabled = !request || !request.can;
  const disabledScope =
    request && !request.can
      ? `${ctl.mount ?? ""}:${ctl.controller.train?.wave ?? ""}:${ctl.controller.train?.state ?? ""}:${request.reason ?? ""}`
      : null;
  const revealed = disabledScope !== null && revealWhyFor === disabledScope;

  useEffect(() => {
    if (!open && !revealed) return;
    const onDocumentClick = (ev: MouseEvent) => {
      const target = ev.target as Node | null;
      if (!wrapRef.current?.contains(target) && !popRef.current?.contains(target)) {
        if (open) controllerStore.closeRequest();
        if (revealed) setRevealWhyFor(null);
      }
    };
    document.addEventListener("click", onDocumentClick);
    return () => document.removeEventListener("click", onDocumentClick);
  }, [open, revealed, controllerStore]);

  // A running wave leaves #reqwhy blank until tapped since the strip below shows it; a failed wave keeps its reason.
  const running = ctl.controller.train !== null && ctl.controller.train.state !== "failed";
  const baseWhy = !request || request.can || running ? "" : (request.reason ?? "");
  const shownWhy = revealed ? request?.reason || "Request deploy isn't available right now." : baseWhy;

  const repos = request ? request.repos : [];
  const stranded = ctl.controller.ok ? ctl.controller.stranded : null;
  const strandedByRepo = new Map<string, string[]>();
  if (stranded) {
    const deployableRepos = new Set<string>();
    for (const r of stranded.repos) {
      deployableRepos.add(r.repo);
      strandedByRepo.set(r.repo, r.items);
    }
    for (const item of stranded.items) {
      const hashIdx = item.indexOf("#");
      if (hashIdx <= 0) continue;
      const repo = item.slice(0, hashIdx);
      if (deployableRepos.has(repo)) continue;
      const list = strandedByRepo.get(repo) ?? [];
      list.push(item);
      strandedByRepo.set(repo, list);
    }
  }
  const picked = ctl.request.picked;
  const pickedSet = new Set(picked);
  const sending = ctl.trainSending === "request";
  const goLabel = sending
    ? "Sending…"
    : "Request deploy" + (picked.length ? ": " + picked.join(", ") : "");
  const goDisabled =
    ctl.writing || !request || !request.can || !picked.length; // #1290: the reason is optional

  let draftHint = "";
  if (!sending) {
    if (!request || !request.can) {
      draftHint = request?.reason || "Request deploy isn't offered right now.";
    } else if (ctl.writing) {
      draftHint = "Wait for the other release action to finish.";
    } else if (!picked.length) {
      draftHint = "Pick at least one repo.";
    }
  }

  const requestError =
    !sending && ctl.trainNote?.bad && ctl.trainNote.text.startsWith(REQ_NOTE_PREFIX)
      ? ctl.trainNote.text.slice(REQ_NOTE_PREFIX.length)
      : "";
  const goDescribedBy =
    [draftHint ? "reqhint" : "", requestError ? "reqerr" : ""].filter(Boolean).join(" ") || undefined;

  return (
    <>
      <span id="reqw" className="reqw" hidden={!request || !showTrigger} ref={wrapRef}>
        <span id="reqwhy" className="reqwhy" aria-live="polite">
          {shownWhy}
        </span>
        <span
          className={"reqbtntap" + (btnDisabled ? " off" : "")}
          role={btnDisabled ? "button" : undefined}
          tabIndex={btnDisabled ? 0 : undefined}
          aria-label={btnDisabled ? "Request deploy unavailable" : undefined}
          aria-describedby={btnDisabled && shownWhy ? "reqwhy" : undefined}
          title={btnDisabled ? shownWhy : undefined}
          onClick={() => {
            if (btnDisabled && disabledScope !== null) setRevealWhyFor(disabledScope);
          }}
          onKeyDown={(ev) => {
            if (btnDisabled && disabledScope !== null && (ev.key === "Enter" || ev.key === " ")) {
              ev.preventDefault();
              setRevealWhyFor(disabledScope);
            }
          }}
        >
          <button
            id="reqbtn"
            className="brand-item reqbtn"
            type="button"
            aria-haspopup="dialog"
            aria-expanded={open ? "true" : "false"}
            disabled={btnDisabled}
            title={shownWhy}
            onClick={() => {
              setRevealWhyFor(null);
              onOpen?.();
              controllerStore.reqTap();
            }}
          >
            Request deploy…
          </button>
        </span>
      </span>
      <div
        ref={popRef}
        id="reqpop"
        className="reqpop"
        hidden={!request || !open}
        role="dialog"
        aria-labelledby="reqtitle"
        tabIndex={-1}
      >
        <h2 id="reqtitle">Request deploy</h2>
        <div className="sub2">Deploys each repo&apos;s main as it stands. No PR is merged.</div>
        <div id="reqrepos">
          {repos.map((repo) => {
            const strandedItems = strandedByRepo.get(repo);
            return (
              <label key={repo} className="repo">
                <input
                  type="checkbox"
                  checked={pickedSet.has(repo)}
                  disabled={!request || !request.can}
                  onChange={(ev) => controllerStore.toggleRequestRepo(repo, ev.target.checked)}
                />
                <b>{repo}</b>
                {strandedItems && strandedItems.length > 0 ? (
                  <span className="repo-stranded">{"stranded: " + strandedItems.join(", ")}</span>
                ) : null}
              </label>
            );
          })}
        </div>
        <label htmlFor="reqreason" className="sr-only">
          Reason (optional)
        </label>
        <input
          id="reqreason"
          className="field"
          type="text"
          maxLength={TRAIN.reasonMax}
          autoComplete="off"
          placeholder="Reason (optional)"
          value={ctl.request.reason}
          onChange={(ev) => controllerStore.setRequestReason(ev.target.value)}
          onKeyDown={(ev) => {
            // Keep IME Enter inside composition sessions instead of submitting early.
            if (ev.key === "Enter" && !ev.nativeEvent.isComposing && ev.keyCode !== 229) {
              ev.preventDefault();
              controllerStore.sendRequest();
            }
          }}
        />
        <button
          id="reqgo"
          className="approve armed reqgo"
          type="button"
          disabled={goDisabled}
          aria-describedby={goDescribedBy}
          onClick={() => controllerStore.sendRequest()}
        >
          {goLabel}
        </button>
        {draftHint ? (
          <div id="reqhint" className="reqhint" aria-live="polite">
            {draftHint}
          </div>
        ) : null}
        {requestError ? (
          <div id="reqerr" className="apnote bad" role="alert">
            {requestError}
          </div>
        ) : null}
      </div>
    </>
  );
}
