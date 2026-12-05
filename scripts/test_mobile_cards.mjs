import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { suites, testNamePattern } from "./mobile_cards_config.mjs";

const cwd = fileURLToPath(new URL("../frontend", import.meta.url));
for (const [config, files] of suites) {
  const result = spawnSync(process.execPath, [
    "node_modules/vitest/vitest.mjs", "run", "--configLoader", "runner",
    "--config", config, "--maxWorkers", "1", "-t", testNamePattern, ...files,
  ], { cwd, stdio: "inherit", env: { ...process.env, DECK_MOBILE_BROWSER: "1" } });
  if (result.status !== 0) process.exit(result.status ?? 1);
}
