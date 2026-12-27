"""terminal-Erweiterung: Web-Terminal, Shell-Ausführung und SFTP-Dateizugriff.

Dünner Adapter über `ctx.exec` (den SSH-Layer des Kerns) für `ActionExecutor`, `TerminalTarget` und `FileSource`.
"""

from __future__ import annotations

import asyncio
import contextlib
import posixpath
import re
import secrets
import stat as statmod
import tempfile
import unicodedata
from collections import deque
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

import asyncssh
from nodvard_sdk import (
    ActionResult,
    ActionSpec,
    DryRunReport,
    ExtensionContext,
    FileEntry,
    FileSourceCaps,
    HealthReport,
    NodvardExtension,
    Page,
    Risk,
)
from nodvard_sdk.actions import ActionRequest
from nodvard_sdk.errors import FileSearchIncomplete, HostUnreachable


class _SshTerminalSession:
    """Erfüllt `nodvard_sdk.capabilities.TerminalSession` strukturell."""

    def __init__(self, process: Any, stack: AsyncExitStack) -> None:
        self._process = process
        self._stack = stack

    async def read(self):  # noqa: ANN201 - AsyncIterator[bytes], siehe Protokoll
        while True:
            data = await self._process.stdout.read(65536)
            if not data:
                return
            yield data

    async def write(self, data: bytes) -> None:
        self._process.stdin.write(data)
        await self._process.stdin.drain()

    async def resize(self, cols: int, rows: int) -> None:
        self._process.change_terminal_size(cols, rows)

    async def close(self) -> None:
        await self._stack.aclose()

    @property
    def exit_code(self) -> int | None:
        return self._process.exit_status


class _SshTerminalTarget:
    """Erfüllt `nodvard_sdk.capabilities.TerminalTarget`."""

    def __init__(self, ctx: ExtensionContext) -> None:
        self._ctx = ctx

    async def can_open(self, host) -> bool:  # noqa: ANN001 - nodvard_sdk.types.Host
        # Ein Host ohne SSH-Zugangsdaten wäre sonst ein Terminal-Ziel, das bei jedem echten Verbindungsversuch scheitert.
        # `host.has_credential` erlaubt den Vorab-Check, ohne den Wert der Zugangsdaten zu kennen.
        return host.has_credential

    async def open(self, host, *, user: str | None, cols: int, rows: int) -> _SshTerminalSession:  # noqa: ANN001
        stack = AsyncExitStack()
        process = await stack.enter_async_context(self._ctx.exec.open_shell(host, cols=cols, rows=rows))
        return _SshTerminalSession(process, stack)


# Die 60 s Vorgabe von `ctx.exec.run()` ließen `apt-get upgrade` oder `docker compose pull` scheitern, obwohl sie auf dem
# Server noch liefen (wie `SCRIPT_TIMEOUT_S` der Skripte).
SHELL_TIMEOUT_S = 15 * 60


class _ShellActionExecutor:
    """Erfüllt `nodvard_sdk.capabilities.ActionExecutor` für `shell.exec`.

    Läuft nur über den Kern, nachdem das Gate den Vorschlag genehmigt hat; Erweiterungen rufen es nie direkt auf."""

    action_types = frozenset({"shell.exec"})

    def __init__(self, ctx: ExtensionContext) -> None:
        self._ctx = ctx

    async def execute(self, req: ActionRequest) -> ActionResult:
        if not req.host_ref:
            return ActionResult(success=False, error="ActionRequest.host_ref fehlt.")
        host = await self._ctx.hosts.get(req.host_ref)
        if host is None:
            return ActionResult(success=False, error=f"Host '{req.host_ref}' nicht gefunden.")
        command = req.payload.get("command")
        if not command:
            return ActionResult(success=False, error="payload.command fehlt.")

        result = await self._ctx.exec.run(host, command, timeout_s=SHELL_TIMEOUT_S)
        return ActionResult(
            success=result.exit_code == 0,
            exit_code=result.exit_code,
            output=result.stdout,
            error=result.stderr or None,
            duration_ms=result.duration_ms,
        )

    async def dry_run(self, req: ActionRequest) -> DryRunReport | None:
        command = req.payload.get("command", "")
        return DryRunReport(would_change=True, summary=f"Würde ausführen: {command}")


_TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".log",
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c", ".h", ".cpp",
    ".sh", ".bash", ".ps1", ".sql", ".html", ".htm", ".css", ".xml", ".svg",
}
_BINARY_EXTENSIONS = {
    ".7z", ".avi", ".bmp", ".bz2", ".class", ".dll", ".doc", ".docx", ".exe", ".gif", ".gz",
    ".ico", ".jar", ".jpeg", ".jpg", ".mkv", ".mov", ".mp3", ".mp4", ".odt", ".ogg", ".pdf",
    ".png", ".ppt", ".pptx", ".pyc", ".so", ".tar", ".webm", ".webp", ".xls", ".xlsx", ".xz", ".zip",
}
_MAX_CONTENT_BYTES_PER_FILE = 64 * 1024
_MAX_CONTENT_READS = 200
_MAX_SEARCH_DIRS = 2_000
_MAX_SEARCH_ENTRIES = 200_000
_CONTENT_TIMEOUT_S = 5.0


def _mtime(attrs: Any) -> datetime | None:
    mtime = getattr(attrs, "mtime", None)
    return datetime.fromtimestamp(mtime, UTC) if mtime is not None else None


def _attrs_to_entry(path: PurePosixPath, attrs: Any) -> FileEntry:
    is_dir = bool(attrs.permissions and statmod.S_ISDIR(attrs.permissions))
    return FileEntry(
        name=path.name or str(path),
        path=str(path),
        is_dir=is_dir,
        size=None if is_dir else attrs.size,
        modified_at=_mtime(attrs),
        mime=None,
    )


def _is_symlink(attrs: Any) -> bool:
    return attrs.permissions is not None and statmod.S_ISLNK(attrs.permissions)


def _broken_link_entry(path: PurePosixPath, attrs: Any) -> FileEntry:
    """Toter Link oder Ziel nicht lesbar: als Datei ohne Größe zeigen."""
    return FileEntry(
        name=path.name, path=str(path), is_dir=False, size=None,
        modified_at=_mtime(attrs), metadata={"symlink": True, "broken": True},
    )


async def _entry_after_rename(sftp: Any, target: str, path: PurePosixPath) -> FileEntry:
    """Eintrag nach dem Umbenennen; bei einem toten Link zählt der Link selbst (`lstat()`)."""
    # `stat()` folgt Links und wirft bei einem toten Link SFTPNoSuchFile, obwohl die Aktion schon geklappt hat.
    try:
        attrs = await sftp.stat(target)
    except Exception:  # nur ein toter Link ist hier kein Fehler, alles andere wird weitergereicht
        link_attrs = await sftp.lstat(target)
        if not _is_symlink(link_attrs):
            raise
        return _broken_link_entry(path, link_attrs)
    return _attrs_to_entry(path, attrs)


_LOGIN_UNKNOWN = (
    " Mit welchem Konto Deck auf dem Server angemeldet ist, ließ sich nicht feststellen (Deck konnte dort keine kurze "
    "Probedatei anlegen), deshalb gilt nur root als vertraut."
)


_LOGIN_UNKNOWN_WINDOWS = " Mit welchem Konto Deck auf dem Server angemeldet ist, ließ sich nicht feststellen."


class _UntrustedLink(Exception):
    readable = True

    def __init__(self, login_known: bool = True, windows: bool = False) -> None:
        if windows:
            super().__init__(
                "Im Pfad liegt eine Verknüpfung, deren Besitzer sich auf diesem Windows-Server nicht als vertraut "
                "einstufen lässt. Deck folgt ihr nicht. Es wurde nichts geändert. Wähle den Pfad ohne die Verknüpfung."
                + ("" if login_known else _LOGIN_UNKNOWN_WINDOWS)
            )
            return
        super().__init__(
            "Im Pfad liegt eine Verknüpfung, die weder root noch dem Konto gehört, mit dem Deck auf dem Server "
            "angemeldet ist. Deck folgt ihr nicht. Es wurde nichts geändert. Wähle den Pfad ohne die Verknüpfung."
            + ("" if login_known else _LOGIN_UNKNOWN)
        )


class _LinkLoop(Exception):
    readable = True

    def __init__(self) -> None:
        super().__init__(
            "Eine Verknüpfung im Pfad führt im Kreis oder über zu viele Stufen. Es wurde nichts geändert. "
            "Wähle den Pfad ohne die Verknüpfung."
        )


class _UncheckableLink(Exception):
    readable = True

    def __init__(self) -> None:
        super().__init__(
            "Eine Verknüpfung im Pfad lässt sich nicht prüfen, weil der Server ihr Ziel nicht Schritt für Schritt anzeigt. "
            "Es wurde nichts geändert. Wähle den Pfad ohne die Verknüpfung."
        )


_WINDOWS_HINT = (
    " Ist das ein Windows-Server? Dann stell in den Einstellungen des Servers das Betriebssystem auf Windows."
)


class _SwappableFolder(Exception):
    readable = True

    def __init__(self, login_known: bool = True, windows: bool = False, drive_path: bool = False) -> None:
        if windows:
            super().__init__(
                "Der Eintrag oder ein Ordner im Pfad lässt sich auf diesem Windows-Server anhand von Besitzer und Rechten "
                "nicht als sicher einstufen. Es wurde nichts geändert. Prüfe Besitzer und Rechte des betroffenen Pfads."
                + ("" if login_known else _LOGIN_UNKNOWN_WINDOWS)
            )
            return
        super().__init__(
            "Ein fremdes Konto könnte den Eintrag oder einen Ordner im Pfad während der Änderung austauschen. "
            "Es wurde nichts geändert. Prüfe Besitzer und Rechte. Verbinde den Server bei Bedarf mit dem Konto, "
            "dem der betroffene Pfadteil gehört."
            + ("" if login_known else _LOGIN_UNKNOWN)
            + (_WINDOWS_HINT if drive_path else "")
        )


class _NotAFolder(Exception):
    readable = True

    def __init__(self) -> None:
        super().__init__("Ein Teil des Pfads ist kein Ordner. Es wurde nichts geändert.")


class _InvalidRenameSource(Exception):
    readable = True

    def __init__(self, reason: str) -> None:
        super().__init__(f"{reason} Gib den Namen der Datei oder des Ordners direkt an.")


_MAX_LINK_HOPS = 40
_RENAME_CHECK_TIMEOUT_S = 15.0
_PROBE_CLEANUP_TIMEOUT_S = 2.0

# Steht im Gang für ein abschließendes `/` oder `/.` im Linkziel: Der Teil davor muss ein vorhandener Ordner sein. Kein
# Dateiname kann so heißen.
_FOLDER_REQUIRED = "/."

_WRITABLE_FOR_OTHERS = statmod.S_IWGRP | statmod.S_IWOTH


# So viel vom Fehlertext des Servers erscheint in einer Meldung.
_MAX_REASON = 120


def _server_reason(text: str) -> str:
    """Der Fehlertext des Servers einzeilig, ohne Steuer- und Formatzeichen und gekürzt."""
    text = "".join(" " if unicodedata.category(ch).startswith(("C", "Z")) else ch for ch in text)
    text = " ".join(text.split()) or "ohne Angabe"
    return text if len(text) <= _MAX_REASON else text[: _MAX_REASON - 1] + "…"


class _UnreadablePath(Exception):
    readable = True

    def __init__(self, reason: str) -> None:
        super().__init__(
            f"Ein Teil des Pfads ließ sich auf dem Server nicht prüfen ({_server_reason(reason)}). "
            "Es wurde nichts geändert. Prüfe die Rechte des betroffenen Eintrags und seiner Ordner."
        )


async def _lstat_or_none(sftp: Any, path: str) -> Any | None:
    """Die Attribute von `path` ohne Links zu folgen, `None` nur, wenn es den Eintrag nicht gibt."""
    try:
        return await sftp.lstat(path)
    except asyncssh.SFTPNoSuchFile:
        return None
    except (asyncssh.SFTPNoConnection, asyncssh.SFTPConnectionLost):
        raise
    except asyncssh.SFTPError as exc:
        # Nicht lesbar heißt nicht „fehlt“: Der Rest des Pfads würde sonst ungeprüft angehängt.
        raise _UnreadablePath(exc.reason or str(exc) or type(exc).__name__) from exc


async def _discard_probe(sftp: Any, probe: str) -> None:
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(_PROBE_CLEANUP_TIMEOUT_S):
            await _discard(sftp, probe)


async def _discard_probe_folder(sftp: Any, folder: str) -> None:
    with contextlib.suppress(Exception):
        async with asyncio.timeout(_PROBE_CLEANUP_TIMEOUT_S):
            await sftp.rmdir(folder)


async def _make_probe_folder(sftp: Any, folder: str) -> None:
    request = asyncio.create_task(sftp.mkdir(folder, asyncssh.SFTPAttrs(permissions=0o700)))
    try:
        await asyncio.shield(request)
    except asyncio.CancelledError:
        # Der Server kann den Ordner bereits angelegt haben. Entfernt wird er erst nach bestätigter Anlage.
        with contextlib.suppress(Exception):
            async with asyncio.timeout(_PROBE_CLEANUP_TIMEOUT_S):
                await request
            await _discard_probe_folder(sftp, folder)
        raise


async def _probe_file_uid(sftp: Any, probe: str, *, private: bool) -> int | None:
    async def _open() -> Any:
        # asyncssh liefert für sftp.open einen Wrapper für async with, keine Coroutine; create_task braucht eine.
        return await sftp.open(probe, "xb")

    request = asyncio.create_task(_open())
    try:
        f = await asyncio.shield(request)
    except asyncio.CancelledError:
        try:
            async with asyncio.timeout(_PROBE_CLEANUP_TIMEOUT_S):
                f = await asyncio.shield(request)
        except Exception:
            request.cancel()
            if private:
                await _discard_probe(sftp, probe)
        else:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(_PROBE_CLEANUP_TIMEOUT_S):
                    async with f:
                        pass
            await _discard_probe(sftp, probe)
        raise
    except Exception:  # noqa: BLE001 - die Probe ließ sich nicht anlegen
        return None

    cleanup = AsyncExitStack()
    try:
        await cleanup.enter_async_context(f)
        attrs = await f.stat()
    except Exception:  # noqa: BLE001 - nicht lesbar heißt unbekannt
        attrs = None
    finally:
        # Auch nach einem Abbruch dürfen Schließen und Entfernen jeweils nur kurz warten.
        try:
            async with asyncio.timeout(_PROBE_CLEANUP_TIMEOUT_S):
                await cleanup.aclose()
        except TimeoutError:
            pass  # Frist abgelaufen, das Schließen wartet nicht länger
        except Exception:  # noqa: BLE001 - eine nicht geschlossene Probe gilt nicht
            attrs = None
        finally:
            await _discard_probe(sftp, probe)
    return getattr(attrs, "uid", None)


async def _login_uid(sftp: Any) -> int | None:
    """Die UID des angemeldeten Kontos, abgelesen an einer neu angelegten Probedatei (`None`, wenn sich keine anlegen
    lässt oder der Server keinen Besitzer meldet)."""
    # SFTP nennt die eigene UID nicht, und der Startordner kann root gehören. Eine neue Datei gehört immer dem angemeldeten
    # Konto; gelesen wird am offenen Griff, damit ein Tausch des Namens nichts ändert. Befehle sind bei Dateiaufrufen
    # nicht freigegeben, `id -u` scheidet also aus.
    places = ["/tmp"]  # nosec B108 - Probe mit Zufallsnamen und exklusiver Anlage
    with contextlib.suppress(Exception):
        places.append(str(await sftp.realpath(".")))
    file_only_places = []
    for place in places:
        folder = posixpath.join(place, f".nodvard-konto-{secrets.token_hex(6)}")
        try:
            await _make_probe_folder(sftp, folder)
        except Exception:  # noqa: BLE001 - auch wenn kein neuer Ordner möglich ist, kann eine Datei erlaubt sein
            file_only_places.append(place)
            continue
        probe = posixpath.join(folder, f"uid-{secrets.token_hex(6)}")
        try:
            uid = await _probe_file_uid(sftp, probe, private=True)
        finally:
            await _discard_probe_folder(sftp, folder)
        if uid is not None:
            return uid

    for place in file_only_places:
        probe = posixpath.join(place, f".nodvard-konto-uid-{secrets.token_hex(6)}")
        uid = await _probe_file_uid(sftp, probe, private=False)
        if uid is not None:
            return uid
    return None


async def _trusted_uids(sftp: Any) -> tuple[frozenset[int], bool]:
    """root und das angemeldete Konto, dazu ob sich das Konto feststellen ließ."""
    uid = await _login_uid(sftp)
    return (frozenset({0}), False) if uid is None else (frozenset({0, uid}), True)


def _check_folder(
    folder: Any | None,
    trusted: frozenset[int],
    login_known: bool = True,
    windows: bool = False,
    drive_path: bool = False,
) -> bool:
    """Lehnt einen Ordner ab, den ein nicht vertrautes Konto austauschen könnte; `True`, wenn andere darin schreiben."""
    if folder is None or folder.permissions is None or folder.uid not in trusted:
        raise _SwappableFolder(login_known, windows, drive_path)
    if not folder.permissions & _WRITABLE_FOR_OTHERS:
        return False
    # Mit Sticky-Bit darf nur der Besitzer eines Eintrags ihn umbenennen oder löschen.
    if not folder.permissions & statmod.S_ISVTX:
        raise _SwappableFolder(login_known, windows, drive_path)
    return True


_DRIVE = re.compile(r"[A-Za-z]:")


def _check_path_separators(path: str, windows: bool) -> None:
    if windows and "\\" in path:
        raise _UnreadablePath("Windows-Pfade müssen Schrägstriche (/) als Trenner verwenden")


async def _write_target(
    sftp: Any,
    path: PurePosixPath,
    windows: bool = False,
    follow_last: bool = True,
    *,
    trusted_uids: tuple[frozenset[int], bool] | None = None,
    traversed: set[str] | None = None,
) -> tuple[str, Any | None]:
    """Der vollständig aufgelöste Pfad, auf den geschrieben wird, Teil für Teil von `/` aus geprüft, mit den bei der
    Prüfung gelesenen Attributen des Ziels (`None`, wenn es fehlt). Mit `follow_last=False` bleibt ein Link als letzter
    Teil stehen, wie bei mkdir und mv: Nur der Elternordner wird aufgelöst."""
    # Der Zugang ist oft root, und SFTP kennt kein Öffnen relativ zu einem geprüften Ordner: Jeder Schreibzugriff löst den
    # Pfad neu auf. Darum muss jeder Ordner, durch den der Gang führt, vor dem Lesen seiner Einträge feststehen, also root
    # oder dem angemeldeten Konto gehören und für niemanden sonst austauschbar sein.
    if trusted_uids is None:
        trusted_uids = await _trusted_uids(sftp)
    trusted, login_known = trusted_uids
    if not path.is_absolute():
        path = PurePosixPath(str(await sftp.realpath("."))) / path
    _check_path_separators(str(path), windows)
    pending = list(reversed(path.parts[1:]))
    # OpenSSH für Windows meldet als `/` eine virtuelle Wurzel mit den Laufwerken (uid 0, Rechte 0o777), in der sich nichts
    # anlegen oder austauschen lässt. Nur auf Servern, die in Deck als Windows geführt sind, und nur für den Schritt von `/`
    # in ein Laufwerk; jeder andere Schritt von `/` aus und alle Ordner darunter werden weiter geprüft. Ob ein Ordner dort
    # austauschbar ist, steckt in ACLs, die Deck nicht liest.
    drive_path = len(path.parts) > 1 and _DRIVE.fullmatch(path.parts[1]) is not None
    resolved = "/"
    folders = {"/": await _lstat_or_none(sftp, "/")}
    hops = 0
    while pending:
        part = pending.pop()
        if part in ("", ".", _FOLDER_REQUIRED):
            continue
        if part == "..":
            # Erst der Zugriff auf „.“ im Ordner prüft das Suchrecht für den Durchgang.
            if resolved != "/" and await _lstat_or_none(sftp, posixpath.join(resolved, ".")) is None:
                raise _NotAFolder()
            resolved = posixpath.dirname(resolved)
            continue
        if windows and resolved == "/" and _DRIVE.fullmatch(part):
            shared = False
        else:
            shared = _check_folder(folders[resolved], trusted, login_known, windows, drive_path)
        candidate = posixpath.join(resolved, part)
        if pending and traversed is not None:
            traversed.add(candidate)
        attrs = await _lstat_or_none(sftp, candidate)
        if attrs is None:
            if _FOLDER_REQUIRED in pending:
                raise _NotAFolder()
            if shared and pending:
                raise _SwappableFolder(login_known, windows, drive_path)
            return posixpath.join(candidate, *reversed(pending)), None
        if shared and attrs.uid not in trusted:
            raise _SwappableFolder(login_known, windows, drive_path)
        if not _is_symlink(attrs):
            if pending and (attrs.permissions is None or not statmod.S_ISDIR(attrs.permissions)):
                raise _NotAFolder()
            folders[candidate] = attrs
            resolved = candidate
            continue
        if not pending and not follow_last:
            return candidate, attrs
        hops += 1
        if hops > _MAX_LINK_HOPS:
            raise _LinkLoop()
        if attrs.uid not in trusted:
            raise _UntrustedLink(login_known, windows)
        try:
            link = str(await sftp.readlink(candidate))
        except (
            TimeoutError, ConnectionError, asyncssh.DisconnectError, asyncssh.SFTPConnectionLost, asyncssh.SFTPNoConnection
        ):
            raise
        except Exception as exc:  # `realpath` spränge über weitere Links der Kette, ohne dass sie geprüft würden
            raise _UncheckableLink() from exc
        _check_path_separators(link, windows)
        if not windows and link.startswith("//"):
            link = "/" + link.lstrip("/")
        if link.startswith("/"):
            resolved = "/"
        # `PurePosixPath` lässt ein abschließendes `/` oder `/.` fallen, das Ziel muss dann aber ein Ordner sein.
        if link.rsplit("/", 1)[-1] in ("", ".") and "/" in link:
            pending.append(_FOLDER_REQUIRED)
        pending.extend(reversed(PurePosixPath(link).parts))
        if pending and pending[-1] == "/":
            pending.pop()
    if resolved == "/":
        raise _NotAFolder()
    return resolved, folders[resolved]


def _temp_path(target: str, kind: str = "tmp") -> str:
    p = PurePosixPath(target)
    return str(p.with_name(f".{p.name[:100]}.nodvard-{kind}-{secrets.token_hex(6)}"))


# Rechte der Temp-Datei, solange sie eine bestehende Datei ersetzen soll und geschrieben wird: Die alte Datei kann geheim
# sein, und wer die Temp-Datei in dieser Zeit öffnet, liest sonst mit.
_PRIVATE_MODE = 0o600


async def _take_over_owner(f: Any, old: Any) -> bool:
    """Überträgt Besitzer und Gruppe der bestehenden Datei auf die Temp-Datei. `True`, wenn die neue Datei danach genau
    diese Werte trägt (oder nichts zu übertragen ist), sonst `False`; dann schreibt der Aufrufer direkt ins Ziel."""
    # Ein Zugang ohne root darf den Besitzer nicht ändern: Die ersetzte Datei gehörte dann dem SSH-Benutzer, und wer sie
    # vorher schreiben durfte (etwa ein Webserver-Benutzer), verlöre das Recht.
    if old.uid is None or old.gid is None:
        return True
    # Nur über den offenen Dateigriff, nie über den Pfad: SETSTAT folgt Links. Wer im Zielordner schreiben darf, könnte die
    # Temp-Datei gegen einen Link auf eine fremde Datei tauschen, und die bekäme (als root) Besitzer und Rechte des Ziels.
    with contextlib.suppress(Exception):  # scheitert ohne root, das Ergebnis wird unten geprüft
        await f.chown(old.uid, old.gid)
    # Am Griff nachlesen statt dem Erfolg von `chown` zu trauen: Manche Server melden Erfolg, ohne etwas zu ändern.
    try:
        now = await f.stat()
    except Exception:  # noqa: BLE001 - nicht prüfbar heißt nicht „übertragen“
        return False
    return (getattr(now, "uid", None), getattr(now, "gid", None)) == (old.uid, old.gid)


async def _copy_mode(f: Any, old: Any) -> None:
    """Die Rechte der bestehenden Datei auf die neue übertragen, soweit der Server es erlaubt (nur über den offenen
    Dateigriff, siehe `_take_over_owner`); kommt nach dem Besitzerwechsel, weil der setuid/setgid löscht."""
    if old.permissions is not None:
        with contextlib.suppress(Exception):
            await f.chmod(statmod.S_IMODE(old.permissions))


async def _write_in_place(sftp: Any, target: str, stream: Any) -> None:
    """Direkt ins Ziel schreiben, für Ziele, die sich nicht ersetzen lassen.

    Das erste Stück wird vor dem Abschneiden gelesen: Fehlt die Quelle oder ist sie unlesbar, bleibt das Ziel unberührt."""
    chunks = stream.__aiter__()
    try:
        first = await chunks.__anext__()
    except StopAsyncIteration:
        first = b""
    async with sftp.open(target, "wb") as f:
        if first:
            await f.write(first)
        async for chunk in chunks:
            await f.write(chunk)


# So viel der Quelle bleibt im Arbeitsspeicher, bevor `_write_in_place_from_copy` sie in eine lokale Temp-Datei auslagert.
_SPOOL_IN_MEMORY = 8 * 1024 * 1024


async def _write_in_place_from_copy(sftp: Any, target: str, stream: Any) -> None:
    """Wie `_write_in_place`, liest aber die ganze Quelle, bevor das Ziel geöffnet wird."""
    # Das erste Stück reicht nicht: Ist die Quelle dieselbe Datei wie das Ziel (Hardlink, Ordner unter zwei Pfaden, vom Kern
    # nicht immer erkannt), schneidet das Öffnen zum Schreiben sie ab. Auch bei einer Quelle, die mittendrin abbricht, bleibt
    # das Ziel so unberührt. Die Kopie liegt in einer lokalen, sofort entfernten Temp-Datei, die nur der Prozess öffnen kann.
    with tempfile.SpooledTemporaryFile(max_size=_SPOOL_IN_MEMORY) as spool:
        async for chunk in stream:
            await asyncio.to_thread(spool.write, chunk)
        await asyncio.to_thread(spool.seek, 0)

        async def replay():  # noqa: ANN202 - AsyncIterator[bytes]
            while piece := await asyncio.to_thread(spool.read, 65536):
                yield piece

        await _write_in_place(sftp, target, replay())


# SFTP-Statuscode „Zugriff verweigert“ (`SSH_FX_PERMISSION_DENIED`).
_SFTP_PERMISSION_DENIED = 3

# SFTP-Statuscode „Vorgang nicht unterstützt“ (`SSH_FX_OP_UNSUPPORTED`).
_SFTP_OP_UNSUPPORTED = 8


async def _replace(sftp: Any, tmp: str, target: str) -> None:
    """Ersetzt `target` in einem Schritt (`posix-rename@openssh.com`). Kennt der Server das nicht, wird das alte Ziel erst
    beiseite gelegt und bei einem Fehler zurückgeholt."""
    try:
        await sftp.posix_rename(tmp, target)
        return
    except Exception as exc:  # noqa: BLE001 - nur „nicht unterstützt“ hat den Rückweg
        if getattr(exc, "code", None) != _SFTP_OP_UNSUPPORTED:
            raise
    try:
        await sftp.lstat(target)
    except Exception:  # noqa: BLE001 - nichts zu ersetzen: ein einfaches Umbenennen genügt
        await sftp.rename(tmp, target)
        return
    backup = _temp_path(target, "old")
    await sftp.rename(target, backup)
    try:
        await sftp.rename(tmp, target)
    except BaseException:
        with contextlib.suppress(Exception):
            await sftp.rename(backup, target)
        raise
    with contextlib.suppress(Exception):
        await sftp.remove(backup)


async def _discard(sftp: Any, tmp: str) -> None:
    with contextlib.suppress(Exception):
        await sftp.remove(tmp)


_MACHINE_ID = re.compile(r"[0-9a-f]{32}")


async def _machine_id(sftp: Any) -> str | None:
    """`/etc/machine-id`: fest je Rechner, egal unter welcher Adresse er im Deck steht (`None`, wenn sie fehlt oder nicht wie
    eine Kennung aussieht)."""
    # So erkennt der Kern zwei Einträge für denselben Rechner, ohne zwei per rsync gleich gehaltene Dateien auf verschiedenen
    # Rechnern für eine zu halten.
    try:
        async with sftp.open("/etc/machine-id", "rb") as f:
            data = await f.read(64)
    except Exception:  # noqa: BLE001 - ohne Kennung entscheidet der Kern über die Dateiwerte
        return None
    value = bytes(data).strip().decode("ascii", "replace")
    return value if _MACHINE_ID.fullmatch(value) else None


class _SshFileSource:
    """Erfüllt `nodvard_sdk.capabilities.FileSource` über SFTP, die Grundlage des Dateimanagers.

    `label` ist der Anzeigename des Hosts, damit die Seitenleiste mehrere unterscheidet (`_TerminalFileSourceProvider`)."""

    def __init__(self, ctx: ExtensionContext, host_id: str, *, label: str | None = None) -> None:
        self.source_id = f"ssh-sftp:{host_id}"
        self.host_id = host_id  # optional laut SDK: der Dateimanager zeigt Status und System des Servers
        self.label = label or "SSH (SFTP)"
        self.icon = "server"
        self.caps = FileSourceCaps(write=True, rename=True, remove=True, mkdir=True, search=True, range_read=True)
        # SFTP läuft mit den Zugangsdaten des Servers (oft root), nicht mit dem Konto im Deck: Deshalb braucht jede
        # Dateiaktion dieselbe Berechtigung wie ein Befehl auf dem Server.
        self.required_permission = "hosts.execute"
        self._ctx = ctx
        self._host_id = host_id

    async def _host(self):
        host = await self._ctx.hosts.get(self._host_id)
        if host is None:
            raise HostUnreachable(f"Host '{self._host_id}' nicht gefunden.")
        return host

    async def stat(self, path: PurePosixPath) -> FileEntry:
        host = await self._host()
        async with self._ctx.exec.sftp(host) as sftp:
            attrs = await sftp.stat(str(path))
            return _attrs_to_entry(path, attrs)

    async def _list_children(self, sftp: Any, path: PurePosixPath) -> list[FileEntry]:
        """Die Einträge eines Ordners mit einem `readdir()` (Attribute wie bei lstat gleich dabei) statt `stat()` pro Name;
        spart z. B. in /usr/bin ~1500 Netz-Umläufe."""
        entries: list[tuple[PurePosixPath, Any]] = []
        for name in await sftp.readdir(str(path) or "."):
            if name.filename in (".", ".."):
                continue
            entries.append((path / name.filename, name.attrs))

        # Nur Symlinks werden per `stat()` aufgelöst (gleichzeitig), damit ein Link auf einen Ordner weiter zu öffnen ist.
        link_paths = [p for p, attrs in entries if _is_symlink(attrs)]
        targets = await asyncio.gather(*(sftp.stat(str(p)) for p in link_paths), return_exceptions=True)
        resolved = dict(zip(link_paths, targets, strict=True))

        items = []
        for entry_path, attrs in entries:
            if entry_path not in resolved:
                items.append(_attrs_to_entry(entry_path, attrs))
                continue
            target = resolved[entry_path]
            if isinstance(target, BaseException):
                # Ein toter Link (z. B. /lib/modules/<ver>/build ohne Header) bleibt als Eintrag sichtbar, statt den ganzen
                # Ordner mit SFTPNoSuchFile scheitern zu lassen.
                if not isinstance(target, Exception):
                    raise target
                items.append(_broken_link_entry(entry_path, attrs))
                continue
            entry = _attrs_to_entry(entry_path, target)
            entry.metadata["symlink"] = True
            items.append(entry)
        return items

    async def list_dir(self, path: PurePosixPath, *, cursor: str | None = None) -> Page[FileEntry]:
        host = await self._host()
        async with self._ctx.exec.sftp(host) as sftp:
            return Page(items=await self._list_children(sftp, path))

    async def open_read(self, path: PurePosixPath, *, offset: int = 0):  # noqa: ANN201
        host = await self._host()
        async with self._ctx.exec.sftp(host) as sftp:
            async with sftp.open(str(path), "rb") as f:
                if offset:
                    await f.seek(offset)
                while True:
                    chunk = await f.read(65536)
                    if not chunk:
                        return
                    yield chunk

    @staticmethod
    async def _target(
        host: Any,
        sftp: Any,
        path: PurePosixPath,
        *,
        follow_last: bool = True,
        trusted_uids: tuple[frozenset[int], bool] | None = None,
        traversed: set[str] | None = None,
    ) -> tuple[str, Any | None]:
        return await _write_target(
            sftp,
            path,
            windows=host.os_family == "windows",
            follow_last=follow_last,
            trusted_uids=trusted_uids,
            traversed=traversed,
        )

    async def open_write(self, path: PurePosixPath, stream, *, size: int | None = None) -> FileEntry:  # noqa: ANN001
        """Schreibt in eine temporäre Datei im Zielordner und ersetzt das Ziel erst, wenn alles fehlerfrei angekommen ist."""
        # Direkt ins Ziel zu schreiben schnitte es auf 0 Byte ab, bevor die Quelle gelesen ist: Zeigt sie auf dieselbe Datei
        # (Link, `..`, zweiter Server-Eintrag) oder scheitert das Lesen, wäre der Inhalt weg.
        host = await self._host()
        async with self._ctx.exec.sftp(host) as sftp:
            # Nur die Attribute aus der Prüfung zählen: Fehlte das Ziel, kann ein anderes Konto es inzwischen angelegt haben,
            # und dann geht es nur über eine exklusiv angelegte Temp-Datei und Umbenennen.
            target, old = await self._target(host, sftp, path)
            if old is not None and old.permissions is not None and not statmod.S_ISREG(old.permissions):
                # Pipe, Gerät (etwa /dev/null) oder Ordner: Ersetzen machte daraus eine normale Datei, also hineinschreiben
                # (ein Ordner scheitert dabei sofort).
                await _write_in_place(sftp, target, stream)
            else:
                await self._write_replacing(sftp, target, old, stream)
            attrs = await sftp.stat(target)
            return _attrs_to_entry(path, attrs)

    @staticmethod
    async def _write_replacing(sftp: Any, target: str, old: Any | None, stream: Any) -> None:
        tmp = _temp_path(target)
        try:
            # Ersetzt die Datei eine bestehende, ist sie bis zum Ende nur für den Zugang lesbar.
            f = await (sftp.open(tmp, "xb", type(old)(permissions=_PRIVATE_MODE)) if old is not None else sftp.open(tmp, "xb"))
        except Exception as exc:
            # Datei beschreibbar, Ordner nicht (etwa eine gruppen-schreibbare Datei in /etc): dann direkt hinein.
            if old is None or getattr(exc, "code", None) != _SFTP_PERMISSION_DENIED:
                raise
            await _write_in_place_from_copy(sftp, target, stream)
            return
        keeps_owner = True
        try:
            async with f:
                # Gleich nach dem Anlegen, nicht erst am Ende: scheitert es, wird nichts geschrieben.
                keeps_owner = old is None or await _take_over_owner(f, old)
                if keeps_owner:
                    async for chunk in stream:
                        await f.write(chunk)
                    if old is not None:
                        await _copy_mode(f, old)
            if keeps_owner:
                await _replace(sftp, tmp, target)
        except BaseException:
            await _discard(sftp, tmp)
            raise
        if not keeps_owner:
            # Ohne root lässt sich der Besitzer nicht halten: Ersetzen gäbe die Datei dem SSH-Benutzer.
            await _discard(sftp, tmp)
            await _write_in_place_from_copy(sftp, target, stream)

    async def file_identity(self, path: PurePosixPath) -> dict[str, Any] | None:
        """Woran der Kern erkennt, ob zwei Pfade dieselbe Datei meinen: aufgelöster Pfad, Größe, Änderungszeit, Besitzer,
        Rechte und `machine` (Kennung des Rechners). `None`, wenn die Datei fehlt oder der Server den Pfad nicht auflöst."""
        host = await self._host()
        async with self._ctx.exec.sftp(host) as sftp:
            try:
                attrs = await sftp.stat(str(path))
                resolved = await sftp.realpath(str(path))
            except Exception:  # noqa: BLE001 - nicht prüfbar heißt nicht „gleich“ (im Zweifel gilt die Datei als andere)
                return None
            return {
                "path": str(resolved),
                "size": attrs.size,
                "mtime": getattr(attrs, "mtime", None),
                "uid": getattr(attrs, "uid", None),
                "gid": getattr(attrs, "gid", None),
                "mode": getattr(attrs, "permissions", None),
                "machine": await _machine_id(sftp),
            }

    async def free_bytes(self, path: PurePosixPath) -> int | None:
        """Freier Platz für den angemeldeten Benutzer im Ordner von `path` (SFTP `statvfs`); `None`, wenn der Server es
        nicht meldet."""
        host = await self._host()
        async with self._ctx.exec.sftp(host) as sftp:
            try:
                vfs = await sftp.statvfs(str(path.parent))
            except Exception:  # noqa: BLE001 - ohne Angabe prüft der Kern nicht vorab
                return None
            block = getattr(vfs, "frsize", 0) or getattr(vfs, "bsize", 0)
            available = getattr(vfs, "bavail", None)
            return available * block if isinstance(available, int) and block else None

    async def mkdir(self, path: PurePosixPath) -> FileEntry:
        host = await self._host()
        async with self._ctx.exec.sftp(host) as sftp:
            target, _old = await self._target(host, sftp, path, follow_last=False)
            await sftp.mkdir(target)
            attrs = await sftp.stat(target)
            return _attrs_to_entry(path, attrs)

    async def remove(self, path: PurePosixPath, *, recursive: bool = False) -> None:
        host = await self._host()
        async with self._ctx.exec.sftp(host) as sftp:
            # `rmtree` lehnt Links ab: Ein Link auf einen Ordner wird nur als Link entfernt, das Ziel bleibt unangetastet.
            if recursive and not _is_symlink(await sftp.lstat(str(path))):
                await sftp.rmtree(str(path))
            else:
                await sftp.remove(str(path))

    async def rename(self, src: PurePosixPath, dst: PurePosixPath) -> FileEntry:
        if not src.name:
            raise _InvalidRenameSource("Der Quellpfad enthält keinen Namen.")
        if src.name == "..":
            raise _InvalidRenameSource("Der Quellpfad endet mit „..“.")
        host = await self._host()
        async with self._ctx.exec.sftp(host) as sftp:
            async with asyncio.timeout(_RENAME_CHECK_TIMEOUT_S):
                trusted_uids = await _trusted_uids(sftp)
                source, src_attrs = await self._target(host, sftp, src, follow_last=False, trusted_uids=trusted_uids)
                if src_attrs is None:
                    raise FileNotFoundError("Die Quelle zum Umbenennen fehlt.")
                traversed: set[str] = set()
                target, _old = await self._target(
                    host, sftp, dst, follow_last=False, trusted_uids=trusted_uids, traversed=traversed
                )
            await sftp.rename(source, target)
            # War die Quelle ein Zwischenstück des Zielpfads, kann dieser Pfad nach dem Verschieben fehlen.
            if source != target and source in traversed:
                dst = PurePosixPath(target)
            return await _entry_after_rename(sftp, target, dst)

    async def _content_matches(self, sftp: Any, path: str, needle: str) -> bool:
        """Liest höchstens `_MAX_CONTENT_BYTES_PER_FILE` über die Sitzung von `search()`; `open_read()` öffnete eine neue."""
        read = 0
        buf = bytearray()
        async with asyncio.timeout(_CONTENT_TIMEOUT_S):
            attrs = await sftp.stat(path)
            if attrs.permissions is None or not statmod.S_ISREG(attrs.permissions):
                return False
            async with sftp.open(path, "rb") as f:
                while read < _MAX_CONTENT_BYTES_PER_FILE:
                    chunk = await f.read(_MAX_CONTENT_BYTES_PER_FILE - read)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    read += len(chunk)
        if b"\x00" in buf:
            return False
        return needle in buf.decode("utf-8", errors="replace").lower()

    async def _search_children(self, sftp: Any, path: PurePosixPath, *, limit: int) -> AsyncIterator[FileEntry]:
        dots = {".", ".."}
        async with aclosing(sftp.scandir(str(path))) as names:
            async for name in names:
                if name.filename in dots:
                    dots.remove(name.filename)
                    continue
                if limit == 0 or name.filename in (".", ".."):
                    raise FileSearchIncomplete
                limit -= 1
                child = path / name.filename
                if not _is_symlink(name.attrs):
                    yield _attrs_to_entry(child, name.attrs)
                    continue
                try:
                    target = await sftp.stat(str(child))
                except Exception:  # noqa: BLE001 - der Link bleibt für die Namenssuche sichtbar
                    yield _broken_link_entry(child, name.attrs)
                else:
                    entry = _attrs_to_entry(child, target)
                    entry.metadata["symlink"] = True
                    yield entry

    async def search(self, query: str, *, root: PurePosixPath) -> AsyncIterator[FileEntry]:  # noqa: ANN201
        """Sucht in Namen und Textdateien mit einem festen Arbeitslimit."""
        host = await self._host()
        needle = query.lower()
        async with self._ctx.exec.sftp(host) as sftp:
            frontier = deque([root])
            seen = {root}
            scanned = 0
            remaining_reads = _MAX_CONTENT_READS
            incomplete = False
            deferred: list[FileEntry] = []

            async def content_matches(entry: FileEntry) -> bool:
                nonlocal remaining_reads, incomplete
                if remaining_reads:
                    remaining_reads -= 1
                    try:
                        return await self._content_matches(sftp, entry.path, needle)
                    except Exception:  # noqa: BLE001 - die anderen Dateien bleiben durchsuchbar
                        pass
                incomplete = True
                return False

            while frontier:
                path = frontier.popleft()
                try:
                    async with aclosing(self._search_children(sftp, path, limit=_MAX_SEARCH_ENTRIES - scanned)) as entries:
                        async for entry in entries:
                            scanned += 1
                            matched = needle in entry.name.lower()
                            if not matched and not entry.is_dir and not entry.metadata.get("broken"):
                                suffix = PurePosixPath(entry.name).suffix.lower()
                                if not suffix or suffix in _TEXT_EXTENSIONS:
                                    matched = await content_matches(entry)
                                elif suffix not in _BINARY_EXTENSIONS:
                                    if len(deferred) < remaining_reads:
                                        deferred.append(entry)
                                    else:
                                        incomplete = True
                            if matched:
                                yield entry
                            if entry.is_dir and not entry.metadata.get("symlink"):
                                folder = PurePosixPath(entry.path)
                                if folder not in seen:
                                    if len(seen) >= _MAX_SEARCH_DIRS:
                                        incomplete = True
                                    else:
                                        seen.add(folder)
                                        frontier.append(folder)
                except FileSearchIncomplete:
                    incomplete = True
                    break
                except Exception:
                    if path == root:
                        raise
                    incomplete = True

            for entry in deferred:
                if await content_matches(entry):
                    yield entry
            if incomplete:
                raise FileSearchIncomplete

    async def info(self):  # noqa: ANN201
        from nodvard_sdk import SourceInfo

        host = await self._host()
        async with self._ctx.exec.sftp(host) as sftp:
            healthy = True
            try:
                await sftp.stat(".")
            except Exception:  # noqa: BLE001
                healthy = False
            return SourceInfo(healthy=healthy)


class _TerminalFileSourceProvider:
    """Erfüllt `nodvard_sdk.capabilities.FileSourceProvider`: eine `_SshFileSource` pro aktuell bekanntem Host mit
    Zugangsdaten, bei jedem Aufruf frisch ermittelt."""

    def __init__(self, ctx: ExtensionContext) -> None:
        self._ctx = ctx

    async def file_sources(self) -> list[_SshFileSource]:
        hosts = await self._ctx.hosts.list()
        # Nur Hosts mit Zugangsdaten: Sonst scheiterte der erste Zugriff erst nach dem Klick mit einem 502.
        # `host.has_credential` zeigt nur, dass es Zugangsdaten gibt, nicht deren Wert.
        return [
            _SshFileSource(self._ctx, host.id, label=f"SSH (SFTP): {host.display_name or host.name}")
            for host in hosts
            if host.has_credential
        ]


class Extension(NodvardExtension):
    async def setup(self, ctx: ExtensionContext) -> None:
        self._ctx = ctx
        ctx.capabilities.provide(_SshTerminalTarget(ctx))
        ctx.capabilities.provide(_ShellActionExecutor(ctx))
        ctx.capabilities.provide(_TerminalFileSourceProvider(ctx))
        ctx.actions.register(
            ActionSpec(
                action_type="shell.exec",
                label="Shell-Befehl ausführen",
                description="Führt einen Befehl per SSH auf dem Host aus.",
                default_risk=Risk.HIGH,
                permissions=["hosts.execute"],
                host_bound=True,
                command_field="command",
            )
        )

    async def on_start(self, ctx: ExtensionContext) -> None:
        return None

    async def health(self, ctx: ExtensionContext) -> HealthReport:
        return HealthReport(healthy=True)

    def file_source_for(self, host_id: str) -> _SshFileSource:
        """Eine `_SshFileSource` für genau einen Host, ohne den Umweg über den Provider (z. B. für Tests)."""
        return _SshFileSource(self._ctx, host_id)
