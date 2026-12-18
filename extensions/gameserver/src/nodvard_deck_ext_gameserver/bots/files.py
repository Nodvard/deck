"""Dateien der Bots im Dateimanager: je Server eine Quelle, jeder Pfad wird direkt vor dem Zugriff auf dem Server geprüft."""
from __future__ import annotations

import contextlib
import heapq
import json
import logging
import re
import secrets
import stat as statmod
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

from fastapi import HTTPException
from nodvard_sdk import FileEntry, FileSourceCaps, Page, SourceInfo

from . import commands
from .host import HostProblem, check_host, tag_of
from .store import BotStore

log = logging.getLogger(__name__)

SOURCE_PREFIX = "gs-bots:"
AREAS = ("code", "data")
LOCKED_NAMES = frozenset({".env", "bot.json"})
MAX_PATH = 4096
MAX_NAME = 255
MAX_DEPTH = 32
MAX_ENTRIES = 2000
MAX_READ_BYTES = 256 * 1024 * 1024
MAX_WRITE_BYTES = 64 * 1024 * 1024
MAX_TREE_ENTRIES = 5000
_CHUNK = 65536
_SFTP_NO_SUCH_FILE = 2
_SFTP_PERMISSION_DENIED = 3
_SAME_KEYS = ("size", "mtime", "permissions", "uid", "gid")
_MACHINE_ID = re.compile(r"[0-9a-f]{32}")

LOCKED = "Diese Datei verwaltet Deck selbst. Im Dateimanager ist sie gesperrt."
DATA_READ_ONLY = "Den Ordner „data“ füllt der Bot selbst. Hier lässt er sich nur ansehen und herunterladen."
ONLY_IN_CODE = "Ändern lässt sich nur, was im Ordner „code“ eines Bots liegt."
EXISTS = "Unter diesem Namen gibt es hier schon etwas."
CHANGED = "Der Ordner hat sich während des Zugriffs verändert. Versuch es noch einmal."
KEPT = (
    "Der Ordner hat sich während des Zugriffs verändert. Deck hat den Eintrag zur Sicherheit im Ordner des Bots neben "
    "„code“ abgelegt (Name beginnt mit „.deck-trash-“). Sieh dort auf dem Server nach."
)
RESTART_NOTICE = "Der Bot übernimmt die Änderung erst nach einem Neustart (Seite „Bots“)."


def _refused(status: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status, detail=detail)


@dataclass(frozen=True)
class Location:
    """Ein geprüfter Pfad der Quelle: Wurzel, Bot, oder ein Ziel unter `code/` bzw. `data/` eines Bots."""

    bot: str | None = None
    area: str | None = None
    rest: tuple[str, ...] = ()


def _bad_name(part: str) -> bool:
    try:
        encoded = part.encode()
    except UnicodeEncodeError:
        return True
    return len(encoded) > MAX_NAME or any(ord(char) < 32 or ord(char) == 127 for char in part)


def locate(path: PurePosixPath | str) -> Location:
    """Zerlegt den Pfad und lehnt alles ab, was aus dem Ordner eines Bots hinaus oder auf gesperrte Namen zeigt."""
    text = str(path)
    if len(text) > MAX_PATH:
        raise _refused(400, "Dieser Pfad ist ungültig.")
    parts = [part for part in text.split("/") if part and part != "."]
    if ".." in parts:
        raise _refused(400, "Pfade mit „..“ gehen hier nicht.")
    if any(_bad_name(part) for part in parts):
        raise _refused(400, "Dieser Pfad ist ungültig.")
    if not parts:
        return Location()
    bot, tail = parts[0], parts[1:]
    if not commands.NAME_RE.fullmatch(bot):
        raise FileNotFoundError
    if not tail:
        return Location(bot)
    area, rest = tail[0], tuple(tail[1:])
    if area in LOCKED_NAMES or any(part in LOCKED_NAMES for part in rest):
        raise _refused(403, LOCKED)
    if area not in AREAS:
        raise FileNotFoundError
    if area == "code" and rest[:1] == ("node_modules",):
        raise _refused(403, "Diesen Ordner füllt der Bot beim Start selbst. Im Dateimanager ist er gesperrt.")
    if len(rest) > MAX_DEPTH:
        raise _refused(400, "Dieser Pfad ist zu tief verschachtelt.")
    return Location(bot, area, rest)


def writable(path: PurePosixPath | str) -> Location:
    """Wie `locate`, aber nur für Ziele unterhalb von `code/`; `data/` und die Ordner der Bots selbst bleiben zu."""
    location = locate(path)
    if location.area != "code" or not location.rest:
        raise _refused(403, DATA_READ_ONLY if location.area == "data" else ONLY_IN_CODE)
    return location


def _visible(location: Location, name: str, mode: int | None) -> bool:
    if mode is None or not (statmod.S_ISDIR(mode) or statmod.S_ISREG(mode)):
        return False
    if name in (".", "..") or name in LOCKED_NAMES or _bad_name(name):
        return False
    return not (location.area == "code" and not location.rest and name == "node_modules")


def _entry(path: PurePosixPath, attrs: Any) -> FileEntry:
    is_dir = statmod.S_ISDIR(attrs.permissions)
    mtime = getattr(attrs, "mtime", None)
    return FileEntry(
        name=path.name, path=str(path), is_dir=is_dir, size=None if is_dir else attrs.size,
        modified_at=datetime.fromtimestamp(mtime, tz=UTC) if mtime is not None else None,
    )


def _folder(path: str, name: str) -> FileEntry:
    return FileEntry(name=name, path=path, is_dir=True)


def _same(first: Any, second: Any) -> bool:
    return all(getattr(first, key, None) == getattr(second, key, None) for key in _SAME_KEYS)


async def _expected(sftp: Any, base: str, location: Location) -> str:
    """Wo der Pfad ohne Verknüpfungen auf dem Server liegen muss."""
    parts = (location.bot, location.area, *location.rest)
    return f"{str(await sftp.realpath(base)).rstrip('/')}/{'/'.join(part for part in parts if part)}"


async def resolve(sftp: Any, base: str, location: Location) -> tuple[str, Any]:
    """Geht den Pfad Stück für Stück mit `lstat` ab; Verknüpfungen und Sonderdateien werden abgelehnt."""
    parts = (location.bot, location.area, *location.rest)
    current, attrs = base, None
    for index, part in enumerate(parts):
        current = f"{current}/{part}"
        attrs = await sftp.lstat(current)
        mode = attrs.permissions
        if mode is None or statmod.S_ISLNK(mode):
            raise _refused(403, "Verknüpfungen öffnet Deck in den Ordnern der Bots nicht.")
        if not (statmod.S_ISDIR(mode) or statmod.S_ISREG(mode)):
            raise _refused(403, "Das ist keine gewöhnliche Datei. Deck öffnet sie nicht.")
    if str(await sftp.realpath(current)) != await _expected(sftp, base, location):
        raise _refused(403, "Dieser Pfad liegt nicht im Ordner des Bots.")
    return current, attrs


async def _parent(sftp: Any, base: str, location: Location) -> str:
    """Geprüfter Ordner, in dem das Ziel liegt oder entstehen soll."""
    real, attrs = await resolve(sftp, base, replace(location, rest=location.rest[:-1]))
    if not statmod.S_ISDIR(attrs.permissions):
        raise _refused(400, "Das ist kein Ordner.")
    return real


async def _lstat(sftp: Any, path: str) -> Any | None:
    try:
        return await sftp.lstat(path)
    except Exception as exc:
        if getattr(exc, "code", None) == _SFTP_NO_SUCH_FILE:
            return None
        raise


async def _machine_id(sftp: Any) -> str | None:
    """`/etc/machine-id` wie bei der SSH-Quelle, damit der Kern beide Quellen desselben Rechners vergleichen kann."""
    try:
        async with sftp.open("/etc/machine-id", "rb") as handle:
            data = await handle.read(64)
    except Exception:  # noqa: BLE001 - ohne Kennung entscheidet der Kern über die Dateiwerte
        return None
    value = bytes(data).strip().decode("ascii", "replace")
    return value if _MACHINE_ID.fullmatch(value) else None


class _TooMany(Exception):
    pass


class BotFilePage(Page):
    items: list[FileEntry]
    total: int


async def _scan(sftp: Any, folder: bytes, limit: int) -> list[Any]:
    """Liest einen Ordner mit Namen als Bytes und bricht ab, sobald er mehr als `limit` Einträge hat."""
    names = []
    async for name in sftp.scandir(folder):
        if name.filename in (b".", b".."):
            continue
        if len(names) >= limit:
            raise _TooMany
        names.append(name)
    return names


async def _same_folder(sftp: Any, folder: bytes, expected: bytes) -> None:
    """Der Ordner liegt noch, wo er hingehört; steht auf dem Weg eine Verknüpfung, wurde er getauscht."""
    if await sftp.realpath(folder) != expected:
        raise _refused(409, CHANGED)


async def _take_out(sftp: Any, base: str, location: Location, real: str, attrs: Any) -> str:
    """Legt den geprüften Eintrag neben `code/` ab, wohin der Container nicht kommt, und prüft, dass es derselbe ist."""
    # Zwischen Prüfung und Umbenennen kann der Bot einen Ordner auf dem Weg gegen eine Verknüpfung tauschen; dann käme
    # hier etwas von außerhalb an. Es bleibt liegen, statt über denselben Weg zurück in `code/` zu wandern.
    trash = f"{base}/{location.bot}/.deck-trash-{secrets.token_hex(8)}"
    await sftp.rename(real, trash)
    if not _same(await sftp.lstat(trash), attrs):
        log.warning("gameserver_bot_trash_left bot=%s", location.bot)
        raise _refused(409, KEPT)
    return trash


async def _remove_tree(sftp: Any, base: str, location: Location, real: str, attrs: Any) -> None:
    """Löscht einen Ordner samt Inhalt: erst aus `code/` herausnehmen, dann zählen und prüfen, dann von unten nach oben entfernen."""
    text = await _take_out(sftp, base, location, real, attrs)
    trash = text.encode()
    root = f"{str(await sftp.realpath(base)).rstrip('/')}/{location.bot}/{PurePosixPath(text).name}".encode()
    try:
        folders, total, pending = [(b"", [])], 1, [(b"", 0)]
        while pending:
            rel, depth = pending.pop()
            await _same_folder(sftp, trash + rel, root + rel)
            try:
                names = await _scan(sftp, trash + rel, MAX_TREE_ENTRIES - total)
            except _TooMany:
                names = None
            if names is None or (names and depth >= MAX_DEPTH):
                raise _refused(413, "Dieser Ordner ist zu groß, um ihn in einem Schritt zu löschen. Lösche zuerst seine Unterordner.")
            total += len(names)
            files = next(found for found_rel, found in folders if found_rel == rel)
            for entry in names:
                if entry.filename.decode(errors="replace") in LOCKED_NAMES:
                    raise _refused(403, "In diesem Ordner liegt eine Datei, die Deck selbst verwaltet. Er lässt sich nicht löschen.")
                child, mode = rel + b"/" + entry.filename, entry.attrs.permissions
                # Eine Verknüpfung wird nur selbst entfernt, ihrem Ziel folgt Deck nicht.
                if mode is not None and statmod.S_ISDIR(mode):
                    folders.append((child, []))
                    pending.append((child, depth + 1))
                else:
                    files.append(child)
    except BaseException:
        try:
            await sftp.rename(trash, real)
        except Exception:  # noqa: BLE001 - der Ordner bleibt dann neben `code/` liegen, gelöscht ist nichts
            log.warning("gameserver_bot_trash_left bot=%s", location.bot)
        raise
    for rel, files in reversed(folders):
        await _same_folder(sftp, trash + rel, root + rel)
        for path in files:
            await sftp.remove(trash + path)
        await sftp.rmdir(trash + rel)


class BotFileSource:
    """`FileSource` für die Bots eines Servers; sichtbar sind nur `code/` und `data/` der bekannten Bots."""

    def __init__(self, ctx: Any, store: BotStore, host_id: str, *, label: str) -> None:
        self.source_id = f"{SOURCE_PREFIX}{host_id}"
        self.host_id = host_id
        # Pfade wie `/eins/code` gibt es nur hier, nicht auf dem Server.
        self.host_paths = False
        self.label = label
        self.icon = "bot"
        self.caps = FileSourceCaps(write=True, rename=True, remove=True, mkdir=True, range_read=True)
        # SFTP läuft mit dem Zugang des Servers, darum dasselbe Recht wie für Befehle dort.
        self.required_permission = "hosts.execute"
        self._ctx = ctx
        self._store = store

    async def _state(self) -> tuple[Any, str, list[str]]:
        host = await self._ctx.hosts.get(self.host_id)
        if host is None:
            raise _refused(404, "Diesen Server gibt es nicht mehr.")
        try:
            check_host(host, tag_of(await self._ctx.settings.get()))
        except HostProblem as exc:
            raise _refused(403, str(exc)) from None
        base = await self._store.base_dir(self.host_id)
        if base is None or commands.base_problem(base):
            raise _refused(409, "Der Ordner für Bots ist auf diesem Server nicht eingerichtet.")
        return host, base.rstrip("/"), await bots_of(self._store, self.host_id)

    @asynccontextmanager
    async def _open(self, location: Location) -> Any:
        """SFTP-Sitzung für einen Bot dieses Servers; Fehler des Servers werden zu festen Sätzen."""
        host, base, bots = await self._state()
        if location.bot not in bots:
            raise FileNotFoundError
        try:
            async with self._ctx.exec.sftp(host) as sftp:
                yield sftp, base
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code == _SFTP_NO_SUCH_FILE:
                raise FileNotFoundError from None
            if code == _SFTP_PERMISSION_DENIED:
                raise _refused(403, "Der Zugang des Servers darf das nicht.") from None
            raise

    async def stat(self, path: PurePosixPath) -> FileEntry:
        location = locate(path)
        if location.area is None:
            _, _, bots = await self._state()
            if location.bot is None:
                return _folder("/", self.label)
            if location.bot not in bots:
                raise FileNotFoundError
            return _folder(f"/{location.bot}", location.bot)
        async with self._open(location) as (sftp, base):
            _, attrs = await resolve(sftp, base, location)
            return _entry(_virtual(location), attrs)

    async def list_dir(self, path: PurePosixPath, *, cursor: str | None = None) -> Page[FileEntry]:
        return await self._list_dir(path, cursor=cursor)

    @property
    def list_page_size(self) -> int:
        return MAX_ENTRIES

    async def list_dir_snapshot(self, path: PurePosixPath, *, limit: int) -> Page[FileEntry]:
        return await self._list_dir(path, cursor=None, limit=limit)

    async def _list_dir(self, path: PurePosixPath, *, cursor: str | None, limit: int | None = None) -> Page[FileEntry]:
        location = locate(path)
        if location.area is None:
            _, _, bots = await self._state()
            if location.bot is None:
                return Page(items=[_folder(f"/{name}", name) for name in bots])
            if location.bot not in bots:
                raise FileNotFoundError
            return Page(items=[_folder(f"/{location.bot}/{area}", area) for area in AREAS])
        async with self._open(location) as (sftp, base):
            real, attrs = await resolve(sftp, base, location)
            if not statmod.S_ISDIR(attrs.permissions):
                raise _refused(400, "Das ist kein Ordner.")
            after = None
            if cursor is not None:
                try:
                    folder, is_file, filename = json.loads(cursor)
                    if folder != str(path) or type(is_file) is not bool or not isinstance(filename, str):
                        raise ValueError
                    after = (is_file, filename)
                except (ValueError, TypeError):
                    raise _refused(400, "Ungültige Fortsetzung für diesen Ordner.") from None
            parent = _virtual(location)
            total = 0
            page_size = MAX_ENTRIES if limit is None else limit
            pending = []
            async for name in sftp.scandir(real.encode()):
                filename = name.filename.decode(errors="surrogateescape")
                if not _visible(location, filename, name.attrs.permissions):
                    continue
                total += 1
                if limit is not None and total > limit:
                    raise _refused(413, f"Dieser Ordner hat mehr als {limit} Einträge.")
                key = (not statmod.S_ISDIR(name.attrs.permissions), filename)
                if after is not None and key <= after:
                    continue
                pending.append((key, name.attrs))
                if len(pending) >= 2 * (page_size + 1):
                    pending = heapq.nsmallest(page_size + 1, pending, key=lambda item: item[0])
            pending = heapq.nsmallest(page_size + 1, pending, key=lambda item: item[0])
            # Gelesen wurde über den Pfad; zeigt er inzwischen woanders hin, könnten die Namen von dort stammen.
            await resolve(sftp, base, location)
            more = len(pending) > page_size
            items = [_entry(parent / key[1], attrs) for key, attrs in pending[:page_size]]
            next_cursor = json.dumps([str(path), *pending[page_size - 1][0]]) if more else None
            return BotFilePage(items=items, next_cursor=next_cursor, total=total)

    async def open_read(self, path: PurePosixPath, *, offset: int = 0):
        location = locate(path)
        if location.area is None:
            raise _refused(400, "Das ist ein Ordner.")
        async with self._open(location) as (sftp, base):
            real, attrs = await resolve(sftp, base, location)
            if not statmod.S_ISREG(attrs.permissions):
                raise _refused(400, "Das ist ein Ordner.")
            too_big = _refused(413, f"Die Datei ist größer als {MAX_READ_BYTES // (1024 * 1024)} MB. Deck lädt sie nicht.")
            async with sftp.open(real, "rb") as handle:
                # Was wirklich geöffnet wurde, zählt: Zwischen Prüfung und Öffnen kann der Bot die Datei tauschen.
                opened = await handle.stat()
                if opened.permissions is None or not statmod.S_ISREG(opened.permissions):
                    raise _refused(403, "Das ist keine gewöhnliche Datei. Deck öffnet sie nicht.")
                if (opened.size or 0) > MAX_READ_BYTES:
                    raise too_big
                _, again = await resolve(sftp, base, location)
                if not _same(opened, again):
                    raise _refused(409, CHANGED)
                sent = max(0, offset)
                if sent:
                    await handle.seek(sent)
                while sent < MAX_READ_BYTES:
                    chunk = await handle.read(min(_CHUNK, MAX_READ_BYTES - sent))
                    if not chunk:
                        return
                    sent += len(chunk)
                    yield chunk

    async def file_identity(self, path: PurePosixPath) -> dict[str, Any] | None:
        """Aufgelöster Pfad und Werte der Datei auf dem Server, damit der Kern sie unter der SSH-Quelle wiedererkennt."""
        try:
            location = locate(path)
            if location.area is None:
                return None
            async with self._open(location) as (sftp, base):
                real, attrs = await resolve(sftp, base, location)
                return {
                    "path": str(await sftp.realpath(real)), "size": attrs.size, "mtime": getattr(attrs, "mtime", None),
                    "uid": getattr(attrs, "uid", None), "gid": getattr(attrs, "gid", None), "mode": attrs.permissions,
                    "machine": await _machine_id(sftp),
                }
        except Exception:  # noqa: BLE001 - nicht prüfbar heißt nicht „gleich“
            return None

    async def _record(self, action: str, location: Location, **extra: str) -> None:
        try:
            await self._ctx.audit.log(
                action=action, outcome="success", target_type="host", target_id=self.host_id,
                detail={"bot": location.bot, "path": str(_virtual(location)), **extra},
            )
        except Exception:  # noqa: BLE001 - die Änderung ist geschehen, ein Fehler beim Protokollieren macht sie nicht rückgängig
            log.warning("gameserver_bot_audit_failed bot=%s", location.bot)

    async def open_write(self, path: PurePosixPath, stream: Any, *, size: int | None = None) -> FileEntry:
        """Schreibt neben das Ziel und ersetzt es erst, wenn alles angekommen ist."""
        location = writable(path)
        too_big = _refused(413, f"Die Datei ist größer als {MAX_WRITE_BYTES // (1024 * 1024)} MB. Deck speichert sie hier nicht.")
        if size is not None and size > MAX_WRITE_BYTES:
            raise too_big
        async with self._open(location) as (sftp, base):
            folder = await _parent(sftp, base, location)
            target = f"{folder}/{location.rest[-1]}"
            old = await _lstat(sftp, target)
            if old is not None and (old.permissions is None or not statmod.S_ISREG(old.permissions)):
                raise _refused(403, "Hier liegt keine gewöhnliche Datei. Deck überschreibt sie nicht.")
            tmp, created = f"{folder}/.deck-{secrets.token_hex(8)}.tmp", False
            try:
                # „x“ legt nur an: Liegt unter dem Namen schon etwas, auch eine Verknüpfung, scheitert das Öffnen.
                async with sftp.open(tmp, "xb") as handle:
                    created, written = True, 0
                    # Bis zum Ersetzen liest nur der Zugang selbst mit, die alte Datei kann enger gefasst sein.
                    await handle.chmod(0o600)
                    async for chunk in stream:
                        written += len(chunk)
                        if written > MAX_WRITE_BYTES:
                            raise too_big
                        await handle.write(chunk)
                    await handle.chmod(statmod.S_IMODE(old.permissions) & 0o777 if old is not None else 0o644)
                # Das Hochladen kann dauern; liegt der Ordner inzwischen woanders, wird nichts ersetzt.
                if await _parent(sftp, base, location) != folder:
                    raise _refused(409, CHANGED)
                await sftp.posix_rename(tmp, target)
            except BaseException:
                if created:
                    with contextlib.suppress(Exception):
                        await sftp.remove(tmp)
                raise
            entry = _entry(_virtual(location), await sftp.lstat(target))
        await self._record("gameserver.bot_file_change" if old is not None else "gameserver.bot_file_create", location)
        return entry.model_copy(update={"metadata": {"notice": RESTART_NOTICE}})

    async def free_bytes(self, path: PurePosixPath) -> int | None:
        location = writable(path)
        async with self._open(location) as (sftp, base):
            vfs = await sftp.statvfs(await _parent(sftp, base, location))
        block = getattr(vfs, "frsize", 0) or getattr(vfs, "bsize", 0)
        available = getattr(vfs, "bavail", None)
        return available * block if isinstance(available, int) and block else None

    async def mkdir(self, path: PurePosixPath) -> FileEntry:
        location = writable(path)
        async with self._open(location) as (sftp, base):
            target = f"{await _parent(sftp, base, location)}/{location.rest[-1]}"
            if await _lstat(sftp, target) is not None:
                raise _refused(409, EXISTS)
            await sftp.mkdir(target)
            if str(await sftp.realpath(target)) != await _expected(sftp, base, location):
                log.warning("gameserver_bot_mkdir_elsewhere bot=%s", location.bot)
                raise _refused(409, CHANGED)
            entry = _entry(_virtual(location), await sftp.lstat(target))
        await self._record("gameserver.bot_file_create", location)
        return entry

    async def remove(self, path: PurePosixPath, *, recursive: bool = False) -> None:
        location = writable(path)
        async with self._open(location) as (sftp, base):
            real, attrs = await resolve(sftp, base, location)
            if statmod.S_ISREG(attrs.permissions):
                await sftp.remove(await _take_out(sftp, base, location, real, attrs))
            elif recursive:
                await _remove_tree(sftp, base, location, real, attrs)
            else:
                try:
                    await _scan(sftp, real.encode(), 0)
                except _TooMany:
                    raise _refused(409, "Der Ordner ist nicht leer.") from None
                trash = await _take_out(sftp, base, location, real, attrs)
                try:
                    await sftp.rmdir(trash)
                except Exception:  # noqa: BLE001 - etwa ein Eintrag, der nach der Prüfung dazukam
                    with contextlib.suppress(Exception):
                        await sftp.rename(trash, real)
                    raise _refused(409, "Der Ordner ist nicht leer.") from None
        await self._record("gameserver.bot_file_delete", location)

    async def rename(self, src: PurePosixPath, dst: PurePosixPath) -> FileEntry:
        source, target = writable(src), writable(dst)
        if source.bot != target.bot:
            raise _refused(403, "Verschieben geht nur innerhalb des Ordners „code“ eines Bots.")
        if target.rest[:len(source.rest)] == source.rest:
            raise _refused(400, "Ein Ordner lässt sich nicht in sich selbst verschieben.")
        async with self._open(source) as (sftp, base):
            real, attrs = await resolve(sftp, base, source)
            new = f"{await _parent(sftp, base, target)}/{target.rest[-1]}"
            if await _lstat(sftp, new) is not None:
                raise _refused(409, EXISTS)
            moving = await _take_out(sftp, base, source, real, attrs)
            try:
                new = f"{await _parent(sftp, base, target)}/{target.rest[-1]}"
                await sftp.rename(moving, new)
            except BaseException as exc:
                with contextlib.suppress(Exception):
                    await sftp.rename(moving, real)
                if isinstance(exc, Exception) and not isinstance(exc, HTTPException) and await _lstat(sftp, new) is not None:
                    raise _refused(409, EXISTS) from None
                raise
            if str(await sftp.realpath(new)) != await _expected(sftp, base, target):
                # Zurück neben `code/`, nicht über den getauschten Weg an den alten Platz.
                with contextlib.suppress(Exception):
                    await sftp.rename(new, moving)
                log.warning("gameserver_bot_trash_left bot=%s", source.bot)
                raise _refused(409, KEPT)
            entry = _entry(_virtual(target), await sftp.lstat(new))
        await self._record("gameserver.bot_file_rename", source, to=str(_virtual(target)))
        return entry

    async def search(self, query: str, *, root: PurePosixPath):
        return
        yield

    async def info(self) -> SourceInfo:
        try:
            _, _, bots = await self._state()
        except HTTPException as exc:
            return SourceInfo(healthy=False, message=str(exc.detail))
        return SourceInfo(details={"bots": len(bots)})


def _virtual(location: Location) -> PurePosixPath:
    return PurePosixPath("/", *(part for part in (location.bot, location.area, *location.rest) if part))


async def bots_of(store: BotStore, host_id: str) -> list[str]:
    """Namen der Bots, die auf genau diesem Server eingetragen sind."""
    return sorted(
        name for name, entry in (await store.bots()).items()
        if isinstance(entry, dict) and entry.get("host_id") == host_id and entry.get("name") == name
        and commands.NAME_RE.fullmatch(name)
    )


class BotFiles:
    """`FileSourceProvider`: je Bot-Server mit mindestens einem Bot eine Quelle."""

    def __init__(self, ctx: Any, store: BotStore) -> None:
        self._ctx = ctx
        self._store = store

    async def file_sources(self) -> list[BotFileSource]:
        tag = tag_of(await self._ctx.settings.get())
        host_ids = sorted({
            entry["host_id"] for entry in (await self._store.bots()).values()
            if isinstance(entry, dict) and isinstance(entry.get("host_id"), str)
        })
        sources = []
        for host_id in host_ids:
            host = await self._ctx.hosts.get(host_id)
            if host is None or not await bots_of(self._store, host_id):
                continue
            try:
                check_host(host, tag)
            except HostProblem:
                continue
            sources.append(BotFileSource(self._ctx, self._store, host_id, label=f"Bots auf {host.name}"))
        return sources
