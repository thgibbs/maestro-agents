declare const brand: unique symbol;

export type Brand<T, B extends string> = T & { readonly [brand]: B };

/** Validated external GitHub URL (`https://github.com/...`). */
export type GitHubUrl = Brand<string, "GitHubUrl">;

/** Validated same-origin attachment media URL (`<base>/api/attachment/<sha256>.<ext>[?...]`). */
export type MediaUrl = Brand<string, "MediaUrl">;

/** Validated same-origin chat photo URL (`<base>/api/photo/<sha256>.(jpg|png)[?...]`). */
export type PhotoUrl = Brand<string, "PhotoUrl">;

/** Validated same-origin release controller mount (`/train/<slug>`). */
export type TrainMount = Brand<string, "TrainMount">;

/** Validated page route prefix (`""` or `"/<project>"`). */
export type PageBase = Brand<string, "PageBase">;

/**
 * Validated Maestro page API loopback token (`#t=TOKEN` / `sessionStorage["maestro-ui-token"]`).
 * Accepted only by `apiClient` (`X-Maestro-Token`) and `streamStore` (`?t=` on `/api/events`).
 * Never assignable to `ControllerCredential` or accepted by `trainClient`.
 */
export type MaestroApiToken = Brand<string, "MaestroApiToken">;

/**
 * Release controller credential token (same-origin tailnet identity via `credentials: "same-origin"`).
 * Accepted only by `trainClient`. Never assignable to `MaestroApiToken` or accepted by `apiClient`.
 */
export type ControllerCredential = Brand<"same-origin", "ControllerCredential">;
