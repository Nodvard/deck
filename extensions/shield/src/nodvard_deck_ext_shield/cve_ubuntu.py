"""Ubuntu-Pakete lokal mit dem OSV-Sicherheitsarchiv von Canonical vergleichen.

Das Archiv entpackt sich auf mehr als 14 GiB. Shield liest es je Stand einmal im Strom und legt daraus je
Ubuntu-Version einen kleinen Index auf der Platte ab. Der Abgleich wertet davon nur die Zeilen der
installierten Quellpakete aus.
"""

from __future__ import annotations

import asyncio
import codecs
import gzip
import hashlib
import json
import lzma
import re
import shutil
import tarfile
import tempfile
import threading
import time
import zlib
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

import httpx

from .cve import (
    _CVE,
    _LOCKS,
    _SOURCE_AUDIT,
    _VERSION,
    CACHE_TTL,
    MAX_NOTICE_DETAILS,
    Inventory,
    Package,
    SourceError,
    SourceLimitError,
    SourceNetworkError,
    Unsupported,
    _epoch,
    _excerpt,
    _json_size,
    _limit,
    _source_path,
    _store_source_file,
    _valid_deb_version,
    deb_compare,
    finding,
    severity,
    source_notice,
)

UBUNTU_OSV_URL = "https://security-metadata.canonical.com/osv/osv-all.tar.xz"
MAX_UBUNTU_DOWNLOAD = 512 * 1024 * 1024
MAX_UBUNTU_TAR = 64 * 1024 * 1024 * 1024
# Je CVE-Datei, geprüft vor dem Einlesen: Verschachteltes JSON belegt im Speicher ein Vielfaches seiner Textgröße.
MAX_UBUNTU_MEMBER = 8 * 1024 * 1024
MAX_UBUNTU_ENTRIES = 8_000_000
# Unkomprimierte Größe des Index je Ubuntu-Version.
MAX_UBUNTU_INDEX = 64 * 1024 * 1024
# Alle Versionen zusammen, denn beim Aufbau liegen sie gleichzeitig im Arbeitsspeicher.
MAX_UBUNTU_INDEX_TOTAL = 128 * 1024 * 1024
MAX_UBUNTU_OMITTED = 1000
MAX_XZ_MEMORY = 128 * 1024 * 1024
UBUNTU_DOWNLOAD_SECONDS = 30 * 60
UBUNTU_PARSE_SECONDS = 60 * 60
UBUNTU_RETRY_SECONDS = 60 * 60
# Bei jeder Änderung am Aufbau der Indexdateien erhöhen, damit vorhandene Stände neu gebaut werden.
INDEX_FORMAT = 1
# Nur gepflegte Ubuntu-Versionen erhalten laufend frei verfügbare Korrekturen. Offene CVEs zählen nicht: Das Archiv
# nennt sie für ausgelaufene Versionen weiter, deren Korrekturen aber nur noch in den Ubuntu-Pro-Daten.
RECENT_DAYS = 90
MIN_RECENT_SHARE = 0.05
_HEAD_BYTES = 64 * 1024
_ECOSYSTEM = re.compile(r"Ubuntu:([0-9]{2}\.[0-9]{2})(?::LTS)?")
_GENERATION = re.compile(r"stand-[a-z0-9_]+")
_ETAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]{1,256}"')
_JSON_SPACE = re.compile(r"[ \t\r\n]*")
_JSON = json.JSONDecoder()
_OSV_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_DAMAGED_ERROR = "Das Ubuntu-CVE-Archiv ist beschädigt oder unvollständig. Bitte später erneut prüfen."
_VERSIONS_ERROR = "Das Ubuntu-CVE-Archiv enthält eine ungültige Versionsliste."
_STORAGE_ERROR = (
    "Die Ubuntu-CVE-Daten konnten nicht zwischengespeichert werden. "
    "Bitte freien Speicherplatz und Schreibrechte im Deck-Datenordner prüfen."
)
_MANIFEST_TYPES = {
    "format": int, "limits": dict, "etag": (str, type(None)), "built_at": float, "checked_at": float, "complete": bool,
    "omitted": dict, "omitted_cves": list, "releases": dict,
}
_RETRY_NOTICE = "Dasselbe Archiv liest Shield erst nach einer Stunde erneut."
_FAILURES: dict[str, _Failure] = {}
# Stände, in denen gerade ein Abgleich liest; sie werden erst danach gelöscht.
_READERS: Counter[Path] = Counter()

_Ranges = tuple[tuple[tuple[str, str], ...], ...]
_Group = tuple[_Ranges, tuple[str, ...], str]


class _RecordError(SourceError):
    """Eine Ubuntu-Meldung enthält ungültige Angaben."""


class _IndexDamaged(Exception):
    """Eine Indexdatei fehlt oder passt nicht zu ihrer Prüfsumme."""

    def __init__(self, directory: Path) -> None:
        super().__init__(str(directory))
        self.directory = directory


class _Failure(NamedTuple):
    at: float
    retry_at: float
    etag: str | None
    message: str


@dataclass(frozen=True)
class UbuntuIndex:
    """Ein fertig gebauter Stand; alle Felder außer `directory` stehen in seiner manifest.json."""

    directory: Path
    format: int
    limits: dict[str, int]
    etag: str | None
    built_at: float
    checked_at: float
    complete: bool
    omitted: dict[str, int]
    omitted_cves: list[str]
    releases: dict[str, dict[str, Any]]

    def file(self, release: str) -> Path:
        return self.directory / f"{release}.jsonl.gz"

    def manifest(self) -> bytes:
        fields = asdict(self)
        del fields["directory"]
        return json.dumps(fields, separators=(",", ":")).encode()


def _index_limits() -> dict[str, int]:
    return {"tar": MAX_UBUNTU_TAR, "member": MAX_UBUNTU_MEMBER, "entries": MAX_UBUNTU_ENTRIES,
            "index": MAX_UBUNTU_INDEX, "total": MAX_UBUNTU_INDEX_TOTAL, "omitted": MAX_UBUNTU_OMITTED}


async def _download(ctx: Any, path: Path, etag: str | None) -> tuple[bool, str | None]:
    """Lädt das Archiv und liefert, ob es sich gegenüber `etag` geändert hat, samt neuem ETag."""
    audit = _SOURCE_AUDIT.get()
    total = 0
    started = time.monotonic()
    deadline = asyncio.timeout(UBUNTU_DOWNLOAD_SECONDS)
    condition = {"headers": {"If-None-Match": etag}} if etag else {}
    try:
        async with deadline, ctx.http.stream(
            "GET", UBUNTU_OSV_URL, timeout=60.0, follow_redirects=False, **condition,
        ) as response:
            if etag and response.status_code == 304:
                return False, etag
            if response.status_code != 200:
                raise SourceError(
                    f"Die Ubuntu-CVE-Datenquelle antwortet mit HTTP {response.status_code}. "
                    "Bitte später erneut prüfen."
                )
            with path.open("wb") as stream:
                async for chunk in response.aiter_bytes(64 * 1024):
                    if time.monotonic() - started > UBUNTU_DOWNLOAD_SECONDS:
                        raise _limit("Ubuntu-Downloadzeit", time.monotonic() - started, UBUNTU_DOWNLOAD_SECONDS, "Sekunden")
                    total += len(chunk)
                    if audit:
                        audit.download_bytes += len(chunk)
                        audit.measure("Download", total, MAX_UBUNTU_DOWNLOAD, UBUNTU_OSV_URL)
                    if total > MAX_UBUNTU_DOWNLOAD:
                        raise _limit("Ubuntu-Download", total, MAX_UBUNTU_DOWNLOAD, "Bytes")
                    await asyncio.to_thread(stream.write, chunk)
            if not total:
                raise SourceError("Das Ubuntu-CVE-Archiv ist leer. Bitte später erneut prüfen.")
            new_etag = response.headers.get("etag") or ""
            return True, new_etag if _ETAG.fullmatch(new_etag) else None
    except SourceError:
        raise
    except (TimeoutError, httpx.TimeoutException) as exc:
        if isinstance(exc, TimeoutError) and deadline.expired():
            raise _limit("Ubuntu-Downloadzeit", time.monotonic() - started, UBUNTU_DOWNLOAD_SECONDS, "Sekunden") from None
        raise SourceNetworkError(
            "Der Download des Ubuntu-CVE-Archivs wurde unterbrochen. "
            "Bitte die Internetverbindung prüfen und es erneut versuchen."
        ) from None
    except ConnectionError as exc:
        raise SourceNetworkError(
            "Der Download des Ubuntu-CVE-Archivs wurde unterbrochen. "
            "Bitte die Internetverbindung prüfen und später erneut prüfen."
        ) from exc
    except OSError as exc:
        raise SourceError(_STORAGE_ERROR) from exc
    except Exception as exc:
        raise SourceError(
            "Der Download des Ubuntu-CVE-Archivs ist fehlgeschlagen oder wurde unterbrochen. "
            "Bitte die Internetverbindung prüfen und später erneut prüfen."
        ) from exc
    finally:
        if audit:
            audit.measure("Downloadzeit (ms)", round((time.monotonic() - started) * 1000),
                          UBUNTU_DOWNLOAD_SECONDS * 1000)


class _UbuntuReader:
    def __init__(self, source: BinaryIO, deadline: float, stop: threading.Event | None = None) -> None:
        self.source = source
        self.deadline = deadline
        self.stop = stop
        self.decoder = lzma.LZMADecompressor(memlimit=MAX_XZ_MEMORY)
        self.total = 0
        self.started = deadline - UBUNTU_PARSE_SECONDS
        self.omitted: list[str] = []

    def check_deadline(self) -> None:
        if self.stop is not None and self.stop.is_set():
            raise SourceLimitError("Das Lesen des Ubuntu-CVE-Archivs wurde abgebrochen.")
        now = time.monotonic()
        if now > self.deadline:
            raise _limit("Ubuntu-Archivzeit", now - self.started, UBUNTU_PARSE_SECONDS, "Sekunden")

    def read(self, size: int) -> bytes:
        while True:
            self.check_deadline()
            if self.decoder.eof:
                return b""
            data = self.source.read(64 * 1024) if self.decoder.needs_input else b""
            if not data and self.decoder.needs_input:
                raise EOFError
            result = self.decoder.decompress(data, max_length=min(size, 64 * 1024, max(1, MAX_UBUNTU_TAR - self.total)))
            self.total += len(result)
            if self.total > MAX_UBUNTU_TAR:
                raise _limit("Entpacktes Ubuntu-Archiv", self.total, MAX_UBUNTU_TAR, "Bytes")
            if result:
                return result


class _UbuntuTarInfo(tarfile.TarInfo):
    """Überspringt übergroße Zusatzköpfe, die tarfile sonst ganz in den Speicher läse."""

    def _proc_member(self, archive: Any) -> Any:
        if self.size > MAX_UBUNTU_TAR:
            raise _limit("Ubuntu-TAR-Datei", self.size, MAX_UBUNTU_TAR, "Bytes")
        if self.size > MAX_UBUNTU_MEMBER and self.type not in {tarfile.REGTYPE, tarfile.AREGTYPE}:
            archive.fileobj.fileobj.omitted.append(
                f"Archivangaben ({self.size} Bytes, Grenze {MAX_UBUNTU_MEMBER} Bytes). Datei: {self.name}."
            )
            if self.type == tarfile.GNUTYPE_SPARSE:
                _, extended, _ = getattr(self, "_sparse_structs", None) or self._sparse_struct
                while extended:
                    block = archive.fileobj.read(512)
                    if len(block) != 512:
                        raise EOFError
                    extended = bool(block[504])
            self.offset_data = archive.fileobj.tell()
            archive.offset = self.offset_data + ((self.size + 511) // 512) * 512
            self.skipped = True
            return self
        return super()._proc_member(archive)


def _validate_withdrawn(value: Any) -> None:
    valid = isinstance(value, str) and _OSV_TIMESTAMP.fullmatch(value) is not None
    if valid:
        try:
            datetime.fromisoformat(value.upper())
        except ValueError:
            valid = False
    if not valid:
        raise _RecordError("Das Ubuntu-CVE-Archiv enthält einen ungültigen Rückzugszeitpunkt.")


@lru_cache(maxsize=65536)
def _valid_boundary(version: str) -> bool:
    if not _VERSION.fullmatch(version):
        return False
    try:
        return bool(_epoch(version)[1])
    except ValueError:
        return False


def _ubuntu_ranges(ranges: Any) -> _Ranges:
    if not isinstance(ranges, list):
        raise _RecordError("Das Ubuntu-CVE-Archiv enthält ungültige Versionsbereiche.")
    intervals = []
    for interval in ranges:
        if interval.get("type") != "ECOSYSTEM":
            continue
        boundaries = interval.get("events", [])
        if not isinstance(boundaries, list):
            raise _RecordError("Das Ubuntu-CVE-Archiv enthält ungültige Versionsereignisse.")
        events = []
        for event in boundaries:
            if (not isinstance(event, dict) or len(event) != 1
                    or event.keys().isdisjoint({"introduced", "fixed", "last_affected", "limit"})):
                raise _RecordError("Das Ubuntu-CVE-Archiv enthält eine unbekannte Versionsgrenze.")
            kind, version = next(iter(event.items()))
            if not isinstance(version, str) or not _valid_boundary(version):
                raise _RecordError("Das Ubuntu-CVE-Archiv enthält eine ungültige Versionsgrenze.")
            events.append((kind, version))
        intervals.append(tuple(events))
    return tuple(intervals)


def _osv_affected(version: str, ranges: Any, versions: Any) -> tuple[bool, str | None]:
    for events in ranges:
        inside = False
        for kind, boundary in events:
            if kind == "introduced":
                inside = boundary == "0" or deb_compare(version, boundary) >= 0
            elif kind == "fixed":
                if inside and deb_compare(version, boundary) < 0:
                    return True, boundary
                inside = False
            elif kind == "last_affected":
                if inside and deb_compare(version, boundary) <= 0:
                    return True, None
                inside = False
            elif kind == "limit":
                if inside and deb_compare(version, boundary) < 0:
                    return True, None
                inside = False
        if inside:
            return True, None
    return version in versions, None


@lru_cache(maxsize=65536)
def _in_ranges(version: str, ranges: _Ranges) -> bool:
    if not _valid_deb_version(version):
        raise _RecordError(_VERSIONS_ERROR)
    return _osv_affected(version, ranges, ())[0]


def _extra_versions(versions: Any, ranges: _Ranges) -> tuple[str, ...]:
    """Ausdrücklich genannte Versionen, die kein Bereich abdeckt."""
    if not isinstance(versions, list):
        raise _RecordError(_VERSIONS_ERROR)
    if (("introduced", "0"),) in ranges:
        return ()
    if not all(isinstance(version, str) for version in versions):
        raise _RecordError(_VERSIONS_ERROR)
    return tuple(dict.fromkeys(version for version in versions if not _in_ranges(version, ranges)))


def _leading_id(head: bytes) -> Any:
    """Kennung der obersten Ebene aus dem Dateianfang oder None, wenn sie dort nicht lesbar ist."""
    try:
        # Der Ausschnitt kann mitten in einem Zeichen enden, das ist kein Fehler.
        text = codecs.getincrementaldecoder("utf-8")().decode(head)
        position = _JSON_SPACE.match(text).end()
        if text[position:position + 1] != "{":
            return None
        while True:
            key, position = _JSON.raw_decode(text, _JSON_SPACE.match(text, position + 1).end())
            position = _JSON_SPACE.match(text, position).end()
            if text[position:position + 1] != ":":
                return None
            value, position = _JSON.raw_decode(text, _JSON_SPACE.match(text, position + 1).end())
            if key == "id":
                return value
            position = _JSON_SPACE.match(text, position).end()
            if text[position:position + 1] != ",":
                return None
    except (ValueError, RecursionError):
        return None


class _IndexBuilder:
    """Sammelt die Meldungen je Ubuntu-Version, Quellpaket und Versionsbereich."""

    def __init__(self) -> None:
        self.releases: dict[str, dict[str, dict[_Group, list[str]]]] = {}
        self.sizes: Counter[str] = Counter()
        self.size = 0
        self.recent: Counter[str] = Counter()
        self.recent_since = (datetime.fromtimestamp(time.time(), UTC) - timedelta(days=RECENT_DAYS)).date().isoformat()
        self.entries = 0
        self.largest = 0
        self.omitted: dict[str, int] = {}
        self.omitted_cves: set[str] = set()
        self.withdrawn: set[str] = set()
        self._ranges: dict[_Ranges, _Ranges] = {}

    def omit(self, reason: str, cve: str | None = None, entry: str = "") -> None:
        if _SOURCE_AUDIT.get():
            raise SourceError(f"{reason} Datei: {entry}." if entry else reason)
        reason = _excerpt(reason, 160)
        if reason not in self.omitted and len(self.omitted) >= MAX_NOTICE_DETAILS:
            reason = "Weitere Auslassungen ohne Einzelangaben."
        self.omitted[reason] = self.omitted.get(reason, 0) + 1
        if cve is not None:
            self.omitted_cves.add(cve)
        count = sum(self.omitted.values())
        if count > MAX_UBUNTU_OMITTED:
            raise _limit("Übersprungene Ubuntu-Meldungen", count, MAX_UBUNTU_OMITTED, "Meldungen")

    def add(self, record: Any) -> None:
        audit = _SOURCE_AUDIT.get()
        if not isinstance(record, dict):
            raise TypeError
        identifier = record.get("id", "")
        if not isinstance(identifier, str):
            raise _RecordError("Das Ubuntu-CVE-Archiv enthält eine ungültige CVE-Kennung.")
        cve = identifier.removeprefix("UBUNTU-")
        if cve == identifier or not _CVE.fullmatch(cve):
            if audit:
                audit.skipped["Keine CVE-Kennung"] += 1
            return
        if "withdrawn" in record:
            _validate_withdrawn(record["withdrawn"])
            self.withdrawn.add(cve)
            if audit:
                audit.skipped["Zurückgezogen"] += 1
            return
        # Erst vollständig prüfen, dann übernehmen: Eine fehlerhafte Meldung hinterlässt keine einzelnen Pakete.
        entries = list(self._entries(record))
        if not entries and audit:
            audit.skipped["Keine Pakete ohne Ubuntu Pro"] += 1
        published = record.get("published")
        if isinstance(published, str) and published[:10] >= self.recent_since:
            self.recent.update({release for release, _, (ranges, *_) in entries
                                if any(kind == "fixed" for events in ranges for kind, _ in events)})
        for release, name, group in entries:
            self._store(release, name, group, cve)
        self.entries += len(entries)
        if audit:
            audit.measure("Paketeinträge", self.entries, MAX_UBUNTU_ENTRIES)
        if self.entries > MAX_UBUNTU_ENTRIES:
            raise _limit("Ubuntu-Paketeinträge", self.entries, MAX_UBUNTU_ENTRIES, "Einträge")

    def _entries(self, record: dict[str, Any]) -> Iterator[tuple[str, str, _Group]]:
        score = next((item.get("score") for item in record.get("severity", []) if item.get("type") == "Ubuntu"), None)
        level = severity(score) if isinstance(score, str) else "unknown"
        affected = record.get("affected", [])
        if not isinstance(affected, list):
            raise TypeError
        for item in affected:
            package = item.get("package", {})
            # Pro-, FIPS-, Realtime- und BlueField-Pakete tragen eigene Kennungen und bleiben außen vor.
            ecosystem = _ECOSYSTEM.fullmatch(package.get("ecosystem") or "")
            if ecosystem is None:
                continue
            name = package.get("name")
            if not isinstance(name, str):
                raise TypeError
            ranges = _ubuntu_ranges(item.get("ranges", []))
            ranges = self._ranges.setdefault(ranges, ranges)
            yield ecosystem[1], name, (ranges, _extra_versions(item.get("versions", []), ranges), level)

    def _store(self, release: str, name: str, group: _Group, cve: str) -> None:
        # Die Größe der späteren Indexdatei wird mitgezählt, damit die Grenze schon den Arbeitsspeicher schützt.
        packages = self.releases.setdefault(release, {})
        added = len(cve) + 3
        groups = packages.get(name)
        if groups is None:
            groups = packages[name] = {}
            added += len(json.dumps(name)) + 6
        cves = groups.get(group)
        if cves is None:
            cves = groups[group] = []
            added += len(json.dumps(group, separators=(",", ":"))) + 4
        cves.append(cve)
        self.sizes[release] += added
        self.size += added
        if self.sizes[release] > MAX_UBUNTU_INDEX:
            raise _limit(f"Ubuntu-Index {release}", self.sizes[release], MAX_UBUNTU_INDEX, "Bytes")
        if self.size > MAX_UBUNTU_INDEX_TOTAL:
            raise _limit("Ubuntu-Index aller Versionen", self.size, MAX_UBUNTU_INDEX_TOTAL, "Bytes")

    def write(self, directory: Path) -> dict[str, dict[str, Any]]:
        audit = _SOURCE_AUDIT.get()
        if audit:
            audit.measure("Index gesamt", self.size, MAX_UBUNTU_INDEX_TOTAL)
        releases = {}
        for release in sorted(self.releases):
            packages = self.releases.pop(release)
            path = directory / f"{release}.jsonl.gz"
            size = 0
            with path.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=6, mtime=0) as stream:
                for name in sorted(packages):
                    groups = [[*group, sorted(set(cves))] for group, cves in packages[name].items()]
                    line = json.dumps([name, groups], separators=(",", ":")).encode() + b"\n"
                    size += len(line)
                    stream.write(line)
            if audit:
                audit.measure(f"Index {release}", size, MAX_UBUNTU_INDEX)
            releases[release] = {"sha256": _checksum(path), "size": path.stat().st_size, "recent": self.recent[release]}
        return releases


def _checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _read_member(stream: BinaryIO, member: tarfile.TarInfo, builder: _IndexBuilder) -> None:
    audit = _SOURCE_AUDIT.get()
    if audit:
        audit.entries += 1
    head = stream.read(_HEAD_BYTES)
    identifier = _leading_id(head)
    # USN- und LSN-Meldungen sind bis zu 14 MB groß und werden nicht gebraucht. Ist die Kennung nicht lesbar,
    # entscheidet der Dateiname.
    if (not identifier.startswith("UBUNTU-CVE-") if isinstance(identifier, str)
            else identifier is None and "cve" not in member.name.lower()):
        if audit:
            audit.skipped["Keine CVE-Kennung"] += 1
        return
    known = _CVE.search(identifier if isinstance(identifier, str) else member.name)
    cve = known[0] if known else None
    if audit:
        audit.measure("CVE-Datei", member.size, MAX_UBUNTU_MEMBER, member.name)
    if member.size > MAX_UBUNTU_MEMBER:
        builder.omit(f"{member.size} Bytes, Grenze {MAX_UBUNTU_MEMBER} Bytes. Datei: {member.name}.", cve)
        return
    data = head + stream.read()
    try:
        record = json.loads(data)
        if audit and len(data) > builder.largest:
            builder.largest = len(data)
            audit.largest_values, audit.largest_chars = _json_size(record)
        builder.add(record)
    except SourceLimitError:
        raise
    except _RecordError as exc:
        builder.omit(str(exc), cve, member.name)
    except (ValueError, TypeError, AttributeError, RecursionError):
        builder.omit("Ungültiges JSON oder Meldungsformat.", cve, member.name)


def _read_archive(source: BinaryIO, reader: _UbuntuReader, builder: _IndexBuilder) -> None:
    audit = _SOURCE_AUDIT.get()
    with tarfile.open(fileobj=reader, mode="r|", tarinfo=_UbuntuTarInfo, bufsize=64 * 1024) as archive:
        for member in archive:
            reader.check_deadline()
            archive.members.clear()
            while reader.omitted:
                builder.omit(reader.omitted.pop())
            if getattr(member, "skipped", False):
                continue
            if not member.isfile() or not member.name.endswith(".json"):
                if audit:
                    audit.skipped["Keine JSON-Datei"] += 1
                continue
            stream = archive.extractfile(member)
            if stream is None:
                raise EOFError
            _read_member(stream, member, builder)
        # Tar-Ende, Nullauffüllung und xz-Rest belegen, dass das Archiv vollständig ist.
        if archive.fileobj.tell() != archive.offset + 512 or archive.fileobj.read(512) != b"\0" * 512:
            raise EOFError
        while chunk := archive.fileobj.read(64 * 1024):
            if chunk.strip(b"\0"):
                raise ValueError
    padding = len(reader.decoder.unused_data)
    if reader.decoder.unused_data.strip(b"\0"):
        raise ValueError
    while chunk := source.read(64 * 1024):
        if chunk.strip(b"\0"):
            raise ValueError
        reader.check_deadline()
        padding += len(chunk)
    if padding % 4:
        raise ValueError


def build_ubuntu_index(
    archive: Path, directory: Path, etag: str | None = None, stop: threading.Event | None = None,
) -> UbuntuIndex:
    """Liest das Archiv einmal, schreibt den Index aller Ubuntu-Versionen nach `directory` und löscht das Archiv."""
    audit = _SOURCE_AUDIT.get()
    builder = _IndexBuilder()
    started = time.monotonic()
    total = 0
    try:
        with archive.open("rb") as source:
            reader = _UbuntuReader(source, started + UBUNTU_PARSE_SECONDS, stop)
            try:
                _read_archive(source, reader, builder)
            finally:
                total = reader.total
    except SourceError:
        raise
    except lzma.LZMAError as exc:
        if "Memory usage limit" in str(exc):
            raise SourceError(
                "Die Komprimierung des Ubuntu-CVE-Archivs überschreitet die Arbeitsspeichergrenze von 128 MiB."
            ) from exc
        raise SourceError(_DAMAGED_ERROR) from exc
    except (tarfile.TarError, EOFError, OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise SourceError(_DAMAGED_ERROR) from exc
    finally:
        _valid_boundary.cache_clear()
        _in_ranges.cache_clear()
        if audit:
            audit.measure("Entpacktes Archiv", total, MAX_UBUNTU_TAR)
            audit.measure("Entpackzeit (ms)", round((time.monotonic() - started) * 1000), UBUNTU_PARSE_SECONDS * 1000)
    if not builder.releases:
        reasons = " ".join(f"{count} × {reason}" for reason, count in sorted(builder.omitted.items()))
        raise SourceError(f"Das Ubuntu-CVE-Archiv enthält keine auswertbaren Pakete. {reasons}".strip())
    try:
        releases = builder.write(directory)
        now = time.time()
        index = UbuntuIndex(
            directory, INDEX_FORMAT, _index_limits(), etag, now, now, not builder.omitted, builder.omitted,
            sorted(builder.omitted_cves - builder.withdrawn), releases,
        )
        (directory / "manifest.json").write_bytes(index.manifest())
        archive.unlink()
    except OSError as exc:
        raise SourceError(_STORAGE_ERROR) from exc
    return index


def _load_index(directory: Path) -> UbuntuIndex | None:
    try:
        index = UbuntuIndex(directory, **json.loads((directory / "manifest.json").read_bytes()))
        usable = (
            index.format == INDEX_FORMAT and bool(index.releases)
            and all(isinstance(getattr(index, name), kind) for name, kind in _MANIFEST_TYPES.items())
            and all(isinstance(count, int) for count in index.omitted.values())
            and all(isinstance(cve, str) for cve in index.omitted_cves)
            and all(index.file(release).stat().st_size == entry["size"] and isinstance(entry["sha256"], str)
                    and isinstance(entry["recent"], int) for release, entry in index.releases.items())
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return index if usable else None


def _load_indexes(directory: Path) -> tuple[UbuntuIndex | None, UbuntuIndex | None]:
    """Der aktuelle Stand und der letzte vollständige davor."""
    try:
        names = json.loads((directory / "current.json").read_bytes())
        current, good = (
            _load_index(directory / names[key]) if _GENERATION.fullmatch(names[key] or "") else None
            for key in ("current", "good")
        )
    except (OSError, ValueError, TypeError, KeyError):
        return None, None
    return current, good


async def _publish(directory: Path, current: UbuntuIndex | None, good: UbuntuIndex | None) -> None:
    names = {"current": current and current.directory.name, "good": good and good.directory.name}
    await _store_source_file(directory / "current.json", json.dumps(names).encode())


def _intact(index: UbuntuIndex) -> bool:
    try:
        return all(_checksum(index.file(release)) == entry["sha256"] for release, entry in index.releases.items())
    except OSError:
        return False


def _prune(directory: Path, keep: set[Path]) -> None:
    for path in directory.glob("*"):
        if path.suffix == ".tmp":
            with suppress(OSError):
                path.unlink()
        elif path.is_dir() and path not in keep:
            shutil.rmtree(path, ignore_errors=True)


def _drop_old_archives(cache: Path) -> None:
    """Frühere Fassungen bewahrten das ganze Archiv samt Sicherungskopien auf."""
    for path in cache.glob(f"{_source_path(cache, UBUNTU_OSV_URL).name}*"):
        with suppress(OSError):
            path.unlink()


async def _build(archive: Path, directory: Path, etag: str | None) -> UbuntuIndex:
    stop = threading.Event()
    try:
        return await asyncio.to_thread(build_ubuntu_index, archive, directory, etag, stop)
    except asyncio.CancelledError:
        # Der Thread liefe sonst nach dem Abbruch weiter und belegte minutenlang einen Kern.
        stop.set()
        raise


async def _update(ctx: Any, directory: Path, current: UbuntuIndex | None, asked: float) -> UbuntuIndex:
    """Holt einen neuen Stand oder bestätigt den vorhandenen.

    Ein Fehlversuch gilt für alle Server, die währenddessen gewartet haben. Nach einem teuren Fehlversuch
    (ganzer Lesevorgang oder Grenze erreicht) folgt der nächste erst nach UBUNTU_RETRY_SECONDS, sofern die
    Quelle bis dahin kein anderes Archiv anbietet.
    """
    key = str(directory)
    failure = _FAILURES.get(key)
    if failure is not None:
        blocked = time.monotonic() < failure.retry_at
        if failure.at >= asked or (blocked and failure.etag is None):
            raise SourceError(failure.message)
        if not blocked:
            failure = None
    etag = failure.etag if failure is not None else None
    if (failure is None and current is not None and current.complete and current.limits == _index_limits()
            and await asyncio.to_thread(_intact, current)):
        etag = current.etag
    target = index = new_etag = None
    modified = False
    try:
        await asyncio.to_thread(_drop_old_archives, directory.parent)
        directory.mkdir(parents=True, exist_ok=True)
        target = Path(tempfile.mkdtemp(prefix="stand-", dir=directory))
        modified, new_etag = await _download(ctx, target / "archiv.tar.xz", etag)
        if modified:
            index = await _build(target / "archiv.tar.xz", target, new_etag)
        elif failure is not None or current is None:
            raise SourceError(failure.message if failure is not None else _DAMAGED_ERROR)
        else:
            index = replace(current, checked_at=time.time())
            await _store_source_file(index.directory / "manifest.json", index.manifest())
    except (SourceError, OSError) as exc:
        message = str(exc) if isinstance(exc, SourceError) else _STORAGE_ERROR
        if modified or failure is None:
            expensive = modified or isinstance(exc, SourceLimitError)
            if expensive:
                message = f"{message} {_RETRY_NOTICE}"
            now = time.monotonic()
            _FAILURES[key] = _Failure(now, now + UBUNTU_RETRY_SECONDS if expensive else now, new_etag, message)
        raise SourceError(message) from exc
    finally:
        if target is not None and (index is None or index.directory != target):
            shutil.rmtree(target, ignore_errors=True)
    _FAILURES.pop(key, None)
    return index


async def _refresh(ctx: Any, directory: Path, asked: float) -> tuple[UbuntuIndex, UbuntuIndex | None]:
    current, good = await asyncio.to_thread(_load_indexes, directory)
    if (current is not None and current.limits == _index_limits()
            and 0 <= time.time() - current.checked_at < CACHE_TTL):
        return current, good
    # Ein hart beendeter Aufbau hinterlässt seinen Ordner samt Archiv.
    keep = {item.directory for item in (current, good) if item is not None}
    await asyncio.to_thread(_prune, directory, keep | set(+_READERS))
    try:
        index = await _update(ctx, directory, current, asked)
        if current is None or index.directory != current.directory:
            if current is not None and current.complete and await asyncio.to_thread(_intact, current):
                good = current
            try:
                await _publish(directory, index, good)
            except OSError as exc:
                raise SourceError(_STORAGE_ERROR) from exc
        return index, good
    except SourceError as exc:
        previous = current or good
        if previous is None:
            raise
        age = max(0, time.time() - previous.checked_at)
        source_notice(f"Ubuntu: letzter geprüfter Stand vor {age:.0f} Sekunden. {exc}",
                      summary="Abfragen mit älterem Datenstand geprüft.")
        return previous, good if previous is current else None


def _index_directory(ctx: Any) -> Path:
    return Path(str(ctx.data_dir)) / "cve-cache" / "ubuntu-index"


@asynccontextmanager
async def _open_index(ctx: Any) -> AsyncIterator[tuple[UbuntuIndex, UbuntuIndex | None]]:
    """Liefert den aktuellen Stand und schützt ihn bis zum Ende des Abgleichs vor dem Aufräumen."""
    directory = _index_directory(ctx)
    asked = time.monotonic()
    in_use: list[Path] = []
    try:
        async with _LOCKS.setdefault(str(directory), asyncio.Lock()):
            index, good = await _refresh(ctx, directory, asked)
            in_use = [item.directory for item in (index, good) if item is not None]
            _READERS.update(in_use)
            await asyncio.to_thread(_prune, directory, set(+_READERS))
        yield index, good
    finally:
        _READERS.subtract(in_use)


async def _discard(ctx: Any, damaged: Path) -> None:
    """Streicht einen beschädigten Stand aus dem Verweis, damit er ohne ETag neu geladen wird."""
    directory = _index_directory(ctx)
    async with _LOCKS.setdefault(str(directory), asyncio.Lock()):
        indexes = await asyncio.to_thread(_load_indexes, directory)
        remaining = [index if index is not None and index.directory != damaged else None for index in indexes]
        try:
            await _publish(directory, *remaining)
        except OSError as exc:
            raise SourceError(_STORAGE_ERROR) from exc


def _index_rows(index: UbuntuIndex, release: str, names: set[bytes] | None = None) -> Iterator[tuple[str, list]]:
    try:
        with index.file(release).open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != index.releases[release]["sha256"]:
                raise _IndexDamaged(index.directory)
            source.seek(0)
            with gzip.open(source) as lines:
                for line in lines:
                    if names is None or line[1:line.index(b",")] in names:
                        name, groups = json.loads(line)
                        yield name, groups
    except (OSError, EOFError, ValueError, zlib.error) as exc:
        raise _IndexDamaged(index.directory) from exc


def _match_index(
    inventory: Inventory, index: UbuntuIndex, only: set[str] | None = None,
) -> tuple[list[dict[str, Any]], set[tuple[str, str]]]:
    """Behebbare Funde sowie Quellpaket und CVE der Lücken, für die es keine Korrektur gibt."""
    packages: dict[str, list[Package]] = {}
    for package in dict.fromkeys(inventory.packages):
        packages.setdefault(package.source, []).append(package)
    findings = []
    fixable: set[tuple[str, str]] = set()
    unfixed: set[tuple[str, str]] = set()
    for name, groups in _index_rows(index, inventory.release, {json.dumps(source).encode() for source in packages}):
        installed = {package.source_version for package in packages[name]}
        for ranges, versions, level, cves in groups:
            results = {version: _osv_affected(version, ranges, versions) for version in installed}
            affected = [(package, results[package.source_version][1]) for package in packages[name]
                        if results[package.source_version][0]]
            for cve in cves if affected else ():
                if only is not None and cve not in only:
                    continue
                for package, fixed in affected:
                    if fixed:
                        findings.append(finding(package, cve, level, fixed))
                        fixable.add((name, cve))
                    else:
                        unfixed.add((name, cve))
    return findings, unfixed - fixable


def _maintained(index: UbuntuIndex, release: str) -> bool:
    entry = index.releases.get(release)
    return entry is not None and (
        entry["recent"] >= MIN_RECENT_SHARE * max(entry["recent"] for entry in index.releases.values())
    )


def match_ubuntu_osv(
    inventory: Inventory, index: UbuntuIndex, good: UbuntuIndex | None = None,
    unrated: dict[str, int] | None = None, skipped: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Meldet Lücken, für die ein Update bereitsteht, und zählt die übrigen in `unrated`.

    Fehlen dem aktuellen Stand einzelne Meldungen, gelten für genau diese CVEs die Angaben aus `good`.
    """
    omitted = index.omitted
    if (not index.complete and good is not None and not _maintained(index, inventory.release)
            and _maintained(good, inventory.release)):
        # Gerade die Meldungen dieser Ubuntu-Version können ausgelassen sein.
        index, good = good, None
        age = max(0, time.time() - index.checked_at)
        source_notice(f"Ubuntu: Für Version {inventory.release} gilt der geprüfte Stand vor {age:.0f} Sekunden.")
    if inventory.release not in index.releases:
        raise Unsupported(
            f"Für Ubuntu {inventory.release} enthält das CVE-Archiv keine Daten. Shield kann den Stand dieses Servers "
            "deshalb nicht bewerten. Bitte prüfen, ob diese Ubuntu-Version noch allgemeine Sicherheitsupdates erhält, "
            "und sonst auf eine neuere wechseln."
        )
    if not _maintained(index, inventory.release):
        raise Unsupported(
            f"Für Ubuntu {inventory.release} erscheinen keine oder kaum noch Korrekturen ohne Ubuntu Pro. "
            "Ubuntu-Pro-Daten wertet Shield nicht aus und kann den Stand dieses Servers deshalb nicht bewerten. "
            "Bitte auf eine Ubuntu-Version wechseln, die noch allgemeine Sicherheitsupdates erhält."
        )
    findings, unfixed = _match_index(inventory, index)
    if index.omitted_cves and good is not None and inventory.release in good.releases:
        old_findings, old_unfixed = _match_index(inventory, good, set(index.omitted_cves))
        if old_findings or old_unfixed:
            findings += old_findings
            unfixed |= old_unfixed
            age = max(0, time.time() - good.checked_at)
            source_notice(f"Ubuntu: Für übersprungene Meldungen gilt der geprüfte Stand vor {age:.0f} Sekunden.")
    if unrated is not None:
        unrated.update(no_fix=len(unfixed), unimportant=0, undetermined=0, foreign=0)
    if skipped is not None:
        skipped.update(omitted)
    return findings


async def ubuntu_findings(
    ctx: Any, inventory: Inventory, unrated: dict[str, int] | None = None, skipped: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    # Beide aufbewahrten Stände können beschädigt sein. Spätestens der dritte Durchlauf liest einen frisch gebauten.
    for _ in range(3):
        async with _open_index(ctx) as (index, good):
            try:
                findings = await asyncio.to_thread(match_ubuntu_osv, inventory, index, good, unrated, skipped)
            except _IndexDamaged as exc:
                damaged = exc.directory
            else:
                # Ohne neue Korrekturen ist die Quelle veraltet. Dann fehlt auch der Maßstab für ausgelaufene Versionen.
                if (time.time() - index.built_at > timedelta(days=RECENT_DAYS).total_seconds()
                        or not any(entry["recent"] for entry in index.releases.values())):
                    source_notice(f"Ubuntu: Das CVE-Archiv nennt seit {RECENT_DAYS} Tagen keine neuen Korrekturen. "
                                  "Neue Lücken bleiben deshalb unerkannt.")
                return findings
        await _discard(ctx, damaged)
    raise SourceError(_STORAGE_ERROR)


def _read_back(index: UbuntuIndex) -> None:
    for release in index.releases:
        try:
            for _ in _index_rows(index, release):
                pass
        except _IndexDamaged as exc:
            raise SourceError(f"Der gespeicherte Index für Ubuntu {release} ist nicht lesbar.") from exc


async def audit_ubuntu(ctx: Any) -> None:
    """Baut den Index wie im Betrieb und liest ihn zurück; jede übersprungene Meldung ist ein Fehler."""
    async with _open_index(ctx) as (index, _):
        await asyncio.to_thread(_read_back, index)
