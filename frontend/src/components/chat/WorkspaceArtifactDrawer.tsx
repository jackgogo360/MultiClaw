import { useEffect, useState, useSyncExternalStore } from "react";
import {
  computerApi,
  workspaceApi,
  type ComputerSessionStatus,
  type WorkspaceDiffResponse,
  type WorkspaceFileEntry,
} from "@/lib/api";
import { artifactStore } from "@/lib/artifact-store";
import { composerContextStore } from "@/lib/composer-context-store";
import { sessionStore } from "@/lib/session-store";
import {
  EyeIcon,
  FileCodeIcon,
  FolderIcon,
  GitDiffIcon,
  MonitorIcon,
  PinIcon,
  RefreshIcon,
  XIcon,
} from "@/components/ui/Icons";

export function WorkspaceArtifactDrawer() {
  const {
    mode,
    artifact,
    selectedFilePath,
    highlightStart,
    highlightEnd,
    computerFrame,
  } = useSyncExternalStore(
    artifactStore.subscribe,
    artifactStore.getSnapshot,
    artifactStore.getSnapshot
  );
  const { currentId: currentSessionId } = useSyncExternalStore(
    sessionStore.subscribe,
    sessionStore.getSnapshot,
    sessionStore.getSnapshot
  );

  const [entries, setEntries] = useState<WorkspaceFileEntry[]>([]);
  const [loadingFiles, setLoadingFiles] = useState(false);
  const [activePath, setActivePath] = useState<string | null>(null);
  const [fileContent, setFileContent] = useState<string | null>(null);
  const [selStart, setSelStart] = useState<number | null>(null);
  const [selEnd, setSelEnd] = useState<number | null>(null);
  const [pinnedNotice, setPinnedNotice] = useState<string | null>(null);

  const [diffData, setDiffData] = useState<WorkspaceDiffResponse | null>(null);
  const [loadingDiff, setLoadingDiff] = useState(false);
  const [diffFilterPath, setDiffFilterPath] = useState<string | undefined>(undefined);

  const [computerStatus, setComputerStatus] = useState<ComputerSessionStatus | null>(null);
  const [loadingComputer, setLoadingComputer] = useState(false);
  const [stoppingComputer, setStoppingComputer] = useState(false);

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

  useEffect(() => {
    if (mode !== "files" || !selectedFilePath) return;
    let cancelled = false;
    void (async () => {
      setLoadingFiles(true);
      try {
        const res = await workspaceApi.readFile(selectedFilePath);
        if (!cancelled) {
          setActivePath(selectedFilePath);
          setFileContent(res.content);
          setSelStart(highlightStart);
          setSelEnd(highlightEnd ?? highlightStart);
          setError(null);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load file preview.");
        }
      } finally {
        if (!cancelled) setLoadingFiles(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [mode, selectedFilePath, highlightStart, highlightEnd]);

  useEffect(() => {
    if (mode !== "diff") return;
    let cancelled = false;
    void (async () => {
      setLoadingDiff(true);
      try {
        const res = await workspaceApi.getDiff(diffFilterPath);
        if (!cancelled) {
          setDiffData(res);
          setError(null);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load workspace diff.");
        }
      } finally {
        if (!cancelled) setLoadingDiff(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [mode, diffFilterPath]);

  useEffect(() => {
    if (mode !== "computer" || !currentSessionId) return;
    let cancelled = false;
    void (async () => {
      try {
        const next = await computerApi.status(currentSessionId);
        if (!cancelled) {
          setComputerStatus(next);
          setError(null);
        }
      } catch (err) {
        if (!cancelled) {
          if (err instanceof Error && err.message.toLowerCase().includes("not found")) {
            setComputerStatus(null);
            setError(null);
          } else {
            setError(err instanceof Error ? err.message : "Failed to load Computer Use status.");
          }
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [mode, currentSessionId]);

  if (mode === "closed") return null;

  const handleOpenFile = async (path: string) => {
    setActivePath(path);
    setSelStart(null);
    setSelEnd(null);
    setPinnedNotice(null);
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

  const handleRefreshDiff = async (targetPath?: string) => {
    setLoadingDiff(true);
    setError(null);
    try {
      const res = await workspaceApi.getDiff(targetPath);
      setDiffData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load workspace diff.");
    } finally {
      setLoadingDiff(false);
    }
  };

  const handleLineClick = (lineNo: number, shiftKey: boolean) => {
    if (shiftKey && selStart != null) {
      setSelEnd(lineNo);
    } else if (selStart === lineNo && selEnd === lineNo) {
      setSelStart(null);
      setSelEnd(null);
    } else {
      setSelStart(lineNo);
      setSelEnd(lineNo);
    }
  };

  const rangeStart = selStart != null && selEnd != null ? Math.min(selStart, selEnd) : selStart;
  const rangeEnd = selStart != null && selEnd != null ? Math.max(selStart, selEnd) : selStart;

  const handlePinFile = (withRange: boolean) => {
    if (!activePath) return;
    const lines = fileContent ? fileContent.split("\n") : [];
    const s = withRange && rangeStart != null ? rangeStart : undefined;
    const e = withRange && rangeEnd != null ? rangeEnd : undefined;
    const snippetChars =
      s != null && e != null
        ? lines.slice(s - 1, e).join("\n").length
        : (fileContent ?? "").length;
    composerContextStore.addRef({
      kind: "file",
      ref_id: activePath,
      label: s != null ? `${activePath}#L${s}-L${e ?? s}` : activePath,
      start_line: s,
      end_line: e,
      estimated_tokens: Math.max(1, Math.ceil(snippetChars / 4)),
    });
    setPinnedNotice(
      s != null ? `Pinned ${activePath}#L${s}-L${e ?? s} to chat` : `Pinned ${activePath} to chat`
    );
  };

  const fileLines = fileContent !== null ? fileContent.split("\n") : [];

  const activeComputerFrame =
    computerFrame && (!currentSessionId || computerFrame.session_id === currentSessionId)
      ? computerFrame
      : null;

  const refreshComputerStatus = async () => {
    if (!currentSessionId) {
      setComputerStatus(null);
      return;
    }
    setLoadingComputer(true);
    try {
      const next = await computerApi.status(currentSessionId);
      setComputerStatus(next);
      setError(null);
    } catch (err) {
      if (err instanceof Error && err.message.toLowerCase().includes("not found")) {
        setComputerStatus(null);
        setError(null);
      } else {
        setError(err instanceof Error ? err.message : "Failed to load Computer Use status.");
      }
    } finally {
      setLoadingComputer(false);
    }
  };

  const handleStopComputer = async () => {
    if (!currentSessionId) return;
    setStoppingComputer(true);
    try {
      const res = await computerApi.stop(currentSessionId);
      setComputerStatus(res.session);
      setError(null);
      artifactStore.acceptComputerFrame({
        schema_version: 1,
        tenant_id: activeComputerFrame?.tenant_id ?? "",
        workspace_id: activeComputerFrame?.workspace_id ?? "",
        session_id: currentSessionId,
        run_id: activeComputerFrame?.run_id ?? null,
        computer_session_id: res.session.computer_session_id,
        mode: res.session.mode,
        status: res.session.status,
        url: res.session.url,
        title: res.session.title,
        sha256: res.session.last_sha256,
        width: res.session.width,
        height: res.session.height,
        screenshot_url: res.session.screenshot_url,
        action_count: res.session.action_count,
        last_action: res.session.last_action,
        updated_at: res.session.updated_at,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to stop Computer Use sandbox.");
    } finally {
      setStoppingComputer(false);
    }
  };

  return (
    <aside
      aria-label="Workspace and Artifact Drawer"
      className="flex h-full w-full max-w-[460px] shrink-0 flex-col border-l border-border bg-surface shadow-2xl sm:w-[440px]"
    >
      <div className="flex h-12 shrink-0 items-center justify-between border-b border-border px-3">
        <div className="inline-flex items-center gap-1 rounded-lg border border-border bg-input p-0.5">
          <button
            type="button"
            onClick={() => artifactStore.openFiles()}
            className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
              mode === "files"
                ? "bg-accent text-background"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <FolderIcon size={12} />
            <span>Files</span>
          </button>
          <button
            type="button"
            onClick={() => artifactStore.openDiff()}
            className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
              mode === "diff"
                ? "bg-accent text-background"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <GitDiffIcon size={12} />
            <span>Git Diff</span>
          </button>
          <button
            type="button"
            onClick={() => artifactStore.openComputer(currentSessionId)}
            className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
              mode === "computer"
                ? "bg-accent text-background"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <MonitorIcon size={12} />
            <span>Screen</span>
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
            className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
              mode === "artifact"
                ? "bg-accent text-background"
                : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <EyeIcon size={12} />
            <span>Preview</span>
          </button>
        </div>
        <button
          type="button"
          aria-label="Close drawer"
          onClick={() => artifactStore.close()}
          className="inline-flex items-center gap-1 rounded-lg border border-border bg-input px-2 py-1 text-xs text-muted-foreground transition-colors hover:border-accent/50 hover:text-foreground"
        >
          <XIcon size={13} />
          <span className="sr-only sm:not-sr-only">Close</span>
        </button>
      </div>

      <div className="flex-1 overflow-y-auto p-3.5">
        {error && (
          <div className="mb-3 rounded-xl border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
            {error}
          </div>
        )}

        {pinnedNotice && (
          <div className="mb-3 rounded-xl border border-accent/35 bg-accent/10 px-3 py-2 text-xs text-accent">
            {pinnedNotice}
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
                className="inline-flex items-center gap-1 rounded-lg border border-border bg-input px-2.5 py-1 text-[11px] font-medium text-foreground transition-colors hover:border-accent/50 hover:bg-elevated"
              >
                <RefreshIcon size={11} />
                Refresh
              </button>
            </div>
            {entries.length === 0 ? (
              <p className="rounded-xl border border-border bg-input p-3 text-xs text-muted-foreground">
                {loadingFiles ? "Loading files..." : "Workspace is empty."}
              </p>
            ) : (
              <div className="max-h-52 space-y-0.5 overflow-y-auto rounded-xl border border-border bg-input p-2">
                {entries.map((entry) =>
                  entry.kind === "file" ? (
                    <button
                      key={entry.path}
                      type="button"
                      onClick={() => void handleOpenFile(entry.path)}
                      className={`flex w-full items-center justify-between rounded-lg px-2.5 py-1.5 text-left font-mono text-[11px] transition-colors ${
                        activePath === entry.path
                          ? "bg-accent/15 text-accent font-medium"
                          : "text-foreground/90 hover:bg-elevated"
                      }`}
                    >
                      <span className="flex min-w-0 items-center gap-2">
                        <FileCodeIcon size={12} className={activePath === entry.path ? "text-accent" : "text-muted-foreground"} />
                        <span className="truncate">{entry.path}</span>
                      </span>
                      {entry.size != null && (
                        <span className="ml-2 shrink-0 text-[10px] text-muted-foreground">
                          {entry.size}B
                        </span>
                      )}
                    </button>
                  ) : (
                    <div
                      key={entry.path}
                      className="flex items-center gap-2 px-2.5 py-1 font-mono text-[11px] text-muted-foreground"
                    >
                      <FolderIcon size={12} className="text-accent/70" />
                      <span>{entry.path}/</span>
                    </div>
                  )
                )}
              </div>
            )}

            {activePath && fileContent !== null && (
              <div className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-1.5 rounded-xl border border-border bg-input/70 px-3 py-2">
                  <span className="truncate font-mono text-[11px] font-semibold text-accent">
                    {activePath}
                  </span>
                  <div className="flex items-center gap-1.5">
                    {rangeStart != null && (
                      <button
                        type="button"
                        onClick={() => handlePinFile(true)}
                        className="inline-flex items-center gap-1 rounded-md border border-accent/40 bg-accent/12 px-2 py-0.5 text-[11px] font-medium text-accent hover:bg-accent/20"
                      >
                        <PinIcon size={10} />
                        Pin L{rangeStart}-L{rangeEnd ?? rangeStart}
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => handlePinFile(false)}
                      className="inline-flex items-center gap-1 rounded-md border border-border bg-surface px-2 py-0.5 text-[11px] text-foreground hover:border-accent hover:text-accent"
                    >
                      <PinIcon size={10} />
                      Pin File
                    </button>
                  </div>
                </div>
                <p className="text-[10px] text-muted-foreground">
                  Click line numbers (Shift+click for range) to pin a snippet into chat.
                </p>
                <div className="max-h-96 overflow-auto rounded-xl border border-border bg-background font-mono text-[11px]">
                  {fileLines.map((line, index) => {
                    const lineNo = index + 1;
                    const highlighted =
                      rangeStart != null &&
                      lineNo >= rangeStart &&
                      lineNo <= (rangeEnd ?? rangeStart);
                    return (
                      <div
                        key={lineNo}
                        onClick={(e) => handleLineClick(lineNo, e.shiftKey)}
                        className={`flex cursor-pointer px-2.5 py-0.5 ${
                          highlighted ? "bg-accent/15" : "hover:bg-elevated/60"
                        }`}
                      >
                        <span className="mr-3 w-8 shrink-0 select-none text-right text-[10px] text-muted-foreground/75">
                          {lineNo}
                        </span>
                        <span className="whitespace-pre-wrap break-all text-foreground">
                          {line || " "}
                        </span>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
          </div>
        ) : mode === "diff" ? (
          <div className="space-y-3">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <span className="text-xs font-medium text-muted-foreground">Git Changes</span>
                {diffData?.branch && (
                  <span className="rounded-md border border-accent/35 bg-accent/10 px-2 py-0.5 font-mono text-[10px] text-accent">
                    {diffData.branch}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-1.5">
                {diffFilterPath && (
                  <button
                    type="button"
                    onClick={() => setDiffFilterPath(undefined)}
                    className="rounded-lg border border-border px-2 py-1 text-[11px] text-muted-foreground hover:text-foreground"
                  >
                    All Files
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => void handleRefreshDiff(diffFilterPath)}
                  disabled={loadingDiff}
                  className="inline-flex items-center gap-1 rounded-lg border border-border bg-input px-2.5 py-1 text-[11px] font-medium text-foreground hover:border-accent/50 hover:bg-elevated"
                >
                  <RefreshIcon size={11} />
                  Refresh
                </button>
              </div>
            </div>

            {!diffData || loadingDiff ? (
              <p className="text-xs text-muted-foreground">Loading git diff...</p>
            ) : !diffData.is_git_repo ? (
              <p className="rounded-xl border border-border bg-input p-3 text-xs text-muted-foreground">
                Current workspace is not initialized as a git repository.
              </p>
            ) : (
              <>
                {diffData.files.length === 0 ? (
                  <p className="rounded-xl border border-border bg-input p-3 text-xs text-muted-foreground">
                    Working tree is clean.
                  </p>
                ) : (
                  <div className="max-h-44 space-y-1 overflow-y-auto rounded-xl border border-border bg-input p-2">
                    {diffData.files.map((item) => (
                      <div
                        key={item.path}
                        className="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-[11px] hover:bg-elevated"
                      >
                        <button
                          type="button"
                          onClick={() => setDiffFilterPath(item.path)}
                          className="flex min-w-0 flex-1 items-center gap-2 text-left font-mono"
                        >
                          <span className="shrink-0 rounded border border-accent/35 bg-accent/10 px-1.5 py-0.5 text-[10px] font-semibold text-accent">
                            {item.status}
                          </span>
                          <span className="truncate text-foreground">{item.path}</span>
                        </button>
                        <div className="flex shrink-0 items-center gap-1">
                          <button
                            type="button"
                            onClick={() => artifactStore.openFile(item.path)}
                            className="rounded border border-border px-1.5 py-0.5 text-[10px] text-muted-foreground hover:text-foreground"
                          >
                            View
                          </button>
                          <button
                            type="button"
                            onClick={() => {
                              composerContextStore.addRef({
                                kind: "file",
                                ref_id: item.path,
                                label: item.path,
                              });
                              setPinnedNotice(`Pinned ${item.path} to chat`);
                            }}
                            className="rounded border border-border px-1.5 py-0.5 text-[10px] text-accent hover:border-accent"
                          >
                            Pin
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}

                {diffData.diff && (
                  <div className="max-h-96 overflow-auto rounded-xl border border-border bg-background p-2.5 font-mono text-[11px]">
                    {diffData.diff.split("\n").map((line, idx) => {
                      const cls = line.startsWith("+") && !line.startsWith("+++")
                        ? "bg-success/12 text-success"
                        : line.startsWith("-") && !line.startsWith("---")
                          ? "bg-danger/12 text-danger"
                          : line.startsWith("@@") || line.startsWith("diff --git")
                            ? "text-accent font-semibold"
                            : "text-foreground/80";
                      return (
                        <div key={idx} className={`whitespace-pre-wrap break-all px-1.5 py-0.2 ${cls}`}>
                          {line || " "}
                        </div>
                      );
                    })}
                    {diffData.truncated && (
                      <div className="pt-2 text-[10px] text-muted-foreground">
                        Diff output truncated at 256 KB.
                      </div>
                    )}
                  </div>
                )}
              </>
            )}
          </div>
        ) : mode === "computer" ? (
          <div className="space-y-3" data-testid="computer-screen-panel">
            <div className="flex items-center justify-between gap-2 rounded-xl border border-border bg-input/70 px-3 py-2">
              <div className="min-w-0">
                <div className="flex items-center gap-2 text-xs font-medium text-foreground">
                  <span className="uppercase">
                    {activeComputerFrame?.mode ?? computerStatus?.mode ?? "browser"}
                  </span>
                  <span
                    className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                      (activeComputerFrame?.status ?? computerStatus?.status) === "running"
                        ? "bg-success/15 text-success"
                        : "bg-muted/20 text-muted-foreground"
                    }`}
                  >
                    {activeComputerFrame?.status ?? computerStatus?.status ?? "idle"}
                  </span>
                </div>
                <p className="truncate text-[11px] text-muted-foreground">
                  {activeComputerFrame?.url ||
                    computerStatus?.url ||
                    activeComputerFrame?.title ||
                    computerStatus?.title ||
                    "No active page or screen"}
                </p>
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => void refreshComputerStatus()}
                  disabled={!currentSessionId || loadingComputer}
                  className="inline-flex items-center gap-1 rounded-lg border border-border bg-surface px-2 py-1 text-[11px] text-muted-foreground transition-colors hover:border-accent/50 hover:text-foreground disabled:opacity-50"
                >
                  <RefreshIcon size={12} />
                  <span>{loadingComputer ? "..." : "Refresh"}</span>
                </button>
                <button
                  type="button"
                  data-testid="computer-stop-button"
                  onClick={() => void handleStopComputer()}
                  disabled={
                    !currentSessionId ||
                    stoppingComputer ||
                    (activeComputerFrame?.status ?? computerStatus?.status) !== "running"
                  }
                  className="rounded-lg border border-danger/40 bg-danger/10 px-2.5 py-1 text-[11px] font-medium text-danger transition-colors hover:bg-danger/20 disabled:opacity-40"
                >
                  {stoppingComputer ? "Stopping..." : "Stop"}
                </button>
              </div>
            </div>

            {(() => {
              const sha = activeComputerFrame?.sha256 || computerStatus?.last_sha256;
              if (!currentSessionId || !sha) {
                return (
                  <div className="rounded-xl border border-dashed border-border p-6 text-center text-xs text-muted-foreground">
                    Computer Use screen preview appears here when browser or desktop tools run in this session.
                  </div>
                );
              }
              return (
                <div className="space-y-2">
                  <div className="overflow-hidden rounded-xl border border-border bg-background">
                    <img
                      src={computerApi.screenshotUrl(currentSessionId, sha)}
                      alt={
                        activeComputerFrame?.title ||
                        computerStatus?.title ||
                        "Computer Use live viewport"
                      }
                      className="block h-auto w-full object-contain"
                    />
                  </div>
                  <div className="flex items-center justify-between text-[11px] text-muted-foreground">
                    <span>
                      Action: {activeComputerFrame?.last_action || computerStatus?.last_action || "-"}
                    </span>
                    <span>
                      Actions: {activeComputerFrame?.action_count ?? computerStatus?.action_count ?? 0}
                      {computerStatus?.max_actions_per_run
                        ? ` / ${computerStatus.max_actions_per_run}`
                        : ""}
                    </span>
                  </div>
                </div>
              );
            })()}
          </div>
        ) : artifact ? (
          <div className="flex h-full flex-col space-y-2.5">
            <div className="flex items-center justify-between rounded-xl border border-border bg-input/70 px-3 py-2">
              <span className="truncate text-xs font-medium text-foreground">{artifact.title}</span>
              <span className="rounded-md border border-accent/30 bg-accent/10 px-2 py-0.5 font-mono text-[10px] uppercase text-accent">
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
                className="min-h-[380px] flex-1 rounded-xl border border-border bg-white"
              />
            ) : (
              <pre className="flex-1 overflow-auto whitespace-pre-wrap rounded-xl border border-border bg-background p-3.5 font-mono text-xs text-foreground">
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
