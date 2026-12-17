"""Der Kanal zwischen Dashboard und Helfer.

Ein Volume, im Helfer unter `/channel`, im Dashboard unter `/app/updater`::

    /channel/            root 0755   Wurzel: gehört root, für Gruppe/Welt nicht beschreibbar (sonst channel_unsafe)
      status.json        root 0644   schreibt nur der Helfer (atomar, Zufallsname + O_CREAT|O_EXCL|O_NOFOLLOW)
      requests/          root 1777   legt der Helfer an (sticky: das Dashboard kann anlegen, aber nichts ersetzen)
        <uuid4>.json     1000 0644   Anforderungen des Dashboards (höchstens 4096 Byte)

Das Dashboard gilt als nicht vertrauenswürdig. Darum:

* **Wurzel und `requests/` werden über Deskriptoren angesprochen** (`O_DIRECTORY|O_NOFOLLOW`, danach nur noch
  `dir_fd`). `O_NOFOLLOW` wirkt nur auf die letzte Pfadkomponente -- deshalb nie ein Pfad wie
  `/channel/requests/x.json`, sondern immer `openat` relativ zum geprüften Ordner.
* **`requests/` muss bleiben, was es beim Start war:** `(st_dev, st_ino)` wird bei jeder Runde mit dem Startwert
  verglichen (ein ausgetauschter Ordner -> `channel_unsafe`).
* **Je Runde höchstens 1000 Dateien ansehen und 32 Anforderungen bearbeiten** -- ein voller Ordner hält den
  Helfer nicht auf. **Ordner zählen dabei nicht** (sie werden schon beim Durchlesen an `d_type` erkannt) und
  verdrängen so nie eine echte Anforderung; für das reine Durchlesen gilt eine eigene, hohe Obergrenze
  (`MAX_READ`). `handled` zählt erst, wenn wirklich gelesen oder gelöscht wurde.
* **Ordner in `requests/`:** das Dashboard legt dort nie welche an. Leere Ordner entfernt der Helfer mit
  `rmdir` (nur dieser eine Name, nie rekursiv -- in einem Baum, den das Dashboard kontrolliert, wäre das
  ein Wettlauf um Symlinks). Bleiben welche stehen (nicht leer), meldet `Poll.directories` sie, und der
  Status zeigt den festen Code `channel_cluttered`. **Je Runde höchstens `MAX_RMDIR` `rmdir`-Versuche**
  (jeder ist ein Systemaufruf, und ein Angreifer kann viele volle Ordner anlegen); der Rest wird ohne Aufruf
  als "übrig" gezählt, `directories` und `cluttered` stimmen also trotzdem, und leere Ordner verschwinden
  über mehrere Runden. Mehr als `MAX_READ` Einträge je Runde werden nicht durchgelesen; wer den Ordner so
  füllt, bekommt `channel_cluttered` und von Hand aufzuräumen.
* **Anforderungen lesen:** nur Namen `<uuid4>.json`; erst `lstat` (nur reguläre Dateien werden überhaupt
  geöffnet), dann `openat(O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC|O_NOCTTY)` und `fstat` am Deskriptor:
  reguläre Datei, dieselbe wie beim `lstat`, genau ein Link, höchstens 4096 Byte; gelesen werden höchstens
  4097 Byte. Ein FIFO blockiert so nie (sonst fiele auch der automatische Rückweg aus), ein Symlink oder
  Hardlink auf eine fremde Datei wird nie gelesen.
* **Nie in Anforderungen schreiben.** Erledigtes und Fremdes (außer Ordnern, siehe oben) wird per `unlinkat` gelöscht.
  Halb geschriebene Anforderungen des Dashboards (`.<uuid4>.tmp`) bleiben 10 Minuten liegen.
* **Status:** nur feste Codes, strenges Schema (`validate_status`), höchstens 16 KiB, atomar geschrieben.

Ist die Wurzel unsicher, bleibt der Deskriptor trotzdem offen: `write_status()` kann dann noch `channel_unsafe`
melden (neue Datei mit `O_EXCL|O_NOFOLLOW`, `rename` ersetzt nur den Eintrag), `poll()` verweigert aber jede
Anforderung.

Für Tests ohne root nimmt der Konstruktor die erwartete uid (`expected_uid`, Vorgabe 0). Nie aus der Umgebung.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import time
from dataclasses import dataclass
from typing import Any, Self

from . import policy
from .policy import Refusal
from .state import (
    DIR_FLAGS,
    ReadFailed,
    UnsafeFile,
    read_regular,
    remove_stale_tmp,
    write_atomic,
)

REQUESTS_DIR = "requests"
STATUS_NAME = "status.json"
REQUESTS_MODE = 0o1777
STATUS_MODE = 0o644
REQUEST_MODE = 0o644
"""Modus der Anforderungen des Dashboards (nur zur Abstimmung in `vectors/protocol.json`): root ohne
`CAP_DAC_OVERRIDE` kann eine `0600`-Datei von uid 1000 nicht lesen."""
MAX_SCAN = 1000
"""Höchstens so viele Dateien (keine Ordner) je Runde ansehen; der Rest bleibt für die nächste Runde liegen."""
MAX_HANDLE = 32
"""Höchstens so viele Anforderungen je Runde bearbeiten; der Rest bleibt für die nächste Runde liegen."""
MAX_READ = 20_000
"""Höchstens so viele Verzeichniseinträge (Ordner eingeschlossen) je Runde durchlesen. Ordner zählen nicht auf
`MAX_SCAN`/`MAX_HANDLE`; diese Grenze hält nur die Rundendauer beschränkt."""
MAX_RMDIR = MAX_SCAN
"""Höchstens so viele `rmdir`-Versuche je Runde. Ein voller Ordner lehnt `rmdir` ab, kostet aber trotzdem einen
Systemaufruf (rund 6 us): 100 000 davon dauerten 0,6 s je Runde. Was darüber liegt, bleibt für die nächste Runde
und zählt als stehen geblieben (`Poll.directories`)."""
TMP_GRACE_S = 600
"""So lange bleibt eine halb geschriebene Anforderung des Dashboards liegen (danach wäre sie ohnehin abgelaufen)."""

REQUEST_NAME_RE = re.compile(rf"({policy.UUID4_RE.pattern})\.json", re.ASCII)
DASHBOARD_TMP_RE = re.compile(rf"\.(?:{policy.UUID4_RE.pattern})\.tmp", re.ASCII)
_STATUS_TMP_RE = re.compile(r"\.status-[0-9a-f]{16}\.tmp", re.ASCII)


class ChannelUnsafe(Refusal):
    def __init__(self, detail: str | None = None) -> None:
        super().__init__(policy.CHANNEL_UNSAFE, detail)


@dataclass(frozen=True)
class Incoming:
    """Eine Anforderung aus `requests/`. Entweder `raw` (der Inhalt, höchstens 4096 Byte, noch ungeprüft --
    weiter mit `policy.parse_request(raw, now=..., file_id=id)`) oder `code` (`bad_request`, die Datei war
    keine lesbare reguläre Datei). `id` stammt aus dem Dateinamen."""

    id: str
    raw: bytes | None
    code: str | None = None


@dataclass(frozen=True)
class Poll:
    """Ergebnis einer Runde: die Anforderungen, wie viele Einträge angesehen bzw. gelöscht wurden (leere Ordner
    eingeschlossen) und wie viele Ordner stehen geblieben sind (`directories`: nicht leer, vom Dashboard in
    `requests/` angelegt; der Ablauf meldet dann `channel_cluttered` im Status)."""

    items: tuple[Incoming, ...]
    scanned: int
    removed: int
    directories: int = 0

    @property
    def cluttered(self) -> bool:
        """Es liegen Ordner in `requests/`, die der Helfer nicht entfernen konnte."""
        return self.directories > 0


class Channel:
    """Zugriff auf den Kanal. Erst `setup()`, dann je Runde `poll()`; `write_status()` jederzeit nach `setup()`
    (auch wenn es `ChannelUnsafe` geworfen hat, solange die Wurzel geöffnet werden konnte)."""

    def __init__(self, root: str | os.PathLike[str] = "/channel", *, expected_uid: int = 0) -> None:
        if type(expected_uid) is not int or expected_uid < 0:
            raise ValueError("expected_uid")
        self._root = os.fspath(root)
        self._uid = expected_uid
        self._root_fd: int | None = None
        self._requests_id: tuple[int, int] | None = None

    @property
    def ready(self) -> bool:
        """`setup()` war erfolgreich: Anforderungen dürfen gelesen werden."""
        return self._requests_id is not None

    # --- Einrichten ---------------------------------------------------------

    def setup(self) -> None:
        """Wurzel prüfen, `requests/` anlegen bzw. prüfen (1777, Besitzer), Startwert merken, Reste alter
        Status-Schreibvorgänge entfernen. Wirft `ChannelUnsafe`."""
        self.close()
        try:
            self._root_fd = os.open(self._root, DIR_FLAGS)
        except OSError:
            raise ChannelUnsafe("root_open") from None
        self._check_root()
        self._requests_id = self._setup_requests()
        with contextlib.suppress(OSError):
            remove_stale_tmp(self._root_fd, _STATUS_TMP_RE)

    def close(self) -> None:
        if self._root_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._root_fd)
        self._root_fd = None
        self._requests_id = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _check_root(self) -> None:
        assert self._root_fd is not None
        st = os.fstat(self._root_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise ChannelUnsafe("root_type")
        if st.st_uid != self._uid:
            raise ChannelUnsafe("root_owner")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ChannelUnsafe("root_mode")

    def _setup_requests(self) -> tuple[int, int]:
        assert self._root_fd is not None
        try:
            # Erst 0700 anlegen, dann am Deskriptor auf 1777: kein Moment, in dem ein ungeprüfter Ordner offen ist.
            os.mkdir(REQUESTS_DIR, 0o700, dir_fd=self._root_fd)
        except FileExistsError:
            pass
        except OSError:
            raise ChannelUnsafe("requests_create") from None
        dfd = self._open_requests(None)
        try:
            st = os.fstat(dfd)
            if stat.S_IMODE(st.st_mode) != REQUESTS_MODE:
                os.fchmod(dfd, REQUESTS_MODE)
                st = os.fstat(dfd)
                if stat.S_IMODE(st.st_mode) != REQUESTS_MODE:
                    raise ChannelUnsafe("requests_mode")
            return st.st_dev, st.st_ino
        except OSError:
            raise ChannelUnsafe("requests_mode") from None
        finally:
            os.close(dfd)

    def _open_requests(self, expected: tuple[int, int] | None) -> int:
        """`requests/` relativ zur Wurzel öffnen und am Deskriptor prüfen."""
        assert self._root_fd is not None
        try:
            dfd = os.open(REQUESTS_DIR, DIR_FLAGS, dir_fd=self._root_fd)
        except OSError:
            raise ChannelUnsafe("requests_open") from None
        try:
            st = os.fstat(dfd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != self._uid:
                raise ChannelUnsafe("requests_owner")
            if expected is not None:
                if (st.st_dev, st.st_ino) != expected:
                    raise ChannelUnsafe("requests_replaced")
                if stat.S_IMODE(st.st_mode) != REQUESTS_MODE:
                    raise ChannelUnsafe("requests_mode")
        except BaseException:
            os.close(dfd)
            raise
        return dfd

    # --- Anforderungen lesen ------------------------------------------------

    def poll(self, *, now: float | None = None) -> Poll:
        """Eine Runde: Ordner erkennen (leere entfernen, höchstens `MAX_RMDIR` Versuche), höchstens `MAX_SCAN`
        Dateien ansehen, höchstens `MAX_HANDLE` Anforderungen lesen (und löschen), Fremdes löschen. Wirft
        `ChannelUnsafe`, wenn Wurzel oder `requests/` nicht mehr stimmen; jeder Fehler an **einem** Eintrag betrifft
        nur diesen."""
        if not self.ready or self._root_fd is None:
            raise ChannelUnsafe("not_ready")
        now = time.time() if now is None else now
        self._check_root()
        dfd = self._open_requests(self._requests_id)
        try:
            names: list[str] = []
            folders: list[str] = []
            read = 0
            with os.scandir(dfd) as entries:
                for entry in entries:
                    read += 1
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)  # d_type, meist ohne eigenen Systemaufruf
                    except OSError:
                        is_dir = False
                    (folders if is_dir else names).append(entry.name)
                    if len(names) >= MAX_SCAN or read >= MAX_READ:
                        break
            items: list[Incoming] = []
            handled = removed = left = 0
            for tried, name in enumerate(folders):
                if tried >= MAX_RMDIR:
                    left += len(folders) - tried  # Budget der Runde verbraucht: ohne Systemaufruf als übrig gezählt
                    break
                try:
                    os.rmdir(name, dir_fd=dfd)  # `unlinkat(AT_REMOVEDIR)`: nur dieser Name, nur leer, nie rekursiv
                except FileNotFoundError:
                    pass
                except OSError:
                    left += 1  # nicht leer (oder sonst nicht entfernbar): bleibt stehen und wird gemeldet
                else:
                    removed += 1
            for name in names:
                match = REQUEST_NAME_RE.fullmatch(name)
                if match is None:
                    removed += self._remove_foreign(dfd, name, now)
                elif handled < MAX_HANDLE:
                    item = self._take(dfd, name, match[1])
                    if item is not None:  # nur was wirklich gelesen oder gelöscht wurde zählt
                        handled += 1
                        items.append(item)
            return Poll(items=tuple(items), scanned=len(names) + len(folders), removed=removed, directories=left)
        finally:
            os.close(dfd)

    def _take(self, dfd: int, name: str, request_id: str) -> Incoming | None:
        """Liest eine Anforderung und löscht sie. `None`, wenn sie verschwunden ist oder ein Ordner ist."""
        try:
            try:
                before = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                return None
            if stat.S_ISDIR(before.st_mode):
                return None  # kurz nach dem Durchlesen zu einem Ordner geworden: nicht gelesen, nicht gelöscht
            raw: bytes | None = None
            if stat.S_ISREG(before.st_mode):
                try:
                    raw = read_regular(dfd, name, max_bytes=policy.REQUEST_MAX_BYTES,
                                       identity=(before.st_dev, before.st_ino))
                except FileNotFoundError:
                    return None
                except (UnsafeFile, ReadFailed, OSError):
                    raw = None  # ungültig oder gerade nicht lesbar: `bad_request`, das Dashboard schickt neu
            _unlink(dfd, name)
        except Exception:  # noqa: BLE001 - ein Fehler an diesem Eintrag betrifft nur ihn
            _unlink(dfd, name)
            return Incoming(id=request_id, raw=None, code=policy.BAD_REQUEST)
        if raw is None:
            return Incoming(id=request_id, raw=None, code=policy.BAD_REQUEST)
        return Incoming(id=request_id, raw=raw)

    def _remove_foreign(self, dfd: int, name: str, now: float) -> int:
        try:
            st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        except OSError:
            return 0
        if stat.S_ISDIR(st.st_mode):
            return 0  # erst nach dem Durchlesen zu einem Ordner geworden: die nächste Runde räumt ihn auf
        if DASHBOARD_TMP_RE.fullmatch(name) and abs(now - st.st_mtime) <= TMP_GRACE_S:
            return 0  # das Dashboard schreibt gerade
        return _unlink(dfd, name)

    # --- Status schreiben ---------------------------------------------------

    def write_status(self, doc: dict[str, Any], *, durable: bool = True) -> None:
        """Schreibt `status.json` (0644) atomar. `doc` muss `validate_status` bestehen, sonst `ValueError` und
        nichts wird geschrieben. `durable=False` (ohne fsync) ist für den reinen Heartbeat gedacht."""
        if self._root_fd is None:
            raise ChannelUnsafe("not_open")
        write_atomic(self._root_fd, STATUS_NAME, encode_status(doc), mode=STATUS_MODE, tmp_prefix=".status-",
                     durable=durable)


def _unlink(dfd: int, name: str) -> int:
    try:
        os.unlink(name, dir_fd=dfd)
    except OSError:
        return 0
    return 1


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

STATUS_KEYS = (
    "proto", "helper_version", "request_versions", "seq", "heartbeat_at", "state", "ready", "reason", "target",
    "busy", "previous", "results",
)
OPTIONAL_STATUS_KEYS = ("request_options", "action_wait_until")
"""Diese Felder können im Status älterer Helfer fehlen."""
TARGET_KEYS = ("current_version", "floating_tag", "pinned")
BUSY_KEYS = ("id", "action", "step", "since")
PREVIOUS_KEYS = ("version", "until")
RESULT_KEYS = policy.RESULT_KEYS


def _keys(obj: object, keys: tuple[str, ...], where: str) -> dict[str, Any]:
    if not isinstance(obj, dict) or set(obj) != set(keys):
        raise ValueError(f"status: {where}")
    return obj


def _int(value: object, where: str) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"status: {where}")


def _check(ok: bool, where: str) -> None:
    if not ok:
        raise ValueError(f"status: {where}")


def validate_status(doc: object) -> None:
    """Strenges Schema von `status.json`; wirft `ValueError` mit dem Namen des Feldes.

    Jeder Text ist ein fester Code, eine Version, eine UUID4 oder ein bewegliches Tag -- Freitext (Fehler der
    Engine, Umgebung, Inhalte aus dem Kanal) kann so gar nicht in den Status gelangen.
    """
    optional = tuple(key for key in OPTIONAL_STATUS_KEYS if isinstance(doc, dict) and key in doc)
    doc = _keys(doc, STATUS_KEYS + optional, "Schluessel")
    _check(type(doc["proto"]) is int and doc["proto"] == policy.PROTOCOL, "proto")
    _check(policy.is_version(doc["helper_version"]), "helper_version")
    _check(doc["request_versions"] in (list(policy.request_versions(())), [1, 2], list(policy.REQUEST_VERSIONS))
           and all(type(v) is int for v in doc["request_versions"]), "request_versions")
    if "request_options" in doc:
        _check(doc["request_options"] == list(policy.REQUEST_OPTIONS), "request_options")
    if doc.get("action_wait_until") is not None:
        _int(doc["action_wait_until"], "action_wait_until")
    _int(doc["seq"], "seq")
    _int(doc["heartbeat_at"], "heartbeat_at")
    _check(isinstance(doc["state"], str) and doc["state"] in policy.STATES, "state")
    _check(isinstance(doc["ready"], bool), "ready")
    _check(doc["reason"] is None or policy.is_code(doc["reason"]), "reason")
    target = doc["target"]
    if target is not None:
        target = _keys(target, TARGET_KEYS, "target")
        _check(target["current_version"] is None or policy.is_version(target["current_version"]),
               "target.current_version")
        tag = target["floating_tag"]
        _check(tag is None or tag == "latest" or (isinstance(tag, str) and policy.MINOR_TAG_RE.fullmatch(tag)),
               "target.floating_tag")
        _check(isinstance(target["pinned"], bool), "target.pinned")
    busy = doc["busy"]
    if busy is not None:
        busy = _keys(busy, BUSY_KEYS, "busy")
        _check(policy.is_request_id(busy["id"]), "busy.id")
        _check(isinstance(busy["action"], str) and busy["action"] in policy.ACTIONS, "busy.action")
        _check(isinstance(busy["step"], str) and busy["step"] in policy.STEPS, "busy.step")
        _int(busy["since"], "busy.since")
    previous = doc["previous"]
    if previous is not None:
        previous = _keys(previous, PREVIOUS_KEYS, "previous")
        _check(policy.is_version(previous["version"]), "previous.version")
        _int(previous["until"], "previous.until")
    results = doc["results"]
    _check(isinstance(results, list) and len(results) <= policy.RESULTS_MAX, "results")
    for result in results:
        result = _keys(result, RESULT_KEYS, "results[]")
        _check(policy.is_request_id(result["id"]), "results[].id")
        _check(isinstance(result["action"], str) and result["action"] in policy.ACTIONS, "results[].action")
        _check(result["from"] is None or policy.is_version(result["from"]), "results[].from")
        _check(result["to"] is None or policy.is_version(result["to"]), "results[].to")
        _check(isinstance(result["outcome"], str) and result["outcome"] in policy.OUTCOMES, "results[].outcome")
        _check(result["code"] is None or policy.is_code(result["code"]), "results[].code")
        _int(result["finished_at"], "results[].finished_at")


def encode_status(doc: object) -> bytes:
    """Prüft und kodiert den Status (kompaktes ASCII-JSON, höchstens `policy.STATUS_MAX_BYTES`)."""
    validate_status(doc)
    data = policy.dumps(doc)
    if len(data) > policy.STATUS_MAX_BYTES:
        raise ValueError("status: zu gross")
    return data
