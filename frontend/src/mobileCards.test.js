// @vitest-environment node
import { spawnSync } from "node:child_process";
import { copyFileSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test } from "vitest";
import { suites, testNamePattern } from "../../scripts/mobile_cards_config.mjs";

test("Mobiler Testlauf startet beide Vitest-Läufe über einen verlinkten Pfad", () => {
  const root = mkdtempSync(join(tmpdir(), "nodvard-deck-mobile-"));
  try {
    const scripts = join(root, "scripts");
    const vitest = join(root, "frontend", "node_modules", "vitest");
    const link = join(root, "linked-scripts");
    mkdirSync(scripts);
    mkdirSync(vitest, { recursive: true });
    for (const file of ["test_mobile_cards.mjs", "mobile_cards_config.mjs"]) {
      copyFileSync(new URL(`../../scripts/${file}`, import.meta.url), join(scripts, file));
    }
    symlinkSync(scripts, link, "junction");
    writeFileSync(join(vitest, "vitest.mjs"), `
      const args = process.argv.slice(2);
      const filterIndex = args.indexOf("-t");
      console.log(JSON.stringify({
        command: args[0],
        config: args[args.indexOf("--config") + 1],
        filter: args[filterIndex + 1],
        files: args.slice(filterIndex + 2),
        browser: process.env.DECK_MOBILE_BROWSER,
      }));
    `);

    const result = spawnSync(process.execPath, [join(link, "test_mobile_cards.mjs")], {
      cwd: root, encoding: "utf8", timeout: 5000,
      env: { ...process.env, DECK_MOBILE_BROWSER: "" },
    });
    expect(result.error).toBeUndefined();
    expect(result.status, result.stderr).toBe(0);
    const runs = result.stdout.trim().split(/\r?\n/).map(line => JSON.parse(line));
    expect(runs.map(run => run.config)).toEqual(["vitest.config.ts", "vitest.extensions.config.ts"]);
    expect(runs).toEqual(suites.map(([config, files]) => ({
      command: "run", config, filter: testNamePattern, files, browser: "1",
    })));
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test.each([
  ["Proxmox", "../extensions/proxmox/frontend/src/ProxmoxNodePage.test.tsx", [
    "Gaststatus wechselt bei 768 px", "Gäste, Pools, Pakete und Aufgaben sind Karten",
    "Verbindungsaktionen umbrechen in der Karte",
  ]],
  ["Docker-Speicher", "../extensions/docker/frontend/src/ContainersPage.test.tsx", [
    "Docker-Speicher bleibt unter 900 px eine Karte",
    ...[390, 768, 899, 900, 960, 1024, 1280, 1440].map(width => `Tabellenlayout bei ${width} px`),
  ]],
])("Mobiler Testlauf wählt die Layouttests für %s aus", (_module, file, expectedNames) => {
  const [config, files] = suites.find(([config]) => config === "vitest.extensions.config.ts");
  expect(files).toContain(file);
  const result = spawnSync(process.execPath, [
    "node_modules/vitest/vitest.mjs", "list", file, "--configLoader", "runner",
    "--config", config, "--maxWorkers", "1", "-t", testNamePattern, "--json",
  ], {
    cwd: fileURLToPath(new URL("..", import.meta.url)), encoding: "utf8", timeout: 40000,
    env: { ...process.env, DECK_MOBILE_BROWSER: "1" },
  });
  expect(result.error).toBeUndefined();
  expect(result.status, result.stdout + result.stderr).toBe(0);
  const names = JSON.parse(result.stdout).map(test => test.name);
  expect(names).toHaveLength(expectedNames.length);
  expect(names).toEqual(expect.arrayContaining(expectedNames.map(name => expect.stringContaining(name))));
}, 45000);
