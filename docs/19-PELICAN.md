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
Bei einem Reverse-Proxy trägst Du dessen Netz als vertrauenswürdigen Proxy ein. Sichere Cookies aktivierst Du nur für
einen ausschließlich per HTTPS erreichbaren Server.

## Aktualisieren und Grenzen

Baue für ein Update ein Zusatz-Abbild auf einer neuen festen Deck-Version, ändere das Abbild im Egg und lasse Pelican
den Server neu erstellen. Sichere vorher `/home/container`. Der eingebaute Update-Helfer funktioniert in Pelican nicht.
Docker-Funktionen funktionieren ebenfalls nicht ohne Zugriff auf eine Docker Engine.

Deck muss die verwalteten fremden Server von Wings aus per SSH erreichen können. Dafür sind passende Netzregeln und
erreichbare SSH-Ports nötig.

Nodvard Deck steht unter der PolyForm Noncommercial License 1.0.0 und sein Quelltext ist einsehbar. Das Anbieten eines
gehosteten Dienstes braucht eine Vereinbarung mit Nodvard.
