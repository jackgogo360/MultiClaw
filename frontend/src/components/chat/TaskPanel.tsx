import { useEffect, useState, useSyncExternalStore } from "react";
import { runApi, type TaskRun, type RunTraceResponse, type RunUsage, type QueuedTask } from "@/lib/api";
import { useAuth } from "@/lib/auth-context-store";
import { sessionStore } from "@/lib/session-store";
import { chatStore } from "@/lib/chat-store";
import { ActivityIcon, ChevronDownIcon, GitDiffIcon, TerminalIcon } from "@/components/ui/Icons";

const terminalStatuses = new Set(["completed", "cancelled", "failed_terminal", "blocked_corrupt", "blocked_incompatible"]);
const labels: Record<string, string> = {
  running: "Running", pending: "Pending", awaiting_user: "Waiting for approval",
  completed: "Completed", cancelled: "Cancelled", failed_terminal: "Failed",
  blocked_corrupt: "Recovery blocked", blocked_incompatible: "Recovery blocked",
};

function RunProgress({
  run,
  sessionId,
  onForked,
}: {
  run: TaskRun;
  sessionId: string;
  onForked?: () => void;
}) {
  const [progress, setProgress] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [usage, setUsage] = useState<RunUsage | null>(null);
  const [trace, setTrace] = useState<RunTraceResponse | null>(null);
  const [traceOpen, setTraceOpen] = useState(false);
  const [traceLoading, setTraceLoading] = useState(false);
  const [forkingId, setForkingId] = useState<string | null>(null);

  useEffect(() => {
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    async function refreshUsage() {
      try {
        const next = await runApi.usage(sessionId, run.run_id);
        if (!disposed) setUsage(next);
      } catch {
        // Progress and action errors are shown separately; a later poll retries usage.
      } finally {
        if (!disposed && !terminalStatuses.has(run.status)) timer = setTimeout(refreshUsage, 2000);
      }
    }
    void refreshUsage();
    return () => { disposed = true; clearTimeout(timer); };
  }, [run.run_id, run.status, sessionId]);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let text = "";
    let cursor = "";
    let finished = false;
    async function observe() {
      try {
        const response = await runApi.events(sessionId, run.run_id, controller.signal, cursor || "0");
        if (controller.signal.aborted) return;
        setError(null);
        const reader = response.body?.getReader();
        if (!reader) throw new Error("Task progress is unavailable");
        const decoder = new TextDecoder();
        let buffer = "";
        for (;;) {
          const { done, value } = await reader.read();
          buffer += decoder.decode(value, { stream: !done });
          const frames = buffer.split(/\r?\n\r?\n/);
          buffer = frames.pop() ?? "";
          for (const frame of frames) {
            const data = frame.split(/\r?\n/).find((line) => line.startsWith("data: "));
            const eventId = frame.split(/\r?\n/).find((line) => line.startsWith("id: "))?.slice(4);
            if (!data || data.slice(6) === "[DONE]") continue;
            if (eventId && Number(eventId) <= Number(cursor)) continue;
            if (eventId) cursor = eventId;
            const part = JSON.parse(data.slice(6)) as { type?: string; delta?: string; toolName?: string; errorText?: string };
            if (part.type === "text-delta") text += part.delta ?? "";
            if (part.type === "tool-input-available") text += `\nUsing ${part.toolName ?? "tool"}…\n`;
            if (part.type === "error") setError(part.errorText ?? "Task failed");
            if (part.type === "finish") finished = true;
            if (text.length > 24000) text = text.slice(-24000);
            setProgress(text);
          }
          if (done) break;
        }
        if (!controller.signal.aborted) {
          setUsage(await runApi.usage(sessionId, run.run_id));
          if (finished && chatStore.getActiveRun()?.runId !== run.run_id && sessionStore.getSnapshot().currentId === sessionId) {
            sessionStore.requestSessionHydration(sessionId);
          }
          if (!finished && !terminalStatuses.has(run.status)) timer = setTimeout(observe, 2000);
        }
      } catch (failure) {
        if (!controller.signal.aborted) {
          setError(failure instanceof Error ? failure.message : "Could not reconnect to task");
          if (!terminalStatuses.has(run.status)) timer = setTimeout(observe, 2000);
        }
      }
    }
    void observe();
    return () => { controller.abort(); if (timer) clearTimeout(timer); };
  }, [run.run_id, run.status, sessionId]);

  const toggleTrace = async () => {
    if (traceOpen) {
      setTraceOpen(false);
      return;
    }
    setTraceLoading(true);
    setError(null);
    try {
      const next = await runApi.trace(run.run_id, sessionId);
      setTrace(next);
      setTraceOpen(true);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Failed to load run trace");
    } finally {
      setTraceLoading(false);
    }
  };

  const handleFork = async (checkpointId?: string) => {
    setForkingId(checkpointId ?? "latest");
    setError(null);
    try {
      const response = await runApi.fork(run.run_id, sessionId, { checkpoint_id: checkpointId });
      await response.text();
      sessionStore.requestSessionHydration(sessionId);
      onForked?.();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Failed to fork run");
    } finally {
      setForkingId(null);
    }
  };

  return (
    <div className="mt-2.5 space-y-2.5 rounded-xl border border-border bg-input/70 p-3">
      {progress && (
        <pre
          className="max-h-48 overflow-auto whitespace-pre-wrap rounded-lg border border-border bg-background p-3 font-mono text-xs text-foreground"
          aria-label="Task progress"
        >
          {progress}
        </pre>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2">
        {usage ? (
          <p className="font-mono text-[11px] text-muted-foreground">
            {usage.estimated ? "Estimated " : ""}
            {(usage.total_tokens ?? 0).toLocaleString()} tokens
            {usage.limits && ` / ${usage.limits.max_run_tokens.toLocaleString()} limit · ${usage.limits.max_run_seconds}s`}
            {usage.estimated_cost != null && ` · $${usage.estimated_cost.toFixed(4)}${usage.cost_complete ? "" : " (partial)"}`}
          </p>
        ) : (
          <span className="text-[11px] text-muted-foreground">Run {run.run_id.slice(0, 8)}</span>
        )}
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={() => void toggleTrace()}
            disabled={traceLoading}
            className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-surface px-2.5 py-1 text-xs font-medium text-muted-foreground transition-colors hover:border-accent/55 hover:text-accent disabled:opacity-50"
          >
            <TerminalIcon size={12} />
            {traceLoading ? "Loading Trace..." : traceOpen ? "Hide Trace" : "Inspect Trace"}
          </button>
          <button
            type="button"
            onClick={() => void handleFork()}
            disabled={forkingId !== null}
            className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-surface px-2.5 py-1 text-xs font-medium text-muted-foreground transition-colors hover:border-accent/55 hover:text-accent disabled:opacity-50"
          >
            <GitDiffIcon size={12} />
            {forkingId === "latest" ? "Forking..." : "Fork Run"}
          </button>
        </div>
      </div>

      {traceOpen && trace && (
        <div
          className="space-y-1.5 rounded-xl border border-border bg-background p-3 text-xs"
          aria-label="Run trace timeline"
        >
          {trace.timeline.length === 0 ? (
            <p className="text-muted-foreground">No trace events recorded yet.</p>
          ) : (
            trace.timeline.map((event) => (
              <div
                key={`${event.kind}-${event.item_id}`}
                className="flex items-start justify-between gap-2 border-b border-border/50 pb-2 last:border-b-0 last:pb-0"
              >
                <div className="min-w-0 flex-1">
                  <span className="mr-1.5 rounded border border-accent/30 bg-accent/10 px-1.5 py-0.5 font-mono text-[10px] text-accent">
                    {event.kind}
                  </span>
                  <span className="font-medium text-foreground">
                    {event.phase ?? event.tool_name ?? event.event_type ?? event.item_id}
                  </span>
                  {event.status && <span className="ml-1.5 text-muted-foreground">({event.status})</span>}
                  {(event.summary || event.detail) && (
                    <div className="mt-0.5 truncate text-muted-foreground">
                      {event.summary ?? event.detail}
                    </div>
                  )}
                </div>
                {event.kind === "checkpoint" && event.forkable !== false && (
                  <button
                    type="button"
                    onClick={() => void handleFork(event.item_id)}
                    disabled={forkingId !== null}
                    className="shrink-0 rounded-md border border-border bg-surface px-2 py-0.5 text-[11px] text-muted-foreground hover:border-accent hover:text-accent disabled:opacity-50"
                  >
                    {forkingId === event.item_id ? "Forking..." : "Fork from here"}
                  </button>
                )}
              </div>
            ))
          )}
        </div>
      )}
      {error && <p role="alert" className="text-xs text-danger">{error}</p>}
    </div>
  );
}

export function TaskPanel() {
  const { userId, accountStatus } = useAuth();
  const { currentId } = useSyncExternalStore(sessionStore.subscribe, sessionStore.getSnapshot);
  const [runs, setRuns] = useState<TaskRun[]>([]);
  const [queued, setQueued] = useState<QueuedTask[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [userOpen, setUserOpen] = useState<boolean | null>(null);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      if (!currentId || !userId || accountStatus !== "active") return;
      try {
        const [next, pending] = await Promise.all([runApi.list(currentId), runApi.queued(currentId)]);
        if (!disposed) {
          setRuns(next); setQueued(pending); setError(null);
          setSelected((previous) => previous ?? next.find((run) => !terminalStatuses.has(run.status))?.run_id ?? null);
        }
      } catch (failure) {
        if (!disposed) setError(failure instanceof Error ? failure.message : "Could not load tasks");
      } finally {
        if (!disposed) timer = setTimeout(refresh, 2000);
      }
    }
    void refresh();
    return () => { disposed = true; clearTimeout(timer); };
  }, [currentId, userId, accountStatus]);

  if (!currentId || accountStatus !== "active") return null;
  const active = runs.find((run) => !terminalStatuses.has(run.status));
  const expanded = runs.find((run) => run.run_id === selected) ?? active;
  const isOpen = userOpen ?? Boolean(active || expanded || notice || error);

  async function control(action: "steer" | "queue" | "cancel") {
    if (!currentId || busy) return;
    const scope = currentId;
    setBusy(true); setError(null); setNotice(null);
    try {
      if (action === "cancel" && active) {
        const response = await runApi.cancel(active.run_id, scope);
        await response.text();
      } else if (action === "steer" && active) {
        await runApi.steer(scope, active.run_id, message.trim());
      } else if (action === "queue") {
        await runApi.queue(scope, message.trim());
      }
      if (sessionStore.getSnapshot().currentId !== scope) return;
      setMessage("");
      setNotice(action === "steer" ? "Instruction added for the next model call." : action === "queue" ? "Follow-up queued." : "Cancellation requested.");
      setRuns(await runApi.list(scope));
    } catch (failure) {
      if (sessionStore.getSnapshot().currentId === scope) setError(failure instanceof Error ? failure.message : "Task action failed");
    } finally { setBusy(false); }
  }

  return (
    <section
      aria-label="Tasks panel"
      className="border-b border-border bg-surface/65 px-4 py-2"
    >
      <button
        type="button"
        aria-expanded={isOpen}
        className="flex w-full cursor-pointer items-center justify-between text-xs font-medium text-muted-foreground transition-colors hover:text-foreground"
        onClick={() => setUserOpen(!isOpen)}
      >
        <span className="inline-flex items-center gap-2">
          <ActivityIcon size={13} className={active ? "text-accent" : "text-muted-foreground"} />
          <span>Tasks{active ? ` · ${labels[active.status] ?? active.status}` : ` · ${runs.length}`}</span>
        </span>
        <ChevronDownIcon size={14} className={`transition-transform ${isOpen ? "rotate-180" : ""}`} />
      </button>
      {isOpen && (
        <div className="mt-2.5 max-h-80 space-y-2 overflow-auto">
          <p className="text-[11px] text-muted-foreground">
            Tasks continue when you close this page. Reopen this conversation to view progress.
          </p>
          <div className="flex flex-wrap gap-1.5" aria-label="Session runs">
            {runs.slice(0, 10).map((run) => {
              const isSelected = (expanded?.run_id ?? selected) === run.run_id;
              return (
                <button
                  type="button"
                  key={run.run_id}
                  className={`rounded-lg border px-2.5 py-1 text-xs transition-colors ${
                    isSelected
                      ? "border-accent/50 bg-accent/12 text-accent"
                      : "border-border bg-input text-muted-foreground hover:border-accent/40 hover:text-foreground"
                  }`}
                  onClick={() => setSelected(run.run_id)}
                >
                  {labels[run.status] ?? run.status} · {new Date(run.created_at).toLocaleTimeString()}
                </button>
              );
            })}
          </div>
          {queued.filter((task) => task.status !== "completed").slice(0, 10).map((task) => (
            <p key={task.queue_id} className="rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs text-muted-foreground">
              {task.status}: {task.message.slice(0, 160)}{task.error ? ` · ${task.error}` : ""}
            </p>
          ))}
          {expanded && (
            <RunProgress
              key={`${userId}:${currentId}:${expanded.run_id}`}
              run={expanded}
              sessionId={currentId}
              onForked={() => {
                void runApi.list(currentId).then(setRuns).catch(() => undefined);
              }}
            />
          )}
          {active && (
            <div className="mt-2 space-y-2 rounded-xl border border-border bg-input/70 p-2.5">
              <textarea
                aria-label="Task instruction or follow-up"
                placeholder="Add an instruction or queue the next task…"
                value={message}
                onChange={(event) => setMessage(event.target.value)}
                maxLength={10000}
                rows={2}
                className="w-full rounded-lg border border-border bg-background p-2 text-xs text-foreground outline-none focus:border-accent"
              />
              <div className="flex flex-wrap gap-2">
                <button
                  disabled={busy || !message.trim() || active.status === "awaiting_user"}
                  onClick={() => void control("steer")}
                  className="rounded-lg border border-border bg-surface px-3 py-1 text-xs font-medium text-foreground hover:border-accent/50 disabled:opacity-40"
                >
                  Add instruction
                </button>
                <button
                  disabled={busy || !message.trim()}
                  onClick={() => void control("queue")}
                  className="rounded-lg border border-border bg-surface px-3 py-1 text-xs font-medium text-foreground hover:border-accent/50 disabled:opacity-40"
                >
                  Queue follow-up
                </button>
                <button
                  disabled={busy}
                  onClick={() => void control("cancel")}
                  className="rounded-lg border border-danger/35 bg-danger/10 px-3 py-1 text-xs font-medium text-danger hover:bg-danger/18 disabled:opacity-40"
                >
                  Cancel task
                </button>
              </div>
            </div>
          )}
          {notice && <p role="status" className="text-xs text-accent">{notice}</p>}
          {error && <p role="alert" className="text-xs text-danger">{error}</p>}
        </div>
      )}
    </section>
  );
}
