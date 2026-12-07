# Nodvard Dock 0.15.2

2026-12-07

Korrekturen für Dock-Oberfläche und Sicherheit

## Behoben

- Aktionsvorschläge prüfen die Rechte des aktuell angemeldeten Kontos, ohne frühere Aufrufer desselben Tasks einzubeziehen. Bei der Ausführung einer freigegebenen Aktion werden Beteiligte nicht erneut als Aufrufende geprüft; die Rechte der Erweiterung bleiben erforderlich.
- Selbst installierte Erweiterungen, die Zugänge von anderen Erweiterungen übernehmen, werden beim Update weiterhin geladen.
- Ein leeres Muster bei gesperrten Befehlen erklärt jetzt, welche Eingabe fehlt.
- Das Menü wechselt jetzt wie die Erweiterungstabellen und die Container-Liste bei 900 Pixeln zur breiten Ansicht.

## Sicherheit

- Der öffentliche Export prüft Dateinamen und Dateiinhalte, auch versetzt gespeicherten UTF-16- und UTF-32-Text in Binärdateien. Er verdeckt erkannte Geheimnisse in Fundmeldungen, auch bei Lesefehlern.
- Der öffentliche Export übernimmt die beiden Konfigurationsvorlagen und lehnt Verknüpfungen sowie lokale Schlüssel-, Konfigurations- und Datenbankdateien einschließlich SQLite-Rollback-Journalen ab.
- Der öffentliche Schnappschuss übernimmt seine Zeilenende-Regeln aus dem exportierten Commit.
- Installationen aus dem Quellcode verwenden für HTTP- und WebSocket-Verbindungen nur die geprüften Bibliotheksversionen.
