import { expect, it } from "vitest";

import { folderExclusionResult, scanMessage } from "./scanMessages";

it.each(["de", "en-GB"])("meldet geschlossene und ungeprüfte Funde auf %s", (locale) => {
  const result = folderExclusionResult(2, 3, locale);
  expect(result.kind).toBe("warn");
  if (locale === "de") {
    expect(result.text).toContain("2 Funde geschlossen. 3 Funde unter diesem Ordner sind ungeprüft");
    expect(result.text).toContain("Scan abgebrochen wurde oder die Pfade nicht gesichert sind");
    expect(result.text).toContain("Ein vollständiger Scan muss die Pfade bestätigen");
  } else {
    expect(result.text).toContain("2 findings closed. 3 findings under this folder are unchecked");
    expect(result.text).toContain("scan was aborted or the paths could not be verified");
    expect(result.text).toContain("A complete scan must confirm the paths");
  }
});

it.each([
  ["de", "Funde automatisch in die Quarantäne verschieben", "damit der Nachscan keine Dateien verschiebt"],
  ["en", "Automatically move findings to quarantine", "so the rescan does not move any files"],
])("erklärt auf %s, wie der Nachscan ohne Verschieben abläuft", (locale, setting, effect) => {
  const { text } = folderExclusionResult(0, 1, locale);
  expect(text).toContain(setting);
  expect(text).toContain(effect);
});

it.each([
  ["de", "Ausgenommene Ordner", "übergeordnete Ordner", "Werkzeug-Ausnahmen"],
  ["en", "Excluded folders", "parent folders", "tool exclusions"],
])("erklärt auf %s, welche Ausnahmen vor dem Nachscan wegfallen müssen", (locale, setting, parent, tool) => {
  const { text } = folderExclusionResult(0, 1, locale);
  expect(text).toContain(setting);
  expect(text).toContain(parent);
  expect(text).toContain(tool);
});

it.each([
  ["de", "Ausnahmen für Unterordner mit ungeprüften Funden"],
  ["en", "exclusions for subfolders with unchecked findings"],
])("nennt auf %s separat ausgenommene Unterordner", (locale, subfolders) => {
  expect(folderExclusionResult(0, 1, locale).text).toContain(subfolders);
});

it.each([
  ["de", "Stelle nach dem Scan alle entfernten Ordnerausnahmen wieder her und aktiviere die deaktivierten Werkzeug-Ausnahmen erneut, bevor du die automatische Quarantäne wieder einschaltest."],
  ["en", "After the scan, restore all removed folder exclusions and re-enable the disabled tool exclusions before turning automatic quarantine back on."],
])("stellt auf %s alle Ausnahmen vor der automatischen Quarantäne wieder her", (locale, restore) => {
  expect(folderExclusionResult(0, 1, locale).text).toContain(restore);
});

it.each(["de", "en"])("unterscheidet einen ungeprüften Fund von keinen auf %s", (locale) => {
  expect(folderExclusionResult(0, 1, locale)).toMatchObject({ kind: "warn" });
  expect(folderExclusionResult(0, 1, locale).text).toContain(locale === "de" ? "1 Fund unter diesem Ordner ist ungeprüft" : "1 finding under this folder is unchecked");
  expect(folderExclusionResult(1, 0, locale)).toEqual({
    kind: "ok", text: locale === "de" ? "ausgenommen, 1 Fund geschlossen." : "excluded, 1 finding closed.",
  });
});

it.each([
  ["Trage große Ordner unter „Ausgenommene Ordner“ ein oder erhöhe „Zeitlimit für den Tiefenscan“ auf bis zu 168 Stunden und starte den Tiefenscan erneut.", "Deep scan time limit", "168 hours"],
  ["Trage große Ordner unter „Ausgenommene Ordner“ ein oder passe „Ordner für den Schnellscan“ an. Du kannst auch „Zeitlimit für den Schnellscan“ erhöhen und den Schnellscan erneut starten.", "Quick scan time limit", "Quick scan folders"],
  ["Prüfe kleinere Ordner einzeln oder trage große Ordner unter „Ausgenommene Ordner“ ein.", "Scan smaller folders separately", "Excluded folders"],
])("übersetzt die Zeitlimit-Hilfe: %s", (help, setting, detail) => {
  const message = `Zeitüberschreitung. Der Rest ist ungeprüft. ${help}`;
  expect(scanMessage(message, "de")).toBe(message);
  const translated = scanMessage(message, "en");
  expect(translated).toContain(setting);
  expect(translated).toContain(detail);
  expect(translated).not.toContain("Der Rest ist ungeprüft");
});
