# Codequalität

## CI

`scripts/check_code_quality.mjs` prüft neue Dateien vollständig und bestehende
Dateien nur an hinzugefügten oder geänderten Zeilen. Unveränderte Befunde bleiben
erlaubt. Es gibt keine Befundliste, die bei jeder Änderung wachsen könnte.
Umbenennungen gelten als neue Dateien. Gelöschte Dateien werden übersprungen.

Der Frontend-Job führt die Prüfung für Python und TypeScript aus. Bei Pull
Requests dient die gemeinsame Basis mit dem Zielzweig als Vergleich, bei Pushes
auf `main` der vorherige Stand. Beim ersten Push auf `main` gibt es noch keinen
Vergleich. Dieser Stand bildet die Ausgangsbasis. Fehlt der Vorgänger nach einem
Force-Push, versucht die CI ihn nachzuladen. Scheitert das, warnt sie und
überspringt nur den Vergleich. Fehler der Diff-Prüfung lassen die übrigen
Frontend-Prüfungen weiterlaufen und den Job am Ende scheitern.

Ruff 0.17.3 verwendet `scripts/ruff_quality.toml`: B018, B015, F841, S110,
PLW0127, PLW0128, SIM115, RET503 und B904. S110 erlaubt einen nicht leeren
Kommentar im betroffenen `except`-Block, auch am Ende eines mehrzeiligen Kopfs.
Die Python-Standardbibliothek unterscheidet Kommentare von Rauten in Strings.
RET503 betrifft Funktionen, die einen Wert zurückgeben können, aber am Ende
implizit `None` liefern. Reine Funktionen ohne Rückgabewert brauchen dadurch
kein zusätzliches `return`.

TypeScript prüft mit `noUnusedLocals` und `noUnusedParameters` die geänderten
Dateien (`.ts`, `.tsx`, `.mts`, `.cts`) unter `frontend/` und `extensions/*/frontend/`,
einschließlich des gemeinsamen UI-Kits. Projektkonfiguration und importierte Dateien bleiben für die
Typauflösung erhalten. Nur Unused-Diagnosen an geänderten Zeilen blockieren diese
zusätzliche Prüfung. Wird durch das Entfernen einer Verwendung eine unveränderte
Deklaration unbenutzt, liegt diese außerhalb des Diff-Filters.

## Lokal

Einmalig die Abhängigkeiten installieren und den Hook aktivieren. Wenn die
Umgebung aus [CONTRIBUTING.md](../CONTRIBUTING.md) bereits existiert, entfällt
die erste Zeile. Unter Windows ersetzt `.venv/Scripts/python.exe` den Pfad
`.venv/bin/python`.

```sh
python -m venv .venv
.venv/bin/python -m pip install ruff==0.17.3
cd frontend && npm ci && cd ..
```

Vor der Installation `.githooks/pre-commit` und `scripts/check_code_quality.mjs`
prüfen. Dann im Projektverzeichnis in Bash (unter Windows Git Bash) ausführen.
Das gilt auch nach geprüften Änderungen an einer der beiden Dateien. Wer nach
der bisherigen Anleitung installiert hat, führt den Block einmal neu aus.

Der Block überschreibt einen eigenen `pre-commit` im Verzeichnis `hooks` des
Git-Verzeichnisses. Sichere ihn vorher. Andere Hooks in diesem Verzeichnis sind
danach wieder aktiv. Der Block entfernt ein lokal gesetztes `core.hooksPath`.
Ist der Eintrag an anderer Stelle gesetzt, bricht er mit einer Meldung ab, ohne
etwas zu ändern.

```bash
{ ! git config --show-scope --get-all core.hooksPath | grep -qv '^local[[:space:]]' || { echo "core.hooksPath ist außerhalb dieses Repositorys gesetzt, nichts geändert." >&2; false; }; } &&
common="$(git rev-parse --path-format=absolute --git-common-dir)" &&
mkdir -p "$common/deck-hooks" "$common/hooks" &&
install -m 644 scripts/check_code_quality.mjs "$common/deck-hooks/check_code_quality.mjs" &&
install -m 755 .githooks/pre-commit "$common/hooks/pre-commit" &&
{ git config --local --unset-all core.hooksPath || test $? -eq 5; } &&
{ ! git config --get core.hooksPath || { echo "core.hooksPath ist noch gesetzt, der Hook läuft so nicht." >&2; false; }; }
```

Git startet die ausführbare Kopie im Git-Verzeichnis. Der Hook verwendet nur
den dort installierten Prüfer. Fehlt er, bricht der Hook ab. Vor den
Bundle-Schritten prüft er die vorgemerkten Dateien und Konfigurationen.
Vor dem ersten Commit zählt der gesamte Index als neu. Für die Prüfung wird der Index
vorübergehend in ein temporäres Verzeichnis ausgecheckt und anschließend entfernt.
Node wird für alle Prüfungen benötigt, die Frontend-Abhängigkeiten erst bei
betroffenen TypeScript-Dateien. Eine lokale
Ruff-Installation unter `.venv` wird bevorzugt, sonst wird `ruff` aus dem PATH genutzt.
Für die Auswertung von S110 braucht der Prüfer einen Python-Interpreter aus
`.venv` oder dem PATH, auch wenn Ruff selbst aus dem PATH kommt.
Fehlt `scripts/ruff_quality.toml` im Index und im letzten Commit, lässt der Hook
Python mit einem Hinweis aus.

```sh
node scripts/check_code_quality.mjs --staged
node scripts/check_code_quality.mjs --base "$(git merge-base HEAD origin/main)"
node --test scripts/test_code_quality.mjs
```

Exit-Code 0 bedeutet keine neuen Befunde, 1 bedeutet neue Befunde und 2 einen
Aufruf- oder Werkzeugfehler. Die Tests verwenden eigene temporäre Git-Repositories
und prüfen neue Befunde, erlaubten Altbestand und teilweise vorgemerkte Änderungen.
