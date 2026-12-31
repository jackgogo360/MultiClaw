import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "path";

function trimTrailingWhitespacePlugin() {
  return {
    name: "trim-trailing-whitespace",
    generateBundle(_options: unknown, bundle: Record<string, { type: string; code?: string; source?: string | Uint8Array }>) {
      for (const entry of Object.values(bundle)) {
        if (entry.type === "chunk" && typeof entry.code === "string") {
          entry.code = entry.code.replace(/[ \t]+$/gm, "");
          continue;
        }
        if (entry.type === "asset" && typeof entry.source === "string") {
          entry.source = entry.source.replace(/[ \t]+$/gm, "");
        }
      }
    },
  };
}

export default defineConfig({
  plugins: [react(), tailwindcss(), trimTrailingWhitespacePlugin()],
  resolve: {
    alias: { "@": path.resolve(import.meta.dirname, "./src") },
  },
  server: {
    proxy: {
      "/api": {
        target: "http://127.0.0.1:15800",
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: "../src/multiclaw/static",
    emptyOutDir: true,
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            {
              name: "react-vendor",
              test: /node_modules[\\/](?:react|react-dom|scheduler)[\\/]/,
            },
            {
              name: "assistant-ui-markdown",
              test: /node_modules[\\/](?:@assistant-ui[\\/]react-markdown|remark|rehype|unified|micromark|mdast|hast|katex)[\\/]/,
            },
            {
              name: "assistant-ui",
              test: /node_modules[\\/](?:@assistant-ui)[\\/]/,
            },
            {
              name: "ui-vendor",
              test: /node_modules[\\/](?:@radix-ui|lucide-react|zustand|clsx|tailwind-merge)[\\/]/,
            },
            {
              name: "ai-sdk",
              test: /node_modules[\\/](?:ai|@ai-sdk|zod)[\\/]/,
            },
          ],
        },
      },
    },
  },
});
