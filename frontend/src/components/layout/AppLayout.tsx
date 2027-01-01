import { useEffect, useState, type ReactNode } from "react";
import { useAuth } from "@/lib/auth-context-store";
import { heartbeatApi } from "@/lib/api";
import { AutomationsPanel } from "@/components/automations/AutomationsPanel";
import { InboxDrawer } from "@/components/heartbeat/InboxDrawer";
import { SettingsPanel } from "@/components/settings/SettingsPanel";
import { ManualModal } from "@/components/help/ManualModal";
import {
  BellIcon,
  BookOpenIcon,
  ClockIcon,
  LogOutIcon,
  MenuIcon,
  MultiClawLogo,
  SlidersIcon,
  XIcon,
} from "@/components/ui/Icons";

export function AppLayout({
  sidebar,
  children,
  navigationDisabled = false,
}: {
  sidebar: ReactNode;
  children: ReactNode;
  navigationDisabled?: boolean;
}) {
  const { email, logout } = useAuth();
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [automationsOpen, setAutomationsOpen] = useState(false);
  const [inboxOpen, setInboxOpen] = useState(false);
  const [unreadAlerts, setUnreadAlerts] = useState(0);
  const [manualOpen, setManualOpen] = useState(false);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  const initials = email ? email.slice(0, 2).toUpperCase() : "MC";

  useEffect(() => {
    if (!email) {
      return;
    }
    let cancelled = false;
    void heartbeatApi
      .listAlerts("unread", 1)
      .then((res) => {
        if (!cancelled) {
          setUnreadAlerts(res.unread_count);
        }
      })
      .catch(() => {
        // Heartbeat may be disabled on some deployments.
      });
    return () => {
      cancelled = true;
    };
  }, [email]);

  const displayedUnreadAlerts = email ? unreadAlerts : 0;

  const sidebarContent = (
    <div className="flex h-full flex-col">
      <div className="flex h-12 shrink-0 items-center justify-between border-b border-border px-3.5">
        <div className="flex items-center gap-2.5">
          <MultiClawLogo size={24} />
          <div className="flex items-baseline gap-1.5">
            <span className="text-sm font-semibold tracking-tight text-foreground">MultiClaw</span>
            <span className="rounded border border-border bg-input px-1.5 py-0.2 font-mono text-[10px] text-muted-foreground">
              v0.1
            </span>
          </div>
        </div>
        <button
          type="button"
          aria-label="Close navigation"
          onClick={() => setMobileNavOpen(false)}
          className="rounded-lg p-1 text-muted-foreground hover:bg-elevated hover:text-foreground lg:hidden"
        >
          <XIcon size={16} />
        </button>
      </div>

      <div className={`flex min-h-0 flex-1 flex-col ${navigationDisabled ? "pointer-events-none opacity-50" : ""}`}>
        {sidebar}
      </div>

      <div className="shrink-0 border-t border-border bg-surface/80 p-3">
        {email && (
          <div className="space-y-2.5">
            <button
              type="button"
              onClick={() => {
                setInboxOpen(true);
                setMobileNavOpen(false);
              }}
              className="flex w-full items-center justify-between rounded-lg border border-border bg-input/80 px-2.5 py-1.5 text-xs font-medium text-foreground transition-colors hover:border-accent/45 hover:bg-elevated"
            >
              <span className="flex items-center gap-2">
                <BellIcon size={14} className="text-accent" />
                <span>Proactive Inbox</span>
              </span>
              {displayedUnreadAlerts > 0 ? (
                <span className="rounded-full bg-accent px-1.5 py-0.5 font-mono text-[10px] font-semibold text-white">
                  {displayedUnreadAlerts}
                </span>
              ) : (
                <span className="text-[11px] text-muted-foreground">0</span>
              )}
            </button>

            <div className="grid grid-cols-3 gap-1.5">
              <button
                type="button"
                className="flex flex-col items-center justify-center gap-1 rounded-lg border border-border bg-input/80 px-2 py-2 text-[11px] font-medium text-muted-foreground transition-colors hover:border-accent/45 hover:bg-elevated hover:text-foreground"
                onClick={() => {
                  setAutomationsOpen(true);
                  setMobileNavOpen(false);
                }}
              >
                <ClockIcon size={14} className="text-accent" />
                <span>Automations</span>
              </button>
              <button
                type="button"
                className="flex flex-col items-center justify-center gap-1 rounded-lg border border-border bg-input/80 px-2 py-2 text-[11px] font-medium text-muted-foreground transition-colors hover:border-accent/45 hover:bg-elevated hover:text-foreground"
                onClick={() => {
                  setSettingsOpen(true);
                  setMobileNavOpen(false);
                }}
              >
                <SlidersIcon size={14} className="text-accent" />
                <span>Settings</span>
              </button>
              <button
                type="button"
                className="flex flex-col items-center justify-center gap-1 rounded-lg border border-border bg-input/80 px-2 py-2 text-[11px] font-medium text-muted-foreground transition-colors hover:border-accent/45 hover:bg-elevated hover:text-foreground"
                onClick={() => {
                  setManualOpen(true);
                  setMobileNavOpen(false);
                }}
              >
                <BookOpenIcon size={14} className="text-accent" />
                <span>Manual</span>
              </button>
            </div>

            <div className="flex items-center justify-between gap-2 rounded-xl border border-border bg-input/60 px-2.5 py-2">
              <div className="flex min-w-0 items-center gap-2">
                <div className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full border border-accent/40 bg-accent/15 font-mono text-[10px] font-semibold text-accent">
                  {initials}
                </div>
                <span className="truncate text-xs text-foreground/90" title={email}>
                  {email}
                </span>
              </div>
              <button
                type="button"
                title="Sign out"
                aria-label="Sign out"
                className="inline-flex shrink-0 items-center gap-1 rounded-md px-1.5 py-1 text-[11px] text-muted-foreground transition-colors hover:bg-danger/12 hover:text-danger"
                onClick={logout}
              >
                <LogOutIcon size={13} />
                <span className="sr-only sm:not-sr-only">Sign out</span>
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-background text-foreground">
      {/* Desktop Sidebar */}
      <aside className="hidden w-[272px] shrink-0 flex-col border-r border-border bg-surface lg:flex">
        {sidebarContent}
      </aside>

      {/* Mobile Slide-Over Sidebar */}
      {mobileNavOpen && (
        <div className="fixed inset-0 z-40 flex lg:hidden">
          <div
            className="fixed inset-0 bg-black/60 backdrop-blur-xs"
            onClick={() => setMobileNavOpen(false)}
          />
          <aside className="relative z-10 flex h-full w-[276px] flex-col border-r border-border bg-surface shadow-2xl">
            {sidebarContent}
          </aside>
        </div>
      )}

      <main className="relative flex min-w-0 flex-1 flex-col overflow-hidden text-foreground">
        <button
          type="button"
          aria-label="Open navigation"
          onClick={() => setMobileNavOpen(true)}
          className="fixed top-2 left-3 z-30 inline-flex h-8 w-8 items-center justify-center rounded-lg border border-border bg-surface/90 text-muted-foreground shadow-sm hover:border-accent hover:text-foreground lg:hidden"
        >
          <MenuIcon size={16} />
        </button>
        {children}
      </main>

      <InboxDrawer
        open={inboxOpen}
        onClose={() => setInboxOpen(false)}
        onUnreadCountChange={setUnreadAlerts}
      />
      <AutomationsPanel open={automationsOpen} onClose={() => setAutomationsOpen(false)} />
      <SettingsPanel open={settingsOpen} onClose={() => setSettingsOpen(false)} />
      <ManualModal open={manualOpen} onClose={() => setManualOpen(false)} />
    </div>
  );
}
