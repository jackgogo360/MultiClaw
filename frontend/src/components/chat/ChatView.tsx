import { Thread } from "@/components/assistant-ui/thread";
import { TaskPanel } from "./TaskPanel";
import { CollaborationPanel } from "./CollaborationPanel";
import { WorkspaceArtifactDrawer } from "./WorkspaceArtifactDrawer";
import { useAuth } from "@/lib/auth-context-store";
import { useSyncExternalStore } from "react";
import { sessionStore } from "@/lib/session-store";
import { artifactStore } from "@/lib/artifact-store";
import { useSessions } from "@/components/session/session-context";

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
  const { currentId } = useSyncExternalStore(sessionStore.subscribe, sessionStore.getSnapshot);
  const { exportSession } = useSessions();
  const drawer = useSyncExternalStore(artifactStore.subscribe, artifactStore.getSnapshot);

  return (
    <div className="flex h-full min-h-0 flex-1 overflow-hidden">
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="flex items-center justify-end gap-2 border-b border-border bg-surface px-4 py-1.5">
          {currentId && (
            <button
              type="button"
              onClick={() => void exportSession(currentId, "markdown")}
              className="rounded border border-border px-2.5 py-1 text-xs text-muted-foreground hover:border-accent hover:text-accent"
            >
              Export .md
            </button>
          )}
          <button
            type="button"
            onClick={() =>
              drawer.mode === "files" ? artifactStore.close() : artifactStore.openFiles()
            }
            className={`rounded border px-2.5 py-1 text-xs ${
              drawer.mode === "files"
                ? "border-accent bg-accent/15 text-accent"
                : "border-border text-muted-foreground hover:border-accent hover:text-accent"
            }`}
          >
            Workspace Files
          </button>
          <button
            type="button"
            onClick={() =>
              drawer.mode === "diff" ? artifactStore.close() : artifactStore.openDiff()
            }
            className={`rounded border px-2.5 py-1 text-xs ${
              drawer.mode === "diff"
                ? "border-accent bg-accent/15 text-accent"
                : "border-border text-muted-foreground hover:border-accent hover:text-accent"
            }`}
          >
            Git Diff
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
            className={`rounded border px-2.5 py-1 text-xs ${
              drawer.mode === "artifact"
                ? "border-accent bg-accent/15 text-accent"
                : "border-border text-muted-foreground hover:border-accent hover:text-accent"
            }`}
          >
            Preview
          </button>
        </div>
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
