import { useEffect, useRef, useSyncExternalStore, type RefObject } from "react";

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not(:disabled)",
  "input:not(:disabled):not([type=hidden])",
  "select:not(:disabled)",
  "textarea:not(:disabled)",
  "audio[controls]",
  "video[controls]",
  "[tabindex]:not([tabindex='-1'])",
  "details > summary:first-of-type",
].join(",");

function isNativeMediaControl(el: HTMLElement | null): boolean {
  return Boolean(el && (el.tagName === "VIDEO" || el.tagName === "AUDIO") && el.hasAttribute("controls"));
}

const openDialogStack: HTMLElement[] = [];
const dialogListeners = new Set<() => void>();

function registerOpenDialog(container: HTMLElement): void {
  const idx = openDialogStack.indexOf(container);
  if (idx !== -1) openDialogStack.splice(idx, 1);
  openDialogStack.push(container);
  for (const listener of [...dialogListeners]) listener();
}

function unregisterOpenDialog(container: HTMLElement): void {
  const idx = openDialogStack.indexOf(container);
  if (idx !== -1) openDialogStack.splice(idx, 1);
  for (const listener of [...dialogListeners]) listener();
}

function subscribeDialogs(listener: () => void): () => void {
  dialogListeners.add(listener);
  return () => dialogListeners.delete(listener);
}

/** Whether a modal dialog covers the page: a photo, a preview, Settings (#1665). */
export function useModalOpen(): boolean {
  return useSyncExternalStore(subscribeDialogs, () =>
    openDialogStack.some((dialog) => dialog.getAttribute("aria-modal") === "true"));
}

function isTopDialog(container: HTMLElement): boolean {
  return openDialogStack.length > 0 && openDialogStack[openDialogStack.length - 1] === container;
}

function isHiddenByCss(el: HTMLElement): boolean {
  if (typeof window === "undefined" || typeof window.getComputedStyle !== "function") return false;
  let cur: HTMLElement | null = el;
  while (cur) {
    const style = window.getComputedStyle(cur);
    if (style.display === "none" || style.visibility === "hidden" || style.visibility === "collapse") {
      return true;
    }
    cur = cur.parentElement;
  }
  return false;
}

// A closed <details> renders only its summary, so nothing else inside it can take focus.
function isInClosedDetails(el: HTMLElement): boolean {
  for (let d = el.closest("details"); d; d = d.parentElement?.closest("details") ?? null) {
    const summary = d.querySelector(":scope > summary");
    if (!d.open && !(summary && summary.contains(el))) return true;
  }
  return false;
}

function isVisibleFocusable(el: HTMLElement): boolean {
  if (el.hidden) return false;
  if (el.closest("[hidden]")) return false;
  if (isInClosedDetails(el)) return false;
  if (isHiddenByCss(el)) return false;
  return true;
}

function getFocusables(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR))
    .filter(isVisibleFocusable)
    .sort((a, b) => {
      if (a === b) return 0;
      return a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1;
    });
}

function getFocusablesFor(containers: readonly HTMLElement[]): HTMLElement[] {
  const result: HTMLElement[] = [];
  const seen = new Set<HTMLElement>();
  for (const container of containers) {
    for (const el of getFocusables(container)) {
      if (!seen.has(el)) {
        seen.add(el);
        result.push(el);
      }
    }
  }
  return result;
}

function activeContainersFor(
  primary: HTMLElement | null,
  extraContainers?: (() => readonly (HTMLElement | null)[]) | undefined,
): HTMLElement[] {
  const list: HTMLElement[] = [];
  if (primary) list.push(primary);
  if (extraContainers) {
    for (const el of extraContainers()) {
      if (el && !list.includes(el)) list.push(el);
    }
  }
  return list;
}

function containsNode(containers: readonly HTMLElement[], node: Node | null): boolean {
  return Boolean(node && containers.some((c) => c.contains(node)));
}

function focusElement(el: HTMLElement | null | undefined): void {
  if (!el || typeof el.focus !== "function") return;
  try {
    el.focus({ preventScroll: true });
  } catch {
    el.focus();
  }
}

export function useDialogFocus({
  open,
  containerRef,
  initialFocusRef,
  extraContainers,
  restoreFocus = true,
  canRestoreTo,
  restoreFallback,
}: {
  readonly open: boolean;
  readonly containerRef: RefObject<HTMLElement | null>;
  readonly initialFocusRef?: RefObject<HTMLElement | null> | undefined;
  readonly extraContainers?: (() => readonly (HTMLElement | null)[]) | undefined;
  readonly restoreFocus?: boolean | undefined;
  readonly canRestoreTo?: ((el: HTMLElement) => boolean) | undefined;
  readonly restoreFallback?: (() => HTMLElement | null) | undefined;
}): void {
  const wasOpenRef = useRef(false);
  const previousFocusRef = useRef<HTMLElement | null>(null);

  // Register on openDialogStack and attach listeners before moving initial focus so an underlying modal's focusin handler suspends first.
  useEffect(() => {
    if (!open) return;
    const mountedContainer = containerRef.current;
    if (mountedContainer) registerOpenDialog(mountedContainer);
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key !== "Tab") return;
      const container = containerRef.current;
      if (!container || !isTopDialog(container)) return;
      const containers = activeContainersFor(container, extraContainers);
      const focusables = getFocusablesFor(containers);
      if (!focusables.length) {
        ev.preventDefault();
        focusElement(container);
        return;
      }
      const first = focusables[0]!;
      const last = focusables[focusables.length - 1]!;
      const active = document.activeElement as HTMLElement | null;
      // Native media controls own internal shadow-DOM tab stops; let Tab move through them instead of trapping on the host.
      if (isNativeMediaControl(active) && container.getAttribute("aria-modal") === "true") {
        return;
      }
      if (!active || !containsNode(containers, active)) {
        ev.preventDefault();
        focusElement(ev.shiftKey ? last : first);
        return;
      }
      if (ev.shiftKey) {
        if (active === first) {
          ev.preventDefault();
          focusElement(last);
          return;
        }
        if (containers.length > 1) {
          const idx = focusables.indexOf(active);
          if (idx > 0) {
            const prevEl = focusables[idx - 1]!;
            const curHost = containers.find((c) => c.contains(active));
            const prevHost = containers.find((c) => c.contains(prevEl));
            if (curHost !== prevHost) {
              ev.preventDefault();
              focusElement(prevEl);
            }
          }
        }
      } else {
        if (active === last) {
          ev.preventDefault();
          focusElement(first);
          return;
        }
        if (containers.length > 1) {
          const idx = focusables.indexOf(active);
          if (idx >= 0 && idx < focusables.length - 1) {
            const nextEl = focusables[idx + 1]!;
            const curHost = containers.find((c) => c.contains(active));
            const nextHost = containers.find((c) => c.contains(nextEl));
            if (curHost !== nextHost) {
              ev.preventDefault();
              focusElement(nextEl);
            }
          }
        }
      }
    };
    const onFocusIn = (ev: FocusEvent) => {
      const container = containerRef.current;
      if (!container || !isTopDialog(container) || container.getAttribute("aria-modal") !== "true") return;
      const containers = activeContainersFor(container, extraContainers);
      const target = ev.target as Node | null;
      if (containsNode(containers, target)) return;
      const first = getFocusablesFor(containers)[0] ?? container;
      focusElement(first);
    };
    document.addEventListener("keydown", onKeyDown);
    document.addEventListener("focusin", onFocusIn);
    return () => {
      if (mountedContainer) unregisterOpenDialog(mountedContainer);
      document.removeEventListener("keydown", onKeyDown);
      document.removeEventListener("focusin", onFocusIn);
    };
  }, [open, containerRef, extraContainers]);

  useEffect(() => {
    const container = containerRef.current;
    const containers = activeContainersFor(container, extraContainers);
    if (open && !wasOpenRef.current) {
      wasOpenRef.current = true;
      const active = typeof document !== "undefined" ? (document.activeElement as HTMLElement | null) : null;
      previousFocusRef.current = active && !containsNode(containers, active) ? active : null;
      if (container && (!active || !containsNode(containers, active))) {
        const preferred = initialFocusRef?.current;
        if (preferred && isVisibleFocusable(preferred) && !preferred.hasAttribute("disabled")) {
          focusElement(preferred);
        } else {
          const first = getFocusablesFor(containers)[0] ?? container;
          focusElement(first);
        }
      }
    } else if (!open && wasOpenRef.current) {
      wasOpenRef.current = false;
      const prev = previousFocusRef.current;
      previousFocusRef.current = null;
      if (!restoreFocus) return;
      const active = typeof document !== "undefined" ? (document.activeElement as HTMLElement | null) : null;
      const focusMovedOutside =
        Boolean(active) &&
        active !== document.body &&
        active !== document.documentElement &&
        !containsNode(containers, active);
      if (focusMovedOutside) return;
      const prevValid =
        prev &&
        prev.isConnected &&
        isVisibleFocusable(prev) &&
        !prev.hasAttribute("disabled") &&
        (!canRestoreTo || canRestoreTo(prev));
      const target = prevValid ? prev : restoreFallback?.();
      if (target && target.isConnected && isVisibleFocusable(target) && !target.hasAttribute("disabled")) {
        focusElement(target);
      }
    }
  }, [open, containerRef, initialFocusRef, extraContainers, restoreFocus, canRestoreTo, restoreFallback]);
}
