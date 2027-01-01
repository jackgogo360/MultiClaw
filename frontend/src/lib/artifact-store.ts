import type { ComputerFrameData } from "./api";

export type PreviewArtifact = {
  title: string;
  kind: "html" | "svg" | "mermaid" | "text";
  content: string;
};

export type DrawerMode = "closed" | "files" | "diff" | "artifact" | "computer";

type ArtifactState = {
  mode: DrawerMode;
  artifact: PreviewArtifact | null;
  selectedFilePath: string | null;
  highlightStart: number | null;
  highlightEnd: number | null;
  computerFrame: ComputerFrameData | null;
  computerSessionId: string | null;
};

const listeners = new Set<() => void>();

let state: ArtifactState = {
  mode: "closed",
  artifact: null,
  selectedFilePath: null,
  highlightStart: null,
  highlightEnd: null,
  computerFrame: null,
  computerSessionId: null,
};

function emit() {
  for (const listener of listeners) {
    listener();
  }
}

export const artifactStore = {
  subscribe(listener: () => void) {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  getSnapshot() {
    return state;
  },
  openFiles() {
    state = { ...state, mode: "files" };
    emit();
  },
  openFile(path: string, startLine?: number | null, endLine?: number | null) {
    state = {
      ...state,
      mode: "files",
      selectedFilePath: path,
      highlightStart: startLine ?? null,
      highlightEnd: endLine ?? startLine ?? null,
    };
    emit();
  },
  openDiff() {
    state = { ...state, mode: "diff" };
    emit();
  },
  openArtifact(artifact: PreviewArtifact) {
    state = { ...state, mode: "artifact", artifact };
    emit();
  },
  openComputer(sessionId?: string | null) {
    state = {
      ...state,
      mode: "computer",
      computerSessionId: sessionId ?? state.computerSessionId,
    };
    emit();
  },
  acceptComputerFrame(frame: ComputerFrameData) {
    const shouldAutoOpen =
      frame.status === "running" && state.mode === "closed";
    state = {
      ...state,
      mode: shouldAutoOpen ? "computer" : state.mode,
      computerFrame: frame,
      computerSessionId: frame.session_id,
    };
    emit();
  },
  clearComputer() {
    state = {
      ...state,
      computerFrame: null,
      computerSessionId: null,
      mode: state.mode === "computer" ? "closed" : state.mode,
    };
    emit();
  },
  setArtifact(artifact: PreviewArtifact | null) {
    state = { ...state, artifact };
    emit();
  },
  close() {
    state = { ...state, mode: "closed" };
    emit();
  },
};
