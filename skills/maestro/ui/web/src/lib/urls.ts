import type { GitHubUrl, MediaUrl, PageBase, PhotoUrl, TrainMount } from "../types/branded.ts";

export const PROJECT_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;
export const MOUNT_RE = /^\/train\/[a-z0-9][a-z0-9-]{0,40}$/;
export const GITHUB_URL_RE = /^https:\/\/github\.com\/[^\s"'<>]+$/;
export const ATT_ID_RE = /^[0-9a-f]{64}\.(png|jpg|gif|webp|mp4|webm|mov|md|pdf|html)$/;
export const ATT_PREFIX = "/api/attachment/";
export const PHOTO_ID_RE = /^[0-9a-f]{64}\.(jpg|png)$/;
export const FILE_ID_RE = /^[0-9a-f]{64}-[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/;
export const UPLOAD_ID_RE = /^[0-9a-f]{64}(?:\.(?:jpg|png)|-[A-Za-z0-9][A-Za-z0-9._-]{0,79})$/;
export const PHOTO_PREFIX = "/api/photo/";

/** True when an upload id is an inline-previewable image (`<sha256>.(jpg|png)`). */
export function isImageUpload(id: string): boolean {
  return PHOTO_ID_RE.test(id);
}

/** Sanitized filename carried by a non-image upload id (`<sha256>-<name>`), or null for images/invalid ids. */
export function uploadFileName(id: string): string | null {
  return FILE_ID_RE.test(id) ? id.slice(65) : null;
}

/** Parse `<body data-base="...">` into a safe project prefix (`""` or `"/<project>"`). */
export function parseBase(value: unknown): PageBase {
  return (typeof value === "string" && value[0] === "/" && PROJECT_NAME_RE.test(value.slice(1)) ? value : "") as PageBase;
}

/** Validate a release controller mount (`/train/<slug>`), matching `server.TRAIN_MOUNT_PATTERN`. */
export function parseMount(value: unknown): TrainMount | null {
  return typeof value === "string" && MOUNT_RE.test(value) ? (value as TrainMount) : null;
}

/** Allow only external `https://github.com/...` URLs (matching `data.pr_url`). */
export function prUrl(value: unknown): GitHubUrl | null {
  return typeof value === "string" && GITHUB_URL_RE.test(value) ? (value as GitHubUrl) : null;
}

/** Validate a same-origin attachment URL for a present row whose id matches `ATT_ID_RE`. */
export function mediaUrl(
  row: { present?: unknown; id?: unknown; url?: unknown } | null | undefined,
  base: PageBase,
): MediaUrl | null {
  if (!row || row.present !== true || typeof row.id !== "string" || !ATT_ID_RE.test(row.id) || typeof row.url !== "string") {
    return null;
  }
  const own = ATT_PREFIX + row.id;
  return row.url === own || row.url.startsWith(own + "?") ? ((base + row.url) as MediaUrl) : null;
}

/** Validate a same-origin chat upload URL for an id matching `UPLOAD_ID_RE`. */
export function photoUrl(id: unknown, url: unknown, base: PageBase): PhotoUrl | null {
  if (typeof id !== "string" || !UPLOAD_ID_RE.test(id) || typeof url !== "string") return null;
  const own = PHOTO_PREFIX + id;
  return url === own || url.startsWith(own + "?") ? ((base + url) as PhotoUrl) : null;
}
