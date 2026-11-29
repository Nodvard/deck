import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";
const file = "docs/abnahme/ABNAHME-DOCK-DOCKER.md";
const text = fs.readFileSync(file, "utf8");
const rows = value => value.split("\n").filter(line => /^\| [DKS]\d{2} \|/.test(line))
  .map(line => line.split("|").slice(1, -1).map(cell => cell.trim()));
const pairs = value => new Set([...value.matchAll(/`(GET|POST|PUT|PATCH|DELETE|WEBSOCKET) (\/[^\`]+)`/g)]
  .map(match => match[1] + " " + match[2]));
const equal = (a, b) => assert.deepEqual([...a].sort(), [...b].sort());
const actualRoutes = new Set(), actualActions = new Set(), core = new Set();
const source = "extensions/docker/src/nodvard_deck_ext_docker";
for (const name of fs.readdirSync(source).filter(name => name.endsWith(".py"))) {
  const code = fs.readFileSync(path.join(source, name), "utf8");
  for (const m of code.matchAll(/@\w+\.(get|post|put|patch|delete|websocket)\(\s*"([^"]+)"/g))
    actualRoutes.add(m[1].toUpperCase() + " " + m[2]);
  const constants = new Map([...code.matchAll(/^(\w+)\s*=\s*"([^"\n]+)"/gm)].map(m => [m[1], m[2]]));
  for (const m of code.matchAll(/ActionSpec\(\s*action_type=("[^"]+"|\w+)/g))
    actualActions.add(m[1].startsWith('"') ? JSON.parse(m[1]) : constants.get(m[1]));
}
for (const m of fs.readFileSync("backend/src/nodvard_deck/api/edition.py", "utf8")
  .matchAll(/^    "([^"]+)": \{([^}]+)\}/gm))
  for (const verb of m[2].matchAll(/"([A-Z]+)"/g)) core.add(verb[1] + " " + m[1]);
const identifiers = value => rows(value).filter(row => row[0].startsWith("D")).map(row => row[1]).join("\n");
const dockerPairs = value => new Set([...pairs(identifiers(value))].filter(pair => !pair.includes(" /api/")));
test("Vollständige Abnahmezeilen", () => {
  const entries = rows(text);
  assert.ok(entries.length > 0);
  assert.equal(new Set(entries.map(row => row[0])).size, entries.length);
  for (const row of entries) {
    assert.equal(row.length, 9);
    assert.ok(row.every(Boolean));
    assert.ok(row[7].includes("E/" + row[0]));
  }
});
test("Docker-Routen aus dem Quelltext", () => equal(dockerPairs(text), actualRoutes));
test("ActionSpec-Kennungen", () => equal(new Set([...identifiers(text)
  .matchAll(/`((?:container|docker)\.[a-z_]+)`/g)].map(m => m[1])), actualActions));
test("Erlaubte Kernpaare", () => equal(new Set([...pairs(rows(text).map(row => row[1]).join("\n"))]
  .filter(pair => pair.includes(" /api/"))), core));
test("Lokale Links und Textform", () => {
  for (const m of text.matchAll(/\]\(([^)]+)\)/g))
    if (!m[1].startsWith("https://")) assert.ok(fs.existsSync(path.resolve(path.dirname(file), m[1].split("#")[0])), m[1]);
  assert.doesNotMatch(text, /[\u2013\u2014]|^(<{7}|={7}|>{7})/m);
});
test("Gegenprobe ohne D65 wird abgelehnt", () =>
  assert.throws(() => equal(dockerPairs(text.replace(/^\| D65 .*\r?\n/m, "")), actualRoutes)));
test("Erfundene Route wird abgelehnt", () =>
  assert.throws(() => equal(new Set([...dockerPairs(text), "POST /erfunden"]), actualRoutes)));
test("Ohne neue Abnahmedatei wird abgelehnt", () =>
  assert.throws(() => equal(dockerPairs(""), actualRoutes)));

