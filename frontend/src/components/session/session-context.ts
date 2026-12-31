import { createContext, useContext } from "react";
import type { Session } from "@/lib/api";

export interface SessionContextValue {
  sessions: Session[];
  currentId: string | null;
  searchQuery: string;
  setSearchQuery: (query: string) => void;
  switchSession: (id: string) => Promise<void>;
  createSession: () => Promise<void>;
  deleteSession: (id: string) => Promise<void>;
  exportSession: (id: string, format?: "markdown" | "json") => Promise<void>;
}

export const SessionContext = createContext<SessionContextValue | null>(null);

export function useSessions() {
  const ctx = useContext(SessionContext);
  if (!ctx) throw new Error("useSessions must be used within SessionProvider");
  return ctx;
}
