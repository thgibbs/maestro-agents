import { useEffect, useRef, useState, useSyncExternalStore, type FormEvent, type KeyboardEvent } from "react";
import { useDialogFocus } from "../lib/useDialogFocus.ts";
import type { SettingsJoinWait, SettingsStore, SettingsTrakkerName, SettingsTrakkerPair, SettingsTrakkerSession } from "../stores/settingsStore.ts";
import { useAppStores } from "./AppContext.tsx";
import { useTrakkerName, withName } from "./TrakkerName.tsx";

const PROVIDER_LABELS: Readonly<Record<string, string>> = {
  claude: "Claude",
  codex: "Codex",
  gemini: "Gemini (agy)",
};

function JoinWaitForm({ setting, save }: { setting: SettingsJoinWait; save: SettingsStore["saveJoinWait"] }) {
  const [current, setCurrent] = useState(setting.minutes);
  const [draft, setDraft] = useState(String(setting.minutes));
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const minutes = Number(draft);
  const valid = draft !== "" && Number.isInteger(minutes) && minutes >= 0 && minutes <= 30;

  async function submit(ev: FormEvent<HTMLFormElement>) {
    ev.preventDefault();
    if (!valid || saving || minutes === current) return;
    setSaving(true);
    setError(null);
    try {
      const result = await save(minutes, current);
      setCurrent(result.minutes);
      setDraft(String(result.minutes));
      setSaved(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn't save join wait.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <form className="settings-join-wait" onSubmit={submit} noValidate>
      <fieldset className="settings-sec" disabled={saving}>
        <legend>Release train · {setting.project}</legend>
        <div className="settings-field">
          <label htmlFor="settings-join-wait">Join wait (minutes)</label>
          <div className="settings-join-controls">
            <input
              id="settings-join-wait"
              className="field"
              type="number"
              min={0}
              max={30}
              step={1}
              value={draft}
              aria-invalid={!valid}
              aria-describedby={valid ? "settings-join-hint" : "settings-join-hint settings-join-error"}
              onChange={(ev) => {
                setDraft(ev.target.value);
                setError(null);
                setSaved(false);
              }}
            />
            <button type="submit" className="approve" disabled={!valid || saving || minutes === current}>
              {saving ? "Saving…" : "Save join wait"}
            </button>
          </div>
          <div className="settings-hint" id="settings-join-hint">
            0–30 minutes. Changes apply when the next train starts. A train already waiting keeps its original limit.
          </div>
        </div>
        {!valid || error ? (
          <div className="settings-err" id="settings-join-error" role="alert">
            {!valid ? "Enter a whole number from 0 to 30." : error}
          </div>
        ) : saved ? (
          <div className="settings-ok" aria-live="polite">Join wait saved.</div>
        ) : null}
      </fieldset>
    </form>
  );
}

const TRAKKER_MODEL_LABELS: Readonly<Record<string, string>> = {
  opus: "Opus",
  sonnet: "Sonnet",
  haiku: "Haiku",
  fable: "Fable",
};

/** What the owner calls this project's Trakker (#936), and the model and effort its checkpoint restart and Start bring it
 * back on (#1476). */
function TrakkerSessionForm({ setting, naming, save, saveName }: {
  setting: SettingsTrakkerSession;
  naming: SettingsTrakkerName | null;
  save: SettingsStore["saveTrakkerSession"];
  saveName: SettingsStore["saveTrakkerName"];
}) {
  const trakker = useTrakkerName();
  const [current, setCurrent] = useState<SettingsTrakkerPair>({ model: setting.model, effort: setting.effort });
  const [model, setModel] = useState(setting.model);
  const [effort, setEffort] = useState(setting.effort);
  const [currentName, setCurrentName] = useState(naming?.name ?? "");
  const [name, setName] = useState(currentName);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const sameName = name.trim() === currentName;
  const samePair = model === current.model && effort === current.effort;
  const unchanged = sameName && samePair;
  const models = setting.models.some((m) => m.model === model)
    ? setting.models : [...setting.models, { model, owner_only: false }];
  const efforts = setting.efforts.includes(effort) ? setting.efforts : [...setting.efforts, effort];

  async function submit(ev: FormEvent<HTMLFormElement>) {
    ev.preventDefault();
    if (saving || unchanged) return;
    setSaving(true);
    setError(null);
    try {
      if (!sameName) {
        const result = await saveName(name, currentName);
        setCurrentName(result.name);
        setName(result.name);
      }
      if (!samePair) {
        const result = await save({ model, effort }, current);
        setCurrent({ model: result.model, effort: result.effort });
        setModel(result.model);
        setEffort(result.effort);
      }
      setSaved(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : `Couldn't save ${trakker}'s session.`);
    } finally {
      setSaving(false);
    }
  }

  function changed() {
    setError(null);
    setSaved(false);
  }

  return (
    <form className="settings-trakker" onSubmit={submit} noValidate>
      <fieldset className="settings-sec" disabled={saving}>
        <legend>{trakker} · {setting.project}</legend>
        {naming ? (
          <div className="settings-field">
            <label htmlFor="settings-trakker-name">Name</label>
            <input
              id="settings-trakker-name"
              className="field"
              type="text"
              list="settings-trakker-names"
              maxLength={24}
              autoComplete="off"
              placeholder={naming.default}
              value={name}
              onChange={(ev) => {
                setName(ev.target.value);
                changed();
              }}
            />
            <datalist id="settings-trakker-names">
              {naming.suggestions.map((s) => <option key={s} value={s} />)}
            </datalist>
          </div>
        ) : null}
        <div className="settings-field">
          <label htmlFor="settings-trakker-model">{trakker}'s model</label>
          <select
            id="settings-trakker-model"
            className="field"
            value={model}
            onChange={(ev) => {
              setModel(ev.target.value);
              changed();
            }}
          >
            {models.map((m) => (
              <option key={m.model} value={m.model}>
                {(TRAKKER_MODEL_LABELS[m.model] ?? m.model) + (m.owner_only ? " (owner only)" : "")}
              </option>
            ))}
          </select>
        </div>
        <div className="settings-field">
          <label htmlFor="settings-trakker-effort">{trakker}'s effort</label>
          <select
            id="settings-trakker-effort"
            className="field"
            value={effort}
            onChange={(ev) => {
              setEffort(ev.target.value);
              changed();
            }}
          >
            {efforts.map((e) => (
              <option key={e} value={e}>{e}</option>
            ))}
          </select>
        </div>
        <div className="settings-hint" id="settings-trakker-hint">
          {trakker} comes back on this model and effort at its next restart or start, and keeps its own until then.
        </div>
        <div className="settings-trakker-save">
          <button type="submit" className="approve" disabled={saving || unchanged}>
            {saving ? "Saving…" : `Save ${trakker}'s session`}
          </button>
        </div>
        {error ? (
          <div className="settings-err" role="alert">{withName(error, trakker)}</div>
        ) : saved ? (
          <div className="settings-ok" aria-live="polite">{trakker}'s session saved.</div>
        ) : null}
      </fieldset>
    </form>
  );
}

export function SettingsDialog() {
  const { settingsStore } = useAppStores();
  const snap = useSyncExternalStore(settingsStore.subscribe, settingsStore.getSnapshot);

  const popRef = useRef<HTMLDivElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);

  const [name, setName] = useState("");
  const [pronouns, setPronouns] = useState("he/him/his");
  const [providers, setProviders] = useState<string[]>([]);
  const [reviewReviewer, setReviewReviewer] = useState("codex");
  const [reviewModel, setReviewModel] = useState("gpt-6.2-sol");
  const [reviewEffort, setReviewEffort] = useState("medium");
  const [reviewAction, setReviewAction] = useState<"keep" | "save" | "clear">("keep");
  const [localError, setLocalError] = useState<string | null>(null);

  useDialogFocus({ open: snap.open, containerRef: popRef, initialFocusRef: closeBtnRef });

  useEffect(() => {
    if (!snap.open || !snap.data) return;
    setName(snap.data.owner.name);
    setPronouns(snap.data.owner.pronouns);
    setProviders([...snap.data.providers]);
    if (snap.data.review) {
      setReviewReviewer(snap.data.review.effective.reviewer);
      setReviewModel(snap.data.review.effective.model);
      setReviewEffort(snap.data.review.effective.effort);
    }
    setReviewAction("keep");
    setLocalError(null);
  }, [snap.open, snap.data]);

  const allProviders = snap.data?.all_providers ?? ["claude", "codex", "gemini"];
  const pronounOptions = snap.data?.pronouns ?? ["he/him/his", "she/her/her", "they/them/their"];
  const reviewData = snap.data?.review ?? null;
  const reviewOptions = reviewData?.options ?? [];
  const currentReviewOption = reviewOptions.find((o) => o.reviewer === reviewReviewer) ?? reviewOptions[0] ?? null;
  const effortOptions = currentReviewOption?.efforts ?? ["low", "medium", "high"];
  const providerSet = new Set(providers);
  const noProviders = providers.length === 0;

  function reviewerLabel(reviewer: string): string {
    return reviewOptions.find((o) => o.reviewer === reviewer)?.label ?? reviewer;
  }

  function handleReviewModelChange(value: string) {
    const sep = value.indexOf(":");
    if (sep <= 0) return;
    const nextReviewer = value.slice(0, sep);
    const nextModel = value.slice(sep + 1);
    const nextOption = reviewOptions.find((o) => o.reviewer === nextReviewer);
    setLocalError(null);
    setReviewReviewer(nextReviewer);
    setReviewModel(nextModel);
    if (nextOption) {
      if (nextReviewer !== reviewReviewer) {
        const preferred =
          nextOption.default_effort && nextOption.efforts.includes(nextOption.default_effort)
            ? nextOption.default_effort
            : (nextOption.efforts[0] ?? reviewEffort);
        setReviewEffort(preferred);
      } else if (!nextOption.efforts.includes(reviewEffort)) {
        const fallback =
          nextOption.default_effort && nextOption.efforts.includes(nextOption.default_effort)
            ? nextOption.default_effort
            : (nextOption.efforts[0] ?? reviewEffort);
        setReviewEffort(fallback);
      }
    }
    setReviewAction("save");
  }

  function handleReviewEffortChange(value: string) {
    setLocalError(null);
    setReviewEffort(value);
    setReviewAction("save");
  }

  function handleResetReview() {
    if (!reviewData) return;
    setLocalError(null);
    setReviewReviewer(reviewData.default.reviewer);
    setReviewModel(reviewData.default.model);
    setReviewEffort(reviewData.default.effort);
    setReviewAction("clear");
  }

  function toggleProvider(kind: string, checked: boolean) {
    setLocalError(null);
    setProviders((prev) => {
      const next = new Set(prev);
      if (checked) next.add(kind);
      else next.delete(kind);
      return allProviders.filter((p) => next.has(p));
    });
  }

  function handleKeyDown(ev: KeyboardEvent<HTMLFormElement>) {
    if (ev.nativeEvent.isComposing || ev.keyCode === 229) return;
  }

  async function handleSubmit(ev: FormEvent<HTMLFormElement>) {
    ev.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setLocalError("Enter a name or alias.");
      return;
    }
    if (noProviders) {
      setLocalError("At least one provider must stay enabled.");
      return;
    }
    setLocalError(null);
    const reviewPayload =
      reviewAction === "save"
        ? { reviewer: reviewReviewer, model: reviewModel, effort: reviewEffort }
        : reviewAction === "clear"
          ? null
          : undefined;
    await settingsStore.save({ name: trimmed, pronouns }, providers, reviewPayload);
  }

  const shownError = localError || snap.error;

  return (
    <div
      ref={popRef}
      id="settingspop"
      className="pop"
      hidden={!snap.open}
      role="dialog"
      aria-modal="true"
      aria-labelledby="settingspoptitle"
      tabIndex={-1}
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) settingsStore.close();
      }}
    >
      <div className="popcard settings-card">
        <div className="pophd">
          <b id="settingspoptitle">Settings</b>
          <button
            ref={closeBtnRef}
            id="settingspopclose"
            type="button"
            aria-label="Close settings"
            onClick={() => settingsStore.close()}
          >
            ×
          </button>
        </div>
        <div className="popbody settings-body">
          {snap.open && snap.data?.join_wait ? (
            <JoinWaitForm
              key={snap.data.join_wait.project}
              setting={snap.data.join_wait}
              save={settingsStore.saveJoinWait}
            />
          ) : null}
          {snap.open && snap.data?.trakker_session ? (
            <TrakkerSessionForm
              key={snap.data.trakker_session.project}
              setting={snap.data.trakker_session}
              naming={snap.data.trakker_name}
              save={settingsStore.saveTrakkerSession}
              saveName={settingsStore.saveTrakkerName}
            />
          ) : null}
          {snap.loading && !snap.data ? (
            <p className="popnote">Loading settings…</p>
          ) : !snap.data ? (
            <div className="settings-form">
              <div className="settings-err" role="alert">
                {shownError || "Couldn't load settings."}
              </div>
              <div className="settings-actions">
                <button type="button" className="settings-cancel" onClick={() => settingsStore.close()}>
                  Close
                </button>
                <button type="button" className="approve" onClick={() => void settingsStore.open()}>
                  Retry
                </button>
              </div>
            </div>
          ) : (
            <form className="settings-form" onSubmit={handleSubmit} onKeyDown={handleKeyDown} noValidate>
              <fieldset className="settings-sec" disabled={snap.loading || snap.saving}>
                <legend>You</legend>
                <div className="settings-field">
                  <label htmlFor="settings-name">Name or alias</label>
                  <input
                    id="settings-name"
                    className="field"
                    type="text"
                    autoComplete="off"
                    value={name}
                    onChange={(ev) => {
                      setLocalError(null);
                      setName(ev.target.value);
                    }}
                  />
                  <div className="settings-hint">1–3 capitalized words (letters, space, hyphen, or apostrophe).</div>
                </div>
                <div className="settings-field">
                  <label htmlFor="settings-pronouns">Pronouns</label>
                  <select
                    id="settings-pronouns"
                    className="field"
                    value={pronouns}
                    onChange={(ev) => {
                      setLocalError(null);
                      setPronouns(ev.target.value);
                    }}
                  >
                    {pronounOptions.map((option) => (
                      <option key={option} value={option}>
                        {option}
                      </option>
                    ))}
                  </select>
                </div>
              </fieldset>

              <fieldset className="settings-sec" disabled={snap.loading || snap.saving}>
                <legend>Model providers</legend>
                <div className="settings-checks">
                  {allProviders.map((kind) => (
                    <label key={kind} className="settings-check">
                      <input
                        type="checkbox"
                        checked={providerSet.has(kind)}
                        onChange={(ev) => toggleProvider(kind, ev.target.checked)}
                      />
                      <span>{PROVIDER_LABELS[kind] ?? kind}</span>
                    </label>
                  ))}
                </div>
                <div className="settings-hint">
                  Disabled providers are refused on launch. At least one provider must stay enabled.
                </div>
              </fieldset>

              {reviewData && reviewOptions.length > 0 ? (
                <fieldset className="settings-sec" disabled={snap.loading || snap.saving}>
                  <legend>Reviews</legend>
                  <div className="settings-field">
                    <label htmlFor="settings-review-model">Default model</label>
                    <select
                      id="settings-review-model"
                      className="field"
                      value={`${reviewReviewer}:${reviewModel}`}
                      onChange={(ev) => handleReviewModelChange(ev.target.value)}
                    >
                      {reviewOptions.map((opt) => {
                        const models =
                          opt.reviewer === reviewReviewer && reviewModel && !opt.models.includes(reviewModel)
                            ? [...opt.models, reviewModel]
                            : opt.models;
                        return (
                          <optgroup key={opt.reviewer} label={opt.label}>
                            {models.map((model) => (
                              <option key={`${opt.reviewer}:${model}`} value={`${opt.reviewer}:${model}`}>
                                {`${opt.label} — ${model}`}
                              </option>
                            ))}
                          </optgroup>
                        );
                      })}
                      {reviewReviewer &&
                      reviewModel &&
                      !reviewOptions.some((opt) => opt.reviewer === reviewReviewer) ? (
                        <option value={`${reviewReviewer}:${reviewModel}`}>
                          {`${reviewerLabel(reviewReviewer)} — ${reviewModel}`}
                        </option>
                      ) : null}
                    </select>
                  </div>
                  <div className="settings-field">
                    <label htmlFor="settings-review-effort">Effort</label>
                    <select
                      id="settings-review-effort"
                      className="field"
                      value={reviewEffort}
                      onChange={(ev) => handleReviewEffortChange(ev.target.value)}
                    >
                      {(reviewEffort && !effortOptions.includes(reviewEffort)
                        ? [...effortOptions, reviewEffort]
                        : effortOptions
                      ).map((effort) => (
                        <option key={effort} value={effort}>
                          {effort}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div className="settings-review-meta">
                    <div className="settings-hint">
                      {reviewAction === "clear"
                        ? `Will reset to agents.toml default (${reviewerLabel(reviewData.default.reviewer)} ${reviewData.default.model}, ${reviewData.default.effort}) on save.`
                        : reviewAction === "save"
                          ? `Will save ${reviewerLabel(reviewReviewer)} ${reviewModel} (${reviewEffort}) for reviews unless a request names a reviewer.`
                          : reviewData.source === "settings"
                            ? `Saved in Settings (overrides agents.toml default: ${reviewerLabel(reviewData.default.reviewer)} ${reviewData.default.model}, ${reviewData.default.effort}).`
                            : `Using agents.toml default (${reviewerLabel(reviewData.default.reviewer)} ${reviewData.default.model}, ${reviewData.default.effort}).`}
                    </div>
                    {reviewData.source === "settings" && reviewAction !== "clear" ? (
                      <button
                        type="button"
                        className="settings-reset"
                        onClick={handleResetReview}
                        disabled={snap.loading || snap.saving}
                      >
                        Reset to default
                      </button>
                    ) : null}
                  </div>
                </fieldset>
              ) : null}

              {shownError ? (
                <div className="settings-err" role="alert">
                  {shownError}
                </div>
              ) : null}
              {!shownError && snap.saved ? (
                <div className="settings-ok" aria-live="polite">
                  Saved.
                </div>
              ) : null}

              <div className="settings-actions">
                <button
                  type="button"
                  className="settings-cancel"
                  onClick={() => settingsStore.close()}
                  disabled={snap.saving}
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  className="approve"
                  disabled={snap.loading || snap.saving || noProviders}
                >
                  {snap.saving ? "Saving…" : "Save"}
                </button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
