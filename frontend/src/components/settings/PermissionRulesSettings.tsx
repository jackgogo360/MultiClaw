import { useEffect, useState } from "react";
import { permissionRuleApi, type PermissionRule } from "@/lib/api";

export function PermissionRulesSettings() {
  const [rules, setRules] = useState<PermissionRule[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ kind: "success" | "danger"; message: string } | null>(null);

  const [toolName, setToolName] = useState("shell");
  const [effect, setEffect] = useState<"allow" | "deny" | "ask">("allow");
  const [priority, setPriority] = useState(100);
  const [patternJson, setPatternJson] = useState('{"executable":"pytest"}');

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const res = await permissionRuleApi.list();
        if (!cancelled) {
          setRules(res.rules);
        }
      } catch (error) {
        if (!cancelled) {
          setFeedback({
            kind: "danger",
            message: error instanceof Error ? error.message : "Failed to load permission rules.",
          });
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const handleCreate = async () => {
    setBusy(true);
    setFeedback(null);
    let parsed: Record<string, unknown> = {};
    try {
      const raw = patternJson.trim();
      if (raw) {
        const obj = JSON.parse(raw) as unknown;
        if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
          throw new Error("Pattern must be a JSON object.");
        }
        parsed = obj as Record<string, unknown>;
      }
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Invalid pattern JSON.",
      });
      setBusy(false);
      return;
    }

    try {
      const created = await permissionRuleApi.create({
        tool_name: toolName.trim(),
        effect,
        priority: Number(priority) || 100,
        pattern: parsed,
      });
      setRules((prev) => [created, ...prev]);
      setFeedback({ kind: "success", message: `Added ${created.effect} rule for ${created.tool_name}.` });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to create rule.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async (ruleId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      await permissionRuleApi.delete(ruleId);
      setRules((prev) => prev.filter((rule) => rule.rule_id !== ruleId));
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to delete rule.",
      });
    } finally {
      setBusy(false);
    }
  };

  if (loading && rules.length === 0) {
    return <p className="text-sm text-muted-foreground">Loading permission rules...</p>;
  }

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
          <h3 className="text-sm font-medium text-foreground">Declarative Permission Rules</h3>
          <p className="text-xs text-muted-foreground">
            Auto-allow, prompt, or deny tool calls matching safe patterns. Protected files (.git, .env*) and external paths always enforce safety checks.
          </p>
        </div>

        <div className="grid grid-cols-1 gap-2 sm:grid-cols-4">
          <input
            type="text"
            aria-label="Rule tool name"
            value={toolName}
            onChange={(e) => setToolName(e.target.value)}
            placeholder="Tool (shell, web_fetch, write_file)"
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
          />
          <select
            aria-label="Rule effect"
            value={effect}
            onChange={(e) => setEffect(e.target.value as "allow" | "deny" | "ask")}
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
          >
            <option value="allow">Allow</option>
            <option value="ask">Ask</option>
            <option value="deny">Deny</option>
          </select>
          <input
            type="number"
            aria-label="Rule priority"
            value={priority}
            onChange={(e) => setPriority(Number(e.target.value))}
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
          />
          <button
            type="button"
            onClick={() => void handleCreate()}
            disabled={busy || !toolName.trim()}
            className="settings-action-button disabled:opacity-50"
          >
            Add Rule
          </button>
        </div>

        <input
          type="text"
          aria-label="Rule pattern JSON"
          value={patternJson}
          onChange={(e) => setPatternJson(e.target.value)}
          placeholder='{"executable":"pytest"} or {"domain":"*.github.com"} or {"path_glob":"docs/*"}'
          className="w-full rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
        />

        {rules.length > 0 ? (
          <div className="space-y-2">
            {rules.map((rule) => (
              <div
                key={rule.rule_id}
                className="flex items-center justify-between gap-3 rounded-lg border border-border bg-input px-3 py-2 text-xs"
              >
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium text-foreground">{rule.tool_name}</span>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[11px] ${
                        rule.effect === "deny"
                          ? "bg-danger/20 text-danger"
                          : rule.effect === "allow"
                            ? "bg-success/20 text-success"
                            : "bg-elevated text-accent"
                      }`}
                    >
                      {rule.effect}
                    </span>
                    <span className="text-[11px] text-muted-foreground">
                      priority {rule.priority} · {rule.scope}
                    </span>
                  </div>
                  <div className="truncate font-mono text-[11px] text-muted-foreground">
                    {JSON.stringify(rule.pattern)}
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => void handleDelete(rule.rule_id)}
                  disabled={busy}
                  className="secret-danger-button shrink-0"
                >
                  Delete
                </button>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">No permission rules configured yet.</p>
        )}
      </div>
    </div>
  );
}
