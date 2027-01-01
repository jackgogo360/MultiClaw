import { useEffect, useState, useSyncExternalStore } from "react";
import { runtimeApi, type RuntimeCapabilities } from "@/lib/api";
import { preferencesStore } from "@/lib/preferences-store";

export function CapabilitiesSettings() {
  const snapshot = useSyncExternalStore(
    preferencesStore.subscribe,
    preferencesStore.getSnapshot,
    preferencesStore.getSnapshot
  );

  const [capabilities, setCapabilities] = useState<RuntimeCapabilities | null>(null);
  const [disabledMcp, setDisabledMcp] = useState<string[]>([]);
  const [disabledSkills, setDisabledSkills] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<{ kind: "success" | "danger"; message: string } | null>(null);

  const applyData = (data: RuntimeCapabilities) => {
    setCapabilities(data);
    setDisabledMcp(data.mcp_servers.filter((item) => !item.enabled).map((item) => item.name));
    setDisabledSkills(data.skills.filter((item) => !item.enabled).map((item) => item.name));
  };

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const data = await runtimeApi.capabilities();
        if (!cancelled) {
          applyData(data);
        }
      } catch (error) {
        if (!cancelled) {
          setFeedback({
            kind: "danger",
            message: error instanceof Error ? error.message : "Failed to load runtime capabilities.",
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

  const toggleMcp = (name: string) => {
    setDisabledMcp((prev) =>
      prev.includes(name) ? prev.filter((item) => item !== name) : [...prev, name]
    );
  };

  const toggleSkill = (name: string) => {
    setDisabledSkills((prev) =>
      prev.includes(name) ? prev.filter((item) => item !== name) : [...prev, name]
    );
  };

  const handleSave = async () => {
    setSaving(true);
    setFeedback(null);
    try {
      const current = snapshot.preferences;
      await preferencesStore.updatePreferences({
        default_model: current?.default_model ?? null,
        default_planning_mode: current?.default_planning_mode ?? null,
        fallback_models: current?.fallback_models ?? [],
        disabled_mcp_servers: disabledMcp,
        disabled_skills: disabledSkills,
      });
      applyData(await runtimeApi.capabilities());
      setFeedback({ kind: "success", message: "Tool & skill availability updated." });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to save capability toggles.",
      });
    } finally {
      setSaving(false);
    }
  };

  if (loading && !capabilities) {
    return <p className="text-sm text-muted-foreground">Loading runtime capabilities...</p>;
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
        <h3 className="text-sm font-medium text-foreground">MCP Servers</h3>
        {capabilities && capabilities.mcp_servers.length > 0 ? (
          <div className="space-y-2">
            {capabilities.mcp_servers.map((server) => {
              const enabled = !disabledMcp.includes(server.name);
              return (
                <label
                  key={server.name}
                  className="flex items-center justify-between rounded-lg border border-border bg-input px-3 py-2 text-sm"
                >
                  <div>
                    <div className="font-medium text-foreground">{server.name}</div>
                    <div className="text-xs text-muted-foreground">
                      Status: {server.status} · {server.tool_count} tools
                    </div>
                  </div>
                  <input
                    type="checkbox"
                    checked={enabled}
                    onChange={() => toggleMcp(server.name)}
                    aria-label={`Enable MCP server ${server.name}`}
                  />
                </label>
              );
            })}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">No MCP servers configured.</p>
        )}
      </div>

      <div className="secret-entry space-y-3">
        <h3 className="text-sm font-medium text-foreground">Skills</h3>
        {capabilities && capabilities.skills.length > 0 ? (
          <div className="space-y-2">
            {capabilities.skills.map((skill) => {
              const enabled = !disabledSkills.includes(skill.name);
              return (
                <label
                  key={skill.name}
                  className="flex items-center justify-between rounded-lg border border-border bg-input px-3 py-2 text-sm"
                >
                  <div>
                    <div className="font-medium text-foreground">{skill.name}</div>
                    {skill.description && (
                      <div className="text-xs text-muted-foreground">{skill.description}</div>
                    )}
                  </div>
                  <input
                    type="checkbox"
                    checked={enabled}
                    onChange={() => toggleSkill(skill.name)}
                    aria-label={`Enable skill ${skill.name}`}
                  />
                </label>
              );
            })}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">No skills loaded.</p>
        )}
      </div>

      {capabilities?.sandbox && (
        <div className="secret-entry space-y-2">
          <h3 className="text-sm font-medium text-foreground">Sandbox Status</h3>
          <div className="text-xs text-muted-foreground">
            Backend: <span className="text-foreground">{capabilities.sandbox.backend_name}</span> ·
            Mode: <span className="text-foreground">{capabilities.sandbox.mode}</span> ·{" "}
            <span className={capabilities.sandbox.ready ? "text-success" : "text-danger"}>
              {capabilities.sandbox.ready ? "Ready" : "Unavailable"}
            </span>
          </div>
          {capabilities.sandbox.reason && (
            <p className="text-xs text-muted-foreground">{capabilities.sandbox.reason}</p>
          )}
        </div>
      )}

      {capabilities?.computer_use && (
        <div className="secret-entry space-y-2">
          <h3 className="text-sm font-medium text-foreground">Computer Use Sandbox</h3>
          <div className="text-xs text-muted-foreground">
            Status:{" "}
            <span className={capabilities.computer_use.enabled ? "text-success" : "text-muted-foreground"}>
              {capabilities.computer_use.enabled ? "Enabled" : "Disabled"}
            </span>{" "}
            · Mode: <span className="text-foreground">{capabilities.computer_use.mode}</span> ·
            Browser:{" "}
            <span className={capabilities.computer_use.browser_ready ? "text-success" : "text-muted-foreground"}>
              {capabilities.computer_use.browser_ready ? "Ready" : "Unavailable"}
            </span>{" "}
            · Desktop:{" "}
            <span className={capabilities.computer_use.desktop_ready ? "text-success" : "text-muted-foreground"}>
              {capabilities.computer_use.desktop_enabled
                ? capabilities.computer_use.desktop_ready
                  ? "Ready"
                  : "Unavailable"
                : "Disabled"}
            </span>{" "}
            · SSRF Guard:{" "}
            <span className={capabilities.computer_use.ssrf_probe_ok ? "text-success" : "text-danger"}>
              {capabilities.computer_use.ssrf_probe_ok ? "Verified" : "Failed"}
            </span>
          </div>
          {capabilities.computer_use.vision_models.length > 0 && (
            <p className="text-xs text-muted-foreground">
              Vision models:{" "}
              <span className="text-foreground">
                {capabilities.computer_use.vision_models.join(", ")}
              </span>
            </p>
          )}
          {capabilities.computer_use.reason && (
            <p className="text-xs text-muted-foreground">{capabilities.computer_use.reason}</p>
          )}
        </div>
      )}

      <div className="flex justify-end">
        <button
          type="button"
          onClick={() => void handleSave()}
          disabled={saving}
          className="settings-action-button disabled:opacity-50"
        >
          {saving ? "Saving..." : "Save Capability Settings"}
        </button>
      </div>
    </div>
  );
}
