import { type ReactNode, useMemo, useState, useSyncExternalStore } from "react";
import type { UIMessage } from "@ai-sdk/react";
import {
  ThreadPrimitive,
  ComposerPrimitive,
  MessagePrimitive,
  useAuiEvent,
  useAuiState,
  makeAssistantDataUI,
} from "@assistant-ui/react";
import type {
  ChatContextRef,
  ContextRecallItem,
  ContextRecallPayload,
  PlanReference,
  PlanningMode,
} from "@/lib/api";
import { runApi, sessionApi } from "@/lib/api";
import { artifactStore, type PreviewArtifact } from "@/lib/artifact-store";
import { chatStore } from "@/lib/chat-store";
import { preferencesStore } from "@/lib/preferences-store";
import { sessionStore } from "@/lib/session-store";
import { PlanCard } from "@/components/plan/PlanCard";
import { MarkdownTextPrimitive } from "@assistant-ui/react-markdown";
import remarkGfm from "remark-gfm";
import { ToolFallback } from "./tool-fallback";
import { ComposerContextBar } from "./ComposerContextBar";

type ToolLikePart = {
  type?: string;
  toolName?: string;
  status?: { type?: string; reason?: string };
};

const PlanCreatedUI = makeAssistantDataUI<PlanReference>({
  name: "plan-created",
  render: ({ data }) => <PlanCard reference={data} />,
});

const ContextRecallUI = makeAssistantDataUI<ContextRecallPayload>({
  name: "context-recall",
  render: ({ data }) => {
    const pinned: ChatContextRef[] = Array.isArray(data?.pinned) ? data.pinned : [];
    const memories: ContextRecallItem[] = Array.isArray(data?.memories) ? data.memories : [];
    const knowledge: ContextRecallItem[] = Array.isArray(data?.knowledge) ? data.knowledge : [];
    const total = pinned.length + memories.length + knowledge.length;
    if (total === 0) return null;

    return (
      <details className="mb-2 rounded-lg border border-border/70 bg-background/70 px-2.5 py-1.5 text-[11px] text-muted-foreground">
        <summary className="cursor-pointer select-none font-medium text-foreground/90">
          Context Used · {total} ({pinned.length} pinned · {memories.length} memories · {knowledge.length} citations)
        </summary>
        <div className="mt-2 space-y-1.5">
          {pinned.length > 0 && (
            <div className="flex flex-wrap gap-1">
              {pinned.map((item, idx) =>
                item.kind === "file" ? (
                  <button
                    key={`${item.kind}:${item.ref_id}:${idx}`}
                    type="button"
                    onClick={() => artifactStore.openFile(item.ref_id, item.start_line, item.end_line)}
                    className="rounded border border-accent/40 bg-accent/10 px-1.5 py-0.5 font-mono text-[10px] text-accent hover:bg-accent/20"
                  >
                    @{item.label || item.ref_id}
                  </button>
                ) : (
                  <span
                    key={`${item.kind}:${item.ref_id}:${idx}`}
                    className="rounded border border-border bg-elevated px-1.5 py-0.5 font-mono text-[10px] text-foreground"
                  >
                    {item.label || item.ref_id}
                  </span>
                )
              )}
            </div>
          )}
          {memories.map((mem, idx) => (
            <div key={mem.id || idx} className="rounded border border-border/60 bg-input px-2 py-1">
              <span className="mr-1.5 rounded bg-elevated px-1 py-0.5 text-[10px] text-accent">
                {mem.pinned ? "★ " : ""}
                {mem.type || "memory"}
              </span>
              <span className="text-foreground/90">{mem.preview}</span>
            </div>
          ))}
          {knowledge.map((cit, idx) => (
            <div key={cit.id || idx} className="rounded border border-border/60 bg-input px-2 py-1">
              {cit.source_path ? (
                <button
                  type="button"
                  onClick={() => artifactStore.openFile(cit.source_path!, cit.start_line, cit.end_line)}
                  className="mr-1.5 font-mono text-[10px] text-accent hover:underline"
                >
                  [{idx + 1}] {cit.label}
                </button>
              ) : (
                <span className="mr-1.5 font-mono text-[10px] text-accent">
                  [{idx + 1}] {cit.label}
                </span>
              )}
              <span className="text-foreground/80">{cit.preview}</span>
            </div>
          ))}
        </div>
      </details>
    );
  },
});

function ToolGroupBlock({
  indices,
  children,
}: {
  indices: readonly number[];
  children: ReactNode;
}) {
  const parts = useAuiState((s) => s.message.parts) as readonly ToolLikePart[];
  const toolParts = indices
    .map((i) => parts[i])
    .filter((p): p is ToolLikePart => p?.type === "tool-call");

  const toolNames = toolParts.map((p) => p.toolName ?? "tool");
  const running = toolParts.some((p) => p.status?.type === "running");
  const requiresAction = toolParts.some(
    (p) => p.status?.type === "requires-action"
  );
  const active = running || requiresAction;

  const label =
    toolNames.length > 1
      ? `${toolNames[toolNames.length - 1]} 等 ${toolNames.length} 个工具`
      : toolNames[0] ?? "工具";

  return (
    <details className="my-2 rounded-xl border border-border/60 bg-elevated/40" open={active}>
      <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2 text-xs text-muted-foreground marker:content-none">
        <span className="inline-flex h-2 w-2 shrink-0 rounded-full bg-accent/80" />
        <span className="font-mono text-foreground/90">{label}</span>
        <span className="ml-auto shrink-0 text-[10px] uppercase tracking-wide text-muted-foreground/80">
          {requiresAction ? "Needs approval" : running ? "Running" : "Done"}
        </span>
      </summary>
      <div className="border-t border-border/50 px-3 py-2">{children}</div>
    </details>
  );
}

type PartLike = { type?: string };

function groupAllTools(
  parts: readonly PartLike[],
): { groupKey: string | undefined; indices: number[] }[] {
  const toolIndices: number[] = [];
  const otherGroups: { groupKey: string | undefined; indices: number[] }[] = [];

  for (let i = 0; i < parts.length; i++) {
    if (parts[i].type === "tool-call") {
      toolIndices.push(i);
    } else {
      otherGroups.push({ groupKey: undefined, indices: [i] });
    }
  }

  if (toolIndices.length === 0) return otherGroups;

  return [
    { groupKey: "all-tools", indices: toolIndices },
    ...otherGroups,
  ];
}

function LoadingDots() {
  return (
    <div className="flex items-center gap-1.5 py-2">
      <span
        className="inline-block h-1.5 w-1.5 rounded-full bg-muted-foreground/60"
        style={{ animation: "blink-dot 1.4s ease-in-out infinite", animationDelay: "0ms" }}
      />
      <span
        className="inline-block h-1.5 w-1.5 rounded-full bg-muted-foreground/60"
        style={{ animation: "blink-dot 1.4s ease-in-out infinite", animationDelay: "200ms" }}
      />
      <span
        className="inline-block h-1.5 w-1.5 rounded-full bg-muted-foreground/60"
        style={{ animation: "blink-dot 1.4s ease-in-out infinite", animationDelay: "400ms" }}
      />
    </div>
  );
}

function AssistantBubble() {
  const parts = useAuiState((s) => s.message.parts) as readonly PartLike[];
  const isRunning = useAuiState((s) => s.thread.isRunning);

  const groupingFunction = useMemo(() => groupAllTools, []);

  if (parts.length === 0 && isRunning) {
    return <LoadingDots />;
  }

  return (
    <MessagePrimitive.Unstable_PartsGrouped
      groupingFunction={groupingFunction}
      components={{
        Text: () => <MarkdownTextPrimitive className="aui-md" smooth remarkPlugins={[remarkGfm]} />,
        tools: {
          Override: ToolFallback,
        },
        Group: ({ groupKey, indices, children }) => {
          if (groupKey === "all-tools") {
            return (
              <ToolGroupBlock indices={indices}>
                {children}
              </ToolGroupBlock>
            );
          }
          return <>{children}</>;
        },
      }}
    />
  );
}

function ChatStatusBar({
  chatError,
  requestState,
}: {
  chatError: string | null;
  requestState: "idle" | "sending" | "streaming";
}) {
  const isRunning = useAuiState((state) => state.thread.isRunning);

  if (chatError) {
    return (
      <div className="border-b border-danger/20 bg-danger/10 px-4 py-2 text-sm text-danger">
        Request failed: {chatError}
      </div>
    );
  }

  if (requestState === "sending") {
    return (
      <div className="border-b border-border bg-elevated px-4 py-2 text-sm text-muted-foreground">
        Sending request to backend...
      </div>
    );
  }

  if (requestState === "streaming" || isRunning) {
    return (
      <div className="border-b border-border bg-elevated px-4 py-2 text-sm text-muted-foreground">
        Backend accepted the request. Waiting for model output...
      </div>
    );
  }

  return null;
}

function SendButton({ requestState }: { requestState: "idle" | "sending" | "streaming" }) {
  const isRunning = useAuiState((state) => state.thread.isRunning);
  const label =
    requestState === "sending"
      ? "Sending..."
      : requestState === "streaming" || isRunning
        ? "Thinking..."
        : "Send";

  return (
    <>{label}</>
  );
}

function ComposerControls() {
  const prefs = useSyncExternalStore(
    preferencesStore.subscribe,
    preferencesStore.getSnapshot,
    preferencesStore.getSnapshot
  );
  const activeModel = prefs.selectedModel ?? prefs.defaultModel;
  const activePlanning =
    prefs.planningMode ?? prefs.preferences?.default_planning_mode ?? "auto";

  return (
    <div className="flex flex-wrap items-center gap-2">
      {prefs.models.length > 0 && (
        <select
          aria-label="Model"
          value={activeModel}
          onChange={(event) => {
            const next = event.target.value;
            preferencesStore.setSelectedModel(
              next === prefs.defaultModel ? null : next
            );
          }}
          className="rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs text-foreground outline-none focus:border-accent"
        >
          {prefs.models.map((item) => (
            <option key={item.id} value={item.id}>
              {item.id}
              {item.available ? "" : " (needs key)"}
            </option>
          ))}
        </select>
      )}
      <select
        aria-label="Planning mode"
        value={activePlanning}
        onChange={(event) => {
          const next = event.target.value as PlanningMode;
          const savedDefault = prefs.preferences?.default_planning_mode ?? "auto";
          preferencesStore.setPlanningMode(next === savedDefault ? null : next);
        }}
        className="rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs text-muted-foreground outline-none focus:border-accent focus:text-foreground"
      >
        <option value="auto">Plan: Auto</option>
        <option value="always">Plan: Always</option>
        <option value="never">Plan: Direct</option>
      </select>
    </div>
  );
}

function extractPreviewArtifact(text: string): PreviewArtifact | null {
  const match = text.match(/```(html|svg|mermaid)\s*\n([\s\S]*?)```/i);
  if (!match) return null;
  const lang = match[1].toLowerCase() as "html" | "svg" | "mermaid";
  const body = match[2].trim();
  if (!body) return null;
  return {
    title: `${lang.toUpperCase()} Artifact`,
    kind: lang,
    content: body,
  };
}

function readMessageText(parts: readonly PartLike[]): string {
  return parts
    .filter((p): p is { type: "text"; text: string } => p?.type === "text" && typeof (p as { text?: unknown }).text === "string")
    .map((p) => p.text)
    .join("\n")
    .trim();
}

function MessageActionRow({
  messageId,
  role,
  textContent,
  onComposerSend,
}: {
  messageId: string;
  role: string;
  textContent: string;
  onComposerSend: () => void;
}) {
  const isRunning = useAuiState((s) => s.thread.isRunning);
  const { currentId } = useSyncExternalStore(sessionStore.subscribe, sessionStore.getSnapshot);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(textContent);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);

  const previewArtifact = useMemo(
    () => (role === "assistant" ? extractPreviewArtifact(textContent) : null),
    [role, textContent]
  );

  const resolvePersistedMessageId = async (sessionId: string): Promise<string | undefined> => {
    const msgs = await sessionApi.messages(sessionId);
    const exact = msgs.find((m) => m.id === messageId);
    if (exact) return exact.id;
    const byContent = [...msgs]
      .reverse()
      .find((m) => m.role === role && m.content.trim() === textContent.trim());
    return byContent?.id ?? msgs[msgs.length - 1]?.id;
  };

  const applyBranchResult = async (res: Awaited<ReturnType<typeof sessionApi.branch>>) => {
    const prefixMsgs = await sessionApi.messages(res.session.id);
    const uiMessages: UIMessage[] = prefixMsgs.map((msg) => ({
      id: msg.id,
      role: msg.role as "user" | "assistant",
      parts: [...(msg.content ? [{ type: "text" as const, text: msg.content }] : [])],
    }));
    sessionStore.syncSession(res.session);
    chatStore.setMessages(uiMessages);
    if (res.pending_prompt) {
      onComposerSend();
      await chatStore.sendText(res.pending_prompt);
    }
  };

  const handleBranch = async (mode: "branch" | "edit" | "regenerate", editedText?: string) => {
    if (!currentId || busy) return;
    setBusy(true);
    try {
      const targetId = await resolvePersistedMessageId(currentId);
      const res = await sessionApi.branch(currentId, {
        from_message_id: targetId,
        edited_content: editedText,
        mode,
      });
      setEditing(false);
      await applyBranchResult(res);
    } finally {
      setBusy(false);
    }
  };

  const handleCopy = async () => {
    if (!textContent) return;
    try {
      await navigator.clipboard.writeText(textContent);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard unavailable in restricted context
    }
  };

  if (editing) {
    return (
      <div className="mt-2 w-full space-y-2 rounded-xl border border-border bg-surface p-2.5 text-foreground">
        <textarea
          aria-label="Edit message"
          rows={3}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          className="w-full rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs text-foreground"
        />
        <div className="flex justify-end gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={() => setEditing(false)}
            className="rounded border border-border px-2 py-1 text-[11px] text-muted-foreground hover:text-foreground"
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={busy || !draft.trim()}
            onClick={() => void handleBranch("edit", draft.trim())}
            className="rounded bg-accent px-2.5 py-1 text-[11px] font-medium text-background disabled:opacity-50"
          >
            Save &amp; Branch
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
      {textContent && (
        <button
          type="button"
          onClick={() => void handleCopy()}
          className="rounded px-1.5 py-0.5 hover:bg-elevated hover:text-foreground"
        >
          {copied ? "Copied" : "Copy"}
        </button>
      )}
      {previewArtifact && (
        <button
          type="button"
          onClick={() => artifactStore.openArtifact(previewArtifact)}
          className="rounded border border-accent/40 px-1.5 py-0.5 text-accent hover:bg-accent/10"
        >
          Preview Artifact
        </button>
      )}
      {currentId && !isRunning && role === "user" && (
        <button
          type="button"
          disabled={busy}
          onClick={() => {
            setDraft(textContent);
            setEditing(true);
          }}
          className="rounded px-1.5 py-0.5 hover:bg-elevated hover:text-foreground disabled:opacity-50"
        >
          Edit
        </button>
      )}
      {currentId && !isRunning && role === "assistant" && (
        <button
          type="button"
          disabled={busy}
          onClick={() => void handleBranch("regenerate")}
          className="rounded px-1.5 py-0.5 hover:bg-elevated hover:text-foreground disabled:opacity-50"
        >
          Regenerate
        </button>
      )}
      {currentId && !isRunning && (
        <button
          type="button"
          disabled={busy}
          onClick={() => void handleBranch("branch")}
          className="rounded px-1.5 py-0.5 hover:bg-elevated hover:text-foreground disabled:opacity-50"
        >
          Branch
        </button>
      )}
    </div>
  );
}

export function Thread({
  chatError,
  requestState,
  onComposerSend,
}: {
  chatError: string | null;
  requestState: "idle" | "sending" | "streaming";
  onComposerSend: () => void;
}) {
  useAuiEvent("composer.send", onComposerSend);

  return (
    <ThreadPrimitive.Root className="flex h-full flex-col bg-surface text-foreground">
      <PlanCreatedUI />
      <ContextRecallUI />
      <ChatStatusBar chatError={chatError} requestState={requestState} />
      <ThreadPrimitive.Viewport className="flex-1 overflow-y-auto px-4 py-6">
        <ThreadPrimitive.Empty>
          <div className="flex flex-col items-center justify-center h-full text-muted-foreground">
            <p className="text-lg">Start a conversation</p>
            <p className="text-sm mt-2">Type a message below to begin</p>
          </div>
        </ThreadPrimitive.Empty>

        {requestState === "sending" && (
          <div className="flex justify-start mb-4">
            <div className="bg-elevated text-foreground rounded-2xl px-4 py-3 shadow-sm">
              <LoadingDots />
            </div>
          </div>
        )}

        <ThreadPrimitive.Messages>
          {({ message }) => {
            const isUser = message.role === "user";
            const bubbleClassName = isUser
              ? "bg-accent text-background"
              : "bg-elevated text-foreground";
            const textContent = readMessageText(
              (message.parts ?? []) as readonly PartLike[]
            );

            return (
              <MessagePrimitive.Root
                className={`mb-4 flex flex-col ${isUser ? "items-end" : "items-start"}`}
              >
                <div
                  className={`max-w-[min(80ch,85%)] rounded-2xl px-4 py-3 shadow-sm ${bubbleClassName}`}
                >
                  {isUser ? (
                    <MessagePrimitive.Parts />
                  ) : (
                    <AssistantBubble />
                  )}
                </div>
                <MessageActionRow
                  messageId={message.id}
                  role={message.role}
                  textContent={textContent}
                  onComposerSend={onComposerSend}
                />
              </MessagePrimitive.Root>
            );
          }}
        </ThreadPrimitive.Messages>

        <ThreadPrimitive.ScrollToBottom className="absolute bottom-full left-1/2 -translate-x-1/2 mb-2 flex items-center gap-1.5 rounded-full bg-elevated border border-border px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground transition-colors shadow-lg">
          <svg
            width="16"
            height="16"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <polyline points="6 9 12 15 18 9" />
          </svg>
          Scroll to bottom
        </ThreadPrimitive.ScrollToBottom>
      </ThreadPrimitive.Viewport>

      <ComposerPrimitive.Root className="border-t border-border bg-surface p-4">
        <ComposerContextBar />
        <ComposerPrimitive.Input
          autoFocus
          placeholder="Type a message..."
          className="w-full resize-none rounded-xl border border-border bg-input px-4 py-3 text-foreground placeholder:text-muted-foreground outline-none focus:border-accent transition-colors"
          rows={1}
        />
        <div className="flex items-center justify-between gap-2 mt-3">
          <ComposerControls />
          <div className="flex items-center gap-2">
            <ComposerPrimitive.Cancel onClick={() => {
              const run = chatStore.getActiveRun();
              if (run) void runApi.cancel(run.runId, run.sessionId).then((response) => response.text()).catch(() => {
                // The task panel retains status and allows cancellation to be retried.
              });
            }} className="flex items-center gap-1.5 rounded-lg border border-danger/30 px-3 py-1.5 text-sm text-danger hover:bg-danger/10 transition-colors">
              <svg
                width="14"
                height="14"
                viewBox="0 0 24 24"
                fill="currentColor"
              >
                <rect x="4" y="4" width="16" height="16" rx="2" />
              </svg>
              Stop
            </ComposerPrimitive.Cancel>
            <ComposerPrimitive.Send className="flex items-center gap-1.5 rounded-xl bg-accent px-4 py-2 text-sm font-medium text-background hover:brightness-110 transition-all">
              <SendButton requestState={requestState} />
            </ComposerPrimitive.Send>
          </div>
        </div>
      </ComposerPrimitive.Root>
    </ThreadPrimitive.Root>
  );
}
