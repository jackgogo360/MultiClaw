import { useEffect, useState } from "react";
import { ApiError, approveApi, type ApprovalRecord, type RememberScope } from "@/lib/api";
import { ShieldIcon } from "@/components/ui/Icons";

export interface ApprovalToolUIProps {
  approvalId?: string;
  toolCallId: string;
  toolName: string;
  args: Record<string, unknown>;
  status: { type?: string; reason?: string };
  respondToApproval?: (response: { approved: boolean; reason?: string }) => void;
}

function formatError(error: unknown) {
  if (error instanceof ApiError) {
    return error.message;
  }
  return error instanceof Error ? error.message : "Failed to resolve approval.";
}

export function ApprovalToolUI({
  approvalId,
  toolName,
  args,
  status,
  respondToApproval,
}: ApprovalToolUIProps) {
  const [approval, setApproval] = useState<ApprovalRecord | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [isReloading, setIsReloading] = useState(false);

  const loadApproval = async (): Promise<ApprovalRecord> => {
    if (!approvalId) {
      throw new Error("Approval request id is missing.");
    }
    return approveApi.getApproval(approvalId);
  };

  const handleReloadApproval = async () => {
    if (!approvalId) {
      setError("Approval request id is missing.");
      return;
    }

    setIsReloading(true);
    try {
      const next = await loadApproval();
      setApproval(next);
      setError(null);
    } catch (nextError) {
      setError(formatError(nextError));
    } finally {
      setIsReloading(false);
    }
  };

  useEffect(() => {
    if (!approvalId) {
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const next = await approveApi.getApproval(approvalId);
        if (!cancelled) {
          setApproval(next);
          setError(null);
        }
      } catch (nextError) {
        if (!cancelled) {
          setError(formatError(nextError));
        }
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [approvalId]);

  const submitDecision = async (approved: boolean, rememberScope: RememberScope = "once") => {
    if (!approvalId) {
      setError("Approval request id is missing.");
      return;
    }

    setBusy(true);
    setError(null);
    let currentApproval = approval;
    try {
      currentApproval ??= await loadApproval();
      const result = await approveApi.submit(
        approvalId,
        approved,
        currentApproval.version,
        rememberScope,
      );
      setApproval(result);
      respondToApproval?.({ approved });
    } catch (nextError) {
      if (nextError instanceof ApiError && nextError.status === 409) {
        try {
          const refreshed = await loadApproval();
          setApproval(refreshed);
          setError("Approval state changed on the server. Refreshed latest status.");
        } catch (refreshError) {
          setError(formatError(refreshError));
        }
      } else if (nextError instanceof ApiError && nextError.status === 410) {
        setApproval(
          currentApproval ? { ...currentApproval, status: "expired" } : null,
        );
        setError("This approval expired before your decision could be recorded.");
      } else {
        setError(formatError(nextError));
      }
    } finally {
      setBusy(false);
    }
  };

  if (status.type !== "requires-action") {
    return null;
  }

  const resolved = approval?.status === "approved" || approval?.status === "rejected";
  const expired = approval?.status === "expired";

  return (
    <div className="my-2.5 max-w-md rounded-xl border border-accent/30 bg-elevated/90 p-4 shadow-lg">
      <div className="mb-3 flex items-start gap-3">
        <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-accent/35 bg-accent/12 text-accent">
          <ShieldIcon size={16} />
        </div>
        <div className="min-w-0 flex-1">
          <span className="block text-[10px] font-semibold uppercase tracking-wider text-accent">
            Approval Required
          </span>
          <span className="font-mono text-sm font-semibold tracking-tight text-foreground">
            {toolName}
          </span>
          {approval ? (
            <div className="mt-0.5 text-[11px] text-muted-foreground">
              Status: {approval.status} · v{approval.version}
            </div>
          ) : null}
        </div>
        <button
          className="approval-refresh-button"
          onClick={() => void handleReloadApproval()}
          disabled={busy || isReloading || !approvalId}
        >
          {isReloading ? "Reloading..." : "Reload status"}
        </button>
      </div>

      <details className="mb-3 overflow-hidden rounded-lg border border-border">
        <summary className="cursor-pointer select-none bg-surface px-3 py-1.5 text-xs font-medium text-muted-foreground hover:text-foreground">
          Raw params
        </summary>
        <pre className="max-h-[140px] overflow-y-auto break-all whitespace-pre-wrap bg-background p-3 font-mono text-xs text-muted-foreground">
          {JSON.stringify(args, null, 2)}
        </pre>
      </details>

      {error ? (
        <div className="mb-3 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
          {error}
        </div>
      ) : null}

      {resolved || expired ? (
        <div
          className={
            approval?.status === "approved"
              ? "approval-state approval-state--approved"
              : expired
                ? "approval-state approval-state--expired"
                : "approval-state approval-state--rejected"
          }
        >
          {approval?.status === "approved"
            ? approval.remembered_rule_id
              ? "Approved (rule saved)"
              : "Approved"
            : approval?.status === "rejected"
              ? "Rejected"
              : "Expired"}
        </div>
      ) : (
        <div className="space-y-2">
          <div className="flex gap-2">
            <button
              className="flex-1 rounded-lg bg-accent py-2 text-xs font-semibold text-background transition-all hover:brightness-110 disabled:opacity-50"
              onClick={() => void submitDecision(true, "once")}
              disabled={busy}
            >
              Approve
            </button>
            <button
              className="flex-1 rounded-lg border border-border bg-surface py-2 text-xs font-semibold text-muted-foreground transition-colors hover:border-danger hover:bg-danger/10 hover:text-danger disabled:opacity-50"
              onClick={() => void submitDecision(false, "once")}
              disabled={busy}
            >
              Reject
            </button>
          </div>
          <div className="flex gap-2">
            <button
              type="button"
              className="flex-1 rounded-lg border border-border bg-input px-2 py-1.5 text-[11px] font-medium text-foreground transition-colors hover:border-accent/60 disabled:opacity-50"
              onClick={() => void submitDecision(true, "session")}
              disabled={busy}
            >
              Allow in Session
            </button>
            <button
              type="button"
              className="flex-1 rounded-lg border border-border bg-input px-2 py-1.5 text-[11px] font-medium text-foreground transition-colors hover:border-accent/60 disabled:opacity-50"
              onClick={() => void submitDecision(true, "workspace")}
              disabled={busy}
            >
              Allow in Workspace
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
