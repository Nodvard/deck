# Fehlersuche

Nodvard Deck steht unter der Lizenz PolyForm Noncommercial: Quelltext einsehbar, kostenlos für den privaten Gebrauch. Nachfolgend sind 34 häufige Probleme bei Erst-Einrichtung und laufendem Betrieb mit Symptom, Ursache und Lösung zusammengefasst.

## 1. Einrichtungscode nicht gefunden
* **Symptom:** Beim ersten Aufruf des Einrichtungsassistenten unter `/setup` wird ein Einrichtungscode verlangt, der auf der Weboberfläche nirgends angezeigt wird.
* **Ursache:** Nodvard Deck erzeugt diesen Code beim allerersten Start zufällig und schreibt ihn ausschließlich in das Protokoll des Containers.
* **Lösung:** Lies den Code im Terminal mit `docker compose logs nodvard-deck` oder in der Log-Ansicht deiner Container-Oberfläche aus dem dort sichtbaren Rahmen ab.

## 2. Port 8080 belegt
* **Symptom:** Der Start des Containers bricht mit dem Fehler `port is already allocated` oder `address already in use` ab.
* **Ursache:** Ein anderer Dienst auf dem Hostsystem belegt bereits Port 8080, wie es beispielsweise bei der Weboberfläche eines QNAP-NAS der Fall ist.
* **Lösung:** Lege eine Datei `.env` mit dem Eintrag `NODVARD_DECK_PORT=8081` an oder passe die Portweiterleitung in deiner Compose-Datei auf `8081:8080` an.

## 3. SSH-Schlüssel abgelehnt
* **Symptom:** Die Verbindungsprüfung auf der Server-Seite scheitert bei der Authentifizierung mit der Meldung, dass der Server den Schlüssel nicht akzeptiert hat.
* **Ursache:** Der öffentliche Schlüssel fehlt in der Datei `~/.ssh/authorized_keys` des Zielkontos, oder ein kleinerer SSH-Server wie Dropbear benötigt angepasste Optionen statt der Standardparameter.
* **Lösung:** Führe den generierten Einrichtungsbefehl aus den Server-Einstellungen einmal direkt auf dem Zielsystem aus, damit Benutzer und Schlüsseldatei passend eingerichtet werden.

## 4. Fehlende Root-Rechte / sudo-Regel fehlt
* **Symptom:** Administrationsaufgaben wie Quarantäne, Dienst-Neustarts oder Systemupdates brechen mit dem Hinweis auf fehlende Root-Rechte und eine Passwortabfrage von sudo ab.
* **Ursache:** Nodvard Deck meldet sich auf dem Zielsystem nicht als `root` an und für den verwendeten SSH-Benutzer existiert noch keine passwortlose sudo-Regel für die Hilfsskripte.
* **Lösung:** Führe den Einrichtungsbefehl unter Server & Zugänge mit gesetztem Haken für Root-Rechte ohne Passwort erneut aus, um die passenden sudoers-Dateien mit Prüfsummen zu hinterlegen.

## 5. Docker-Socket / Gruppe docker fehlt
* **Symptom:** Das Docker-Modul kann Container auf einem Zielhost nicht auslesen oder bedienen, obwohl die Markierung `docker` am Server hinterlegt ist.
* **Ursache:** Der konfigurierte Benutzer gehört auf dem Zielsystem nicht zur Gruppe `docker`, oder bei Betrieb in einem Proxmox-LXC-Container fehlen die erforderlichen Features für Nesting und keyctl.
* **Lösung:** Wiederhole den Einrichtungsbefehl mit aktiviertem Haken für die Gruppe docker oder aktiviere in den Proxmox-Optionen des LXC-Containers die Merkmale `nesting=1` und `keyctl=1`.

## 6. Helfer veraltet nach Update
* **Symptom:** Unter Einstellungen → System → Updates steht der Update-Helfer auf `nicht bereit` oder die Server-Prüfung markiert Hilfsskripte gelb als veraltet.
* **Ursache:** Eine neu eingespielte Version von Nodvard Deck erwartet aktualisierte Hilfsskripte mit neuen Prüfsummen oder einen erneuerten Stand des Update-Helfer-Dienstes.
* **Lösung:** Aktualisiere den Container des Update-Helfers in deiner Compose-Datei und führe den Einrichtungsbefehl auf den gemeldeten Zielservern noch einmal aus.

## 7. Proxmox-Token abgelehnt oder Rechte fehlen
* **Symptom:** Die Proxmox-Erweiterung meldet `HTTP 401: Proxmox hat den Zugang abgelehnt` oder `HTTP 403: Dem Token fehlt ein Recht für diese Abfrage`.
* **Ursache:** Token-ID oder Geheimnis wurden fehlerhaft eingetragen, oder der zugehörigen Rolle fehlen Leserechte wie `VM.Audit` für die Abfrage von Gästen.
* **Lösung:** Trage das Token-Geheimnis in den Moduleinstellungen neu ein und stelle sicher, dass die Rolle in Proxmox alle notwendigen Berechtigungen auf dem Cluster-Pfad besitzt.

## 8. Zeitzone verstellt
* **Symptom:** Geplante Vorgänge wie das Morgen-Briefing, Bereinigungen oder Wartungsfenster werden zu unerwarteten Uhrzeiten ausgeführt.
* **Ursache:** Beim Einrichten wurde die Zeitzonenauswahl übersprungen oder eine vom Standort abweichende Region gespeichert.
* **Lösung:** Öffne die Seite Einstellungen → System, wähle dort deine tatsächliche Region aus der Zeitzonenliste und speichere die Anpassung ab.

## 9. Proxy davor / Warnbalken und Umleitungen
* **Symptom:** Das Dashboard zeigt dauerhaft einen Warnbalken zur unverschlüsselten Verbindung an oder externe Abfragen scheitern mit dem Hinweis auf eine Weiterleitung.
* **Ursache:** Ein vorgeschalteter Reverse-Proxy reicht HTTPS-Header nicht durch oder leitet HTTP-Anfragen weiter, denen Nodvard Deck aus Sicherheitsgründen nicht folgt.
* **Lösung:** Trage die IP-Adresse deines Proxys unter Einstellungen → System → Vertrauenswürdiger Proxy ein und verwende in allen Moduleinstellungen direkt die finale HTTPS-Adresse.

## 10. Handy-App / Push-Nachrichten (ntfy)
* **Symptom:** Auf dem Smartphone treffen trotz eingetragener ntfy-Konfiguration keine Benachrichtigungen über den Systemzustand oder Lageberichte ein.
* **Ursache:** Der in der ntfy-App abonnierte Kanalname stimmt nicht mit den Einstellungen überein, oder die Mindest-Stufe filtert einfache Info-Nachrichten heraus.
* **Lösung:** Scanne den QR-Code aus den Moduleinstellungen direkt mit der Kamera deines Handys und überprüfe den Empfang mit dem Knopf zur Testnachricht.

## 11. Server-Schlüssel unbestätigt oder geändert
* **Symptom:** Die SSH-Verbindung zu einem Server stoppt mit dem Hinweis, dass der Server-Schlüssel noch nicht bestätigt wurde oder sich geändert hat.
* **Ursache:** Die Sicherheitsfunktion zur Schlüsselprüfung fordert eine Bestätigung des Fingerabdrucks ein, oder der Zielrechner wurde neu installiert und liefert neue Host-Keys.
* **Lösung:** Prüfe den neuen Fingerabdruck unabhängig (zum Beispiel direkt an der Konsole des Servers). Vergiss danach unter „Server-Schlüssel“ den alten Schlüssel des Servers, klicke dann auf Verbindung prüfen und bestätige den neuen Schlüssel. Solange der alte Schlüssel gespeichert ist, lässt sich der neue nicht bestätigen.

## 12. Ausgesperrt / Passwort oder 2FA verloren
* **Symptom:** Der Zugang zum Inhaber-Konto ist blockiert, weil das Passwort vergessen wurde und keine funktionierenden Authenticator-Codes vorliegen.
* **Ursache:** Die Anmeldedaten sowie die zehnstelligen Notfall-Wiederherstellungscodes sind verloren gegangen.
* **Lösung:** Im Ordner mit der Compose-Datei auf dem Docker-Host: `docker compose exec nodvard-deck python -m nodvard_deck.admin list-users` zeigt die Benutzernamen; dann `docker compose exec nodvard-deck python -m nodvard_deck.admin reset-password <benutzername>` oder `docker compose exec nodvard-deck python -m nodvard_deck.admin disable-2fa <benutzername>`. Die Befehle laufen im Container, nicht auf dem Host.

## 13. Notseite aktiv / Dashboard startet nicht
* **Symptom:** Der Webbrowser zeigt nach einem Update statt der regulären Oberfläche eine Notseite mit Fehlerstatus 503 an.
* **Ursache:** Ein Datenbankumbau ist fehlgeschlagen, auf dem Datenträger war kein Platz für die automatische Sicherheitskopie, oder die Daten stammen aus einer neueren Version.
* **Lösung:** Lies den Notfallcode aus dem Containerprotokoll ab und melde dich damit auf der Notseite an. Bei Platzmangel: Platz schaffen und „Neu versuchen“. Bei einer fehlgeschlagenen Migration: die vorherige Image-Version starten (Tag in der Compose-Datei zurücksetzen, `docker compose up -d`). Den Knopf „Stand vor dem Update wiederherstellen“ gibt es nur, wenn die Daten von einer neueren Version stammen und eine Rückweg-Kopie vorliegt.

## 14. Dateirechte auf NAS / `/app/data` fehlerhaft
* **Symptom:** Der Container verharrt im Fehlerzustand und meldet im Log, dass sich die Besitzrechte an `/app/data` nicht setzen ließen.
* **Ursache:** Ein eingebundener Ordner auf einer NAS-Freigabe oder einem Netzlaufwerk verweigert dem Container-Benutzer mit der UID 1000 die erforderlichen Schreibrechte.
* **Lösung:** Nutze vorzugsweise das Standard-Volume `nodvard-deck-data` oder passe die Zugriffsrechte des Host-Verzeichnisses für den Benutzer 1000 an.

## 15. Server nicht erreichbar / Verbindungsabbruch
* **Symptom:** Terminal, Dateiansicht und Überwachung melden eine Zeitüberschreitung, einen Verbindungsabbruch oder dass kein Weg zum Server existiert.
* **Ursache:** Das Zielgerät ist ausgeschaltet, eine Firewall blockiert den konfigurierten SSH-Port, oder die eingetragene Netzwerkadresse ist falsch geschrieben.
* **Lösung:** Kontrolliere die IP-Adresse unter Server & Zugänge und stelle sicher, dass der Zielhost erreichbar ist sowie Verbindungen auf Port 22 annimmt.

## 16. Proxmox-Zertifikat nicht akzeptiert
* **Symptom:** Der Verbindungsaufbau zu Proxmox bricht mit dem Hinweis ab, dass das Zertifikat nicht akzeptiert wird oder der Server ein anderes Zertifikat zeigt.
* **Ursache:** Proxmox nutzt standardmäßig ein selbstsigniertes SSL-Zertifikat, dessen Fingerabdruck in Nodvard Deck noch nicht explizit bestätigt wurde.
* **Lösung:** Öffne in der Proxmox-Erweiterung den Reiter für Verbindungen, wähle den Menüpunkt Zertifikat und bestätige dort den angezeigten Fingerabdruck.

## 17. Zu viele Fehlversuche / Rate-Limit greift
* **Symptom:** Die Anmeldung oder Code-Eingabe wird blockiert mit dem Hinweis, dass zu viele Versuche stattfanden oder viele Anmeldungen gleichzeitig laufen.
* **Ursache:** Ein interner Schutzmechanismus sperrt Konten und IP-Adressen nach wiederholten Fehleingaben temporär gegen Brute-Force-Angriffe.
* **Lösung:** Warte die angezeigte Wartezeit ab, bevor du die Eingabe wiederholst. Nach vielen falschen Codes innerhalb von 24 Stunden greift zusätzlich eine Tagessperre, dann hilft auch ein richtiger App-Code erst am nächsten Tag. Mit einem Wiederherstellungscode kommst du trotzdem hinein.

## 18. Sicherung einspielen scheitert oder Container bleibt aus
* **Symptom:** Nach dem Einspielen einer Sicherungsdatei bleibt der Container gestoppt oder das Wiederherstellen bricht mit einer Fehlermeldung ab.
* **Ursache:** Dem Container fehlt eine automatische Neustart-Richtlinie in Docker, oder die Sicherung wurde mit einer neueren Programmversion erstellt und ist inkompatibel.
* **Lösung:** Starte den Container auf dem Host manuell über deine Compose-Umgebung und stelle sicher, dass das aktuelle Image mindestens den Stand der Sicherungsdatei aufweist.

## 19. Updates durch Phasing oder apt-hold zurückgehalten
* **Symptom:** In der Update-Übersicht von Nodvard Shield stehen Pakete dauerhaft als verzögert oder zurückgehalten und lassen sich nicht einspielen.
* **Ursache:** Drei verschiedene Fälle: Ubuntu verteilt manche Pakete schrittweise per Phasing; apt hält Pakete zurück, weil die Aktualisierung andere Pakete entfernen oder neu installieren müsste; oder ein Paket ist mit `apt-mark hold` ausdrücklich gesperrt.
* **Lösung:** Phasing: abwarten. Zurückgehaltene Abhängigkeiten: auf dem Server `sudo apt full-upgrade` ausführen und die angezeigten Änderungen prüfen. Ausdrückliche Sperre: `apt-mark showhold` zeigt sie; ist sie unbeabsichtigt, hebt `sudo apt-mark unhold <Paketname>` sie auf. Ein `full-upgrade` löst eine solche Sperre nicht.

## 20. Image-Updates: Docker-CLI liest keine OCI-Manifeste
* **Symptom:** Beim Prüfen oder Einspielen eines Image-Updates meldet Deck ein nicht unterstütztes OCI-Manifest.
* **Ursache:** Docker auf dem Server, die Registry oder ein Registry-Mirror kann das Format ablehnen.
* **Lösung:** Prüfe, ob die Registry und ein verwendeter Mirror das Format unterstützen. Aktualisiere bei Bedarf Docker und versuche es erneut. Für die Update-Suche kann auch ein aktuelles Docker-Buildx-Plugin helfen.

## 21. NPMplus-Anmeldung scheitert oder zeigt Wartezeit
* **Symptom:** Beim Einrichten oder bei „Verbindung testen“ für NPMplus meldet Nodvard Deck eine HTTPS-Pflicht, fehlende Sitzungsdaten, eine nicht unterstützte Zwei-Faktor-Anmeldung, eine verbleibende Wartezeit oder die Bitte, die Seite neu zu laden.
* **Ursache:** Die Anmeldeart NPMplus sendet das Passwort nur über HTTPS und unterstützt keine Zwei-Faktor-Anmeldung. Nach zu vielen Anmeldeversuchen wartet Nodvard Deck höchstens 15 Minuten; wurden Verwaltungsadresse, Zertifikatsprüfung oder Anmeldeart parallel geändert, ist das Formular im älteren Tab veraltet.
* **Lösung:** Nutze für NPMplus eine HTTPS-Adresse und ein Konto ohne Zwei-Faktor-Anmeldung. Warte bei einer Sperre die angezeigte Zeit ab, lade die Seite bei der entsprechenden Meldung neu und gib das Passwort danach erneut ein.

## 22. Shield-Virenscan abgebrochen (Neustart, SSH oder Zeitlimit)
* **Symptom:** Ein Virenscan bricht ab und nennt in der Scanliste, der Fundnotiz und der Push-Nachricht einen Deck-Neustart, einen SSH-Verbindungsabbruch, ein Zeitlimit oder einen fehlgeschlagenen Scanstart. Teilweise erscheint zusätzlich der Hinweis, dass der Scan auf dem Server noch weiterlaufen kann.
* **Ursache:** Nodvard Deck wurde während des Scans neu gestartet oder regulär heruntergefahren, der Server hat die SSH-Sitzung abgelehnt beziehungsweise die Verbindung brach ab, oder ein langer Tiefenscan hat das Zeitlimit (Standard: 4 Stunden) überschritten.
* **Lösung:** Starte den Scan nach einem Neustart oder nach Prüfung der SSH-Verbindung erneut. Bei langen Tiefenscans passe das Zeitlimit in den Shield-Einstellungen an (einstellbar von 1 bis 168 Stunden).

## 23. Shield: Update-Suche oder Paketprüfung fehlgeschlagen
* **Symptom:** Die Update-Suche meldet im Auftragsstatus einen Fehler, nennt Server und Prüfschritt oder eine Zeitüberschreitung, während der letzte bekannte Update-Stand bestehen bleibt. Im Bericht können übersprungene Server als gespeicherte Stände erkennbar sein.
* **Ursache:** Ein Server antwortete bei der Paket- oder Deck-Abfrage nicht innerhalb der Zeitgrenze, die Verbindung schlug fehl, oder die Ausgabe der Paketprüfung war unvollständig beziehungsweise unlesbar.
* **Lösung:** Prüfe die Erreichbarkeit des genannten Servers sowie angezeigte Warnungen zu unerreichbaren Paketquellen und wiederhole die Update-Suche. Die übrigen Server werden weiterhin geprüft.

## 24. Shield warnt erneut vor Container-Ports oder Portprüfung scheitert
* **Symptom:** Shield meldet bereits bekannte Container-Ports erneut, warnt vor öffentlich erreichbaren Ports trotz früherer Freigabe oder zeigt in der Sicherheitskachel und im Morgen-Briefing einen Fehler der Portprüfung.
* **Ursache:** Portfreigaben sind an die Docker-Container-ID gebunden, daher brauchen neue Container-Instanzen und ältere Freigaben nach Namen eine neue Bestätigung. Frühere lokale Einzelport-Freigaben decken keinen Netzzugriff und keinen Wechsel zu einem eigenständigen Dienst ab.
* **Lösung:** Lies den Umfang der Freigabe im Bestätigungsdialog und bestätige den Port oder die Portgruppe erneut, wenn die Änderung gewollt ist. Bei einer gescheiterten Portprüfung bleibt der gespeicherte Stand erhalten; prüfe die Verbindung zum Server und wiederhole die Prüfung.

## 25. Shield: ClamAV oder Lynis nicht erkannt / Signaturupdate fehlgeschlagen
* **Symptom:** ClamAV oder Lynis erscheint nicht als installiert, der Status des Systemdienstes bleibt unbekannt, oder das Signaturupdate meldet einen Fehler beziehungsweise einen Hinweis zur manuellen Aktualisierung.
* **Ursache:** Shield erkennt ClamAV und Lynis erst bei einer gültigen Versionsausgabe als installiert; fehlende Dienstangaben oder fehlgeschlagene Abfragen lassen den Dienststatus unbekannt. Auf Servern mit OpenRC oder ohne unterstützten Systemdienst sind manuelle Schritte für die Signaturaktualisierung nötig.
* **Lösung:** Prüfe auf dem Server, ob ClamAV oder Lynis eine gültige Versionsnummer ausgibt, und richte bei einem Hinweis auf fehlende Root-Rechte den Serverzugang neu ein. Auf Servern mit OpenRC oder ohne unterstützten Systemdienst folge dem in Shield angezeigten Hinweis zum Aktualisieren der Signaturen von Hand.

## 26. Shield: Echtzeit-Wächter bittet um erneute Einrichtung
* **Symptom:** Nach einer Änderung am Serverzugang bittet Shield um eine erneute Einrichtung des Echtzeit-Wächters, ältere Einschaltvorschläge greifen nicht mehr oder der Wächter prüft bei aktiven Werkzeug-Ausnahmen nur im Intervall.
* **Ursache:** Echtzeit-Wächter, Einschaltvorschläge und Werkzeug-Ausnahmen sind an das geprüfte SSH-Ziel (Adresse, Standardzugang und Server-Schlüssel) gebunden. Auch bei einem älteren Wächter ohne gespeichertes SSH-Ziel muss diese Bindung zuerst gelöst werden.
* **Lösung:** Öffne die Quarantäne-Ansicht des Servers, löse dort als Admin die bisherige Bindung mit der Bestätigung, dass der frühere Wächter außer Betrieb ist, und schalte die Echtzeitprüfung danach neu ein.

## 27. Shield: Ubuntu-CVE-Prüfung abgebrochen
* **Symptom:** Die CVE-Prüfung für einen Ubuntu-Server bricht ab, ist nicht verfügbar oder als unvollständig markiert und nennt den Grund.
* **Ursache:** Für diese Ubuntu-Version enthält das Sicherheitsarchiv keine oder kaum noch neue Korrekturen, die ohne Ubuntu Pro verfügbar sind (nicht unterstützt), die Quelle war nicht erreichbar, das Archiv war beschädigt oder überschritt eine Grenze für Größe oder Lesezeit, einzelne Meldungen waren ungültig, oder im Deck-Datenordner fehlt Speicherplatz.
* **Lösung:** Folge dem angezeigten Hinweis. Bei „nicht unterstützt“ kann Shield den Stand des Servers nicht bewerten; wechsle dort auf eine Ubuntu-Version, die noch allgemeine Sicherheitsupdates erhält. Nach einem Netzfehler kannst du die Prüfung sofort neu starten. Ein unlesbares Archiv liest Shield erst nach einer Stunde erneut, außer Ubuntu stellt vorher ein neues bereit. Bis dahin gilt der letzte geprüfte Stand, dessen Alter angezeigt wird. Einen beschädigten Index im Datenordner baut Shield selbst neu auf.

## 28. Pi-hole nicht eingerichtet, nicht erreichbar, veraltet oder Anmeldung fehlgeschlagen
* **Symptom:** Das Beta-Modul Pi-hole zeigt auf seiner Seite oder in der Kachel „nicht eingerichtet“, „nicht erreichbar“, „veraltet“ oder „Anmeldung fehlgeschlagen“, nennt zum Beispiel „Pi-hole v5 wird nicht unterstützt“, „Pi-hole verlangt ein Passwort“, „Pi-hole hat das Passwort abgelehnt. Bei Zwei-Faktor-Anmeldung bitte ein App-Passwort verwenden.“ oder „Pi-hole lässt gerade keine Anmeldung zu (zu viele Versuche oder alle API-Plätze belegt). Bitte später erneut versuchen.“.
* **Ursache:** Es fehlt noch die Adresse, die eingetragene Adresse ist ungültig, der Dienst läuft nicht oder antwortet unter dieser Adresse nicht als Pi-hole ab Version 6 („Unter dieser Adresse antwortet keine Pi-hole-Schnittstelle (v6).“). Weitere Ursachen sind eine Weiterleitung (3xx), ein nicht akzeptiertes HTTPS-Zertifikat, ein falsches oder fehlendes Passwort im Tresor, eine aktive Zwei-Faktor-Anmeldung ohne App-Passwort oder ausgeschöpfte API-Plätze beziehungsweise zu viele Anmeldeversuche (HTTP 429).
* **Lösung:** Folge dem Hinweis „Unter Einstellungen → Erweiterungen → Pi-hole eintragen.“ und gib die endgültige Grundadresse ohne Benutzername oder Passwort sowie ein Passwort oder App-Passwort im Tresor an (bei Zwei-Faktor-Anmeldung zwingend ein App-Passwort). Bei selbstsigniertem Zertifikat im eigenen Netz schalte dort „Selbstsigniertes Zertifikat erlauben“ ein; bei Pi-hole v5 aktualisiere auf Version 6 und warte bei HTTP 429 kurz ab, bevor du es erneut versuchst.

## 29. Plex nicht eingerichtet, nicht erreichbar, Fehler oder Anmeldung fehlgeschlagen
* **Symptom:** Das Beta-Modul Plex meldet „nicht eingerichtet“, „nicht erreichbar“, „Fehler“ oder „Anmeldung fehlgeschlagen“ und zeigt Hinweise wie „Der Token wurde abgelehnt (HTTP 401).“ oder „Der Token wurde abgelehnt, oder er darf das nicht (HTTP 403).“.
* **Ursache:** Verbindung oder Plex-Token im Tresor fehlen noch, die Adresse (Standardport 32400) oder der Kurzname ist ungültig, der Server antwortet nicht oder leitet weiter, oder die Verschlüsselung passt nicht zum Port. Bei einem Token-Fehler ist der Token ungültig, nicht lesbar, enthält unzulässige Zeichen (etwa mitkopiertes `X-Plex-Token=`) oder wurde abgelehnt; bei HTTPS wurde das Zertifikat nicht akzeptiert oder weicht vom gemerkten SHA-256-Fingerabdruck ab.
* **Lösung:** Folge dem Hinweis „Unter Einstellungen → Erweiterungen → Plex eintragen.“, prüfe die endgültige Grundadresse samt Port und hinterlege nur den reinen Plex-Token im Tresor. Nutze bei selbstsigniertem Zertifikat bevorzugt den SHA-256-Fingerabdruck (nur mit `https://`) oder im eigenen Netz „Selbstsigniertes Zertifikat erlauben“, und klicke nach einer Korrektur auf „Verbindung testen“, damit die fünfminütige Pause nach einer abgelehnten Anmeldung sofort endet.

## 30. Jellyfin nicht eingerichtet, nicht erreichbar, Fehler oder Anmeldung fehlgeschlagen
* **Symptom:** Das Beta-Modul Jellyfin zeigt „nicht eingerichtet“, „nicht erreichbar“, „Fehler“ oder „Anmeldung fehlgeschlagen“, etwa mit „Der API-Schlüssel wurde abgelehnt (HTTP 401).“ oder „Der API-Schlüssel wurde abgelehnt, oder er darf das nicht (HTTP 403).“.
* **Ursache:** Es fehlt noch eine Verbindung oder der API-Schlüssel im Tresor, die Adresse (meist Port 8096 für HTTP oder 8920 für HTTPS) samt möglichem Unterpfad stimmt nicht, der Server ist nicht erreichbar oder leitet weiter, oder `http://` und `https://` passen nicht zum Port. Zudem lehnt Jellyfin gelöschte oder ungültige API-Schlüssel ab, ungültige Zeichen im Schlüssel verhindern die Anmeldung, und bei HTTPS schlagen nicht akzeptierte oder gegenüber dem gemerkten Fingerabdruck geänderte Zertifikate fehl.
* **Lösung:** Folge dem Hinweis „Unter Einstellungen → Erweiterungen → Jellyfin eintragen.“, prüfe Adresse, Port und Unterpfad und lege in Jellyfin unter Dashboard → API-Schlüssel bei Bedarf einen neuen Schlüssel ohne Leerzeichen oder Sonderzeichen an. Hinterlege bei selbstsigniertem Zertifikat den SHA-256-Fingerabdruck (nur mit `https://`) oder aktiviere im eigenen Netz „Selbstsigniertes Zertifikat erlauben“, und drücke danach „Verbindung testen“, um die fünfminütige Pause nach einer abgelehnten Anmeldung aufzuheben.

## 31. qBittorrent nicht eingerichtet, nicht erreichbar, Fehler oder Anmeldung fehlgeschlagen
* **Symptom:** Das Beta-Modul qBittorrent meldet „nicht eingerichtet“, „nicht erreichbar“, „Fehler“ oder „Anmeldung fehlgeschlagen“, zum Beispiel mit „Benutzername oder Passwort wurden abgelehnt“, „qBittorrent hat die Adresse des Dashboards gesperrt, weil es zu viele falsche Anmeldungen gab.“ oder „Entfernt ein Proxy davor Cookies?“.
* **Ursache:** Es fehlt eine Verbindung, Benutzername oder Passwort im Tresor (sofern qBittorrent eine Anmeldung verlangt), oder Adresse (meist Port 8080), Zertifikat oder Fingerabdruck stimmen nicht. Weitere vom Modul unterschiedene Ursachen sind falsche Zugangsdaten, eine vorübergehende IP-Sperre durch qBittorrent nach mehreren Fehlversuchen, ein Reverse-Proxy, der Sitzungs-Cookies entfernt, eine zu strenge Host-Header- oder CSRF-Prüfung in der WebUI sowie Weiterleitungen.
* **Lösung:** Folge dem Hinweis „Unter Einstellungen → Erweiterungen → qBittorrent eintragen.“, prüfe Adresse, Benutzername und Passwort im Tresor (oder erlaube in qBittorrent unter Optionen → WebUI „Authentifizierung für Clients im Subnetz überspringen“) und prüfe bei HTTP 401 oder 403 die Host-Header-Prüfung, den CSRF-Schutz und Cookies am Proxy. Nutze bei selbstsigniertem Zertifikat den SHA-256-Fingerabdruck oder im eigenen Netz „Selbstsigniertes Zertifikat erlauben“, warte eine aktive IP-Sperre ab und nutze nach einer Korrektur „Verbindung testen“, um die 30-minütige Pause des Dashboards zu beenden.

## 32. Uptime Kuma nicht eingerichtet, nicht erreichbar, Fehler oder Anmeldung fehlgeschlagen
* **Symptom:** Das Beta-Modul Uptime Kuma zeigt „nicht eingerichtet“, „nicht erreichbar“, „Fehler“ oder „Anmeldung fehlgeschlagen“, etwa mit „hat den API-Schlüssel nicht akzeptiert.“, „Unter dieser Adresse antwortet kein Uptime Kuma oder /metrics ist abgeschaltet.“ oder dem Hinweis zu einer Status-Seite („verlangt eine Anmeldung und lässt sich so nicht lesen.“).
* **Ursache:** Es fehlen Verbindung oder beide Datenquellen (API-Schlüssel im Tresor und Kurzname einer Status-Seite), die Adresse ist ungültig oder nicht erreichbar, oder Verschlüsselung und Port passen nicht zusammen. Außerdem schlägt die Abfrage fehl, wenn der API-Schlüssel ungültig oder abgeschaltet ist, `/metrics` nicht erreichbar ist oder keine Messwerte liefert, die angegebene Status-Seite nicht existiert beziehungsweise eine Anmeldung verlangt, eine Weiterleitung erfolgt oder das HTTPS-Zertifikat nicht akzeptiert wird.
* **Lösung:** Folge dem Hinweis „Unter Einstellungen → Erweiterungen → Uptime Kuma eintragen.“, prüfe die endgültige Grundadresse und hinterlege mindestens einen gültigen, aktiven API-Schlüssel aus Uptime Kuma (Einstellungen → API-Schlüssel) oder den Kurznamen einer öffentlichen Status-Seite. Schalte bei selbstsigniertem Zertifikat im eigenen Netz „Selbstsigniertes Zertifikat erlauben“ ein und vermeide geschützte Status-Seiten oder Weiterleitungen.

## 33. Home Assistant nicht eingerichtet, nicht erreichbar, Fehler oder Anmeldung fehlgeschlagen
* **Symptom:** Das Beta-Modul Home Assistant meldet „nicht eingerichtet“, „nicht erreichbar“, „Fehler“ oder „Anmeldung fehlgeschlagen“, darunter „Das Zugangs-Token wurde abgelehnt (HTTP 401).“, „Das Zugangs-Token wurde abgelehnt, oder Home Assistant hat die Adresse dieses Rechners gesperrt (HTTP 403).“ oder „Unter dieser Adresse läuft kein Home Assistant, oder die API ist ausgeschaltet.“.
* **Ursache:** Verbindung oder das langlebige Zugangs-Token im Tresor fehlen noch, die Adresse (meist Port 8123) oder eingetragene Entitäts-Kennungen (höchstens 30) sind ungültig, der Server antwortet nicht oder leitet weiter, oder die Integration API ist deaktiviert. Bei HTTP 401 oder 403 wurde das Token abgelehnt oder die Adresse des Rechners nach mehreren Fehlversuchen gesperrt; auch unzulässige Zeichen im Token, ein nicht akzeptiertes Zertifikat oder ein geänderter SHA-256-Fingerabdruck brechen die Verbindung ab.
* **Lösung:** Folge dem Hinweis „Unter Einstellungen → Erweiterungen → Home Assistant eintragen.“, prüfe Adresse, Entitäts-Kennungen und das langlebige Zugangs-Token (am besten von einem eigenen Benutzer ohne Admin-Rechte, ohne Leerzeichen oder Zeilenumbrüche) und prüfe bei HTTP 403 eine mögliche Sperre in `ip_bans.yaml`. Hinterlege bei selbstsigniertem Zertifikat den SHA-256-Fingerabdruck (nur mit `https://`) oder schalte im eigenen Netz „Selbstsigniertes Zertifikat erlauben“ ein, und klicke nach der Korrektur auf „Verbindung testen“, damit die 30-minütige Pause sofort endet.

## 34. Vaultwarden nicht eingerichtet oder nicht erreichbar
* **Symptom:** Das Beta-Modul Vaultwarden zeigt auf seiner Seite oder in der Kachel „nicht eingerichtet“ oder „nicht erreichbar“, etwa mit „Die Adresse enthält einen Benutzernamen oder ein Passwort.“, „Unter der Adresse antwortet kein Vaultwarden (/api/config fehlt oder ist unlesbar).“ oder „Solchen Umleitungen folgt Nodvard Deck nicht.“.
* **Ursache:** Es ist noch keine Adresse eingetragen, die Adresse ist ungültig oder enthält Zugangsdaten (Vaultwarden benötigt im Modul keine Anmeldung und kein Passwort im Tresor), oder der Dienst ist unter der angegebenen Adresse beziehungsweise dem Port nicht erreichbar. Weitere Ursachen sind eine Weiterleitung (3xx, häufig von `http://` auf `https://`), ein nicht akzeptiertes selbstsigniertes HTTPS-Zertifikat oder ein anderer Dienst hinter der Adresse, der `/alive` oder `/api/config` nicht wie Vaultwarden beantwortet.
* **Lösung:** Folge dem Hinweis „Unter Einstellungen → Erweiterungen → Vaultwarden die Adresse eintragen.“ und verwende direkt die endgültige Adresse ohne Benutzername oder Passwort (bevorzugt über `https://`, damit Web-Tresor und Apps ohne Warnung arbeiten). Aktiviere bei einem selbstsignierten Zertifikat im eigenen Netz die Einstellung „Selbstsigniertes Zertifikat erlauben“ und prüfe, ob Vaultwarden unter dieser Adresse direkt ohne Weiterleitung antwortet.
