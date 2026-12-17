# Abnahme-Checkliste: Erweiterung Pi-hole (v6)

Diese Checkliste dient als Arbeitsliste für den Test des Moduls Pi-hole am echten Gerät (Hardware oder Container mit Pi-hole ab Version 6). Jeder Prüfpunkt beschreibt Schritt, erwartetes Verhalten und den Fehlerfall.

### 1. Ausgangszustand ohne Einrichtung und Konfigurationshinweis
* **Schritt:** Rufe das Modul im Dashboard auf, ohne zuvor Einstellungen für Pi-hole hinterlegt zu haben.
* **Erwartetes Verhalten:** Das Backend liefert den Zustand `not_configured`. Die Oberfläche zeigt eine Informationskarte mit dem neutralen Abzeichen `nicht eingerichtet`, dem deutschen Hinweistext und für berechtigte Konten die Schaltfläche `Jetzt einrichten` mit Verweis auf `/settings/extensions/pihole`. Die Übersichtskachel meldet ebenfalls `nicht eingerichtet` und blendet sich in der Übersicht automatisch aus.
* **Fehlerfall:** Die Seite stürzt ab, zeigt eine leere Ansicht oder meldet Verbindungsfehler statt des Hinweises auf die fehlende Einrichtung.

### 2. Adressbereinigung, Tresor-Passwort und Sitzungsverwaltung
* **Schritt:** Trage in den Einstellungen eine Weboberflächen-Adresse mit Pfadbestandteilen ein (zum Beispiel `http://pi.hole/admin` oder `http://192.168.1.2/api/docs`, Beispiel, dein Wert weicht ab) und hinterlege dein Kennwort.
* **Erwartetes Verhalten:** Pfade wie `/admin` oder `/api/docs` werden automatisch abgeschnitten. Das Kennwort oder App-Passwort wird ausschließlich im Tresor unter `network-pihole-password` abgelegt und erscheint zu keinem Zeitpunkt im Klartext im Protokoll. Die Authentifizierung erfolgt über `POST /api/auth`. Die erhaltene Sitzungskennung (`sid`) wird für nachfolgende Anfragen im Header `X-FTL-SID` geführt. Beim Stoppen der Erweiterung wird die Sitzung über `DELETE /api/auth` freigegeben, um die begrenzten API-Plätze von Pi-hole nicht zu blockieren.
* **Fehlerfall:** Pfade werden nicht bereinigt und erzeugen fehlerhafte Doppelpfade, das Passwort taucht im Klartext im Protokoll auf oder die Sitzung wird beim Beenden nicht freigegeben.

### 3. Statistische Kennzahlen und Plausibilitätsprüfung
* **Schritt:** Rufe nach erfolgreicher Verbindung die Modulseite auf und prüfe die vier Hauptstatistiken.
* **Erwartetes Verhalten:**
  1. `Anfragen (24 Std.)`: Gesamtzahl der DNS-Anfragen formatiert mit Tausenderpunkt (zum Beispiel `12.450`, Beispiel, dein Wert weicht ab). Der Zusatzhinweis nennt die Anzahl aktiver Geräte.
  2. `Blockiert`: Anzahl der abgewehrten Anfragen (zum Beispiel `1.820`, Beispiel, dein Wert weicht ab).
  3. `Anteil blockiert`: Prozentualer Anteil mit einer Nachkommastelle und Komma formatiert (zum Beispiel `14,6 %`, Beispiel, dein Wert weicht ab).
  4. `Domains auf der Sperrliste`: Anzahl geblockter Domains aus der Gravity-Datenbank (zum Beispiel `120.000`, Beispiel, dein Wert weicht ab). Der Text nennt den relativen Aktualisierungszeitpunkt.
* **Fehlerfall:** Zahlen werden ohne Tausenderpunkte dargestellt, Prozentwerte verwenden einen englischen Punkt statt eines Kommas oder Werte fehlen ganz und bleiben bei null stehen.

### 4. Blockierungszustand und Pausieren über das Aktions-Gate
* **Schritt:** Löse auf der Modulseite eine Pause über die Schaltflächen `5 Min.`, `15 Min.` oder `60 Min.` aus.
* **Erwartetes Verhalten:** Es stehen ausschließlich die drei festen Werte 5, 15 und 60 Minuten zur Auswahl. Vor dem Absenden öffnet sich ein Bestätigungsdialog. Nach deiner Bestätigung sendet Deck die Aktion zum Pausieren. Die Oberfläche schaltet um auf das gelbe Warnabzeichen `pausiert – noch <Zahl> Min.` mit dem Hinweistext `Blockierung pausiert, noch <Zahl> Min.`; die Übersichtskachel zeigt `Pausiert – noch <Zahl> Min.` mit dem Abzeichen `pausiert`.
* **Fehlerfall:** Andere Zeitwerte werden angeboten, die Aktion wird ohne Bestätigungsdialog ausgeführt oder die Statusanzeige wechselt nach der Bestätigung nicht in den Pausenzustand.

### 5. Manuelles Fortsetzen der Blockierung
* **Schritt:** Klicke bei pausierter oder deaktivierter Blockierung auf `Blockierung fortsetzen`.
* **Erwartetes Verhalten:** Deck sendet die Aktion zum Fortsetzen der Blockierung an Pi-hole. Das Backend aktiviert die Blockierung wieder. Die Oberfläche wechselt unmittelbar auf das grüne Erfolgsabzeichen `Blockierung aktiv` mit dem Hinweistext `Blockierung pausieren:`.
* **Fehlerfall:** Die Anzeige bleibt im Pausenzustand oder auf gelb stehen, oder das Reaktivieren schlägt ohne verständliche Fehlermeldung fehl.

### 6. Pause ohne Bestätigung
* **Schritt:** Die drei abweichenden Antworten von Pi-hole auf `POST /api/dns/blocking` (`enabled`, `failed`/`unknown` sowie `disabled` ohne Restzeit `timer`) lassen sich an einem gesunden echten Pi-hole nicht gezielt erzeugen; sie sind nur mit dem Testserver der automatischen Tests in `backend/tests/test_ext_pihole.py` nachstellbar. An einem echten Pi-hole lässt sich ergänzend die Anzeige ohne Restzeit prüfen, indem du die Blockierung direkt in der Pi-hole-Weboberfläche dauerhaft ohne Zeitlimit abschaltest und die Seite in Deck aktualisierst.
* **Erwartetes Verhalten:**
  1. Pi-hole antwortet nach der Pause weiter mit `enabled`: Die Aktion schlägt fehl mit der Meldung `Pi-hole hat die Pause nicht übernommen. Die Blockierung ist weiter aktiv.`
  2. Pi-hole antwortet mit `failed` oder `unknown`: Die Aktion schlägt fehl mit der Meldung `Pi-hole hat die Pause nicht bestätigt. Der Blockierungszustand ist unbekannt.` Prüfe bei unbekanntem Blockierungszustand auch die Modulseite mit einem Viewer-Konto. Die Seite zeigt das gelbe Abzeichen `Zustand unklar` und den Hinweis `Pi-hole meldet keinen eindeutigen Zustand.` Die Übersichtskachel zeigt denselben Hinweis mit dem Abzeichen `unklar`.
  3. Pi-hole antwortet mit `disabled` ohne Restzeit: Die Aktion gilt als erfolgreich (`Pi-hole-Blockierung für <Zahl> Minuten pausiert.`), ergänzt aber den Warnhinweis `Achtung: Pi-hole meldet keine Restzeit. Die automatische Rückkehr der Blockierung ist nicht bestätigt. Falls sie nicht von selbst zurückkommt, bitte „Fortsetzen“ drücken.` Bei dauerhaft ausgeschalteter Blockierung ohne Restzeit zeigt die Seite das rote Abzeichen `Blockierung aus` mit dem Hinweis `Blockierung ist ausgeschaltet – Werbung und Tracker kommen durch.` und der Schaltfläche `Blockierung fortsetzen`.
* **Fehlerfall:** Deck meldet bei unbestätigter Pause fälschlich Erfolg, behauptet bei unbekanntem Zustand fälschlich, die Blockierung sei weiter aktiv, oder verschweigt bei fehlender Restzeit, dass die automatische Rückkehr nicht bestätigt ist.

### 7. Liste der aktivsten Geräte (Top Clients)
* **Schritt:** Kontrolliere die Karte `Aktivste Geräte` auf der Modulseite.
* **Erwartetes Verhalten:** Es werden bis zu 5 Geräte angezeigt. Zu jedem Eintrag erscheinen Name, IP-Adresse und die formatierte Anzahl der Anfragen (Beispiel, deine Gerätewerte weichen ab). Falls Name und IP-Adresse identisch sind, wird der Wert nicht doppelt ausgegeben.
* **Fehlerfall:** Es werden mehr als 5 Geräte aufgeführt, Name und IP-Adresse stehen redundant doppelt nebeneinander oder Geräte ohne Hostnamen erzeugen Darstellungsfehler.

### 8. Aktualisierung der Sperrlisten (Gravity) mit Frist
* **Schritt:** Klicke in der Karte `Sperrlisten` auf `Listen aktualisieren`.
* **Erwartetes Verhalten:** Vor der Ausführung erscheint eine Sicherheitsrückfrage. Für jeden Verbindungs- und Leseschritt gelten 600 Sekunden (10 Minuten); das ist keine Gesamtfrist, liefert Pi-hole laufend weitere Daten, kann der Abruf länger dauern. Die Konsolenausgabe von Pi-hole wird von ANSI-Farbcodes und Wagenrückläufen bereinigt und gekürzt auf maximal 2.000 Zeichen im Aktionsergebnis ausgegeben.
* **Fehlerfall:** Die Aktion bricht vorzeitig wegen einer zu kurzen Frist ab, ANSI-Steuerzeichen verunreinigen die Ausgabe oder der Text überschreitet 2.000 Zeichen und sprengt das Layout.

### 9. Domain erlauben oder sperren mit Validierung
* **Schritt:** Trage eine gültige Domain (etwa `test.example.com`, Beispiel, dein Wert weicht ab) sowie ungültige Werte (zum Beispiel mit vorangestelltem `http://` oder mit Leerzeichen) ein.
* **Erwartetes Verhalten:** Ungültige Domains werden sofort abgewiesen mit dem Hinweistext `Bitte eine Domain wie werbung.example.com eintragen (ohne http:// und ohne Pfad).` Gültige Domains werden mit dem festen Kommentar `Über Nodvard Deck eingetragen` hinzugefügt. Existiert der Eintrag bereits, meldet das System keinen Fehler, sondern die Erfolgsmeldung `„<Domain>“ stand schon auf der Liste (erlaubt).` beziehungsweise `„<Domain>“ stand schon auf der Liste (gesperrt).`
* **Fehlerfall:** Ungültige Domains werden ungeprüft an Pi-hole gesendet, rohe API-Fehlermeldungen erscheinen im Dialog oder bereits vorhandene Domains lösen einen Fehlerabbruch aus.

### 10. Fehlerfall: Abgelehntes Kennwort und 30-Sekunden-Schutzpause
* **Schritt:** Hinterlege in den Einstellungen absichtlich ein falsches Kennwort für Pi-hole.
* **Erwartetes Verhalten:** Pi-hole quittiert die Anmeldung mit HTTP 401. Das Backend übersetzt dies in `Pi-hole hat das Passwort abgelehnt. Bei Zwei-Faktor-Anmeldung bitte ein App-Passwort verwenden.` Um ein Aussperren durch Pi-hole (HTTP 429) zu verhindern, blockiert der Client Folgeanfragen für exakt 30 Sekunden. Die Seite zeigt die Fehlerkarte mit dem roten Abzeichen `Anmeldung fehlgeschlagen` und bietet eine Verknüpfung zu den Einstellungen.
* **Fehlerfall:** Deck sendet in schneller Folge weitere Anfragen und riskiert eine Kontosperre, oder es erscheint lediglich ein technischer Fehlercode ohne Erklärung.

### 11. Fehlerfälle: Gerät nicht erreichbar, Zeitüberschreitung, Umleitungen und Pi-hole v5
* **Schritt:** Teste das Verhalten bei ausgeschaltetem Gerät, falschem Port, Umleitungen oder einer veralteten Pi-hole Version 5.
* **Erwartetes Verhalten:**
  1. Gerät ausgeschaltet oder falscher Port: Verbindungsabbruch führt zur festen Meldung `Pi-hole ist nicht erreichbar (Verbindung abgelehnt oder kein Weg dorthin). Läuft Pi-hole, und stimmen Adresse und Port?`
  2. Zeitüberschreitung: Nach Ablauf der Frist von 10 Sekunden erscheint `Pi-hole antwortet nicht (Zeitüberschreitung). Prüfe Adresse und Port.`
  3. HTTP-Umleitungen: Deck blockiert Weiterleitungen. Bei einer regulären 3xx-Antwort beginnt die Meldung mit `Pi-hole leitet auf eine andere Adresse um (HTTP <Code>). Solchen Umleitungen folgt Nodvard Deck aus Sicherheitsgründen nicht.` Verwirft der HTTP-Parser die Zieladresse im Location-Header, beginnt die Meldung ohne Statuscode mit `Pi-hole leitet auf eine andere Adresse um. Solchen Umleitungen folgt Nodvard Deck aus Sicherheitsgründen nicht.` In beiden Fällen folgen Hinweise auf mögliche Ursachen und die endgültige Adresse in den Einstellungen.
  4. Veraltetes Pi-hole v5: Wird ein Pi-hole v5 erkannt, meldet das Backend `Pi-hole v5 wird nicht unterstützt – bitte auf v6 aktualisieren.` Die Seite zeigt das gelbe Abzeichen `nicht unterstützt`, die Übersichtskachel das gelbe Abzeichen `veraltet`.
* **Fehlerfall:** Die Oberfläche reagiert nicht mehr, Anfragen hängen über Minuten fest, Umleitungen werden ungeprüft befolgt oder veraltete Versionen führen zu unklaren Fehlermeldungen.
