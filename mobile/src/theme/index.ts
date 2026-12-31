// Mirrors the semantic tokens in frontend/src/index.css (@theme).
export const colors = {
  background: "#1a1a1c",
  foreground: "#ececee",
  surface: "#212124",
  elevated: "#2a2a2e",
  input: "#1e1e21",
  border: "#2e2e32",
  accent: "#d4a853",
  danger: "#e5534b",
  success: "#57ab5a",
  muted: "#9d9da6",
} as const;

export const spacing = { xs: 4, sm: 8, md: 12, lg: 16, xl: 24 } as const;
export const radius = { sm: 6, md: 10, lg: 16 } as const;
export const mono = "Menlo";
