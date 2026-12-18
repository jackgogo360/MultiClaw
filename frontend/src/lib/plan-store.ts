import {
  planApi,
  type Message,
  type PlanDataPart,
  type PlanReference,
  type PlanStepStatus,
  type PlanView,
} from "./api";

type Listener = () => void;
type PlanStoreSnapshot = Readonly<{
  sessionId: string | null;
  plans: Readonly<Record<string, PlanView>>;
  loading: Readonly<Record<string, boolean>>;
  errors: Readonly<Record<string, string>>;
}>;
let snapshot: PlanStoreSnapshot = {
  sessionId: null,
  plans: {},
  loading: {},
  errors: {},
};
const listeners = new Set<Listener>();
const refreshEpochs = new Map<string, number>();
let nextRefreshEpoch = 0;
const publish = (next: PlanStoreSnapshot) => {
  snapshot = next;
  listeners.forEach((listener) => listener());
};

const VALID_STEP_STATUSES = new Set<PlanStepStatus>([
  "pending",
  "running",
  "succeeded",
  "failed_retryable",
  "failed_terminal",
  "cancelled",
]);

function normalizeStepStatus(raw: unknown): PlanStepStatus {
  if (typeof raw === "string") {
    if (raw === "not_started") return "pending";
    if (VALID_STEP_STATUSES.has(raw as PlanStepStatus)) {
      return raw as PlanStepStatus;
    }
  }
  return "pending";
}

function normalizePlanView(raw: unknown): PlanView {
  const plan = (raw ?? {}) as Record<string, unknown>;
  const runs = Array.isArray(plan.runs)
    ? (plan.runs as Array<Record<string, unknown>>)
    : [];
  const latestRun = runs[0];
  const latestAttempts = Array.isArray(plan.latest_attempts)
    ? (plan.latest_attempts as Array<Record<string, unknown>>)
    : [];
  const attemptByVersionAndStep = new Map<string, Record<string, unknown>>();
  for (const attempt of latestAttempts) {
    const key = `${String(attempt.plan_version ?? "")}:${String(attempt.step_id ?? "")}`;
    attemptByVersionAndStep.set(key, attempt);
  }

  const rawVersions = Array.isArray(plan.versions)
    ? (plan.versions as Array<Record<string, unknown>>)
    : [];
  const versions = rawVersions.map((ver) => {
    const planVersion = Number(ver.plan_version ?? 1);
    const rawSteps = Array.isArray(ver.steps)
      ? (ver.steps as Array<Record<string, unknown>>)
      : [];
    const stepKeyById = new Map<string, string>();
    for (const s of rawSteps) {
      if (typeof s.step_id === "string" && typeof s.logical_step_key === "string") {
        stepKeyById.set(s.step_id, s.logical_step_key);
      }
    }
    const steps = rawSteps.map((step) => {
      const stepId = String(step.step_id ?? "");
      const attempt = attemptByVersionAndStep.get(`${planVersion}:${stepId}`);
      const rawDeps = Array.isArray(step.depends_on)
        ? step.depends_on
        : Array.isArray(step.dependency_ids)
          ? step.dependency_ids
          : [];
      const dependsOn = rawDeps.map((dep) => {
        const depStr = String(dep);
        return stepKeyById.get(depStr) ?? depStr;
      });
      return {
        step_id: stepId,
        logical_step_key: String(step.logical_step_key ?? stepId),
        ordinal: Number(step.ordinal ?? 1),
        title: String(step.title ?? ""),
        description: String(step.description ?? ""),
        expected_outcome: String(step.expected_outcome ?? ""),
        depends_on: dependsOn,
        status: normalizeStepStatus(step.status ?? attempt?.status),
        attempt:
          typeof step.attempt === "number"
            ? step.attempt
            : typeof attempt?.attempt === "number"
              ? attempt.attempt
              : null,
        result_summary:
          typeof step.result_summary === "string"
            ? step.result_summary
            : typeof attempt?.result_summary === "string"
              ? attempt.result_summary
              : null,
        error_detail:
          typeof step.error_detail === "string"
            ? step.error_detail
            : typeof attempt?.error_detail_redacted === "string"
              ? attempt.error_detail_redacted
              : typeof attempt?.error_detail === "string"
                ? attempt.error_detail
                : null,
      };
    });
    return {
      plan_version: planVersion,
      objective: String(ver.objective ?? ""),
      constraints: Array.isArray(ver.constraints)
        ? ver.constraints.map((c) => String(c))
        : [],
      generation_reason: String(ver.generation_reason ?? ""),
      parent_version:
        typeof ver.parent_version === "number" ? ver.parent_version : null,
      revision_feedback:
        typeof ver.revision_feedback === "string" ? ver.revision_feedback : null,
      content_digest: String(ver.content_digest ?? ""),
      steps,
    };
  });

  const activeRunId =
    plan.active_run_id !== undefined
      ? (plan.active_run_id as string | null)
      : latestRun && typeof latestRun.run_id === "string"
        ? latestRun.run_id
        : null;
  const runStatus =
    plan.run_status !== undefined
      ? (plan.run_status as string | null)
      : latestRun && typeof latestRun.status === "string"
        ? latestRun.status
        : null;
  const cancelRequestedAt =
    plan.cancel_requested_at !== undefined
      ? (plan.cancel_requested_at as number | null)
      : latestRun && typeof latestRun.cancel_requested_at === "number"
        ? latestRun.cancel_requested_at
        : null;
  const summaryRetryAvailable =
    typeof plan.summary_retry_available === "boolean"
      ? plan.summary_retry_available
      : Boolean(
          latestRun &&
            typeof latestRun.status === "string" &&
            ["completed", "failed_terminal", "cancelled"].includes(latestRun.status) &&
            latestRun.final_summary_available === false
        );

  return {
    schema_version: 1,
    plan_id: String(plan.plan_id ?? ""),
    session_id: String(plan.session_id ?? ""),
    status: (plan.status as PlanView["status"]) ?? "awaiting_approval",
    current_version: Number(plan.current_version ?? 1),
    approved_version:
      typeof plan.approved_version === "number" ? plan.approved_version : null,
    aggregate_version: Number(plan.aggregate_version ?? 1),
    active_run_id: activeRunId,
    run_status: runStatus,
    cancel_requested_at: cancelRequestedAt,
    summary_retry_available: summaryRetryAvailable,
    versions,
    decisions: Array.isArray(plan.decisions)
      ? (plan.decisions as PlanView["decisions"])
      : [],
  };
}

function readPlanReference(value: unknown): PlanReference | null {
  if (!value || typeof value !== "object") return null;
  const item = value as Record<string, unknown>;
  if (
    item.schema_version !== 1 ||
    Object.keys(item).some((key) =>
      key === "schema_version" ? false : item[key] == null
    )
  )
    return null;
  if (
    !["tenant_id", "workspace_id", "session_id", "run_id", "plan_id"].every(
      (key) => typeof item[key] === "string" && (item[key] as string).length > 0
    )
  )
    return null;
  if (
    !["plan_version", "aggregate_version"].every(
      (key) =>
        typeof item[key] === "number" &&
        Number.isInteger(item[key]) &&
        (item[key] as number) >= 1
    )
  )
    return null;
  return item as unknown as PlanReference;
}

async function refresh(reference: PlanReference): Promise<void> {
  if (snapshot.sessionId !== reference.session_id) return;
  const key = `${reference.session_id}:${reference.plan_id}`;
  const epoch = ++nextRefreshEpoch;
  refreshEpochs.set(key, epoch);
  publish({
    ...snapshot,
    loading: { ...snapshot.loading, [reference.plan_id]: true },
    errors: { ...snapshot.errors, [reference.plan_id]: "" },
  });
  try {
    const rawPlan = await planApi.get(reference.session_id, reference.plan_id);
    const plan = normalizePlanView(rawPlan);
    if (
      snapshot.sessionId !== reference.session_id ||
      refreshEpochs.get(key) !== epoch
    )
      return;
    const current = snapshot.plans[reference.plan_id];
    if (current && current.aggregate_version > plan.aggregate_version) {
      publish({
        ...snapshot,
        loading: { ...snapshot.loading, [reference.plan_id]: false },
      });
      return;
    }
    publish({
      ...snapshot,
      plans: { ...snapshot.plans, [plan.plan_id]: plan },
      loading: { ...snapshot.loading, [reference.plan_id]: false },
      errors: { ...snapshot.errors, [reference.plan_id]: "" },
    });
  } catch (error) {
    if (
      snapshot.sessionId !== reference.session_id ||
      refreshEpochs.get(key) !== epoch
    )
      return;
    publish({
      ...snapshot,
      loading: { ...snapshot.loading, [reference.plan_id]: false },
      errors: {
        ...snapshot.errors,
        [reference.plan_id]:
          error instanceof Error ? error.message : "Plan refresh failed",
      },
    });
  }
}

export const planStore = {
  subscribe(listener: Listener) {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  getSnapshot() {
    return snapshot;
  },
  reset(sessionId: string | null) {
    refreshEpochs.clear();
    publish({ sessionId, plans: {}, loading: {}, errors: {} });
  },
  async hydrateSession(sessionId: string, messages: Message[]) {
    this.reset(sessionId);
    const refs = messages
      .flatMap((message) => message.parts ?? [])
      .map((part) => part.data)
      .map(readPlanReference)
      .filter((ref): ref is PlanReference => ref !== null);
    await Promise.all(refs.map(refresh));
  },
  acceptDataPart(part: PlanDataPart) {
    const ref = readPlanReference(part.data);
    if (!ref || ref.session_id !== snapshot.sessionId) return;
    const current = snapshot.plans[ref.plan_id];
    if (!current || ref.aggregate_version >= current.aggregate_version)
      void refresh(ref);
  },
  refresh,
};
