"""RHEL-Pakete lokal mit den veröffentlichten CSAF-Sicherheitsupdates vergleichen."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote

from .cve import (
    _SOURCE_AUDIT,
    _SOURCE_NOTICES,
    SOURCE_SCAN_SECONDS,
    Inventory,
    Package,
    SourceError,
    SourceLimitError,
    SourceNetworkError,
    Unsupported,
    _limit,
    _source_scan_step,
    _SourcePages,
    _SourceScanTimeout,
    finding,
    rpm_compare,
    source_json,
    source_notice,
)

API_URL = "https://access.redhat.com/hydra/rest/securitydata"
PAGE_SIZE = 1000
MAX_PAGES = 256
MAX_ADVISORIES = 20_000
_ADVISORY = re.compile(r"RH(?:SA|BA|EA)-[0-9]{4}:[0-9]+")
_CVE = re.compile(r"CVE-[0-9]{4}-[0-9]{4,}")


@dataclass(frozen=True)
class Product:
    name: str
    version: str
    arch: str
    scope: str


def _mapping(value: Any) -> dict:
    if not isinstance(value, dict):
        raise SourceError("Die RHEL-CSAF-Daten enthalten einen ungültigen Eintrag.")
    return value


def _list(value: Any) -> list:
    if not isinstance(value, list):
        raise SourceError("Die RHEL-CSAF-Daten enthalten eine ungültige Liste.")
    return value


async def advisory_ids(ctx: Any, major: str, *, started: float | None = None) -> list[str]:
    if started is None:
        started = time.monotonic()
    return sorted([advisory async for batch in _advisory_pages(ctx, major, started) for advisory in batch])


async def _advisory_pages(ctx: Any, major: str, started: float) -> AsyncIterator[list[str]]:
    selected = 0
    seen: set[str] = set()
    release = re.compile(rf"\.el{re.escape(major)}(?:[_.+@]|$)")
    page = 1
    incomplete = False

    def page_url(page: int) -> str:
        return f"{API_URL}/csaf.json?per_page={PAGE_SIZE}&page={page}&isCompressed=false"

    cache = _SourcePages(page_url, MAX_PAGES)
    while page <= MAX_PAGES:
        try:
            async with _source_scan_step("RHEL-CSAF-Laufzeit", started, SOURCE_SCAN_SECONDS, time.monotonic):
                rows = _list(await cache.load(ctx, page, source_json))
            if audit := _SOURCE_AUDIT.get():
                audit.measure("CSAF-Seiten", page, MAX_PAGES)
        except _SourceScanTimeout as exc:
            source_notice(str(exc))
            return
        except SourceLimitError as exc:
            source_notice(
                f"1 RHEL-CSAF-Seite übersprungen (Seite {page}). {exc}", summary="RHEL-CSAF-Seiten übersprungen.",
            )
            incomplete = True
            page += 1
            continue
        if len(rows) > PAGE_SIZE:
            source_notice(
                f"1 RHEL-CSAF-Seite übersprungen (Seite {page}): erreicht {len(rows)}, Grenze {PAGE_SIZE} Einträge.",
                summary="RHEL-CSAF-Seiten übersprungen.",
            )
            incomplete = True
            page += 1
            continue
        identifiers = []
        over_limit = False
        for value in rows:
            row = _mapping(value)
            advisory = row.get("RHSA")
            packages = _list(row.get("released_packages"))
            if not isinstance(advisory, str) or not _ADVISORY.fullmatch(advisory) or advisory in seen:
                raise SourceError("Der RHEL-CSAF-Index enthält ungültige oder doppelte Kennungen.")
            if not all(isinstance(package, str) for package in packages):
                raise SourceError("Der RHEL-CSAF-Index enthält ungültige Paketnamen.")
            seen.add(advisory)
            if any(release.search(package) for package in packages):
                if audit := _SOURCE_AUDIT.get():
                    audit.measure("CSAF-Sicherheitsmeldungen", selected + 1, MAX_ADVISORIES)
                if selected >= MAX_ADVISORIES:
                    over_limit = True
                    break
                selected += 1
                identifiers.append(advisory)
        final_page = len(rows) < PAGE_SIZE
        if final_page and not over_limit:
            if incomplete and not seen:
                await cache.discard()
            else:
                await cache.complete(page)
        if identifiers:
            yield sorted(identifiers)
        if over_limit:
            source_notice(str(_limit("RHEL-CSAF-Meldungszahl", selected + 1, MAX_ADVISORIES, "Meldungen")))
            return
        if final_page:
            if not selected and not incomplete:
                raise Unsupported("Für diese RHEL-Version enthält der CSAF-Index keine Sicherheitsupdates.")
            return
        page += 1
    source_notice(str(_limit("RHEL-CSAF-Seitenzahl", page, MAX_PAGES, "Seiten")))


def _platform(cpe: Any, release: str) -> str:
    if not isinstance(cpe, str):
        raise SourceError("Einer RHEL-CSAF-Plattform fehlt die CPE-Kennung.")
    fields = cpe.split(":")
    if cpe.startswith("cpe:/") and len(fields) >= 5:
        kind, vendor, product, version = fields[1][1:], fields[2], fields[3], fields[4]
    elif cpe.startswith("cpe:2.3:") and len(fields) >= 6:
        kind, vendor, product, version = fields[2:6]
    else:
        raise SourceError("Die RHEL-CSAF-Daten enthalten eine unbekannte CPE-Kennung.")
    if kind != "o" or vendor != "redhat" or not product.startswith("enterprise_linux"):
        return "excluded"
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
        raise SourceError("Die RHEL-CSAF-Daten nennen keine eindeutige Betriebssystemversion.")
    if version.split(".")[0] != release.split(".")[0]:
        return "excluded"
    if "." in version and "." not in release:
        return "unsupported"
    if "." in version and version != release:
        return "excluded"
    return "matched" if product == "enterprise_linux" else "unsupported"


def _rpm(purl: Any, scope: str) -> Product:
    if not isinstance(purl, str) or not purl.startswith("pkg:rpm/redhat/") or "#" in purl:
        raise SourceError("Die RHEL-CSAF-Daten enthalten eine unbekannte RPM-Kennung.")
    path, separator, query = purl[len("pkg:rpm/redhat/"):].partition("?")
    name, at, version = path.rpartition("@")
    qualifiers = parse_qs(query, keep_blank_values=True)
    name, version = unquote(name), unquote(version)
    arch = qualifiers.get("arch", [""])
    epoch = qualifiers.get("epoch", ["0"])
    if (
        not at or not separator or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+._-]*", name)
        or not re.fullmatch(r"[0-9][A-Za-z0-9+.:~^_-]*", version)
        or len(arch) != 1 or not re.fullmatch(r"[A-Za-z0-9_]+", arch[0])
        or len(epoch) != 1 or not re.fullmatch(r"[0-9]+", epoch[0])
    ):
        raise SourceError("Die RHEL-CSAF-Daten enthalten eine unvollständige RPM-Version.")
    if ":" in version:
        inline_epoch, version = version.split(":", 1)
        if not inline_epoch.isdigit() or ("epoch" in qualifiers and int(inline_epoch) != int(epoch[0])):
            raise SourceError("Eine RHEL-CSAF-Version enthält widersprüchliche Epoch-Angaben.")
        epoch = [inline_epoch]
    return Product(name, f"{int(epoch[0])}:{version}", arch[0], scope)


def _products(tree: dict, release: str) -> tuple[dict[str, Product], bool]:
    products: dict[str, dict] = {}

    def add(product: Any) -> None:
        row = _mapping(product)
        identifier = row.get("product_id")
        if not isinstance(identifier, str) or not identifier or identifier in products:
            raise SourceError("Die RHEL-CSAF-Daten enthalten ungültige oder doppelte Produktkennungen.")
        products[identifier] = row

    def walk(branches: Any, depth: int = 0) -> None:
        if depth > 30:
            raise SourceError("Der RHEL-CSAF-Produktbaum ist zu tief verschachtelt.")
        for value in _list(branches):
            row = _mapping(value)
            if "product" in row:
                add(row["product"])
            if "branches" in row:
                walk(row["branches"], depth + 1)

    walk(tree.get("branches", []))
    for row in _list(tree.get("full_product_names", [])):
        add(row)
    mapped: dict[str, Product] = {}
    covered = False
    for value in _list(tree.get("relationships")):
        row = _mapping(value)
        identifier = _mapping(row.get("full_product_name")).get("product_id")
        component = products.get(row.get("product_reference"))
        platform = products.get(row.get("relates_to_product_reference"))
        if row.get("category") != "default_component_of" or component is None or platform is None:
            raise SourceError("Eine RHEL-CSAF-Produktbeziehung kann nicht zugeordnet werden.")
        if not isinstance(identifier, str) or not identifier or identifier in mapped:
            raise SourceError("Die RHEL-CSAF-Daten enthalten doppelte Produktbeziehungen.")
        platform_helper = _mapping(platform.get("product_identification_helper"))
        scope = _platform(platform_helper.get("cpe"), release)
        if scope == "excluded":
            mapped[identifier] = Product("", "0", "", scope)
            continue
        component_helper = _mapping(component.get("product_identification_helper"))
        mapped[identifier] = _rpm(component_helper.get("purl"), scope)
        covered = covered or scope == "matched"
    if not mapped:
        raise SourceError("Die RHEL-CSAF-Daten enthalten keine auswertbaren Paketbeziehungen.")
    return mapped, covered


def _installed(product: Product, packages: tuple[Package, ...]) -> list[tuple[Package, str]]:
    if product.arch == "src":
        return [(package, package.source_version) for package in packages if package.source == product.name]
    return [(package, package.version) for package in packages if package.name == product.name and package.arch == product.arch]


def _severities(vulnerability: dict, fallback: Any) -> tuple[Any, dict[str, Any]]:
    general = fallback
    scoped: dict[str, Any] = {}
    for value in _list(vulnerability.get("threats", [])):
        threat = _mapping(value)
        if threat.get("category") != "impact":
            continue
        if "product_ids" not in threat:
            general = threat.get("details")
        else:
            for identifier in _list(threat["product_ids"]):
                if not isinstance(identifier, str):
                    raise SourceError("Eine RHEL-CSAF-Einstufung enthält eine ungültige Produktkennung.")
                scoped[identifier] = threat.get("details")
    return general, scoped


def match_advisory(inventory: Inventory, data: Any) -> tuple[list[dict], bool]:
    data = _mapping(data)
    document = _mapping(data.get("document"))
    products, covered = _products(_mapping(data.get("product_tree")), inventory.release)
    fallback = _mapping(document.get("aggregate_severity", {})).get("text")
    vulnerabilities = _list(data.get("vulnerabilities"))
    if not vulnerabilities:
        raise SourceError("Das RHEL-CSAF-Sicherheitsupdate enthält keine Schwachstellenangaben.")
    audit = _SOURCE_AUDIT.get()
    covered = covered and audit is None
    findings = []
    for value in vulnerabilities:
        vulnerability = _mapping(value)
        cve = vulnerability.get("cve")
        if not isinstance(cve, str) or not _CVE.fullmatch(cve):
            raise SourceError("Das RHEL-CSAF-Sicherheitsupdate enthält eine ungültige CVE-Kennung.")
        status = _mapping(vulnerability.get("product_status"))
        fixed = _list(status.get("fixed", []))
        if not fixed:
            raise SourceError("Das RHEL-CSAF-Sicherheitsupdate enthält keine zugeordneten korrigierten Pakete.")
        levels = None
        for identifier in fixed:
            if not isinstance(identifier, str) or identifier not in products:
                raise SourceError("Eine CVE aus den RHEL-CSAF-Daten verweist auf ein unbekanntes Produkt.")
            product = products[identifier]
            if product.scope == "excluded":
                continue
            if levels is None:
                levels = _severities(vulnerability, fallback)
            general, scoped = levels
            level = scoped.get(identifier)
            if audit:
                # Eine Hauptversionsprüfung umfasst auch Produkte für konkrete Unterversionen.
                covered = True
            for package, installed in _installed(product, inventory.packages):
                if rpm_compare(installed, product.version) >= 0:
                    continue
                if product.scope == "unsupported":
                    raise Unsupported("Für dieses RHEL-Paket ist der EUS- oder Versionskanal aus der Paketliste nicht eindeutig prüfbar.")
                findings.append(finding(package, cve, level if level is not None else general, product.version))
    return findings, covered


async def check_rhel(ctx: Any, inventory: Inventory) -> list[dict]:
    major = inventory.release.split(".")[0]
    if inventory.distro != "rhel" or not major.isdigit() or int(major) < 10:
        raise Unsupported("Der RHEL-CSAF-Abgleich unterstützt RHEL ab Version 10.")
    started = time.monotonic()
    findings: list[tuple[str, list[dict]]] = []
    covered = False
    failure: SourceError | None = None
    checked = False
    notices = _SOURCE_NOTICES.get()
    before = notices.total if notices is not None else 0

    async def check(advisory: str) -> tuple[list[dict], bool, SourceError | None]:
        try:
            async with _source_scan_step("RHEL-CSAF-Laufzeit", started, SOURCE_SCAN_SECONDS, time.monotonic):
                data = await source_json(ctx, f"{API_URL}/csaf/{advisory}.json")
                document = _mapping(_mapping(data).get("document"))
                if _mapping(document.get("tracking")).get("id") != advisory:
                    raise SourceError("Das RHEL-CSAF-Dokument gehört nicht zur angeforderten Sicherheitsmeldung.")
                if audit := _SOURCE_AUDIT.get():
                    audit.entry(data)
                rows, supported = await asyncio.to_thread(match_advisory, inventory, data)
            return rows, supported, None
        except SourceError as exc:
            return [], False, exc

    try:
        # Meldungen einer Seite prüfen, solange die gemeinsame Frist noch läuft.
        async for identifiers in _advisory_pages(ctx, major, started):
            timeout = None
            checked = True
            for offset in range(0, len(identifiers), 2):
                batch = identifiers[offset:offset + 2]
                results = await asyncio.gather(*(check(advisory) for advisory in batch))
                for advisory, (rows, supported, error) in zip(batch, results):
                    if rows:
                        findings.append((advisory, rows))
                    covered = covered or supported
                    if isinstance(error, SourceNetworkError):
                        timeout = error
                    elif isinstance(error, _SourceScanTimeout):
                        timeout = timeout or error
                    elif isinstance(error, SourceLimitError):
                        source_notice(
                            f"1 RHEL-CSAF-Meldung {advisory} übersprungen. {error}",
                            summary="RHEL-CSAF-Meldungen übersprungen.",
                        )
                    else:
                        failure = failure or error
                if isinstance(timeout, SourceNetworkError):
                    raise timeout
                if timeout is not None:
                    source_notice(str(timeout))
                    break
            if timeout is not None:
                break
    except SourceNetworkError as exc:
        if not findings or notices is None:
            raise
        source_notice(str(exc))
    else:
        if failure is not None:
            raise failure
        if checked and not covered and (notices is None or notices.total == before):
            raise Unsupported("Die CSAF-Daten enthalten keine eindeutig passende RHEL-Version für diesen Server.")
    return [row for _, rows in sorted(findings) for row in rows]
