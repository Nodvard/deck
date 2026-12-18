#!/usr/bin/env python3
"""Wächter für alte Produkt-, Shield- und Docker-Namen.

Die Python-Pakete heißen `nodvard_deck` und `nodvard_sdk`; eine Erweiterung, die noch entfernte Pakete importiert,
bekommt einen klaren Grund (`backend/src/nodvard_deck/ext/old_names.py`). Dieser Wächter sorgt dafür, dass im eigenen
Code niemand versehentlich wieder den alten Namen benutzt.

    python scripts/check_legacy_names.py          # Exit 0 = sauber, 1 = Fund
    python scripts/check_legacy_names.py --list   # alle Funde samt Datei und Zeile, auch die erlaubten (Übersicht)

**Regel 1 (hart; die Positivliste gilt hier nicht):** kein `import lattice`/`from lattice ...` und kein
`lattice_sdk`-Import, auch nicht als Text in `patch("lattice....")`, `python -m lattice....`,
`python -c "import lattice"`, `uvicorn lattice.main:app`, `getLogger("lattice")` oder
`import_module(f"lattice.{name}")`, und die alten Klassennamen `LatticeExtension`/`LatticeError` stehen nirgends (außer
in `old_names.py` und seinem Test). Dasselbe gilt für die alten Paketnamen der eingebauten Extensions
(`lattice_ext_proxmox` heißt jetzt `nodvard_deck_ext_proxmox`): Sie stehen nur in der Doku; nur der nackte Präfix
`"lattice_ext_"` darf in den Tests stehen (Positivliste, für das Aufräumen von `sys.modules`).

**Regel 2 (Positivliste):** jedes andere Vorkommen von `lattice` bzw. `LATTICE` muss zu einem Eintrag von `KEPT_NAMES`
passen -- den Namen, die **bewusst bleiben** (mit Begründung dort). Alles andere ist ein Fund. So fällt auf, wenn
jemand einen neuen alten Namen einführt. Wird ein Name später umbenannt, fliegt sein Eintrag hier raus, und der
Wächter schützt das Ergebnis.

Nicht geprüft: Markdown (Doku wird in einem eigenen Schritt umgestellt), `docs/`, `reference/`, `.github/`, gebaute
Bundles (`extensions/*/frontend/dist/`), Lock-Dateien und veröffentlichte Änderungsprotokolle
(`changelog/versions/`; was in einer veröffentlichten Version stand, wird nicht umgeschrieben).
Fließtext "Lattice" mit großem L (Produktname in Kommentaren) gehört zur Umbenennung der sichtbaren Namen, nicht
hierher: geprüft werden nur die technischen Schreibweisen `lattice` und `LATTICE`.

**Regel 3 (alte Shield-Kennung):** Nodvard Shield hiess bis 0.6 technisch `nexus-soc` (Paket `nodvard_deck_ext_nexus_soc`,
Aktionsarten `nexus_soc.*`); seit 0.7 heißt die Kennung `shield`. Zwei harte Verbote ohne Positivliste: das Paket
`nodvard_deck_ext_nexus_soc` steht nirgends, und die alten Adressen `/ext/nexus-soc` und `/extensions/nexus-soc` stehen nur in
Testdateien mit "legacy" im Namen (den Alias-Tests: `test_*legacy*.py`, `*Legacy*.test.ts(x)`). Jedes andere Vorkommen der klein
geschriebenen technischen Schreibweise (`nexus`, `nexus-soc`, `nexus_soc`, `nexus-quarantine` ...) muss zu einem Eintrag von
`KEPT_SHIELD` passen: Namen, die bewusst bleiben, weil sie in der Datenbank oder auf den Servern liegen und ein Rückweg aufs alte
Image daran hängt (Tabellen, Aktionsarten, Geheimnis-Label, Server-Ordner). Anders als bei Regel 2 nennt jeder Eintrag die
Dateien, in denen er gilt (`where`); ein Test sorgt dafür, dass jede dieser Angaben noch gebraucht wird. Nicht geprüft:
`docs/`, `reference/`, Markdown, veröffentlichte Änderungsprotokolle, gebaute Bundles, die beiden Vertrags-Schnappschüsse
`api_v1.json` und `alembic_revisions.json`, der eingefrorene Migrationsordner `extensions/shield/migrations/` (eine
ausgelieferte Revision ändert sich nie) sowie die Wächter selbst und ihre Tests. Der Produktname in Großschreibung
(Fließtext) gehört zu `backend/tests/test_no_visible_nexus.py`.

**Regel 4 (alte Docker-Kennung):** Das Docker-Modul hieß bis 0.8 `service-matrix`. Das alte Paket
`nodvard_deck_ext_service_matrix` steht nirgends, die alten Adressen `/ext/service-matrix` und `/extensions/service-matrix` nur in
Alias-Tests (gemeint sind Adressen mit `/` davor). Gespeicherte Namen (Speicher-Kennung, Protokoll-Namen `service_matrix.*`)
bleiben ohne Positivliste erlaubt.
Nicht geprüft wird dasselbe wie bei Regel 3.

**Regel 5 (Container-Benutzer, hart):** Im Image heißt der Benutzer `nodvard-deck` (UID 1000). `lattice` gibt es dort nur
noch als zweiten Namen für dieselbe Nummer, angelegt in `deploy/Dockerfile` mit `--non-unique`. Kein Code verwendet den
alten Namen als Benutzer (`lattice:lattice`, `exec -u lattice`, `run --user lattice`, `id -u lattice`,
`getpwnam("lattice")`, `chown lattice`, `USER lattice`, `user: lattice`), und in `deploy/Dockerfile` legt keine andere
Zeile einen Benutzer oder eine Gruppe `lattice` an.

Der Wächter läuft als pytest-Test (`backend/tests/test_legacy_names.py`), also mit `pytest backend/tests` und in der CI.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# --------------------------------------------------------------------------- was nicht geprüft wird

EXEMPT_PREFIXES = (
    # Nennen die alten Paket- und Klassennamen und die alte Entry-Point-Gruppe, damit Erweiterungen damit einen
    # klaren Grund bekommen.
    "backend/src/nodvard_deck/ext/old_names.py",
    "backend/tests/test_ext_old_package_names.py",
    "backend/tests/test_wheel.py",  # prüft, dass die alten Pakete nicht mehr im Wheel stecken
    # Prüft, dass das alte Refresh-Cookie nicht mehr gilt.
    "backend/tests/test_auth_refresh_cookie.py",
    # Prüft, dass die alten Namen im Frontend nicht mehr wirken.
    "frontend/src/lib/oldNames.test.ts",
    # Dieser Wächter und sein Test (sie nennen die alten Namen als Muster und Beispiele).
    "scripts/check_legacy_names.py",
    "backend/tests/test_legacy_names.py",
    # Doku und Fremdmaterial.
    "docs/",
    "reference/",
    ".github/",
    "THIRD_PARTY_LICENSES",
    # Veröffentlichte Änderungsprotokolle: was in einer Version stand, bleibt stehen.
    "backend/src/nodvard_deck/changelog/versions/",
    # Die Ausnahmeliste der Vertragsbrüche nennt die entfernten alten Namen.
    "backend/tests/contract/breaking_exceptions.toml",
)
EXEMPT_SUFFIXES = (".md", ".lock", "package-lock.json", ".png", ".ico", ".svg", ".jpg", ".woff2", ".pdf", ".gz", ".tar", ".whl", ".pyc")
EXEMPT_DIST_RE = re.compile(r"^extensions/[^/]+/frontend/dist/")  # gebaute Bundles (kommen aus dem Quellcode)


def is_exempt(rel: str) -> bool:
    return (
        rel.startswith(EXEMPT_PREFIXES)
        or rel.endswith(EXEMPT_SUFFIXES)
        or bool(EXEMPT_DIST_RE.match(rel))
    )


# --------------------------------------------------------------------------- Regel 1 (hart)

# `import lattice`, `from lattice import ...`, `from lattice.x import ...`, `import lattice_sdk`, `from lattice_sdk...`;
# auch hinter `;` und in Anführungszeichen (`python -c "import lattice"` in Shell-Skripten, `x = 1; import lattice`).
IMPORT_RE = re.compile(r"(?:^|[;\"'`])\s*(?:from|import)\s+lattice(?:_sdk)?(?![\w-])", re.MULTILINE)
# Modulpfade als Text: patch("lattice.core.x"), "lattice.main:app", python -m lattice.migrate, lattice_sdk.x
MODULE_TEXT_RE = re.compile(
    r"\blattice_sdk\b"
    r"|\blattice\.(?:api|boot|admin|branding|changelog|config|core|ext|main|migrate|models|rescue|services|version)\b"
    r"|\blattice\.db\.(?!reverting\b)[a-z_]+"  # Modul unter lattice.db (nicht der Dateiname `lattice.db.reverting`)
    r"|-m\s+[\"']?lattice\b"
    r"|\bsrc/lattice\b(?!_)"
    r"|\bsdk/python/lattice"
    # Die alten Paketnamen der eingebauten Extensions: `lattice_ext_proxmox` heißt jetzt `nodvard_deck_ext_proxmox`.
    r"|\blattice_ext_\w+"
    # Der Paketname als Text für Import oder Logger: import_module("lattice"), getLogger("lattice"), auch als f-String.
    r"|\b(?:import_module|__import__|find_spec|getLogger|get_logger)\(\s*[rf]?[\"']lattice(?![\w-])"
    # Zusammengesetzte Modulpfade: f"lattice.{name}", "lattice." + name, "lattice.%s" % name
    # (nicht "lattice.$U": das ist der Dateiname der sudo-Regel, siehe Positivliste)
    r"|[\"']lattice\.(?=[\"'{%])"
)
OLD_CLASS_RE = re.compile(r"\bLattice(?:Extension|Error)\b")

# --------------------------------------------------------------------------- Regel 5 (Container-Benutzer)

CONTAINER_USER_RE = re.compile(
    r"\blattice:lattice\b"
    r"|\b(?:exec|run)\b.*\s(?:-u|--user)[= ]lattice\b"  # docker oder compose; `runuser -u lattice` gilt Zugängen auf Servern
    r"|\bid\s+-[a-zA-Z]+\s+lattice\b"
    r"|\bgetpwnam\(\s*[rf]?[\"']lattice[\"']"
    r"|\bchown\s+(?:-\w+\s+)*lattice\b"
    r"|^\s*USER\s+lattice\b"
    r"|\buser:\s*[\"']?lattice\b"
)
CONTAINER_ALIAS_FILE = "deploy/Dockerfile"
CONTAINER_ADD_RE = re.compile(r"\b(?:user|group)add\b.*\blattice\b")

# --------------------------------------------------------------------------- Regel 2 (Positivliste)

TOKEN_RE = re.compile(r"lattice|LATTICE")


@dataclass(frozen=True)
class Kept:
    name: str
    pattern: re.Pattern[str]
    reason: str
    paths: re.Pattern[str] | None = None
    """Nur in Dateien, deren Pfad dazu passt (sonst gilt der Eintrag überall)."""
    where: tuple[str, ...] = ()
    """Bei `KEPT_SHIELD`: die einzelnen Pfad-Muster, aus denen `paths` zusammengesetzt ist (jedes muss noch gebraucht werden)."""

    def applies_to(self, rel: str) -> bool:
        return self.paths is None or bool(self.paths.search(rel))


def _k(name: str, pattern: str, reason: str, paths: str | None = None) -> Kept:
    return Kept(name, re.compile(pattern), reason, re.compile(paths) if paths else None)


# Reihenfolge: lange, spezielle Muster zuerst (die Treffer werden aus der Zeile "ausgeschwaerzt").
KEPT_NAMES: tuple[Kept, ...] = (
    # --- Daten und Datei-/Ordnernamen auf Platte und in Backups -----------------------------------------------------
    _k("Datenbankdatei", r"lattice\.db(?:-wal|-shm|-journal|\.reverting)?\b|lattice-file\.db|lattice-db-snapshot\.db",
       "Die Datenbank heisst weiter `lattice.db` (auch im Sicherungsformat `db/lattice.db`): eine Umbenennung braeuchte eine "
       "Migration, und der Rueckweg aufs alte Image oeffnete eine leere Datenbank. Dazu Beispiel-Dateinamen in Tests."),
    _k("Volume", r"(?:deploy_)?lattice_data\b",
       "Das Docker-Volume `deploy_lattice_data` (Schluessel `lattice_data` in Compose) bleibt: sonst startet das Dashboard leer."),
    # --- Python-Pakete der Extensions --------------------------------------------------------------------------------
    _k("Extension-Paket-Praefix in Test-Aufraeumcode", r"[\"']lattice_ext_[\"']",
       "Die Python-Pakete der eingebauten Extensions heissen `nodvard_deck_ext_<id>`. Der alte Praefix `lattice_ext_` bleibt als "
       "Konvention fuer Fremd-Extensions gueltig (ihr `entrypoint` wird frisch aus der extension.toml gelesen); die Tests, die nach "
       "dem Laden `sys.modules` aufraeumen, kennen deshalb beide Praefixe. Nur der nackte Praefix als Text, nur in den Tests: ein "
       "konkreter alter Paketname (`lattice_ext_proxmox`) ist ein harter Fund (Regel 1).",
       paths=r"^backend/tests/"),
    # --- Umgebungsvariablen -----------------------------------------------------------------------------------------
    _k("Port-Rückfall in den Standalone-Compose-Dateien", r"\$\{LATTICE_PORT:-8080\}",
       "Einzige Ausnahme für `LATTICE_*` in Compose-Dateien: Ohne den Rückfall liefe Deck mit altem `LATTICE_PORT` "
       "nach dem Update still auf 8080 und wäre unter dem gewohnten Port nicht mehr zu finden. Der Port hat keinen "
       "Datenbezug. Fällt weg, sobald der Abbruch mit klarem Satz auf den Compose-Versionen von Pi und NAS geprüft ist.",
       paths=r"^deploy/compose\.standalone(?:-mit-helfer)?\.yml$"),
    _k("Umgebungsvariablen", r"LATTICE_\w+|\bLATTICE_",
       "`LATTICE_*` sind die alten Namen der Einstellungen. Die Anwendung liest sie nicht mehr, sie erkennt sie nur "
       "(`config.py`: Hinweis, bei Datenbezug startet sie nicht; `rescue.py`: Text der Notseite). Im übrigen ausgelieferten "
       "Code und in den Compose-Dateien (außer dem Port-Rückfall oben) sind sie verboten; in Tests und Skripten "
       "(Erkennung, Umbenennung der `.env`) bleiben sie.",
       paths=r"^(?!backend/src/|extensions/[^/]+/src/|sdk/python/nodvard_sdk/|deploy/updater/nodvard_deck_updater/"
             r"|deploy/(?:.+/)?[^/]+\.ya?ml$)"
             r"|^backend/src/nodvard_deck/(?:config|rescue)\.py$"),
    _k("Umgebungsvariablen (klein geschrieben)", r"\blattice_env\b",
       "Test: Windows liest Umgebungsvariablen ohne Gross-/Kleinschreibung (`lattice_env` wird wie `LATTICE_ENV` erkannt).",
       paths=r"^backend/tests/"),
    # --- Namen auf anderen Rechnern und im Container ----------------------------------------------------------------
    _k("Alter Schluesselkommentar und Proxmox-Namen", r"lattice@|!lattice\b|lattice-\{",
       "Auf den verwalteten Servern heissen aeltere Zugaenge weiter "
       "`lattice`, und aeltere Schluessel tragen dort den Kommentar `lattice@<Name>`: neue Schluessel bekommen `nodvard@<Name>`, "
       "der Einrichtungsbefehl erkennt alte Eintraege aber an Art und Schluesseltext, nicht am Kommentar (die Tests pruefen "
       "genau das mit `lattice@...`). Dazu das Proxmox-Token `...!lattice` und der Proxmox-Snapshot `lattice-<Zeitstempel>`: "
       "sie stehen auf fremden Rechnern, dort aendern wir nichts."),
    _k("Alte sudo-Regel auf verwalteten Servern", r"/etc/sudoers\.d/lattice[-.]|lattice[-.]\$U|lattice-<Benutzer>|\blattice-(?:lattice|deck)\b|\"lattice-\"|sudo-Regel lattice-[a-z_][a-z0-9_-]*",
       "Neue Einrichtungen legen `/etc/sudoers.d/nodvard-<Benutzer>` an. Die alte Regel `/etc/sudoers.d/lattice-<Benutzer>` liegt auf "
       "bestehenden Servern und bleibt dort gueltig; der Einrichtungsbefehl entfernt sie nur, wenn sie genau der Regel entspricht, "
       "die Nodvard Deck frueher selbst angelegt hat, sonst bleibt sie mit Hinweis stehen. Deshalb nennen der Befehl (`$O`) und seine "
       "Tests den alten Dateinamen weiter (`lattice-lattice` = alte Regel fuer den Benutzer `lattice`). Nur dort: neuer Code "
       "darf keine Regel unter dem alten Namen anlegen. „Volle sudo-Regel entfernen“ löscht sie unter derselben Bedingung "
       "(`lattice-deck` = alte Regel fuer den Benutzer `deck` in diesen Tests). Der Datei-Wächter von Nodvard Shield (`intrusion.py`) kennt den Namen, "
       "damit er das Wegräumen der alten Regel durch die eigene Einrichtung nicht als Einbruch meldet.",
       paths=r"^(?:backend/(?:src/nodvard_deck/services/host_setup\.py|tests/test_host_setup_script\.py|tests/test_ext_shield_guard\.py"
             r"|tests/test_host_setup_with_password\.py|tests/test_host_setup_helpers_only\.py"
             r"|tests/test_host_setup_drop_full_rule\.py|tests/test_host_check_helpers\.py)"
             r"|extensions/shield/src/nodvard_deck_ext_shield/intrusion\.py)$"),
    _k("Systemd-Einheit des alten Dienstes", r"lattice(?:-backend)?\.service\b",
       "Die alte Dienst-Einheit `lattice.service` bleibt in der Sperrliste der system-Extension (das Dashboard darf sich nicht "
       "selbst anhalten, auch nicht unter dem alten Namen)."),
    _k("Namen auf verwalteten Servern", r"lattice-(?:rollback|image-updates|upgrade-|backup\w*|sudo|pi-load\w*|pi-loadtest\w*|tools|test-|ext-bundle-check-)\w*|lattice_ed25519\w*|lattice-name|lattice-hub|lattice-previous|lattice-eintr\w*|\ba-lattice\b|\bmylattice\b|x-lattice-file-entry",
       "Namen auf fremden Hosts (Rollback-Tags, Zustandsordner der Image-Updates, systemd-Einheiten `lattice-upgrade-*`) und "
       "Skript-Ordner/-Dateien; Fortsetzung und Rollback haengen daran."),
    _k("Deploy-Namen", r"(?:deploy-)?lattice-(?:1|deploy-test)\b|lattice-deploy-test\b|lattice\.tar\b|\blattice:(?:latest|previous|pi-[\w-]+|dev|1(?:\.2)?|\*)",
       "Der Container `deploy-lattice-1` und die Image-Tags `lattice:*` eines Stands von vor 0.6 (die Deploy-Skripte "
       "brechen ab, solange es sie gibt) und der Zielordner `~/lattice-deploy-test` (`DEPLOY_ROOT`) bleiben."),
    _k("Alter Image-Name", r"/lattice\b(?![\w.-])|\blattice\b(?=/)",
       "Der alte Image-Name `lattice` (`nico/lattice`, `docker.io/library/lattice`): das Docker-Modul erkennt das Dashboard "
       "unter dem alten und dem neuen Namen und bekommt dafuer Beispielwerte in den Tests.",
       paths=r"^extensions/docker/|test_ext_docker"),
    _k("Einzelnes Wort als Wert", r"(?<![\w.])lattice(?![\w@:-]|\.\w|/\w)",
       "Das einzelne Wort `lattice` als Wert: SSH-Benutzer auf verwalteten Servern, zweiter Name des Container-Benutzers "
       "(nur in `deploy/Dockerfile`, Regel 5), Host-Markierung (Tag), alter Image-Name, Beispielname in "
       "Tests, API-Wert `source: \"lattice\"` (dokumentierter Altwert, bleibt) und Suchwort. Imports faengt Regel 1 vorher ab."),
)


# --------------------------------------------------------------------------- Regel 3 (alte Shield-Kennung)

SHIELD_PACKAGE_RE = re.compile(r"nodvard_deck_ext_nexus_soc")
SHIELD_ADDRESS_RE = re.compile(r"/(?:ext|extensions)/nexus-soc(?![\w-])")
SHIELD_TOKEN_RE = re.compile(r"nexus|(?i:nexus[-_]soc)")
"""Alles, was nach der alten Kennung aussieht: klein geschriebenes `nexus` (technische Schreibweise) und `nexus_soc` in jeder
Groß-/Kleinschreibung. Den Produktnamen in Großschreibung prüfen `test_no_visible_nexus.py` und die Sperrliste des Kerns."""

# Alias-Tests: Dateien, die das Verhalten der alten Kennung ausdrücklich prüfen (Weiterleitung, Namen, Rückweg). Nur dort darf
# die alte Adresse stehen.
_LEGACY_TEST = r"(?:tests/(?:[^/]+/)*test_[^/]*legacy[^/]*\.py|[^/]*[Ll]egacy[^/]*\.test\.tsx?)"
LEGACY_TEST_RE = re.compile(rf"(?:^|/){_LEGACY_TEST}$")
LEGACY_TEST_WHERE = rf"(?:^|/){_LEGACY_TEST}$"

SHIELD_EXEMPT_PREFIXES = (
    "docs/",
    "reference/",
    # Veröffentlichte Änderungsprotokolle: was in einer Version stand, bleibt stehen.
    "backend/src/nodvard_deck/changelog/versions/",
    # Eingefroren: eine ausgelieferte Alembic-Revision ändert sich nie (Dateiname, Branch-Label und Tabellen bleiben alt).
    "extensions/shield/migrations/",
    # Schnappschüsse des Vertrags (gespeicherte Namen, Branch-Label); sie entstehen aus dem Code (scripts/update_api_contract.py).
    "backend/tests/contract/api_v1.json",
    "backend/tests/contract/alembic_revisions.json",
    # Die Wächter selbst und ihre Tests: sie nennen die alten Namen als Muster und Beispiele.
    "scripts/check_legacy_names.py",
    "backend/tests/test_legacy_names.py",
    "scripts/check_core_purity.py",  # Sperrliste des Kerns: das Wort steht dort als verbotenes Wort
    "backend/tests/test_no_visible_nexus.py",  # sucht das Wort in sichtbaren Texten
)


def is_shield_exempt(rel: str) -> bool:
    return (
        rel.startswith(SHIELD_EXEMPT_PREFIXES)
        or rel.endswith(EXEMPT_SUFFIXES)  # Markdown, Lock-Dateien, Bilder ...
        or bool(EXEMPT_DIST_RE.match(rel))  # gebaute Bundles
    )


def _ks(name: str, pattern: str, reason: str, where: list[str]) -> Kept:
    """Eintrag der Positivliste für Regel 3: Pfad-Angaben sind Pflicht, `paths` ist ihre Vereinigung."""
    paths = "|".join(f"(?:{w})" for w in where)
    return Kept(name, re.compile(pattern), reason, re.compile(paths), tuple(where))


def _f(*paths: str) -> list[str]:
    """Je Datei ein Pfad-Muster (so lässt sich prüfen, dass jede Datei der Liste ihren Eintrag noch braucht)."""
    return ["^" + re.escape(p) + "$" for p in paths]


_SHIELD_SRC = r"^extensions/shield/src/nodvard_deck_ext_shield/"
_SHIELD_OWN_TESTS = r"^backend/tests/test_ext_shield(?:_\w+)?\.py$"

# Reihenfolge wie bei KEPT_NAMES: lange, spezielle Muster zuerst.
KEPT_SHIELD: tuple[Kept, ...] = (
    _ks("Shield: Geheimnis-Label",
        r"nexus-soc-ollama-key|secrets\.read:nexus-soc-\*",
        "Der API-Schluessel fuer Nodvard KI liegt im Tresor unter dem Label `nexus-soc-ollama-key`; das Recht dazu steht im Manifest als "
        "`secrets.read:nexus-soc-*`. Das Geheimnis wird nur ueber sein Label gefunden: ein neues Label hiesse, der Schluessel ist weg, und "
        "das alte Image faende ihn nach einem Rueckweg nicht.",
        [*_f("extensions/shield/extension.toml", "extensions/shield/settings.schema.json",
            "extensions/shield/src/nodvard_deck_ext_shield/ollama.py",
            "frontend/src/preview/fixtures.ts",  # Vorschau-Testdaten: spiegeln das Schema
            "backend/tests/test_ext_secret_binding.py", "backend/tests/test_shield_legacy_ids.py")]),
    _ks("Shield: Tabellen und Indizes",
        r"(?:ix_)?ext_nexus_soc_\w*",
        "Die Tabellen `ext_nexus_soc_*` (8) und ihre Indizes `ix_ext_nexus_soc_*` behalten ihren Namen: Umbenennen braeuchte eine "
        "Migration, und dann ginge der Rueckweg aufs alte Image nur ueber die Notseite oder eine Kopie mit Datenverlust "
        "(wie bei `lattice.db`).",
        [_SHIELD_SRC, _SHIELD_OWN_TESTS, *_f("backend/src/nodvard_deck/db/host_merge_v1.py",
            "backend/tests/test_migrate.py", "backend/tests/test_migrate_interrupted.py",
            "backend/tests/test_shield_legacy_ids.py")]),
    _ks("Shield: Aktionsarten",
        r"nexus_soc\\?\.(?:restore|delete|install|upgrade|reboot|ban|fail2ban_config|\*)|ACTION_PREFIX\s*==?\s*\"nexus_soc\"",
        "Die Aktionsarten `nexus_soc.{restore,delete,install,upgrade,reboot,ban,fail2ban_config}` stehen in gespeicherten Vorschlaegen und Freigaben, "
        "und das Gate findet den Ausfuehrer nur ueber die Art. So bleiben offene Vorschlaege ueber das Update und einen Rueckweg "
        "ausfuehrbar; die Oberflaeche zeigt das Label der `ActionSpec` statt der Art. Der Name steht an einer Stelle (`ACTION_PREFIX` in "
        "`ids.py`), Tests nennen ihn als Eingabe und Erwartung.",
        [*_f("extensions/shield/src/nodvard_deck_ext_shield/ids.py", "frontend/src/lib/actionNames.test.ts",
            "frontend/src/routes/ActionsPage.test.tsx"),
         _SHIELD_OWN_TESTS, LEGACY_TEST_WHERE]),
    _ks("Shield: gespeicherte Neustartaktionen",
        r"""(?<=["'])nexus_soc\.(?:reboot|guest_rollback)(?=["'])""",
        "Die Neustarterkennung gleicht geplante Neustarts mit den gespeicherten Aktionsarten ab. "
        "Der Test verwendet dieselben Kennungen wie die Datenbank.",
        _f("backend/src/nodvard_deck/services/reboots.py", "backend/tests/test_reboots.py")),
    _ks("Shield: alte Audit-Namen",
        r"nexus_soc\.(?:incident(?:_status)?|proposal_rejected|\$\{\w+\}|<Vorgang>|\*)",
        "Aeltere Eintraege im Protokoll (`audit_log`) heissen `nexus_soc.incident`, `nexus_soc.incident_status` und "
        "`nexus_soc.proposal_rejected` und werden nicht umgeschrieben (Verlauf). Neue Eintraege heissen `shield.*`; nur die Beschriftung der "
        "Container-Wache kennt beide Namen.",
        [*_f("extensions/shield/frontend/src/ContainerWatch.tsx", "extensions/shield/frontend/src/ContainerWatch.test.tsx")]),
    _ks("Shield: alte Vorsilbe der Audit-Namen in der Protokoll-Seite",
        r"nexus_soc(?:\.|`)",
        "Die Protokoll-Seite ordnet Eintraegen mit der alten Vorsilbe `nexus_soc.` (bis 0.6) die Beschriftung der neuen (`shield.`) zu; "
        "die Eintraege selbst werden nicht umgeschrieben. Die Vorsilbe steht dort an einer Stelle (`LEGACY_ACTION_PREFIXES`); "
        "die Alias-Tests nennen sie als Eingabe.",
        [*_f("frontend/src/routes/settings/AuditSettings.tsx"), LEGACY_TEST_WHERE]),
    _ks("Shield: Server-Ordner",
        r"lib\\?/nexus-(?:quarantine|updates)\b",
        "Auf den verwalteten Servern liegen `/var/lib/nexus-quarantine` (Quarantaene) und `/var/lib/nexus-updates` (laufende Updates). Der "
        "volle Pfad steht in `ext_nexus_soc_findings.quarantine_path`, die Loesch-Pruefung und die Wiederaufnahme laufender Updates "
        "haengen am Ordner: ein Umzug gaebe falsche \"geloescht\"-Faelle und abgebrochene Laeufe.",
        [*_f("extensions/shield/src/nodvard_deck_ext_shield/antivirus.py", "extensions/shield/src/nodvard_deck_ext_shield/detached.py",
             # Das Hilfsskript arbeitet in denselben Ordnern wie die Befehle des Moduls.
             "extensions/shield/root-helper/shield-root.sh",
             "backend/tests/test_shield_legacy_ids.py", "extensions/shield/frontend/src/SocPage.test.tsx",
             # Testdaten der Design-Vorschau: ein Fund in Quarantäne zeigt den echten Ordner auf dem Server.
             "frontend/src/preview/fixtures.ts"),
         _SHIELD_OWN_TESTS]),
    _ks("Shield: alte feste Scan-Marke",
        r"nexus-rc\b",
        "Frueher trug jeder Scan die feste Rueckgabecode-Marke `@@nexus-rc=`; ein Dateiname mit dieser Marke konnte einen Fund "
        "verstecken. Heute gilt je Lauf eine Zufallsmarke. Die Tests nennen die alte Marke als abgewehrte Eingabe und als Rest in "
        "gespeicherten Laeufen (die Oberflaeche blendet ihn aus).",
        [*_f("backend/tests/test_ext_shield_antivirus.py", "extensions/shield/frontend/src/SocPage.test.tsx")]),
    _ks("Shield: alter Branch-Label und Ordner im Alembic-Test",
        r"nexus-soc(?![\w-])",
        "Die Alembic-Revisionen der Erweiterung behalten Dateinamen und `branch_labels=(\"nexus-soc\",)`: ausgelieferte Revisionen aendern sich "
        "nie, und ein zweites Label wuerde alle Label-Mengen des Vertrags aendern. Die Tests nennen Label und den alten Ordner "
        "(`VERSCHOBEN`), um das festzuhalten.",
        [*_f("backend/tests/contract/test_alembic_revisions.py", "backend/tests/test_migrate.py",
             "backend/tests/test_ext_shield_update_action_migration.py")]),
    _ks("Shield: Manifest",
        r"legacy_ids\s*=\s*\[\"nexus-soc\"\]",
        "Das Manifest nennt die alte Kennung als `legacy_ids`: Darueber findet der Kern die Registry-Zeile einer bestehenden "
        "Installation (dort liegen die Einstellungen), haengt die alten Adressen als veraltet ein und kennt die Tabellen-Praefixe.",
        [*_f("extensions/shield/extension.toml")]),
    _ks("Shield: alte Kennung als Wert in den Alias-Tests",
        r"nexus-soc(?![\w-])",
        "Gespeicherte Daten einer Installation mit 0.6 tragen die alte Kennung (Meldungen `source_ext_id`, Protokoll `actor_id`, "
        "Vorschlaege `ext_id`, Registry-Zeile, `legacy_ids` in der API). Die Tests stellen diese Daten nach und pruefen, dass Namen, "
        "Weiterleitung und Rueckweg stimmen. Die alte Adresse darf nur in Dateien mit \"legacy\" im Namen stehen (harte Regel); die "
        "uebrigen Dateien hier nutzen die Kennung nur als Wert.",
        [LEGACY_TEST_WHERE,
         *_f("backend/tests/test_ext_discovery.py", "frontend/src/components/NotificationBell.test.tsx",
            "frontend/src/routes/NotificationsPage.test.tsx", "frontend/src/routes/Cockpit.test.tsx",
            "frontend/src/lib/extensionNames.test.ts", "extensions/shield/frontend/src/ContainerWatch.test.tsx",
            "backend/tests/test_ext_shield_deleted_hosts.py")]),
    _ks("Shield: Herkunftsangabe reference/nexus",
        r"reference/nexus\b",
        "Der Ordner `reference/nexus/` enthaelt das alte Skript, aus dem das Dashboard hervorging (Herkunft, mit echten Infrastrukturdaten); "
        "er ist von der oeffentlichen Ausgabe ausgenommen. Der Test der Ausgabe legt in seinem Wegwerf-Repository Dateien darin an.",
        [*_f("backend/tests/test_export_public.py")]),
)


# --------------------------------------------------------------------------- Regel 4 (alte Docker-Kennung)

DOCKER_PACKAGE_RE = re.compile(r"nodvard_deck_ext_service_matrix")
DOCKER_ADDRESS_RE = re.compile(r"/(?:ext|extensions)/service-matrix(?![\w-])")


# --------------------------------------------------------------------------- Dateien einsammeln


def tracked_files(root: Path = REPO_ROOT) -> list[str]:
    """Alle Dateien im Git-Arbeitsbaum (versioniert oder neu und nicht ignoriert); ohne Git: Ordner durchlaufen."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root, capture_output=True, check=True,
        ).stdout.decode("utf-8", "replace")
        return sorted({p for p in out.split("\0") if p})
    except (OSError, subprocess.CalledProcessError):
        skip = {".git", "node_modules", ".venv", "__pycache__", "dist", "build", ".pytest_cache"}
        return sorted(
            str(p.relative_to(root)).replace("\\", "/")
            for p in root.rglob("*")
            if p.is_file() and not (set(p.relative_to(root).parts[:-1]) & skip) and not p.name.endswith(".egg-info")
        )


def read_text(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:4096]:
        return None
    return data.decode("utf-8", "replace")


# --------------------------------------------------------------------------- Prüfen


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str  # "import" | "modul" | "klasse" | "name" (alte Produktnamen), "shield-paket" | "shield-adresse" | "shield-name" (Regel 3)
    text: str
    kept: str = ""  # Name der Positivliste, wenn erlaubt (nur --list)

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule}] {self.text.strip()[:200]}"


def mask_kept(line: str, rel: str = "", entries: tuple[Kept, ...] = KEPT_NAMES) -> str:
    """Zeile, in der alle Positivlisten-Treffer durch Leerzeichen ersetzt sind."""
    for kept in entries:
        if kept.applies_to(rel):
            line = kept.pattern.sub(lambda m: " " * len(m.group(0)), line)
    return line


def kept_names_in(line: str, rel: str = "", entries: tuple[Kept, ...] = KEPT_NAMES) -> list[str]:
    found = []
    for kept in entries:
        if not kept.applies_to(rel):
            continue
        if kept.pattern.search(line):
            found.append(kept.name)
        line = kept.pattern.sub(lambda m: " " * len(m.group(0)), line)
    return found


def check_text(rel: str, text: str) -> list[Finding]:
    """Für eine Datei (Pfad relativ zum Repo, Inhalt): alle Verstöße."""
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not TOKEN_RE.search(line) and "Lattice" not in line:
            continue
        if IMPORT_RE.search(line):
            findings.append(Finding(rel, lineno, "import", line))
            continue
        if OLD_CLASS_RE.search(line):
            findings.append(Finding(rel, lineno, "klasse", line))
            continue
        if MODULE_TEXT_RE.search(line):
            findings.append(Finding(rel, lineno, "modul", line))
            continue
        if CONTAINER_USER_RE.search(line) or (
            rel == CONTAINER_ALIAS_FILE and CONTAINER_ADD_RE.search(line) and "--non-unique" not in line
        ):
            findings.append(Finding(rel, lineno, "benutzer", line))
            continue
        if TOKEN_RE.search(mask_kept(line, rel)):
            findings.append(Finding(rel, lineno, "name", line))
    return findings


def check_shield_text(rel: str, text: str) -> list[Finding]:
    """Regel 3 für eine Datei: die alte Shield-Kennung (Pfad relativ zum Repo, Inhalt)."""
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not SHIELD_TOKEN_RE.search(line):
            continue
        if SHIELD_PACKAGE_RE.search(line):
            findings.append(Finding(rel, lineno, "shield-paket", line))
            continue
        if SHIELD_ADDRESS_RE.search(line) and not LEGACY_TEST_RE.search(rel):
            findings.append(Finding(rel, lineno, "shield-adresse", line))
            continue
        if SHIELD_TOKEN_RE.search(mask_kept(line, rel, KEPT_SHIELD)):
            findings.append(Finding(rel, lineno, "shield-name", line))
    return findings


def check_docker_text(rel: str, text: str) -> list[Finding]:
    """Regel 4 für eine Datei: das alte Paket nirgends, die alten Adressen nur in Alias-Tests."""
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if DOCKER_PACKAGE_RE.search(line):
            findings.append(Finding(rel, lineno, "docker-paket", line))
        elif DOCKER_ADDRESS_RE.search(line) and not LEGACY_TEST_RE.search(rel):
            findings.append(Finding(rel, lineno, "docker-adresse", line))
    return findings


def find_violations(root: Path = REPO_ROOT, files: list[str] | None = None) -> list[Finding]:
    """Alle Verstöße gegen die Regeln für alte Produkt-, Shield- und Docker-Namen."""
    out: list[Finding] = []
    for rel in files if files is not None else tracked_files(root):
        check_product_names, check_shield = not is_exempt(rel), not is_shield_exempt(rel)
        if not (check_product_names or check_shield):
            continue
        text = read_text(root / rel)
        if text is None:
            continue
        if check_product_names:
            out += check_text(rel, text)
        if check_shield:
            out += check_shield_text(rel, text)
            out += check_docker_text(rel, text)  # dieselben Ausnahmen wie Regel 3
    return out


def list_kept(root: Path = REPO_ROOT) -> list[Finding]:
    """Alle erlaubten Vorkommen (Übersicht für `--list`): Regel 2 mit Art "bleibt", Regel 3 mit Art "shield-bleibt"."""
    out: list[Finding] = []
    for rel in tracked_files(root):
        check_product_names, check_shield = not is_exempt(rel), not is_shield_exempt(rel)
        if not (check_product_names or check_shield):
            continue
        text = read_text(root / rel)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if check_product_names and TOKEN_RE.search(line):
                names = kept_names_in(line, rel)
                if names:
                    out.append(Finding(rel, lineno, "bleibt", line, kept=", ".join(names)))
            if check_shield and SHIELD_TOKEN_RE.search(line):
                names = kept_names_in(line, rel, KEPT_SHIELD)
                if names:
                    out.append(Finding(rel, lineno, "shield-bleibt", line, kept=", ".join(names)))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--list", action="store_true", help="auch die erlaubten Vorkommen (Positivliste) auflisten")
    args = parser.parse_args(argv)

    if not (REPO_ROOT / "backend" / "src" / "nodvard_deck").is_dir():
        print(f"FEHLER: {REPO_ROOT} sieht nicht wie das Repository aus.", file=sys.stderr)
        return 2

    findings = find_violations()
    if args.list:
        kept = list_kept()
        for item in kept:
            print(f"{item.path}:{item.line}: [{item.kept}] {item.text.strip()[:160]}")
        print(f"\n{len(kept)} erlaubte Vorkommen.\n")
    product_name_findings = [f for f in findings if not f.rule.startswith(("shield-", "docker-"))]
    shield_findings = [f for f in findings if f.rule.startswith("shield-")]
    docker_findings = [f for f in findings if f.rule.startswith("docker-")]
    if not findings:
        print("OK: Der alte Name `lattice` kommt ausserhalb der Positivliste nicht vor.")
        print("OK: Die alte Shield-Kennung `nexus-soc` kommt ausserhalb der Positivliste und der Alias-Tests nicht vor.")
        print("OK: Das alte Paket und die alten Adressen der Docker-Kennung `service-matrix` kommen außerhalb der Alias-Tests nicht vor.")
        return 0

    if product_name_findings:
        print("Der alte Name `lattice` ist (wieder) im Code:\n")
        for item in product_name_findings:
            print(f"  {item}")
        print(
            f"\n{len(product_name_findings)} Fund(e). Der Kern heißt `nodvard_deck`, das SDK `nodvard_sdk` (`NodvardExtension`, `NodvardError`). "
            "Gehoert der Name wirklich zu den bewusst belassenen (Daten, Namen auf fremden Rechnern, Frontend-Vertrag), "
            "gehoert er mit Begruendung in KEPT_NAMES in scripts/check_legacy_names.py.\n"
        )
    if shield_findings:
        print("Die alte Kennung von Nodvard Shield (`nexus-soc`) ist (wieder) im Code:\n")
        for item in shield_findings:
            print(f"  {item}")
        print(
            f"\n{len(shield_findings)} Fund(e). Die Erweiterung heisst `shield` (Ordner `extensions/shield`, Paket `nodvard_deck_ext_shield`); "
            "die Kennung steht in `ids.py` bzw. `ids.ts`. Alte Adressen gehoeren nur in Alias-Tests (Dateiname mit \"legacy\"). "
            "Gehoert der Name wirklich zu den bewusst belassenen (Tabellen, Aktionsarten, Geheimnis-Label, Server-Ordner), "
            "gehoert er mit Begruendung und Dateiliste in KEPT_SHIELD in scripts/check_legacy_names.py."
        )
    if docker_findings:
        print("Die alte Kennung des Docker-Moduls (`service-matrix`) ist (wieder) im Code:\n")
        for item in docker_findings:
            print(f"  {item}")
        print(
            f"\n{len(docker_findings)} Fund(e). Das Modul heißt `docker` (Ordner `extensions/docker`, Paket `nodvard_deck_ext_docker`). "
            "Alte Adressen gehören nur in Alias-Tests (Dateiname mit \"legacy\")."
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
