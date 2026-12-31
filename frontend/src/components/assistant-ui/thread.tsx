import { type ReactNode, useMemo, useState, useSyncExternalStore } from "react";
import type { UIMessage } from "@ai-sdk/react";
import {
  ThreadPrimitive,
  ComposerPrimitive,
  MessagePrimitive,
  useAui,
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
import {
  ArrowUpIcon,
  CheckIcon,
  ChevronDownIcon,
  CopyIcon,
  EyeIcon,
  FileCodeIcon,
  GitDiffIcon,
  LayersIcon,
  MultiClawLogo,
  RefreshIcon,
  SearchIcon,
  SparklesIcon,
} from "@/components/ui/Icons";

type ToolLikePart = {
  type?: string;
  toolName?: string;
  status?: { type?: string; reason?: string };
};

const STARTER_PROMPTS = [
  {
    icon: FileCodeIcon,
    badge: "Workspace",
    title: "Explore Architecture",
    prompt: "Inspect the workspace structure and summarize the core modules and entry points.",
  },
  {
    icon: LayersIcon,
    badge: "Durable Plan",
    title: "Plan a Multi-Step Task",
    prompt: "plan: Audit the repository documentation and propose specific updates.",
  },
  {
    icon: SearchIcon,
    badge: "Hybrid RAG",
    title: "Query Knowledge Base",
    prompt: "Search the knowledge base for tenant isolation and security boundaries.",
  },
  {
    icon: GitDiffIcon,
    badge: "Code Review",
    title: "Review Local Diff",
    prompt: "Review current workspace Git changes and highlight potential regressions or missing tests.",
  },
];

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
      <details className="mx-auto mb-3 w-full max-w-3xl rounded-xl border border-border bg-surface/80 px-3.5 py-2 text-[11px] text-muted-foreground">
        <summary className="flex cursor-pointer select-none items-center gap-2 font-medium text-foreground/90">
          <SparklesIcon size={13} className="text-accent" />
          <span>
            Context Used · {total} ({pinned.length} pinned · {memories.length} memories · {knowledge.length} citations)
          </span>
        </summary>
        <div className="mt-2.5 space-y-1.5 border-t border-border/60 pt-2">
          {pinned.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {pinned.map((item, idx) =>
                item.kind === "file" ? (
                  <button
                    key={`${item.kind}:${item.ref_id}:${idx}`}
                    type="button"
                    onClick={() => artifactStore.openFile(item.ref_id, item.start_line, item.end_line)}
                    className="rounded-md border border-accent/40 bg-accent/10 px-2 py-0.5 font-mono text-[10px] text-accent hover:bg-accent/20"
                  >
                    @{item.label || item.ref_id}
                  </button>
                ) : (
                  <span
                    key={`${item.kind}:${item.ref_id}:${idx}`}
                    className="rounded-md border border-border bg-elevated px-2 py-0.5 font-mono text-[10px] text-foreground"
                  >
                    {item.label || item.ref_id}
                  </span>
                )
              )}
            </div>
          )}
          {memories.map((mem, idx) => (
            <div key={mem.id || idx} className="rounded-lg border border-border/70 bg-input px-2.5 py-1.5">
              <span className="mr-1.5 rounded bg-elevated px-1.5 py-0.5 text-[10px] font-medium text-accent">
                {mem.pinned ? "★ " : ""}
                {mem.type || "memory"}
              </span>
              <span className="text-foreground/90">{mem.preview}</span>
            </div>
          ))}
          {knowledge.map((cit, idx) => (
            <div key={cit.id || idx} className="rounded-lg border border-border/70 bg-input px-2.5 py-1.5">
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
      ? `${toolNames[toolNames.length - 1]} + ${toolNames.length - 1} more`
      : toolNames[0] ?? "tool";

  return (
    <details className="my-2.5 rounded-xl border border-border bg-input/80" open={active}>
      <summary className="flex cursor-pointer list-none items-center gap-2.5 px-3.5 py-2 text-xs text-muted-foreground marker:content-none hover:text-foreground">
        <span
          className={`inline-flex h-2 w-2 shrink-0 rounded-full ${
            requiresAction
              ? "bg-danger animate-pulse"
              : running
                ? "bg-accent animate-pulse"
                : "bg-success"
          }`}
        />
        <span className="font-mono text-foreground/90">{label}</span>
        <span
          className={`ml-auto shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-medium uppercase tracking-wide ${
            requiresAction
              ? "border-danger/35 bg-danger/10 text-danger"
              : running
                ? "border-accent/35 bg-accent/10 text-accent"
                : "border-border bg-elevated text-muted-foreground"
          }`}
        >
          {requiresAction ? "Needs approval" : running ? "Running" : "Done"}
        </span>
      </summary>
      <div className="border-t border-border/60 px-3.5 py-2.5">{children}</div>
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
    <div className="flex items-center gap-1.5 py-1.5">
      <span
        className="inline-block h-1.5 w-1.5 rounded-full bg-accent/80"
        style={{ animation: "blink-dot 1.4s ease-in-out infinite", animationDelay: "0ms" }}
      />
      <span
        className="inline-block h-1.5 w-1.5 rounded-full bg-accent/80"
        style={{ animation: "blink-dot 1.4s ease-in-out infinite", animationDelay: "200ms" }}
      />
      <span
        className="inline-block h-1.5 w-1.5 rounded-full bg-accent/80"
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
      <div className="border-b border-danger/25 bg-danger/10 px-4 py-2 text-xs text-danger">
        Request failed: {chatError}
      </div>
    );
  }

  if (requestState === "sending") {
    return (
      <div className="flex items-center gap-2 border-b border-border bg-surface/90 px-4 py-1.5 text-xs text-muted-foreground">
        <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-accent" />
        Sending request to backend...
      </div>
    );
  }

  if (requestState === "streaming" || isRunning) {
    return (
      <div className="flex items-center gap-2 border-b border-border bg-surface/90 px-4 py-1.5 text-xs text-muted-foreground">
        <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-accent" />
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
    <>
      <ArrowUpIcon size={14} />
      <span>{label}</span>
    </>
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
          className="rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs font-medium text-foreground outline-none transition-colors focus:border-accent"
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
        className="rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs font-medium text-muted-foreground outline-none transition-colors focus:border-accent focus:text-foreground"
      >
        <option value="auto">Plan: Auto</option>
        <option value="always">Plan: Always</option>
        <option value="never">Plan: Direct</option>
      </select>
    </div>
  );
}

function EmptyStarterGrid() {
  const aui = useAui();

  return (
    <>
      <div className="mt-7 grid w-full gap-2.5 sm:grid-cols-2">
        {STARTER_PROMPTS.map((item) => {
          const Icon = item.icon;
          return (
            <button
              key={item.title}
              type="button"
              onClick={() => {
                if (item.prompt.startsWith("plan:")) {
                  preferencesStore.setPlanningMode("always");
                }
                aui.composer().setText(item.prompt);
              }}
              className="group flex flex-col items-start gap-1.5 rounded-xl border border-border bg-surface/85 p-3.5 text-left transition-all hover:border-accent/45 hover:bg-elevated/80"
            >
              <div className="flex w-full items-center justify-between">
                <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-foreground group-hover:text-accent">
                  <Icon size={14} className="text-accent" />
                  {item.title}
                </span>
                <span className="rounded-md border border-border bg-input px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
                  {item.badge}
                </span>
              </div>
              <span className="line-clamp-2 text-xs leading-relaxed text-muted-foreground">
                {item.prompt}
              </span>
            </button>
          );
        })}
      </div>

      <div className="mt-6 flex flex-wrap items-center justify-center gap-2 text-[11px] text-muted-foreground">
        <span className="rounded-full border border-border bg-surface px-2.5 py-0.5">
          <code className="font-mono text-accent">@</code> Pin files, docs &amp; skills
        </span>
        <span className="rounded-full border border-border bg-surface px-2.5 py-0.5">
          <code className="font-mono text-accent">/</code> Templates &amp; commands
        </span>
        <span className="rounded-full border border-border bg-surface px-2.5 py-0.5">
          <code className="font-mono text-accent">plan:</code> Reviewed DAG execution
        </span>
      </div>
    </>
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
      <div className="mt-2 w-full space-y-2 rounded-xl border border-border-strong bg-surface p-3 text-foreground shadow-md">
        <textarea
          aria-label="Edit message"
          rows={3}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          className="w-full rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground outline-none focus:border-accent"
        />
        <div className="flex justify-end gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={() => setEditing(false)}
            className="rounded-lg border border-border px-2.5 py-1 text-[11px] text-muted-foreground hover:text-foreground"
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={busy || !draft.trim()}
            onClick={() => void handleBranch("edit", draft.trim())}
            className="rounded-lg bg-accent px-3 py-1 text-[11px] font-semibold text-background disabled:opacity-50"
          >
            Save &amp; Branch
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-1 text-[11px] text-muted-foreground opacity-80 transition-opacity group-hover/msg:opacity-100">
      {textContent && (
        <button
          type="button"
          onClick={() => void handleCopy()}
          className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 hover:bg-elevated hover:text-foreground"
        >
          {copied ? <CheckIcon size={11} className="text-success" /> : <CopyIcon size={11} />}
          <span>{copied ? "Copied" : "Copy"}</span>
        </button>
      )}
      {previewArtifact && (
        <button
          type="button"
          onClick={() => artifactStore.openArtifact(previewArtifact)}
          className="inline-flex items-center gap-1 rounded-md border border-accent/40 bg-accent/10 px-2 py-0.5 text-accent hover:bg-accent/20"
        >
          <EyeIcon size={11} />
          <span>Preview Artifact</span>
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
          className="rounded-md px-2 py-0.5 hover:bg-elevated hover:text-foreground disabled:opacity-50"
        >
          Edit
        </button>
      )}
      {currentId && !isRunning && role === "assistant" && (
        <button
          type="button"
          disabled={busy}
          onClick={() => void handleBranch("regenerate")}
          className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 hover:bg-elevated hover:text-foreground disabled:opacity-50"
        >
          <RefreshIcon size={11} />
          <span>Regenerate</span>
        </button>
      )}
      {currentId && !isRunning && (
        <button
          type="button"
          disabled={busy}
          onClick={() => void handleBranch("branch")}
          className="rounded-md px-2 py-0.5 hover:bg-elevated hover:text-foreground disabled:opacity-50"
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
    <ThreadPrimitive.Root className="studio-ambient relative flex h-full min-h-0 flex-col text-foreground">
      <PlanCreatedUI />
      <ContextRecallUI />
      <ChatStatusBar chatError={chatError} requestState={requestState} />
      <ThreadPrimitive.Viewport className="flex-1 overflow-y-auto px-4 py-6">
        <ThreadPrimitive.Empty>
          <div className="mx-auto flex h-full w-full max-w-3xl flex-col items-center justify-center px-2 py-8">
            <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-2xl border border-accent/35 bg-accent/10 shadow-[0_0_28px_rgba(223,180,92,0.12)]">
              <MultiClawLogo size={28} />
            </div>
            <p className="text-xl font-semibold tracking-tight text-foreground">
              Start a conversation
            </p>
            <p className="mt-1.5 text-sm text-muted-foreground">
              Type a message below to begin
            </p>
            <EmptyStarterGrid />
          </div>
        </ThreadPrimitive.Empty>

        {requestState === "sending" && (
          <div className="mx-auto mb-5 flex w-full max-w-3xl justify-start">
            <div className="rounded-2xl border border-border bg-elevated px-4 py-3 text-foreground shadow-sm">
              <LoadingDots />
            </div>
          </div>
        )}

        <ThreadPrimitive.Messages>
          {({ message }) => {
            const isUser = message.role === "user";
            const textContent = readMessageText(
              (message.parts ?? []) as readonly PartLike[]
            );

            return (
              <MessagePrimitive.Root
                className={`group/msg mx-auto mb-6 flex w-full max-w-3xl flex-col ${
                  isUser ? "items-end" : "items-start"
                }`}
              >
                {isUser ? (
                  <div className="max-w-[min(72ch,88%)] rounded-2xl border border-accent/25 bg-accent/12 px-4 py-2.5 text-[15px] leading-relaxed text-foreground shadow-xs">
                    <MessagePrimitive.Parts />
                  </div>
                ) : (
                  <div className="w-full rounded-2xl border border-border bg-surface/90 px-4 py-3.5 shadow-sm">
                    <div className="mb-2 flex items-center gap-2 border-b border-border/50 pb-2 text-xs font-medium text-muted-foreground">
                      <MultiClawLogo size={16} />
                      <span className="text-foreground/90">MultiClaw</span>
                    </div>
                    <AssistantBubble />
                  </div>
                )}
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

        <ThreadPrimitive.ScrollToBottom className="sticky bottom-2 z-20 mx-auto flex w-fit items-center gap-1.5 rounded-full border border-border-strong bg-elevated/95 px-3.5 py-1.5 text-xs font-medium text-muted-foreground shadow-lg backdrop-blur-md transition-colors hover:border-accent/50 hover:text-foreground disabled:pointer-events-none disabled:hidden">
          <ChevronDownIcon size={14} />
          Scroll to bottom
        </ThreadPrimitive.ScrollToBottom>
      </ThreadPrimitive.Viewport>

      <div className="shrink-0 border-t border-border/70 bg-background/85 px-4 pt-3 pb-4 backdrop-blur-md">
        <ComposerPrimitive.Root className="mx-auto w-full max-w-3xl rounded-2xl border border-border-strong bg-surface/95 p-3 shadow-[0_14px_40px_rgba(0,0,0,0.38)] transition-all focus-within:border-accent/60 focus-within:ring-2 focus-within:ring-accent/15">
          <ComposerContextBar />
          <ComposerPrimitive.Input
            autoFocus
            placeholder="Type a message..."
            className="max-h-48 min-h-[44px] w-full resize-none rounded-xl border border-border/70 bg-input px-3.5 py-2.5 text-sm leading-relaxed text-foreground placeholder:text-muted-foreground/70 outline-none transition-colors focus:border-accent/60"
            rows={1}
          />
          <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2">
            <ComposerControls />
            <div className="flex items-center gap-2">
              <span className="hidden text-[10px] text-muted-foreground/75 sm:inline">
                Enter to send · Shift+Enter newline
              </span>
              <ComposerPrimitive.Cancel
                onClick={() => {
                  const run = chatStore.getActiveRun();
                  if (run) {
                    void runApi.cancel(run.runId, run.sessionId).then((response) => response.text()).catch(() => {
                      // The task panel retains status and allows cancellation to be retried.
                    });
                  }
                }}
                className="inline-flex items-center gap-1.5 rounded-lg border border-danger/35 bg-danger/8 px-3 py-1.5 text-xs font-medium text-danger transition-colors hover:bg-danger/15"
              >
                <svg width="11" height="11" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
                  <rect x="4" y="4" width="16" height="16" rx="2" />
                </svg>
                Stop
              </ComposerPrimitive.Cancel>
              <ComposerPrimitive.Send className="inline-flex items-center gap-1.5 rounded-xl bg-accent px-3.5 py-1.5 text-xs font-semibold text-background shadow-xs transition-all hover:brightness-110">
                <SendButton requestState={requestState} />
              </ComposerPrimitive.Send>
            </div>
          </div>
        </ComposerPrimitive.Root>
      </div>
    </ThreadPrimitive.Root>
  );
}
