import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

export function readCatalog(source) {
  const value = JSON.parse(source);
  const tokens = source.match(/"(?:\\.|[^"\\])*"|[{}[\]:,]/g) ?? [];
  const stack = [];
  for (let i = 0; i < tokens.length; i++) {
    const token = tokens[i];
    if (token === "{" || token === "[") stack.push(token === "{" ? new Set() : null);
    else if (token === "}" || token === "]") stack.pop();
    else if (token.startsWith('"') && tokens[i + 1] === ":") {
      const key = JSON.parse(token);
      const keys = stack.at(-1);
      if (keys.has(key)) throw new Error(`Doppelter JSON-Schlüssel: ${key}`);
      keys.add(key);
    }
  }
  return value;
}

function flatten(value, prefix = "", result = {}) {
  if (!value || typeof value !== "object" || Array.isArray(value) || !Object.keys(value).length) throw new Error(`Ungültiger Katalogbereich: ${prefix}`);
  if (("one" in value || "other" in value) && !("one" in value && "other" in value)) throw new Error(`Mehrzahlform fehlt: ${prefix}`);
  for (const [key, item] of Object.entries(value)) {
    const at = prefix ? `${prefix}.${key}` : key;
    if (typeof item === "string") {
      if (!item.trim()) throw new Error(`Leerer Text: ${at}`);
      if (at in result) throw new Error(`Mehrdeutiger Schlüssel: ${at}`);
      result[at] = item;
    } else {
      if (key === "one" || key === "other") throw new Error(`Mehrzahlform muss eine Zeichenkette sein: ${at}`);
      flatten(item, at, result);
    }
  }
  return result;
}

function parameters(text) {
  const params = [...text.matchAll(/\{([a-zA-Z][a-zA-Z0-9_]*)\}/g)].map(match => match[1]);
  if (/[{}]/.test(text.replace(/\{([a-zA-Z][a-zA-Z0-9_]*)\}/g, ""))) throw new Error(`Ungültiger Platzhalter: ${text}`);
  return [...new Set(params)].sort().join(",");
}

export function catalogErrors(deSource, enSource, identical = []) {
  const errors = [];
  try {
    const de = flatten(readCatalog(deSource));
    const en = flatten(readCatalog(enSource));
    const allowed = new Map();
    for (const [key, text, reason] of identical) {
      if (!reason?.trim() || allowed.has(key)) errors.push(`Ungültige Ausnahme: ${key}`);
      allowed.set(key, text);
      if (de[key] !== text || en[key] !== text) errors.push(`Veraltete Ausnahme: ${key}`);
    }
    for (const key of new Set([...Object.keys(de), ...Object.keys(en)])) {
      if (!(key in de) || !(key in en)) {
        errors.push(`Schlüssel fehlt in ${key in de ? "en" : "de"}: ${key}`);
        continue;
      }
      if (parameters(de[key]) !== parameters(en[key])) errors.push(`Platzhalter weichen ab: ${key}`);
      if (de[key] === en[key] && allowed.get(key) !== de[key]) errors.push(`Identischer Text ohne Ausnahme: ${key}`);
    }
  } catch (error) {
    errors.push(error.message);
  }
  return errors;
}

const schemaTextFields = /^(?:title|description|label|placeholder|help|x-item-title|x-empty-label|x-warning|x-pattern-message|x-placeholder|x-help|x-label)$/;

function own(object, key) {
  return object && typeof object === "object" && Object.hasOwn(object, key) ? object[key] : undefined;
}

function schemaTextAt(schema, parts) {
  const [section, index, field] = parts;
  if (parts.length === 3 && (section === "x-secrets" || section === "x-connection-test-targets")) {
    const entries = own(schema, section);
    if (!Array.isArray(entries) || !/^(?:0|[1-9]\d*)$/.test(index)) return undefined;
    const textField = section === "x-secrets" ? field !== "label" && schemaTextFields.test(field) : field === "label";
    return textField ? own(own(entries, index), field) : undefined;
  }

  for (let i = 0; i < parts.length && schema; i++) {
    const part = parts[i];
    const remaining = parts.length - i;
    if (remaining === 1 && schemaTextFields.test(part)) return own(schema, part);
    if (remaining === 2 && part === "x-enum-labels") {
      const key = parts[i + 1];
      const options = own(schema, "enum");
      if (!Array.isArray(options) || !options.some(option => String(option) === key)) return undefined;
      return own(own(schema, part), key);
    }
    if (remaining === 2 && part === "x-generate" && parts[i + 1] === "label") {
      return own(own(schema, part), "label");
    }
    if (part === "properties" && remaining >= 3) {
      schema = own(own(schema, part), parts[++i]);
      if (own(schema, "x-hidden") === true) return undefined;
    } else if (part === "items" && remaining >= 2) {
      schema = own(schema, part);
    } else {
      return undefined;
    }
  }
}

export function schemaPathErrors(catalog, schema) {
  const errors = Object.keys(catalog ?? {})
    .filter(key => key.startsWith("settings."))
    .map(key => `Schema-Pfad muss unter settings stehen: ${key}`);
  const settings = own(catalog, "settings");
  if (settings === undefined) return errors;
  if (!settings || typeof settings !== "object" || Array.isArray(settings)) {
    errors.push("Ungültiger Katalogbereich: settings");
    return errors;
  }
  for (const [pointer, text] of Object.entries(settings)) {
    if (!pointer.startsWith("/") || /~(?![01])/.test(pointer)) {
      errors.push(`Ungültiger Schema-Pfad: ${pointer}`);
      continue;
    }
    const parts = pointer.slice(1).split("/").map(part => part.replace(/~1/g, "/").replace(/~0/g, "~"));
    if (typeof schemaTextAt(schema, parts) !== "string") errors.push(`Nicht verwendbarer Schema-Pfad: ${pointer}`);
    else if (typeof text !== "string") errors.push(`Schema-Übersetzung muss eine Zeichenkette sein: ${pointer}`);
  }
  return errors;
}

export function checkCatalogs(base = root) {
  const errors = [];
  const exceptions = readCatalog(fs.readFileSync(path.join(base, "scripts/ui_identical_texts.json"), "utf8"));
  const used = new Set();
  const dirs = ["backend/src/nodvard_deck/locales", "extensions/_shared/frontend/locales"];
  for (const id of fs.readdirSync(path.join(base, "extensions"))) dirs.push(`extensions/${id}/locales`);
  for (const dir of dirs) {
    const de = path.join(base, dir, "de.json");
    const en = path.join(base, dir, "en.json");
    if (!fs.existsSync(de) && !fs.existsSync(en)) continue;
    used.add(dir);
    if (!fs.existsSync(de) || !fs.existsSync(en)) {
      errors.push(`${dir}: Katalog ${fs.existsSync(de) ? "en" : "de"} fehlt`);
      continue;
    }
    const deSource = fs.readFileSync(de, "utf8");
    const enSource = fs.readFileSync(en, "utf8");
    errors.push(...catalogErrors(deSource, enSource, exceptions[dir] ?? []).map(error => `${dir}: ${error}`));
    const schema = path.join(base, dir, "../settings.schema.json");
    try {
      for (const source of [deSource, enSource]) {
        const catalog = readCatalog(source);
        const schemaData = own(catalog, "settings") && fs.existsSync(schema) ? JSON.parse(fs.readFileSync(schema, "utf8")) : {};
        errors.push(...schemaPathErrors(catalog, schemaData).map(error => `${dir}: ${error}`));
      }
    } catch (error) {
      errors.push(`${dir}: ${error.message}`);
    }
  }
  for (const dir of Object.keys(exceptions)) if (!used.has(dir)) errors.push(`${dir}: veraltete Katalogausnahme`);
  return errors;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const errors = checkCatalogs();
  if (errors.length) console.error(errors.join("\n"));
  else console.log("OK: Katalogverträge");
  process.exitCode = errors.length ? 1 : 0;
}
