# Nodvard Dock 0.16.5

2026-12-31

## Behoben

- Die Seite „Aktionen“ unterscheidet gleichnamige Server in der Tabelle und bei der Sammel-Freigabe durch ihre Kurznamen. Das gilt auch, wenn sich die Namen nur durch unsichtbare Zeichen oder die Schreibweise eines Umlauts unterscheiden. Die Seite kennzeichnet versteckte Steuerzeichen und ergänzt bei Bedarf die Server-ID. Ist der Anzeigename leer oder unsichtbar, steht dort der Kurzname. Unsichtbare Anzeigenamen lassen sich nicht mehr speichern. Lässt du beim Anlegen den Anzeigenamen leer, heißt der Server wie sein Kurzname.
- Beim Modulwechsel verschwinden das bisherige Formular und ein offener Dialog „Einschalten“. Der Dialog zeigt jetzt den Namen und die offenen Rechte des gewählten Moduls.
- Beim Modulwechsel kannst du die Verbindung erst testen und eine Testnachricht senden, sobald Deck das Modul als eingeschaltet erkannt hat. Auch den QR-Code lädt Deck erst dann.
- Wenn sich der Modulstatus nicht laden lässt, zeigen die Einstellungen den Fehler an und du kannst den Status erneut abrufen.
- Beim Stack-Update bleiben die Dienstauswahl und der Haken für die Sicherung der Volumes nach „Images holen“ und anderen Stack-Aktionen erhalten. „Erneut prüfen“ lädt den Update-Plan neu. Entfallen alle gewählten Updates, wählst du die Dienste neu aus. Bestätigt das Fenster den Erfolg des Updates, beginnt die Auswahl von vorn.
- Wartende Portabfragen teilen sich die übrige Zeit. Die Übersicht zeigt die bereits gelesenen Dienste und nennt die Docker-Server, deren Container nicht abrufbar waren. Bei Zeitüberschreitungen weisen die App-Vorschläge auf fehlende Dienste hin. Die Docker-Seite nennt bei fehlgeschlagenen Abfragen den Grund.
