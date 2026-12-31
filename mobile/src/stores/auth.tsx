import { createClient, type MultiClawClient } from "@multiclaw/client";
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { readItem, writeItem } from "@/services/secure-storage";
import { apiBase } from "@/services/server-url";

type AuthStatus = "loading" | "needs-server" | "signed-out" | "signed-in";

interface AuthState {
  status: AuthStatus;
  serverUrl: string | null;
  email: string | null;
  client: MultiClawClient | null;
  setServer: (url: string) => Promise<void>;
  signIn: (token: string, email: string) => Promise<void>;
  replaceToken: (token: string) => Promise<void>;
  signOut: (options?: { remote?: boolean }) => Promise<void>;
  resetServer: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

// The bearer token lives outside React state: it is read lazily by the API client
// per request and never drives rendering. There is a single AuthProvider per app.
const tokenRef: { current: string | null } = { current: null };

export function AuthProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<AuthStatus>("loading");
  const [serverUrl, setServerUrl] = useState<string | null>(null);
  const [email, setEmail] = useState<string | null>(null);

  useEffect(() => {
    void (async () => {
      const [url, token, storedEmail] = await Promise.all([readItem("serverUrl"), readItem("token"), readItem("email")]);
      tokenRef.current = token;
      setServerUrl(url);
      setEmail(storedEmail);
      setStatus(!url ? "needs-server" : token ? "signed-in" : "signed-out");
    })();
  }, []);

  const clearSession = useCallback(async () => {
    tokenRef.current = null;
    await writeItem("token", null);
    setStatus((current) => (current === "needs-server" ? current : "signed-out"));
  }, []);

  const client = useMemo(() => {
    if (!serverUrl) return null;
    return createClient({
      baseUrl: apiBase(serverUrl),
      getToken: () => tokenRef.current,
      onUnauthorized: () => void clearSession(),
    });
  }, [serverUrl, clearSession]);

  const value = useMemo<AuthState>(
    () => ({
      status,
      serverUrl,
      email,
      client,
      setServer: async (url) => {
        await writeItem("serverUrl", url);
        await writeItem("token", null);
        tokenRef.current = null;
        setServerUrl(url);
        setStatus("signed-out");
      },
      signIn: async (token, nextEmail) => {
        tokenRef.current = token;
        await writeItem("token", token);
        await writeItem("email", nextEmail);
        setEmail(nextEmail);
        setStatus("signed-in");
      },
      replaceToken: async (token) => {
        tokenRef.current = token;
        await writeItem("token", token);
      },
      signOut: async ({ remote = true } = {}) => {
        if (remote && client && tokenRef.current) {
          await client.auth.logout().catch(() => undefined);
        }
        await clearSession();
      },
      resetServer: async () => {
        await clearSession();
        await writeItem("serverUrl", null);
        setServerUrl(null);
        setStatus("needs-server");
      },
    }),
    [status, serverUrl, email, client, clearSession],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const value = useContext(AuthContext);
  if (!value) throw new Error("useAuth must be used inside AuthProvider");
  return value;
}

/** Client for screens inside the signed-in area. */
export function useClient(): MultiClawClient {
  const { client } = useAuth();
  if (!client) throw new Error("No server configured");
  return client;
}
