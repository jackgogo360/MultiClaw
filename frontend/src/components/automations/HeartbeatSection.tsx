import { useState } from "react";
import {
  heartbeatApi,
  type HeartbeatConfigResponse,
  type HeartbeatWatch,
  type HeartbeatWatchType,
} from "@/lib/api";

interface HeartbeatSectionProps {
  configData: HeartbeatConfigResponse | null;
  watches: HeartbeatWatch[];
  busy: boolean;
  setBusy: (busy: boolean) => void;
  setFeedback: (feedback: { kind: "success" | "danger"; message: string } | null) => void;
  onConfigChange: (next: HeartbeatConfigResponse) => void;
  onWatchesChange: (next: HeartbeatWatch[]) => void;
}

export function HeartbeatSection({
  configData,
  watches,
  busy,
  setBusy,
  setFeedback,
  onConfigChange,
  onWatchesChange,
}: HeartbeatSectionProps) {
  const cfg = configData?.config;
  const [enabled, setEnabled] = useState(cfg?.enabled ?? false);
  const [intervalMin, setIntervalMin] = useState(cfg?.interval_minutes ?? 60);
  const [briefEnabled, setBriefEnabled] = useState(cfg?.morning_brief_enabled ?? false);
  const [briefCron, setBriefCron] = useState(cfg?.morning_brief_cron ?? "0 8 * * *");
  const [timezone, setTimezone] = useState(cfg?.timezone ?? "UTC");
  const [quietStart, setQuietStart] = useState(cfg?.quiet_hours_start ?? "22:00");
  const [quietEnd, setQuietEnd] = useState(cfg?.quiet_hours_end ?? "08:00");
  const [quietEnabled, setQuietEnabled] = useState(
    Boolean(cfg?.quiet_hours_start && cfg?.quiet_hours_end)
  );
  const [maxNotifs, setMaxNotifs] = useState(cfg?.max_notifications_per_day ?? 5);
  const [dailyBudget, setDailyBudget] = useState(cfg?.daily_token_budget ?? 30000);

  // Watch form
  const [watchName, setWatchName] = useState("");
  const [watchType, setWatchType] = useState<HeartbeatWatchType>("url");
  const [watchTarget, setWatchTarget] = useState("");
  const [watchCriteria, setWatchCriteria] = useState("");
  const [watchInterval, setWatchInterval] = useState(cfg?.min_watch_interval_minutes ?? 60);

  const handleSaveConfig = async () => {
    setBusy(true);
    setFeedback(null);
    try {
      const updated = await heartbeatApi.updateConfig({
        enabled,
        interval_minutes: intervalMin,
        morning_brief_enabled: briefEnabled,
        morning_brief_cron: briefCron.trim() || "0 8 * * *",
        timezone: timezone.trim() || "UTC",
        clear_quiet_hours: !quietEnabled,
        ...(quietEnabled
          ? {
              quiet_hours_start: quietStart.trim(),
              quiet_hours_end: quietEnd.trim(),
            }
          : {}),
        max_notifications_per_day: maxNotifs,
        daily_token_budget: dailyBudget,
      });
      onConfigChange(updated);
      setFeedback({ kind: "success", message: "Saved Proactive Heartbeat configuration." });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to save Heartbeat config.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleRunNow = async () => {
    setBusy(true);
    setFeedback(null);
    try {
      const result = await heartbeatApi.runNow({ dry_run: false, force_check: true });
      const refreshed = await heartbeatApi.getConfig();
      onConfigChange(refreshed);
      const alertMsg =
        result.alerts.length > 0
          ? `Generated ${result.alerts.length} alert(s) (${result.tokens_used} tokens).`
          : `Check completed with status: ${result.status} (deltas=${result.deltas_count}, tokens=${result.tokens_used}).`;
      setFeedback({ kind: "success", message: alertMsg });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Heartbeat check failed.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleCreateWatch = async () => {
    setBusy(true);
    setFeedback(null);
    try {
      const created = await heartbeatApi.createWatch({
        name: watchName.trim(),
        watch_type: watchType,
        target: watchTarget.trim(),
        criteria: watchCriteria.trim(),
        interval_minutes: watchInterval,
      });
      onWatchesChange([created, ...watches]);
      setWatchName("");
      setWatchTarget("");
      setWatchCriteria("");
      setFeedback({ kind: "success", message: `Added watch "${created.name}".` });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to create watch.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleToggleWatch = async (watch: HeartbeatWatch) => {
    setBusy(true);
    setFeedback(null);
    try {
      const updated = await heartbeatApi.updateWatch(watch.watch_id, {
        enabled: !watch.enabled,
      });
      onWatchesChange(watches.map((w) => (w.watch_id === watch.watch_id ? updated : w)));
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to update watch.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteWatch = async (watchId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      await heartbeatApi.deleteWatch(watchId);
      onWatchesChange(watches.filter((w) => w.watch_id !== watchId));
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to delete watch.",
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-5">
      {cfg && !cfg.runtime_enabled && (
        <div className="rounded-lg border border-border bg-elevated/70 px-3 py-2 text-xs text-muted-foreground">
          Background Heartbeat polling is disabled in deployment settings (<code>[heartbeat].enabled = false</code>). You can still edit preferences, manage your watchlist, and run manual checks.
        </div>
      )}

      <div className="secret-entry space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-medium text-foreground">Proactive Heartbeat Settings</h3>
            {configData && (
              <p className="text-[11px] text-muted-foreground">
                Today ({configData.usage.day_utc}): {configData.usage.tokens_used} / {dailyBudget} tokens ·{" "}
                {configData.usage.notifications_sent} / {maxNotifs} alerts
              </p>
            )}
          </div>
          <label className="flex items-center gap-2 text-xs text-foreground">
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
            />
            <span>Enable Heartbeat</span>
          </label>
        </div>

        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          <label className="space-y-1 text-xs">
            <span className="text-muted-foreground">Check Interval (min)</span>
            <input
              type="number"
              min={5}
              max={1440}
              value={intervalMin}
              onChange={(e) => setIntervalMin(Number(e.target.value) || 60)}
              className="w-full rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs text-foreground"
            />
          </label>
          <label className="space-y-1 text-xs">
            <span className="text-muted-foreground">Timezone (IANA)</span>
            <input
              type="text"
              value={timezone}
              onChange={(e) => setTimezone(e.target.value)}
              placeholder="Asia/Shanghai"
              className="w-full rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs text-foreground"
            />
          </label>
          <label className="space-y-1 text-xs">
            <span className="text-muted-foreground">Daily Token Budget</span>
            <input
              type="number"
              min={1000}
              max={1000000}
              step={1000}
              value={dailyBudget}
              onChange={(e) => setDailyBudget(Number(e.target.value) || 30000)}
              className="w-full rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs text-foreground"
            />
          </label>
        </div>

        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          <div className="flex items-center gap-2 pt-4 text-xs text-foreground">
            <input
              id="hb-morning-brief"
              type="checkbox"
              checked={briefEnabled}
              onChange={(e) => setBriefEnabled(e.target.checked)}
            />
            <label htmlFor="hb-morning-brief">Enable Morning Brief</label>
          </div>
          <label className="space-y-1 text-xs">
            <span className="text-muted-foreground">Morning Brief Cron</span>
            <input
              type="text"
              value={briefCron}
              onChange={(e) => setBriefCron(e.target.value)}
              placeholder="0 8 * * *"
              className="w-full rounded-lg border border-border bg-input px-2.5 py-1.5 font-mono text-xs text-foreground"
            />
          </label>
          <label className="space-y-1 text-xs">
            <span className="text-muted-foreground">Max Alerts / Day</span>
            <input
              type="number"
              min={1}
              max={50}
              value={maxNotifs}
              onChange={(e) => setMaxNotifs(Number(e.target.value) || 5)}
              className="w-full rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs text-foreground"
            />
          </label>
        </div>

        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          <div className="flex items-center gap-2 pt-4 text-xs text-foreground">
            <input
              id="hb-quiet-hours"
              type="checkbox"
              checked={quietEnabled}
              onChange={(e) => setQuietEnabled(e.target.checked)}
            />
            <label htmlFor="hb-quiet-hours">Quiet Hours</label>
          </div>
          <label className="space-y-1 text-xs">
            <span className="text-muted-foreground">Quiet Start (HH:MM)</span>
            <input
              type="text"
              disabled={!quietEnabled}
              value={quietStart}
              onChange={(e) => setQuietStart(e.target.value)}
              placeholder="22:00"
              className="w-full rounded-lg border border-border bg-input px-2.5 py-1.5 font-mono text-xs text-foreground disabled:opacity-50"
            />
          </label>
          <label className="space-y-1 text-xs">
            <span className="text-muted-foreground">Quiet End (HH:MM)</span>
            <input
              type="text"
              disabled={!quietEnabled}
              value={quietEnd}
              onChange={(e) => setQuietEnd(e.target.value)}
              placeholder="08:00"
              className="w-full rounded-lg border border-border bg-input px-2.5 py-1.5 font-mono text-xs text-foreground disabled:opacity-50"
            />
          </label>
        </div>

        <div className="flex flex-wrap justify-end gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleRunNow()}
            className="rounded-lg border border-border px-3 py-1.5 text-xs font-medium text-foreground hover:bg-elevated disabled:opacity-50"
          >
            Run Check Now
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleSaveConfig()}
            className="settings-action-button disabled:opacity-50"
          >
            Save Heartbeat Settings
          </button>
        </div>
      </div>

      <div className="secret-entry space-y-3">
        <h3 className="text-sm font-medium text-foreground">Watchlist (Web URL &amp; Topic Monitor)</h3>
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          <input
            type="text"
            aria-label="Watch name"
            value={watchName}
            onChange={(e) => setWatchName(e.target.value)}
            placeholder="Competitor Changelog"
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
          />
          <select
            aria-label="Watch type"
            value={watchType}
            onChange={(e) => setWatchType(e.target.value as HeartbeatWatchType)}
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
          >
            <option value="url">Webpage URL Diff</option>
            <option value="topic">Search Topic Monitor</option>
          </select>
          <input
            type="number"
            aria-label="Watch interval minutes"
            min={cfg?.min_watch_interval_minutes ?? 30}
            max={1440}
            value={watchInterval}
            onChange={(e) => setWatchInterval(Number(e.target.value) || 60)}
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
          />
        </div>
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <input
            type="text"
            aria-label="Watch target"
            value={watchTarget}
            onChange={(e) => setWatchTarget(e.target.value)}
            placeholder={watchType === "url" ? "https://example.com/releases" : "OpenAI Agents SDK release"}
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
          />
          <input
            type="text"
            aria-label="Watch criteria"
            value={watchCriteria}
            onChange={(e) => setWatchCriteria(e.target.value)}
            placeholder="Notify on new major releases or breaking changes"
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
          />
        </div>
        <div className="flex justify-end">
          <button
            type="button"
            disabled={busy || !watchName.trim() || !watchTarget.trim()}
            onClick={() => void handleCreateWatch()}
            className="settings-action-button disabled:opacity-50"
          >
            Add Watch
          </button>
        </div>

        {watches.length === 0 ? (
          <p className="text-xs text-muted-foreground">No active watches configured yet.</p>
        ) : (
          <div className="space-y-2">
            {watches.map((w) => (
              <div
                key={w.watch_id}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-input p-3 text-xs"
              >
                <div className="min-w-0 space-y-0.5">
                  <div className="flex items-center gap-2">
                    <span className="font-medium text-foreground">{w.name}</span>
                    <span className="rounded bg-elevated px-1.5 py-0.5 text-[11px] uppercase text-muted-foreground">
                      {w.watch_type} · {w.interval_minutes}m
                    </span>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[11px] ${
                        w.enabled ? "bg-success/20 text-success" : "bg-elevated text-muted-foreground"
                      }`}
                    >
                      {w.enabled ? "active" : "muted"}
                    </span>
                  </div>
                  <div className="truncate font-mono text-[11px] text-muted-foreground">{w.target}</div>
                  {w.criteria && <div className="text-[11px] text-muted-foreground">{w.criteria}</div>}
                </div>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleToggleWatch(w)}
                    className="rounded border border-border px-2 py-1 text-[11px] text-foreground hover:bg-elevated"
                  >
                    {w.enabled ? "Mute" : "Resume"}
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleDeleteWatch(w.watch_id)}
                    className="secret-danger-button"
                  >
                    Delete
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
