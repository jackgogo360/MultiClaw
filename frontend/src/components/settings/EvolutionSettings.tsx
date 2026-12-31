import { useCallback, useEffect, useState } from "react";
import {
  evolutionApi,
  type EvolutionArtifact,
  type EvolutionOverview,
  type EvolutionProposal,
} from "@/lib/evolution-api";

const buttonClass = "rounded border border-border px-3 py-1 text-xs hover:border-accent disabled:opacity-40";

function ProposalCard({ proposal, onChanged }: { proposal: EvolutionProposal; onChanged: () => void }) {
  const [detail, setDetail] = useState<EvolutionProposal | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const reviewable = proposal.status === "verified";

  async function toggle() {
    if (detail) { setDetail(null); return; }
    try { setDetail(await evolutionApi.proposal(proposal.proposal_id)); }
    catch (failure) { setError(failure instanceof Error ? failure.message : "Could not load proposal."); }
  }
  async function act(action: () => Promise<unknown>) {
    setBusy(true); setError(null);
    try { await action(); onChanged(); }
    catch (failure) { setError(failure instanceof Error ? failure.message : "Action failed."); }
    finally { setBusy(false); }
  }

  return (
    <li className="rounded border border-border p-3 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <span className="font-semibold">{proposal.target_key}</span>{" "}
          <span className="text-muted-foreground">{proposal.target_tier} · {proposal.patch_payload.action} · {proposal.status}</span>
        </div>
        <div className="flex gap-2">
          <button className={buttonClass} onClick={() => void toggle()}>{detail ? "Hide" : "Review"}</button>
          {reviewable && (
            <>
              <button className={buttonClass} disabled={busy}
                onClick={() => void act(() => evolutionApi.approve(proposal.proposal_id, proposal.version, proposal.candidate_digest))}>
                Approve
              </button>
              <button className={buttonClass} disabled={busy}
                onClick={() => void act(() => evolutionApi.reject(proposal.proposal_id, proposal.version))}>
                Reject
              </button>
            </>
          )}
        </div>
      </div>
      {detail && (
        <div className="mt-3 space-y-2">
          <p className="text-muted-foreground">Digest {detail.candidate_digest}</p>
          <pre className="max-h-64 overflow-auto rounded bg-input p-2 whitespace-pre-wrap">{detail.patch_payload.content}</pre>
          {(detail.verifications ?? []).map((item) => (
            <div key={item.verification_id} className="rounded border border-border p-2">
              <p>Verifier {item.verifier_level} · {item.passed ? "passed" : "failed"}</p>
              {(item.report.reasons ?? []).map((reason) => <p key={reason} className="text-danger">{reason}</p>)}
              {(item.report.warnings ?? []).map((warning) => <p key={warning} className="text-muted-foreground">{warning}</p>)}
            </div>
          ))}
        </div>
      )}
      {error && <p role="alert" className="mt-2 text-danger">{error}</p>}
    </li>
  );
}

export function EvolutionSettings() {
  const [overview, setOverview] = useState<EvolutionOverview | null>(null);
  const [proposals, setProposals] = useState<EvolutionProposal[]>([]);
  const [artifacts, setArtifacts] = useState<EvolutionArtifact[]>([]);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      const next = await evolutionApi.overview();
      setOverview(next);
      if (next.enabled) {
        const [p, a] = await Promise.all([evolutionApi.proposals(), evolutionApi.artifacts()]);
        setProposals(p); setArtifacts(a);
      }
      setError(null);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not load evolution.");
    }
  }, []);

  useEffect(() => {
    const timer = setTimeout(() => void refresh(), 0);
    return () => clearTimeout(timer);
  }, [refresh]);

  async function rollback(artifact: EvolutionArtifact) {
    try { await evolutionApi.rollback(artifact.artifact_id, artifact.version); await refresh(); }
    catch (failure) { setError(failure instanceof Error ? failure.message : "Rollback failed."); }
  }

  if (error && !overview) return <p role="alert" className="text-sm text-danger">{error}</p>;
  if (!overview) return <p className="text-sm text-muted-foreground">Loading…</p>;
  if (!overview.enabled) {
    return <p className="text-sm text-muted-foreground">Evolution is disabled for this deployment.</p>;
  }

  return (
    <div className="space-y-4">
      <p className="text-sm text-muted-foreground">
        Mode {overview.mode} · {overview.pending} pending · {overview.active_artifacts} active
        {overview.daily_token_budget ? ` · ${overview.search_tokens_today ?? 0}/${overview.daily_token_budget} search tokens today` : ""}
      </p>
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      <section className="space-y-2">
        <h3 className="text-sm font-semibold">Proposals</h3>
        {proposals.length === 0 ? <p className="text-xs text-muted-foreground">No proposals yet.</p> : (
          <ul className="space-y-2">
            {proposals.map((item) => <ProposalCard key={item.proposal_id} proposal={item} onChanged={() => void refresh()} />)}
          </ul>
        )}
      </section>
      <section className="space-y-2">
        <h3 className="text-sm font-semibold">Artifacts</h3>
        {artifacts.length === 0 ? <p className="text-xs text-muted-foreground">No artifacts yet.</p> : (
          <ul className="space-y-2">
            {artifacts.map((item) => (
              <li key={item.artifact_id} className="flex items-center justify-between rounded border border-border p-3 text-xs">
                <span>{item.target_key} v{item.artifact_version} · {item.tier} · {item.status}</span>
                {item.status === "active" && <button className={buttonClass} onClick={() => void rollback(item)}>Roll back</button>}
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
