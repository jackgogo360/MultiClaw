import { useCallback, useEffect, useState } from "react";
import {
  evolutionApi,
  type EvolutionAnchor,
  type EvolutionArtifact,
  type EvolutionExperience,
  type EvolutionOverview,
  type EvolutionParamSpec,
  type EvolutionProposal,
} from "@/lib/evolution-api";

const buttonClass = "rounded border border-border px-3 py-1 text-xs hover:border-accent disabled:opacity-40";
const inputClass = "w-full rounded border border-border bg-input px-2 py-1 text-xs";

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
          {detail.patch_payload.params && (
            <div className="rounded border border-border p-2">
              <p className="font-medium">Harness Parameters</p>
              <pre className="mt-1 overflow-auto whitespace-pre-wrap">
                {JSON.stringify(detail.patch_payload.params, null, 2)}
              </pre>
            </div>
          )}
          {detail.patch_payload.diff && (
            <div className="rounded border border-border p-2">
              <p className="font-medium">Diff</p>
              <pre className="mt-1 max-h-48 overflow-auto rounded bg-input p-2 whitespace-pre-wrap">
                {detail.patch_payload.diff}
              </pre>
            </div>
          )}
          <pre className="max-h-64 overflow-auto rounded bg-input p-2 whitespace-pre-wrap">{detail.patch_payload.content}</pre>
          {(detail.verifications ?? []).map((item) => (
            <div key={item.verification_id} className="rounded border border-border p-2">
              <p>Verifier {item.verifier_level} · {item.passed ? "passed" : "failed"}</p>
              {item.report.safety_checks?.dual_baseline && (
                <p className="text-muted-foreground">
                  Dual baseline: candidate {item.report.safety_checks.dual_baseline.candidate.toFixed(2)} · v0{" "}
                  {item.report.safety_checks.dual_baseline.v0.toFixed(2)}
                  {item.report.safety_checks.dual_baseline.previous !== null
                    ? ` · active ${item.report.safety_checks.dual_baseline.previous.toFixed(2)}`
                    : ""}
                </p>
              )}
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
  const [experiences, setExperiences] = useState<EvolutionExperience[]>([]);
  const [anchors, setAnchors] = useState<EvolutionAnchor[]>([]);
  const [paramSpecs, setParamSpecs] = useState<EvolutionParamSpec[]>([]);
  const [prefContent, setPrefContent] = useState("");
  const [prefTrigger, setPrefTrigger] = useState("general");
  const [anchorPrompt, setAnchorPrompt] = useState("");
  const [anchorCommand, setAnchorCommand] = useState("");
  const [anchorDomain, setAnchorDomain] = useState("general");
  const [paramTraceId, setParamTraceId] = useState("");
  const [paramKey, setParamKey] = useState("no_progress_repeat_limit");
  const [paramValue, setParamValue] = useState("4");
  const [paramRationale, setParamRationale] = useState("");
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      const next = await evolutionApi.overview();
      setOverview(next);
      if (next.enabled) {
        const tier2On = next.allowed_tiers.includes("tier2");
        const tier3aOn = next.allowed_tiers.includes("tier3a");
        const [p, a, anch, exp, specs] = await Promise.all([
          evolutionApi.proposals(),
          evolutionApi.artifacts(),
          evolutionApi.anchors(),
          tier2On ? evolutionApi.experiences() : Promise.resolve([]),
          tier3aOn ? evolutionApi.paramSpecs() : Promise.resolve([]),
        ]);
        setProposals(p);
        setArtifacts(a);
        setAnchors(anch);
        setExperiences(exp);
        setParamSpecs(specs);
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

  async function runAction(fn: () => Promise<unknown>, fallback: string) {
    setError(null);
    try {
      await fn();
      await refresh();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : fallback);
    }
  }

  if (error && !overview) return <p role="alert" className="text-sm text-danger">{error}</p>;
  if (!overview) return <p className="text-sm text-muted-foreground">Loading…</p>;
  if (!overview.enabled) {
    return <p className="text-sm text-muted-foreground">Evolution is disabled for this deployment.</p>;
  }

  const tier2Enabled = overview.allowed_tiers.includes("tier2");
  const tier3aEnabled = overview.allowed_tiers.includes("tier3a");
  const selectedSpec = paramSpecs.find((s) => s.key === paramKey);

  return (
    <div className="space-y-5">
      <p className="text-sm text-muted-foreground">
        Mode {overview.mode} · {overview.pending} pending · {overview.active_artifacts} active
        {typeof overview.active_anchors === "number" ? ` · ${overview.active_anchors} anchors` : ""}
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
                <span>
                  {item.target_key} v{item.artifact_version} · {item.tier} · {item.status}
                  {item.hit_count > 0 ? ` · ${item.post_activation_successes ?? 0}✓/${item.post_activation_failures ?? 0}✗` : ""}
                </span>
                {item.status === "active" && (
                  <button className={buttonClass}
                    onClick={() => void runAction(() => evolutionApi.rollback(item.artifact_id, item.version), "Rollback failed.")}>
                    Roll back
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="space-y-2">
        <h3 className="text-sm font-semibold">Golden Evaluation Anchors</h3>
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          <input className={inputClass} placeholder="Task summary (redacted)" value={anchorPrompt}
            onChange={(e) => setAnchorPrompt(e.target.value)} />
          <input className={inputClass} placeholder="Verifier command (e.g. pytest -q)" value={anchorCommand}
            onChange={(e) => setAnchorCommand(e.target.value)} />
          <div className="flex gap-2">
            <input className={inputClass} placeholder="Domain" value={anchorDomain}
              onChange={(e) => setAnchorDomain(e.target.value)} />
            <button className={buttonClass} disabled={!anchorPrompt.trim() || !anchorCommand.trim()}
              onClick={() => void runAction(async () => {
                await evolutionApi.addAnchor(anchorPrompt.trim(), anchorCommand.trim(), anchorDomain.trim() || "general");
                setAnchorPrompt(""); setAnchorCommand("");
              }, "Could not add anchor.")}>
              Add
            </button>
          </div>
        </div>
        {anchors.length === 0 ? <p className="text-xs text-muted-foreground">No evaluation anchors configured.</p> : (
          <ul className="space-y-2">
            {anchors.map((item) => (
              <li key={item.anchor_id} className="flex items-center justify-between gap-2 rounded border border-border p-3 text-xs">
                <div className="min-w-0">
                  <p className="font-medium truncate">{item.task_prompt}</p>
                  <p className="text-muted-foreground truncate">{item.domain_tag} · <code>{item.verifier_command}</code> · {item.status}</p>
                </div>
                {item.status === "active" && (
                  <button className={buttonClass}
                    onClick={() => void runAction(() => evolutionApi.retireAnchor(item.anchor_id), "Could not retire anchor.")}>
                    Retire
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>

      {tier2Enabled && (
        <section className="space-y-2">
          <h3 className="text-sm font-semibold">Tier 2 Experiences</h3>
          <div className="flex flex-wrap gap-2">
            <input className={`${inputClass} sm:flex-1`} placeholder="Add user preference note" value={prefContent}
              onChange={(e) => setPrefContent(e.target.value)} />
            <input className={`${inputClass} sm:w-40`} placeholder="Trigger" value={prefTrigger}
              onChange={(e) => setPrefTrigger(e.target.value)} />
            <button className={buttonClass} disabled={!prefContent.trim()}
              onClick={() => void runAction(async () => {
                await evolutionApi.addPreference(prefContent.trim(), prefTrigger.trim() || "general");
                setPrefContent("");
              }, "Could not save preference.")}>
              Add Preference
            </button>
          </div>
          {experiences.length === 0 ? <p className="text-xs text-muted-foreground">No experiences recorded yet.</p> : (
            <ul className="space-y-2">
              {experiences.map((item) => (
                <li key={item.experience_id} className="flex items-center justify-between gap-2 rounded border border-border p-3 text-xs">
                  <div className="min-w-0">
                    <p className="truncate">{item.content_redacted}</p>
                    <p className="text-muted-foreground">
                      {item.kind} · {item.trigger_signature} · util {item.utility_score.toFixed(2)} · hits {item.hit_count} · {item.status}
                    </p>
                  </div>
                  {item.status === "active" && (
                    <button className={buttonClass}
                      onClick={() => void runAction(() => evolutionApi.retireExperience(item.experience_id, item.version), "Retire failed.")}>
                      Retire
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </section>
      )}

      {tier3aEnabled && (
        <section className="space-y-2">
          <h3 className="text-sm font-semibold">Tier 3a Harness Parameters</h3>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-4">
            <input className={inputClass} placeholder="Source trace_id" value={paramTraceId}
              onChange={(e) => setParamTraceId(e.target.value)} />
            <select className={inputClass} value={paramKey} onChange={(e) => setParamKey(e.target.value)}>
              {paramSpecs.map((spec) => (
                <option key={spec.key} value={spec.key}>
                  {spec.key} [{spec.min}..{spec.max}]{spec.current !== null && spec.current !== undefined ? ` (now ${spec.current})` : ""}
                </option>
              ))}
            </select>
            <input className={inputClass} type="number" min={selectedSpec?.min} max={selectedSpec?.max}
              value={paramValue} onChange={(e) => setParamValue(e.target.value)} />
            <div className="flex gap-2">
              <input className={inputClass} placeholder="Rationale" value={paramRationale}
                onChange={(e) => setParamRationale(e.target.value)} />
              <button className={buttonClass} disabled={!paramTraceId.trim() || !paramValue.trim()}
                onClick={() => void runAction(async () => {
                  const num = Number.parseInt(paramValue, 10);
                  if (Number.isNaN(num)) throw new Error("Parameter value must be an integer.");
                  await evolutionApi.proposeParams(paramTraceId.trim(), { [paramKey]: num }, paramRationale.trim());
                  setParamTraceId(""); setParamRationale("");
                }, "Parameter proposal failed.")}>
                Propose
              </button>
            </div>
          </div>
        </section>
      )}
    </div>
  );
}
