import { defineConfig } from "vite";

const target = "http://127.0.0.1:8000";
const proxy = {
  "/api": { target, changeOrigin: true },
  "/health": { target, changeOrigin: true },
};

export default defineConfig({
  server: { host: "127.0.0.1", port: 5173, strictPort: true, proxy },
  preview: { host: "127.0.0.1", port: 4173, strictPort: true, proxy },
});
