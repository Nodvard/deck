import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { execFileSync, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const fromStdin = process.argv[1] === "-" && process.argv[2] === "--staged";
const root = fromStdin ? process.cwd() : path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(path.join(root, "frontend/package.json"));
const unused = new Set([6133, 6138, 6192, 6196, 6198, 6199]);

export function changedLines(diff) {
  return [...diff.matchAll(/^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@/gm)]
    .map(match => [Number(match[1]), Number(match[2] ?? 1)])
    .filter(([, count]) => count > 0);
}

export function touches(lines, start, end = start) {
  return lines.some(([row, count]) => start < row + count && end >= row);
}

function frontendConfig(file) {
  if (!/\.(?:tsx?|[mc]ts)$/.test(file)) return;
  if (/^extensions\/[^/]+\/frontend\//.test(file)) return "extensions/tsconfig.json";
  if (file.startsWith("frontend/")) {
    return file.startsWith("frontend/src/") ? "frontend/tsconfig.json" : "frontend/tsconfig.node.json";
  }
}

function typescriptFindings(base, changes) {
  const selected = [...changes.keys()].filter(frontendConfig);
  if (!selected.length) return [];
  const ts = require("typescript");
  const findings = [];
  for (const config of new Set(selected.map(frontendConfig))) {
    const configPath = path.join(base, config);
    const loaded = ts.readConfigFile(configPath, ts.sys.readFile);
    if (loaded.error) throw new Error(ts.flattenDiagnosticMessageText(loaded.error.messageText, "\n"));
    const parsed = ts.parseJsonConfigFileContent(loaded.config, ts.sys, path.dirname(configPath));
    if (parsed.errors.length) throw new Error(ts.formatDiagnosticsWithColorAndContext(parsed.errors, {
      getCurrentDirectory: () => base, getCanonicalFileName: name => name, getNewLine: () => "\n",
    }));
    const files = selected.filter(file => frontendConfig(file) === config);
    const program = ts.createProgram([...new Set([...parsed.fileNames, ...files.map(file => path.join(base, file))])], {
      ...parsed.options, noEmit: true, noUnusedLocals: true, noUnusedParameters: true,
    });
    for (const file of files) {
      const source = program.getSourceFile(path.join(base, file));
      if (!source) throw new Error(`${file}: TypeScript-Datei fehlt im Programm`);
      for (const diagnostic of program.getSemanticDiagnostics(source)) {
        if (!unused.has(diagnostic.code)) continue;
        const start = source.getLineAndCharacterOfPosition(diagnostic.start);
        const end = source.getLineAndCharacterOfPosition(diagnostic.start + Math.max(0, diagnostic.length - 1));
        if (touches(changes.get(file), start.line + 1, end.line + 1)) {
          findings.push(`${file}:${start.line + 1}:${start.character + 1}: TS${diagnostic.code} ${ts.flattenDiagnosticMessageText(diagnostic.messageText, " ")}`);
        }
      }
    }
  }
  return findings;
}

function pythonCommentLines(source) {
  const local = path.join(root, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
  const python = fs.existsSync(local) ? local : process.platform === "win32" ? "python" : "python3";
  const script = `
import json, sys, tokenize
tokens = tokenize.generate_tokens(sys.stdin.readline)
print(json.dumps([t.start[0] for t in tokens if t.type == tokenize.COMMENT and t.string[1:].strip()]))
`;
  try {
    return JSON.parse(execFileSync(python, ["-I", "-X", "utf8", "-c", script], {
      input: source, encoding: "utf8",
    }));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    throw new Error("Python fehlt: Richte .venv nach docs/CODEQUALITAET.md ein.");
  }
}

function pythonFindings(base, changes, ruff) {
  const findings = [];
  for (const [file, lines] of changes) {
    if (!/\.pyi?$/.test(file)) continue;
    const source = fs.readFileSync(path.join(base, file), "utf8");
    const result = spawnSync(ruff, ["check", "--config", path.join(base, "scripts/ruff_quality.toml"),
      "--no-cache", "--output-format", "json", "--stdin-filename", file, "-"], {
      cwd: base, input: source, encoding: "utf8", maxBuffer: 32 * 1024 * 1024,
    });
    if (result.error) throw result.error;
    if (![0, 1].includes(result.status)) throw new Error(result.stderr || "Ruff ist fehlgeschlagen");
    let commentLines;
    for (const finding of JSON.parse(result.stdout)) {
      const start = finding.location.row;
      const end = finding.end_location.row - (finding.end_location.column === 1 ? 1 : 0);
      if (!touches(lines, start, end)) continue;
      if (finding.code === "S110") {
        commentLines ??= pythonCommentLines(source);
        if (commentLines.some(row => row >= start && row <= end)) continue;
      }
      findings.push(`${file}:${start}:${finding.location.column}: ${finding.code} ${finding.message}`);
    }
  }
  return findings;
}

export function checkCodeQuality(repo = root, { base, staged = false, ruff } = {}) {
  const git = (...args) => execFileSync("git", args, {
    cwd: repo, encoding: "utf8", maxBuffer: 64 * 1024 * 1024, stdio: ["ignore", "pipe", "pipe"],
  });
  const diffArgs = staged ? ["--cached"] : [];
  if (!staged || base !== undefined) {
    diffArgs.push(git("rev-parse", "--verify", "--end-of-options", `${base ?? "HEAD"}^{commit}`).trim());
  }
  const files = git("diff", ...diffArgs, "--no-renames", "--name-only", "--diff-filter=ACMT", "-z", "--")
    .split("\0").filter(file => /\.pyi?$/.test(file) || frontendConfig(file));
  const changes = new Map(files.map(file => [file, changedLines(git("--literal-pathspecs", "diff", ...diffArgs,
    "--text", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color", "--inter-hunk-context=0", "--unified=0", "--", file))]));
  for (const [file, lines] of changes) if (!lines.length) changes.delete(file);
  if (!changes.size) return [];
  const localRuff = path.join(root, ".venv", process.platform === "win32" ? "Scripts/ruff.exe" : "bin/ruff");
  ruff ??= fs.existsSync(localRuff) ? localRuff : "ruff";
  let snapshot;
  try {
    if (staged) {
      snapshot = fs.mkdtempSync(path.join(os.tmpdir(), "deck-quality-"));
      git("checkout-index", "--all", `--prefix=${snapshot.replaceAll("\\", "/")}/`);
      if ([...changes.keys()].some(frontendConfig)) {
        const frontend = path.join(snapshot, "frontend");
        const entry = fs.lstatSync(frontend, { throwIfNoEntry: false });
        if (entry && !entry.isDirectory()) throw new Error("frontend ist kein Verzeichnis im Index");
        if (!entry) fs.mkdirSync(frontend);
        fs.symlinkSync(path.join(root, "frontend/node_modules"), path.join(frontend, "node_modules"),
          process.platform === "win32" ? "junction" : "dir");
      }
    }
    // Nur ältere Zweige dürfen ohne Konfiguration auskommen, eine vorgemerkte Löschung nicht.
    const unconfigured = staged && [...changes.keys()].some(file => /\.pyi?$/.test(file))
      && !fs.existsSync(path.join(snapshot, "scripts/ruff_quality.toml"))
      && !git("diff", "--cached", "--no-renames", "--name-only", "--diff-filter=D", "--", "scripts/ruff_quality.toml");
    if (unconfigured) console.error("Hinweis: scripts/ruff_quality.toml fehlt in diesem Zweig, Python wurde nicht geprüft.");
    return [
      ...(unconfigured ? [] : pythonFindings(snapshot ?? repo, changes, ruff)),
      ...typescriptFindings(snapshot ?? repo, changes),
    ];
  } finally {
    // Nur den eigenen Baum entfernen. Dabei werden Links selbst entfernt, ohne ihnen zu folgen.
    if (snapshot) fs.rmSync(snapshot, { recursive: true, force: true });
  }
}

if (fromStdin || (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url))) {
  try {
    const args = process.argv.slice(2);
    if (!(args.length === 1 && args[0] === "--staged") && !(args.length === 2 && args[0] === "--base" && args[1])) {
      throw new Error("Aufruf: node scripts/check_code_quality.mjs --staged | --base <Revision>");
    }
    const findings = checkCodeQuality(root, { staged: args[0] === "--staged", base: args[1] });
    if (findings.length) console.error(findings.join("\n"));
    else console.log("OK: Codequalität der geänderten Zeilen");
    process.exitCode = findings.length ? 1 : 0;
  } catch (error) {
    console.error(error.message);
    process.exitCode = 2;
  }
}
