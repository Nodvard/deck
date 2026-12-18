# Textbestand

`docs/ui_texts.json` enthält die erlaubten Altstellen. Ein Dateipfad bildet eine Quelle ab:

| Pfad | Quelle |
| --- | --- |
| `frontend/src` | Kernoberfläche |
| `extensions/*/frontend/src` | Moduloberflächen und gemeinsames UI-Kit |
| `backend/src` | Kernantworten, Aktionen, Meldungen und Notoberfläche |
| `extensions/*/src` | Modulantworten, Aktionen, Widgets und Meldungen |
| `sdk/python/nodvard_sdk` | SDK-Texte |
| `extensions/*/extension.toml` | Manifest-Metadaten |
| `extensions/*/settings.schema.json` | Einstellungsformular |
| `extensions/*/notification-types.json` | Meldungsarten |

Pro Stelle steht eine Zeile im JSON. Quelltextstellen haben das Format
`[Zeile, Spalte, Art, Ausdruck, Einstufung, Grund?]`, Datenstellen das Format
`[Pfad, Art, Text, Einstufung, Grund?]`. Zeile und Spalte beginnen bei 1.
Python verwendet UTF-8-Bytes für die Spalte, TypeScript UTF-16-Zeichen.
Schema-Pfade sind JSON-Pointer ohne führenden Schrägstrich. Manifest-Pfade
beziehen sich auf die Tabelle `extension`.

`sichtbar` bezeichnet festen Produkttext. `Nutzerdatum` und `technischer Wert`
brauchen einen Grund je Ausdruck. Die Liste enthält auch sprachneutrale Texte
an Anzeigeplätzen, damit neue feste Texte ohne Umlaute ebenfalls auffallen.
Die Zahl der Einträge ist keine Zahl benötigter Übersetzungsschlüssel.

Die Wächter lesen TypeScript und Python als Syntaxbaum sowie Manifest und
Schema als Daten. Zusätzlich erfassen sie deutsche Literale außerhalb der
bekannten Textfelder. Schlüssel in Python-Wörterbüchern gelten nicht als
Anzeigeplätze; deutsche Literale darin bleiben technische Fundstellen.
Kommentare, reine Python-Dokumentationsstrings, Logs,
Tests, Vorschau und erzeugte Bundles zählen nicht zum Produktbestand.
Vorlagen enthalten den vollständigen Ausdruck einschließlich Einsetzungen.
Die Prüfung ist statisch; zusammengesetzte Antworten und fremde Inhalte
brauchen bei ihrer Umstellung weiterhin Antwort- und Darstellungstests.

Bei einer Umstellung die erledigten Zeilen entfernen. Quelltextstellen werden
über Datei, Ausdruck und Vorkommensindex desselben Ausdrucks verglichen.
Zeile und Spalte dienen nur der Anzeige. Neue Texte benötigen Schlüssel oder eine
geprüfte Ausnahme mit einem Grund in der Bestandszeile. Die PR-Prüfung vergleicht
beide Bestände mit der Git-Basis. Bei der Ersteinführung gelten nur Stellen aus
unveränderten, bereits versionierten Quellen ohne Grund als Altbestand.
Ganze Verzeichnisse lassen sich nicht freigeben.
Fehlende, doppelte und veraltete Einträge schlagen fehl.

```text
node scripts/check_ui_texts.mjs
python scripts/check_ui_texts.py
node scripts/check_text_catalogs.mjs
cd frontend
npm test -- src/test/uiTexts.test.js
```

Für den Vergleich mit der gemeinsamen Basis lokal
`node scripts/check_ui_texts.mjs --base "$(git merge-base HEAD origin/main)"`
aufrufen.

Der Backend-Lauf enthält `backend/tests/test_ui_texts.py`. Die CI ruft beide
Textprüfungen und den Katalogwächter zusätzlich direkt auf.

Katalogpaare werden an den im Plan vorgesehenen Orten geprüft, sobald `de.json`
oder `en.json` existiert. Der Wächter verlangt gleiche Blattschlüssel, befüllte
Texte, eindeutige JSON-Schlüssel, gleiche benannte Parameter und beide Formen
`one` und `other`. Schema-Zuordnungen unter `settings` verwenden vollständige
JSON-Pointer auf Beschriftungsfelder, etwa `/properties/server/title`.
Identische Produktnamen, Einheiten oder bewusst gleiche Begriffe benötigen in
`ui_identical_texts.json` je Katalogordner einen Eintrag
`[Schlüssel, Text, Grund]`. Veraltete Ausnahmen schlagen fehl.

Die Gegenproben liegen ausschließlich in den Tests. Produktkataloge und eine
Sprachlaufzeit gehören nicht zu diesem Schritt.
