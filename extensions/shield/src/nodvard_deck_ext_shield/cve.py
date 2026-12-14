"""Installierte Pakete lokal mit öffentlichen Sicherheitsdaten der Distribution vergleichen."""

from __future__ import annotations

import asyncio
import bz2
import codecs
import hashlib
import io
import json
import logging
import lzma
import os
import re
import sys
import tarfile
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple
from urllib.parse import parse_qs, urlsplit
from xml.etree.ElementTree import TreeBuilder

import httpx
from defusedxml import ElementTree

from .antivirus import via_helper

CACHE_TTL = 24 * 60 * 60
MAX_SOURCE_BYTES = 192 * 1024 * 1024
MAX_ADVISORY_BYTES = 16 * 1024 * 1024
MAX_XML_BYTES = 320 * 1024 * 1024
MAX_OVAL_ELEMENTS = 500_000
MAX_OVAL_TEXT_CHARS = 64 * 1024 * 1024
MAX_FEDORA_PAGES = 1000
MAX_FEDORA_DATA_BYTES = 64 * 1024 * 1024
FEDORA_PAGE_SIZE = 100
MAX_UBUNTU_DOWNLOAD = 512 * 1024 * 1024
MAX_UBUNTU_TAR = 16 * 1024 * 1024 * 1024
MAX_UBUNTU_MEMBER = 64 * 1024 * 1024
MAX_UBUNTU_INDEX = 64 * 1024 * 1024
MAX_UBUNTU_INDEX_CACHE = 64 * 1024 * 1024
MAX_UBUNTU_INDEX_CACHE_ENTRIES = 128
# Je Paketeintrag; die übrigen Felder teilen sich ein eigenes Budget.
MAX_UBUNTU_JSON_VALUES = 200_000
MAX_UBUNTU_JSON_CHARS = 8 * 1024 * 1024
UBUNTU_PARSE_SECONDS = 30 * 60
SOURCE_DOWNLOAD_SECONDS = 15 * 60
UBUNTU_DOWNLOAD_SECONDS = 30 * 60
SOURCE_SCAN_SECONDS = 30 * 60
MAX_NOTICE_DETAILS = 5
MAX_NOTICE_CHARS = 2048
_SOURCE_NOTICES: ContextVar[_SourceNotices | None] = ContextVar("cve_source_notices", default=None)
_SOURCE_PAGES: ContextVar[_SourcePages | None] = ContextVar("cve_source_pages", default=None)
HELPER_CVE_VERSION = 24
DEBIAN_URL = "https://security-tracker.debian.org/tracker/data/json"
UBUNTU_OSV_URL = "https://security-metadata.canonical.com/osv/osv-all.tar.xz"
RHEL_URL = "https://security.access.redhat.com/data/oval/v2"
FEDORA_URL = "https://bodhi.fedoraproject.org/updates/"
_LOCKS: dict[str, asyncio.Lock] = {}
_UBUNTU_INDEX_LOCK = threading.RLock()
_UBUNTU_INDEX: tuple[str, OrderedDict[str, _CachedUbuntuIndex]] | None = None
# Releases ohne Meldungen haben einen eigenen Cache, damit geprüfte Stände erhalten bleiben.
_UBUNTU_MISSING_RELEASES: OrderedDict[tuple[str, str], None] = OrderedDict()
_UBUNTU_UNSUPPORTED = "Für diese Ubuntu-Version enthält das CVE-Archiv keine Daten."
_UBUNTU_DOWNLOADED: str | None = None
_CVE = re.compile(r"CVE-[0-9]{4}-[0-9]{4,}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9+._:~-]*")
_VERSION = re.compile(r"[0-9][A-Za-z0-9+.:~^_-]*")
_DEB_UPSTREAM = re.compile(r"[0-9][A-Za-z0-9.+:~-]*")
_DEB_REVISION = re.compile(r"[A-Za-z0-9+.~]+")
_JSON_SPACE = re.compile(r"[ \t\r\n]*")
_JSON_STRING_CONTENT = re.compile(r'[^"\\]*+(?:\\[\s\S][^"\\]*+)*+')
_JSON_STRING_PART = re.compile(r'(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*')
_JSON_LITERAL = re.compile(r'[^ \t\r\n{}\[\],:"]*')
_OSV_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_FOREIGN_VERSION = re.compile(r"[-+~.](?:pve|pmx)[0-9]")
_SEVERITY = {"critical": 4, "high": 3, "medium": 2, "low": 1, "unknown": 0}

INVENTORY_COMMAND = r"""set -eu
echo @@os
cat /etc/os-release
echo @@packages
if command -v dpkg-query >/dev/null 2>&1; then
    dpkg-query -W -f='${db:Status-Abbrev}\t${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\t${Architecture}\n'
elif command -v rpm >/dev/null 2>&1; then
    rpm -qa --qf 'ii \t%{NAME}\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\t%{SOURCERPM}\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\t%{ARCH}\t%{RSAHEADER:pgpsig}\n'
else
    echo @@unsupported
fi
echo @@end
"""


class SourceError(ValueError):
    """Die Datenquelle oder Paketliste lässt keine vollständige Prüfung zu."""


class Unsupported(SourceError):
    """Für diese Distribution fehlt eine passende Datenquelle."""


class SourceLimitError(SourceError):
    """Ein Gesamtbudget der Quelle ist erreicht."""


class SourceNetworkError(SourceError):
    """Die öffentliche Quelle antwortet nicht rechtzeitig."""


class _SourceScanTimeout(SourceLimitError):
    """Die gemeinsame Frist für den Quellenabgleich ist abgelaufen."""


def _limit(label: str, reached: float, limit: float, unit: str) -> SourceLimitError:
    value = reached if isinstance(reached, int) else round(reached, 3)
    return SourceLimitError(f"{label}: erreicht {value} {unit}, Grenze {limit} {unit}. Quelle unvollständig.")


@asynccontextmanager
async def _source_scan_step(
    label: str, started: float, seconds: float, monotonic: Callable[[], float],
) -> AsyncIterator[None]:
    elapsed = monotonic() - started
    deadline = asyncio.timeout(seconds - elapsed)
    if elapsed < seconds:
        try:
            async with deadline:
                yield
        except TimeoutError:
            if not deadline.expired():
                raise
        else:
            if monotonic() - started < seconds and not deadline.expired():
                return
    raise _SourceScanTimeout(str(_limit(label, max(seconds, monotonic() - started), seconds, "Sekunden")))


def _excerpt(message: str, length: int) -> str:
    return message if len(message) <= length else message[:length - 1] + "…"


class _SourceNotices:
    def __init__(self) -> None:
        self.total = 0
        self._details: dict[str, tuple[int, str, str]] = {}

    def add(self, message: str, summary: str) -> None:
        self.total += 1
        message = _excerpt(message, 220)
        key = summary or message
        if key not in self._details and len(self._details) >= MAX_NOTICE_DETAILS:
            key = summary = "weitere Hinweise zur Quelle."
            message = ""
        count, _, example = self._details.get(key, (0, summary, message))
        self._details[key] = count + 1, summary, example

    def messages(self) -> list[str]:
        messages = []
        for count, summary, example in self._details.values():
            if not example:
                messages.append(f"{count} {summary}")
            elif count == 1:
                messages.append(example)
            elif summary:
                messages.append(f"{count} {summary} ({example})")
            else:
                messages.append(f"{count} × {example}")
        return messages


def source_notice(message: str, *, summary: str = "") -> None:
    notices = _SOURCE_NOTICES.get()
    if notices is None:
        raise SourceLimitError(message)
    notices.add(message, summary)


def _cached_source(path: Path, error: SourceError, limit: int) -> bool:
    try:
        stat = path.stat()
        if not 0 < stat.st_size <= limit:
            return False
    except OSError:
        return False
    if _SOURCE_NOTICES.get() is None:
        raise error
    source_notice(
        f"{error} Letzter Stand vor {max(0, time.time() - stat.st_mtime):.0f} Sekunden.",
        summary="Abfragen mit älterem Datenstand geprüft.",
    )
    return True


class _UbuntuArchiveError(SourceError):
    def __init__(self, message: str, file_stat: os.stat_result) -> None:
        super().__init__(message)
        self.file_stat = file_stat


class _UbuntuIndexLimitError(SourceError):
    """Der Index für eine Ubuntu-Version überschreitet die Speichergrenze."""


class _UbuntuParseTimeoutError(SourceLimitError):
    """Die Frist zum Entpacken des Ubuntu-CVE-Archivs ist abgelaufen."""


class _UbuntuMemberError(SourceError):
    """Eine einzelne Ubuntu-Meldung überschreitet eine Parsergrenze."""


class _UbuntuMemberFormatError(ValueError):
    """Eine Ubuntu-Meldung enthält ungültige Angaben."""


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    source: str
    source_version: str
    arch: str
    signature: str = ""


@dataclass(frozen=True)
class Inventory:
    distro: str
    release: str
    codename: str
    packages: tuple[Package, ...]


def inventory_command() -> str:
    return via_helper(["package-inventory"], INVENTORY_COMMAND, version=HELPER_CVE_VERSION, required=False)


def parse_inventory(output: str) -> Inventory:
    if len(output) > 16 * 1024 * 1024 or "@@end" not in output.splitlines():
        raise SourceError("Die Paketliste ist unvollständig.")
    if "@@unsupported" in output.splitlines():
        raise Unsupported("Der Paketmanager wird für den CVE-Abgleich noch nicht unterstützt.")
    section = ""
    os_release: dict[str, str] = {}
    packages = []
    for line in output.splitlines():
        if line in {"@@os", "@@packages", "@@end"}:
            section = line
        elif section == "@@os":
            key, sep, value = line.partition("=")
            if sep and key in {"ID", "VERSION_ID", "VERSION_CODENAME", "UBUNTU_CODENAME"}:
                os_release[key] = value.strip().strip("\"'")
        elif section == "@@packages" and line:
            fields = line.split("\t")
            if len(fields) not in {6, 7}:
                raise SourceError("Die Paketliste hat ein unbekanntes Format.")
            state, name, version, source, source_version, arch = fields[:6]
            signature = fields[6] if len(fields) == 7 else ""
            if state[1:2] in {"U", "F", "H", "W", "t"}:
                raise SourceError("Die Paketverwaltung meldet nicht vollständig eingerichtete Pakete.")
            if state[1:2] != "i":
                continue
            if name == "gpg-pubkey":
                continue
            source = name.split(":", 1)[0] if source in {"", "(none)"} else source
            source_version = version if source_version in {"", "(none)"} else source_version
            if source.endswith(".src.rpm"):
                parts = source[:-8].rsplit("-", 2)
                if len(parts) != 3:
                    raise SourceError("Die RPM-Quellpaketangabe ist ungültig.")
                source = parts[0]
                source_version = f"{_epoch(version)[0]}:{parts[1]}-{parts[2]}"
            if (not all(_NAME.fullmatch(v) for v in (name, source, arch))
                    or not all(_VERSION.fullmatch(v) for v in (version, source_version))):
                raise SourceError("Die Paketliste enthält ungültige Paketangaben.")
            packages.append(Package(name, version, source, source_version, arch, signature))
    distro = os_release.get("ID", "")
    release = os_release.get("VERSION_ID", "")
    codename = os_release.get("VERSION_CODENAME") or os_release.get("UBUNTU_CODENAME", "")
    if not re.fullmatch(r"[a-z0-9_-]{1,40}", distro) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", release):
        raise Unsupported("Die Linux-Distribution konnte nicht eindeutig bestimmt werden.")
    if distro not in {"debian", "ubuntu", "rhel", "fedora"}:
        raise Unsupported("Für diese Linux-Distribution ist noch keine passende CVE-Datenquelle eingerichtet.")
    if distro in {"debian", "ubuntu"} and not re.fullmatch(r"[a-z]{2,30}", codename):
        raise Unsupported("Der Distributionscodename fehlt für den CVE-Abgleich.")
    if not packages:
        raise SourceError("Die Liste der installierten Pakete ist leer.")
    return Inventory(distro, release, codename, tuple(packages))


def _epoch(version: str) -> tuple[int, str]:
    if ":" not in version:
        return 0, version
    epoch, rest = version.split(":", 1)
    if not epoch.isascii() or not epoch.isdigit():
        raise SourceError("Eine Paketversion hat ein ungültiges Epoch-Feld.")
    return int(epoch), rest


def _deb_part(left: str, right: str) -> int:
    def order(char: str) -> int:
        if char == "~":
            return -1
        if not char or char.isdigit():
            return 0
        return ord(char) if char.isalpha() else ord(char) + 256

    while left or right:
        while (left and not left[0].isdigit()) or (right and not right[0].isdigit()):
            a, b = order(left[:1]), order(right[:1])
            if a != b:
                return 1 if a > b else -1
            left, right = left[1:], right[1:]
        a = re.match(r"[0-9]*", left).group()
        b = re.match(r"[0-9]*", right).group()
        left, right = left[len(a):], right[len(b):]
        a, b = a.lstrip("0"), b.lstrip("0")
        if (len(a), a) != (len(b), b):
            return 1 if (len(a), a) > (len(b), b) else -1
    return 0


def deb_compare(left: str, right: str) -> int:
    """dpkg-Reihenfolge mit Epoch, Revision, Tilde und numerischen Abschnitten."""
    a, left = _epoch(left)
    b, right = _epoch(right)
    if a != b:
        return 1 if a > b else -1
    lu, _, lr = left.rpartition("-")
    ru, _, rr = right.rpartition("-")
    if not lu:
        lu, lr = left, "0"
    if not ru:
        ru, rr = right, "0"
    return _deb_part(lu, ru) or _deb_part(lr, rr)


def _rpm_part(left: str, right: str) -> int:
    while left or right:
        left, right = left.lstrip("._+-"), right.lstrip("._+-")
        if left.startswith("~") or right.startswith("~"):
            if not left.startswith("~"):
                return 1
            if not right.startswith("~"):
                return -1
            left, right = left[1:], right[1:]
            continue
        if left.startswith("^") or right.startswith("^"):
            if not left:
                return -1
            if not right:
                return 1
            if not left.startswith("^"):
                return 1
            if not right.startswith("^"):
                return -1
            left, right = left[1:], right[1:]
            continue
        if not left or not right:
            return (bool(left) > bool(right)) - (bool(left) < bool(right))
        numeric = left[0].isdigit()
        a = re.match(r"[0-9]+" if numeric else r"[A-Za-z]+", left)
        b = re.match(r"[0-9]+" if numeric else r"[A-Za-z]+", right)
        if not a:
            raise SourceError("Eine RPM-Version hat ein unbekanntes Format.")
        if not b:
            return 1 if numeric else -1
        left, right = left[a.end():], right[b.end():]
        av, bv = a.group(), b.group()
        if numeric:
            av, bv = av.lstrip("0"), bv.lstrip("0")
            if len(av) != len(bv):
                return 1 if len(av) > len(bv) else -1
        if av != bv:
            return 1 if av > bv else -1
    return 0


def rpm_compare(left: str, right: str) -> int:
    a, left = _epoch(left)
    b, right = _epoch(right)
    if a != b:
        return 1 if a > b else -1
    lv, _, lr = left.partition("-")
    rv, _, rr = right.partition("-")
    return _rpm_part(lv, rv) or _rpm_part(lr, rr)


def severity(value: Any) -> str:
    value = str(value or "").lower().split("*", 1)[0].strip()
    value = {"important": "high", "moderate": "medium", "negligible": "low", "unimportant": "low"}.get(value, value)
    return value if value in _SEVERITY else "unknown"


def finding(package: Package, cve: str, level: Any, fixed: str | None) -> dict[str, Any]:
    return {"package": package.name, "installed_version": package.version,
            "cve": cve, "severity": severity(level), "fixed_version": fixed}


async def source_bytes(
    ctx: Any, url: str, *, max_bytes: int | None = None, reuse_on_timeout: bool = True,
) -> bytes:
    """Nur öffentliche Quellen werden gespeichert, niemals Paketlisten."""
    data, _ = await _source_file(
        ctx, url, max_bytes=max_bytes, reuse_on_timeout=reuse_on_timeout,
    )
    return data


def _stage_source_file(path: Path, body: bytes, stamp: int | None = None) -> Path:
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(body)
        if stamp is not None:
            os.utime(temp, ns=(stamp, stamp))
        return temp
    except OSError:
        if temp is not None:
            with suppress(OSError):
                temp.unlink(missing_ok=True)
        raise


async def _store_source_file(path: Path, body: bytes, stamp: int | None = None) -> int:
    def discard(task: asyncio.Task[Path]) -> None:
        with suppress(OSError, asyncio.CancelledError):
            task.result().unlink(missing_ok=True)

    writer = asyncio.create_task(asyncio.to_thread(_stage_source_file, path, body, stamp))
    try:
        temp = await asyncio.shield(writer)
    except asyncio.CancelledError:
        writer.add_done_callback(discard)
        raise
    try:
        mtime_ns = temp.stat().st_mtime_ns
        temp.replace(path)
        return mtime_ns
    finally:
        with suppress(OSError):
            temp.unlink(missing_ok=True)


def _source_path(directory: Path, url: str) -> Path:
    return directory / hashlib.sha256(url.encode()).hexdigest()


class _SourcePages:
    def __init__(self, url: Callable[[int], str], max_pages: int) -> None:
        self.url = url
        self.max_pages = max_pages
        self.stamp = 0
        self.count = 0
        self.marker: Path | None = None

    def prepare(self, directory: Path, limit: int) -> None:
        if self.marker is not None:
            return
        self.marker = _source_path(directory, self.url(1)).with_suffix(".pages")
        # Die Seiten einer vollständigen Abfrage tragen denselben Zeitstempel.
        # Eine fehlende oder ersetzte Seite macht den ganzen Satz ungültig.
        try:
            marker_stat = self.marker.stat()
            if 0 < marker_stat.st_size <= 16 and 0 <= time.time() - marker_stat.st_mtime < CACHE_TTL:
                count = int(self.marker.read_bytes())
                stamp = marker_stat.st_mtime_ns
                if 1 <= count <= self.max_pages:
                    for page in range(1, count + 1):
                        stat = _source_path(directory, self.url(page)).stat()
                        if stat.st_mtime_ns != stamp or not 0 < stat.st_size <= limit:
                            break
                    else:
                        self.stamp, self.count = stamp, count
                        return
        except (OSError, ValueError):
            pass
        # Auf Windows speichert das Dateisystem Zeitstempel in Schritten von 100 ns.
        self.stamp = time.time_ns() // 100 * 100

    async def load(self, ctx: Any, page: int, loader: Callable[[Any, str], Awaitable[Any]]) -> Any:
        token = _SOURCE_PAGES.set(self)
        try:
            return await loader(ctx, self.url(page))
        finally:
            _SOURCE_PAGES.reset(token)

    async def complete(self, count: int) -> None:
        if self.marker is not None and not self.count:
            with suppress(OSError):
                await _store_source_file(self.marker, str(count).encode(), self.stamp)


async def _source_file(
    ctx: Any, url: str, *, max_bytes: int | None = None, reuse_on_timeout: bool = True,
) -> tuple[bytes, int]:
    limit = MAX_SOURCE_BYTES if max_bytes is None else min(max_bytes, MAX_SOURCE_BYTES)
    directory = Path(str(ctx.data_dir)) / "cve-cache"
    path = _source_path(directory, url)
    pages = _SOURCE_PAGES.get()
    if pages is not None and pages.marker is None:
        await asyncio.to_thread(pages.prepare, directory, limit)
    async with _LOCKS.setdefault(str(path), asyncio.Lock()):
        try:
            stat = path.stat()
            reusable = (stat.st_mtime_ns == pages.stamp and pages.count > 0 if pages is not None
                        else 0 <= time.time() - stat.st_mtime < CACHE_TTL)
            if reusable and stat.st_size <= limit:
                return await asyncio.to_thread(path.read_bytes), stat.st_mtime_ns
        except OSError:
            pass
        if pages is not None and pages.count:
            raise SourceLimitError("Der CVE-Seitensatz im Zwischenspeicher wurde während der Prüfung geändert.")
        started = time.monotonic()
        buffer = io.BytesIO()
        deadline = asyncio.timeout(SOURCE_DOWNLOAD_SECONDS)
        try:
            async with deadline, ctx.http.stream("GET", url, timeout=60.0, follow_redirects=False) as response:
                if response.status_code != 200:
                    raise SourceError(f"Die öffentliche CVE-Datenquelle antwortet mit HTTP {response.status_code}.")
                async for chunk in response.aiter_bytes(64 * 1024):
                    if time.monotonic() - started > SOURCE_DOWNLOAD_SECONDS:
                        raise _limit("CVE-Downloadzeit", time.monotonic() - started, SOURCE_DOWNLOAD_SECONDS, "Sekunden")
                    reached = buffer.tell() + len(chunk)
                    if reached > limit:
                        raise _limit("CVE-Download", reached, limit, "Bytes")
                    buffer.write(chunk)
        except (SourceLimitError, TimeoutError, httpx.TimeoutException) as exc:
            buffer.close()
            if isinstance(exc, SourceLimitError):
                error = exc
            elif isinstance(exc, TimeoutError) and deadline.expired():
                error = _limit("CVE-Downloadzeit", time.monotonic() - started, SOURCE_DOWNLOAD_SECONDS, "Sekunden")
            else:
                error = SourceNetworkError(
                    "Die öffentliche CVE-Datenquelle antwortet nicht rechtzeitig. Bitte die Internetverbindung prüfen."
                )
            paginated = "page" in parse_qs(urlsplit(url).query)
            if (not paginated and (reuse_on_timeout or not isinstance(error, SourceNetworkError))
                    and _cached_source(path, error, limit)):
                return await asyncio.to_thread(path.read_bytes), path.stat().st_mtime_ns
            raise error from None
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError("Die öffentliche CVE-Datenquelle ist derzeit nicht erreichbar.") from exc
        if not buffer.tell():
            raise SourceError("Die öffentliche CVE-Datenquelle liefert eine leere Antwort.")
        body = buffer.getvalue()
        buffer.close()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            return body, await _store_source_file(path, body, pages.stamp if pages is not None else None)
        except OSError as exc:
            raise SourceError("Der lokale Zwischenspeicher für CVE-Daten ist nicht beschreibbar.") from exc


async def source_json(ctx: Any, url: str) -> Any:
    if url == DEBIAN_URL:
        body = await source_bytes(ctx, url)
    else:
        body = await source_bytes(ctx, url, max_bytes=MAX_ADVISORY_BYTES, reuse_on_timeout=False)
    try:
        return await asyncio.to_thread(json.loads, body)
    except (ValueError, RecursionError) as exc:
        raise SourceError("Die öffentliche CVE-Datenquelle liefert ungültiges JSON.") from exc


def _same_ubuntu_archive(current: os.stat_result, previous: os.stat_result) -> bool:
    return (os.path.samestat(current, previous)
            and current.st_mtime_ns == previous.st_mtime_ns
            and current.st_size == previous.st_size)


def _ubuntu_good_archive(path: Path, release: str) -> Path:
    return path.with_suffix(f".{release}.good")


def _remember_ubuntu_archive(path: Path, file_stat: os.stat_result, release: str) -> None:
    good = _ubuntu_good_archive(path, release)
    temp = good.with_suffix(".good.tmp")
    with _UBUNTU_INDEX_LOCK:
        try:
            if good.exists() and _same_ubuntu_archive(good.stat(), file_stat):
                return
            temp.unlink(missing_ok=True)
            os.link(path, temp)
            if _same_ubuntu_archive(temp.stat(), file_stat):
                temp.replace(good)
        except OSError:
            pass
        finally:
            with suppress(OSError):
                temp.unlink(missing_ok=True)


async def ubuntu_source(
    ctx: Any, *, refresh: os.stat_result | None = None, verify: Callable[[Path], bool | None] | None = None,
    release: str | None = None,
) -> tuple[Path, bool]:
    """Liefert den Archivpfad und ob das Archiv aus dem Zwischenspeicher stammt."""
    directory = Path(str(ctx.data_dir)) / "cve-cache"
    path = directory / hashlib.sha256(UBUNTU_OSV_URL.encode()).hexdigest()
    async with _LOCKS.setdefault(str(path), asyncio.Lock()):
        try:
            stat = path.stat()
            if (0 <= time.time() - stat.st_mtime < CACHE_TTL and 0 < stat.st_size <= MAX_UBUNTU_DOWNLOAD
                    and (refresh is None or not _same_ubuntu_archive(stat, refresh))):
                return path, True
        except OSError:
            pass
        temp = path.with_suffix(".tmp")
        total = 0
        started = time.monotonic()
        deadline = asyncio.timeout(UBUNTU_DOWNLOAD_SECONDS)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            async with deadline, ctx.http.stream("GET", UBUNTU_OSV_URL, timeout=60.0, follow_redirects=False) as response:
                if response.status_code != 200:
                    raise SourceError(
                        f"Die Ubuntu-CVE-Datenquelle antwortet mit HTTP {response.status_code}. "
                        "Bitte später erneut prüfen."
                    )
                with temp.open("wb") as stream:
                    async for chunk in response.aiter_bytes(64 * 1024):
                        if time.monotonic() - started > UBUNTU_DOWNLOAD_SECONDS:
                            raise _limit("Ubuntu-Downloadzeit", time.monotonic() - started, UBUNTU_DOWNLOAD_SECONDS, "Sekunden")
                        total += len(chunk)
                        if total > MAX_UBUNTU_DOWNLOAD:
                            raise _limit("Ubuntu-Download", total, MAX_UBUNTU_DOWNLOAD, "Bytes")
                        await asyncio.to_thread(stream.write, chunk)
                if not total:
                    raise SourceError("Das Ubuntu-CVE-Archiv ist leer. Bitte später erneut prüfen.")
            verified = temp.stat() if verify is not None and await asyncio.to_thread(verify, temp) else None
            temp.replace(path)
            if verified is not None and release is not None:
                await asyncio.to_thread(_remember_ubuntu_archive, path, verified, release)
        except SourceLimitError as exc:
            if _cached_source(path, exc, MAX_UBUNTU_DOWNLOAD):
                return path, True
            raise
        except SourceError:
            raise
        except (TimeoutError, httpx.TimeoutException) as exc:
            if isinstance(exc, TimeoutError) and deadline.expired():
                error = _limit("Ubuntu-Downloadzeit", time.monotonic() - started, UBUNTU_DOWNLOAD_SECONDS, "Sekunden")
            else:
                error = SourceNetworkError(
                    "Der Download des Ubuntu-CVE-Archivs wurde unterbrochen. "
                    "Bitte die Internetverbindung prüfen und es erneut versuchen."
                )
            if _cached_source(path, error, MAX_UBUNTU_DOWNLOAD):
                return path, True
            raise error from None
        except ConnectionError as exc:
            raise SourceError(
                "Der Download des Ubuntu-CVE-Archivs wurde unterbrochen. "
                "Bitte die Internetverbindung prüfen und später erneut prüfen."
            ) from exc
        except OSError as exc:
            raise SourceError(
                "Das Ubuntu-CVE-Archiv konnte nicht zwischengespeichert werden. "
                "Bitte freien Speicherplatz und Schreibrechte im Deck-Datenordner prüfen."
            ) from exc
        except Exception as exc:
            raise SourceError(
                "Der Download des Ubuntu-CVE-Archivs ist fehlgeschlagen oder wurde unterbrochen. "
                "Bitte die Internetverbindung prüfen und später erneut prüfen."
            ) from exc
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
        return path, False


def match_debian(inventory: Inventory, data: Any, unrated: dict[str, int] | None = None) -> list[dict[str, Any]]:
    """Meldet nur Einträge, deren Korrekturversion neuer ist als die installierte.

    Den Rest zählt `unrated`: no_fix, unimportant, undetermined und foreign (Pakete nicht aus Debian).
    """
    if not isinstance(data, dict) or not data:
        raise SourceError("Die Debian-Sicherheitsdaten sind leer oder ungültig.")
    findings = []
    seen: dict[str, set[tuple[str, str]]] = {"no_fix": set(), "unimportant": set(), "undetermined": set(), "foreign": set()}
    covered = False
    for records in data.values():
        if not isinstance(records, dict):
            raise SourceError("Die Debian-Sicherheitsdaten haben ein unbekanntes Format.")
        if any(inventory.codename in row.get("releases", {}) for row in records.values() if isinstance(row, dict)):
            covered = True
            break
    if not covered:
        raise Unsupported("Für diese Debian-Version enthält der Security Tracker keine Daten.")
    for package in inventory.packages:
        for cve, record in data.get(package.source, {}).items():
            if not _CVE.fullmatch(cve):
                continue
            release = record.get("releases", {}).get(inventory.codename)
            if not isinstance(release, dict):
                continue
            status = release.get("status")
            fixed = release.get("fixed_version")
            if fixed == "0":
                continue
            if fixed and (not isinstance(fixed, str) or not _VERSION.fullmatch(fixed)):
                raise SourceError("Die Debian-Sicherheitsdaten enthalten eine ungültige Korrekturversion.")
            key = (package.source, cve)
            if status not in {"resolved", "open"}:
                bucket = "undetermined"
            elif not fixed:
                bucket = "no_fix"
            elif deb_compare(package.source_version, fixed) < 0:
                bucket = "finding"
            else:
                continue
            if _FOREIGN_VERSION.search(package.source_version):
                seen["foreign"].add(key)
            elif bucket == "finding":
                findings.append(finding(package, cve, release.get("urgency"), fixed))
            else:
                seen[bucket].add(key)
                if bucket == "no_fix" and str(release.get("urgency") or "").lower().startswith("unimportant"):
                    seen["unimportant"].add(key)
    if unrated is not None:
        unrated.update({name: len(keys) for name, keys in seen.items()})
    return findings


def _omit_ubuntu_member(omitted: dict[str, int], reason: str, count: int = 1) -> None:
    reason = _excerpt(reason, 160)
    if reason not in omitted and len(omitted) >= MAX_NOTICE_DETAILS:
        reason = "Weitere Auslassungen ohne Einzelangaben."
    omitted[reason] = omitted.get(reason, 0) + count


class _UbuntuReader:
    def __init__(self, source: Any, deadline: float) -> None:
        self.source = source
        self.deadline = deadline
        self.decoder = lzma.LZMADecompressor(memlimit=128 * 1024 * 1024)
        self.total = 0
        self.started = deadline - UBUNTU_PARSE_SECONDS
        self.omitted: dict[str, int] = {}

    def check_deadline(self) -> None:
        now = time.monotonic()
        if now > self.deadline:
            raise _UbuntuParseTimeoutError(
                str(_limit("Ubuntu-Archivzeit", now - self.started, UBUNTU_PARSE_SECONDS, "Sekunden"))
            )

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
    def _proc_member(self, archive: Any) -> Any:
        if self.size > MAX_UBUNTU_TAR:
            raise _limit("Ubuntu-TAR-Datei", self.size, MAX_UBUNTU_TAR, "Bytes")
        if self.size > MAX_UBUNTU_MEMBER and self.type not in {tarfile.REGTYPE, tarfile.AREGTYPE}:
            reader = archive.fileobj.fileobj
            reason = f"Archivangaben ({self.size} Bytes, Grenze {MAX_UBUNTU_MEMBER} Bytes). Datei {self.name}."
            _omit_ubuntu_member(reader.omitted, reason)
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


class _UbuntuJson:
    def __init__(
        self, stream: BinaryIO, reader: _UbuntuReader, reserve_work: Callable[[int, bool], bool] | None = None,
    ) -> None:
        self.stream = stream
        self.reader = reader
        self.decoder = codecs.getincrementaldecoder("utf-8-sig")()
        self.buffer = ""
        self.offset = 0
        self.values_left = MAX_UBUNTU_JSON_VALUES
        self.chars_left = MAX_UBUNTU_JSON_CHARS
        self.reserve_work = reserve_work
        self.work = 0
        self.in_affected = False
        self.affected_error: _UbuntuMemberError | None = None

    def _fill(self) -> bool:
        self.reader.check_deadline()
        while True:
            data = self.stream.read(64 * 1024)
            chunk = self.decoder.decode(data, final=not data)
            if chunk or not data:
                break
        self.buffer = self.buffer[self.offset:] + chunk
        self.offset = 0
        return bool(chunk)

    def _peek(self) -> str:
        while True:
            self.offset = _JSON_SPACE.match(self.buffer, self.offset).end()
            if self.offset < len(self.buffer):
                return self.buffer[self.offset]
            if not self._fill():
                return ""

    def _expect(self, char: str) -> None:
        if self._peek() != char:
            raise ValueError
        self.offset += 1

    def _omit(self, message: str) -> bool:
        error = _UbuntuMemberError(message)
        if not self.in_affected:
            raise error
        # Den Rest syntaktisch lesen, damit ein späteres Rückzugsfeld noch zählt.
        if self.affected_error is None:
            self.affected_error = error
        return False

    def _grow(self, size: int) -> bool:
        reached = self.work + size
        if self.reserve_work is not None and not self.reserve_work(reached, True):
            return self._omit(
                f"Eine Meldung überschreitet das gemeinsame Ubuntu-CVE-Speicherbudget ({MAX_UBUNTU_INDEX_CACHE} Bytes)."
            )
        self.work = reached
        return True

    def _count(self, *, key: bool = False) -> bool:
        self.values_left -= 1
        if self.values_left < 0:
            return self._omit(
                f"Ein Eintrag enthält zu viele JSON-Werte (erreicht: {MAX_UBUNTU_JSON_VALUES - self.values_left}, "
                f"Grenze: {MAX_UBUNTU_JSON_VALUES})."
            )
        # Spielraum für Container, Referenzen und die gleichzeitige Umwandlung in Tupel.
        return self._grow(192 if key else 96)

    def _scalar(self, quoted: bool, keep: bool = True) -> Any:
        pattern = _JSON_STRING_CONTENT if quoted else _JSON_LITERAL
        parts = ['"'] if quoted else []
        if quoted:
            self.offset += 1
        pending = ""
        length = 0
        work = self.work
        while True:
            end = pattern.match(self.buffer, self.offset).end()
            if quoted:
                finished = self.buffer[end:end + 1] == '"'
                if finished:
                    end += 1
            else:
                finished = end < len(self.buffer)
            length += end - self.offset
            if keep:
                self.chars_left -= end - self.offset
                if self.chars_left < 0:
                    keep = self._omit(
                        f"Ein Eintrag enthält zu viel JSON-Text (erreicht: {MAX_UBUNTU_JSON_CHARS - self.chars_left}, "
                        f"Grenze: {MAX_UBUNTU_JSON_CHARS} Zeichen)."
                    )
                else:
                    self.work = work
                    keep = self._grow(length * 12)
                if not keep and quoted:
                    parts.clear()
            if not keep and not quoted and length > MAX_UBUNTU_JSON_CHARS:
                raise _UbuntuMemberError(
                    f"Ein Eintrag enthält zu viel JSON-Text (erreicht: {length}, "
                    f"Grenze: {MAX_UBUNTU_JSON_CHARS} Zeichen)."
                )
            if not keep and not quoted and self.reserve_work is not None and not self.reserve_work(work + length * 12, True):
                raise _UbuntuMemberError(
                    f"Ein JSON-Wert überschreitet das gemeinsame Ubuntu-CVE-Speicherbudget ({MAX_UBUNTU_INDEX_CACHE} Bytes)."
                )
            piece = self.buffer[self.offset:end]
            if quoted:
                pending += piece[:-1] if finished else piece
                valid = _JSON_STRING_PART.match(pending).end()
                pending = pending[valid:]
                if pending and (finished or len(pending) > 5 or not pending.startswith("\\")):
                    raise ValueError
            if keep or not quoted:
                parts.append(piece)
            self.offset = end
            if finished or not self._fill():
                self.work = work + (length * 4 if keep else 0)
                if not keep and quoted:
                    if not finished or pending:
                        raise ValueError
                    return None
                return json.loads("".join(parts))

    def _value(self, depth: int, keep: bool = True, fields: dict | None = None) -> Any:
        if keep:
            keep = self.affected_error is None and self._count()
        if depth > 64:
            raise _UbuntuMemberError("Ein Eintrag überschreitet die JSON-Verschachtelungstiefe von 64.")
        char = self._peek()
        if char == "{":
            result = {}
            self.offset += 1
            if self._peek() != "}":
                while True:
                    save_key = keep and self.affected_error is None and self._count(key=True)
                    if self._peek() != '"':
                        raise ValueError
                    key = self._scalar(quoted=True, keep=save_key)
                    self._expect(":")
                    selected = save_key and self.affected_error is None and (fields is None or key in fields)
                    value = self._value(depth + 1, selected, fields.get(key) if fields is not None else None)
                    if selected and self.affected_error is None:
                        result[key] = value
                    if self._peek() == "}":
                        break
                    self._expect(",")
            self.offset += 1
            return result
        if char == "[":
            items = []
            self.offset += 1
            if self._peek() != "]":
                while True:
                    value = self._value(depth + 1, keep, fields)
                    if keep and self.affected_error is None:
                        items.append(value)
                    if self._peek() == "]":
                        break
                    self._expect(",")
            self.offset += 1
            return items
        return self._scalar(quoted=char == '"', keep=keep)

    def _affected(
        self, ecosystems: set[str], limit: int, reserve: Callable[[int], bool] | None,
    ) -> list[_UbuntuEntry] | Exception:
        if self._peek() != "[":
            self._value(1, keep=False)
            return TypeError()
        self._expect("[")
        result = []
        reserved = 0
        error = None
        size = 0
        values_left, chars_left = self.values_left, self.chars_left
        work = self.work
        self.in_affected = True
        if self._peek() != "]":
            while True:
                self.values_left = MAX_UBUNTU_JSON_VALUES
                self.chars_left = MAX_UBUNTU_JSON_CHARS
                affected = self._value(2, keep=error is None, fields={
                    "package": {"name": None, "ecosystem": None},
                    "ranges": {"type": None, "events": None},
                    "versions": None,
                })
                error = error or self.affected_error
                package = affected.get("package", {}) if isinstance(affected, dict) else None
                if error is None and not isinstance(package, dict):
                    error = TypeError()
                if error is None and package.get("ecosystem") in ecosystems:
                    name = package.get("name")
                    if not isinstance(name, str):
                        error = TypeError()
                    else:
                        entry = _ubuntu_entry("", "", name, affected)
                        del affected, package
                        self.work = work
                        entry_size = _ubuntu_entry_size(entry) + sys.getsizeof((None,)) - sys.getsizeof(())
                        size += entry_size
                        if entry.error:
                            error = _UbuntuMemberFormatError(entry.error)
                        elif size > limit:
                            error = _UbuntuMemberError(
                                f"Eine Meldung überschreitet die Speichergrenze für den Ubuntu-CVE-Index ({limit} Bytes)."
                            )
                        elif reserve is None or reserve(entry_size):
                            result.append(entry)
                            reserved += entry_size
                        del entry
                affected = package = None
                self.work = work
                if error is not None and result:
                    result.clear()
                    if reserve is not None:
                        reserve(-reserved)
                    reserved = 0
                if self._peek() == "]":
                    break
                self._expect(",")
        self.offset += 1
        self.in_affected = False
        self.affected_error = None
        self.values_left, self.chars_left = values_left, chars_left
        return result if error is None else error

    def load(
        self, ecosystems: set[str], limit: int, reserve: Callable[[int], bool] | None,
    ) -> dict[str, Any]:
        result = {}
        self._expect("{")
        if self._peek() != "}":
            while True:
                self._count(key=True)
                if self._peek() != '"':
                    raise ValueError
                key = self._scalar(quoted=True)
                self._expect(":")
                if key == "affected" and not result.get("withdrawn"):
                    result[key] = self._affected(ecosystems, limit, reserve)
                else:
                    keep = key in {"id", "severity", "withdrawn"}
                    value = self._value(1, keep)
                    if key == "withdrawn":
                        _validate_ubuntu_withdrawn(value)
                    if keep:
                        result[key] = value
                if self._peek() == "}":
                    break
                self._expect(",")
        self.offset += 1
        if self._peek():
            raise ValueError
        affected = result.get("affected")
        if isinstance(affected, Exception) and not result.get("withdrawn"):
            raise affected
        return result


def _validate_ubuntu_withdrawn(value: Any) -> None:
    if isinstance(value, str) and _OSV_TIMESTAMP.fullmatch(value):
        try:
            datetime.fromisoformat(value.upper())
        except ValueError:
            pass
        else:
            return
    raise _UbuntuMemberFormatError("Das Ubuntu-CVE-Archiv enthält einen ungültigen Rückzugszeitpunkt.")


def _read_ubuntu_json(
    stream: BinaryIO, size: int, reader: _UbuntuReader, ecosystems: set[str], limit: int,
    reserve: Callable[[int], bool] | None = None,
    reserve_work: Callable[[int, bool], bool] | None = None,
) -> Any:
    # Jeder JSON-Wert benötigt mindestens ein Byte.
    if (size <= min(64 * 1024, MAX_UBUNTU_JSON_VALUES, MAX_UBUNTU_JSON_CHARS)
            and (reserve_work is None or reserve_work(size * 96, False))):
        result = json.loads(stream.read(size))
        if isinstance(result, dict) and "withdrawn" in result:
            _validate_ubuntu_withdrawn(result["withdrawn"])
        return result
    return _UbuntuJson(stream, reader, reserve_work).load(ecosystems, limit, reserve)


@contextmanager
def _ubuntu_archive(body: bytes | Path) -> Iterator[tuple[BinaryIO, os.stat_result | None]]:
    with (body.open("rb") if isinstance(body, Path) else io.BytesIO(body)) as source:
        file_stat = os.fstat(source.fileno()) if isinstance(body, Path) else None
        try:
            yield source, file_stat
        except (_UbuntuArchiveError, _UbuntuIndexLimitError, SourceLimitError, Unsupported):
            raise
        except SourceError as exc:
            if file_stat is None:
                raise
            raise _UbuntuArchiveError(str(exc), file_stat) from exc


_UbuntuRanges = tuple[tuple[tuple[str, str], ...], ...]


class _UbuntuEntry(NamedTuple):
    cve: str
    level: str
    package: str
    ranges: _UbuntuRanges
    versions: tuple[str, ...]
    error: str | None = None


class _CachedUbuntuIndex(NamedTuple):
    records: tuple[_UbuntuEntry, ...]
    size: int
    skipped: tuple[tuple[str, int], ...] = ()
    checked_at: float = 0


def _ubuntu_ranges(ranges: Any) -> _UbuntuRanges:
    if not isinstance(ranges, list):
        raise SourceError("Das Ubuntu-CVE-Archiv enthält ungültige Versionsbereiche.")
    intervals = []
    for interval in ranges:
        if interval.get("type") != "ECOSYSTEM":
            continue
        boundaries = interval.get("events", [])
        if not isinstance(boundaries, list):
            raise SourceError("Das Ubuntu-CVE-Archiv enthält ungültige Versionsereignisse.")
        events = []
        for event in boundaries:
            if (not isinstance(event, dict) or len(event) != 1
                    or event.keys().isdisjoint({"introduced", "fixed", "last_affected", "limit"})):
                raise SourceError("Das Ubuntu-CVE-Archiv enthält eine unbekannte Versionsgrenze.")
            kind, version = next(iter(event.items()))
            message = "Das Ubuntu-CVE-Archiv enthält eine ungültige Versionsgrenze."
            if not isinstance(version, str) or not _VERSION.fullmatch(version):
                raise SourceError(message)
            try:
                _, upstream = _epoch(version)
            except ValueError as exc:
                raise SourceError(message) from exc
            if not upstream:
                raise SourceError(message)
            events.append((kind, version))
        intervals.append(tuple(events))
    return tuple(intervals)


def _valid_ubuntu_version(version: Any) -> bool:
    if not isinstance(version, str):
        return False
    try:
        _, upstream = _epoch(version)
    except ValueError:
        return False
    base, dash, revision = upstream.rpartition("-")
    if not dash:
        return bool(_DEB_UPSTREAM.fullmatch(upstream))
    return bool(_DEB_UPSTREAM.fullmatch(base) and _DEB_REVISION.fullmatch(revision))


def _ubuntu_entry(cve: str, level: str, package: str, affected: dict[str, Any]) -> _UbuntuEntry:
    try:
        ranges = _ubuntu_ranges(affected.get("ranges", []))
        versions = affected.get("versions", [])
        if not isinstance(versions, list) or not all(_valid_ubuntu_version(version) for version in versions):
            raise SourceError("Das Ubuntu-CVE-Archiv enthält eine ungültige Versionsliste.")
    except SourceError as exc:
        return _UbuntuEntry(cve, level, package, (), (), str(exc))
    except (AttributeError, TypeError):
        return _UbuntuEntry(cve, level, package, (), (), "Das Ubuntu-CVE-Archiv enthält ungültige Versionsbereiche.")
    return _UbuntuEntry(cve, level, package, ranges, tuple(versions))


def _ubuntu_record_entries(record: Any, ecosystems: set[str]) -> Iterator[_UbuntuEntry]:
    if not isinstance(record, dict):
        raise TypeError
    identifier = record.get("id", "")
    if not identifier.startswith("UBUNTU-CVE-") or record.get("withdrawn"):
        return
    cve = identifier.removeprefix("UBUNTU-")
    if not _CVE.fullmatch(cve):
        return
    score = next((item.get("score") for item in record.get("severity", []) if item.get("type") == "Ubuntu"), None)
    level = severity(score) if isinstance(score, str) else "unknown"
    packages = record.get("affected", [])
    if not isinstance(packages, list):
        raise TypeError
    if packages and isinstance(packages[0], _UbuntuEntry):
        packages.reverse()
        while packages:
            yield packages.pop()._replace(cve=cve, level=level)
        return
    for affected in packages:
        package = affected.get("package", {})
        if package.get("ecosystem") in ecosystems:
            name = package.get("name")
            if not isinstance(name, str):
                raise TypeError
            entry = _ubuntu_entry(cve, level, name, affected)
            if entry.error:
                raise _UbuntuMemberFormatError(entry.error)
            yield entry


def _ubuntu_entry_size(value: Any) -> int:
    size = sys.getsizeof(value)
    if isinstance(value, tuple):
        size += sum(_ubuntu_entry_size(item) for item in value)
    return size


def _ubuntu_cache_entry_size(release: str, index: _CachedUbuntuIndex) -> int:
    return (sys.getsizeof(release) + sys.getsizeof(index) + sys.getsizeof(index.size) + index.size
            + _ubuntu_entry_size(index.skipped) + sys.getsizeof(index.checked_at))


def _ubuntu_cache_size() -> int:
    if _UBUNTU_INDEX is None:
        return 0
    key, cached = _UBUNTU_INDEX
    return (
        sys.getsizeof(_UBUNTU_INDEX) + sys.getsizeof(key) + sys.getsizeof(cached)
        + sum(_ubuntu_cache_entry_size(version, entry) for version, entry in cached.items())
    )


def _trim_ubuntu_cache(size: int, budget: int, *, keep: str | None = None) -> int:
    global _UBUNTU_INDEX

    if _UBUNTU_INDEX is None:
        return 0
    cached = _UBUNTU_INDEX[1]
    while cached and size > budget:
        version = next((version for version in cached if version != keep), None)
        if version is None:
            break
        mapping_size = sys.getsizeof(cached)
        entry = cached.pop(version)
        size -= _ubuntu_cache_entry_size(version, entry) + mapping_size - sys.getsizeof(cached)
    if not cached:
        _UBUNTU_INDEX = None
        return 0
    return size


def _cache_ubuntu_index(key: str, release: str, index: _CachedUbuntuIndex) -> None:
    global _UBUNTU_INDEX

    candidate = key, OrderedDict(((release, index),))
    overhead = sys.getsizeof(candidate) + sys.getsizeof(key)
    size = _ubuntu_cache_entry_size(release, index)
    if overhead + sys.getsizeof(candidate[1]) + size > MAX_UBUNTU_INDEX_CACHE:
        return
    if _UBUNTU_INDEX is None or _UBUNTU_INDEX[0] != key:
        _UBUNTU_INDEX = candidate
        return

    cached = _UBUNTU_INDEX[1]
    if len(cached) >= MAX_UBUNTU_INDEX_CACHE_ENTRIES:
        cached.popitem(last=False)
    cached[release] = index
    _trim_ubuntu_cache(_ubuntu_cache_size(), MAX_UBUNTU_INDEX_CACHE)
    if len(cached) <= 1:
        # Die alte Zuordnung kann nach dem Verwerfen Speicher reserviert halten.
        _UBUNTU_INDEX = candidate


def _ubuntu_index(
    body: bytes | Path, release: str, skipped: dict[str, int] | None = None, *,
    refresh_needed: list[os.stat_result] | None = None, downloaded: bool = False, remember: bool = True,
) -> tuple[tuple[_UbuntuEntry, ...], os.stat_result | None]:
    global _UBUNTU_DOWNLOADED, _UBUNTU_INDEX

    with _UBUNTU_INDEX_LOCK, _ubuntu_archive(body) as (source, file_stat):
        digest = hashlib.sha256()
        size = 0
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UBUNTU_DOWNLOAD:
                error = _limit("Ubuntu-Archiveingang", size, MAX_UBUNTU_DOWNLOAD, "Bytes")
                if skipped is None:
                    raise error
                previous = _UBUNTU_INDEX[1].get(release) if _UBUNTU_INDEX is not None else None
                if previous is None:
                    skipped[f"Quelle unvollständig: {error}"] = 1
                    return (), file_stat
                skipped.update(previous.skipped)
                age = max(0, time.time() - previous.checked_at)
                skipped[f"Quelle unvollständig: {error} Letzter geprüfter Index vor {age:.0f} Sekunden."] = 1
                return previous.records, file_stat
            digest.update(chunk)
        key = digest.hexdigest()
        missing_key = key, release
        if missing_key in _UBUNTU_MISSING_RELEASES:
            _UBUNTU_MISSING_RELEASES.move_to_end(missing_key)
            if downloaded:
                _UBUNTU_DOWNLOADED = key
            raise Unsupported(_UBUNTU_UNSUPPORTED)
        if _UBUNTU_INDEX is not None and _UBUNTU_INDEX[0] == key and release in _UBUNTU_INDEX[1]:
            cached = _UBUNTU_INDEX[1]
            cached.move_to_end(release)
            if downloaded:
                _UBUNTU_DOWNLOADED = key
            if skipped is not None:
                skipped.update(cached[release].skipped)
            if remember and isinstance(body, Path) and file_stat is not None and not cached[release].skipped:
                _remember_ubuntu_archive(body, file_stat, release)
            return cached[release].records, file_stat
        source.seek(0)
        ecosystems = {f"Ubuntu:{release}", f"Ubuntu:{release}:LTS"}
        records = []
        index_size = sys.getsizeof(())
        record_slot_size = sys.getsizeof((None,)) - index_size
        placeholder_size = 2 * sys.getsizeof("")
        index_limit = MAX_UBUNTU_INDEX
        cache_size = _ubuntu_cache_size()
        keep = None
        if skipped is not None and _UBUNTU_INDEX is not None:
            previous = _UBUNTU_INDEX[1].get(release)
            if previous is not None:
                keep = release
                # Nur vollständige Indizes können eine Sicherung auf der Platte haben.
                if not previous.skipped and isinstance(body, Path):
                    with suppress(OSError):
                        good = body if body.suffix == ".good" else _ubuntu_good_archive(body, release)
                        if good.is_file():
                            keep = None
            del previous
        omitted: dict[str, int] = {}
        index_skipped = index_peak = 0
        invalid_members = False
        archive_complete = False
        limited_by_previous = False
        result_limit = max(index_limit, MAX_UBUNTU_INDEX_CACHE)

        def fits(reached: int, evict: bool = True) -> bool:
            nonlocal cache_size, limited_by_previous
            remaining = max(0, MAX_UBUNTU_INDEX_CACHE - reached)
            if evict and cache_size > remaining and reached <= result_limit:
                cache_size = _trim_ubuntu_cache(cache_size, remaining, keep=keep)
                limited_by_previous |= cache_size > remaining
            if not cache_size:
                return reached <= result_limit
            return cache_size <= remaining

        def reserve(entry_size: int) -> bool:
            nonlocal staged_size, staged_skipped, staged_peak
            if entry_size < 0:
                staged_size += entry_size
                return True
            reached = index_size + staged_size + entry_size
            if reached > index_limit or not fits(reached):
                staged_skipped += 1
                staged_peak = max(staged_peak, reached)
                return False
            staged_size += entry_size
            return True

        def reserve_work(size: int, evict: bool = True) -> bool:
            return fits(index_size + staged_size + size, evict)

        try:
            reader = _UbuntuReader(source, time.monotonic() + UBUNTU_PARSE_SECONDS)
            with tarfile.open(fileobj=reader, mode="r|", tarinfo=_UbuntuTarInfo) as archive:
                for member in archive:
                    reader.check_deadline()
                    archive.members.clear()
                    for reason, count in reader.omitted.items():
                        _omit_ubuntu_member(omitted, reason, count)
                    reader.omitted.clear()
                    if getattr(member, "skipped", False):
                        continue
                    if not member.isfile() or not member.name.endswith(".json"):
                        continue
                    if member.size > MAX_UBUNTU_MEMBER:
                        reason = f"{member.size} Bytes, Grenze {MAX_UBUNTU_MEMBER} Bytes. Datei: {member.name}."
                        _omit_ubuntu_member(omitted, reason)
                        continue
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise EOFError
                    staged_size = staged_skipped = staged_peak = 0
                    record_start = len(records)
                    size_before_record = index_size
                    record = None
                    try:
                        record = _read_ubuntu_json(
                            stream, member.size, reader, ecosystems, index_limit, reserve, reserve_work,
                        )
                        for entry in _ubuntu_record_entries(record, ecosystems):
                            entry_size = _ubuntu_entry_size(entry) + record_slot_size
                            if staged_size:
                                staged_size -= entry_size + placeholder_size - sys.getsizeof(entry.cve) - sys.getsizeof(entry.level)
                            reached = index_size + entry_size
                            if reached > index_limit or not fits(reached + staged_size):
                                if skipped is None:
                                    raise _UbuntuIndexLimitError("Die Ubuntu-CVE-Daten überschreiten die Speichergrenze.")
                                staged_skipped += 1
                                staged_peak = max(staged_peak, reached)
                                continue
                            index_size = reached
                            records.append(entry)
                    except (_UbuntuMemberError, ValueError, TypeError, AttributeError, RecursionError) as exc:
                        del records[record_start:]
                        index_size = size_before_record
                        if isinstance(exc, SourceError) and not isinstance(exc, _UbuntuMemberError):
                            raise
                        if not isinstance(exc, _UbuntuMemberError):
                            invalid_members = True
                        reason = (str(exc) if isinstance(exc, (_UbuntuMemberError, _UbuntuMemberFormatError))
                                  else "Ungültiges JSON oder Meldungsformat.")
                        if isinstance(exc, _UbuntuMemberError):
                            reason += f" Datei: {member.name}."
                        _omit_ubuntu_member(omitted, reason)
                    else:
                        if not record.get("withdrawn"):
                            index_skipped += staged_skipped
                            index_peak = max(index_peak, staged_peak)
                    finally:
                        del record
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
        except SourceLimitError as exc:
            if skipped is None:
                raise
            for reason, count in reader.omitted.items():
                _omit_ubuntu_member(omitted, reason, count)
            reason = f"Quelle unvollständig: {exc} Archivintegrität nicht vollständig geprüft."
            previous = _UBUNTU_INDEX[1].get(release) if _UBUNTU_INDEX is not None else None
            if previous is not None:
                records = previous.records
                omitted.update(previous.skipped)
                index_skipped = 0
                reason += f" Letzter geprüfter Index vor {max(0, time.time() - previous.checked_at):.0f} Sekunden."
            omitted[reason] = 1
        except lzma.LZMAError as exc:
            if _UBUNTU_INDEX is not None and _UBUNTU_INDEX[0] != key:
                _UBUNTU_INDEX = None
            if "Memory usage limit" in str(exc):
                raise SourceError(
                    "Die Komprimierung des Ubuntu-CVE-Archivs überschreitet die Arbeitsspeichergrenze von 128 MiB."
                ) from exc
            raise SourceError(
                "Das Ubuntu-CVE-Archiv ist beschädigt oder unvollständig. Bitte später erneut prüfen."
            ) from exc
        except (tarfile.TarError, EOFError, OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:
            if _UBUNTU_INDEX is not None and _UBUNTU_INDEX[0] != key:
                _UBUNTU_INDEX = None
            if isinstance(exc, SourceError):
                raise
            raise SourceError(
                "Das Ubuntu-CVE-Archiv ist beschädigt oder unvollständig. Bitte später erneut prüfen."
            ) from exc
        else:
            archive_complete = True
            if downloaded:
                _UBUNTU_DOWNLOADED = key
        if index_skipped:
            label = "Ubuntu-Paketeintrag" if index_skipped == 1 else "Ubuntu-Paketeinträge"
            error = _limit("Ubuntu-Index-Speichergrenze", index_peak, index_limit, "Bytes")
            omitted[f"Quelle unvollständig: {index_skipped} {label} übersprungen. {error}"] = index_skipped
        result = tuple(records)
        incomplete = any(reason.startswith("Quelle unvollständig:") for reason in omitted)
        if (refresh_needed is not None and invalid_members and archive_complete
                and file_stat is not None and _UBUNTU_DOWNLOADED != key):
            refresh_needed.append(file_stat)
        elif not omitted:
            if not result:
                if len(release) <= 32:
                    _UBUNTU_MISSING_RELEASES[missing_key] = None
                    if len(_UBUNTU_MISSING_RELEASES) > MAX_UBUNTU_INDEX_CACHE_ENTRIES:
                        _UBUNTU_MISSING_RELEASES.popitem(last=False)
                raise Unsupported(_UBUNTU_UNSUPPORTED)
            if remember and isinstance(body, Path) and file_stat is not None:
                _remember_ubuntu_archive(body, file_stat, release)
            _cache_ubuntu_index(key, release, _CachedUbuntuIndex(result, index_size, checked_at=time.time()))
        elif result and not incomplete and not limited_by_previous:
            _cache_ubuntu_index(key, release, _CachedUbuntuIndex(result, index_size, tuple(omitted.items()), time.time()))
        elif result and _UBUNTU_INDEX is not None and _UBUNTU_INDEX[0] != key and not any(
            "Archivintegrität nicht vollständig geprüft" in reason for reason in omitted
        ):
            _UBUNTU_INDEX = None
        if skipped is not None:
            skipped.update(omitted)
        return result, file_stat


def match_ubuntu_osv(
    inventory: Inventory, body: bytes | Path, skipped: dict[str, int] | None = None, *,
    refresh_needed: list[os.stat_result] | None = None, downloaded: bool = False, remember: bool = True,
) -> list[dict[str, Any]]:
    """Gleicht Pakete mit dem für die Ubuntu-Version eingelesenen OSV-Archiv ab."""
    omitted = skipped if skipped is not None else {}
    records, _ = _ubuntu_index(
        body, inventory.release, omitted, refresh_needed=refresh_needed, downloaded=downloaded, remember=remember,
    )
    if skipped is None:
        for reason in omitted:
            if reason.startswith("Quelle unvollständig:"):
                raise SourceLimitError(reason)
    return _match_ubuntu_packages(inventory, records)


def _match_ubuntu_packages(inventory: Inventory, records: tuple[_UbuntuEntry, ...]) -> list[dict[str, Any]]:
    packages: dict[str, list[Package]] = {}
    for package in dict.fromkeys(inventory.packages):
        packages.setdefault(package.source, []).append(package)
    findings = []
    for entry in records:
        for package in packages.get(entry.package, ()):
            affected_version, fixed = _osv_affected(package.source_version, entry.ranges, entry.versions)
            if affected_version:
                findings.append(finding(package, entry.cve, entry.level, fixed))
    return findings


def _osv_affected(version: str, ranges: _UbuntuRanges, versions: tuple[str, ...]) -> tuple[bool, str | None]:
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


def _local_name(element: Any) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _child(element: Any, name: str) -> Any:
    return next((child for child in element if _local_name(child) == name), None)


def _entity(value: str, rule: Any, *, version: bool = False) -> bool | None:
    if rule is None or rule.get("var_ref"):
        return None
    wanted = rule.text or ""
    operation = rule.get("operation", "equals")
    if operation == "pattern match":
        if len(wanted) > 1000:
            return None
        try:
            return bool(re.search(wanted, value))
        except re.error:
            return None
    order = rpm_compare(value, wanted) if version else (value > wanted) - (value < wanted)
    return {"equals": order == 0, "not equal": order != 0, "less than": order < 0,
            "less than or equal": order <= 0, "greater than": order > 0,
            "greater than or equal": order >= 0}.get(operation)


def _truth(values: list[bool | None], operator: str) -> bool | None:
    if not values:
        return None
    if operator == "AND":
        return False if False in values else None if None in values else True
    if operator == "OR":
        return True if True in values else None if None in values else False
    return None


class _OvalReader:
    def __init__(self, body: bytes) -> None:
        self.stream = bz2.BZ2File(io.BytesIO(body))
        self.total = 0

    def read(self, size: int) -> bytes:
        data = self.stream.read(min(size, max(1, MAX_XML_BYTES - self.total)))
        self.total += len(data)
        if self.total > MAX_XML_BYTES:
            raise _limit("RHEL-OVAL entpackt", self.total, MAX_XML_BYTES, "Bytes")
        return data


class _OvalRules:
    _NEEDED = frozenset({("definitions", "definition"), ("tests", "rpminfo_test"),
                         ("objects", "rpminfo_object"), ("states", "rpminfo_state")})

    def __init__(self) -> None:
        self.elements: dict[str, Any] = {}
        self.definitions: list[Any] = []
        self._depth = 0
        self._section = ""
        self._builder: TreeBuilder | None = None
        self._nodes = 0
        self._chars = 0

    def _count_chars(self, count: int) -> None:
        self._chars += count
        if self._chars > MAX_OVAL_TEXT_CHARS:
            raise _limit("RHEL-OVAL-Prüftexte", self._chars, MAX_OVAL_TEXT_CHARS, "Zeichen")

    def start(self, tag: str, attributes: dict[str, str]) -> None:
        self._depth += 1
        name = tag.rsplit("}", 1)[-1]
        if self._depth == 1 and name != "oval_definitions":
            raise SourceError("Die RHEL-Sicherheitsdaten haben ein unbekanntes Format.")
        if self._depth == 2:
            self._section = name
        if self._depth == 3 and (self._section, name) in self._NEEDED:
            self._builder = TreeBuilder()
        if self._builder is not None:
            self._nodes += 1
            if self._nodes > MAX_OVAL_ELEMENTS:
                raise _limit("RHEL-OVAL-Prüfdaten", self._nodes, MAX_OVAL_ELEMENTS, "XML-Knoten")
            self._count_chars(sum(len(key) + len(value) for key, value in attributes.items()))
            self._builder.start(tag, attributes)

    def data(self, text: str) -> None:
        if self._builder is not None:
            self._count_chars(len(text))
            self._builder.data(text)

    def end(self, tag: str) -> None:
        if self._builder is not None:
            node = self._builder.end(tag)
            if self._depth == 3:
                self._builder = None
                if node.get("id"):
                    self.elements[node.get("id")] = node
                if self._section == "definitions":
                    self.definitions.append(node)
        self._depth -= 1


def match_rhel_oval(inventory: Inventory, body: bytes) -> list[dict[str, Any]]:
    """Wertet OVAL-Bedingungen aus; unbekannte relevante Bedingungen bleiben Prüfprobleme."""
    rules = _OvalRules()
    parser = ElementTree.DefusedXMLParser(target=rules)
    incomplete = False
    reader = _OvalReader(body)
    try:
        while chunk := reader.read(64 * 1024):
            parser.feed(chunk)
        parser.close()
    except SourceLimitError as exc:
        source_notice(f"{exc} XML-Integrität nicht vollständig geprüft.")
        incomplete = True
    except (ValueError, OSError, EOFError, ElementTree.ParseError) as exc:
        if isinstance(exc, SourceError):
            raise
        raise SourceError("Die RHEL-Sicherheitsdaten enthalten kein gültiges OVAL-Dokument.") from exc
    finally:
        reader.stream.close()
    elements = rules.elements
    package_map: dict[str, list[Package]] = {}
    for package in inventory.packages:
        package_map.setdefault(package.name, []).append(package)
    tested: dict[str, tuple[bool | None, set[tuple[Package, str | None]]]] = {}

    def test(test_id: str) -> tuple[bool | None, set[tuple[Package, str | None]]]:
        if test_id in tested:
            return tested[test_id]
        node = elements.get(test_id)
        if node is None:
            return None, set()
        obj_ref = _child(node, "object")
        obj = elements.get(obj_ref.get("object_ref")) if obj_ref is not None else None
        if obj is None:
            return None, set()
        if _local_name(node) != "rpminfo_test":
            return None, set()
        name = _child(obj, "name")
        if name is None or name.get("var_ref"):
            return None, set()
        if name.get("operation", "equals") == "equals":
            candidates = package_map.get(name.text or "", [])
        else:
            selected = [(package, _entity(package.name, name)) for package in inventory.packages]
            if any(verdict is None for _, verdict in selected):
                return None, set()
            candidates = [package for package, verdict in selected if verdict]
        existence = node.get("check_existence", "at_least_one_exists")
        if existence == "none_exist":
            return not candidates, set()
        if not candidates:
            return False, set()
        states = [elements.get(child.get("state_ref")) for child in node if _local_name(child) == "state"]
        matches = set()
        verdicts = []
        for package in candidates:
            state_results = []
            fixes = []
            for state in states:
                if state is None:
                    state_results.append(None)
                    continue
                fields = []
                for rule in state:
                    key = _local_name(rule)
                    if key == "evr":
                        fields.append(_entity(package.version, rule, version=True))
                        if rule.get("operation") == "less than":
                            fixes.append(rule.text)
                    elif key in {"epoch", "version", "release"}:
                        epoch, evr = _epoch(package.version)
                        version, _, release = evr.partition("-")
                        value = {"epoch": str(epoch), "version": version, "release": release}[key]
                        fields.append(_entity(value, rule, version=rule.get("operation") != "pattern match"))
                    elif key == "arch":
                        fields.append(_entity(package.arch, rule))
                    elif key == "name":
                        fields.append(_entity(package.name, rule))
                    elif key == "signature_keyid":
                        signature = re.search(r"Key ID ([0-9a-fA-F]+)", package.signature)
                        fields.append(_entity(signature.group(1).lower(), rule) if signature else None)
                    else:
                        fields.append(None)
                state_results.append(_truth(fields, state.get("operator", "AND")))
            passed = _truth(state_results, node.get("state_operator", "AND")) if states else True
            verdicts.append(passed)
            if passed:
                matches.update((package, fixed) for fixed in fixes or [None])
        check = node.get("check", "all")
        verdict = _truth(verdicts, "OR" if check == "at least one" else "AND") if check in {"all", "at least one"} else None
        tested[test_id] = verdict, matches
        return verdict, matches

    def evaluate(node: Any, depth: int = 0) -> tuple[bool | None, set[tuple[Package, str | None]]]:
        if node is None or depth > 80:
            return None, set()
        kind = _local_name(node)
        if kind == "criterion":
            verdict, matches = test(node.get("test_ref", ""))
        elif kind == "extend_definition":
            definition = elements.get(node.get("definition_ref", ""))
            verdict, matches = evaluate(_child(definition, "criteria") if definition is not None else None, depth + 1)
        else:
            children = [evaluate(child, depth + 1) for child in node]
            verdict = _truth([value for value, _ in children], node.get("operator", "AND"))
            matches = set().union(*(items for value, items in children if value is True))
        if node.get("negate") in {"true", "1"}:
            verdict = not verdict if verdict is not None else None
            matches = set()
        return verdict, matches

    findings = []
    skipped_rules = 0
    if not rules.definitions:
        if incomplete:
            return []
        raise SourceError("Die RHEL-Sicherheitsdaten enthalten keine Prüfregeln.")
    for definition in rules.definitions:
        metadata = _child(definition, "metadata")
        if metadata is None:
            continue
        cves: dict[str, str] = {}
        level = next((node.text for node in metadata.iter() if _local_name(node) == "severity"), None)
        for node in metadata.iter():
            cve = node.get("ref_id", "") if _local_name(node) == "reference" else node.text or ""
            if _CVE.fullmatch(cve):
                cves[cve] = node.get("impact") or level
        if not cves:
            continue
        verdict, matches = evaluate(_child(definition, "criteria"))
        if verdict is None:
            if incomplete:
                skipped_rules += 1
                continue
            raise Unsupported("Die RHEL-OVAL-Regeln enthalten Bedingungen, die mit der Paketliste nicht prüfbar sind.")
        if not verdict:
            continue
        versions: dict[Package, str | None] = {}
        for package, fixed in matches:
            old_fixed = versions.get(package)
            if package not in versions or (fixed and (not old_fixed or rpm_compare(fixed, old_fixed) < 0)):
                versions[package] = fixed
        for package, fixed in versions.items():
            if package.name.startswith("redhat-release"):
                continue
            for cve, cve_level in cves.items():
                findings.append(finding(package, cve, cve_level, fixed))
    if skipped_rules:
        label = "Prüfregel" if skipped_rules == 1 else "Prüfregeln"
        source_notice(f"{skipped_rules} RHEL-OVAL-{label} wegen fehlender Referenzen übersprungen.")
    return findings


def match_fedora(inventory: Inventory, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    findings = []
    packages: dict[str, list[Package]] = {}
    for package in inventory.packages:
        packages.setdefault(package.source, []).append(package)
    for record in records:
        if str(record.get("release", {}).get("version")) != inventory.release:
            continue
        if record.get("status") != "stable" or record.get("type") != "security":
            continue
        cves = set(_CVE.findall(str(record.get("notes", ""))))
        for bug in record.get("bugs", []):
            cves.update(_CVE.findall(str(bug.get("title", ""))))
        level = "critical" if record.get("severity") == "urgent" else record.get("severity")
        for build in record.get("builds", []):
            if build.get("type", "rpm") != "rpm":
                continue
            parts = str(build.get("nvr", "")).rsplit("-", 2)
            if len(parts) != 3 or not re.search(rf"\.fc{re.escape(inventory.release)}(?:\.|$)", parts[2]):
                continue
            epoch = build.get("epoch") or 0
            if not isinstance(epoch, int) or epoch < 0:
                raise SourceError("Die Fedora-Sicherheitsdaten enthalten eine ungültige Epoch-Angabe.")
            fixed = f"{epoch}:{parts[1]}-{parts[2]}"
            for package in packages.get(parts[0], []):
                if rpm_compare(package.source_version, fixed) >= 0:
                    continue
                if not cves:
                    raise SourceError("Ein passendes Fedora-Sicherheitsupdate enthält keine auswertbare CVE-Kennung.")
                for cve in sorted(cves):
                    findings.append(finding(package, cve, level, fixed))
    return findings


def _fedora_page_size(updates: list[Any], budget: int) -> int:
    pending: list[Any] = [updates]
    size = 0
    while pending and size <= budget:
        value = pending.pop()
        size += sys.getsizeof(value)
        if isinstance(value, dict):
            size += sum(map(sys.getsizeof, value))
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return size


async def fedora_data(ctx: Any, release: str) -> list[dict[str, Any]]:
    records = []
    size = 0
    seen = set()
    page = 1
    pages = None
    incomplete = False
    started = time.monotonic()

    def page_url(page: int) -> str:
        return f"{FEDORA_URL}?releases=F{release}&type=security&status=stable&rows_per_page={FEDORA_PAGE_SIZE}&page={page}"

    cache = _SourcePages(page_url, MAX_FEDORA_PAGES)
    while page <= MAX_FEDORA_PAGES:
        try:
            async with _source_scan_step("Fedora-Laufzeit", started, SOURCE_SCAN_SECONDS, time.monotonic):
                data = await cache.load(ctx, page, source_json)
        except _SourceScanTimeout as exc:
            source_notice(str(exc))
            return records
        except SourceLimitError as exc:
            source_notice(f"1 Fedora-Seite übersprungen (Seite {page}). {exc}", summary="Fedora-Seiten übersprungen.")
            incomplete = True
            if pages is not None and page >= pages:
                return records
            page += 1
            continue
        if not isinstance(data, dict) or not isinstance(data.get("updates"), list) or not isinstance(data.get("pages"), int):
            raise SourceError("Die Fedora-Sicherheitsdaten haben ein unbekanntes Format.")
        pages = data["pages"]
        updates = data["updates"]
        if len(updates) > FEDORA_PAGE_SIZE:
            error = _limit("Fedora-Seitengröße", len(updates), FEDORA_PAGE_SIZE, "Einträge")
            source_notice(f"1 Fedora-Seite übersprungen (Seite {page}). {error}", summary="Fedora-Seiten übersprungen.")
            incomplete = True
            if page >= pages:
                return records
            page += 1
            continue
        size += _fedora_page_size(updates, MAX_FEDORA_DATA_BYTES - size)
        if size > MAX_FEDORA_DATA_BYTES:
            source_notice(str(_limit("Fedora-Speichergrenze", size, MAX_FEDORA_DATA_BYTES, "Bytes")))
            return records
        for row in updates:
            if not isinstance(row, dict) or not row.get("alias") or row["alias"] in seen:
                raise SourceError("Die Fedora-Sicherheitsdaten enthalten unvollständige oder doppelte Einträge.")
            seen.add(row["alias"])
        records.extend(updates)
        if page >= pages:
            if not incomplete:
                await cache.complete(page)
                if not seen:
                    raise Unsupported("Für diese Fedora-Version enthält Bodhi keine Sicherheitsdaten.")
            return records
        if not updates:
            raise SourceError("Die Fedora-Sicherheitsdaten sind unvollständig.")
        page += 1
    source_notice(str(_limit("Fedora-Seitenzahl", page, MAX_FEDORA_PAGES, "Seiten")))
    return records


async def rpm_findings(ctx: Any, inventory: Inventory) -> list[dict[str, Any]]:
    if inventory.distro == "fedora":
        return match_fedora(inventory, await fedora_data(ctx, inventory.release))
    major = inventory.release.split(".")[0]
    if major in {"8", "9"}:
        url = f"{RHEL_URL}/RHEL{major}/rhel-{major}-including-unpatched.oval.xml.bz2"
        body, mtime_ns = await _source_file(ctx, url)
        path = Path(str(ctx.data_dir)) / "cve-cache" / hashlib.sha256(url.encode()).hexdigest()
        good = path.with_suffix(".good")
        notices = _SOURCE_NOTICES.get()
        before = notices.total if notices is not None else 0
        rows = await asyncio.to_thread(match_rhel_oval, inventory, body)
        incomplete = notices is not None and notices.total > before
        async with _LOCKS.setdefault(str(good), asyncio.Lock()):
            if incomplete:
                del body
                if good.exists() and good.stat().st_size <= MAX_SOURCE_BYTES:
                    try:
                        previous = await asyncio.to_thread(good.read_bytes)
                        rows = await asyncio.to_thread(match_rhel_oval, inventory, previous)
                        source_notice(f"RHEL-OVAL: letzter geprüfter Stand vor {max(0, time.time() - good.stat().st_mtime):.0f} Sekunden.")
                    except (OSError, SourceError):
                        pass
            else:
                temp = good.with_suffix(".good.tmp")
                try:
                    if not good.exists() or mtime_ns > good.stat().st_mtime_ns:
                        await asyncio.to_thread(temp.write_bytes, body)
                        os.utime(temp, ns=(mtime_ns, mtime_ns))
                        temp.replace(good)
                except OSError:
                    pass
                finally:
                    with suppress(OSError):
                        temp.unlink(missing_ok=True)
        return rows
    if int(major) >= 10:
        from .cve_csaf import check_rhel

        return await check_rhel(ctx, inventory)
    raise Unsupported("Für diese RHEL-Version ist keine aktuelle CVE-Datenquelle eingerichtet.")


async def _ubuntu_findings(ctx: Any, inventory: Inventory, skipped: dict[str, int]) -> list[dict[str, Any]]:
    refresh_needed: list[os.stat_result] = []
    for attempt in range(2):
        path, cached = await ubuntu_source(ctx)
        try:
            rows = await asyncio.to_thread(
                match_ubuntu_osv, inventory, path, skipped,
                refresh_needed=refresh_needed if cached else None, downloaded=not cached,
            )
            break
        except FileNotFoundError as exc:
            if attempt:
                raise SourceError(
                    "Das zwischengespeicherte Ubuntu-CVE-Archiv ist nicht mehr verfügbar. Bitte erneut prüfen."
                ) from exc
        except _UbuntuArchiveError as exc:
            async with _LOCKS.setdefault(str(path), asyncio.Lock()):
                try:
                    if _same_ubuntu_archive(path.stat(), exc.file_stat):
                        path.unlink()
                except OSError:
                    pass
            raise

    if refresh_needed:
        refreshed_records: tuple[_UbuntuEntry, ...] = ()
        refreshed_skipped: dict[str, int] = {}

        def verify(candidate: Path) -> bool:
            nonlocal refreshed_records
            refreshed_records, _ = _ubuntu_index(
                candidate, inventory.release, refreshed_skipped, downloaded=True, remember=False,
            )
            for reason in refreshed_skipped:
                if "Archivintegrität nicht vollständig geprüft" in reason:
                    raise SourceError(reason)
            return not refreshed_skipped

        try:
            _, cached = await ubuntu_source(ctx, refresh=refresh_needed[0], verify=verify, release=inventory.release)
            if cached and not _same_ubuntu_archive(path.stat(), refresh_needed[0]):
                refreshed_records, _ = await asyncio.to_thread(_ubuntu_index, path, inventory.release, refreshed_skipped)
                cached = False
            if not cached:
                rows = await asyncio.to_thread(_match_ubuntu_packages, inventory, refreshed_records)
                skipped.clear()
                skipped.update(refreshed_skipped)
        except SourceError as exc:
            source_notice(f"Ubuntu-Neuabruf fehlgeschlagen. {exc}")
        except OSError:
            source_notice("Ubuntu-Neuabruf fehlgeschlagen. Das Archiv ist nicht mehr verfügbar.")

    if any("Archivintegrität nicht vollständig geprüft" in reason or reason.startswith(
        "Quelle unvollständig: Ubuntu-Archiveingang"
    ) for reason in skipped):
        for good in (_ubuntu_good_archive(path, inventory.release), path.with_suffix(".good")):
            previous_skipped: dict[str, int] = {}
            try:
                age = max(0, time.time() - good.stat().st_mtime)
                previous = await asyncio.to_thread(match_ubuntu_osv, inventory, good, previous_skipped, remember=False)
            except (OSError, SourceError):
                continue
            if not previous_skipped:
                source_notice(f"Ubuntu: letzter geprüfter Stand vor {age:.0f} Sekunden.")
                return previous
    return rows


async def check_host(ctx: Any, host_id: str) -> dict[str, Any]:
    """Liest den Server und lädt Distributionsdaten ausschließlich über das Deck."""
    result: dict[str, Any] = {"status": "error", "checked_at": time.time(), "findings": [],
                              "counts": {"high": 0, "critical": 0}, "error": None, "unrated": None}
    unrated: dict[str, int] = {}
    skipped: dict[str, int] = {}
    notices = _SourceNotices()
    token = _SOURCE_NOTICES.set(notices)
    try:
        host = await ctx.hosts.get(host_id)
        if host is None:
            raise SourceError("Der Server ist nicht mehr vorhanden.")
        with ctx.exec.read_access(host, timeout_s=60):
            response = await ctx.exec.run(host, inventory_command(), timeout_s=60)
        if response.exit_code != 0 or getattr(response, "truncated", False):
            raise SourceError("Die installierten Pakete konnten nicht vollständig gelesen werden.")
        inventory = parse_inventory(response.stdout or "")
        if inventory.distro == "debian":
            data = await source_json(ctx, DEBIAN_URL)
            rows = await asyncio.to_thread(match_debian, inventory, data, unrated)
        elif inventory.distro == "ubuntu":
            rows = await _ubuntu_findings(ctx, inventory, skipped)
        else:
            rows = await rpm_findings(ctx, inventory)
        unique: dict[tuple[str, str, str], dict[str, Any]] = {}
        compare = deb_compare if inventory.distro in {"debian", "ubuntu"} else rpm_compare
        for row in rows:
            key = row["package"], row["installed_version"], row["cve"]
            previous = unique.get(key)
            if previous is None:
                unique[key] = dict(row)
                continue
            if _SEVERITY[row["severity"]] > _SEVERITY[previous["severity"]]:
                previous["severity"] = row["severity"]
            fixed, old_fixed = row["fixed_version"], previous["fixed_version"]
            if fixed and (not old_fixed or compare(fixed, old_fixed) < 0):
                previous["fixed_version"] = fixed
        findings = sorted(unique.values(), key=lambda row: (-_SEVERITY[row["severity"]], row["package"], row["cve"]))
        result.update(status="ok", findings=findings, unrated=unrated or None,
                      counts={level: sum(row["severity"] == level for row in findings) for level in ("high", "critical")})
        if skipped:
            gaps = [reason for reason in skipped if reason.startswith("Quelle unvollständig:")]
            members = {reason: number for reason, number in skipped.items() if reason not in gaps}
            count = sum(members.values())
            reasons = (
                " ".join(f"{number} × {reason}" for reason, number in sorted(members.items()))
                if len(members) > 1 else next(iter(members), "")
            )
            result["error"] = ((
                f"{count} {'Meldung' if count == 1 else 'Meldungen'} aus dem Ubuntu-Archiv übersprungen. "
                + reasons
            ) if count else "")
            result["error"] = " ".join(filter(None, [result["error"], *gaps]))
    except Unsupported as exc:
        result.update(status="unsupported", error=str(exc))
    except SourceError as exc:
        result["error"] = str(exc)
    except Exception:
        logging.getLogger(__name__).exception("cve_check_failed")
        result["error"] = "Die CVE-Prüfung konnte nicht abgeschlossen werden. Bitte später erneut prüfen."
    finally:
        _SOURCE_NOTICES.reset(token)
    if notices.total:
        result["error"] = " ".join(filter(None, [result["error"], "Quelle unvollständig.", *notices.messages()]))
    if result["error"]:
        if result["status"] == "ok" and not result["findings"]:
            result["status"] = "error"
        result["error"] = _excerpt(result["error"], MAX_NOTICE_CHARS)
    result["checked_at"] = time.time()
    return result
