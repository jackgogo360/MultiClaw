import { useEffect, useState, useSyncExternalStore } from "react";
import type { PlanningMode } from "@/lib/api";
import { preferencesStore } from "@/lib/preferences-store";

export function ModelSettings() {
  const snapshot = useSyncExternalStore(
    preferencesStore.subscribe,
    preferencesStore.getSnapshot,
    preferencesStore.getSnapshot
  );

  const [defaultModelDraft, setDefaultModelDraft] = useState<string | null>(null);
  const [defaultPlanningDraft, setDefaultPlanningDraft] = useState<PlanningMode | null>(null);
  const [fallbacksDraft, setFallbacksDraft] = useState<string[] | null>(null);
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<{ kind: "success" | "danger"; message: string } | null>(null);

  useEffect(() => {
    if (!snapshot.loaded && !snapshot.loading) {
      void preferencesStore.refresh();
    }
  }, [snapshot.loaded, snapshot.loading]);

  const defaultModel =
    defaultModelDraft ?? snapshot.preferences?.default_model ?? snapshot.defaultModel ?? "";
  const defaultPlanning =
    defaultPlanningDraft ?? snapshot.preferences?.default_planning_mode ?? "auto";
  const fallbacks = fallbacksDraft ?? snapshot.preferences?.fallback_models ?? [];

  const toggleFallback = (modelId: string) => {
    setFallbacksDraft((prev) => {
      const current = prev ?? snapshot.preferences?.fallback_models ?? [];
      return current.includes(modelId)
        ? current.filter((item) => item !== modelId)
        : [...current, modelId];
    });
  };

  const handleSave = async () => {
    setSaving(true);
    setFeedback(null);
    try {
      const current = snapshot.preferences;
      await preferencesStore.updatePreferences({
        default_model: defaultModel || null,
        default_planning_mode: defaultPlanning,
        fallback_models: fallbacks.filter((item) => item !== defaultModel),
        disabled_mcp_servers: current?.disabled_mcp_servers ?? [],
        disabled_skills: current?.disabled_skills ?? [],
      });
      setDefaultModelDraft(null);
      setDefaultPlanningDraft(null);
      setFallbacksDraft(null);
      setFeedback({ kind: "success", message: "Model & routing preferences saved." });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to save model preferences.",
      });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-5">
      {feedback && (
        <div
          className={`settings-feedback ${
            feedback.kind === "success" ? "settings-feedback--success" : "settings-feedback--danger"
          }`}
        >
          <span>{feedback.message}</span>
        </div>
      )}

      <div className="secret-entry space-y-3">
        <div>
          <h3 className="text-sm font-medium text-foreground">Default Model</h3>
          <p className="text-xs text-muted-foreground">
            Choose the primary model used for new turns unless overridden in the composer.
          </p>
        </div>
        <select
          aria-label="Default Model"
          value={defaultModel}
          onChange={(event) => setDefaultModelDraft(event.target.value)}
          className="w-full rounded-lg border border-border bg-input px-3 py-2 text-sm text-foreground outline-none focus:border-accent"
        >
          {snapshot.models.map((item) => (
            <option key={item.id} value={item.id}>
              {item.id} ({item.provider}) {item.available ? "" : "— key not configured"}
            </option>
          ))}
        </select>
      </div>

      <div className="secret-entry space-y-3">
        <div>
          <h3 className="text-sm font-medium text-foreground">Default Planning Mode</h3>
          <p className="text-xs text-muted-foreground">
            Control whether requests automatically plan multi-step work or run directly.
          </p>
        </div>
        <select
          aria-label="Default Planning Mode"
          value={defaultPlanning}
          onChange={(event) => setDefaultPlanningDraft(event.target.value as PlanningMode)}
          className="w-full rounded-lg border border-border bg-input px-3 py-2 text-sm text-foreground outline-none focus:border-accent"
        >
          <option value="auto">Auto (classify complex tasks)</option>
          <option value="always">Always generate a plan</option>
          <option value="never">Never plan (direct execution)</option>
        </select>
      </div>

      <div className="secret-entry space-y-3">
        <div>
          <h3 className="text-sm font-medium text-foreground">Fallback Models</h3>
          <p className="text-xs text-muted-foreground">
            Tried in order when the primary model fails before streaming any tokens.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          {snapshot.models
            .filter((item) => item.id !== defaultModel)
            .map((item) => {
              const selected = fallbacks.includes(item.id);
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => toggleFallback(item.id)}
                  className={`rounded-full px-3 py-1 text-xs transition-colors ${
                    selected
                      ? "bg-accent text-background"
                      : "border border-border text-muted-foreground hover:border-accent hover:text-accent"
                  }`}
                >
                  {item.id}
                </button>
              );
            })}
          {snapshot.models.filter((item) => item.id !== defaultModel).length === 0 && (
            <span className="text-xs text-muted-foreground">
              No secondary models configured.
            </span>
          )}
        </div>
      </div>

      <div className="flex justify-end">
        <button
          type="button"
          onClick={() => void handleSave()}
          disabled={saving || snapshot.models.length === 0}
          className="settings-action-button disabled:opacity-50"
        >
          {saving ? "Saving..." : "Save Model Preferences"}
        </button>
      </div>
    </div>
  );
}
