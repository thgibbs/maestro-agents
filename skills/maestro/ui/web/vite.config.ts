import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

const rootDir = path.dirname(fileURLToPath(import.meta.url));
const staticDir = process.env.MAESTRO_UI_STATIC
  ? path.resolve(process.env.MAESTRO_UI_STATIC)
  : path.resolve(rootDir, "../static");
const cacheDir = process.env.MAESTRO_UI_CACHE_DIR
  ? path.resolve(process.env.MAESTRO_UI_CACHE_DIR)
  : undefined;

// Single un-hashed deterministic IIFE bundle (published by the release train into release/app.js).
// No dev server: local iteration uses `python3 project/preview-ui` so strict CSP always applies.
export default defineConfig({
  root: rootDir,
  publicDir: false,
  define: {
    "process.env.NODE_ENV": JSON.stringify("production"),
  },
  ...(cacheDir ? { cacheDir } : {}),
  build: {
    outDir: staticDir,
    emptyOutDir: false,
    sourcemap: false,
    minify: true,
    cssCodeSplit: false,
    lib: {
      entry: path.resolve(rootDir, "src/main.ts"),
      name: "MaestroUI",
      formats: ["iife"],
      fileName: () => "app.js",
    },
    rolldownOptions: {
      output: {
        banner: '"use strict";',
      },
    },
  },
  test: {
    include: ["tests/**/*.test.{ts,tsx}"],
    globalSetup: ["./tests/globalSetup.ts"],
    environment: "node",
    // Vitest's 5 s default fails the grouped jsdom tests under pin-tests' load (#626); its watchdog catches a real hang.
    testTimeout: 30000,
    ...(cacheDir ? { fsModuleCachePath: path.join(cacheDir, "vitest") } : {}),
  },
});
