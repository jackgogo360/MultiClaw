import { useEffect, useState, useSyncExternalStore } from "react";
import { promptTemplatesApi, workspaceApi, type WorkspaceRule } from "@/lib/api";
import { preferencesStore } from "@/lib/preferences-store";

export function InstructionsSettings() {
  const snapshot = useSyncExternalStore(
    preferencesStore.subscribe,
    preferencesStore.getSnapshot,
    preferencesStore.getSnapshot
  );

  const [instructionsDraft, setInstructionsDraft] = useState<string | null>(null);
  const [savingInstructions, setSavingInstructions] = useState(false);

  const [rules, setRules] = useState<WorkspaceRule[]>([]);
  const [rulesLoading, setRulesLoading] = useState(true);

  const [tplName, setTplName] = useState("");
  const [tplTitle, setTplTitle] = useState("");
  const [tplDescription, setTplDescription] = useState("");
  const [tplContent, setTplContent] = useState("");
  const [tplBusy, setTplBusy] = useState(false);

  const [feedback, setFeedback] = useState<{ kind: "success" | "danger"; message: string } | null>(null);

  useEffect(() => {
    if (!snapshot.loaded && !snapshot.loading) {
      void preferencesStore.refresh();
    }
  }, [snapshot.loaded, snapshot.loading]);

  const loadRules = async () => {
    setRulesLoading(true);
    try {
      const res = await workspaceApi.listRules();
      setRules(res.rules);
    } catch {
      setRules([]);
    } finally {
      setRulesLoading(false);
    }
  };

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const res = await workspaceApi.listRules();
        if (!cancelled) {
          setRules(res.rules);
        }
      } catch {
        if (!cancelled) {
          setRules([]);
        }
      } finally {
        if (!cancelled) {
          setRulesLoading(false);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const instructions = instructionsDraft ?? snapshot.preferences?.custom_instructions ?? "";
  const templates = snapshot.preferences?.prompt_templates ?? [];

  const handleSaveInstructions = async () => {
    setSavingInstructions(true);
    setFeedback(null);
    try {
      const current = snapshot.preferences;
      const trimmed = instructions.trim();
      await preferencesStore.updatePreferences({
        default_model: current?.default_model ?? null,
        default_planning_mode: current?.default_planning_mode ?? null,
        fallback_models: current?.fallback_models ?? [],
        disabled_mcp_servers: current?.disabled_mcp_servers ?? [],
        disabled_skills: current?.disabled_skills ?? [],
        custom_instructions: trimmed ? trimmed : null,
      });
      setInstructionsDraft(null);
      setFeedback({ kind: "success", message: "Custom instructions saved." });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to save custom instructions.",
      });
    } finally {
      setSavingInstructions(false);
    }
  };

  const handleCreateTemplate = async () => {
    if (!tplName.trim() || !tplContent.trim()) return;
    setTplBusy(true);
    setFeedback(null);
    try {
      const created = await promptTemplatesApi.create({
        name: tplName.trim(),
        title: tplTitle.trim() || tplName.trim(),
        description: tplDescription.trim(),
        content: tplContent,
      });
      await preferencesStore.refresh();
      setTplName("");
      setTplTitle("");
      setTplDescription("");
      setTplContent("");
      setFeedback({ kind: "success", message: `Created template /${created.name}.` });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to create prompt template.",
      });
    } finally {
      setTplBusy(false);
    }
  };

  const handleDeleteTemplate = async (templateId: string, name: string) => {
    setTplBusy(true);
    setFeedback(null);
    try {
      await promptTemplatesApi.del(templateId);
      await preferencesStore.refresh();
      setFeedback({ kind: "success", message: `Deleted template /${name}.` });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to delete prompt template.",
      });
    } finally {
      setTplBusy(false);
    }
  };

  return (
    <div className="space-y-6">
      {feedback && (
        <div
          role="status"
          className={`rounded-lg border px-3 py-2 text-xs ${
            feedback.kind === "success"
              ? "border-accent/40 bg-accent/10 text-accent"
              : "border-red-500/40 bg-red-500/10 text-red-400"
          }`}
        >
          {feedback.message}
        </div>
      )}

      <div className="space-y-3 rounded-xl border border-border bg-surface p-4">
        <div>
          <h3 className="text-sm font-medium text-foreground">Custom System Instructions</h3>
          <p className="text-xs text-muted-foreground">
            Persistent guidelines injected into the system prompt for all conversations in this workspace (up to 4,000 characters).
          </p>
        </div>

        <textarea
          aria-label="Custom instructions"
          value={instructions}
          onChange={(e) => setInstructionsDraft(e.target.value)}
          rows={5}
          maxLength={4000}
          placeholder="e.g. Always reply in concise bullet points, prefer pytest fixtures over mocks, and verify edge cases."
          className="w-full rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground focus:border-accent focus:outline-none"
        />

        <div className="flex items-center justify-between gap-2">
          <span className="text-[11px] text-muted-foreground">{instructions.length} / 4000 chars</span>
          <div className="flex items-center gap-2">
            {instructions.trim().length > 0 && (
              <button
                type="button"
                onClick={() => setInstructionsDraft("")}
                disabled={savingInstructions}
                className="rounded-lg border border-border px-3 py-1.5 text-xs text-muted-foreground hover:text-foreground"
              >
                Clear
              </button>
            )}
            <button
              type="button"
              onClick={() => void handleSaveInstructions()}
              disabled={savingInstructions}
              className="settings-action-button disabled:opacity-50"
            >
              {savingInstructions ? "Saving..." : "Save Instructions"}
            </button>
          </div>
        </div>
      </div>

      <div className="space-y-3 rounded-xl border border-border bg-surface p-4">
        <div className="flex items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-medium text-foreground">Prompt Templates (/slash)</h3>
            <p className="text-xs text-muted-foreground">
              Save reusable prompt snippets that appear when typing / in the chat composer.
            </p>
          </div>
          <span className="text-[11px] text-muted-foreground">{templates.length} / 30</span>
        </div>

        <div className="grid gap-2 sm:grid-cols-2">
          <input
            type="text"
            aria-label="Template name"
            value={tplName}
            onChange={(e) => setTplName(e.target.value)}
            placeholder="Slash name (e.g. review)"
            className="rounded-lg border border-border bg-input px-3 py-1.5 text-xs text-foreground"
          />
          <input
            type="text"
            aria-label="Template title"
            value={tplTitle}
            onChange={(e) => setTplTitle(e.target.value)}
            placeholder="Title (e.g. Code Review)"
            className="rounded-lg border border-border bg-input px-3 py-1.5 text-xs text-foreground"
          />
        </div>
        <input
          type="text"
          aria-label="Template description"
          value={tplDescription}
          onChange={(e) => setTplDescription(e.target.value)}
          placeholder="Optional short description"
          className="w-full rounded-lg border border-border bg-input px-3 py-1.5 text-xs text-foreground"
        />
        <textarea
          aria-label="Template content"
          value={tplContent}
          onChange={(e) => setTplContent(e.target.value)}
          rows={3}
          placeholder="Prompt template body inserted into the composer..."
          className="w-full rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
        />
        <div className="flex justify-end">
          <button
            type="button"
            onClick={() => void handleCreateTemplate()}
            disabled={tplBusy || !tplName.trim() || !tplContent.trim()}
            className="settings-action-button disabled:opacity-50"
          >
            Create Template
          </button>
        </div>

        {templates.length > 0 && (
          <div className="space-y-2 border-t border-border pt-3">
            {templates.map((tpl) => (
              <div
                key={tpl.id}
                className="flex items-start justify-between gap-3 rounded-lg border border-border bg-input p-2.5 text-xs"
              >
                <div className="min-w-0 flex-1 space-y-1">
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-accent">/{tpl.name}</span>
                    {tpl.title && tpl.title !== tpl.name && (
                      <span className="font-medium text-foreground">{tpl.title}</span>
                    )}
                    {tpl.description && (
                      <span className="truncate text-[11px] text-muted-foreground">{tpl.description}</span>
                    )}
                  </div>
                  <p className="line-clamp-2 whitespace-pre-wrap text-[11px] text-muted-foreground">
                    {tpl.content}
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => void handleDeleteTemplate(tpl.id, tpl.name)}
                  disabled={tplBusy}
                  className="secret-danger-button shrink-0"
                >
                  Delete
                </button>
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="space-y-3 rounded-xl border border-border bg-surface p-4">
        <div className="flex items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-medium text-foreground">Workspace Rules (AGENTS.md / CLAUDE.md)</h3>
            <p className="text-xs text-muted-foreground">
              Read-only project instruction files automatically injected into agent runs.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadRules()}
            disabled={rulesLoading}
            className="rounded-lg border border-border px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
          >
            {rulesLoading ? "Refreshing..." : "Refresh"}
          </button>
        </div>

        {rulesLoading ? (
          <div className="text-xs text-muted-foreground">Scanning workspace rules...</div>
        ) : rules.length === 0 ? (
          <div className="text-xs text-muted-foreground">
            No AGENTS.md or CLAUDE.md files found in this workspace.
          </div>
        ) : (
          <div className="space-y-2">
            {rules.map((rule) => (
              <div key={rule.path} className="space-y-1.5 rounded-lg border border-border bg-input p-3">
                <div className="flex items-center justify-between text-xs">
                  <span className="font-mono font-medium text-foreground">{rule.path}</span>
                  <span className="text-[11px] text-muted-foreground">{rule.bytes} B</span>
                </div>
                <pre className="max-h-48 overflow-y-auto whitespace-pre-wrap text-[11px] text-muted-foreground">
                  {rule.content}
                </pre>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
