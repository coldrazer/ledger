import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The built app is served by the Python server from receipt_ledger/static/app; no CDN is used anywhere
// (the server's Content-Security-Policy only allows 'self').
export default defineConfig({
  plugins: [react()],
  base: "/",
  build: {
    outDir: "../receipt_ledger/static/app", emptyOutDir: true, sourcemap: false, chunkSizeWarningLimit: 300,
    rollupOptions: {
      output: {
        // libraries change less often than the app, so they get their own long-lived files
        manualChunks(id) {
          if (!id.includes("node_modules")) return undefined;
          if (/[\\/](react|react-dom|scheduler)[\\/]/.test(id)) return "react";
          if (id.includes("@radix-ui") || id.includes("cmdk")) return "ui";
          if (id.includes("@tanstack/react-query") || id.includes("@tanstack/query")) return "query";
          if (id.includes("@tanstack")) return "table";     // the line table: only the workspace needs it
          if (id.includes("motion") || id.includes("framer")) return "motion";
          if (id.includes("lucide-react")) return "icons";
          return undefined;   // the rest (zod, forms, cmdk...) goes with the screens that use it
        },
      },
    },
  },
  server: { proxy: { "/api": "http://127.0.0.1:8787" } },
});
