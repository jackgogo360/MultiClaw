import {
  ApiError,
  applyChunk,
  createAssistantMessage,
  messageFromHistory,
  normalizePlanView,
  readSse,
  type PendingApprovalRecord,
  type PlanDecisionBody,
  type PlanReference,
  type PlanView,
  type RememberScope,
  type UiMessage,
} from "@multiclaw/client";
import { useCallback, useEffect, useRef, useState } from "react";
import { AppState } from "react-native";
import { randomId } from "@/services/ids";
import { useClient } from "@/stores/auth";

const ACTIVE_RUN_STATUSES = new Set(["pending", "running", "resuming", "awaiting_user"]);
const FLUSH_INTERVAL_MS = 40;

export interface ChatSessionState {
  messages: UiMessage[];
  approvals: PendingApprovalRecord[];
  plans: Record<string, PlanView>;
  runId: string | null;
  streaming: boolean;
  loading: boolean;
  error: string | null;
  notice: string | null;
}

export function useChatSession(sessionId: string) {
  const client = useClient();
  const [state, setState] = useState<ChatSessionState>({
    messages: [],
    approvals: [],
    plans: {},
    runId: null,
    streaming: false,
    loading: true,
    error: null,
    notice: null,
  });
  const patch = useCallback((next: Partial<ChatSessionState>) => setState((s) => ({ ...s, ...next })), []);

  const abortRef = useRef<AbortController | null>(null);
  const runIdRef = useRef<string | null>(null);
  const cursorRef = useRef<string | null>(null);
  const mountedRef = useRef(true);
  const messagesRef = useRef<UiMessage[]>(state.messages);
  useEffect(() => {
    messagesRef.current = state.messages;
  }, [state.messages]);

  const refreshApprovals = useCallback(async () => {
    const approvals = await client.sessions.pendingApprovals(sessionId).catch(() => null);
    if (approvals && mountedRef.current) patch({ approvals });
  }, [client, sessionId, patch]);

  const refreshPlan = useCallback(
    async (reference: PlanReference) => {
      const raw = await client.plans.get(sessionId, reference.plan_id).catch(() => null);
      if (!raw || !mountedRef.current) return;
      const plan = normalizePlanView(raw);
      setState((s) => {
        const current = s.plans[plan.plan_id];
        if (current && current.aggregate_version > plan.aggregate_version) return s;
        return { ...s, plans: { ...s.plans, [plan.plan_id]: plan } };
      });
    },
    [client, sessionId],
  );

  /** Read an SSE response into the assistant message `assistantId`, throttling UI commits. */
  const consume = useCallback(
    async (response: Response, assistantId: string, signal: AbortSignal) => {
      if (!response.body) throw new ApiError({ status: 502, message: "Missing stream" });
      let current: UiMessage | null = null;
      let timer: ReturnType<typeof setTimeout> | null = null;
      const flush = () => {
        timer = null;
        const snapshot = current;
        if (!snapshot || !mountedRef.current) return;
        setState((s) => ({ ...s, messages: s.messages.map((m) => (m.id === assistantId ? snapshot : m)) }));
      };
      const schedule = () => {
        if (!timer) timer = setTimeout(flush, FLUSH_INTERVAL_MS);
      };
      current = messagesRef.current.find((m) => m.id === assistantId) ?? null;
      try {
        for await (const event of readSse<Record<string, unknown>>(response.body, signal)) {
          if (event.id) cursorRef.current = event.id;
          const base: UiMessage = current ?? createAssistantMessage(assistantId);
          const { message, effects } = applyChunk(base, event.data);
          current = message;
          schedule();
          if (effects.runId) {
            runIdRef.current = effects.runId;
            patch({ runId: effects.runId });
          }
          if (effects.approvalRequested) void refreshApprovals();
          if (effects.planReference) void refreshPlan(effects.planReference);
        }
      } finally {
        if (timer) clearTimeout(timer);
        flush();
      }
    },
    [patch, refreshApprovals, refreshPlan],
  );

  const runStream = useCallback(
    async (open: (signal: AbortSignal) => Promise<Response>, assistantId: string) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      patch({ streaming: true, error: null });
      try {
        await consume(await open(controller.signal), assistantId, controller.signal);
      } catch (error) {
        if (!controller.signal.aborted && mountedRef.current) {
          patch({ error: error instanceof Error ? error.message : "连接中断" });
        }
      } finally {
        if (abortRef.current === controller) {
          abortRef.current = null;
          if (mountedRef.current) patch({ streaming: false });
          void refreshApprovals();
        }
      }
    },
    [consume, patch, refreshApprovals],
  );

  /** Re-attach to an active run via the replay endpoint (cursor-based catch-up). */
  const reconnect = useCallback(
    async (runId: string) => {
      const cursor = cursorRef.current;
      const assistantId = `run:${runId}`;
      setState((s) => {
        // Without a cursor the replay starts from the beginning: rebuild the message.
        const others = s.messages.filter((m) => m.id !== assistantId && !(cursor === null && m.status === "streaming"));
        const existing = cursor ? s.messages.find((m) => m.id === assistantId) : undefined;
        return { ...s, messages: [...others, existing ?? createAssistantMessage(assistantId)] };
      });
      await runStream((signal) => client.runs.events(sessionId, runId, signal, cursor ?? "0"), assistantId);
    },
    [client, sessionId, runStream],
  );

  /** Fetch history, approvals, plans and runs; only sets state after the network round trip. */
  const fetchAll = useCallback(async () => {
    try {
      const [history, approvals, plans, runs] = await Promise.all([
        client.sessions.messages(sessionId),
        client.sessions.pendingApprovals(sessionId),
        client.plans.list(sessionId),
        client.runs.list(sessionId),
      ]);
      if (!mountedRef.current) return;
      const planMap: Record<string, PlanView> = {};
      for (const raw of plans) {
        const plan = normalizePlanView(raw);
        planMap[plan.plan_id] = plan;
      }
      const latest = runs[0];
      const activeRun = latest && ACTIVE_RUN_STATUSES.has(latest.status) ? latest.run_id : null;
      runIdRef.current = activeRun;
      patch({ messages: history.map(messageFromHistory), approvals, plans: planMap, runId: activeRun, loading: false });
      if (activeRun && !abortRef.current) {
        cursorRef.current = null;
        void reconnect(activeRun);
      }
    } catch (error) {
      if (mountedRef.current) patch({ loading: false, error: error instanceof Error ? error.message : "加载失败" });
    }
  }, [client, sessionId, patch, reconnect]);

  const load = useCallback(async () => {
    patch({ loading: true, error: null });
    await fetchAll();
  }, [patch, fetchAll]);

  useEffect(() => {
    mountedRef.current = true;
    // Initial state already has loading=true.
    // State updates inside happen only after the awaited network request.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void fetchAll();
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, [fetchAll]);

  /** Re-sync with the server: catch up an active run from the cursor, or reload if it ended. */
  const syncRun = useCallback(async () => {
    void refreshApprovals();
    const runs = await client.runs.list(sessionId).catch(() => null);
    if (!runs || !mountedRef.current) return;
    const latest = runs[0];
    if (latest && ACTIVE_RUN_STATUSES.has(latest.status)) {
      if (latest.run_id !== runIdRef.current) cursorRef.current = null;
      runIdRef.current = latest.run_id;
      patch({ runId: latest.run_id });
      await reconnect(latest.run_id);
    } else {
      runIdRef.current = null;
      cursorRef.current = null;
      await load();
    }
  }, [client, sessionId, patch, reconnect, refreshApprovals, load]);

  // iOS/Android drop long-lived connections in the background. On return,
  // catch up from the last cursor, or reload history if the run is over.
  useEffect(() => {
    let previous = AppState.currentState;
    const subscription = AppState.addEventListener("change", (next) => {
      const resumed = previous !== "active" && next === "active";
      previous = next;
      if (next === "background") abortRef.current?.abort();
      if (resumed) void syncRun();
    });
    return () => subscription.remove();
  }, [syncRun]);

  const send = useCallback(
    async (text: string) => {
      const message = text.trim();
      if (!message) return;
      const assistantId = randomId();
      cursorRef.current = null;
      setState((s) => ({
        ...s,
        messages: [
          ...s.messages,
          { id: randomId(), role: "user", parts: [{ kind: "text", id: "t", text: message }], status: "done", errorText: null },
          createAssistantMessage(assistantId),
        ],
      }));
      await runStream((signal) => client.chat({ message, session_id: sessionId }, signal), assistantId);
    },
    [client, sessionId, runStream],
  );

  const steer = useCallback(
    async (text: string) => {
      const runId = runIdRef.current;
      if (!runId || !text.trim()) return;
      try {
        await client.runs.steer(sessionId, runId, text.trim());
        patch({ notice: "已发送补充指令" });
      } catch (error) {
        patch({ error: error instanceof Error ? error.message : "发送失败" });
      }
    },
    [client, sessionId, patch],
  );

  const cancel = useCallback(async () => {
    const runId = runIdRef.current;
    if (!runId) return;
    try {
      const response = await client.runs.cancel(runId, sessionId);
      await response.text().catch(() => "");
      patch({ notice: "已请求停止" });
    } catch (error) {
      patch({ error: error instanceof Error ? error.message : "停止失败" });
    }
  }, [client, sessionId, patch]);

  const decideApproval = useCallback(
    async (approval: PendingApprovalRecord, approved: boolean, scope: RememberScope) => {
      try {
        await client.approvals.submit(approval.approval_id, approved, approval.version, scope);
        patch({ notice: approved ? "已批准" : "已拒绝" });
      } catch (error) {
        // Another device may have resolved it first; never replay a stale version.
        if (error instanceof ApiError && (error.status === 409 || error.status === 410)) {
          patch({ notice: error.status === 409 ? "该审批已在其他设备处理" : "该审批已过期" });
        } else {
          patch({ error: error instanceof Error ? error.message : "提交失败" });
        }
      } finally {
        await refreshApprovals();
      }
    },
    [client, patch, refreshApprovals],
  );

  const decidePlan = useCallback(
    async (plan: PlanView, reference: PlanReference, action: PlanDecisionBody["action"], feedback: string | null) => {
      const body: PlanDecisionBody = {
        session_id: sessionId,
        decision_id: randomId(),
        plan_version: plan.current_version,
        expected_version: plan.aggregate_version,
        action,
        feedback,
      };
      try {
        const response = await client.plans.decision(plan.plan_id, body);
        const assistantId = randomId();
        setState((s) => ({ ...s, messages: [...s.messages, createAssistantMessage(assistantId)] }));
        cursorRef.current = null;
        await runStream(async () => response, assistantId);
        // Drop the placeholder if the decision stream carried no visible content.
        setState((s) => ({
          ...s,
          messages: s.messages.filter((m) => m.id !== assistantId || m.parts.length > 0 || m.errorText),
        }));
        // Execution may continue in the background after the decision stream ends.
        await syncRun();
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) patch({ notice: "计划已变更，请查看最新版本" });
        else patch({ error: error instanceof Error ? error.message : "计划操作失败" });
      } finally {
        await refreshPlan(reference);
      }
    },
    [client, sessionId, patch, refreshPlan, runStream, syncRun],
  );

  return {
    ...state,
    reload: load,
    sync: syncRun,
    send,
    steer,
    cancel,
    decideApproval,
    decidePlan,
    refreshPlan,
    clearNotice: () => patch({ notice: null, error: null }),
  };
}
