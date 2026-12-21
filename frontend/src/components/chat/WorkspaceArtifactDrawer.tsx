import { useEffect, useState, useSyncExternalStore } from "react";
import { workspaceApi, type WorkspaceFileEntry } from "@/lib/api";
import { artifactStore } from "@/lib/artifact-store";

export function WorkspaceArtifactDrawer() {
  const { mode, artifact } = useSyncExternalStore(
    artifactStore.subscribe,
    artifactStore.getSnapshot,
    artifactStore.getSnapshot
  );

  const [entries, setEntries] = useState<WorkspaceFileEntry[]>([]);
  const [loadingFiles, setLoadingFiles] = useState(false);
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [fileContent, setFileContent] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (mode !== "files") return;
    let cancelled = false;
    void (async () => {
      try {
        const res = await workspaceApi.listFiles("", 3);
        if (!cancelled) {
          setEntries(res.entries);
          setError(null);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to list workspace files.");
        }
      } finally {
        if (!cancelled) setLoadingFiles(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [mode]);

  if (mode === "closed") return null;

  const handleOpenFile = async (path: string) => {
    setSelectedPath(path);
    setLoadingFiles(true);
    setError(null);
    try {
      const res = await workspaceApi.readFile(path);
      setFileContent(res.content);
    } catch (err) {
      setFileContent(null);
      setError(err instanceof Error ? err.message : "Failed to load file preview.");
    } finally {
      setLoadingFiles(false);
    }
  };

  const handleRefreshFiles = async () => {
    setLoadingFiles(true);
    setError(null);
    try {
      const res = await workspaceApi.listFiles("", 3);
      setEntries(res.entries);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to list workspace files.");
    } finally {
      setLoadingFiles(false);
    }
  };

  return (
    <aside
      aria-label="Workspace and Artifact Drawer"
      className="flex h-full w-[380px] shrink-0 flex-col border-l border-border bg-surface"
    >
      <div className="flex items-center justify-between border-b border-border px-4 py-2.5">
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => artifactStore.openFiles()}
            className={`rounded-md px-2.5 py-1 text-xs ${
              mode === "files"
                ? "bg-accent text-background"
                : "text-muted-foreground hover:bg-elevated hover:text-foreground"
            }`}
          >
            Workspace Files
          </button>
          <button
            type="button"
            onClick={() =>
              artifact
                ? artifactStore.openArtifact(artifact)
                : artifactStore.openArtifact({
                    title: "Empty Preview",
                    kind: "text",
                    content: "Select Preview on an HTML/SVG/Mermaid block in chat to inspect it here.",
                  })
            }
            className={`rounded-md px-2.5 py-1 text-xs ${
              mode === "artifact"
                ? "bg-accent text-background"
                : "text-muted-foreground hover:bg-elevated hover:text-foreground"
            }`}
          >
            Artifact Preview
          </button>
        </div>
        <button
          type="button"
          aria-label="Close drawer"
          onClick={() => artifactStore.close()}
          className="rounded border border-border px-2 py-0.5 text-xs text-muted-foreground hover:text-foreground"
        >
          Close
        </button>
      </div>

      <div className="flex-1 overflow-y-auto p-3">
        {error && (
          <div className="mb-3 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
            {error}
          </div>
        )}

        {mode === "files" ? (
          <div className="space-y-3">
            <div className="flex items-center justify-between">
              <span className="text-xs font-medium text-muted-foreground">
                Read-only workspace tree
              </span>
              <button
                type="button"
                onClick={() => void handleRefreshFiles()}
                disabled={loadingFiles}
                className="rounded border border-border px-2 py-0.5 text-[11px] text-foreground hover:bg-elevated"
              >
                Refresh
              </button>
            </div>
            {entries.length === 0 ? (
              <p className="text-xs text-muted-foreground">
                {loadingFiles ? "Loading files..." : "Workspace is empty."}
              </p>
            ) : (
              <div className="max-h-56 space-y-1 overflow-y-auto rounded-lg border border-border bg-input p-2">
                {entries.map((entry) =>
                  entry.kind === "file" ? (
                    <button
                      key={entry.path}
                      type="button"
                      onClick={() => void handleOpenFile(entry.path)}
                      className={`flex w-full items-center justify-between rounded px-2 py-1 text-left font-mono text-[11px] ${
                        selectedPath === entry.path
                          ? "bg-accent/15 text-accent"
                          : "text-foreground hover:bg-elevated"
                      }`}
                    >
                      <span className="truncate">{entry.path}</span>
                      {entry.size != null && (
                        <span className="ml-2 shrink-0 text-[10px] text-muted-foreground">
                          {entry.size}B
                        </span>
                      )}
                    </button>
                  ) : (
                    <div
                      key={entry.path}
                      className="px-2 py-0.5 font-mono text-[11px] text-muted-foreground"
                    >
                      {entry.path}/
                    </div>
                  )
                )}
              </div>
            )}

            {selectedPath && fileContent !== null && (
              <div className="space-y-1.5">
                <div className="truncate font-mono text-[11px] font-medium text-accent">
                  {selectedPath}
                </div>
                <pre className="max-h-80 overflow-auto whitespace-pre-wrap rounded-lg border border-border bg-background p-3 font-mono text-[11px] text-foreground">
                  {fileContent}
                </pre>
              </div>
            )}
          </div>
        ) : artifact ? (
          <div className="flex h-full flex-col space-y-2">
            <div className="flex items-center justify-between">
              <span className="truncate text-xs font-medium text-foreground">{artifact.title}</span>
              <span className="rounded bg-elevated px-1.5 py-0.5 text-[10px] uppercase text-muted-foreground">
                {artifact.kind}
              </span>
            </div>
            {artifact.kind === "html" || artifact.kind === "svg" ? (
              <iframe
                title={artifact.title}
                sandbox=""
                srcDoc={
                  artifact.kind === "svg"
                    ? `<!doctype html><html><body style="margin:0;padding:12px;display:flex;justify-content:center;background:#fff;">${artifact.content}</body></html>`
                    : artifact.content
                }
                className="min-h-[360px] flex-1 rounded-lg border border-border bg-white"
              />
            ) : (
              <pre className="flex-1 overflow-auto whitespace-pre-wrap rounded-lg border border-border bg-background p-3 font-mono text-xs text-foreground">
                {artifact.content}
              </pre>
            )}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">No artifact selected.</p>
        )}
      </div>
    </aside>
  );
}
