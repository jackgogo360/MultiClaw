import { useSessions } from "./session-context";
import {
  DownloadIcon,
  MessageIcon,
  PlusIcon,
  SearchIcon,
  TrashIcon,
  XIcon,
} from "@/components/ui/Icons";

export function SessionList({ onSelectSession }: { onSelectSession?: () => void }) {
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
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="space-y-2.5 px-3 py-3">
        <button
          type="button"
          aria-label="+ New Chat"
          className="flex w-full items-center justify-center gap-2 rounded-xl border border-accent/35 bg-accent/12 py-2 text-sm font-medium text-accent shadow-xs transition-all hover:border-accent/60 hover:bg-accent/18"
          onClick={() => {
            void createSession();
            onSelectSession?.();
          }}
        >
          <PlusIcon size={15} />
          <span>New Chat</span>
        </button>

        <div className="relative flex items-center">
          <SearchIcon size={13} className="pointer-events-none absolute left-2.5 text-muted-foreground" />
          <input
            type="search"
            aria-label="Search chats"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search chats..."
            className="w-full rounded-lg border border-border bg-input py-1.5 pr-7 pl-8 text-xs text-foreground placeholder:text-muted-foreground/70 outline-none transition-colors focus:border-accent"
          />
          {searchQuery && (
            <button
              type="button"
              aria-label="Clear search"
              onClick={() => setSearchQuery("")}
              className="absolute right-2 rounded p-0.5 text-muted-foreground hover:text-foreground"
            >
              <XIcon size={12} />
            </button>
          )}
        </div>
      </div>

      <div className="flex items-center justify-between px-4 pb-1.5 text-[10px] font-semibold uppercase tracking-[0.08em] text-muted-foreground/80">
        <span>Conversations</span>
        <span>{sessions.length}</span>
      </div>

      <div className="flex-1 space-y-0.5 overflow-y-auto px-2 pb-3">
        {sessions.map((s) => {
          const active = s.id === currentId;
          return (
            <div
              key={s.id}
              className={`group relative flex cursor-pointer items-center gap-2.5 rounded-lg px-2.5 py-2 text-xs transition-all ${
                active
                  ? "bg-elevated text-foreground font-medium shadow-xs ring-1 ring-border-strong"
                  : "text-muted-foreground hover:bg-elevated/60 hover:text-foreground"
              }`}
              onClick={() => {
                void switchSession(s.id);
                onSelectSession?.();
              }}
            >
              {active && (
                <span className="absolute top-1.5 bottom-1.5 left-0.5 w-0.5 rounded-full bg-accent" />
              )}
              <MessageIcon
                size={14}
                className={active ? "text-accent" : "text-muted-foreground/70 group-hover:text-muted-foreground"}
              />
              <span className="flex-1 truncate">{s.title}</span>
              <div className="hidden shrink-0 items-center gap-0.5 group-hover:flex group-focus-within:flex">
                <button
                  type="button"
                  title="Export Markdown"
                  aria-label={`Export ${s.title}`}
                  className="rounded p-1 text-muted-foreground hover:bg-accent/15 hover:text-accent"
                  onClick={(e) => {
                    e.stopPropagation();
                    void exportSession(s.id, "markdown");
                  }}
                >
                  <DownloadIcon size={12} />
                </button>
                <button
                  type="button"
                  title="Delete conversation"
                  aria-label={`Delete ${s.title}`}
                  className="rounded p-1 text-muted-foreground hover:bg-danger/15 hover:text-danger"
                  onClick={(e) => {
                    e.stopPropagation();
                    if (confirm("Delete this conversation?")) void deleteSession(s.id);
                  }}
                >
                  <TrashIcon size={12} />
                </button>
              </div>
            </div>
          );
        })}

        {sessions.length === 0 && (
          <div className="px-3 py-6 text-center text-xs text-muted-foreground">
            {searchQuery.trim() ? "No matching conversations." : "No conversations yet."}
          </div>
        )}
      </div>
    </div>
  );
}
