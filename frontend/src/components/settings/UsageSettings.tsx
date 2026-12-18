import { useEffect, useState } from "react";
import { usageApi, type UsageSummary } from "@/lib/api";

export function UsageSettings() {
  const [summary, setSummary] = useState<UsageSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = async () => {
    setLoading(true);
    setError(null);
    try {
      setSummary(await usageApi.summary());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load usage summary.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const data = await usageApi.summary();
        if (!cancelled) {
          setSummary(data);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load usage summary.");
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

  if (loading && !summary) {
    return <p className="text-sm text-muted-foreground">Loading usage summary...</p>;
  }

  if (error) {
    return (
      <div className="settings-feedback settings-feedback--danger">
        <span>{error}</span>
        <button type="button" onClick={() => void load()} className="settings-action-button">
          Retry
        </button>
      </div>
    );
  }

  if (!summary) {
    return null;
  }

  const pct =
    summary.daily_limit > 0
      ? Math.min(100, Math.round((summary.daily_tokens / summary.daily_limit) * 100))
      : 0;
  const models = Object.entries(summary.by_model);

  return (
    <div className="space-y-5">
      <div className="secret-entry space-y-2">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-medium text-foreground">
            Daily Token Quota ({summary.date})
          </h3>
          <span className="text-xs text-muted-foreground">
            {summary.daily_tokens.toLocaleString()} / {summary.daily_limit.toLocaleString()} tokens
          </span>
        </div>
        <div className="h-2 w-full overflow-hidden rounded-full bg-input">
          <div className="h-full bg-accent transition-all" style={{ width: `${pct}%` }} />
        </div>
      </div>

      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <div className="secret-entry">
          <div className="text-xs text-muted-foreground">Runs</div>
          <div className="mt-1 text-lg font-semibold text-foreground">
            {summary.totals.runs.toLocaleString()}
          </div>
        </div>
        <div className="secret-entry">
          <div className="text-xs text-muted-foreground">Model Calls</div>
          <div className="mt-1 text-lg font-semibold text-foreground">
            {summary.totals.model_calls.toLocaleString()}
          </div>
        </div>
        <div className="secret-entry">
          <div className="text-xs text-muted-foreground">Total Tokens</div>
          <div className="mt-1 text-lg font-semibold text-foreground">
            {summary.totals.total_tokens.toLocaleString()}
          </div>
        </div>
        <div className="secret-entry">
          <div className="text-xs text-muted-foreground">Est. Cost</div>
          <div className="mt-1 text-lg font-semibold text-foreground">
            {summary.totals.estimated_cost != null
              ? `$${summary.totals.estimated_cost.toFixed(4)}`
              : "—"}
          </div>
          {typeof summary.totals.cache_hit_rate === "number" &&
            (summary.totals.cache_read_tokens ?? 0) > 0 && (
              <div className="mt-0.5 text-[11px] text-muted-foreground">
                Cache hit {(summary.totals.cache_hit_rate * 100).toFixed(1)}% (
                {(summary.totals.cache_read_tokens ?? 0).toLocaleString()} read)
              </div>
            )}
        </div>
      </div>

      <div className="secret-entry space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-medium text-foreground">Usage by Model</h3>
          <button type="button" onClick={() => void load()} className="settings-action-button">
            Refresh
          </button>
        </div>
        {models.length > 0 ? (
          <div className="space-y-2 text-xs">
            {models.map(([modelId, stats]) => (
              <div
                key={modelId}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-input px-3 py-2"
              >
                <span className="font-medium text-foreground">{modelId}</span>
                <span className="text-muted-foreground">
                  {stats.model_calls} calls · {stats.total_tokens.toLocaleString()} tokens
                  {stats.estimated_cost != null ? ` · $${stats.estimated_cost.toFixed(4)}` : ""}
                </span>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">No per-model usage recorded yet.</p>
        )}
      </div>
    </div>
  );
}
