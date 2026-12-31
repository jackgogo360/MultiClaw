import {
  modelsApi,
  preferencesApi,
  type ModelInfo,
  type PlanningMode,
  type PreferencesUpdateInput,
  type UserPreferences,
} from "./api";

type PreferencesState = {
  loaded: boolean;
  loading: boolean;
  error: string | null;
  defaultModel: string;
  models: ModelInfo[];
  preferences: UserPreferences | null;
  selectedModel: string | null;
  planningMode: PlanningMode | null;
};

const listeners = new Set<() => void>();

let state: PreferencesState = {
  loaded: false,
  loading: false,
  error: null,
  defaultModel: "",
  models: [],
  preferences: null,
  selectedModel: null,
  planningMode: null,
};

function emit() {
  for (const listener of listeners) {
    listener();
  }
}

function setState(next: PreferencesState) {
  state = next;
  emit();
}

export const preferencesStore = {
  subscribe(listener: () => void) {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },

  getSnapshot() {
    return state;
  },

  reset() {
    setState({
      loaded: false,
      loading: false,
      error: null,
      defaultModel: "",
      models: [],
      preferences: null,
      selectedModel: null,
      planningMode: null,
    });
  },

  setSelectedModel(model: string | null) {
    setState({ ...state, selectedModel: model });
  },

  setPlanningMode(mode: PlanningMode | null) {
    setState({ ...state, planningMode: mode });
  },

  async refresh() {
    setState({ ...state, loading: true, error: null });
    try {
      const [modelsRes, prefsRes] = await Promise.all([
        modelsApi.list(),
        preferencesApi.get(),
      ]);
      const validIds = new Set(modelsRes.models.map((item) => item.id));
      const nextSelected =
        state.selectedModel && validIds.has(state.selectedModel)
          ? state.selectedModel
          : null;
      setState({
        ...state,
        loaded: true,
        loading: false,
        error: null,
        defaultModel: modelsRes.default_model,
        models: modelsRes.models,
        preferences: prefsRes,
        selectedModel: nextSelected,
      });
    } catch (error) {
      setState({
        ...state,
        loading: false,
        error: error instanceof Error ? error.message : "Failed to load preferences",
      });
    }
  },

  async updatePreferences(input: PreferencesUpdateInput) {
    const updated = await preferencesApi.update(input);
    const modelsRes = await modelsApi.list().catch(() => null);
    setState({
      ...state,
      loaded: true,
      error: null,
      preferences: updated,
      defaultModel: modelsRes?.default_model ?? updated.default_model ?? state.defaultModel,
      models: modelsRes?.models ?? state.models,
    });
    return updated;
  },
};
