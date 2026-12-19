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
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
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
            raw = record if isinstance(record, bytes) else json.dumps(record).encode()
            member = tarfile.TarInfo(f"osv/cve/2026/{index}.json")
            member.size = len(raw)
            stream.addfile(member, io.BytesIO(raw))
    return out.getvalue()


@pytest.mark.parametrize("fixed", ["not-a-version", "2.0.37-", "1:0.23.0+dfsg-", 5])
def test_debian_unreadable_fixed_version_is_reported_without_known_fix(cve, fixed):
    data = {"example": {
        "CVE-2026-1001": {"releases": {"bookworm": {"status": "resolved", "fixed_version": fixed, "urgency": "high"}}},
        "CVE-2026-1002": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "0.5-1"}}},
    }}
    unrated: dict = {}
    findings = cve.match_debian(inventory(cve), data, unrated)
    assert [(row["cve"], row["severity"], row["fixed_version"]) for row in findings] == [("CVE-2026-1001", "high", None)]
    assert unrated == {"no_fix": 0, "unimportant": 0, "undetermined": 0, "foreign": 0}


def test_debian_unreadable_fixed_version_follows_the_unimportant_rule_of_missing_fixes(cve):
    data = {"example": {
        "CVE-2026-1001": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "2.0-", "urgency": "unimportant"}}},
        "CVE-2026-1002": {"releases": {"bookworm": {"status": "open", "urgency": "unimportant"}}},
    }}
    unrated: dict = {}
    assert cve.match_debian(inventory(cve), data, unrated) == []
    assert unrated == {"no_fix": 2, "unimportant": 2, "undetermined": 0, "foreign": 0}


def test_debian_unreadable_fixed_version_keeps_status_and_foreign_buckets(cve):
    data = {"example": {
        "CVE-2026-1001": {"releases": {"bookworm": {"status": "undetermined", "fixed_version": "2.0-"}}},
        "CVE-2026-1002": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "2.0-"}}},
    }}
    unrated: dict = {}
    assert [row["cve"] for row in cve.match_debian(inventory(cve), data, unrated)] == ["CVE-2026-1002"]
    assert unrated["undetermined"] == 1
    unrated = {}
    assert cve.match_debian(inventory(cve, version="1.0-1+pve1"), data, unrated) == []
    assert unrated == {"no_fix": 0, "unimportant": 0, "undetermined": 0, "foreign": 2}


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


@pytest.mark.parametrize("damage", ["truncated", "checksum", "tar"])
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
    ctx = ubuntu_context(tmp_path, body)
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert "beschädigt oder unvollständig" in result["error"]
    assert "erneut" in result["error"]
    assert result["findings"] == []
    assert cve._UBUNTU_INDEX is None
    ctx.http.get.assert_not_awaited()
    assert not list((tmp_path / "cve-cache").iterdir())


@pytest.mark.parametrize("bad", [b'{!affected! : []}', b'{"id":"\xff"}', b'[]', b'{"id": 12}'])
async def test_ubuntu_skips_bad_members_and_keeps_findings_and_notice_in_cache(cve, tmp_path, bad):
    ctx = ubuntu_context(tmp_path, archive(osv(), bad, dict(osv(), id="UBUNTU-CVE-2026-1002")))
    for _ in range(2):
        result = await cve.check_host(ctx, "host-1")
        assert result["status"] == "ok"
        assert {row["cve"] for row in result["findings"]} == {"CVE-2026-1001", "CVE-2026-1002"}
        assert result["counts"]["critical"] == 2
        assert result["error"].startswith("1 Meldung aus dem Ubuntu-Archiv übersprungen.")
        assert "Ungültiges JSON oder Meldungsformat" in result["error"]
        assert "aktualisieren" not in result["error"]
    ctx.http.stream.assert_called_once()
    assert next((tmp_path / "cve-cache").iterdir()).exists()


async def test_ubuntu_counts_all_bad_members_even_without_usable_records(cve, tmp_path, monkeypatch):
    ctx = ubuntu_context(tmp_path, archive(b'{!affected! : []}', b'[]'))
    reader = Mock(wraps=cve._UbuntuReader)
    monkeypatch.setattr(cve, "_UbuntuReader", reader)
    for _ in range(2):
        result = await cve.check_host(ctx, "host-1")
        assert result["status"] == "error"
        assert result["findings"] == []
        assert result["error"].startswith("2 Meldungen aus dem Ubuntu-Archiv übersprungen.")
    ctx.http.stream.assert_called_once()
    reader.assert_called_once()


async def test_ubuntu_reports_counts_per_skip_reason(cve, tmp_path):
    invalid_version = osv(events=[{"fixed": "keine-version"}])
    ctx = ubuntu_context(tmp_path, archive(b'[]', invalid_version, b'[]', osv()))

    result = await cve.check_host(ctx, "host-1")

    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    assert result["error"].startswith("3 Meldungen aus dem Ubuntu-Archiv übersprungen.")
    assert "1 × Das Ubuntu-CVE-Archiv enthält eine ungültige Versionsgrenze." in result["error"]
    assert "2 × Ungültiges JSON oder Meldungsformat." in result["error"]


async def test_ubuntu_skips_oversized_member_and_reaches_the_next_one(cve, tmp_path, monkeypatch):
    older = dict(osv(), id="UBUNTU-CVE-2026-1002")
    ctx = ubuntu_context(tmp_path, archive(older))
    previous = await cve.check_host(ctx, "host-1")
    assert [row["cve"] for row in previous["findings"]] == ["CVE-2026-1002"]
    path, _ = await cve.ubuntu_source(ctx)
    assert path.with_suffix(".24.04.good").is_file()
    os.utime(path, (0, 0))
    monkeypatch.setattr(cve, "MAX_UBUNTU_MEMBER", 512)
    record = dict(osv(), details="x" * 1024)
    ctx = ubuntu_context(tmp_path, archive(record, osv()))
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    assert result["error"].startswith("1 Meldung aus dem Ubuntu-Archiv übersprungen.")
    assert f"{len(json.dumps(record).encode())} Bytes, Grenze 512 Bytes" in result["error"]
    assert "letzter geprüfter Stand" not in result["error"]


def test_ubuntu_discards_a_whole_member_with_a_late_error(cve):
    good = dict(osv(), id="UBUNTU-CVE-2026-1002")
    record = osv()
    record["affected"] *= 500
    bad = json.dumps(record).encode()[:-1] + b', "extra": !}'
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(good, bad, good), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1002", "CVE-2026-1002"]
    assert sum(skipped.values()) == 1


@pytest.mark.parametrize("count", [1, 500])
def test_ubuntu_discards_a_whole_member_with_invalid_ranges_at_the_end(cve, count):
    good = dict(osv(), id="UBUNTU-CVE-2026-1002")
    record = osv()
    record["affected"] *= count
    record["affected"] += osv(events=[{"unknown": "1.0-2"}])["affected"]
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(good, record, good), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1002", "CVE-2026-1002"]
    assert sum(skipped.values()) == 1
    assert "Versionsgrenze" in next(iter(skipped))


def test_ubuntu_skipping_members_does_not_hide_archive_damage(cve, monkeypatch):
    record = dict(osv(), details="x" * 1024)
    body = archive(record, b'broken')
    raw = lzma.decompress(body)
    size = len(json.dumps(record).encode())
    end = 512 + ((size + 511) // 512) * 512
    damaged = lzma.compress(raw[:end + 514])
    monkeypatch.setattr(cve, "MAX_UBUNTU_MEMBER", 512)
    with pytest.raises(cve.SourceError, match="beschädigt oder unvollständig"):
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), damaged)
    assert cve._UBUNTU_INDEX is None


@pytest.mark.parametrize("size", [65_700_000, 128 * 1024 * 1024 - 4, 128 * 1024 * 1024 + 4, 512 * 1024 * 1024])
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


@pytest.mark.parametrize("kind", [tarfile.REGTYPE, tarfile.XHDTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_SPARSE])
def test_ubuntu_rejects_huge_members_before_reading(cve, kind):
    member = tarfile.TarInfo("huge.json")
    member.size = cve.MAX_UBUNTU_TAR + 1 if kind == tarfile.REGTYPE else 128 * 1024 * 1024
    member.type = kind
    body = lzma.compress(member.tobuf(format=tarfile.GNU_FORMAT) + b"\0" * 1024)
    limit = str(member.size) if kind == tarfile.REGTYPE else "beschädigt oder unvollständig"
    with pytest.raises(cve.SourceError, match=limit) as error:
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body)
    assert "aktualisieren" not in str(error.value)
    assert cve._UBUNTU_INDEX is None


def test_ubuntu_counts_tar_padding_towards_expanded_limit(cve, monkeypatch):
    body = archive(osv())
    raw = lzma.decompress(body)
    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", len(raw) - 1)
    with pytest.raises(cve.SourceError, match=f"Grenze {len(raw) - 1}") as error:
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body)
    assert "Bitte später erneut prüfen" not in str(error.value)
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
    with pytest.raises(cve.SourceError, match="Speichergrenze") as error:
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv()))
    assert "Bitte später erneut prüfen" not in str(error.value)
    assert cve._UBUNTU_INDEX is None


def test_ubuntu_counts_explicit_versions_towards_the_index_limit(cve, monkeypatch):
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    record = osv()
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 2048)
    assert cve.match_ubuntu_osv(inv, archive(record))
    record["affected"][0]["versions"] = [f"1.0-{revision}" for revision in range(100)]
    with pytest.raises(cve.SourceError, match="Speichergrenze"):
        cve.match_ubuntu_osv(inv, archive(record))


@pytest.mark.parametrize("section", ["versions", "references"])
def test_ubuntu_limits_json_values_before_building_the_index(cve, monkeypatch, section):
    record = osv()
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_VALUES", 40, raising=False)
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    assert cve.match_ubuntu_osv(inv, archive(record))
    if section == "versions":
        record["affected"][0]["versions"] = ["1.0-1"] * 100
    else:
        record["references"] = [{"type": "WEB", "url": "https://example.org"} for _ in range(10)]
    raw = json.dumps(record).encode()
    reader = SimpleNamespace(check_deadline=Mock())
    if section == "references":
        parsed = cve._read_ubuntu_json(io.BytesIO(raw), len(raw), reader, {"Ubuntu:24.04:LTS"}, cve.MAX_UBUNTU_INDEX)
        assert "references" not in parsed
        assert len(parsed["affected"]) == 1
        skipped = {}
        assert len(cve.match_ubuntu_osv(inv, archive(osv(), record, osv()), skipped)) == 3
        assert skipped == {}
        return
    with pytest.raises(cve.SourceError, match="zu viele JSON-Werte.*40") as error:
        cve._read_ubuntu_json(io.BytesIO(raw), len(raw), reader, {"Ubuntu:24.04:LTS"}, cve.MAX_UBUNTU_INDEX)
    assert "aktualisieren" not in str(error.value)
    skipped = {}
    assert [row["cve"] for row in cve.match_ubuntu_osv(inv, archive(record, osv()), skipped)] == ["CVE-2026-1001"]
    assert sum(skipped.values()) == 1
    assert "zu viele JSON-Werte" in next(iter(skipped))


@pytest.mark.parametrize("metadata_first", [False, True])
def test_ubuntu_reads_more_than_200000_values_in_small_entries(cve, monkeypatch, metadata_first):
    record = osv()
    affected = record.pop("affected")[0]
    entries = [affected] * 20_000 + osv()["affected"]
    record = {**record, "affected": entries} if metadata_first else {"affected": entries, **record}
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_CHARS", 512)
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(record), skipped)
    assert len(rows) == 20_001
    assert {row["cve"] for row in rows} == {"CVE-2026-1001"}
    assert skipped == {}
    cached = cve._UBUNTU_INDEX[1]["24.04"]
    assert len(cached.records) == 20_001
    assert cached.size < cve.MAX_UBUNTU_INDEX


def test_ubuntu_still_rejects_one_entry_with_absurdly_many_values(cve):
    record = osv()
    record["affected"][0]["versions"] = ["1.0-1"] * 300_000
    raw = json.dumps(record).encode()
    reader = SimpleNamespace(check_deadline=Mock())
    with pytest.raises(cve.SourceError, match="zu viele JSON-Werte.*200000"):
        cve._read_ubuntu_json(io.BytesIO(raw), len(raw), reader, {"Ubuntu:24.04:LTS"}, cve.MAX_UBUNTU_INDEX)
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(record, osv()), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]
    assert sum(skipped.values()) == 1


def test_ubuntu_skips_a_member_that_exceeds_the_compact_record_budget(cve, monkeypatch):
    record = osv()
    record["affected"] *= 500
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 2048)
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(record, osv()), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]
    assert sum(skipped.values()) == 1
    assert "Speichergrenze" in next(iter(skipped))
    assert "2048 Bytes" in next(iter(skipped))


def test_ubuntu_large_json_keeps_only_the_requested_release(cve):
    record = osv()
    record["affected"] = osv("Ubuntu:22.04:LTS")["affected"] * 20_000 + record["affected"]
    record["references"] = [{"url": "https://example.org/" + "x" * 1024} for _ in range(100)]
    raw = json.dumps(record).encode()
    reader = SimpleNamespace(check_deadline=Mock())
    parsed = cve._read_ubuntu_json(io.BytesIO(raw), len(raw), reader, {"Ubuntu:24.04:LTS"}, cve.MAX_UBUNTU_INDEX)
    assert set(parsed) == {"id", "severity", "affected"}
    assert len(parsed["affected"]) == 1
    assert cve._ubuntu_entry_size(parsed["affected"][0]) < 2048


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
    record["affected"][0]["versions"] = ["1.0-" + "1" * 1024]
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_CHARS", 512)
    raw = json.dumps(record).encode()
    reader = SimpleNamespace(check_deadline=Mock())
    with pytest.raises(cve.SourceError, match="zu viel JSON-Text.*512"):
        cve._read_ubuntu_json(io.BytesIO(raw), len(raw), reader, {"Ubuntu:24.04:LTS"}, cve.MAX_UBUNTU_INDEX)
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(record, osv()), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]
    assert sum(skipped.values()) == 1
    assert "zu viel JSON-Text" in next(iter(skipped))


def test_ubuntu_bounds_decompression_time(cve, monkeypatch):
    monkeypatch.setattr(cve, "UBUNTU_PARSE_SECONDS", -1)
    with pytest.raises(cve.SourceError, match="Ubuntu-Archivzeit.*Grenze -1 Sekunden"):
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv()))
    assert cve._UBUNTU_INDEX is None


def test_ubuntu_bounds_the_xz_dictionary(cve, monkeypatch):
    def oversized_dictionary(*args, **kwargs):
        assert kwargs["memlimit"] == 128 * 1024 * 1024
        raise lzma.LZMAError("Memory usage limit exceeded")

    body = archive(osv())
    monkeypatch.setattr(cve.lzma, "LZMADecompressor", oversized_dictionary)
    with pytest.raises(cve.SourceError, match="Komprimierung.*Arbeitsspeicher.*128 MiB") as error:
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body)
    assert "Bitte später erneut prüfen" not in str(error.value)


async def test_ubuntu_download_limit_stops_unknown_length_response(cve, tmp_path, monkeypatch):
    ctx = ubuntu_context(tmp_path, b"a" * 1024)
    monkeypatch.setattr(cve, "MAX_UBUNTU_DOWNLOAD", 100)
    with pytest.raises(cve.SourceError, match="Ubuntu-Download.*1024 Bytes, Grenze 100 Bytes") as error:
        await cve.ubuntu_source(ctx)
    assert "Bitte später erneut prüfen" not in str(error.value)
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
async def test_ubuntu_refreshes_cached_invalid_version_boundary(cve, tmp_path, events):
    invalid = ubuntu_context(tmp_path, archive(osv(events=events)))
    path, _ = await cve.ubuntu_source(invalid)
    ctx = ubuntu_context(tmp_path, archive(osv()))

    for _ in range(2):
        result = await cve.check_host(ctx, "host-1")
        assert result["status"] == "ok"
        assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
        assert result["error"] is None
    assert path.read_bytes() == archive(osv())
    ctx.http.stream.assert_called_once()


async def test_ubuntu_invalid_boundary_is_skipped_for_all_hosts(cve, tmp_path):
    unrelated = osv(events=[{"introduced": "0"}, {"unknown": "1.0-2"}])
    unrelated["id"] = "UBUNTU-CVE-2026-1002"
    unrelated["affected"][0]["package"]["name"] = "other"
    ctx = ubuntu_context(tmp_path, archive(unrelated, osv()))

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    assert result["error"].startswith("1 Meldung aus dem Ubuntu-Archiv übersprungen.")
    path = next((tmp_path / "cve-cache").iterdir())
    ctx.http.stream.assert_called_once()

    second = ubuntu_context(tmp_path, archive(osv()))
    second.exec.run.return_value.stdout = second.exec.run.return_value.stdout.replace("\texample\t", "\tother\t")
    result = await cve.check_host(second, "host-2")
    assert result["status"] == "error"
    assert result["findings"] == []
    assert "Versionsgrenze" in result["error"]
    assert result["error"].startswith("1 Meldung aus dem Ubuntu-Archiv übersprungen.")
    assert path.exists()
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
async def test_ubuntu_refreshes_cached_invalid_explicit_versions(cve, tmp_path, versions):
    record = osv(events=[{"introduced": "2.0-1"}])
    record["affected"][0]["versions"] = versions
    path, _ = await cve.ubuntu_source(ubuntu_context(tmp_path, archive(record)))
    ctx = ubuntu_context(tmp_path, archive(osv()))

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    assert result["error"] is None
    assert path.read_bytes() == archive(osv())
    ctx.http.stream.assert_called_once()


async def test_ubuntu_retries_when_another_check_removes_the_archive(cve, tmp_path, monkeypatch):
    await cve.ubuntu_source(ubuntu_context(tmp_path, b"broken"))
    waiting = ubuntu_context(tmp_path, archive(osv()))
    invalidating = ubuntu_context(tmp_path, b"")
    invalidating.exec.run.return_value.stdout = invalidating.exec.run.return_value.stdout.replace(
        "\texample\t", "\tother\t",
    )
    source = cve.ubuntu_source
    path_obtained = asyncio.Event()
    cache_removed = asyncio.Event()

    async def pause_first_cache_read(ctx, *, refresh=None):
        source_result = await source(ctx, refresh=refresh)
        if ctx is waiting and not path_obtained.is_set():
            path_obtained.set()
            await cache_removed.wait()
        return source_result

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
    assert "beschädigt oder unvollständig" in other["error"]
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    waiting.http.stream.assert_called_once()


@pytest.mark.parametrize("repeat_damage", [False, True])
async def test_ubuntu_refreshes_cached_invalid_json_once(cve, tmp_path, repeat_damage):
    jammy = dict(osv("Ubuntu:22.04"), id="UBUNTU-CVE-2026-1002")
    damaged = archive(b'[]', osv(), jammy)
    body = damaged if repeat_damage else archive(osv(), jammy)
    path, _ = await cve.ubuntu_source(ubuntu_context(tmp_path, damaged))
    ctx = ubuntu_context(tmp_path, body)

    for _ in range(2):
        result = await cve.check_host(ctx, "host-1")
        assert result["status"] == "ok"
        assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
        if repeat_damage:
            assert "Ungültiges JSON oder Meldungsformat" in result["error"]
        else:
            assert result["error"] is None
    assert path.read_bytes() == body
    ctx.exec.run.return_value.stdout = ctx.exec.run.return_value.stdout.replace("24.04", "22.04").replace("noble", "jammy")
    result = await cve.check_host(ctx, "host-2")
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1002"]
    ctx.http.stream.assert_called_once()


@pytest.mark.parametrize("failure", ["http", "tar"])
async def test_ubuntu_failed_refresh_keeps_readable_findings_and_archive(cve, tmp_path, failure):
    partial = archive(b'[]', osv())
    path, _ = await cve.ubuntu_source(ubuntu_context(tmp_path, partial))
    ctx = ubuntu_context(tmp_path, b"broken")
    if failure == "http":
        ctx.http.response.status_code = 503

    result = await cve.check_host(ctx, "host-1")

    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    assert "1 Meldung aus dem Ubuntu-Archiv übersprungen" in result["error"]
    assert ("HTTP 503" if failure == "http" else "beschädigt oder unvollständig") in result["error"]
    assert path.read_bytes() == partial
    assert not list(path.parent.glob("*.tmp"))
    ctx.http.stream.assert_called_once()


@pytest.mark.parametrize("large", [False, True])
async def test_ubuntu_fallback_keeps_withdrawn_advisories_closed(cve, tmp_path, large):
    withdrawn = dict(osv(), withdrawn="2026-12-01T00:00:00Z")
    if large:
        withdrawn["details"] = "x" * 65536
    still_affected = dict(osv(), id="UBUNTU-CVE-2026-1002")
    path, _ = await cve.ubuntu_source(ubuntu_context(tmp_path, archive(withdrawn, b"[]")))
    path.with_suffix(".24.04.good").write_bytes(archive(osv(), still_affected))
    ctx = ubuntu_context(tmp_path, b"")
    ctx.http.response.status_code = 503

    result = await cve.check_host(ctx, "host-1")

    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1002"]
    assert "letzter geprüfter Stand" in result["error"]


@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize("field", ["affected", "events"])
def test_ubuntu_rejects_mappings_where_package_or_event_lists_are_expected(cve, large, field):
    record = dict(osv(), id="UBUNTU-CVE-2026-1002")
    if field == "affected":
        record["affected"] = {}
    else:
        record["affected"][0]["ranges"][0]["events"] = {}
    if large:
        record["details"] = "x" * 65536
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(record, osv()), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]
    assert sum(skipped.values()) == 1


@pytest.mark.parametrize("withdrawn_first", [False, True])
@pytest.mark.parametrize("versions", ["invalid", "values", "text"])
async def test_ubuntu_large_withdrawn_record_ignores_invalid_versions(cve, tmp_path, monkeypatch, withdrawn_first, versions):
    record = dict(osv(), details="x" * 65536)
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_VALUES", 40)
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_CHARS", 512)
    record["affected"][0]["versions"] = {
        "invalid": ["ungültig"],
        "values": ["1.0-1"] * 45,
        "text": ["1.0-" + "1" * 600],
    }[versions]
    key = {"withdrawn": "2026-12-01T00:00:00Z"}
    record = {**key, **record} if withdrawn_first else {**record, **key}
    body = archive(record, dict(osv(), id="UBUNTU-CVE-2026-1002"))
    await cve.ubuntu_source(ubuntu_context(tmp_path, body))
    ctx = ubuntu_context(tmp_path, body)

    result = await cve.check_host(ctx, "host-1")

    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1002"]
    assert result["error"] is None
    ctx.http.stream.assert_not_called()


@pytest.mark.parametrize("withdrawn_first", [True, False])
@pytest.mark.parametrize("metadata", ["x", int("7" * 180)], ids=["text", "number"])
def test_ubuntu_late_withdrawal_survives_staged_packages_at_memory_limit(cve, monkeypatch, withdrawn_first, metadata):
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX_CACHE", 14_000)
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 14_000)
    record = dict(osv(), details="x" * 65536)
    record["affected"] *= 12
    record.update({f"metadata_{i:02d}": metadata for i in range(24)})
    withdrawal = {"withdrawn": "2026-12-01T00:00:00Z"}
    host = inventory(cve, "ubuntu", "24.04", "noble")

    withdrawn = {**withdrawal, **record} if withdrawn_first else {**record, **withdrawal}
    skipped = {}
    rows = cve.match_ubuntu_osv(host, archive(withdrawn, dict(osv(), id="UBUNTU-CVE-2026-1002")), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1002"]
    assert skipped == {}


@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize("withdrawn", [True, False, None, "2026-02-30T00:00:00Z", "2026-01-01"])
async def test_ubuntu_invalid_withdrawal_is_reported_as_an_omission(cve, tmp_path, large, withdrawn):
    record = {"withdrawn": withdrawn, **osv()}
    if large:
        record["details"] = "x" * 65536
    other = dict(osv(events=[{"introduced": "2.0-1"}]), id="UBUNTU-CVE-2026-1002")
    result = await cve.check_host(ubuntu_context(tmp_path, archive(record, other)), "host-1")

    assert result["status"] == "error"
    assert result["findings"] == []
    assert "1 Meldung aus dem Ubuntu-Archiv übersprungen" in result["error"]
    assert "Rückzugszeitpunkt" in result["error"]


@pytest.mark.parametrize("failure", ["release", "replace", "http", "timeout"])
async def test_ubuntu_failed_refresh_keeps_both_archives(cve, tmp_path, monkeypatch, failure):
    good = archive(osv())
    first = ubuntu_context(tmp_path, good)
    assert (await cve.check_host(first, "host-1"))["error"] is None
    path, _ = await cve.ubuntu_source(first)
    saved = path.with_suffix(".24.04.good")
    os.utime(path, (0, 0))
    partial = archive(dict(osv(), id="UBUNTU-CVE-2026-1002"), b"[]")
    await cve.ubuntu_source(ubuntu_context(tmp_path, partial))
    replacement = osv("Ubuntu:22.04:LTS" if failure == "release" else "Ubuntu:24.04:LTS")
    replacement["id"] = "UBUNTU-CVE-2026-1003"
    ctx = ubuntu_context(tmp_path, archive(replacement))
    if failure == "http":
        ctx.http.response.status_code = 503
    if failure == "timeout":
        ctx.http.stream.side_effect = httpx.ReadTimeout("Zeitüberschreitung")
    if failure == "replace":
        replace = Path.replace

        def block_promotion(source, target):
            if source == path.with_suffix(".tmp") and target == path:
                raise OSError("Archiv kann nicht ersetzt werden.")
            return replace(source, target)

        monkeypatch.setattr(Path, "replace", block_promotion)

    result = await cve.check_host(ctx, "host-1")

    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001", "CVE-2026-1002"]
    assert "letzter geprüfter Stand vor" in result["error"]
    assert ("unterbrochen" if failure == "timeout" else "Neuabruf fehlgeschlagen") in result["error"]
    assert path.read_bytes() == partial
    assert saved.read_bytes() == good
    ctx.http.stream.assert_called_once()


@pytest.mark.parametrize("invalid_first", [True, False])
async def test_ubuntu_refreshes_invalid_cache_even_at_index_limit(cve, tmp_path, monkeypatch, invalid_first):
    too_large = osv()
    too_large["affected"][0]["versions"] = [f"1.0-{revision}" for revision in range(50)]
    damaged = (b"[]", too_large) if invalid_first else (too_large, b"[]")
    path, _ = await cve.ubuntu_source(ubuntu_context(tmp_path, archive(*damaged, osv())))
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 2048)
    replacement = archive(dict(osv(), id="UBUNTU-CVE-2026-1002"))
    ctx = ubuntu_context(tmp_path, replacement)

    result = await cve.check_host(ctx, "host-1")

    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1002"]
    assert result["error"] is None
    assert path.read_bytes() == path.with_suffix(".24.04.good").read_bytes() == replacement
    ctx.http.stream.assert_called_once()


async def test_ubuntu_skips_an_object_as_version_ranges(cve, tmp_path):
    record = osv()
    record["affected"][0]["ranges"] = {}
    ctx = ubuntu_context(tmp_path, archive(record))

    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert result["findings"] == []
    assert "Versionsbereiche" in result["error"]
    assert result["error"].startswith("1 Meldung aus dem Ubuntu-Archiv übersprungen.")
    ctx.http.stream.assert_called_once()


async def test_ubuntu_retry_downloads_after_tar_damage_beyond_the_index_limit(cve, tmp_path, monkeypatch):
    large = osv()
    large["affected"][0]["versions"] = [f"1.0-{revision}" for revision in range(100)]
    raw = lzma.decompress(archive(large))
    end = 512 + ((len(json.dumps(large).encode()) + 511) // 512) * 512
    damaged = lzma.compress(raw[:end])
    path, _ = await cve.ubuntu_source(ubuntu_context(tmp_path, damaged))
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
    path, _ = await cve.ubuntu_source(ubuntu_context(tmp_path, body))
    ctx = ubuntu_context(tmp_path, b"")

    with monkeypatch.context() as clock_patch:
        if timeout:
            # Der erste TAR-Leseblock reicht bis über den Eintrag mit dem zu großen Index.
            clock = Mock(side_effect=[0, 0, cve.UBUNTU_PARSE_SECONDS + 1])
            clock_patch.setattr(cve, "time", SimpleNamespace(time=cve.time.time, monotonic=clock))
        result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert result["findings"] == []
    assert ("Ubuntu-Archivzeit" if timeout else "Speichergrenze") in result["error"]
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
    path, _ = await cve.ubuntu_source(ubuntu_context(tmp_path, b"\0" * len(body)))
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
    (first_path, first_cached), (second_path, second_cached) = await asyncio.gather(
        cve.ubuntu_source(ctx), cve.ubuntu_source(ctx),
    )
    assert first_path == second_path
    assert not first_cached and second_cached
    assert ctx.http.stream.call_count == 1
    os.utime(first_path, (0, 0))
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


def test_ubuntu_archive_reuses_indexes_when_releases_alternate(cve, monkeypatch):
    older = dict(osv("Ubuntu:22.04:LTS"), id="UBUNTU-CVE-2026-1002")
    body = archive(osv(), older)
    opened = Mock(wraps=cve.tarfile.open)
    monkeypatch.setattr(cve.tarfile, "open", opened)

    for version in ("1.0-1ubuntu1", "1.0-2ubuntu1"):
        for release, codename, identifier in (
            ("24.04", "noble", "CVE-2026-1001"), ("22.04", "jammy", "CVE-2026-1002"),
        ):
            rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", release, codename, version), body)
            assert [row["cve"] for row in rows] == ([identifier] if version == "1.0-1ubuntu1" else [])
    assert opened.call_count == 2


def test_ubuntu_cache_evicts_the_least_recently_used_release(cve, monkeypatch):
    releases = ("24.04", "22.04", "20.04")
    records = {
        release: [
            dict(osv(f"Ubuntu:{release}:LTS"), id=f"UBUNTU-CVE-2026-{index}")
            for index in range(1001, 1009)
        ]
        for release in releases
    }
    sample, _ = cve._ubuntu_index(archive(*records["24.04"]), "24.04")
    budget = 3 * cve._ubuntu_entry_size(sample)
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX_CACHE", budget)
    body = archive(*(record for group in records.values() for record in group))
    opened = Mock(wraps=cve.tarfile.open)
    monkeypatch.setattr(cve.tarfile, "open", opened)
    record_entries = cve._ubuntu_record_entries
    empty_index_size = sys.getsizeof(())
    slot_size = sys.getsizeof((None,)) - empty_index_size
    building_size = empty_index_size

    def checked_entries(record, ecosystems):
        nonlocal building_size
        for entry in record_entries(record, ecosystems):
            yield entry
            building_size += cve._ubuntu_entry_size(entry) + slot_size
            cache = cve._UBUNTU_INDEX
            cached_size = 0
            if cache is not None:
                key, indexes = cache
                cached_size = sys.getsizeof(cache) + sys.getsizeof(key) + sys.getsizeof(indexes)
                cached_size += sum(cve._ubuntu_cache_entry_size(version, index) for version, index in indexes.items())
            assert cached_size + building_size <= budget

    monkeypatch.setattr(cve, "_ubuntu_record_entries", checked_entries)

    for release in ("24.04", "22.04", "24.04", "20.04", "24.04"):
        building_size = empty_index_size
        rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", release, "noble"), body)
        assert [row["cve"] for row in rows] == [f"CVE-2026-{index}" for index in range(1001, 1009)]
    assert opened.call_count == 3
    assert set(cve._UBUNTU_INDEX[1]) == {"24.04", "20.04"}

    building_size = empty_index_size
    assert len(cve.match_ubuntu_osv(inventory(cve, "ubuntu", "22.04", "jammy"), body)) == 8
    assert opened.call_count == 4
    assert set(cve._UBUNTU_INDEX[1]) == {"24.04", "22.04"}


def test_ubuntu_evicts_cached_entries_while_a_large_record_is_staged(cve, monkeypatch):
    old = osv("Ubuntu:22.04")
    old["affected"] *= 12
    large = dict(osv(), details="x" * 65536)
    large["affected"] = [
        {**large["affected"][0], "versions": [f"1.0-{version}" for version in range(count)]}
        for count in (12, 0, 13, 0, 14, 0)
    ]
    body = archive(old, osv(), large)
    cve.match_ubuntu_osv(inventory(cve, "ubuntu", "22.04", "jammy"), body)
    entry = next(cve._ubuntu_record_entries(osv(), {"Ubuntu:24.04:LTS"}))
    slot = sys.getsizeof((None,)) - sys.getsizeof(())
    index_size = sys.getsizeof(()) + cve._ubuntu_entry_size(entry) + slot
    staging_size = cve._ubuntu_entry_size(entry._replace(cve="", level="")) + slot
    budget = cve._ubuntu_cache_size() + index_size + 2 * staging_size
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX_CACHE", budget)
    make_entry = cve._ubuntu_entry
    seen = 0
    staged = 0

    def parsed_size(value):
        size = sys.getsizeof(value)
        if isinstance(value, dict):
            size += sum(sys.getsizeof(key) + parsed_size(item) for key, item in value.items())
        if isinstance(value, list):
            size += sum(map(parsed_size, value))
        return size

    def checked_entry(cve_id, level, package, affected):
        nonlocal seen, staged
        entry = make_entry(cve_id, level, package, affected)
        if not cve_id:
            assert cve._ubuntu_cache_size() + index_size + staged + parsed_size(affected) <= budget
            staged += cve._ubuntu_entry_size(entry) + slot
            seen += 1
        return entry

    monkeypatch.setattr(cve, "_ubuntu_entry", checked_entry)
    assert len(cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body)) == 7
    assert seen == 6


def test_ubuntu_cache_budget_includes_the_release_key(cve, monkeypatch):
    release = "24.04"
    long_release = "24.04." + "0" * 2048
    body = archive(osv(), osv(f"Ubuntu:{long_release}:LTS"))
    sample, _ = cve._ubuntu_index(body, release)
    budget = 2 * cve._ubuntu_entry_size(sample) + 1024
    monkeypatch.setattr(cve, "_UBUNTU_INDEX", None)
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX_CACHE", budget)

    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", release, "noble"), body)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]
    assert set(cve._UBUNTU_INDEX[1]) == {release}

    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", long_release, "noble"), body)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]
    assert cve._UBUNTU_INDEX is None or long_release not in cve._UBUNTU_INDEX[1]


def test_cve_documentation_lists_unsupported_distributions():
    text = (Path(__file__).resolve().parents[2] / "docs" / "18-SHIELD.md").read_text(encoding="utf-8")
    section = text.split("## CVE-Abgleich", 1)[1].split("Die **Externe Prüfung**", 1)[0]
    assert "ausschließlich Debian, Ubuntu, RHEL und Fedora" in section
    excluded = section.split("Nicht unterstützt werden", 1)[1].split("\n\n", 1)[0]
    for name in ("Alpine", "Arch Linux", "openSUSE", "SLES", "Rocky Linux", "AlmaLinux", "CentOS", "Linux Mint", "Kali Linux", "Raspbian"):
        assert name in excluded
    assert "als nicht unterstützt" in excluded
    assert "keine Entwarnung" in excluded


@pytest.mark.parametrize(("path", "refresh"), [
    ("18-SHIELD.md", "noch während derselben Prüfung"),
    ("en/SHIELD.md", "during the same check"),
])
def test_cve_documentation_describes_the_ubuntu_refresh(path, refresh):
    text = (Path(__file__).resolve().parents[2] / "docs" / path).read_text(encoding="utf-8")
    assert refresh in text


def test_ubuntu_index_keeps_only_the_current_release(cve):
    ecosystems = (
        "Ubuntu:18.04:LTS", "Ubuntu:20.04:LTS", "Ubuntu:22.04:LTS",
        "Ubuntu:24.04", "Ubuntu:24.04:LTS", "Ubuntu:24.04:Pro",
    )
    records = [dict(osv(ecosystem), id=f"UBUNTU-CVE-2026-{index}") for index, ecosystem in enumerate(ecosystems, 1001)]
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(*records))
    assert [row["cve"] for row in rows] == ["CVE-2026-1004", "CVE-2026-1005"]
    assert set(cve._UBUNTU_INDEX[1]) == {"24.04"}
    assert len(cve._UBUNTU_INDEX[1]["24.04"].records) == 2


def test_ubuntu_release_switch_keeps_separate_indexes(cve):
    older = osv("Ubuntu:22.04:LTS")
    older["id"] = "UBUNTU-CVE-2026-1002"
    body = archive(osv(), older)
    for release, codename, identifier in (
        ("24.04", "noble", "CVE-2026-1001"), ("22.04", "jammy", "CVE-2026-1002"),
        ("24.04", "noble", "CVE-2026-1001"),
    ):
        rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", release, codename), body)
        assert [row["cve"] for row in rows] == [identifier]
        assert [entry.cve for entry in cve._UBUNTU_INDEX[1][release].records] == [identifier]
    assert set(cve._UBUNTU_INDEX[1]) == {"24.04", "22.04"}
    assert [entry.cve for entry in cve._UBUNTU_INDEX[1]["22.04"].records] == ["CVE-2026-1002"]


@pytest.mark.parametrize("change", ["release", "archive"])
def test_ubuntu_discards_indexes_only_when_the_archive_changes(cve, monkeypatch, change):
    body = archive(osv(), osv("Ubuntu:22.04:LTS"))
    replacement = archive(osv()) if change == "archive" else body
    cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body)
    if change == "archive":
        cve.match_ubuntu_osv(inventory(cve, "ubuntu", "22.04", "jammy"), body)
    original = cve.tarfile.open
    opened = 0

    def checked_open(*args, **kwargs):
        nonlocal opened
        opened += 1
        if change == "release":
            assert set(cve._UBUNTU_INDEX[1]) == {"24.04"}
        return original(*args, **kwargs)

    monkeypatch.setattr(cve.tarfile, "open", checked_open)
    inv = inventory(cve, "ubuntu", "22.04" if change == "release" else "24.04", "noble")
    assert len(cve.match_ubuntu_osv(inv, replacement)) == 1
    assert opened == 1
    assert set(cve._UBUNTU_INDEX[1]) == ({"24.04"} if change == "archive" else {"24.04", "22.04"})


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


@pytest.mark.parametrize("refresh", [False, True])
async def test_ubuntu_package_match_does_not_block_another_server(cve, tmp_path, monkeypatch, refresh):
    body = archive(osv())
    slow = ubuntu_context(tmp_path, body)
    fast = ubuntu_context(tmp_path, body)
    fast.exec.run.return_value.stdout = fast.exec.run.return_value.stdout.replace("1.0-1", "2.0-1")
    if refresh:
        await cve.ubuntu_source(ubuntu_context(tmp_path, archive(b"[]")))
    matching = threading.Event()
    resume = threading.Event()
    compare = cve._osv_affected

    def wait_during_match(version, *args):
        if version == "1.0-1":
            matching.set()
            assert resume.wait(5)
        return compare(version, *args)

    monkeypatch.setattr(cve, "_osv_affected", wait_during_match)
    first = asyncio.create_task(cve.check_host(slow, "host-1"))
    try:
        assert await asyncio.to_thread(matching.wait, 2)
        result = await asyncio.wait_for(cve.check_host(fast, "host-2"), timeout=1)
        assert result["status"] == "ok"
        assert result["findings"] == []
    finally:
        resume.set()
        result = await first
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]


def test_ubuntu_compares_each_identical_inventory_entry_once(cve, monkeypatch):
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    repeated = cve.Inventory(inv.distro, inv.release, inv.codename, inv.packages * 5)
    compare = Mock(wraps=cve._osv_affected)
    monkeypatch.setattr(cve, "_osv_affected", compare)

    assert [row["cve"] for row in cve.match_ubuntu_osv(repeated, archive(osv()))] == ["CVE-2026-1001"]
    assert compare.call_count == 1


def test_ubuntu_unfixed_and_reintroduced_ranges(cve):
    body = archive(osv(events=[{"introduced": "0"}, {"fixed": "1.0-2"}, {"introduced": "1.0-4"}]))
    for version, fixes in (("1.0-1", ["1.0-2"]), ("1.0-3", []), ("1.0-4", [None])):
        rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble", version), body)
        assert [row["fixed_version"] for row in rows] == fixes


def test_ubuntu_caches_missing_release_until_archive_changes(cve, monkeypatch):
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    body = archive(osv("Ubuntu:22.04:LTS"))
    replacement = archive(osv())
    opened = Mock(wraps=cve.tarfile.open)
    monkeypatch.setattr(cve.tarfile, "open", opened)

    for _ in range(2):
        with pytest.raises(cve.Unsupported):
            cve.match_ubuntu_osv(inv, body)
    assert opened.call_count == 1
    assert [row["cve"] for row in cve.match_ubuntu_osv(inv, replacement)] == ["CVE-2026-1001"]
    assert opened.call_count == 2


def test_ubuntu_cache_limits_missing_releases(cve, monkeypatch):
    body = archive(osv())
    opened = Mock(wraps=cve.tarfile.open)
    monkeypatch.setattr(cve.tarfile, "open", opened)
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX_CACHE_ENTRIES", 2)

    for release, openings in (("22.04", 1), ("20.04", 2), ("22.04", 2), ("18.04", 3), ("20.04", 4)):
        with pytest.raises(cve.Unsupported):
            cve.match_ubuntu_osv(inventory(cve, "ubuntu", release, "noble"), body)
        assert opened.call_count == openings


def test_ubuntu_corrupt_archive_is_not_cached(cve):
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    body = archive(osv("Ubuntu:22.04:LTS"))
    with pytest.raises(cve.Unsupported):
        cve.match_ubuntu_osv(inv, body)
    with pytest.raises(cve.SourceError, match="beschädigt oder unvollständig"):
        cve.match_ubuntu_osv(inv, body[:-4])
    assert cve._UBUNTU_INDEX is None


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


def public_response(payload):
    async def chunks(size=64 * 1024):
        for offset in range(0, len(payload), size):
            yield payload[offset:offset + size]

    return SimpleNamespace(status_code=200, headers={}, aiter_bytes=chunks, closed=False)


@contextlib.asynccontextmanager
async def open_response(response):
    try:
        yield response
    finally:
        response.closed = True


def context(tmp_path, payload=b"{}"):
    response = public_response(payload)
    http = SimpleNamespace(response=response, get=AsyncMock(),
                           stream=Mock(side_effect=lambda *args, **kwargs: open_response(response)))
    return SimpleNamespace(data_dir=tmp_path, http=http,
                           hosts=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id="host-1"))),
                           exec=SimpleNamespace(read_access=lambda *args, **kwargs: contextlib.nullcontext(),
                                                run=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=APT, truncated=False))))


def ubuntu_context(tmp_path, payload):
    ctx = context(tmp_path, payload)
    ctx.exec.run.return_value.stdout = (
        '@@os\nID=ubuntu\nVERSION_ID=24.04\nVERSION_CODENAME=noble\n@@packages\n'
        'ii \tlibexample\t1.0-1\texample\t1.0-1\tamd64\n@@end\n'
    )
    return ctx


async def test_public_source_cache_is_shared_for_24_hours_and_serializes_downloads(cve, tmp_path):
    ctx = context(tmp_path, b'{"public":true}')
    assert await asyncio.gather(cve.source_bytes(ctx, cve.DEBIAN_URL), cve.source_bytes(ctx, cve.DEBIAN_URL)) == [b'{"public":true}'] * 2
    assert ctx.http.stream.call_count == 1
    path = next((tmp_path / "cve-cache").iterdir())
    os.utime(path, (0, 0))
    await cve.source_bytes(ctx, cve.DEBIAN_URL)
    assert ctx.http.stream.call_count == 2


async def test_failed_refresh_never_uses_expired_public_data_as_current(cve, tmp_path):
    ctx = context(tmp_path)
    await cve.source_bytes(ctx, cve.DEBIAN_URL)
    os.utime(next((tmp_path / "cve-cache").iterdir()), (0, 0))
    ctx.http.stream.side_effect = RuntimeError("network failed")
    with pytest.raises(cve.SourceError):
        await cve.source_bytes(ctx, cve.DEBIAN_URL)


async def test_host_check_sends_no_package_data_and_reports_counts(cve, tmp_path):
    data = {"openssl": {"CVE-2026-1001": {"releases": {"bookworm": {"status": "resolved", "fixed_version": "3.0.11-1~deb12u2", "urgency": "high"}}}}}
    ctx = context(tmp_path, json.dumps(data).encode())
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok" and result["error"] is None
    assert result["counts"] == {"high": 1, "critical": 0}
    ctx.http.stream.assert_called_once_with("GET", cve.DEBIAN_URL, timeout=60.0, follow_redirects=False)
    assert "libssl" not in str(ctx.http.stream.call_args) and "openssl" not in str(ctx.http.stream.call_args)
    assert "libssl" not in next((tmp_path / "cve-cache").iterdir()).name


async def test_truncated_inventory_and_network_failure_are_errors(cve, tmp_path):
    ctx = context(tmp_path)
    ctx.exec.run.return_value.truncated = True
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error" and result["error"]
    ctx.http.stream.assert_not_called()
    ctx.exec.run.return_value.truncated = False
    ctx.http.stream.side_effect = RuntimeError("sensitive remote text")
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error" and "sensitive" not in result["error"]


@pytest.mark.parametrize("path", ["docs/18-SHIELD.md", "docs/en/SHIELD.md"])
def test_shield_docs_describe_both_helper_calls(path):
    section = (Path(__file__).resolve().parents[2] / path).read_text(encoding="utf-8").split("\n## ")[1]
    assert "`version`" in section
    assert "`package-inventory`" in section


async def test_unsupported_distribution_does_not_fetch_wrong_feed(cve, tmp_path):
    ctx = context(tmp_path)
    ctx.exec.run.return_value.stdout = APT.replace("ID=debian", "ID=arch")
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "unsupported"
    ctx.http.stream.assert_not_called()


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
    ctx.http.stream.side_effect = [
        open_response(public_response(json.dumps({"updates": [{"alias": f"FEDORA-{page}"}], "pages": 2}).encode()))
        for page in (1, 2)
    ]
    rows = await cve.fedora_data(ctx, "43")
    assert [row["alias"] for row in rows] == ["FEDORA-1", "FEDORA-2"]
    urls = [call.args[1] for call in ctx.http.stream.call_args_list]
    assert all("releases=F43" in url and "package" not in url for url in urls)
    assert "page=1" in urls[0] and "page=2" in urls[1]


async def test_fedora_repeated_pages_are_not_a_complete_result(cve, tmp_path):
    ctx = context(tmp_path, json.dumps({"updates": [{"alias": "same"}], "pages": 2}).encode())
    with pytest.raises(cve.SourceError):
        await cve.fedora_data(ctx, "43")


def fedora_pages(*pages):
    return [open_response(public_response(json.dumps({"updates": rows, "pages": len(pages)}).encode())) for rows in pages]


async def test_fedora_identical_row_on_two_pages_is_read_once(cve, tmp_path):
    shared = {"alias": "FEDORA-2", "notes": "CVE-2026-1001", "builds": [{"nvr": "a-1-1.fc43"}]}
    ctx = context(tmp_path)
    ctx.http.stream.side_effect = fedora_pages([{"alias": "FEDORA-1"}, shared], [dict(shared), {"alias": "FEDORA-3"}])
    rows = await cve.fedora_data(ctx, "43")
    assert [row["alias"] for row in rows] == ["FEDORA-1", "FEDORA-2", "FEDORA-3"]


async def test_fedora_row_repeated_with_changed_karma_and_dates_is_read_once(cve, tmp_path):
    first = {"alias": "FEDORA-2", "karma": 1, "date_modified": "2026-12-01", "comments": [{"text": "gut"}],
             "release": {"name": "F43", "version": "43", "id_prefix": "FEDORA"}, "builds": [{"nvr": "a-1-1.fc43", "signed": False}]}
    changed = {**first, "karma": 3, "date_modified": "2026-12-02", "comments": [], "builds": [{"nvr": "a-1-1.fc43", "signed": True}]}
    ctx = context(tmp_path)
    ctx.http.stream.side_effect = fedora_pages([{"alias": "FEDORA-1"}, first], [changed, {"alias": "FEDORA-3"}])
    rows = await cve.fedora_data(ctx, "43")
    assert rows == [{"alias": "FEDORA-1"}, first, {"alias": "FEDORA-3"}]


@pytest.mark.parametrize("field", [
    ("status", "testing"), ("type", "bugfix"), ("severity", "urgent"), ("notes", "anders"),
    ("release", {"name": "F43", "version": "44"}), ("bugs", [{"title": "CVE-2026-1"}]),
    ("builds", [{"type": "rpm", "nvr": "a-1-2.fc43", "epoch": 0}]),
])
async def test_fedora_repeated_row_with_changed_result_fields_is_an_error(cve, tmp_path, field):
    first = {"alias": "FEDORA-2", "status": "stable", "type": "security", "severity": "high", "notes": "CVE-2026-1001",
             "release": {"name": "F43", "version": "43"}, "bugs": [], "builds": [{"type": "rpm", "nvr": "a-1-1.fc43", "epoch": 0}]}
    ctx = context(tmp_path)
    ctx.http.stream.side_effect = fedora_pages([{"alias": "FEDORA-1"}, first], [{**first, field[0]: field[1]}, {"alias": "FEDORA-3"}])
    with pytest.raises(cve.SourceError, match="doppelte Einträge"):
        await cve.fedora_data(ctx, "43")


@pytest.mark.parametrize("pages", [
    [[{"alias": "a"}, {"alias": "b", "notes": "alt"}], [{"alias": "b", "notes": "neu"}, {"alias": "c"}]],
    [[{"alias": "a"}], [{"alias": "b"}], [{"alias": "a"}, {"alias": "c"}]],
    [[{"alias": "a"}, {"alias": "a"}]],
    [[{"alias": "a"}], [{"alias": "a"}]],
])
async def test_fedora_conflicting_or_repeated_rows_are_not_a_complete_result(cve, tmp_path, pages):
    ctx = context(tmp_path)
    ctx.http.stream.side_effect = fedora_pages(*pages)
    with pytest.raises(cve.SourceError, match="doppelte Einträge"):
        await cve.fedora_data(ctx, "43")


def test_fedora_update_without_cve_is_reported_under_its_update_id(cve):
    row = {"alias": "FEDORA-2026-abcdef0123", "release": {"version": "43"}, "type": "security", "status": "stable",
           "severity": "medium", "notes": "Update to 1.0-2", "builds": [{"nvr": "example-1.0-2.fc43", "epoch": 0}]}
    rows = cve.match_fedora(inventory(cve, "fedora", "43", "", "0:1.0-1.fc43"), [row])
    assert [(item["cve"], item["fixed_version"]) for item in rows] == [("FEDORA-2026-abcdef0123", "0:1.0-2.fc43")]
    assert cve.match_fedora(inventory(cve, "fedora", "43", "", "0:1.0-2.fc43"), [row]) == []


@pytest.mark.parametrize("alias", [
    "FEDORA-2026-abc", "FEDORA-2026-ABCDEF0123", "FEDORA-2026-abcdef01234", "FEDORA-A-B-C-D-2026-abcd", "fedora-2026-abcdef0123", "FEDORA-2026-abcdef0123 ", "FEDORA-2026-abcdef0123\n<b>", "x" * 200, "", None, 5,
])
def test_fedora_update_without_cve_needs_a_well_formed_update_id(cve, alias):
    row = {"alias": alias, "release": {"version": "43"}, "type": "security", "status": "stable",
           "notes": "Update to 1.0-2", "builds": [{"nvr": "example-1.0-2.fc43", "epoch": 0}]}
    with pytest.raises(cve.SourceError, match="unvollständige oder doppelte Einträge"):
        cve.match_fedora(inventory(cve, "fedora", "43", "", "0:1.0-1.fc43"), [row])
    assert cve.match_fedora(inventory(cve, "fedora", "43", "", "0:1.0-2.fc43"), [row]) == []
    assert [item["cve"] for item in cve.match_fedora(inventory(cve, "fedora", "43", "", "0:1.0-1.fc43"), [{**row, "notes": "CVE-2026-1001"}])] == ["CVE-2026-1001"]


@pytest.mark.parametrize("alias", [
    "FEDORA-2026-ad3ac5373d", "FEDORA-EPEL-2026-a9671a9b0f", "FEDORA-FLATPAK-2024-421df9d0b8", "FEDORA-2015-16456",
    "FEDORA-EPEL-2013-9978", "FEDORA-EPEL-MODULAR-2022-97f1274380", "FEDORA-CONTAINER-2019-8b04b1c212",
])
def test_fedora_update_ids_in_the_known_formats_are_accepted(cve, alias):
    row = {"alias": alias, "release": {"version": "43"}, "type": "security", "status": "stable",
           "notes": "Update", "builds": [{"nvr": "example-1.0-2.fc43", "epoch": 0}]}
    assert [item["cve"] for item in cve.match_fedora(inventory(cve, "fedora", "43", "", "0:1.0-1.fc43"), [row])] == [alias]


@pytest.mark.parametrize("expired_page", [0, 1])
async def test_fedora_refreshes_the_page_set_when_one_page_expires(cve, tmp_path, expired_page):
    def page(first):
        return open_response(public_response(json.dumps({
            "updates": [{"alias": first}], "pages": 2,
        }).encode()))

    ctx = context(tmp_path)
    ctx.http.stream.side_effect = [page("FEDORA-1"), page("FEDORA-2"), page("FEDORA-2"), page("FEDORA-3")]
    assert [row["alias"] for row in await cve.fedora_data(ctx, "43")] == ["FEDORA-1", "FEDORA-2"]
    cached_url = ctx.http.stream.call_args_list[expired_page].args[1]
    cached_page = tmp_path / "cve-cache" / cve.hashlib.sha256(cached_url.encode()).hexdigest()
    os.utime(cached_page, (0, 0))

    for _ in range(2):
        assert [row["alias"] for row in await cve.fedora_data(ctx, "43")] == ["FEDORA-2", "FEDORA-3"]
    assert ctx.http.stream.call_count == 4
    ctx.http.get.assert_not_awaited()


async def test_source_redirect_and_malformed_json_are_errors(cve, tmp_path):
    ctx = context(tmp_path, b"not JSON")
    ctx.http.response.status_code = 302
    with pytest.raises(cve.SourceError, match="HTTP 302"):
        await cve.source_json(ctx, cve.DEBIAN_URL)
    assert not (tmp_path / "cve-cache").exists()
    ctx.http.response.status_code = 200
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


@contextlib.contextmanager
def source_notices(cve):
    notices = []
    collector = cve._SourceNotices()
    token = cve._SOURCE_NOTICES.set(collector)
    try:
        yield notices
    finally:
        cve._SOURCE_NOTICES.reset(token)
        notices.extend(collector.messages())


@pytest.mark.parametrize("field", ["details", "references", "purl", "database_specific"])
def test_ubuntu_discards_irrelevant_text_and_values_over_the_limit(cve, monkeypatch, field):
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_CHARS", 512)
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_VALUES", 64)
    record = osv()
    if field == "purl":
        record["affected"][0]["package"][field] = "x" * 513
    elif field == "database_specific":
        record["affected"][0]["ranges"][0][field] = "x" * 513
    else:
        record[field] = "x" * 513 if field == "details" else [None] * 65
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv(), record, osv()), skipped)
    assert len(rows) == 3
    assert skipped == {}


@pytest.mark.parametrize("budget", ["values", "chars"])
def test_ubuntu_relevant_json_limit_plus_one_keeps_surrounding_findings(cve, monkeypatch, budget):
    record = osv()
    record["affected"][0]["versions"] = ["1.0-1"] * 80
    raw = json.dumps(record["affected"][0]).encode()
    reader = SimpleNamespace(check_deadline=Mock())
    parser = cve._UbuntuJson(io.BytesIO(raw), reader)
    parser._value(2)
    attribute = "MAX_UBUNTU_JSON_VALUES" if budget == "values" else "MAX_UBUNTU_JSON_CHARS"
    remaining = parser.values_left if budget == "values" else parser.chars_left
    reached = getattr(cve, attribute) - remaining
    monkeypatch.setattr(cve, attribute, reached - 1)
    skipped = {}
    last = dict(osv(), id="UBUNTU-CVE-2026-1002")
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv(), record, last), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001", "CVE-2026-1002"]
    assert sum(skipped.values()) == 1
    reason = next(iter(skipped))
    assert f"erreicht: {reached}, Grenze: {reached - 1}" in reason
    assert "1.json" in reason


@pytest.mark.parametrize("kind", [tarfile.REGTYPE, tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_SPARSE])
def test_ubuntu_skips_large_tar_headers_and_keeps_surrounding_findings(cve, monkeypatch, kind):
    monkeypatch.setattr(cve, "MAX_UBUNTU_MEMBER", 512)
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:xz", format=tarfile.GNU_FORMAT) as stream:
        for name, content, member_kind in (
            ("first.json", json.dumps(osv()).encode(), tarfile.REGTYPE),
            ("large.json" if kind == tarfile.REGTYPE else "metadata", b"x" * 513, kind),
            ("last.json", json.dumps(dict(osv(), id="UBUNTU-CVE-2026-1002")).encode(), tarfile.REGTYPE),
        ):
            member = tarfile.TarInfo(name)
            member.type = member_kind
            member.size = len(content)
            stream.addfile(member, io.BytesIO(content))
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), out.getvalue(), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001", "CVE-2026-1002"]
    assert sum(skipped.values()) == 1
    assert "513 Bytes, Grenze 512 Bytes" in next(iter(skipped))


def test_ubuntu_large_non_json_member_does_not_consume_the_member_budget(cve, monkeypatch):
    monkeypatch.setattr(cve, "MAX_UBUNTU_MEMBER", 512)
    raw = lzma.decompress(archive(osv(), osv()))
    header = tarfile.TarInfo("readme.txt")
    header.size = 513
    body = lzma.compress(raw[:1024] + header.tobuf() + b"x" * 513 + b"\0" * 511 + raw[1024:])
    skipped = {}
    assert len(cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body, skipped)) == 2
    assert skipped == {}


def test_ubuntu_index_budget_plus_one_keeps_records_before_and_after(cve, monkeypatch):
    small = next(cve._ubuntu_record_entries(osv(), {"Ubuntu:24.04:LTS"}))
    big = osv()
    big["affected"][0]["versions"] = ["1.0-1"] * 100
    big_entry = next(cve._ubuntu_record_entries(big, {"Ubuntu:24.04:LTS"}))
    slot = sys.getsizeof((None,)) - sys.getsizeof(())
    limit = sys.getsizeof(()) + cve._ubuntu_entry_size(small) + cve._ubuntu_entry_size(big_entry) + 2 * slot - 1
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", limit)
    skipped = {}
    last = dict(osv(), id="UBUNTU-CVE-2026-1002")
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv(), big, last), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001", "CVE-2026-1002"]
    assert sum(skipped.values()) == 1
    assert f"erreicht {limit + 1} Bytes, Grenze {limit} Bytes" in next(iter(skipped))
    assert cve._UBUNTU_INDEX is None


def test_ubuntu_index_can_exceed_the_cache_budget(cve, monkeypatch):
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX_CACHE", 1)
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv(), osv()))
    assert len(rows) == 2
    assert cve._UBUNTU_INDEX is None


@pytest.mark.parametrize("boundary", ["hash", "expanded", "time"])
def test_ubuntu_total_limits_keep_the_last_good_index(cve, tmp_path, monkeypatch, boundary):
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    good = archive(osv())
    assert cve.match_ubuntu_osv(inv, good)
    previous = cve._UBUNTU_INDEX
    path = tmp_path / "new.tar.xz"
    body = archive(dict(osv(), id="UBUNTU-CVE-2026-1002"))
    path.write_bytes(body)
    if boundary == "hash":
        monkeypatch.setattr(cve, "MAX_UBUNTU_DOWNLOAD", len(body) - 1)
    elif boundary == "expanded":
        monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", len(lzma.decompress(body)) - 1)
    else:
        monkeypatch.setattr(cve, "UBUNTU_PARSE_SECONDS", -1)
    skipped = {}
    rows = cve.match_ubuntu_osv(inv, path, skipped)
    expected = ["CVE-2026-1002", "CVE-2026-1001"] if boundary == "expanded" else ["CVE-2026-1001"]
    assert [row["cve"] for row in rows] == expected
    assert cve._UBUNTU_INDEX is previous
    assert "Letzter geprüfter Index" in " ".join(skipped)
    assert "Grenze" in " ".join(skipped)
    assert path.read_bytes() == body


@pytest.mark.parametrize("partial", [False, True])
def test_ubuntu_missing_release_does_not_evict_a_checked_index(cve, monkeypatch, partial):
    inv = inventory(cve, "ubuntu", "24.04", "noble")
    missing = inventory(cve, "ubuntu", "20.04", "focal")
    assert cve.match_ubuntu_osv(inv, archive(osv()))
    if partial:
        other = archive(osv("Ubuntu:22.04:LTS"), b"[]")
        skipped = {}
        assert cve.match_ubuntu_osv(missing, other, skipped) == []
        assert sum(skipped.values()) == 1
    else:
        other = archive(osv("Ubuntu:22.04:LTS"))
        with pytest.raises(cve.Unsupported):
            cve.match_ubuntu_osv(missing, other)

    monkeypatch.setattr(cve, "MAX_UBUNTU_DOWNLOAD", len(other) - 1)
    skipped = {}
    assert [row["cve"] for row in cve.match_ubuntu_osv(inv, other, skipped)] == ["CVE-2026-1001"]
    assert "Letzter geprüfter Index" in " ".join(skipped)


def test_ubuntu_expanded_limit_keeps_new_findings_and_marks_integrity(cve, monkeypatch):
    body = archive(osv(), dict(osv(), id="UBUNTU-CVE-2026-1002"))
    size = len(lzma.decompress(body))
    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", size - 1)
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body, skipped)
    assert len(rows) == 2
    assert f"erreicht {size} Bytes, Grenze {size - 1} Bytes" in " ".join(skipped)
    assert "Archivintegrität nicht vollständig geprüft" in " ".join(skipped)
    assert cve._UBUNTU_INDEX is None


@pytest.mark.parametrize("source", ["ubuntu", "common"])
@pytest.mark.parametrize("boundary", ["bytes", "time", "stall"])
async def test_download_limits_keep_the_previous_file_with_age(cve, tmp_path, monkeypatch, source, boundary):
    good = archive(osv()) if source == "ubuntu" else b'{"previous":true}'
    ctx = ubuntu_context(tmp_path, good)
    load = cve.ubuntu_source if source == "ubuntu" else lambda ctx: cve.source_bytes(ctx, cve.DEBIAN_URL)
    await load(ctx)
    path = next((tmp_path / "cve-cache").iterdir())
    os.utime(path, (0, 0))
    modified = path.stat().st_mtime_ns
    failed = ubuntu_context(tmp_path, good)
    limit_name = "MAX_UBUNTU_DOWNLOAD" if source == "ubuntu" else "MAX_SOURCE_BYTES"
    monkeypatch.setattr(cve, limit_name, len(good))
    clock = [0]

    async def chunks(size):
        yield good
        if boundary == "bytes":
            yield b"x"
        elif boundary == "stall":
            raise cve.httpx.ReadTimeout("private")
        else:
            clock[0] = 2
            yield b""

    if boundary == "time":
        monkeypatch.setattr(cve, "time", SimpleNamespace(time=cve.time.time, monotonic=lambda: clock[0]))
        monkeypatch.setattr(cve, "UBUNTU_DOWNLOAD_SECONDS" if source == "ubuntu" else "SOURCE_DOWNLOAD_SECONDS", 1)
    failed.http.response.aiter_bytes = chunks
    with source_notices(cve) as notices:
        result = await load(failed)
    if source == "ubuntu":
        assert result == (path, True)
    else:
        assert result == good
    assert path.read_bytes() == good
    assert path.stat().st_mtime_ns == modified
    assert failed.http.response.closed
    assert not list(path.parent.glob("*.tmp"))
    assert "Letzter Stand vor" in " ".join(notices)
    if boundary == "stall":
        assert "Internetverbindung" in " ".join(notices)
        assert "Grenze" not in " ".join(notices)
    else:
        assert "Grenze" in " ".join(notices)
    assert "private" not in " ".join(notices)
    if boundary == "bytes":
        assert f"erreicht {len(good) + 1} Bytes, Grenze {len(good)} Bytes" in " ".join(notices)


async def test_common_source_stops_stream_before_reading_remaining_response(cve, tmp_path, monkeypatch):
    monkeypatch.setattr(cve, "MAX_SOURCE_BYTES", 512)
    ctx = ubuntu_context(tmp_path, b"")

    async def chunks(size):
        yield b"x" * 513
        pytest.fail("Der Rest der Antwort darf nicht gelesen werden.")

    ctx.http.response.aiter_bytes = chunks
    with pytest.raises(cve.SourceLimitError, match="513 Bytes, Grenze 512 Bytes"):
        await cve.source_bytes(ctx, cve.DEBIAN_URL)
    assert ctx.http.response.closed
    ctx.http.get.assert_not_awaited()


async def test_fedora_reads_501_pages(cve, monkeypatch):
    async def page(ctx, url):
        number = int(url.rsplit("=", 1)[1])
        updates = [{"alias": f"FEDORA-{number}-{index}"} for index in range(100)]
        if number in {1, 501}:
            row = updates[0 if number == 1 else -1]
            row.update(release={"version": "43"}, type="security", status="stable",
                       notes="CVE-2026-1001" if number == 1 else "CVE-2026-1002",
                       builds=[{"nvr": "example-1.0-2.fc43"}])
        return {"updates": updates, "pages": 501}

    monkeypatch.setattr(cve, "source_json", AsyncMock(side_effect=page))
    records = await cve.fedora_data(object(), "43")
    assert len(records) == 50_100
    assert records[-1]["alias"] == "FEDORA-501-99"
    rows = cve.match_fedora(inventory(cve, "fedora", "43", "", "0:1.0-1.fc43"), records)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001", "CVE-2026-1002"]


async def test_fedora_skips_oversized_page_and_keeps_both_neighbors(cve, monkeypatch):
    def update(alias, cve_id):
        return {"alias": alias, "release": {"version": "43"}, "type": "security", "status": "stable",
                "notes": cve_id, "builds": [{"nvr": "example-1.0-2.fc43"}]}

    source = AsyncMock(side_effect=[
        {"updates": [update("first", "CVE-2026-1001")], "pages": 3},
        cve._limit("CVE-Download", 513, 512, "Bytes"),
        {"updates": [update("last", "CVE-2026-1002")], "pages": 3},
    ])
    monkeypatch.setattr(cve, "source_json", source)
    with source_notices(cve) as notices:
        rows = await cve.rpm_findings(object(), inventory(cve, "fedora", "43", "", "0:1.0-1.fc43"))
    assert [row["cve"] for row in rows] == ["CVE-2026-1001", "CVE-2026-1002"]
    assert len(notices) == 1
    assert "Seite 2" in notices[0] and "513 Bytes, Grenze 512 Bytes" in notices[0]


@pytest.mark.parametrize("stale", [False, True])
async def test_fedora_oversized_first_page_still_reads_second_page(cve, tmp_path, monkeypatch, stale):
    next_page = json.dumps({"updates": [{"alias": "on-second-page"}], "pages": 2}).encode()
    if stale:
        first_url = f"{cve.FEDORA_URL}?releases=F43&type=security&status=stable&rows_per_page={cve.FEDORA_PAGE_SIZE}&page=1"
        await cve.source_json(context(tmp_path, next_page), first_url)
        os.utime(next((tmp_path / "cve-cache").iterdir()), (0, 0))
    monkeypatch.setattr(cve, "MAX_ADVISORY_BYTES", len(next_page))
    ctx = context(tmp_path)
    ctx.http.stream.side_effect = [
        open_response(public_response(b"x" * (len(next_page) + 1))),
        open_response(public_response(next_page)),
    ]

    with source_notices(cve) as notices:
        rows = await cve.fedora_data(ctx, "43")
    assert rows == [{"alias": "on-second-page"}]
    assert ctx.http.stream.call_count == 2
    ctx.http.get.assert_not_awaited()
    assert len(notices) == 1 and "Fedora-Seite übersprungen (Seite 1)" in notices[0]

    with source_notices(cve) as cached_notices:
        assert await cve.fedora_data(ctx, "43") == rows
    assert cached_notices == notices
    assert ctx.http.stream.call_count == 2
    ctx.http.get.assert_not_awaited()


async def test_source_pages_retries_when_no_page_was_saved(cve, tmp_path, monkeypatch):
    monkeypatch.setattr(cve, "MAX_ADVISORY_BYTES", 2)

    def page_url(page):
        return f"https://example.test/updates?page={page}"

    first = cve._SourcePages(page_url, 1)
    oversized = context(tmp_path, b"[ ]")
    directory = tmp_path / "cve-cache"
    directory.mkdir()
    with pytest.raises(cve.SourceLimitError):
        await first.load(oversized, 1, cve.source_json)
    await first.complete(1)
    assert list(directory.iterdir()) == [first.marker]

    second = cve._SourcePages(page_url, 1)
    healthy = context(tmp_path, b"{}")
    assert await second.load(healthy, 1, cve.source_json) == {}
    healthy.http.stream.assert_called_once()
    healthy.http.get.assert_not_awaited()


async def test_fedora_final_download_cannot_outlive_the_scan(cve, monkeypatch):
    monkeypatch.setattr(cve, "SOURCE_SCAN_SECONDS", 0.02)
    interrupted = asyncio.Event()

    async def source(ctx, url):
        if url.endswith("page=1"):
            return {"updates": [{"alias": "first"}], "pages": 2}
        try:
            await asyncio.sleep(10)
        finally:
            interrupted.set()

    monkeypatch.setattr(cve, "source_json", source)
    with source_notices(cve) as notices:
        async with asyncio.timeout(1):
            rows = await cve.fedora_data(object(), "43")
    assert rows == [{"alias": "first"}]
    assert interrupted.is_set()
    assert any("Fedora-Laufzeit" in notice for notice in notices)


def test_rhel_oval_reads_beyond_the_old_limit_without_materializing_xml(cve, monkeypatch):
    prefix, suffix = OVAL.split("<definitions>", 1)
    compressor = bz2.BZ2Compressor()
    chunks = [compressor.compress((prefix + "<unused>").encode())]
    for _ in range(256):
        chunks.append(compressor.compress(b" " * (1024 * 1024)))
    chunks.append(compressor.compress((" </unused><definitions>" + suffix).encode()))
    chunks.append(compressor.flush())
    compressed = b"".join(chunks)
    monkeypatch.setattr(cve.ElementTree, "fromstring", Mock(side_effect=AssertionError("XML muss inkrementell gelesen werden.")))
    rows = cve.match_rhel_oval(inventory(cve, "rhel", "9", "", "0:1.0-1.el9"), compressed)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]


def test_rhel_oval_limit_plus_one_preserves_completed_rules(cve, monkeypatch):
    definitions = OVAL.split("<definitions>", 1)[1].split("</definitions>", 1)[0]
    raw = OVAL.replace("<definitions>" + definitions + "</definitions>", "")
    raw = raw.replace("</oval_definitions>", "<definitions>" + definitions + "</definitions><unused>" + "x" * 32768 + "</unused></oval_definitions>")
    limit = len(raw.encode()) - 1
    monkeypatch.setattr(cve, "MAX_XML_BYTES", limit)
    with source_notices(cve) as notices:
        rows = cve.match_rhel_oval(inventory(cve, "rhel", "9", "", "0:1.0-1.el9"), bz2.compress(raw.encode()))
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]
    assert f"erreicht {limit + 1} Bytes, Grenze {limit} Bytes" in " ".join(notices)
    assert "XML-Integrität nicht vollständig geprüft" in " ".join(notices)


@pytest.mark.parametrize("backup", ["release", "legacy", "legacy_partial"])
async def test_ubuntu_reuses_the_good_archive_after_restart_and_expanded_limit(cve, tmp_path, monkeypatch, backup):
    records = [osv()]
    if backup == "legacy_partial":
        records.extend([osv(events=[{"fixed": "ungültig"}]), osv("Ubuntu:22.04:LTS")])
    good = archive(*records)
    ctx = ubuntu_context(tmp_path, good)
    release = "24.04"
    if backup == "legacy_partial":
        release = "22.04"
        ctx.exec.run.return_value.stdout = ctx.exec.run.return_value.stdout.replace(
            "VERSION_ID=24.04\nVERSION_CODENAME=noble", "VERSION_ID=22.04\nVERSION_CODENAME=jammy",
        )
    assert (await cve.check_host(ctx, "host-1"))["error"] is None
    path = (await cve.ubuntu_source(ctx))[0]
    saved = path.with_suffix(f".{release}.good")
    assert saved.read_bytes() == good
    if backup != "release":
        saved = saved.rename(path.with_suffix(".good"))
    os.utime(path, (0, 0))
    monkeypatch.setattr(cve, "_UBUNTU_INDEX", None)
    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", len(lzma.decompress(good)))
    newer = archive(dict(osv(), id="UBUNTU-CVE-2026-1002", details="x" * 32768))
    result = await cve.check_host(ubuntu_context(tmp_path, newer), "host-1")
    assert result["status"] == "ok"
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    assert "Grenze" in result["error"] and "Archivintegrität nicht vollständig geprüft" in result["error"]
    assert "letzter geprüfter Stand vor" in result["error"]
    if backup == "legacy_partial":
        assert "1 Meldung aus dem Ubuntu-Archiv übersprungen" in result["error"]
    assert saved.read_bytes() == good
    assert path.read_bytes() == newer


@pytest.mark.parametrize("jammy_backup", [True, False])
async def test_ubuntu_fallback_only_evicts_backed_up_releases(cve, tmp_path, monkeypatch, jammy_backup):
    good = archive(*(dict(osv(), id=f"UBUNTU-CVE-2026-{number}") for number in range(1001, 1025)))
    ctx = ubuntu_context(tmp_path, good)
    checked = await cve.check_host(ctx, "host-1")
    assert checked["error"] is None and len(checked["findings"]) == 24
    backup_size = cve._ubuntu_cache_size()
    path, _ = await cve.ubuntu_source(ctx)
    saved = path.with_suffix(".24.04.good")
    assert saved.read_bytes() == good

    jammy_records = [dict(osv("Ubuntu:22.04:LTS"), id=f"UBUNTU-CVE-2026-{number}") for number in range(1101, 1125)]
    if not jammy_backup:
        jammy_records.append(b"[]")
    jammy = ubuntu_context(tmp_path, archive(*jammy_records))
    jammy.exec.run.return_value.stdout = jammy.exec.run.return_value.stdout.replace(
        "VERSION_ID=24.04\nVERSION_CODENAME=noble", "VERSION_ID=22.04\nVERSION_CODENAME=jammy",
    )
    monkeypatch.setattr(cve, "CACHE_TTL", 0)
    jammy_checked = await cve.check_host(jammy, "host-2")
    assert len(jammy_checked["findings"]) == 24
    assert path.with_suffix(".22.04.good").is_file() == jammy_backup
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX_CACHE", max(backup_size, cve._ubuntu_cache_size()) + 4096)
    expanded_limit = len(lzma.decompress(good))
    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", expanded_limit)
    newer = archive(dict(osv(), details="x" * (expanded_limit + 1)))

    updated = ubuntu_context(tmp_path, newer)
    result = await cve.check_host(updated, "host-1")

    assert "Archivintegrität nicht vollständig geprüft" in result["error"]
    assert saved.read_bytes() == good
    if jammy_backup:
        assert result["findings"] == checked["findings"]
        assert "letzter geprüfter Stand vor" in result["error"]
        assert cve._UBUNTU_INDEX is None

    updated.exec.run.return_value.stdout = jammy.exec.run.return_value.stdout
    repeated = await cve.check_host(updated, "host-2")
    assert repeated["findings"] == jammy_checked["findings"]


@pytest.mark.parametrize("backup_has_findings", [False, True])
@pytest.mark.parametrize("fallback_source", ["disk", "ram", "both"])
async def test_ubuntu_fallback_preserves_current_findings(cve, tmp_path, monkeypatch, backup_has_findings, fallback_source):
    old = osv()
    if backup_has_findings:
        good = archive(old, dict(osv(), id="UBUNTU-CVE-2026-1002"))
    else:
        old["affected"][0]["package"]["name"] = "other"
        good = archive(old)
    ctx = ubuntu_context(tmp_path, good)
    assert (await cve.check_host(ctx, "host-1"))["error"] is None
    path, _ = await cve.ubuntu_source(ctx)
    saved = path.with_suffix(".24.04.good")
    assert saved.read_bytes() == good
    monkeypatch.setattr(cve, "CACHE_TTL", 0)
    if fallback_source == "disk":
        monkeypatch.setattr(cve, "_UBUNTU_INDEX", None)
    if fallback_source == "ram":
        saved.unlink()
    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", 16 * 1024)
    current = osv(events=[{"introduced": "0"}, {"fixed": "1.0-3ubuntu1"}])
    newer = archive(current, dict(osv(), id="UBUNTU-CVE-2026-1003"), dict(osv(), details="x" * 32768))

    result = await cve.check_host(ubuntu_context(tmp_path, newer), "host-1")

    expected = {"CVE-2026-1001": "1.0-3ubuntu1", "CVE-2026-1003": "1.0-2ubuntu1"}
    if backup_has_findings:
        expected["CVE-2026-1002"] = "1.0-2ubuntu1"
    assert result["status"] == "ok"
    assert {row["cve"]: row["fixed_version"] for row in result["findings"]} == expected
    assert "Archivintegrität nicht vollständig geprüft" in result["error"]
    assert ("letzter geprüfter Stand vor" in result["error"]) == (fallback_source != "ram")
    assert ("Letzter geprüfter Index" in result["error"]) == (fallback_source != "disk")


async def test_ubuntu_keeps_each_releases_verified_archive(cve, tmp_path, monkeypatch):
    def host(payload, release="24.04", codename="noble"):
        ctx = ubuntu_context(tmp_path, payload)
        ctx.exec.run.return_value.stdout = ctx.exec.run.return_value.stdout.replace(
            "VERSION_ID=24.04\nVERSION_CODENAME=noble", f"VERSION_ID={release}\nVERSION_CODENAME={codename}",
        )
        return ctx

    noble = archive(osv())
    jammy = archive(dict(osv("Ubuntu:22.04:LTS"), id="UBUNTU-CVE-2026-1002"))
    first = host(noble)
    assert (await cve.check_host(first, "host-1"))["status"] == "ok"
    path, _ = await cve.ubuntu_source(first)
    os.utime(path, (0, 0))
    assert (await cve.check_host(host(jammy, "22.04", "jammy"), "host-2"))["status"] == "ok"
    os.utime(path, (0, 0))
    missing = host(archive(osv("Ubuntu:18.04:LTS")), "20.04", "focal")
    assert (await cve.check_host(missing, "host-3"))["status"] == "unsupported"
    assert not path.with_suffix(".20.04.good").exists()

    oversized = archive(dict(osv("Ubuntu:18.04:LTS"), details="x" * 32768))
    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", len(lzma.decompress(noble)))
    monkeypatch.setattr(cve, "_UBUNTU_INDEX", None)
    os.utime(path, (0, 0))
    for release, codename, identifier in (("24.04", "noble", "CVE-2026-1001"), ("22.04", "jammy", "CVE-2026-1002")):
        result = await cve.check_host(host(oversized, release, codename), "host-4")
        assert result["status"] == "ok"
        assert [row["cve"] for row in result["findings"]] == [identifier]
        assert "letzter geprüfter Stand vor" in result["error"]


async def test_ubuntu_legacy_archive_keeps_current_findings_for_the_next_host(cve, tmp_path, monkeypatch):
    current = dict(osv(), id="UBUNTU-CVE-2026-1002")
    current["affected"][0]["package"]["name"] = "other"
    body = archive(current, dict(osv(), details="x" * 32768))
    first_host = ubuntu_context(tmp_path, body)
    second_host = ubuntu_context(tmp_path, body)
    second_host.exec.run.return_value.stdout = second_host.exec.run.return_value.stdout.replace("example", "other")
    path, _ = await cve.ubuntu_source(first_host)
    legacy = path.with_suffix(".good")
    legacy.write_bytes(archive(osv(), b"[]"))
    now = int(cve.time.time())
    os.utime(legacy, (now - 3600, now - 3600))
    monkeypatch.setattr(cve, "time", SimpleNamespace(time=lambda: now, monotonic=cve.time.monotonic))
    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", 16 * 1024)

    first = await cve.check_host(first_host, "host-1")
    second = await cve.check_host(second_host, "host-2")
    repeated = await cve.check_host(first_host, "host-1")

    assert [row["cve"] for row in first["findings"]] == ["CVE-2026-1001"]
    assert "letzter geprüfter Stand vor 3600 Sekunden" in first["error"]
    assert [row["cve"] for row in second["findings"]] == ["CVE-2026-1002"]
    assert [row["cve"] for row in repeated["findings"]] == ["CVE-2026-1001"]
    assert "letzter geprüfter Stand vor 3600 Sekunden" in repeated["error"]


async def test_ubuntu_legacy_archive_adds_omissions_from_both_archives(cve, tmp_path, monkeypatch):
    current = dict(osv(), id="UBUNTU-CVE-2026-1002")
    body = archive(current, b"[]", b"[]", osv(events=[{"fixed": "ungültig"}]), dict(osv(), details="x" * 32768))
    ctx = ubuntu_context(tmp_path, body)
    path, _ = await cve.ubuntu_source(ctx)
    path.with_suffix(".good").write_bytes(archive(osv(), b"[]"))
    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", 16 * 1024)

    result = await cve.check_host(ctx, "host-1")

    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001", "CVE-2026-1002"]
    assert "4 Meldungen aus dem Ubuntu-Archiv übersprungen" in result["error"]
    assert "3 × Ungültiges JSON oder Meldungsformat." in result["error"]
    assert "1 × Das Ubuntu-CVE-Archiv enthält eine ungültige Versionsgrenze." in result["error"]
    assert "Die Auslassungszahlen berücksichtigen beide Archive." in result["error"]


@pytest.mark.parametrize("partial", [True, False])
async def test_ubuntu_keeps_previous_index_without_disk_backup_when_rebuild_expires(cve, tmp_path, monkeypatch, partial):
    if not partial:
        monkeypatch.setattr(cve, "_remember_ubuntu_archive", Mock())
    old = archive(osv(), b"[]") if partial else archive(osv())
    ctx = ubuntu_context(tmp_path, old)
    assert [row["cve"] for row in (await cve.check_host(ctx, "host-1"))["findings"]] == ["CVE-2026-1001"]
    path, _ = await cve.ubuntu_source(ctx)
    assert not path.with_suffix(".24.04.good").exists()
    os.utime(path, (0, 0))
    other = dict(osv(), id="UBUNTU-CVE-2026-1002", details="x" * 65536)
    other["affected"][0]["package"]["name"] = "other"
    other["affected"] *= 8
    newer = archive(other)
    old_size = cve._ubuntu_cache_size()
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX_CACHE", old_size * 4)
    read = cve._read_ubuntu_json

    def finish_member_then_expire(stream, size, reader, *args, **kwargs):
        try:
            return read(stream, size, reader, *args, **kwargs)
        finally:
            reader.deadline = 0

    monkeypatch.setattr(cve, "_read_ubuntu_json", finish_member_then_expire)
    result = await cve.check_host(ubuntu_context(tmp_path, newer), "host-1")

    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    assert "Archivintegrität nicht vollständig geprüft" in result["error"]
    assert "Letzter geprüfter Index" in result["error"]
    assert path.read_bytes() == newer


async def test_ubuntu_keeps_withdrawal_from_memory_when_also_using_disk(cve, tmp_path, monkeypatch):
    retained = dict(osv(), id="UBUNTU-CVE-2026-1002")
    oldest = archive(osv(), retained)
    ctx = ubuntu_context(tmp_path, oldest)
    assert len((await cve.check_host(ctx, "host-1"))["findings"]) == 2
    path, _ = await cve.ubuntu_source(ctx)
    assert path.with_suffix(".24.04.good").read_bytes() == oldest
    os.utime(path, (0, 0))

    withdrawal = dict(osv(), withdrawn="2026-12-01T00:00:00Z")
    ctx = ubuntu_context(tmp_path, archive(withdrawal, retained, b"[]"))
    assert [row["cve"] for row in (await cve.check_host(ctx, "host-1"))["findings"]] == ["CVE-2026-1002"]
    assert path.with_suffix(".24.04.good").read_bytes() == oldest
    os.utime(path, (0, 0))

    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", 16 * 1024)
    newest = archive(dict(retained, details="x" * 32768), withdrawal)
    result = await cve.check_host(ubuntu_context(tmp_path, newest), "host-1")

    assert "Letzter geprüfter Index" in result["error"]
    assert "letzter geprüfter Stand" in result["error"]
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1002"]


def test_ubuntu_withdrawals_keep_other_packages_of_the_same_release(cve, tmp_path, monkeypatch):
    path = tmp_path / "ubuntu.tar.xz"
    host = inventory(cve, "ubuntu", "24.04", "noble")
    retained = dict(osv(), id="UBUNTU-CVE-2026-1002")
    path.write_bytes(archive(osv(), retained, b"[]"))
    assert len(cve.match_ubuntu_osv(host, path, {})) == 2
    path.write_bytes(archive(dict(osv(), withdrawn="2026-12-01T00:00:00Z"), b"[]"))
    for _ in range(2):
        withdrawn = set()
        assert cve.match_ubuntu_osv(host, path, {}, withdrawn=withdrawn) == []
        assert withdrawn == {"CVE-2026-1001"}
    assert not list(tmp_path.glob("*.good"))

    path.write_bytes(archive(retained))
    monkeypatch.setattr(cve, "UBUNTU_PARSE_SECONDS", -1)
    withdrawn, skipped = set(), {}
    rows = cve.match_ubuntu_osv(host, path, skipped, withdrawn=withdrawn)
    assert "Letzter geprüfter Index" in " ".join(skipped)
    assert withdrawn == {"CVE-2026-1001"}
    assert [row["cve"] for row in rows] == ["CVE-2026-1002"]


def test_ubuntu_withdrawals_keep_the_index_of_another_release(cve, tmp_path, monkeypatch):
    path = tmp_path / "ubuntu.tar.xz"
    noble = inventory(cve, "ubuntu", "24.04", "noble")
    jammy = inventory(cve, "ubuntu", "22.04", "jammy")
    path.write_bytes(archive(osv(), b"[]"))
    assert [row["cve"] for row in cve.match_ubuntu_osv(noble, path, {})] == ["CVE-2026-1001"]
    assert not list(tmp_path.glob("*.good"))

    withdrawal = dict(osv("Ubuntu:22.04:LTS"), id="UBUNTU-CVE-2026-1002", withdrawn="2026-12-01T00:00:00Z")
    path.write_bytes(archive(withdrawal, b"[]"))
    withdrawn, skipped = set(), {}
    assert cve.match_ubuntu_osv(jammy, path, skipped, withdrawn=withdrawn) == []
    assert withdrawn == {"CVE-2026-1002"}
    assert sum(skipped.values()) == 1

    monkeypatch.setattr(cve, "UBUNTU_PARSE_SECONDS", -1)
    skipped = {}
    assert [row["cve"] for row in cve.match_ubuntu_osv(noble, path, skipped)] == ["CVE-2026-1001"]
    assert "Letzter geprüfter Index" in " ".join(skipped)


async def test_ubuntu_keeps_withdrawals_for_another_release_when_using_disk(cve, tmp_path, monkeypatch):
    noble = inventory(cve, "ubuntu", "24.04", "noble")
    jammy = inventory(cve, "ubuntu", "22.04", "jammy")
    advisory = dict(osv("Ubuntu:22.04:LTS"), id="UBUNTU-CVE-2026-1002")
    retained = dict(advisory, id="UBUNTU-CVE-2026-1003")

    ctx = ubuntu_context(tmp_path, archive(advisory, retained))
    path, _ = await cve.ubuntu_source(ctx)
    assert len(await cve._ubuntu_findings(ctx, jammy, {})) == 2
    good = path.with_suffix(".22.04.good")
    assert good.is_file()
    os.utime(path, (0, 0))
    ctx = ubuntu_context(tmp_path, archive(osv(), b"[]"))
    assert [row["cve"] for row in await cve._ubuntu_findings(ctx, noble, {})] == ["CVE-2026-1001"]

    withdrawal = dict(advisory, withdrawn="2026-12-01T00:00:00Z")
    os.utime(path, (0, 0))
    ctx = ubuntu_context(tmp_path, archive(withdrawal, b"[]"))
    skipped = {}
    assert await cve._ubuntu_findings(ctx, jammy, skipped) == []
    assert sum(skipped.values()) == 1

    os.utime(path, (0, 0))
    ctx = ubuntu_context(tmp_path, archive(dict(retained, details="x" * 32768), withdrawal))
    ctx.exec.run.return_value.stdout = ctx.exec.run.return_value.stdout.replace("24.04", "22.04").replace("noble", "jammy")
    monkeypatch.setattr(cve, "MAX_UBUNTU_TAR", 16 * 1024)
    result = await cve.check_host(ctx, "host-1")
    assert "letzter geprüfter Stand" in result["error"]
    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1003"]
    assert [row["cve"] for row in cve.match_ubuntu_osv(noble, path, {})] == ["CVE-2026-1001"]


def test_ubuntu_caches_unsupported_release_with_a_withdrawal(cve, tmp_path, monkeypatch):
    path = tmp_path / "ubuntu.tar.xz"
    path.write_bytes(archive(dict(osv(), withdrawn="2026-12-01T00:00:00Z")))
    requested = inventory(cve, "ubuntu", "20.04", "focal")
    load = Mock(wraps=cve._read_ubuntu_json)
    monkeypatch.setattr(cve, "_read_ubuntu_json", load)

    for _ in range(2):
        with pytest.raises(cve.Unsupported):
            cve.match_ubuntu_osv(requested, path)

    load.assert_called_once()


async def test_ubuntu_good_archive_cannot_hide_new_findings_at_index_limit(cve, tmp_path, monkeypatch):
    good = archive(osv(events=[{"introduced": "2.0-1"}]))
    ctx = ubuntu_context(tmp_path, good)
    assert (await cve.check_host(ctx, "host-1"))["findings"] == []
    path, _ = await cve.ubuntu_source(ctx)
    os.utime(path, (0, 0))
    monkeypatch.setattr(cve, "_UBUNTU_INDEX", None)
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 2400)
    big = dict(osv(), id="UBUNTU-CVE-2026-1003")
    big["affected"][0]["versions"] = ["1.0-1"] * 100

    result = await cve.check_host(ubuntu_context(tmp_path, archive(osv(), big)), "host-1")

    assert [row["cve"] for row in result["findings"]] == ["CVE-2026-1001"]
    assert "Ubuntu-Index-Speichergrenze" in result["error"]
    assert path.with_suffix(".24.04.good").read_bytes() == good


async def test_rhel_oval_retains_the_good_source_when_new_xml_exceeds_the_limit(cve, tmp_path, monkeypatch):
    good = bz2.compress(OVAL.encode())
    ctx = context(tmp_path, good)
    inv = inventory(cve, "rhel", "9", "", "0:1.0-1.el9")
    with source_notices(cve) as notices:
        assert len(await cve.rpm_findings(ctx, inv)) == 1
    assert notices == []
    saved = next((tmp_path / "cve-cache").glob("*.good"))
    current = saved.with_suffix("")
    os.utime(current, (0, 0))
    newer = bz2.compress(OVAL.replace("<definitions>", "<unused>" + "x" * 32768 + "</unused><definitions>").encode())
    monkeypatch.setattr(cve, "MAX_XML_BYTES", len(OVAL.encode()))
    with source_notices(cve) as notices:
        rows = await cve.rpm_findings(context(tmp_path, newer), inv)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]
    assert "Grenze" in " ".join(notices) and "letzter geprüfter Stand vor" in " ".join(notices)
    assert saved.read_bytes() == good
    assert current.read_bytes() == newer
    assert not list(current.parent.glob("*.tmp"))


async def test_rhel_oval_good_copy_keeps_the_download_timestamp(cve, tmp_path):
    good = bz2.compress(OVAL.encode())
    ctx = context(tmp_path, good)
    url = f"{cve.RHEL_URL}/RHEL9/rhel-9-including-unpatched.oval.xml.bz2"
    await cve.source_bytes(ctx, url)
    current = next((tmp_path / "cve-cache").iterdir())
    age = int(cve.time.time()) - 3600
    os.utime(current, (age, age))
    inv = inventory(cve, "rhel", "9", "", "0:1.0-1.el9")

    assert len(await cve.rpm_findings(ctx, inv)) == 1
    assert current.with_suffix(".good").stat().st_mtime_ns == current.stat().st_mtime_ns
    ctx.http.stream.assert_called_once()


def test_ubuntu_parse_timeout_preserves_completed_records(cve, monkeypatch):
    clock = [0]
    monkeypatch.setattr(cve, "time", SimpleNamespace(time=cve.time.time, monotonic=lambda: clock[0]))
    monkeypatch.setattr(cve, "UBUNTU_PARSE_SECONDS", 1)
    entries = cve._ubuntu_record_entries

    def slow_entries(record, ecosystems):
        yield from entries(record, ecosystems)
        clock[0] = 2

    monkeypatch.setattr(cve, "_ubuntu_record_entries", slow_entries)
    skipped = {}
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv(), osv()), skipped)
    assert len(rows) == 1
    assert "erreicht 2 Sekunden, Grenze 1 Sekunden" in " ".join(skipped)
    assert "Archivintegrität nicht vollständig geprüft" in " ".join(skipped)
    assert cve._UBUNTU_INDEX is None


def test_ubuntu_progressing_parser_may_take_more_than_300_seconds(cve, monkeypatch):
    clock = [0]
    monkeypatch.setattr(cve, "time", SimpleNamespace(time=cve.time.time, monotonic=lambda: clock[0]))
    entries = cve._ubuntu_record_entries

    def slow_entries(record, ecosystems):
        yield from entries(record, ecosystems)
        clock[0] = 301

    monkeypatch.setattr(cve, "_ubuntu_record_entries", slow_entries)
    skipped = {}
    assert len(cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv(), osv()), skipped)) == 2
    assert skipped == {}


async def test_debian_source_limit_keeps_findings_and_marks_their_age(cve, tmp_path, monkeypatch):
    body = json.dumps({"openssl": {"CVE-2026-1001": {"releases": {"bookworm": {
        "status": "resolved", "fixed_version": "3.0.11-1~deb12u2", "urgency": "high",
    }}}}}).encode()
    first = await cve.check_host(context(tmp_path, body), "host-1")
    assert first["counts"]["high"] == 1
    path = next((tmp_path / "cve-cache").iterdir())
    os.utime(path, (0, 0))
    monkeypatch.setattr(cve, "MAX_SOURCE_BYTES", len(body))
    ctx = ubuntu_context(tmp_path, body + b" ")
    ctx.exec.run.return_value.stdout = APT
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "ok"
    assert result["findings"] == first["findings"]
    assert result["counts"] == first["counts"]
    assert f"erreicht {len(body) + 1} Bytes, Grenze {len(body)} Bytes" in result["error"]
    assert "Letzter Stand vor" in result["error"]
    assert path.read_bytes() == body


async def test_fedora_time_budget_keeps_completed_pages(cve, monkeypatch):
    clock = [0]
    monkeypatch.setattr(cve, "SOURCE_SCAN_SECONDS", 1)
    monkeypatch.setattr(cve, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def source(ctx, url):
        if url.endswith("page=2"):
            clock[0] = 2
        return {"updates": [{"alias": "FEDORA-1"}], "pages": 2}

    loader = AsyncMock(side_effect=source)
    monkeypatch.setattr(cve, "source_json", loader)
    with source_notices(cve) as notices:
        assert await cve.fedora_data(object(), "43") == [{"alias": "FEDORA-1"}]
    assert loader.await_count == 2
    assert "erreicht 2 Sekunden, Grenze 1 Sekunden" in notices[0]


async def test_common_source_reads_more_than_128_mib_and_keeps_both_findings(cve, tmp_path):
    release = json.dumps({"bookworm": {"status": "resolved", "fixed_version": "2.0-1", "urgency": "high"}}).encode()
    prefix = b'{"example":{"CVE-2026-1001":{"releases":' + release + b',"description":"'
    suffix = b'"},"CVE-2026-1002":{"releases":' + release + b'}}}'
    ctx = ubuntu_context(tmp_path, b"")

    async def chunks(size):
        yield prefix
        block = b"x" * size
        for _ in range(128 * 1024 * 1024 // size):
            yield block
        yield b"x"
        yield suffix

    ctx.http.response.aiter_bytes = chunks
    data = await cve.source_json(ctx, cve.DEBIAN_URL)
    rows = cve.match_debian(inventory(cve), data)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001", "CVE-2026-1002"]
    assert len(data["example"]["CVE-2026-1001"]["description"]) == 128 * 1024 * 1024 + 1
    assert ctx.http.response.closed
    ctx.http.get.assert_not_awaited()
    assert next((tmp_path / "cve-cache").iterdir()).stat().st_size == len(prefix) + 128 * 1024 * 1024 + 1 + len(suffix)


async def test_ubuntu_download_with_continuous_progress_can_exceed_180_seconds(cve, tmp_path, monkeypatch):
    clock = [0]
    body = archive(osv(), dict(osv(), id="UBUNTU-CVE-2026-1002"))
    ctx = ubuntu_context(tmp_path, b"")
    monkeypatch.setattr(cve, "time", SimpleNamespace(time=cve.time.time, monotonic=lambda: clock[0]))

    @contextlib.asynccontextmanager
    async def timeout(seconds):
        deadline = clock[0] + seconds
        yield
        if clock[0] > deadline:
            raise TimeoutError

    async def chunks(size):
        step = max(1, len(body) // 6)
        for offset in range(0, len(body), step):
            clock[0] = 40 * (offset // step)
            yield body[offset:offset + step]

    monkeypatch.setattr(cve.asyncio, "timeout", timeout)
    ctx.http.response.aiter_bytes = chunks
    path, cached = await cve.ubuntu_source(ctx)
    assert clock[0] > 180
    assert not cached
    assert path.read_bytes() == body
    assert len(cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), path)) == 2
    assert ctx.http.response.closed


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectTimeout, TimeoutError])
@pytest.mark.parametrize("has_old_page", [False, True])
async def test_fedora_aborts_on_the_first_network_timeout(cve, tmp_path, error, has_old_page):
    if has_old_page:
        old_page = context(tmp_path, b'{"updates":[{"alias":"old"}],"pages":1}')
        assert await cve.fedora_data(old_page, "43") == [{"alias": "old"}]
        os.utime(next((tmp_path / "cve-cache").iterdir()), (0, 0))
    ctx = ubuntu_context(tmp_path, b"")

    def stalled(*args, **kwargs):
        if ctx.http.stream.call_count != 1:
            pytest.fail("Nach einer Unterbrechung darf keine weitere Seite geladen werden.")
        raise error("interne Angabe")

    ctx.http.stream.side_effect = stalled
    with source_notices(cve), pytest.raises(cve.SourceError, match="Internetverbindung") as caught:
        await cve.fedora_data(ctx, "43")
    assert not isinstance(caught.value, cve.SourceLimitError)
    assert "Grenze" not in str(caught.value)
    assert "interne Angabe" not in str(caught.value)
    ctx.http.stream.assert_called_once()


async def test_fedora_aggregates_skipped_pages(cve, monkeypatch):
    oversized = cve._limit("CVE-Download", 513, 512, "Bytes")
    loader = AsyncMock(side_effect=[
        {"updates": [{"alias": "first"}], "pages": 6},
        oversized, oversized, oversized, oversized,
        {"updates": [{"alias": "last"}], "pages": 6},
    ])
    monkeypatch.setattr(cve, "source_json", loader)
    with source_notices(cve) as notices:
        rows = await cve.fedora_data(object(), "43")
    assert [row["alias"] for row in rows] == ["first", "last"]
    assert len(notices) == 1
    assert "4 Fedora-Seiten übersprungen" in notices[0]
    assert "513 Bytes, Grenze 512 Bytes" in notices[0]


async def test_debian_over_limit_without_stored_data_is_a_failed_check(cve, tmp_path, monkeypatch):
    monkeypatch.setattr(cve, "MAX_SOURCE_BYTES", 2)
    result = await cve.check_host(context(tmp_path, b'{"openssl": {}}'), "host-1")
    assert result["status"] == "error"
    assert result["findings"] == []
    assert "Grenze 2 Bytes" in result["error"]


async def test_source_has_a_distinct_total_download_deadline(cve, tmp_path, monkeypatch):
    ctx = ubuntu_context(tmp_path, b"")
    monkeypatch.setattr(cve, "SOURCE_DOWNLOAD_SECONDS", 0)

    async def chunks(size):
        await asyncio.sleep(0)
        yield b"{}"

    ctx.http.response.aiter_bytes = chunks
    with pytest.raises(cve.SourceLimitError, match="CVE-Downloadzeit.*Grenze 0 Sekunden"):
        await cve.source_bytes(ctx, cve.DEBIAN_URL)
    assert ctx.http.response.closed


def test_ubuntu_finishes_within_a_half_hour_parse_budget(cve, monkeypatch):
    clock = [0]
    monkeypatch.setattr(cve, "time", SimpleNamespace(time=cve.time.time, monotonic=lambda: clock[0]))
    entries = cve._ubuntu_record_entries

    def slow_entries(record, ecosystems):
        yield from entries(record, ecosystems)
        clock[0] = 1801

    monkeypatch.setattr(cve, "_ubuntu_record_entries", slow_entries)
    skipped = {}
    later = dict(osv(), id="UBUNTU-CVE-2026-1002")
    rows = cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), archive(osv(), later), skipped)
    assert [row["cve"] for row in rows] == ["CVE-2026-1001"]
    assert "Grenze 1800 Sekunden" in " ".join(skipped)


async def test_fedora_stops_at_its_page_budget(cve, monkeypatch):
    monkeypatch.setattr(cve, "MAX_FEDORA_PAGES", 2, raising=False)
    loader = AsyncMock(side_effect=[
        {"updates": [{"alias": "first"}], "pages": 3},
        {"updates": [{"alias": "second"}], "pages": 3},
        {"updates": [{"alias": "third"}], "pages": 3},
    ])
    monkeypatch.setattr(cve, "source_json", loader)
    with source_notices(cve) as notices:
        records = await cve.fedora_data(object(), "43")
    assert [row["alias"] for row in records] == ["first", "second"]
    assert loader.await_count == 2
    assert "Grenze 2 Seiten" in " ".join(notices)


async def test_fedora_keeps_only_pages_that_fit_its_memory_budget(cve, monkeypatch):
    monkeypatch.setattr(cve, "MAX_FEDORA_DATA_BYTES", 16_384, raising=False)
    loader = AsyncMock(side_effect=[
        {"updates": [{"alias": "first"}], "pages": 3},
        {"updates": [{"alias": "second", "notes": "x" * 32768}], "pages": 3},
        {"updates": [{"alias": "third"}], "pages": 3},
    ])
    monkeypatch.setattr(cve, "source_json", loader)
    with source_notices(cve) as notices:
        rows = await cve.fedora_data(object(), "43")
    assert [row["alias"] for row in rows] == ["first"]
    assert loader.await_count == 2
    assert "Grenze 16384 Bytes" in " ".join(notices)


def test_rhel_oval_only_spends_its_tree_budget_on_supported_nodes(cve, monkeypatch):
    monkeypatch.setattr(cve, "MAX_OVAL_ELEMENTS", 32, raising=False)
    irrelevant = '<linux:unsupported_test id="ignored"/>' * 64
    raw = OVAL.replace("<tests>", "<tests>" + irrelevant)
    inv = inventory(cve, "rhel", "9", "", "0:1.0-1.el9")
    with source_notices(cve) as notices:
        assert [row["cve"] for row in cve.match_rhel_oval(inv, bz2.compress(raw.encode()))] == ["CVE-2026-1001"]
    assert not notices

    with source_notices(cve) as notices:
        extra = '<linux:rpminfo_test id="extra"/>' * 64
        raw = OVAL.replace("</tests>", extra + "</tests>")
        cve.match_rhel_oval(inv, bz2.compress(raw.encode()))
    assert "Grenze 32 XML-Knoten" in " ".join(notices)


def test_rhel_oval_budgets_text_only_for_rules_it_keeps(cve, monkeypatch):
    monkeypatch.setattr(cve, "MAX_OVAL_TEXT_CHARS", 1024, raising=False)
    padding = "x" * 2048
    raw = OVAL.replace("<tests>", "<tests><unused>" + padding + "</unused>")
    inv = inventory(cve, "rhel", "9", "", "0:1.0-1.el9")
    assert [row["cve"] for row in cve.match_rhel_oval(inv, bz2.compress(raw.encode()))] == ["CVE-2026-1001"]

    raw = OVAL.replace("<metadata>", "<metadata><description>" + padding + "</description>")
    with source_notices(cve) as notices:
        assert cve.match_rhel_oval(inv, bz2.compress(raw.encode())) == []
    assert "Grenze 1024 Zeichen" in " ".join(notices)


async def test_rhel_oval_counts_missing_rules_once_in_host_result(cve, tmp_path, monkeypatch):
    definition = OVAL.split("<definitions>", 1)[1].split("</definitions>", 1)[0]
    rules = "".join(definition.replace('id="d"', f'id="rule-{i}"') for i in range(100))
    raw = OVAL.replace(definition, rules)
    monkeypatch.setattr(cve, "MAX_XML_BYTES", len(raw.split("<tests>", 1)[0].encode()))
    ctx = context(tmp_path, bz2.compress(raw.encode()))
    ctx.exec.run.return_value.stdout = (
        "@@os\nID=rhel\nVERSION_ID=9\n@@packages\n"
        "ii \tlibexample\t0:1.0-1.el9\tlibexample\t0:1.0-1.el9\tx86_64\n@@end\n"
    )
    result = await cve.check_host(ctx, "host-1")
    assert result["status"] == "error"
    assert "100 RHEL-OVAL-Prüfregeln" in result["error"]
    assert "rule-" not in result["error"]
    assert len(result["error"]) < 500


async def test_ubuntu_aggregates_index_omissions_as_a_source_gap(cve, tmp_path, monkeypatch):
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", 100)
    records = [dict(osv(), id=f"UBUNTU-CVE-2026-{1000 + i}") for i in range(20)]
    body = archive(*records)
    skipped = {}
    assert cve.match_ubuntu_osv(inventory(cve, "ubuntu", "24.04", "noble"), body, skipped) == []
    assert len(skipped) == 1 and sum(skipped.values()) == 20
    assert next(iter(skipped)).startswith("Quelle unvollständig:")
    result = await cve.check_host(ubuntu_context(tmp_path, body), "host-1")
    assert result["status"] == "error"
    assert "20 Ubuntu-Paketeinträge" in result["error"]
    assert "100 Bytes" in result["error"]
    assert len(result["error"]) < 500
