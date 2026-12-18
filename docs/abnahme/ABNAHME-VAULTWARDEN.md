# Abnahme-Checkliste: Erweiterung Vaultwarden

Diese Checkliste dient als Arbeitsblatt für den Test des Moduls Vaultwarden an einer echten Vaultwarden-Instanz. Das Modul arbeitet rein lesend über öffentliche Endpunkte ohne Anmeldung; es braucht keinen Verwaltungs-Schlüssel, legt nichts im Tresor ab und sieht zu keinem Zeitpunkt Passwörter oder Tresor-Einträge. Jeder Prüfpunkt beschreibt Schritt, erwartetes Verhalten und den Fehlerfall.

### 1. Leere Einrichtung und Hinweis ohne Adresse
* **Schritt:** Rufe die Seite `Vaultwarden` im Dashboard auf, ohne zuvor eine Adresse in den Einstellungen hinterlegt zu haben.
* **Erwartetes Verhalten:** Das Backend liefert den Zustand `not_configured`. Die Seite zeigt eine Karte `Vaultwarden` mit dem neutralen Abzeichen `nicht eingerichtet`, dem Hinweistext `Vaultwarden ist noch nicht eingerichtet.` samt `Unter Einstellungen → Erweiterungen → Vaultwarden die Adresse eintragen.` sowie für berechtigte Konten (`extensions.manage`) die Schaltfläche `Jetzt einrichten`. Konten ohne Verwaltungsrecht sehen stattdessen den Satz `Ein Administrator kann das unter Einstellungen → Erweiterungen → Vaultwarden einrichten.` Die Übersichtskachel meldet `Vaultwarden nicht eingerichtet` mit dem Abzeichen `nicht eingerichtet` und blendet sich in der Übersicht automatisch aus.
* **Fehlerfall:** Die Seite meldet Verbindungsfehler statt der leeren Einrichtung, die Schaltfläche `Jetzt einrichten` fehlt für Administratoren, oder die Kachel bleibt im leeren Zustand mit einem Fehler stehen.

### 2. Adresse eintragen, Adressbereinigung und Verzicht auf Zugangsdaten
* **Schritt:** Trage in den Einstellungen die Adresse deiner Vaultwarden-Instanz ein (teste dabei einmal eine Adresse ohne Protokoll sowie eine aus dem Browser kopierte Adresse mit `/admin/diagnostics`) und prüfe danach, ob Zugangsdaten oder ein Verwaltungs-Schlüssel abgefragt werden.
* **Erwartetes Verhalten:**
  1. Kein Schlüssel, keine Passwörter: Die Einstellungen enthalten ausschließlich die Adresse und den Schalter für selbstsignierte Zertifikate. Es werden weder Master-Passwort noch Benutzerkonto noch ein Verwaltungs-Schlüssel für `/admin` abgefragt oder im Tresor gespeichert. Weil kein Geheimnis an die Adresse gebunden ist, entfällt beim Ändern der Adresse auch das Löschen eines Tresorschlüssels; die neue Adresse gilt unmittelbar beim nächsten Abruf.
  2. Adressbereinigung: Fehlt das Schema, ergänzt Deck `http://`. Pfade ab `/admin` (wie `/admin/diagnostics`) sowie Fragmente werden abgeschnitten, während ein vorgeschalteter Unterpfad (etwa hinter einem Reverse-Proxy) erhalten bleibt.
  3. Direkte Links und App-Hinweis: Oben erscheint die Schaltfläche `Web-Tresor öffnen`, und die Karte `Bitwarden-Apps verbinden` erklärt den direkten Weg über `Selbst gehostet` mit der eingetragenen Server-Adresse.
* **Fehlerfall:** Das Modul verlangt Zugangsdaten oder einen Verwaltungs-Schlüssel, `/admin/diagnostics` wird nicht bereinigt, oder die Verknüpfung zum Web-Tresor führt an eine ungültige Adresse.

### 3. Erreichbarkeit und Version gegen den echten Dienst
* **Schritt:** Öffne nach dem Speichern die Seite `Vaultwarden`, klicke auf `Aktualisieren` und vergleiche die angezeigten Angaben mit deiner echten Vaultwarden-Instanz sowie mit der Übersichtskachel.
* **Erwartetes Verhalten:** Das Modul fragt ohne Anmeldung die Endpunkte `/alive`, `/api/config` und `/api/version` ab. Die Kennzahl `Zustand` meldet `läuft`. Die Kennzahl `Version` zeigt die aktuelle Version von Vaultwarden (zum Beispiel 1.32.7, Beispiel, dein Wert weicht ab; antwortet `/api/version` nicht verwertbar, erscheint `unbekannt`) mit dem optionalen Servernamen als Zusatzzeile. Die Übersichtskachel zeigt `Vaultwarden` mit grünem Abzeichen `läuft` und der Version und aktualisiert sich alle 300 Sekunden.
* **Fehlerfall:** Ein laufendes Vaultwarden wird als nicht erreichbar gemeldet, die Version weicht vom echten Dienst ab, oder die Kachel zeigt andere Werte als die Modulseite.

### 4. HTTPS-Prüfung und Abgleich der konfigurierten Adresse
* **Schritt:** Prüfe die Anzeige einmal mit einer `https://`-Adresse und einmal mit einer `http://`-Adresse; prüfe zusätzlich den Fall, dass die in Vaultwarden gesetzte `DOMAIN` von der in Deck eingetragenen Adresse abweicht.
* **Erwartetes Verhalten:**
  1. Über HTTPS: Die Kennzahl `Verbindung` zeigt `HTTPS`, die Kachel meldet `Über HTTPS erreichbar.` mit grünem Abzeichen `HTTPS`, und es erscheint kein HTTPS-Warnhinweis.
  2. Ohne HTTPS: Die Kennzahl `Verbindung` zeigt `ohne HTTPS`, die Kachel wechselt auf das gelbe Abzeichen `ohne HTTPS`, und in der Karte `Hinweise` erscheint der gelbe Eintrag `ohne HTTPS` mit dem Hinweis, dass der Web-Tresor im Browser HTTPS erfordert und die Bitwarden-Apps warnen.
  3. Abweichende `DOMAIN`: Stimmt die in Vaultwarden eingetragene `DOMAIN` nicht mit der Adresse in Deck überein, zeigt `Hinweise` den gelben Eintrag `andere Adresse`. Stimmen beide überein, entfällt dieser Hinweis.
* **Fehlerfall:** Eine unverschlüsselte `http://`-Adresse wird als sicher eingestuft, oder eine abweichende `DOMAIN` bleibt ohne Warnhinweis.

### 5. Prüfung der offenen Registrierung
* **Schritt:** Vergleiche die Anzeige unter `Registrierung` und in der Karte `Hinweise` mit deiner Einstellung von `SIGNUPS_ALLOWED` in Vaultwarden (einsehbar unter `/admin`). Teste nach Möglichkeit sowohl abgeschaltete als auch nicht abgeschaltete Registrierung.
* **Erwartetes Verhalten:**
  1. Registrierung geschlossen: Meldet Vaultwarden in `/api/config` das Feld `disableUserRegistration` als aktiv, zeigt `Registrierung` den Wert `zu`, die Kachel das grüne Abzeichen `zu` mit dem Text `Vaultwarden bietet keine freie Registrierung an.`, und der Registrierungshinweis fehlt.
  2. Registrierung nicht als abgeschaltet gemeldet: Die Seite zeigt `prüfen` (Kachel: neutrales Abzeichen `prüfen`) und unter `Hinweise` den Eintrag `Registrierung prüfen`. Der Text erklärt, dass bei offenem `SIGNUPS_ALLOWED` fremde Konten möglich sind und dass Vaultwarden auch bei `SIGNUPS_ALLOWED=false` diesen Zustand meldet, solange Einladungen erlaubt sind.
  3. Ältere Version ohne Feld: Fehlt das Feld in `/api/config`, zeigt die Seite `unbekannt`, und die Kachel blendet die Zeile aus.
* **Fehlerfall:** Eine offene Registrierung wird fälschlicherweise als `zu` ausgewiesen, oder eine ältere Vaultwarden-Version ohne das Feld führt zu einem Absturz.

### 6. Falscher Zugang: Zugangsdaten in der Adresse, ungültige Adresse und fremder Dienst
* **Schritt:** Teste als fehlerhafte Zugangsangaben eine Adresse mit eingebetteten Zugangsdaten (`name:passwort@`), eine formal ungültige Adresse sowie eine Adresse, unter der kein Vaultwarden läuft (oder die ein Proxy mit HTTP 401 beziehungsweise HTTP 403 blockiert).
* **Erwartetes Verhalten:**
  1. Zugangsdaten in der Adresse: Eine Adresse mit `name:passwort@` wird sofort als unzulässig abgewiesen (Zustand `not_configured` mit Fehlerkennzeichnung, Kachel bleibt im Zustand `error` sichtbar), ohne den eingegebenen Text oder ein Passwort zu speichern oder anzuzeigen.
  2. Ungültige Adresse: Eine Adresse ohne gültigen Rechnernamen oder mit unzulässigem Schema liefert die Meldung `Die Adresse ist ungültig` ohne die Eingabe zu wiederholen.
  3. Fremder Dienst oder geschützter Proxy: Antwortet `/alive` nicht mit HTTP 200 (etwa HTTP 401, 403 oder 404) oder liefert `/api/config` kein passendes JSON, wechselt das Modul in den Zustand `unreachable` mit dem roten Abzeichen `nicht erreichbar` und der Meldung `Unter der Adresse antwortet kein Vaultwarden` (samt Statuscode beziehungsweise Hinweis auf `/api/config`).
* **Fehlerfall:** Zugangsdaten aus der Adresse gelangen in die Anzeige oder ins Protokoll, oder eine fremde Webseite wird als laufendes Vaultwarden gewertet.

### 7. Dienst nicht erreichbar und HTTP-Weiterleitungen
* **Schritt:** Stoppe Vaultwarden (oder trage einen geschlossenen Port ein) und teste außerdem eine Adresse, die per HTTP-Weiterleitung (3xx, etwa von `http://` auf `https://`) umleitet.
* **Erwartetes Verhalten:**
  1. Bei einem nicht erreichbaren Dienst zeigen Seite und Kachel das rote Abzeichen `nicht erreichbar` sowie die Meldung `ist nicht erreichbar. Prüfe die Adresse in den Einstellungen (http:// oder https://, Port).` Auf der Modulseite erscheint zusätzlich der Knopf `Erneut versuchen`. Die Kachel aktualisiert sich automatisch.
  2. HTTP-Weiterleitungen: Statuscodes 3xx werden aus Sicherheitsgründen nicht befolgt; die Oberfläche meldet `leitet auf eine andere Adresse um` mit dem Hinweis, die endgültige Adresse direkt einzutragen.
* **Fehlerfall:** Weiterleitungen werden still verfolgt, oder bei gestopptem Dienst erscheinen unverständliche rohe Ausnahme-Texte statt des deutschen Hinweises.

### 8. Zeitüberschreitung
* **Schritt:** Verzögere die Antwort auf `/alive` oder `/api/config` über das Zeitlimit von 10 Sekunden je Anfrage. Verzögere in einem zweiten Durchlauf nur `/api/version`.
* **Erwartetes Verhalten:** Bei einer Zeitüberschreitung von `/alive` oder `/api/config` meldet die Oberfläche `unreachable` mit dem roten Abzeichen `nicht erreichbar` und dem Hinweis `antwortet nicht (Zeitüberschreitung).` Nach Behebung der Störung stellt `Erneut versuchen` auf der Modulseite den normalen Zustand wieder her. Überschreitet nur `/api/version` das Zeitlimit, bleibt der Zustand `ok` mit dem Abzeichen `läuft`. Auf der Modulseite steht die Version auf `unbekannt`, auf der Kachel entfällt die Versionsangabe.
* **Fehlerfall:** Die Seite meldet eine fehlgeschlagene Erreichbarkeitsprüfung nicht, lässt keinen erneuten Versuch zu oder zeigt Vaultwarden allein wegen einer fehlenden Version als nicht erreichbar an.

### 9. Selbstsigniertes Zertifikat
* **Schritt:** Teste eine Vaultwarden-Instanz über `https://` mit selbstsigniertem Zertifikat zunächst ohne aktivierte TLS-Ausnahme und aktiviere danach in den Einstellungen den Schalter `Selbstsigniertes Zertifikat erlauben`.
* **Erwartetes Verhalten:**
  1. Ohne Ausnahme: Deck weist das selbstsignierte Zertifikat ab und meldet `Das Zertifikat wurde nicht akzeptiert.` mit dem Hinweis auf den Schalter `Selbstsigniertes Zertifikat erlauben`.
  2. Mit aktivierter Ausnahme (nur im eigenen Netz): Nach dem Speichern gelingt der Abruf über `/alive`, `/api/config` und `/api/version`, und die Kennzahl `Verbindung` zeigt `HTTPS`. Ein gesondertes Zertifikats-Pinning per Fingerabdruck gibt es in diesem Modul auf dem aktuellen Stand nicht.
* **Fehlerfall:** Ein selbstsigniertes Zertifikat wird standardmäßig ohne Zustimmung akzeptiert, oder der Schalter `Selbstsigniertes Zertifikat erlauben` zeigt nach dem Speichern keine Wirkung.

### 10. Neustart von Deck und Rechteprüfung (Konto ohne Leserecht)
* **Schritt:** Starte Nodvard Deck vollständig neu und prüfe anschließend die Seite `Vaultwarden`. Melde dich danach einmal mit einem Konto mit `hosts.read` (ohne `extensions.manage`) und einmal mit einem Konto ohne das Leserecht `hosts.read` an.
* **Erwartetes Verhalten:**
  1. Nach Neustart von Deck: Die eingetragene Adresse und der TLS-Schalter bleiben erhalten. Direkt nach dem Neustart ruft die Seite `Vaultwarden` die Instanz ohne erneute Einrichtung wieder ab und zeigt Zustand, Version, HTTPS und Registrierung korrekt an.
  2. Nur Leserecht (`hosts.read` ohne `extensions.manage`): Die Seite, die Kachel und `Web-Tresor öffnen` sind nutzbar, aber die Schaltflächen `Einstellungen` und `Jetzt einrichten` werden nicht angeboten.
  3. Konto ohne Leserecht (`hosts.read`): Weder die Seite `Vaultwarden` noch die Kachel sind sichtbar, und direkte Aufrufe von `/summary` sowie `/widgets/status` werden abgewiesen.
* **Fehlerfall:** Nach einem Neustart geht die Adresse verloren, Administrations-Schaltflächen erscheinen für einfache Lesekonten, oder Konten ohne Leserecht können den Status von Vaultwarden abrufen.
