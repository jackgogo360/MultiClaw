// Pure TypeScript contracts shared with the web client. Mirrors frontend/src/lib/api.ts.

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

export interface MobileTokenResponse {
  token_type: "Bearer";
  access_token: string;
  expires_at: number;
  user_id: string;
  email: string;
}

export interface MobileBootstrap {
  app_name: string;
  api_version: string;
  auth_modes: string[];
  min_mobile_version: string;
}

export type MobilePlatform = "ios" | "android";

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
  model_calls?: number;
  estimated?: boolean;
  estimated_cost?: number | null;
}

export interface WorkspaceFileEntry {
  path: string;
  name: string;
  kind: "file" | "dir";
  size: number | null;
}

export interface WorkspaceFileContent {
  path: string;
  size: number;
  total_lines?: number;
  start_line?: number;
  end_line?: number;
  content: string;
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

export interface PlanDecisionBody {
  session_id: string;
  decision_id: string;
  plan_version: number;
  expected_version: number;
  action: "approve" | "reject" | "revise";
  feedback: string | null;
}

export type PushEvent =
  | "awaiting_user"
  | "completed"
  | "failed"
  | "proactive_brief"
  | "proactive_alert";

export interface PushDevice {
  device_id: string;
  platform: MobilePlatform;
  provider: "expo";
  events: PushEvent[];
  enabled: boolean;
  created_at: number;
  updated_at: number;
}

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
