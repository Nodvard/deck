# Deck auf einem Pelican Panel

Das Zusatz-Abbild passt das offizielle Deck-Abbild an Pelican an. Es läuft ohne root, nutzt nur den zugewiesenen Port
für Oberfläche, API und WebSocket und speichert dauerhaft unter `/home/container/data`. Der getrennte Datenordner hält
Anwendungsdaten von Dateien getrennt, die ein Nutzer über Pelicans Dateiverwaltung ablegt. Außerhalb von
`/home/container` schreibt Deck nur vorübergehend nach `/tmp`. Das Wurzel-Dateisystem kann schreibgeschützt sein.

## Abbild bauen und Egg importieren

1. Baue das Abbild im Repository-Root und lege es in der Registry des Panels ab:
   `docker build -f deploy/pelican/Dockerfile -t registry.example/nodvard-deck-pelican:0.14.3 .`
2. Passe in `deploy/pelican/egg-nodvard-deck.json` nur den Registry-Namen an und importiere die Datei unter
   **Verwaltung > Eggs > Importieren**.
3. Erstelle einen Server mit genau einer TCP-Zuweisung. `SERVER_PORT` kommt von Pelican. Deck braucht keinen zweiten
   Port und setzt 8080 nicht voraus.
4. Starte den Server. Öffne die zugewiesene Adresse und gib den `Einrichtungscode` aus der Konsole in den Assistenten ein.

Das Egg folgt dem Format des [offiziellen generischen Python-Eggs](https://github.com/pelican-eggs/generic/blob/main/python/egg-pterodactyl-python-generic.json).
Beim Stoppen und Neustarten im Panel sendet Wings über den [Stop-Wert `^C`](https://pelican.dev/docs/eggs/creating-a-custom-egg/#stop-command) SIGINT, damit Deck sauber herunterfährt.

Das Feld **Vertrauenswürdige Proxys** im Pelican-Panel ist standardmäßig leer. Die in Deck gespeicherte Liste gilt dann,
sofern keine andere Proxy-Umgebungsvariable greift. Deck 0.14.3 berücksichtigt auch den alten Namen `LATTICE_TRUSTED_PROXIES`.

Wenn Du einen Reverse-Proxy nutzt, trag die IP-Adresse ein, von der aus er den Deck-Container tatsächlich erreicht.
Bei einem Proxy auf demselben Wings-Server kann das die Adresse des Docker-Gateways sein, zum Beispiel `172.18.0.1`.
Vertraue der Gateway-Adresse nur, wenn darüber ausschließlich Dein Proxy auf Deck zugreift. Der erste Proxy muss
`X-Forwarded-For` mit der IP-Adresse des Clients und `X-Forwarded-Proto` mit dem Protokoll der Client-Verbindung
überschreiben. Hinweise zur Weitergabe dieser Header in Proxy-Ketten stehen im
[Sicherheitsabschnitt der Reverse-Proxy-Anleitung](12-REVERSE-PROXY.md#6-sicherheit-was-du-beachten-solltest).

Ein Eintrag im Panel hat Vorrang und sperrt die Bearbeitung der Liste in Deck. Um die Liste wieder in Deck zu ändern,
leere das Feld, entferne weitere Vorgaben für die Proxy-Liste aus der Umgebung und gegebenenfalls aus `.env` und starte
den Server neu. Sichere Cookies aktivierst Du nur für einen ausschließlich per HTTPS erreichbaren Server.

## Aktualisieren und Grenzen

Baue für ein Update ein Zusatz-Abbild auf einer neuen festen Deck-Version, ändere das Abbild im Egg und lasse Pelican
den Server neu erstellen. Sichere vorher `/home/container`. Der eingebaute Update-Helfer funktioniert in Pelican nicht.
Docker-Funktionen funktionieren ebenfalls nicht ohne Zugriff auf eine Docker Engine.

Deck muss die verwalteten fremden Server von Wings aus per SSH erreichen können. Dafür sind passende Netzregeln und
erreichbare SSH-Ports nötig.

Nodvard Deck steht unter der PolyForm Noncommercial License 1.0.0 und sein Quelltext ist einsehbar. Das Anbieten eines
gehosteten Dienstes braucht eine Vereinbarung mit Nodvard.
