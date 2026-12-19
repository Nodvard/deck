# Deck auf einem Pelican Panel

Das Zusatz-Abbild passt das Deck-Abbild an Pelican an. Es läuft ohne root, nutzt nur den zugewiesenen Port
für Oberfläche, API und WebSocket und speichert dauerhaft unter `/home/container/data`. Der getrennte Datenordner hält
Anwendungsdaten von Dateien getrennt, die ein Nutzer über Pelicans Dateiverwaltung ablegt. Außerhalb von
`/home/container` schreibt Deck nur vorübergehend nach `/tmp`. Das Wurzel-Dateisystem kann schreibgeschützt sein.

## Egg importieren

Das Egg nutzt das veröffentlichte Abbild `ghcr.io/nodvard/deck-pelican`. Ein eigenes Abbild brauchst du nur, wenn du
Deck selbst bauen willst, siehe [Eigenes Abbild bauen](#eigenes-abbild-bauen).

1. Importiere `deploy/pelican/egg-nodvard-deck.json` unter **Verwaltung > Eggs > Importieren**.
2. Wähle das offizielle Abbild `ghcr.io/nodvard/deck-pelican:stable`. Eine feste Version ist ebenfalls wählbar.
3. Erstelle einen Server mit genau einer TCP-Zuweisung. `SERVER_PORT` kommt von Pelican. Deck braucht keinen zweiten
   Port und setzt 8080 nicht voraus.

### Einrichtungscode

4. Starte den Server. Öffne die zugewiesene Adresse und gib den `Einrichtungscode` aus der Serverkonsole ein.
   Nur wenn Deck den Code automatisch erzeugt und du den Standard-Datenordner nutzt, findest du ihn vor dem ersten
   Konto auch im Dateimanager unter `data/setup_code.txt`. Bei einem anderen `NODVARD_DECK_DATA_DIR` liegt die Datei dort.
   Bei einem gültigen `NODVARD_DECK_SETUP_CODE` schreibt Deck keine Datei. Eine ältere Datei kann noch den vorherigen
   Code enthalten. Maßgeblich ist die Konsole beim letzten Start.

## Betrieb im Panel

Das Egg folgt dem Format des [offiziellen generischen Python-Eggs](https://github.com/pelican-eggs/generic/blob/main/python/egg-pterodactyl-python-generic.json).
Beim Stoppen und Neustarten im Panel sendet Wings über den [Stop-Wert `^C`](https://pelican.dev/docs/eggs/creating-a-custom-egg/#stop-command) SIGINT, damit Deck sauber herunterfährt.

Das Feld **Vertrauenswürdige Proxys** im Pelican-Panel ist standardmäßig leer. Die in Deck gespeicherte Liste gilt dann,
sofern keine andere Proxy-Umgebungsvariable greift. War nur `LATTICE_TRUSTED_PROXIES` wirksam, übernimm diese
Liste vor dem Start ins Feld. Behalte einen bereits wirksamen Panel-Eintrag bei und entferne die alte Variable.
Mit der alten Vorgabe allein startet Deck nicht.

Wenn Du einen Reverse-Proxy nutzt, trag die IP-Adresse ein, von der aus er den Deck-Container tatsächlich erreicht.
Bei einem Proxy auf demselben Wings-Server kann das die Adresse des Docker-Gateways sein, zum Beispiel `172.18.0.1`.
Vertraue der Gateway-Adresse nur, wenn darüber ausschließlich Dein Proxy auf Deck zugreift. Der erste Proxy muss
`X-Forwarded-For` mit der IP-Adresse des Clients und `X-Forwarded-Proto` mit dem Protokoll der Client-Verbindung
überschreiben. Hinweise zur Weitergabe dieser Header in Proxy-Ketten stehen im
[Sicherheitsabschnitt der Reverse-Proxy-Anleitung](12-REVERSE-PROXY.md#6-sicherheit-was-du-beachten-solltest).

Ein Eintrag im Panel hat Vorrang und sperrt die Bearbeitung der Liste in Deck. Um die Liste wieder in Deck zu ändern,
leere das Feld, entferne weitere Vorgaben für die Proxy-Liste aus der Umgebung und gegebenenfalls aus `.env` und starte
den Server neu. Sichere Cookies aktivierst Du nur für einen ausschließlich per HTTPS erreichbaren Server.

### Eigenes Abbild bauen

Das Pelican-Abbild wird mit jedem Release für amd64 und arm64 aus dem Digest des Deck-Abbilds gebaut. Für einen
eigenen Bau baust du im Hauptverzeichnis derselben Quellversion zuerst Deck und dann das Pelican-Abbild auf dieser
lokalen Basis. Ersetze `registry.example` durch deine Registry:

```sh
docker build -f deploy/Dockerfile -t nodvard-deck:pelican-base .
docker build -f deploy/pelican/Dockerfile --build-arg BASIS=nodvard-deck:pelican-base -t registry.example/nodvard-deck-pelican:0.16.1 .
```

Lade das Abbild mit `docker push` in die Registry des Panels hoch, trage Name und Tag im Egg ein und importiere es.
Gib einem weiteren Bau desselben Stands einen eigenen Tag, etwa mit einem Zusatz wie `-build2`. Für ein Update
baust du beide Abbilder aus der neuen Version und trägst das neue Abbild im Panel ein.

## Updates

Unter **Einstellungen > System > Updates** zeigt Deck die laufende und die verfügbare stabile Version. Das Tag
`:stable` wandert erst nach der signierten Freigabe mit der höchsten fertigen Version, nie mit Vorabversionen oder
einem Patch für eine ältere Reihe. `:<version>` und `:<major>.<minor>` bleiben verfügbar. Ein vorhandener Server
übernimmt Änderungen am Egg nicht automatisch.

Der Inhaber (Owner) hinterlegt unter **Pelican-Zugang hinterlegen** die HTTPS-Adresse des Panels ohne Pfad und einen
Client-API-Schlüssel aus seinem Pelican-Konto. Das Konto muss diesen Server sehen und `control.restart` ausführen
dürfen. Ein Application-API-Schlüssel passt nicht. Deck speichert den Schlüssel verschlüsselt im Tresor und gibt
ihn nie zurück. Ersetzen und Aktualisieren verlangen wie normale Deck-Updates das Anmeldepasswort und bei
eingerichteter Zwei-Faktor-Anmeldung einen aktuellen Code. Den Schlüssel kann nur der Inhaber hier ersetzen.

1. Suche in Deck nach Updates. Deck zeigt die vollständige Abbild-Referenz der signierten Freigabe für `:stable` an.
2. Trage diese Referenz mit `@sha256:…` als Abbild für den Server im Panel ein. Falls das Panel die Auswahl auf
   Egg-Abbilder beschränkt, fügt ein Panel-Admin die Referenz zuerst im Egg hinzu.
3. Sichere `/home/container` und klicke in Deck auf **Jetzt aktualisieren**. Ohne Schlüssel kannst Du den Server im
   Panel neu starten.

Deck prüft die aktuelle Freigabe und liest über `GET /api/client/servers/{uuid}` die Serverzuordnung und das
gewählte Abbild. Nur mit der freigegebenen Digest-Referenz fordert es über `POST /api/client/servers/{uuid}/power`
und `{"signal":"restart"}` einen Neustart an. Die UUID kommt von
`P_SERVER_UUID`, die Pelican-Erkennung zusätzlich vom Entrypoint. Panel-Anfragen folgen keinen Weiterleitungen,
verwenden keine Umgebungs-Proxys und haben jeweils zehn Sekunden Zeit. Der Docker-Update-Helfer wird unter Pelican
nicht benötigt.

Wings entfernt vor dem Start den alten Container und erstellt ihn neu, siehe
[`OnBeforeStart`](https://github.com/pelican-dev/wings/blob/main/environment/docker/power.go).
[`Create` und `ensureImageExists`](https://github.com/pelican-dev/wings/blob/main/environment/docker/container.go)
ziehen dabei das Abbild erneut. Schlägt das Ziehen fehl, kann Wings auf das lokale Abbild zurückfallen. Deck
protokolliert deshalb erst nach dem nächsten Start Erfolg, wenn genau die angeforderte Version läuft. Andernfalls
zeigt es die tatsächlich laufende Version und einen Fehler. Bleibt der Neustart aus, erscheint nach 30 Minuten ein
Fehler mit Verweis auf das Panel.

Lehnt das Panel den Neustart ab (`400`, `401`, `403`, `404`, `409`, `422` oder `429`), verwirft Deck den Auftrag
sofort. Das gilt auch, wenn keine Verbindung zum Panel zustande kommt; ein neuer Versuch geht dann gleich. Bei
jeder anderen Antwort, etwa `502` oder `504` von einem Proxy vor dem Panel, bei einem Zeitlimit und bei einer
Verbindung, die nach dem Senden abbricht, verfolgt Deck ihn weiter, weil der Neustart trotzdem laufen kann. Prüfe
den Server dann im Panel.

Wings verwendet beim Neustart das im Panel hinterlegte Abbild. Lass die Digest-Referenz bis zum Abschluss
eingetragen. Im echten Panel sind der Wechsel auf eine neue Digest-Referenz, der Rückfall bei Registry-Ausfall
und die Anzeige nach einem abgelehnten Neustart noch zu prüfen.

### Alte Einstellungen übernehmen

Prüfe vor dem Update von Deck 0.14.3 die Prozessumgebung und die `.env`. Behalte für **Sichere Cookies** (`1` für ein,
`0` für aus) und **Vertrauenswürdige Proxys** den bisher wirksamen Wert bei. In Deck 0.14.3 hatte die Prozessumgebung
Vorrang vor der `.env`. Waren in derselben Quelle beide Werte gesetzt, galt der Wert unter `NODVARD_DECK_…`.
War der Wert unter `NODVARD_DECK_…` leer, galt der alte Wert aus derselben Quelle. Übernimm ihn dann ins Panel.
Ein leeres Panel-Feld überschreibt keine bestehende Vorgabe.
Übernimm einen alten Wert nur dann ins Panel, wenn er tatsächlich galt. Entferne danach `LATTICE_COOKIE_SECURE`
und `LATTICE_TRUSTED_PROXIES` aus beiden Quellen. Weitere alte Namen findest du in den
[Hinweisen zum Update auf 0.15.0](release-notes/0.15.0.md#alte-einstellungen-umbenennen).

Beispiele für widersprüchliche Werte in derselben Quelle

| Panel-Feld | Neuer Name | Alter Name | Im Panel behalten |
| --- | --- | --- | --- |
| **Sichere Cookies** | `NODVARD_DECK_COOKIE_SECURE=1` | `LATTICE_COOKIE_SECURE=0` | `1` |
| **Vertrauenswürdige Proxys** | `NODVARD_DECK_TRUSTED_PROXIES=192.0.2.10` | `LATTICE_TRUSTED_PROXIES=192.0.2.0/24` | `192.0.2.10` |

Für die automatische Erkennung lass **Sichere Cookies** leer und entferne die Cookie-Vorgaben aus der Umgebung
und der `.env`. Bleibt nur die alte Cookie-Vorgabe gesetzt, startet Deck im Notfallmodus.

### Freigabe beim Release

Das Pelican-Abbild hat einen eigenen Digest und braucht eine eigene Freigabe mit denselben vertrauenswürdigen
Release-Schlüsseln. Nach dem Releasebau signiert der Herausgeber zusätzlich:

```sh
python scripts/release_grant.py sign v<VERSION> --pelican --key <current.pem> --expect-digest sha256:<DIGEST> --verify-attestation --upload
```

Der Digest kommt aus dem Job `pelican-image`. Am Deck-Release liegen danach `freigabe-pelican.json` und
`freigabe-pelican.json.sig`; die normale `freigabe.json` bleibt getrennt. Auch diese neue Freigabe gilt höchstens
90 Tage. Ohne gültige Freigabe bleibt das Update sichtbar, der Neustartknopf bleibt gesperrt.

Veröffentliche den Release mit beiden Dateien. Setze anschließend `:stable` vom Release-Rechner aus:

```sh
python scripts/release_grant.py promote-pelican v<VERSION> --grant-dir .
```

Der Befehl prüft die lokale und die öffentlich abrufbare Freigabe für denselben Digest. Ein höheres gebautes und
öffentlich freigegebenes Abbild hat Vorrang. Die bestehende `:stable`-Version kann nur gleich bleiben oder steigen.
Führe alle Freigaben vom selben Release-Rechner aus. Dort laufen Aufrufe auch über verschiedene Benutzerkonten
hinweg nacheinander. Docker Buildx und Schreibzugriff auf ghcr.io sind nötig. Bei einem Fehler kannst du den Befehl
mit gültiger Freigabe erneut ausführen.

Öffentliche Release-Schlüssel werden nur in `deploy/updater/nodvard_deck_updater/trust.py` gepflegt. Nach einem
Schlüsselwechsel erzeugt `python scripts/release_grant.py sync-keys` die Backend-Datei `release_keys.py` daraus neu.
Ein Test vergleicht die Schlüssel des Backends mit `trust.py`.

## Grenzen

Docker-Funktionen brauchen Zugriff auf eine Docker Engine.

Deck muss die verwalteten fremden Server von Wings aus per SSH erreichen können. Dafür sind passende Netzregeln und
erreichbare SSH-Ports nötig.

Nodvard Deck steht unter der PolyForm Noncommercial License 1.0.0 und sein Quelltext ist einsehbar. Das Anbieten eines
gehosteten Dienstes braucht eine Vereinbarung mit Nodvard.
