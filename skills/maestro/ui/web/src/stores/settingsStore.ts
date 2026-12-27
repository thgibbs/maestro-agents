import { ApiError, type ApiClient } from "../lib/apiClient.ts";

export interface SettingsOwner {
  readonly name: string;
  readonly coordinator: string;
  readonly pronouns: string;
}

export interface SettingsReviewChoice {
  readonly reviewer: string;
  readonly model: string;
  readonly effort: string;
}

export interface SettingsReviewOption {
  readonly reviewer: string;
  readonly label: string;
  readonly models: readonly string[];
  readonly efforts: readonly string[];
  readonly default_model: string | null;
  readonly default_effort: string | null;
}

export interface SettingsReview {
  readonly saved: SettingsReviewChoice | null;
  readonly effective: SettingsReviewChoice;
  readonly source: "settings" | "agents.toml";
  readonly default: SettingsReviewChoice;
  readonly options: readonly SettingsReviewOption[];
}

export interface SettingsJoinWait {
  readonly project: string;
  readonly minutes: number;
}

/** #1476: the project's Trakker model and effort, in its project.json. */
export interface SettingsTrakkerPair {
  readonly model: string;
  readonly effort: string;
}

export interface SettingsTrakkerSession extends SettingsTrakkerPair {
  readonly project: string;
  readonly saved: boolean;
  readonly models: readonly { readonly model: string; readonly owner_only: boolean }[];
  readonly efforts: readonly string[];
}

/** #936: what the owner calls the project's Trakker, "" for its default name, and the name pack's names. */
export interface SettingsTrakkerName {
  readonly name: string;
  readonly default: string;
  readonly suggestions: readonly string[];
}

export interface SettingsData {
  readonly owner: SettingsOwner;
  readonly providers: readonly string[];
  readonly all_providers: readonly string[];
  readonly pronouns: readonly string[];
  readonly review: SettingsReview | null;
  readonly join_wait: SettingsJoinWait | null;
  readonly trakker_session: SettingsTrakkerSession | null;
  readonly trakker_name: SettingsTrakkerName | null;
  readonly from: string;
  readonly revision: string;
}

export interface SettingsSnapshot {
  readonly open: boolean;
  readonly loading: boolean;
  readonly saving: boolean;
  readonly saved: boolean;
  readonly error: string | null;
  readonly data: SettingsData | null;
}

export interface SettingsStoreConfig {
  readonly apiClient: ApiClient;
}

export interface SettingsStore {
  getSnapshot(): SettingsSnapshot;
  subscribe(listener: () => void): () => void;
  open(): Promise<void>;
  close(): void;
  save(
    owner: { readonly name: string; readonly pronouns: string },
    providers: readonly string[],
    review?: SettingsReviewChoice | null,
  ): Promise<boolean>;
  saveJoinWait(minutes: number, expected: number): Promise<SettingsJoinWait>;
  saveTrakkerSession(pair: SettingsTrakkerPair, expected: SettingsTrakkerPair): Promise<SettingsTrakkerSession>;
  saveTrakkerName(name: string, expected: string): Promise<SettingsTrakkerName>;
}

function parseReviewChoice(raw: unknown): SettingsReviewChoice | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  if (typeof obj.reviewer !== "string" || typeof obj.model !== "string" || typeof obj.effort !== "string") {
    return null;
  }
  return Object.freeze({ reviewer: obj.reviewer, model: obj.model, effort: obj.effort });
}

function parseReviewOption(raw: unknown): SettingsReviewOption | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  if (typeof obj.reviewer !== "string" || typeof obj.label !== "string") return null;
  const models = Array.isArray(obj.models) ? obj.models.filter((m): m is string => typeof m === "string") : null;
  const efforts = Array.isArray(obj.efforts) ? obj.efforts.filter((e): e is string => typeof e === "string") : null;
  if (!models || !efforts) return null;
  return Object.freeze({
    reviewer: obj.reviewer,
    label: obj.label,
    models: Object.freeze([...models]),
    efforts: Object.freeze([...efforts]),
    default_model: typeof obj.default_model === "string" ? obj.default_model : null,
    default_effort: typeof obj.default_effort === "string" ? obj.default_effort : null,
  });
}

function parseSettingsReview(raw: unknown): SettingsReview | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const effective = parseReviewChoice(obj.effective);
  const def = parseReviewChoice(obj.default);
  if (!effective || !def) return null;
  const saved = obj.saved === null || obj.saved === undefined ? null : parseReviewChoice(obj.saved);
  const source = obj.source === "settings" ? "settings" : "agents.toml";
  const options = Array.isArray(obj.options)
    ? obj.options.map(parseReviewOption).filter((o): o is SettingsReviewOption => o !== null)
    : [];
  return Object.freeze({
    saved,
    effective,
    source,
    default: def,
    options: Object.freeze(options),
  });
}

function parseJoinWait(raw: unknown): SettingsJoinWait | null {
  if (!raw || typeof raw !== "object") return null;
  const { project, minutes } = raw as Record<string, unknown>;
  if (typeof project !== "string" || typeof minutes !== "number" ||
      !Number.isInteger(minutes) || minutes < 0 || minutes > 30) return null;
  return Object.freeze({ project, minutes });
}

function parseTrakkerSession(raw: unknown): SettingsTrakkerSession | null {
  if (!raw || typeof raw !== "object") return null;
  const { project, model, effort, saved, models, efforts } = raw as Record<string, unknown>;
  if (typeof project !== "string" || typeof model !== "string" || typeof effort !== "string" ||
      !Array.isArray(models) || !Array.isArray(efforts)) return null;
  const choices = models.flatMap((entry) => {
    if (!entry || typeof entry !== "object") return [];
    const { model: name, owner_only } = entry as Record<string, unknown>;
    return typeof name === "string" ? [Object.freeze({ model: name, owner_only: owner_only === true })] : [];
  });
  return Object.freeze({
    project, model, effort, saved: saved === true,
    models: Object.freeze(choices),
    efforts: Object.freeze(efforts.filter((e): e is string => typeof e === "string")),
  });
}

function parseTrakkerName(raw: unknown): SettingsTrakkerName | null {
  if (!raw || typeof raw !== "object") return null;
  const { name, default: fallback, suggestions } = raw as Record<string, unknown>;
  if (typeof name !== "string" || typeof fallback !== "string" || !Array.isArray(suggestions)) return null;
  return Object.freeze({
    name, default: fallback,
    suggestions: Object.freeze(suggestions.filter((s): s is string => typeof s === "string")),
  });
}

function parseSettingsData(raw: unknown): SettingsData | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const ownerRaw = obj.owner;
  if (!ownerRaw || typeof ownerRaw !== "object") return null;
  const ownerObj = ownerRaw as Record<string, unknown>;
  if (
    typeof ownerObj.name !== "string" ||
    typeof ownerObj.coordinator !== "string" ||
    typeof ownerObj.pronouns !== "string"
  ) {
    return null;
  }
  const providers = Array.isArray(obj.providers)
    ? obj.providers.filter((p): p is string => typeof p === "string")
    : null;
  const allProviders = Array.isArray(obj.all_providers)
    ? obj.all_providers.filter((p): p is string => typeof p === "string")
    : ["claude", "codex", "gemini"];
  const pronouns = Array.isArray(obj.pronouns)
    ? obj.pronouns.filter((p): p is string => typeof p === "string")
    : ["he/him/his", "she/her/her", "they/them/their"];
  if (!providers) return null;
  const review = parseSettingsReview(obj.review);
  return Object.freeze({
    owner: Object.freeze({
      name: ownerObj.name,
      coordinator: ownerObj.coordinator,
      pronouns: ownerObj.pronouns,
    }),
    providers: Object.freeze([...providers]),
    all_providers: Object.freeze([...allProviders]),
    pronouns: Object.freeze([...pronouns]),
    review,
    join_wait: parseJoinWait(obj.join_wait),
    trakker_session: parseTrakkerSession(obj.trakker_session),
    trakker_name: parseTrakkerName(obj.trakker_name),
    from: typeof obj.from === "string" ? obj.from : "default",
    revision: typeof obj.revision === "string" ? obj.revision : "",
  });
}

function errorText(err: unknown, fallback: string): string {
  if (err instanceof ApiError) {
    if (err.body && typeof err.body === "object" && typeof (err.body as Record<string, unknown>).error === "string") {
      return (err.body as Record<string, unknown>).error as string;
    }
    return err.message || fallback;
  }
  if (err instanceof Error && err.message) return err.message;
  return fallback;
}

export function createSettingsStore(config: SettingsStoreConfig): SettingsStore {
  const { apiClient } = config;
  const listeners = new Set<() => void>();

  let open = false;
  let loading = false;
  let saving = false;
  let saved = false;
  let error: string | null = null;
  let data: SettingsData | null = null;
  let openGen = 0;

  let snapshot: SettingsSnapshot = Object.freeze({ open, loading, saving, saved, error, data });

  function emit(): void {
    snapshot = Object.freeze({ open, loading, saving, saved, error, data });
    for (const listener of Array.from(listeners)) {
      listener();
    }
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
    async open() {
      const gen = ++openGen;
      open = true;
      loading = true;
      saving = false;
      saved = false;
      error = null;
      data = null;
      emit();
      try {
        const res = await apiClient.request<unknown>("/api/settings");
        if (gen !== openGen || !open) return;
        const parsed = parseSettingsData(res);
        if (!parsed) {
          loading = false;
          error = "Settings response was unreadable.";
          emit();
          return;
        }
        data = parsed;
        loading = false;
        error = null;
        emit();
      } catch (err) {
        if (gen !== openGen || !open) return;
        loading = false;
        error = errorText(err, "Couldn't load settings.");
        emit();
      }
    },
    close() {
      openGen++;
      if (!open && !error && !saved) return;
      open = false;
      loading = false;
      saving = false;
      saved = false;
      error = null;
      emit();
    },
    async save(owner, providers, review) {
      if (saving || !data) return false;
      const gen = openGen;
      const expectedRevision = data.revision;
      saving = true;
      saved = false;
      error = null;
      emit();
      try {
        const res = await apiClient.request<unknown>("/api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            owner: { name: owner.name, pronouns: owner.pronouns },
            providers: [...providers],
            ...(review !== undefined ? { review } : {}),
            ...(expectedRevision ? { expected_revision: expectedRevision } : {}),
          }),
        });
        if (gen !== openGen) return false;
        const parsed = parseSettingsData(res);
        if (parsed) data = parsed;
        saving = false;
        saved = true;
        error = null;
        emit();
        return true;
      } catch (err) {
        if (gen !== openGen) return false;
        saving = false;
        saved = false;
        error = errorText(err, "Couldn't save settings.");
        emit();
        return false;
      }
    },
    async saveJoinWait(minutes, expected) {
      try {
        const res = await apiClient.request<{ join_wait?: unknown }>("/api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ join_wait_minutes: minutes, expected_join_wait_minutes: expected }),
        });
        const parsed = parseJoinWait(res?.join_wait);
        if (!parsed) throw new Error("Join wait response was unreadable. Reload Settings to check whether it saved.");
        return parsed;
      } catch (err) {
        throw new Error(errorText(err, "Couldn't save join wait."));
      }
    },
    async saveTrakkerSession(pair, expected) {
      try {
        const res = await apiClient.request<{ trakker_session?: unknown }>("/api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            trakker_session: { model: pair.model, effort: pair.effort },
            expected_trakker_session: { model: expected.model, effort: expected.effort },
          }),
        });
        const parsed = parseTrakkerSession(res?.trakker_session);
        if (!parsed) throw new Error("Trakker's session response was unreadable. Reload Settings to check whether it saved.");
        return parsed;
      } catch (err) {
        throw new Error(errorText(err, "Couldn't save Trakker's session."));
      }
    },
    async saveTrakkerName(name, expected) {
      try {
        const res = await apiClient.request<{ trakker_name?: unknown }>("/api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ trakker_name: name, expected_trakker_name: expected }),
        });
        const parsed = parseTrakkerName(res?.trakker_name);
        if (!parsed) throw new Error("The name's response was unreadable. Reload Settings to check whether it saved.");
        return parsed;
      } catch (err) {
        throw new Error(errorText(err, "Couldn't save the name."));
      }
    },
  };
}
