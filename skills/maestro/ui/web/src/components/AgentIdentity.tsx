import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { prefersReducedMotion } from "../lib/motion.ts";
import type { AgentRow, SeatView } from "../types/api.ts";
import { useAppStores } from "./AppContext.tsx";

const PORTRAIT_RETRY_MS = 30_000;

/** One picture's loading: tried again 30 s after it fails, and started afresh when its URL changes or goes. */
function useImage(url: string | null) {
  const [status, setStatus] = useState<"loading" | "loaded" | "failed">("loading");
  const [retry, setRetry] = useState(0);
  useLayoutEffect(() => () => {
    setStatus("loading");
    setRetry(0);
  }, [url]);
  useEffect(() => {
    if (!url || status !== "failed") return;
    const timer = window.setTimeout(() => {
      setRetry(Date.now());
      setStatus("loading");
    }, PORTRAIT_RETRY_MS);
    return () => window.clearTimeout(timer);
  }, [url, status]);
  return {
    src: !url || status === "failed" ? null : retry ? url + (url.includes("?") ? "&" : "?") + "retry=" + retry : url,
    loaded: url !== null && status === "loaded",
    onLoad: () => setStatus("loaded"),
    onError: () => setStatus("failed"),
  };
}

/** The still, with the GIF in its place while there's one to play (#1635). The GIF is asked for only then, and the still
 * stays until it has loaded. */
function Portrait({ image, motion = null, fallback, onResolved }: {
  readonly image: string | null;
  readonly motion?: string | null;
  readonly fallback: string;
  readonly onResolved?: (src: string | null) => void;
}) {
  const still = useImage(image);
  const gif = useImage(still.loaded ? motion : null);
  const shown = gif.loaded ? gif.src : still.loaded ? still.src : null;
  useEffect(() => onResolved?.(shown), [onResolved, shown]);
  return (
    <>
      {[still, gif].map(({ src, onLoad, onError }, index) => src ? (
        <img key={index} src={src} width={32} height={32} alt="" hidden={src !== shown} onLoad={onLoad} onError={onError} />
      ) : null)}
      {!shown ? <span className="identity-fallback" aria-hidden="true">{fallback}</span> : null}
    </>
  );
}

function portraitUrl(base: string, url: string | undefined) {
  return url && /^\/api\/name-image\/[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.(?:png|gif)(?:\?(?:rev=[0-9a-f]{16}(?:&exp=[0-9]+&sig=[0-9a-f]{64})?|exp=[0-9]+&sig=[0-9a-f]{64}))?$/.test(url) ? base + url : null;
}

export function AgentPortrait({ agent }: {
  readonly agent: { nickname: string; emoji?: string | null; image_url?: string | null };
}) {
  const { auth } = useAppStores();
  const image = portraitUrl(auth.getBase(), agent.image_url ?? undefined);
  return <span className="identity"><Portrait key={image} image={image}
    fallback={agent.emoji || (Array.from(agent.nickname)[0] ?? "?")} /></span>;
}

export function AgentIdentity({ agent, seat, playing = false }: {
  readonly agent: Pick<AgentRow, "nickname" | "emoji" | "image_url" | "motion_url" | "pronouns" | "model" | "effort" | "idle_policy">
    & Partial<Pick<AgentRow, "agent" | "description" | "state">>;
  readonly seat?: SeatView | undefined;
  /** The agent needs the owner, so its portrait moves. */
  readonly playing?: boolean;
}) {
  const { auth } = useAppStores();
  const id = useId();
  const anchor = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLSpanElement>(null);
  const pinned = useRef(false);
  const [open, setOpen] = useState(false);
  const nativePopover = typeof HTMLElement.prototype.showPopover === "function";
  const image = portraitUrl(auth.getBase(), agent.image_url);
  const motion = playing ? portraitUrl(auth.getBase(), agent.motion_url) : null;
  const sourceKey = image ?? "";
  const [resolved, setResolved] = useState<{ key: string; src: string } | null>(null);
  const cardPortrait = resolved?.key === sourceKey ? resolved.src : null;
  const details = [
    ["Pronouns", agent.pronouns],
    ...(seat ? [
      ["Model and effort", seat.pair],
      ["Idle policy", seat.idle],
      ["Assignment", seat.assignment],
      ["Vacancy", seat.vacancy],
      ["Standing brief", seat.brief],
    ] : [
      ["Model", agent.model],
      ["Effort", agent.effort],
      ["Idle policy", agent.idle_policy],
      ["Agent", agent.agent && { claude: "Claude Code", codex: "Codex", gemini: "Gemini" }[agent.agent]],
      ["Status", agent.state === "unknown" ? null : agent.state],
      ["Topic", agent.description],
    ]),
  ];
  const detailsKey = JSON.stringify(details);

  const resolvePortrait = useCallback((src: string | null) => {
    setResolved((prior) => src ? { key: sourceKey, src } : prior?.key === sourceKey ? null : prior);
  }, [sourceKey]);

  function place() {
    if (!anchor.current || !panel.current) return;
    const box = anchor.current.getBoundingClientRect();
    const card = panel.current;
    const { style } = card;
    const below = window.innerHeight - box.bottom - 8;
    const above = box.top - 8;
    style.removeProperty("--identity-card-room");
    const placeBelow = card.offsetHeight <= below || below >= above;
    const room = placeBelow ? below : above;
    if (card.offsetHeight > room) style.setProperty("--identity-card-room", Math.max(2, room) + "px");
    const left = Math.min(box.left, window.innerWidth - card.offsetWidth - 8);
    const top = placeBelow ? box.bottom : box.top - card.offsetHeight;
    style.left = Math.max(8, left) + "px";
    style.top = Math.max(8, top) + "px";
  }

  function show() {
    if (!nativePopover) {
      setOpen(true);
      return;
    }
    const card = panel.current;
    if (!card || card.matches(":popover-open")) return;
    card.showPopover();
    place();
  }

  const hide = useCallback(() => {
    pinned.current = false;
    setOpen(false);
    if (nativePopover) panel.current?.hidePopover();
  }, [nativePopover]);

  useLayoutEffect(() => {
    if (open) place();
  }, [open, cardPortrait, agent.nickname, detailsKey]);

  useEffect(() => {
    if (!open) return;
    const dismiss = (ev: KeyboardEvent) => {
      if (ev.key !== "Escape") return;
      ev.preventDefault();
      ev.stopPropagation();
      if (panel.current?.contains(document.activeElement)) anchor.current?.focus();
      hide();
    };
    const outside = (ev: PointerEvent) => {
      if (ev.target instanceof Node && !anchor.current?.contains(ev.target) && !panel.current?.contains(ev.target)) {
        hide();
      }
    };
    const scrolled = (ev: Event) => {
      if (!(ev.target instanceof Node) || !panel.current?.contains(ev.target)) place();
    };
    window.addEventListener("keydown", dismiss, true);
    if (!nativePopover) window.addEventListener("pointerdown", outside, true);
    window.addEventListener("scroll", scrolled, true);
    window.addEventListener("resize", place);
    return () => {
      window.removeEventListener("keydown", dismiss, true);
      window.removeEventListener("pointerdown", outside, true);
      window.removeEventListener("scroll", scrolled, true);
      window.removeEventListener("resize", place);
    };
  }, [hide, nativePopover, open]);

  const portrait = <Portrait key={sourceKey} image={image}
    motion={motion && !prefersReducedMotion() ? motion : null}
    fallback={agent.emoji || agent.nickname.slice(0, 1)} onResolved={resolvePortrait} />;

  const card = (
    <span id={id} ref={panel} popover={nativePopover ? "auto" : undefined}
      className={"identity-card" + (nativePopover ? "" : " identity-card-fallback") + (cardPortrait ? " with-portrait" : "")}
      role="region"
      aria-label={agent.nickname} onToggle={nativePopover ? (ev) => {
        const shown = ev.currentTarget.matches(":popover-open");
        if (!shown) pinned.current = false;
        setOpen(shown);
      } : undefined}>
      <span className="identity-card-content">
        {cardPortrait ? (
          <span className="identity-card-portrait" aria-hidden="true">
            {open ? <img src={cardPortrait} alt="" onError={() => resolvePortrait(null)} /> : null}
          </span>
        ) : null}
        <span className="identity-details" tabIndex={cardPortrait && open ? 0 : undefined}>
          <strong>{agent.nickname}</strong>
          {details.map(([label, value]) => value ? (
            <span key={label} className="identity-fact"><span>{label}</span><span>{value}</span></span>
          ) : null)}
        </span>
      </span>
    </span>
  );

  return (
    <span
      className="identity"
      onPointerEnter={(ev) => { if (ev.pointerType === "mouse") show(); }}
      onPointerLeave={(ev) => { if (ev.pointerType === "mouse" && !pinned.current) hide(); }}
    >
      <button ref={anchor} type="button" className="identity-trigger" aria-label={"About " + agent.nickname}
        aria-expanded={open} aria-controls={id} onClick={() => {
          if (pinned.current) hide();
          else {
            pinned.current = true;
            show();
          }
        }}>
        {portrait}
      </button>
      {nativePopover ? card : open ? createPortal(card, document.body) : null}
    </span>
  );
}
