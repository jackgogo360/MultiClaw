import { useEffect, useState } from "react";
import { auditApi, type AuditLogEntry } from "@/lib/api";

export function AuditLogsSettings() {
  const [logs, setLogs] = useState<AuditLogEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [toolFilter, setToolFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");

  const fetchLogs = async (tool = toolFilter, status = statusFilter) => {
    setLoading(true);
    setError(null);
    try {
      const res = await auditApi.list({
        tool_name: tool.trim() || undefined,
        status: status.trim() || undefined,
        limit: 100,
      });
      setLogs(res.audit_logs);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load audit logs.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const res = await auditApi.list({ limit: 100 });
        if (!cancelled) {
          setLogs(res.audit_logs);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load audit logs.");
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

  return (
    <div className="space-y-4">
      {error && (
        <div className="settings-feedback settings-feedback--danger">
          <span>{error}</span>
        </div>
      )}

      <div className="secret-entry space-y-3">
        <div>
          <h3 className="text-sm font-medium text-foreground">Security &amp; Execution Audit Log</h3>
          <p className="text-xs text-muted-foreground">
            Redacted audit trail of tool executions, permission checks, and sandbox decisions in this workspace.
          </p>
        </div>

        <div className="flex flex-wrap gap-2">
          <input
            type="text"
            aria-label="Filter by tool name"
            value={toolFilter}
            onChange={(e) => setToolFilter(e.target.value)}
            placeholder="Tool (shell, write_file...)"
            className="flex-1 rounded-lg border border-border bg-input px-3 py-1.5 text-xs text-foreground"
          />
          <input
            type="text"
            aria-label="Filter by status"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            placeholder="Status (allowed, denied...)"
            className="w-44 rounded-lg border border-border bg-input px-3 py-1.5 text-xs text-foreground"
          />
          <button
            type="button"
            disabled={loading}
            onClick={() => void fetchLogs()}
            className="settings-action-button disabled:opacity-50"
          >
            Filter
          </button>
        </div>

        {loading && logs.length === 0 ? (
          <p className="text-xs text-muted-foreground">Loading audit logs...</p>
        ) : logs.length === 0 ? (
          <p className="text-xs text-muted-foreground">No audit entries found.</p>
        ) : (
          <div className="max-h-96 space-y-2 overflow-y-auto">
            {logs.map((entry) => (
              <div
                key={entry.audit_id}
                className="rounded-lg border border-border bg-input p-2.5 text-xs"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium text-foreground">{entry.event_type}</span>
                    {entry.tool_name && (
                      <span className="rounded bg-elevated px-1.5 py-0.5 font-mono text-[11px] text-accent">
                        {entry.tool_name}
                      </span>
                    )}
                    <span
                      className={`rounded px-1.5 py-0.5 text-[11px] ${
                        entry.status.includes("deny") || entry.status.includes("fail")
                          ? "bg-danger/20 text-danger"
                          : "bg-success/20 text-success"
                      }`}
                    >
                      {entry.status}
                    </span>
                  </div>
                  <span className="text-[11px] text-muted-foreground">
                    {new Date(entry.created_at).toLocaleString()}
                  </span>
                </div>
                {entry.detail && (
                  <pre className="mt-1.5 overflow-x-auto whitespace-pre-wrap font-mono text-[11px] text-muted-foreground">
                    {entry.detail}
                  </pre>
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
