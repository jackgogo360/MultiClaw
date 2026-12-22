import { useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { useAui, useAuiState } from "@assistant-ui/react";
import {
  knowledgeApi,
  runtimeApi,
  workspaceApi,
  type ChatContextRef,
  type KnowledgeDocument,
  type WorkspaceFileEntry,
} from "@/lib/api";
import { artifactStore } from "@/lib/artifact-store";
import { composerContextStore } from "@/lib/composer-context-store";
import { preferencesStore } from "@/lib/preferences-store";

type SuggestionItem =
  | {
      key: string;
      kind: "file";
      title: string;
      subtitle: string;
      ref: ChatContextRef;
    }
  | {
      key: string;
      kind: "doc";
      title: string;
      subtitle: string;
      ref: ChatContextRef;
    }
  | {
      key: string;
      kind: "skill";
      title: string;
      subtitle: string;
      ref: ChatContextRef;
    }
  | {
      key: string;
      kind: "command";
      title: string;
      subtitle: string;
      insertText: string;
    };

export function ComposerContextBar() {
  const aui = useAui();
  const composerText = useAuiState((s) => s.composer.text ?? "");
  const { refs } = useSyncExternalStore(
    composerContextStore.subscribe,
    composerContextStore.getSnapshot,
    composerContextStore.getSnapshot
  );
  const prefSnapshot = useSyncExternalStore(
    preferencesStore.subscribe,
    preferencesStore.getSnapshot,
    preferencesStore.getSnapshot
  );

  const [manualMode, setManualMode] = useState<"at" | "slash" | null>(null);
  const [files, setFiles] = useState<WorkspaceFileEntry[]>([]);
  const [docs, setDocs] = useState<KnowledgeDocument[]>([]);
  const [skills, setSkills] = useState<{ name: string; description: string; enabled: boolean }[]>([]);
  const [loadedOnce, setLoadedOnce] = useState(false);
  const [loading, setLoading] = useState(false);

  const atMatch = useMemo(() => composerText.match(/(?:^|\s)@([^\s@]*)$/), [composerText]);
  const slashMatch = useMemo(() => composerText.match(/^\/([^\s]*)$/), [composerText]);

  const activePicker: "at" | "slash" | null = manualMode
    ? manualMode
    : atMatch
      ? "at"
      : slashMatch
        ? "slash"
        : null;

  const query = useMemo(() => {
    if (manualMode) return "";
    if (atMatch) return atMatch[1].toLowerCase();
    if (slashMatch) return slashMatch[1].toLowerCase();
    return "";
  }, [manualMode, atMatch, slashMatch]);

  useEffect(() => {
    if (!activePicker || loadedOnce) return;
    let cancelled = false;
    void (async () => {
      setLoading(true);
      try {
        const tasks: Promise<unknown>[] = [
          workspaceApi.listFiles("", 3),
          knowledgeApi.listAllDocuments("", 40),
          runtimeApi.capabilities(),
        ];
        if (!prefSnapshot.loaded && !prefSnapshot.loading) {
          tasks.push(preferencesStore.refresh());
        }
        const [wsRes, docRes, capRes] = await Promise.allSettled(tasks);
        if (cancelled) return;
        if (wsRes.status === "fulfilled") {
          const val = wsRes.value as { entries: WorkspaceFileEntry[] };
          setFiles(val.entries.filter((e) => e.kind === "file"));
        }
        if (docRes.status === "fulfilled") {
          const val = docRes.value as { documents: KnowledgeDocument[] };
          setDocs(val.documents);
        }
        if (capRes.status === "fulfilled") {
          const val = capRes.value as { skills: { name: string; description: string; enabled: boolean }[] };
          setSkills(val.skills);
        }
        setLoadedOnce(true);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activePicker, loadedOnce, prefSnapshot.loaded, prefSnapshot.loading]);

  const suggestions = useMemo<SuggestionItem[]>(() => {
    if (!activePicker) return [];
    const items: SuggestionItem[] = [];

    if (activePicker === "slash") {
      items.push({
        key: "cmd:plan",
        kind: "command",
        title: "/plan",
        subtitle: "Switch composer to explicit multi-step planning (plan: ...)",
        insertText: "plan: ",
      });
      for (const tpl of prefSnapshot.preferences?.prompt_templates ?? []) {
        if (
          query &&
          !tpl.name.toLowerCase().includes(query) &&
          !tpl.title.toLowerCase().includes(query) &&
          !tpl.description.toLowerCase().includes(query)
        ) {
          continue;
        }
        items.push({
          key: `template:${tpl.id}`,
          kind: "command",
          title: `/${tpl.name}`,
          subtitle: tpl.description || tpl.title || "Insert saved prompt template",
          insertText: tpl.content,
        });
      }
      for (const sk of skills) {
        if (!sk.enabled) continue;
        if (query && !sk.name.toLowerCase().includes(query) && !sk.description.toLowerCase().includes(query)) {
          continue;
        }
        items.push({
          key: `slash-skill:${sk.name}`,
          kind: "skill",
          title: `/${sk.name}`,
          subtitle: sk.description || "Activate workspace skill",
          ref: { kind: "skill", ref_id: sk.name, label: `/${sk.name}`, estimated_tokens: 150 },
        });
      }
      return items.slice(0, 15);
    }

    for (const file of files) {
      if (query && !file.path.toLowerCase().includes(query)) continue;
      const est = file.size != null ? Math.max(1, Math.ceil(Math.min(file.size, 8000) / 4)) : 100;
      items.push({
        key: `file:${file.path}`,
        kind: "file",
        title: `@file:${file.path}`,
        subtitle: file.size != null ? `${file.size} B workspace file` : "Workspace file",
        ref: { kind: "file", ref_id: file.path, label: file.path, estimated_tokens: est },
      });
    }

    for (const doc of docs) {
      const label = doc.source_path || doc.title;
      if (query && !doc.title.toLowerCase().includes(query) && !label.toLowerCase().includes(query)) {
        continue;
      }
      items.push({
        key: `doc:${doc.id}`,
        kind: "doc",
        title: `@doc:${doc.title}`,
        subtitle: `${doc.chunk_count} chunk(s)${doc.source_path ? ` · ${doc.source_path}` : ""}`,
        ref: {
          kind: "doc",
          ref_id: doc.id,
          label,
          estimated_tokens: Math.max(50, doc.chunk_count * 180),
        },
      });
    }

    for (const sk of skills) {
      if (!sk.enabled) continue;
      if (query && !sk.name.toLowerCase().includes(query)) continue;
      items.push({
        key: `at-skill:${sk.name}`,
        kind: "skill",
        title: `@skill:${sk.name}`,
        subtitle: sk.description || "Pin skill",
        ref: { kind: "skill", ref_id: sk.name, label: `/${sk.name}`, estimated_tokens: 150 },
      });
    }

    return items.slice(0, 12);
  }, [activePicker, files, docs, skills, prefSnapshot.preferences?.prompt_templates, query]);

  const handleSelectSuggestion = (item: SuggestionItem) => {
    if (item.kind === "command") {
      if (item.insertText === "plan: ") {
        preferencesStore.setPlanningMode("always");
      }
      const suffix =
        slashMatch || !composerText
          ? ""
          : item.insertText.endsWith(" ") || item.insertText.endsWith("\n")
            ? composerText
            : `\n${composerText}`;
      aui.composer().setText(`${item.insertText}${suffix}`);
      setManualMode(null);
      return;
    }

    composerContextStore.addRef(item.ref);
    if (!manualMode) {
      if (atMatch) {
        const idx = composerText.lastIndexOf(`@${atMatch[1]}`);
        if (idx >= 0) {
          const next = `${composerText.slice(0, idx)}${composerText.slice(idx + 1 + atMatch[1].length)}`.trimStart();
          aui.composer().setText(next);
        }
      } else if (slashMatch) {
        aui.composer().setText("");
      }
    }
    setManualMode(null);
  };

  const totalEstimatedTokens = refs.reduce((sum, item) => sum + (item.estimated_tokens ?? 100), 0);

  return (
    <div className="relative space-y-2 pb-2">
      {activePicker && (
        <div
          role="listbox"
          aria-label={activePicker === "at" ? "Context reference suggestions" : "Slash command suggestions"}
          className="max-h-56 overflow-y-auto rounded-xl border border-border bg-elevated p-1.5 shadow-lg"
        >
          <div className="flex items-center justify-between px-2 py-1 text-[10px] uppercase tracking-wide text-muted-foreground">
            <span>
              {activePicker === "at" ? "Pin @file, @doc, or @skill context" : "Slash commands & skills"}
            </span>
            <button
              type="button"
              onClick={() => setManualMode(null)}
              className="rounded px-1.5 py-0.5 text-[10px] hover:bg-surface hover:text-foreground"
            >
              Esc
            </button>
          </div>
          {loading && suggestions.length === 0 ? (
            <div className="px-2 py-2 text-xs text-muted-foreground">Loading suggestions...</div>
          ) : suggestions.length === 0 ? (
            <div className="px-2 py-2 text-xs text-muted-foreground">No matching context found.</div>
          ) : (
            suggestions.map((item) => (
              <button
                key={item.key}
                type="button"
                role="option"
                onClick={() => handleSelectSuggestion(item)}
                className="flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-surface"
              >
                <span className="truncate font-mono text-accent">{item.title}</span>
                <span className="truncate text-[11px] text-muted-foreground">{item.subtitle}</span>
              </button>
            ))
          )}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-1.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={() => {
              setLoadedOnce(false);
              setManualMode((prev) => (prev === "at" ? null : "at"));
            }}
            className="rounded-md border border-border bg-input px-2 py-0.5 text-[11px] text-muted-foreground hover:border-accent hover:text-accent"
          >
            @ Add Context
          </button>
          <button
            type="button"
            onClick={() => {
              setLoadedOnce(false);
              setManualMode((prev) => (prev === "slash" ? null : "slash"));
            }}
            className="rounded-md border border-border bg-input px-2 py-0.5 text-[11px] text-muted-foreground hover:border-accent hover:text-accent"
          >
            / Commands
          </button>
          {refs.map((ref, idx) => (
            <span
              key={`${ref.kind}:${ref.ref_id}:${ref.start_line ?? ""}:${idx}`}
              className="inline-flex items-center gap-1 rounded-md border border-accent/40 bg-accent/10 px-2 py-0.5 text-[11px] text-accent"
            >
              {ref.kind === "file" ? (
                <button
                  type="button"
                  onClick={() => artifactStore.openFile(ref.ref_id, ref.start_line, ref.end_line)}
                  className="font-mono hover:underline"
                >
                  @{ref.label || ref.ref_id}
                </button>
              ) : (
                <span className="font-mono">
                  {ref.kind === "doc" ? `@doc:${ref.label || ref.ref_id}` : ref.label || `/${ref.ref_id}`}
                </span>
              )}
              <button
                type="button"
                aria-label={`Remove context ${ref.label || ref.ref_id}`}
                onClick={() => composerContextStore.removeRef(idx)}
                className="ml-0.5 text-muted-foreground hover:text-foreground"
              >
                ×
              </button>
            </span>
          ))}
        </div>
        {refs.length > 0 && (
          <span className="text-[10px] text-muted-foreground">
            ~{totalEstimatedTokens} pinned tok
          </span>
        )}
      </div>
    </div>
  );
}
