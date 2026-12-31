import { useState } from "react";
import { AuditLogsSettings } from "./AuditLogsSettings";
import { CapabilitiesSettings } from "./CapabilitiesSettings";
import { DeletionSettings } from "./DeletionSettings";
import { EvolutionSettings } from "./EvolutionSettings";
import { InstructionsSettings } from "./InstructionsSettings";
import { MemoryKnowledgeSettings } from "./MemoryKnowledgeSettings";
import { ModelSettings } from "./ModelSettings";
import { PermissionRulesSettings } from "./PermissionRulesSettings";
import { SecretSettings } from "./SecretSettings";
import { UsageSettings } from "./UsageSettings";
import {
  ActivityIcon,
  CpuIcon,
  DatabaseIcon,
  KeyIcon,
  RefreshIcon,
  ShieldIcon,
  SlidersIcon,
  SparklesIcon,
  TerminalIcon,
  TrashIcon,
  XIcon,
} from "@/components/ui/Icons";

type SettingsTab =
  | "secrets"
  | "models"
  | "instructions"
  | "capabilities"
  | "knowledge"
  | "evolution"
  | "permissions"
  | "audit"
  | "usage"
  | "deletion";

const GROUPS: {
  label: string;
  items: { id: SettingsTab; label: string; icon: typeof KeyIcon }[];
}[] = [
  {
    label: "Workspace & AI",
    items: [
      { id: "models", label: "Models", icon: CpuIcon },
      { id: "instructions", label: "Instructions", icon: SparklesIcon },
      { id: "capabilities", label: "Tools & MCP", icon: TerminalIcon },
      { id: "knowledge", label: "Memory & RAG", icon: DatabaseIcon },
      { id: "evolution", label: "Evolution", icon: RefreshIcon },
    ],
  },
  {
    label: "Governance & Keys",
    items: [
      { id: "secrets", label: "Secrets", icon: KeyIcon },
      { id: "permissions", label: "Permissions", icon: ShieldIcon },
      { id: "audit", label: "Audit Log", icon: ActivityIcon },
    ],
  },
  {
    label: "Usage & Account",
    items: [
      { id: "usage", label: "Usage", icon: SlidersIcon },
      { id: "deletion", label: "Deletion", icon: TrashIcon },
    ],
  },
];

export function SettingsPanel({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const [tab, setTab] = useState<SettingsTab>("secrets");

  if (!open) {
    return null;
  }

  return (
    <div className="fixed inset-0 z-40 flex items-center justify-center bg-black/65 px-4 py-6 backdrop-blur-sm">
      <div className="settings-panel">
        <div className="flex shrink-0 items-center justify-between border-b border-border px-6 py-4">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl border border-accent/35 bg-accent/12 text-accent">
              <SlidersIcon size={17} />
            </div>
            <div>
              <h2 className="text-base font-semibold text-foreground">Settings</h2>
              <p className="text-xs text-muted-foreground">
                Manage secrets, model routing, instructions, capabilities, memory, evolution, permissions, audit logs, usage, and account lifecycle.
              </p>
            </div>
          </div>
          <button
            type="button"
            className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-input px-3 py-1.5 text-xs font-medium text-muted-foreground transition-colors hover:border-accent/55 hover:text-foreground"
            onClick={onClose}
          >
            <XIcon size={13} />
            Close
          </button>
        </div>

        <div className="flex min-h-0 flex-1 flex-col md:flex-row">
          {/* Left Navigation Rail (Desktop) & Horizontal Bar (Mobile) */}
          <nav
            aria-label="Settings sections"
            className="flex shrink-0 gap-1.5 overflow-x-auto border-b border-border bg-background/45 px-3 py-2.5 md:w-56 md:flex-col md:gap-4 md:overflow-y-auto md:border-r md:border-b-0 md:p-3.5"
          >
            {GROUPS.map((group) => (
              <div key={group.label} className="flex items-center gap-1 md:flex-col md:items-stretch md:gap-1">
                <div className="hidden px-2.5 pb-1 text-[10px] font-semibold uppercase tracking-[0.08em] text-muted-foreground/75 md:block">
                  {group.label}
                </div>
                {group.items.map((item) => {
                  const Icon = item.icon;
                  const active = tab === item.id;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      className={`settings-nav-item ${active ? "is-active" : ""}`}
                      onClick={() => setTab(item.id)}
                    >
                      <Icon size={14} className={active ? "text-accent" : "text-muted-foreground"} />
                      <span>{item.label}</span>
                    </button>
                  );
                })}
              </div>
            ))}
          </nav>

          <div className="settings-panel__body min-w-0 flex-1 overflow-y-auto px-6 py-5">
            {tab === "secrets" && <SecretSettings />}
            {tab === "models" && <ModelSettings />}
            {tab === "instructions" && <InstructionsSettings />}
            {tab === "capabilities" && <CapabilitiesSettings />}
            {tab === "knowledge" && <MemoryKnowledgeSettings />}
            {tab === "evolution" && <EvolutionSettings />}
            {tab === "permissions" && <PermissionRulesSettings />}
            {tab === "audit" && <AuditLogsSettings />}
            {tab === "usage" && <UsageSettings />}
            {tab === "deletion" && <DeletionSettings />}
          </div>
        </div>
      </div>
    </div>
  );
}
