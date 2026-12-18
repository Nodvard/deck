// @vitest-environment node
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { checkFrontend, frontendTexts, inventoryErrors, root, typescriptTexts, schemaTexts } from "../../../scripts/check_ui_texts.mjs";
import { catalogErrors, checkCatalogs, readCatalog, schemaPathErrors } from "../../../scripts/check_text_catalogs.mjs";

const temporary = [];
afterEach(() => temporary.splice(0).forEach(dir => fs.rmSync(dir, { recursive: true, force: true })));

function workspace() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "deck-ui-texts-"));
  temporary.push(dir);
  fs.mkdirSync(path.join(dir, "extensions"));
  fs.mkdirSync(path.join(dir, "scripts"));
  fs.mkdirSync(path.join(dir, "docs"));
  fs.writeFileSync(path.join(dir, "scripts/ui_identical_texts.json"), "{}");
  return dir;
}

function write(base, file, text) {
  const target = path.join(base, file);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, text);
}

function expectVisibleAt(file, context, text, prefix = "") {
  const inventory = JSON.parse(fs.readFileSync(path.join(root, "docs/ui_texts.json"), "utf8"));
  const source = prefix + fs.readFileSync(path.join(root, file), "utf8");
  const lines = source.split(/\r?\n/);
  const matches = typescriptTexts(file, source).filter(row => row[3] === text);
  const indexes = matches.flatMap(([line], index) => lines[line - 1].includes(context) ? [index] : []);
  expect(indexes).toHaveLength(1);
  const stored = inventory[file].filter(row => row[3] === text);
  expect(stored[indexes[0]]?.[4]).toBe("sichtbar");
}

const file = "frontend/src/Example.tsx";
const texts = source => typescriptTexts(file, source);
const allowed = rows => rows.map(row => [...row, "sichtbar"]);

describe("Textbestand", () => {
  it("erlaubt den heutigen Bestand und keine veralteten Ausnahmen", () => {
    expect(checkFrontend()).toEqual([]);
  }, 30_000);

  it("weist neu eingetragene Altstellen in Frontend und Backend ohne Grund ab", () => {
    const base = workspace();
    const python = "backend/src/example.py";
    const old = texts("<p>Bereit</p>");
    const changed = "<><p>Bereit</p><button>Continue</button></>";
    const rows = allowed(texts(changed));
    const backend = [[1, 1, "python", '"Weiter"', "sichtbar"]];
    const baseline = { inventory: { [file]: allowed(old) } };
    write(base, file, changed);
    write(base, "docs/ui_texts.json", JSON.stringify({ [file]: rows, [python]: backend }));
    expect(checkFrontend(base, baseline)).toEqual([
      `${file}:1: neue sichtbare Textstelle ohne Grund: Continue`,
      `${python}:1: neue sichtbare Textstelle ohne Grund: "Weiter"`,
    ]);
    rows[1].push("Bestehende Produktbezeichnung");
    backend[0].push("Vorgegebener Wortlaut");
    write(base, "docs/ui_texts.json", JSON.stringify({ [file]: rows, [python]: backend }));
    expect(checkFrontend(base, baseline)).toEqual([]);
  });

  it("zählt zusätzliche Vorkommen und ignoriert verschobene Zeilen", () => {
    const base = workspace();
    const source = "<><p>Bereit</p><button>Bereit</button></>";
    const baseline = { inventory: { [file]: allowed(texts("<p>Bereit</p>")) } };
    write(base, file, "\n" + source);
    write(base, "docs/ui_texts.json", JSON.stringify({ [file]: allowed(texts("\n" + source)) }));
    expect(checkFrontend(base, baseline)).toEqual([
      `${file}:2: neue sichtbare Textstelle ohne Grund: Bereit`,
    ]);
  });

  it("rechnet technische Altstellen nicht auf neue sichtbare Texte an", () => {
    const base = workspace();
    const python = "backend/src/example.py";
    const technical = [1, 14, "python", '"name"', "technischer Wert", "Schlüssel im Antwortvertrag"];
    const visible = [2, 9, "python", '"name"', "sichtbar"];
    const baseline = { inventory: { [python]: [technical] } };
    write(base, "docs/ui_texts.json", JSON.stringify({ [python]: [technical, visible] }));
    expect(checkFrontend(base, baseline)).toEqual([
      `${python}:2: neue sichtbare Textstelle ohne Grund: "name"`,
    ]);
  });

  it("erlaubt bei der Ersteinführung Altstellen aus unveränderten Dateien", () => {
    const base = workspace();
    const file = "extensions/example/settings.schema.json";
    write(base, file, '{"title":"Einstellungen"}');
    write(base, "docs/ui_texts.json", JSON.stringify({ [file]: [["title", "schema", "Einstellungen", "sichtbar"]] }));
    expect(checkFrontend(base, { unchangedFiles: new Set([file]) })).toEqual([]);
    expect(checkFrontend(base, { unchangedFiles: new Set() })).toEqual([
      `${file}:title: neue sichtbare Textstelle ohne Grund: Einstellungen`,
    ]);
  });

  it.each([
    ["frontend/src/routes/settings/ExtensionsSettings.tsx", '„${label}“ ${enable ? "eingeschaltet" : "ausgeschaltet"}.'],
    ["extensions/docker/src/nodvard_deck_ext_docker/adopt.py", "Docker Compose kann die Datei nicht lesen:"],
    ["backend/src/nodvard_deck/rescue.py", "Prüfe Platz und Schreibrechte des Datenordners und"],
    ["backend/src/nodvard_deck/rescue.py", "Schaffe Platz auf dem Laufwerk des Datenordners"],
    ["backend/src/nodvard_deck/rescue.py", "Prüfe Platz und Schreibrechte des Datenordners (Unterordner"],
    ["backend/src/nodvard_deck/rescue.py", "Spiele eine eigene Sicherung ein (im Container"],
    ["backend/src/nodvard_deck/services/backups.py", "{count} {noun}{where} nicht gesichert:"],
    ["backend/src/nodvard_deck/services/extension_setup.py", '" und "'],
    ["extensions/backups/src/nodvard_deck_ext_backups/restore.py", "auf dem Pool „{COPY_POOL}“"],
    ["extensions/docker/src/nodvard_deck_ext_docker/editor.py", "ist ein vorhandenes Volume des Servers"],
    ["extensions/docker/src/nodvard_deck_ext_docker/portainer_move.py", "Die Datei lässt sich nicht lesen:"],
    ["extensions/docker/src/nodvard_deck_ext_docker/portainer_move.py", "Die Datei beschreibt keine Dienste."],
    ["extensions/docker/src/nodvard_deck_ext_docker/stack_actions.py", "Compose hat ohne Angabe eines Grundes abgebrochen."],
    ["extensions/npm/src/nodvard_deck_ext_npm/address_check.py", "{_container_name(c)} auf {h.name}"],
    ["extensions/shield/src/nodvard_deck_ext_shield/defender.py", '"Statusabfrage fehlgeschlagen."'],
    ["extensions/shield/src/nodvard_deck_ext_shield/defender.py", "1 offene Bedrohung"],
    ["extensions/shield/src/nodvard_deck_ext_shield/defender.py", "Server: noch keiner eingerichtet"],
    ["extensions/shield/src/nodvard_deck_ext_shield/defender.py", "Server: {len(hosts_all) - len(down)}"],
    ["extensions/shield/src/nodvard_deck_ext_shield/defender.py", "{c['target']} auf {c['host']}"],
    ["extensions/synology/src/nodvard_deck_ext_synology/widgets.py", "Zuletzt {last}"],
    ["extensions/docker/frontend/src/ContainersPage.tsx", 'p.published.join(", ") : "intern"'],
    ["extensions/docker/frontend/src/ContainersPage.tsx", '"intern"'],
    ["extensions/docker/frontend/src/GitSource.tsx", "Object.keys(backup.plan.volumes).join"],
    ["frontend/src/routes/settings/TelemetrySettings.tsx", "Es ist noch keine gültige Empfängeradresse konfiguriert."],
    ["frontend/src/routes/settings/ExtensionConfigPage.tsx", '"Einstellungen gespeichert."'],
    ["frontend/src/routes/settings/ExtensionConfigPage.tsx", "Weil sich eine Adresse oder ein Name geändert hat oder ein Eintrag wegfiel"],
    ["frontend/src/routes/settings/ExtensionConfigPage.tsx", "Weil ein Name mehrfach vorkommt, wurden diese Zugangsdaten gelöscht"],
    ...[
      "Wiederherstellungsschlüssel für Sicherungen",
      "Damit lassen sich alle Sicherungen mit dieser Kennung öffnen",
      "Gut aufbewahren (Passwortmanager, ausgedruckt im Schrank)",
      "Notfall ohne ${productName}",
    ].map(text => ["frontend/src/lib/backups.ts", text]),
    ["extensions/docker/frontend/src/Backups.tsx", "${s} (gestoppt)"],
    ...["geändert: ${changes.changed", "neu in der Datei: ${changes.added", "nicht mehr in der Datei: ${changes.removed"].map(text => [
      "extensions/docker/frontend/src/Stacks.tsx", text,
    ]),
    ["extensions/inventory/frontend/src/InventoryPage.tsx", "Seriennummer ${sg.serial_number}"],
    ["extensions/jellyfin/frontend/src/JellyfinPage.tsx", '"Unbekannt"'],
    ["extensions/plex/frontend/src/PlexPage.tsx", '"Unbekannt"'],
    ["extensions/plex/frontend/src/PlexPage.tsx", '"wird aktualisiert"'],
    ...['" und "', '"an"', '"aus"', '"keine"'].map(text => [
      "extensions/proxmox/frontend/src/ProxmoxNodePage.tsx", text,
    ]),
    ...[
      "${outcome.succeeded} Ziel(e) ausgeführt",
      "${outcome.running} laufen noch",
      "${outcome.waiting} warten auf Freigabe unter „Aktionen“",
      "${outcome.failed.length} fehlgeschlagen:",
      "${skipped.length} übersprungen:",
      '"kein Konto"',
    ].map(text => ["extensions/scripts/frontend/src/ScriptsPage.tsx", text]),
    ...[
      "${r.phased} durch Phasing verzögert",
      "${r.kept_back} zurückgehalten",
      "${r.unknown} nicht prüfbar",
      "${sm.hosts - sm.checked - unsupported} noch nicht geprüft",
      "${unsupported} nicht unterstützt",
    ].map(text => ["extensions/shield/frontend/src/UpdatesTab.tsx", text]),
    ["frontend/src/lib/firstSteps.ts", '" und "'],
    ["frontend/src/routes/ActionsPage.tsx", "${gaveUp} laufen noch, ${GAVE_UP_WAITING_TEXT}"],
    ["frontend/src/routes/Cockpit.tsx", "${uncheckedCount} noch nicht geprüft"],
    ["frontend/src/routes/Cockpit.tsx", "${unknownHosts.length - uncheckedCount} unbekannt"],
    ...["Vom Farbschema", "Rubin", "Smaragd", "Bernstein", "Violett", "Graphit"].map(text => [
      "frontend/src/routes/settings/AppearanceSettings.tsx", `"${text}"`,
    ]),
  ])("führt festen Produkttext als sichtbar: %s – %s", (file, text) => {
    const inventory = JSON.parse(fs.readFileSync(path.join(root, "docs/ui_texts.json"), "utf8"));
    const rows = inventory[file].filter(row => row[3].includes(text));
    expect(rows.length).toBeGreaterThan(0);
    const source = fs.readFileSync(path.join(root, file), "utf8").replace(/\r\n/g, "\n");
    for (const row of rows) {
      expect(source).toContain(row[3]);
      expect(row[4]).toBe("sichtbar");
    }
  });

  it.each([
    ["gameserver", "GameServerPage", "{copied ?", '"Kopiert!"'],
    ["gameserver", "GameServerPage", "{copied ?", '"Kopieren"'],
    ["gameserver", "GameServerPage", '<span className="text-base text-white/50">', "–"],
    ["gameserver", "GameServerPage", "{d.process ?", '`${(d.process.ram_mb / 1024).toFixed(1).replace(/\\.0$/, "")} GB`'],
    ["gameserver", "GameServerPage", "{d.process ?", '"–"'],
    ["gameserver", "GameServerPage", '<Row label="Crossplay"', '"an"'],
    ["gameserver", "GameServerPage", '<Row label="Crossplay"', '"aus"'],
    ["gameserver", "GameServerPage", '<Row label="Öffentlich"', '"ja"'],
    ["gameserver", "GameServerPage", '<Row label="Öffentlich"', '"nein"'],
    ["gameserver", "GameServerPage", '<Row label="Passwort"', '"gesetzt"'],
    ["gameserver", "GameServerPage", '<Row label="Passwort"', '"keins"'],
    ["qbittorrent", "QbittorrentPage", '<Stat label="Verbindung"', '"unbekannt"'],
    ["qbittorrent", "QbittorrentPage", '<Stat label="Freier Platz"', '"unbekannt"'],
    ["shield", "UpdatesTab", '<Stat label="Offene Updates"', '"unbekannt"'],
    ["shield", "UpdatesTab", '<Stat label="Sicherheitsupdates"', '"unbekannt"'],
    ["shield", "UpdatesTab", '<Stat label="Neustart nötig"', '"unbekannt"'],
    ["system", "SystemPage", '<Stat label="Swap"', '"keiner"'],
    ["vaultwarden", "VaultwardenPage", '<Stat label="Zustand"', '"läuft"'],
    ["vaultwarden", "VaultwardenPage", '<Stat label="Version"', '"unbekannt"'],
    ["vaultwarden", "VaultwardenPage", '<Stat label="Verbindung"', '"ohne HTTPS"'],
    ...['"prüfen"', '"zu"', '"unbekannt"'].map(text => [
      "vaultwarden", "VaultwardenPage", "const signups =", text,
    ]),
  ])("führt sichtbare value-Inhalte als Produkttext in %s/%s bei %s – %s", (extension, page, context, text) => {
    expectVisibleAt(`extensions/${extension}/frontend/src/${page}.tsx`, context, text);
  });

  it("prüft sichtbare Produkttexte auch nach einer eingefügten Leerzeile", () => {
    const file = "extensions/gameserver/frontend/src/GameServerPage.tsx";
    expectVisibleAt(file, "{copied ?", '"Kopiert!"', "\n");
  });

  it("erfasst bei indirekten Anzeigewerten die Ausgaben der lokalen Konstante", () => {
    const source = `
      const status = "Outside";
      function card(mode) {
        const status = mode === "mode-key" ? "Open" : "Closed";
        return <Stat value={status} />;
      }
    `;
    expect(texts(source).map(row => row[3])).toEqual(['"Open"', '"Closed"']);
  });

  it("verfolgt Konstanten aus JSX-Kindern bis zu ihren Ausgabewerten", () => {
    const source = `
      const badge = "Outside";
      const fallback = "Unavailable";
      const alias = fallback;
      function card(mode) {
        const badge = mode === "mode-key" ? "Displayed" : undefined;
        return <><Badge>{badge}</Badge>{mode && (badge ?? alias)}</>;
      }
    `;
    expect(texts(source).map(row => row[3])).toEqual(['"Unavailable"', '"Displayed"']);
  });

  it("verfolgt Konstanten in Einsetzungen eines gerenderten JSX-Texts", () => {
    const source = 'const badge = "Displayed"; const line = `[\${badge}]`;';
    expect(texts(source)).toEqual([]);
    expect(texts(source + '<p>{line}</p>').map(row => row[3])).toEqual(['"Displayed"', '`[\${badge}]`']);
  });

  it("führt beide Hinweise für verknüpfte Gegenstände als sichtbar", () => {
    const file = "extensions/documents/frontend/src/DocumentsPage.tsx";
    for (const text of ['"Gegenstand nicht mehr da"', '"Gegenstand im Inventar"']) {
      expectVisibleAt(file, "const name = known", text);
    }
  });

  it.each(["Stat", "Tile", "StatCard"])("erfasst feste Untertexte in %s", component => {
    const source = [
      'const captionValue = ok === "mode-key" ? "Idle" : "Ready";',
      `<><${component} sub="Standby" />`,
      `<${component} sub={captionValue} />`,
      `<${component} sub={missing ?? \`Load: \${high ? "High" : "Low"}\`} />`,
      '<Unrelated sub="Internal" /></>;',
    ].join("\n");
    expect(texts(source).map(row => row[3])).toEqual([
      '"Idle"', '"Ready"', '"Standby"', '`Load: ${high ? "High" : "Low"}`', '"High"', '"Low"',
    ]);
  });

  it.each([
    ["system", "SystemPage", "Kerne${load ?"],
    ["system", "LiveView", '↓ ${rate(netIn)} · ↑ ${rate(netOut)}'],
    ["gameserver", "GameServerPage", '${d.world.name} · ${size(d.world.size)}'],
  ])("führt den Untertext aus %s/%s im Bestand: %s", (extension, page, text) => {
    const file = `extensions/${extension}/frontend/src/${page}.tsx`;
    const inventory = JSON.parse(fs.readFileSync(path.join(root, "docs/ui_texts.json"), "utf8"));
    const source = fs.readFileSync(path.join(root, file), "utf8");
    const matches = typescriptTexts(file, source).filter(row => row[3].includes(text));
    expect(matches).toHaveLength(1);
    expect(inventory[file].find(row => row[3] === matches[0][3])?.[4]).toBe("sichtbar");
  });

  it("stuft das Valheim-Statusskript als technischen Wert ein", () => {
    const file = "extensions/gameserver/src/nodvard_deck_ext_gameserver/profiles/valheim.py";
    const inventory = JSON.parse(fs.readFileSync(path.join(root, "docs/ui_texts.json"), "utf8"));
    const source = fs.readFileSync(path.join(root, file), "utf8").replace(/\r\n/g, "\n");
    const script = source.match(/^_STATUS = (r"""[\s\S]*?""")/m)?.[1];
    expect(script).toContain("|ConvertTo-Json");
    const rows = inventory[file].filter(row => row[3] === script);
    expect(rows).toHaveLength(1);
    expect(rows[0].slice(4)).toEqual(["technischer Wert", expect.stringMatching(/\S/)]);
    expect(inventory[file].find(row => row[3].includes("Kein Valheim-Dienst gefunden"))?.[4]).toBe("sichtbar");
  });

  it("führt die Gastart im Titel der Wiederherstellung als sichtbar", () => {
    const file = "extensions/backups/frontend/src/BackupsPage.tsx";
    for (const text of ['"Container"', '"VM"']) expectVisibleAt(file, "target={{", text);
    const panel = "extensions/backups/frontend/src/RestoreCopy.tsx";
    expectVisibleAt(panel, "const title =", '`„${target.name}“ als Kopie wiederherstellen`');
  });

  it.each([
    '<button>Abbrechen</button>',
    '<input aria-label="Speichern" placeholder="Hallo" />',
    'const actions = [{ label: "Loslegen" }];',
    'const actions = [{ label: "Umdrehen" }];',
    'notify({ title: "Hallo", body: "Fertig" });',
    'throw new Error("Vorgang abgebrochen");',
    'throw new Error("Operation failed");',
    'throw new TypeError("Invalid input");',
    'throw new Error(`Request failed: ${code}`);',
    'const dialog = { description: `Hallo ${name},\nbitte warten` };',
    '<p>{ok ? "Fertig" : "Abbrechen"}</p>',
    '<p>{`Text ${ok ? "Abbrechen" : name}`}</p>',
  ])("weist eine neue feste Textstelle ab: %s", source => {
    const rows = texts(source);
    expect(rows.length).toBeGreaterThan(0);
    expect(inventoryErrors({ [file]: rows }, {})).toContainEqual(expect.stringContaining("neue Textstelle"));
  });

  it("erfasst Statusmeldungen aus setNote auch ohne Wörterbuchtreffer", () => {
    expect(texts('const entry = "Entwurf verworfen.";')).toEqual([]);
    const rows = texts('setNote("Entwurf verworfen.");');
    expect(inventoryErrors({ [file]: rows }, {})).toEqual([
      `${file}:1: neue Textstelle "Entwurf verworfen."`,
    ]);
  });

  it.each([
    ["aria-label", value => `<button aria-label={${value}} />;`],
    ["data-label", value => `<span data-label={${value}} />;`],
    ["Row.value", value => `<Row value={${value}} />;`],
    ["Titel im Objekt", value => `const dialog = { title: ${value} };`],
    ["setNote", value => `setNote(${value});`],
    ["new Error", value => `new Error(${value});`],
  ])("erfasst direkte und indirekte Texte bei %s", (_context, show) => {
    expect(texts(show('"Restore backup"')).map(row => row[3])).toEqual(['"Restore backup"']);
    const source = `
      const caption = "Outside";
      let state = "Mutable";
      function view(mode, current) {
        const caption = "Restore backup";
        const alias = caption;
        const fallback = "Unavailable";
        const selected = mode === "internal-key" ? (alias) : current ?? fallback;
        ${show("selected")}
        ${show("state")}
      }
    `;
    expect(texts(source).map(row => row[3])).toEqual(['"Restore backup"', '"Unavailable"']);
  });

  it("prüft Literalinhalt und weggefallene Altstellen", () => {
    const old = allowed(texts('<button>Abbrechen</button>'));
    expect(inventoryErrors({ [file]: texts('<button>Abbrechen</button>') }, { [file]: old })).toEqual([]);
    for (const source of ['<button>Speichern</button>', '<button />']) {
      expect(inventoryErrors({ [file]: texts(source) }, { [file]: old }).join("\n")).toContain("veraltete Altstelle");
    }
  });

  it("erlaubt eine Leerzeile und Einrückung oberhalb einer Altstelle", () => {
    const source = '<button>Cancel</button>';
    const inventory = { [file]: allowed(texts(source)) };
    for (const changed of ['\n' + source, '\n  ' + source]) {
      expect(inventoryErrors({ [file]: texts(changed) }, inventory)).toEqual([]);
    }
  });

  it("zählt gleiche Texte je Datei und meldet neue sichtbare Texte", () => {
    const source = '<button>Cancel</button>';
    const inventory = { [file]: allowed(texts(source)) };
    const changed = '<>\n<p>Continue</p>\n' + source + '\n' + source + '\n</>';
    const errors = inventoryErrors({ [file]: texts(changed) }, inventory);
    expect(errors).toHaveLength(2);
    expect(errors.every(error => error.includes("neue Textstelle"))).toBe(true);
    expect(errors).toContainEqual(expect.stringContaining("Continue"));
    expect(errors).toContainEqual(expect.stringContaining("Cancel"));
  });

  it("zählt die Tabellenüberschrift und das mobile data-label getrennt", () => {
    const heading = "<th>Genutzt</th>";
    const inventory = { [file]: allowed(texts(heading)) };
    const rows = texts(`<>\n${heading}\n<td data-label="Genutzt">{usage}</td>\n</>`);
    expect(rows.map(row => row.slice(2))).toEqual([["jsx", "Genutzt"], ["literal", '"Genutzt"']]);
    expect(inventoryErrors({ [file]: rows }, inventory)).toEqual([
      `${file}:3: neue Textstelle "Genutzt"`,
    ]);
  });

  it("bleibt mit Altbestand grün und wird mit zusätzlichem Abbrechen rot", () => {
    const old = '<>\n<p>Bereit</p>\n</>';
    const inventory = { [file]: allowed(texts(old)) };
    expect(inventoryErrors({ [file]: texts(old) }, inventory)).toEqual([]);
    const changed = old.replace('\n</>', '\n<button>Abbrechen</button>\n</>');
    const errors = inventoryErrors({ [file]: texts(changed) }, inventory);
    expect(errors).toEqual([expect.stringContaining("neue Textstelle Abbrechen")]);
  });

  it("erlaubt technische Werte und Nutzerdaten nur mit genauer Stelle und Grund", () => {
    const rows = texts('const key = "name";');
    const kept = { [file]: rows.map(row => [...row, "technischer Wert", "Feldname im Antwortvertrag"]) };
    expect(inventoryErrors({ [file]: rows }, kept)).toEqual([]);
    expect(inventoryErrors({ [file]: texts('const key = "name"; const other = "name";') }, kept).join("\n")).toContain("neue Textstelle");
    for (const kind of ["technischer Wert", "Nutzerdatum"]) {
      expect(inventoryErrors({ [file]: rows }, { [file]: rows.map(row => [...row, kind]) }).join("\n")).toContain("Grund fehlt");
    }
    expect(inventoryErrors({ [file]: rows }, { [file]: [...kept[file], ...kept[file]] }).join("\n")).toContain("doppelte Altstelle");
  });

  it("untersucht Vorlagen und deren Einsetzungen", () => {
    expect(texts('const text = `Hallo ${ok ? "Abbrechen" : name}`;')).toHaveLength(2);
  });

  it("behandelt Kommentare, Imports und Typen nicht als Produkttexte", () => {
    expect(texts('// Abbrechen\nimport { Hilfe } from "hilfe"; type T = "Abbrechen";')).toEqual([]);
  });

  it("unterscheidet fachliche Schlüssel von festen Sätzen", () => {
    expect(texts('<p>{t("ui.account.name")}</p>')).toEqual([]);
    expect(texts('<p>{t("Bitte warten")}</p>')).toHaveLength(1);
  });

  it("ist unabhängig von den Zeilenenden", () => {
    const source = '<p>\n  Abbrechen\n</p>';
    expect(texts(source.replace(/\n/g, "\r\n"))).toEqual(texts(source));
  });

  it("prüft neue und geänderte Schema-Hinweise mit JSON-Pfaden", () => {
    const old = schemaTexts('{"properties":{"a":{"x-warning":"Bitte warten"}}}');
    expect(inventoryErrors({ "settings.schema.json": old }, { "settings.schema.json": allowed(old) })).toEqual([]);
    const next = schemaTexts('{"properties":{"a":{"x-warning":"Bitte warten","title":"Abbrechen"}}}');
    expect(inventoryErrors({ "settings.schema.json": next }, { "settings.schema.json": allowed(old) }).join("\n")).toContain("neue Textstelle");
    expect(schemaTexts('{"x-enum-labels":{"a":"Los"},"x-secrets":{"password":{"label":"Passwort"}}}')).toHaveLength(2);
  });

  it("stuft erfasste Widget-Kennungen in Einstellungsschemata als technische Werte ein", () => {
    const inventory = JSON.parse(fs.readFileSync(path.join(root, "docs/ui_texts.json"), "utf8"));
    const widgets = Object.entries(inventory)
      .filter(([file]) => file.endsWith("/settings.schema.json"))
      .flatMap(([, rows]) => rows.filter(([pointer]) => /^(?:properties\/[^/]+\/|items\/)+x-widget$/.test(pointer)));
    expect(widgets.length).toBeGreaterThan(0);
    for (const row of widgets) {
      expect(row.slice(3), row[0]).toEqual(["technischer Wert", expect.stringMatching(/\S/)]);
    }
  });

  it("stuft Texte dauerhaft ausgeblendeter Einstellungen als technische Werte ein", () => {
    const inventory = JSON.parse(fs.readFileSync(path.join(root, "docs/ui_texts.json"), "utf8"));
    const hidden = Object.entries(inventory)
      .filter(([file]) => file.endsWith("/settings.schema.json"))
      .flatMap(([file, rows]) => {
        const { properties } = JSON.parse(fs.readFileSync(path.join(root, file), "utf8"));
        return rows.filter(([pointer]) => {
          const [section, key] = pointer.split("/");
          const name = key?.replace(/~1/g, "/").replace(/~0/g, "~");
          return section === "properties" && properties?.[name]?.["x-hidden"] === true;
        });
      });
    expect(hidden.length).toBeGreaterThan(0);
    for (const row of hidden) {
      expect(row.slice(3), row[0]).toEqual(["technischer Wert", expect.stringMatching(/\S/)]);
    }
  });

  it("findet auch neue Dateien und trennt Testdaten vom Produktbestand", () => {
    const base = workspace();
    write(base, "frontend/src/a.test.tsx", '<p>Abbrechen</p>');
    write(base, "frontend/src/preview/a.tsx", '<p>Abbrechen</p>');
    write(base, "extensions/new/tests/settings.schema.json", '{"title":"Abbrechen"}');
    expect(frontendTexts(base)).toEqual({});
    write(base, "extensions/new/frontend/src/Page.tsx", '<p>Abbrechen</p>');
    expect(Object.keys(frontendTexts(base))).toEqual(["extensions/new/frontend/src/Page.tsx"]);
  });
});

describe("Katalogverträge", () => {
  const de = JSON.stringify({ ui: { cancel: "Abbrechen", saved: "{name} gespeichert", items: { one: "Ein Eintrag", other: "{count} Einträge" } } });
  const en = JSON.stringify({ ui: { cancel: "Cancel", saved: "Saved {name}", items: { one: "One entry", other: "{count} entries" } } });

  it("prüft den heutigen Bestand ohne Produktkataloge anzulegen", () => {
    expect(checkCatalogs()).toEqual([]);
    expect(catalogErrors(de, en)).toEqual([]);
  });

  it("wird rot, wenn ein englischer Schlüssel fehlt", () => {
    const changed = JSON.parse(en);
    delete changed.ui.cancel;
    expect(catalogErrors(de, JSON.stringify(changed))).toEqual(["Schlüssel fehlt in en: ui.cancel"]);
  });

  it("weist zusätzliche Schlüssel, leere Texte und fehlende Mehrzahlformen ab", () => {
    expect(catalogErrors('{"a":"Hallo"}', '{"b":"Hello"}')).toHaveLength(2);
    expect(catalogErrors('{"a":"Hallo"}', '{"a":" "}').join("\n")).toContain("Leerer Text");
    expect(catalogErrors('{"a":{"one":"Eintrag"}}', '{"a":{"one":"Entry"}}').join("\n")).toContain("Mehrzahlform fehlt");
    expect(catalogErrors(de, en.replace('"other":"{count} entries"', '"many":"{count} entries"')).join("\n")).toContain("Mehrzahlform fehlt");
  });

  it.each(["one", "other"])("verlangt für die Mehrzahlform %s einen Text", form => {
    const deItems = JSON.parse(de);
    const enItems = JSON.parse(en);
    deItems.ui.items[form] = { short: deItems.ui.items[form] };
    enItems.ui.items[form] = { short: enItems.ui.items[form] };
    expect(catalogErrors(JSON.stringify(deItems), JSON.stringify(enItems))).toEqual([
      `Mehrzahlform muss eine Zeichenkette sein: ui.items.${form}`,
    ]);
  });

  it.each(["one", "other"])("weist einen leeren Text für die Mehrzahlform %s ab", form => {
    const changed = JSON.parse(en);
    changed.ui.items[form] = " ";
    expect(catalogErrors(de, JSON.stringify(changed))).toEqual([`Leerer Text: ui.items.${form}`]);
  });

  it("weist doppelte und mehrdeutige JSON-Schlüssel ab", () => {
    expect(() => readCatalog('{"a":{"b":"Text","b":"Other"}}')).toThrow("Doppelter JSON-Schlüssel");
    expect(() => readCatalog('{"a":"Text","\\u0061":"Other"}')).toThrow("Doppelter JSON-Schlüssel");
    expect(catalogErrors('{"a.b":"Hallo","a":{"b":"Welt"}}', en).join("\n")).toContain("Mehrdeutiger Schlüssel");
    expect(readCatalog('{"a":{"b":"Text"},"c":{"b":"Other"}}')).toEqual({ a: { b: "Text" }, c: { b: "Other" } });
  });

  it("weist umbenannte und unbekannte Platzhalter ab", () => {
    expect(catalogErrors(de, en.replace("Saved {name}", "Saved {user}")).join("\n")).toContain("Platzhalter weichen ab");
    expect(catalogErrors(de, en.replace("Saved {name}", "Saved {{name}}")).join("\n")).toContain("Ungültiger Platzhalter");
  });

  it("akzeptiert kopierte Texte nur mit enger Ausnahme und lehnt veraltete ab", () => {
    expect(catalogErrors(de, de).join("\n")).toContain("Identischer Text ohne Ausnahme");
    expect(catalogErrors('{"product":"Deck"}', '{"product":"Deck"}', [["product", "Deck", "Produktname"]])).toEqual([]);
    expect(catalogErrors('{"product":"Deck"}', '{"product":"Dock"}', [["product", "Deck", "Produktname"]]).join("\n")).toContain("Veraltete Ausnahme");
  });

  it("findet unvollständige Katalogpaare auch in deaktivierten Modulen", () => {
    const base = workspace();
    write(base, "extensions/new/locales/de.json", de);
    expect(checkCatalogs(base)).toEqual(["extensions/new/locales: Katalog en fehlt"]);
    write(base, "extensions/new/locales/en.json", en);
    expect(checkCatalogs(base)).toEqual([]);
    write(base, "extensions/new/locales/en.json", en.replace('"cancel":"Cancel",', ""));
    expect(checkCatalogs(base)).toEqual(["extensions/new/locales: Schlüssel fehlt in en: ui.cancel"]);
  });

  it("verlangt verwendbare Schema-Pfade und erlaubt keine gespeicherten Werte", () => {
    const schema = { properties: { test: { title: "Test", enum: ["a"], "x-enum-labels": { a: "A" } } }, "x-secrets": [{ label: "token", title: "Zugang" }] };
    expect(schemaPathErrors({ settings: { "/properties/test/title": "Test", "/properties/test/x-enum-labels/a": "A" } }, schema)).toEqual([]);
    for (const pointer of ["/properties/missing/title", "/properties/test/enum/0", "properties/test/title", "/x-secrets/0/label", "/properties/test/~3title"]) {
      expect(schemaPathErrors({ settings: { [pointer]: "Text" } }, schema)).toHaveLength(1);
    }
  });

  it.each([
    ["/properties/example/title", []],
    ["/properties/example/default", ["Nicht verwendbarer Schema-Pfad"]],
  ])("verlangt ein settings-Objekt für den Schema-Pfad %s", (pointer, nestedErrors) => {
    const base = workspace();
    const dir = "extensions/example/locales";
    write(base, "extensions/example/settings.schema.json", JSON.stringify({
      properties: { example: { title: "Beispiel", default: "Vorgabe" } },
    }));
    function writePair(catalog) {
      write(base, `${dir}/de.json`, JSON.stringify(catalog("Beispiel")));
      write(base, `${dir}/en.json`, JSON.stringify(catalog("Example")));
    }

    writePair(text => ({ settings: { [pointer]: text } }));
    expect(checkCatalogs(base)).toEqual(nestedErrors.flatMap(error => Array(2).fill(`${dir}: ${error}: ${pointer}`)));
    writePair(text => ({ [`settings.${pointer}`]: text }));
    expect(checkCatalogs(base)).toEqual(Array(2).fill(`${dir}: Schema-Pfad muss unter settings stehen: settings.${pointer}`));
  });

  it.each([null, [], false, "Example"])("weist einen ungültigen settings-Bereich ab: %j", settings => {
    expect(schemaPathErrors({ settings }, {})).toEqual(["Ungültiger Katalogbereich: settings"]);
  });

  it("weist Enum-Beschriftungen nach Entfernen des Auswahlwerts ab", () => {
    const field = { enum: [0, false, "archived"], "x-enum-labels": { 0: "Null", false: "Nein", archived: "Archiviert" } };
    const schema = { properties: { status: field } };
    const settings = {
      "/properties/status/x-enum-labels/0": "Zero",
      "/properties/status/x-enum-labels/false": "No",
      "/properties/status/x-enum-labels/archived": "Archived",
    };
    expect(schemaPathErrors({ settings }, schema)).toEqual([]);
    field.enum.pop();
    expect(schemaPathErrors({ settings }, schema)).toEqual([
      "Nicht verwendbarer Schema-Pfad: /properties/status/x-enum-labels/archived",
    ]);
  });

  it("weist ausgeblendete Docker-Felder in beiden Katalogen ab", () => {
    const base = workspace();
    const schema = fs.readFileSync(path.join(root, "extensions/docker/settings.schema.json"), "utf8");
    const pointer = "/properties/url_overrides/description";
    write(base, "extensions/docker/settings.schema.json", schema);
    write(base, "extensions/docker/locales/de.json", JSON.stringify({ settings: { [pointer]: "Eigene Adressen" } }));
    write(base, "extensions/docker/locales/en.json", JSON.stringify({ settings: { [pointer]: "Custom addresses" } }));
    expect(checkCatalogs(base)).toEqual([
      `extensions/docker/locales: Nicht verwendbarer Schema-Pfad: ${pointer}`,
      `extensions/docker/locales: Nicht verwendbarer Schema-Pfad: ${pointer}`,
    ]);
  });

  it("weist Texte unter ausgeblendeten Feldern ab und erlaubt bedingt sichtbare Felder", () => {
    const schema = { properties: {
      hiddenGroup: { "x-hidden": true, items: { properties: { name: { title: "Name" } } } },
      group: { items: { properties: {
        hidden: { "x-hidden": true, enum: ["ok"], "x-enum-labels": { ok: "Bereit" } },
        conditional: { "x-hidden": false, "x-visible-when": { enabled: true }, description: "Hinweis" },
      } } },
    } };
    const hiddenPointers = [
      "/properties/hiddenGroup/items/properties/name/title",
      "/properties/group/items/properties/hidden/x-enum-labels/ok",
    ];
    const settings = Object.fromEntries([...hiddenPointers, "/properties/group/items/properties/conditional/description"]
      .map(pointer => [pointer, "Text"]));
    expect(schemaPathErrors({ settings }, schema)).toEqual(
      hiddenPointers.map(pointer => `Nicht verwendbarer Schema-Pfad: ${pointer}`),
    );
  });

  it("weist vom Formular ignorierte Enum-Namen auch bei verschachtelten Feldern ab", () => {
    const status = { enum: ["active"], enumNames: ["Aktiv"], "x-enum-labels": { active: "Aktiv" } };
    const schema = { properties: { status, servers: { items: { properties: { status } } } } };
    const pointers = ["/properties/status", "/properties/servers/items/properties/status"];
    const settings = Object.fromEntries(pointers.flatMap(pointer => [
      [`${pointer}/enumNames/0`, "Active"],
      [`${pointer}/x-enum-labels/active`, "Active"],
    ]));
    expect(schemaPathErrors({ settings }, schema)).toEqual(
      pointers.map(pointer => `Nicht verwendbarer Schema-Pfad: ${pointer}/enumNames/0`),
    );
    expect(schemaTexts('{"enumNames":["Enabled"],"x-enum-labels":{"on":"Enabled"}}')).toEqual([
      ["x-enum-labels/on", "schema", "Enabled"],
    ]);
  });

  it("erlaubt die Beschriftung des ntfy-Generieren-Knopfs", () => {
    const schema = JSON.parse(fs.readFileSync(path.join(root, "extensions/ntfy/settings.schema.json"), "utf8"));
    const pointer = "/properties/topic/x-generate/label";
    expect(schemaPathErrors({ settings: { [pointer]: "Generate" } }, schema)).toEqual([]);
    const prefix = "/properties/topic/x-generate/prefix";
    expect(schemaPathErrors({ settings: { [prefix]: "generated-" } }, schema)).toEqual([
      `Nicht verwendbarer Schema-Pfad: ${prefix}`,
    ]);
  });

  it("verlangt für die Beschriftung des ntfy-Generieren-Knopfs Text", () => {
    const base = workspace();
    const schema = fs.readFileSync(path.join(root, "extensions/ntfy/settings.schema.json"), "utf8");
    const pointer = "/properties/topic/x-generate/label";
    const de = JSON.stringify({ settings: { [pointer]: { one: "Zufällig wählen", other: "Zufällig auswählen" } } });
    const en = JSON.stringify({ settings: { [pointer]: { one: "Generate", other: "Generate topics" } } });
    write(base, "extensions/ntfy/settings.schema.json", schema);
    write(base, "extensions/ntfy/locales/de.json", de);
    write(base, "extensions/ntfy/locales/en.json", en);
    expect(checkCatalogs(base)).toEqual([
      `extensions/ntfy/locales: Schema-Übersetzung muss eine Zeichenkette sein: ${pointer}`,
      `extensions/ntfy/locales: Schema-Übersetzung muss eine Zeichenkette sein: ${pointer}`,
    ]);
  });

  it("erlaubt die Shield-Serverbeschriftungen, aber keine Zielwerte", () => {
    const schema = JSON.parse(fs.readFileSync(path.join(root, "extensions/shield/settings.schema.json"), "utf8"));
    const settings = {
      "/x-connection-test-targets/0/label": "Primary server",
      "/x-connection-test-targets/1/label": "Fallback server",
    };
    expect(schemaPathErrors({ settings }, schema)).toEqual([]);
    for (const pointer of ["/x-connection-test-targets/0/value", "/x-connection-test-targets/2/label"]) {
      expect(schemaPathErrors({ settings: { [pointer]: "Text" } }, schema)).toEqual([
        `Nicht verwendbarer Schema-Pfad: ${pointer}`,
      ]);
    }
  });

  it("weist Textfelder in Standardwerten als Übersetzungsziele ab", () => {
    const schema = {
      properties: {
        server: { title: "Server", default: { title: "Vorgabe" } },
        default: { items: { properties: { "name/alias": { title: "Eintrag" } } } },
      },
    };
    const pointer = "/properties/server/default/title";
    const settings = { [pointer]: "Default", "/properties/default/items/properties/name~1alias/title": "Entry" };
    expect(schemaPathErrors({ settings }, schema)).toEqual([
      `Nicht verwendbarer Schema-Pfad: ${pointer}`,
    ]);
  });
});
