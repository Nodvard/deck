# Abnahme-Checkliste: Erweiterung Uptime Kuma

Diese Checkliste dient als Arbeitsliste für den Test des Moduls Uptime Kuma an einer echten Uptime-Kuma-Installation. Das Modul arbeitet rein lesend und ruft ausschließlich die Messwerte unter `/metrics` sowie optional eine öffentliche Status-Seite ab, ohne in Uptime Kuma etwas zu ändern. Jeder Prüfpunkt beschreibt Schritt, erwartetes Verhalten und den Fehlerfall.

### 1. Ausgangszustand ohne Einrichtung und Nur-Lese-Garantie
* **Schritt:** Rufe die Seite `Uptime Kuma` (`/uptime-kuma`) und die Kachel `Uptime Kuma` ohne eingerichtete Verbindung auf. Prüfe zusätzlich eine gespeicherte Verbindung ohne API-Schlüssel und ohne Status-Seite.
* **Erwartetes Verhalten:** Ohne Verbindung zeigt die Seite die Leeransicht `Noch keine Verbindung` mit dem Text `Trage Uptime Kuma unter Einstellungen → Erweiterungen → Uptime Kuma ein.` (ohne Verwaltungsrecht `Ein Administrator kann Uptime Kuma unter Einstellungen → Erweiterungen → Uptime Kuma eintragen.`) und für Konten mit `extensions.manage` den Knopf `Jetzt einrichten` mit Ziel `/settings/extensions/uptime-kuma`. Eine Verbindung ohne API-Schlüssel und ohne Status-Seite meldet `not_configured` mit dem Abzeichen `nicht eingerichtet` und dem Knopf `Jetzt einrichten`. Die Kachel (`widgets/status`) meldet `Uptime Kuma nicht eingerichtet` mit dem Abzeichen `nicht eingerichtet` und blendet sich in der Übersicht automatisch aus. Es gibt keinerlei Schreibfunktionen oder Aktionen zur Änderung von Monitoren.
* **Fehlerfall:** Die Seite meldet Verbindungsfehler statt der Leeransicht, unberechtigte Konten sehen den Einrichtungs-Knopf oder die Oberfläche bietet Schreibaktionen an.

### 2. Adresse, API-Schlüssel im Tresor und Verbindungsprüfung
* **Schritt:** Trage unter Einstellungen für Uptime Kuma einen Kurznamen, eine aus dem Browser kopierte Adresse mit Unterseite (zum Beispiel `http://kuma.example.com:3001/dashboard`, Beispiel, dein Wert weicht ab) und den API-Schlüssel ein. Prüfe `Verbindung testen` sowie die Reaktion auf doppelte Kurznamen oder Zugangsdaten in der Adresse.
* **Erwartetes Verhalten:** Kopierte Unterseiten wie `/dashboard` werden automatisch abgeschnitten; ein Proxy-Pfad davor bleibt erhalten. Adressen mit eingebettetem Benutzer oder Passwort werden abgewiesen mit dem Hinweis `keinen Benutzernamen und kein Passwort enthalten`. Doppelte Kurznamen erhalten den Hinweis `ist mehrfach vergeben`, ohne die übrigen Verbindungen zu stören. Der API-Schlüssel liegt ausschließlich im Tresor unter dem Präfix `uptime-kuma-key` (gebunden an `base_url`), wird nur im HTTP-Header `Authorization` (Basic-Anmeldung mit leerem Benutzernamen) gesendet und erscheint niemals in URLs, Fehlermeldungen oder Protokollen. `Verbindung testen` ruft den aktuellen Stand ohne Zwischenspeicher ab und meldet `in Ordnung`.
* **Fehlerfall:** Unterseiten bleiben an der Adresse hängen, der API-Schlüssel erscheint im Klartext im Protokoll oder eine fehlerhafte Zweitverbindung blockiert die übrigen Verbindungen.

### 3. Monitorliste, Kennzahlen, Zertifikate und Suche gegen den echten Dienst prüfen
* **Schritt:** Vergleiche nach erfolgreicher Verbindung alle Zahlen, Monitorzeilen, Antwortzeiten und Zertifikatshinweise auf der Seite `Uptime Kuma` direkt mit den Werten im echten Uptime Kuma.
* **Erwartetes Verhalten:**
  1. Kartenkopf: Zeigt den Kurznamen, den Link `Uptime Kuma öffnen` und das Gesamtabzeichen (`alles in Ordnung`, `keine Monitore`, Anzahl ausgefallener Monitore oder Anzahl laufender Monitore).
  2. Sechs Kennzahlen: `Laufen`, `Ausgefallen`, `Ausstehend`, `In Wartung`, `Pausiert` und `Unbekannt` stimmen mit Uptime Kuma überein (zum Beispiel `12` unter `Laufen`, Beispiel, dein Wert weicht ab).
  3. Monitorliste: Ausgefallene und ausstehende Monitore stehen oben, danach alphabetisch sortiert. Jede Zeile zeigt Name, Typ und bereinigtes Ziel (ohne Zugangsdaten und Suchteil), Antwortzeit in `ms` (zum Beispiel `24 ms`, Beispiel, dein Wert weicht ab) und Statusabzeichen (`läuft`, `ausgefallen`, `ausstehend`, `Wartung`, `pausiert` oder `unbekannt`).
  4. Zertifikate bei HTTPS-Monitoren: Abgelaufene Zertifikate zeigen `Zertifikat abgelaufen`, ungültige `Zertifikat ungültig`, am selben Tag ablaufende `Zertifikat läuft heute ab` und Zertifikate innerhalb von 14 Tagen ein gelbes Warnabzeichen.
  5. Suche und Leerfall: Ab 8 Monitoren erscheint `Monitor suchen` (ohne Treffer `Kein Monitor passt zur Suche.`); ohne Monitore steht dort `In Uptime Kuma ist noch kein Monitor angelegt.`.
  6. Zwischenspeicher: Antworten gelten 20 Sekunden; ein Klick auf `Aktualisieren` ruft sofort neu ab.
* **Fehlerfall:** Zähler oder Status weichen von Uptime Kuma ab, Zugangsdaten aus Monitor-URLs bleiben sichtbar, ausgefallene Monitore gehen am Ende der Liste unter oder `Aktualisieren` liefert veraltete Werte.

### 4. Optionale Status-Seite, 24-Stunden-Verfügbarkeit und letzte Ausfälle
* **Schritt:** Prüfe die Seite zunächst ohne eingetragenen Kurznamen einer Status-Seite (`status_page_slug`) und trage anschließend eine öffentliche Status-Seite aus Uptime Kuma ein. Vergleiche die 24-Stunden-Werte und Ausfälle mit Uptime Kuma.
* **Erwartetes Verhalten:** Ohne Status-Seite erscheint der Hinweis `Für die Verfügbarkeit der letzten 24 Stunden und die letzten Ausfälle trage unter Einstellungen → Erweiterungen → Uptime Kuma den Kurznamen einer Status-Seite ein.`. Mit Status-Seite (Abruf über `/api/status-page/`) zeigen Monitore dieser Seite zusätzlich die 24-Stunden-Verfügbarkeit mit zwei Nachkommastellen und Komma (zum Beispiel `99,85 %` mit `(24 Std.)`, Beispiel, dein Wert weicht ab). Der Abschnitt `Letzte Ausfälle` listet bis zu 10 letzte Ausfälle mit Zeitstempel in der Zeitzone von Deck und gekürzter Meldung; gab es keinen Ausfall, steht dort `In den letzten Messungen gab es keinen Ausfall.`. Auch der Betrieb allein mit öffentlicher Status-Seite ohne API-Schlüssel funktioniert lesend.
* **Fehlerfall:** Prozentwerte fehlen oder nutzen einen englischen Punkt, zusammenhängende Ausfall-Herzschläge fluten die Liste oder Zeiten erscheinen als rohe UTC-Angabe.

### 5. Übersichtskachel und Teilausfälle
* **Schritt:** Prüfe die Übersichtskachel `Uptime Kuma` (`widgets/status`, Aktualisierung alle 60 Sekunden) im Normalzustand, bei mindestens einem ausgefallenen Monitor sowie bei einem Teilausfall (gültiger API-Schlüssel, aber ungültiger Kurzname der Status-Seite).
* **Erwartetes Verhalten:** Laufen alle Monitore, meldet die Kachel `Der Monitor läuft` (bei einem Monitor) beziehungsweise die Gesamtanzahl laufender Monitore mit grünem Abzeichen `in Ordnung`. Ausgefallene Monitore erscheinen oben mit rotem Abzeichen `ausgefallen` (höchstens 30 Zeilen, darüber ein Abschlussverweis `Alle stehen auf der Seite „Uptime Kuma“.`). Fällt nur eine der beiden Quellen aus, zeigt die Seite die Fehlermeldung, blendet aber weiterhin die Daten der funktionierenden Quelle mit dem Hinweis `Angezeigt wird, was trotzdem zu lesen war.` ein.
* **Fehlerfall:** Ausgefallene Monitore erscheinen nicht in der Kachel, mehr als 30 Ausfälle sprengen die Kachel oder ein Tippfehler in der Status-Seite verdeckt alle lesbaren `/metrics`-Daten.

### 6. Fehlerfall: Falscher API-Schlüssel und ungültige Status-Seite
* **Schritt:** Hinterlege absichtlich einen ungültigen oder in Uptime Kuma deaktivierten API-Schlüssel. Teste getrennt davon eine nicht vorhandene sowie eine durch Anmeldung geschützte Status-Seite. Stelle danach den gültigen Zugang wieder her.
* **Erwartetes Verhalten:** Bei abgelehntem Schlüssel (HTTP 401/403 auf `/metrics`) melden Seite und Kachel den Zustand `auth_failed` mit dem roten Abzeichen `Anmeldung fehlgeschlagen`, dem Hinweis `hat den API-Schlüssel nicht akzeptiert.` und dem Verweis auf `Einstellungen → API-Schlüssel`. Auf der Seite stehen `Erneut versuchen` und für Administratoren `Einstellungen` bereit. Der Schlüssel erscheint niemals in Meldung oder Protokoll. Das Speichern eines neuen Schlüssels im Tresor verwirft den 20-Sekunden-Zwischenspeicher sofort. Eine unbekannte Status-Seite nennt den Hinweis `direkt nach /status/.`, eine geschützte Status-Seite meldet `verlangt eine Anmeldung und lässt sich so nicht lesen.`.
* **Fehlerfall:** Fehlerhafte Schlüssel zeigen unverständliche Rohfehler oder leaken den Schlüssel, oder ein neu gespeicherter Schlüssel greift erst nach Ablauf des Zwischenspeichers.

### 7. Fehlerfälle: Dienst nicht erreichbar, Zeitüberschreitung, Weiterleitungen und Größenlimit
* **Schritt:** Teste das Verhalten bei gestopptem Uptime Kuma (oder geschlossenem Port), bei blockiertem Antwortpaket (Zeitüberschreitung), bei einem nicht auflösbaren Namen, bei einer HTTP-Weiterleitung (3xx), bei abgeschaltetem `/metrics` (HTTP 404) und bei einer übergroßen Antwort (über 2 MB).
* **Erwartetes Verhalten:**
  1. Dienst nicht erreichbar: Seite und Kachel zeigen rot `nicht erreichbar` mit `lehnt die Verbindung ab. Läuft der Server, und stimmen Adresse und Port?`. Ist der Server bereits bei `/metrics` nicht erreichbar, entfällt der zweite Abruf der Status-Seite.
  2. Zeitüberschreitung: Es gelten 10 Sekunden je Verbindungs- und Leseschritt sowie 20 Sekunden als Gesamtfrist je Anfrage; danach erscheint `nicht erreichbar` mit `antwortet nicht (Zeitüberschreitung).`.
  3. Namensauflösung: Meldung enthält `Der Name in der Adresse lässt sich nicht auflösen. Prüfe die Schreibweise und das Netzwerk.`.
  4. HTTP-Weiterleitung (3xx): Deck folgt keiner Weiterleitung, damit der API-Schlüssel nicht an fremde Ziele gesendet wird; Meldung enthält `leitet auf eine andere Adresse um` und `Solchen Umleitungen folgt Nodvard Deck aus Sicherheitsgründen nicht.`.
  5. Falsche Adresse oder abgeschaltetes `/metrics`: Hinweis `Unter dieser Adresse antwortet kein Uptime Kuma oder /metrics ist abgeschaltet.` oder bei fehlenden Messreihen `liefert unter /metrics keine Messwerte.`.
  6. Antwortgrößen-Schutz: Antworten über 2 MB werden abgebrochen mit `schickt eine ungewöhnlich große Antwort`.
* **Fehlerfall:** Langsame Antworten blockieren das Backend unbegrenzt, Weiterleitungen leiten den API-Schlüssel weiter oder eine fehlerhafte Verbindung stört weitere eingetragene Verbindungen.

### 8. Selbstsigniertes Zertifikat und TLS-Prüfung
* **Schritt:** Verbinde Deck über `https://` mit einem Uptime Kuma mit selbstsigniertem Zertifikat, zuerst mit ausgeschaltetem und danach mit eingeschaltetem Schalter `Selbstsigniertes Zertifikat erlauben`. Teste zusätzlich eine Protokoll-Verwechslung (`https://` auf einen HTTP-Port).
* **Erwartetes Verhalten:** Bei ausgeschaltetem Schalter (Standard) lehnt Deck die Verbindung ab, bevor der API-Schlüssel gesendet wird, und meldet `Das Zertifikat wurde nicht akzeptiert.` mit Hinweis auf `Selbstsigniertes Zertifikat erlauben`. Mit aktiviertem Schalter (`tls_insecure_skip_verify`, Modulrecht net.outbound.insecure_tls) gelingt der Abruf. Eine Protokoll-Verwechslung liefert `Die Verschlüsselung passt nicht zum Port.`.
* **Fehlerfall:** Ein selbstsigniertes Zertifikat wird standardmäßig ohne Freigabe akzeptiert, oder der aktivierte Schalter ermöglicht die Verbindung nicht.

### 9. Verhalten nach Neustart von Deck
* **Schritt:** Starte Nodvard Deck bei eingerichteter Uptime-Kuma-Verbindung neu. Öffne danach die Seite `Uptime Kuma` und prüfe die Übersichtskachel.
* **Erwartetes Verhalten:** Alle Verbindungseinstellungen (Kurzname, `base_url`, optionaler `status_page_slug`, `tls_insecure_skip_verify`) und der API-Schlüssel im Tresor (`uptime-kuma-key`) bleiben vollständig erhalten. Der Arbeitsspeicher-Zwischenspeicher startet leer; Deck liest sofort aktuelle Daten von `/metrics` und gegebenenfalls der Status-Seite, ohne dass Einstellungen oder Schlüssel neu eingetragen werden müssen.
* **Fehlerfall:** Verbindungen oder Tresor-Schlüssel gehen beim Neustart verloren oder die Seite bleibt im Ladezustand hängen.

### 10. Konto ohne das nötige Recht (Zugriffsschutz)
* **Schritt:** Melde dich nacheinander mit einem Konto ohne `hosts.read` sowie mit einem Konto mit `hosts.read`, aber ohne `extensions.manage` an. Prüfe Seite, Kachel und direkte API-Aufrufe.
* **Erwartetes Verhalten:** Ohne `hosts.read` sind Seite und Kachel gesperrt; direkte Aufrufe von `/overview` und `/widgets/status` werden mit HTTP 403 abgewiesen und geben keine Monitornamen, Adressen oder Ausfallmeldungen preis. Mit `hosts.read` ohne `extensions.manage` sind Monitore und Ausfälle rein lesend sichtbar, während `Einstellungen` und `Jetzt einrichten` ausgeblendet bleiben und keinerlei Schreibaktionen angeboten werden.
* **Fehlerfall:** Konten ohne `hosts.read` erhalten Monitornamen oder Fehlermeldungen, oder Konten ohne `extensions.manage` sehen Verwaltungs-Schaltflächen.
