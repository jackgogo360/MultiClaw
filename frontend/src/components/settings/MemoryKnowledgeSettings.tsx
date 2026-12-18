import { useEffect, useState } from "react";
import {
  knowledgeApi,
  memoryApi,
  type KnowledgeCollection,
  type KnowledgeDocument,
  type KnowledgeSearchHit,
  type MemoryItem,
} from "@/lib/api";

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

  const [newColName, setNewColName] = useState("");
  const [newColDesc, setNewColDesc] = useState("");

  const [docTitle, setDocTitle] = useState("");
  const [docContent, setDocContent] = useState("");

  const [searchQuery, setSearchQuery] = useState("");
  const [searchHits, setSearchHits] = useState<KnowledgeSearchHit[] | null>(null);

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

  const handleIndexLocalFiles = async () => {
    if (!selectedCollectionId) return;
    setBusy(true);
    setFeedback(null);
    try {
      const res = await knowledgeApi.indexWorkspace(selectedCollectionId);
      const docsRes = await knowledgeApi.listDocuments(selectedCollectionId);
      setDocuments(docsRes.documents);
      setFeedback({
        kind: "success",
        message: `Indexed ${res.indexed_files} local project file(s).`,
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
        <div>
          <h3 className="text-sm font-medium text-foreground">Long-Term Memories</h3>
          <p className="text-xs text-muted-foreground">
            Persistent facts and preferences injected automatically into relevant future turns.
          </p>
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
                <div className="min-w-0 flex-1">
                  <span className="mr-2 rounded bg-elevated px-1.5 py-0.5 text-[11px] text-accent">
                    {mem.type}
                  </span>
                  <span className="text-foreground">{mem.content}</span>
                </div>
                <button
                  type="button"
                  onClick={() => void handleDeleteMemory(mem.id)}
                  disabled={busy}
                  className="secret-danger-button shrink-0"
                >
                  Delete
                </button>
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
            Create document collections, upload notes, or index local project files for BM25 + semantic search.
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
                      <div key={doc.id} className="flex items-center justify-between text-muted-foreground">
                        <span className="truncate text-foreground">{doc.title}</span>
                        <span>{doc.chunk_count} chunk(s)</span>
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
          {searchHits && (
            <div className="space-y-2 text-xs">
              {searchHits.length === 0 ? (
                <p className="text-muted-foreground">No matching chunks found.</p>
              ) : (
                searchHits.map((hit) => (
                  <div key={hit.chunk_id} className="rounded-lg border border-border bg-input p-2.5">
                    <div className="flex items-center justify-between text-[11px] text-accent">
                      <span>{hit.document_title}</span>
                      <span>score {hit.score.toFixed(4)}</span>
                    </div>
                    <p className="mt-1 whitespace-pre-wrap text-foreground">{hit.content}</p>
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
