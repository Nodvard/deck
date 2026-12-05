"""CVE-Abgleich: Distributionsversionen, Datenquellen, Cache und rein lesende Paketlisten."""

from __future__ import annotations

import asyncio
import bz2
import contextlib
import io
import json
import lzma
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from defusedxml.common import DefusedXmlException


@pytest.fixture
def cve(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"))
    from nodvard_deck_ext_shield import cve

    yield cve
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


APT = """@@os
ID=debian
VERSION_ID="12"
VERSION_CODENAME=bookworm
@@packages
ii \tlibssl3:amd64\t3.0.11-1~deb12u1+b1\topenssl\t3.0.11-1~deb12u1\tamd64
rc \tremoved\t1.0-1\tremoved\t1.0-1\tall
@@end
"""


def inventory(cve, distro="debian", release="12", codename="bookworm", version="1.0-1"):
    return cve.Inventory(distro, release, codename, (cve.Package("libexample", version, "example", version, "x86_64"),))


@pytest.mark.parametrize(("a", "b", "expected"), [
    ("1:1.0-1", "2.0-1", 1), ("1.0~rc1-1", "1.0-1", -1),
    ("1.0-9", "1.0-10", -1), ("1.0", "1.0-0", 0),
    ("1.0-1+deb12u2", "1.0-1+deb12u10", -1),
    ("1.0-1+b1", "1.0-1", 1), ("1.01", "1.1", 0),
])
def test_debian_version_order(cve, a, b, expected):
    assert cve.deb_compare(a, b) == expected
    assert cve.deb_compare(b, a) == -expected


@pytest.mark.parametrize(("a", "b", "expected"), [
    ("1:1.0-1.el9", "0:9.0-1.el9", 1), ("0:1.0-9.el9", "1.0-10.el9", -1),
    ("1.0~rc1-1", "1.0-1", -1), ("1.0^git1", "1.0", 1),
    ("1.0^git1", "1.0.1", -1), ("1.01-1", "1.1-1", 0),
    ("1.0a", "1.0.1", -1),
])
def test_rpm_version_order(cve, a, b, expected):
    assert cve.rpm_compare(a, b) == expected
    assert cve.rpm_compare(b, a) == -expected


def test_inventory_uses_source_version_and_ignores_removed_packages(cve):
    parsed = cve.parse_inventory(APT)
    assert (parsed.distro, parsed.release, parsed.codename) == ("debian", "12", "bookworm")
    assert parsed.packages == (cve.Package("libssl3:amd64", "3.0.11-1~deb12u1+b1", "openssl", "3.0.11-1~deb12u1", "amd64"),)


def test_inventory_keeps_rpm_source_epoch_and_signature(cve):
    raw = "@@os\nID=fedora\nVERSION_ID=43\n@@packages\nii \tlibexample\t2:1.0-1.fc43\texample-1.0-1.fc43.src.rpm\t2:1.0-1.fc43\tx86_64\tRSA/SHA256, Key ID abcd\n@@end"
    parsed = cve.parse_inventory(raw)
    assert parsed.packages[0].source == "example"
    assert parsed.packages[0].source_version == "2:1.0-1.fc43"
    assert parsed.packages[0].signature.endswith("abcd")


def test_rpm_key_records_are_skipped_and_missing_source_has_binary_fallback(cve):
    raw = "@@os\nID=fedora\nVERSION_ID=43\n@@packages\nii \tgpg-pubkey\t0:abc-123\t(none)\t0:abc-123\t(none)\t(none)\nii \texample\t0:1.0-1.fc43\t(none)\t0:1.0-1.fc43\tx86_64\t(none)\n@@end"
    parsed = cve.parse_inventory(raw)
    assert len(parsed.packages) == 1
    assert parsed.packages[0].source == "example"


def test_incomplete_package_configuration_cannot_be_ignored(cve):
    with pytest.raises(cve.SourceError):
        cve.parse_inventory(APT.replace("ii ", "iF "))


@pytest.mark.parametrize("raw", [APT.replace("@@end", ""), APT.replace("\topenssl\t", "\tbad;name\t"), APT.replace("\tamd64\n", "\n")])
def test_incomplete_or_malformed_inventory_fails(cve, raw):
    with pytest.raises(cve.SourceError):
        cve.parse_inventory(raw)


def test_derivatives_are_not_silently_matched_as_their_parent_distribution(cve):
    with pytest.raises(cve.Unsupported):
        cve.parse_inventory(APT.replace("ID=debian", "ID=linuxmint\nID_LIKE=debian"))


def test_debian_source_release_and_backported_fix(cve):
    data = {"openssl": {
        "CVE-2026-1001": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "3.0.11-1~deb12u2", "urgency": "high"}}},
        "CVE-2026-1002": {"releases": {"trixie": {"status": "open", "urgency": "high"}}},
        "CVE-2026-1003": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "0", "urgency": "high"}}},
        "CVE-2026-1004": {"releases": {"bookworm": {"status": "open", "urgency": "not yet assigned"}}},
    }}
    findings = cve.match_debian(cve.parse_inventory(APT), data)
    assert [(row["cve"], row["severity"]) for row in findings] == [("CVE-2026-1001", "high")]
    fixed = APT.replace("3.0.11-1~deb12u1", "3.0.11-1~deb12u2")
    assert cve.match_debian(cve.parse_inventory(fixed), data) == []


def archive(*records):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:xz") as stream:
        for index, record in enumerate(records):
            raw = json.dumps(record).encode()
            member = tarfile.TarInfo(f"osv/cve/2026/{index}.json")
            member.size = len(raw)
            stream.addfile(member, io.BytesIO(raw))
    return out.getvalue()


def test_debian_malformed_fixed_version_cannot_report_clean(cve):
    data = {"example": {"CVE-2026-1001": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "not-a-version"}}}}}
    with pytest.raises(cve.SourceError):
        cve.match_debian(inventory(cve), data)


@pytest.mark.parametrize(("release", "expected"), [
    ({"status": "undetermined"}, {"no_fix": 0, "unimportant": 0, "undetermined": 1, "foreign": 0}),
    ({"status": "resolved"}, {"no_fix": 1, "unimportant": 0, "undetermined": 0, "foreign": 0}),
    ({"status": "open", "urgency": "unimportant"}, {"no_fix": 1, "unimportant": 1, "undetermined": 0, "foreign": 0}),
    ({"status": "open", "urgency": "not yet assigned"}, {"no_fix": 1, "unimportant": 0, "undetermined": 0, "foreign": 0}),
])
def test_debian_unclear_entry_is_counted_not_fatal(cve, release, expected):
    data = {"example": {"CVE-2026-1001": {"releases": {"bookworm": release}},
                        "CVE-2026-1002": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "2.0-1", "urgency": "high"}}}}}
    unrated: dict = {}
    findings = cve.match_debian(inventory(cve), data, unrated)
    assert [row["cve"] for row in findings] == ["CVE-2026-1002"]
    assert unrated == expected


def test_debian_clean_server_has_zero_counts(cve):
    data = {"example": {"CVE-2026-1001": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "0.5-1"}}}}}
    unrated: dict = {}
    assert cve.match_debian(inventory(cve), data, unrated) == []
    assert unrated == {"no_fix": 0, "unimportant": 0, "undetermined": 0, "foreign": 0}


def tracker_excerpt():
    return json.loads((Path(__file__).parent / "fixtures" / "shield_cve" / "debian-tracker-ausschnitt-echt.json").read_text())


def excerpt_inventory(cve, codename, pam, sqlite, release="12"):
    return cve.Inventory("debian", release, codename, (
        cve.Package("libpam0g", pam, "pam", pam, "amd64"), cve.Package("libpam-modules", pam, "pam", pam, "amd64"),
        cve.Package("libsqlite3-0", sqlite, "sqlite3", sqlite, "amd64"),
        cve.Package("librtmp1", "2.4+20151223.gitfa8646d.1-2", "rtmpdump", "2.4+20151223.gitfa8646d.1-2", "amd64"),
    ))


def test_real_tracker_excerpt_current_bookworm_has_no_findings(cve):
    unrated: dict = {}
    inv = excerpt_inventory(cve, "bookworm", "1.5.2-6+deb12u2", "3.40.1-2+deb12u2")
    assert cve.match_debian(inv, tracker_excerpt(), unrated) == []
    assert unrated == {"no_fix": 3, "unimportant": 1, "undetermined": 2, "foreign": 0}


def test_real_tracker_excerpt_old_bookworm_packages_are_found(cve):
    inv = excerpt_inventory(cve, "bookworm", "1.5.2-6+deb12u1", "3.40.1-2+deb12u1")
    found = {(row["package"], row["cve"]) for row in cve.match_debian(inv, tracker_excerpt())}
    assert found == {("libpam0g", "CVE-2024-22365"), ("libpam-modules", "CVE-2024-22365"), ("libsqlite3-0", "CVE-2025-6965")}


def test_real_tracker_excerpt_trixie_sqlite_before_fix(cve):
    inv = excerpt_inventory(cve, "trixie", "1.7.0-5", "3.46.1-7", release="13")
    found = {(row["package"], row["cve"]) for row in cve.match_debian(inv, tracker_excerpt())}
    assert found == {("libsqlite3-0", "CVE-2025-7709")}


def test_packages_not_from_debian_count_only_open_undetermined_or_newer_fix(cve):
    def entry(**release):
        return {"releases": {"bookworm": release}}
    data = {"zfs-linux": {
        "CVE-2026-2001": entry(status="resolved", fixed_version="2.1.11-1+deb12u1", urgency="high"),
        "CVE-2026-2002": entry(status="resolved", fixed_version="2.3.0-1", urgency="high"),
        "CVE-2026-2003": entry(status="open", urgency="low"),
        "CVE-2026-2004": entry(status="undetermined"),
        "CVE-2026-2005": entry(status="resolved", fixed_version="0"),
    }}
    inv = cve.Inventory("debian", "12", "bookworm", (cve.Package("zfsutils-linux", "2.2.10-pve1", "zfs-linux", "2.2.10-pve1", "amd64"),))
    unrated: dict = {}
    assert cve.match_debian(inv, data, unrated) == []
    assert unrated == {"no_fix": 0, "unimportant": 0, "undetermined": 0, "foreign": 3}


@pytest.mark.parametrize(("name", "version", "foreign"), [
    ("zfs-linux", "2.2.10-pve1", True), ("apparmor", "4.1.1-pmx1", True), ("grub2", "2.12-9+pmx2", True),
    ("lvm2", "2.03.31-2+pmx1", True), ("shim", "16.1-2+pmx1", True),
    ("openssl", "3.0.11-1~deb12u2", False), ("curl", "7.88.1-10+deb12u5+b1", False), ("pam", "1.5.2-6~bpo12+1", False),
])
def test_foreign_version_pattern(cve, name, version, foreign):
    data = {name: {"CVE-2026-3001": {"releases": {"bookworm": {"status": "open", "urgency": "low"}}}}}
    inv = cve.Inventory("debian", "12", "bookworm", (cve.Package(name, version, name, version, "amd64"),))
    unrated: dict = {}
    cve.match_debian(inv, data, unrated)
    assert (unrated["foreign"], unrated["no_fix"]) == ((1, 0) if foreign else (0, 1))


def test_proxmox_package_names_missing_from_the_feed_cause_nothing(cve):
    inv = cve.Inventory("debian", "12", "bookworm", (cve.Package("pve-manager", "8.4.1", "pve-manager", "8.4.1", "all"),
                                                      cve.Package("proxmox-ve", "8.4.0", "proxmox-ve", "8.4.0", "all")))
    unrated: dict = {}
    assert cve.match_debian(inv, tracker_excerpt(), unrated) == []
    assert unrated == {"no_fix": 0, "unimportant": 0, "undetermined": 0, "foreign": 0}


async def test_check_host_reports_ok_with_unrated_counts(cve, tmp_path):
    feed = json.dumps({"openssl": {"CVE-2026-1001": {"releases": {"bookworm": {"status": "undetermined"}}}}}).encode()
    ctx = context(tmp_path, feed)
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok"
    assert result["unrated"] == {"no_fix": 0, "unimportant": 0, "undetermined": 1, "foreign": 0}


def osv(ecosystem="Ubuntu:24.04:LTS", events=None):
    return {"id": "UBUNTU-CVE-2026-1001", "severity": [{"type": "Ubuntu", "score": "critical"}],
            "affected": [{"package": {"ecosystem": ecosystem, "name": "example"},
                          "ranges": [{"type": "ECOSYSTEM", "events": events or [{"introduced": "0"}, {"fixed": "1.0-2ubuntu1"}]}]}]}


def test_ubuntu_bulk_json_release_source_version_and_fixed_boundary(cve):
    inv = inventory(cve, "ubuntu", "24.04", "noble", "1.0-1ubuntu1")
    body = archive(osv(), osv("Ubuntu:22.04:LTS"), {"id": "USN-1234-1"})
    rows = cve.match_ubuntu_osv(inv, body)
    assert len(rows) == 1 and rows[0]["severity"] == "critical"
    assert rows[0]["fixed_version"] == "1.0-2ubuntu1"
    assert cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble", "1.0-2ubuntu1"), body) == []


def test_ubuntu_matches_explicit_source_versions_outside_ranges(cve):
    record = osv(events=[{"introduced": "2.0-1"}, {"fixed": "2.0-2"}])
    record["affected"][0]["versions"] = ["1.0-1"]
    body = archive(record)
    inv = cve.Inventory("ubuntu", "24.04", "noble", (
        cve.Package("libexample", "1.0-1+b1", "example", "1.0-1", "amd64"),
    ))
    assert cve.match_ubuntu_osv(inv, body) == [{
        "package": "libexample", "installed_version": "1.0-1+b1", "cve": "CVE-2026-1001",
        "severity": "critical", "fixed_version": None,
    }]
    assert cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble", "1.0-2"), body) == []


@pytest.mark.parametrize("size", [16 * 1024 * 1024 - 1, 16 * 1024 * 1024 + 1])
def test_ubuntu_members_around_old_limit(cve, size):
    raw = json.dumps(osv()).encode()
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:xz", preset=0) as stream:
        member = tarfile.TarInfo("osv/cve/2026/example.json")
        member.size = size
        stream.addfile(member, io.BytesIO(raw + b" " * (size - len(raw))))
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), out.getvalue())
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]


@pytest.mark.parametrize("damage", ["truncated", "checksum", "tar", "json"])
async def test_ubuntu_damaged_archive_reports_reason_and_retry(cve, tmp_path, damage):
    body = archive(osv())
    if damage == "truncated":
        body = body[:-12]
    elif damage == "checksum":
        damaged = bytearray(body)
        damaged[-24] ^= 1
        body = bytes(damaged)
    elif damage == "tar":
        raw = lzma.decompress(body)
        end = 512 + ((len(json.dumps(osv()).encode()) + 511) // 512) * 512
        body = lzma.compress(raw[:end])
    else:
        body = lzma.compress(lzma.decompress(body).replace(b'"affected"', b'!affected!', 1))
    ctx = ubuntu_context(tmp_path, body)
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert "beschädigt oder unvollständig" in result["error"]
    assert "erneut" in result["error"]
    assert result["findings"] == []
    assert cve._UBUNTU_INDEX is None
    ctx.http.get.assert_not_awaited()
    assert not list((tmp_path / "cve-cache").iterdir())


@pytest.mark.parametrize("size", [65_700_000, 128 * 1024 * 1024 - 4, 128 * 1024 * 1024 + 4])
async def test_ubuntu_streams_large_downloads_to_disk(cve, tmp_path, size, monkeypatch):
    body = archive(osv())
    ctx = ubuntu_context(tmp_path, body)

    async def chunks(chunk_size):
        assert chunk_size == 64 * 1024
        yield body
        left = size - len(body)
        while left:
            count = min(left, chunk_size)
            yield b"\0" * count
            left -= count

    def no_read_bytes(*args):
        pytest.fail("Das Archiv muss stückweise gelesen werden.")

    ctx.http.response.aiter_bytes = chunks
    monkeypatch.setattr(Path, "read_bytes", no_read_bytes)
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    path = next((tmp_path / "cve-cache").iterdir())
    assert path.stat().st_size == size
    assert ctx.http.response.closed
    ctx.http.get.assert_not_awaited()
    ctx.http.stream.assert_called_once_with("GET", cve.UBUNTU_OSV_URL, timeout=60.0, follow_redirects=False)
    assert (await cve.check_host(ctx, "host-1"))["status"] == "ok"
    assert ctx.http.stream.call_count == 1


@pytest.mark.parametrize("kind", [tarfile.REGTYPE, tarfile.XHDTYPE, tarfile.GNUTYPE_LONGNAME])
def test_ubuntu_rejects_huge_members_before_reading(cve, kind):
    member = tarfile.TarInfo("huge.json")
    member.size = 32 * 1024 * 1024 * 1024
    member.type = kind
    body = lzma.compress(member.tobuf(format=tarfile.GNU_FORMAT) + b"\0" * 1024)
    with pytest.raises(cve.SourceError, match="64 MiB.*Deck aktualisieren"):
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body)
    assert cve._UBUNTU_INDEX is None


def test_ubuntu_counts_tar_padding_towards_expanded_limit(cve, monkeypatch):
    body = archive(osv())
    raw = lzma.decompress(body)
    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", len(raw) - 1)
    with pytest.raises(cve.SourceError, match="16 GiB.*Deck aktualisieren"):
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body)
    assert cve._UBUNTU_INDEX is None


@pytest.mark.parametrize("size", [4 * 1024**3 - 1, 4 * 1024**3 + 1])
def test_ubuntu_archives_around_old_expanded_limit(cve, tmp_path, size):
    class Zeros:
        def read(self, size):
            return b"\0" * size

    path = tmp_path / "large.tar.xz"
    raw = json.dumps(osv()).encode()
    left = size - len(raw)
    index = 0
    with lzma.open(path, "wb", preset=0) as compressed, tarfile.open(fileobj=compressed, mode="w|") as stream:
        while left:
            member = tarfile.TarInfo(f"padding/{index}.txt")
            member.size = min(left, 16 * 1024 * 1024)
            stream.addfile(member, Zeros())
            left -= member.size
            index += 1
        member = tarfile.TarInfo("osv/cve/2026/example.json")
        member.size = len(raw)
        stream.addfile(member, io.BytesIO(raw))
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), path.read_bytes())
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]


def test_ubuntu_bounds_the_release_index(cve, monkeypatch):
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 100)
    with pytest.raises(cve.SourceError, match="Speichergrenze.*Deck aktualisieren"):
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv()))
    assert cve._UBUNTU_INDEX is None


def test_ubuntu_counts_explicit_versions_towards_the_index_limit(cve, monkeypatch):
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    record = osv()
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 2048)
    assert cve.match_ubuntu_osv(inv, archive(record))
    record["affected"][0]["versions"] = [f"1.0-{revision}" for revision in range(100)]
    with pytest.raises(cve.SourceError, match="Speichergrenze"):
        cve.match_ubuntu_osv(inv, archive(record))


def test_ubuntu_limits_json_values_before_building_the_index(cve, monkeypatch):
    record = osv()
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_VALUES", 40, raising=False)
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    assert cve.match_ubuntu_osv(inv, archive(record))
    record["references"] = [{"type": "WEB", "url": "https://example.org"} for _ in range(10)]
    with pytest.raises(cve.SourceError, match="zu viele JSON-Werte"):
        cve.match_ubuntu_osv(inv, archive(record))
    assert cve._UBUNTU_INDEX is None


def test_ubuntu_index_excludes_unused_package_and_range_fields(cve, monkeypatch):
    record = osv()
    affected = record["affected"][0]
    affected["package"]["purl"] = "pkg:deb/ubuntu/example?" + "x" * 2048
    affected["ranges"][0]["database_specific"] = {"note": "x" * 2048}
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 2048)
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(record))
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]


def test_ubuntu_reads_json_strings_and_literals_across_chunks(cve):
    record = {"padding": "x" * (64 * 1024 - len('{"padding": "') - 1) + '"\n', **osv()}
    prefix_size = len(json.dumps(record).removesuffix("}")) + len(', "number": ')
    extra = 128 * 1024 - prefix_size - 2
    record["padding"] += "x" * extra
    record["number"] = 1.25e-10
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(record))
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]


def test_ubuntu_limits_json_text_in_a_member(cve, monkeypatch):
    record = osv()
    record["details"] = "Hinweis " * 128
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_CHARS", 512)
    with pytest.raises(cve.SourceError, match="zu viel JSON-Text"):
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(record))
    assert cve._UBUNTU_INDEX is None


def test_ubuntu_bounds_decompression_time(cve, monkeypatch):
    monkeypatch.setattr(cve, "UBUNTU_PARSE_SECONDS", -1)
    with pytest.raises(cve.SourceError, match="fünf Minuten.*Auslastung.*erneut"):
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv()))
    assert cve._UBUNTU_INDEX is None


def test_ubuntu_bounds_the_xz_dictionary(cve, monkeypatch):
    def oversized_dictionary(*args, **kwargs):
        assert kwargs["memlimit"] == 128 * 1024 * 1024
        raise lzma.LZMAError("Memory usage limit exceeded")

    body = archive(osv())
    monkeypatch.setattr(cve.lzma, "LZMADecompressor", oversized_dictionary)
    with pytest.raises(cve.SourceError, match="Komprimierung.*Arbeitsspeicher.*Deck aktualisieren"):
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body)


async def test_ubuntu_download_limit_stops_unknown_length_response(cve, tmp_path, monkeypatch):
    ctx = ubuntu_context(tmp_path, b"a" * 1024)
    monkeypatch.setattr(cve, "MAX_UBUNTU_DOWNLOAD", 100)
    with pytest.raises(cve.SourceError, match="Download.*256 MiB.*Deck aktualisieren"):
        await cve.ubuntu_source(ctx)
    assert ctx.http.response.closed
    assert not list((tmp_path / "cve-cache").iterdir())


@pytest.mark.parametrize("error", [ConnectionError("private detail"), TimeoutError()])
async def test_ubuntu_interrupted_download_is_removed(cve, tmp_path, error):
    ctx = ubuntu_context(tmp_path, archive(osv()))

    async def interrupted(size):
        yield b"partial"
        raise error

    ctx.http.response.aiter_bytes = interrupted
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert "Internetverbindung" in result["error"] and "erneut" in result["error"]
    assert "private detail" not in result["error"]
    assert ctx.http.response.closed
    assert not list((tmp_path / "cve-cache").iterdir())


@pytest.mark.parametrize("status", [200, 302, 503])
async def test_ubuntu_empty_or_failed_response_has_a_next_step(cve, tmp_path, status):
    ctx = ubuntu_context(tmp_path, b"")
    ctx.http.response.status_code = status
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert ("leer" if status == 200 else f"HTTP {status}") in result["error"]
    assert "erneut" in result["error"]
    assert not list((tmp_path / "cve-cache").iterdir())


async def test_ubuntu_storage_failure_has_a_next_step(cve, tmp_path, monkeypatch):
    ctx = ubuntu_context(tmp_path, archive(osv()))

    def denied(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(Path, "mkdir", denied)
    with pytest.raises(cve.SourceError, match="Speicherplatz und Schreibrechte"):
        await cve.ubuntu_source(ctx)


async def test_ubuntu_retry_downloads_after_corrupt_cache(cve, tmp_path):
    ctx = ubuntu_context(tmp_path, b"broken")
    await cve.ubuntu_source(ctx)
    ctx = ubuntu_context(tmp_path, archive(osv()))
    assert (await cve.check_host(ctx, "host-1"))["status"] == "error"
    ctx.http.stream.assert_not_called()
    assert (await cve.check_host(ctx, "host-1"))["status"] == "ok"
    assert ctx.http.stream.call_count == 1


@pytest.mark.parametrize("events", [
    [{"introduced": "0"}, {"unknown": "1.0-2"}],
    [{"introduced": "0"}, {"fixed": "1.0-2"}, {"introduced": "1.2:3.0"}],
])
async def test_ubuntu_retry_downloads_after_invalid_version_boundary(cve, tmp_path, events):
    invalid = ubuntu_context(tmp_path, archive(osv(events=events)))
    path = await cve.ubuntu_source(invalid)
    ctx = ubuntu_context(tmp_path, archive(osv()))

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert "Versionsgrenze" in result["error"]
    assert not path.exists()
    ctx.http.stream.assert_not_called()

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    ctx.http.stream.assert_called_once()


async def test_ubuntu_invalid_boundary_only_blocks_hosts_with_the_source_package(cve, tmp_path):
    unrelated = osv(events=[{"introduced": "0"}, {"unknown": "1.0-2"}])
    unrelated["id"] = "UBUNTU-CVE-2026-1002"
    unrelated["affected"][0]["package"]["name"] = "other"
    ctx = ubuntu_context(tmp_path, archive(unrelated, osv()))

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    path = next((tmp_path / "cve-cache").iterdir())
    ctx.http.stream.assert_called_once()

    second = ubuntu_context(tmp_path, archive(osv()))
    second.exec.run.return_value.stdout = second.exec.run.return_value.stdout.replace("\texample\t", "\tother\t")
    result = await cve.check_host(second, "host-2")
    assert result["status"] == "error"
    assert "Versionsgrenze" in result["error"]
    assert not path.exists()
    second.http.stream.assert_not_called()


async def test_ubuntu_invalid_installed_version_keeps_the_shared_archive(cve, tmp_path):
    ctx = ubuntu_context(tmp_path, archive(osv()))
    ctx.exec.run.return_value.stdout = ctx.exec.run.return_value.stdout.replace("\texample\t1.0-1", "\texample\t1.0:2.0")

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert "Epoch-Feld" in result["error"]
    ctx.http.stream.assert_called_once()

    second = ubuntu_context(tmp_path, archive(osv()))
    result = await cve.check_host(second, "host-2")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    second.http.stream.assert_not_called()


@pytest.mark.parametrize("versions", [None, "1.0-1", ["1.0-1", 1], ["1.2:3.0"], ["1:abc"], ["1.0-"]])
async def test_ubuntu_retry_downloads_after_invalid_explicit_versions(cve, tmp_path, versions):
    record = osv(events=[{"introduced": "2.0-1"}])
    record["affected"][0]["versions"] = versions
    path = await cve.ubuntu_source(ubuntu_context(tmp_path, archive(record)))
    ctx = ubuntu_context(tmp_path, archive(osv()))

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert "Versionsliste" in result["error"]
    assert not path.exists()
    ctx.http.stream.assert_not_called()

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    ctx.http.stream.assert_called_once()


async def test_ubuntu_retries_when_another_check_removes_the_archive(cve, tmp_path, monkeypatch):
    unrelated = osv(events=[{"unknown": "1.0-2"}])
    unrelated["affected"][0]["package"]["name"] = "other"
    await cve.ubuntu_source(ubuntu_context(tmp_path, archive(unrelated, osv())))
    waiting = ubuntu_context(tmp_path, archive(osv()))
    invalidating = ubuntu_context(tmp_path, b"")
    invalidating.exec.run.return_value.stdout = invalidating.exec.run.return_value.stdout.replace(
        "\texample\t", "\tother\t",
    )
    source = cve.ubuntu_source
    path_obtained = asyncio.Event()
    cache_removed = asyncio.Event()

    async def pause_first_cache_read(ctx):
        path = await source(ctx)
        if ctx is waiting and not path_obtained.is_set():
            path_obtained.set()
            await cache_removed.wait()
        return path

    async def invalidate():
        await path_obtained.wait()
        try:
            return await cve.check_host(invalidating, "host-2")
        finally:
            cache_removed.set()

    monkeypatch.setattr(cve, "ubuntu_source", pause_first_cache_read)
    async with asyncio.timeout(5):
        result, other = await asyncio.gather(cve.check_host(waiting, "host-1"), invalidate())
    assert other["status"] == "error"
    assert "Versionsgrenze" in other["error"]
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    waiting.http.stream.assert_called_once()


async def test_ubuntu_rejects_an_object_as_version_ranges(cve, tmp_path):
    record = osv()
    record["affected"][0]["ranges"] = {}
    path = await cve.ubuntu_source(ubuntu_context(tmp_path, archive(record)))
    ctx = ubuntu_context(tmp_path, archive(osv()))

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert "Versionsbereiche" in result["error"]
    assert not path.exists()
    ctx.http.stream.assert_not_called()


async def test_ubuntu_retry_downloads_after_tar_damage_beyond_the_index_limit(cve, tmp_path, monkeypatch):
    large = osv()
    large["affected"][0]["versions"] = [f"1.0-{revision}" for revision in range(100)]
    raw = lzma.decompress(archive(large))
    end = 512 + ((len(json.dumps(large).encode()) + 511) // 512) * 512
    damaged = lzma.compress(raw[:end])
    path = await cve.ubuntu_source(ubuntu_context(tmp_path, damaged))
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 2048)
    ctx = ubuntu_context(tmp_path, archive(osv()))

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert "beschädigt oder unvollständig" in result["error"]
    assert not path.exists()
    ctx.http.stream.assert_not_called()

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    ctx.http.stream.assert_called_once()


@pytest.mark.parametrize("timeout", [False, True])
async def test_ubuntu_index_limit_keeps_the_shared_archive(cve, tmp_path, monkeypatch, timeout):
    large = osv()
    large["affected"][0]["versions"] = [f"1.0-{revision}" for revision in range(100)]
    supported_record = osv("Ubuntu:22.04:LTS")
    supported_record["details"] = "x" * (2 * tarfile.RECORDSIZE)
    body = archive(large, supported_record)
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 2048)
    path = await cve.ubuntu_source(ubuntu_context(tmp_path, body))
    ctx = ubuntu_context(tmp_path, b"")

    with monkeypatch.context() as clock_patch:
        if timeout:
            # Der erste TAR-Leseblock reicht bis über den Eintrag mit dem zu großen Index.
            clock = Mock(side_effect=[0, 0, cve.UBUNTU_PARSE_SECONDS + 1])
            clock_patch.setattr(cve, "time", SimpleNamespace(time=cve.time.time, monotonic=clock))
        result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert ("länger als fünf Minuten" if timeout else "Speichergrenze") in result["error"]
    assert path.exists()
    ctx.http.stream.assert_not_called()

    supported = ubuntu_context(tmp_path, b"")
    supported.exec.run.return_value.stdout = supported.exec.run.return_value.stdout.replace(
        "VERSION_ID=24.04\nVERSION_CODENAME=noble", "VERSION_ID=22.04\nVERSION_CODENAME=jammy",
    )
    result = await cve.check_host(supported, "host-2")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    supported.http.stream.assert_not_called()


async def test_ubuntu_unsupported_release_keeps_the_shared_archive(cve, tmp_path):
    body = archive(osv())
    unsupported = ubuntu_context(tmp_path, body)
    unsupported.exec.run.return_value.stdout = unsupported.exec.run.return_value.stdout.replace(
        "VERSION_ID=24.04\nVERSION_CODENAME=noble", "VERSION_ID=22.04\nVERSION_CODENAME=jammy",
    )
    assert (await cve.check_host(unsupported, "host-1"))["status"] == "unsupported"
    unsupported.http.stream.assert_called_once()

    supported = ubuntu_context(tmp_path, body)
    result = await cve.check_host(supported, "host-2")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    supported.http.stream.assert_not_called()


async def test_ubuntu_failed_check_keeps_a_concurrently_refreshed_archive(cve, tmp_path, monkeypatch):
    body = archive(osv())
    path = await cve.ubuntu_source(ubuntu_context(tmp_path, b"\0" * len(body)))
    old_stat = path.stat()
    refresh = ubuntu_context(tmp_path, body)
    original_to_thread = asyncio.to_thread

    async def refresh_before_delivering_error(func, *args, **kwargs):
        try:
            return await original_to_thread(func, *args, **kwargs)
        except cve.SourceError:
            os.utime(path, (0, 0))
            assert (await cve.check_host(refresh, "host-2"))["status"] == "ok"
            os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            raise

    monkeypatch.setattr(asyncio, "to_thread", refresh_before_delivering_error)
    stale = ubuntu_context(tmp_path, body)
    result = await cve.check_host(stale, "host-1")
    assert result["status"] == "error"
    assert "beschädigt oder unvollständig" in result["error"]
    stale.http.stream.assert_not_called()
    refresh.http.stream.assert_called_once()

    assert (await cve.check_host(refresh, "host-3"))["status"] == "ok"
    refresh.http.stream.assert_called_once()


async def test_ubuntu_cache_serializes_downloads_and_refreshes(cve, tmp_path):
    ctx = ubuntu_context(tmp_path, archive(osv()))
    paths = await asyncio.gather(cve.ubuntu_source(ctx), cve.ubuntu_source(ctx))
    assert paths[0] == paths[1]
    assert ctx.http.stream.call_count == 1
    os.utime(paths[0], (0, 0))
    ctx.http.stream.side_effect = ConnectionError("offline")
    with pytest.raises(cve.SourceError, match="Internetverbindung.*erneut"):
        await cve.ubuntu_source(ctx)
    assert ctx.http.stream.call_count == 2


def test_ubuntu_archive_is_indexed_once_for_multiple_servers(cve, monkeypatch):
    body = archive(osv())
    opened = 0
    original = cve.tarfile.open

    def counted_open(*args, **kwargs):
        nonlocal opened
        opened += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(cve.tarfile, "open", counted_open)
    cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble", "1.0-1ubuntu1"), body)
    cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble", "1.0-2ubuntu1"), body)
    assert opened == 1


def test_ubuntu_index_keeps_only_the_current_release(cve):
    ecosystems = (
        "Ubuntu:18.04:LTS", "Ubuntu:20.04:LTS", "Ubuntu:22.04:LTS",
        "Ubuntu:24.04", "Ubuntu:24.04:LTS", "Ubuntu:24.04:Pro",
    )
    records = [dict(osv(ecosystem), id=f"UBUNTU-CVE-2026-{index}") for index, ecosystem in enumerate(ecosystems, 1001)]
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(*records))
    assert [row["cve"] for row in rows] == ["CVE-2026-1004", "CVE-2026-1005"]
    assert len(cve._UBUNTU_INDEX[1]) == 2


def test_ubuntu_release_switch_replaces_the_index(cve):
    older = osv("Ubuntu:22.04:LTS")
    older["id"] = "UBUNTU-CVE-2026-1002"
    body = archive(osv(), older)
    for release, codename, identifier in (
        ("24.04", "noble", "CVE-2026-1001"), ("22.04", "jammy", "CVE-2026-1002"),
        ("24.04", "noble", "CVE-2026-1001"),
    ):
        rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", release, codename), body)
        assert [row["cve"] for row in rows] == [identifier]
        assert [entry.cve for entry in cve._UBUNTU_INDEX[1]] == [identifier]


@pytest.mark.parametrize("change", ["release", "archive"])
def test_ubuntu_discards_old_index_before_rebuilding(cve, monkeypatch, change):
    body = archive(osv(), osv("Ubuntu:22.04:LTS"))
    replacement = archive(osv()) if change == "archive" else body
    cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body)
    original = cve.tarfile.open
    opened = 0

    def checked_open(*args, **kwargs):
        nonlocal opened
        opened += 1
        assert cve._UBUNTU_INDEX is None
        return original(*args, **kwargs)

    monkeypatch.setattr(cve.tarfile, "open", checked_open)
    inv = inventory(cve, "ubuntu", "22.04" if change == "release" else "24.04", "noble")
    assert len(cve.match_ubuntu_osv(inv, replacement)) == 1
    assert opened == 1


def test_ubuntu_failed_rebuild_leaves_no_cached_index(cve):
    body = archive(osv())
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    expected = cve.match_ubuntu_osv(inv, body)
    with pytest.raises(cve.SourceError):
        cve.match_ubuntu_osv(inv, b"not an archive")
    assert cve._UBUNTU_INDEX is None
    assert cve.match_ubuntu_osv(inv, body) == expected


async def test_ubuntu_concurrent_servers_share_the_release_index(cve, monkeypatch):
    body = archive(osv(), osv("Ubuntu:22.04:LTS"))
    original = cve.tarfile.open
    opened = 0

    def counted_open(*args, **kwargs):
        nonlocal opened
        opened += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(cve.tarfile, "open", counted_open)
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    results = await asyncio.gather(*(asyncio.to_thread(cve.match_ubuntu_osv, inv, body) for _ in range(8)))
    assert all([row["cve"] for row in rows] == ["CVE-2026-1001"] for rows in results)
    assert opened == 1


def test_ubuntu_unfixed_and_reintroduced_ranges(cve):
    body = archive(osv(events=[{"introduced": "0"}, {"fixed": "1.0-2"}, {"introduced": "1.0-4"}]))
    for version, fixes in (("1.0-1", ["1.0-2"]), ("1.0-3", []), ("1.0-4", [None])):
        rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble", version), body)
        assert [row["fixed_version"] for row in rows] == fixes


def test_ubuntu_missing_release_and_corrupt_archive_are_not_clean(cve):
    with pytest.raises(cve.Unsupported):
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv("Ubuntu:22.04:LTS")))
    with pytest.raises(cve.SourceError):
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), b"not an archive")


OVAL = """<oval_definitions xmlns="http://oval.mitre.org/XMLSchema/oval-definitions-5" xmlns:linux="http://oval.mitre.org/XMLSchema/oval-definitions-5#linux">
<definitions><definition id="d"><metadata><reference ref_id="CVE-2026-1001"/><advisory><severity>Important</severity></advisory></metadata>
<criteria operator="AND"><criterion test_ref="t"/></criteria></definition></definitions>
<tests><linux:rpminfo_test id="t" check="at least one"><linux:object object_ref="o"/><linux:state state_ref="s"/></linux:rpminfo_test></tests>
<objects><linux:rpminfo_object id="o"><linux:name>libexample</linux:name></linux:rpminfo_object></objects>
<states><linux:rpminfo_state id="s"><linux:evr operation="less than">0:1.0-2.el9</linux:evr><linux:arch>x86_64</linux:arch></linux:rpminfo_state></states>
</oval_definitions>"""


def test_rhel_oval_architecture_and_rpm_fixed_version(cve):
    inv = inventory(cve, "rhel", "9.5", "", "0:1.0-1.el9")
    rows = cve.match_rhel_oval(inv, bz2.compress(OVAL.encode()))
    assert len(rows) == 1 and rows[0]["severity"] == "high"
    assert rows[0]["fixed_version"] == "0:1.0-2.el9"
    assert cve.match_rhel_oval(inventory(cve, "rhel", "9.5", "", "0:1.0-2.el9"), bz2.compress(OVAL.encode())) == []
    assert cve.match_rhel_oval(inv, bz2.compress(OVAL.replace("x86_64", "aarch64").encode())) == []


@pytest.mark.parametrize(("reference_negate", "expected"), [("true", 1), ("false", 0)])
def test_rhel_negated_definition_reference(cve, reference_negate, expected):
    rules = OVAL.replace(
        '<criterion test_ref="t"/>',
        '<criterion test_ref="t"/><extend_definition definition_ref="ref" negate="true"/>',
    ).replace(
        '</definitions>',
        f'<definition id="ref"><criteria><criterion test_ref="t" negate="{reference_negate}"/></criteria></definition></definitions>',
    )
    inv = inventory(cve, "rhel", "9", "", "0:1.0-1.el9")
    rows = cve.match_rhel_oval(inv, bz2.compress(rules.encode()))
    assert len(rows) == expected
    if rows:
        assert rows[0]["package"] == "libexample"
        assert rows[0]["fixed_version"] == "0:1.0-2.el9"


def test_rhel_unknown_relevant_predicate_and_entities_fail_closed(cve):
    unknown = OVAL.replace("<linux:arch>x86_64</linux:arch>", "<linux:unknown>value</linux:unknown>")
    with pytest.raises(cve.Unsupported):
        cve.match_rhel_oval(inventory(cve, "rhel", "9", "", "0:1.0-1.el9"), bz2.compress(unknown.encode()))
    entity = '<!DOCTYPE x [<!ENTITY boom "boom">]>' + OVAL.replace("Important", "&boom;")
    with pytest.raises(cve.SourceError) as raised:
        cve.match_rhel_oval(inventory(cve, "rhel", "9", ""), bz2.compress(entity.encode()))
    assert isinstance(raised.value.__cause__, DefusedXmlException)


@pytest.mark.parametrize("name", [
    '<linux:name operation="unknown">libexample</linux:name>',
    '<linux:name operation="pattern match">[</linux:name>',
])
def test_rhel_unknown_object_name_predicate_is_not_an_absent_package(cve, name):
    invalid = OVAL.replace("<linux:name>libexample</linux:name>", name)
    with pytest.raises(cve.Unsupported):
        cve.match_rhel_oval(inventory(cve, "rhel", "9", "", "0:1.0-1.el9"), bz2.compress(invalid.encode()))


def test_fedora_source_package_epoch_release_and_bug_cve(cve):
    row = {"alias": "FEDORA-2026-abc", "release": {"version": "43"}, "type": "security", "status": "stable",
           "severity": "urgent", "bugs": [{"title": "CVE-2026-1001: example issue"}],
           "builds": [{"nvr": "example-1.0-2.fc43", "epoch": 2, "type": "rpm"}]}
    inv = inventory(cve, "fedora", "43", "", "2:1.0-1.fc43")
    rows = cve.match_fedora(inv, [row])
    assert len(rows) == 1 and rows[0]["fixed_version"] == "2:1.0-2.fc43"
    assert rows[0]["package"] == "libexample" and rows[0]["severity"] == "critical"
    assert cve.match_fedora(inventory(cve, "fedora", "44", "", "2:1.0-1.fc44"), [row]) == []
    assert cve.match_fedora(inventory(cve, "fedora", "43", "", "3:1.0-1.fc43"), [row]) == []


def context(tmp_path, payload=b"{}"):
    return SimpleNamespace(data_dir=tmp_path, http=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=200, content=payload))),
                           hosts=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id="host-1"))),
                           exec=SimpleNamespace(read_access=lambda *args, **kwargs: contextlib.nullcontext(),
                                                run=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=APT, truncated=False))))


def ubuntu_context(tmp_path, payload):
    ctx = context(tmp_path)
    ctx.exec.run.return_value.stdout = (
        '@@os\nID=ubuntu\nVERSION_ID=24.04\nVERSION_CODENAME=noble\n@@packages\n'
        'ii \tlibexample\t1.0-1\texample\t1.0-1\tamd64\n@@end\n'
    )

    async def chunks(size):
        for offset in range(0, len(payload), size):
            yield payload[offset:offset + size]

    response = SimpleNamespace(status_code=200, headers={}, aiter_bytes=chunks, closed=False)

    @contextlib.asynccontextmanager
    async def stream(*args, **kwargs):
        try:
            yield response
        finally:
            response.closed = True

    ctx.http.stream = Mock(side_effect=stream)
    ctx.http.response = response
    return ctx


async def test_public_source_cache_is_shared_for_24_hours_and_serializes_downloads(cve, tmp_path):
    ctx = context(tmp_path, b'{"public":true}')
    assert await asyncio.gather(cve.source_bytes(ctx, cve.DEBIAN_URL), cve.source_bytes(ctx, cve.DEBIAN_URL)) == [b'{"public":true}'] * 2
    assert ctx.http.get.await_count == 1
    path = next((tmp_path / "cve-cache").iterdir())
    os.utime(path, (0, 0))
    await cve.source_bytes(ctx, cve.DEBIAN_URL)
    assert ctx.http.get.await_count == 2


async def test_failed_refresh_never_uses_expired_public_data_as_current(cve, tmp_path):
    ctx = context(tmp_path)
    await cve.source_bytes(ctx, cve.DEBIAN_URL)
    os.utime(next((tmp_path / "cve-cache").iterdir()), (0, 0))
    ctx.http.get.side_effect = RuntimeError("network failed")
    with pytest.raises(cve.SourceError):
        await cve.source_bytes(ctx, cve.DEBIAN_URL)


async def test_host_check_sends_no_package_data_and_reports_counts(cve, tmp_path):
    data = {"openssl": {"CVE-2026-1001": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "3.0.11-1~deb12u2", "urgency": "high"}}}}}
    ctx = context(tmp_path, json.dumps(data).encode())
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok" and result["error"] is None
    assert result["counts"] == {"high": 1, "critical": 0}
    ctx.http.get.assert_awaited_once_with(cve.DEBIAN_URL, timeout=60.0, follow_redirects=False)
    assert "libssl" not in str(ctx.http.get.call_args) and "openssl" not in str(ctx.http.get.call_args)
    assert "libssl" not in next((tmp_path / "cve-cache").iterdir()).name


async def test_truncated_inventory_and_network_failure_are_errors(cve, tmp_path):
    ctx = context(tmp_path)
    ctx.exec.run.return_value.truncated = True
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error" and result["error"]
    ctx.http.get.assert_not_awaited()
    ctx.exec.run.return_value.truncated = False
    ctx.http.get.side_effect = RuntimeError("sensitive remote text")
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error" and "sensitive" not in result["error"]


async def test_unsupported_distribution_does_not_fetch_wrong_feed(cve, tmp_path):
    ctx = context(tmp_path)
    ctx.exec.run.return_value.stdout = APT.replace("ID=debian", "ID=arch")
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "unsupported"
    ctx.http.get.assert_not_awaited()


async def test_duplicate_findings_keep_highest_severity_and_earliest_fix(cve, tmp_path, monkeypatch):
    ctx = context(tmp_path, b'{"data":true}')
    rows = [{"package": "libssl3", "installed_version": "1.0-1", "cve": "CVE-2026-1001",
             "severity": level, "fixed_version": fixed}
            for level, fixed in [("critical", "1.0-3"), ("low", None), ("high", "1.0-2")]]
    monkeypatch.setattr(cve, "match_debian", lambda *args: rows)
    result = await cve.check_host(ctx, "host-1")
    assert len(result["findings"]) == 1
    assert result["findings"][0]["severity"] == "critical"
    assert result["findings"][0]["fixed_version"] == "1.0-2"
    assert result["counts"] == {"critical": 1, "high": 0}


async def test_fedora_pagination_reads_whole_release_without_package_filters(cve, tmp_path):
    ctx = context(tmp_path)
    ctx.http.get.side_effect = [SimpleNamespace(status_code=200, content=json.dumps({
        "updates": [{"alias": "FEDORA-1"}], "pages": 2,
    }).encode()), SimpleNamespace(status_code=200, content=json.dumps({
        "updates": [{"alias": "FEDORA-2"}], "pages": 2,
    }).encode())]
    rows = await cve.fedora_data(ctx, "43")
    assert [row["alias"] for row in rows] == ["FEDORA-1", "FEDORA-2"]
    urls = [call.args[0] for call in ctx.http.get.await_args_list]
    assert all("releases=F43" in url and "package" not in url for url in urls)
    assert "page=1" in urls[0] and "page=2" in urls[1]


async def test_fedora_repeated_pages_are_not_a_complete_result(cve, tmp_path):
    ctx = context(tmp_path, json.dumps({"updates": [{"alias": "same"}], "pages": 2}).encode())
    with pytest.raises(cve.SourceError):
        await cve.fedora_data(ctx, "43")


async def test_source_redirect_and_malformed_json_are_errors(cve, tmp_path):
    ctx = context(tmp_path, b"not JSON")
    ctx.http.get.return_value.status_code = 302
    with pytest.raises(cve.SourceError, match="HTTP 302"):
        await cve.source_json(ctx, cve.DEBIAN_URL)
    assert not (tmp_path / "cve-cache").exists()
    ctx.http.get.return_value.status_code = 200
    with pytest.raises(cve.SourceError, match="JSON"):
        await cve.source_json(ctx, cve.DEBIAN_URL)


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None, reason="braucht eine echte POSIX-Shell")
def test_inventory_helper_matches_fallback_and_rejects_arguments(cve, tmp_path):
    from shield_helper_kit import SCRIPT, helper_copy, stubs

    tools = stubs(tmp_path, {"dpkg-query": "printf 'ii \\tlibexample\\t1.0-1\\texample\\t1.0-1\\tamd64\\n'\n"})
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "os-release").write_text("ID=debian\nVERSION_ID=12\nVERSION_CODENAME=bookworm\n")
    path = f"{tools}:/usr/bin:/bin"
    helper = helper_copy(tmp_path, path=path, sdmark=tmp_path / "no-systemd")
    actual = subprocess.run(["sh", str(helper), "package-inventory"], capture_output=True, text=True, check=False)
    command = cve.INVENTORY_COMMAND.replace("/etc/os-release", str(etc / "os-release"))
    expected = subprocess.run(["sh", "-c", command], env={"PATH": path}, capture_output=True, text=True, check=False)
    assert actual.returncode == expected.returncode == 0
    assert actual.stdout == expected.stdout
    assert cve.parse_inventory(actual.stdout).packages[0].source == "example"
    bad = subprocess.run(["sh", str(helper), "package-inventory", "--install"], capture_output=True, text=True, check=False)
    assert bad.returncode == 64
    function = SCRIPT.read_text().split("package_inventory() {", 1)[1].split("\n}\n", 1)[0]
    assert all(word not in function for word in ("apt-get", "dnf ", "curl ", "wget ", " install "))
