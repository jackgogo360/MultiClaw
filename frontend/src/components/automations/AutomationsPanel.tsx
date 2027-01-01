import { useEffect, useState } from "react";
import {
  channelApi,
  heartbeatApi,
  imApi,
  triggerApi,
  webhookApi,
  type ChannelEventType,
  type ChannelType,
  type HeartbeatConfigResponse,
  type HeartbeatWatch,
  type IMBinding,
  type IMGateway,
  type IMPlatform,
  type NotificationChannel,
  type ScheduledTrigger,
  type TriggerDelivery,
  type WebhookTrigger,
} from "@/lib/api";
import {
  ActivityIcon,
  BellIcon,
  ClockIcon,
  MessageIcon,
  WebhookIcon,
  XIcon,
} from "@/components/ui/Icons";
import { HeartbeatSection } from "@/components/automations/HeartbeatSection";
import { IMGatewaysSection } from "@/components/automations/IMGatewaysSection";

interface AutomationsPanelProps {
  open: boolean;
  onClose: () => void;
}

type AutomationsTab = "triggers" | "webhooks" | "channels" | "im" | "heartbeat";

const EVENT_OPTIONS: ChannelEventType[] = [
  "completed",
  "failed",
  "awaiting_user",
  "proactive_brief",
  "proactive_alert",
];

export function AutomationsPanel({ open, onClose }: AutomationsPanelProps) {
  if (!open) return null;
  return <AutomationsDialog onClose={onClose} />;
}

function AutomationsDialog({ onClose }: { onClose: () => void }) {
  const [tab, setTab] = useState<AutomationsTab>("triggers");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ kind: "success" | "danger"; message: string } | null>(
    null
  );

  const [triggers, setTriggers] = useState<ScheduledTrigger[]>([]);
  const [webhooks, setWebhooks] = useState<WebhookTrigger[]>([]);
  const [channels, setChannels] = useState<NotificationChannel[]>([]);
  const [imEnabled, setImEnabled] = useState(false);
  const [imPlatforms, setImPlatforms] = useState<IMPlatform[]>(["feishu", "wecom", "slack"]);
  const [imGateways, setImGateways] = useState<IMGateway[]>([]);
  const [imBindings, setImBindings] = useState<IMBinding[]>([]);
  const [heartbeatConfig, setHeartbeatConfig] = useState<HeartbeatConfigResponse | null>(null);
  const [heartbeatWatches, setHeartbeatWatches] = useState<HeartbeatWatch[]>([]);

  // Trigger form
  const [trigName, setTrigName] = useState("");
  const [trigType, setTrigType] = useState<"cron" | "one_off">("cron");
  const [trigCron, setTrigCron] = useState("0 9 * * 1-5");
  const [trigTz, setTrigTz] = useState("UTC");
  const [trigFireAt, setTrigFireAt] = useState("");
  const [trigPlanning, setTrigPlanning] = useState<"auto" | "never" | "always">("auto");
  const [trigPrompt, setTrigPrompt] = useState("");
  const [selectedTriggerId, setSelectedTriggerId] = useState<string | null>(null);
  const [deliveries, setDeliveries] = useState<TriggerDelivery[]>([]);

  // Webhook form
  const [hookName, setHookName] = useState("");
  const [hookPlanning, setHookPlanning] = useState<"auto" | "never" | "always">("auto");
  const [hookPrompt, setHookPrompt] = useState("Analyze webhook event:\n{{payload}}");
  const [revealedSecret, setRevealedSecret] = useState<{
    name: string;
    endpointPath: string;
    secret: string;
  } | null>(null);

  // Channel form
  const [chanName, setChanName] = useState("");
  const [chanType, setChanType] = useState<ChannelType>("slack");
  const [chanUrl, setChanUrl] = useState("");
  const [chanSecret, setChanSecret] = useState("");
  const [chanEvents, setChanEvents] = useState<ChannelEventType[]>([
    "completed",
    "failed",
    "awaiting_user",
  ]);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const [tRes, wRes, cRes, imRes, bRes, hbCfgRes, hbWatchRes] = await Promise.all([
          triggerApi.list(),
          webhookApi.list(),
          channelApi.list(),
          imApi.listGateways().catch(() => null),
          imApi.listBindings().catch(() => null),
          heartbeatApi.getConfig().catch(() => null),
          heartbeatApi.listWatches().catch(() => null),
        ]);
        if (!cancelled) {
          setTriggers(tRes.triggers);
          setWebhooks(wRes.webhooks);
          setChannels(cRes.channels);
          if (imRes) {
            setImEnabled(imRes.enabled);
            setImPlatforms(imRes.allowed_platforms);
            setImGateways(imRes.gateways);
          }
          if (bRes) {
            setImBindings(bRes);
          }
          if (hbCfgRes) {
            setHeartbeatConfig(hbCfgRes);
          }
          if (hbWatchRes) {
            setHeartbeatWatches(hbWatchRes.watches);
          }
        }
      } catch (err) {
        if (!cancelled) {
          setFeedback({
            kind: "danger",
            message: err instanceof Error ? err.message : "Failed to load automations.",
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

  const handleCreateTrigger = async () => {
    setBusy(true);
    setFeedback(null);
    try {
      let fireAtMs: number | null = null;
      if (trigType === "one_off") {
        const parsed = trigFireAt ? Date.parse(trigFireAt) : NaN;
        if (!Number.isFinite(parsed) || parsed <= 0) {
          throw new Error("Please select a valid date/time for one-off execution.");
        }
        fireAtMs = parsed;
      }
      const created = await triggerApi.create({
        name: trigName.trim(),
        schedule_type: trigType,
        cron_expr: trigType === "cron" ? trigCron.trim() : null,
        timezone: trigTz.trim() || "UTC",
        fire_at_ms: fireAtMs,
        planning_mode: trigPlanning,
        prompt_template: trigPrompt.trim(),
      });
      setTriggers((prev) => [created, ...prev]);
      setTrigName("");
      setTrigPrompt("");
      setFeedback({ kind: "success", message: `Created scheduled trigger "${created.name}".` });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to create trigger.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleToggleTrigger = async (trigger: ScheduledTrigger) => {
    setBusy(true);
    setFeedback(null);
    try {
      const updated = await triggerApi.update(trigger.trigger_id, { enabled: !trigger.enabled });
      setTriggers((prev) =>
        prev.map((item) => (item.trigger_id === trigger.trigger_id ? updated : item))
      );
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to update trigger.",
      });
    } finally {
      setBusy(false);
    }
  };

  const [editingTriggerId, setEditingTriggerId] = useState<string | null>(null);
  const [editTrigName, setEditTrigName] = useState("");
  const [editTrigCron, setEditTrigCron] = useState("");
  const [editTrigTz, setEditTrigTz] = useState("UTC");
  const [editTrigPrompt, setEditTrigPrompt] = useState("");

  const startEditingTrigger = (trig: ScheduledTrigger) => {
    setEditingTriggerId(trig.trigger_id);
    setEditTrigName(trig.name);
    setEditTrigCron(trig.cron_expr ?? "");
    setEditTrigTz(trig.timezone || "UTC");
    setEditTrigPrompt(trig.prompt_template);
  };

  const handleSaveTriggerEdit = async (trig: ScheduledTrigger) => {
    setBusy(true);
    setFeedback(null);
    try {
      const updated = await triggerApi.update(trig.trigger_id, {
        name: editTrigName.trim(),
        ...(trig.schedule_type === "cron" ? { cron_expr: editTrigCron.trim(), timezone: editTrigTz.trim() || "UTC" } : {}),
        prompt_template: editTrigPrompt.trim(),
      });
      setTriggers((prev) =>
        prev.map((item) => (item.trigger_id === trig.trigger_id ? updated : item))
      );
      setEditingTriggerId(null);
      setFeedback({ kind: "success", message: `Updated trigger "${updated.name}".` });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to update trigger.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteTrigger = async (triggerId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      await triggerApi.delete(triggerId);
      setTriggers((prev) => prev.filter((item) => item.trigger_id !== triggerId));
      if (selectedTriggerId === triggerId) {
        setSelectedTriggerId(null);
        setDeliveries([]);
      }
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to delete trigger.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleLoadDeliveries = async (triggerId: string) => {
    if (selectedTriggerId === triggerId) {
      setSelectedTriggerId(null);
      setDeliveries([]);
      return;
    }
    setBusy(true);
    try {
      const res = await triggerApi.listDeliveries(triggerId, 20);
      setSelectedTriggerId(triggerId);
      setDeliveries(res.deliveries);
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to load deliveries.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleCreateWebhook = async () => {
    setBusy(true);
    setFeedback(null);
    try {
      const created = await webhookApi.create({
        name: hookName.trim(),
        prompt_template: hookPrompt.trim(),
        planning_mode: hookPlanning,
      });
      setWebhooks((prev) => [created, ...prev]);
      setHookName("");
      if (created.secret) {
        setRevealedSecret({
          name: created.name,
          endpointPath: created.endpoint_path,
          secret: created.secret,
        });
      }
      setFeedback({ kind: "success", message: `Created webhook "${created.name}".` });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to create webhook.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleRotateWebhookSecret = async (webhook: WebhookTrigger) => {
    setBusy(true);
    setFeedback(null);
    try {
      const updated = await webhookApi.rotateSecret(webhook.webhook_id);
      setWebhooks((prev) =>
        prev.map((item) => (item.webhook_id === webhook.webhook_id ? updated : item))
      );
      if (updated.secret) {
        setRevealedSecret({
          name: updated.name,
          endpointPath: updated.endpoint_path,
          secret: updated.secret,
        });
      }
      setFeedback({ kind: "success", message: `Rotated HMAC secret for "${updated.name}".` });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to rotate webhook secret.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleToggleWebhook = async (webhook: WebhookTrigger) => {
    setBusy(true);
    setFeedback(null);
    try {
      const updated = await webhookApi.update(webhook.webhook_id, { enabled: !webhook.enabled });
      setWebhooks((prev) =>
        prev.map((item) => (item.webhook_id === webhook.webhook_id ? updated : item))
      );
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to update webhook.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteWebhook = async (webhookId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      await webhookApi.delete(webhookId);
      setWebhooks((prev) => prev.filter((item) => item.webhook_id !== webhookId));
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to delete webhook.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleToggleEvent = (event: ChannelEventType) => {
    setChanEvents((prev) =>
      prev.includes(event) ? prev.filter((item) => item !== event) : [...prev, event]
    );
  };

  const handleCreateChannel = async () => {
    setBusy(true);
    setFeedback(null);
    try {
      const created = await channelApi.create({
        name: chanName.trim(),
        channel_type: chanType,
        url: chanUrl.trim(),
        signing_secret: chanSecret.trim(),
        events: chanEvents.length > 0 ? chanEvents : ["completed"],
      });
      setChannels((prev) => [created, ...prev]);
      setChanName("");
      setChanUrl("");
      setChanSecret("");
      setFeedback({ kind: "success", message: `Added notification channel "${created.name}".` });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to create notification channel.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleTestChannel = async (channelId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      const res = await channelApi.test(channelId);
      const first = res.results[0];
      const ok = Boolean(first?.ok);
      setFeedback({
        kind: ok ? "success" : "danger",
        message: ok
          ? "Test notification delivered successfully."
          : `Test notification failed (${String(first?.error ?? first?.status_code ?? "unknown error")}).`,
      });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to send test notification.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteChannel = async (channelId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      await channelApi.delete(channelId);
      setChannels((prev) => prev.filter((item) => item.channel_id !== channelId));
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to delete notification channel.",
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-4 backdrop-blur-sm"
      role="dialog"
      aria-label="Automations"
    >
      <div className="settings-panel automations-panel flex max-h-[88vh] w-full max-w-4xl flex-col overflow-hidden">
        <div className="flex shrink-0 items-center justify-between border-b border-border px-6 py-4">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl border border-accent/35 bg-accent/12 text-accent">
              <ClockIcon size={17} />
            </div>
            <div>
              <h2 className="text-base font-semibold text-foreground">Automations &amp; Channels</h2>
              <p className="text-xs text-muted-foreground">
                Schedule recurring agent runs, expose HMAC-signed webhooks, and push run alerts.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-input px-3 py-1.5 text-xs font-medium text-muted-foreground transition-colors hover:border-accent/55 hover:text-foreground"
          >
            <XIcon size={13} />
            Close
          </button>
        </div>

        <div className="flex flex-wrap gap-1.5 border-b border-border bg-background/45 px-6 py-2.5">
          <button
            type="button"
            onClick={() => setTab("triggers")}
            className={`settings-nav-item ${tab === "triggers" ? "is-active" : ""}`}
          >
            <ClockIcon size={14} />
            <span>Scheduled Triggers</span>
          </button>
          <button
            type="button"
            onClick={() => setTab("webhooks")}
            className={`settings-nav-item ${tab === "webhooks" ? "is-active" : ""}`}
          >
            <WebhookIcon size={14} />
            <span>Webhooks</span>
          </button>
          <button
            type="button"
            onClick={() => setTab("channels")}
            className={`settings-nav-item ${tab === "channels" ? "is-active" : ""}`}
          >
            <BellIcon size={14} />
            <span>Notification Channels</span>
          </button>
          <button
            type="button"
            onClick={() => setTab("im")}
            className={`settings-nav-item ${tab === "im" ? "is-active" : ""}`}
          >
            <MessageIcon size={14} />
            <span>IM Gateways</span>
          </button>
          <button
            type="button"
            onClick={() => setTab("heartbeat")}
            className={`settings-nav-item ${tab === "heartbeat" ? "is-active" : ""}`}
          >
            <ActivityIcon size={14} />
            <span>Heartbeat</span>
          </button>
        </div>

        <div className="settings-panel__body flex-1 space-y-5 overflow-y-auto px-6 py-5">
          {feedback && (
            <div
              className={`settings-feedback ${
                feedback.kind === "success" ? "settings-feedback--success" : "settings-feedback--danger"
              }`}
            >
              <span>{feedback.message}</span>
            </div>
          )}

          {loading ? (
            <p className="text-sm text-muted-foreground">Loading automations...</p>
          ) : tab === "triggers" ? (
            <div className="space-y-4">
              <div className="secret-entry space-y-3">
                <h3 className="text-sm font-medium text-foreground">Create Scheduled Trigger</h3>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-4">
                  <input
                    type="text"
                    aria-label="Trigger name"
                    value={trigName}
                    onChange={(e) => setTrigName(e.target.value)}
                    placeholder="Daily Briefing"
                    className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                  />
                  <select
                    aria-label="Schedule type"
                    value={trigType}
                    onChange={(e) => setTrigType(e.target.value as "cron" | "one_off")}
                    className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                  >
                    <option value="cron">Cron</option>
                    <option value="one_off">One-off</option>
                  </select>
                  {trigType === "cron" ? (
                    <input
                      type="text"
                      aria-label="Cron expression"
                      value={trigCron}
                      onChange={(e) => setTrigCron(e.target.value)}
                      placeholder="0 9 * * 1-5"
                      className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
                    />
                  ) : (
                    <input
                      type="datetime-local"
                      aria-label="Fire at"
                      value={trigFireAt}
                      onChange={(e) => setTrigFireAt(e.target.value)}
                      className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                    />
                  )}
                  <input
                    type="text"
                    aria-label="Trigger timezone"
                    value={trigTz}
                    onChange={(e) => setTrigTz(e.target.value)}
                    placeholder="UTC"
                    className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                  />
                </div>
                <textarea
                  aria-label="Trigger prompt"
                  rows={2}
                  value={trigPrompt}
                  onChange={(e) => setTrigPrompt(e.target.value)}
                  placeholder="Summarize recent workspace changes and test failures."
                  className="w-full rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                />
                <div className="flex items-center justify-between gap-2">
                  <select
                    aria-label="Trigger planning mode"
                    value={trigPlanning}
                    onChange={(e) => setTrigPlanning(e.target.value as "auto" | "never" | "always")}
                    className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                  >
                    <option value="auto">Planning: auto</option>
                    <option value="never">Planning: never</option>
                    <option value="always">Planning: always</option>
                  </select>
                  <button
                    type="button"
                    disabled={busy || !trigName.trim() || !trigPrompt.trim()}
                    onClick={() => void handleCreateTrigger()}
                    className="settings-action-button disabled:opacity-50"
                  >
                    Add Trigger
                  </button>
                </div>
              </div>

              {triggers.length === 0 ? (
                <p className="text-xs text-muted-foreground">No scheduled triggers yet.</p>
              ) : (
                <div className="space-y-2">
                  {triggers.map((trig) => (
                    <div
                      key={trig.trigger_id}
                      className="space-y-2 rounded-lg border border-border bg-input p-3 text-xs"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="min-w-0 space-y-0.5">
                          <div className="flex items-center gap-2">
                            <span className="font-medium text-foreground">{trig.name}</span>
                            <span className="rounded bg-elevated px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
                              {trig.schedule_type === "cron"
                                ? `${trig.cron_expr ?? ""} (${trig.timezone})`
                                : "one-off"}
                            </span>
                            <span
                              className={`rounded px-1.5 py-0.5 text-[11px] ${
                                trig.enabled
                                  ? "bg-success/20 text-success"
                                  : "bg-elevated text-muted-foreground"
                              }`}
                            >
                              {trig.enabled ? "enabled" : "paused"}
                            </span>
                          </div>
                          <p className="truncate text-muted-foreground">{trig.prompt_template}</p>
                        </div>
                        <div className="flex items-center gap-2">
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => startEditingTrigger(trig)}
                            className="rounded border border-border px-2 py-1 text-[11px] text-foreground hover:bg-elevated"
                          >
                            Edit
                          </button>
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => void handleLoadDeliveries(trig.trigger_id)}
                            className="rounded border border-border px-2 py-1 text-[11px] text-foreground hover:bg-elevated"
                          >
                            Deliveries
                          </button>
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => void handleToggleTrigger(trig)}
                            className="rounded border border-border px-2 py-1 text-[11px] text-foreground hover:bg-elevated"
                          >
                            {trig.enabled ? "Pause" : "Resume"}
                          </button>
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => void handleDeleteTrigger(trig.trigger_id)}
                            className="secret-danger-button"
                          >
                            Delete
                          </button>
                        </div>
                      </div>
                      {editingTriggerId === trig.trigger_id && (
                        <div className="space-y-2 rounded border border-border/70 bg-elevated p-2.5 text-xs">
                          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                            <input
                              type="text"
                              aria-label="Edit trigger name"
                              value={editTrigName}
                              onChange={(e) => setEditTrigName(e.target.value)}
                              className="rounded border border-border bg-input px-2 py-1 text-xs text-foreground"
                            />
                            {trig.schedule_type === "cron" && (
                              <>
                                <input
                                  type="text"
                                  aria-label="Edit trigger cron"
                                  value={editTrigCron}
                                  onChange={(e) => setEditTrigCron(e.target.value)}
                                  className="rounded border border-border bg-input px-2 py-1 font-mono text-xs text-foreground"
                                />
                                <input
                                  type="text"
                                  aria-label="Edit trigger timezone"
                                  value={editTrigTz}
                                  onChange={(e) => setEditTrigTz(e.target.value)}
                                  className="rounded border border-border bg-input px-2 py-1 text-xs text-foreground"
                                />
                              </>
                            )}
                          </div>
                          <textarea
                            aria-label="Edit trigger prompt"
                            rows={2}
                            value={editTrigPrompt}
                            onChange={(e) => setEditTrigPrompt(e.target.value)}
                            className="w-full rounded border border-border bg-input px-2 py-1 text-xs text-foreground"
                          />
                          <div className="flex justify-end gap-2">
                            <button
                              type="button"
                              onClick={() => setEditingTriggerId(null)}
                              className="rounded border border-border px-2 py-1 text-[11px] text-muted-foreground"
                            >
                              Cancel
                            </button>
                            <button
                              type="button"
                              disabled={busy || !editTrigName.trim() || !editTrigPrompt.trim()}
                              onClick={() => void handleSaveTriggerEdit(trig)}
                              className="rounded bg-accent px-2.5 py-1 text-[11px] font-medium text-background disabled:opacity-50"
                            >
                              Save Changes
                            </button>
                          </div>
                        </div>
                      )}
                      {selectedTriggerId === trig.trigger_id && (
                        <div className="rounded border border-border/70 bg-elevated p-2 text-[11px]">
                          {deliveries.length === 0 ? (
                            <span className="text-muted-foreground">No deliveries recorded yet.</span>
                          ) : (
                            <div className="space-y-1">
                              {deliveries.map((deliv) => (
                                <div key={deliv.delivery_id} className="flex justify-between gap-2">
                                  <span className="font-mono">{deliv.status}</span>
                                  <span className="truncate text-muted-foreground">
                                    {deliv.run_id ?? deliv.error_detail ?? deliv.delivery_id}
                                  </span>
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          ) : tab === "webhooks" ? (
            <div className="space-y-4">
              {revealedSecret && (
                <div className="rounded-lg border border-accent/50 bg-accent/10 p-3 text-xs space-y-1.5">
                  <div className="font-medium text-foreground">
                    One-Time Webhook Secret ({revealedSecret.name})
                  </div>
                  <div className="text-muted-foreground">
                    Endpoint: <code>{revealedSecret.endpointPath}</code> — sign requests with{" "}
                    <code>X-MultiClaw-Timestamp</code> &amp; <code>X-MultiClaw-Signature</code>.
                  </div>
                  <div className="flex items-center gap-2">
                    <code
                      data-testid="webhook-secret-value"
                      className="flex-1 truncate rounded bg-input px-2 py-1 font-mono text-foreground"
                    >
                      {revealedSecret.secret}
                    </code>
                    <button
                      type="button"
                      onClick={() => setRevealedSecret(null)}
                      className="rounded border border-border px-2 py-1 text-[11px] text-foreground"
                    >
                      Dismiss
                    </button>
                  </div>
                </div>
              )}

              <div className="secret-entry space-y-3">
                <h3 className="text-sm font-medium text-foreground">Create Inbound Webhook</h3>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <input
                    type="text"
                    aria-label="Webhook name"
                    value={hookName}
                    onChange={(e) => setHookName(e.target.value)}
                    placeholder="GitHub CI Failure Hook"
                    className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                  />
                  <select
                    aria-label="Webhook planning mode"
                    value={hookPlanning}
                    onChange={(e) => setHookPlanning(e.target.value as "auto" | "never" | "always")}
                    className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                  >
                    <option value="auto">Planning: auto</option>
                    <option value="never">Planning: never</option>
                    <option value="always">Planning: always</option>
                  </select>
                </div>
                <textarea
                  aria-label="Webhook prompt template"
                  rows={2}
                  value={hookPrompt}
                  onChange={(e) => setHookPrompt(e.target.value)}
                  className="w-full rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
                />
                <div className="flex justify-end">
                  <button
                    type="button"
                    disabled={busy || !hookName.trim() || !hookPrompt.trim()}
                    onClick={() => void handleCreateWebhook()}
                    className="settings-action-button disabled:opacity-50"
                  >
                    Create Webhook
                  </button>
                </div>
              </div>

              {webhooks.length === 0 ? (
                <p className="text-xs text-muted-foreground">No inbound webhooks configured.</p>
              ) : (
                <div className="space-y-2">
                  {webhooks.map((hook) => (
                    <div
                      key={hook.webhook_id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-input p-3 text-xs"
                    >
                      <div className="min-w-0 space-y-0.5">
                        <div className="flex items-center gap-2">
                          <span className="font-medium text-foreground">{hook.name}</span>
                          <span
                            className={`rounded px-1.5 py-0.5 text-[11px] ${
                              hook.enabled
                                ? "bg-success/20 text-success"
                                : "bg-elevated text-muted-foreground"
                            }`}
                          >
                            {hook.enabled ? "enabled" : "disabled"}
                          </span>
                        </div>
                        <div className="font-mono text-[11px] text-muted-foreground">
                          {hook.endpoint_path}
                        </div>
                      </div>
                      <div className="flex items-center gap-2">
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void handleRotateWebhookSecret(hook)}
                          className="rounded border border-border px-2 py-1 text-[11px] text-foreground hover:bg-elevated"
                        >
                          Rotate Secret
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void handleToggleWebhook(hook)}
                          className="rounded border border-border px-2 py-1 text-[11px] text-foreground hover:bg-elevated"
                        >
                          {hook.enabled ? "Disable" : "Enable"}
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void handleDeleteWebhook(hook.webhook_id)}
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
          ) : tab === "im" ? (
            <IMGatewaysSection
              imEnabled={imEnabled}
              allowedPlatforms={imPlatforms}
              gateways={imGateways}
              bindings={imBindings}
              busy={busy}
              setBusy={setBusy}
              setFeedback={setFeedback}
              onGatewaysChange={setImGateways}
              onBindingsChange={setImBindings}
            />
          ) : tab === "heartbeat" ? (
            <HeartbeatSection
              configData={heartbeatConfig}
              watches={heartbeatWatches}
              busy={busy}
              setBusy={setBusy}
              setFeedback={setFeedback}
              onConfigChange={setHeartbeatConfig}
              onWatchesChange={setHeartbeatWatches}
            />
          ) : (
            <div className="space-y-4">
              <div className="secret-entry space-y-3">
                <h3 className="text-sm font-medium text-foreground">Add Notification Channel</h3>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <input
                    type="text"
                    aria-label="Channel name"
                    value={chanName}
                    onChange={(e) => setChanName(e.target.value)}
                    placeholder="Ops Slack"
                    className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                  />
                  <select
                    aria-label="Channel type"
                    value={chanType}
                    onChange={(e) => setChanType(e.target.value as ChannelType)}
                    className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                  >
                    <option value="slack">Slack</option>
                    <option value="discord">Discord</option>
                    <option value="feishu">Feishu / Lark</option>
                    <option value="wecom">WeCom</option>
                    <option value="webhook">Generic Webhook</option>
                  </select>
                </div>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <input
                    type="url"
                    aria-label="Channel URL"
                    value={chanUrl}
                    onChange={(e) => setChanUrl(e.target.value)}
                    placeholder="https://hooks.slack.com/services/..."
                    className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                  />
                  <input
                    type="password"
                    aria-label="Signing secret"
                    value={chanSecret}
                    onChange={(e) => setChanSecret(e.target.value)}
                    placeholder="Optional HMAC signing secret"
                    className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
                  />
                </div>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-3 text-xs text-foreground">
                    {EVENT_OPTIONS.map((ev) => (
                      <label key={ev} className="flex items-center gap-1.5">
                        <input
                          type="checkbox"
                          checked={chanEvents.includes(ev)}
                          onChange={() => handleToggleEvent(ev)}
                        />
                        <span>{ev}</span>
                      </label>
                    ))}
                  </div>
                  <button
                    type="button"
                    disabled={busy || !chanName.trim() || !chanUrl.trim()}
                    onClick={() => void handleCreateChannel()}
                    className="settings-action-button disabled:opacity-50"
                  >
                    Add Channel
                  </button>
                </div>
              </div>

              {channels.length === 0 ? (
                <p className="text-xs text-muted-foreground">No notification channels configured.</p>
              ) : (
                <div className="space-y-2">
                  {channels.map((ch) => (
                    <div
                      key={ch.channel_id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-input p-3 text-xs"
                    >
                      <div className="min-w-0 space-y-0.5">
                        <div className="flex items-center gap-2">
                          <span className="font-medium text-foreground">{ch.name}</span>
                          <span className="rounded bg-elevated px-1.5 py-0.5 text-[11px] uppercase text-muted-foreground">
                            {ch.channel_type}
                          </span>
                          <span className="text-[11px] text-muted-foreground">
                            {ch.events.join(", ")}
                          </span>
                        </div>
                        <div className="font-mono text-[11px] text-muted-foreground">
                          {ch.url_preview}
                        </div>
                      </div>
                      <div className="flex items-center gap-2">
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void handleTestChannel(ch.channel_id)}
                          className="rounded border border-border px-2 py-1 text-[11px] text-foreground hover:bg-elevated"
                        >
                          Test
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void handleDeleteChannel(ch.channel_id)}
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
          )}
        </div>
      </div>
    </div>
  );
}
