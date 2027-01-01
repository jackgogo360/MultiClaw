import { Thread } from "@/components/assistant-ui/thread";
import { TaskPanel } from "./TaskPanel";
import { CollaborationPanel } from "./CollaborationPanel";
import { WorkspaceArtifactDrawer } from "./WorkspaceArtifactDrawer";
import { useAuth } from "@/lib/auth-context-store";
import { useSyncExternalStore } from "react";
import { sessionStore } from "@/lib/session-store";
import { artifactStore } from "@/lib/artifact-store";
import { useSessions } from "@/components/session/session-context";
import {
  DownloadIcon,
  EyeIcon,
  FolderIcon,
  GitDiffIcon,
  MessageIcon,
  MonitorIcon,
} from "@/components/ui/Icons";

export function ChatView({
  chatError,
  requestState,
  onComposerSend,
}: {
  chatError: string | null;
  requestState: "idle" | "sending" | "streaming";
  onComposerSend: () => void;
}) {
  const { userId } = useAuth();
  const { currentId, sessions } = useSyncExternalStore(
    sessionStore.subscribe,
    sessionStore.getSnapshot,
    sessionStore.getSnapshot
  );
  const { exportSession } = useSessions();
  const drawer = useSyncExternalStore(
    artifactStore.subscribe,
    artifactStore.getSnapshot,
    artifactStore.getSnapshot
  );

  const currentSession = currentId ? sessions.find((s) => s.id === currentId) : null;
  const title = currentSession?.title ?? "New Conversation";

  return (
    <div className="flex h-full min-h-0 flex-1 overflow-hidden bg-background">
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-12 shrink-0 items-center justify-between gap-3 border-b border-border bg-surface/85 pr-4 pl-13 backdrop-blur-md lg:pl-4">
          <div className="flex min-w-0 items-center gap-2.5">
            <MessageIcon size={15} className="hidden text-muted-foreground sm:block" />
            <h1 className="truncate text-sm font-medium text-foreground">{title}</h1>
            <span
              className={`inline-flex shrink-0 items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10px] font-medium ${
                requestState === "idle"
                  ? "border-border bg-input text-muted-foreground"
                  : "border-accent/40 bg-accent/12 text-accent"
              }`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  requestState === "idle" ? "bg-success" : "animate-pulse bg-accent"
                }`}
              />
              {requestState === "sending"
                ? "Sending"
                : requestState === "streaming"
                  ? "Streaming"
                  : "Ready"}
            </span>
          </div>

          <div className="flex shrink-0 items-center gap-1.5">
            {currentId && (
              <button
                type="button"
                onClick={() => void exportSession(currentId, "markdown")}
                className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-input/70 px-2.5 py-1 text-xs font-medium text-muted-foreground transition-colors hover:border-accent/50 hover:text-foreground"
              >
                <DownloadIcon size={13} />
                <span className="hidden sm:inline">Export .md</span>
                <span className="sm:hidden">.md</span>
              </button>
            )}
            <button
              type="button"
              onClick={() =>
                drawer.mode === "files" ? artifactStore.close() : artifactStore.openFiles()
              }
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors ${
                drawer.mode === "files"
                  ? "border-accent/55 bg-accent/15 text-accent"
                  : "border-border bg-input/70 text-muted-foreground hover:border-accent/50 hover:text-foreground"
              }`}
            >
              <FolderIcon size={13} />
              <span className="hidden md:inline">Workspace Files</span>
              <span className="md:hidden">Files</span>
            </button>
            <button
              type="button"
              onClick={() =>
                drawer.mode === "diff" ? artifactStore.close() : artifactStore.openDiff()
              }
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors ${
                drawer.mode === "diff"
                  ? "border-accent/55 bg-accent/15 text-accent"
                  : "border-border bg-input/70 text-muted-foreground hover:border-accent/50 hover:text-foreground"
              }`}
            >
              <GitDiffIcon size={13} />
              <span>Git Diff</span>
            </button>
            <button
              type="button"
              onClick={() =>
                drawer.mode === "computer"
                  ? artifactStore.close()
                  : artifactStore.openComputer(currentId)
              }
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors ${
                drawer.mode === "computer"
                  ? "border-accent/55 bg-accent/15 text-accent"
                  : "border-border bg-input/70 text-muted-foreground hover:border-accent/50 hover:text-foreground"
              }`}
            >
              <MonitorIcon size={13} />
              <span className="hidden sm:inline">Screen</span>
              {drawer.computerFrame?.status === "running" &&
                drawer.computerFrame.session_id === currentId && (
                  <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-success" />
                )}
            </button>
            <button
              type="button"
              onClick={() =>
                drawer.mode === "artifact"
                  ? artifactStore.close()
                  : artifactStore.openArtifact(
                      drawer.artifact ?? {
                        title: "Artifact Preview",
                        kind: "text",
                        content: "Select Preview on an HTML/SVG/Mermaid code block to view it here.",
                      }
                    )
              }
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors ${
                drawer.mode === "artifact"
                  ? "border-accent/55 bg-accent/15 text-accent"
                  : "border-border bg-input/70 text-muted-foreground hover:border-accent/50 hover:text-foreground"
              }`}
            >
              <EyeIcon size={13} />
              <span className="hidden sm:inline">Preview</span>
            </button>
          </div>
        </header>

        <TaskPanel key={`${userId}:${currentId}`} />
        <CollaborationPanel />
        <Thread
          chatError={chatError}
          requestState={requestState}
          onComposerSend={onComposerSend}
        />
      </div>
      <WorkspaceArtifactDrawer />
    </div>
  );
}
