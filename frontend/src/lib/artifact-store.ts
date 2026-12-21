export type PreviewArtifact = {
  title: string;
  kind: "html" | "svg" | "mermaid" | "text";
  content: string;
};

export type DrawerMode = "closed" | "files" | "artifact";

type ArtifactState = {
  mode: DrawerMode;
  artifact: PreviewArtifact | null;
};

const listeners = new Set<() => void>();

let state: ArtifactState = {
  mode: "closed",
  artifact: null,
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
  openArtifact(artifact: PreviewArtifact) {
    state = { mode: "artifact", artifact };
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
