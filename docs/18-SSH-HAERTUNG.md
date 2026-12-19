# SSH härten mit Shield

Im Reiter **Einbruchschutz** bietet jede Serverkarte **SSH härten** an. Der Deck-Zugang muss einen SSH-Schlüssel verwenden. Bei einem Passwortzugang ist die Aktion gesperrt; **Schlüssel hinterlegen** öffnet **Server & Zugänge**. Dort den Schlüssel als Standardzugang hinterlegen. Ohne systemd ist **SSH härten** gesperrt. **Härtung zurücknehmen** bleibt für bestehende Härtungen verfügbar.

Fehlt der öffentliche Deck-Schlüssel in `authorized_keys` des Zugangsnutzers, trägt **Deck-Schlüssel eintragen** ihn als eigene Aktion ein. Vorhandene Schlüssel bleiben erhalten. Beide Schritte und **Härtung zurücknehmen** laufen mit hohem Risiko durch das Aktions-Gate und erscheinen im Audit-Protokoll.

Die Härtung benötigt das aktuelle Shield-Hilfsskript ab Version 48. Fehlt es, den Server über seinen Einrichtungsbefehl erneut einrichten. Ist Deck dort als root angemeldet, zeigt es den Zustand auch ohne Skript an und legt nichts ab. Das Skript kommt erst mit der ersten freigegebenen Änderung (SSH härten, Schlüssel eintragen, Zurücknehmen, Fail2ban-Einstellungen) auf den Server; die Freigabe nennt das, und das Audit-Protokoll hält es fest. Die einzige geänderte SSH-Konfigurationsdatei ist `/etc/ssh/sshd_config.d/nodvard-haertung.conf`:

```text
PasswordAuthentication no
PermitRootLogin no
KbdInteractiveAuthentication no
MaxAuthTries 3
```

Wenn Deck sich als `root` anmeldet, steht dort `PermitRootLogin prohibit-password`. Root bleibt dann mit Schlüssel erreichbar. Die Serverkarte und die Freigabe warnen ausdrücklich davor.

Meldet sich Deck als anderer Benutzer an, sind für root aber Schlüssel in `authorized_keys` eingetragen, steht dort ebenfalls `PermitRootLogin prohibit-password`. Wer sich als root mit Schlüssel anmeldet, wird so nicht ausgesperrt; gesperrt wird nur die Passwortanmeldung. Karte und Freigabe nennen diesen Fall. Wer sich bisher mit Passwort anmeldet, braucht danach einen Schlüssel. Wegen `MaxAuthTries 3` sollte ein SSH-Client mit vielen Schlüsseln im Agenten den passenden fest angeben (`IdentitiesOnly yes`).

Das Hilfsskript prüft die Konfiguration mit `sshd -t` vor dem Schreiben und vor dem Neuladen. Es prüft außerdem mit `sshd -T`, ob die vier Werte wirksam sind. Fehlt die Einbindung des Konfigurationsordners oder hat eine andere Einstellung Vorrang, bricht die Härtung ab. Für die Aktivierung muss Shield den SSH-Dienst und seine Standard-Startoptionen über systemd prüfen können. Portweiterleitungen einer bestehenden SSH-Sitzung sind zulässig, wenn Shield den Listener dem Hauptdienst zuordnen kann. Weitere SSH-Listener, die zu keiner Sitzung des Hauptdienstes gehören, führen zum Abbruch. Ohne aktiven SSH-Socket muss genau ein aktiver SSH-Dienst vorhanden sein.

Nach dem Neuladen öffnet Deck eine neue Verbindung mit demselben Schlüssel und prüft den gespeicherten Server-Schlüssel. Passwort und interaktive Anmeldung sind dabei ausgeschlossen. Scheitert die Gegenprobe, entfernt Deck die eigene Datei über die noch offene Verbindung und lädt SSH erneut. Die Aktion erscheint als Fehler. Ohne Bestätigung versucht der Server nach 60 Sekunden selbst die Rücknahme, auch wenn Deck inzwischen nicht mehr erreichbar ist. Kann Deck den Rückweg nicht bestätigen, steht das ausdrücklich im Ergebnis.

**Härtung zurücknehmen** entfernt die Datei, prüft die verbleibende Konfiguration und lädt SSH neu. Shield berücksichtigt den gespeicherten Dienst, den Dienst des SSH-Sockets und die aktuell laufenden SSH-Dienste `ssh.service` und `sshd.service`. Shield überspringt einen Dienst, wenn seine Konfiguration seit dem Dienststart unverändert ist und die Härtungsdatei auch indirekt nicht einbindet. Bei unklarem Zustand ist ein Reload erforderlich. Ohne systemd bleibt die Rücknahme bestehender Härtungen über den Dienstbefehl verfügbar. Scheitert die Prüfung bei einer bestätigten Härtung, stellt Shield die Härtungsdatei wieder her und Deck zeigt einen Hinweis. Nach einem Neustart nimmt Shield eine unbestätigte Härtung vor dem Start des SSH-Sockets zurück. Scheitert ein erforderlicher Reload, bleibt die Rücknahme verfügbar. Ein separat eingetragener Schlüssel bleibt erhalten. Die Karte zeigt den geprüften Zustand. Bei einem Lesefehler steht dort **Zustand unbekannt**. **SSH-Zustand prüfen** liest ihn erneut.

Die Statusabfrage liegt unter `GET /api/v1/ext/shield/defender/hosts/{host_id}/ssh-hardening` und braucht `soc.read`. Das optionale Feld `apply_blocked` enthält einen Hinweis, wenn das Hilfsskript meldet, dass systemd fehlt. `POST` auf denselben Pfad braucht `soc.manage` und `hosts.execute`, erwartet `{"mode":"on"}`, `{"mode":"off"}` oder `{"mode":"add-key"}` und liefert den Aktionsvorschlag. Die Freigabe benötigt `actions.approve:high`.
