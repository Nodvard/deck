"""`FileSource` und `FileSourceProvider` für Nextcloud über WebDAV: genau eine Quelle (`source_id="nextcloud"`),
mehrere Nextclouds sind nicht vorgesehen."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from nodvard_sdk import FileEntry, FileSourceCaps, Page, SourceInfo
from nodvard_sdk.errors import FileSearchIncomplete

from .connector import (
    NextcloudConnector,
    WebDavEntry,
    WebDavError,
    WebDavMetadataTimeout,
)

if TYPE_CHECKING:
    from nodvard_sdk import ExtensionContext

SOURCE_ID = "nextcloud"


def _absolute_path(path: PurePosixPath) -> str:
    return "/" + str(path).lstrip("/")


def _to_file_entry(entry: WebDavEntry) -> FileEntry:
    return FileEntry(
        name=entry.name, path=entry.path, is_dir=entry.is_dir, size=entry.size,
        modified_at=entry.modified_at, mime=entry.mime,
    )


_TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".log",
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c", ".h", ".cpp",
    ".sh", ".bash", ".ps1", ".sql", ".html", ".htm", ".css", ".xml", ".svg",
}
"""WebDAV liefert `mime` nicht für jede Datei zuverlässig; diese Endungen sind dann der Fallback für die
Inhaltssuche. Die Terminal-Erweiterung führt bewusst eine eigene Kopie."""

_MAX_CONTENT_BYTES_PER_FILE = 64 * 1024
_MAX_CONTENT_READS = 200
_MAX_SEARCH_DIRS = 2_000
_MAX_SEARCH_ENTRIES = 200_000
_MAX_CONCURRENT_PROPFIND = 4
_METADATA_SLOT_TIMEOUT_S = 10.0


def _looks_like_text(name: str, mime: str | None) -> bool:
    if mime:
        if mime.startswith("text/"):
            return True
        if mime in ("application/json", "application/xml", "application/javascript", "application/x-yaml"):
            return True
        if not mime.startswith("application/octet-stream"):
            # Ein bekannter Mime-Typ ohne text/ ist binär, auch wenn die Endung nach Text aussieht (`.svg`).
            return False
    return PurePosixPath(name).suffix.lower() in _TEXT_EXTENSIONS


class NextcloudFileSource:
    """Erfüllt `FileSource` über WebDAV; die Suche wandert durch die Ordner, weil WebDAV keine portable
    Volltextsuche hat."""

    def __init__(
        self, ctx: "ExtensionContext", connector: NextcloudConnector, *, metadata_slots: asyncio.Semaphore | None = None,
    ) -> None:
        self.source_id = SOURCE_ID
        self.label = "Nextcloud"
        self.icon = "cloud"
        self.caps = FileSourceCaps(write=True, rename=True, remove=True, mkdir=True, search=True, range_read=True)
        # Die Quelle arbeitet mit dem Nextcloud-Konto aus den Einstellungen: `files.read` allein reicht dafür nicht.
        self.required_permission = "files.nextcloud"
        self._ctx = ctx
        self._connector = connector
        self._metadata_slots = metadata_slots if metadata_slots is not None else asyncio.Semaphore(_MAX_CONCURRENT_PROPFIND)

    @asynccontextmanager
    async def _metadata_slot(self) -> AsyncIterator[None]:
        try:
            async with asyncio.timeout(_METADATA_SLOT_TIMEOUT_S):
                await self._metadata_slots.acquire()
        except TimeoutError:
            raise WebDavMetadataTimeout(
                "Zu viele Nextcloud-Abrufe laufen gleichzeitig. Versuche es gleich noch einmal."
            ) from None
        try:
            yield
        finally:
            self._metadata_slots.release()

    async def stat(self, path: PurePosixPath) -> FileEntry:
        async with self._metadata_slot():
            return _to_file_entry(await self._connector.stat_one(str(path)))

    async def _list_children(self, path: PurePosixPath) -> list[WebDavEntry]:
        async with self._metadata_slot():
            return await self._connector.list_children(str(path))

    async def list_dir(self, path: PurePosixPath, *, cursor: str | None = None) -> Page[FileEntry]:
        entries = await self._list_children(path)
        return Page(items=[_to_file_entry(e) for e in entries])

    async def open_read(self, path: PurePosixPath, *, offset: int = 0) -> AsyncIterator[bytes]:
        async with self._connector.open_read(str(path), offset=offset) as response:
            async for chunk in response.aiter_bytes():
                if chunk:
                    yield chunk

    async def open_write(self, path: PurePosixPath, stream: AsyncIterator[bytes], *, size: int | None = None) -> FileEntry:
        await self._connector.upload(str(path), stream)
        return await self._stat_after_write(path, is_dir=False, size=size)

    async def mkdir(self, path: PurePosixPath) -> FileEntry:
        await self._connector.mkdir(str(path))
        return await self._stat_after_write(path, is_dir=True)

    async def _stat_after_write(self, path: PurePosixPath, *, is_dir: bool, size: int | None = None) -> FileEntry:
        try:
            return await self.stat(path)
        except WebDavError:
            # Nextcloud hat den Schreibvorgang bereits bestätigt.
            return FileEntry(name=path.name, path=_absolute_path(path), is_dir=is_dir, size=size)

    async def remove(self, path: PurePosixPath, *, recursive: bool = False) -> None:
        """WebDAV `DELETE` löscht einen Ordner immer samt Inhalt, auch bei `recursive=False`."""
        await self._connector.remove(str(path))

    async def rename(self, src: PurePosixPath, dst: PurePosixPath) -> FileEntry:
        self._connector.validate_path(str(dst))
        try:
            entry = await self.stat(src)
        except WebDavError:
            entry = None
        await self._connector.rename(str(src), str(dst))
        if entry is None:
            return await self._stat_after_write(dst, is_dir=False)
        return entry.model_copy(update={"name": dst.name, "path": _absolute_path(dst)})

    async def _content_matches(self, path: str, needle: str) -> bool:
        """Sucht in den ersten `_MAX_CONTENT_BYTES_PER_FILE` Bytes."""
        buf = bytearray()
        async with aclosing(self.open_read(PurePosixPath(path))) as stream:
            async for chunk in stream:
                buf.extend(chunk[:_MAX_CONTENT_BYTES_PER_FILE - len(buf)])
                if len(buf) >= _MAX_CONTENT_BYTES_PER_FILE:
                    break
        return needle in buf.decode("utf-8", errors="ignore").lower()

    def search(self, query: str, *, root: PurePosixPath) -> AsyncIterator[FileEntry]:
        return self._search(query, root=root, paged=False)

    def search_page(self, query: str, *, root: PurePosixPath) -> AsyncIterator[FileEntry]:
        """Liest auch große Ordner für paginierte Suchergebnisse als Stream."""
        return self._search(query, root=root, paged=True)

    async def _search_children(
        self, path: PurePosixPath, *, limit: int, paged: bool,
    ) -> AsyncIterator[WebDavEntry | None]:
        async with self._metadata_slot(), aclosing(
            self._connector.search_children(str(path), limit=limit, paged=paged)
        ) as children:
            async for child in children:
                yield child

    async def _search(self, query: str, *, root: PurePosixPath, paged: bool) -> AsyncIterator[FileEntry]:
        """Sucht in Namen und Textdateien mit einem festen Arbeitslimit."""
        self._connector.validate_path(str(root))
        needle = query.lower()
        max_dirs = _MAX_SEARCH_DIRS if paged else 500
        max_content_reads = _MAX_CONTENT_READS if paged else 50
        frontier = deque([root])
        seen = {root}
        scanned = content_reads = 0
        incomplete = False
        while frontier:
            path = frontier.popleft()
            try:
                async with aclosing(self._search_children(path, limit=_MAX_SEARCH_ENTRIES - scanned, paged=paged)) as children:
                    async for child in children:
                        scanned += 1
                        if child is None:
                            continue
                        matched = needle in child.name.lower()
                        if not matched and not child.is_dir and _looks_like_text(child.name, child.mime):
                            if content_reads >= max_content_reads:
                                incomplete = True
                            else:
                                content_reads += 1
                                try:
                                    matched = await self._content_matches(child.path, needle)
                                except WebDavError:
                                    incomplete = True
                        if matched:
                            yield _to_file_entry(child)
                        if child.is_dir:
                            folder = PurePosixPath(child.path)
                            if folder not in seen:
                                if len(seen) >= max_dirs:
                                    incomplete = True
                                else:
                                    seen.add(folder)
                                    frontier.append(folder)
            except (FileSearchIncomplete, TimeoutError):
                incomplete = True
                if scanned >= _MAX_SEARCH_ENTRIES:
                    break
            except Exception as exc:
                if path == root and not isinstance(exc, WebDavError):
                    raise
                incomplete = True
        if incomplete:
            raise FileSearchIncomplete

    async def info(self) -> SourceInfo:
        try:
            async with self._metadata_slot():
                await self._connector.stat_one("/")
        except WebDavError as exc:
            return SourceInfo(healthy=False, message=str(exc))
        return SourceInfo(healthy=True)


class NextcloudFileSourceProvider:
    """Erfüllt `FileSourceProvider`; ohne Adresse, Benutzer oder Geheimnis fehlt die Quelle im Dateimanager, statt
    dort aufzutauchen und garantiert zu scheitern."""

    def __init__(self, ctx: "ExtensionContext") -> None:
        self._ctx = ctx
        self._metadata_slots = asyncio.Semaphore(_MAX_CONCURRENT_PROPFIND)

    async def file_sources(self) -> list[NextcloudFileSource]:
        from .config import build_connector

        connector = await build_connector(self._ctx)
        if connector is None:
            return []
        return [NextcloudFileSource(self._ctx, connector, metadata_slots=self._metadata_slots)]
