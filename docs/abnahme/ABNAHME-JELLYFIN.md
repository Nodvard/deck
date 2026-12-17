# Abnahme-Checkliste: Erweiterung Jellyfin

Diese Checkliste dient als Arbeitsblatt für den Test des Moduls Jellyfin an einem echten Jellyfin-Server. Das Modul arbeitet rein lesend (`GET`) und fragt direkt die eingetragene Serveradresse ab, ohne Weiterleitungen zu folgen. Jeder Prüfpunkt beschreibt Schritt, erwartetes Verhalten und den Fehlerfall.

### 1. Leere Einrichtung und Hinweis ohne Verbindung
* **Schritt:** Rufe die Seite `Jellyfin` im Dashboard auf, ohne zuvor eine Verbindung eingerichtet zu haben.
* **Erwartetes Verhalten:** Die Oberfläche zeigt die Leeransicht `Noch keine Verbindung` mit dem Text `Trage Jellyfin unter Einstellungen → Erweiterungen → Jellyfin ein.` sowie für berechtigte Konten die Schaltfläche `Jetzt einrichten`. Konten ohne Verwaltungsrecht sehen statt der Schaltfläche den Text `Ein Administrator kann Jellyfin unter Einstellungen → Erweiterungen → Jellyfin eintragen.` Die Übersichtskachel meldet `Jellyfin nicht eingerichtet` mit dem neutralen Abzeichen `nicht eingerichtet` und blendet sich aus, solange keine Verbindung mit Zugangsdaten besteht. Ist eine Verbindung angelegt, aber noch ohne API-Schlüssel, zeigt die Karte den Zustand `not_configured` mit dem Abzeichen `nicht eingerichtet` und dem Knopf `Jetzt einrichten` (ohne Verwaltungsrecht den Hinweis `Ein Administrator kann das unter Einstellungen → Erweiterungen → Jellyfin einrichten.`).
* **Fehlerfall:** Die Seite zeigt Verbindungsfehler statt der Leeransicht, der Knopf zur Einrichtung fehlt für Administratoren, oder die Kachel zeigt falsche Störungen.

### 2. Adresse, API-Schlüssel im Tresor und Adressbindung
* **Schritt:** Lege in den Einstellungen eine Verbindung mit Kurznamen und Grundadresse an (auch einmal mit angehängtem `/web`-Pfad aus dem Browser), speichere sie, hinterlege danach den API-Schlüssel im Tresor und ändere anschließend probeweise die Adresse auf eine andere Zieladresse.
* **Erwartetes Verhalten:**
  1. Adressprüfung: Zugelassen sind nur Adressen mit `http://` oder `https://` ohne Zugangsdaten in der Adresse. Ein kopierter Pfad ab `/web` wird automatisch abgeschnitten, während ein vorgeschalteter Unterpfad (etwa hinter einem Reverse-Proxy) erhalten bleibt.
  2. Tresor und Protokoll: Der API-Schlüssel liegt ausschließlich verschlüsselt im Tresor unter `jellyfin-key:<Kurzname>`, wird nur im Header `Authorization` mitgeführt und erscheint niemals in URLs, Fehlermeldungen oder Protokollen. Auch wenn Jellyfin-Schlüssel in Jellyfin Verwaltungsrechte haben, sendet das Modul ausschließlich lesende `GET`-Anfragen und bietet keine Schreibfunktionen an.
  3. Adressbindung: Ändert man die eingetragene Serveradresse in den Einstellungen, wird der hinterlegte API-Schlüssel beim Speichern gelöscht und muss für das neue Ziel neu eingetragen werden (siehe Abschnitt G.7 der Erst-Einrichtung).
  4. Mehrere Server: Mehrere Verbindungen mit eindeutigen Kurznamen erscheinen als getrennte Karten mit dem Link `Jellyfin öffnen`.
* **Fehlerfall:** Der API-Schlüssel erscheint im Protokoll oder in der Adresse, `/web` wird nicht bereinigt, oder der alte Schlüssel bleibt nach einer Adressänderung im Tresor stehen.

### 3. Server-Identifikation, Version und Kopfzeile gegen den echten Dienst
* **Schritt:** Öffne nach erfolgreicher Verbindung die Seite `Jellyfin`, vergleiche die Kopfzeile mit dem Dashboard von Jellyfin und klicke auf `Aktualisieren`.
* **Erwartetes Verhalten:** Das Modul liest über `GET /System/Info` den Servernamen und die Version aus. Die Karte zeigt beides (zum Beispiel Version 10.10.7, Beispiel, dein Wert weicht ab) passend zum echten Dienst. Das Status-Abzeichen in der Karte meldet `nichts läuft` (neutral), `1 läuft` beziehungsweise die jeweilige Mehrzahl (grün) oder `unvollständig` (gelb). Im Backend gilt ein Zwischenspeicher von 20 Sekunden; die Kachel fragt alle 60 Sekunden ab, während `Aktualisieren` den regulären Zwischenspeicher umgeht.
* **Fehlerfall:** Servername oder Version weichen vom echten Jellyfin ab, fehlen ganz oder das Status-Abzeichen passt nicht zum laufenden Zustand.

### 4. Laufende Wiedergaben mit und ohne Umrechnung
* **Schritt:** Prüfe den Abschnitt `Läuft gerade` einmal ohne laufende Wiedergabe, dann mit einer direkten Wiedergabe (ohne Umrechnung), anschließend mit einer erzwungenen Umrechnung (Transkodierung, etwa über eine herabgesetzte Bitrate) sowie im pausierten Zustand und vergleiche jeden Wert mit der Sitzungsanzeige in Jellyfin.
* **Erwartetes Verhalten:**
  1. Ohne Wiedergabe: Der Abschnitt meldet `Gerade läuft nichts.`
  2. Mit Wiedergabe (`GET /Sessions`): Titel, Detailzeile (bei Folgen Serie mit Staffel und Folge wie S02E05, bei Musik Künstler, bei Filmen Jahr; Beispiel, dein Titel weicht ab), Benutzername sowie Gerät oder App stimmen mit Jellyfin überein. Fortschritt in Prozent (0 bis 100 %) und Fortschrittsbalken folgen dem Stand der Wiedergabe.
  3. Ohne Umrechnung: Die Zeile trägt das grüne Abzeichen `direkt` (Direct Play) oder `Direktstream` (Direct Stream); in der Kachel steht `läuft`.
  4. Mit Umrechnung: Sobald Jellyfin Bild oder Ton umrechnet, erscheint das gelbe Warnabzeichen `transkodiert` (auch wenn der Client noch DirectStream meldet).
  5. Pause und Obergrenze: Pausierte Wiedergaben erhalten zusätzlich das neutrale Abzeichen `pausiert`. Es werden höchstens 50 laufende Wiedergaben aufgelistet; darüber hinaus erscheint ein Hinweis auf die weiteren Einträge, während die Gesamtzahl in der Überschrift korrekt bleibt.
* **Fehlerfall:** Laufende Wiedergaben fehlen, eine Umrechnung wird als `direkt` angezeigt, pausierte Streams werden nicht als `pausiert` erkannt oder der Fortschritt stimmt nicht.

### 5. Bibliothekszahlen je Art gegen den echten Dienst
* **Schritt:** Kontrolliere den Abschnitt `Bibliotheken` auf der Modulseite sowie die Kachel und vergleiche jede Zahl mit den Bibliotheken in Jellyfin.
* **Erwartetes Verhalten:** Über `GET /Items/Counts` liest das Modul die Zähler je Medienart. Ohne Medien erscheint `Noch keine Medien in den Bibliotheken.` Andernfalls werden alle vorhandenen Arten mit mindestens einem Eintrag angezeigt (`Filme`, `Serien`, `Folgen`, `Alben`, `Titel`, `Musikvideos`, `Sammlungen`, `Bücher`), jeweils mit deutschem Tausenderpunkt formatiert (zum Beispiel 1.296 Filme oder 420 Folgen, Beispiel, dein Wert weicht ab). Alle Zahlen stimmen mit den Beständen im echten Jellyfin überein. Die Übersichtskachel fasst Filme, Serien, Folgen und Alben kompakt zusammen.
* **Fehlerfall:** Zähler weichen von Jellyfin ab, leere Arten füllen die Ansicht unnötig, oder Zahlen erscheinen ohne deutschen Tausenderpunkt.

### 6. Zuletzt hinzugefügte Titel (höchstens zehn)
* **Schritt:** Kontrolliere den Abschnitt `Zuletzt hinzugefügt` und vergleiche Reihenfolge, Titel und Datum mit den zuletzt ergänzten Filmen und Folgen in Jellyfin.
* **Erwartetes Verhalten:** Über `GET /Items` werden absteigend nach Erstellungsdatum höchstens 10 zuletzt hinzugefügte Filme und Folgen geladen (ohne virtuelle Platzhalter-Folgen). Ohne Einträge erscheint `Noch nichts hinzugefügt.` Andernfalls stehen die neuesten Titel ganz oben, jeweils mit Detailzeile und Hinzufügedatum im deutschen Datumsformat (TT.MM.JJJJ) in der eingestellten Zeitzone von Deck.
* **Fehlerfall:** Es erscheinen mehr als 10 Einträge, die Reihenfolge ist umgekehrt, virtuelle Platzhalter tauchen auf oder das Datum nutzt eine falsche Zeitzone beziehungsweise englische Schreibweise.

### 7. Teilausfälle und Fehlertoleranz
* **Schritt:** Prüfe das Verhalten bei einem Teilausfall, bei dem `GET /System/Info` gelingt, aber einer der drei Abschnitte `Laufende Wiedergaben`, `Bibliotheken` oder `Neu hinzugefügt` fehlschlägt.
* **Erwartetes Verhalten:** Die drei Abschnitte werden nach der Serverabfrage getrennt geladen. Scheitert ein einzelner Abschnitt, bleiben Servername, Version und die übrigen erfolgreich gelesenen Abschnitte sichtbar. Der fehlerhafte Abschnitt wird in gelber Schrift benannt, und das Abzeichen der Karte wechselt auf `unvollständig`.
* **Fehlerfall:** Ein Fehler in einem einzelnen Abschnitt bringt die gesamte Karte zum Absturz oder verdeckt weiterhin lesbare Angaben.

### 8. Falscher Zugang: abgelehnter API-Schlüssel und 5-Minuten-Schutzpause
* **Schritt:** Trage absichtlich einen ungültigen oder in Jellyfin entfernten API-Schlüssel im Tresor ein (teste zusätzlich einen Schlüssel mit Leerzeichen oder Sonderzeichen) und lade die Seite neu.
* **Erwartetes Verhalten:**
  1. Ungültige Zeichen: Enthält der hinterlegte Schlüssel Leerzeichen, Zeilenumbrüche oder Sonderzeichen, meldet das Modul vor dem Versand eine feste deutsche Fehlermeldung ohne den Schlüssel zu zitieren.
  2. Abgelehnter Schlüssel: Antwortet Jellyfin mit HTTP 401 oder HTTP 403, wechselt die Verbindung in den Zustand `auth_failed` mit dem roten Abzeichen `Anmeldung fehlgeschlagen` und der festen Meldung `Der API-Schlüssel wurde abgelehnt (HTTP 401).` beziehungsweise `Der API-Schlüssel wurde abgelehnt, oder er darf das nicht (HTTP 403).` samt Hinweis auf `Dashboard → API-Schlüssel`.
  3. Schutzpause: Dieser Fehlerzustand gilt für 300 Sekunden (5 Minuten). Der Knopf `Erneut versuchen` wird ausgeblendet, und ein Klick auf `Aktualisieren` sendet während der Pause keine neue Anfrage an Jellyfin.
  4. Pause aufheben: Sobald in den Einstellungen `Verbindung testen` ausgeführt oder ein neuer Schlüssel im Tresor gespeichert wird, endet die Pause sofort und der gültige Zugang funktioniert wieder.
* **Fehlerfall:** Deck fragt trotz abgelehntem Schlüssel bei jedem Klick erneut an, der Schlüssel taucht in der Meldung auf, oder die 5-Minuten-Pause lässt sich durch `Verbindung testen` beziehungsweise einen neuen Schlüssel nicht sofort beenden.

### 9. Dienst nicht erreichbar, Zeitüberschreitung, Weiterleitungen und selbstsigniertes Zertifikat
* **Schritt:** Teste nacheinander gestopptes Jellyfin oder falschen Port, eine blockierte Verbindung bis zur Zeitüberschreitung, eine HTTP-Weiterleitung (3xx) sowie eine HTTPS-Verbindung mit selbstsigniertem Zertifikat (erst ohne Ausnahme, dann mit SHA-256-Fingerabdruck und bei verändertem Zertifikat sowie mit dem Schalter für selbstsignierte Zertifikate).
* **Erwartetes Verhalten:**
  1. Nicht erreichbar: Bei gestopptem Dienst oder geschlossenem Port meldet die Karte das rote Abzeichen `nicht erreichbar` und den Hinweis `lehnt die Verbindung ab. Läuft Jellyfin, und stimmen Adresse und Port (meist 8096)?` Ein nicht auflösbarer Rechnername liefert einen Hinweis auf die Namensauflösung.
  2. Zeitüberschreitung: Drei Fristen greifen getrennt: 10 Sekunden je Verbindungs- oder Leseschritt, 30 Sekunden je HTTP-Anfrage und 50 Sekunden für die gesamte Serverabfrage (20 Sekunden bei `Verbindung testen`). Nach Ablauf meldet die Karte `nicht erreichbar` mit dem Text `antwortet nicht (Zeitüberschreitung). Prüfe Adresse und Port und ob Jellyfin läuft.`
  3. Weiterleitungen und Antwortgröße: HTTP-Weiterleitungen (3xx) werden abgewiesen (`leitet auf eine andere Adresse um`), ohne die Zieladresse zu nennen. Antworten über 1 MB (Serverinfo und Zähler) beziehungsweise über 4 MB (Sitzungen und neueste Titel) werden verworfen.
  4. Selbstsigniertes Zertifikat: Ohne Fingerabdruck und ohne Ausnahme lehnt Deck ein selbstsigniertes Zertifikat mit klarem Hinweis ab. Ist der SHA-256-Fingerabdruck hinterlegt, klappt die Verbindung nur bei passendem Zertifikat; bei abweichendem Zertifikat blockiert Deck sofort mit `zeigt ein anderes Zertifikat als das gemerkte (Fingerabdruck).`, ohne den API-Schlüssel zu senden. Im eigenen Netz ermöglicht alternativ `Selbstsigniertes Zertifikat erlauben` die Verbindung, greift aber nicht, solange ein Fingerabdruck eingetragen ist.
* **Fehlerfall:** Das Backend hängt ohne `Zeitüberschreitung`, Weiterleitungen werden still befolgt, ein geändertes Zertifikat wird ignoriert oder der API-Schlüssel wird trotz Zertifikatsabweichung gesendet.

### 10. Neustart von Deck und Rechteprüfung (Konto ohne Leserecht)
* **Schritt:** Starte Nodvard Deck vollständig neu und prüfe danach die Seite `Jellyfin`. Melde dich anschließend einmal mit einem Konto an, das `hosts.read` besitzt, aber kein `extensions.manage`, und einmal mit einem Konto ohne das Leserecht `hosts.read`.
* **Erwartetes Verhalten:**
  1. Nach Neustart von Deck: Gespeicherte Verbindungen und API-Schlüssel im Tresor bleiben erhalten; flüchtige Zwischenspeicher und Pausen starten leer. Die Seite `Jellyfin` und die Kachel zeigen nach dem Neustart sofort wieder aktuelle Daten ohne erneute Einrichtung.
  2. Nur Leserecht (`hosts.read` ohne `extensions.manage`): Die Seite und die Kachel sind sichtbar, aber die Schaltflächen `Einstellungen` und `Jetzt einrichten` fehlen.
  3. Konto ohne Leserecht (`hosts.read`): Weder die Seite `Jellyfin` noch die Kachel sind zugänglich, und direkte Abrufe von `/overview` sowie `/widgets/status` werden abgewiesen. Konten ohne das nötige Recht sehen keinerlei Namen von Nutzern oder Geräten und keine laufenden oder zuletzt hinzugefügten Titel.
* **Fehlerfall:** Nach einem Neustart fehlen Einstellungen oder Schlüssel, Administrations-Knöpfe erscheinen für einfache Lesekonten, oder Konten ohne Leserecht erhalten Zugriff auf Benutzer- oder Gerätenamen.
