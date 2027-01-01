import { API_BASE } from "./constants";
import { ensureCsrfToken, invalidateCsrfToken } from "./security";

export interface Session {
  id: string;
  title: string;
  status: "active" | "archived";
  created_at: string;
  updated_at: string;
}

export interface Message {
  id: string;
  role: "user" | "assistant";
  content: string;
  created_at?: number | string;
  parts: PersistedMessagePart[];
}

export type PlanStatus = "awaiting_approval" | "approved" | "rejected" | "archived";
export type PlanStepStatus = "pending" | "running" | "succeeded" | "failed_retryable" | "failed_terminal" | "cancelled";
export interface PlanReference {
  schema_version: 1;
  tenant_id: string;
  workspace_id: string;
  session_id: string;
  run_id: string;
  plan_id: string;
  plan_version: number;
  aggregate_version: number;
}
export type PersistedMessagePart = { type: "data-plan-created"; data: PlanReference };
export interface PlanStepView {
  step_id: string; logical_step_key: string; ordinal: number; title: string;
  description: string; expected_outcome: string; depends_on: string[];
  status: PlanStepStatus; attempt: number | null; result_summary: string | null; error_detail: string | null;
}
export interface PlanVersionView {
  plan_version: number; objective: string; constraints: string[]; generation_reason: string;
  parent_version: number | null; revision_feedback: string | null; content_digest: string; steps: PlanStepView[];
}
export interface PlanView {
  schema_version: 1; plan_id: string; session_id: string; status: PlanStatus;
  current_version: number; approved_version: number | null; aggregate_version: number;
  active_run_id: string | null; run_status: string | null; cancel_requested_at: number | null;
  summary_retry_available: boolean; versions: PlanVersionView[];
  decisions: Array<{ decision_id: string; plan_version: number; action: "approve" | "reject" | "revise"; resulting_plan_version: number | null; created_at: number }>;
}
export type PlanDataPart = { type: `data-plan-${"created" | "revised" | "decision" | "step-status" | "run-status"}`; data: PlanReference & Record<string, unknown> };

export interface SecretMetadata {
  providerKind: string;
  providerName: string;
  secretName: string;
  maskedValue: string;
  updatedAt: number;
}

export interface AccountDeletionRequest {
  status: "scheduled";
  job_id: string;
  requested_at: number;
  purge_after: number;
}

export interface AccountDeletionStatus {
  status: "pending_purge";
  purge_after: number;
}

export interface ApprovalRecord {
  approval_id: string;
  status: string;
  version: number;
  expires_at: number;
  resolved_at: number | null;
  remembered_rule_id?: string | null;
}

export type RememberScope = "once" | "session" | "workspace";

export interface PendingApprovalRecord extends ApprovalRecord {
  tool_call_id: string;
  tool_name: string;
  tool_input: Record<string, unknown>;
}

type ApiOptions = RequestInit & {
  basePath?: string;
  csrf?: boolean;
  retryCsrf?: boolean;
};

type ErrorPayload = {
  detail?: unknown;
  code?: string;
  message?: string;
};

export class ApiError extends Error {
  status: number;
  code: string | null;
  retryAfter: number | null;

  constructor({
    status,
    code,
    message,
    retryAfter,
  }: {
    status: number;
    code?: string | null;
    message: string;
    retryAfter?: number | null;
  }) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code ?? null;
    this.retryAfter = retryAfter ?? null;
  }
}

export class AuthError extends ApiError {
  constructor(message = "Unauthorized") {
    super({ status: 401, message });
    this.name = "AuthError";
  }
}

function resolveUrl(path: string, basePath: string) {
  return `${basePath}${path}`;
}

function isMutationMethod(method: string) {
  return !["GET", "HEAD", "OPTIONS"].includes(method.toUpperCase());
}

function parseRetryAfter(value: string | null) {
  if (!value) {
    return null;
  }
  const seconds = Number.parseInt(value, 10);
  return Number.isFinite(seconds) ? seconds : null;
}

async function parseErrorResponse(response: Response) {
  const retryAfter = parseRetryAfter(response.headers.get("Retry-After"));
  const contentType = response.headers.get("content-type") ?? "";
  let payload: ErrorPayload | null = null;
  let fallbackText = "";

  if (contentType.includes("application/json")) {
    payload = (await response.json().catch(() => null)) as ErrorPayload | null;
  } else {
    fallbackText = (await response.text().catch(() => "")).trim();
  }

  const detail = payload?.detail;
  if (typeof detail === "string" && detail) {
    return new ApiError({
      status: response.status,
      code: typeof payload?.code === "string" ? payload.code : null,
      message: detail,
      retryAfter,
    });
  }

  if (detail && typeof detail === "object") {
    const code =
      typeof (detail as { code?: unknown }).code === "string"
        ? (detail as { code: string }).code
        : typeof payload?.code === "string"
          ? payload.code
          : null;
    const message =
      typeof (detail as { message?: unknown }).message === "string"
        ? (detail as { message: string }).message
        : typeof payload?.message === "string"
          ? payload.message
          : `HTTP ${response.status}`;
    return new ApiError({ status: response.status, code, message, retryAfter });
  }

  if (typeof payload?.message === "string" && payload.message) {
    return new ApiError({
      status: response.status,
      code: typeof payload?.code === "string" ? payload.code : null,
      message: payload.message,
      retryAfter,
    });
  }

  return new ApiError({
    status: response.status,
    code: null,
    message: fallbackText || `HTTP ${response.status}`,
    retryAfter,
  });
}

function isCsrfFailure(error: ApiError) {
  return error.status === 403 && error.message === "CSRF validation failed";
}

async function request<T>(path: string, options: ApiOptions = {}): Promise<T> {
  const method = (options.method ?? "GET").toUpperCase();
  const csrf = options.csrf ?? isMutationMethod(method);
  const headers = new Headers(options.headers);

  if (options.body && !(options.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  if (csrf) {
    headers.set("X-CSRF-Token", await ensureCsrfToken());
  }

  const response = await fetch(resolveUrl(path, options.basePath ?? API_BASE), {
    credentials: "include",
    ...options,
    headers,
  });

  if (response.status === 401) {
    const error = await parseErrorResponse(response);
    throw new AuthError(error.message);
  }

  if (!response.ok) {
    const error = await parseErrorResponse(response);
    if (csrf && options.retryCsrf !== false && isCsrfFailure(error)) {
      await invalidateCsrfToken();
      return request<T>(path, { ...options, retryCsrf: false });
    }
    throw error;
  }

  if (response.status === 204) {
    return {} as T;
  }

  return response.json() as Promise<T>;
}

async function streamMutation(path: string, body: object): Promise<Response> {
  const options: ApiOptions = {
    method: "POST",
    body: JSON.stringify(body),
  };
  const headers = new Headers({ "Content-Type": "application/json" });
  headers.set("X-CSRF-Token", await ensureCsrfToken());
  const response = await fetch(resolveUrl(path, API_BASE), { ...options, credentials: "include", headers });
  if (response.status === 401) throw new AuthError((await parseErrorResponse(response)).message);
  if (!response.ok) {
    const error = await parseErrorResponse(response);
    if (isCsrfFailure(error)) {
      await invalidateCsrfToken();
      const retryHeaders = new Headers(headers);
      retryHeaders.set("X-CSRF-Token", await ensureCsrfToken());
      const retry = await fetch(resolveUrl(path, API_BASE), { ...options, credentials: "include", headers: retryHeaders });
      if (!retry.ok) throw await parseErrorResponse(retry);
      return retry;
    }
    throw error;
  }
  return response;
}

export async function consumePlanAction(response: Response, onPart: (part: PlanDataPart) => void): Promise<void> {
  if (!response.body) throw new ApiError({ status: 502, message: "Missing action stream" });
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let finished = false;
  for (;;) {
    const { done, value } = await reader.read();
    buffer += decoder.decode(value, { stream: !done });
    const frames = buffer.split(/\r?\n\r?\n/);
    buffer = frames.pop() ?? "";
    if (done && buffer.trim()) { frames.push(buffer); buffer = ""; }
    for (const frame of frames) {
      const line = frame.split(/\r?\n/).find((item) => item.startsWith("data: "));
      if (!line) continue;
      const payload = JSON.parse(line.slice(6)) as { type?: unknown; data?: unknown; errorText?: unknown };
      if (payload.type === "error") throw new Error(typeof payload.errorText === "string" ? payload.errorText : "Plan action failed");
      if (payload.type === "finish") finished = true;
      if (typeof payload.type === "string" && payload.type.startsWith("data-plan-")) onPart(payload as PlanDataPart);
    }
    if (done) break;
  }
  if (!finished) throw new Error("Plan action stream ended before completion");
}

function formatSecretProvider(providerKind: string, providerName: string) {
  return encodeURIComponent(`${providerKind}:${providerName}`);
}

export const authApi = {
  me: () => request<{ email?: string; user_id?: string }>("/auth/me"),
  sendCode: (email: string) =>
    request<Record<string, never>>("/auth/send-code", {
      method: "POST",
      body: JSON.stringify({ email }),
    }),
  verify: (email: string, code: string) =>
    request<Record<string, never>>("/auth/verify", {
      method: "POST",
      body: JSON.stringify({ email, code }),
    }),
  logout: () => request<Record<string, never>>("/auth/logout", { method: "POST" }),
  sendDeletionRecoveryCode: (email: string) =>
    request<Record<string, never>>("/auth/deletion-recovery/send-code", {
      method: "POST",
      body: JSON.stringify({ email }),
    }),
  verifyDeletionRecoveryCode: (email: string, code: string) =>
    request<Record<string, never>>("/auth/deletion-recovery/verify", {
      method: "POST",
      body: JSON.stringify({ email, code }),
    }),
};

export interface SessionBranchResponse {
  session: Session;
  copied_count: number;
  pending_prompt: string | null;
}

export const sessionApi = {
  list: (params?: { q?: string; include_archived?: boolean }) => {
    const qs = new URLSearchParams();
    if (params?.q?.trim()) qs.set("q", params.q.trim());
    if (params?.include_archived) qs.set("include_archived", "true");
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return request<Session[]>(`/sessions${suffix}`);
  },
  create: () =>
    request<Session>("/sessions", {
      method: "POST",
      body: JSON.stringify({ title: "New Chat" }),
    }),
  del: (id: string) => request<{ ok: boolean }>(`/sessions/${id}`, { method: "DELETE" }),
  messages: (id: string) => request<Message[]>(`/sessions/${id}/messages`),
  pendingApprovals: (id: string) =>
    request<PendingApprovalRecord[]>(`/sessions/${id}/pending-approvals`),
  exportSession: async (id: string, format: "markdown" | "json" = "markdown") => {
    const response = await fetch(
      resolveUrl(`/sessions/${encodeURIComponent(id)}/export?format=${format}`, API_BASE),
      { credentials: "include" }
    );
    if (response.status === 401) throw new AuthError("Unauthorized");
    if (!response.ok) throw await parseErrorResponse(response);
    return response.text();
  },
  branch: (
    id: string,
    body: {
      from_message_id?: string | null;
      edited_content?: string | null;
      mode?: "branch" | "edit" | "regenerate";
      title?: string | null;
    }
  ) =>
    request<SessionBranchResponse>(`/sessions/${encodeURIComponent(id)}/branch`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
};

export const planApi = {
  list: (sessionId: string) => request<PlanView[]>(`/sessions/${sessionId}/plans`),
  get: (sessionId: string, planId: string) => request<PlanView>(`/plans/${planId}?session_id=${encodeURIComponent(sessionId)}`),
  decision: (planId: string, body: object) => streamMutation(`/plans/${planId}/decision`, body),
  rerun: (planId: string, sessionId: string) => streamMutation(`/plans/${planId}/runs`, { session_id: sessionId }),
};

export const runApi = {
  list: (sessionId: string) => request<TaskRun[]>(`/sessions/${encodeURIComponent(sessionId)}/runs`),
  usage: (sessionId: string, runId: string) => request<RunUsage>(`/runs/${encodeURIComponent(runId)}/usage?session_id=${encodeURIComponent(sessionId)}`),
  events: async (sessionId: string, runId: string, signal: AbortSignal, cursor = "0"): Promise<Response> => {
    const response = await fetch(`${API_BASE}/runs/${encodeURIComponent(runId)}/events?session_id=${encodeURIComponent(sessionId)}&cursor=${encodeURIComponent(cursor)}`, { credentials: "include", signal });
    if (!response.ok) throw await parseErrorResponse(response);
    return response;
  },
  steer: (sessionId: string, runId: string, message: string) => request<{ status: string }>(`/runs/${encodeURIComponent(runId)}/steer`, { method: "POST", body: JSON.stringify({ session_id: sessionId, message }) }),
  queue: (sessionId: string, message: string) => request<{ queue_id: string; status: string }>(`/sessions/${encodeURIComponent(sessionId)}/queue`, { method: "POST", body: JSON.stringify({ message }) }),
  queued: (sessionId: string) => request<QueuedTask[]>(`/sessions/${encodeURIComponent(sessionId)}/queue`),
  get: (sessionId: string, runId: string) => request<Record<string, unknown>>(`/runs/${runId}?session_id=${encodeURIComponent(sessionId)}`),
  trace: (runId: string, sessionId: string) =>
    request<RunTraceResponse>(`/runs/${encodeURIComponent(runId)}/trace?session_id=${encodeURIComponent(sessionId)}`),
  fork: (runId: string, sessionId: string, options?: { checkpoint_id?: string; override_message?: string }) =>
    streamMutation(`/runs/${encodeURIComponent(runId)}/fork`, {
      session_id: sessionId,
      ...(options?.checkpoint_id ? { checkpoint_id: options.checkpoint_id } : {}),
      ...(options?.override_message ? { override_message: options.override_message } : {}),
    }),
  cancel: (runId: string, sessionId: string) => streamMutation(`/runs/${runId}/cancel`, { session_id: sessionId }),
  retrySummary: (runId: string, sessionId: string) => streamMutation(`/runs/${runId}/summary/retry`, { session_id: sessionId }),
};

export interface RunTraceEvent {
  kind: "checkpoint" | "tool_execution" | "approval" | "audit" | string;
  item_id: string;
  occurred_at_ms: number;
  phase?: string;
  seq?: number;
  forkable?: boolean;
  tool_name?: string;
  status?: string;
  summary?: string;
  detail?: string;
  event_type?: string;
  payload?: Record<string, unknown>;
}

export interface RunTraceResponse {
  run: {
    run_id: string;
    session_id: string;
    status: string;
    created_at: number;
    updated_at: number;
    finished_at: number | null;
  };
  usage: RunUsage | null;
  timeline: RunTraceEvent[];
}

export interface TaskRun {
  run_id: string;
  session_id: string;
  status: string;
  created_at: number;
  updated_at: number;
  cancel_requested_at: number | null;
}

export interface RunUsage {
  input_tokens?: number;
  output_tokens?: number;
  total_tokens?: number;
  cache_read_tokens?: number;
  cache_write_tokens?: number;
  model_calls?: number;
  estimated?: boolean;
  estimated_cost?: number | null;
  cost_complete?: boolean;
  limits?: { max_run_tokens: number; max_run_seconds: number; tenant_daily_token_limit: number };
}

export interface QueuedTask {
  queue_id: string;
  message: string;
  status: string;
  error?: string | null;
  run_id?: string | null;
  created_at: number;
}

export const secretApi = {
  list: () => request<SecretMetadata[]>("/secrets"),
  put: (providerKind: string, providerName: string, secretName: string, value: string) =>
    request<SecretMetadata>(`/secrets/${formatSecretProvider(providerKind, providerName)}/${encodeURIComponent(secretName)}`, {
      method: "PUT",
      body: JSON.stringify({ value }),
    }),
  del: (providerKind: string, providerName: string, secretName: string) =>
    request<{ ok: boolean }>(`/secrets/${formatSecretProvider(providerKind, providerName)}/${encodeURIComponent(secretName)}`, {
      method: "DELETE",
    }),
  test: (providerKind: string, providerName: string, secretName: string) =>
    request<{ ok: boolean }>(`/secrets/${formatSecretProvider(providerKind, providerName)}/${encodeURIComponent(secretName)}/test`, {
      method: "POST",
    }),
};

export const accountApi = {
  requestDeletion: () => request<AccountDeletionRequest>("/account/deletion", { method: "POST" }),
  status: () => request<AccountDeletionStatus>("/account/deletion", { method: "GET", csrf: false }),
  recover: () => request<{ ok: boolean }>("/account/deletion/recover", { method: "POST" }),
};

export const approveApi = {
  getApproval: (approvalId: string) =>
    request<ApprovalRecord>(`/approvals/${approvalId}`, { method: "GET", csrf: false }),
  submit: (
    approvalId: string,
    approved: boolean,
    version: number,
    rememberScope: RememberScope = "once"
  ) =>
    request<ApprovalRecord>(`/approvals/${approvalId}/decision`, {
      method: "POST",
      body: JSON.stringify({ approved, version, remember_scope: rememberScope }),
    }),
};

export type PlanningMode = "auto" | "always" | "never";

export interface ModelInfo {
  id: string;
  provider: string;
  capability_tags: string[];
  available: boolean;
  is_default: boolean;
}

export interface ModelsResponse {
  default_model: string;
  models: ModelInfo[];
}

export interface PromptTemplate {
  id: string;
  name: string;
  title: string;
  content: string;
  description: string;
}

export interface WorkspaceRule {
  path: string;
  content: string;
  bytes: number;
}

export interface UserPreferences {
  default_model: string | null;
  default_planning_mode: PlanningMode | null;
  fallback_models: string[];
  disabled_mcp_servers: string[];
  disabled_skills: string[];
  custom_instructions?: string | null;
  prompt_templates?: PromptTemplate[];
  updated_at: number;
}

export interface PreferencesUpdateInput {
  default_model: string | null;
  default_planning_mode: PlanningMode | null;
  fallback_models: string[];
  disabled_mcp_servers: string[];
  disabled_skills: string[];
  custom_instructions?: string | null;
  prompt_templates?: PromptTemplate[];
}

export interface SkillCapability {
  name: string;
  description: string;
  enabled: boolean;
}

export interface McpServerCapability {
  name: string;
  status: string;
  tool_count: number;
  enabled: boolean;
}

export interface SandboxCapability {
  ready: boolean;
  mode: string;
  backend_name: string;
  profiles: Record<string, boolean>;
  reason: string;
}

export interface ComputerFrameData {
  schema_version: 1;
  tenant_id: string;
  workspace_id: string;
  session_id: string;
  run_id: string | null;
  computer_session_id: string;
  mode: "browser" | "desktop";
  status: "starting" | "running" | "stopped" | "error";
  url: string;
  title: string;
  sha256: string;
  width: number;
  height: number;
  screenshot_url: string;
  action_count: number;
  last_action: string;
  updated_at: number;
}

export interface ComputerSessionStatus {
  computer_session_id: string;
  session_id: string;
  mode: "browser" | "desktop";
  status: "starting" | "running" | "stopped" | "error";
  url: string;
  title: string;
  action_count: number;
  max_actions_per_run: number;
  width: number;
  height: number;
  last_sha256: string;
  screenshot_url: string;
  last_action: string;
  updated_at: number;
  error_detail: string | null;
}

export interface ComputerUseCapability {
  enabled: boolean;
  mode: "browser" | "desktop";
  browser_ready: boolean;
  desktop_enabled: boolean;
  desktop_ready: boolean;
  ssrf_probe_ok: boolean;
  reason: string;
  vision_models: string[];
}

export interface RuntimeCapabilities {
  skills: SkillCapability[];
  mcp_servers: McpServerCapability[];
  sandbox: SandboxCapability | null;
  computer_use?: ComputerUseCapability | null;
  heartbeat?: { enabled: boolean; poll_interval_seconds: number } | null;
}

export interface ModelUsageStats {
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  model_calls: number;
  estimated_cost?: number;
  cache_read_tokens?: number;
  cache_write_tokens?: number;
  cache_hit_rate?: number;
}

export interface UsageSummary {
  date: string;
  daily_tokens: number;
  daily_limit: number;
  totals: {
    runs: number;
    input_tokens: number;
    output_tokens: number;
    total_tokens: number;
    model_calls: number;
    estimated_cost: number | null;
    cost_complete: boolean;
    cache_read_tokens?: number;
    cache_write_tokens?: number;
    cache_hit_rate?: number;
  };
  by_model: Record<string, ModelUsageStats>;
}

export const modelsApi = {
  list: () => request<ModelsResponse>("/models"),
};

export const preferencesApi = {
  get: () => request<UserPreferences>("/preferences"),
  update: (body: PreferencesUpdateInput) =>
    request<UserPreferences>("/preferences", {
      method: "PUT",
      body: JSON.stringify(body),
    }),
};

export const promptTemplatesApi = {
  list: () => request<{ prompt_templates: PromptTemplate[] }>("/prompt-templates"),
  create: (body: { id?: string; name: string; title?: string; content: string; description?: string }) =>
    request<PromptTemplate>("/prompt-templates", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  del: (templateId: string) =>
    request<{ deleted: boolean; id: string }>(`/prompt-templates/${encodeURIComponent(templateId)}`, {
      method: "DELETE",
    }),
};

export const runtimeApi = {
  capabilities: () => request<RuntimeCapabilities>("/runtime/capabilities"),
};

export const usageApi = {
  summary: () => request<UsageSummary>("/usage/summary"),
};

export interface MemoryItem {
  id: string;
  content: string;
  type: string;
  role: string;
  created_at: number;
  metadata: Record<string, unknown>;
}

export const memoryApi = {
  list: (limit = 100) => request<{ memories: MemoryItem[] }>(`/memories?limit=${limit}`),
  create: (body: { content: string; type?: string; metadata?: Record<string, unknown> }) =>
    request<MemoryItem>("/memories", { method: "POST", body: JSON.stringify(body) }),
  update: (
    memoryId: string,
    body: { content?: string; type?: string; metadata?: Record<string, unknown>; pinned?: boolean }
  ) =>
    request<MemoryItem>(`/memories/${encodeURIComponent(memoryId)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  delete: (memoryId: string) =>
    request<{ deleted: boolean; id: string }>(`/memories/${encodeURIComponent(memoryId)}`, {
      method: "DELETE",
    }),
  distill: (body: { session_id?: string | null; text?: string | null; use_llm?: boolean }) =>
    request<{ distilled: MemoryItem[]; count: number }>("/memories/distill", {
      method: "POST",
      body: JSON.stringify(body),
    }),
};

export interface KnowledgeCollection {
  id: string;
  collection_id: string;
  name: string;
  description: string;
  source_type: string;
  created_at: number;
  updated_at: number;
}

export interface KnowledgeDocument {
  id: string;
  document_id: string;
  collection_id: string;
  title: string;
  source_path: string | null;
  content_hash: string;
  chunk_count: number;
  created_at: number;
  updated_at: number;
  source_format?: string;
}

export interface KnowledgeDocumentChunk {
  chunk_id: string;
  document_id: string;
  collection_id: string;
  document_title: string;
  source_path: string | null;
  chunk_index: number;
  start_line: number;
  end_line: number;
  citation_label: string;
  content: string;
}

export interface KnowledgeSearchHit {
  chunk_id: string;
  document_id: string;
  collection_id: string;
  document_title: string;
  source_path: string | null;
  chunk_index: number;
  content: string;
  score: number;
  rerank_score?: number;
  bm25_score: number;
  vector_score: number | null;
  start_line?: number | null;
  end_line?: number | null;
  citation_label?: string;
}

export interface KnowledgeCitation {
  index: number;
  chunk_id: string;
  document_id: string;
  document_title: string;
  source_path: string | null;
  start_line: number | null;
  end_line: number | null;
  citation_label: string;
}

export interface ChatContextRef {
  kind: "file" | "doc" | "skill";
  ref_id: string;
  label?: string;
  start_line?: number;
  end_line?: number;
  estimated_tokens?: number;
}

export interface ContextRecallItem {
  id?: string;
  kind: "memory" | "knowledge";
  type?: string;
  label: string;
  preview: string;
  pinned?: boolean;
  source_path?: string | null;
  document_id?: string | null;
  start_line?: number | null;
  end_line?: number | null;
}

export interface ContextRecallPayload {
  pinned?: ChatContextRef[];
  memories?: ContextRecallItem[];
  knowledge?: ContextRecallItem[];
}

export const knowledgeApi = {
  listCollections: () => request<{ collections: KnowledgeCollection[] }>("/knowledge/collections"),
  createCollection: (body: { name: string; description?: string; source_type?: "text" | "file" | "workspace" }) =>
    request<KnowledgeCollection>("/knowledge/collections", { method: "POST", body: JSON.stringify(body) }),
  deleteCollection: (collectionId: string) =>
    request<{ deleted: boolean; id: string }>(`/knowledge/collections/${encodeURIComponent(collectionId)}`, {
      method: "DELETE",
    }),
  listDocuments: (collectionId: string) =>
    request<{ documents: KnowledgeDocument[] }>(`/knowledge/collections/${encodeURIComponent(collectionId)}/documents`),
  listAllDocuments: (q = "", limit = 50) => {
    const qs = new URLSearchParams();
    if (q.trim()) qs.set("q", q.trim());
    qs.set("limit", String(limit));
    return request<{ documents: KnowledgeDocument[] }>(`/knowledge/documents?${qs.toString()}`);
  },
  listDocumentChunks: (documentId: string, limit = 200) =>
    request<{ document: KnowledgeDocument; chunks: KnowledgeDocumentChunk[] }>(
      `/knowledge/documents/${encodeURIComponent(documentId)}/chunks?limit=${limit}`
    ),
  upsertDocument: (collectionId: string, body: { title: string; content: string; source_path?: string }) =>
    request<KnowledgeDocument>(`/knowledge/collections/${encodeURIComponent(collectionId)}/documents`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  uploadDocument: (collectionId: string, file: File, title?: string) => {
    const form = new FormData();
    form.append("file", file);
    if (title?.trim()) form.append("title", title.trim());
    return request<KnowledgeDocument>(
      `/knowledge/collections/${encodeURIComponent(collectionId)}/upload`,
      { method: "POST", body: form }
    );
  },
  deleteDocument: (documentId: string) =>
    request<{ deleted: boolean; id: string }>(`/knowledge/documents/${encodeURIComponent(documentId)}`, {
      method: "DELETE",
    }),
  indexWorkspace: (collectionId: string, globs?: string[], pruneMissing = false) =>
    request<{
      indexed_files: number;
      added: number;
      updated: number;
      skipped: number;
      pruned: number;
      documents: KnowledgeDocument[];
    }>(`/knowledge/collections/${encodeURIComponent(collectionId)}/index-workspace`, {
      method: "POST",
      body: JSON.stringify({
        ...(globs ? { globs } : {}),
        prune_missing: pruneMissing,
      }),
    }),
  search: (body: { query: string; collection_id?: string; top_k?: number }) =>
    request<{ hits: KnowledgeSearchHit[]; citations: KnowledgeCitation[] }>("/knowledge/search", {
      method: "POST",
      body: JSON.stringify(body),
    }),
};

export interface WorkspaceFileEntry {
  path: string;
  name: string;
  kind: "file" | "dir";
  size: number | null;
}

export interface WorkspaceDiffFile {
  path: string;
  status: string;
  staged: boolean;
}

export interface WorkspaceDiffResponse {
  is_git_repo: boolean;
  branch: string | null;
  files: WorkspaceDiffFile[];
  diff: string;
  truncated: boolean;
}

export const workspaceApi = {
  listFiles: (path = "", maxDepth = 3) => {
    const qs = new URLSearchParams();
    if (path.trim()) qs.set("path", path.trim());
    qs.set("max_depth", String(maxDepth));
    return request<{ root: string; entries: WorkspaceFileEntry[] }>(`/workspace/files?${qs.toString()}`);
  },
  readFile: (path: string, startLine?: number, endLine?: number) => {
    const qs = new URLSearchParams({ path });
    if (startLine != null) qs.set("start_line", String(startLine));
    if (endLine != null) qs.set("end_line", String(endLine));
    return request<{
      path: string;
      size: number;
      total_lines?: number;
      start_line?: number;
      end_line?: number;
      content: string;
    }>(`/workspace/file?${qs.toString()}`);
  },
  getDiff: (path?: string) => {
    const qs = new URLSearchParams();
    if (path?.trim()) qs.set("path", path.trim());
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return request<WorkspaceDiffResponse>(`/workspace/diff${suffix}`);
  },
  listRules: () => request<{ rules: WorkspaceRule[] }>("/workspace/rules"),
};

export interface AuditLogEntry {
  audit_id: string;
  session_id: string | null;
  run_id: string | null;
  event_type: string;
  status: string;
  tool_name: string | null;
  detail: string;
  created_at: number;
}

export const auditApi = {
  list: (params?: { session_id?: string; tool_name?: string; status?: string; limit?: number }) => {
    const qs = new URLSearchParams();
    if (params?.session_id) qs.set("session_id", params.session_id);
    if (params?.tool_name) qs.set("tool_name", params.tool_name);
    if (params?.status) qs.set("status", params.status);
    if (params?.limit) qs.set("limit", String(params.limit));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return request<{ audit_logs: AuditLogEntry[] }>(`/audit-logs${suffix}`);
  },
};

export interface PermissionRule {
  rule_id: string;
  session_id: string | null;
  scope: "session" | "workspace";
  tool_name: string;
  pattern: Record<string, unknown>;
  effect: "allow" | "deny" | "ask";
  priority: number;
  created_at: number;
}

export const permissionRuleApi = {
  list: (params?: { tool_name?: string; session_id?: string }) => {
    const qs = new URLSearchParams();
    if (params?.tool_name) qs.set("tool_name", params.tool_name);
    if (params?.session_id) qs.set("session_id", params.session_id);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return request<{ rules: PermissionRule[] }>(`/permission-rules${suffix}`);
  },
  create: (body: {
    tool_name: string;
    pattern: Record<string, unknown>;
    effect: "allow" | "deny" | "ask";
    priority?: number;
    session_id?: string | null;
  }) =>
    request<PermissionRule>("/permission-rules", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  delete: (ruleId: string) =>
    request<{ deleted: boolean; rule_id: string }>(`/permission-rules/${encodeURIComponent(ruleId)}`, {
      method: "DELETE",
    }),
};

export interface ScheduledTrigger {
  trigger_id: string;
  session_id: string | null;
  name: string;
  schedule_type: "cron" | "one_off";
  cron_expr: string | null;
  timezone: string;
  next_fire_at_ms: number | null;
  prompt_template: string;
  planning_mode: "auto" | "never" | "always";
  enabled: boolean;
  last_run_id: string | null;
  last_status: string | null;
  version: number;
  created_at: number;
  updated_at: number;
}

export interface TriggerDelivery {
  delivery_id: string;
  trigger_id: string | null;
  webhook_id: string | null;
  scheduled_slot_ms: number | null;
  session_id: string | null;
  run_id: string | null;
  status: string;
  error_detail: string | null;
  created_at: number;
}

export interface WebhookTrigger {
  webhook_id: string;
  session_id: string | null;
  name: string;
  prompt_template: string;
  planning_mode: "auto" | "never" | "always";
  enabled: boolean;
  endpoint_path: string;
  last_triggered_at: number | null;
  created_at: number;
  updated_at: number;
  secret?: string;
}

export type ChannelType = "slack" | "discord" | "feishu" | "wecom" | "webhook";
export type ChannelEventType =
  | "completed"
  | "failed"
  | "awaiting_user"
  | "proactive_brief"
  | "proactive_alert";

export interface NotificationChannel {
  channel_id: string;
  name: string;
  channel_type: ChannelType;
  events: ChannelEventType[];
  enabled: boolean;
  url_preview: string;
  created_at: number;
  updated_at: number;
}

export const triggerApi = {
  list: () => request<{ triggers: ScheduledTrigger[] }>("/triggers"),
  create: (body: {
    name: string;
    schedule_type: "cron" | "one_off";
    cron_expr?: string | null;
    timezone?: string;
    fire_at_ms?: number | null;
    prompt_template: string;
    planning_mode?: "auto" | "never" | "always";
    session_id?: string | null;
    enabled?: boolean;
  }) =>
    request<ScheduledTrigger>("/triggers", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  update: (
    triggerId: string,
    body: {
      name?: string;
      cron_expr?: string | null;
      timezone?: string;
      fire_at_ms?: number | null;
      prompt_template?: string;
      planning_mode?: "auto" | "never" | "always";
      enabled?: boolean;
    }
  ) =>
    request<ScheduledTrigger>(`/triggers/${encodeURIComponent(triggerId)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  delete: (triggerId: string) =>
    request<{ deleted: boolean; trigger_id: string }>(`/triggers/${encodeURIComponent(triggerId)}`, {
      method: "DELETE",
    }),
  listDeliveries: (triggerId: string, limit = 50) =>
    request<{ deliveries: TriggerDelivery[] }>(
      `/triggers/${encodeURIComponent(triggerId)}/deliveries?limit=${limit}`
    ),
};

export const webhookApi = {
  list: () => request<{ webhooks: WebhookTrigger[] }>("/webhooks"),
  create: (body: {
    name: string;
    prompt_template: string;
    planning_mode?: "auto" | "never" | "always";
    session_id?: string | null;
    enabled?: boolean;
  }) =>
    request<WebhookTrigger>("/webhooks", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  rotateSecret: (webhookId: string) =>
    request<WebhookTrigger>(`/webhooks/${encodeURIComponent(webhookId)}/rotate-secret`, {
      method: "POST",
      body: JSON.stringify({}),
    }),
  update: (
    webhookId: string,
    body: {
      name?: string;
      prompt_template?: string;
      planning_mode?: "auto" | "never" | "always";
      enabled?: boolean;
    }
  ) =>
    request<WebhookTrigger>(`/webhooks/${encodeURIComponent(webhookId)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  delete: (webhookId: string) =>
    request<{ deleted: boolean; webhook_id: string }>(`/webhooks/${encodeURIComponent(webhookId)}`, {
      method: "DELETE",
    }),
};

export const channelApi = {
  list: () => request<{ channels: NotificationChannel[] }>("/channels"),
  create: (body: {
    name: string;
    channel_type: ChannelType;
    url: string;
    signing_secret?: string;
    events?: ChannelEventType[];
    enabled?: boolean;
  }) =>
    request<NotificationChannel>("/channels", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  delete: (channelId: string) =>
    request<{ deleted: boolean; channel_id: string }>(`/channels/${encodeURIComponent(channelId)}`, {
      method: "DELETE",
    }),
  test: (channelId: string) =>
    request<{ results: Array<Record<string, unknown>> }>(
      `/channels/${encodeURIComponent(channelId)}/test`,
      {
        method: "POST",
        body: JSON.stringify({}),
      }
    ),
};


export type IMPlatform = "feishu" | "wecom" | "slack";
export type IMTransportMode = "long_conn" | "webhook";
export type IMGatewayStatus = "disconnected" | "connecting" | "connected" | "error";

export interface IMGateway {
  gateway_id: string;
  platform: IMPlatform;
  transport_mode: IMTransportMode;
  name: string;
  enabled: boolean;
  allow_group_mentions: boolean;
  config: Record<string, unknown>;
  credential_preview: string;
  status: IMGatewayStatus;
  last_error_code: string | null;
  created_at: number;
  updated_at: number;
}

export interface IMGatewaysListResponse {
  enabled: boolean;
  allowed_platforms: IMPlatform[];
  gateways: IMGateway[];
}

export interface IMGatewayTestResult {
  ok: boolean;
  preview: string;
  error_code: string | null;
  detail: string | null;
}

export interface IMPairingCodeResponse {
  pairing_id: string;
  gateway_id: string;
  code: string;
  expires_at: number;
}

export interface IMBinding {
  binding_id: string;
  gateway_id: string;
  platform: IMPlatform;
  external_user_id: string;
  external_chat_id: string;
  chat_scope: "dm" | "group";
  active_session_id: string | null;
  status: "active" | "revoked";
  created_at: number;
  updated_at: number;
}

export const imApi = {
  listGateways: () => request<IMGatewaysListResponse>("/im/gateways"),
  createGateway: (body: {
    platform: IMPlatform;
    transport_mode?: IMTransportMode;
    name: string;
    enabled?: boolean;
    allow_group_mentions?: boolean;
    config?: Record<string, unknown>;
    credentials: Record<string, string>;
  }) =>
    request<IMGateway>("/im/gateways", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateGateway: (
    gatewayId: string,
    body: {
      transport_mode?: IMTransportMode;
      name?: string;
      enabled?: boolean;
      allow_group_mentions?: boolean;
      config?: Record<string, unknown>;
      credentials?: Record<string, string>;
    }
  ) =>
    request<IMGateway>(`/im/gateways/${encodeURIComponent(gatewayId)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteGateway: (gatewayId: string) =>
    request<{ ok: boolean }>(`/im/gateways/${encodeURIComponent(gatewayId)}`, {
      method: "DELETE",
    }),
  testGateway: (gatewayId: string) =>
    request<IMGatewayTestResult>(`/im/gateways/${encodeURIComponent(gatewayId)}/test`, {
      method: "POST",
    }),
  issuePairingCode: (gatewayId: string) =>
    request<IMPairingCodeResponse>(
      `/im/gateways/${encodeURIComponent(gatewayId)}/pairing-code`,
      { method: "POST" }
    ),
  listBindings: (gatewayId?: string, includeRevoked = false) => {
    const qs = new URLSearchParams();
    if (gatewayId) qs.set("gateway_id", gatewayId);
    if (includeRevoked) qs.set("include_revoked", "true");
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return request<IMBinding[]>(`/im/bindings${suffix}`);
  },
  revokeBinding: (bindingId: string) =>
    request<{ ok: boolean }>(`/im/bindings/${encodeURIComponent(bindingId)}`, {
      method: "DELETE",
    }),
};

export const computerApi = {
  status: (sessionId: string) =>
    request<ComputerSessionStatus>(
      `/computer/sessions/${encodeURIComponent(sessionId)}/status`
    ),
  stop: (sessionId: string) =>
    request<{ ok: boolean; session: ComputerSessionStatus }>(
      `/computer/sessions/${encodeURIComponent(sessionId)}/stop`,
      { method: "POST" }
    ),
  screenshotUrl: (sessionId: string, sha256?: string) =>
    `${API_BASE}/computer/sessions/${encodeURIComponent(sessionId)}/screenshot${
      sha256 ? `?sha256=${encodeURIComponent(sha256.slice(0, 12))}` : ""
    }`,
};

export type HeartbeatWatchType = "url" | "topic";
export type HeartbeatAlertCategory =
  | "morning_brief"
  | "watch_update"
  | "memory_reminder"
  | "workspace_digest";
export type HeartbeatAlertStatus = "unread" | "acted" | "dismissed";

export interface HeartbeatConfig {
  runtime_enabled: boolean;
  min_watch_interval_minutes: number;
  max_watches_per_tenant: number;
  enabled: boolean;
  interval_minutes: number;
  morning_brief_enabled: boolean;
  morning_brief_cron: string;
  timezone: string;
  quiet_hours_start: string | null;
  quiet_hours_end: string | null;
  max_notifications_per_day: number;
  daily_token_budget: number;
  next_check_at_ms: number | null;
  last_checked_at_ms: number | null;
  last_morning_brief_day: string | null;
  updated_at: number;
}

export interface HeartbeatUsageDaily {
  day_utc: string;
  tokens_used: number;
  notifications_sent: number;
}

export interface HeartbeatConfigResponse {
  config: HeartbeatConfig;
  usage: HeartbeatUsageDaily;
  unread_count: number;
}

export interface HeartbeatWatch {
  watch_id: string;
  name: string;
  watch_type: HeartbeatWatchType;
  target: string;
  criteria: string;
  interval_minutes: number;
  next_check_at_ms: number | null;
  last_checked_at_ms: number | null;
  last_content_hash: string | null;
  enabled: boolean;
  created_at: number;
  updated_at: number;
}

export interface HeartbeatAlert {
  alert_id: string;
  category: HeartbeatAlertCategory;
  dedupe_key: string;
  title: string;
  summary: string;
  evidence: Record<string, unknown>;
  suggested_prompt: string;
  session_id: string | null;
  status: HeartbeatAlertStatus;
  created_at: number;
  updated_at: number;
}

export interface HeartbeatRunResult {
  status: string;
  deltas_count: number;
  morning_brief_due: boolean;
  tokens_used: number;
  alerts: HeartbeatAlert[];
  error_detail: string | null;
}

export const heartbeatApi = {
  getConfig: () => request<HeartbeatConfigResponse>("/heartbeat/config"),
  updateConfig: (body: {
    enabled?: boolean;
    interval_minutes?: number;
    morning_brief_enabled?: boolean;
    morning_brief_cron?: string;
    timezone?: string;
    quiet_hours_start?: string | null;
    quiet_hours_end?: string | null;
    clear_quiet_hours?: boolean;
    max_notifications_per_day?: number;
    daily_token_budget?: number;
  }) =>
    request<HeartbeatConfigResponse>("/heartbeat/config", {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  listWatches: () => request<{ watches: HeartbeatWatch[] }>("/heartbeat/watches"),
  createWatch: (body: {
    name: string;
    watch_type: HeartbeatWatchType;
    target: string;
    criteria?: string;
    interval_minutes?: number;
    enabled?: boolean;
  }) =>
    request<HeartbeatWatch>("/heartbeat/watches", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateWatch: (
    watchId: string,
    body: {
      name?: string;
      criteria?: string;
      interval_minutes?: number;
      enabled?: boolean;
    }
  ) =>
    request<HeartbeatWatch>(`/heartbeat/watches/${encodeURIComponent(watchId)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteWatch: (watchId: string) =>
    request<{ deleted: boolean; watch_id: string }>(
      `/heartbeat/watches/${encodeURIComponent(watchId)}`,
      { method: "DELETE" }
    ),
  listAlerts: (status?: HeartbeatAlertStatus, limit = 50) => {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (status) qs.set("status", status);
    return request<{ alerts: HeartbeatAlert[]; unread_count: number }>(
      `/heartbeat/alerts?${qs.toString()}`
    );
  },
  actOnAlert: (alertId: string, body?: { session_id?: string | null; execute?: boolean }) =>
    request<{
      alert: HeartbeatAlert;
      session_id: string;
      suggested_prompt: string;
      run_started: boolean;
    }>(`/heartbeat/alerts/${encodeURIComponent(alertId)}/act`, {
      method: "POST",
      body: JSON.stringify(body ?? {}),
    }),
  dismissAlert: (alertId: string, body?: { mute_watch?: boolean }) =>
    request<{
      alert: HeartbeatAlert;
      resolved_memory_ids: string[];
      muted_watch_id: string | null;
      unread_count: number;
    }>(`/heartbeat/alerts/${encodeURIComponent(alertId)}/dismiss`, {
      method: "POST",
      body: JSON.stringify(body ?? {}),
    }),
  runNow: (body?: { dry_run?: boolean; force_check?: boolean }) =>
    request<HeartbeatRunResult>("/heartbeat/run", {
      method: "POST",
      body: JSON.stringify(body ?? { dry_run: false, force_check: true }),
    }),
};
