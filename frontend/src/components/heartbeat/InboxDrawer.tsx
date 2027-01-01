import { useCallback, useEffect, useState } from "react";
import {
  heartbeatApi,
  type HeartbeatAlert,
  type HeartbeatAlertStatus,
} from "@/lib/api";
import { chatStore } from "@/lib/chat-store";
import { sessionStore } from "@/lib/session-store";
import { BellIcon, CheckIcon, RefreshIcon, XIcon } from "@/components/ui/Icons";

interface InboxDrawerProps {
  open: boolean;
  onClose: () => void;
  onUnreadCountChange?: (count: number) => void;
}

const CATEGORY_LABELS: Record<string, string> = {
  morning_brief: "Morning Brief",
  watch_update: "Watch Update",
  memory_reminder: "Reminder",
  workspace_digest: "Workspace Digest",
};

export function InboxDrawer({ open, onClose, onUnreadCountChange }: InboxDrawerProps) {
  if (!open) return null;
  return <InboxDialog onClose={onClose} onUnreadCountChange={onUnreadCountChange} />;
}

function InboxDialog({
  onClose,
  onUnreadCountChange,
}: {
  onClose: () => void;
  onUnreadCountChange?: (count: number) => void;
}) {
  const [filter, setFilter] = useState<"all" | HeartbeatAlertStatus>("all");
  const [alerts, setAlerts] = useState<HeartbeatAlert[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await heartbeatApi.listAlerts(filter === "all" ? undefined : filter, 50);
      setAlerts(res.alerts);
      onUnreadCountChange?.(res.unread_count);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load proactive inbox.");
    } finally {
      setLoading(false);
    }
  }, [filter, onUnreadCountChange]);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const res = await heartbeatApi.listAlerts(filter === "all" ? undefined : filter, 50);
        if (!cancelled) {
          setAlerts(res.alerts);
          onUnreadCountChange?.(res.unread_count);
          setError(null);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load proactive inbox.");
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
  }, [filter, onUnreadCountChange]);

  const handleAct = async (alert: HeartbeatAlert) => {
    setBusyId(alert.alert_id);
    setError(null);
    try {
      const res = await heartbeatApi.actOnAlert(alert.alert_id, { execute: false });
      sessionStore.syncSession({ id: res.session_id, title: alert.title });
      sessionStore.requestSessionHydration(res.session_id);
      setAlerts((prev) => prev.map((a) => (a.alert_id === alert.alert_id ? res.alert : a)));
      const unread = alerts.filter((a) => a.alert_id !== alert.alert_id && a.status === "unread").length;
      onUnreadCountChange?.(unread);
      onClose();
      if (res.suggested_prompt) {
        await chatStore.sendText(res.suggested_prompt);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to act on alert.");
    } finally {
      setBusyId(null);
    }
  };

  const handleDismiss = async (alert: HeartbeatAlert, muteWatch = false) => {
    setBusyId(alert.alert_id);
    setError(null);
    try {
      const res = await heartbeatApi.dismissAlert(alert.alert_id, { mute_watch: muteWatch });
      setAlerts((prev) => prev.map((a) => (a.alert_id === alert.alert_id ? res.alert : a)));
      onUnreadCountChange?.(res.unread_count);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to dismiss alert.");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-4 backdrop-blur-sm"
      role="dialog"
      aria-label="Proactive Inbox"
    >
      <div className="settings-panel flex max-h-[86vh] w-full max-w-3xl flex-col overflow-hidden">
        <div className="flex shrink-0 items-center justify-between border-b border-border px-6 py-4">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl border border-accent/35 bg-accent/12 text-accent">
              <BellIcon size={17} />
            </div>
            <div>
              <h2 className="text-base font-semibold text-foreground">Proactive Inbox &amp; Briefs</h2>
              <p className="text-xs text-muted-foreground">
                Morning briefs, watched page updates, and pending memory reminders.
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void load()}
              aria-label="Refresh inbox"
              className="rounded-lg border border-border bg-input p-1.5 text-muted-foreground hover:text-foreground"
            >
              <RefreshIcon size={14} />
            </button>
            <button
              type="button"
              onClick={onClose}
              className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-input px-3 py-1.5 text-xs font-medium text-muted-foreground hover:border-accent/55 hover:text-foreground"
            >
              <XIcon size={13} />
              Close
            </button>
          </div>
        </div>

        <div className="flex gap-1.5 border-b border-border bg-background/45 px-6 py-2">
          {(["all", "unread", "acted", "dismissed"] as const).map((statusKey) => (
            <button
              key={statusKey}
              type="button"
              onClick={() => setFilter(statusKey)}
              className={`settings-nav-item ${filter === statusKey ? "is-active" : ""}`}
            >
              <span className="capitalize">{statusKey}</span>
            </button>
          ))}
        </div>

        <div className="flex-1 space-y-3 overflow-y-auto px-6 py-4">
          {error && (
            <div className="settings-feedback settings-feedback--danger">
              <span>{error}</span>
            </div>
          )}

          {loading ? (
            <p className="text-xs text-muted-foreground">Loading briefs and alerts...</p>
          ) : alerts.length === 0 ? (
            <div className="rounded-xl border border-dashed border-border px-4 py-8 text-center text-xs text-muted-foreground">
              No proactive alerts match this filter yet.
            </div>
          ) : (
            alerts.map((alert) => {
              const hasWatch = typeof alert.evidence?.watch_id === "string";
              const isBusy = busyId === alert.alert_id;
              return (
                <div
                  key={alert.alert_id}
                  className={`space-y-2 rounded-xl border p-4 text-xs ${
                    alert.status === "unread"
                      ? "border-accent/45 bg-surface"
                      : "border-border bg-input/60 opacity-85"
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="rounded bg-accent/15 px-1.5 py-0.5 text-[10px] font-medium text-accent">
                        {CATEGORY_LABELS[alert.category] ?? alert.category}
                      </span>
                      <span className="font-semibold text-foreground">{alert.title}</span>
                    </div>
                    <span className="text-[11px] text-muted-foreground">
                      {new Date(alert.created_at).toLocaleString()} · {alert.status}
                    </span>
                  </div>

                  <p className="whitespace-pre-wrap text-foreground/90">{alert.summary}</p>

                  <div className="flex flex-wrap items-center justify-end gap-2 pt-1">
                    {alert.status === "unread" && (
                      <>
                        <button
                          type="button"
                          disabled={isBusy}
                          onClick={() => void handleDismiss(alert, false)}
                          className="inline-flex items-center gap-1 rounded border border-border px-2.5 py-1 text-[11px] text-foreground hover:bg-elevated disabled:opacity-50"
                        >
                          <CheckIcon size={12} />
                          Mark Resolved
                        </button>
                        {hasWatch && (
                          <button
                            type="button"
                            disabled={isBusy}
                            onClick={() => void handleDismiss(alert, true)}
                            className="rounded border border-border px-2.5 py-1 text-[11px] text-muted-foreground hover:bg-elevated disabled:opacity-50"
                          >
                            Mute Watch
                          </button>
                        )}
                      </>
                    )}
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => void handleAct(alert)}
                      className="rounded bg-accent px-3 py-1 text-[11px] font-medium text-background hover:opacity-90 disabled:opacity-50"
                    >
                      Handle in Chat
                    </button>
                  </div>
                </div>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
