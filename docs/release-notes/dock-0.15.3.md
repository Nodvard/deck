# Nodvard Dock 0.15.3

2026-12-14

## Behoben

- Bei schmaleren Fenstern zeigt die Container-Liste Karten mit allen Werten und Aktionen. Die Karten lassen sich sortieren und zeigen den Stand von Image-Updates auch ohne Prüfergebnis. In der breiten Tabelle liegen die Aktionen in einer Zeile mit einem Menü für seltenere Schritte.
- Die Pfeile der Einstellungsleiste liegen neben den Reitern und verschwinden, sobald alle Reiter Platz haben. Statusabzeichen im Protokoll brechen nicht mehr mitten im Wort um.
- Beim direkten Einspielen zeigt Deck vor der Freigabe die vollständige Git-Quelle und alle gespeicherten Risikohinweise. Die Freigabe ist auch bei Vollautonomie nötig. Die Hinweise nennen jeden absoluten Pfad zu einer Umgebungsdatei nur einmal pro Dienst, auch im Stack-Ordner. Doppelpunkte und Kommas in lokalen Pfaden bleiben erkennbar. Lange Folgen gleicher Leerzeichen oder Tabulatoren zeigt Deck mit ihrer Anzahl an.
- Der Einrichtungsbefehl verwendet kurze Zeilen, damit er sich auch in Proxmox-Webkonsolen und PuTTY vollständig einfügen lässt (#23).
- Die native Installation zeigt bei lokalem Zugriff auch für die Notseite den nötigen SSH-Tunnel an.
- Die Wartezeit von zehn Minuten gilt ab dem Beginn des Downloads und beginnt beim Wechsel der Version erneut. Bei einem Schreibfehler vor dem Download wird keine Wartezeit ausgelöst. Während der Wartezeit meldet das Dashboard bei Update und Rückweg, wie lange du noch warten musst.

## Sicherheit

- Die Anmeldebremse schützt ihre internen Kennungen für Benutzernamen und die Zwei-Faktor-Anmeldung mit Schlüsseln, die bei jedem Neustart neu erzeugt werden.
- Die native Installation ist standardmäßig nur auf dem Server erreichbar und gibt den passenden SSH-Tunnel-Befehl für IPv4 und IPv6 aus. Wer alle Netzwerkschnittstellen ausdrücklich öffnet, erhält einen Firewall-Hinweis.
- Beim Einspielen aus Git bleiben die Sicherheitswarnungen vollständig. Werden sie zu lang, bricht Deck die Erstellung des Vorschlags bereits beim Sammeln der Hinweise mit einer Begründung ab. Das Update bereinigt alte Freigabetexte und gespeicherte Risikohinweise im Aktionsjournal sowie Freigabetexte im Protokoll, auch bei abgeschlossenen Aktionen. Offene Vorschläge müssen erneut erstellt werden.
- Adressen für Docker-Builds erscheinen in Sicherheitswarnungen ohne Zugangsdaten, URL-Parameter und Fragmente. Das gilt auch für die SSH-Kurzform in Compose-Variablen. In lokalen Pfadvorlagen blendet Deck eingebettete Adressen aus. Bei mehrdeutigen Vorlagen erscheint ein allgemeiner Adresshinweis.
- Module können durch ein Ereignis keine Serverfreigabe einer anderen laufenden Aktion mehr mitbenutzen.
- Module brauchen ein Recht, um Ereignisse unter fremden Modulnamen zu senden. Kernereignisse darf nur der Kern senden. Jeder Ereignis-Handler erhält eine eigene Kopie. Bestehende Abos funktionieren beim Update weiter. Sobald ein Modul Abo-Rechte angibt, gelten diese für alle fremden Ereignisse.
