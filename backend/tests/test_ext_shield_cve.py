"""CVE-Abgleich: Distributionsversionen, Datenquellen, Cache und rein lesende Paketlisten."""

from __future__ import annotations

import asyncio
import bz2
import contextlib
import json
import os
import shutil
import subprocess
import sys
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


@pytest.mark.parametrize("boundary", ["bytes", "time", "stall"])
async def test_download_limits_keep_the_previous_file_with_age(cve, tmp_path, monkeypatch, boundary):
    good = b'{"previous":true}'
    await cve.source_bytes(ubuntu_context(tmp_path, good), cve.DEBIAN_URL)
    path = next((tmp_path / "cve-cache").iterdir())
    os.utime(path, (0, 0))
    modified = path.stat().st_mtime_ns
    failed = ubuntu_context(tmp_path, good)
    monkeypatch.setattr(cve, "MAX_SOURCE_BYTES", len(good))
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
        monkeypatch.setattr(cve, "SOURCE_DOWNLOAD_SECONDS", 1)
    failed.http.response.aiter_bytes = chunks
    with source_notices(cve) as notices:
        result = await cve.source_bytes(failed, cve.DEBIAN_URL)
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
