import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { execFileSync, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { changedLines, touches, checkCodeQuality } from "./check_code_quality.mjs";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = file => fs.readFileSync(path.join(root, file), "utf8").replaceAll("\r\n", "\n");
const checker = "scripts/check_code_quality.mjs";
const pathKey = Object.keys(process.env).find(key => key.toLowerCase() === "path");
const bin = path.join(root, ".venv", process.platform === "win32" ? "Scripts" : "bin");
const env = { ...process.env, [pathKey]: [bin, process.env[pathKey]].join(path.delimiter) };

function fixture(t, files = {}, { initial = false } = {}) {
  const repo = fs.mkdtempSync(path.join(os.tmpdir(), "deck-quality-test-"));
  t.after(() => fs.rmSync(repo, { recursive: true, force: true }));
  const git = (...args) => execFileSync("git", args, { cwd: repo, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
  const write = (file, source) => {
    fs.mkdirSync(path.dirname(path.join(repo, file)), { recursive: true });
    fs.writeFileSync(path.join(repo, file), source);
  };
  git("init");
  git("config", "user.name", "Test");
  git("config", "user.email", "test@example.invalid");
  git("config", "core.autocrlf", "false");
  write("scripts/ruff_quality.toml", read("scripts/ruff_quality.toml"));
  for (const [file, source] of Object.entries(files)) write(file, source);
  git("add", ".");
  if (!initial) git("commit", "--no-gpg-sign", "-qm", "Basis");
  return { repo, git, write, check: options => checkCodeQuality(repo, options) };
}

test("Diff-Zeilen behandeln Ersetzungen, Einfügungen und Löschungen", () => {
  const lines = changedLines("@@ -1 +1 @@\n@@ -3,0 +4,2 @@\n@@ -8,2 +9,0 @@\n");
  assert.deepEqual(lines, [[1, 1], [4, 2]]);
  assert.equal(touches(lines, 2, 4), true);
  assert.equal(touches(lines, 6), false);
});

test("Altbestand bleibt nach einer Zeilenverschiebung erlaubt, neuer Befund blockiert", t => {
  const f = fixture(t, { "sample.py": "def run():\n    old = 1\n    return 2\n" });
  f.write("sample.py", "# Test\ndef run():\n    old = 1\n    return 2\n");
  assert.deepEqual(f.check(), []);
  f.write("sample.py", "# Test\ndef run():\n    old = 1\n    new = 3\n    return 2\n");
  assert.match(f.check().join("\n"), /sample.py:4:.*F841/);
  assert.equal(f.check().length, 1);
});

const pythonCases = {
  B018: "def run():\n    42\n",
  B015: "def run(value):\n    value == 1\n",
  F841: "def run():\n    unused = 1\n",
  S110: "try:\n    work()\nexcept ValueError:\n    pass\n",
  PLW0127: "value = 1\nvalue = value\n",
  PLW0128: "a, b, a = (1, 2, 3)\n",
  SIM115: "handle = open('sample.txt')\n",
  RET503: "def run(value):\n    if value:\n        return 1\n",
  B904: "try:\n    work()\nexcept ValueError:\n    raise RuntimeError('failed')\n",
};

for (const [rule, source] of Object.entries(pythonCases)) {
  test(`Neue Datei blockiert ${rule}`, t => {
    const f = fixture(t);
    f.write("new.py", source);
    f.git("add", "new.py");
    assert.ok(f.check({ staged: true }).some(line => line.includes(`: ${rule} `)));
  });
}

test("Farbige Git-Ausgabe verdeckt keine Befunde", t => {
  const f = fixture(t);
  f.git("config", "color.ui", "always");
  f.write("new.py", pythonCases.F841);
  f.git("add", "new.py");
  assert.match(f.check().join("\n"), /F841/);
});

test("Binärattribut verdeckt keine geänderten Python-Zeilen", t => {
  const f = fixture(t, { "sample.py": "def run():\n    return 1\n" });
  f.write(".gitattributes", "sample.py -diff\n");
  f.write("sample.py", pythonCases.F841);
  f.git("add", ".gitattributes", "sample.py");
  for (const staged of [true, false]) {
    assert.match(f.check({ staged }).join("\n"), /sample\.py:2:.*F841/);
  }
});

test("Git-Kontext zwischen Änderungen zählt nicht als Änderung", t => {
  const f = fixture(t, { "sample.py": pythonCases.F841 });
  f.git("config", "diff.interHunkContext", "50");
  f.write("sample.py", "# Anfang\n" + pythonCases.F841 + "# Ende\n");
  assert.deepEqual(f.check(), []);
});

test("Eckige Klammern im Dateinamen übernehmen keine fremden Zeilen", t => {
  const f = fixture(t, { "test_[ab].py": pythonCases.F841, "test_a.py": pythonCases.F841 });
  f.write("test_[ab].py", pythonCases.F841 + "# Ende\n");
  f.write("test_a.py", pythonCases.F841.replace("1", "2"));
  const findings = f.check();
  assert.equal(findings.length, 1);
  assert.match(findings[0], /test_a\.py:2:.*F841/);
});

test("Vor dem ersten Commit wird der gesamte Index geprüft", t => {
  const f = fixture(t, { "README.md": "Test\n" }, { initial: true });
  assert.deepEqual(f.check({ staged: true }), []);
  f.write("new.py", pythonCases.F841);
  f.git("add", "new.py");
  assert.match(f.check({ staged: true }).join("\n"), /F841/);
  assert.throws(() => f.check({ staged: true, base: "HEAD" }));
});

test("Geänderte Befundzeile im Bestand wird geprüft", t => {
  const f = fixture(t, { "sample.py": pythonCases.F841 });
  f.write("sample.py", pythonCases.F841.replace("1", "2"));
  assert.match(f.check().join("\n"), /F841/);
});

test("Kommentar im except-Block und Funktionen ohne Rückgabewert bleiben erlaubt", t => {
  const f = fixture(t);
  f.write("sample.py", "def run():\n    try:\n        work()\n    except ValueError:\n        # Die Datei darf fehlen.\n        pass\n");
  f.git("add", "sample.py");
  assert.deepEqual(f.check({ staged: true }), []);
  f.write("sample.py", "try:\n    work()\nexcept ValueError:\n    #\n    pass\n");
  f.git("add", "sample.py");
  assert.match(f.check({ staged: true }).join("\n"), /S110/);
});

test("Einzeiliges except mit pass braucht einen nicht leeren Kommentar", t => {
  const f = fixture(t);
  f.write("sample.py", "try:\n    work()\nexcept ValueError: pass  # Die Datei darf fehlen.\n");
  f.git("add", "sample.py");
  assert.deepEqual(f.check(), []);
  f.write("sample.py", "try:\n    work()\nexcept ValueError: pass  #\n");
  assert.match(f.check().join("\n"), /S110/);
});

test("S110 zählt eine Raute im String nicht als Begründung", t => {
  const f = fixture(t);
  f.write("sample.py", 'try:\n    work()\nexcept error_types["status:pass#retry"]:\n    pass\n');
  f.git("add", "sample.py");
  assert.match(f.check().join("\n"), /sample\.py:3:.*S110/);
});

test("S110 erkennt die Begründung am Ende eines mehrzeiligen except-Kopfs", t => {
  const f = fixture(t);
  const header = "try:\n    work()\nexcept (\n    ValueError,\n    KeyError,\n):";
  f.write("sample.py", header + "  # Der Eintrag darf fehlen.\n    pass\n");
  f.git("add", "sample.py");
  assert.deepEqual(f.check(), []);
  f.write("sample.py", header + "  #\n    pass\n");
  assert.match(f.check().join("\n"), /S110/);
});

test("Hook prüft den Index unabhängig vom Arbeitsverzeichnis", t => {
  const f = fixture(t, { "sample.py": "def run():\n    return 1\n" });
  f.write("sample.py", pythonCases.F841);
  f.git("add", "sample.py");
  f.write("sample.py", "def run():\n    return 2\n");
  assert.match(f.check({ staged: true }).join("\n"), /F841/);
  f.git("add", "sample.py");
  f.write("sample.py", pythonCases.F841);
  assert.deepEqual(f.check({ staged: true }), []);
});

test("Die Prüfung lässt fremde node_modules hinter einem Frontend-Link unberührt", t => {
  const f = fixture(t);
  f.write("extensions/sample/frontend/src/sample.ts", "export const value = 1;\n");
  f.git("add", "extensions");
  f.write("outside/node_modules", "behalten");
  const outside = path.join(f.repo, "outside");
  if (process.platform === "win32") {
    // Git legt Links ohne Symlink-Rechte als Textdatei ab. Eine Junction braucht diese Rechte nicht.
    const makeTemp = fs.mkdtempSync;
    t.mock.method(fs, "mkdtempSync", prefix => {
      const snapshot = makeTemp(prefix);
      fs.symlinkSync(outside, path.join(snapshot, "frontend"), "junction");
      return snapshot;
    });
  } else {
    f.write("target", outside);
    const blob = f.git("hash-object", "-w", "target").trim();
    f.git("update-index", "--add", "--cacheinfo", `120000,${blob},frontend`);
  }
  assert.throws(() => f.check({ staged: true }), /frontend ist kein Verzeichnis/);
  assert.equal(fs.readFileSync(path.join(f.repo, "outside/node_modules"), "utf8"), "behalten");
});

for (const file of ["frontend/src/sample.ts", "extensions/sample/frontend/src/sample.ts",
  "frontend/src/sample.mts", "extensions/sample/frontend/src/sample.cts"]) {
  test(`TypeScript prüft neue Befunde und erlaubt Altbestand in ${file}`, t => {
    const config = file.startsWith("frontend/") ? "frontend/tsconfig.json" : "extensions/tsconfig.json";
    const f = fixture(t, {
      [config]: JSON.stringify({ compilerOptions: { target: "ES2022", noEmit: true }, include: ["**/*"] }),
      [file]: "export function run() {\n  const old = 1;\n  return 2;\n}\n",
    });
    f.write(file, "// Test\nexport function run() {\n  const old = 1;\n  return 2;\n}\n");
    assert.deepEqual(f.check(), []);
    f.write(file, "// Test\nexport function run(unused: number) {\n  const old = 1;\n  const added = 3;\n  return 2;\n}\n");
    f.git("add", file);
    f.write(file, "export function run() { return 1; }\n");
    const findings = f.check({ staged: true });
    assert.equal(findings.length, 2);
    assert.ok(findings.every(line => line.includes("TS6133")));
    assert.ok(findings.some(line => line.includes("unused")));
    assert.ok(findings.some(line => line.includes("added")));
  });
}

test("Gelöschte Dateien werden übersprungen, Umbenennungen vollständig geprüft", t => {
  const f = fixture(t, { "old.py": pythonCases.F841 });
  f.git("mv", "old.py", "renamed.py");
  assert.match(f.check({ staged: true }).join("\n"), /renamed.py:.*F841/);
  f.git("rm", "-f", "renamed.py");
  assert.deepEqual(f.check({ staged: true }), []);
});

test("Ungültige Basis und fehlendes Ruff brechen ab", t => {
  const f = fixture(t, { "sample.py": "value = 1\n" });
  assert.throws(() => f.check({ base: "missing-revision" }));
  f.write("sample.py", "value = 2\n");
  assert.throws(() => f.check({ ruff: path.join(f.repo, "missing-ruff") }), /ENOENT/);
});

test("CI und Hook führen die Prüfung vor den bisherigen Frontend-Prüfungen aus", () => {
  const ci = read(".github/workflows/ci.yml");
  const hook = read(".githooks/pre-commit");
  assert.match(ci, /fetch-depth: 0/);
  assert.match(ci, /pip install ruff==0\.17\.3/);
  assert.match(ci, /node --test scripts\/test_code_quality\.mjs/);
  assert.match(ci, /github\.event\.pull_request\.base\.sha \|\| github\.event\.before/);
  const hookCheck = hook.indexOf('node --input-type=module - --staged < "$checker"');
  const hookExit = hook.indexOf('if [ -z "$staged_ext_frontend_files" ]');
  assert.ok(hookCheck >= 0 && hookExit > hookCheck);
  const ciCheck = ci.indexOf("check_code_quality.mjs --base");
  assert.ok(ciCheck >= 0 && ci.indexOf("npm run typecheck\n") > ciCheck);
  assert.match(read("docs/CODEQUALITAET.md"), /## CI/);
});

test("CI lässt die Frontend-Prüfungen laufen und übernimmt Diff-Fehler am Ende", () => {
  const ci = read(".github/workflows/ci.yml").split("  frontend:\n")[1];
  const diff = ci.split("      - name: Codequalität der geänderten Zeilen\n")[1].split("\n      - ")[0];
  assert.match(diff, /id: quality\n/);
  assert.match(diff, /continue-on-error: true\n/);
  assert.match(diff, /QUALITY_FORCED: \$\{\{ github\.event\.forced \}\}/);
  assert.match(ci, /build_extension_frontends\.mjs --check\n[^]*if: steps\.quality\.outcome == 'failure'\n +run: exit 1/);
});

test("Die Anleitung installiert die CI-Version in der bevorzugten Umgebung", () => {
  const docs = read("docs/CODEQUALITAET.md");
  assert.match(docs, /^\.venv\/bin\/python -m pip install ruff==0\.17\.3$/m);
});

function runShell(f, command, variables = {}) {
  return spawnSync("bash", ["-ec", command], {
    cwd: f.repo, encoding: "utf8", env: { ...env, ...variables },
  });
}

const ciCommand = read(".github/workflows/ci.yml").split("      - name: Codequalität der geänderten Zeilen\n")[1]
  .split("\n      - ")[0].split("        run: |\n")[1];

test("CI akzeptiert den ersten Push ohne Vorgänger", t => {
  const f = fixture(t, { [checker]: read(checker), "sample.py": pythonCases.F841 });
  const result = runShell(f, ciCommand, { GITHUB_EVENT_NAME: "push", QUALITY_BASE_SHA: "0".repeat(40) });
  assert.equal(result.status, 0, result.stderr);
});

test("CI lädt den fehlenden Vorgänger eines Force-Pushs nach", t => {
  const origin = fixture(t, { "sample.py": "value = 1\n" });
  const f = fixture(t, { [checker]: read(checker), "sample.py": pythonCases.F841 });
  f.git("remote", "add", "origin", origin.repo);
  const result = runShell(f, ciCommand, {
    GITHUB_EVENT_NAME: "push", QUALITY_BASE_SHA: origin.git("rev-parse", "HEAD").trim(), QUALITY_FORCED: "true",
  });
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /F841/);
});

test("CI überspringt einen auch auf origin fehlenden Vorgänger nur nach Force-Push", t => {
  const origin = fixture(t);
  const f = fixture(t, { [checker]: read(checker), "sample.py": pythonCases.F841 });
  f.git("remote", "add", "origin", origin.repo);
  const run = forced => runShell(f, ciCommand, {
    GITHUB_EVENT_NAME: "push", QUALITY_BASE_SHA: "a".repeat(40), QUALITY_FORCED: String(forced),
  });
  const result = run(true);
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /::warning::.*Force-Push/);
  const regular = run(false);
  assert.equal(regular.status, 1, regular.stderr);
  assert.doesNotMatch(regular.stdout, /::warning::/);
});

function advancedTarget(t) {
  const f = fixture(t, { [checker]: read(checker), "sample.py": pythonCases.F841 });
  f.write("sample.py", "def run():\n    return 1\n");
  f.git("add", "sample.py");
  const previous = f.git("commit-tree", "--no-gpg-sign", f.git("write-tree").trim(), "-p", "HEAD", "-m", "Zielzweig").trim();
  f.git("update-ref", "refs/remotes/origin/main", previous);
  f.git("restore", "--source=HEAD", "--staged", "--worktree", "sample.py");
  return { f, previous };
}

test("Push vergleicht direkt, PR mit der gemeinsamen Basis", t => {
  const { f, previous } = advancedTarget(t);
  const run = event => runShell(f, ciCommand, { GITHUB_EVENT_NAME: event, QUALITY_BASE_SHA: previous });
  const push = run("push");
  assert.equal(push.status, 1, push.stderr);
  assert.match(push.stderr, /F841/);
  const pr = run("pull_request");
  assert.equal(pr.status, 0, pr.stderr);
});

test("Lokales Beispiel verwendet die gemeinsame Basis", t => {
  const { f } = advancedTarget(t);
  const example = read("docs/CODEQUALITAET.md").match(/^node scripts\/check_code_quality\.mjs --base .+$/m)[0];
  const local = runShell(f, example);
  assert.equal(local.status, 0, local.stderr);
});

const gitConfigDir = fs.mkdtempSync(path.join(os.tmpdir(), "deck-quality-config-"));
process.on("exit", () => fs.rmSync(gitConfigDir, { recursive: true, force: true }));
const emptyConfig = path.join(gitConfigDir, "leer");
fs.writeFileSync(emptyConfig, "");
const isolated = { GIT_CONFIG_GLOBAL: emptyConfig };

function runSetup(f, variables = isolated) {
  f.write(checker, read(checker));
  f.write(".githooks/pre-commit", read(".githooks/pre-commit"));
  const setup = read("docs/CODEQUALITAET.md").split("```bash\n")[1].split("```")[0];
  return runShell(f, setup, variables);
}

function installHook(f) {
  const result = runSetup(f);
  assert.equal(result.status, 0, result.stderr);
  return () => runShell(f, "git hook run pre-commit", isolated);
}

test("Verschobenes Projektverzeichnis behält den Hook", t => {
  const f = fixture(t);
  installHook(f);
  const moved = `${f.repo}-verschoben`;
  fs.renameSync(f.repo, moved);
  // Die Fixture räumt nur den alten Pfad auf, `force` übergeht dort, dass er nach dem Umbenennen fehlt.
  t.after(() => fs.rmSync(moved, { recursive: true, force: true }));
  fs.writeFileSync(path.join(moved, "sample.py"), pythonCases.F841);
  execFileSync("git", ["add", "sample.py"], { cwd: moved });
  const result = runShell({ repo: moved }, "git hook run pre-commit", isolated);
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /F841/);
});

test("Installation ersetzt den bisherigen Eintrag und ist wiederholbar", t => {
  const f = fixture(t);
  f.git("config", "core.hooksPath", path.join(f.repo, ".git/deck-hooks"));
  const run = installHook(f);
  assert.throws(() => f.git("config", "--local", "--get", "core.hooksPath"));
  f.write("sample.py", pythonCases.F841);
  f.git("add", "sample.py");
  const result = run();
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /F841/);
  installHook(f);
});

test("Installation meldet ein global gesetztes core.hooksPath", t => {
  const f = fixture(t);
  const config = path.join(gitConfigDir, "global");
  fs.writeFileSync(config, "[core]\n\thooksPath = /tmp/andere-hooks\n");
  const result = runSetup(f, { GIT_CONFIG_GLOBAL: config });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /core\.hooksPath/);
});

test("Abgebrochene Installation lässt den bisherigen Hook unverändert", t => {
  const f = fixture(t);
  const local = path.join(f.repo, ".git/deck-hooks");
  f.git("config", "core.hooksPath", local);
  const config = path.join(gitConfigDir, "global-bisher");
  fs.writeFileSync(config, "[core]\n\thooksPath = /tmp/andere-hooks\n");
  const result = runSetup(f, { GIT_CONFIG_GLOBAL: config });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /core\.hooksPath/);
  assert.equal(f.git("config", "--local", "--get", "core.hooksPath").trim(), local);
  assert.equal(fs.existsSync(path.join(f.repo, ".git/hooks/pre-commit")), false);
  assert.equal(fs.existsSync(local), false);
});

test("Ohne Ruff-Konfiguration im Index lässt der Hook Python aus", t => {
  const f = fixture(t);
  f.git("rm", "-q", "scripts/ruff_quality.toml");
  f.git("commit", "--no-gpg-sign", "-qm", "Ohne Konfiguration");
  const run = installHook(f);
  f.write("sample.py", pythonCases.F841);
  f.git("add", "sample.py");
  const result = run();
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stderr, /ruff_quality\.toml.*Python wurde nicht geprüft/);
  assert.throws(() => f.check({ base: "HEAD" }), /ruff_quality\.toml/);

  f.write("scripts/ruff_quality.toml", read("scripts/ruff_quality.toml"));
  const untracked = run();
  assert.equal(untracked.status, 0, untracked.stderr);
  assert.match(untracked.stderr, /Python wurde nicht geprüft/);

  f.git("restore", "--staged", "sample.py");
  const withoutPython = run();
  assert.equal(withoutPython.status, 0, withoutPython.stderr);
  assert.doesNotMatch(withoutPython.stderr, /ruff_quality/);
});

test("Eine vorgemerkte Löschung der Ruff-Konfiguration blockiert Python", t => {
  const f = fixture(t);
  const run = installHook(f);
  f.git("rm", "-q", "scripts/ruff_quality.toml");
  f.write("sample.py", pythonCases.F841);
  f.git("add", "sample.py");
  const result = run();
  assert.equal(result.status, 2, result.stderr);
  assert.match(result.stderr, /ruff_quality\.toml/);
  assert.doesNotMatch(result.stderr, /Python wurde nicht geprüft/);
});

test("Ein fehlendes Git-Objekt gilt nicht als Zweig ohne Ruff-Konfiguration", t => {
  const f = fixture(t);
  const id = f.git("rev-parse", "HEAD:scripts/ruff_quality.toml").trim();
  f.git("rm", "-q", "scripts/ruff_quality.toml");
  fs.rmSync(path.join(f.repo, ".git/objects", id.slice(0, 2), id.slice(2)), { force: true });
  f.write("sample.py", pythonCases.F841);
  f.git("add", "sample.py");
  assert.throws(() => f.check({ staged: true }), /ruff_quality\.toml/);
});

test("Vor dem ersten Commit entfällt Python ohne Ruff-Konfiguration", t => {
  const f = fixture(t, {}, { initial: true });
  f.git("rm", "-q", "--cached", "scripts/ruff_quality.toml");
  f.write("sample.py", pythonCases.F841);
  f.git("add", "sample.py");
  assert.deepEqual(f.check({ staged: true }), []);
});

test("Ohne Ruff-Konfiguration läuft die TypeScript-Prüfung weiter", t => {
  const file = "frontend/src/sample.ts";
  const f = fixture(t, {
    "frontend/tsconfig.json": JSON.stringify({ compilerOptions: { target: "ES2022", noEmit: true }, include: ["**/*"] }),
    [file]: "export function run() {\n  return 2;\n}\n",
  });
  f.git("rm", "-q", "scripts/ruff_quality.toml");
  f.git("commit", "--no-gpg-sign", "-qm", "Ohne Konfiguration");
  f.write(file, "export function run() {\n  const added = 3;\n  return 2;\n}\n");
  f.write("sample.py", pythonCases.F841);
  f.git("add", file, "sample.py");
  const findings = f.check({ staged: true });
  assert.equal(findings.length, 1, findings.join("\n"));
  assert.match(findings[0], /sample\.ts:2:.*TS6133/);
});

test("Hook erlaubt eine README als einzigen Inhalt des ersten Commits", t => {
  const f = fixture(t, { "README.md": "Test\n" }, { initial: true });
  f.git("rm", "--cached", "scripts/ruff_quality.toml");
  const run = installHook(f);
  const result = run();
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stderr + result.stdout, /OK: Codequalität/);
});

test("Fehlt der installierte Prüfer, gibt es keinen Rückgriff auf den Index oder die Arbeitskopie", t => {
  const f = fixture(t, { [checker]: read(checker) });
  const run = installHook(f);
  fs.unlinkSync(path.join(f.repo, ".git/deck-hooks/check_code_quality.mjs"));
  const result = run();
  assert.equal(result.status, 2, result.stderr);
  assert.match(result.stderr, /Prüfer fehlt/);
});

test("Hook führt ausschließlich den installierten Prüfer aus", t => {
  const f = fixture(t, { [checker]: read(checker), ".githooks/pre-commit": read(".githooks/pre-commit") });
  const run = installHook(f);
  f.write(".githooks/pre-commit", "#!/usr/bin/env bash\nexit 44\n");
  f.write(checker, 'console.error("Indexversion"); process.exit(42);\n');
  f.git("add", checker);
  f.write(checker, 'console.error("Arbeitskopie"); process.exit(43);\n');
  f.write("sample.py", pythonCases.F841);
  f.git("add", "sample.py");
  const result = run();
  assert.doesNotMatch(result.stderr, /Indexversion|Arbeitskopie/);
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /sample\.py:2:.*F841/);
});

test("Git startet den dokumentierten Hook und meldet vorgemerkte Befunde", t => {
  const f = fixture(t);
  const run = installHook(f);
  f.write("sample.py", pythonCases.F841);
  f.git("add", "sample.py");
  f.write("sample.py", "value = 1\n");
  const result = run();
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /F841/);
  f.git("add", "sample.py");
  const clean = run();
  assert.equal(clean.status, 0, clean.stderr);
});

test("CLI liefert bei Aufruffehlern Exit-Code 2", () => {
  const result = spawnSync(process.execPath, [path.join(root, checker)], { encoding: "utf8" });
  assert.equal(result.status, 2);
  assert.match(result.stderr, /Aufruf:/);
});

test("CLI liefert für Altbestand 0 und für einen neuen Befund 1", t => {
  const f = fixture(t, {
    [checker]: read(checker),
    "sample.py": "def run():\n    old = 1\n    return 2\n",
  });
  const run = () => spawnSync(process.execPath, [path.join(f.repo, checker), "--staged"], {
    cwd: f.repo, encoding: "utf8", env,
  });
  f.write("sample.py", "# Test\ndef run():\n    old = 1\n    return 2\n");
  f.git("add", "sample.py");
  assert.equal(run().status, 0);
  f.write("sample.py", "# Test\ndef run():\n    old = 1\n    new = 3\n    return 2\n");
  f.git("add", "sample.py");
  const result = run();
  assert.equal(result.status, 1);
  assert.match(result.stderr, /F841/);
});

test("CLI nennt fehlendes Python verständlich", { skip: process.platform === "win32" }, t => {
  const f = fixture(t, { [checker]: read(checker) });
  const tools = fs.mkdtempSync(path.join(os.tmpdir(), "deck-quality-path-"));
  t.after(() => fs.rmSync(tools, { recursive: true, force: true }));
  for (const name of ["git", "ruff"]) {
    const found = env[pathKey].split(path.delimiter).map(dir => path.join(dir, name)).find(file => fs.existsSync(file));
    assert.ok(found, `${name} fehlt`);
    fs.symlinkSync(found, path.join(tools, name));
  }
  f.write("sample.py", "try:\n    work()\nexcept ValueError:\n    # Absicht\n    pass\n");
  f.git("add", "sample.py");
  const result = spawnSync(process.execPath, [path.join(f.repo, checker), "--staged"], {
    cwd: f.repo, encoding: "utf8", env: { ...env, [pathKey]: tools },
  });
  assert.equal(result.status, 2, result.stderr);
  assert.match(result.stderr, /Python.*docs\/CODEQUALITAET\.md/);
});
