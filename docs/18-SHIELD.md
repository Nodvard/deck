# Nodvard Shield

## CVE-Abgleich und externe Prüfung aus dem Heimnetz

In der Shield-Übersicht stehen je Server zwei Karten. **CVE-Abgleich** zeigt installierte Pakete mit bekannten
Sicherheitslücken: Paketname, installierte Version, CVE, Schwere und die Version mit der Behebung, sofern bekannt.
Die Karte zählt hohe und kritische Funde. **Updates ansehen** öffnet die Update-Zentrale für diesen Server.
Ein Fund installiert keine Updates. Eine fehlgeschlagene oder nicht unterstützte Prüfung gilt nicht als Entwarnung.

Je Quellpaket führt Shield höchstens 100 Funde einzeln auf, die schwersten zuerst. Darunter steht, wie viele weitere es
in welchen Paketen gibt; die Zahlen für hohe und kritische Funde zählen alle mit. Zehntausende Funde auf einmal
stammen meist von alten Kernelpaketen, die noch installiert sind. Sie verschwinden mit der nächsten Prüfung, nachdem du
diese Pakete entfernt hast.

Bei einer Anmeldung ohne root liest Shield die Paketliste per Hilfsskript, wenn dessen Prüfsumme mit der des
mitgelieferten Skripts übereinstimmt und `sudo -n` beim Aufruf `version` eine ausreichende Version meldet.
Scheitert diese Vorprüfung, fragt Shield die Pakete direkt mit `dpkg-query` oder `rpm` ab, je nach Zugriffsrechten
mit oder ohne `sudo`. Scheitert nach bestandener Vorprüfung der Helferaufruf `package-inventory`, meldet Shield
einen Lesefehler. Paketnamen und Versionen gehen nur vom verwalteten Server an Deck.
Deck lädt öffentliche Sicherheitsdaten, speichert sie für 24 Stunden
und gleicht lokal ab. Es übermittelt keine Paketlisten, Paketnamen oder installierten Versionen an die Anbieter.
Ein Konto bei einem externen Sicherheitsdienst ist nicht nötig. Berücksichtigt werden die Distribution und ihre
Version sowie die Paketversionen einschließlich Epoch und Distributionszusätzen.

Die Daten stammen aus dem [Debian Security Tracker](https://security-tracker.debian.org/tracker/data/json),
den [öffentlichen Ubuntu-Sicherheitsdaten](https://documentation.ubuntu.com/security/security-updates/osv/) und
den [Red-Hat-Sicherheitsdaten](https://access.redhat.com/security/data).
Für Fedora werden öffentliche Bodhi-Sicherheitsmeldungen verwendet, da kein offizieller OVAL-/CSAF-Feed
verfügbar ist. Sie erfassen veröffentlichte Sicherheitsupdates; noch nicht veröffentlichte Behebungen und
Meldungen ohne zuordenbare CVE sind damit nicht vollständig abgedeckt.
Debian wird nach Distributionscodename abgeglichen, Ubuntu über die offiziellen JSON-Daten im OSV-Archiv. Bei beiden
meldet Shield nur Lücken, für die ein Update bereitsteht. Lücken ohne verfügbare Korrektur nennt die Karte als Zahl,
denn gegen sie hilft noch kein Update.

Ubuntu-Versionen, für die keine oder kaum noch Korrekturen ohne Ubuntu Pro erscheinen, zeigt Shield als nicht unterstützt
an. Das betrifft Versionen nach dem Ende der allgemeinen Unterstützung, derzeit 20.04 und älter sowie 25.04 und 25.10.
Das Archiv nennt für sie teils weiter neue Lücken, die Korrekturen stehen aber nur in den Daten von Ubuntu Pro (ESM), und
diese wertet Shield nicht aus. Shield kann den Stand eines solchen Servers deshalb nicht bewerten, auch nicht mit aktivem
Ubuntu Pro, und zeigt dort auch keine älteren Lücken an, für die es noch ein freies Update gibt. Damit Shield den Server
wieder prüfen kann, wechsle auf eine Ubuntu-Version, die noch allgemeine Sicherheitsupdates erhält.

Das Ubuntu-Archiv ist komprimiert rund 75 MB und entpackt rund 14 GiB groß. Shield fragt höchstens einmal am Tag nach
einem neuen Stand und liest das Archiv nur, wenn es sich geändert hat. Daraus entsteht im Deck-Datenordner ein Index von
rund 10 MB, den alle Ubuntu-Server gemeinsam nutzen; das Archiv selbst wird danach gelöscht. Der Aufbau dauert einige
Minuten, auf kleinen Rechnern länger, und die erste Prüfung des Tages wartet darauf. Größe, Zeit und Arbeitsspeicher sind
dabei begrenzt. Einzelne ungültige oder zu große Meldungen lässt Shield aus und nennt ihre Anzahl; soweit vorhanden,
gelten für sie die Angaben aus dem letzten vollständigen Stand. Ist das Archiv als Ganzes nicht lesbar oder die Quelle
nicht erreichbar, verwendet Shield den letzten geprüften Stand und nennt dessen Alter. Dasselbe unlesbare Archiv liest
Shield erst nach einer Stunde erneut. Einen beschädigten Index baut Shield noch während derselben Prüfung neu auf.
Nennt das Archiv seit 90 Tagen keine neuen Korrekturen, gilt es als veraltet und die Prüfung als unvollständig.

RHEL 8 und 9 verwenden OVAL einschließlich noch
nicht behobener Lücken, RHEL ab Version 10 die veröffentlichten CSAF-Sicherheitsmeldungen. Noch nicht behobene
Lücken sind in diesen CSAF-Meldungen nicht vollständig enthalten. Nicht mit der Paketliste prüfbare OVAL-Regeln
und nicht eindeutig zuordenbare Produktvarianten erscheinen als Prüfproblem.
Drittanbieterpakete und nicht unterstützte Distributionsstände können außerhalb der Datenquellen liegen.

Der CVE-Abgleich unterstützt ausschließlich Debian, Ubuntu, RHEL und Fedora mit passenden Sicherheitsdaten.
Nicht unterstützt werden alle anderen Distributionen, darunter Alpine, Arch Linux, openSUSE, SLES,
Rocky Linux, AlmaLinux, CentOS sowie Debian- und Ubuntu-Ableger wie Linux Mint, Kali Linux und Raspbian.
Shield zeigt diese Prüfungen als nicht unterstützt an; das ist keine Entwarnung.

Die **Externe Prüfung** baut von Deck aus kurze TCP-Verbindungen zu gängigen und bekannten Dienstports des Servers auf
(höchstens 128 Ports mit vier gleichzeitigen Verbindungen). Der erste erfolgreiche Lauf bildet den Vergleichsstand.
Später zusätzlich offene Ports erscheinen als Warnung. Ein fehlgeschlagener Lauf ersetzt diesen Vergleichsstand nicht.
Geprüft wird aus dem Heimnetz, also von dem Rechner aus, auf dem Deck läuft, nicht aus dem Internet. Ob ein Port
aus dem Internet erreichbar ist, hängt zusätzlich von Router und Portfreigaben ab und wird nicht geprüft.
UDP wird nicht erfasst. Unter **Erweitert → Alle TCP-Ports prüfen** kannst du alle 65.535 TCP-Ports prüfen lassen,
bekannte Dienstports zuerst, höchstens 90 Sekunden mit bis zu 128 gleichzeitigen Verbindungen. Diese Option ist
standardmäßig aus: Sie erzeugt viele Verbindungen und kann Firewall- oder Einbruchschutzmeldungen auslösen.
Wechselnde Dienstports können wiederholt als neu erreichbar erscheinen.
Bei erreichter Zeitgrenze bleiben gefundene Ports sichtbar und die Zahl der geprüften Ports wird genannt.
Antwortet der Server auf mindestens einem Port, wird das Teilergebnis mit Warnhinweis gespeichert und nur anhand
der tatsächlich geprüften Ports verglichen. Ungeprüfte Ports behalten ihren bisherigen Vergleichsstand.
Antwortet der Server gar nicht oder schlagen andere Teilprüfungen fehl, bleibt der bisherige Vergleichsstand erhalten.

Für bekannte HTTPS-Dienste prüft Shield Ablauf, Aussteller, passenden Hostnamen, Vertrauen und schwache
TLS-Protokolle. Zertifikate mit weniger als 14 Tagen Restlaufzeit, selbstsignierte Zertifikate und Abweichungen
beim Hostnamen werden erklärt. Selbstsigniert bedeutet, dass die Gegenstelle ihr Zertifikat selbst bestätigt;
das kann im eigenen Netz beabsichtigt sein, ersetzt aber keine unabhängige Bestätigung ihrer Identität.
Kann Deck eine Protokollprüfung nicht ausführen, steht das in der Karte. Ein unbekanntes Ergebnis gilt nicht als sicher.

**Jetzt prüfen** startet beide Leseprüfungen. Der erste Abruf der Sicherheitsdaten kann länger dauern.
Die Außenprüfung lässt sich je Server sowie unter **Shield-Einstellungen → Außenprüfung erlauben** ausschalten.
Dann finden auch bei manuellen Prüfungen keine Verbindungen dafür statt. Ein vorhandenes Ergebnis bleibt mit
seinem ursprünglichen Zeitpunkt sichtbar. Während eines Laufs sind doppelte Starts und Änderungen am Schalter gesperrt.

Der gemeinsame Zeitplan **CVE-Abgleich und Außenprüfung** läuft standardmäßig täglich um 06:30 Uhr in der
Zeitzone der Installation. Zeit und automatische Ausführung lassen sich in den Shield-Einstellungen ändern.
Es gelten dieselben ausgewählten Linux-Server mit SSH-Zugang wie im Virenschutz.
Beide Prüfungen lesen nur. Sie ändern keine Pakete, Firewall-Regeln oder Zertifikate auf den Servern.
Zum Anzeigen genügt `soc.read`, zum Starten und Umschalten je Server wird `soc.manage` benötigt.

## Automatische Quarantäne

Die automatische Quarantäne ist ab Werk aus. Findet ein Scan oder der Echtzeit-Wächter Schadsoftware, bleibt der
Fund offen und du bekommst eine Meldung. Unter **Quarantäne** verschiebst du ihn per Knopf, gibst ihn frei oder
löschst ihn. Wer möchte, dass Funde sofort weggesperrt werden, schaltet in den Shield-Einstellungen **Funde
automatisch in die Quarantäne verschieben** ein. Das ist umkehrbar, kann aber auch eine Datei treffen, die ein
Programm noch braucht.

Hat Shield schon gearbeitet (Scans, Funde, Audits, Einbruchschutz oder Vorfälle), ändert sich nichts: Deck
speichert beim ersten Start der neuen Version den bisherigen Wert „an“ ausdrücklich. Gespeicherte Einstellungen
allein zählen nicht, und wo Shield noch nie geprüft hat, gilt der neue Standard „aus“. Ein gespeicherter Wert wird
nie überschrieben.

## Virenscans, Fundliste und Ausnahmen

Das Zeitlimit für Tiefenscans stellst du in den Shield-Einstellungen zwischen 1 und 168 Stunden ein; der Standard
bleibt 4 Stunden. Nach einer SSH-Zeitüberschreitung weist Deck darauf hin, wenn der Scan auf dem Server weiterlaufen
kann. Scan-Abbrüche nennen einen bestätigten SSH-Verbindungsabbruch, einen Deck-Neustart oder ein Zeitlimit und zeigen
den Grund in der Scanliste, in der Fundnotiz und in der Push-Nachricht. Ohne eindeutigen Hinweis bleibt der Grund
unbekannt. Lehnt der Server die SSH-Sitzung oder den Befehl ab oder bricht die Verbindung beim Öffnen ab, meldet Shield
einen fehlgeschlagenen Scanstart. Die Rohausgabe von Virenscans ist nur mit dem Recht zum Ausführen von Serverbefehlen
sichtbar.

Shield lädt Fundlisten in Seiten mit höchstens 1000 Einträgen nach. Viele Funde auf einem Server verdrängen die Funde
anderer Server nicht aus der gefilterten Liste. Das Nachladen bleibt auch dann lückenlos, wenn eine andere Sitzung
bereits geladene Funde schließt. Schlägt das Nachladen fehl, bleiben die geladenen Funde bedienbar und du kannst den
Abruf wiederholen.

Funde des Echtzeit-Wächters liest Shield auch während eines Tiefenscans ein. In der Quarantäne-Ansicht stellst du den
Viren-Wächter je Server auf Intervall und anschließend wieder auf Echtzeit um. Nach einem Wechsel des SSH-Ziels oder
bei einem älteren Wächter ohne gespeichertes SSH-Ziel lösen Admins dort nach Bestätigung, dass der bisherige Wächter
außer Betrieb ist, die Bindung und schalten die Echtzeitprüfung neu ein. Offene Funde in ausgenommenen Ordnern schließt
Shield auf allen Servern und kennzeichnet sie in der Übersicht; hebst du die Ausnahme auf, öffnet Shield sie wieder,
sofern kein aktiver Fund für dieselbe Datei vorliegt. Mit „Wieder beachten“ geöffnete Funde bleiben nach dem Speichern
anderer Einstellungen und nach einem Neustart offen. Funde mit unsicherem Dateipfad bleiben auch in ausgenommenen
Ordnern offen und zeigen ihre Warnung auch bei vorhandener Quarantäne-Notiz. Eine Ausnahme für `/` verhindert das
Verschieben in die Quarantäne. Gegen Fehlalarme durch mitgelieferte Pentest-Werkzeuge kannst du deren vorgegebene
Ordner einschließlich der Kali-ExploitDB-Dateien nach Rückfrage ausnehmen; Shield prüft zuvor Eigentümer, Schreibrechte
und eingehängte Laufwerke für das jeweilige SSH-Ziel.

ClamAV und Lynis meldet Shield erst mit gültiger Versionsausgabe als installiert und zeigt den Systemdienst getrennt
an, unter OpenRC auch für automatische Signaturupdates. Schlägt ein Signaturupdate fehl, zeigt Shield eine eigene
Fehlermeldung. Auf Servern mit OpenRC oder ohne unterstützten Systemdienst zeigt Shield, wie du die Signaturen von Hand
aktualisierst.

Die Installation von ClamAV, Lynis und Fail2ban läuft auch weiter, wenn sich die Paketlisten nicht ganz laden lassen,
etwa wegen einer unerreichbaren Zusatzquelle; auf Alpine Linux lädt Shield vorher den Paketindex. Bei ClamAV und Lynis
meldet Shield „Erledigt“ erst, wenn die Statusabfrage das Programm danach auch findet. Scheitert die Installation, nennt
Shield den Grund, wenn es ihn kennt: Fehlt das Paket in den Paketquellen des Servers, etwa Lynis bei Alpine Linux (dort
nur in „edge/testing“), zeigt Shield das an. Sind die Paketlisten leer, weil die Quellen nicht erreichbar sind, bleibt es
bei der allgemeinen Meldung. Das Hilfsskript hat dafür die Version 49. Für diese Installation führst du den
Einrichtungsbefehl nur auf Servern erneut aus, deren Konto sudo ausschließlich für den Shield-Helfer nutzen darf; bei root
oder vollem sudo läuft der Befehl von Deck direkt mit der neuen Logik. Die [SSH-Härtung](18-SSH-HAERTUNG.md) und die
Fail2ban-Einstellungen brauchen das Hilfsskript in Version 49 dagegen auch bei vollem sudo. Führe den Einrichtungsbefehl
dafür nach dem Update erneut aus. Meldet sich Deck als root an, ist nichts zu tun.

## Update-Suche, Update-Zentrale und Tagesbericht

Die Update-Suche verwendet feste Meldungen für Verbindungsfehler. Ihre Zeitgrenze umfasst auch die zusätzliche Prüfung
des Deck-Servers. Antwortet ein Server bei der Paket- oder Deck-Abfrage nicht, endet die Suche mit einem sichtbaren
Zeitüberschreitungsgrund; hängt schon der SSH-Verbindungsaufbau, kann die Suche länger dauern. Fehlgeschlagene
Prüfungen erscheinen auch im Auftragsstatus als Fehler. Gespeicherte Fehler übersprungener Server lassen den
Tagesauftrag nicht fehlschlagen und sind im Tagesbericht als gespeicherte Stände erkennbar. Unvollständige oder
unlesbare Ergebnisse der Paketprüfung ersetzen den letzten bekannten Update-Stand nicht; Shield nennt den Server und
den betroffenen Prüfschritt.

Pro Server lässt Shield höchstens eine offene Update-Aktion zu. Ein von Hand gestarteter Update-Job nutzt die
Freigaberegeln der Update-Zentrale, wartet sofort freigegebene Installationen der Reihe nach ab und nimmt den
Deck-Server zuletzt dran. Antwortet ein Server bei der Deck-Erkennung zu spät, laufen automatische Updates für die
übrigen Server weiter. Solange ein ausgelöster Neustart aussteht, startet Shield auf diesem Server keine
Paketinstallation. Die Update-Zentrale zeigt ausstehende Neustarts auch für Server an, deren Paketstand noch nie
geprüft wurde. Ein zurückgestellter Neustart bleibt freigabepflichtig, bis eine nach dem Update-Abschluss begonnene
Prüfung keinen Neustartbedarf mehr meldet. Vor jedem automatischen Neustart prüft Shield den jüngsten Paketlauf erneut;
ein laufender oder fehlgeschlagener Paketlauf hält auch einen aufgeschobenen Neustart an.

Alle Shield-Jobs, einschließlich des Wochenberichts, brauchen beim Start über die Jobliste das Recht zur
Shield-Verwaltung. Virenscans, der Echtzeit-Wächter und automatische Updates brauchen zusätzlich das Ausführungsrecht
für Server. Für Helferaufrufe prüft Shield das installierte Hilfsskript gegen die Prüfsumme der mitgelieferten
Version 49. Ältere Helfer werden auch zum Abfragen laufender Updates nicht mehr angenommen. Darf das Serverkonto nur `sudo`
für den Shield-Helfer nutzen, führe den Server-Einrichtungsbefehl erneut aus, um den Helfer auf Version 49 zu
aktualisieren. Für die SSH-Härtung und die Fail2ban-Einstellungen gilt das auch bei vollem `sudo`.

## Portprüfung und Container-Portfreigaben

Wechselnde hohe Ports eines erkannten Home-Assistant-Containers fasst Shield pro Protokoll zusammen. Weitere
öffentliche Ports lösen eine Warnung aus, bis du die Portgruppe ausdrücklich bestätigst; das Bestätigen eines lokalen
Hinweises gibt lokale Ports frei. Portfreigaben bindet Shield an die Docker-Container-ID und verlangt einen Nachweis,
dass der beobachtete Socket zum Container gehört. Neue Instanzen und alte Freigaben nach Namen brauchen eine neue
Bestätigung.

Alte Einzelport-Freigaben gelten nur lokal, wenn Shield den Port zuerst nur lokal vorfindet; wird der Port im Netz
erreichbar, warnt Shield. Übernimmt ein eigenständiger Dienst einen Containerport, meldet Shield ihn. Scheitert die
Portprüfung, behält Shield den gespeicherten Stand und zeigt den Fehler in der Sicherheitskachel und im
Morgen-Briefing an.

## Nodvard KI: Anbieter einrichten

Unter **Einstellungen → Erweiterungen → Nodvard Shield** wählst du den Anbieter.
**Ollama (lokal)** bleibt die Voreinstellung. Für OpenRouter, vLLM oder llama.cpp wählst du
**OpenAI-kompatibel** (`openai_compat`). Trage die Basis-URL und den genauen Modellnamen ein.
Für einen Dienst im selben Netzwerk-Namensraum wie Deck kannst du zum Beispiel
`http://127.0.0.1:8080/v1` verwenden. Shield erreicht aus dem Loopback-Bereich nur `127.0.0.1`
und `::1`. Zeigt dein Rechnername über `/etc/hosts` auf `127.0.1.1` (wie oft unter Debian),
sperrt Shield die Verbindung. Verwende dann eine der beiden erlaubten Adressen, sofern der Dienst
dort lauscht. Läuft Deck in einem Container, beziehen sich diese Adressen auf dessen Netzwerk-Namensraum.
Verwende für Verbindungen über das Heimnetz HTTPS, damit der API-Schlüssel verschlüsselt übertragen wird.

Der Anbieter muss `POST /v1/chat/completions` ohne Streaming unterstützen. Ein bereits vorhandenes
`/v1` wird nicht doppelt angehängt; ein Anbieterpräfix vor `/v1` bleibt erhalten.

Den Token hinterlegst du im zugehörigen **Tresor-Feld**. Er gehört weder in die Basis-URL noch in
den Modellnamen. Lokale Anbieter ohne Anmeldung benötigen keinen Token. Haupt- und Ersatz-Server
eines Anbieters verwenden denselben Token. Trage einen Ersatz-Server deshalb nur ein, wenn er
denselben Zugang verwenden darf. Das Ersatzmodell wird genutzt, wenn das Hauptmodell nicht antwortet.
Ohne Ersatz-Server bleibt ein Ausfall des Hauptmodells als nicht erreichbare Verbindung erkennbar.

Speichere die Einstellungen und den Token, bevor du **Verbindung testen** drückst. Der Test nutzt
die gespeicherte Konfiguration, sendet eine kleine Anfrage und zeigt Antwortzeit sowie Modell an.
Falls `GET /v1/models` verfügbar ist, erscheint auch die Modellliste. Eine fehlende Modellliste
verhindert die Nutzung nicht; der Modellname lässt sich von Hand eintragen. Bei abgelehnten
Zugangsdaten prüfst du den Token im Tresor, bei Zeitüberschreitung Adresse, Port und Erreichbarkeit
aus Deck. Der Test benötigt das Recht, Einstellungen zu ändern.

Bei einer öffentlichen Basis-URL erscheint automatisch **Daten verlassen dein Netz**.
Das gilt auch für einen öffentlichen Ersatz-Server. Bei localhost, privaten IP-Netzen und
Tailscale-Namen entfällt dieser Hinweis. Er beschreibt die eingetragene Adresse, keine Prüfung
des Anbieters: Auch ein privater Server kann Anfragen weiterleiten. An den gewählten Haupt- oder
Ersatzserver gehen die jeweilige Anfrage und die dafür zusammengestellten Server- oder Containerdaten,
darunter Servernamen und bei der Container-Analyse auch Protokollauszüge. Die gesamte Deck-Datenbank
wird dafür nicht übertragen. Ein hinterlegter Anbieter-Token wird zur Anmeldung verwendet.
Ohne eingerichtete Adresse findet kein Aufruf statt. Bei externen Anbietern verlassen diese Daten
dein Netz. Prüfe vor der Nutzung, welche Daten du dorthin senden möchtest.

## Fail2ban je Server einstellen

Unter **Shield → Einbruchschutz** enthält jeder Server mit installiertem Fail2ban eine Karte
**Fail2ban-Einstellungen**. Beim Öffnen liest Shield den aktuellen Stand vom Server. Die Sperrdauer
(`bantime`) und Fundzeit (`findtime`) stehen in Sekunden, die Versuche (`maxretry`) als Anzahl.
Wer innerhalb der Fundzeit diese Zahl fehlgeschlagener Anmeldungen erreicht, wird für die Sperrdauer gesperrt.
Zeiten dürfen zwischen 1 und 31.536.000 Sekunden liegen, Versuche zwischen 1 und 1.000.
Ist der Dienst oder der SSH-Jail nicht erreichbar, zeigt die Karte gespeicherte eigene Einstellungen und
ansonsten Standardwerte mit einem Hinweis. Zum Aktivieren muss der Fail2ban-Dienst laufen.

Unter **Weitere Ausnahmen** lassen sich IPv4- und IPv6-Adressen sowie Netze in CIDR-Schreibweise eintragen,
jeweils eine Ausnahme je Zeile. Shield ergänzt automatisch die SSH-Quelladresse, die der Server für seine
Verbindung mit Deck meldet. Diese Adresse ist sichtbar und nicht entfernbar. Sie stammt aus der SSH-Verbindung,
unabhängig von der Adresse des Browsers. Ist sie unbekannt oder hat sie sich seit der Freigabe geändert,
übernimmt Shield nichts. Dann die Karte schließen und die Seite neu laden.

`sshd` ist verpflichtend. Weitere in der Jail-Konfiguration des Servers erkannte Jails lassen sich auswählen.
Die gewählten Jails erhalten dieselben Zeiten, Versuche und Ausnahmen. Abgewählte erkannte Jails werden in der
eigenen Datei deaktiviert. Überschreibt eine andere Konfigurationsdatei die Deck-Ausnahme, lehnt Shield die
Übernahme ab. Maßgeblich ist dabei die mit `fail2ban-client -d` gelesene wirksame Konfiguration aller aktiven Jails.

**Einstellungen übernehmen** erstellt eine Aktion mit Risiko „mittel“. Die Freigabe läuft wie bei anderen
Shield-Änderungen über das Aktions-Gate und wird im Audit protokolliert. Das Hilfsskript schreibt ausschließlich
`/etc/fail2ban/jail.d/nodvard.local`; `jail.conf` und `jail.local` bleiben unverändert, auch bei der Installation.
Ein bereits von Shield eingerichtetes systemd-Backend für `sshd` bleibt erhalten.
Vor dem Aktivieren führt es `fail2ban-client -t` aus. Nur nach erfolgreichem Test folgt `fail2ban-client reload`.
Bei einem fehlgeschlagenen Test oder Reload wird die vorherige Datei wiederhergestellt. Ein fehlgeschlagener
Reload kann den laufenden Dienst bereits teilweise verändert haben; nach Behebung des Fehlers erneut übernehmen.

Benötigt wird das mitgelieferte Shield-Hilfsskript Version 49. Bestehende Server nach dem Deck-Update erneut
einrichten, wenn Shield ein veraltetes Hilfsskript meldet. Die neuen Unterbefehle `fail2ban-config-read` und
`fail2ban-config-write` haben feste Argumente und prüfen die erlaubten Inhalte; ein frei formulierter Root-Befehl
wird dafür nicht verwendet.

Die bisherige Statusanzeige und die gesperrten IPs je Jail bleiben reine Leseabfragen. Zum Lesen der Karte genügt
das Leserecht für Shield. Zum Übernehmen werden zusätzlich die Verwaltungs- und Ausführungsrechte sowie die
passende Freigabe benötigt.
