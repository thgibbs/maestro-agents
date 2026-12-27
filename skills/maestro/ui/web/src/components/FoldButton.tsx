import { useRef, useSyncExternalStore, type ReactNode } from "react";
import { pauseVideosIn } from "../stores/attachmentsStore.ts";
import { useAppStores } from "./AppContext.tsx";

export function FoldButton({
  title,
  foldKey,
  startsOpen = false,
  buttonClassName = "",
  bodyClassName,
  headClassName,
  unmountWhenClosed = false,
  children,
}: {
  readonly title: string;
  readonly foldKey: string;
  readonly startsOpen?: boolean | undefined;
  readonly buttonClassName?: string | undefined;
  readonly bodyClassName?: string | undefined;
  readonly headClassName?: string | undefined;
  readonly unmountWhenClosed?: boolean | undefined;
  readonly children: ReactNode;
}) {
  const { attachmentsStore } = useAppStores();
  useSyncExternalStore(attachmentsStore.subscribe, attachmentsStore.getSnapshot);
  const bodyRef = useRef<HTMLDivElement | null>(null);

  const open = attachmentsStore.isFoldOpen(foldKey, startsOpen);
  const cls = "fold" + (open ? " open" : "") + (buttonClassName ? " " + buttonClassName : "");

  const button = (
    <button
      className={cls}
      type="button"
      aria-expanded={open ? "true" : "false"}
      onClick={() => {
        if (open) pauseVideosIn(bodyRef.current);
        attachmentsStore.toggleFold(foldKey);
      }}
    >
      {title}
    </button>
  );

  return (
    <>
      {headClassName ? <div className={headClassName}>{button}</div> : button}
      <div ref={bodyRef} className={bodyClassName} hidden={!open}>
        {open || !unmountWhenClosed ? children : null}
      </div>
    </>
  );
}
