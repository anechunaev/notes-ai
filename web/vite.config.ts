import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vite";

// Dev server mirrors the production Node server: /api and /ws go to the FastAPI backend.
const api = process.env.API_URL ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [vue()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": { target: api, changeOrigin: false },
      "/ws": { target: api.replace(/^http/, "ws"), ws: true },
    },
  },
});
