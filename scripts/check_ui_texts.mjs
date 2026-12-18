import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";
import { execFileSync } from "node:child_process";

export const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(path.join(root, "frontend/package.json"));
const rules = JSON.parse(fs.readFileSync(path.join(root, "scripts/ui_text_rules.json"), "utf8"));
const german = new RegExp(rules.german, "i");
const fields = new RegExp(rules.fields);
const schemaFields = /^(?:title|description|x-item-title|x-empty-label|x-warning|x-pattern-message|x-placeholder|x-help|x-label|label|placeholder|help|confirm_text)$/;

export function filesUnder(dir) {
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name, "en")).flatMap(entry => {
    if (["node_modules", "dist", "__pycache__", ".git"].includes(entry.name)) return [];
    const file = path.join(dir, entry.name);
    return entry.isDirectory() ? filesUnder(file) : [file];
  });
}

export function productFile(file) {
  return !/(?:\.test\.|\.spec\.|\/(?:tests?|preview|__fixtures__)\/|\/testShell\.tsx$)/.test(file);
}

export function typescriptTexts(file, source) {
  source = source.replace(/\r\n/g, "\n");
  const ts = require("typescript");
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
  if (tree.parseDiagnostics.length) throw new Error(`${file}: ${tree.parseDiagnostics[0].messageText}`);
  const rows = new Map();
  const valueReferences = [];
  function add(node, kind, value, visible) {
    if (!value.trim() || (!visible && !german.test(value))) return;
    const start = node.getStart(tree);
    const at = tree.getLineAndCharacterOfPosition(start);
    rows.set(start, [at.line + 1, at.character + 1, kind, node.getText(tree)]);
  }
  function jsxComponent(attribute) {
    return attribute.parent.parent.tagName.getText(tree);
  }
  function jsxTextAttribute(attribute) {
    const name = attribute.name.getText(tree);
    return name === "data-label" || fields.test(name) || (name === "value" && jsxComponent(attribute) === "Row");
  }
  function textProperty(node) {
    return ts.isPropertyAssignment(node) && fields.test(node.name.getText(tree).replace(/^["']|["']$/g, ""));
  }
  function messageCall(node) {
    return (ts.isCallExpression(node) || ts.isNewExpression(node)) && /(?:Error|toast|notify|alert|confirm|setError|setMessage|setNotice|setStatus|setHint|setNote)$/i.test(node.expression.getText(tree));
  }
  function uiContext(node) {
    for (let parent = node.parent; parent && !ts.isSourceFile(parent); parent = parent.parent) {
      if (ts.isJsxAttribute(parent)) return jsxTextAttribute(parent);
      if (textProperty(parent) || messageCall(parent)) return true;
      if (ts.isVariableDeclaration(parent) && /(?:TEXTS?|LABELS?|MESSAGES?|ERRORS?|TITLE|DESCRIPTION|NOTICE|HINT)$/i.test(parent.name.getText(tree))) return true;
      if (ts.isJsxExpression(parent) && !ts.isJsxAttribute(parent.parent)) return true;
      if (ts.isStatement(parent)) break;
    }
    return false;
  }
  function visit(node, visible = false) {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node) || ts.isTypeNode(node)) return;
    if (ts.isJsxExpression(node) && node.expression && !ts.isJsxAttribute(node.parent)) {
      visitValue(node.expression, true);
    }
    if (ts.isJsxAttribute(node) && node.initializer) {
      const name = node.name.getText(tree);
      const component = jsxComponent(node);
      const subtitle = name === "sub" && ["Stat", "Tile", "StatCard"].includes(component);
      const expression = ts.isJsxExpression(node.initializer) ? node.initializer.expression : node.initializer;
      if (expression && (subtitle || jsxTextAttribute(node))) {
        visitValue(expression, true);
      } else if (expression && name === "value" && component === "Stat") {
        const value = ts.skipOuterExpressions(expression);
        if (ts.isIdentifier(value)) valueReferences.push([value, false]);
        else visitValue(value, false);
      }
    }
    if (textProperty(node)) visitValue(node.initializer, true);
    if (messageCall(node)) node.arguments?.forEach(argument => visitValue(argument, true));
    if (ts.isTemplateExpression(node)) {
      add(node, "template", node.head.text + node.templateSpans.map(span => span.literal.text).join(""), visible || uiContext(node));
      node.templateSpans.forEach(span => visit(span.expression));
      return;
    }
    if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node) || ts.isJsxText(node)) {
      if ((ts.isPropertyAssignment(node.parent) || ts.isPropertyDeclaration(node.parent)) && node.parent.name === node) return;
      if (ts.isCallExpression(node.parent) && node.parent.arguments[0] === node && /(?:^|\.)t$/.test(node.parent.expression.getText(tree)) && /^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$/.test(node.text)) return;
      add(node, ts.isJsxText(node) ? "jsx" : "literal", node.text, visible || ts.isJsxText(node) || uiContext(node));
      return;
    }
    ts.forEachChild(node, visit);
  }
  function visitValue(expression, followReferences) {
    const value = ts.skipOuterExpressions(expression);
    if (ts.isConditionalExpression(value)) {
      visitValue(value.whenTrue, followReferences);
      visitValue(value.whenFalse, followReferences);
    } else if (ts.isBinaryExpression(value) && [ts.SyntaxKind.QuestionQuestionToken, ts.SyntaxKind.BarBarToken].includes(value.operatorToken.kind)) {
      visitValue(value.left, followReferences);
      visitValue(value.right, followReferences);
    } else if (ts.isBinaryExpression(value) && value.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken) {
      visitValue(value.right, followReferences);
    } else if (followReferences && ts.isIdentifier(value)) {
      valueReferences.push([value, followReferences]);
    } else if (ts.isStringLiteralLike(value) || ts.isTemplateExpression(value)) {
      visit(value, true);
      if (followReferences && ts.isTemplateExpression(value)) {
        value.templateSpans.forEach(span => visitValue(span.expression, followReferences));
      }
    }
  }
  visit(tree);
  if (valueReferences.length) {
    const options = { noLib: true, noResolve: true };
    const host = ts.createCompilerHost(options);
    host.getSourceFile = name => name === file ? tree : undefined;
    const checker = ts.createProgram([file], options, host).getTypeChecker();
    const followedDeclarations = new Set();
    for (const [value, followReferences] of valueReferences) {
      const declaration = checker.getSymbolAtLocation(value)?.valueDeclaration;
      if (declaration && ts.isVariableDeclaration(declaration) && declaration.initializer && (declaration.parent.flags & ts.NodeFlags.Const)) {
        if (followReferences && followedDeclarations.has(declaration)) continue;
        if (followReferences) followedDeclarations.add(declaration);
        visitValue(declaration.initializer, followReferences);
      }
    }
  }
  return [...rows.entries()].sort(([a], [b]) => a - b).map(([, row]) => row);
}

export function schemaTexts(source) {
  const schema = JSON.parse(source);
  const rows = [];
  function walk(value, parts = [], labels = false) {
    if (!value || typeof value !== "object") return;
    for (const [key, item] of Object.entries(value)) {
      const at = [...parts, key];
      const visible = labels || schemaFields.test(key) || key === "x-enum-labels";
      if (typeof item === "string" && (visible || german.test(item))) {
        rows.push([at.map(part => part.replace(/~/g, "~0").replace(/\//g, "~1")).join("/"), "schema", item]);
      } else if (item && typeof item === "object") {
        walk(item, at, key === "x-enum-labels");
      }
    }
  }
  walk(schema);
  return rows;
}

export function frontendTexts(base = root) {
  const found = {};
  const modules = fs.readdirSync(path.join(base, "extensions"), { withFileTypes: true }).filter(entry => entry.isDirectory()).map(entry => path.join(base, "extensions", entry.name));
  const paths = [path.join(base, "frontend/src"), ...modules.map(dir => path.join(dir, "frontend/src"))];
  for (const file of paths.flatMap(filesUnder)) {
    const rel = path.relative(base, file).split(path.sep).join("/");
    if (!productFile(rel) || !/\.tsx?$/.test(file)) continue;
    const rows = typescriptTexts(rel, fs.readFileSync(file, "utf8"));
    if (rows.length) found[rel] = rows;
  }
  for (const file of modules.flatMap(dir => [path.join(dir, "settings.schema.json"), path.join(dir, "notification-types.json")]).filter(file => fs.existsSync(file))) {
    const rel = path.relative(base, file).split(path.sep).join("/");
    const source = fs.readFileSync(file, "utf8");
    const rows = file.endsWith("notification-types.json") ? Object.entries(JSON.parse(source)).map(([key, text]) => [key, "notification", text]) : schemaTexts(source);
    if (rows.length) found[rel] = rows;
  }
  return found;
}

export function inventoryErrors(found, inventory) {
  const errors = [];
  for (const file of new Set([...Object.keys(found), ...Object.keys(inventory)])) {
    const rows = found[file] ?? [];
    const kept = inventory[file] ?? [];
    const data = file.endsWith(".json");
    const size = data ? 3 : 4;
    function indexed(items) {
      const counts = new Map();
      return items.map(row => {
        const text = row[size - 1];
        const index = counts.get(text) ?? 0;
        counts.set(text, index + 1);
        return [JSON.stringify(data ? row.slice(0, size) : [text, index]), row];
      });
    }
    const actual = new Map(indexed(rows));
    const allowed = new Set();
    for (const [key, row] of indexed(kept)) {
      const classification = row[size];
      if (!["sichtbar", "Nutzerdatum", "technischer Wert"].includes(classification) || (classification !== "sichtbar" && !row[size + 1]?.trim())) errors.push(`${file}:${row[0]}: Einstufung oder Grund fehlt`);
      if (allowed.has(key) || (!data && actual.has(JSON.stringify([row[size - 1], 0])) && !actual.has(key))) errors.push(`${file}:${row[0]}: doppelte Altstelle`);
      allowed.add(key);
      if (!actual.has(key)) errors.push(`${file}:${row[0]}: veraltete Altstelle ${row[size - 1]}`);
    }
    for (const [key, row] of actual) if (!allowed.has(key)) errors.push(`${file}:${row[0]}: neue Textstelle ${row[size - 1]}`);
  }
  return errors;
}

function inventoryBaseline(revision) {
  const git = (...args) => execFileSync("git", args, { cwd: root, encoding: "utf8", maxBuffer: 32 * 1024 * 1024 });
  const commit = git("rev-parse", "--verify", "--end-of-options", `${revision}^{commit}`).trim();
  if (git("ls-tree", commit, "--", "docs/ui_texts.json")) {
    return { inventory: JSON.parse(git("show", `${commit}:docs/ui_texts.json`)) };
  }

  const unchangedFiles = new Set(git("ls-tree", "-r", "--name-only", "-z", commit).split("\0"));
  for (const file of git("diff", "--no-renames", "--name-only", "-z", commit, "--").split("\0")) {
    unchangedFiles.delete(file);
  }
  return { unchangedFiles };
}

function inventoryGrowthErrors(inventory, baseline) {
  const errors = [];
  for (const [file, rows] of Object.entries(inventory)) {
    if (baseline.unchangedFiles?.has(file)) continue;
    const data = /\.(json|toml)$/.test(file);
    const size = data ? 3 : 4;
    const identity = row => JSON.stringify(data ? row.slice(0, size) : row[size - 1]);
    const needsReason = row => row[size] === "sichtbar" && !row[size + 1]?.trim();
    const previous = new Map();
    for (const row of baseline.inventory?.[file] ?? []) {
      if (!needsReason(row)) continue;
      const key = identity(row);
      previous.set(key, (previous.get(key) ?? 0) + 1);
    }
    for (const row of rows) {
      if (!needsReason(row)) continue;
      const key = identity(row);
      const remaining = previous.get(key) ?? 0;
      if (remaining > 0) previous.set(key, remaining - 1);
      else errors.push(`${file}:${row[0]}: neue sichtbare Textstelle ohne Grund: ${row[size - 1]}`);
    }
  }
  return errors;
}

export function checkFrontend(base = root, baseline) {
  const inventory = JSON.parse(fs.readFileSync(path.join(base, "docs/ui_texts.json"), "utf8"));
  const selected = Object.fromEntries(Object.entries(inventory).filter(([file]) => !file.endsWith(".py") && !file.endsWith(".toml")));
  const errors = inventoryErrors(frontendTexts(base), selected);
  if (baseline) errors.push(...inventoryGrowthErrors(inventory, baseline));
  return errors;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [flag, revision, ...extra] = process.argv.slice(2);
  const errors = flag === undefined || (flag === "--base" && revision && !extra.length)
    ? checkFrontend(root, revision ? inventoryBaseline(revision) : undefined)
    : ["Aufruf: node scripts/check_ui_texts.mjs [--base <Revision>]"];
  if (errors.length) console.error(errors.join("\n"));
  else console.log("OK: Textbestand Frontend und Schema");
  process.exitCode = errors.length ? 1 : 0;
}
