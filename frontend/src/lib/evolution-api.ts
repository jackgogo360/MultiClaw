import { API_BASE } from "./constants";
import { ensureCsrfToken, invalidateCsrfToken } from "./security";

export interface EvolutionOverview {
  enabled: boolean;
  mode: string;
  allowed_tiers: string[];
  pending: number;
  active_artifacts: number;
  search_tokens_today?: number;
  daily_token_budget?: number;
}
export interface EvolutionProposal {
  proposal_id: string;
  target_tier: string;
  target_key: string;
  status: string;
  version: number;
  candidate_digest: string;
  search_tokens: number;
  created_at: number;
  patch_payload: { action: string; name: string; content: string };
  verifications?: Array<{
    verification_id: string;
    verifier_level: string;
    passed: boolean;
    report: { reasons?: string[]; warnings?: string[]; replay_runs?: number; replay_passes?: number; regression_total?: number; regression_passes?: number; break_even_tasks?: number | null };
  }>;
}
export interface EvolutionArtifact {
  artifact_id: string;
  tier: string;
  target_key: string;
  artifact_version: number;
  status: string;
  version: number;
  content_digest: string;
  hit_count: number;
}

async function request<T>(path: string, body?: object, retry = true): Promise<T> {
  const headers = new Headers();
  if (body) {
    headers.set("Content-Type", "application/json");
    headers.set("X-CSRF-Token", await ensureCsrfToken());
  }
  const response = await fetch(`${API_BASE}/evolution${path}`, {
    credentials: "include", headers, method: body ? "POST" : "GET",
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  if (!response.ok) {
    const failure = await response.json().catch(() => null) as { detail?: unknown } | null;
    if (body && retry && response.status === 403 && failure?.detail === "CSRF validation failed") {
      await invalidateCsrfToken();
      return request<T>(path, body, false);
    }
    const detail = typeof failure?.detail === "string" ? failure.detail.slice(0, 500) : null;
    throw new Error(response.status === 401 ? "Sign in to review evolution." : detail || `Evolution request failed (${response.status}).`);
  }
  return response.json() as Promise<T>;
}

const id = (value: string) => encodeURIComponent(value);

export const evolutionApi = {
  overview: () => request<EvolutionOverview>("/overview"),
  proposals: () => request<{ proposals: EvolutionProposal[] }>("/proposals").then((r) => r.proposals),
  proposal: (proposalId: string) => request<EvolutionProposal>(`/proposals/${id(proposalId)}`),
  approve: (proposalId: string, expectedVersion: number, expectedDigest: string) =>
    request<EvolutionArtifact>(`/proposals/${id(proposalId)}/approve`, { expected_version: expectedVersion, expected_digest: expectedDigest }),
  reject: (proposalId: string, expectedVersion: number) =>
    request<EvolutionProposal>(`/proposals/${id(proposalId)}/reject`, { expected_version: expectedVersion }),
  artifacts: () => request<{ artifacts: EvolutionArtifact[] }>("/artifacts").then((r) => r.artifacts),
  rollback: (artifactId: string, expectedVersion: number) =>
    request<EvolutionArtifact>(`/artifacts/${id(artifactId)}/rollback`, { expected_version: expectedVersion }),
};
