export interface PushTurnRef {
  session_id: string;
  turn: string;
}

export interface OwnerChatEntry {
  id: string;
  kind: "owner";
  at: string | null;
  text: string;
  how: string;
  seq?: number;
  photos?: string[];
}

export interface ShellChatEntry {
  id: string;
  kind: "shell";
  at: string | null;
  text: string;
  seq?: number;
}

export interface ReplyChatEntry {
  id: string;
  kind: "reply";
  started_at: string | null;
  at: string | null;
  text: string;
  seq?: number;
}

export interface PushChatEntry {
  id: string;
  kind: "push";
  at: string | null;
  push: "urgent" | "line";
  kinds: string[];
  text: string;
  turns?: PushTurnRef[];
  routine?: true;
  handled?: boolean;
  seq?: number;
}

export type ChatEntry = OwnerChatEntry | ShellChatEntry | ReplyChatEntry | PushChatEntry;

export type OutboxState =
  | "waiting"
  | "sending"
  | "sent"
  | "not_seen"
  | "failed"
  | "refused"
  | "written_unconfirmed"
  | "typed_not_sent";

/** Pending or in-flight message shown from `Sender.view` in `/api/chat`. */
export interface OutboxEntry {
  id: string;
  text: string;
  state: OutboxState;
  at: string | null;
  updated_at: string | null;
  reason: string | null;
  photos?: string[];
}

/** Response from `GET /api/chat` (`server.App.chat_view`). */
export interface ChatResponse {
  seq: number;
  order: string[];
  entries: ChatEntry[];
  working: boolean;
  outbox: OutboxEntry[];
  boot: string;
  session_id?: string | null;
  photo_urls: Record<string, string>;
  unavailable?: string;
  loading?: boolean;
}
