import type { PageBase, PhotoUrl } from "../types/branded.ts";
import type { ApiClient } from "../lib/apiClient.ts";
import { isImageUpload, photoUrl, uploadFileName } from "../lib/urls.ts";
import { commandText } from "../lib/shell.ts";

export interface RunnableCommandItem {
  readonly command: string;
  readonly run_from?: string | null | undefined;
}

export const PHOTO_MAX = 4;

export type PickedPhotoState = "uploading" | "ready" | "failed";

export interface PickedPhoto {
  readonly n: number;
  readonly state: PickedPhotoState;
  readonly id: string | null;
  readonly url: PhotoUrl | null;
  readonly name?: string | null | undefined;
  readonly isImage?: boolean | undefined;
}

export interface FillState {
  readonly draft: string | null;
  readonly filled: string | null;
  readonly lines: boolean;
  readonly blocked: boolean;
}

export interface ComposerKeyEventLike {
  readonly key?: string | undefined;
  readonly isComposing?: boolean | undefined;
  readonly keyCode?: number | undefined;
  readonly shiftKey?: boolean | undefined;
  readonly repeat?: boolean | undefined;
}

export interface KeydownDecision {
  readonly prevent: boolean;
  readonly send: boolean;
}

export interface ComposerSnapshot {
  readonly text: string;
  readonly inFlight: boolean;
  readonly sendError: string;
  readonly picked: readonly PickedPhoto[];
  readonly fill: FillState;
}

export interface ComposerStoreConfig {
  readonly apiClient: ApiClient;
  readonly base: PageBase;
  readonly generateKey?: (() => string) | undefined;
  /** Called synchronously after `/api/send` succeeds, before releasing `inFlight`. Return `false` if box text changed mid-send. */
  readonly onSent?: ((sentText: string, source?: unknown) => boolean | void) | undefined;
}

export interface ComposerStore {
  getSnapshot(): ComposerSnapshot;
  subscribe(listener: () => void): () => void;
  setText(value: string): void;
  setSendError(message: string): void;
  pickPhotos(files: readonly unknown[]): void;
  removePicked(n: number): void;
  /** Send text and/or ready photos under the single-flight idempotent guard. `source` is handed to `onSent`. */
  send(textOverride?: string, source?: unknown): Promise<boolean>;
  /** Fill the send box with a runnable `!` command, setting aside any existing draft. */
  fillCommand(item: RunnableCommandItem, currentBoxValue?: string): { readonly text: string; readonly changed: boolean };
  restoreDraft(currentBoxValue?: string): string | null;
}

/**
 * Pure keydown guard for `<textarea id="box">`:
 * - Enter (including ⌘-Enter / Ctrl-Enter) prevents default and sends when `!ev.repeat`.
 * - Shift-Enter, IME composition (`isComposing` or `keyCode === 229`), and non-Enter keys do neither.
 */
export function classifyComposerKeydown(ev: ComposerKeyEventLike): KeydownDecision {
  if (ev.key !== "Enter" || ev.isComposing || ev.keyCode === 229 || ev.shiftKey) {
    return { prevent: false, send: false };
  }
  return { prevent: true, send: !ev.repeat };
}

function defaultGenerateKey(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Chat composer store with single-flight idempotent send, photo uploads, and `!` command draft-aside. */
export function createComposerStore(config: ComposerStoreConfig): ComposerStore {
  const apiClient = config.apiClient;
  const base = config.base;
  const generateKey = config.generateKey ?? defaultGenerateKey;

  let text = "";
  let inFlight = false;
  let sendError = "";
  let pending: { readonly sig: string; readonly key: string } | null = null;
  let picked: PickedPhoto[] = [];
  let pickedCount = 0;
  let fill: FillState = Object.freeze({ draft: null, filled: null, lines: false, blocked: false });

  const listeners = new Set<() => void>();

  function buildSnapshot(): ComposerSnapshot {
    return Object.freeze({
      text,
      inFlight,
      sendError,
      picked: Object.freeze(picked.slice()),
      fill,
    });
  }

  let snapshot: ComposerSnapshot = buildSnapshot();

  function emit(): void {
    snapshot = buildSnapshot();
    for (const listener of Array.from(listeners)) {
      listener();
    }
  }

  function setText(value: string): void {
    if (text === value) return;
    text = value;
    emit();
  }

  function setSendError(message: string): void {
    if (sendError === message) return;
    sendError = message;
    emit();
  }

  function removePicked(n: number): void {
    const idx = picked.findIndex((p) => p.n === n);
    if (idx < 0) return;
    picked = picked.filter((p) => p.n !== n);
    emit();
  }

  async function uploadPicked(n: number, file: unknown): Promise<void> {
    const rawName =
      file && typeof file === "object" && "name" in file && typeof (file as { name?: unknown }).name === "string"
        ? (file as { name: string }).name.trim()
        : "";
    const headers: Record<string, string> = { "Content-Type": "application/octet-stream" };
    if (rawName) headers["X-Maestro-Filename"] = encodeURIComponent(rawName);
    try {
      const body = await apiClient.request<{ readonly id?: unknown; readonly url?: unknown; readonly name?: unknown }>(
        "/api/photo",
        {
          method: "POST",
          headers,
          body: file as BodyInit,
        },
      );
      const url = body ? photoUrl(body.id, body.url, base) : null;
      if (!url || typeof body?.id !== "string") {
        throw new Error("the server's answer isn't a valid upload");
      }
      const id = body.id;
      const name = typeof body.name === "string" && body.name ? body.name : (uploadFileName(id) ?? (rawName || null));
      const isImage = isImageUpload(id);
      picked = picked.map((p) => (p.n === n ? Object.freeze({ n, state: "ready" as const, id, url, name, isImage }) : p));
    } catch (e) {
      picked = picked.map((p) =>
        p.n === n ? Object.freeze({ n, state: "failed" as const, id: null, url: null, name: rawName || null }) : p,
      );
      sendError = "upload: " + (e instanceof Error ? e.message : String(e));
    }
    emit();
  }

  function pickPhotos(files: readonly unknown[]): void {
    sendError = "";
    for (const file of files) {
      if (picked.length >= PHOTO_MAX) {
        sendError = "at most " + PHOTO_MAX + " files a message";
        break;
      }
      const n = ++pickedCount;
      const rawName =
        file && typeof file === "object" && "name" in file && typeof (file as { name?: unknown }).name === "string"
          ? (file as { name: string }).name.trim()
          : "";
      picked = picked.concat([
        Object.freeze({ n, state: "uploading" as const, id: null, url: null, name: rawName || null }),
      ]);
      void uploadPicked(n, file);
    }
    emit();
  }

  async function send(textOverride?: string, source?: unknown): Promise<boolean> {
    if (inFlight) return false;
    const currentText = textOverride !== undefined ? textOverride : text;
    if (picked.some((p) => p.state !== "ready")) {
      sendError = picked.some((p) => p.state === "uploading")
        ? "a file is still uploading"
        : "a file didn't upload: remove it, then send";
      emit();
      return false;
    }
    const ids = picked.map((p) => p.id as string);
    const sentNs = new Set(picked.map((p) => p.n)); // by pick, not content id: same photo picked again mid-send stays
    if (!currentText.trim() && !ids.length) return false;

    const sig = JSON.stringify([currentText, ids]);
    if (!pending || pending.sig !== sig) {
      pending = { sig, key: generateKey() };
    }
    inFlight = true;
    sendError = "";
    emit();

    try {
      const body: { text: string; key: string; photos?: string[] } = {
        text: currentText,
        key: pending.key,
      };
      if (ids.length) body.photos = ids;
      await apiClient.request("/api/send", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      pending = null;
      // Remove only the picks carried by this send; any photo picked mid-send stays.
      picked = picked.filter((p) => !sentNs.has(p.n));
      const cleared = config.onSent?.(currentText, source);
      if (cleared !== false && (text === currentText || textOverride !== undefined)) {
        if (text === currentText) text = "";
        fill = Object.freeze({ draft: fill.draft, filled: null, lines: false, blocked: false });
      }
      return true;
    } catch (e) {
      sendError = e instanceof Error ? e.message : String(e);
      return false;
    } finally {
      inFlight = false;
      emit();
    }
  }

  function fillCommand(
    item: RunnableCommandItem,
    currentBoxValue?: string,
  ): { readonly text: string; readonly changed: boolean } {
    const cmd = commandText(item);
    const held = currentBoxValue !== undefined ? currentBoxValue : text;
    const isDraft = held.trim() !== "" && held !== fill.filled;
    if (isDraft && fill.draft !== null) {
      fill = Object.freeze({ ...fill, blocked: true });
      emit();
      return { text: held, changed: false };
    }
    const nextDraft = isDraft ? held : fill.draft;
    text = cmd;
    fill = Object.freeze({
      draft: nextDraft,
      filled: cmd,
      lines: cmd.includes("\n"),
      blocked: false,
    });
    emit();
    return { text: cmd, changed: true };
  }

  function restoreDraft(currentBoxValue?: string): string | null {
    if (fill.draft === null) return null;
    const held = currentBoxValue !== undefined ? currentBoxValue : text;
    const restored = fill.draft;
    text = restored;
    fill = Object.freeze({
      draft: held.trim() !== "" && held !== fill.filled ? held : null,
      filled: null,
      lines: false,
      blocked: false,
    });
    emit();
    return restored;
  }

  return {
    getSnapshot() {
      return snapshot;
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    setText,
    setSendError,
    pickPhotos,
    removePicked,
    send,
    fillCommand,
    restoreDraft,
  };
}
