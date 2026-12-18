# Bot-Hosting abnehmen

Der aufrufbare Lauf liegt unter [tests/abnahme/bots.mjs](../../tests/abnahme/bots.mjs).
Er nutzt dieselben HTTP-Routen wie die Bot-Kachel, die Konsole, der Dateimanager und die Freigabe unter Aktionen.
Die Darstellung und die Bestätigungsdialoge im Browser werden damit nicht geprüft.
Der dokumentierte Teststand und das bisherige Ergebnis stehen im [Abnahmeprotokoll](belege/bots-hosting/protokoll.md).

## Wegwerf-Instanz vorbereiten

Benötigt werden Node.js ab 22, Git, Docker für Deck und ein eigener Linux-Testhost mit Docker und SFTP.
Beide Instanzen müssen während des Laufs erreichbar bleiben. Der Testhost darf keine anderen Bots enthalten.
Deck und Testhost werden nach der Abnahme verworfen.

1. Im zu prüfenden Checkout ein Image bauen und eine neue Deck-Instanz mit eigenem Datenspeicher starten:

   ```sh
   docker build -f deploy/Dockerfile --build-arg NODVARD_DECK_EXTENSIONS=gameserver -t deck-bots-abnahme:test .
   docker volume create deck-bots-abnahme-daten
   docker run -d --name deck-bots-abnahme --user 1000:1000 --read-only --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777 --cap-drop ALL --security-opt no-new-privileges -p 127.0.0.1:18058:8080 -v deck-bots-abnahme-daten:/app/data deck-bots-abnahme:test
   docker logs deck-bots-abnahme
   ```

2. `http://127.0.0.1:18058` öffnen, mit dem Einrichtungscode aus dem Container-Log einrichten und das Modul Gameserver aktivieren.
   Unter den Einstellungen für Autonomie den Modus „Vorschlagen“ wählen. Es darf keine Dauerfreigabe für die Bot-Aktionen geben.
   Das Testkonto braucht `hosts.read`, `hosts.execute`, `files.read`, `files.write`, `system.read` und
   `actions.approve:low`, `actions.approve:medium`, `actions.approve:high`. Das frisch angelegte Inhaberkonto hat diese Rechte.

3. Den Linux-Testhost in Deck mit dem Tag `bots` und einem normalen SSH-Benutzer eintragen.
   Der Benutzer braucht ein beschreibbares Heimverzeichnis, SFTP und Docker ohne sudo über die Gruppe `docker`.
   Kein root-Zugang und kein Modus „Nur bedienen“. Den SSH-Hostschlüssel über die normale Einrichtung bestätigen
   und die Verbindung prüfen. Auf der Bots-Seite muss der Host erscheinen und seine Prüfung bestehen.
   Die Host-ID steht in der Adresse seiner Detailseite.

4. Auf dem Testhost vorab `docker pull python:3.13-slim` ausführen und
   `docker image inspect python:3.13-slim --format '{{json .RepoDigests}}'` als Beleg sichern.
   Die vorhandene Vorlage `python` benötigt weder Dienstkonto noch Token oder Zusatzpakete.
   Ihr `main.py` schreibt `Hallo von deinem Bot` und bleibt anschließend aktiv.

5. Über `POST /api/v1/auth/login` mit `{"username":"…","password":"…","client_type":"cli"}` anmelden.
   `access_token` als `DECK_TOKEN` in die Umgebung des Testprozesses übernehmen.
   Bei aktivierter Zwei-Faktor-Anmeldung zuerst die Anmeldung über `/auth/mfa` abschließen.
   Zugangsdaten und Token gehören nicht ins Abnahmeprotokoll.

## Abnahmelauf starten

Aus der Repo-Wurzel, Beispiel für eine POSIX-Shell:

```sh
export DECK_URL=http://127.0.0.1:18058
export BOT_HOST_ID='<Host-ID aus Deck>'
export DECK_DISPOSABLE=1
export DECK_TEST_STAND="$(git rev-parse HEAD); $(docker inspect deck-bots-abnahme --format '{{.Image}}'); Python-Image: <Digest aus Schritt 4>"
node tests/abnahme/bots.mjs
```

`DECK_TOKEN` muss bereits gesetzt sein. In PowerShell dieselben Variablen mit `$env:NAME = 'Wert'` setzen.
`DECK_URL` braucht für entfernte Instanzen HTTPS. HTTP ist für Loopback-Adressen zulässig.
`DECK_TEST_STAND` benennt den tatsächlich gestarteten Deck-Commit, seine Image-ID und den Digest des Python-Images.
Der lokale Checkout allein belegt den Stand einer entfernten Instanz nicht.

Pro Lauf entsteht `tests/abnahme/belege/abnahme-<Kennung>.json`. Mit `BOT_TEST_REPORT` lässt sich ein anderer neuer Dateipfad wählen.
Vorhandene Protokolle werden nicht überschrieben. Das Protokoll enthält Deck-Adresse, Host-ID, Teststand,
Deck-Version, Build und Image, lokalen Commit, Änderungen im Checkout, Docker-Version, Aktionskennungen,
Status und geprüfte Konsolenzeilen.
Der Lauf endet bei Erfolg mit Exitcode 0, bei jedem Fehler einschließlich Aufräumfehler mit Exitcode 1.
Jede Anfrage, Statusabfrage und Aktion hat eine Frist von 180 Sekunden. Bei langsamen Downloads vorher das Image laden.

| Schritt | Prüfung |
|---|---|
| Anlegen | Ein eigener Name `abnahme-…`, Vorlage `python`, 512 MB, eine CPU, Autostart aus. Vorschlag prüfen und über `POST /actions/{id}/approve` freigeben. Auf `succeeded` und `result.success` warten. |
| Kachelstatus | Die Bots-Liste muss `ready` und `running`, passende Host-ID, eine gültige Startzeit sowie `pending=false` und `drifted=false` liefern. |
| Konsole | Den NDJSON-Strom der normalen Bot-Konsole öffnen und eine `line` mit `Hallo von deinem Bot` verlangen. Ein Hinweis oder Stromende genügt nicht. |
| Dateien | Quelle `gs-bots:<Host-ID>` öffnen, `/<Botname>/code/main.py` auflisten und herunterladen. Eine eindeutige Startzeile ergänzen, hochladen und den Download bytegenau vergleichen. |
| Stopp und Start | Beide Aktionen einzeln vorschlagen und freigeben. Erst `stopped`, danach `running` mit geänderter Startzeit und der neuen Startzeile in der Konsole verlangen. |
| Neustart | Eine zweite eindeutige Zeile über denselben Dateirundweg speichern. `restart` freigeben und eine erneut geänderte Startzeit sowie diese zweite Zeile verlangen. Alte Logzeilen können diesen Schritt nicht erfüllen. |
| Aufräumen | Offene eigene Vorschläge ablehnen oder laufende Aktionen abwarten. Bei verlorener Antwort den Vorschlag im Journal bis zur Frist anhand von Konto, Aufrufkennung, Host, Aktionsart und Botname wiederfinden. Den Bot mit seiner bestätigten Anlegekennung und `remove_data=true` über die normale Freigabe löschen. Die Bots-Liste und die Suche dürfen ihn danach nicht mehr liefern. |

Jede Freigabe prüft Konto, Aufrufkennung, Aktionsart, Botname und Hostbindung sowie nach Abschluss die Nutzerfreigabe.
Automatisch freigegebene Aktionen sind für diesen Lauf ein Fehler. Die Löschaktion entfernt Container, Bot-Netz,
Code, Daten und Bot-Metadaten. Bleibt ein Stoppvorschlag bis zur Frist unbestätigt, vermerkt das Protokoll eine Warnung
und der Lauf versucht weiterhin, den Testbot zu löschen. Bei einem unbestätigten Anlege- oder Löschvorschlag gilt das
Aufräumen als fehlgeschlagen.

Die Metadatensuche darf mit `missing_base_ok=true` bei fehlendem Basisordner eine leere Liste liefern. Nach einer
fehlgeschlagenen Anlegeaktion muss das Aktionsjournal zusätzlich den vollständigen Rückbau bestätigen.

## Abschluss

Das rohe JSON bleibt lokal und wird am Standardpfad von Git ignoriert. Für das Abnahmeprotokoll eine bereinigte
Kopie erstellen und das Deck-Image und den Python-Digest ergänzen. In der Kopie interne Adressen, Host-IDs und
andere private Angaben auch im Teststand, in Fehlermeldungen und in Konsolenzeilen ersetzen.
Erst ein erfolgreicher Lauf gegen die wirklichen Instanzen bestätigt die Abnahme des Bot-Hostings.
Ein grüner Selbsttest mit HTTP-Testdouble bestätigt die Fehlererkennung des Abnahmelaufs.

Nach jedem Instanzlauf auf dem Testhost zusätzlich prüfen:

```sh
docker ps -a --filter 'name=nodvard-bot-abnahme-'
docker network ls --filter 'name=nodvard-bot-abnahme-'
find "$HOME/nodvard-bots" -maxdepth 1 -name 'abnahme-*'
```

Es dürfen keine Testcontainer, Testnetze und Bot-Ordner übrig sein.
Bei `cleanup=fehlgeschlagen`, Verbindungsabbruch oder hartem Prozessabbruch das Ergebnis als fehlgeschlagen festhalten
und den ausschließlich dafür eingerichteten Testhost verwerfen. Danach die Deck-Wegwerf-Instanz entfernen:

```sh
docker rm -f deck-bots-abnahme
docker volume rm deck-bots-abnahme-daten
docker image rm deck-bots-abnahme:test
```

Damit verschwinden auch Testkonto, SSH-Zugang, Journal und der für Bots angelegte Tresor-Schlüssel.
Den Linux-Testhost samt Datenträger anschließend löschen oder auf seinen leeren Ausgangsstand zurücksetzen.

## Selbsttests

```sh
node --test tests/abnahme/bots.test.mjs
```

Die Selbsttests laufen auch in der CI. Sie prüfen den vollständigen HTTP-Ablauf und Gegenproben für fehlenden Start,
fehlendes oder hängendes Log, abweichende Dateien, falsche Statuswerte, wirkungslose Neustarts,
fehlerhafte Freigaben und fehlgeschlagenes Aufräumen. Sie benötigen keine Deck-Instanz und keinen Docker-Zugang.
