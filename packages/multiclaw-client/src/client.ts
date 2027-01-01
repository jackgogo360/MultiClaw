import { ApiError, AuthError, parseErrorResponse } from "./errors";
import type {
  ApprovalRecord,
  Message,
  MobileBootstrap,
  MobilePlatform,
  MobileTokenResponse,
  AccountDeletionRequest,
  AccountDeletionStatus,
  KnowledgeCollection,
  KnowledgeDocument,
  PendingApprovalRecord,
  PushDevice,
  PushEvent,
  PlanDecisionBody,
  PlanView,
  RememberScope,
  RunUsage,
  Session,
  TaskRun,
  WorkspaceDiffResponse,
  WorkspaceFileContent,
  WorkspaceFileEntry,
  ComputerSessionStatus,
  HeartbeatAlert,
  HeartbeatAlertStatus,
  HeartbeatConfigResponse,
  HeartbeatRunResult,
  HeartbeatWatch,
  HeartbeatWatchType,
} from "./types";

export interface ClientOptions {
  /** e.g. "https://host.example.com/api" (no trailing slash). */
  baseUrl: string;
  /** Returns the current Bearer access token, if signed in. */
  getToken?: () => string | null | Promise<string | null>;
  /** Called after any 401 from an authenticated request. */
  onUnauthorized?: () => void;
  /** Override fetch (e.g. `expo/fetch` for streaming on React Native). */
  fetch?: typeof fetch;
}

interface RequestOptions {
  method?: string;
  body?: unknown;
  signal?: AbortSignal;
  auth?: boolean;
}

export function createClient(options: ClientOptions) {
  const baseUrl = options.baseUrl.replace(/\/+$/, "");
  const doFetch = options.fetch ?? fetch;

  async function send(path: string, opts: RequestOptions = {}): Promise<Response> {
    const headers: Record<string, string> = {};
    const isForm = typeof FormData !== "undefined" && opts.body instanceof FormData;
    if (opts.body !== undefined && !isForm) headers["Content-Type"] = "application/json";
    if (opts.auth !== false) {
      const token = await options.getToken?.();
      if (token) headers.Authorization = `Bearer ${token}`;
    }
    const response = await doFetch(`${baseUrl}${path}`, {
      method: opts.method ?? "GET",
      headers,
      body: opts.body === undefined ? undefined : isForm ? (opts.body as FormData) : JSON.stringify(opts.body),
      signal: opts.signal,
    });
    if (response.status === 401) {
      const error = await parseErrorResponse(response);
      if (opts.auth !== false) options.onUnauthorized?.();
      throw new AuthError(error.message);
    }
    if (!response.ok) throw await parseErrorResponse(response);
    return response;
  }

  async function json<T>(path: string, opts: RequestOptions = {}): Promise<T> {
    const response = await send(path, opts);
    if (response.status === 204) return {} as T;
    return (await response.json()) as T;
  }

  const enc = encodeURIComponent;

  return {
    send,
    json,
    bootstrap: () => json<MobileBootstrap>("/mobile/bootstrap", { auth: false }),
    auth: {
      sendCode: (email: string) =>
        json<{ ok: boolean }>("/auth/mobile/send-code", { method: "POST", body: { email }, auth: false }),
      verify: (email: string, code: string, device: { name: string; platform: MobilePlatform }) =>
        json<MobileTokenResponse>("/auth/mobile/verify", {
          method: "POST",
          auth: false,
          body: { email, code, device_name: device.name, platform: device.platform },
        }),
      reauth: (email: string, code: string) =>
        json<MobileTokenResponse>("/auth/mobile/reauth", { method: "POST", body: { email, code } }),
      logout: () => json<{ ok: boolean }>("/auth/mobile/logout", { method: "POST" }),
      me: () => json<{ email?: string; user_id?: string }>("/auth/me"),
    },
    sessions: {
      list: () => json<Session[]>("/sessions"),
      create: (title = "New Chat") => json<Session>("/sessions", { method: "POST", body: { title } }),
      remove: (id: string) => json<{ ok: boolean }>(`/sessions/${enc(id)}`, { method: "DELETE" }),
      messages: (id: string) => json<Message[]>(`/sessions/${enc(id)}/messages`),
      pendingApprovals: (id: string) =>
        json<PendingApprovalRecord[]>(`/sessions/${enc(id)}/pending-approvals`),
    },
    plans: {
      list: (sessionId: string) => json<PlanView[]>(`/sessions/${enc(sessionId)}/plans`),
      get: (sessionId: string, planId: string) =>
        json<PlanView>(`/plans/${enc(planId)}?session_id=${enc(sessionId)}`),
      decision: (planId: string, body: PlanDecisionBody, signal?: AbortSignal) =>
        send(`/plans/${enc(planId)}/decision`, { method: "POST", body, signal }),
    },
    approvals: {
      get: (approvalId: string) => json<ApprovalRecord>(`/approvals/${enc(approvalId)}`),
      submit: (approvalId: string, approved: boolean, version: number, rememberScope: RememberScope = "once") =>
        json<ApprovalRecord>(`/approvals/${enc(approvalId)}/decision`, {
          method: "POST",
          body: { approved, version, remember_scope: rememberScope },
        }),
    },
    runs: {
      /** SSE replay; parse with `readSse`. */
      events: (sessionId: string, runId: string, signal?: AbortSignal, cursor = "0") =>
        send(`/runs/${enc(runId)}/events?session_id=${enc(sessionId)}&cursor=${enc(cursor)}`, { signal }),
      list: (sessionId: string) => json<TaskRun[]>(`/sessions/${enc(sessionId)}/runs`),
      usage: (sessionId: string, runId: string) =>
        json<RunUsage>(`/runs/${enc(runId)}/usage?session_id=${enc(sessionId)}`),
      steer: (sessionId: string, runId: string, message: string) =>
        json<{ status: string }>(`/runs/${enc(runId)}/steer`, {
          method: "POST",
          body: { session_id: sessionId, message },
        }),
      queue: (sessionId: string, message: string) =>
        json<{ queue_id: string; status: string }>(`/sessions/${enc(sessionId)}/queue`, {
          method: "POST",
          body: { message },
        }),
      cancel: (runId: string, sessionId: string) =>
        send(`/runs/${enc(runId)}/cancel`, { method: "POST", body: { session_id: sessionId } }),
    },
    workspace: {
      listFiles: (path = "", maxDepth = 1) => {
        const qs = new URLSearchParams({ max_depth: String(maxDepth) });
        if (path.trim()) qs.set("path", path.trim());
        return json<{ root: string; entries: WorkspaceFileEntry[] }>(`/workspace/files?${qs.toString()}`);
      },
      readFile: (path: string) =>
        json<WorkspaceFileContent>(`/workspace/file?${new URLSearchParams({ path }).toString()}`),
      diff: () => json<WorkspaceDiffResponse>("/workspace/diff"),
    },
    devices: {
      register: (token: string, events?: PushEvent[]) =>
        json<PushDevice>("/mobile/devices/register", { method: "POST", body: { provider: "expo", token, events } }),
      current: () => json<PushDevice | null>("/mobile/devices/current"),
      update: (deviceId: string, body: { enabled?: boolean; events?: PushEvent[] }) =>
        json<PushDevice>(`/mobile/devices/${enc(deviceId)}`, { method: "PATCH", body }),
      remove: (deviceId: string) => json<{ ok: boolean }>(`/mobile/devices/${enc(deviceId)}`, { method: "DELETE" }),
    },
    knowledge: {
      listCollections: () => json<{ collections: KnowledgeCollection[] }>("/knowledge/collections"),
      createCollection: (name: string, description = "") =>
        json<KnowledgeCollection>("/knowledge/collections", { method: "POST", body: { name, description } }),
      listDocuments: (collectionId: string) =>
        json<{ documents: KnowledgeDocument[] }>(`/knowledge/collections/${enc(collectionId)}/documents`),
      /** `form` must contain a `file` field (and optionally `title`). */
      upload: (collectionId: string, form: FormData) =>
        json<KnowledgeDocument>(`/knowledge/collections/${enc(collectionId)}/upload`, { method: "POST", body: form }),
      removeDocument: (documentId: string) =>
        json<{ deleted: boolean }>(`/knowledge/documents/${enc(documentId)}`, { method: "DELETE" }),
    },
    account: {
      requestDeletion: () => json<AccountDeletionRequest>("/account/deletion", { method: "POST" }),
      deletionStatus: () => json<AccountDeletionStatus>("/account/deletion"),
    },
    computer: {
      status: (sessionId: string) =>
        json<ComputerSessionStatus>(`/computer/sessions/${enc(sessionId)}/status`),
      stop: (sessionId: string) =>
        json<{ ok: boolean; session: ComputerSessionStatus }>(
          `/computer/sessions/${enc(sessionId)}/stop`,
          { method: "POST" },
        ),
      screenshotUrl: (sessionId: string, sha256?: string) =>
        `${options.baseUrl.replace(/\/$/, "")}/computer/sessions/${enc(sessionId)}/screenshot${
          sha256 ? `?sha256=${enc(sha256.slice(0, 12))}` : ""
        }`,
    },
    heartbeat: {
      getConfig: () => json<HeartbeatConfigResponse>("/heartbeat/config"),
      updateConfig: (body: Record<string, unknown>) =>
        json<HeartbeatConfigResponse>("/heartbeat/config", { method: "PUT", body }),
      listWatches: () => json<{ watches: HeartbeatWatch[] }>("/heartbeat/watches"),
      createWatch: (body: {
        name: string;
        watch_type: HeartbeatWatchType;
        target: string;
        criteria?: string;
        interval_minutes?: number;
        enabled?: boolean;
      }) => json<HeartbeatWatch>("/heartbeat/watches", { method: "POST", body }),
      updateWatch: (watchId: string, body: Record<string, unknown>) =>
        json<HeartbeatWatch>(`/heartbeat/watches/${enc(watchId)}`, { method: "PATCH", body }),
      deleteWatch: (watchId: string) =>
        json<{ deleted: boolean; watch_id: string }>(`/heartbeat/watches/${enc(watchId)}`, {
          method: "DELETE",
        }),
      listAlerts: (status?: HeartbeatAlertStatus, limit = 50) => {
        const qs = new URLSearchParams({ limit: String(limit) });
        if (status) qs.set("status", status);
        return json<{ alerts: HeartbeatAlert[]; unread_count: number }>(
          `/heartbeat/alerts?${qs.toString()}`,
        );
      },
      getAlert: (alertId: string) => json<HeartbeatAlert>(`/heartbeat/alerts/${enc(alertId)}`),
      actOnAlert: (alertId: string, body: { session_id?: string | null; execute?: boolean } = {}) =>
        json<{
          alert: HeartbeatAlert;
          session_id: string;
          suggested_prompt: string;
          run_started: boolean;
        }>(`/heartbeat/alerts/${enc(alertId)}/act`, { method: "POST", body }),
      dismissAlert: (alertId: string, body: { mute_watch?: boolean } = {}) =>
        json<{
          alert: HeartbeatAlert;
          resolved_memory_ids: string[];
          muted_watch_id: string | null;
          unread_count: number;
        }>(`/heartbeat/alerts/${enc(alertId)}/dismiss`, { method: "POST", body }),
      runNow: (body: { dry_run?: boolean; force_check?: boolean } = { force_check: true }) =>
        json<HeartbeatRunResult>("/heartbeat/run", { method: "POST", body }),
    },
    chat: (body: object, signal?: AbortSignal) => send("/chat", { method: "POST", body, signal }),
  };
}

export type MultiClawClient = ReturnType<typeof createClient>;
export { ApiError, AuthError };
