import { useEffect, useState } from "react";
import {
  knowledgeApi,
  memoryApi,
  type KnowledgeCitation,
  type KnowledgeCollection,
  type KnowledgeDocument,
  type KnowledgeDocumentChunk,
  type KnowledgeSearchHit,
  type MemoryItem,
} from "@/lib/api";
import { artifactStore } from "@/lib/artifact-store";
import { sessionStore } from "@/lib/session-store";

export function MemoryKnowledgeSettings() {
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [collections, setCollections] = useState<KnowledgeCollection[]>([]);
  const [selectedCollectionId, setSelectedCollectionId] = useState<string>("");
  const [documents, setDocuments] = useState<KnowledgeDocument[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ kind: "success" | "danger"; message: string } | null>(null);

  const [newMemoryContent, setNewMemoryContent] = useState("");
  const [newMemoryType, setNewMemoryType] = useState("fact");
  const [editingMemoryId, setEditingMemoryId] = useState<string | null>(null);
  const [editingMemoryText, setEditingMemoryText] = useState("");

  const [newColName, setNewColName] = useState("");
  const [newColDesc, setNewColDesc] = useState("");

  const [docTitle, setDocTitle] = useState("");
  const [docContent, setDocContent] = useState("");

  const [searchQuery, setSearchQuery] = useState("");
  const [searchHits, setSearchHits] = useState<KnowledgeSearchHit[] | null>(null);
  const [searchCitations, setSearchCitations] = useState<KnowledgeCitation[]>([]);
  const [inspectedDoc, setInspectedDoc] = useState<{ title: string; chunks: KnowledgeDocumentChunk[] } | null>(null);
  const [pruneMissing, setPruneMissing] = useState(false);

  const loadAll = async (preferredCollectionId?: string) => {
    setLoading(true);
    try {
      const [memRes, colRes] = await Promise.all([
        memoryApi.list(),
        knowledgeApi.listCollections(),
      ]);
      setMemories(memRes.memories);
      setCollections(colRes.collections);
      const targetCol =
        preferredCollectionId ||
        (colRes.collections.some((c) => c.id === selectedCollectionId)
          ? selectedCollectionId
          : colRes.collections[0]?.id ?? "");
      setSelectedCollectionId(targetCol);
      if (targetCol) {
        const docsRes = await knowledgeApi.listDocuments(targetCol);
        setDocuments(docsRes.documents);
      } else {
        setDocuments([]);
      }
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to load memory and knowledge data.",
      });
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const [memRes, colRes] = await Promise.all([
          memoryApi.list(),
          knowledgeApi.listCollections(),
        ]);
        if (cancelled) return;
        setMemories(memRes.memories);
        setCollections(colRes.collections);
        const targetCol = colRes.collections[0]?.id ?? "";
        setSelectedCollectionId(targetCol);
        if (targetCol) {
          const docsRes = await knowledgeApi.listDocuments(targetCol);
          if (!cancelled) setDocuments(docsRes.documents);
        } else {
          setDocuments([]);
        }
      } catch (error) {
        if (!cancelled) {
          setFeedback({
            kind: "danger",
            message: error instanceof Error ? error.message : "Failed to load memory and knowledge data.",
          });
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const handleSelectCollection = async (collectionId: string) => {
    setSelectedCollectionId(collectionId);
    if (!collectionId) {
      setDocuments([]);
      return;
    }
    try {
      const docsRes = await knowledgeApi.listDocuments(collectionId);
      setDocuments(docsRes.documents);
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to load collection documents.",
      });
    }
  };

  const handleAddMemory = async () => {
    if (!newMemoryContent.trim()) return;
    setBusy(true);
    setFeedback(null);
    try {
      const created = await memoryApi.create({
        content: newMemoryContent.trim(),
        type: newMemoryType.trim() || "fact",
      });
      setMemories((prev) => [created, ...prev]);
      setNewMemoryContent("");
      setFeedback({ kind: "success", message: "Long-term memory saved." });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to save memory.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteMemory = async (id: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      await memoryApi.delete(id);
      setMemories((prev) => prev.filter((item) => item.id !== id));
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to delete memory.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleSaveMemoryEdit = async (id: string) => {
    if (!editingMemoryText.trim()) return;
    setBusy(true);
    setFeedback(null);
    try {
      const updated = await memoryApi.update(id, { content: editingMemoryText.trim() });
      setMemories((prev) => prev.map((item) => (item.id === id ? updated : item)));
      setEditingMemoryId(null);
      setEditingMemoryText("");
      setFeedback({ kind: "success", message: "Long-term memory updated." });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to update memory.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleTogglePin = async (mem: MemoryItem) => {
    setBusy(true);
    setFeedback(null);
    const nextPinned = mem.metadata?.pinned !== true;
    try {
      const updated = await memoryApi.update(mem.id, { pinned: nextPinned });
      setMemories((prev) => prev.map((item) => (item.id === mem.id ? updated : item)));
      setFeedback({
        kind: "success",
        message: nextPinned ? "Memory pinned for retrieval priority." : "Memory unpinned.",
      });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to update pin status.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleInspectChunks = async (documentId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      const res = await knowledgeApi.listDocumentChunks(documentId);
      setInspectedDoc({ title: res.document.title, chunks: res.chunks });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to load document chunks.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDistillFromSession = async () => {
    const activeSessionId = sessionStore.getSnapshot().currentId;
    if (!activeSessionId) {
      setFeedback({ kind: "danger", message: "Open a conversation first to distill memories from it." });
      return;
    }
    setBusy(true);
    setFeedback(null);
    try {
      const res = await memoryApi.distill({ session_id: activeSessionId, use_llm: true });
      const memRes = await memoryApi.list();
      setMemories(memRes.memories);
      if (res.distilled.length > 0) {
        setFeedback({ kind: "success", message: `Distilled ${res.count} new long-term memory item(s).` });
      } else {
        setFeedback({ kind: "success", message: "No new durable preferences or facts found in this chat." });
      }
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to distill memories.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleCreateCollection = async () => {
    if (!newColName.trim()) return;
    setBusy(true);
    setFeedback(null);
    try {
      const created = await knowledgeApi.createCollection({
        name: newColName.trim(),
        description: newColDesc.trim(),
        source_type: "text",
      });
      setNewColName("");
      setNewColDesc("");
      await loadAll(created.id);
      setFeedback({ kind: "success", message: `Created collection "${created.name}".` });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to create collection.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteCollection = async (collectionId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      await knowledgeApi.deleteCollection(collectionId);
      await loadAll(collectionId === selectedCollectionId ? "" : selectedCollectionId);
      setFeedback({ kind: "success", message: "Collection deleted." });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to delete collection.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleUpsertDocument = async () => {
    if (!selectedCollectionId || !docTitle.trim() || !docContent.trim()) return;
    setBusy(true);
    setFeedback(null);
    try {
      await knowledgeApi.upsertDocument(selectedCollectionId, {
        title: docTitle.trim(),
        content: docContent,
      });
      setDocTitle("");
      setDocContent("");
      const docsRes = await knowledgeApi.listDocuments(selectedCollectionId);
      setDocuments(docsRes.documents);
      setFeedback({ kind: "success", message: "Document indexed into collection." });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to index document.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleUploadFile = async (file: File | null) => {
    if (!selectedCollectionId || !file) return;
    setBusy(true);
    setFeedback(null);
    try {
      const saved = await knowledgeApi.uploadDocument(selectedCollectionId, file);
      const docsRes = await knowledgeApi.listDocuments(selectedCollectionId);
      setDocuments(docsRes.documents);
      setFeedback({
        kind: "success",
        message: `Uploaded & parsed "${saved.title}" (${saved.chunk_count} chunks).`,
      });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to upload document.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleIndexLocalFiles = async () => {
    if (!selectedCollectionId) return;
    setBusy(true);
    setFeedback(null);
    try {
      const res = await knowledgeApi.indexWorkspace(selectedCollectionId, undefined, pruneMissing);
      const docsRes = await knowledgeApi.listDocuments(selectedCollectionId);
      setDocuments(docsRes.documents);
      setFeedback({
        kind: "success",
        message: `Synced ${res.indexed_files} file(s): ${res.added} added, ${res.updated} updated, ${res.skipped} unchanged, ${res.pruned} pruned.`,
      });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to index project files.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteDocument = async (documentId: string, title: string) => {
    if (!selectedCollectionId) return;
    setBusy(true);
    setFeedback(null);
    try {
      await knowledgeApi.deleteDocument(documentId);
      const docsRes = await knowledgeApi.listDocuments(selectedCollectionId);
      setDocuments(docsRes.documents);
      if (inspectedDoc?.title === title) {
        setInspectedDoc(null);
      }
      setFeedback({ kind: "success", message: `Deleted document "${title}".` });
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Failed to delete document.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleSearch = async () => {
    if (!searchQuery.trim()) return;
    setBusy(true);
    setFeedback(null);
    try {
      const res = await knowledgeApi.search({
        query: searchQuery.trim(),
        collection_id: selectedCollectionId || undefined,
        top_k: 5,
      });
      setSearchHits(res.hits);
      setSearchCitations(res.citations ?? []);
    } catch (error) {
      setFeedback({
        kind: "danger",
        message: error instanceof Error ? error.message : "Search failed.",
      });
    } finally {
      setBusy(false);
    }
  };

  if (loading && memories.length === 0 && collections.length === 0) {
    return <p className="text-sm text-muted-foreground">Loading memory and knowledge base...</p>;
  }

  return (
    <div className="space-y-5">
      {feedback && (
        <div
          className={`settings-feedback ${
            feedback.kind === "success" ? "settings-feedback--success" : "settings-feedback--danger"
          }`}
        >
          <span>{feedback.message}</span>
        </div>
      )}

      {/* Long-Term Memories */}
      <div className="secret-entry space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-medium text-foreground">Long-Term Memories</h3>
            <p className="text-xs text-muted-foreground">
              Persistent facts and preferences distilled automatically or saved manually.
            </p>
          </div>
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleDistillFromSession()}
            className="rounded border border-border px-2.5 py-1 text-xs text-foreground hover:border-accent hover:text-accent disabled:opacity-50"
          >
            Distill Current Chat
          </button>
        </div>
        <div className="flex flex-col gap-2 sm:flex-row">
          <input
            type="text"
            aria-label="Memory type"
            value={newMemoryType}
            onChange={(e) => setNewMemoryType(e.target.value)}
            placeholder="Type (fact, preference...)"
            className="w-full rounded-lg border border-border bg-input px-3 py-2 text-sm text-foreground sm:w-40"
          />
          <input
            type="text"
            aria-label="Memory content"
            value={newMemoryContent}
            onChange={(e) => setNewMemoryContent(e.target.value)}
            placeholder="Add a durable fact or preference..."
            className="flex-1 rounded-lg border border-border bg-input px-3 py-2 text-sm text-foreground"
          />
          <button
            type="button"
            onClick={() => void handleAddMemory()}
            disabled={busy || !newMemoryContent.trim()}
            className="settings-action-button disabled:opacity-50"
          >
            Add Memory
          </button>
        </div>
        {memories.length > 0 ? (
          <div className="space-y-2">
            {memories.map((mem) => (
              <div
                key={mem.id}
                className="flex items-start justify-between gap-3 rounded-lg border border-border bg-input px-3 py-2 text-xs"
              >
                {editingMemoryId === mem.id ? (
                  <div className="flex flex-1 items-center gap-2">
                    <input
                      type="text"
                      aria-label="Edit memory content"
                      value={editingMemoryText}
                      onChange={(e) => setEditingMemoryText(e.target.value)}
                      className="flex-1 rounded border border-border bg-background px-2 py-1 text-xs text-foreground"
                    />
                    <button
                      type="button"
                      disabled={busy || !editingMemoryText.trim()}
                      onClick={() => void handleSaveMemoryEdit(mem.id)}
                      className="rounded bg-accent px-2 py-1 text-[11px] text-background"
                    >
                      Save
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setEditingMemoryId(null);
                        setEditingMemoryText("");
                      }}
                      className="rounded border border-border px-2 py-1 text-[11px] text-muted-foreground"
                    >
                      Cancel
                    </button>
                  </div>
                ) : (
                  <>
                    <div className="min-w-0 flex-1 space-y-1">
                      <div>
                        <span className="mr-2 rounded bg-elevated px-1.5 py-0.5 text-[11px] text-accent">
                          {mem.type}
                        </span>
                        {mem.metadata?.pinned === true && (
                          <span className="mr-2 rounded border border-accent/40 bg-accent/10 px-1.5 py-0.5 text-[10px] text-accent">
                            Pinned
                          </span>
                        )}
                        <span className="text-foreground">{mem.content}</span>
                      </div>
                      <div className="flex flex-wrap gap-2 text-[10px] text-muted-foreground">
                        {typeof mem.metadata?.source === "string" && (
                          <span>source: {mem.metadata.source}</span>
                        )}
                        {typeof mem.metadata?.hit_count === "number" && mem.metadata.hit_count > 0 && (
                          <span>recalled {mem.metadata.hit_count}x</span>
                        )}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void handleTogglePin(mem)}
                        className={`rounded border px-2 py-0.5 text-[11px] ${
                          mem.metadata?.pinned === true
                            ? "border-accent bg-accent/15 text-accent"
                            : "border-border text-muted-foreground hover:border-accent hover:text-accent"
                        }`}
                      >
                        {mem.metadata?.pinned === true ? "Unpin" : "Pin"}
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => {
                          setEditingMemoryId(mem.id);
                          setEditingMemoryText(mem.content);
                        }}
                        className="rounded border border-border px-2 py-0.5 text-[11px] text-foreground hover:bg-elevated"
                      >
                        Edit
                      </button>
                      <button
                        type="button"
                        onClick={() => void handleDeleteMemory(mem.id)}
                        disabled={busy}
                        className="secret-danger-button"
                      >
                        Delete
                      </button>
                    </div>
                  </>
                )}
              </div>
            ))}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">No long-term memories saved yet.</p>
        )}
      </div>

      {/* Knowledge Collections & Hybrid RAG */}
      <div className="secret-entry space-y-3">
        <div>
          <h3 className="text-sm font-medium text-foreground">Knowledge Base (Hybrid RAG)</h3>
          <p className="text-xs text-muted-foreground">
            Upload rich documents (.pdf, .docx, .html, .csv, .json, .md, .txt) or index project files with citation traceability.
          </p>
        </div>

        <div className="flex flex-col gap-2 sm:flex-row">
          <input
            type="text"
            aria-label="Collection name"
            value={newColName}
            onChange={(e) => setNewColName(e.target.value)}
            placeholder="Collection name (e.g. architecture)"
            className="flex-1 rounded-lg border border-border bg-input px-3 py-2 text-sm text-foreground"
          />
          <input
            type="text"
            aria-label="Collection description"
            value={newColDesc}
            onChange={(e) => setNewColDesc(e.target.value)}
            placeholder="Optional description"
            className="flex-1 rounded-lg border border-border bg-input px-3 py-2 text-sm text-foreground"
          />
          <button
            type="button"
            onClick={() => void handleCreateCollection()}
            disabled={busy || !newColName.trim()}
            className="settings-action-button disabled:opacity-50"
          >
            Create Collection
          </button>
        </div>

        {collections.length > 0 && (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <label className="text-xs text-muted-foreground" htmlFor="kb-collection-select">
                Active Collection:
              </label>
              <select
                id="kb-collection-select"
                value={selectedCollectionId}
                onChange={(e) => void handleSelectCollection(e.target.value)}
                className="rounded-lg border border-border bg-input px-3 py-1.5 text-xs text-foreground"
              >
                {collections.map((col) => (
                  <option key={col.id} value={col.id}>
                    {col.name}
                  </option>
                ))}
              </select>
              <button
                type="button"
                onClick={() => void handleIndexLocalFiles()}
                disabled={busy || !selectedCollectionId}
                className="settings-action-button disabled:opacity-50"
              >
                Index Project Files
              </button>
              <label className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                <input
                  type="checkbox"
                  checked={pruneMissing}
                  onChange={(e) => setPruneMissing(e.target.checked)}
                />
                <span>Prune deleted</span>
              </label>
              <label className="cursor-pointer rounded-lg border border-border px-3 py-1.5 text-xs text-foreground hover:border-accent hover:text-accent">
                Upload File
                <input
                  type="file"
                  aria-label="Upload knowledge document"
                  accept=".txt,.md,.markdown,.pdf,.docx,.html,.htm,.csv,.tsv,.json,.py,.ts,.tsx,.js,.toml,.yaml,.yml"
                  disabled={busy || !selectedCollectionId}
                  onChange={(e) => {
                    const selected = e.target.files?.[0] ?? null;
                    void handleUploadFile(selected);
                    e.currentTarget.value = "";
                  }}
                  className="hidden"
                />
              </label>
              <button
                type="button"
                onClick={() => void handleDeleteCollection(selectedCollectionId)}
                disabled={busy || !selectedCollectionId}
                className="secret-danger-button"
              >
                Delete Collection
              </button>
            </div>

            {selectedCollectionId && (
              <div className="space-y-2 rounded-lg border border-border bg-input p-3">
                <div className="text-xs font-medium text-foreground">Add Document</div>
                <input
                  type="text"
                  aria-label="Document title"
                  value={docTitle}
                  onChange={(e) => setDocTitle(e.target.value)}
                  placeholder="Document title"
                  className="w-full rounded-lg border border-border bg-background px-3 py-1.5 text-xs text-foreground"
                />
                <textarea
                  aria-label="Document content"
                  value={docContent}
                  onChange={(e) => setDocContent(e.target.value)}
                  rows={3}
                  placeholder="Paste markdown or reference notes..."
                  className="w-full rounded-lg border border-border bg-background px-3 py-1.5 text-xs text-foreground"
                />
                <div className="flex items-center justify-between">
                  <span className="text-[11px] text-muted-foreground">
                    {documents.length} document(s) in collection
                  </span>
                  <button
                    type="button"
                    onClick={() => void handleUpsertDocument()}
                    disabled={busy || !docTitle.trim() || !docContent.trim()}
                    className="settings-action-button disabled:opacity-50"
                  >
                    Save Document
                  </button>
                </div>
                {documents.length > 0 && (
                  <div className="max-h-32 space-y-1 overflow-y-auto pt-1 text-xs">
                    {documents.map((doc) => (
                      <div key={doc.id} className="flex items-center justify-between gap-2 text-muted-foreground">
                        <span className="truncate text-foreground">{doc.title}</span>
                        <div className="flex shrink-0 items-center gap-2">
                          <span>{doc.chunk_count} chunk(s)</span>
                          <button
                            type="button"
                            onClick={() => void handleInspectChunks(doc.id)}
                            className="rounded border border-border px-1.5 py-0.5 text-[10px] text-accent hover:border-accent"
                          >
                            Chunks
                          </button>
                          <button
                            type="button"
                            onClick={() => void handleDeleteDocument(doc.id, doc.title)}
                            disabled={busy}
                            className="rounded border border-red-500/40 px-1.5 py-0.5 text-[10px] text-red-400 hover:bg-red-500/10 disabled:opacity-50"
                          >
                            Delete
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        <div className="space-y-2 border-t border-border pt-3">
          <div className="flex gap-2">
            <input
              type="text"
              aria-label="Search knowledge base"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Test knowledge search..."
              className="flex-1 rounded-lg border border-border bg-input px-3 py-1.5 text-xs text-foreground"
            />
            <button
              type="button"
              onClick={() => void handleSearch()}
              disabled={busy || !searchQuery.trim()}
              className="settings-action-button disabled:opacity-50"
            >
              Search
            </button>
          </div>
          {searchCitations.length > 0 && (
            <div className="flex flex-wrap gap-1.5 text-[11px]">
              {searchCitations.map((cit) => (
                <button
                  key={cit.chunk_id}
                  type="button"
                  onClick={() => {
                    if (cit.source_path) {
                      artifactStore.openFile(cit.source_path, cit.start_line, cit.end_line);
                    } else {
                      void handleInspectChunks(cit.document_id);
                    }
                  }}
                  className="rounded border border-accent/40 bg-accent/10 px-2 py-0.5 font-mono text-accent hover:bg-accent/20"
                >
                  [{cit.index}] {cit.citation_label}
                </button>
              ))}
            </div>
          )}
          {searchHits && (
            <div className="space-y-2 text-xs">
              {searchHits.length === 0 ? (
                <p className="text-muted-foreground">No matching chunks found.</p>
              ) : (
                searchHits.map((hit, idx) => (
                  <div key={hit.chunk_id} className="rounded-lg border border-border bg-input p-2.5">
                    <div className="flex items-center justify-between gap-2 text-[11px] text-accent">
                      <button
                        type="button"
                        onClick={() => {
                          if (hit.source_path) {
                            artifactStore.openFile(hit.source_path, hit.start_line, hit.end_line);
                          } else {
                            void handleInspectChunks(hit.document_id);
                          }
                        }}
                        className="truncate font-mono hover:underline"
                      >
                        [{idx + 1}] {hit.citation_label || hit.document_title}
                      </button>
                      <span className="shrink-0">
                        score {hit.score.toFixed(4)}
                        {hit.rerank_score != null ? ` · rerank ${hit.rerank_score.toFixed(3)}` : ""}
                      </span>
                    </div>
                    <p className="mt-1 whitespace-pre-wrap text-foreground">{hit.content}</p>
                  </div>
                ))
              )}
            </div>
          )}
          {inspectedDoc && (
            <div className="space-y-2 rounded-lg border border-border bg-background p-3 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-medium text-foreground">
                  Chunks: {inspectedDoc.title} ({inspectedDoc.chunks.length})
                </span>
                <button
                  type="button"
                  onClick={() => setInspectedDoc(null)}
                  className="rounded border border-border px-2 py-0.5 text-[10px] text-muted-foreground hover:text-foreground"
                >
                  Close
                </button>
              </div>
              <div className="max-h-56 space-y-2 overflow-y-auto">
                {inspectedDoc.chunks.map((chunk) => (
                  <div key={chunk.chunk_id} className="rounded border border-border/70 bg-input p-2">
                    <div className="font-mono text-[10px] text-accent">
                      {chunk.citation_label} (chunk #{chunk.chunk_index})
                    </div>
                    <pre className="mt-1 whitespace-pre-wrap font-mono text-[11px] text-foreground">
                      {chunk.content}
                    </pre>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
