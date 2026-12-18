# Abnahmeprotokoll Bot-Hosting

Stand: 07.12.2026.
Quellstand des HTTP-Selbsttests: `c0426fed5d2bd8f7e3dbcbc8f7ec09156c21e801`.
Backend-Version im Checkout: `0.15.2`. Umgebung des HTTP-Selbsttests: Windows, Node.js `v24.22.1`.

**Instanzabnahme: offen.** Für den Lauf stehen keine Deck-Wegwerf-Instanz und kein Linux-Testhost mit Tag `bots` zur Verfügung.

| Prüfung | Ergebnis | Beleg |
|---|---|---|
| Aufrufbarer Abnahmelauf gegen HTTP-Testdouble | Bestanden, 30 Tests einschließlich vollständigem Ablauf und Fehlerfällen | [selbsttest.log](selbsttest.log), `node --test --test-reporter=tap tests/abnahme/bots.test.mjs` |
| Vorhandene Python-Vorlage | `python:3.13-slim`, keine Zusatzpakete oder Geheimnisse, feste Startzeile `Hallo von deinem Bot` | `extensions/gameserver/src/nodvard_deck_ext_gameserver/bots/templates.py` |
| Echte Instanz mit Anlegen, Kachelstatus, Live-Konsole, Dateirundweg, Stopp, Start, Neustart und Löschen | Nicht ausgeführt | Testinstanzen fehlen |
| Python-Tests für Vorlage, Anleitung, CI, Bot-Routen und Changelog | Nicht ausgeführt | In der verfügbaren Python-Umgebung fehlen pytest und die Projektabhängigkeiten |
| Browserdarstellung und Bestätigungsdialoge | Nicht geprüft | Der Abnahmelauf prüft die HTTP-Bedienwege |

Die Gegenproben verlangen einen Fehler bei fehlendem Start, fehlendem oder hängendem Log, verändertem Dateidownload,
verweigertem Upload, falschem Stoppstatus, unveränderter Startzeit, wirkungslosem Neustart, verweigerter Freigabe,
fehlgeschlagener Aktion, negativem Ausführungsergebnis, fehlender Nutzerfreigabe, falscher Hostbindung,
automatischer Freigabe und fehlerhaftem Aufräumen. Sie prüfen außerdem verlorene Antworten auf Anlegen, Stopp und
Löschen, die Wertung einer nach dem Anlegen leeren Metadatensuche sowie die HTTPS-Pflicht außerhalb von Loopback.
Auch ohne Tag `bots` oder ohne bestandene Docker-Prüfung darf keine Aktion entstehen. Vorhandene Protokolle bleiben
erhalten. Der CLI-Fehlerfall liefert Exitcode 1.

Der HTTP-Testdouble ersetzt Docker, SSH und SFTP. Sein grünes Ergebnis ist kein Nachweis des wirklichen Bot-Betriebs.
Für die Instanzabnahme die [Anleitung](../../ABNAHME-BOTS.md) ausführen und eine bereinigte Kopie des JSON hier ablegen.
Deck-Commit, Deck-Image-ID, Python-Image-Digest, Laufzeitpunkt und Restprüfung von Containern, Netzen und Ordnern ergänzen.
