import { fileURLToPath } from "node:url"
import tailwindcss from "@tailwindcss/vite"
import react from "@vitejs/plugin-react"
import { defineConfig } from "vite"

// https://vite.dev/config/
export default defineConfig({
  // Relative asset URLs: the same build is served at / (standalone) and at
  // /apps/<name>/api/ui/ (KiroCrew proxy). The backend rewrites the shell's
  // "./" to the right prefix per request; chunks resolve against import.meta.url.
  base: "./",
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    proxy: {
      // dev mode: the FastAPI backend runs on 7780
      "/api": "http://localhost:7780",
      "/ws": { target: "ws://localhost:7780", ws: true },
    },
  },
})
