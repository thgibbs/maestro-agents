export type AttachmentKind = "image" | "video" | "document";

export type DocExt = "md" | "pdf" | "html";

/** Summary carried on each agent row in `/api/state` (`data.attachments_brief` + server `rev`). */
export interface AttachmentBrief {
  total: number;
  latest: string | null;
  rev?: string;
}

/** One attachment row from `GET /api/attachments` (`data.attachment_row`). */
export interface AttachmentRow {
  id: string;
  kind: AttachmentKind;
  mime: string;
  bytes: number | null;
  width: number | null;
  height: number | null;
  duration_s: number | null;
  codec: string | null;
  hevc: boolean;
  caption: string | null;
  title: string | null;
  at: string | null;
  turn: string | null;
  items: string[];
  present: boolean;
  url: string | null;
}

/** Attachments grouped by turn and versioned by title (`data.attachment_groups`). */
export interface AttachmentGroup {
  turn: string | null;
  title: string | null;
  rows: AttachmentRow[];
  earlier?: AttachmentGroup[];
}

export type AttachmentsResponse =
  | { available: false }
  | {
      available: true;
      session: string;
      total: number;
      loading: boolean;
      error: string | null;
      shown: number;
      groups: AttachmentGroup[];
      by_item: Record<string, AttachmentRow[]>;
      exp: number | null;
    };

/** Response from `POST /api/photo`. */
export interface PhotoUploadResponse {
  id: string;
  url: string;
}
