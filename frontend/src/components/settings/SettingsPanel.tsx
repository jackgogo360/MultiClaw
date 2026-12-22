import { useState } from "react";
import { AuditLogsSettings } from "./AuditLogsSettings";
import { CapabilitiesSettings } from "./CapabilitiesSettings";
import { DeletionSettings } from "./DeletionSettings";
import { InstructionsSettings } from "./InstructionsSettings";
import { MemoryKnowledgeSettings } from "./MemoryKnowledgeSettings";
import { ModelSettings } from "./ModelSettings";
import { PermissionRulesSettings } from "./PermissionRulesSettings";
import { SecretSettings } from "./SecretSettings";
import { UsageSettings } from "./UsageSettings";

type SettingsTab =
  | "secrets"
  | "models"
  | "instructions"
  | "capabilities"
  | "knowledge"
  | "permissions"
  | "audit"
  | "usage"
  | "deletion";

const TABS: { id: SettingsTab; label: string }[] = [
  { id: "secrets", label: "Secrets" },
  { id: "models", label: "Models" },
  { id: "instructions", label: "Instructions" },
  { id: "capabilities", label: "Tools & MCP" },
  { id: "knowledge", label: "Memory & RAG" },
  { id: "permissions", label: "Permissions" },
  { id: "audit", label: "Audit Log" },
  { id: "usage", label: "Usage" },
  { id: "deletion", label: "Deletion" },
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
    <div className="fixed inset-0 z-40 flex items-center justify-center bg-black/55 px-4 py-8 backdrop-blur-sm">
      <div className="settings-panel">
        <div className="flex items-center justify-between border-b border-border px-5 py-4">
          <div>
            <h2 className="text-lg font-semibold text-foreground">Settings</h2>
            <p className="text-sm text-muted-foreground">
              Manage secrets, model routing, instructions, capabilities, memory, permissions, audit logs, usage, and account lifecycle.
            </p>
          </div>
          <button
            className="rounded-lg border border-border px-3 py-1.5 text-sm text-muted-foreground hover:border-accent hover:text-accent"
            onClick={onClose}
          >
            Close
          </button>
        </div>

        <div className="flex flex-wrap gap-2 border-b border-border px-5 py-3">
          {TABS.map((item) => (
            <button
              key={item.id}
              className={`rounded-full px-3 py-1.5 text-sm ${
                tab === item.id
                  ? "bg-accent text-background"
                  : "border border-border text-muted-foreground hover:border-accent hover:text-accent"
              }`}
              onClick={() => setTab(item.id)}
            >
              {item.label}
            </button>
          ))}
        </div>

        <div className="settings-panel__body overflow-y-auto px-5 py-4">
          {tab === "secrets" && <SecretSettings />}
          {tab === "models" && <ModelSettings />}
          {tab === "instructions" && <InstructionsSettings />}
          {tab === "capabilities" && <CapabilitiesSettings />}
          {tab === "knowledge" && <MemoryKnowledgeSettings />}
          {tab === "permissions" && <PermissionRulesSettings />}
          {tab === "audit" && <AuditLogsSettings />}
          {tab === "usage" && <UsageSettings />}
          {tab === "deletion" && <DeletionSettings />}
        </div>
      </div>
    </div>
  );
}
