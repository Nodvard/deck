# Abnahme-Checkliste: Erweiterung qBittorrent

Diese Checkliste dient als Arbeitsblatt für den Test des Moduls qBittorrent an einer echten qBittorrent-Instanz. Verwende für alle praktischen Tests ausschließlich Testdateien aus freien, legalen Quellen (zum Beispiel ein offizielles Linux-Installationsabbild über dessen offiziellen Torrent). Das Modul arbeitet rein lesend (`GET`, ergänzt nur um `POST` für Anmeldung und Abmeldung) und kontaktiert selbst keine Tracker. Jeder Prüfpunkt beschreibt Schritt, erwartetes Verhalten und den Fehlerfall.

### 1. Leere Einrichtung und Hinweis ohne Verbindung
* **Schritt:** Rufe die Seite `qBittorrent` im Dashboard auf, ohne zuvor eine Verbindung eingerichtet zu haben.
* **Erwartetes Verhalten:** Die Oberfläche zeigt die Leeransicht `Noch keine Verbindung` mit dem Text `Trage qBittorrent unter Einstellungen → Erweiterungen → qBittorrent ein.` sowie für berechtigte Konten die Schaltfläche `Jetzt einrichten`. Konten ohne Verwaltungsrecht sehen statt der Schaltfläche den Text `Ein Administrator kann qBittorrent unter Einstellungen → Erweiterungen → qBittorrent eintragen.` Die Übersichtskachel blendet sich aus, wenn keine Verbindung eingetragen ist oder alle eingetragenen Verbindungen als `not_configured` gemeldet werden. Bei einem falschen Passwort meldet die Verbindung `auth_failed`. Die Kachel bleibt sichtbar und zeigt `Anmeldung fehlgeschlagen`. Verlangt qBittorrent eine Anmeldung, obwohl kein Passwort hinterlegt ist, zeigt die Karte den Zustand `not_configured` mit dem Abzeichen `nicht eingerichtet` und dem Knopf `Jetzt einrichten` (ohne Verwaltungsrecht den Text `Ein Administrator kann das unter Einstellungen → Erweiterungen → qBittorrent einrichten.`).
* **Fehlerfall:** Die Seite meldet unerwartete Verbindungsfehler statt der neutralen Leeransicht, der Knopf zur Einrichtung fehlt für berechtigte Konten, oder die Kachel zeigt eine Störung im leeren Zustand.

### 2. Adresse, Passwort im Tresor, Adressbindung und Subnetz-Ausnahme
* **Schritt:** Trage eine Verbindung mit Kurznamen, Adresse (probeweise auch mit angehängtem `/index.html`), Benutzernamen und Passwort im Tresor ein; prüfe anschließend eine Adressänderung sowie optional eine Instanz ohne Anmeldung im vertrauenswürdigen Subnetz.
* **Erwartetes Verhalten:**
  1. Adressprüfung: Zugelassen sind nur Adressen mit `http://` oder `https://` ohne Zugangsdaten in der Adresse. Ein kopiertes `/index.html` am Ende wird automatisch abgeschnitten, ein Unterpfad davor bleibt erhalten.
  2. Tresor und Protokoll: Das Passwort liegt ausschließlich verschlüsselt im Tresor unter `qbittorrent-password:<Kurzname>` und erscheint niemals in URLs, Fehlermeldungen oder Protokollen. Die Anmeldung erfolgt per `POST` auf `/api/v2/auth/login`; das Sitzungs-Cookie bleibt nur im Arbeitsspeicher. Ist ein Passwort hinterlegt, aber der Benutzername leer, meldet Deck `not_configured` mit Hinweis auf den fehlenden Benutzernamen.
  3. Adressbindung: Ändert man die eingetragene Adresse in den Einstellungen, wird das hinterlegte Passwort beim Speichern gelöscht und muss für das neue Ziel neu eingetragen werden (siehe Abschnitt G.9 der Erst-Einrichtung).
  4. Ohne Anmeldung: Erlaubt qBittorrent unter Optionen → WebUI die Einstellung `Authentifizierung für Clients im Subnetz überspringen` für das Netz von Deck, können Benutzername und Passwort leer bleiben.
  5. Nur lesend: Außer `/api/v2/auth/login` und `/api/v2/auth/logout` sendet das Modul nur `GET`-Anfragen und bietet keine Funktionen zum Hinzufügen, Pausieren oder Löschen von Torrents.
* **Fehlerfall:** Das Passwort taucht im Protokoll auf, das alte Passwort bleibt nach einer Adressänderung im Tresor stehen, oder die Oberfläche bietet schreibende Eingriffe auf Torrents an.

### 3. Version, Geschwindigkeit, Verbindungsstatus, Tempolimit und freier Platz
* **Schritt:** Vergleiche nach erfolgreicher Verbindung die Kopfzeile, die vier Hauptkacheln und ein vorübergehend aktiviertes Tempolimit mit den Werten in der Weboberfläche von qBittorrent.
* **Erwartetes Verhalten:**
  1. Version und Link: Über `/api/v2/app/version` und `/api/v2/app/webapiVersion` erscheinen Programm- und Web-API-Version (zum Beispiel Version v5.1.4 und Web-API 2.11.4, Beispiel, dein Wert weicht ab) sowie der Link `qBittorrent öffnen`.
  2. Geschwindigkeit und Tempolimits (`/api/v2/transfer/info`): Die Kacheln `Herunterladen` und `Hochladen` zeigen das aktuelle Tempo in 1024er-Schritten mit Komma bei Werten unter 10 (zum Beispiel 3,2 MB/s, Beispiel, dein Wert weicht ab). Bei gesetztem Tempolimit erscheint in gelber Schrift `Tempolimit` beziehungsweise `Alternative Tempolimits an` mit den jeweiligen Grenzen; auch die Kachel ergänzt den Hinweis `Tempolimit`.
  3. Verbindungsstatus: Die Kachel `Verbindung` zeigt `verbunden` (grün), `hinter Firewall` (gelb), `getrennt` (rot) oder `unbekannt` passend zur Statusleiste von qBittorrent.
  4. Freier Platz (`/api/v2/sync/maindata`): Die Kachel `Freier Platz` stimmt mit dem freien Speicher am Zielort von qBittorrent überein (zum Beispiel 420 GB, Beispiel, dein Wert weicht ab) oder zeigt `unbekannt`, falls qBittorrent noch keinen Wert ermittelt hat.
  5. Status-Abzeichen der Karte: Meldet `ruhig` (neutral ohne Datenverkehr), `aktiv` (grün bei Datenverkehr), `getrennt` (rot), die Fehlerzahl (gelb) oder `unvollständig` (gelb).
* **Fehlerfall:** Geschwindigkeiten, Verbindungsstatus oder freier Platz weichen deutlich von qBittorrent ab, Tempolimits bleiben unbemerkt, oder Größenangaben nutzen englische Dezimalpunkte.

### 4. Aktive Torrents mit Testdateien aus freien Quellen
* **Schritt:** Starte in qBittorrent den Download einer Testdatei aus einer freien, legalen Quelle (zum Beispiel ein aktuelles Debian- oder Ubuntu-Installationsabbild über den offiziellen Torrent), klicke auf `Aktualisieren` und vergleiche die Liste aktiver Torrents sowie den Ruhezustand ohne aktive Übertragungen.
* **Erwartetes Verhalten:**
  1. Ruhezustand: Ohne aktive Torrents zeigt der Abschnitt `Gerade bewegt sich nichts.`
  2. Aktive Liste (`/api/v2/torrents/info`): Es werden höchstens 50 aktive Torrents geladen, die schnellsten zuerst; gibt es mehr als 50, zeigt die Überschrift ein Pluszeichen und unter der Liste erscheint der Hinweis auf weitere Einträge.
  3. Angaben je Torrent: Name, Fortschritt in Prozent mit Fortschrittsbalken, Download- und Upload-Tempo, geschätzte Restzeit (nur beim Laden, unter einer Minute `< 1 Min.`, sonst Minuten, Stunden oder Tage), Dateigröße sowie das Zustandsabzeichen (`lädt`, `wartet auf Quellen`, `verteilt`, `pausiert`, `wartet`, `prüft`, `verschiebt`, `Fehler`) stimmen mit qBittorrent überein.
  4. Zwischenspeicher: Im Backend gilt eine Frist von 20 Sekunden; die Kachel lädt alle 60 Sekunden neu, `Aktualisieren` umgeht den regulären Zwischenspeicher.
* **Fehlerfall:** Laufende Torrents fehlen, die Sortierung nach Geschwindigkeit stimmt nicht, die Restzeit erscheint mit absurden Werten bei unendlicher Dauer, oder mehr als 50 Einträge werden unbegrenzt ausgegeben.

### 5. Anzahl je Zustand und Schutz bei großen Torrent-Listen
* **Schritt:** Vergleiche die Zähler im Abschnitt der Torrents mit den Filterzahlen in qBittorrent (teste dabei auch pausierte oder gestoppte Torrents sowie einen leeren Zustand).
* **Erwartetes Verhalten:**
  1. Leerer Bestand: Ohne Torrents erscheint `Noch keine Torrents.`
  2. Fünf Zustandsgruppen: Die Gesamtzahl und die Kacheln `Laden`, `Verteilen`, `Pausiert` (inklusive der ab qBittorrent 5 genutzten Zustände `stoppedDL` und `stoppedUP`), `Fehler` (gelb hervorgehoben ab einem Fehler) und `Weitere Zustände` (`Wartend, in Prüfung, beim Verschieben oder unbekannt.`) stimmen rechnerisch mit qBittorrent überein (zum Beispiel 12 Torrents insgesamt, Beispiel, dein Wert weicht ab).
  3. Schutzgrenze von 8 MB: Ist die Antwort von `/api/v2/sync/maindata` größer als 8 MB, bricht Deck das Lesen ab, zeigt unter `notes` den Hinweis `Anzahl je Zustand und freier Platz sind unbekannt:` (samt Begründung der 8-MB-Grenze) und pausiert diese Abfrage für 600 Sekunden (10 Minuten), während Geschwindigkeit und aktive Torrents weiter funktionieren.
* **Fehlerfall:** Zustände ab qBittorrent 5 (`stoppedDL`, `stoppedUP`) werden nicht unter `Pausiert` gezählt, die Summe passt nicht zum Bestand, oder eine sehr große Antwort überlastet das Backend.

### 6. Teilausfälle und Fehlertoleranz
* **Schritt:** Lass nach erfolgreicher Versionsabfrage einen Abschnitt fehlschlagen. Prüfe getrennt einen Lesefehler (etwa HTTP 500 bei `/api/v2/sync/maindata`) und eine abgelehnte Neuanmeldung während einer Abschnittsabfrage.
* **Erwartetes Verhalten:** Bei einem Lesefehler bleiben die erfolgreich gelesenen Bereiche sichtbar. Die betroffenen Abschnitte werden in gelber Schrift genannt, und die Karte zeigt `unvollständig`. Lehnt qBittorrent die Neuanmeldung ab, meldet die Karte `auth_failed` mit dem roten Abzeichen `Anmeldung fehlgeschlagen`. Die Version bleibt sichtbar, die Abschnittsdaten entfallen.
* **Fehlerfall:** Ein einzelner Lesefehler verdeckt erfolgreich geladene Bereiche oder eine abgelehnte Neuanmeldung wird als bloßer Teilausfall angezeigt.

### 7. Falscher Zugang, 30-Minuten-Lesepause und Wechsel der Zugangsdaten
* **Schritt:** Trage absichtlich ein falsches Passwort im Tresor ein, lade die Seite, prüfe die Lesepause und wechsle anschließend zurück auf die gültigen Zugangsdaten.
* **Erwartetes Verhalten:**
  1. Abgelehnte Anmeldung: qBittorrent weist die Anmeldung ab (bis Version 5.1 mit HTTP 200 und `Fails.`, ab Version 5.2 mit HTTP 401; nach zu vielen Versuchen HTTP 403 wegen IP-Sperre). Die Verbindung wechselt auf `auth_failed` mit dem roten Abzeichen `Anmeldung fehlgeschlagen`.
  2. Lesepause von 30 Minuten: Um eine IP-Sperre durch qBittorrent (Vorgabe: fünf Fehlversuche) zu vermeiden, fragt Deck 1.800 Sekunden (30 Minuten) lang nicht erneut an. Der Knopf `Erneut versuchen` wird ausgeblendet, und ein Klick auf `Aktualisieren` umgeht die Lesepause nicht.
  3. Wechsel der Zugangsdaten: Sobald ein neues Passwort im Tresor gespeichert wird, meldet Deck eine vorhandene Sitzung über `/api/v2/auth/logout` ab, verwirft Zwischenspeicher und Lesepause sofort und verwendet beim nächsten Abruf die neuen Zugangsdaten. Auch `Verbindung testen` in den Einstellungen und gespeicherte Einstellungsänderungen heben die Lesepause sofort auf.
* **Fehlerfall:** Deck sendet in kurzer Folge weitere Anmeldeversuche und sperrt die eigene Adresse in qBittorrent, oder die 30-Minuten-Lesepause bleibt nach dem Hinterlegen des richtigen Passworts bestehen.

### 8. Dienst nicht erreichbar, Zeitüberschreitung, Weiterleitungen und Proxy-Prüfungen
* **Schritt:** Teste gestopptes qBittorrent oder falschen Port, eine blockierte Verbindung bis zur Zeitüberschreitung, eine HTTP-Weiterleitung (3xx) sowie eine Abweisung durch Host-Header- oder Cookie-Filter.
* **Erwartetes Verhalten:**
  1. Nicht erreichbar: Bei gestopptem Dienst oder falschem Port erscheint das rote Abzeichen `nicht erreichbar` mit dem Text `lehnt die Verbindung ab. Läuft qBittorrent, und stimmen Adresse und Port (meist 8080)?` Ein unbekannter Rechnername meldet einen Fehler bei der Namensauflösung.
  2. Zeitüberschreitung: Drei Grenzen gelten getrennt: 10 Sekunden je Verbindungs- oder Leseschritt, 30 Sekunden je HTTP-Anfrage und 50 Sekunden für die gesamte Abfrage einer Verbindung (20 Sekunden bei `Verbindung testen`). Nach Ablauf zeigt die Karte `nicht erreichbar` und `antwortet nicht (Zeitüberschreitung). Prüfe Adresse und Port und ob qBittorrent läuft.`
  3. Weiterleitungen und Antwortgröße: HTTP-Weiterleitungen (3xx) werden blockiert (`leitet auf eine andere Adresse um`), ohne das Weiterleitungsziel anzuzeigen. Antwortgrenzen greifen bei 1 MB (Version, Anmeldung, Transfer), 4 MB (aktive Torrents) und 8 MB (Gesamtliste).
  4. Host-Header und Proxy-Cookies: Lehnt qBittorrent eine Anfrage mit HTTP 401 ab, weist die Meldung auf die Host-Header-Prüfung (`Server-Domänen`) und CSRF-Einstellungen hin. Entfernt ein Proxy das Sitzungs-Cookie, erscheint ein eigener Hinweis darauf.
* **Fehlerfall:** Das Backend wartet ohne `Zeitüberschreitung`, Weiterleitungen werden still befolgt, oder Proxy-Probleme erzeugen unverständliche Ausnahmen.

### 9. Selbstsigniertes Zertifikat und Verschlüsselung
* **Schritt:** Verbinde eine qBittorrent-Instanz über `https://` mit selbstsigniertem Zertifikat zunächst ohne Ausnahme, danach mit eingetragenem SHA-256-Fingerabdruck (inklusive Probe mit verändertem Zertifikat) sowie mit dem Schalter für selbstsignierte Zertifikate; prüfe zusätzlich eine Protokoll-Verwechslung (`http://` auf HTTPS-Port oder umgekehrt).
* **Erwartetes Verhalten:**
  1. Zertifikatsprüfung: Ohne Fingerabdruck und ohne Ausnahme wird das selbstsignierte Zertifikat mit klarem Hinweis abgewiesen.
  2. Fingerabdruck: Mit passendem SHA-256-Fingerabdruck gelingt die Verbindung. Zeigt der Server ein anderes Zertifikat, bricht Deck sofort mit `zeigt ein anderes Zertifikat als das gemerkte (Fingerabdruck).` ab, ohne das Passwort zu senden.
  3. Schalter im eigenen Netz: `Selbstsigniertes Zertifikat erlauben` ermöglicht die Verbindung ohne Fingerabdruck, wirkt aber nicht, solange ein Fingerabdruck eingetragen ist.
  4. Protokoll-Verwechslung: Ein falscher Mix aus `http://` und `https://` erzeugt einen klaren Verschlüsselungshinweis statt eines allgemeinen Netzwerkfehlers.
* **Fehlerfall:** Ein selbstsigniertes Zertifikat wird ungeprüft angenommen, eine Zertifikatsänderung bleibt unbemerkt, oder das Passwort wird vor der Zertifikatsprüfung übertragen.

### 10. Neustart von Deck und Rechteprüfung (Konto ohne Leserecht)
* **Schritt:** Starte Nodvard Deck neu und prüfe anschließend die Seite `qBittorrent`. Melde dich danach einmal mit einem Konto mit `hosts.read` (ohne `extensions.manage`) und einmal mit einem Konto ohne `hosts.read` an.
* **Erwartetes Verhalten:**
  1. Nach Neustart von Deck: Beim Herunterfahren versucht das Modul bis zu 5 Sekunden lang, aktive Sitzungen per `/api/v2/auth/logout` abzumelden. Einstellungen und Tresor-Passwort bleiben über den Neustart erhalten; Zwischenspeicher, Sitzungen und Pausen starten leer, und die Seite meldet sich nach dem Neustart selbstständig wieder an.
  2. Nur Leserecht (`hosts.read` ohne `extensions.manage`): Seite und Kachel sind sichtbar (einschließlich der Namen aktiver Torrents), aber die Schaltflächen `Einstellungen` und `Jetzt einrichten` werden ausgeblendet.
  3. Konto ohne Leserecht (`hosts.read`): Kein Zugriff auf die Seite `qBittorrent`, die Kachel oder die Endpunkte `/overview` und `/widgets/status`; Namen aktiver Torrents und Übertragungsraten bleiben vollständig verborgen.
* **Fehlerfall:** Nach dem Neustart sind Zugangsdaten verloren oder alte Sitzungen werden nicht sauber erneuert, oder Konten ohne Leserecht können Torrent-Namen einsehen.
