"""RHEL-CSAF: vollständige öffentliche Daten und genaue Produktzuordnung."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import sys
from contextlib import asynccontextmanager, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "shield"


@pytest.fixture
def csaf(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    from nodvard_deck_ext_shield import cve_csaf

    yield cve_csaf
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


def _inventory(csaf, name="openssl", version="0:1.0-1.el10", arch="x86_64", release="10.1", source=None):
    return csaf.Inventory("rhel", release, "", (csaf.Package(name, version, source or name, version, arch),))


def _product(identifier, helper):
    return {"product": {"product_id": identifier, "product_identification_helper": helper}}


def _advisory(identifier="RHSA-2026:1001", name="openssl", version="1.1-1.el10", arch="x86_64", epoch=0):
    return {
        "document": {"tracking": {"id": identifier}, "aggregate_severity": {"text": "Important"}},
        "product_tree": {
            "branches": [
                _product("os", {"cpe": "cpe:/o:redhat:enterprise_linux:10.1"}),
                _product("rpm", {"purl": f"pkg:rpm/redhat/{name}@{version}?arch={arch}&epoch={epoch}"}),
            ],
            "relationships": [{
                "category": "default_component_of", "product_reference": "rpm", "relates_to_product_reference": "os",
                "full_product_name": {"product_id": "combined"},
            }],
        },
        "vulnerabilities": [{"cve": "CVE-2026-12345", "product_status": {"fixed": ["combined"]}}],
    }


def _index(identifier="RHSA-2026:1001", name="openssl", release="el10"):
    return {"RHSA": identifier, "released_packages": [f"{name}-1.1-1.{release}.x86_64"]}


def test_matches_only_fixed_product_relationship(csaf):
    document = _advisory()
    document["product_tree"]["branches"].append(_product(
        "other-rpm", {"purl": "pkg:rpm/redhat/curl@9.0-1.el10?arch=x86_64&epoch=0"},
    ))
    document["product_tree"]["relationships"].append({
        "category": "default_component_of", "product_reference": "other-rpm", "relates_to_product_reference": "os",
        "full_product_name": {"product_id": "other-combined"},
    })
    document["vulnerabilities"].append({
        "cve": "CVE-2026-54321", "product_status": {"fixed": ["other-combined"]},
    })
    findings, covered = csaf.match_advisory(_inventory(csaf), document)
    assert covered
    assert [(row["package"], row["cve"], row["fixed_version"]) for row in findings] == [
        ("openssl", "CVE-2026-12345", "0:1.1-1.el10"),
    ]


@pytest.mark.parametrize("arch", ["aarch64", "noarch"])
def test_different_binary_arch_is_not_matched(csaf, arch):
    findings, covered = csaf.match_advisory(_inventory(csaf), _advisory(arch=arch))
    assert covered
    assert findings == []


@pytest.mark.parametrize("cpe", [
    "cpe:/o:redhat:enterprise_linux:9", "cpe:/o:redhat:enterprise_linux:10.2", "cpe:/o:other:enterprise_linux:10.1",
])
def test_other_distribution_or_minor_release_is_excluded(csaf, cpe):
    document = _advisory()
    document["product_tree"]["branches"][0]["product"]["product_identification_helper"]["cpe"] = cpe
    assert csaf.match_advisory(_inventory(csaf), document) == ([], False)


def test_other_product_with_non_rpm_component_is_excluded(csaf):
    document = _advisory()
    document["product_tree"]["branches"][0]["product"]["product_identification_helper"]["cpe"] = (
        "cpe:/a:redhat:openshift:4.19"
    )
    document["product_tree"]["branches"][1]["product"]["product_identification_helper"]["purl"] = (
        "pkg:oci/example@sha256:abc"
    )
    assert csaf.match_advisory(_inventory(csaf), document) == ([], False)


def test_eus_channel_is_not_assumed_from_os_release(csaf):
    document = _advisory()
    document["product_tree"]["branches"][0]["product"]["product_identification_helper"]["cpe"] = (
        "cpe:/o:redhat:enterprise_linux_eus:10.1"
    )
    with pytest.raises(csaf.Unsupported, match="EUS"):
        csaf.match_advisory(_inventory(csaf), document)


def test_epoch_and_source_version_are_compared(csaf):
    inventory = _inventory(csaf, name="openssl-libs", version="1:1.0-1.el10", source="openssl")
    older_epoch = _advisory(version="99.0-1.el10", arch="src", epoch=0)
    assert csaf.match_advisory(inventory, older_epoch)[0] == []
    newer_epoch = _advisory(version="0.5-1.el10", arch="src", epoch=2)
    findings, _ = csaf.match_advisory(inventory, newer_epoch)
    assert findings[0]["package"] == "openssl-libs"
    assert findings[0]["fixed_version"] == "2:0.5-1.el10"


def test_product_scoped_impact_wins_over_unrelated_impact(csaf):
    document = _advisory()
    document["vulnerabilities"][0]["threats"] = [
        {"category": "impact", "details": "Critical", "product_ids": ["elsewhere"]},
        {"category": "impact", "details": "Low", "product_ids": ["combined"]},
    ]
    findings, _ = csaf.match_advisory(_inventory(csaf), document)
    assert findings[0]["severity"] == "low"


@pytest.mark.parametrize("change", ["unknown-product", "missing-purl", "missing-fixed", "bad-epoch", "empty-vulnerabilities"])
def test_ambiguous_document_never_becomes_empty_success(csaf, change):
    document = _advisory()
    if change == "unknown-product":
        document["vulnerabilities"][0]["product_status"]["fixed"] = ["missing"]
    elif change == "missing-purl":
        document["product_tree"]["branches"][1]["product"]["product_identification_helper"] = {}
    elif change == "missing-fixed":
        document["vulnerabilities"][0]["product_status"] = {"known_affected": ["combined"]}
    elif change == "bad-epoch":
        document["product_tree"]["branches"][1]["product"]["product_identification_helper"]["purl"] = (
            "pkg:rpm/redhat/openssl@1.1-1.el10?arch=x86_64&epoch=unknown"
        )
    else:
        document["vulnerabilities"] = []
    with pytest.raises(csaf.SourceError):
        csaf.match_advisory(_inventory(csaf), document)


@pytest.mark.asyncio
async def test_requests_are_identical_for_different_installed_packages(csaf, monkeypatch):
    source = AsyncMock(side_effect=[
        [_index(), _index("RHSA-2026:1002", "curl"), _index("RHSA-2026:1003", "openssl", "el9")],
        _advisory(), _advisory("RHSA-2026:1002", "curl"),
    ])
    monkeypatch.setattr(csaf, "source_json", source)
    await csaf.check_rhel(object(), _inventory(csaf))
    first = [call.args[1] for call in source.call_args_list]
    source.reset_mock(side_effect=True)
    source.side_effect = [
        [_index(), _index("RHSA-2026:1002", "curl"), _index("RHSA-2026:1003", "openssl", "el9")],
        _advisory(), _advisory("RHSA-2026:1002", "curl"),
    ]
    await csaf.check_rhel(object(), _inventory(csaf, name="private-package"))
    second = [call.args[1] for call in source.call_args_list]
    assert first == second
    assert len(first) == 3
    assert all("package=" not in url and "private-package" not in url and "openssl" not in url for url in first)


@pytest.mark.asyncio
async def test_package_specific_unsupported_does_not_change_download_set(csaf, monkeypatch):
    eus = _advisory()
    eus["product_tree"]["branches"][0]["product"]["product_identification_helper"]["cpe"] = (
        "cpe:/o:redhat:enterprise_linux_eus:10.1"
    )
    source = AsyncMock(side_effect=[
        [_index(), _index("RHSA-2026:1002", "curl"), _index("RHSA-2026:1003", "bash")],
        eus, _advisory("RHSA-2026:1002", "curl"), _advisory("RHSA-2026:1003", "bash"),
    ])
    monkeypatch.setattr(csaf, "source_json", source)
    with pytest.raises(csaf.Unsupported):
        await csaf.check_rhel(object(), _inventory(csaf))
    assert source.await_count == 4


@pytest.mark.asyncio
async def test_pagination_continues_through_full_pages(csaf, monkeypatch):
    monkeypatch.setattr(csaf, "PAGE_SIZE", 1)
    source = AsyncMock(side_effect=[[_index()], [_index("RHSA-2026:1002")], []])
    monkeypatch.setattr(csaf, "source_json", source)
    assert await csaf.advisory_ids(object(), "10") == ["RHSA-2026:1001", "RHSA-2026:1002"]
    assert "page=3" in source.call_args.args[1]


@pytest.mark.asyncio
async def test_index_accepts_at_sign_architecture(csaf, monkeypatch):
    row = {"RHSA": "RHSA-2026:1001", "released_packages": ["openssl-0:1.1-1.el10@x86_64"]}
    monkeypatch.setattr(csaf, "source_json", AsyncMock(return_value=[row]))
    assert await csaf.advisory_ids(object(), "10") == ["RHSA-2026:1001"]


@pytest.mark.asyncio
async def test_duplicate_pages_and_limits_are_errors(csaf, monkeypatch):
    monkeypatch.setattr(csaf, "PAGE_SIZE", 1)
    source = AsyncMock(side_effect=[[_index()], [_index()]])
    monkeypatch.setattr(csaf, "source_json", source)
    with pytest.raises(csaf.SourceError, match="doppelte"):
        await csaf.advisory_ids(object(), "10")
    monkeypatch.setattr(csaf, "SOURCE_SCAN_SECONDS", -1)
    with pytest.raises(csaf.SourceError, match="RHEL-CSAF-Laufzeit.*Grenze -1 Sekunden"):
        await csaf.advisory_ids(object(), "10")


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [[], {}, [{"RHSA": "RHSA-2026:1001", "affected_packages": ["openssl-1.el10"]}]])
async def test_empty_or_malformed_index_is_not_safe(csaf, monkeypatch, index):
    monkeypatch.setattr(csaf, "source_json", AsyncMock(return_value=index))
    with pytest.raises(csaf.SourceError):
        await csaf.advisory_ids(object(), "10")


@pytest.mark.asyncio
async def test_mismatched_advisory_identifier_is_rejected(csaf, monkeypatch):
    source = AsyncMock(side_effect=[[_index()], _advisory("RHSA-2026:9999")])
    monkeypatch.setattr(csaf, "source_json", source)
    with pytest.raises(csaf.SourceError, match="angeforderten"):
        await csaf.check_rhel(object(), _inventory(csaf))


def test_duplicate_product_relationship_is_rejected(csaf):
    document = _advisory()
    document["product_tree"]["relationships"].append(copy.deepcopy(document["product_tree"]["relationships"][0]))
    with pytest.raises(csaf.SourceError, match="doppelte"):
        csaf.match_advisory(_inventory(csaf), document)


@contextmanager
def _notices():
    from nodvard_deck_ext_shield.cve import _SOURCE_NOTICES, _SourceNotices

    notices = []
    collector = _SourceNotices()
    token = _SOURCE_NOTICES.set(collector)
    try:
        yield notices
    finally:
        _SOURCE_NOTICES.reset(token)
        notices.extend(collector.messages())


@pytest.mark.asyncio
@pytest.mark.parametrize("pages", [101, 102])
async def test_index_reads_past_100_full_pages_to_the_end(csaf, monkeypatch, pages):
    async def source(ctx, url):
        page = int(url.split("page=")[-1].split("&")[0])
        start = 1000 + (page - 1) * csaf.PAGE_SIZE
        if page >= pages:
            return []
        return [_index(f"RHSA-2026:{start + offset}", release="el10" if offset == csaf.PAGE_SIZE - 1 else "el9")
                for offset in range(csaf.PAGE_SIZE)]

    loader = AsyncMock(side_effect=source)
    monkeypatch.setattr(csaf, "source_json", loader)
    identifiers = await csaf.advisory_ids(object(), "10")
    assert len(identifiers) == pages - 1
    assert loader.await_count == pages
    assert f"RHSA-2026:{999 + (pages - 1) * csaf.PAGE_SIZE}" in identifiers


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["rows", "bytes"])
async def test_index_skips_one_oversized_page_and_keeps_neighbors(csaf, monkeypatch, boundary):
    monkeypatch.setattr(csaf, "PAGE_SIZE", 1)
    oversized = ([_index("RHSA-2026:9998"), _index("RHSA-2026:9999")] if boundary == "rows"
                 else csaf._limit("CVE-Download", 513, 512, "Bytes"))
    loader = AsyncMock(side_effect=[[_index()], oversized, [_index("RHSA-2026:1002")], []])
    monkeypatch.setattr(csaf, "source_json", loader)
    with _notices() as notices:
        identifiers = await csaf.advisory_ids(object(), "10")
    assert identifiers == ["RHSA-2026:1001", "RHSA-2026:1002"]
    assert loader.await_count == 4
    assert len(notices) == 1 and "1 RHEL-CSAF-Seite übersprungen (Seite 2)" in notices[0]
    assert ("erreicht 2, Grenze 1" if boundary == "rows" else "513 Bytes, Grenze 512 Bytes") in notices[0]


@pytest.mark.asyncio
async def test_index_retries_when_only_the_empty_last_page_was_read(csaf, tmp_path, monkeypatch):
    from nodvard_deck_ext_shield import cve

    ctx = SimpleNamespace(data_dir=tmp_path)
    monkeypatch.setattr(csaf, "PAGE_SIZE", 1)
    skipped = True

    async def source(_ctx, url):
        cache = cve._SOURCE_PAGES.get()
        cache.prepare(tmp_path, 512)
        first_page = "&page=1&" in url
        if url in cache.cached_gaps or (skipped and first_page):
            raise cve._SourceDownloadSizeLimit(513, 512)
        rows = [_index()] if first_page else []
        if not cache.count:
            await cve._store_source_file(cve._source_path(tmp_path, url), json.dumps(rows).encode(), cache.stamp)
        return rows

    monkeypatch.setattr(csaf, "source_json", source)
    with _notices():
        assert await csaf.advisory_ids(ctx, "10") == []

    skipped = False
    with _notices():
        assert await csaf.advisory_ids(ctx, "10") == ["RHSA-2026:1001"]


@pytest.mark.asyncio
async def test_index_skips_expired_page_when_an_advisory_moves(csaf, tmp_path, monkeypatch):
    from nodvard_deck_ext_shield import cve

    body = json.dumps([_index()]).encode()
    current = body
    downloads = []

    @asynccontextmanager
    async def stream(method, url, **kwargs):
        downloads.append(url)
        async def chunks(size):
            if "&page=1&" in url:
                yield current
            else:
                yield body if "&page=2&" in url else b"[]"
        yield SimpleNamespace(status_code=200, aiter_bytes=chunks)

    ctx = SimpleNamespace(data_dir=tmp_path, http=SimpleNamespace(stream=stream))
    monkeypatch.setattr(cve, "MAX_ADVISORY_BYTES", len(body))
    monkeypatch.setattr(csaf, "PAGE_SIZE", 1)
    url = f"{csaf.API_URL}/csaf.json?per_page={csaf.PAGE_SIZE}&page=1&isCompressed=false"
    await cve.source_json(ctx, url)
    os.utime(next((tmp_path / "cve-cache").iterdir()), (0, 0))
    current = body + b" "

    with _notices() as notices:
        identifiers = await csaf.advisory_ids(ctx, "10")
    assert identifiers == ["RHSA-2026:1001"]
    assert len(notices) == 1 and "RHEL-CSAF-Seite übersprungen (Seite 1)" in notices[0]

    downloads.clear()
    with _notices() as cached_notices:
        assert await csaf.advisory_ids(ctx, "10") == identifiers
    assert cached_notices == notices
    assert downloads == []


@pytest.mark.asyncio
async def test_csaf_index_and_final_advisory_share_one_deadline(csaf, monkeypatch):
    clock = [0]
    monkeypatch.setattr(csaf, "SOURCE_SCAN_SECONDS", 1)
    monkeypatch.setattr(csaf, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    interrupted = asyncio.Event()

    async def source(ctx, url):
        if "/csaf.json?" in url:
            clock[0] = 0.98
            return [_index()]
        try:
            await asyncio.sleep(10)
        finally:
            interrupted.set()

    monkeypatch.setattr(csaf, "source_json", source)
    with _notices() as notices:
        async with asyncio.timeout(0.5):
            rows = await csaf.check_rhel(object(), _inventory(csaf))
    assert rows == []
    assert interrupted.is_set()
    assert any("RHEL-CSAF-Laufzeit" in notice for notice in notices)


@pytest.mark.parametrize("cached", [True, False])
async def test_csaf_checks_discovered_advisories_before_the_index_expires(csaf, tmp_path, monkeypatch, cached):
    clock = [0]
    fetched = []
    identifier = "RHSA-2026:1001"
    advisory_url = f"{csaf.API_URL}/csaf/{identifier}.json"
    monkeypatch.setattr(csaf, "PAGE_SIZE", 1)
    monkeypatch.setattr(csaf, "SOURCE_SCAN_SECONDS", 1)
    monkeypatch.setattr(csaf, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    @asynccontextmanager
    async def stream(method, url, **kwargs):
        fetched.append(url)

        async def chunks(size):
            if url == advisory_url:
                body = _advisory(identifier)
            elif "&page=1&" in url:
                body = [_index(identifier)]
            else:
                clock[0] = 2
                body = []
            yield json.dumps(body).encode()

        yield SimpleNamespace(status_code=200, aiter_bytes=chunks)

    ctx = SimpleNamespace(data_dir=tmp_path, http=SimpleNamespace(stream=stream))
    if cached:
        await csaf.source_json(ctx, advisory_url)
        fetched.clear()
    with _notices() as notices:
        rows = await csaf.check_rhel(ctx, _inventory(csaf))

    assert [row["cve"] for row in rows] == ["CVE-2026-12345"]
    assert len(notices) == 1 and "RHEL-CSAF-Laufzeit" in notices[0]
    assert fetched.count(advisory_url) == (0 if cached else 1)


@pytest.mark.parametrize("expired_page", [0, 1, 2])
async def test_csaf_refreshes_the_page_set_when_one_page_expires(csaf, tmp_path, monkeypatch, expired_page):
    monkeypatch.setattr(csaf, "PAGE_SIZE", 1)
    downloaded = []
    first = 1001

    @asynccontextmanager
    async def stream(method, url, **kwargs):
        downloaded.append(url)
        page = int(url.split("&page=")[1].split("&")[0])

        async def chunks(size):
            yield json.dumps([_index(f"RHSA-2026:{first + page - 1}")] if page < 3 else []).encode()

        yield SimpleNamespace(status_code=200, aiter_bytes=chunks)

    ctx = SimpleNamespace(data_dir=tmp_path, http=SimpleNamespace(stream=stream))
    assert await csaf.advisory_ids(ctx, "10") == ["RHSA-2026:1001", "RHSA-2026:1002"]
    path = tmp_path / "cve-cache" / hashlib.sha256(downloaded[expired_page].encode()).hexdigest()
    os.utime(path, (0, 0))
    first += 1

    for _ in range(2):
        assert await csaf.advisory_ids(ctx, "10") == ["RHSA-2026:1002", "RHSA-2026:1003"]
    assert len(downloaded) == 6


@pytest.mark.asyncio
async def test_csaf_checks_2001_advisories_in_batches(csaf, monkeypatch):
    identifiers = [f"RHSA-2026:{number}" for number in range(1000, 3001)]

    async def source(ctx, url):
        if "/csaf.json?" in url:
            page = int(url.split("&page=")[1].split("&")[0])
            start = (page - 1) * csaf.PAGE_SIZE
            return [_index(identifier) for identifier in identifiers[start:start + csaf.PAGE_SIZE]]
        identifier = url.rsplit("/", 1)[1].removesuffix(".json")
        return _advisory(identifier)

    loader = AsyncMock(side_effect=source)
    monkeypatch.setattr(csaf, "source_json", loader)
    rows = await csaf.check_rhel(object(), _inventory(csaf))
    assert len(rows) == 2001
    assert loader.await_count == 2004
    assert loader.call_args.args[1].endswith("RHSA-2026:3000.json")


@pytest.mark.asyncio
async def test_csaf_index_selects_more_than_2000_advisories(csaf, monkeypatch):
    pages = [[_index(f"RHSA-2026:{number}") for number in range(start, start + 1000)] for start in (1000, 2000)]
    pages.append([_index("RHSA-2026:3000")])
    monkeypatch.setattr(csaf, "source_json", AsyncMock(side_effect=pages))
    identifiers = await csaf.advisory_ids(object(), "10")
    assert len(identifiers) == 2001 and identifiers[-1] == "RHSA-2026:3000"


@pytest.mark.asyncio
async def test_csaf_keeps_findings_before_and_after_a_large_advisory(csaf, monkeypatch):
    identifiers = [f"RHSA-2026:{number}" for number in range(1001, 1004)]
    first, last = _advisory(identifiers[0]), _advisory(identifiers[2])
    last["vulnerabilities"][0]["cve"] = "CVE-2026-54321"
    loader = AsyncMock(side_effect=[
        list(map(_index, identifiers)), first, csaf._limit("CVE-Download", 513, 512, "Bytes"), last,
    ])
    monkeypatch.setattr(csaf, "source_json", loader)
    with _notices() as notices:
        rows = await csaf.check_rhel(object(), _inventory(csaf))
    assert [row["cve"] for row in rows] == ["CVE-2026-12345", "CVE-2026-54321"]
    assert loader.await_count == 4
    assert len(notices) == 1
    assert "1 RHEL-CSAF-Meldung RHSA-2026:1002 übersprungen" in notices[0]
    assert "513 Bytes, Grenze 512 Bytes" in notices[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["index", "advisories"])
async def test_csaf_time_budget_keeps_completed_results(csaf, monkeypatch, stage):
    clock = [0]
    monkeypatch.setattr(csaf, "SOURCE_SCAN_SECONDS", 1)
    monkeypatch.setattr(csaf, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    if stage == "index":
        monkeypatch.setattr(csaf, "PAGE_SIZE", 1)

        async def source(ctx, url):
            if "&page=2&" in url:
                clock[0] = 2
            return [_index()]

        monkeypatch.setattr(csaf, "source_json", AsyncMock(side_effect=source))
        with _notices() as notices:
            assert await csaf.advisory_ids(object(), "10") == ["RHSA-2026:1001"]
    else:
        async def source(ctx, url):
            if "/csaf.json?" in url:
                return [_index(f"RHSA-2026:{number}") for number in range(1001, 1004)]
            if url.endswith("1003.json"):
                clock[0] = 2
            return _advisory(url.rsplit("/", 1)[1].removesuffix(".json"))

        loader = AsyncMock(side_effect=source)
        monkeypatch.setattr(csaf, "source_json", loader)
        with _notices() as notices:
            assert len(await csaf.check_rhel(object(), _inventory(csaf))) == 2
        assert loader.await_count == 4
    assert len(notices) == 1
    assert "erreicht 2 Sekunden, Grenze 1 Sekunden" in notices[0]


@pytest.mark.parametrize("stage", ["index", "advisories"])
async def test_csaf_aborts_on_network_timeout(csaf, tmp_path, monkeypatch, stage):
    calls = []
    expected = 1 if stage == "index" else 3

    @asynccontextmanager
    async def stream(method, url, **kwargs):
        calls.append(url)
        if len(calls) > expected:
            pytest.fail("Nach einer Unterbrechung darf keine weitere Anfrage beginnen.")
        if stage == "index" or "/csaf.json?" not in url:
            raise httpx.ReadTimeout("interne Angabe")

        async def chunks(size):
            yield json.dumps([_index(f"RHSA-2026:{number}") for number in range(1001, 1005)]).encode()

        yield SimpleNamespace(status_code=200, aiter_bytes=chunks)

    ctx = SimpleNamespace(data_dir=tmp_path, http=SimpleNamespace(stream=stream))
    with _notices(), pytest.raises(csaf.SourceError, match="Internetverbindung") as caught:
        if stage == "index":
            await csaf.advisory_ids(ctx, "10")
        else:
            await csaf.check_rhel(ctx, _inventory(csaf))
    assert not isinstance(caught.value, csaf.SourceLimitError)
    assert len(calls) == expected


@pytest.mark.parametrize("stage", ["index", "advisories"])
async def test_csaf_host_check_keeps_findings_after_a_late_network_timeout(csaf, tmp_path, monkeypatch, stage):
    from nodvard_deck_ext_shield import cve

    calls = []
    monkeypatch.setattr(csaf, "PAGE_SIZE", 2 if stage == "index" else 10)

    @asynccontextmanager
    async def stream(method, url, **kwargs):
        calls.append(url)
        if "&page=2&" in url or url.endswith("1003.json"):
            raise httpx.ReadTimeout("interne Angabe")
        if "&page=1&" in url:
            count = 2 if stage == "index" else 5
            data = [_index(f"RHSA-2026:{number}") for number in range(1001, 1001 + count)]
        else:
            identifier = url.rsplit("/", 1)[1].removesuffix(".json")
            data = _advisory(identifier, name="openssl" if identifier.endswith("1001") else "example")

        async def chunks(size):
            yield json.dumps(data).encode()

        yield SimpleNamespace(status_code=200, aiter_bytes=chunks)

    stdout = (
        '@@os\nID=rhel\nVERSION_ID="10.1"\n@@packages\n'
        'ii \topenssl\t0:1.0-1.el10\topenssl-1.0-1.el10.src.rpm\t0:1.0-1.el10\tx86_64\n@@end\n'
    )
    ctx = SimpleNamespace(
        data_dir=tmp_path, http=SimpleNamespace(stream=stream), hosts=SimpleNamespace(get=AsyncMock(return_value=object())),
        exec=SimpleNamespace(read_access=lambda *args, **kwargs: nullcontext(),
                             run=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=stdout))),
    )

    result = await cve.check_host(ctx, "host-1")

    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-12345"]
    assert result["counts"]["high"] == 1
    assert "Quelle unvollständig" in result["error"] and "Internetverbindung" in result["error"]
    assert len(calls) == (4 if stage == "index" else 5)
    assert not any(url.endswith("1005.json") for url in calls)


async def test_csaf_index_enforces_its_advisory_budget(csaf, monkeypatch):
    monkeypatch.setattr(csaf, "MAX_ADVISORIES", 2, raising=False)
    loader = AsyncMock(return_value=[_index(f"RHSA-2026:{n}") for n in range(1001, 1004)])
    monkeypatch.setattr(csaf, "source_json", loader)
    with _notices() as notices:
        identifiers = await csaf.advisory_ids(object(), "10")
    assert identifiers == ["RHSA-2026:1001", "RHSA-2026:1002"]
    assert "Grenze 2 Meldungen" in " ".join(notices)
