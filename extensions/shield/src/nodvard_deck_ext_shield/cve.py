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
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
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
MAX_FEDORA_DATA_BYTES = 192 * 1024 * 1024
FEDORA_PAGE_SIZE = 100
MAX_UBUNTU_DOWNLOAD = 512 * 1024 * 1024
MAX_FEDORA_DISCOVERY_PAGES = 5000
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
_UBUNTU_EMPTY_RELEASES: OrderedDict[tuple[str, str], tuple[tuple[str, int], ...]] = OrderedDict()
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
# Bodhi-Veröffentlichungen, die nicht die RPM-Updates einer Fedora-Version sind (EPEL, EL, ELN, Module, Flatpak, Container).
_FEDORA_OTHER = re.compile(r"(?:EPEL-|EL-|ELN$|F[0-9]+[A-Z]+$)")
_FEDORA_ALIAS = re.compile(r"FEDORA(?:-[A-Z]{1,12}){0,3}-[0-9]{4}-[0-9a-f]{4,10}")
_FEDORA_ROWS_ERROR = "Die Fedora-Sicherheitsdaten enthalten unvollständige oder doppelte Einträge."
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


@dataclass
class SourceAudit:
    download_bytes: int = 0
    entries: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    largest_values: int = 0
    largest_chars: int = 0
    limits: dict[str, dict[str, Any]] = field(default_factory=dict)
    complete: bool = False

    def measure(self, name: str, value: int, limit: int, entry: str = "") -> None:
        if name not in self.limits or value > self.limits[name]["value"]:
            self.limits[name] = {"value": value, "limit": limit, "entry": entry}

    def entry(self, value: Any) -> None:
        values, chars = _json_size(value)
        self.entries += 1
        self.largest_values = max(self.largest_values, values)
        self.largest_chars = max(self.largest_chars, chars)


_SOURCE_AUDIT: ContextVar[SourceAudit | None] = ContextVar("cve_source_audit", default=None)


def _json_size(value: Any) -> tuple[int, int]:
    if isinstance(value, dict):
        children = [part for pair in value.items() for part in pair]
    elif isinstance(value, list):
        children = value
    else:
        return 1, len(json.dumps(value, ensure_ascii=False)) - int(isinstance(value, str))
    values, chars = 1, 0
    for child in children:
        count, length = _json_size(child)
        values += count
        chars += length
    return values, chars


class SourceLimitError(SourceError):
    """Ein Gesamtbudget der Quelle ist erreicht."""


class SourceNetworkError(SourceError):
    """Die öffentliche Quelle antwortet nicht rechtzeitig."""


class _SourceScanTimeout(SourceLimitError):
    """Die gemeinsame Frist für den Quellenabgleich ist abgelaufen."""


def _limit(label: str, reached: float, limit: float, unit: str) -> SourceLimitError:
    value = reached if isinstance(reached, int) else round(reached, 3)
    return SourceLimitError(f"{label}: erreicht {value} {unit}, Grenze {limit} {unit}. Quelle unvollständig.")


class _SourceDownloadSizeLimit(SourceLimitError):
    def __init__(self, reached: int, limit: int) -> None:
        super().__init__(str(_limit("CVE-Download", reached, limit, "Bytes")))
        self.reached = reached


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


class _UbuntuMemberFormatError(SourceError):
    """Eine Ubuntu-Meldung enthält ungültige Angaben."""


class _UbuntuRecordError(SourceError):
    """Eine Ubuntu-Meldung hat ein ungültiges Format oder eine ungültige Kennung."""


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


def _finding_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return row["package"], row["installed_version"], row["cve"]


def _extend_ubuntu_findings(
    rows: list[dict[str, Any]], previous: list[dict[str, Any]], withdrawn: set[str],
) -> None:
    current = {_finding_key(row) for row in rows}
    rows.extend(row for row in previous if row["cve"] not in withdrawn and _finding_key(row) not in current)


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
        self.limit = 0
        self.oversized: dict[int, int] = {}
        self.cached_gaps: dict[str, int] = {}
        self.reusable = True

    def prepare(self, directory: Path, limit: int) -> None:
        if self.marker is not None:
            return
        self.marker = _source_path(directory, self.url(1)).with_suffix(".pages")
        self.limit = limit
        # Die Seiten einer vollständigen Abfrage tragen denselben Zeitstempel.
        try:
            marker_stat = self.marker.stat()
            if 0 < marker_stat.st_size <= 64 * 1024 and 0 <= time.time() - marker_stat.st_mtime < CACHE_TTL:
                marker = json.loads(self.marker.read_bytes())
                gaps = {}
                if isinstance(marker, list) and len(marker) == 3 and marker[2] == limit:
                    count, gaps, _ = marker
                else:
                    count = marker
                stamp = marker_stat.st_mtime_ns
                if (type(count) is int and 1 <= count <= self.max_pages and isinstance(gaps, dict)
                        and len(gaps) < count
                        and all(type(value) is int and limit < value <= limit + 64 * 1024 for value in gaps.values())):
                    for page in range(1, count + 1):
                        if str(page) in gaps:
                            continue
                        stat = _source_path(directory, self.url(page)).stat()
                        if stat.st_mtime_ns != stamp or not 0 < stat.st_size <= limit:
                            break
                    else:
                        self.stamp, self.count = stamp, count
                        self.cached_gaps = {self.url(page): gaps[str(page)] for page in range(1, count + 1)
                                            if str(page) in gaps}
                        return
        except (OSError, ValueError, RecursionError):
            pass
        # Auf Windows speichert das Dateisystem Zeitstempel in Schritten von 100 ns.
        self.stamp = time.time_ns() // 100 * 100

    async def load(self, ctx: Any, page: int, loader: Callable[[Any, str], Awaitable[Any]]) -> Any:
        token = _SOURCE_PAGES.set(self)
        try:
            return await loader(ctx, self.url(page))
        except _SourceDownloadSizeLimit as exc:
            self.oversized[page] = exc.reached
            raise
        except SourceLimitError:
            self.reusable = False
            raise
        finally:
            _SOURCE_PAGES.reset(token)

    async def complete(self, count: int) -> None:
        if self.marker is not None and not self.count and self.reusable:
            marker = json.dumps([count, self.oversized, self.limit]) if self.oversized else str(count)
            with suppress(OSError):
                await _store_source_file(self.marker, marker.encode(), self.stamp)

    async def discard(self) -> None:
        if self.marker is not None and self.count:
            with suppress(OSError):
                await asyncio.to_thread(self.marker.unlink, missing_ok=True)


async def _source_file(
    ctx: Any, url: str, *, max_bytes: int | None = None, reuse_on_timeout: bool = True,
) -> tuple[bytes, int]:
    limit = MAX_SOURCE_BYTES if max_bytes is None else min(max_bytes, MAX_SOURCE_BYTES)
    directory = Path(str(ctx.data_dir)) / "cve-cache"
    path = _source_path(directory, url)
    pages = _SOURCE_PAGES.get()
    if pages is not None and pages.marker is None:
        await asyncio.to_thread(pages.prepare, directory, limit)
    if pages is not None and url in pages.cached_gaps:
        raise _SourceDownloadSizeLimit(pages.cached_gaps[url], limit)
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
        audit = _SOURCE_AUDIT.get()
        deadline = asyncio.timeout(SOURCE_DOWNLOAD_SECONDS)
        try:
            async with deadline, ctx.http.stream("GET", url, timeout=60.0, follow_redirects=False) as response:
                if response.status_code != 200:
                    raise SourceError(f"Die öffentliche CVE-Datenquelle antwortet mit HTTP {response.status_code}.")
                async for chunk in response.aiter_bytes(min(64 * 1024, limit + 1)):
                    if time.monotonic() - started > SOURCE_DOWNLOAD_SECONDS:
                        raise _limit("CVE-Downloadzeit", time.monotonic() - started, SOURCE_DOWNLOAD_SECONDS, "Sekunden")
                    reached = buffer.tell() + len(chunk)
                    if audit:
                        audit.download_bytes += len(chunk)
                        audit.measure("Download", reached, limit, url)
                        if limit != MAX_SOURCE_BYTES:
                            audit.measure("JSON-Download", reached, limit, url)
                    if reached > limit:
                        raise _SourceDownloadSizeLimit(reached, limit)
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
        audit = _SOURCE_AUDIT.get()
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
                        if audit:
                            audit.download_bytes += len(chunk)
                            audit.measure("Download", total, MAX_UBUNTU_DOWNLOAD, UBUNTU_OSV_URL)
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
            if audit:
                audit.measure("Downloadzeit (ms)", round((time.monotonic() - started) * 1000),
                              UBUNTU_DOWNLOAD_SECONDS * 1000)
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
        return path, False


def _debian_fixed_version(release: dict[str, Any]) -> tuple[str | None, bool]:
    """Korrekturversion und ob der Wert lesbar war; Unlesbares gilt als unbekannte Korrektur."""
    fixed = release.get("fixed_version")
    if fixed in (None, ""):
        return None, True
    if _valid_deb_version(fixed):
        return fixed, True
    return None, False


def match_debian(inventory: Inventory, data: Any, unrated: dict[str, int] | None = None) -> list[dict[str, Any]]:
    """Meldet Einträge, deren Korrekturversion neuer ist als die installierte oder nicht lesbar ist.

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
            fixed, readable = _debian_fixed_version(release)
            if fixed == "0":
                continue
            key = (package.source, cve)
            unimportant = str(release.get("urgency") or "").lower().startswith("unimportant")
            if status not in {"resolved", "open"}:
                bucket = "undetermined"
            elif not readable and not unimportant:
                bucket = "finding"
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
                if bucket == "no_fix" and unimportant:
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
        if audit := _SOURCE_AUDIT.get():
            audit.measure("Archivdatei", self.size, MAX_UBUNTU_MEMBER, self.name)
            if self.size > MAX_UBUNTU_MEMBER:
                raise SourceError("Eine Datei im Ubuntu-CVE-Archiv überschreitet 64 MiB.")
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
        reserve: Callable[[int], bool] | None = None,
    ) -> None:
        self.stream = stream
        self.reader = reader
        self.decoder = codecs.getincrementaldecoder("utf-8-sig")()
        self.buffer = ""
        self.offset = 0
        self.values_left = MAX_UBUNTU_JSON_VALUES
        self.chars_left = MAX_UBUNTU_JSON_CHARS
        self.reserve_work = reserve_work
        self.reserve = reserve
        self.work = 0
        self.in_affected = False
        self.affected_error: _UbuntuMemberError | None = None
        self.staged: tuple[list[_UbuntuEntry | dict[str, Any]], int] | None = None
        self.staged_error: _UbuntuMemberError | None = None

    def measure(self) -> None:
        if audit := _SOURCE_AUDIT.get():
            values = MAX_UBUNTU_JSON_VALUES - self.values_left
            chars = MAX_UBUNTU_JSON_CHARS - self.chars_left
            audit.largest_values = max(audit.largest_values, values)
            audit.largest_chars = max(audit.largest_chars, chars)
            audit.measure("JSON-Werte", values, MAX_UBUNTU_JSON_VALUES)
            audit.measure("JSON-Zeichen", chars, MAX_UBUNTU_JSON_CHARS)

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
        self.measure()
        error = _UbuntuMemberError(message)
        if not self.in_affected:
            raise error
        # Den Rest syntaktisch lesen, damit ein späteres Rückzugsfeld noch zählt.
        if self.affected_error is None:
            self.affected_error = error
        return False

    def _fits_work(self, reached: int) -> bool:
        if self.reserve_work is None or self.reserve_work(reached, True):
            return True
        if self.in_affected or self.staged is None:
            return False
        # Metadaten wie das Rückzugsdatum haben Vorrang vor vorgemerkten Paketen.
        self._discard_staged()
        self.staged_error = _UbuntuMemberError(
            f"Eine Meldung überschreitet das gemeinsame Ubuntu-CVE-Speicherbudget ({MAX_UBUNTU_INDEX_CACHE} Bytes)."
        )
        return self.reserve_work(reached, True)

    def _grow(self, size: int) -> bool:
        reached = self.work + size
        if not self._fits_work(reached):
            return self._omit(
                f"Eine Meldung überschreitet das gemeinsame Ubuntu-CVE-Speicherbudget ({MAX_UBUNTU_INDEX_CACHE} Bytes)."
            )
        self.work = reached
        return True

    def _discard_staged(self) -> None:
        if self.staged is not None:
            entries, size = self.staged
            entries.clear()
            if self.reserve is not None:
                self.reserve(-size)
            self.staged = None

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
            if not keep and not quoted and not self._fits_work(work + length * 12):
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

    def _affected(self, ecosystems: set[str] | None, limit: int) -> list[_UbuntuEntry | dict[str, Any]] | Exception:
        if self._peek() != "[":
            self._value(1, keep=False)
            return TypeError()
        self._expect("[")
        result: list[_UbuntuEntry | dict[str, Any]] = []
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
                try:
                    affected = self._value(2, keep=error is None, fields={
                        "package": {"name": None, "ecosystem": None},
                        "ranges": {"type": None, "events": None},
                        "versions": None,
                    })
                finally:
                    self.measure()
                error = error or self.affected_error
                package = affected.get("package", {}) if isinstance(affected, dict) else None
                if error is None and not isinstance(package, dict):
                    error = TypeError()
                if error is None and ecosystems is None:
                    result.append(affected)
                elif error is None and package.get("ecosystem") in ecosystems:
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
                        elif self.reserve is None or self.reserve(entry_size):
                            result.append(entry)
                            reserved += entry_size
                        del entry
                affected = package = None
                self.work = work
                if error is not None and result:
                    result.clear()
                    if self.reserve is not None:
                        self.reserve(-reserved)
                    reserved = 0
                if self._peek() == "]":
                    break
                self._expect(",")
        self.offset += 1
        self.in_affected = False
        self.affected_error = None
        self.values_left, self.chars_left = values_left, chars_left
        if result:
            self.staged = result, reserved
        return result if error is None else error

    def load(self, ecosystems: set[str] | None, limit: int) -> dict[str, Any]:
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
                    self._discard_staged()
                    self.staged_error = None
                    result[key] = self._affected(ecosystems, limit)
                else:
                    keep = key in {"id", "severity", "withdrawn"}
                    value = self._value(1, keep)
                    if key == "withdrawn":
                        _validate_ubuntu_withdrawn(value)
                        self._discard_staged()
                    if keep:
                        result[key] = value
                if self._peek() == "}":
                    break
                self._expect(",")
        self.offset += 1
        if self._peek():
            raise ValueError
        affected = result.get("affected")
        if not result.get("withdrawn"):
            if self.staged_error is not None:
                raise self.staged_error
            if isinstance(affected, Exception):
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
    stream: BinaryIO, size: int, reader: _UbuntuReader, ecosystems: set[str] | None = None,
    limit: int = MAX_UBUNTU_INDEX,
    reserve: Callable[[int], bool] | None = None,
    reserve_work: Callable[[int, bool], bool] | None = None,
) -> Any:
    # Jeder JSON-Wert benötigt mindestens ein Byte.
    if (size <= min(64 * 1024, MAX_UBUNTU_JSON_VALUES, MAX_UBUNTU_JSON_CHARS)
            and (reserve_work is None or reserve_work(size * 96, False))):
        result = json.loads(stream.read(size))
        if isinstance(result, dict) and "withdrawn" in result:
            _validate_ubuntu_withdrawn(result["withdrawn"])
        if audit := _SOURCE_AUDIT.get():
            values, chars = _json_size(result)
            audit.largest_values = max(audit.largest_values, values)
            audit.largest_chars = max(audit.largest_chars, chars)
            audit.measure("JSON-Werte", values, MAX_UBUNTU_JSON_VALUES)
            audit.measure("JSON-Zeichen", chars, MAX_UBUNTU_JSON_CHARS)
        return result
    parser = _UbuntuJson(stream, reader, reserve_work, reserve)
    try:
        return parser.load(ecosystems, limit)
    finally:
        parser.measure()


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
    package: str | None
    ranges: _UbuntuRanges
    versions: tuple[str, ...]
    error: str | None = None


class _CachedUbuntuIndex(NamedTuple):
    records: tuple[_UbuntuEntry, ...]
    size: int
    skipped: tuple[tuple[str, int], ...] = ()
    checked_at: float = 0
    file_stat: os.stat_result | None = None
    archive_key: str | None = None
    retained: tuple[_UbuntuEntry, ...] = ()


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


def _valid_deb_version(version: Any) -> bool:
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
        if not isinstance(versions, list) or not all(_valid_deb_version(version) for version in versions):
            raise SourceError("Das Ubuntu-CVE-Archiv enthält eine ungültige Versionsliste.")
    except SourceError as exc:
        return _UbuntuEntry(cve, level, package, (), (), str(exc))
    except (AttributeError, TypeError):
        return _UbuntuEntry(cve, level, package, (), (), "Das Ubuntu-CVE-Archiv enthält ungültige Versionsbereiche.")
    return _UbuntuEntry(cve, level, package, ranges, tuple(versions))


def _ubuntu_record_cve(record: Any, audit: SourceAudit | None = None) -> str | None:
    if not isinstance(record, dict):
        raise _UbuntuRecordError("Das Ubuntu-CVE-Archiv enthält einen ungültigen Eintrag.")
    identifier = record.get("id", "")
    if not isinstance(identifier, str):
        raise _UbuntuRecordError("Das Ubuntu-CVE-Archiv enthält eine ungültige CVE-Kennung.")
    cve = identifier.removeprefix("UBUNTU-")
    if cve == identifier or not _CVE.fullmatch(cve):
        if audit is not None:
            audit.skipped["Keine CVE-Kennung"] += 1
        return None
    return cve


def _ubuntu_record_entries(record: Any, ecosystems: set[str]) -> Iterator[_UbuntuEntry]:
    cve = _ubuntu_record_cve(record)
    if cve is None:
        return
    if record.get("withdrawn"):
        yield _UbuntuEntry(cve, "unknown", None, (), ())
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
            + _ubuntu_entry_size(index.skipped) + sys.getsizeof(index.checked_at) + _ubuntu_entry_size(index.file_stat)
            + (sys.getsizeof(index.archive_key) if index.archive_key is not None else 0))


def _ubuntu_cache_size(cache: tuple[str, OrderedDict[str, _CachedUbuntuIndex]] | None = None) -> int:
    cache = _UBUNTU_INDEX if cache is None else cache
    if cache is None:
        return 0
    key, cached = cache
    return (
        sys.getsizeof(cache) + sys.getsizeof(key) + sys.getsizeof(cached)
        + sum(_ubuntu_cache_entry_size(version, entry) for version, entry in cached.items())
    )


def _trim_ubuntu_cache(
    size: int, budget: int, *, keep: str | None = None, evictable: set[str] | None = None,
) -> int:
    global _UBUNTU_INDEX

    if _UBUNTU_INDEX is None:
        return 0
    cached = _UBUNTU_INDEX[1]
    while cached and size > budget:
        version = next((version for version in cached
                        if version != keep and (evictable is None or version in evictable)), None)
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

    if _UBUNTU_INDEX is not None and all(entry.package is None for entry in index.records):
        cached = _UBUNTU_INDEX[1]
        previous = cached.get(release)
        if previous is not None:
            # Ältere Funde nur für den Rückfall behalten, niemals als aktuelle Archivdaten.
            withdrawn = {entry.cve for entry in index.records}
            retained = tuple(entry for group in (previous.records, previous.retained)
                             for entry in group if entry.cve not in withdrawn)
            if retained:
                index = index._replace(retained=retained, size=index.size + _ubuntu_entry_size(retained),
                                       checked_at=previous.checked_at)
        if previous is not None or len(cached) < MAX_UBUNTU_INDEX_CACHE_ENTRIES:
            updated = cached.copy()
            updated[release] = index._replace(archive_key=key)
            combined = _UBUNTU_INDEX[0], updated
            if index.size <= MAX_UBUNTU_INDEX and _ubuntu_cache_size(combined) <= MAX_UBUNTU_INDEX_CACHE:
                _UBUNTU_INDEX = combined
        return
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


def _ubuntu_records(source: BinaryIO) -> Iterator[Any]:
    audit = _SOURCE_AUDIT.get()
    started = time.monotonic()
    reader = _UbuntuReader(source, started + UBUNTU_PARSE_SECONDS)
    try:
        with tarfile.open(fileobj=reader, mode="r|", tarinfo=_UbuntuTarInfo) as archive:
            for member in archive:
                archive.members.clear()
                if not member.isfile() or not member.name.endswith(".json"):
                    if audit:
                        audit.skipped["Keine JSON-Datei"] += 1
                    continue
                if member.size > MAX_UBUNTU_MEMBER:
                    raise SourceError(
                        "Eine Datei im Ubuntu-CVE-Archiv überschreitet 64 MiB. "
                        "Bitte Deck aktualisieren und erneut prüfen."
                    )
                stream = archive.extractfile(member)
                if stream is None:
                    raise EOFError
                try:
                    record = _read_ubuntu_json(stream, member.size, reader)
                finally:
                    if audit:
                        for name in ("JSON-Werte", "JSON-Zeichen"):
                            if name in audit.limits and not audit.limits[name]["entry"]:
                                audit.limits[name]["entry"] = member.name
                yield record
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
    except lzma.LZMAError as exc:
        if "Memory usage limit" in str(exc):
            raise SourceError(
                "Die Komprimierung des Ubuntu-CVE-Archivs benötigt zu viel Arbeitsspeicher. "
                "Bitte Deck aktualisieren und erneut prüfen."
            ) from exc
        raise SourceError(
            "Das Ubuntu-CVE-Archiv ist beschädigt oder unvollständig. Bitte später erneut prüfen."
        ) from exc
    except (tarfile.TarError, EOFError, OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:
        if isinstance(exc, SourceError):
            raise
        raise SourceError(
            "Das Ubuntu-CVE-Archiv ist beschädigt oder unvollständig. Bitte später erneut prüfen."
        ) from exc
    finally:
        if audit:
            audit.measure("Entpacktes Archiv", reader.total, MAX_UBUNTU_TAR)
            audit.measure("Entpackzeit (ms)", round((time.monotonic() - started) * 1000), UBUNTU_PARSE_SECONDS * 1000)


def _ubuntu_index(
    body: bytes | Path, release: str, skipped: dict[str, int] | None = None, *,
    refresh_needed: list[os.stat_result] | None = None, downloaded: bool = False, remember: bool = True,
    backup_source: Path | None = None, strict_record_format: bool = False,
) -> tuple[tuple[_UbuntuEntry, ...], tuple[_UbuntuEntry, ...]]:
    """Liest neue Einträge und liefert bei einem Abbruch ältere Einträge separat."""
    global _UBUNTU_DOWNLOADED, _UBUNTU_INDEX

    # Sicherungskopien werden nur für den laufenden Abgleich eingelesen.
    use_cache = not isinstance(body, Path) or body.suffix != ".good"
    with _UBUNTU_INDEX_LOCK, _ubuntu_archive(body) as (source, file_stat):
        digest = hashlib.sha256()
        size = 0
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UBUNTU_DOWNLOAD:
                error = _limit("Ubuntu-Archiveingang", size, MAX_UBUNTU_DOWNLOAD, "Bytes")
                if skipped is None:
                    raise error
                previous = _UBUNTU_INDEX[1].get(release) if use_cache and _UBUNTU_INDEX is not None else None
                if previous is None:
                    skipped[f"Quelle unvollständig: {error}"] = 1
                    return (), ()
                skipped.update(previous.skipped)
                age = max(0, time.time() - previous.checked_at)
                skipped[f"Quelle unvollständig: {error} Letzter geprüfter Index vor {age:.0f} Sekunden."] = 1
                return (), previous.records + previous.retained
            digest.update(chunk)
        key = digest.hexdigest()
        empty_key = key, release
        # Bei strenger Prüfung müssen zuvor übersprungene Meldungen erneut geprüft werden.
        warnings = _UBUNTU_EMPTY_RELEASES.get(empty_key) if use_cache else None
        if warnings is not None and (not strict_record_format or not warnings):
            _UBUNTU_EMPTY_RELEASES.move_to_end(empty_key)
            if downloaded:
                _UBUNTU_DOWNLOADED = key
            if not warnings:
                raise Unsupported(_UBUNTU_UNSUPPORTED)
            if skipped is not None:
                skipped.update(warnings)
            return (), ()
        index = _UBUNTU_INDEX[1].get(release) if use_cache and _UBUNTU_INDEX is not None else None
        if (index is not None and _UBUNTU_INDEX is not None and (index.archive_key or _UBUNTU_INDEX[0]) == key
                and (not strict_record_format or not index.skipped)):
            cached = _UBUNTU_INDEX[1]
            cached.move_to_end(release)
            if downloaded:
                _UBUNTU_DOWNLOADED = key
            if skipped is not None:
                skipped.update(index.skipped)
            if remember and isinstance(body, Path) and file_stat is not None and not index.skipped:
                _remember_ubuntu_archive(body, file_stat, release)
                extra = _ubuntu_entry_size(file_stat) - _ubuntu_entry_size(index.file_stat)
                if extra <= 0 or _ubuntu_cache_size() + extra <= MAX_UBUNTU_INDEX_CACHE:
                    cached[release] = index._replace(file_stat=file_stat)
            return index.records, ()
        del index
        source.seek(0)
        ecosystems = {f"Ubuntu:{release}", f"Ubuntu:{release}:LTS"}
        records = []
        fallback: tuple[_UbuntuEntry, ...] = ()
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
                if use_cache and not previous.skipped and isinstance(body, Path):
                    with suppress(OSError):
                        if _ubuntu_good_archive(body, release).is_file():
                            keep = None
            del previous
        evictable: set[str] | None = None
        if not use_cache:
            evictable = set()
            if backup_source is not None and _UBUNTU_INDEX is not None:
                for version, index in _UBUNTU_INDEX[1].items():
                    if index.file_stat is None:
                        continue
                    with suppress(OSError):
                        if _same_ubuntu_archive(_ubuntu_good_archive(backup_source, version).stat(), index.file_stat):
                            evictable.add(version)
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
                cache_size = _trim_ubuntu_cache(cache_size, remaining, keep=keep, evictable=evictable)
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
                        if isinstance(record, dict) and record.get("withdrawn"):
                            staged_skipped = staged_peak = 0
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
                    except (
                        _UbuntuRecordError, _UbuntuMemberError, _UbuntuMemberFormatError,
                        ValueError, TypeError, AttributeError, RecursionError,
                    ) as exc:
                        del records[record_start:]
                        index_size = size_before_record
                        if isinstance(exc, _UbuntuRecordError) and strict_record_format:
                            raise
                        if not isinstance(exc, _UbuntuMemberError):
                            invalid_members = True
                        reason = (str(exc) if isinstance(exc, (_UbuntuMemberError, _UbuntuMemberFormatError))
                                  else "Ungültiges JSON oder Meldungsformat.")
                        if isinstance(exc, _UbuntuMemberError):
                            reason += f" Datei: {member.name}."
                        _omit_ubuntu_member(omitted, reason)
                    else:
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
            previous = _UBUNTU_INDEX[1].get(release) if use_cache and _UBUNTU_INDEX is not None else None
            if previous is not None:
                fallback = previous.records + previous.retained
                for old_reason, count in previous.skipped:
                    _omit_ubuntu_member(omitted, old_reason, count)
                reason += f" Letzter geprüfter Index vor {max(0, time.time() - previous.checked_at):.0f} Sekunden."
            omitted[reason] = 1
        except lzma.LZMAError as exc:
            if use_cache and _UBUNTU_INDEX is not None and _UBUNTU_INDEX[0] != key:
                _UBUNTU_INDEX = None
            if "Memory usage limit" in str(exc):
                raise SourceError(
                    "Die Komprimierung des Ubuntu-CVE-Archivs überschreitet die Arbeitsspeichergrenze von 128 MiB."
                ) from exc
            raise SourceError(
                "Das Ubuntu-CVE-Archiv ist beschädigt oder unvollständig. Bitte später erneut prüfen."
            ) from exc
        except (tarfile.TarError, EOFError, OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:
            if use_cache and _UBUNTU_INDEX is not None and _UBUNTU_INDEX[0] != key:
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
        elif not any(entry.package is not None for entry in result) and not incomplete and not limited_by_previous:
            if use_cache:
                if omitted and result:
                    _cache_ubuntu_index(key, release, _CachedUbuntuIndex(result, index_size, tuple(omitted.items()), time.time()))
                elif len(release) <= 32:
                    _UBUNTU_EMPTY_RELEASES[empty_key] = tuple(omitted.items())
                    if len(_UBUNTU_EMPTY_RELEASES) > MAX_UBUNTU_INDEX_CACHE_ENTRIES:
                        _UBUNTU_EMPTY_RELEASES.popitem(last=False)
            if not omitted:
                raise Unsupported(_UBUNTU_UNSUPPORTED)
        elif not omitted:
            if not result:
                raise Unsupported(_UBUNTU_UNSUPPORTED)
            if remember and isinstance(body, Path) and file_stat is not None:
                _remember_ubuntu_archive(body, file_stat, release)
            if use_cache:
                _cache_ubuntu_index(key, release, _CachedUbuntuIndex(
                    result, index_size, checked_at=time.time(), file_stat=file_stat,
                ))
        elif use_cache and result and not incomplete and not limited_by_previous:
            _cache_ubuntu_index(key, release, _CachedUbuntuIndex(result, index_size, tuple(omitted.items()), time.time()))
        elif use_cache and result and _UBUNTU_INDEX is not None and _UBUNTU_INDEX[0] != key and not any(
            "Archivintegrität nicht vollständig geprüft" in reason for reason in omitted
        ):
            _UBUNTU_INDEX = None
        if skipped is not None:
            skipped.update(omitted)
        return result, fallback


def match_ubuntu_osv(
    inventory: Inventory, body: bytes | Path, skipped: dict[str, int] | None = None, *,
    refresh_needed: list[os.stat_result] | None = None, downloaded: bool = False, remember: bool = True,
    backup_source: Path | None = None, withdrawn: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Gleicht Pakete mit dem für die Ubuntu-Version eingelesenen OSV-Archiv ab."""
    omitted = skipped if skipped is not None else {}
    records, fallback = _ubuntu_index(
        body, inventory.release, omitted, refresh_needed=refresh_needed, downloaded=downloaded, remember=remember,
        backup_source=backup_source, strict_record_format=skipped is None,
    )
    if skipped is None:
        for reason in omitted:
            if reason.startswith("Quelle unvollständig:"):
                raise SourceLimitError(reason)
    rows = _match_ubuntu_packages(inventory, records)
    current_withdrawals = {entry.cve for entry in records if entry.package is None}
    if fallback:
        _extend_ubuntu_findings(rows, _match_ubuntu_packages(inventory, fallback), current_withdrawals)
    if withdrawn is not None:
        withdrawn.update(current_withdrawals)
        withdrawn.update(entry.cve for entry in fallback if entry.package is None)
    return rows


def _match_ubuntu_packages(inventory: Inventory, records: tuple[_UbuntuEntry, ...]) -> list[dict[str, Any]]:
    packages: dict[str, list[Package]] = {}
    for package in dict.fromkeys(inventory.packages):
        packages.setdefault(package.source, []).append(package)
    findings = []
    for entry in records:
        if entry.package is None:
            continue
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


def _oval_pattern(wanted: str) -> re.Pattern[str] | None:
    if len(wanted) > 1000:
        return None
    try:
        return re.compile(wanted)
    except (re.error, OverflowError, RecursionError):
        return None


def _entity(value: str, rule: Any, *, version: bool = False) -> bool | None:
    if rule is None or rule.get("var_ref"):
        return None
    wanted = rule.text or ""
    operation = rule.get("operation", "equals")
    if operation == "pattern match":
        pattern = _oval_pattern(wanted)
        return bool(pattern.search(value)) if pattern is not None else None
    order = rpm_compare(value, wanted) if version else (value > wanted) - (value < wanted)
    return {"equals": order == 0, "not equal": order != 0, "less than": order < 0,
            "less than or equal": order <= 0, "greater than": order > 0,
            "greater than or equal": order >= 0}.get(operation)


def _supported_oval_operator(operator: str) -> bool:
    return operator in {"AND", "OR"}


def _truth(values: list[bool | None], operator: str) -> bool | None:
    if not values or not _supported_oval_operator(operator):
        return None
    if operator == "AND":
        return False if False in values else None if None in values else True
    return True if True in values else None if None in values else False


def _oval_cves(metadata: Any) -> dict[str, str | None]:
    if metadata is None:
        return {}
    level = next((node.text for node in metadata.iter() if _local_name(node) == "severity"), None)
    cves = {}
    for node in metadata.iter():
        identifier = node.get("ref_id", "") if _local_name(node) == "reference" else node.text or ""
        if _CVE.fullmatch(identifier):
            cves[identifier] = node.get("impact") or level
    return cves


def _oval_elements(root: Any) -> dict[str, Any]:
    return {element.get("id"): element for element in root.iter() if element.get("id")}


def _oval_test_references(node: Any, elements: dict[str, Any]) -> tuple[Any, list[Any]]:
    obj_ref = _child(node, "object")
    obj = elements.get(obj_ref.get("object_ref")) if obj_ref is not None else None
    states = [elements.get(child.get("state_ref")) for child in node if _local_name(child) == "state"]
    return obj, states


def _oval_rpm_name(obj: Any) -> Any:
    name = _child(obj, "name") if obj is not None else None
    if name is None or name.get("var_ref") or not (name.text or "").strip():
        return None
    return name


_OVAL_RPM_CHECKS = {"all": "AND", "at least one": "OR"}


def _audit_oval_rules(body: bytes) -> None:
    root = _oval_document(body)
    elements = _oval_elements(root)
    rules = [node for node in root.iter() if _local_name(node) == "definition" and _oval_cves(_child(node, "metadata"))]
    if not rules:
        raise SourceError("Die RHEL-OVAL-Daten enthalten keine auswertbaren CVE-Prüfregeln.")
    error = "Die RHEL-OVAL-Regeln enthalten einen fehlenden oder ungültigen Verweis."
    operator_error = "Die RHEL-OVAL-Regeln enthalten einen nicht unterstützten Operator."
    checked: set[str] = set()

    def check(node: Any, visiting: set[str], depth: int) -> None:
        if node is None or depth > 80:
            raise SourceError(error)
        kind = _local_name(node)
        if kind == "criterion":
            ref = node.get("test_ref", "")
            test = elements.get(ref)
            if test is None or not _local_name(test).endswith("_test"):
                raise SourceError(error)
            if ref not in checked:
                obj, states = _oval_test_references(test, elements)
                if obj is None or any(state is None for state in states):
                    raise SourceError(error)
                if _local_name(test) == "rpminfo_test":
                    if test.get("check", "all") not in _OVAL_RPM_CHECKS:
                        raise SourceError(operator_error)
                    if states and not _supported_oval_operator(test.get("state_operator", "AND")):
                        raise SourceError(operator_error)
                    if any(not _supported_oval_operator(state.get("operator", "AND")) for state in states):
                        raise SourceError(operator_error)
                    name = _oval_rpm_name(obj)
                    if name is None:
                        raise SourceError(error)
                    if name.get("operation") == "pattern match" and _oval_pattern(name.text) is None:
                        raise SourceError("Die RHEL-OVAL-Regeln enthalten ein ungültiges oder zu langes Paketnamensmuster.")
                    if any(
                        rule.get("operation") == "pattern match" and _oval_pattern(rule.text or "") is None
                        for state in states for rule in state
                    ):
                        raise SourceError("Die RHEL-OVAL-Regeln enthalten ein ungültiges oder zu langes Zustandsmuster.")
                checked.add(ref)
        elif kind == "extend_definition":
            ref = node.get("definition_ref", "")
            definition = elements.get(ref)
            if definition is None or _local_name(definition) != "definition" or ref in visiting:
                raise SourceError(error)
            if ref not in checked:
                check(_child(definition, "criteria"), visiting | {ref}, depth + 1)
                checked.add(ref)
        elif kind == "criteria" and len(node):
            if not _supported_oval_operator(node.get("operator", "AND")):
                raise SourceError(operator_error)
            for child in node:
                check(child, visiting, depth + 1)
        else:
            raise SourceError(error)

    for rule in rules:
        check(_child(rule, "criteria"), set(), 0)


def _oval_document(body: bytes) -> Any:
    rules = _OvalRules(full=True)
    parser = ElementTree.DefusedXMLParser(target=rules)
    reader = _OvalReader(body)
    try:
        while chunk := reader.read(64 * 1024):
            parser.feed(chunk)
        root = parser.close()
    except (ValueError, OSError, EOFError, ElementTree.ParseError) as exc:
        if isinstance(exc, SourceError):
            raise
        raise SourceError("Die RHEL-Sicherheitsdaten enthalten kein gültiges OVAL-Dokument.") from exc
    finally:
        reader.stream.close()
    if _local_name(root) != "oval_definitions":
        raise SourceError("Die RHEL-Sicherheitsdaten haben ein unbekanntes Format.")
    definitions = [node for node in root.iter() if _local_name(node) == "definition"]
    if not definitions:
        raise SourceError("Die RHEL-Sicherheitsdaten enthalten keine Prüfregeln.")
    if audit := _SOURCE_AUDIT.get():
        for node in definitions:
            audit.entries += 1
            values = list(node.iter())
            audit.largest_values = max(audit.largest_values, len(values))
            audit.largest_chars = max(audit.largest_chars, sum(
                len(item.text or "") + len(item.tail or "")
                + sum(len(key) + len(value) for key, value in item.attrib.items()) for item in values
            ))
            metadata = _child(node, "metadata")
            if metadata is None:
                audit.skipped["Keine Metadaten"] += 1
            elif not _oval_cves(metadata):
                audit.skipped["Keine CVE-Kennung"] += 1
    return root


class _OvalReader:
    def __init__(self, body: bytes) -> None:
        self.stream = io.BytesIO(body)
        self.decoder = bz2.BZ2Decompressor()
        self.total = 0

    def read(self, size: int) -> bytes:
        while True:
            if self.decoder.eof:
                if self.decoder.unused_data or self.stream.read(1):
                    raise SourceError("Die RHEL-Sicherheitsdaten sind unvollständig oder enthalten angehängte Daten.")
                return b""
            data = self.stream.read(64 * 1024) if self.decoder.needs_input else b""
            if not data and self.decoder.needs_input:
                raise SourceError("Die RHEL-Sicherheitsdaten sind unvollständig.")
            chunk = self.decoder.decompress(data, max_length=min(size, max(1, MAX_XML_BYTES - self.total)))
            self.total += len(chunk)
            if audit := _SOURCE_AUDIT.get():
                audit.measure("XML", self.total, MAX_XML_BYTES)
            if self.total > MAX_XML_BYTES:
                raise _limit("RHEL-OVAL entpackt", self.total, MAX_XML_BYTES, "Bytes")
            if chunk:
                return chunk


class _OvalRules:
    _NEEDED = frozenset({("definitions", "definition"), ("tests", "rpminfo_test"),
                         ("objects", "rpminfo_object"), ("states", "rpminfo_state")})

    def __init__(self, *, full: bool = False) -> None:
        self.elements: dict[str, Any] = {}
        self.definitions: list[Any] = []
        self._depth = 0
        self._section = ""
        self._builder: TreeBuilder | None = None
        self._nodes = 0
        self._chars = 0
        self._document = TreeBuilder() if full else None

    def _count_chars(self, count: int) -> None:
        self._chars += count
        if audit := _SOURCE_AUDIT.get():
            audit.measure("OVAL-Prüftexte", self._chars, MAX_OVAL_TEXT_CHARS)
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
            if audit := _SOURCE_AUDIT.get():
                audit.measure("OVAL-Prüfdaten", self._nodes, MAX_OVAL_ELEMENTS)
            if self._nodes > MAX_OVAL_ELEMENTS:
                raise _limit("RHEL-OVAL-Prüfdaten", self._nodes, MAX_OVAL_ELEMENTS, "XML-Knoten")
            self._count_chars(sum(len(key) + len(value) for key, value in attributes.items()))
            self._builder.start(tag, attributes)
        if self._document is not None:
            self._document.start(tag, attributes)

    def data(self, text: str) -> None:
        if self._builder is not None:
            self._count_chars(len(text))
            self._builder.data(text)
        if self._document is not None:
            self._document.data(text)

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
        if self._document is not None:
            self._document.end(tag)

    def close(self) -> Any:
        return self._document.close() if self._document is not None else None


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
        if node is None or _local_name(node) != "rpminfo_test":
            return None, set()
        obj, states = _oval_test_references(node, elements)
        name = _oval_rpm_name(obj)
        if name is None:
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
        operator = _OVAL_RPM_CHECKS.get(node.get("check", "all"))
        verdict = _truth(verdicts, operator) if operator is not None else None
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
        cves = _oval_cves(_child(definition, "metadata"))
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


def _fedora_cves(record: dict[str, Any]) -> set[str]:
    cves = set(_CVE.findall(str(record.get("notes", ""))))
    for bug in record.get("bugs", []):
        cves.update(_CVE.findall(str(bug.get("title", ""))))
    return cves


def _fedora_fixes(record: dict[str, Any], release: str) -> Iterator[tuple[str, str]]:
    for build in record.get("builds", []):
        if build.get("type", "rpm") != "rpm":
            continue
        parts = str(build.get("nvr", "")).rsplit("-", 2)
        if len(parts) != 3 or not re.search(rf"\.fc{re.escape(release)}(?:\.|$)", parts[2]):
            continue
        epoch = build.get("epoch")
        if epoch is None:
            epoch = 0
        if type(epoch) is not int or epoch < 0:
            raise SourceError("Die Fedora-Sicherheitsdaten enthalten eine ungültige Epoch-Angabe.")
        yield parts[0], f"{epoch}:{parts[1]}-{parts[2]}"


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
        cves = _fedora_cves(record)
        level = "critical" if record.get("severity") == "urgent" else record.get("severity")
        for name, fixed in _fedora_fixes(record, inventory.release):
            for package in packages.get(name, []):
                if rpm_compare(package.source_version, fixed) >= 0:
                    continue
                # Viele Sicherheitsupdates nennen keine CVE-Kennung; sie erscheinen dann unter der Update-Kennung.
                for cve in sorted(cves or {_fedora_alias_id(record)}):
                    findings.append(finding(package, cve, level, fixed))
    return findings


def _fedora_alias_id(record: dict[str, Any]) -> str:
    alias = record.get("alias")
    if not isinstance(alias, str) or not _FEDORA_ALIAS.fullmatch(alias):
        raise SourceError(_FEDORA_ROWS_ERROR)
    return alias


def _fedora_digest(row: dict[str, Any]) -> bytes:
    """Prüfsumme der Felder, die den Abgleich bestimmen; Karma, Kommentare und Datumsfelder zählen nicht."""

    def pick(value: Any, *keys: str) -> Any:
        return {key: value.get(key) for key in keys} if isinstance(value, dict) else value

    def each(value: Any, *keys: str) -> Any:
        return [pick(item, *keys) for item in value] if isinstance(value, list) else value

    relevant = [
        row.get("alias"), pick(row.get("release"), "name", "version"), row.get("status"), row.get("type"),
        row.get("severity"), row.get("notes"), each(row.get("bugs"), "title"),
        each(row.get("builds"), "type", "nvr", "epoch"),
    ]
    return hashlib.blake2b(json.dumps(relevant, sort_keys=True).encode(), digest_size=16).digest()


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


async def fedora_data(ctx: Any, release: str | None) -> list[dict[str, Any]]:
    return [record async for page in _fedora_pages(ctx, release) for record in page]


async def _fedora_pages(
    ctx: Any, release: str | None, *, overview: dict[str, set[str]] | None = None,
) -> AsyncIterator[list[dict[str, Any]]]:
    size = 0
    seen = set()
    previous: dict[str, bytes] = {}
    page = 1
    pages = None
    incomplete = False
    started = time.monotonic()
    limit = MAX_FEDORA_PAGES if release is not None else MAX_FEDORA_DISCOVERY_PAGES
    measurement = f"Seiten Fedora {release}" if release is not None else "Seiten Fedora-Übersicht"
    selected = f"releases=F{release}&" if release is not None else ""
    audit = _SOURCE_AUDIT.get()

    def page_url(page: int) -> str:
        return f"{FEDORA_URL}?{selected}type=security&status=stable&rows_per_page={FEDORA_PAGE_SIZE}&page={page}"

    def fits(reached: int) -> bool:
        if audit:
            audit.measure("Fedora-Speicher", reached, MAX_FEDORA_DATA_BYTES)
        if reached > MAX_FEDORA_DATA_BYTES:
            source_notice(str(_limit("Fedora-Speichergrenze", reached, MAX_FEDORA_DATA_BYTES, "Bytes")))
            return False
        return True

    cache = _SourcePages(page_url, limit)
    while page <= limit:
        try:
            async with _source_scan_step("Fedora-Laufzeit", started, SOURCE_SCAN_SECONDS, time.monotonic):
                data = await cache.load(ctx, page, source_json)
        except _SourceScanTimeout as exc:
            source_notice(str(exc))
            return
        except SourceLimitError as exc:
            source_notice(f"1 Fedora-Seite übersprungen (Seite {page}). {exc}", summary="Fedora-Seiten übersprungen.")
            incomplete = True
            if pages is not None and page >= pages:
                await cache.complete(page)
                return
            page += 1
            continue
        if not isinstance(data, dict) or not isinstance(data.get("updates"), list) or type(data.get("pages")) is not int:
            raise SourceError("Die Fedora-Sicherheitsdaten haben ein unbekanntes Format.")
        expected_pages = pages
        pages = data["pages"]
        updates = data["updates"]
        if audit:
            audit.measure(measurement, pages, limit)
        if pages > limit:
            source_notice(str(_limit("Fedora-Seitenzahl", pages, limit, "Seiten")))
            incomplete = True
        if not updates and page == 1 and pages in {0, 1}:
            raise Unsupported("Für diese Fedora-Version enthält Bodhi keine Sicherheitsdaten.")
        if pages < page or (expected_pages is not None and pages != expected_pages) or not updates:
            raise SourceError("Die Fedora-Sicherheitsdaten sind unvollständig.")
        if len(updates) > FEDORA_PAGE_SIZE:
            error = _limit("Fedora-Seitengröße", len(updates), FEDORA_PAGE_SIZE, "Einträge")
            source_notice(f"1 Fedora-Seite übersprungen (Seite {page}). {error}", summary="Fedora-Seiten übersprungen.")
            incomplete = True
            if page >= pages:
                await cache.complete(page)
                return
            page += 1
            continue
        reached = size + _fedora_page_size(updates, MAX_FEDORA_DATA_BYTES - size)
        if overview is None:
            size = reached
            if not fits(size):
                return
        fresh = []
        digests: dict[str, bytes] = {}
        for row in updates:
            alias = row.get("alias") if isinstance(row, dict) else None
            if not isinstance(alias, str) or not alias:
                raise SourceError(_FEDORA_ROWS_ERROR)
            digest = _fedora_digest(row)
            if alias in seen:
                # Ein neu stabiles Update verschiebt die Seitengrenzen: dieselbe Zeile steht dann auf zwei Seiten.
                if alias in digests or previous.get(alias) != digest:
                    raise SourceError(_FEDORA_ROWS_ERROR)
                if audit:
                    audit.skipped["Doppelt gelieferte Updates (identisch)"] += 1
            else:
                seen.add(alias)
                fresh.append(row)
                if overview is not None:
                    size += sys.getsizeof(alias)
            digests[alias] = digest
        if not fresh:
            raise SourceError(_FEDORA_ROWS_ERROR)
        updates[:] = fresh
        previous = digests
        yield updates
        if overview is not None:
            # Nur die aktuelle Seite und die bisher gesammelten Kennungen bleiben im Speicher.
            reached += sys.getsizeof(seen) + sys.getsizeof(overview)
            reached += sum(sys.getsizeof(version) + sys.getsizeof(keys) for version, keys in overview.items())
            if not fits(reached):
                return
        if page >= pages:
            await cache.complete(page)
            if not incomplete and not seen:
                raise Unsupported("Für diese Fedora-Version enthält Bodhi keine Sicherheitsdaten.")
            return
        del data, updates, row
        page += 1
    source_notice(str(_limit("Fedora-Seitenzahl", page, limit, "Seiten")))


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


async def _ubuntu_findings(ctx: Any, inventory: Inventory | None, skipped: dict[str, int] | None = None) -> list[dict[str, Any]]:
    if inventory is None:
        path, _ = await ubuntu_source(ctx)
        await asyncio.to_thread(_audit_ubuntu, path)
        return []
    if skipped is None:
        skipped = {}
    refresh_needed: list[os.stat_result] = []
    withdrawn: set[str] = set()
    for attempt in range(2):
        path, cached = await ubuntu_source(ctx)
        try:
            rows = await asyncio.to_thread(
                match_ubuntu_osv, inventory, path, skipped,
                refresh_needed=refresh_needed if cached else None, downloaded=not cached, withdrawn=withdrawn,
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

    refresh_failed = bool(refresh_needed)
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
                refreshed_withdrawals: set[str] = set()
                rows = await asyncio.to_thread(
                    match_ubuntu_osv, inventory, path, refreshed_skipped, withdrawn=refreshed_withdrawals,
                )
                withdrawn = refreshed_withdrawals
                cached = False
            elif not cached:
                rows = await asyncio.to_thread(_match_ubuntu_packages, inventory, refreshed_records)
                withdrawn = {entry.cve for entry in refreshed_records if entry.package is None}
            if not cached:
                skipped.clear()
                skipped.update(refreshed_skipped)
                refresh_failed = False
        except SourceError as exc:
            source_notice(f"Ubuntu-Neuabruf fehlgeschlagen. {exc}")
        except OSError:
            source_notice("Ubuntu-Neuabruf fehlgeschlagen. Das Archiv ist nicht mehr verfügbar.")

    if refresh_failed or any("Archivintegrität nicht vollständig geprüft" in reason or reason.startswith(
        "Quelle unvollständig: Ubuntu-Archiveingang"
    ) for reason in skipped):
        legacy = path.with_suffix(".good")
        for good in (_ubuntu_good_archive(path, inventory.release), legacy):
            previous_skipped: dict[str, int] = {}
            try:
                age = max(0, time.time() - good.stat().st_mtime)
                previous = await asyncio.to_thread(
                    match_ubuntu_osv, inventory, good, previous_skipped, remember=False, backup_source=path,
                )
            except (OSError, SourceError):
                continue
            if not previous_skipped or (good == legacy and previous and not any(
                reason.startswith("Quelle unvollständig:") for reason in previous_skipped
            )):
                for reason, count in previous_skipped.items():
                    skipped[reason] = skipped.get(reason, 0) + count
                source_notice(f"Ubuntu: letzter geprüfter Stand vor {age:.0f} Sekunden.")
                if previous_skipped:
                    source_notice("Ubuntu: Die Auslassungszahlen berücksichtigen beide Archive.")
                _extend_ubuntu_findings(rows, previous, withdrawn)
                break
    return rows


def _audit_ubuntu(path: Path) -> None:
    audit = _SOURCE_AUDIT.get()
    assert audit is not None
    sizes: dict[str, int] = {}
    slot = sys.getsizeof((None,)) - sys.getsizeof(())
    limit = min(MAX_UBUNTU_INDEX, MAX_UBUNTU_INDEX_CACHE)
    withdrawal_size = 0

    def measure(release: str) -> None:
        size = sizes[release] + withdrawal_size
        audit.measure(f"Index {release}", size, limit)
        if size > limit:
            raise _UbuntuIndexLimitError(
                "Die Ubuntu-CVE-Daten für diese Version überschreiten die Speichergrenze. "
                "Bitte Deck aktualisieren und erneut prüfen."
            )

    with _ubuntu_archive(path) as (source, _):
        for record in _ubuntu_records(source):
            audit.entries += 1
            if _ubuntu_record_cve(record, audit) is None:
                continue
            if record.get("withdrawn"):
                audit.skipped["Zurückgezogen"] += 1
                withdrawal_size += _ubuntu_entry_size(next(_ubuntu_record_entries(record, set()))) + slot
                continue
            releases = {
                item.get("package", {}).get("ecosystem", "").split(":")[1]
                for item in record.get("affected", [])
                if item.get("package", {}).get("ecosystem", "").startswith("Ubuntu:")
            }
            if not releases:
                audit.skipped["Keine Ubuntu-Pakete"] += 1
            for release in releases:
                ecosystems = {f"Ubuntu:{release}", f"Ubuntu:{release}:LTS"}
                for entry in _ubuntu_record_entries(record, ecosystems):
                    if entry.error:
                        raise SourceError(entry.error)
                    sizes[release] = sizes.get(release, sys.getsizeof(())) + _ubuntu_entry_size(entry) + slot
                    measure(release)
    for release in sizes:
        measure(release)
    if not sizes:
        raise SourceError("Das Ubuntu-CVE-Archiv enthält keine auswertbaren Pakete.")


async def _debian_findings(ctx: Any, inventory: Inventory | None, unrated: dict | None = None) -> list[dict[str, Any]]:
    data = await source_json(ctx, DEBIAN_URL)
    if inventory is not None:
        return await asyncio.to_thread(match_debian, inventory, data, unrated)
    audit = _SOURCE_AUDIT.get()
    assert audit is not None
    if not isinstance(data, dict) or not data:
        raise SourceError("Die Debian-Sicherheitsdaten sind leer oder ungültig.")
    covered = False
    for records in data.values():
        if not isinstance(records, dict):
            raise SourceError("Die Debian-Sicherheitsdaten haben ein unbekanntes Format.")
        for identifier, record in records.items():
            audit.entry(record)
            if not _CVE.fullmatch(identifier):
                audit.skipped["Keine CVE-Kennung"] += 1
            elif not isinstance(record, dict) or not isinstance(record.get("releases"), dict):
                raise SourceError("Die Debian-Sicherheitsdaten haben ein unbekanntes Format.")
            else:
                for release in record["releases"].values():
                    if not isinstance(release, dict):
                        raise SourceError("Die Debian-Sicherheitsdaten haben ein unbekanntes Format.")
                    if not _debian_fixed_version(release)[1] and release.get("status") in {"resolved", "open"}:
                        audit.skipped["Ungültige Korrekturversion, gilt als betroffen ohne bekannte Korrektur"] += 1
                    covered = True
    if not covered:
        raise Unsupported("Der Security Tracker enthält keine auswertbaren Debian-Versionen.")
    return []


async def _fedora_findings(ctx: Any, inventory: Inventory | None, unrated: dict | None = None) -> list[dict[str, Any]]:
    if inventory is not None:
        return match_fedora(inventory, await fedora_data(ctx, inventory.release))
    audit = _SOURCE_AUDIT.get()
    assert audit is not None
    releases: dict[str, set[str]] = {}
    async for rows in _fedora_pages(ctx, None, overview=releases):
        for row in rows:
            release = row.get("release")
            if not isinstance(release, dict):
                raise SourceError("Die Bodhi-Übersicht enthält einen Eintrag ohne gültige Fedora-Version.")
            name = release.get("name")
            if isinstance(name, str) and _FEDORA_OTHER.match(name):
                continue
            version = str(release.get("version", ""))
            if not re.fullmatch(r"[0-9]+", version):
                raise SourceError("Die Bodhi-Übersicht enthält einen Eintrag ohne gültige Fedora-Version.")
            releases.setdefault(version, set()).add(row["alias"])
        del rows, row, release
    if not releases:
        raise Unsupported("Bodhi enthält keine auswertbaren Fedora-Versionen.")
    for release, overview_aliases in sorted(releases.items()):
        release_aliases: set[str] = set()
        usable = False
        async for rows in _fedora_pages(ctx, release):
            for row in rows:
                audit.entry(row)
                if str(row.get("release", {}).get("version")) != release:
                    raise SourceError("Bodhi liefert Sicherheitsdaten für eine andere Fedora-Version.")
                release_aliases.add(row["alias"])
                if row.get("status") != "stable" or row.get("type") != "security":
                    audit.skipped["Kein stabiles Sicherheitsupdate"] += 1
                    continue
                cves = _fedora_cves(row)
                fixes = list(_fedora_fixes(row, release))
                if not fixes:
                    audit.skipped["Keine passende RPM-Korrektur"] += 1
                    continue
                if not cves:
                    _fedora_alias_id(row)
                    audit.skipped["Sicherheitsupdate ohne CVE-Kennung, unter der Update-Kennung gemeldet"] += 1
                usable = True
        # Zwischen Übersicht und Versionsabfrage können weitere Updates stabil werden.
        if not overview_aliases.issubset(release_aliases):
            raise SourceError(f"Die Sicherheitsupdates für Fedora {release} weichen von der Bodhi-Übersicht ab.")
        if not usable:
            raise Unsupported(f"Bodhi enthält keine auswertbaren Sicherheitsupdates für Fedora {release}.")
    return []


async def _rhel_findings(ctx: Any, inventory: Inventory | None, unrated: dict | None = None) -> list[dict[str, Any]]:
    if inventory is not None:
        return await rpm_findings(ctx, inventory)
    for major in ("8", "9"):
        body = await _rhel_oval_data(ctx, major)
        await asyncio.to_thread(_audit_oval_rules, body)
    from .cve_csaf import check_rhel

    await check_rhel(ctx, Inventory("rhel", "10", "", ()))
    return []


async def _rhel_oval_data(ctx: Any, major: str) -> bytes:
    return await source_bytes(ctx, f"{RHEL_URL}/RHEL{major}/rhel-{major}-including-unpatched.oval.xml.bz2")


SOURCE_READERS = {
    "debian": _debian_findings,
    "ubuntu": _ubuntu_findings,
    "rhel": _rhel_findings,
    "fedora": _fedora_findings,
}


async def audit_source(ctx: Any, name: str, audit: SourceAudit) -> None:
    audit.complete = False
    token = _SOURCE_AUDIT.set(audit)
    notices_token = _SOURCE_NOTICES.set(None)
    try:
        await SOURCE_READERS[name](ctx, None)
        if not audit.entries:
            raise SourceError("Die CVE-Datenquelle enthält keine Einträge.")
        audit.complete = True
    except (TypeError, AttributeError, RecursionError) as exc:
        raise SourceError("Die CVE-Datenquelle enthält ungültige Einträge.") from exc
    finally:
        _SOURCE_NOTICES.reset(notices_token)
        _SOURCE_AUDIT.reset(token)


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
        details = skipped if inventory.distro == "ubuntu" else unrated
        rows = await SOURCE_READERS[inventory.distro](ctx, inventory, details)
        unique: dict[tuple[str, str, str], dict[str, Any]] = {}
        compare = deb_compare if inventory.distro in {"debian", "ubuntu"} else rpm_compare
        for row in rows:
            key = _finding_key(row)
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
