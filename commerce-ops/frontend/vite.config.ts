import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

export default defineConfig(({ command }) => ({
  base: command === "build" ? "/static/frontend/" : "/",
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    strictPort: true,
  },
  build: {
    manifest: true,
    // Keep stable framework bytes reusable across feature deployments.
    rolldownOptions: {
      output: { codeSplitting: { groups: [
        { name: "framework", test: /node_modules\/(react|react-dom|react-router|react-router-dom|scheduler|zod|@tanstack)\// },
      ] } },
    },
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: false,
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    restoreMocks: true,
  },
}));
