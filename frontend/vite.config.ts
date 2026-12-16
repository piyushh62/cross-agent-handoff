import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The production build is written into the Python package so `handoff serve`
// can serve it from the same origin as the API. In development, `npm run dev`
// proxies /api to a running `handoff serve` on port 8765.
export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "../src/agent_handoff/webui",
    emptyOutDir: true,
  },
  server: {
    proxy: { "/api": "http://127.0.0.1:8765" },
  },
});
