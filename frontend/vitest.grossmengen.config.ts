import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

import { kitDedupe, kitFsAllow } from "./kit.resolve";

export default defineConfig({
  plugins: [react()],
  resolve: { dedupe: kitDedupe },
  server: { fs: { allow: kitFsAllow } },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    globals: true,
    testTimeout: 60_000,
    include: [
      "grossmengen/*.release.tsx",
      "../extensions/{backups,proxmox,system}/frontend/src/*.ladefehler.test.tsx",
    ],
  },
});
