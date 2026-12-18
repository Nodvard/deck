import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

import { kitDedupe, kitFsAllow } from "./kit.resolve";
import { xtermCsp } from "./xterm.csp";

// Proxy auf :8080 im Entwicklungsbetrieb (docs/00-DECISIONS.md D-03: das Frontend wird
// im Produktivbetrieb vom Backend als StaticFiles ausgeliefert -- ein Port, ein Dienst.
// Im Dev-Modus laufen zwei Server, deshalb der Proxy statt CORS-Konfiguration).
export default defineConfig({
  plugins: [react(), xtermCsp()],
  // Kern-Seiten nutzen das UI-Kit (extensions/_shared) direkt, wie die Erweiterungen (kit.resolve.ts).
  resolve: { dedupe: kitDedupe },
  // Neue Bundle-Adressen verhindern veraltete Seiten aus dem Browsercache.
  define: { __BUILD_ID__: JSON.stringify(Date.now().toString(36)) },
  // noVNC braucht Top-Level-await.
  build: { target: "es2022" },
  optimizeDeps: { exclude: ["@xterm/xterm"], esbuildOptions: { target: "es2022" } },
  server: {
    fs: { allow: kitFsAllow },
    proxy: {
      // Terminal und Ereignisse verwenden WebSockets.
      "/api": { target: "http://127.0.0.1:8080", ws: true },
    },
  },
});
