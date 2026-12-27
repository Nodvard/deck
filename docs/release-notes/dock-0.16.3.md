# Nodvard Dock 0.16.3

2026-12-27

## Behoben

- Sperrt Deck eine Aktion erst beim Freigeben, steht jetzt auch der Grund dabei.
- Antworten einzelne Docker-Server langsam, fehlen die Ports gestoppter Container nicht mehr gleich auf allen Servern. Die Container-Liste liest jetzt bis zu vier Server gleichzeitig und ist damit bei langsamen Servern schneller da.
- Beim Stack-Update bleibt der Haken bei „Volumes vorher sichern“ stehen, auch wenn sich die gewählten Dienste so nicht sichern lassen oder die Prüfung scheitert. Das Update ist dann gesperrt, bis die Sicherung möglich ist oder du den Haken herausnimmst. Über „Erneut prüfen“ startest du die Prüfung neu.
- Die Container-Liste gibt die verfügbare Zeit für Portabfragen an die Server, die sie brauchen. Fehlen Portangaben, zeigt die Liste das beim betroffenen Container an.
- Sind beim Stack-Update alle angebotenen Dienste angehakt, zeigt „Erneut prüfen“ auch neu gefundene Updates an, ohne sie anzuhaken.
- Hat ein Servername mehrere Adressen, meldet die Ping-Prüfung erst dann einen Ausfall, wenn keine davon antwortet. Bisher zählte nur die erste Adresse, das konnte zum Beispiel bei Proxmox-Knoten zu Fehlalarmen führen.
- Bricht unter Linux eine Ping-Prüfung nach einer Antwort wegen eines Socketfehlers ab, bleibt der Server erreichbar. Deck wertet nur die abgeschlossenen Messungen aus. So können ungesendete Pings keinen Fehlalarm wegen Paketverlusts mehr auslösen.
- Auf schmalen Bildschirmen zeigt die Übersicht Ladezustände und Fehler direkt in den betroffenen Kacheln. Meldungen und Freigaben bleiben auch bei Ladefehlern erreichbar. Kleine Texte und Tippflächen sind größer. Links im Satz behalten ihre Zeilenhöhe und Tabellen lassen mehr Platz für ganze Wörter.
- Während der Anmeldung bleiben Benutzername und Passwort vorübergehend gesperrt. Lehnt der Server die Anmeldung ab oder gibst du zu viele falsche Zwei-Faktor-Codes ein, ist das Passwortfeld leer und bereit für die neue Eingabe. Bei einem Verbindungsabbruch kannst du es erneut versuchen, ohne das Passwort noch einmal einzugeben.

## Sicherheit

- Abmelden beendet die Anmeldung auf dem Server jetzt in der Regel auch dann, wenn du dich in zwei Tabs fast gleichzeitig angemeldet hattest. Bisher konnte sie in diesem Fall bis zu ihrem Ablauf bestehen bleiben. Die zweite, dabei verdrängte Anmeldung bleibt weiter bis zu ihrem Ablauf bestehen. Meldest du dich innerhalb etwa einer Sekunde nach der Anmeldung wieder ab oder waren es drei Anmeldungen zugleich, kann auch die eigene bis zu ihrem Ablauf bestehen bleiben.
- Adressen mit einer ungültigen Server- oder Erweiterungskennung zeigen jetzt „Seite nicht gefunden“ und lösen dafür keine Abfrage mehr aus. Abfragen mit einem ungültigen Pfad schickt die Oberfläche nicht mehr ab.
- Die Seite „Aktionen“ zeigt vor der Freigabe bei jeder Aktion das Ziel und alle Angaben, auch in der Rückfrage zur Sammel-Freigabe. Als Befehl erscheint nur, was die Aktion wirklich als Befehl ausführt. Die Rückfrage nennt jede Aktion mit ihrem Server. Aktionen für einen Server mit nicht vorgesehenen Feldern lehnt Deck ab, bei offenen Vorschlägen auch noch bei der Freigabe.

## Noch offen

- Nach „Images holen“ oder einer anderen Stack-Aktion, zum Beispiel „Anwenden“ bei einem anderen Stack, ist der Haken bei „Volumes vorher sichern“ im offenen Update-Fenster nicht mehr gesetzt. Startest du das Update danach, läuft es ohne Sicherung, auch wenn du den Haken vorher gesetzt hattest. Prüfe den Haken bei „Volumes vorher sichern“ direkt vor dem Start des Updates. Die Korrektur ist für 0.16.4 eingeplant.
- Die Übersicht wartet höchstens zwölf Sekunden auf alle Docker-Server zusammen. Dauert es länger, zum Beispiel weil ein Server sehr langsam antwortet oder mehr als vier Server langsam sind, zeigt sie keine Docker-Dienste an, auch nicht die der schnellen Server, sondern nur einen Zeitfehler. Oben kann die Übersicht dabei trotzdem „Alles läuft rund“ oder „Nichts offen“ zeigen, der Zeitfehler steht darunter. Die Korrektur ist für 0.16.4 eingeplant.
- Hast du beim Stack-Update nur einen Teil der angebotenen Dienste angehakt, prüft „Erneut prüfen“ nur die Sicherung neu. Updates, die inzwischen für weitere Dienste gefunden wurden, siehst du erst nach dem Neuladen der Seite. Die Korrektur ist für 0.16.4 eingeplant.
- Brauchen mehrere Docker-Server gleichzeitig länger für ihre Portangaben, können in der Container-Liste bei diesen Servern die Ports gestoppter Container fehlen, obwohl noch Zeit übrig wäre. Die Korrektur ist für 0.16.4 eingeplant.
- Tragen mehrere Server fast gleiche Namen, können zwei verschiedene Server in der Tabelle und in der Rückfrage zur Sammel-Freigabe gleich aussehen. Hat ein Server einen leeren Anzeigenamen, fehlt dort sein Name. Die Korrektur ist für 0.16.4 eingeplant. Gib jedem Server einen eigenen, deutlich verschiedenen Namen und bestätige eine Freigabe nur, wenn jedes Ziel mit Namen dasteht.
