import { useEffect, useRef, useState, useSyncExternalStore, type KeyboardEvent } from "react";
import { PROJECT_NAME_RE } from "../lib/urls.ts";
import { useAppStores } from "./AppContext.tsx";
import { RequestDeploy } from "./RequestDeploy.tsx";
import { useTrakkerName } from "./TrakkerName.tsx";

function projectNames(projects: unknown): readonly string[] {
  if (!Array.isArray(projects)) return [];
  return projects.filter((name): name is string => typeof name === "string" && PROJECT_NAME_RE.test(name));
}

export function BrandMenu({ needsYou, unseen = 0 }: { readonly needsYou: number; readonly unseen?: number }) {
  const trakker = useTrakkerName();
  const { auth, streamStore, uiStore, settingsStore, toolStore, trakkerRestartStore } = useAppStores();
  const { base } = useSyncExternalStore(auth.subscribe, auth.getSnapshot);
  const { state } = useSyncExternalStore(streamStore.subscribe, streamStore.getSnapshot);
  const { view, isPhone } = useSyncExternalStore(uiStore.subscribe, uiStore.getSnapshot);
  const restartLocal = useSyncExternalStore(trakkerRestartStore.subscribe, trakkerRestartStore.getSnapshot);
  const restartRunning = restartLocal.sending || state?.trakker_restart?.state === "running";
  // #1476: the server says none runs and it has finished looking.
  const canStart = state?.maestro?.can_start === true;

  // Both read afresh from each state: a project added or removed (#1563) or an edit to project.json (#1555) shows
  // without a restart or a reload.
  const names = projectNames(state?.projects);
  const projects = base && names.length >= 2 ? names : [];
  const tools = state?.tools?.names ?? [];
  const toolProblems = state?.tools?.problems ?? [];

  const [open, setOpen] = useState(false);
  const brandRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const edgeFocusRef = useRef<"first" | "last" | null>(null);

  function items() {
    return Array.from(panelRef.current?.querySelectorAll<HTMLElement>(
      'a[href], button:not(:disabled), [role="button"][tabindex="0"]',
    ) ?? []).filter((item) => !item.closest("[hidden]"));
  }

  useEffect(() => {
    if (!open) return;
    const edge = edgeFocusRef.current;
    edgeFocusRef.current = null;
    if (edge) {
      const choices = items();
      (edge === "first" ? choices[0] : choices[choices.length - 1])?.focus();
    }
    const dismissOutside = (ev: Event) => {
      if (!brandRef.current?.contains(ev.target as Node | null)) setOpen(false);
    };
    // A click on a menu heading can leave focus on the body, outside the brand's key handler.
    const dismissOnEscape = (ev: globalThis.KeyboardEvent) => {
      if (ev.key !== "Escape" || ev.isComposing || ev.keyCode === 229) return;
      ev.preventDefault();
      ev.stopImmediatePropagation();
      setOpen(false);
      buttonRef.current?.focus();
    };
    document.addEventListener("click", dismissOutside);
    document.addEventListener("focusin", dismissOutside);
    document.addEventListener("keydown", dismissOnEscape, true);
    return () => {
      document.removeEventListener("click", dismissOutside);
      document.removeEventListener("focusin", dismissOutside);
      document.removeEventListener("keydown", dismissOnEscape, true);
    };
  }, [open]);

  function closeToButton() {
    setOpen(false);
    buttonRef.current?.focus();
  }

  function handleKeys(ev: KeyboardEvent<HTMLDivElement>) {
    if (ev.nativeEvent.isComposing || ev.keyCode === 229) return;
    const up = ev.key === "ArrowUp";
    const down = ev.key === "ArrowDown";
    if (!open) {
      if (ev.target === buttonRef.current && (up || down)) {
        ev.preventDefault();
        edgeFocusRef.current = up ? "last" : "first";
        setOpen(true);
      }
      return;
    }
    if (!up && !down && ev.key !== "Home" && ev.key !== "End") return;
    const choices = items();
    const current = choices.indexOf(ev.target as HTMLElement);
    const last = choices.length - 1;
    const index = ev.key === "Home" ? 0 : ev.key === "End" ? last
      : up ? (current <= 0 ? last : current - 1) : (current === last ? 0 : current + 1);
    ev.preventDefault();
    choices[index]?.focus();
  }

  const phoneNeedsYou = isPhone ? needsYou : 0;
  const showBadge = phoneNeedsYou > 0;
  const showUnseen = !showBadge && unseen > 0;
  const notes: string[] = [];
  if (unseen > 0) notes.push(unseen + " new");
  if (phoneNeedsYou > 0) notes.push(phoneNeedsYou + " need you");
  const buttonLabel = notes.length ? "Maestro menu, " + notes.join(", ") : "Maestro menu";

  return (
    <div className="brand" ref={brandRef} onKeyDown={handleKeys}>
      <button
        className="brand-button"
        ref={buttonRef}
        type="button"
        aria-label={buttonLabel}
        aria-expanded={open}
        aria-controls="maestro-menu"
        onClick={(ev) => {
          if (!open && ev.detail === 0) edgeFocusRef.current = "first";
          ev.currentTarget.focus();
          setOpen(!open);
        }}
      >
        <img src={base + "/static/conductor.webp"} width="38" height="30" alt="" />
        {showBadge ? (
          <span className="badge" aria-hidden="true">
            {String(phoneNeedsYou)}
          </span>
        ) : showUnseen ? (
          <span className="unseen" aria-hidden="true" />
        ) : null}
      </button>
      <h1>Maestro</h1>
      <div
        id="maestro-menu"
        className={"brand-panel" + (open ? " open" : "")}
        ref={panelRef}
        role={open ? "region" : undefined}
        aria-label={open ? "Maestro menu" : undefined}
      >
        {open ? (
          <>
            {projects.length ? (
              <div role="group" aria-label="Project" className="brand-group">
                <div className="brand-label" aria-hidden="true">Project</div>
                {projects.map((name, index) => {
                  const active = base === "/" + name;
                  return (
                    <a
                      key={name + "-" + index}
                      className="brand-item"
                      href={"/" + name + "/"}
                      aria-current={active ? "page" : undefined}
                      onClick={(ev) => {
                        if (active) ev.preventDefault();
                        closeToButton();
                      }}
                    >
                      {name}
                      {active && needsYou > 0 ? <span className="brand-count">{needsYou} need you</span> : null}
                    </a>
                  );
                })}
              </div>
            ) : null}
            <div role="group" aria-label="View" className="brand-group">
              <div className="brand-label" aria-hidden="true">View</div>
              {(["console", "stats"] as const).map((next) => (
                <button
                  key={next}
                  className="brand-item"
                  type="button"
                  aria-current={view === next ? "page" : undefined}
                  onClick={() => {
                    uiStore.setView(next);
                    closeToButton();
                  }}
                >
                  {next === "console" ? "Console" : "Stats"}
                </button>
              ))}
            </div>
            {tools.length || toolProblems.length ? (
              <div role="group" aria-label="Tools" className="brand-group">
                <div className="brand-label" aria-hidden="true">Tools</div>
                {tools.map((name) => (
                  <button
                    key={name}
                    className="brand-item"
                    type="button"
                    aria-haspopup="dialog"
                    onClick={() => {
                      closeToButton();
                      void toolStore.run(name);
                    }}
                  >
                    {name}
                  </button>
                ))}
                {toolProblems.map((problem) => (
                  <div key={problem} className="brand-problem">{problem}</div>
                ))}
              </div>
            ) : null}
            <div role="group" aria-label={trakker} className="brand-group">
              <div className="brand-label" aria-hidden="true">{trakker}</div>
              {canStart ? (
                <button
                  className="brand-item"
                  type="button"
                  disabled={restartRunning}
                  onClick={() => {
                    closeToButton();
                    void trakkerRestartStore.launch();
                  }}
                >
                  Start {trakker}
                </button>
              ) : (
                <>
                  <button
                    className="brand-item"
                    type="button"
                    disabled={restartRunning}
                    onClick={() => {
                      closeToButton();
                      void trakkerRestartStore.start("checkpoint");
                    }}
                  >
                    Checkpoint restart
                  </button>
                  <button
                    className="brand-item"
                    type="button"
                    disabled={restartRunning}
                    onClick={() => {
                      closeToButton();
                      void trakkerRestartStore.start("restart");
                    }}
                  >
                    Restart
                  </button>
                </>
              )}
            </div>
            <div role="group" aria-label="Settings" className="brand-group">
              <button
                className="brand-item"
                type="button"
                aria-haspopup="dialog"
                onClick={() => {
                  setOpen(false);
                  void settingsStore.open();
                }}
              >
                Settings…
              </button>
            </div>
          </>
        ) : null}
        <RequestDeploy showTrigger={open} onOpen={closeToButton} />
      </div>
    </div>
  );
}
