import type { ChatContextRef } from "./api";

type ComposerContextState = {
  refs: ChatContextRef[];
};

const listeners = new Set<() => void>();

let state: ComposerContextState = {
  refs: [],
};

function emit() {
  for (const listener of listeners) {
    listener();
  }
}

function sameRef(a: ChatContextRef, b: ChatContextRef): boolean {
  return (
    a.kind === b.kind &&
    a.ref_id === b.ref_id &&
    (a.start_line ?? null) === (b.start_line ?? null) &&
    (a.end_line ?? null) === (b.end_line ?? null)
  );
}

export const composerContextStore = {
  subscribe(listener: () => void) {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  getSnapshot() {
    return state;
  },
  addRef(ref: ChatContextRef) {
    if (state.refs.length >= 12) return;
    if (state.refs.some((item) => sameRef(item, ref))) return;
    state = { refs: [...state.refs, ref] };
    emit();
  },
  removeRef(index: number) {
    state = { refs: state.refs.filter((_, i) => i !== index) };
    emit();
  },
  clear() {
    if (state.refs.length === 0) return;
    state = { refs: [] };
    emit();
  },
  consumeRefs(): ChatContextRef[] {
    if (state.refs.length === 0) return [];
    const current = state.refs.map(({ kind, ref_id, label, start_line, end_line }) => ({
      kind,
      ref_id,
      ...(label ? { label } : {}),
      ...(start_line != null ? { start_line } : {}),
      ...(end_line != null ? { end_line } : {}),
    }));
    state = { refs: [] };
    emit();
    return current;
  },
};
