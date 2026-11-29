# Nodvard Dock 0.15.0

2026-11-28

Docker-Ereignisse, Neustart-Regeln und Korrekturen für Container und Stacks

## Neu

- Der Reiter „Ereignisse“ zeigt, was Docker auf dem Server zuletzt getan hat. Dazu gehören Starts, Abstürze, wegen fehlendem Arbeitsspeicher beendete Prozesse, fehlerhafte Zustände, Image-Downloads und Netzverbindungen. Die Ansicht dient zum Lesen. Du kannst nach Zeitraum, Art, Name und „nur Probleme“ filtern.
- In den Containerdetails lässt sich die Neustart-Regel nach Freigabe ändern. Zur Wahl stehen nie, immer, außer manuell gestoppt und bei Fehler. Die Regel aus der Compose-Datei gilt wieder, sobald Compose den Container neu erstellt. Bei „Anwenden“ kann Compose einen unveränderten Container weiterverwenden.
- Die Demo zeigt Docker-Container und einen Stack mit Beispieldaten.

## Verbessert

- Auf schmalen Bildschirmen brauchen Suche, Einstellungen und der Hinweis auf Beispieldaten weniger Platz. Die Details der Beispieldaten lassen sich auch im Querformat öffnen. Mit gesperrtem Browserspeicher bleibt die Oberfläche bedienbar.
- Der Quelltext enthält Hinweise zum Mitmachen, zum Umgang miteinander und zum Melden von Sicherheitsproblemen sowie Vorlagen für neue Anliegen. Die Anleitungen verlinken wieder auf die Sicherheitsrichtlinie und erklären, welcher Deck-Quellbaum für die Entwicklung gebraucht wird.
- Die Startanleitungen unterscheiden Download-Größe und lokale Image-Größe. Versionshinweise ohne eigenen Titel bekommen unter „Was ist neu“ eine Überschrift.
- Downloads wie Protokollexporte und Wiederherstellungscodes nutzen in Dock und Deck jetzt denselben Speicherweg.

## Behoben

- Die Containertabelle trennt Überschriften und Aktionen deutlicher. Tabellen passen auch bei langen Fehlermeldungen auf schmale Bildschirme. Die Details gestoppter Container zeigen mit aktuellem Hilfsskript die konfigurierten Ports und blenden den alten Gesundheitszustand aus.
- Der Reiter Images zeigt die Plattenbelegung laut Docker und zählt gemeinsam genutzte Schichten einmal. Plattengrößen erscheinen in dezimalen Einheiten, Arbeitsspeicher in binären. Die Speichertafel zeigt die Image-Namen korrekt und gibt zu jedem Aufräumknopf eine Vorschau. Sie unterscheidet bekannte Kandidaten, unbekannte Nutzung und Dockers gesamte Platzschätzung.
- Portainer-Stacks werden auch erkannt, wenn ein anderer Container des Projekts einen Host-Pfad trägt. Die Compose-Prüfung weist bei eigenen Volume-Namen auf mögliche gemeinsame Nutzung hin. Ein Portainer-Umzug speichert sein Ziel vor dem Ausrollen und sperrt das Aufheben der Übernahme, solange er läuft. Einen Teilumzug kannst du nach einer fehlgeschlagenen Zustandsabfrage mit „Herunterfahren“ und „Anwenden“ fortsetzen.
- Das Aktionsprotokoll unterscheidet Docker-Verbindungsfehler von Zeitlimits. Der Beispiel-Webserver und seine Container erscheinen mit der Markierung `docker-bedienen` einmal und behalten den Modus „Nur bedienen“.
- Lange Meldungslisten zeigen ihre Gesamtzahl und weitere Seiten. Beim Nachladen, auch im Filter für ungelesene Meldungen, werden bereits sichtbare Einträge und die Gesamtzahl aktualisiert.
- Das Docker-Startskript berücksichtigt einen eigenen Datenordner beim Start. Fehlen Schreibrechte, erklärt die Startmeldung die Korrektur. Die Notseite liest HSTS beim Start ein und bleibt auch bei langen Leerzeichenfolgen in der `.env` erreichbar.

## Sicherheit

- Updates einzelner Docker-Container erfordern die Freigabestufe „Hoch“ nur bei Datenspeichern, die Dock am Image- oder Dienstnamen erkennt, etwa Redis, PostgreSQL oder MariaDB.
- Wer Serveraktionen anstößt, braucht das Recht, Server anzusehen. Der Fehler für ein Konto ohne dieses Recht verrät keine Server oder Aktionen.
- Die Anmeldung warnt bei HTTP auch dann, wenn die Verbindungsprüfung länger dauert oder fehlschlägt. Die Anmeldebremse verwendet ein beim Start erzeugtes Zufallsgeheimnis.
- Ungenutzte Terminal-Zugänge sind begrenzt. Anfragen oberhalb der Grenze werden abgelehnt und verdrängen keine gültigen Zugänge anderer Konten.
- Ablaufmeldungen des Tresors nennen Name und Datum. Ältere Meldungen zeigen einen allgemeinen Hinweis und verlinken ebenfalls auf den Tresor.
- Die Serverprüfung zeigt, ob die sudo-Regel das Hilfsskript per Prüfsumme bindet.
- Das Dock-Image erhält bei der Veröffentlichung aktuelle Sicherheitsupdates für seine Systempakete.

## Hinweise zum Update

- Ersetze alte `LATTICE_`-Namen in `.env`, Compose-Datei oder Containerumgebung durch `NODVARD_DECK_`. Bei Datenpfaden, Schlüsseln und Sitzungsschutz kann ein fehlender wirksamer Ersatz den Start sperren. Das Startprotokoll nennt die umzubenennenden Variablen. Übernimm den bisherigen Wert und erstelle den Container mit `docker compose up -d --force-recreate nodvard-dock` neu. Die Notseite „Alte Einstellungsnamen gefunden“ nennt die Umstellung.
- Dock verwendet `NODVARD_DECK_DATA_DIR` für den Datenordner beim Start. Die SQLite-Datenbank und die Schlüsseldateien liegen standardmäßig unter `/app/data`. Ihre Pfade lassen sich separat über `NODVARD_DECK_DATABASE_URL`, `NODVARD_DECK_MASTER_KEY_PATH`, `NODVARD_DECK_VAULT_KEYRING_PATH` und `NODVARD_DECK_JWT_SECRET_PATH` einstellen. Behalte beim Update die bisherigen Pfade und Einhängepunkte für Datenordner, Datenbank und Schlüssel bei.
- Prüfe bei eingeschränkten Konten das Recht, Server anzusehen. Updates einzelner Docker-Container erfordern die Freigabestufe „Hoch“ nur bei Datenspeichern, die Dock am Image- oder Dienstnamen erkennt.
- Führe den Einrichtungsbefehl auf dem Docker-Server erneut aus, wenn du konfigurierte Ports gestoppter Container sehen willst.
- Ändere die Neustart-Regel eines Stack-Containers auch in der Compose-Datei, damit sie bei einer Neuerstellung durch Compose erhalten bleibt.
