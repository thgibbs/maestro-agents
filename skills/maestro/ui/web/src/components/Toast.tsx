import { useCallback, useEffect, useImperativeHandle, useRef, useState, type Ref } from "react";

export type ToastHandle = { show: (message: string, restoreFocus: () => void) => void };

export function Toast({ ref }: { ref: Ref<ToastHandle> }) {
  // A second tap gets a fresh timeout even when the text is identical.
  const [notice, setNotice] = useState<{ message: string } | null>(null);
  const returnFocus = useRef<(() => void) | null>(null);
  useImperativeHandle(ref, () => ({
    show(message, restoreFocus) {
      returnFocus.current = restoreFocus;
      setNotice({ message });
    },
  }), []);

  // React detaches the ref before removing the focused button from the DOM.
  const dismissRef = useCallback((button: HTMLButtonElement | null) => {
    if (!button) return;
    return () => {
      if (document.activeElement === button) returnFocus.current?.();
    };
  }, []);

  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(null), 5000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  // Mount the live region before inserting the message so readers announce it.
  return (
    <div className="toast" role="status" aria-live="polite">
      {notice && (
        <button ref={dismissRef} type="button" onClick={() => setNotice(null)}>
          {notice.message}
        </button>
      )}
    </div>
  );
}
