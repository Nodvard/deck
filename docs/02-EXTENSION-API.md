# 02 — Die Extension-Schnittstelle

Der Kern kennt keine Extension. Er kennt **Fähigkeiten**. Eine Extension meldet an, welche
davon sie erfüllt, und der Kern benutzt sie generisch.

Dieses Dokument ist die Spezifikation. Der zugehörige, importierbare Vertrag liegt in
`sdk/python/nodvard_sdk/`.

Das ausführbare SDK-Beispiel [hello-world](../extensions/hello-world/extension.toml) bleibt im Quellbaum als Vorlage
für eigene Erweiterungen und für die Integrationstests. Es wird nicht im Standardimage mitgeliefert.
Für einen eigenen Build lässt es sich ausdrücklich in `NODVARD_DECK_EXTENSIONS` wählen,
siehe [Modulauswahl beim Bauen](../deploy/README.md#bauen).

Manifest und Laden über den echten Erweiterungspfad prüfst du aus dem Repository ohne weitere Dienste:

```bash
PYTHONPATH=sdk/python python -c "from pathlib import Path; from nodvard_sdk import load_manifest; print(load_manifest(Path('extensions/hello-world/extension.toml')).entrypoint)"
cd backend && pytest -q tests/test_extensions_api.py -k sdk_example
```

Der Test aktiviert die Erweiterung über den Loader und liest feste Beispieldaten unter
`GET /api/v1/ext/hello-world/examples`. Ohne Anmeldung oder ohne `hosts.read` bleibt der Zugriff gesperrt.

---

## 1. Anatomie einer Extension

```
extensions/shield/
├─ extension.toml            ← Manifest, ohne Code-Import lesbar
├─ settings.schema.json      ← Einstellungen als JSON-Schema
├─ root-helper/              ← Hilfsskript für Befehle als root
├─ migrations/               ← eigener Alembic-Branch
├─ src/nodvard_deck_ext_shield/
│  ├─ __init__.py            ← enthält  class Extension(NodvardExtension)
│  ├─ defender_api.py        ← APIRouter, Zeitpläne und ActionExecutor des Virenschutzes
│  ├─ ollama.py              ← Connector-Typ und AIProvider für Ollama
│  ├─ incident_queue.py      ← Vorfall-Warteschlange, übersteht einen Neustart
│  └─ models.py              ← eigene Tabellen (Präfix ext_shield_; ältere: ext_nexus_soc_)
└─ frontend/
   ├─ build.mjs              ← baut src/SocPage.tsx zum ESM-Bundle dist/index.js
   └─ src/SocPage.tsx        ← die Seite, benannter Export des Bundles
```

Eine Extension, die als eigenes Paket installiert wird, hat zusätzlich eine `pyproject.toml`.

### Manifest (`extension.toml`)

Das Beispiel ist an das Manifest von Nodvard Shield angelehnt (`extensions/shield/extension.toml`). `requires`,
`enable_on` und `stage` setzt Shield selbst nicht; sie zeigen nur die Schreibweise.

```toml
[extension]
id          = "shield"             # stabil, kleinschreibung, Namensraum für alles
legacy_ids  = ["nexus-soc"]        # optional: frühere Kennungen, siehe „Erweiterung umbenennen“
name        = "Nodvard Shield"
version     = "0.1.0"
api_version = "0.1.0"              # SemVer gegen nodvard_sdk.API_VERSION
author      = "…"
description = "Virenschutz für alle Server, dazu die KI-Container-Wache."
icon        = "shield-alert"
entrypoint  = "nodvard_deck_ext_shield:Extension"
frontend    = "frontend/dist/index.js"    # optional
requires    = ["terminal>=0.1"]           # andere Extensions, optional
enable_on   = ["host_credential"]         # optional: siehe unten
category    = "security"                  # optional: Gruppe in der Modul-Auswahl des Einrichtungsassistenten
sort_order  = 10                          # optional: Reihenfolge in der Gruppe (Standard 100)
stage       = "beta"                      # optional: Reifegrad, "stable" (Standard) oder "beta"
editions    = ["dock"]                    # optional: feste Ausgaben, in denen das Modul mitläuft

# Was die Extension vom Kern verlangt. Der Admin bestätigt das bei der Installation.
# Der Kern erzwingt es bei JEDEM ctx-Aufruf.
permissions = [
  "hosts.read",
  "hosts.execute",          # Befehle auf Hosts ausführen (nur über das Gate)
  "secrets.read:nexus-soc-*",
  "audit.write",
  "notify.send",
  "schedule.register",
  "net.outbound",
]

[settings]                  # JSON-Schema; der Kern rendert daraus die Settings-Seite
schema = "settings.schema.json"
```

Ist ein Name in `permissions` unbekannt, wird das Modul nicht geladen. Die Fehlermeldung nennt die Modulkennung,
das Manifestfeld `permissions` und den unbekannten Namen, aber keine weiteren Manifestwerte.

**Paketname (`entrypoint`):** Die Python-Pakete der mitgelieferten Erweiterungen heißen
`nodvard_deck_ext_<id>` (Bindestriche der ID werden zu `_`, aus `home-assistant` wird `nodvard_deck_ext_home_assistant`) und
liegen unter `extensions/<id>/src/`. Das ist die Konvention für neue Erweiterungen, der Kern
erzwingt sie nicht: Er importiert genau das Modul, das `entrypoint` nennt, und liest das Manifest
bei jedem Start frisch von der Platte. **Erweiterungen von Dritten mit der alten Konvention
`lattice_ext_<id>` (oder mit einem ganz anderen Paketnamen) laden deshalb unverändert weiter**; sie
müssen nichts umbenennen. Die mitgelieferten Erweiterungen gibt es unter dem alten Namen nicht
mehr (auch nicht als Alias): Erweiterungen importieren einander ohnehin nicht (andere Erweiterungen
erreicht man nur über `ctx.events` und `requires` + `ctx.capabilities.query()`, siehe „Nicht am
Kontext“ weiter unten). Wer doch einmal ein Modul einer mitgelieferten Erweiterung direkt importiert
hat, nimmt den neuen Namen.

**SDK-Abhängigkeit (pip-installierbare Erweiterungen):** Die SDK-Distribution heißt jetzt
`nodvard-sdk` (Importname `nodvard_sdk`), die Entry-Point-Gruppe `nodvard_deck.extensions`. Den alten
Importnamen `lattice_sdk` (samt `LatticeExtension` und `LatticeError`), das alte Kern-Paket `lattice`
und die alte Gruppe `lattice.extensions` gibt es seit 0.12 nicht mehr: Eine Erweiterung, die sie noch
nutzt, wird nicht geladen, und die Erweiterungsliste nennt den Grund und den neuen Namen. Trag das SDK
nicht als Abhängigkeit in deine `pyproject.toml` ein, auch nicht unter dem alten Namen `lattice-sdk`:
Deck bringt es mit. Zum Entwickeln installierst du es aus dem Quellbaum der Deck-Version, für die dein
Modul gedacht ist: `pip install ./sdk/python`.

**`category` und `sort_order` (optional):** Der Einrichtungsassistent zeigt die installierten Module
als Kacheln, gruppiert nach `category` (bekannt: `servers`, `security`, `tools`, `connections`,
`example`; alles andere und „fehlt“ landet unter „Weitere Module“) und innerhalb der Gruppe nach
`sort_order` (kleiner = weiter oben, bei Gleichstand nach Name). Die Werte stehen auch in
`GET /extensions`. Module mit `example` (Beispiele für Entwickler wie hello-world) zeigt der Assistent nicht; sie
stehen nur unter Einstellungen → Erweiterungen.

**`stage` (optional):** Reifegrad der Erweiterung, `stable` (Standard, wenn das Feld fehlt) oder `beta`. Bei `beta`
zeigt die Oberfläche ein ruhiges Abzeichen „Beta“ (Einstellungen → Erweiterungen, Assistent, Menü und über der Seite
der Erweiterung) mit dem Hinweis, dass das Modul funktioniert, aber noch nicht so gründlich erprobt ist wie der Rest.
Die Erweiterung selbst muss dafür nichts tun. Ein unbekannter Wert (Tippfehler oder ein Reifegrad, den erst ein
neuerer Kern kennt) gilt als `beta`; die Erweiterung lädt trotzdem.

**`enable_on` (optional):** Anlässe, bei denen der Kern die Erweiterung von selbst einschaltet.
`host_credential` bedeutet, dass ein Server einen SSH-Zugang bekommen hat. Der Kern schaltet
ein Modul nur automatisch ein, wenn es als unberührt vorgemerkt ist und seine angeforderten
Rechte bereits bestätigt sind. Eine bewusste Ein- oder Ausschaltentscheidung entfernt den
Vermerk. Das Protokoll hält `extension.auto_enabled` fest. Terminal wird unter
**Einstellungen → Erweiterungen** eingeschaltet. Dort bestätigt der Admin die SSH-Rechte.

**Neue Rechte nach einem Update:** Fordert ein eingeschaltetes Modul beim Start Rechte an, die noch nicht bestätigt
sind, unterscheidet der Kern nach der Herkunft. Ein mitgeliefertes Modul (`source = "bundled"`, dessen Zeile schon vor
dem Start ihm gehörte) läuft weiter: Die neuen Rechte aus seinem Manifest im Image gelten mit dem Update als bestätigt,
das Protokoll hält `extension.permissions_updated` mit der Liste fest. Ein selbst installiertes Paket, auch mit dem
Namen oder der Kennung eines mitgelieferten Moduls, bleibt eingeschaltet, lädt aber erst nach der Bestätigung unter
**Einstellungen → Erweiterungen**. Deck legt dazu eine Meldung an (`deck.extension_permissions`).

**Rechte ohne Wirkung:** Ein Eintrag, dessen Bereich nichts freigeben kann, macht das Manifest nicht ungültig. Das
gilt für `net.outbound:` mit einem Hostnamen statt eines IP-Netzes und für einen leeren Bereich wie `hosts.read:`.
Das SDK nennt ihn in `ignored_permissions` (nur aus `permissions` berechnet), der Kern gewährt ihn nie, fragt nicht nach ihm und warnt einmal je
Liste im Protokoll und mit einer Meldung. Für Namen gehört `net.outbound` ohne Bereich ins Manifest.

**`editions` (optional):** Feste Ausgaben, in denen das Modul mitläuft (heute `dock` für Nodvard Dock). Eine feste
Ausgabe bedient nur Module, die sie hier nennen: Einstellungen, Test, Oberfläche und die Routen unter
`/api/v1/ext/<id>/`. Der Kern kennt dafür keine Erweiterung beim Namen, er liest nur diese Kennzeichnung. Leer = nur im
frei wählbaren Nodvard Deck.

**Gesperrte Kennungen:** `core` gehört dem Kern, er trägt sie als `ext_id` der Aktionen, die jemand in der
Oberfläche startet. Steht sie als `id`, in `legacy_ids` oder in `adopts.from`, lädt die Erweiterung nicht (Liste:
`RESERVED_EXTENSION_IDS` im SDK): Sonst läse sie diese Aktionen samt Befehl über `ctx.actions.list()` als eigene.

**Warum das Manifest eine Datei und keine Python-Konstante ist:** Der Kern muss
Manifeste aller — auch der deaktivierten und der kaputten — Extensions lesen können,
ohne deren Code zu importieren. Ein Import ist Codeausführung; eine defekte oder
abgeschaltete Extension darf nicht laufen, nur weil sie in der Registry angezeigt wird.

### Erweiterung umbenennen: `legacy_ids`

Die Kennung (`id`) ist der Namensraum für alles. Soll eine Erweiterung trotzdem eine neue Kennung bekommen,
trägt sie die frühere in `legacy_ids` ein (so ist Nodvard Shield seit 0.7 von `nexus-soc` zu `shield` umgezogen):

```toml
[extension]
id         = "neuer-name"
legacy_ids = ["alter-name"]
```

Nach mehreren Umbenennungen stehen alle früheren Kennungen darin, die jüngste zuerst
(`["mittlerer-name", "alter-name"]`). Ohne `legacy_ids` (der Normalfall) ändert sich nichts. Nur wenn unter der
eigenen `id` noch Daten einer anderen Erweiterung liegen, wartet die neue auf die Erlaubnis eines Admins (siehe
„Konflikte“ unten).

**Grundidee: Die Kennung wechselt, die gespeicherten Daten nicht.** Nichts wird kopiert, umbenannt oder migriert.
Ein Rückweg aufs alte Image findet seine Daten unverändert vor.

**Regeln im Manifest:** Jede alte Kennung ist eine gültige Kennung (`a-z`, `0-9`, `-`), keine kommt doppelt vor, und
die eigene `id` steht nicht darin; gesperrte Kennungen wie `core` sind ebenfalls nicht erlaubt. Sonst lädt die
Erweiterung nicht.

**Speicher-Kennung.** Der Kern sucht die Registry-Zeile so:
1. Gibt es eine Zeile mit der neuen Kennung, gilt sie. Gehört sie einer anderen Erweiterung, wartet die neue erst
   auf die Erlaubnis eines Admins (siehe „Konflikte“ unten).
2. Sonst gilt die erste vorhandene Zeile in der Reihenfolge von `legacy_ids`. Das Protokoll meldet
   „Erweiterung 'neuer-name' nutzt den gespeicherten Stand von 'alter-name'.“
3. Gibt es keine, entsteht wie bei jeder neuen Erweiterung eine Zeile mit der neuen Kennung.

Die `id` dieser Zeile ist die **Speicher-Kennung**. Daran hängt alles, was dauerhaft gespeichert ist und nach einem
Rückweg gelesen wird:
- Einstellungen, Zustand und Rechte (die Registry-Zeile selbst),
- die Merker `extension.untouched.<Speicher-Kennung>` und `extension.test.<Speicher-Kennung>`,
- die Zeitpläne (`jobs.ext_id` und damit der Laufverlauf); es entstehen keine doppelten Jobs,
- der Datenordner (siehe unten).

Alles andere läuft unter der **neuen** Kennung: Adressen `/api/v1/ext/<id>/…`, Seiten, Kacheln, Fähigkeiten, neue
Aktionen, Meldungen, Protokolleinträge, Logger und Live-Kanäle.

**Was mit dem alten Namen weiter gilt:**
- **Adressen:** Der Kern hängt die Routen zusätzlich unter jeder alten Kennung ein (`/api/v1/ext/<alt>/…`, gleiche
  Anmeldeprüfung, im OpenAPI-Schema als veraltet markiert, in allen 1.x). Die Kern-Adressen `/api/v1/extensions/<alt>/…`
  und das Bundle lösen die alte Kennung auf. Gespeicherte Links, offene Tabs mit altem Bundle und die App laufen so ohne
  Änderung weiter. `request.url_for` baut immer die neue Adresse. Neuer Code nutzt nur die neue Kennung; die alten nennt
  die API in `legacy_ids` bzw. `legacy_ext_ids` ([04 §7](04-API.md#7-kompatibilität)).
- **Oberfläche:** Die Web-Oberfläche folgt der Umbenennung selbst. `/ext/<alt>/<Seite>` und
  `/settings/extensions/<alt>` leiten ersetzend auf die neue Kennung weiter (Abfrage und Anker bleiben). Dashboard-Kacheln
  behalten Platz, Größe und Sichtbarkeit. Meldungen, Protokoll und Aktionen zeigen den Namen der Erweiterung, auch zu
  Einträgen unter der alten Kennung.
- **Tabellen:** Erlaubt sind die Präfixe aller Kennungen (`ext_neuer_name_*`, `ext_alter_name_*`). Bestehende Tabellen
  behalten ihren Namen, neue bekommen den neuen Präfix. Die Tabellen gehören allen Kennungen gemeinsam.
- **Migrationen:** Ausgelieferte Revisionen, ihr Zweigname und ihre Dateinamen bleiben unverändert, nur der Ordner zieht
  mit um.
- **Aktionen:** `ctx.actions.list()`, `result()` und `proposer_labels()` sehen auch Vorschläge unter einer alten Kennung.
  Aktionsarten ändern sich nicht; ausgeführt wird über die Art.
- **Live-Nachrichten:** `ctx.ws.broadcast` sendet nur auf `ext.<neu>.<kanal>`. Kacheln müssen in `Refresh(ws_channel=...)`
  die neue Kennung nennen, sonst bekommen sie keine Live-Nachrichten mehr. Offene Seiten mit altem Stand bekommen sie
  nach dem Neuladen wieder.
- **`requires`:** Nennt eine andere Erweiterung noch die alte Kennung, sieht sie die Fähigkeiten der umbenannten weiter.
- **Datenordner:** der erste nicht leere Ordner unter `data/ext/` in der Reihenfolge Speicher-Kennung, neue
  Kennung, alte Kennungen. Ein leerer Ordner, den etwa ein früherer Start angelegt hat, verdeckt also keinen
  gefüllten. Sind alle leer, gilt der erste vorhandene; gibt es keinen, wird `data/ext/<Speicher-Kennung>` angelegt.
  Ein Ordner, der sich nicht lesen lässt, zählt als gefüllt. Verschoben wird nichts.
- **Sicherungen:** Erweiterungen werden auch unter ihren alten Kennungen erkannt. Eine Sicherung mit der alten Zeile
  ergibt beim Einspielen keine Warnung „gibt es hier nicht“.
- **Geheimnisse:** Gefunden werden sie über ihr Label. Labels und Rechte-Muster wie `secrets.read:alter-name-*` bleiben
  stehen.

**Konflikte:**
- **Alte Erweiterung noch installiert:** Liegt noch ein Ordner mit der alten Kennung da (auch mit kaputtem Manifest) oder
  ist die alte Erweiterung als Paket mit lesbarem Manifest installiert, wird die neue nicht geladen. Im Protokoll steht
  „Erweiterung '…' wird nicht geladen: Die alte Kennung „…“ gehört noch zu einer installierten Erweiterung …“. Die alte
  lädt weiter, solange ihr Manifest lesbar ist. Lösung: alten Ordner bzw. altes Paket entfernen.
- **Doppelte Migrationen:** Liegen dieselben Migrationen in zwei Erweiterungsordnern (etwa nach dem Auspacken über einen
  alten Stand), bricht der Start mit „Die Migrationen der Erweiterungsordner „…“ und „…“ sind doppelt …“ ab. Die Meldung
  steht auch auf der Notseite. Vor dem Auspacken über einen alten Stand deshalb `extensions/` leeren.
- **Gemeinsame alte Kennung:** Nennen zwei Erweiterungen dieselbe alte Kennung, werden beide nicht geladen.
- **Daten einer anderen Erweiterung:** Liegen unter einer der Kennungen der neuen Erweiterung (ihrer `id` oder einer aus
  `legacy_ids`) schon Daten einer anderen, übernimmt die neue sie erst, wenn ein Admin (`extensions.manage`) es erlaubt.
  - „Daten einer anderen“ heißt: eine Registry-Zeile, die die Kennung als `id`, im gespeicherten Manifest als `id` oder
    in dessen `legacy_ids` trägt und einer anderen Erweiterung gehört (andere `id` im gespeicherten Manifest, oder ein
    Paket will ein mitgeliefertes Modul ersetzen). Bei einer früheren Kennung zählen auch Aktionen und
    Tresor-Einträge unter ihr, für die es keine Zeile mehr gibt.
  - Bis dahin wird sie nicht geladen. Im Protokoll steht „Unter „…“ liegen noch gespeicherte Daten einer anderen
    Erweiterung. Die neue übernimmt sie erst, wenn ein Admin das unter Einstellungen → Erweiterungen erlaubt.“
  - Erlaubt wird auf der Karte der bisherigen Erweiterung („Übernahme erlauben“,
    `POST /api/v1/extensions/<neu>/takeover`), im Protokoll steht dann `extension.takeover_allowed`. Die Übernahme gilt
    ab dem nächsten Start; bis dahin zeigt die Karte „Übernahme erlaubt“, und keine der beiden läuft.
  - Die Erlaubnis gilt für Kennung, Quelle (Paket oder Ordner) und die Rechte, die die neue beim Erlauben hatte, nicht
    für ein bestimmtes Paket. Will sie später mehr Rechte oder kommt sie aus einer anderen Quelle, fragt Deck neu. Fehlt
    sie bei einem Start, verfällt die Erlaubnis.
  - Will die neue mehr Rechte, als die bisherige hatte, schaltet das Erlauben deren Zeile aus, und kein Anlass aus
    `enable_on` schaltet sie selbst ein; eingeschaltet wird die neue dann bewusst, wie bei `adopts`.
  - Ein Rückweg auf die frühere Erweiterung nach einer Übernahme fragt ebenfalls, denn die Zeile trägt dann das
    Manifest der neuen.
  - Ohne Rückfrage gilt eine Umbenennung, wenn unter der Kennung nichts liegt, oder wenn die neue Erweiterung
    mitgeliefert ist und alle betroffenen Zeilen ebenfalls (so wie `docker` mit `service-matrix`). Eine Zeile, die
    schon das Manifest der neuen trägt, ist ihre eigene; was vor diesem Stand übernommen wurde, bleibt übernommen.
  - Grund: Sonst bekäme ein nachinstalliertes Paket mit der Kennung eines entfernten Moduls dessen Zeile samt Zustand,
    Einstellungen, Aktionen und Tresor-Einträgen. War das Modul eingeschaltet, liefe das Paket beim nächsten Start mit
    allen Rechten aus seinem eigenen Manifest, ohne dass es jemand eingeschaltet hat.
  - Eine wartende Erweiterung zählt nicht als Anspruch: Ein Paket mit einer früheren Kennung eines mitgelieferten
    Moduls (etwa `service-matrix`) verdrängt dieses nicht. Wollen zwei Pakete dieselben Daten, warten beide.
  - Nicht erkannt werden Daten unter einer Kennung, zu der es weder eine Zeile noch Aktionen oder Tresor-Einträge gibt
    (etwa nur ein Datenordner); das kommt nur vor, wenn jemand Zeilen von Hand löscht.

**Verwaister Zwilling.** Nach „Neuinstallation mit neuer Kennung → Rückweg aufs alte Image → wieder neu“ oder bei
mehreren alten Zeilen gilt nur eine Zeile (Reihenfolge wie oben). Jede weitere bleibt unverändert liegen und wird nie
geladen, nie automatisch eingeschaltet, nie geändert und nicht in `GET /extensions` gelistet. Ändernde Aufrufe über die
alte Kern-Adresse (`/api/v1/extensions/<alt>/…`) antworten dann mit `409`, lesen geht weiter. Das Protokoll meldet:
„Erweiterung 'neuer-name' nutzt die Zeile '…'; die Zeile der alten Kennung '…' bleibt unverändert liegen und wird nicht
geladen.“ Was in der Rückweg-Zeit unter der alten Kennung eingestellt wurde (Einstellungen, Zeitpläne), kommt nicht mit.

**Grenzen:**
- **Server-Anbieter:** Eine Erweiterung, die Server anlegt (`hosts.write`, `ctx.hosts.upsert_discovered()`), kann noch
  nicht umbenannt werden: Die Server und ihre Markierungen tragen die Kennung des Anbieters (`provider_ext_id`,
  `managed_by_ext_id`). Der Kern lehnt `legacy_ids` zusammen mit `hosts.write` beim Entdecken ab („Erweiterungen, die
  Server anlegen, können noch nicht umbenannt werden (legacy_ids zusammen mit hosts.write).“); die Erweiterung wird nicht
  geladen, der Grund steht im Protokoll und in der Zeile der Erweiterung. Alle anderen Berechtigungen gehen.
- `GET /jobs?ext_id=` filtert nach der Speicher-Kennung, `GET /capabilities` nennt nur die neue Kennung.

### Teil eines anderen Moduls übernehmen: `adopts`

Zieht ein Teil von einem Modul in ein eigenes (so ist Pi-hole aus „Netzwerk“ zum Modul `pihole` geworden), nennt das neue
Modul die Quelle in `[[extension.adopts]]`:

```toml
[[extension.adopts]]
from     = "network"                            # Kennung des Moduls, das den Teil bisher hatte
settings = "pihole"                             # dieser Abschnitt seiner Einstellungen wird zu den eigenen
widgets  = { pihole = "status" }                # Kacheln im Cockpit: alte Kennung = eigene
routes   = { "/pihole" = "/summary" }           # alte Adresse unter /api/v1/ext/network = eigene Route
secrets  = ["network-pihole-password"]          # Tresor-Einträge, die zu eigenen werden
```

Außer `from` ist alles optional; ein unbekannter Schlüssel ist ein Fehler im Manifest.

**Wann übernommen wird:** einmal, beim allerersten Entdecken des neuen Moduls, und nur aus einer Zeile, die es schon vor
diesem Start gab. Bei einer frischen Installation sind beide Module einfach neu. Die Zeile der Quelle bleibt unverändert,
ein Rückweg aufs alte Image findet sie, wie sie war. Das Protokoll hält `extension.adopted` fest (`from`, `settings`,
`enabled`, `widgets`, `secrets`, `extra_permissions`).
- **Einstellungen:** der Abschnitt `settings` der Quelle, als Kopie.
- **Ein/Aus:** eingeschaltet, wenn die Quelle an war, der Abschnitt wirklich ausgefüllt ist (nicht nur Vorgaben) **und**
  die Quelle schon alle Rechte des neuen Moduls hatte (ihre `granted_permissions`). Sonst bleibt es aus, bis es jemand
  bewusst einschaltet; fehlende Rechte stehen in `extra_permissions` und im Log. Das Ein/Aus gilt in beiden Fällen als
  gewählt, `enable_on` schaltet das Modul also nicht von selbst ein.
- **Kacheln:** in jedem Cockpit an derselben Stelle, mit Größe und Sichtbarkeit. Steht die neue Kachel schon da, kommt
  keine zweite dazu.
- **Tresor:** Einträge, die der Quelle gehören und die das neue Modul über `secrets.read:` lesen darf, gehören danach dem
  neuen Modul.
- **Alte Adressen (`routes`):** Solange das neue Modul an ist, antworten `/api/v1/ext/<from>/<alt>` wie die eigene Route
  (dieselbe Anmeldeprüfung, dieselben Rechte, im OpenAPI-Schema als veraltet markiert). Bedient die geladene Quelle eine
  alte Adresse noch selbst, bleibt sie bei der Quelle (Log: „… bedient … selbst, keine Weiterleitung.“). Eine alte
  Adresse ohne passende eigene Route meldet das Log beim Einschalten.

**Nur unter mitgelieferten Modulen:** Übernommen wird nur, wenn das neue Modul **und** die Quelle mitgeliefert sind
(`source = "bundled"`, aus dem Ordner `extensions/`). Ein nachinstalliertes Paket (pip) mit `adopts` übernimmt nichts
und hängt sich unter keine fremde Adresse. Im Log steht dann „Erweiterung '…' (pip) übernimmt nichts von '…': nur
mitgelieferte Module übernehmen voneinander.“

**Jede Kennung nur einmal:** Gibt es eine Kennung doppelt (etwa ein Paket mit der Kennung eines mitgelieferten Moduls),
gilt der erste Fund, und der Ordner `extensions/` wird vor den Paketen durchsucht. Jeder weitere Fund wird nicht
geladen, im Log steht „Erweiterung '…' (pip, …) wird nicht geladen: Die Kennung gibt es schon (bundled, …).“ So kann
ein Paket ein mitgeliefertes Modul nicht samt Einstellungen, Rechten und Übernahme ersetzen. In `adopts.routes` sind `.`
und `..` als Abschnitt nicht erlaubt.

Die alten Adressen bleiben in allen 1.x erhalten (als veraltet markiert) und fallen frühestens mit 2.0 weg
([04 §7](04-API.md#7-kompatibilität)).

### Einstellungs-Schema: `settings.schema.json` und die `x-*`-Zusätze

Der Kern baut aus dem JSON-Schema die Einstellungsseite der Extension (Einstellungen →
Erweiterungen). Unterstützt sind `type` (`string`, `integer`, `number`, `boolean`, `array`,
`object`), `title`, `description`, `default`, `enum`, `required`, `properties`, `items`,
`pattern` und `maxItems` (Listen; mehr Einträge lehnt das Speichern mit `422` ab). Dazu diese Zusätze (alle optional,
unbekannte werden ignoriert):

| Zusatz | Wo | Wirkung |
|---|---|---|
| `x-advanced` | Feld | Steht unter „Erweitert“, eingeklappt. |
| `x-hidden` | Feld | Wird nicht angezeigt (interner Zustand). Auf der obersten Ebene übernimmt `PUT /extensions/{id}/settings` das Feld nie; es gehört den eigenen Routen der Extension (`ctx.settings.set()`). |
| `x-item-title` | Liste von Objekten | Wie ein Eintrag heißt („Server hinzufügen“). |
| `x-enum-labels` | Feld mit `enum` | Lesbare Texte je Wert: `{"all": "Alle Updates"}`. |
| `x-warning` | Feld | Gelber Hinweis unter der Überschrift, gleich beim Eintragen, etwa wenn das Feld einen Schutz abschwächt. Kurz: Grund und was man tun sollte. |
| `x-widget: "schedule"` | Text (Cron) | Zeitplan-Wähler statt Cron-Feld. `PUT /extensions/{id}/settings` prüft den Ausdruck wie beim Anmelden des Jobs und lehnt einen ungültigen mit `422` ab; leer bleibt erlaubt (dann gilt der Standard der Erweiterung). |
| `x-widget: "host"` | Text oder Liste von Texten | Auswahl aus den Servern (Wert = Servername, aus `GET /hosts`). Liste: Chips mit „Server hinzufügen“. Ohne Serverliste: Textfeld bzw. Wortliste. |
| `x-widget: "host-tag"` | Text oder Liste von Texten | Wie `host`, aber Auswahl aus den Markierungen (Tags) der Server, mit Anzahl. Eine gespeicherte Markierung, die es nicht mehr gibt, bleibt sichtbar. |
| `x-widget: "remote-select"` | Text | Auswahlliste, die die Extension selbst liefert (z. B. die Modelle eines KI-Servers). Braucht `x-options-url`. Schlägt die Abfrage fehl oder ist die Liste leer, erscheint ein Textfeld und der Grund. |
| `x-options-url` | `remote-select` | Pfad unter `/api/v1`, z. B. `/ext/shield/ai/models?which=primary`. Die Oberfläche schickt keine Formularwerte mit; die Extension fragt nur, was gespeichert ist (kein Adress-Parameter – sonst wäre die Route ein Weg für Anfragen an beliebige Adressen, samt Schlüssel). Nach einer neuen Adresse: speichern, dann „Neu laden“. Antwort: `{"options": [{"value": "…", "label": "…"}], "error": null}`; bei Problemen `options: []` und `error` als deutscher Satz (kein Fehlerstatus). |
| `x-empty-label` | Auswahl | Text für „nichts gewählt“ (Standard „– nicht gesetzt –“), z. B. „alle Server“. |
| `x-generate` | Text | Knopf neben dem Feld (Beschriftung `label`, Standard „Zufällig wählen“), der `prefix` plus `length` zufällige Zeichen aus `a-z0-9` einsetzt: `{"label": "Zufällig wählen", "prefix": "nodvard-", "length": 20}`. Der Zufall kommt von `crypto.getRandomValues` des Browsers. Das Ergebnis muss zum `pattern` des Felds passen (und in `maxLength`), sonst setzt die Oberfläche nichts ein; ein Test prüft das für die mitgelieferten Erweiterungen. |
| `x-qr-url` | Kopfebene | Pfad unter `/api/v1`, z. B. `/ext/ntfy/subscribe-link`. Unter dem Formular erscheint eine Karte mit QR-Code und dem Link als Text. Die Antwort enthält `url`, `text` und `error`. Wenn `qr_url` gesetzt ist, zeigt die Karte diese Adresse mit dem optionalen Hinweis `qr_text`. Sonst verwendet sie `url` und `text`. Ist kein Link möglich, enthält `error` einen deutschen Satz bei Status `200`. Die Extension berechnet den Link aus den gespeicherten Einstellungen, die Oberfläche lädt nach jedem Speichern neu. Der Link darf kein Geheimnis enthalten. |
| `pattern` | Text, Wörter einer Liste | Regulärer Ausdruck (wie JSON-Schema, nicht verankert). Die Oberfläche zeigt die Meldung am Feld und sperrt „Speichern“; das Backend prüft dasselbe (`422`). Leere Werte sind immer erlaubt. |
| `x-pattern-message` | neben `pattern` | Deutsche Meldung, wenn das Muster nicht passt (Standard: „Das Format stimmt nicht.“). |
| `minimum`, `maximum` | Zahl (`integer`, `number`) | Kleinster und größter erlaubter Wert, beide eingeschlossen. Die Oberfläche begrenzt das Feld und zeigt am Feld „Erlaubt sind Werte von 2 bis 59.“; `PUT /extensions/{id}/settings` prüft dasselbe (`422`). `NaN` und unendlich lehnt das Backend immer ab. Leer bleibt erlaubt (dann gilt `default`). Ein Wert, der vor der Grenze gespeichert wurde, bleibt stehen: Die Erweiterung sollte ihn beim Lesen selbst auf die Grenzen setzen. |
| `enum` mit Zahlen | Zahl (`integer`, `number`) | Auswahlliste, die eine **Zahl** speichert, keinen Text; `x-enum-labels` nennt die Werte lesbar (`{"10": "alle 10 Minuten"}`). Ein gespeicherter Wert, den die Liste nicht mehr anbietet, bleibt sichtbar („7 (nicht mehr wählbar)“); das Feld meldet es und sperrt „Speichern“. Das Backend lehnt so einen Wert mit `422` ab und nennt dabei den **Titel** des Felds statt seines Pfads. Für Abstände in Minuten, die als Zeitplan `*/N` laufen, nur Teiler von 60 anbieten (z. B. 5, 6, 10, 12, 15, 20, 30): `*/7` liefe um :49, um :56 und gleich wieder um :00. Ein früher gespeicherter Wert läuft mit dem nächstkleineren Teiler (7 → 6, 25 → 20); das setzt die Erweiterung beim Lesen selbst (Nodvard Shield `steps.minute_step`, System `warn_interval_min`). |
| `x-test-message` | Kopfebene | `true`, wenn die Extension einen `NotificationChannel` bereitstellt: die Verbindungskarte zeigt „Testnachricht senden“. |
| `x-required-any` | Kopfebene | „Eines von beidem“: Liste von Feldgruppen, z. B. `[["server_url", "topic"], ["channels"]]`. Ist keine Gruppe ganz ausgefüllt (bei Listen: mindestens ein Eintrag), meldet `GET /extensions` `needs_setup` mit einem Grund, der alle Gruppen nennt. Für Pflichtfelder, die nur in einem von mehreren Wegen nötig sind (`required` verlangte sie immer, auch beim Speichern). |
| `x-secrets` | Kopfebene | Liste der Geheimnisse (Tresor-Labels): `{"label": "proxmox-token:{name}", "title": "…", "description": "…", "per_item": "connections", "optional": true}`. `per_item` erzeugt je Eintrag der genannten Liste ein Geheimnis (über dessen `name`); fällt ein Eintrag beim Speichern über `PUT /extensions/{id}/settings` weg oder wird umbenannt, löscht der Kern sein Geheimnis, und ein neu angelegter Eintrag startet ohne (ein altes Geheimnis unter demselben Namen wird gelöscht). `optional: true`: die Extension arbeitet auch ohne; fehlt ein nicht-optionales Geheimnis oder ein `required`-Feld, meldet `GET /extensions` `needs_setup`. |
| `x-secret-bound-to` | Eintrag in `x-secrets` | Felder, an die das Geheimnis gebunden ist: bei `per_item` Feldnamen des Eintrags (`["base_url"]`), sonst Pfade wie `pihole.url`. Ändert sich eines davon über `PUT /extensions/{id}/settings`, löscht der Kern das Geheimnis (Antwort `secrets_cleared`, Protokoll `detail.secrets_cleared`), auch bei der ersten Adresse (leer → Wert); ohne gespeicherten Wert zählt der `default` des Felds. Keine Änderung sind andere Schreibweisen derselben Adresse: Groß-/Kleinschreibung von Schema und Rechnername, Standardport (`:80` bei http, `:443` bei https), `/` am Ende, Fragment (`#…`), fehlendes Schema (= `http://`). Ein anderer Pfad oder eine andere Abfrage (`?…`) zählt als Änderung. `PUT /extensions/{id}/secrets` nimmt das Geheimnis erst an, wenn eines der Felder gespeichert einen Wert oder `default` hat, sonst `409` („Erst die Adresse eintragen und die Einstellungen speichern, danach die Zugangsdaten hinterlegen.“). |

**Eigene Routen für Verbindungen.** Speichert eine Extension Einstellungen selbst (`ctx.settings.set()`,
etwa über eigene `/connections`-Routen), löscht der Kern keine Geheimnisse. Dann ruft sie
`ctx.secrets.delete(label)` selbst auf, wenn eine Verbindung neu angelegt oder entfernt wird oder ihre
Adresse wechselt. Für den Vergleich gibt es `nodvard_sdk.same_target(alt, neu)` (`True` = dasselbe Ziel,
nach denselben Regeln wie bei `x-secret-bound-to`; die Oberfläche rechnet dasselbe in
`frontend/src/lib/targetAddress.ts`). So machen es Proxmox VE und Proxmox-Backups.

**Verbindung testen.** Jede Extension mit Einstellungen bekommt in der Oberfläche den Knopf
„Verbindung testen“ (`POST /extensions/{id}/test`). Der Kern ruft dafür `health()` der
Extension auf (und `test()` ihres `NotificationChannel`, falls sie einen bereitstellt) und
übersetzt technische Fehler in verständliche deutsche Sätze (keine Antwort, Zugangsdaten
abgelehnt, Zertifikat, Adresse nicht gefunden, Weiterleitung (3xx) …). Für gute Meldungen genügt es, in
`HealthReport.message` den Fehlertext des HTTP-Clients zu lassen; bei mehreren Verbindungen
liefert `HealthReport.details` je Verbindung `{"name": {"healthy": bool, "error": "…"}}` – daraus
entsteht die Liste „Ergebnis je Verbindung“. Ein gesunder Eintrag darf `"note": "…"` tragen (ein fertiger Satz, etwa was
sich ohne Senden nicht prüfen ließ); er steht dann statt „Verbindung funktioniert.“ in der Liste, und die
Zusammenfassung lautet „Keine Fehler gefunden – Hinweise unten.“. Ein Eintrag mit `"verbatim": true` zeigt seinen
`error` unverändert (nur geschwärzt), statt ihn zu übersetzen. Kennzeichnet sich eine Ausnahme aus `send()` oder
`test()` des `NotificationChannel` mit `readable = True` und `verbatim = True`, zeigt der Kern ihren Satz unverändert
(für Sätze, die mehrere Ziele zusammenfassen; die Übersetzung nähme sonst den ersten HTTP-Code darin). Geheimnisse gehören nie in `message` oder
`details`; der Kern schwärzt bekannte Werte trotzdem.

### Einstiegsklasse

```python
from nodvard_sdk import NodvardExtension, ExtensionContext

class Extension(NodvardExtension):
    async def setup(self, ctx: ExtensionContext) -> None:
        """Nur registrieren. Kein I/O, keine Netzwerkzugriffe, kein DB-Schreiben."""

    async def on_start(self, ctx: ExtensionContext) -> None:
        """Hintergrundtasks starten. ctx.spawn() statt asyncio.create_task()."""

    async def on_stop(self, ctx: ExtensionContext) -> None:
        """Aufräumen. Über ctx.spawn gestartete Tasks werden automatisch beendet."""

    async def health(self, ctx: ExtensionContext) -> HealthReport:
        """Optional. Speist die Registry-UI und das Notification-Center."""

    async def on_settings_changed(self, ctx: ExtensionContext, values: dict) -> None:
        """Optional. Nach jedem ctx.settings.set() -- nach dem Speichern, get() liefert
        schon die neuen Werte. Ein set() hier drin loest den Hook nicht erneut aus; eine
        Ausnahme wird geloggt und macht das Speichern nicht rueckgaengig."""

    async def on_secret_changed(self, ctx: ExtensionContext, label: str) -> None:
        """Optional. Ein Geheimnis, das die Extension lesen darf (`secrets.read:<label>`),
        wurde über Tresor oder Modul-Einstellungen angelegt, ersetzt oder gelöscht. Kommt
        nach dem Speichern; zwischengespeicherte Anmeldungen hier verwerfen. Höchstens
        10 Sekunden, eine Ausnahme wird geloggt. Nicht bei Änderungen über ctx.secrets
        und nicht nach einer Wiederherstellung (danach startet die Extension ohnehin neu)."""
```

Die Trennung `setup` / `on_start` ist keine Kosmetik: sie erlaubt dem Kern, erst **alle**
Registrierungen einzusammeln (und damit Router, Navigation und Widget-Katalog in einem
Rutsch zu bauen), bevor irgendein Hintergrundtask läuft und Ereignisse in einen noch
halbfertigen Bus schiebt.

### Änderungen im Tresor empfangen

Eine Erweiterung registriert sich durch Überschreiben von `on_secret_changed(ctx, label)`
in ihrer `NodvardExtension`-Klasse. Eine zusätzliche Registrierung ist nicht nötig.
`label` ist der Schlüsselname, `ctx.ext_id` die Kennung des empfangenden Moduls.
Der Klartext wird nicht mitgegeben. Alle geladenen Module mit einem passenden erteilten
`secrets.read:<label>`-Recht bekommen den Aufruf, auch mit einem Muster wie `dienst-*`.
Der Besitzer des Geheimnisses muss nicht das empfangende Modul sein.

Der Kern speichert zuerst und wartet dann auf die Hooks. Ein erneutes Lesen im Hook
liefert bereits den neuen Wert. Das gilt für Anlegen, Ersetzen und Löschen über den
Tresor und die Modul-Einstellungen sowie für das automatische Entfernen eines an die
Adresse gebundenen Geheimnisses. Reine Metadatenänderungen lösen keinen Aufruf aus.
Die Hooks verschiedener Module laufen gleichzeitig, je Modul mit höchstens zehn Sekunden
für alle betroffenen Labels. Fehler und Zeitüberschreitungen werden protokolliert;
der gespeicherte Wert bleibt bestehen. Der Hook übernimmt keine Nutzeridentität.

Im Hook Sitzungen, Ergebnisse und Pausen nach Anmeldefehlern der betroffenen Verbindung
verwerfen. Eine noch laufende Abfrage darf danach keinen gültigen Cache oder eine neue
gemeinsam genutzte Sitzung mit dem alten Wert hinterlassen. Die nächste Verbindung und
„Verbindung testen“ lesen das Geheimnis erneut. Wer `ctx.secrets` selbst verändert, muss
seinen Cache selbst verwerfen, da dieser Weg keinen Hook aufruft.

Die mitgelieferten Module behandeln ihre Zugänge so:

| Module | Verhalten beim Geheimniswechsel | Nachweis unter `backend/tests/` |
|---|---|---|
| Pi-hole, Nginx Proxy Manager | Gemeinsamer Hook verwirft die Sitzung; der Verbindungstest meldet frisch an | `test_ext_pihole.py`, `test_ext_npm.py` |
| qBittorrent, Synology DSM | Hook verwirft Sitzung, Ergebnis und Anmeldepause je Verbindung | `test_ext_qbittorrent.py`, `test_ext_synology.py`, `test_ext_synology_devices.py` |
| Home Assistant, Jellyfin, Plex, Uptime Kuma | Hook verwirft Ergebnis und Anmeldepause je Verbindung | `test_ext_home_assistant.py`, `test_ext_jellyfin.py`, `test_ext_plex.py`, `test_ext_uptime_kuma.py` |
| Nextcloud | Hook verwirft Serverinfo-Ergebnis und Pause; WebDAV liest das App-Passwort je Verbindung | `test_ext_nextcloud.py`, `test_ext_nextcloud_serverinfo.py` |
| Proxmox, Backups | Bauen ihre Connectoren bei jedem Aufruf mit dem aktuellen Token, ohne Zugangscache | `test_ext_proxmox.py`, `test_ext_backups.py` |
| Docker | Git-Holen und Git-Abfragen lesen das Token je Auftrag; Registry-Anmeldung liest das Passwort je Anmeldung | `test_ext_docker_git.py`, `test_ext_docker_registries.py` |
| Shield-Ollama | Anfrage, Modellliste und Verbindungstest lesen den Schlüssel je Aufruf | `test_ext_shield_models.py` |
| ntfy | Versand und Verbindungstest lesen das Token je Aufruf; weitere Kanäle lesen ihre Adresse aus dem Tresor | `test_ext_ntfy.py`, `test_ext_ntfy_kanaele.py` |
| Skripte | Liest geheime Parameter bei jeder Ausführung, auch nach einer Freigabe | `test_ext_scripts.py` |
| Vaultwarden | Öffentliche Statusabfragen ohne Passwort oder Token; kein Zugangscache | `test_ext_vaultwarden.py` |

Eine Registry-Anmeldung liegt zusätzlich auf dem Docker-Server. Ein Passwortwechsel
im Tresor führt dort keine automatische Anmeldung aus; die nächste ausdrücklich
ausgelöste Anmeldung nutzt das neue Passwort.

---

## 2. Der `ExtensionContext`

Das einzige Objekt, das eine Extension vom Kern bekommt. Alles daran ist
permission-geprüft und schreibt bei Bedarf ins Audit-Log.

| Handle | Zweck | Permission |
|---|---|---|
| `ctx.api` | `include_router(r, permission=…, public=…)` → `/api/v1/ext/<id>/…`, ohne weitere Angabe nur mit Anmeldung (siehe „Routen und Anmeldung“ unten). Fängt eine Route `HostUnreachable` oder einen SSH-Fehler nicht selbst ab, antwortet der Kern mit `502` und dem Grund in `detail` (nicht `500`, kein Traceback im Container-Protokoll). Für Antworten, die lange offen bleiben (etwa ein Live-Log), liefert `Depends(ctx.api.access_watch("<recht>"))` ein Objekt, dessen `await ended_reason()` `None` ergibt, solange Konto, Recht und Anmeldung noch gelten, sonst den Grund als Satz; die Route fragt es regelmäßig und beendet dann die Antwort | —; `public=True`: `api.public` |
| `ctx.ui` | `register_page()`, `register_widget()`, `unregister_widget()`, `register_nav()` | — |
| `ctx.connectors` | `register_type(ConnectorType)` | — |
| `ctx.capabilities` | `provide(protokoll_instanz)` | je Protokoll |
| `ctx.actions` | `register(ActionSpec)`, `propose(ActionRequest)` (optional mit `standing_approval`, siehe §3; als `proposed_by` gilt ein Mensch nur, wenn der Kern ihn gerade kennt, eine Erweiterung nur unter ihrer eigenen Kennung, KI und Zeitplan frei, sonst `PermissionDenied`; ältere Kerne nahmen jeden; schlägt nicht die Erweiterung selbst vor, nennt sie das Protokoll in `detail.via`; Einzelheiten in §3, „Wer vorschlägt“), `check_standing_approval(granted_by_user_id, risk=…)` (gälte eine Dauerfreigabe dieser Person heute noch? `None` = ja, sonst der Grund), `waiting_count()` (wie viele Vorschläge aller Module auf eine Freigabe warten, nur die Zahl) | `hosts.execute` u. a.; Dauerfreigabe: `actions.standing_approval`; `waiting_count()`: `hosts.read` |
| `ctx.hosts` | `list()`, `get()`, `upsert_discovered()`, `mark_gone(provider_refs)`: markiert eigene Server (nur die dieser Erweiterung) als beim Anbieter nicht mehr vorhanden, etwa einen in Proxmox gelöschten Gast; die Oberfläche zeigt sie grau und bietet „Entfernen“ an. Ein schon markierter Server behält den ersten Zeitpunkt (`gone_since`), ein späteres `upsert_discovered()` mit derselben Kennung hebt die Markierung auf. Nur für Bereiche aufrufen, die gerade vollständig gelesen wurden, nie für eine nicht erreichbare Verbindung. Gibt zurück, wie viele Server neu markiert wurden. Ältere Kerne haben die Methode nicht. `set_status(provider_refs, status)`: setzt nur den Zustand eigener Server, ohne die übrigen Felder neu zu melden, etwa `HostStatus.DOWN` für die Knoten einer nicht erreichbaren Verbindung (die Startseite zeigt sie dann als „nicht erreichbar“) oder `HostStatus.UNKNOWN` für Gäste, deren Liste nicht lesbar war. Server in Wartung und als nicht mehr vorhanden markierte bleiben unberührt, `HostStatus.MAINTENANCE` setzt die Methode nicht (`ValueError`). Der nächste `upsert_discovered()` setzt wieder den gemeldeten Zustand. Gibt zurück, wie viele Server sich geändert haben; keine Meldung und kein Ereignis. Ältere Kerne haben die Methode nicht | `hosts.read` / `hosts.write` (`mark_gone()`, `set_status()` und `upsert_discovered()` brauchen `hosts.write`) |
| `ctx.exec` | `run(host, command)`, `stream(host, command)` (laufende Ausgabe, z. B. Live-Logs), `open_shell(host)`, `sftp(host)`. Dazu `run_argv(host, argv, stdin=None)` und `stream_argv(host, argv)`: Die Erweiterung gibt eine Liste von Wörtern (`["docker", "compose", "-f", pfad, "config"]`), der Kern setzt daraus mit POSIX-Quoting (`shlex.join`) die Kommandozeile zusammen. Ein Wert aus einer Eingabe wird so nie zu Shell-Syntax; für alles, was nicht feststeht, ist das der empfohlene Weg. Vor Optionen schützt das Quoting nicht: Ein Wert mit führendem `-` liest das Programm als Option, darum Eingabewerte, die als Argument dienen, mit `--` vom Rest trennen. Eine Zeichenkette statt einer Liste, ein leeres `argv`, ein leeres erstes Wort, ein erstes Wort wie `NAME=wert` (die Shell setzte es als Variable), ein Wort, das keine Zeichenkette ist, oder ein NUL-Zeichen: `TypeError`/`ValueError`, bevor eine Verbindung aufgebaut wird. Sperrliste und Recht wie bei `run()`, geprüft wird die zusammengesetzte Zeile. `stdin` (Text als UTF-8 oder Bytes) geht nur in die Standardeingabe, nie auf die Kommandozeile und nie ins Protokoll; danach bekommt der Prozess EOF, auch bei leeren Daten (etwa um eine Datei zu prüfen, ohne sie zu schreiben). Die Login-Shell des Servers muss eine POSIX-Shell sein (sh, bash, dash, zsh), wie bei `run()`. Einen Befehl über 8000 Byte schickt der Kern bei `run()` und `run_argv()` ohne `stdin` über die Standardeingabe (außer an Windows-Server), weil kleine SSH-Server wie Dropbear sonst die ganze Verbindung abbrechen. Ein solcher Befehl darf kein NUL-Zeichen enthalten (`ValueError`). Mit `stdin` und bei `stream()`, `stream_argv()` und `open_shell(command=…)` geht das nicht (die Standardeingabe gehört dem Befehl, oder das Terminal schriebe ihn zurück): Dort scheitert ein Befehl über 8000 Byte, bevor etwas gesendet wird, auch an einem Server wie OpenSSH, der ihn annähme, mit einem `SshError`, dessen Text ein fertiger Satz ist (`readable = True`, „Der Befehl ist mit … Byte zu lang für eine SSH-Befehlszeile …“). Windows-Server sind ausgenommen. Ältere Kerne haben beide Methoden nicht | `hosts.execute` |
| `ctx.secrets` | `get_handle(label)`, `exists(label)` (nur mit dem Recht für dieses Label, ein Anmelde-Geheimnis gilt als nicht vorhanden; ältere Kerne prüfen das nicht), `create()`, `delete(label)` (löscht das Geheimnis; `True`, wenn es eines gab, sonst `False`; Protokoll `extension.secret_removed`; ältere Kerne haben es nicht), `replace(label=, value=)` (neuer Wert in einem Schritt, scheitert es, bleibt der alte; `SecretUnavailable`, wenn es keines gibt; Protokoll `extension.secret_set`; ältere Kerne haben es nicht). Ersetzen und löschen darf eine Erweiterung nur ihre **eigenen** Geheimnisse (angelegt unter ihrer Kennung oder einer früheren, über `create()` oder ihre Einstellungsseite); sonst `SecretNotOwned` (eine Art `PermissionDenied`), und das Geheimnis bleibt unverändert. Lesen geht weiter nach dem Recht. Ein Geheimnis der Zwei-Faktor-Anmeldung eines Kontos bekommt keine Erweiterung, auch nicht zum Lesen | `secrets.read:<label>` |
| `ctx.vault_use` | Context-Manager, der einen Wert nur im Speicher materialisiert. Geprüft werden Recht und Anmelde-Geheimnis am gespeicherten Geheimnis zur ID des Handles, nicht am Label im Handle: Ein selbst gebautes Handle kommt so an nichts, was `get_handle()` nicht auch liefert (sonst `PermissionDenied` bzw. `SecretNotOwned`, beide nennen nur das Label aus dem Handle; `SecretUnavailable`, wenn es die ID nicht gibt) | dito |
| `ctx.db` | AsyncSession-Factory, **nur** auf `ext_<id>_*`-Tabellen (nach einer Umbenennung auch auf die Präfixe der alten Kennungen, siehe §1 „Erweiterung umbenennen“). SQLite prüft jede Anweisung: Andere Tabellen (auch `sqlite_master`), PRAGMA, ATTACH und Schemaänderungen enden mit `sqlalchemy.exc.DatabaseError` („not authorized“ bzw. „access to … is prohibited“) und einer Warnung im Log. Eine Session gilt nur innerhalb von `async with`, danach wirft jede Anweisung `RuntimeError` | — |
| `ctx.settings` | `declare(schema)`, `get()`, `set()`, `core(key)` (liest nur die Kern-Einstellungen `system.timezone` und `maintenance.windows`, sonst `PermissionDenied`; ältere Kerne lieferten jede) | — |
| `ctx.scheduler` | `register_job(JobSpec)`; Bei `POST /jobs/{id}/run` prüft der Kern das optionale `manual_permission` und alle Rechte aus `manual_permissions` (`JobSpecWithManualPermissions`). `nodvard_sdk.current_job_actor()` gibt dem Handler den angemeldeten Nutzer dieses Aufrufs zurück, sonst `None`. Löst ein Nutzer über die Erweiterung `trigger()` aus, prüft die Erweiterung die nötigen Rechte selbst. `validate_schedule(schedule)` prüft einen Cron-Ausdruck genau so wie `register_job()`, ohne etwas anzumelden (`ValueError` mit deutscher Meldung): für Zeitpläne, die eine Erweiterung selbst speichert (etwa den eines Skripts), erst prüfen, dann speichern, denn ein gespeicherter kaputter Zeitplan ließe `register_job()` beim nächsten Start scheitern. Ältere Kerne haben die Methode nicht. Meldet ein Job-Handler einen erwarteten Fehlschlag mit `NodvardError`, steht der Lauf als fehlgeschlagen mit diesem Text da, ohne Traceback (im Lauf-Protokoll und im Container-Log); jede andere Ausnahme kommt mit Traceback. Ein Lauf nach Zeitplan kennt keinen Menschen, auch wenn der Job in einer Anfrage angemeldet wurde; ein Lauf von Hand (`POST /jobs/{id}/run`) kennt den, der ihn auslöst (§3, „Wer vorschlägt“) | `schedule.register` |
| `ctx.events` | `publish(Event)`, `subscribe(pattern, handler)`; Namen beginnen mit `<kennung>.`, auch Kennungen aus `legacy_ids` und die Speicher-Kennung zählen als eigene. Kernereignisse darf nur der Kern veröffentlichen. Jeder Handler erhält eine eigene Kopie des Ereignisses und übernimmt weder Nutzer noch Aktionsfreigabe oder SSH-Zugriff des Aufrufers (§3, „Wer vorschlägt“) | Eigene Namen ohne Zusatzrecht. Für fremde Namen gilt `events.publish:<name>` beim Senden und `events.subscribe:<pattern>` bei deklarierten Abo-Rechten. |
| `ctx.notify` | `send(Notification, raise_on_failure=False)` → `NotifyResult` (`notification_id`, `suppressed`, `delivered`) – mit `raise_on_failure=True` wirft `NotificationNotDelivered`, wenn es Kanäle gab und keiner zugestellt hat (für „erneut versuchen“); `would_suppress(host_id=…, host_ids=…)` fragt nur, ob ein Wartungsfenster gerade still schalten würde (siehe unten) | `notify.send` |
| `ctx.audit` | `log(entry)`. Erweiterungen schreiben unter eigenem Namen, zum Beispiel `<kennung>.<ereignis>`. Aktionen, deren Name mit `mfa.`, `auth.`, `login.`, `system.` oder `user.` beginnt (Groß-/Kleinschreibung und Leerzeichen am Rand zählen nicht), schreibt nur der Kern, weil er sie wieder liest und danach entscheidet: Der Aufruf wirft dann `ValueError` und schreibt nichts. Mit `actor=` steht ein Mensch nur dann als Akteur im Eintrag, wenn der Kern ihn gerade kennt: den Nutzer der laufenden Anfrage (der Kern merkt ihn sich beim Prüfen des Zugangs-Tokens, etwa über `Depends(ctx.api.current_actor)`) oder, während der Kern eine Aktion ausführt, wer sie vorgeschlagen und wer sie freigegeben hat (§3, „Wer vorschlägt“). Sonst schreibt der Kern den Eintrag unter der Erweiterung und vermerkt den genannten Akteur nur in `detail.on_behalf_of` (ältere Kerne übernahmen jeden) | `audit.write` |
| `ctx.http` | vorkonfigurierter `httpx.AsyncClient` mit Zielprüfung, dazu `websocket(url, …)`. Die Zielprüfung gilt nur für die Start-Adresse: `websocket()` folgt Weiterleitungen (3xx) beim Verbindungsaufbau nie (`async with` wirft dann ein `ConnectionError` mit deutschem Text, eine zweite Verbindung entsteht nicht); `get()`, `post()`, `request()` und `stream()` folgen ihnen ebenfalls nie: Eine Antwort mit Status 3xx kommt unverändert zurück, und die Erweiterung fragt die neue Adresse selbst ab. `follow_redirects=True` (oder ein anderer Wahrheitswert) wirft `ValueError`, bevor eine Anfrage hinausgeht, auch mit `insecure_tls=True`; `follow_redirects=False` bleibt erlaubt. Grund: Die Prüfung der erlaubten Adressen (`net.outbound`) kennt nur die Adresse des Aufrufs, das Ziel einer Weiterleitung sähe sie nie. Einen Proxy aus der Umgebung (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, bei `websocket()` auch `WS_PROXY`, `WSS_PROXY`, `SOCKS_PROXY`) benutzt `ctx.http` nie, jede Verbindung geht direkt an die geprüfte Adresse; `SSL_CERT_FILE` und `SSL_CERT_DIR` gelten weiter. `peer_certificate(url)` liest nur das Zertifikat eines `https://`-/`wss://`-Ziels (Fingerabdruck SHA-256, `trusted`: gilt nach den Zertifizierungsstellen), ohne eine Anfrage zu senden. `pinned_sha256=` an `get()`, `post()`, `request()`, `stream()` und `websocket()` nimmt genau das Zertifikat mit diesem Fingerabdruck an und bricht sonst im TLS-Handshake mit `CertificateMismatch` ab, bevor ein Byte der Anfrage gesendet ist (für selbstsignierte Zertifikate, wenn etwas Geheimes hinausgeht; braucht wie `insecure_tls` `net.outbound.insecure_tls`). Aufrufe mit `pinned_sha256` merken sich keine Cookies des Servers. Mit nur `net.outbound:<cidr>` gehen nur IP-Adressen aus diesen Bereichen; ein DNS-Name braucht das freie Recht `net.outbound` (ältere Kerne ließen ihn ungeprüft durch). Geprüft wird beim Verbindungsaufbau die aufgelöste Adresse, verbunden wird genau mit ihr: Adressen des Rechners selbst (127.0.0.0/8, `::1`), link-lokale Adressen (169.254.0.0/16, `fe80::/10`) und 0.0.0.0 bzw. `::` sind auch mit dem freien `net.outbound` gesperrt, ebenso als IPv4 in IPv6 (`::ffff:127.0.0.1`, `::127.0.0.1`, NAT64 `64:ff9b::7f00:1`, 6to4 `2002:7f00:1::`), als Zahl (`2130706433`) oder über einen Namen wie `localhost`. Erreichbar sind sie nur mit einem eigenen Eintrag, dessen Bereich ganz in so einem Netz liegt, etwa `net.outbound:127.0.0.1` oder `net.outbound:::1/128` (ein weiter Bereich wie `net.outbound:0.0.0.0/0` zählt nicht); sonst wirft der Aufruf `TargetAddressBlocked` (aus `nodvard_sdk`, eine Unterart von `PermissionDenied`; ein Modul darf den Text unverändert zeigen) mit einem Satz für Anwender (Adresse bzw. Name und ein Rat je nach Art: Adresse im Heimnetz eintragen, bei einem anderen Namen als `localhost` zusätzlich DNS-Filter oder hosts-Eintrag prüfen, dem Gerät eine feste Adresse geben, statt 0.0.0.0 bzw. `::` die echte Adresse eintragen, oder bei einem Namen, der darauf zeigt, die Sperrliste des DNS-Filters prüfen); den nötigen Eintrag fürs Manifest schreibt das Protokoll (`nodvard_deck.ext`, je Erweiterung, Name und Adresse höchstens alle zehn Minuten). Liefert ein Name mehrere erlaubte Adressen, versucht `ctx.http` sie der Reihe nach, jede mit einem Teil der Frist, damit eine stumme Adresse die übrigen nicht aussticht (nacheinander, nicht gleichzeitig: Hängt die erste, etwa IPv6 ohne Route, kommt die nächste nach etwa der Hälfte der Frist dran) | `net.outbound:<cidr>` |
| `ctx.ws` | `broadcast(channel, payload)` auf `ext.<id>.*` (nach einer Umbenennung nur unter der neuen Kennung); empfangen nur Konten, die eine Kachel mit diesem `refresh.ws_channel` sehen dürfen, ohne Kachel nur `*` | — |
| `ctx.spawn` | überwachter Hintergrundtask mit Neustart-Politik; er kennt keinen Menschen, auch wenn er in einer Anfrage gestartet wurde (§3, „Wer vorschlägt“) | — |
| `ctx.logger` | strukturierter Logger, vorgetaggt mit der Extension-ID | — |
| `ctx.data_dir` | eigener, beschreibbarer Ordner der Extension (im Image `/app/data/ext/<id>/`, nach einer Umbenennung der Ordner der Speicher-Kennung, siehe §1). Dateien gehören hierher: Der Code im Image gehört root und ist schreibgeschützt, auch der eigene Paketordner. Neue Dateien sind nur für den Benutzer `nodvard-deck` lesbar | — |
| `ctx.instance_file` | Pfad der Kennungsdatei einer Installation ohne Docker (Einstellung `NODVARD_DECK_INSTANCE_FILE`, auch aus der `.env`, immer absolut, Vorgabe `/etc/nodvard-deck/instance`). Module lesen den Pfad nur hier, nie selbst aus der Umgebung; derselbe Pfad gilt auf fremden Servern, wenn ein Modul dort nach Deck sucht | — |

Nicht am Kontext und bewusst nicht verfügbar: direkter Zugriff auf Kern-Tabellen, das
`asyncio`-Loop-Objekt, andere Extensions (nur über `ctx.events` und deklarierte
`requires` + `ctx.capabilities.query()`).

### Ereignisrechte beim Update eigener Module

Bestehende Abos ohne `events.subscribe`-Eintrag im Manifest funktionieren weiter. Sobald das Manifest ein Abo-Recht
nennt, muss jedes Abo außerhalb des eigenen Namensraums von einem passenden Eintrag gedeckt sein. Trage dafür etwa
`events.subscribe:action.*` oder `events.subscribe:inventory.item_deleted` in `permissions` ein.
`events.subscribe:*` erlaubt alle Abos.

Für das Senden in einen fremden Modul-Namensraum ergänze `events.publish:<name>` in `permissions`.
Eigene Ereignisse müssen mit der Modulkennung beginnen.

### SSH und Freigabe

`ctx.exec.run()`, `run_argv()`, `stream()`, `stream_argv()`, `open_shell()` und `sftp()`
verlangen neben `hosts.execute` einen passenden Freigabekontext. Fehlt er, wirft der
Aufruf vor dem Verbindungsaufbau `ActionBlocked` aus `nodvard_sdk.errors` mit
`rule == "action_gate"`. Das ist kein Verbindungsfehler: nicht als „Server nicht
erreichbar“ abfangen. Änderungen mit `ctx.actions.propose()` vorschlagen und erst
im registrierten `ActionExecutor.execute()` ausführen.

Drei Kontexte erlauben SSH-Befehle:

| Kontext | Gültigkeit und Grenzen |
|---|---|
| Laufende Aktion | Das Gate setzt die Freigabe während `ActionExecutor.execute()`. Sie gilt nur für einen gesetzten `host_ref` und endet mit der Ausführung, auch bei Fehlern. Ohne Host-Bezug gibt es keinen SSH-Zugriff. Ein Lesekontext innerhalb der Aktion begrenzt zusätzlich Server, Erweiterung, Zugriffsart und Dauer; er kann den Aktionshost nicht übersteuern. |
| Geschützte Route | `GET` und `HEAD` erhalten bei `permission="hosts.read"` oder `permission="hosts.execute"` einen Befehlskontext. `ssh_read=True` erlaubt das auch mit einer anderen ausdrücklich gesetzten Berechtigung. `host_id` muss im Pfad oder Query eindeutig angegeben sein. Widersprüchliche oder mehrfach gesetzte Query-Werte werden abgewiesen. Ohne Host-Angabe gibt es keinen automatischen SSH-Kontext. `ssh_preflight=True` verlangt `permission="hosts.execute"` und erlaubt Vorprüfungen auch in `POST` und anderen Methoden. Der Kontext endet mit der Anfrage. |
| Ausdrücklicher Lesekontext | `with ctx.exec.read_access(host, timeout_s=30):` verlangt `hosts.read` und `hosts.execute`. Er gilt nur für diese Erweiterung und diesen Server, mit `0 < timeout_s <= 60`, und endet spätestens beim Verlassen des Blocks. |

Geplante und manuell ausgelöste Jobs sowie Sammelabfragen öffnen für jeden Server
einen eigenen `read_access`-Block. `ctx.scheduler.register_job()` erteilt keine SSH-Freigabe.

Die beiden Lesekontexte erlauben `run`, `run_argv`, `stream` und `stream_argv`, aber
kein `open_shell`. Nur der Routenkontext mit `hosts.execute` erlaubt zusätzlich
lesendes `sftp`; Schreiben, Umbenennen und Löschen bleiben dort gesperrt, auch
über geöffnete Dateien. Eine laufende Aktion erlaubt Shell und schreibendes SFTP.
Web-Terminal und Dateimanager erhalten ihre gesonderten Berechtigungen vom Kern.
Manifest-Berechtigungen und Sperrmuster für Befehle gelten weiterhin.

**Grenze:** Ein Lesekontext prüft nicht, ob ein Shell-Befehl tatsächlich nur liest.
Das Gate schützt vor versehentlichen direkten Änderungen aus gewöhnlichen POST-Routen
und Hintergrundaufgaben ohne Kontext. Es ist keine Sicherheitsgrenze gegen eine
Erweiterung, die über GET, einen Job oder `read_access` absichtlich Änderungen ausführt.
Shield nutzt `read_access` auch für Quarantäne sowie Start und Abbruch von Lynis;
Docker nutzt es nach einem Neustart für den automatischen Rückweg auf das alte Image.
Die automatischen Updates von Shield laufen im Job-Kontext ebenfalls ohne einzelne
Aktionsfreigabe. Diese Abläufe sind durch den Namen „Lesekontext“ nicht schreibgeschützt.

**Migration für Erweiterungsautoren:** `ctx.spawn` und Ereignis-Handler bekommen
keine eigene SSH-Freigabe. Ein geerbter Kontext wird mit seinem Ursprungsaufruf
ungültig, auch wenn die Hintergrundaufgabe weiterläuft. Für kurze Leseabfragen
einen eigenen Block öffnen, für Änderungen eine Aktion vorschlagen:

```python
with ctx.exec.read_access(host, timeout_s=30):
    result = await ctx.exec.run_argv(host, ["uname", "-r"])
```

Die Frist begrenzt neue Aufrufe; sie bricht einen bereits gestarteten SSH-Befehl
nicht ab. Dessen Laufzeit begrenzt `timeout_s` an `run()` oder `run_argv()`.
Mit `run(..., dedicated_connection=True)` bekommt ein Aufruf eine eigene SSH-Verbindung, die auch bei
Zeitüberschreitung oder Abbruch geschlossen wird.
Mit `read_access(..., dedicated_connection=True)` teilen sich `run()` und `run_argv()` im selben Task eine eigene
Verbindung bis zum Ende des Blocks. Aufrufe mit eigener Verbindung oder expliziter SSH-Zielbindung folgen ihren
jeweiligen Verbindungsregeln.
Ältere Kerne verlangten diesen Freigabekontext nicht. Die Laufzeitänderung ist in
`backend/tests/contract/breaking_exceptions.toml` verzeichnet; der SDK-Schnappschuss
allein erkennt sie nicht.

### Routen und Anmeldung

`ctx.api.include_router(router, prefix=…, permission=…, public=…)` hängt einen FastAPI-Router unter
`/api/v1/ext/<id><prefix>` ein. Die Prüfung gilt für **alle** Routen dieses Routers:

| Aufruf | Wer durchkommt |
|---|---|
| `include_router(r)` | jedes angemeldete Konto, ohne bestimmte Berechtigung (ohne Token `401`) |
| `include_router(r, permission="hosts.read")` | angemeldet **und** mit dieser Berechtigung (ohne Token `401`, ohne die Berechtigung `403`) |
| `include_router(r, public=True)` | jeder, auch ohne Anmeldung; braucht `api.public` im Manifest |

**Anmeldung ist keine Berechtigung.** Ohne `permission=` kommt jedes angemeldete Konto durch, egal
mit welcher Rolle. Routen, die Daten zeigen oder etwas ändern, setzen deshalb `permission=` oder
prüfen selbst. Früher blieb eine Route ohne `permission=` ganz ohne Prüfung; wer eine Adresse
bewusst ohne Anmeldung anbietet (z. B. für einen Webhook), stellt auf `public=True` um.

**`public=True`** geht nur mit der Berechtigung `api.public` im Manifest, sonst wirft der Aufruf
`PermissionDenied` und die Erweiterung steht auf Fehler. Zusammen mit `permission=` ist es ebenfalls
ein Fehler (`InvalidRegistration`). Beim Einschalten stehen die öffentlichen Adressen
(`/api/v1/ext/<id><prefix>`) im Protokoll, in `detail.public_routes` von `extension.enabled` bzw.
`extension.auto_enabled`; dazu kommt eine Warnung im Log.

**Grenzen der Prüfung.** Sie greift nur bei normalen FastAPI-Routen (`@router.get` usw.).
WebSocket-Routen, `router.add_route()` und `router.mount()` (z. B. `StaticFiles`) lehnt der Kern
ohne `public=True` ab (`InvalidRegistration`), die Erweiterung lässt sich dann nicht einschalten.
Mit `public=True` sichert die Erweiterung sie selbst ab. Geprüft wird nach `setup()` und nach
`on_start()`; hängt `on_start()` solche Routen an, nimmt der Kern die Erweiterung wieder heraus.
Was erst später zur Laufzeit an einen schon eingehängten Router kommt (etwa aus einem
Hintergrundtask), sieht der Kern nicht mehr: Solche Routen sichern sich selbst ab.

**Größe der Anfrage.** Der Kern nimmt an jeder Route höchstens 1 MiB an (`NODVARD_DECK_MAX_BODY_BYTES`), darüber
antwortet er mit `413` ([04 §1](04-API.md#1-konventionen)). Eine Route, die bewusst größere Uploads annimmt, erklärt das
mit `nodvard_sdk.max_body_bytes(limit)`: `@router.post(...)` ganz außen, `@max_body_bytes(...)` direkt über der Funktion.
`limit` ist eine Obergrenze in Bytes oder eine Funktion ohne Argumente, die sie bei jeder Anfrage liefert (für einstellbare
Grenzen). Der Kern prüft die `Content-Length` und zählt bei Anfragen ohne Längenangabe mit. Die Angabe hebt die Grenze
nur an; unter die allgemeine Grenze senken lässt sie sich nicht. Die Route sollte ihre Daten trotzdem als Strom lesen oder
eigene Prüfungen behalten. Mitgeliefert nutzen das `documents` (20 MB je Dokument) und `inventory` (5 MB je Bild).

Seiten im Frontend-Bundle schicken für diese Routen das Token mit (`Authorization: Bearer …` mit
dem Token aus `window.__nodvardDeck.getAccessToken()`). Die mitgelieferten Erweiterungen nehmen dafür `authedFetch`,
das das Token bei 401 erneuert (siehe §5); `HelloPage.tsx` in hello-world zeigt es als Vorlage.

### Meldungen und Wartungsfenster

Eine Meldung mit `payload["host_id"]` (ein Server) oder `payload["host_ids"]`
(Sammelmeldung, still nur, wenn **alle** Server in einem laufenden Fenster liegen)
schaltet ein Wartungsfenster stumm: Sie steht im Verlauf, geht aber an keinen Kanal
(docs/03 §9). Ohne Host-Bezug ist eine Meldung nie still.

- `send()` gibt `NotifyResult(notification_id, suppressed, delivered)` zurück. `suppressed=True`
  heißt: nur im Verlauf, kein Push. `delivered=True` heißt: mindestens ein Kanal hat die
  Meldung zugestellt; `False`: keiner – es ist kein Kanal eingerichtet, alle sind
  ausgefallen oder ein Wartungsfenster hat den Push unterdrückt; `None`: unbekannt
  (ältere Kerne). Ältere Kerne und Test-Doubles liefern `None` statt `NotifyResult` –
  Extensions werten das wie `suppressed=False` und `delivered=None` aus (z. B.
  `getattr(result, "suppressed", False) is True`, `getattr(result, "delivered", None)`).
  Wer den Rückgabewert nicht braucht, ändert nichts.
- `NotifyResult.skipped=True` heißt: Kein Kanal hat zugestellt, mindestens einer hat die Meldung bewusst
  übersprungen (z. B. unter der Mindest-Stufe von ntfy), und keiner ist ausgefallen. Ist neben dem übersprungenen
  ein Kanal ausgefallen, ist `skipped` `False`: Der Ausfall geht vor und darf nicht als „liegt nur unter der
  Mindest-Stufe“ durchgehen. Ein Kanal (`NotificationChannel.send`) meldet das Überspringen mit der Ausnahme
  `NotificationSkipped` aus `nodvard_sdk.errors`; der Kern verbucht die Zustellung dann als `skipped` (weder `sent`
  noch `failed`), und `raise_on_failure` wirft deswegen nicht. Ältere Kerne haben die Klasse nicht, dort scheitert
  schon der Import, und `skipped` ist `None`. Ein Kanal, der auch dort laufen soll, importiert sie so:
  `try: from nodvard_sdk.errors import NotificationSkipped` / `except ImportError: NotificationSkipped = None` und
  kehrt ohne die Klasse einfach zurück (ältere Kerne verbuchen das wie bisher als `sent`).
- `would_suppress(host_id=None, host_ids=None) -> bool` prüft dieselbe Regel, legt aber
  nichts an. Ein einzelner String als `host_ids` gilt wie in `send()` als kaputte Liste
  (nie still). Braucht ebenfalls `notify.send`.

**Muster für Zustandswächter** (Proxmox, Proxmox-Backups, Gameserver): Ein Wächter meldet nur
Zustandswechsel und merkt sich „gemeldet“. War diese Meldung stumm, merkt er sich das
zusätzlich („stumm gemeldet“) und fragt bei den folgenden Prüfungen nur
`would_suppress()` – so entsteht im Fenster genau **ein** stummer Verlaufseintrag, nicht
einer pro Prüfung. Ist das Fenster vorbei und der Zustand noch da, kommt die Meldung
**einmal hörbar** nach, mit „(seit dem Wartungsfenster)“ im Titel. Ist der Zustand schon
im Fenster wieder gut, gibt es keine nachgeholte Ausfallmeldung; die Entwarnung („wieder
online“) geht wie jede Meldung durch dieselbe Fensterprüfung – im Fenster also ebenfalls
nur in den Verlauf. Wird die Entwarnung erst nach dem Fenster bemerkt (zwischen zwei
Prüfungen), kommt sie hörbar, mit dem Hinweis, dass die Störung im Wartungsfenster lag.

**Die Entwarnung richtet sich nach dem Ausfall.** War der Ausfall hörbar (kam vor dem
Fenster oder als Nachmeldung) und fällt nur die Entwarnung ins Fenster, bleibt sie im
Fenster still (niemand wird nachts geweckt) und kommt nach dem Fenster **einmal hörbar**
nach, mit „(im Wartungsfenster)“ im Titel – einen gehörten Alarm schließt immer eine
gehörte Entwarnung, sonst bliebe er auf dem Handy offen. Fallen Ausfall und Entwarnung
beide ins Fenster, bleiben beide still. Der Wächter merkt sich dafür „Entwarnung
ausstehend“ (samt Host) im selben Zustand; fällt der Zustand vorher wieder aus, ist sie
überholt und entfällt. Die Nachmeldung selbst fällt in ein Fenster? Dann bleibt sie still
und kommt nach diesem Fenster.

Der Zustand („stumm gemeldet“, „Entwarnung ausstehend“, dazu der Host, für den das
Fenster galt) liegt dort, wo der Wächter ohnehin seinen Zustand hält (bei allen drei
`data_dir/watch-state.json`), und übersteht so einen Neustart des Dashboards. Ist der Host
gerade nicht lesbar, bleibt der Wächter beim gemerkten Host, statt sofort hörbar
nachzumelden. Geht die Zustandsdatei verloren, gibt es höchstens eine Meldung zu viel –
außer beim Join-Code des Gameservers: Er wird danach wie beim allerersten Lauf nur
gemerkt, ein im Fenster stumm gebliebener Code kommt dann nicht mehr nach.

---

## 3. Capabilities — der Kern der Entkopplung

Der Kern definiert eine kleine, endliche Menge von `Protocol`-Klassen. Er ruft sie auf,
ohne zu wissen, wer sie erfüllt.

```python
ctx.capabilities.provide(ProxmoxHostProvider(ctx))
```

Bei `ctx.capabilities.provide()` benötigt ein `NotificationChannel` das Recht `notify.send`.
`ActionExecutor` (auch über HTTP), `CommandRunner`, `TerminalTarget`, `ScopedTerminalTarget` und
`ConsoleTarget` benötigen `hosts.execute`. Fehlt ein Recht, wirft der Aufruf `PermissionDenied`,
bevor der Kern ein Protokoll registriert. `query()` liefert Push-Kanäle aus `requires` nur,
wenn das aufrufende Modul selbst `notify.send` hat. Die Ausführungsprotokolle bleiben dem Kern vorbehalten.

Ergänze bei bestehenden Paketen die benötigten Rechte in `[extension].permissions` der
`extension.toml`, installiere die aktualisierte Version und bestätige die Rechte beim
Einschalten unter Einstellungen → Erweiterungen.

| Protokoll | Wer implementiert es | Was der Kern damit baut |
|---|---|---|
| `HostProvider` | proxmox, docker, statisches Inventar | die Host-Liste, Node-Seite, Start/Stop-Aktionen |
| `TerminalTarget` | terminal (SSH), künftig serielle Shells | das Web-Terminal |
| `ScopedTerminalTarget` | docker (`scope = "container"`, `docker exec`) | eine Shell **in** etwas auf einem Server, im selben Web-Terminal (`POST /terminal/sessions` mit `scope`/`ref`, [04 §4](04-API.md#4-websocket)); `ref` prüft der Anbieter selbst. Dafür nimmt `ctx.exec.open_shell(host, cols=, rows=, command=)` ein Kommando, das mit PTY statt der Login-Shell läuft, geprüft gegen dieselbe Sperrliste wie `run()` |
| `ConsoleTarget` | proxmox (vncproxy/vncwebsocket) | die grafische Konsole (`/console/:hostId`, noVNC) |
| `FileSource` | terminal (SFTP), nextcloud (WebDAV) | den **einen** Dateimanager mit Seitenleiste |
| `FilePlaceProvider` | docker, proxmox, system | „Wichtige Orte“ eines Servers im Dateimanager |
| `AppSuggestionProvider` | npm (Nginx Proxy Manager) | Vorschläge für App-Kacheln auf der Seite „Apps“ (`GET /apps/suggestions`): `app_suggestions()` → `[AppSuggestion(name, url, source, host?)]`, nur vorhandenes Wissen; der Kern prüft, entdoppelt und lässt Bestehendes weg |
| `ActionExecutor` | terminal (SSH-Exec), proxmox (API-Aktionen) | die Ausführung hinter dem Gate |
| `AIProvider` | shield (Ollama), künftig andere | Chat, Diagnose, Zusammenfassungen |
| `NotificationChannel` | ntfy, E-Mail, Webhook | das Notification-Center |
| `MetricsProvider` | proxmox, docker, node-exporter | Kacheln und Verlaufsgrafiken; optional `sample_many()` für die Werte vieler Hosts in einem Aufruf (Übersicht im Cockpit) |
| `ServiceCatalog` | docker (Docker-API) | den App-Launcher |
| `BackupProvider` | backups (Proxmox-Jobs, restic …) | das Backup-Center |
| `SearchProvider` | beliebig | die globale Suche |
| `ConnectionReceiver` | backups (Art `proxmox`) | Übergabe von Zugängen zwischen Erweiterungen |
| `ConnectionReceiverWithSecretConfirmation` | backups (Art `proxmox`) | automatische Einrichtung von Proxmox-Backups mit Bestätigung für Änderungen an hinterlegten Geheimnissen |
| `GuestOps` | proxmox | nichts – nur zwischen Erweiterungen: begrenzter Zugriff auf Gäste (Zustand, eigene `nodvard-upd-*`-Snapshots, Starten und geordnetes Herunterfahren); der Anbieter prüft Host, Snapshot-Name und Aktion selbst und protokolliert jede Änderung; die Freigabe des Nutzers holt der Aufrufer ein |

**`GuestOps`: Freigabe für Gast-Eingriffe.** `ctx.capabilities.query(GuestOps)` liefert einen Wrapper.
Lesen bleibt ohne Freigabe möglich. `power` (Starten und geordnetes Herunterfahren), `snapshot_and_wait`
und `delete_snapshot` brauchen eine aktive, freigegebene Aktionsausführung für genau diesen Gast mit
Risikostufe `MEDIUM`, `HIGH` oder `CRITICAL`. `LOW` erlaubt keine Änderung, auch bei Automatik
„selbstständig bis niedrig“. `rollback_and_restore` bleibt ausschließlich unter `HIGH` erlaubt,
auch `CRITICAL` reicht dafür nicht. Bei Ablehnung wird der Anbieter nicht aufgerufen.

**`ConnectionReceiver` – Zugang für eine andere Erweiterung.** Erweiterungen importieren einander nicht, und Geheimnisse
gehen nie über den Ereignis-Bus. Legt eine Erweiterung beim Server einen Zugang für eine andere an, fragt sie deren
`ConnectionReceiver` über `ctx.capabilities.query()` ab – sichtbar nur für Erweiterungen, die sie in `requires` nennt.
`requires` macht die andere
nicht zur Pflicht: Ist sie aus, ist die Liste leer, und der Teil fällt weg. Ablauf: `connection_conflict(name=,
base_url=)` vor dem Anlegen (ein deutscher Satz oder `None`), dann `receive_connection(name=, base_url=, token_id=,
token_secret=SecretStr, tls_insecure_skip_verify=, pinned_sha256=None)` – der Empfänger trägt die Verbindung ein wie sein
Einstellungsformular und legt das Geheimnis in seinen eigenen Tresor-Eintrag. `pinned_sha256` (wahlweise, ergänzt): der
Fingerabdruck des Zertifikats, den die Person beim Anbieter ausdrücklich bestätigt hat – der Empfänger merkt ihn sich
(die Verbindung spricht dann nur mit genau diesem Zertifikat, „nicht prüfen“ gilt nicht) und ersetzt dabei einen alten;
ohne ihn bleibt ein gemerkter stehen. Rückgabe `{name, replaced_token_id}`, wahlweise dazu `tls_insecure_skip_verify`, `tls_fingerprint_sha256` und `enabled` (was danach gilt: eine vorhandene Verbindung wird nie still abgeschwächt, eine ausgeschaltete bleibt aus). Angenommen wird nur, was auch von Hand eingetragen werden könnte; ein fremdes Geheimnis unter dem Namen bleibt unverändert (`SecretNotOwned`, nichts geändert).
`received_token_ids()` nennt die Token-IDs aller seiner Verbindungen (nie ein Geheimnis).

Für die automatische Einrichtung von „Proxmox-Backups“ fragt „Proxmox VE“ das zusätzliche Protokoll
`ConnectionReceiverWithSecretConfirmation` ab. Dessen `stored_secret_at_stake(name=, base_url=)` meldet vorab, ob
ein hinterlegtes Geheimnis betroffen wäre. `receive_connection` ersetzt oder löscht es nur mit
`secret_change_confirmed=True`. Der Anbieter prüft dafür das
Passwort der angemeldeten Person über `Depends(ctx.api.secret_change_confirmation)`: Die Funktion
`await confirm(password, code, detail)` prüft Passwort und gegebenenfalls Zwei-Faktor-Code wie der Tresor (gedrosselt,
Fehlversuche im Protokoll) und liefert `None` oder die fertige Antwort (ohne Passwort `403 confirm_required`). Der
Empfänger prüft nicht, wer ihn aufruft; der Anbieter sichert seinen Weg selbst ab (Admin-Route, Protokoll). Gewählt statt eines Ereignisses (das
Geheimnis käme sonst auf den Bus) und statt eines Kern-Dienstes (der Kern kennt keine Erweiterung).

### Beispiel: `FileSource` — die Schnittstelle hinter dem Dateimanager

```python
@runtime_checkable
class FileSource(Protocol):
    source_id: str          # eindeutig innerhalb der Extension
    label: str              # "Nextcloud", "TrueNAS · tank/media", "root@docker"
    icon: str
    caps: FileSourceCaps    # write/rename/search/range_read/sync_status/quota/trash

    async def stat(self, path: PurePosixPath) -> FileEntry: ...
    async def list_dir(self, path, *, cursor=None) -> Page[FileEntry]: ...
    async def open_read(self, path, *, offset=0) -> AsyncIterator[bytes]: ...
    async def open_write(self, path, stream, *, size) -> FileEntry: ...
    async def mkdir(self, path) -> FileEntry: ...
    async def remove(self, path, *, recursive: bool) -> None: ...
    async def rename(self, src, dst) -> FileEntry: ...
    async def search(self, query: str, *, root) -> AsyncIterator[FileEntry]: ...
    async def info(self) -> SourceInfo: ...   # Quota, Health, Deep-Link fürs Info-Panel
```

Der Kern liefert daraus, **ohne eine einzige Zeile über Nextcloud oder TrueNAS zu
wissen**:

- die Seitenleiste (alle registrierten Quellen aller Extensions),
- die Explorer-Ansicht,
- die globale Suche als Fan-out über alle Quellen mit `caps.search`,
- **Drag & Drop zwischen Quellen** als generisches `open_read(A) → open_write(B)` mit
  Fortschritt über WS,
- Sync-Status-Icons für Quellen mit `caps.sync_status` (das OneDrive-Wolken-Verhalten),
- das Info-Panel aus `info()` (Speicherverbrauch, Pool-Health, SMART-Warnungen,
  Deep-Link in die native UI).

Eine neue Quelle hinzufügen heißt: ein Objekt registrieren. Kein Kern-Code ändert sich.

`open_write` sollte das Ziel erst ersetzen, wenn alles angekommen ist, und es nie vorab abschneiden: sonst wäre
bei einem Abbruch der alte Inhalt weg, und zeigen Quelle und Ziel auf dieselbe Datei, schnitte das Schreiben die
Quelle selbst ab (die SFTP-Quelle der terminal-Extension schreibt dafür, wo es geht, in eine Temp-Datei im Zielordner und benennt sie
danach um).

Trägt der Eintrag, den `open_write` zurückgibt, in `metadata` einen Text unter `notice`, zeigt der Dateimanager ihn
nach dem Hochladen hinter der Erfolgsmeldung (höchstens 200 Zeichen, reiner Text), etwa „wirkt erst nach einem Neustart“.

Optional, bewusst **kein** Pflichtmitglied des Protokolls: `async file_identity(path) -> dict | None`. Damit
erkennt der Kern vor einem Transfer, ob Quelle und Ziel dieselbe Datei sind (Link, `..`-Umweg, zweiter Eintrag
für denselben Rechner), und `/files/transfer` antwortet dann `409`. Rückgabe: `path` (der aufgelöste, absolute
Pfad) und, soweit bekannt, `size`, `mtime`, `uid`, `gid`, `mode` sowie `machine` (eine feste Kennung des
Rechners, etwa `/etc/machine-id`); `None`, wenn es die Datei nicht gibt oder die Quelle es nicht ermitteln kann.
Eine Ausnahme oder ein Rückgabewert, der kein `dict` ist, zählt wie `None`. Innerhalb derselben Quelle
entscheidet `path`. Über zwei Quellen hinweg sind zwei verschiedene `machine`-Kennungen immer zwei Dateien;
sonst müssen außer `path` auch alle fünf Werte vorhanden sein und übereinstimmen (geklonte Rechner teilen oft
dieselbe Kennung). Ohne `file_identity` erkennt der Kern nur den gleichen Pfad in derselben Quelle. Der Kern
liest es mit `getattr(source, "file_identity", None)`; ältere Quellen ohne die Methode bleiben gültig.

**Quellen, hinter denen ein Server steht:** Optional nennt eine Quelle `host_id: str | None`, die Kennung des
Servers, für den sie steht (etwa SFTP auf einen Host; die SSH-Quellen der terminal-Extension setzen sie). Der Kern gibt
sie in `GET /files/sources` als `host_id` weiter ([04 §3](04-API.md#dateien)), und der Dateimanager zeigt neben
der Quelle die Status-Ampel und das Betriebssystem dieses Servers. Fehlt das Attribut oder ist der Wert kein
nicht leerer Text, gilt `null`. Das Attribut ist wie `required_permission` kein Mitglied des Protokolls; der Kern liest
es mit `getattr(source, "host_id", None)`, ältere Quellen ohne es bleiben gültig.

**Quellen mit eigener Berechtigung:** Optional nennt eine Quelle `required_permission: str | None`
(fehlt das Attribut, gilt `None`). Dann zeigt und öffnet der Kern sie nur Nutzern, die diese
Berechtigung selbst haben; `files.read`/`files.write` allein reichen nicht. Gedacht ist das für
Quellen, die mit fremden Zugangsdaten arbeiten: Die SSH-Quellen der terminal-Extension verlangen
`hosts.execute`, weil der Zugriff mit dem Zugang des Servers läuft (oft root), nicht mit dem Konto
des Nutzers. Herunterladen, Suchen, Schreiben, Kopieren und verweigerte Zugriffe stehen für solche
Quellen im Audit-Log ([04 §3](04-API.md#dateien)). Das Attribut ist bewusst kein Mitglied des
Protokolls (`@runtime_checkable` würde sonst ältere Quellen ohne es abweisen); der Kern liest es
mit `getattr`. Ist der Wert kein Text oder leer, sehen und öffnen die Quelle nur Owner und `admin`.

**Fehler einer Quelle:** Die Quelle muss ihre Fehler nicht selbst übersetzen. Der Kern antwortet bei
`FileNotFoundError` mit `404`, bei jeder anderen Ausnahme mit `502` und `Zugriff auf die Quelle fehlgeschlagen: <Grund>`
([04 §3](04-API.md#dateien)). Netzfehler (Zeitüberschreitung, Verbindung abgelehnt oder abgebrochen, Name unbekannt,
kein Weg zum Server) werden zu einem deutschen Satz, von einem anderen `OSError` kommt nur der Name der Ausnahme an
(sein Text kann Pfade enthalten), sonst ihr Text. Ist der Text einer eigenen Ausnahme schon ein fertiger Satz für die
Oberfläche, setzt die Quelle an der Klasse `readable = True` (wie `WebDavError` der Nextcloud-Quelle): Dann kommt ein
nicht leerer Text unverändert an, und der Fall gilt wie ein Netzfehler als erwartbar (kein Traceback im
Container-Protokoll). Das Attribut ist wie `required_permission` kein Mitglied des Protokolls, der Kern liest es mit
`getattr`. Dasselbe gilt für Ausnahmen aus `MetricsProvider.sample()` (dann `502` mit dem Satz, [04](04-API.md)) und
aus `TerminalTarget.open()`; dort steht der Grund in der Fehlermeldung des
Terminals ([04 §4](04-API.md#4-websocket)).

**Wichtige Orte:** Ein `FilePlaceProvider` nennt für einen Server Abkürzungen im Dateimanager (Projektordner,
Protokolle, Sicherungen). `async places_for_host(host_id) -> list[FilePlace]`; `FilePlace` hat `label` (kurz, deutsch),
`path` (absolut, mit `/` am Anfang), `icon` und optional `hint`. Ein Anbieter nennt nur, was seine Erweiterung ohnehin weiß
(Etiketten aus dem schon gelesenen `docker ps`, die Speicherliste eines Knotens, der Host-Eintrag), und stellt dem Server
keine Fragen, nur um Orte zu raten; ohne Wissen liefert er eine leere Liste. Der Kern fragt alle Anbieter gleichzeitig
(`GET /files/places`, [04 §3](04-API.md#dateien)), gibt jedem sechs Sekunden, lässt Fehler eines Anbieters nur dessen Orte
kosten, entdoppelt nach Pfad und zeigt höchstens 30. Orte bekommt nur, wer zu diesem Server auch eine Dateiquelle öffnen
darf. Neu in dieser Fassung, rein additiv; ältere Erweiterungen sind nicht betroffen.

### Beispiel: `ActionExecutor` — die Schnittstelle hinter Nodvard Shield und dem Script-Repository

```python
@runtime_checkable
class ActionExecutor(Protocol):
    action_types: frozenset[str]     # z. B. {"shell.exec", "docker.restart"}
    async def execute(self, req: ActionRequest) -> ActionResult: ...
    async def dry_run(self, req: ActionRequest) -> DryRunReport | None: ...
```

Extensions rufen **nie** selbst aus. Sie schlagen vor:

```python
decision = await ctx.actions.propose(ActionRequest(
    action_type="shell.exec",
    host_ref=host.id,
    payload={"command": "docker restart nextcloud-app"},
    risk=Risk.MEDIUM,
    proposed_by=Actor.ai(model="qwen2.5:7b"),
    reason=begruendung,                  # Pflichtfeld, sonst ValidationError
    correlation_id=incident.id,
))
```

Der Kern entscheidet (Gate, siehe [01 §4](01-ARCHITECTURE.md#4-das-aktions-gate)),
auditiert, und führt gegebenenfalls über den passenden `ActionExecutor` aus.
`reason` ist im Datentyp als Pflichtfeld verankert — die Begründungspflicht
lässt sich damit nicht versehentlich umgehen.

**Wer vorschlägt (`proposed_by`).** Ein Mensch (`Actor.user`) gilt nur, wenn der Kern ihn gerade kennt: den Nutzer der
laufenden Anfrage (gemerkt beim Prüfen des Zugangs-Tokens, etwa über `Depends(ctx.api.current_actor)`) oder, während der
Kern eine Aktion ausführt, wer sie vorgeschlagen und wer sie freigegeben hat. Eine Aufgabe, die eine Route oder ein
Ausführer mit `asyncio.create_task` startet, kennt diese Menschen weiter (etwa eine Nachschau, die später ins Protokoll
schreibt). Ohne bekannten Menschen beginnen dagegen Aufgaben aus `ctx.spawn`, Läufe nach Zeitplan, `setup()`,
`on_start()`, `on_stop()`, `on_settings_changed()` und `on_secret_changed()` (samt dort mit `asyncio.create_task`
gestarteten Aufgaben) und Handler aus `ctx.events.subscribe()`, auch wenn sie in einer Anfrage laufen, etwa beim
Einschalten des Moduls, beim Speichern seiner Einstellungen oder nach einer Freigabe; ein Lauf von Hand
(`POST /jobs/{id}/run`) läuft in der Anfrage und kennt den, der ihn auslöst. Eine Erweiterung schlägt sonst nur unter
ihrer eigenen Kennung vor (oder einer aus `legacy_ids`), KI (`Actor.ai`) und Zeitplan (`Actor.scheduler`) sind frei.
Kommt ein Vorschlag nicht unter der heutigen Kennung der Erweiterung (auch bei einer aus `legacy_ids`), nennt der
Protokolleintrag dazu (`action.proposed`, bei sofortiger Freigabe `action.approved`, bei Ablehnung durch das Gate
`action.denied`) sie in `detail.via`. Alles andere wirft `PermissionDenied`, angelegt wird dann nichts (ältere Kerne
nahmen jeden). Ein Vorschlag aus `BackupProvider.retry()` trägt `Actor.extension("backups")`; wer ihn weiterreicht,
setzt `proposed_by` vorher selbst (eigene Kennung oder den Nutzer der Anfrage).

Gibt der Kern die Aktion sofort frei (Modus `full`), läuft sie im Hintergrund.
`propose()` wartet ohne weitere Angabe bis zum Ende — richtig für Hintergrund-Jobs, die
das Ergebnis brauchen. Eine HTTP-Route gibt `wait_s=REQUEST_WAIT_S` (20 s, aus
`nodvard_sdk`) mit; ist die Aktion dann noch nicht fertig, kommt `status = executing`
zurück, und die Seite verweist auf „Aktionen".

`ctx.actions.result(action_id)` und `ctx.actions.list(correlation_id=…, limit=…)` liefern nur
Aktionen der eigenen Extension, aber mit vollem `result` und vollem `payload`, also samt Befehl sowie
Ausgabe und Fehlertext vom Server. Wer die Route aufruft, prüft der Kern dort nicht (seine eigene
API zeigt Ausgabe und Fehlertext nur mit `hosts.execute`, den vollen `payload` nur mit `hosts.execute`
oder dem passenden `actions.approve:<risiko>`, siehe [04, Aktionen](04-API.md#aktionen--der-bestätigungs-workflow)). Eine
Route, die sie anzeigt, verlangt deshalb selbst `hosts.execute`, z. B. mit
`ctx.api.include_router(router, permission="hosts.execute")` wie die scripts-Extension.
`ctx.actions.list()` filtert außerdem optional nach `host_id`, `action_type` und mit `open_only=True`
nach gültigen Vorschlägen, freigegebenen und laufenden Aktionen. Die Filter greifen vor `limit`.

Ins Protokoll (`action.executed`) übernimmt der Kern vom Ergebnis keinen Text vom Server, nur Erfolg,
Exitcode, Dauer und die Länge von Ausgabe und Fehlertext (dazu einen festen Satz, wenn das Gate
den Grund selbst festlegt). Felder `output`, `stdout`, `stderr` und `command` in `detail` eigener
Einträge (`ctx.audit.log`) leert er für Leser ohne `hosts.execute`, `reason` und alle übrigen Felder
nicht – Text vom Server gehört deshalb weder in `reason` noch in andere Felder von `detail` noch
in Meldungen, ein Befehl nur in `detail.command` (Meldungen sieht auch, wer nur lesen darf).
`action.executed` (mit `ext_id` des vorschlagenden Moduls) bekommen Handler im Prozess (`ctx.events.subscribe`)
mit dem `payload` der Aktion nur, wenn die Aktion vom eigenen Modul stammt oder das Modul `hosts.execute` hat; sonst
fehlt das Feld (ältere Kerne lieferten es jedem). Über den WebSocket bekommen Nutzer ohne `hosts.execute` den
`payload` nur gekürzt ([04 §4](04-API.md#4-websocket)).

**Dauerfreigabe (ohne Klick).** Ein Vorschlag kann sich auf eine Freigabe berufen, die ein Mensch vorab
erteilt hat: `ActionRequest.standing_approval = StandingApproval(granted_by_user_id=…, granted_at=…, label=…)`.
Das geht nur mit der Berechtigung `actions.standing_approval` im Manifest. Ob die Freigabe noch zum Vorschlag passt
(bei Skripten: nichts geändert), prüft die Extension selbst. Das Gate prüft bei jedem Vorschlag, ob die Person noch
aktiv ist und Dauerfreigaben sowie Aktionen dieser Risikostufe freigeben darf (`actions.standing_approval` und
`actions.approve:<risiko>`; eingebaut: Owner und `admin`). Vorschläge einer KI laufen nie über eine Dauerfreigabe.
Gilt sie, läuft die Aktion ohne Klick an, auch im Modus `propose` (Sperrliste und Anti-Flapping greifen weiter);
`GateDecision.rule` ist dann `standing_approval`, und das Gate hängt an `reason` „– ohne Klick, lief mit
Dauerfreigabe vom <Datum> durch <Benutzername>“ an (Datum in der eingestellten Zeitzone des Dashboards). Sonst wird
ein normaler Vorschlag daraus: `reason` bekommt „– Dauerfreigabe vom … durch … gilt nicht: <Grund>“, und wartet die
Aktion auf einen Klick, nennt `GateDecision.detail` den Grund. Der Name einer fehlenden Berechtigung steht nur in
`gate_decision.standing_approval_rejected.permission` (und damit im `detail` der Protokollzeile), nie im Text.
`reason` der Extension nennt also nur, was laufen soll.

Der Executor bekommt `req.standing_approval` nur, wenn die Aktion wirklich ohne Klick anlief (nach einem Klick ist es
`None`); so kann er direkt vor dem Befehl prüfen, ob die Freigabe noch gilt. Für Anzeigen wie „Dauerfreigabe gilt“
prüft `ctx.actions.check_standing_approval()` die Person genauso wie das Gate, nur lesend. Weitere Bausteine dafür:
`nodvard_sdk.current_job_trigger()` sagt einem `JobSpec.handler`, ob er nach Zeitplan (`"schedule"`), von Hand
(`"manual"`: `POST /jobs/{id}/run` oder `ctx.scheduler.trigger()`) oder außerhalb eines Jobs (`None`) läuft;
`Host.credential_username` und `Host.credential_port` nennen Konto und SSH-Port des Standard-Zugangs (nie das
Geheimnis; `None` ohne Zugang oder bei älteren Kernen).

---

## 4. Widgets — deklarativ, nicht als Code

**Die Regel:** Kein Widget ohne deklarative Form. Grund siehe
D-04 in [00-DECISIONS](00-DECISIONS.md):
Extensions liefern React; die Flutter-App kann React nicht ausführen. Wäre das
Widget-Format Code, sähe die Android-App von jeder Extension nichts.

```python
ctx.ui.register_widget(WidgetSpec(
    id="incidents",
    title="Vorfälle",
    icon="siren",
    size=GridSize(w=2, h=2, min_w=1, min_h=1),
    refresh=Refresh(interval_s=60, ws_channel="ext.shield.incidents"),
    data_endpoint="widgets/incidents",        # relativ zu /api/v1/ext/shield/
    permissions=["soc.read"],
    view=ListView(
        item=ListItem(
            title="{{ title }}",
            subtitle="{{ host }} · {{ ts | relative }}",
            badge=Badge(text="{{ status_label }}", tone="{{ tone }}"),   # Text deutsch, Farbe explizit
            actions=[
                WidgetAction(id="confirm", label="Bestätigen",
                             endpoint="incidents/{{ id }}/confirm",
                             method="POST", confirm=True, style="primary",
                             permissions=["soc.manage"]),       # mehr als das Widget selbst
                WidgetAction(id="dismiss", label="Verwerfen",
                             endpoint="incidents/{{ id }}/dismiss", method="POST",
                             permissions=["soc.manage"]),
            ],
        ),
        empty_text="Keine offenen Vorfälle",
    ),
    component="IncidentFeed",   # optional, NUR Web: reichere Darstellung
))
```

**View-Typen** (endliche Menge; React und Flutter implementieren beide alle):

`StatView` · `ListView` · `TableView` · `ChartView` (line/bar/area) · `StatusGridView`
(die Container-Kacheln des Moduls Docker) · `GaugeView` · `MarkdownView` · `ActionsView` (reine
Knopfleiste) · `LogView` (monospace, auto-scroll)

**Template-Ausdrücke** sind absichtlich winzig und ohne Logik: `{{ feld.pfad }}` plus
eine feste Filterliste (`relative`, `datetime`, `date`, `bytes`, `percent`, `number`,
`duration`, `tone`, `truncate`, `upper`, `lower`). Kein Ausdruck, keine Bedingung, keine
Schleife — sonst müsste die Flutter-Seite einen Interpreter mitbringen, und man hätte
sich eine zweite Programmiersprache eingehandelt.

**Knöpfe je Zeile ein-/ausblenden:** `WidgetAction.show_if="{{ can_start }}"` zeigt den
Knopf nur, wenn der gerenderte Wert „wahr“ ist (nicht leer, nicht `false`/`0`/`none`).
Die Entscheidung trifft das BACKEND (es liefert `can_start` als fertiges Feld) — auch
das ist keine Bedingung im Template, nur ein Ja/Nein-Feld.

**Knöpfe nach Rechten:** `WidgetSpec.permissions` entscheidet, wer das Widget sieht,
`WidgetAction.permissions` zusätzlich, wer einen Knopf darin bekommt. Fehlt der Person ein
Recht der Aktion, lässt der Kern den Knopf schon in `GET /api/v1/widgets` weg; Web und App
müssen dafür nichts prüfen. Die Route dahinter prüft das Recht trotzdem selbst
(`include_router(..., permission=...)`), der fehlende Knopf ist keine Schranke.

**Badge-Farben nicht aus dem Anzeigetext ableiten:** `| tone` rät die Farbe aus
Stichwörtern („critical“, „warning“ …). Für deutsche Anzeigewörter den Text aus einem
`*_label`-Feld nehmen und die Farbe aus dem Maschinenwert (`{{ status | tone }}`) oder
einem expliziten `tone`-Feld.

**Datenvertrag:** `GET /api/v1/ext/<id>/<data_endpoint>` liefert
`{"data": …, "meta": {…}}`, geformt passend zum View-Typ. Der Kern validiert die Form
gegen den View-Typ und meldet Abweichungen als Extension-Fehler statt als kaputtes UI.

**Noch nicht eingerichtet: `meta.state = "not_configured"`.** Hat ein Modul noch gar keine Verbindung (nichts
eingetragen, oder keine einzige mit Zugangsdaten), setzt es in `meta` `"state": "not_configured"`; die Übersicht blendet
das Widget dann aus und zeigt es unter „Widgets verwalten“ als „nicht eingerichtet“ mit einem Link zu den Einstellungen
des Moduls. Das Feld ist optional und rein additiv (andere `meta`-Felder bleiben, Module dürfen dort weiter eigene
Zustände wie `ok` oder `unreachable` melden), und `not_configured` kommt nicht, sobald mindestens eine Verbindung
eingetragen ist, auch nicht bei einem Fehler oder wenn der Dienst nicht antwortet. Module liefern zusätzlich weiter ihre
bisherige Textzeile („… nicht eingerichtet“) in `data`, damit ältere Oberflächen etwas Lesbares zeigen.

**Mehr Felder, als die Kachel zeigt:** Die Daten eines Widgets dürfen mehr Felder enthalten, als der View braucht;
die Kachel ignoriert sie, die Seite der eigenen Erweiterung kann sie lesen. Neue Felder kommen nur hinzu, nichts fällt
weg. Beispiel: „Server-Zustand“ der `system`-Extension (`GET /api/v1/ext/system/widgets/health`, ein SSH-Aufruf je
Server, 5 Minuten zwischengespeichert) liefert je Server `name`, `host_id`, `summary`, `badge` und `tone` und bei einem
Server, der antwortet, zusätzlich `cpu_percent` (CPU-Auslastung zur Zeit der Abfrage) und `mem_percent` (Arbeitsspeicher
belegt in Prozent, aus `MemTotal` und `MemAvailable`); beide sind `null`, wenn der Wert unbekannt ist. Die Dashboard-Kachel
zeigt davon weiter nur Name, Zusammenfassung und Abzeichen. Die Server-Kacheln der Seite „Server-Zustand“ machen daraus
„CPU 12 % · RAM 48 %“ und setzen einen Befund (gelb oder rot, etwa „/mnt/daten zu 95 % voll“) als Hinweis darunter, ohne
einen weiteren SSH-Aufruf. Die Zahlen können deshalb bis zu 5 Minuten alt sein; live zeigt sie der Reiter „Live“.

**Gruppe auf der Startseite: `WidgetSpec.group`.** Die Startseite ordnet Widgets in einklappbare Gruppen:
`servers` (Server und Proxmox), `security` (Sicherheit), `apps` (Docker und Apps), `backups` (Backups) und `services`
(Dienste). Ohne Angabe folgt die Gruppe der Kategorie im Manifest: `security` → Sicherheit, `servers` → Server und
Proxmox, alles andere → Dienste. `GET /widgets` liefert die Gruppe deshalb immer mit. Der Kern kennt nur diese fünf
Schlüssel, keine Module; ein anderer Wert wird beim Registrieren abgelehnt. Wer ein Widget in eine andere Gruppe legt,
speichert das im eigenen Layout (`config.group` des Eintrags), die Vorgabe des Moduls bleibt.

**Kacheln nach den Einstellungen anlegen: `unregister_widget()`.** Wer Kacheln je Eintrag einer Liste braucht (eine Gruppe
von Kacheln je Gerät in den Einstellungen), legt sie in `setup()` und in `on_settings_changed()` an. Dieselbe `id` erneut
zu registrieren **ersetzt** die Kachel an ihrer Stelle (so folgt der Titel einer Änderung); `ctx.ui.unregister_widget(id)`
nimmt eine eigene Kachel wieder aus dem Katalog (`True`, wenn es sie gab, sonst `False`; fremde Kacheln fasst es nie an).
Die Startseite zeigt eine Kachel, die der Katalog nicht mehr kennt, nicht mehr, eine neu hinzugekommene platziert sie von
selbst. Ältere Kerne haben die Methode nicht.

**Grenze klar benennen:** `component` ist eine Aufwertung, kein Ersatz. Ein Widget, das
nur als `component` existiert, wird beim Registrieren abgelehnt — sonst entsteht genau
die Web-only-Schieflage, die diese Regel verhindern soll.

---

## 5. Seiten (volle UI-Ansichten)

```python
ctx.ui.register_page(PageSpec(
    id="soc",
    path="/soc",                      # wird zu /ext/shield/soc
    title="Nodvard Shield",
    icon="shield-check",
    nav_section="Sicherheit",
    nav_order=20,
    permissions=["soc.read"],
    component="SocPage",              # Export aus dem Frontend-Bundle
    mobile=MobileFallback.WIDGETS,    # WIDGETS | WEBVIEW | HIDDEN
))
```

Ganze Seiten sind React — hier ist das in Ordnung, weil `mobile` explizit festlegt, was
die Android-App stattdessen tut. Der Standard `WIDGETS` heißt: die App zeigt die Widgets
dieser Extension statt der Seite. `WEBVIEW` ist erlaubt für Ausnahmen (z. B. den
Script-Editor), aber begründungspflichtig im Review — eine Webview ist der Anfang vom
Ende des nativen Gefühls, das der Grund für Flutter ist.

### Werkzeuge auf der Server-Seite (`register_host_tool`)

Jeder Host hat im Kern eine eigene Seite (`/hosts/<id>`, Plesk-Stil: alles zu EINEM
Server an einer Stelle). Der Kern kennt dabei keine Extension namentlich — was eine
Extension für einen Host kann, meldet sie als Werkzeug-Kachel an:

```python
ctx.ui.register_host_tool(HostToolSpec(
    id="guest",
    title="Hardware, Netzwerk & Snapshots",
    description="Kerne, RAM, Disks mit Speicherort, Netzwerk, Snapshots",
    icon="server",
    category="settings",              # control | monitoring | services | data | settings
    path="/nodes?host={host_id}",     # Seite DIESER Extension, {host_id} wird ersetzt
    kinds=["vm", "lxc"],              # nur fuer diese Host-Arten (leer = alle)
    tags=[],                          # mindestens einer dieser Tags (leer = egal)
    own_hosts_only=True,              # nur Hosts, die diese Extension selbst anlegt
    os_families=[],                   # z. B. ["linux"] (leer = alle)
    permissions=[],                   # Nutzer braucht alle (leer = hosts.read reicht)
))
```

Alle gesetzten Bedingungen müssen zutreffen. `GET /hosts/{id}/tools` liefert die
passenden Kacheln sortiert nach Bereich, `order`, Titel. Dieselbe `id` erneut zu
registrieren **ersetzt** das Werkzeug — so kann eine Extension es in
`on_settings_changed` mit neuen Bedingungen melden (Beispiel: docker, dessen
Server-Markierung einstellbar ist).

### Was eine Extension auf einem Server braucht (`register_host_requirement`)

Manche Extensions brauchen auf dem Server mehr als nur einen SSH-Zugang: root ohne Passwort
(`sudo`), die Mitgliedschaft in einer Gruppe (Container ohne sudo), ein Programm. Der Kern
kennt dabei keine Extension und kein Werkzeug namentlich — die Extension meldet es an, der
Kern bietet es im Einrichtungsbefehl an und prüft es bei „Verbindung prüfen":

```python
ctx.ui.register_host_requirement(HostRequirementSpec(
    id="docker-group",
    label="Docker ohne sudo (Container-Verwaltung)",
    check_command="docker ps -q",         # nur lesend; Exit 0 = ok, 127 = nicht installiert
    ok_text="Docker lässt sich ohne sudo benutzen.",
    fail_hint="Benutzer zur Gruppe docker hinzufügen: sudo usermod -aG docker {user}",
    unix_group="docker",                  # Einrichtungsbefehl bietet "zur Gruppe hinzufügen" an
    tags=["docker"],                      # nur Server mit einem dieser Tags (leer = alle)
    skip_tags=[],                         # nie auf Servern mit einem dieser Tags (Standard leer)
    os_families=["linux"],                # Standard; leer = jedes System
))
ctx.ui.register_host_requirement(HostRequirementSpec(
    id="root", label="Root-Rechte", needs_root=True, root_reason="Updates einspielen, Quarantäne",
))
```

`skip_tags` braucht es, wenn ein Tag einen anderen überstimmt: Die Punkte für Docker im Modus „Nur bedienen“
(`tags=["docker-bedienen"]`, `skip_tags=["docker"]`) gelten nicht auf einem Server, der auch `docker` trägt.

Dieselbe `id` erneut zu registrieren **ersetzt** die Meldung (so folgt sie einem
einstellbaren Tag in `on_settings_changed`); beim Deaktivieren der Extension verschwindet
sie. `unix_group` muss `^[a-z_][a-z0-9_-]{0,31}$` entsprechen, sonst ignoriert der Kern den
Namen (er landet in einem Shell-Befehl). Privilegierte Gruppen (`root`, `sudo`, `wheel`, `admin`, `shadow`,
`disk`, `adm`, `staff`, `lxd`, `libvirt`, `kvm`) ignoriert er ebenfalls und schreibt einen Log-Eintrag;
`docker` ist erlaubt. `GET /hosts/{id}/requirements` liefert die
passenden Meldungen. Additiv: `API_VERSION` bleibt.

Die Zielseite liest `?host=` über den Hook `useUrlParams()` (unten) und hebt den Host
hervor oder filtert auf ihn — mit sichtbarem, entfernbarem Filter. Für die Markierung gibt
es die Kern-Klasse `nodvard-deck-focus` (im UI-Kit `FOCUS_CLASS`). Ändert sich die Query aus Sicht des
Routers, baut der Kern die Seite außerdem neu auf.

Darauf allein kann sich eine Seite nicht verlassen, sobald sie ihre **eigene** Adresse per
`replaceState` pflegt (Reiter im Streifen ↔ `?tab=`, Filter entfernen, anderen Server
wählen): für den Router ändert sich die Query dann nicht, obwohl die Adresszeile eine
andere ist, und ein Link auf dieselbe Adresse baut nichts neu auf. Der Kern feuert deshalb
nach jeder Navigation innerhalb einer Erweiterungsseite das Ereignis `nodvard-deck:navigate` auf
`window` (`ExtensionPage.tsx`; `pushState` meldet der Browser sonst bei niemandem), auch nach
Zurück/Vor, und setzt dafür `window.__nodvardDeck.navigateEvents`. Der Hook `useUrlParams()`
(`extensions/_shared/frontend/src/location.ts`) folgt diesem Ereignis — und nur ohne diese
Marke (Tests, Vorschau) zusätzlich `popstate`: in der Kern-Shell würde die alte Seite sonst
kurz die neue Adresse zeigen und den Server abfragen, bevor der Kern sie neu aufbaut. Er
liefert die aktuelle Query samt Setter (`replaceState`, andere Werte, Anker und
Verlaufszustand bleiben). Der dritte Rückgabewert ist ein Auslöser: er ändert sich bei jeder
Navigation auf die Seite (auch auf genau dieselbe Adresse), nicht aber bei eigenen Änderungen
über den Setter — als Effekt-Abhängigkeit für das, was jeder Link neu auslösen soll, obwohl
es nicht in der Adresse steht (hinscrollen, aufklappen). Auf seinen Wert kommt es nicht an.

Für diese Seiten ist die Adresszeile die Wahrheit: was die Seite filtert oder zeigt, steht
in der Query, und „Filter entfernen“ nimmt nur diesen einen Wert heraus. Ein Link ohne Query
(Menüeintrag) auf die schon offene Seite setzt sie auf den Ausgangsstand zurück (Nodvard Shield:
Übersicht, kein Server-Filter), auch wenn der Router diese Adresse schon für aktuell hielt.

**Alle mitgelieferten Seiten, die ihre Query lesen, nutzen den Hook:** Nodvard Shield (`?tab=`,
`?host=`), Proxmox-Backups und Skripte (`?host=`), Docker (`?host=`, `?logs=`), Server-Zustand
(`?host=`, auch die Server-Auswahl schreibt es), Gameserver (`?host=`: nach vorn, hinscrollen)
und der Proxmox-Knoten (`?host=`, `&tasks=1`: markieren, aufklappen, Verlauf filtern,
hinscrollen). Eine neue Seite, die ihre Query nur einmal beim Mount liest
(`new URLSearchParams(window.location.search)`), folgt der Adresszeile dagegen nicht: ein
Link auf dieselbe Adresse wirkt dort nicht mehr, sobald sich die Seite zwischendurch selbst
verstellt hat. Ende-zu-Ende-Tests mit echtem Router: `*.navigation.test.tsx` der Seiten,
Hilfen in `extensions/_shared/frontend/src/testShell.tsx`.

Aktionen erscheinen auf der Server-Seite automatisch (`GET /hosts/{id}/actions`): was
ein `HostProvider` über `host_actions()` für genau diesen Host anbietet, steht als Knopf
oben (`source="host"`); für jeden Host registrierte Aktionen mit Eingabefeld
(`params_schema.required`, `command_field`) liegen unter „Weitere Aktionen“.
`ActionSpec.host_tags` begrenzt eine global registrierte Aktion auf Hosts mit mindestens
einem dieser Tags — Liste UND Auslösen prüfen das (Beispiel: `container.*`/`docker.prune_*`
nur auf Docker-Hosts). Aktionen mit `host_bound=False` erscheinen dort nie und lassen
sich auch nicht per `POST /hosts/{id}/actions/{typ}` auslösen (404) — nur die Extension
selbst schlägt sie über `ctx.actions.propose` vor. Pflichtfelder vom Typ Objekt/Liste bekommen dort kein Formular;
solche Aktionen brauchen ein eigenes in der Extension (Beispiel: `vm.config_set`).

Löst jemand eine Aktion mit `params_schema` per `POST /hosts/{id}/actions/{typ}` aus, prüft der Kern `payload` vorab
gegen dieses Schema und antwortet bei einem unpassenden Wert gleich mit `422` und einem deutschen Satz (Feld und
Fehler); es entsteht dann keine Aktion. Die Prüfung ist bewusst schmal (`core/schema_check.py`: `type`, `enum`,
`pattern`, `minLength`/`maxLength`, `minimum`/`maximum`, `properties`, `required`, `additionalProperties`, `items`,
`minItems`/`maxItems`); andere Schlüsselwörter lässt sie durch. Der Executor prüft deshalb weiter selbst, das ist die
verbindliche Prüfung.

Auf demselben Weg lehnt der Kern jedes Feld mit `422` ab, das die Aktion nicht nennt. Genannt sind die Schlüssel aus
`properties` und `required` des `params_schema`, auch in den Zweigen von `allOf`, `anyOf` und `oneOf`, und das
`command_field`. Andere Schlüsselwörter wie `$ref`, `patternProperties` oder `if`/`then` löst der Kern dafür nicht auf.
Ohne `params_schema` ist nur das `command_field` erlaubt. Nimmt deine Aktion weitere Felder an, nenne sie in
`properties` oder setze `additionalProperties` auf der obersten Ebene auf `true` oder ein Schema. Mit
`additionalProperties: false` gelten nur die Schlüssel aus `properties`, auch das `command_field` muss dann dort stehen.

Bei der Freigabe prüft das Gate die Felder solcher Vorschläge noch einmal gegen die heutige Aktionsart. Nennt sie ein Feld
nicht (mehr), lehnt es den Vorschlag ab (`host_action_undeclared_field`, `409`). Vorschläge über `ctx.actions.propose`
betrifft beides nicht. Die Seite „Aktionen“ zeigt vor der Freigabe alle Felder des `payload`; als Befehl erscheint nur das
`command_field`.

### Frontend-Bundle laden

Das Bundle ist ein **ESM-Modul**, gebaut mit React, ReactDOM und dem SDK als
`external`. Der Kern liefert es unter `/api/v1/ext/<id>/frontend/index.js` aus und lädt
es per `import(url)`. Geteilte Singletons hängen an `window.__nodvardDeck`, ein Import-Map-Shim
(`/nodvard-deck-shim/*.js`) löst `react`, `react/jsx-runtime` und `react-dom` dorthin auf.

Das Bundle läuft unter der Content-Security-Policy der App-Seite (`script-src 'self'`, siehe
[01-ARCHITECTURE.md](01-ARCHITECTURE.md)): Code nur vom Server von Nodvard Deck, kein `eval` und kein
`new Function` (auch nicht in Bibliotheken, etwa Vorlagen- oder Schema-Compiler), keine `on…=`-Attribute in
eingefügtem HTML, kein Nachladen von einem CDN, keine Worker aus `blob:` und kein WebAssembly. Auch Abrufe,
WebSockets, Bilder und Schriften gehen nur an den eigenen Server (`default-src 'self'`, Bilder zusätzlich `data:` und
`blob:`); Daten fremder Dienste holt das Backend der Erweiterung. Was dagegen verstößt, blockiert der Browser und nennt
den Grund in der Konsole.

Stile folgen `style-src 'self' 'nonce-…'` und `style-src-attr 'none'`. Verwende Klassen für feste Werte;
dynamische Maße und Farben setzt `ref={styleRef({ width: percent + "%" })}` aus
`extensions/_shared/frontend/src/csp.ts` in ein Stylesheet mit der aktuellen Nonce. `createStyle()` aus demselben
Modul erzeugt freigegebene `<style>`-Elemente. Die Nonce stammt aus der HTML-Antwort und darf nicht fest im Bundle stehen.
Bibliotheken dürfen keine Stilattribute per `setAttribute("style", …)` oder HTML einfügen. Direkte Zuweisungen an
einzelne CSSOM-Eigenschaften sind erlaubt. `npm run test:csp` prüft echte Komponenten in Chromium unter der CSP;
jsdom erzwingt diese Regeln nicht.

**Namen im Frontend-Vertrag.** Bundles hängen an `window.__nodvardDeck` (das UI-Kit liest es über `deck()` aus
`extensions/_shared/frontend/src/deck.ts`), an den Ereignissen `nodvard-deck:navigate` und `nodvard-deck:timezone`,
an der CSS-Klasse `nodvard-deck-focus` und am TypeScript-Typ `NodvardDeckTokenRefreshResult`. Die alten Namen aus der
Zeit vor Nodvard Deck (`window.__lattice`, `lattice:*`, `lattice-focus`, `LatticeTokenRefreshResult`, Import-Map
`/lattice-shim/`) gibt es seit 0.12 nicht mehr: Ein Bundle mit einem älteren UI-Kit, das nur sie kennt, findet die
Kern-Shell nicht. Ein Tab, der vor dem Update offen war, braucht einmal „Seite neu laden“, wenn er danach eine
Erweiterungsseite zum ersten Mal öffnet (die Erweiterungsseite bietet den Knopf an).

Für Aufrufe gegen die Dashboard-API haben die Seiten der mitgelieferten Erweiterungen
ein gemeinsames UI-Kit (`extensions/_shared/frontend/src/`): `authedFetch` setzt das
Token aus `window.__nodvardDeck.getAccessToken()` und erneuert es bei 401 einmal über
`window.__nodvardDeck.refreshAccessTokenResult()`. Das liefert `{status: "ok", token}`,
`{status: "rejected"}` (der Server lehnt die Anmeldung ab) oder `{status: "unavailable"}`
(er antwortet gerade nicht oder mit einem Fehler, die Anmeldung bleibt) und wirft nie. Hat der
Server mit einem echten Fehler geantwortet (z. B. 507 „Speicherplatz voll“, 500), enthält
`unavailable` zusätzlich `httpStatus` und `message` (sein Status und Grund); ohne diese
Felder (Netzwerkfehler, Zeitlimit, 502/503/504 ohne lesbaren Grund) gibt es keine Aussage des
Servers. Beide Felder sind optional, ältere Kerne liefern sie nicht. Ältere Kerne haben es
noch nicht; dann nimmt `authedFetch` `window.__nodvardDeck.refreshAccessToken()`, das wie
bisher das neue Token oder bei jedem Fehlschlag `null` liefert und ebenfalls nie wirft.
Antwortet der Server nicht — Netzwerkfehler, 502/503/504 ohne eigenen Grund, Erneuern gerade unmöglich —,
wirft `authedFetch` `ServerUnavailableError` mit derselben Meldung wie der Kern („Server
gerade nicht erreichbar – bitte gleich noch einmal versuchen.“). Antwortet der Server beim
Erneuern mit einem echten Fehler und nennt einen Grund, trägt der Fehler `status` und die
Meldung „Server meldet: <Grund>“; ältere Kerne ohne `message` bleiben bei der ersten Meldung. Nur eine wirklich
abgelehnte Anmeldung kommt als 401 („Nicht authentifiziert.“) zurück. `runAction` schlägt
eine Aktion vor, gibt sie bei vorhandenem Recht selbst frei und fragt bei 202 „executing“
alle 3 s `GET /actions/{id}` ab, bis sie fertig ist (Aussetzer des Servers zählen dabei
nicht als Ergebnis).

Bewusst **kein** Module Federation: es koppelt die Extension an das Build-Werkzeug und
die exakte Bundler-Version des Kerns. Ein schlichtes ESM-Modul mit Externals ist
werkzeugneutral — eine Extension kann mit Vite, esbuild oder `tsc` gebaut werden.

```tsx
// extensions/<id>/frontend/src/index.tsx (Beispiel)
// Jede `component` aus dem Manifest ist ein benannter Export des Bundles.
export { SocPage } from "./SocPage";
export { IncidentFeed } from "./IncidentFeed";
```

Ein echtes, minimales Beispiel zeigt [HelloPage.tsx](../extensions/hello-world/frontend/src/HelloPage.tsx),
mit `authedFetch` und dem UI-Kit. [build.mjs](../extensions/hello-world/frontend/build.mjs) baut die Seite.

### UI-Kit und Modul-Regel

Das gemeinsame UI-Kit liegt unter `extensions/_shared/frontend/src/`. Es ist Quelltext, kein Paket: Jedes Bundle nimmt
beim Bauen die Teile in sich auf, die es einbindet. Darin stehen:

| Datei | Inhalt |
|---|---|
| `ui.tsx` | Bausteine für Seiten: `Page`, `Card`, `Button`, `Badge`, `Stat`, `EmptyState`, `Notice`, `Field`, `SearchInput`, `Loading`, Symbole |
| `loadError.tsx` | `fetchJson`, `errorMessage` und `LoadError`: ein Ladefehler zeigt Grund und „Erneut versuchen“ statt einer leeren Liste |
| `format.ts` | Anzeige-Helfer, etwa `formatBytes` |
| `AuthImage.tsx`, `links.tsx`, `menu.tsx` | ein Bild von einem geschützten Endpunkt (`AuthImage`), Knopf zur Einstellungsseite und Einstellungswert für Leerzustände (`SettingsLink`, `useSettingText`), das Menü „Mehr“ (`MoreMenu`) |
| `hostKind.tsx`, `certificate.tsx`, `passwordWarning.tsx` | Art eines Servers (physisch, VM, LXC) für Gruppen und Plaketten, Zertifikat-Fingerabdruck einer Verbindung, Hinweis auf ein Passwort ohne HTTPS |
| `api.ts`, `actions.ts` | `authedFetch` mit Token-Erneuerung und die Fehlertexte; `runAction` (Aktion vorschlagen, freigeben, abfragen, siehe oben) |
| `deck.ts`, `location.ts`, `lifecycle.ts` | Zugang zu `window.__nodvardDeck`, `useUrlParams()` (folgt der Adresszeile), Abbruch beim Verlassen der Seite |
| `HostPicker.tsx` | die Server-Auswahl (siehe unten) |
| `SchedulePicker.tsx`, `timezone.ts` | der Zeitplan-Wähler und die Zeitzone des Dashboards, die er braucht |
| `testShell.tsx` | Helfer nur für Tests |

**Server-Auswahl (`HostPicker`).** Wer auf einer Seite einen Server wählen lässt, nimmt diese Komponente statt einer
eigenen Klappliste. Sie zeigt Kacheln: je Server Name, Adresse, Betriebssystem als Wort, den Status als Ampelpunkt
(erreichbar, nicht erreichbar, unbekannt, aus dem Status des Kerns) und, wenn die Seite ihn kennt, einen kurzen Zusatz
(`extra`, etwa die Auslastung) und einen Hinweis (`hint`, etwa „ohne SSH-Zugang“). Die Seite übergibt die Server als
Liste von `HostTile` (`id`, `name`, `address`, `os`, `status`, `extra`, `hint`) und bleibt Herr über die Auswahl
(`value`/`onChange`, zum Beispiel über `?host=` in der Adresszeile).

- Ab sechs Servern (`searchFrom`) gibt es ein Suchfeld über Name, Adresse und System.
- Der zuletzt gewählte Server wird je Seite (`storageKey`) im Browser gemerkt und beim nächsten Besuch vorgewählt,
  aber nur, wenn die Seite noch keinen Server hat (ein `?host=` aus einem Link gewinnt) und es ihn noch gibt. Ohne
  Browser-Speicher (privates Fenster) gibt es keine Vorauswahl.
- Ist ein Server gewählt, schrumpft die Auswahl auf eine Zeile mit „Server wechseln“; „Abbrechen“ schließt die Kacheln
  wieder.
- Mit `actions` wird die Auswahl zum Starter (Terminal-Seite): Jede Kachel zeigt ihre Knöpfe, nichts wird gewählt oder
  gemerkt. `gridClass` stellt die Spalten für schmale Seitenleisten ein.
- `StatusDot` und `osLabel` (Ampel und Betriebssystem als Wort) sind einzeln nutzbar, der Dateimanager nimmt sie für
  seine Server-Quellen.

**Zeitplan-Wähler (`SchedulePicker`).** Der Wecker-Stil-Wähler (Häufigkeit, Uhrzeit, Wochentage, Klartext, nächster
Lauf) liest und schreibt einen Cron-Ausdruck, passend zu `x-widget: "schedule"`. Die Zeitzone des Dashboards kommt über
`timezone.ts`: Sie reicht `browserTimeZone`, `foreignDeckTimezone` und `useDeckTimezone` aus dem Kern weiter, ohne
eine zweite Logik; der Wert liegt auf `window.__nodvardDeck.timezone`, so sehen Kern und Bundles dieselbe Zone, obwohl
jedes Bundle seine eigene Modulkopie hat. Skripte und Nodvard Shield nehmen den Wähler aus dem Kit.

**Die Modul-Regel: Eine Erweiterung bindet nur sich selbst und das UI-Kit ein.** Der Code unter
`extensions/<id>/frontend/src` darf nur Dateien der eigenen Erweiterung und des Kits laden, nie Quelltext aus
`frontend/` (der Kern) und nie eine andere Erweiterung. Sonst landete Kern-Code als Kopie im Bundle, und eine
Erweiterung von Dritten könnte das nie nachbauen. Was Kern und Erweiterungen teilen, gehört deshalb ins Kit. Die Regel
gilt **ohne Ausnahmen**; `backend/tests/test_extension_frontend_imports.py` prüft sie für jede mitgelieferte
Erweiterung. Nicht geprüft werden Testdateien (`*.test.ts(x)`; sie laufen in der echten Kern-Shell und landen in keinem
Bundle) und das Kit selbst: Es ist die eine Brücke zum Kern (`deck.ts` und `timezone.ts` reichen Teile aus
`frontend/src/lib` weiter), `testShell.tsx` gibt es nur für Tests.

**Wie der Kern das Kit nutzt.** Auch Kern-Seiten binden Teile des Kits ein (die Terminal-Seite den `HostPicker`, die
Einstellungen den `SchedulePicker`, der Dateimanager `StatusDot` und `osLabel`). Das Kit liegt unter `extensions/`, das
kein eigenes `node_modules` hat; damit React nur einmal geladen wird, gibt es dafür einen Ort: `frontend/kit.resolve.ts`.
`kitDedupe` lässt Vite `react`, `react-dom`, `react-router-dom` und die Testing-Library immer aus
`frontend/node_modules` laden, egal wo die importierende Datei liegt (dieselbe Kopie wie im Kern, kein zweites React).
`kitFsAllow` erlaubt dem Dev-Server und den Tests, die Dateien des Kits auszuliefern. Genutzt wird es von
`vite.config.ts` (Kern-Build), `vitest.config.ts` (Kern-Tests), `vitest.extensions.config.ts` (Erweiterungs-Tests) und
`vite.preview.config.ts` (Design-Vorschau); für die Typen gilt dasselbe über `paths` in `frontend/tsconfig.json`
und `extensions/tsconfig.json`.

---

## 6. Connectors — konfigurierbare Verbindungen zu Fremdsystemen

Eine Extension registriert einen **Typ**; der Nutzer legt in der UI **Instanzen** an.

```python
ctx.connectors.register_type(ConnectorType(
    id="ollama",
    label="Ollama",
    icon="cpu",
    schema=OLLAMA_SCHEMA,             # JSON-Schema → Formular
    secret_fields=["api_key"],        # wandern automatisch in den Vault
    test=test_ollama,                 # async (config) -> ConnectorHealth
    factory=build_ollama_client,
))
```

Der Kern übernimmt: Formular, Speichern, Secret-Auslagerung, „Verbindung testen"-Knopf,
periodischer Health-Check, Fehleranzeige im Notification-Center.

Das ersetzt strukturell von Hand gepflegte Listen für Hosts, Web-Adressen und kritische
Container: ein neuer Gameserver ist eine Connector-Instanz bzw. ein entdeckter Host mit
Tag, nicht ein JSON-Eintrag, der unbemerkt veraltet.

---

## 7. Daten, Migrationen, Namensräume

- Tabellen einer Extension heißen zwingend `ext_<id>_<name>` (mit `-` → `_`; nach einer Umbenennung ist auch der
  Präfix jeder alten Kennung erlaubt, siehe §1 „Erweiterung umbenennen“).
  Der Kern prüft das beim Laden und verweigert die Extension sonst.
- Jede Extension hat einen **eigenen Alembic-Branch**
  (`alembic upgrade heads` fährt Kern + alle Extensions hoch).
- `ctx.db` liefert Sessions, deren Zugriff auf den eigenen Präfix beschränkt ist. Das prüft SQLite selbst bei jeder
  Anweisung (Autorisierer), auch bei SQL-Text aus `text()` und schon ab dem Ausleihen der Verbindung (auch über
  `get_raw_connection()`). Der Wächter ist eine zusätzliche Schicht gegen Fehler und eingeschleustes SQL, keine
  Sandbox: Extension-Code läuft im selben Prozess wie der Kern und kommt daran vorbei, wenn er es darauf anlegt, etwa
  mit `session.bind.execution_options(nodvard_table_guard=None)`, das eine Engine ohne Wächter liefert.
  Vorrang hat die gespeicherte Zuordnung aus Migration oder Registry. Ohne Zuordnung gilt das
  längste bekannte Präfix. Damit gehört `ext_inventory_x_*` im Regelfall zu `inventory-x`,
  und `inventory` darf darauf nicht zugreifen. Bleibt die Herkunft einer Bestandstabelle
  ungeklärt, sperrt der Wächter diese Tabelle für alle Module.
  Abgelehnt werden auch Tabellenfunktionen wie `json_each` oder `pragma_table_info` (für
  SQLite ein Lesen fremder Tabellen; `json_extract` geht), rekursive `WITH`-Abfragen ohne den eigenen Präfix im Namen
  (`WITH RECURSIVE ext_<id>_n(...)` geht) und Fremdschlüssel von eigenen auf Kern-Tabellen (etwa auf `hosts.id`):
  SQLite liest beim Prüfen die Kern-Tabelle mit, Einfügen und Löschen scheitern dann. Verknüpfungen mit `USING (…)`
  oder `NATURAL` lehnt der Wächter ganz ab, auch zwischen eigenen Tabellen: Die Spalten, die SQLite dafür selbst
  bildet, legt es dem Autorisierer nicht vor. Stattdessen `JOIN … ON` schreiben (ORM und Core tun das ohnehin).
  Geprüft wird das Wort im ganzen SQL-Text, auch in Zeichenketten, Namen und Kommentaren; Werte deshalb als Parameter
  übergeben und keine Spalte `using` oder `natural` nennen. Diese Sperre sieht nur Anweisungen über SQLAlchemy; was
  eine Extension über `get_raw_connection()` direkt am Treiber ausführt, prüft allein der Autorisierer. Eigene
  FTS5-Tabellen gehen. Den Wächter gibt es bisher nur für SQLite; mit einer anderen Datenbank endet jede Anweisung
  über `ctx.db` mit `RuntimeError`. Kern-Daten werden nie direkt gelesen, sondern über `ctx.hosts`, `ctx.audit` usw. —
  sonst wäre das Datenmodell des Kerns eingefroren, sobald die erste Extension existiert.
- Deinstallation: `state=uninstalling` → `on_stop` → optionaler
  `drop_data`-Haken → Tabellen entfernen → Registry-Zeile löschen.

---

## 8. Wie drei Module gegen die Schnittstelle implementiert werden

Das ist der Nachweis, dass die Schnittstelle für sie ausreicht.

### Nodvard Shield

Unterstützte Systeme: Auf unveränderlichen rpm-ostree-Systemen wie Bazzite und Fedora Atomic zeigt Shield für fehlende Schutzprogramme einen Hinweis zur manuellen Installation mit `rpm-ostree install clamav clamav-update lynis fail2ban` und anschließendem Neustart; Deck installiert dort keine Pakete.

| Baustein | Umsetzung gegen die Schnittstelle |
|---|---|
| Ollama-Chat | `ConnectorType("ollama")` + `AIProvider`-Capability |
| Freitext-Chat-UI | `register_page("soc")`, Streaming über `ctx.ws` |
| Incident-Queue/Batching | eigene Tabellen `ext_nexus_soc_incidents`, Hintergrundtask via `ctx.spawn` |
| Docker-Watcher (8 s) | `ctx.spawn` + `ctx.exec.run()` innerhalb von `ctx.exec.read_access(host)` gegen Hosts mit Tag `docker` |
| Remediation | `ctx.actions.propose(...)`; SSH-Befehle erst in `ActionExecutor.execute()`. Die automatische Fehlerbehebung schlägt nur den Neustart eines abgestürzten Containers vor (`shell.exec`); den Befehl baut die Erweiterung selbst |
| Sperrliste / Anti-Flapping | Kern-Gate; Extension liefert nur zusätzliche Muster |
| Begründungspflicht | `ActionRequest.reason` ist Pflichtfeld |
| Zwei Betriebsmodi | Kern-Einstellung `autonomy.mode`, nicht Extension-Code |
| Geplante Audits (z. B. Lynis nachts) | `ctx.scheduler.register_job(...)` — derselbe Scheduler wie beim Script-Repository |
| ntfy-Meldungen | `ctx.notify.send(...)` → `NotificationChannel` der ntfy-Extension |
| Incident-Feed-Widget | `WidgetSpec` mit `ListView` → erscheint automatisch auch in der Android-App |

Was der Kern dabei **nicht** weiß: dass es Ollama gibt, dass Hosts Proxmox-Gäste sind,
was ein Container ist.

### Script-Repository

| Baustein | Umsetzung |
|---|---|
| Versionierung | eigenes Git-Repo unter `<Datenordner>/ext/scripts/repo`, mit `dulwich`; die Git-Einstellungen setzt die Extension bei jedem Start selbst, und Hooks, Filter und Signieren laufen nie (aus `.git` bringt eine Sicherung nur den Verlauf mit) |
| Metadaten, Parameter | je Skript `script.sh` und `meta.json` im Git-Repository (keine eigenen Tabellen); die Parameter beschreibt `params_schema` in der `meta.json`. Im Skript stehen Parameter als `$name` oder `${name}`. Ersetzt werden nur deklarierte Parameter (Wert per `shlex.quote`), `$$` wird zu `$`, jedes andere `$` (`$HOME`, `"$f"`, `$(date)`) bleibt für die Shell; die Prozessnummer der Shell schreibt man deshalb `$$$$` |
| „Jetzt ausführen" | `ctx.actions.propose(ActionSpec("script.run"))` → derselbe SSH-Layer wie das Terminal (kein zweiter Ausführungsweg) |
| Fleet-weiter Zeitplan | `ctx.scheduler` — **eine** Ansicht, weil es **einen** Scheduler gibt |
| Geplante Läufe ohne Klick | Dauerfreigabe je Skript, gespeichert in `ctx.data_dir` (nicht im Git-Repo: ein Zurücksetzen des Skripts belebt eine erloschene Freigabe nicht wieder). Nur echte Zeitplan-Läufe (`current_job_trigger() == "schedule"`) schicken sie als `ActionRequest.standing_approval` mit. Die Extension prüft vorher, ob Inhalt, Parameter, Ziel, Zeitplan sowie Konto, Adresse und SSH-Port der Server noch wie bei der Freigabe sind, das Kern-Gate, ob die freigebende Person noch darf |
| Run-Historie | Kern-Tabellen `jobs`/`job_runs` + Audit |
| Secrets | `ctx.secrets.get_handle(...)`, nie Klartext im Skript |
| In-Browser-Editor | `register_page` (`ScriptsPage`), ein einfaches `<textarea>` |
| Sicherheits-Gate | dasselbe Kern-Gate wie bei Nodvard Shield — kein zweites Bestätigungs-UI |
| KI „befördert" wiederkehrenden Fix | `ctx.events.subscribe("action.executed")` in der scripts-Extension; Vorschlag als Entwurf im Repo. Die beiden Extensions reden über den Event-Bus, nicht miteinander. |

### Dateimanager-Quellen

Jede Quelle ist ein `FileSource`. Die SFTP-Quelle (Host-Admin-Zugriff, je Server `ssh-sftp:<host-id>`) liegt in der
terminal-Extension, weil sie den SSH-Layer schon hat; `nextcloud` (WebDAV) ist eine eigene Extension mit genau einer
Instanz, die in ihren Einstellungen steht. TrueNAS oder Syncthing gibt es nicht; weitere Quellen wären eigene
Extensions. Der Kern rendert einen Explorer über alle.

---

## 9. Warum das Script-Repository eine *mitgelieferte* Extension ist und kein Core-Modul

Das Script-Repository ist eine mitgelieferte Extension, aus drei Gründen:

1. **Schnittstelle prüfen.** Das Script-Repository nutzt Ausführung, Zeitplan, Secrets,
   Gate, Run-Logs und einen eigenen Editor. Seine Umsetzung über das SDK zeigt,
   welche Funktionen die Schnittstelle abdeckt und wo Funktionen fehlen.
2. **Infrastruktur-Funktionen aus dem Kern halten.** Der umbenennbare Kern
   ([01 §1](01-ARCHITECTURE.md#1-die-drei-schichten)) enthält keine Infrastruktur-Module.
   Ein Script-Runner im Kern wäre in jeder Installation vorhanden und ließe sich nicht abschalten.
3. **Bedienung.** Die Extension wird mitgeliefert und standardmäßig aktiviert.
   Du kannst sie abschalten.

Das Script-Repository nutzt die Kern-Dienste Ausführungs-Layer, Scheduler, Gate,
Vault, Run-Log und Audit.

---

## 10. Versionierung und Kompatibilität

`nodvard_sdk.API_VERSION` ist SemVer. Eine Extension deklariert `api_version`.

| Änderung | Version | Verhalten |
|---|---|---|
| Neues optionales Feld, neues Protokoll | Minor | Alte Extensions laufen weiter |
| Feldbedeutung ändert sich, Protokoll-Methode entfällt | Major | Kern lädt alte Extensions nicht, zeigt „inkompatibel (verlangt 1.x, Kern bietet 2.x)" |
| Bugfix | Patch | — |

**SDK-Stabilität (ab sofort):** Auch solange die Version `0.x` ist, ändert sich `nodvard_sdk`
nur abwärtskompatibel. Öffentliche Namen (`__all__` und die öffentlichen Klassen/Funktionen der
Module) werden nicht entfernt oder umbenannt, Parameter nicht gestrichen, und neue Parameter
bekommen einen Vorgabewert. Umbenennen geht nur mit Übergangslösung: der alte Name bleibt mehrere
Releases parallel bestehen (als deprecated dokumentiert). Hintergrund: Nodvard Link, siehe
`docs/04-API.md` §7. Ein Test (`backend/tests/contract/test_sdk_contract.py`) vergleicht gegen
die eingecheckte Liste `sdk_public.json`; neue Namen werden mit
`python scripts/update_api_contract.py` nachgezogen, Ausnahmen nur mit Begründung in
`backend/tests/contract/breaking_exceptions.toml`. Die Major-Version wird auf `1.0` gehoben,
wenn die mitgelieferten Extensions stabil sind; die Regeln der Tabelle oben gelten dann unverändert.

**Einmalige Ausnahme in 0.12:** Die alten Namen aus der Zeit vor Nodvard Deck (`lattice_sdk`, `LatticeExtension`,
`LatticeError`, die Entry-Point-Gruppe `lattice.extensions`) sind entfernt; seit der Umbenennung waren sie als veraltet
markiert.
Eine Erweiterung, die sie noch nutzt, lädt nicht und bekommt einen klaren Grund mit dem neuen Namen.

**Bewusst strenger aus Sicherheitsgründen:** `ctx.api.include_router()` ohne `permission=` verlangt eine Anmeldung
(früher war so eine Route ohne Anmeldung erreichbar), und WebSocket-Routen, `add_route()` und `mount()` lehnt der Kern
ohne `public=True` ab; die Erweiterung lässt sich dann nicht einschalten (siehe §2). Die Signatur bleibt
abwärtskompatibel, `public=` ist neu und optional. Ältere Kerne kennen `api.public` und `public=` nicht (eine Erweiterung
mit `api.public` im Manifest lädt dort nicht) und lassen Routen ohne `permission=` offen; wer sie mit unterstützt, setzt
`permission=`.

Ebenso bei der Größe einer Anfrage: Der Kern weist an Erweiterungsrouten jede Anfrage über 1 MiB mit `413` ab; eine
Route, die größere Uploads annimmt, braucht dafür `max_body_bytes` (siehe §2). Ältere Kerne kennen den Namen nicht (der
Import scheitert dort) und haben keine allgemeine Grenze.

Ebenso bei Weiterleitungen: `ctx.http` lehnt `follow_redirects=True` mit `ValueError` ab (siehe §2); ältere Kerne reichen
die Angabe an httpx weiter und folgen dann der Weiterleitung. Und beim Protokoll: `ctx.audit.log()` lehnt Aktionen mit
`mfa.`, `auth.`, `login.`, `system.` oder `user.` am Anfang ab; ältere Kerne schreiben sie.

Ebenso bei Aktionen, die jemand per `POST /hosts/{id}/actions/{typ}` auslöst: Der Kern lehnt Felder ab, die weder das
`params_schema` noch das `command_field` nennt (siehe §5). Ältere Kerne reichen sie an den Executor weiter. Nimmt deine
Aktion solche Felder an, nenne sie in `properties` oder setze `additionalProperties`; beides verstehen auch ältere Kerne.

Ebenso beim Netz: `ctx.http` benutzt keinen Proxy aus der Umgebung (siehe §2). Ein Ziel, das der Rechner nur über so
einen Proxy erreicht, erreicht die Erweiterung damit nicht. Ältere Kerne nehmen bei `get()`, `post()`, `request()` und
`stream()` einen Proxy aus `HTTP_PROXY`, `HTTPS_PROXY` oder `ALL_PROXY`, bei `websocket()` (ab websockets 15) einen aus
`HTTP_PROXY`, `HTTPS_PROXY`, `WS_PROXY`, `WSS_PROXY` oder `SOCKS_PROXY`.
