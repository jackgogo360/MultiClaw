import { useSessions } from "./session-context";

export function SessionList() {
  const {
    sessions,
    currentId,
    searchQuery,
    setSearchQuery,
    switchSession,
    deleteSession,
    createSession,
    exportSession,
  } = useSessions();

  return (
    <div className="flex h-full flex-col">
      <div className="space-y-2 border-b border-border px-3 py-2">
        <button
          type="button"
          className="w-full rounded-lg border border-dashed border-border py-2 text-sm text-muted-foreground hover:border-accent hover:text-accent"
          onClick={createSession}
        >
          + New Chat
        </button>
        <input
          type="search"
          aria-label="Search chats"
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
          placeholder="Search chats..."
          className="w-full rounded-lg border border-border bg-input px-2.5 py-1.5 text-xs text-foreground placeholder:text-muted-foreground outline-none focus:border-accent"
        />
      </div>
      <div className="flex-1 overflow-y-auto p-2 space-y-0.5">
        {sessions.map((s) => (
          <div
            key={s.id}
            className={`group flex cursor-pointer items-center gap-2 rounded-lg px-3 py-2 text-sm transition-colors ${
              s.id === currentId
                ? "bg-accent/10 text-accent"
                : "text-muted-foreground hover:bg-elevated hover:text-foreground"
            }`}
            onClick={() => switchSession(s.id)}
          >
            <span className="flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-md bg-elevated text-[10px]">
              {s.id === currentId ? "●" : "○"}
            </span>
            <span className="flex-1 truncate">{s.title}</span>
            <button
              type="button"
              title="Export Markdown"
              aria-label={`Export ${s.title}`}
              className="hidden rounded px-1 py-0.5 text-[11px] text-muted-foreground hover:bg-accent/15 hover:text-accent group-hover:block"
              onClick={(e) => {
                e.stopPropagation();
                void exportSession(s.id, "markdown");
              }}
            >
              MD
            </button>
            <button
              type="button"
              aria-label={`Delete ${s.title}`}
              className="hidden rounded p-0.5 text-muted-foreground hover:bg-danger/10 hover:text-danger group-hover:block"
              onClick={(e) => {
                e.stopPropagation();
                if (confirm("Delete this conversation?")) deleteSession(s.id);
              }}
            >
              &times;
            </button>
          </div>
        ))}
        {sessions.length === 0 && searchQuery.trim() && (
          <p className="px-2 py-3 text-center text-xs text-muted-foreground">
            No matching conversations.
          </p>
        )}
      </div>
    </div>
  );
}
