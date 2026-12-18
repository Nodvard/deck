import { useSyncExternalStore } from "react";

import { deckEventName, findDeck } from "../../../_shared/frontend/src/deck";
import { count, type ActionResult } from "./api";

const TIMEOUT_HELP = [
  [
    "Der Rest ist ungeprüft. Trage große Ordner unter „Ausgenommene Ordner“ ein oder passe „Ordner für den Schnellscan“ an. Du kannst auch „Zeitlimit für den Schnellscan“ erhöhen und den Schnellscan erneut starten.",
    "The rest is unchecked. Add large folders to “Excluded folders” or adjust “Quick scan folders”. You can also increase “Quick scan time limit” and start the quick scan again.",
  ],
  [
    "Der Rest ist ungeprüft. Trage große Ordner unter „Ausgenommene Ordner“ ein oder erhöhe „Zeitlimit für den Tiefenscan“ auf bis zu 168 Stunden und starte den Tiefenscan erneut.",
    "The rest is unchecked. Add large folders to “Excluded folders” or increase “Deep scan time limit” to up to 168 hours and start the deep scan again.",
  ],
  [
    "Der Rest ist ungeprüft. Prüfe kleinere Ordner einzeln oder trage große Ordner unter „Ausgenommene Ordner“ ein.",
    "The rest is unchecked. Scan smaller folders separately or add large folders to “Excluded folders”.",
  ],
];

function scanLanguage(): string {
  return findDeck()?.locale ?? "de";
}

function subscribeLanguage(onChange: () => void): () => void {
  const event = deckEventName("locale");
  window.addEventListener(event, onChange);
  return () => window.removeEventListener(event, onChange);
}

export function useScanLanguage(): string {
  return useSyncExternalStore(subscribeLanguage, scanLanguage);
}

export function scanMessage(text: string, language: string): string {
  if (!language.toLowerCase().startsWith("en")) return text;
  return TIMEOUT_HELP.reduce((message, [de, en]) => message.replaceAll(de, en), text);
}

export function folderExclusionResult(closed: number, unchecked = 0, language = scanLanguage()): ActionResult {
  const english = language.toLowerCase().startsWith("en");
  let text = english
    ? `excluded, ${closed} ${closed === 1 ? "finding" : "findings"} closed.`
    : `ausgenommen, ${count(closed, "Fund", "Funde")} geschlossen.`;
  if (unchecked) {
    text += english
      ? ` ${unchecked} ${unchecked === 1 ? "finding under this folder is" : "findings under this folder are"} unchecked because the scan was aborted or the paths could not be verified. A complete scan must confirm the paths. `
        + "Temporarily turn off “Automatically move findings to quarantine” so the rescan does not move any files. "
        + "In Settings, “Excluded folders”, remove all exclusions covering the folder, including those for parent folders. Also remove exclusions for subfolders with unchecked findings. "
        + "Disable overlapping tool exclusions on the affected servers. After the scan, restore all removed folder exclusions and re-enable the disabled tool exclusions before turning automatic quarantine back on."
      : ` ${count(unchecked, "Fund", "Funde")} unter diesem Ordner ${unchecked === 1 ? "ist ungeprüft" : "sind ungeprüft"}, weil der Scan abgebrochen wurde oder die Pfade nicht gesichert sind. Ein vollständiger Scan muss die Pfade bestätigen. `
        + "Schalte „Funde automatisch in die Quarantäne verschieben“ vorübergehend aus, damit der Nachscan keine Dateien verschiebt. "
        + "Entferne unter „Ausgenommene Ordner“ alle Ausnahmen, die den Ordner abdecken, auch die für übergeordnete Ordner. Entferne auch Ausnahmen für Unterordner mit ungeprüften Funden. "
        + "Deaktiviere überlappende Werkzeug-Ausnahmen auf den betroffenen Servern. Stelle nach dem Scan alle entfernten Ordnerausnahmen wieder her und aktiviere die deaktivierten Werkzeug-Ausnahmen erneut, bevor du die automatische Quarantäne wieder einschaltest.";
  }
  return { kind: unchecked ? "warn" : "ok", text };
}
