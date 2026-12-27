"""CVE-Abgleich für Ubuntu: Archiv lesen, Index auf der Platte, Grenzen und Rückfall auf ältere Stände."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import gzip
import io
import json
import lzma
import sys
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

EXCERPT = Path(__file__).parent / "fixtures" / "shield_cve" / "ubuntu-osv-ausschnitt-echt"
UNFIXED = [{"introduced": "0"}]
DAY = 24 * 60 * 60
TODAY = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime())


@pytest.fixture
def cve(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"))
    from nodvard_deck_ext_shield import cve

    yield cve
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


@pytest.fixture
def ubuntu(cve):
    from nodvard_deck_ext_shield import cve_ubuntu

    return cve_ubuntu


def osv(number=1001, ecosystem="Ubuntu:24.04:LTS", events=None, name="example", **fields):
    return {"id": f"UBUNTU-CVE-2026-{number}", "severity": [{"type": "Ubuntu", "score": "critical"}],
            "affected": [{"package": {"ecosystem": ecosystem, "name": name},
                          "ranges": [{"type": "ECOSYSTEM", "events": events or [{"introduced": "0"}, {"fixed": "1.0-2ubuntu1"}]}]}],
            "published": TODAY, **fields}


def archive(*records):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:xz", preset=0) as stream:
        for index, record in enumerate(records):
            name, record = record if isinstance(record, tuple) else (f"osv/cve/2026/{index}.json", record)
            raw = record if isinstance(record, bytes) else json.dumps(record).encode()
            member = tarfile.TarInfo(name)
            member.size = len(raw)
            stream.addfile(member, io.BytesIO(raw))
    return out.getvalue()


def excerpt():
    return archive(*((f"osv/{'cve/2024' if 'CVE' in path.name else 'usn'}/{path.name}", path.read_bytes())
                     for path in sorted(EXCERPT.glob("*.json"))))


def build(ubuntu, tmp_path, body, name="stand-a", **options):
    directory = tmp_path / name
    directory.mkdir()
    source = directory / "archiv.tar.xz"
    source.write_bytes(body)
    return ubuntu.build_ubuntu_index(source, directory, **options)


def packages(cve, release, *rows):
    return cve.Inventory("ubuntu", release, "noble", tuple(
        cve.Package(name, version, source, version, "amd64") for name, source, version in rows
    ))


def example(cve, version="1.0-1", release="24.04"):
    return packages(cve, release, ("libexample", "example", version))


def found(rows):
    return [row["cve"] for row in rows]


class Source:
    """Öffentliche Quelle mit ETag; zählt Abrufe und merkt sich den mitgeschickten Vergleichswert."""

    def __init__(self, body, etag='"1"'):
        self.body, self.etag = body, etag
        self.error = None
        self.requests = []

    def publish(self, body, etag):
        self.body, self.etag = body, etag

    def __call__(self, request):
        assert str(request.url) == "https://security-metadata.canonical.com/osv/osv-all.tar.xz"
        self.requests.append(request.headers.get("if-none-match"))
        if isinstance(self.error, Exception):
            raise self.error
        if self.error:
            return httpx.Response(self.error)
        headers = {"etag": self.etag} if self.etag else {}
        if self.etag and request.headers.get("if-none-match") == self.etag:
            return httpx.Response(304, headers=headers)
        return httpx.Response(200, content=self.body, headers=headers)


def server(tmp_path, source, version="1.0-1", release="24.04", package="example"):
    stdout = (f"@@os\nID=ubuntu\nVERSION_ID={release}\nVERSION_CODENAME=noble\n@@packages\n"
              f"ii \tlib{package}\t{version}\t{package}\t{version}\tamd64\n@@end\n")
    return SimpleNamespace(
        data_dir=tmp_path, http=httpx.AsyncClient(transport=httpx.MockTransport(source)),
        hosts=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id="host-1"))),
        exec=SimpleNamespace(read_access=lambda *args, **kwargs: contextlib.nullcontext(),
                             run=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=stdout, truncated=False))),
    )


def store(tmp_path):
    return tmp_path / "cve-cache" / "ubuntu-index"


def stands(ubuntu, tmp_path):
    return ubuntu._load_indexes(store(tmp_path))


def expire(ubuntu, tmp_path, days=2):
    """Lässt den aktuellen Stand altern, damit die nächste Prüfung bei der Quelle nachfragt."""
    current, _ = stands(ubuntu, tmp_path)
    older = dataclasses.replace(current, checked_at=time.time() - days * DAY, built_at=current.built_at - days * DAY)
    (older.directory / "manifest.json").write_bytes(older.manifest())
    return older


# Echte Meldungen


@pytest.mark.parametrize(("release", "rows", "expected"), [
    ("22.04", [("libc6", "glibc", "2.35-0ubuntu3.1"), ("libc-bin", "glibc", "2.35-0ubuntu3.1")],
     [("libc6", "CVE-2023-4911", "2.35-0ubuntu3.4"), ("libc-bin", "CVE-2023-4911", "2.35-0ubuntu3.4")]),
    ("22.04", [("libc6", "glibc", "2.35-0ubuntu3.4")], []),
    ("22.04", [("openssh-server", "openssh", "1:8.9p1-3ubuntu0.7")], [("openssh-server", "CVE-2024-6387", "1:8.9p1-3ubuntu0.10")]),
    ("22.04", [("openssh-server", "openssh", "1:8.9p1-3ubuntu0.10")], []),
    ("22.04", [("openssh-server", "openssh", "1:8.9p1-3ubuntu0.10+esm1")], []),
    ("22.04", [("openssh-server", "openssh", "1:8.9p1-3ubuntu0.10~rc1")], [("openssh-server", "CVE-2024-6387", "1:8.9p1-3ubuntu0.10")]),
    ("24.04", [("openssh-server", "openssh", "1:9.6p1-3ubuntu13")], [("openssh-server", "CVE-2024-6387", "1:9.6p1-3ubuntu13.3")]),
    ("22.04", [("linux-modules-5.15.0-100-generic", "linux", "5.15.0-100.110"), ("linux-libc-dev", "linux", "5.15.0-130.140")],
     [("linux-modules-5.15.0-100-generic", "CVE-2024-26921", "5.15.0-119.129")]),
    ("24.04", [("libc6", "glibc", "2.39-0ubuntu8")], []),
    ("22.04", [("bash", "bash", "5.1-6ubuntu1")], []),
])
def test_real_excerpt_reports_only_packages_older_than_the_fix(cve, ubuntu, tmp_path, release, rows, expected):
    unrated = {}
    result = ubuntu.match_ubuntu_osv(
        packages(cve, release, *rows), build(ubuntu, tmp_path, excerpt()), unrated=unrated,
    )
    assert [(row["package"], row["cve"], row["fixed_version"]) for row in result] == expected
    assert all(row["severity"] == "high" for row in result)
    assert unrated == {"no_fix": 0, "unimportant": 0, "undetermined": 0, "foreign": 0}


@pytest.mark.parametrize(("release", "source", "version"), [
    ("22.04", "ruby-rack", "2.1.4-5ubuntu1.1"), ("22.04", "linux-aws-5.19", "5.19.0-1029.30~22.04.1"),
    ("25.04", "ruby-rack", "2.2.7-1.1"),
])
def test_real_excerpt_counts_unfixed_vulnerabilities_once_per_source_package(cve, ubuntu, tmp_path, release, source, version):
    unrated = {}
    inventory = packages(cve, release, ("first", source, version), ("second", source, version))
    assert ubuntu.match_ubuntu_osv(inventory, build(ubuntu, tmp_path, excerpt()), unrated=unrated) == []
    assert unrated == {"no_fix": 1, "unimportant": 0, "undetermined": 0, "foreign": 0}


def test_real_excerpt_leaves_out_pro_bluefield_withdrawn_and_usn(ubuntu, tmp_path):
    index = build(ubuntu, tmp_path, excerpt())
    assert index.complete and index.omitted == {}
    assert set(index.releases) == {"22.04", "24.04", "25.04"}
    names = {release: [name for name, _ in ubuntu._index_rows(index, release)] for release in index.releases}
    assert names == {
        "22.04": ["glibc", "linux", "linux-aws-5.19", "openssh", "ruby-rack"],
        "24.04": ["glibc", "linux", "openssh", "ruby-rack"],
        "25.04": ["ruby-rack"],
    }


@pytest.mark.parametrize("ecosystem", [
    "Ubuntu:Pro:24.04:LTS", "Ubuntu:Pro:FIPS-updates:24.04:LTS", "Ubuntu:Pro:FIPS-preview:24.04:LTS",
    "Ubuntu:Pro:24.04:LTS:Realtime:Kernel", "Ubuntu:24.04:LTS:for:NVIDIA:BlueField", "Ubuntu:Nvidia-BlueField:24.04:LTS",
    "Ubuntu:24.04:Pro", "Debian:24.04", "Ubuntu:../24.04",
])
def test_special_ecosystems_are_not_part_of_the_release(ubuntu, tmp_path, ecosystem):
    index = build(ubuntu, tmp_path, archive(osv(1001, ecosystem), osv(1002)))
    assert index.complete
    assert [cves for _, groups in ubuntu._index_rows(index, "24.04") for *_, cves in groups] == [["CVE-2026-1002"]]


# Abgleich


def test_versions_with_and_without_lts_suffix_share_one_index(cve, ubuntu, tmp_path):
    index = build(ubuntu, tmp_path, archive(osv(1001, "Ubuntu:24.04"), osv(1002), osv(1003, "Ubuntu:22.04:LTS")))
    assert found(ubuntu.match_ubuntu_osv(example(cve), index)) == ["CVE-2026-1001", "CVE-2026-1002"]
    assert found(ubuntu.match_ubuntu_osv(example(cve, release="22.04"), index)) == ["CVE-2026-1003"]


def test_explicit_versions_outside_the_ranges_count_as_affected_without_fix(cve, ubuntu, tmp_path):
    record = osv(events=[{"introduced": "2.0-1"}, {"fixed": "2.0-2"}])
    record["affected"][0]["versions"] = ["1.0-1", "2.0-1"]
    index = build(ubuntu, tmp_path, archive(record))
    # Nur die Version, die der Bereich nicht schon abdeckt, steht zusätzlich im Index.
    assert next(ubuntu._index_rows(index, "24.04"))[1][0][1] == ["1.0-1"]
    for version, no_fix, fixes in (("1.0-1", 1, []), ("1.0-2", 0, []), ("2.0-1", 0, ["2.0-2"]), ("2.0-2", 0, [])):
        unrated = {}
        rows = ubuntu.match_ubuntu_osv(example(cve, version), index, unrated=unrated)
        assert [row["fixed_version"] for row in rows] == fixes
        assert unrated["no_fix"] == no_fix


def test_unfixed_and_reintroduced_ranges(cve, ubuntu, tmp_path):
    index = build(ubuntu, tmp_path, archive(osv(events=[{"introduced": "0"}, {"fixed": "1.0-2"}, {"introduced": "1.0-4"}])))
    for version, fixes, no_fix in (("1.0-1", ["1.0-2"], 0), ("1.0-3", [], 0), ("1.0-4", [], 1)):
        unrated = {}
        rows = ubuntu.match_ubuntu_osv(example(cve, version), index, unrated=unrated)
        assert [row["fixed_version"] for row in rows] == fixes
        assert unrated["no_fix"] == no_fix


@pytest.mark.parametrize(("events", "affected"), [
    ([{"introduced": "0"}, {"last_affected": "1.0-1"}], True), ([{"introduced": "0"}, {"last_affected": "1.0-0"}], False),
    ([{"introduced": "0"}, {"limit": "1.0-2"}], True), ([{"introduced": "0"}, {"limit": "1.0-1"}], False),
    ([{"introduced": "1:0.1"}], False),
])
def test_other_osv_boundaries(cve, ubuntu, tmp_path, events, affected):
    unrated = {}
    assert ubuntu.match_ubuntu_osv(example(cve), build(ubuntu, tmp_path, archive(osv(events=events))), unrated=unrated) == []
    assert unrated["no_fix"] == int(affected)


def test_a_reported_vulnerability_is_not_counted_as_unfixed_too(cve, ubuntu, tmp_path):
    record = osv()
    record["affected"] += osv(events=UNFIXED)["affected"]
    unrated = {}
    assert found(ubuntu.match_ubuntu_osv(example(cve), build(ubuntu, tmp_path, archive(record)), unrated=unrated)) == ["CVE-2026-1001"]
    assert unrated["no_fix"] == 0


def test_identical_inventory_entries_and_groups_are_compared_once(cve, ubuntu, tmp_path, monkeypatch):
    index = build(ubuntu, tmp_path, archive(*(osv(number) for number in range(1001, 1051))))
    inventory = example(cve)
    repeated = dataclasses.replace(inventory, packages=inventory.packages * 5)
    compare = Mock(wraps=ubuntu._osv_affected)
    monkeypatch.setattr(ubuntu, "_osv_affected", compare)
    assert len(ubuntu.match_ubuntu_osv(repeated, index)) == 50
    assert compare.call_count == 1


async def test_check_host_reports_unfixed_vulnerabilities_as_a_number(cve, tmp_path):
    body = archive(osv(events=UNFIXED), osv(1002, events=UNFIXED), osv(1003, name="other"))
    result = await cve.check_host(server(tmp_path, Source(body)), "host-1")
    assert result["status"] == "ok" and result["error"] is None
    assert result["findings"] == [] and result["counts"] == {"high": 0, "critical": 0}
    assert result["unrated"] == {"no_fix": 2, "unimportant": 0, "undetermined": 0, "foreign": 0}


async def test_check_host_lists_a_limited_number_of_findings_per_source_package(cve, tmp_path):
    body = archive(*(osv(1000 + number, severity=[{"type": "Ubuntu", "score": "low" if number < 150 else "critical"}])
                     for number in range(250)), osv(9000, name="curl"))
    context = server(tmp_path, Source(body))
    context.exec.run.return_value.stdout = (
        "@@os\nID=ubuntu\nVERSION_ID=24.04\nVERSION_CODENAME=noble\n@@packages\n"
        + "".join(f"ii \t{name}\t1.0-1\t{source}\t1.0-1\tamd64\n"
                  for name, source in (("libexample", "example"), ("example-tools", "example"), ("curl", "curl")))
        + "@@end\n"
    )
    result = await cve.check_host(context, "host-1")
    listed = [row for row in result["findings"] if row["package"] != "curl"]
    assert len(listed) == 100 and {row["severity"] for row in listed} == {"critical"}
    assert [row["cve"] for row in result["findings"] if row["package"] == "curl"] == ["CVE-2026-9000"]
    assert result["truncated"] == [{"source": "example", "packages": ["example-tools", "libexample"], "count": 400}]
    assert result["counts"] == {"high": 0, "critical": 201}
    assert result["status"] == "ok" and result["error"] is None


@pytest.mark.parametrize(("number", "truncated"), [
    (100, []), (101, [{"source": "example", "packages": ["libexample"], "count": 1}]),
])
async def test_findings_are_only_shortened_above_the_limit(cve, tmp_path, number, truncated):
    body = archive(*(osv(1000 + index) for index in range(number)))
    result = await cve.check_host(server(tmp_path, Source(body)), "host-1")
    assert len(result["findings"]) == 100 and result["truncated"] == truncated
    assert result["counts"]["critical"] == number


async def test_host_check_sends_no_package_data(cve, tmp_path):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, content=archive(osv()))

    assert found((await cve.check_host(server(tmp_path, respond), "host-1"))["findings"]) == ["CVE-2026-1001"]
    assert len(requests) == 1 and not requests[0].content
    assert "example" not in str(requests[0].headers) + str(requests[0].url)


# Ausgelaufene Ubuntu-Versionen


@pytest.mark.parametrize(("release", "supported"), [
    ("14.04", False), ("16.04", False), ("18.04", False), ("20.04", False), ("22.04", True), ("24.04", True),
    ("25.04", False), ("25.10", False),
])
async def test_release_without_recent_fixes_is_unsupported(cve, tmp_path, release, supported):
    # Neue CVEs der letzten 90 Tage im echten Archiv vom 22.12.2026, in Hundert: alle und davon ohne Ubuntu Pro behoben.
    counts = {"14.04": (4, 0), "16.04": (68, 0), "18.04": (74, 0), "20.04": (77, 0), "22.04": (90, 18), "24.04": (95, 34),
              "25.10": (1, 0)}
    today = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime())
    records = [osv(8000, "Ubuntu:25.04", published="2025-05-08T20:15:00Z")]
    for version, (total, fixed) in counts.items():
        ecosystem = f"Ubuntu:{version}" if version == "25.10" else f"Ubuntu:{version}:LTS"
        # Korrekturen aus der Zeit der Unterstützung stehen weiter im Archiv.
        records.append(osv(8001, ecosystem, published="2024-01-08T20:15:00Z"))
        records += [osv(5000 + number, ecosystem, None if number < fixed else UNFIXED, published=today) for number in range(total)]
    # Seit dem Ende der Unterstützung stehen neue Korrekturen nur unter Ubuntu Pro.
    records += [osv(9000 + number, "Ubuntu:Pro:20.04:LTS", published=today) for number in range(50)]
    result = await cve.check_host(server(tmp_path, Source(archive(*records)), version="1.0-2ubuntu1", release=release), "host-1")
    if supported:
        assert result["status"] == "ok" and result["error"] is None
        assert result["findings"] == [] and result["unrated"]["no_fix"] == counts[release][0] - counts[release][1]
    else:
        assert result["status"] == "unsupported"
        assert result["findings"] == [] and result["unrated"] is None
        assert f"Ubuntu {release}" in result["error"] and "Ubuntu-Pro-Daten wertet Shield nicht aus" in result["error"]
        assert "nicht bewerten" in result["error"] and "auf eine Ubuntu-Version wechseln" in result["error"]


async def test_new_kernel_vulnerabilities_without_a_fix_do_not_keep_a_release_supported(cve, tmp_path):
    today = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime())
    records = [osv(5000 + number, "Ubuntu:20.04:LTS", UNFIXED, "linux", published=today) for number in range(50)]
    records += [osv(6000, "Ubuntu:20.04:LTS", published="2024-01-08T20:15:00Z"), osv(6001, published=today)]
    source = Source(archive(*records))
    result = await cve.check_host(server(tmp_path, source, release="20.04"), "host-1")
    assert result["status"] == "unsupported" and result["findings"] == []
    assert found((await cve.check_host(server(tmp_path, source), "host-2"))["findings"]) == ["CVE-2026-6001"]


@pytest.mark.parametrize("reason", ["no-fixes", "unchanged"])
async def test_archive_without_new_fixes_gives_no_all_clear(cve, ubuntu, tmp_path, reason):
    source = Source(archive(osv(published="2024-01-08T20:15:00Z" if reason == "no-fixes" else TODAY)))
    fixed = server(tmp_path, source, version="1.0-2ubuntu1")
    result = await cve.check_host(fixed, "host-1")
    if reason == "unchanged":
        assert result["status"] == "ok" and result["error"] is None
        expire(ubuntu, tmp_path, days=91)
        result = await cve.check_host(fixed, "host-1")
        assert source.requests == [None, '"1"']
    assert result["status"] == "error" and result["findings"] == []
    assert "seit 90 Tagen keine neuen Korrekturen" in result["error"]
    result = await cve.check_host(server(tmp_path, source), "host-2")
    assert result["status"] == "ok" and found(result["findings"]) == ["CVE-2026-1001"]
    assert "seit 90 Tagen keine neuen Korrekturen" in result["error"]


async def test_release_missing_from_the_archive_is_unsupported_without_a_second_download(cve, tmp_path):
    source = Source(archive(osv()))
    missing = await cve.check_host(server(tmp_path, source, release="22.04"), "host-1")
    assert missing["status"] == "unsupported" and "keine Daten" in missing["error"]
    assert "nicht bewerten" in missing["error"] and "auf eine neuere wechseln" in missing["error"]
    assert (await cve.check_host(server(tmp_path, source), "host-2"))["status"] == "ok"
    assert len(source.requests) == 1


# Ungültige und übergroße Meldungen


@pytest.mark.parametrize("bad", [b"{!affected! : []}", b'{"id":"\xff"}', b"[]", b'{"id": 12}'])
async def test_bad_member_is_skipped_and_counted_for_every_server(cve, tmp_path, bad):
    source = Source(archive(osv(), bad, osv(1002)))
    for _ in range(2):
        result = await cve.check_host(server(tmp_path, source), "host-1")
        assert result["status"] == "ok"
        assert found(result["findings"]) == ["CVE-2026-1001", "CVE-2026-1002"]
        assert result["error"].startswith("1 Meldung aus dem Ubuntu-Archiv übersprungen.")
    assert len(source.requests) == 1


async def test_skip_reasons_are_counted_separately(cve, tmp_path):
    body = archive(b"[]", osv(events=[{"fixed": "keine-version"}]), b"[]", osv())
    result = await cve.check_host(server(tmp_path, Source(body)), "host-1")
    assert result["error"].startswith("3 Meldungen aus dem Ubuntu-Archiv übersprungen.")
    assert "1 × Das Ubuntu-CVE-Archiv enthält eine ungültige Versionsgrenze." in result["error"]
    assert "2 × Ungültiges JSON oder Meldungsformat." in result["error"]


async def test_archive_with_only_bad_members_is_a_failed_check(cve, tmp_path):
    result = await cve.check_host(server(tmp_path, Source(archive(b"{!affected! : []}", b"[]"))), "host-1")
    assert result["status"] == "error" and result["findings"] == []
    assert "keine auswertbaren Pakete" in result["error"]
    assert "2 × Ungültiges JSON oder Meldungsformat." in result["error"]


def invalid(**affected):
    record = osv()
    record["affected"][0].update(affected)
    return record


@pytest.mark.parametrize(("record", "reason"), [
    (dict(osv(), affected={}), "Meldungsformat"),
    (invalid(ranges={}), "Versionsbereiche"),
    (osv(events={"introduced": "0"}), "Versionsereignisse"),
    (osv(events=[{"introduced": "0"}, {"unknown": "1.0-2"}]), "unbekannte Versionsgrenze"),
    (osv(events=[{"introduced": "0"}, {"fixed": "1.0-2"}, {"introduced": "1.2:3.0"}]), "ungültige Versionsgrenze"),
    (invalid(versions=None), "Versionsliste"), (invalid(versions="1.0-1"), "Versionsliste"),
    (invalid(versions=["1.0-1", 1]), "Versionsliste"), (invalid(versions=["1.2:3.0"]), "Versionsliste"),
    (invalid(versions=["1:abc"]), "Versionsliste"), (invalid(versions=["1.0-"]), "Versionsliste"),
    (dict(osv(), withdrawn=True), "Rückzugszeitpunkt"), (dict(osv(), withdrawn=None), "Rückzugszeitpunkt"),
    (dict(osv(), withdrawn="2026-02-30T00:00:00Z"), "Rückzugszeitpunkt"), (dict(osv(), withdrawn="2026-01-01"), "Rückzugszeitpunkt"),
])
def test_invalid_advisory_is_left_out_as_a_whole(cve, ubuntu, tmp_path, record, reason):
    # Der gültige erste Teil der Meldung darf nicht im Index bleiben.
    if isinstance(record["affected"], list):
        record["affected"] = osv()["affected"] * 3 + record["affected"]
    index = build(ubuntu, tmp_path, archive(osv(1002), record, osv(1003)))
    skipped = {}
    assert found(ubuntu.match_ubuntu_osv(example(cve), index, skipped=skipped)) == ["CVE-2026-1002", "CVE-2026-1003"]
    assert not index.complete and index.omitted_cves == ["CVE-2026-1001"]
    assert sum(skipped.values()) == 1 and reason in next(iter(skipped))


def test_deeply_nested_json_is_left_out(ubuntu, tmp_path):
    index = build(ubuntu, tmp_path, archive(osv(), b'{"id":"UBUNTU-CVE-2026-1002","details":' + b"[" * 200_000 + b"]" * 200_000 + b"}"))
    assert index.omitted_cves == ["CVE-2026-1002"]


@pytest.mark.parametrize(("extra", "omitted"), [(0, []), (1, ["CVE-2026-1001"])])
def test_cve_file_at_and_above_the_size_limit(cve, ubuntu, tmp_path, extra, omitted):
    raw = json.dumps(osv()).encode()
    size = ubuntu.MAX_UBUNTU_MEMBER + extra
    index = build(ubuntu, tmp_path, archive(raw + b" " * (size - len(raw)), osv(1002)))
    assert index.omitted_cves == omitted
    assert found(ubuntu.match_ubuntu_osv(example(cve), index)) == (["CVE-2026-1002"] if extra else ["CVE-2026-1001", "CVE-2026-1002"])
    if extra:
        assert f"{size} Bytes, Grenze {ubuntu.MAX_UBUNTU_MEMBER} Bytes" in next(iter(index.omitted))


@pytest.mark.parametrize("member", [
    ("osv/usn/USN-1234-1.json", {"id": "USN-1234-1", "details": "x" * 4096}),
    ("osv/usn/USN-1234-1.json", {"details": "x" * 100_000, "id": "USN-1234-1"}),
    ("osv/lsn/LSN-0071-1.json", b"kein JSON" + b"x" * 4096),
    ("readme.txt", b"x" * 4096),
])
def test_files_without_cve_never_make_the_result_incomplete(cve, ubuntu, tmp_path, monkeypatch, member):
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_MEMBER", 1024)
    index = build(ubuntu, tmp_path, archive(osv(), member, osv(1002)))
    assert index.complete
    assert len(ubuntu.match_ubuntu_osv(example(cve), index)) == 2


def test_id_after_the_file_head_is_still_read(cve, ubuntu, tmp_path):
    record = {"details": "x" * (ubuntu._HEAD_BYTES + 1) + '"\\ü', **osv()}
    index = build(ubuntu, tmp_path, archive(record))
    assert index.complete
    assert found(ubuntu.match_ubuntu_osv(example(cve), index)) == ["CVE-2026-1001"]


@pytest.mark.parametrize(("head", "expected"), [
    (b'{"id":"UBUNTU-CVE-2026-1"', "UBUNTU-CVE-2026-1"), (b'\n { "a" : [1, {"id": "x"}] , "id" : "USN-1" ', "USN-1"),
    (b'{"a":{"id":"x"}}', None), (b'{"a":"abgeschn', None), (b"[]", None), (b"", None), (b'{"id" 1}', None), (b'{"id":7}', 7),
    (b'{"id":"\xff"}', None), ('{"id":"USN-1","details":"ü'.encode()[:-1], "USN-1"),
])
def test_leading_id_reads_only_the_top_level(ubuntu, head, expected):
    assert ubuntu._leading_id(head) == expected


@pytest.mark.parametrize("withdrawn_first", [False, True])
async def test_withdrawn_advisory_ignores_its_other_fields(cve, tmp_path, withdrawn_first):
    key = {"withdrawn": "2026-12-01T00:00:00Z"}
    record = invalid(versions=["ungültig"])
    record = {**key, **record} if withdrawn_first else {**record, **key}
    result = await cve.check_host(server(tmp_path, Source(archive(record, osv(1002)))), "host-1")
    assert found(result["findings"]) == ["CVE-2026-1002"]
    assert result["error"] is None


def test_too_many_omissions_reject_the_archive(cve, ubuntu, tmp_path, monkeypatch):
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_OMITTED", 2)
    assert sum(build(ubuntu, tmp_path, archive(osv(), b"[]", b"[]")).omitted.values()) == 2
    with pytest.raises(cve.SourceLimitError, match="erreicht 3 Meldungen, Grenze 2 Meldungen"):
        build(ubuntu, tmp_path, archive(osv(), b"[]", b"[]", b"[]"), "stand-b")


# Grenzen des ganzen Archivs


@pytest.mark.parametrize("kind", [tarfile.REGTYPE, tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_SPARSE])
def test_rejects_huge_members_before_reading(cve, ubuntu, tmp_path, kind):
    member = tarfile.TarInfo("huge.json")
    member.size = ubuntu.MAX_UBUNTU_TAR + 1 if kind == tarfile.REGTYPE else 128 * 1024 * 1024
    member.type = kind
    body = lzma.compress(member.tobuf(format=tarfile.GNU_FORMAT) + b"\0" * 1024)
    limit = str(member.size) if kind == tarfile.REGTYPE else "beschädigt oder unvollständig"
    with pytest.raises(cve.SourceError, match=limit):
        build(ubuntu, tmp_path, body)


@pytest.mark.parametrize("kind", [tarfile.REGTYPE, tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_SPARSE])
def test_skips_large_tar_headers_and_keeps_surrounding_findings(cve, ubuntu, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_MEMBER", 512)
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:xz", format=tarfile.GNU_FORMAT) as stream:
        for name, content, member_kind in (
            ("cve/first.json", json.dumps(osv()).encode(), tarfile.REGTYPE),
            ("cve/large.json" if kind == tarfile.REGTYPE else "metadata", b"x" * 513, kind),
            ("cve/last.json", json.dumps(osv(1002)).encode(), tarfile.REGTYPE),
        ):
            member = tarfile.TarInfo(name)
            member.type = member_kind
            member.size = len(content)
            stream.addfile(member, io.BytesIO(content))
    index = build(ubuntu, tmp_path, out.getvalue())
    assert found(ubuntu.match_ubuntu_osv(example(cve), index)) == ["CVE-2026-1001", "CVE-2026-1002"]
    assert sum(index.omitted.values()) == 1
    assert "513 Bytes, Grenze 512 Bytes" in next(iter(index.omitted))


@pytest.mark.parametrize("damage", ["truncated", "checksum", "tar", "trailing", "padding"])
def test_damaged_archive_is_rejected(cve, ubuntu, tmp_path, damage):
    body = archive(osv())
    if damage == "truncated":
        body = body[:-12]
    elif damage == "checksum":
        damaged = bytearray(body)
        damaged[-24] ^= 1
        body = bytes(damaged)
    elif damage == "tar":
        raw = lzma.decompress(body)
        body = lzma.compress(raw[:512 + ((len(json.dumps(osv()).encode()) + 511) // 512) * 512])
    else:
        body += b"rest" if damage == "trailing" else b"\0" * 3
    with pytest.raises(cve.SourceError, match="beschädigt oder unvollständig"):
        build(ubuntu, tmp_path, body)
    assert not (tmp_path / "stand-a" / "manifest.json").exists()


def test_skipped_members_do_not_hide_archive_damage(cve, ubuntu, tmp_path, monkeypatch):
    record = osv(details="x" * 1024)
    raw = lzma.decompress(archive(record, b"broken"))
    end = 512 + ((len(json.dumps(record).encode()) + 511) // 512) * 512
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_MEMBER", 512)
    with pytest.raises(cve.SourceError, match="beschädigt oder unvollständig"):
        build(ubuntu, tmp_path, lzma.compress(raw[:end + 514]))


def test_tar_padding_counts_towards_the_expanded_limit(cve, ubuntu, tmp_path, monkeypatch):
    body = archive(osv())
    size = len(lzma.decompress(body))
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_TAR", size)
    assert build(ubuntu, tmp_path, body).complete
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_TAR", size - 1)
    with pytest.raises(cve.SourceLimitError, match=f"erreicht {size} Bytes, Grenze {size - 1} Bytes"):
        build(ubuntu, tmp_path, body, "stand-b")


def test_reads_an_archive_of_more_than_4_gib(cve, ubuntu, tmp_path):
    class Zeros:
        def read(self, size):
            return b"\0" * size

    path = tmp_path / "archiv.tar.xz"
    raw = json.dumps(osv()).encode()
    with lzma.open(path, "wb", preset=0) as compressed, tarfile.open(fileobj=compressed, mode="w|") as stream:
        for index in range(257):
            member = tarfile.TarInfo(f"padding/{index}.txt")
            member.size = 16 * 1024 * 1024
            stream.addfile(member, Zeros())
        member = tarfile.TarInfo("osv/cve/2026/example.json")
        member.size = len(raw)
        stream.addfile(member, io.BytesIO(raw))
    assert found(ubuntu.match_ubuntu_osv(example(cve), ubuntu.build_ubuntu_index(path, tmp_path))) == ["CVE-2026-1001"]


@pytest.mark.parametrize("grow", ["name", "group", "cve", "versions"])
def test_index_limit_counts_every_part_of_the_file(cve, ubuntu, tmp_path, monkeypatch, grow):
    more = {
        "name": osv(1002, name="other"), "group": osv(1002, events=UNFIXED), "cve": osv(1002),
        "versions": osv(1002, events=[{"introduced": "2.0-1"}]),
    }[grow]
    if grow == "versions":
        more["affected"][0]["versions"] = [f"1.0-{revision}" for revision in range(100)]
    index = build(ubuntu, tmp_path, archive(osv(), more))
    size = len(gzip.decompress(index.file("24.04").read_bytes()))
    # Die laufende Zählung liegt wegen der Trennzeichen höchstens wenige Bytes über der geschriebenen Größe.
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_INDEX", size + 8)
    assert build(ubuntu, tmp_path, archive(osv(), more), "stand-b").complete
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_INDEX", size - 1)
    with pytest.raises(cve.SourceLimitError, match="Ubuntu-Index 24.04.*Grenze"):
        build(ubuntu, tmp_path, archive(osv(), more), "stand-c")


def test_index_limit_applies_to_all_releases_together(cve, ubuntu, tmp_path, monkeypatch):
    body = archive(osv(), osv(1002, "Ubuntu:22.04:LTS"))
    index = build(ubuntu, tmp_path, body)
    size = sum(len(gzip.decompress(index.file(release).read_bytes())) for release in index.releases)
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_INDEX_TOTAL", size + 16)
    assert build(ubuntu, tmp_path, body, "stand-b").complete
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_INDEX_TOTAL", size - 1)
    with pytest.raises(cve.SourceLimitError, match="Ubuntu-Index aller Versionen.*Grenze"):
        build(ubuntu, tmp_path, body, "stand-c")


def test_unused_fields_do_not_reach_the_index(ubuntu, tmp_path):
    record = osv(details="x" * 2048, references=[{"url": "https://example.org"}] * 100)
    record["affected"][0]["package"]["purl"] = "pkg:deb/ubuntu/example?" + "x" * 2048
    record["affected"][0]["ecosystem_specific"] = {"binaries": [{"binary_name": "x" * 2048}]}
    index = build(ubuntu, tmp_path, archive(record))
    assert json.loads(gzip.decompress(index.file("24.04").read_bytes())) == [
        "example", [[[[["introduced", "0"], ["fixed", "1.0-2ubuntu1"]]], [], "critical", ["CVE-2026-1001"]]],
    ]


def test_entry_limit(cve, ubuntu, tmp_path, monkeypatch):
    record = osv()
    record["affected"] *= 3
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_ENTRIES", 3)
    assert build(ubuntu, tmp_path, archive(record)).complete
    with pytest.raises(cve.SourceLimitError, match="erreicht 4 Einträge, Grenze 3 Einträge"):
        build(ubuntu, tmp_path, archive(record, osv(1002)), "stand-b")


@pytest.mark.parametrize(("seconds", "expired"), [(3599, False), (3601, True)])
def test_reading_may_take_one_hour(cve, ubuntu, tmp_path, monkeypatch, seconds, expired):
    clock = [0]
    monkeypatch.setattr(ubuntu, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    read = ubuntu._read_member

    def slow_read(*args):
        read(*args)
        clock[0] = seconds

    monkeypatch.setattr(ubuntu, "_read_member", slow_read)
    if expired:
        with pytest.raises(cve.SourceLimitError, match="Ubuntu-Archivzeit: erreicht 3601 Sekunden, Grenze 3600 Sekunden"):
            build(ubuntu, tmp_path, archive(osv(), osv(1002)))
    else:
        assert build(ubuntu, tmp_path, archive(osv(), osv(1002))).complete


def test_xz_dictionary_is_bounded(cve, ubuntu, tmp_path, monkeypatch):
    def oversized_dictionary(*args, **kwargs):
        assert kwargs["memlimit"] == 128 * 1024 * 1024
        raise lzma.LZMAError("Memory usage limit exceeded")

    body = archive(osv())
    monkeypatch.setattr(ubuntu.lzma, "LZMADecompressor", oversized_dictionary)
    with pytest.raises(cve.SourceError, match="Komprimierung.*Arbeitsspeicher.*128 MiB"):
        build(ubuntu, tmp_path, body)


async def test_cancelled_check_stops_the_reading_thread(ubuntu, tmp_path, monkeypatch):
    started, stopped = threading.Event(), threading.Event()

    def wait_for_stop(archive, directory, etag, stop):
        started.set()
        assert stop.wait(5)
        stopped.set()

    monkeypatch.setattr(ubuntu, "build_ubuntu_index", wait_for_stop)
    task = asyncio.create_task(ubuntu._build(tmp_path / "archiv.tar.xz", tmp_path, None))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(stopped.wait, 5)


def test_stop_signal_ends_reading(cve, ubuntu, tmp_path):
    stop = threading.Event()
    stop.set()
    with pytest.raises(cve.SourceError, match="abgebrochen"):
        build(ubuntu, tmp_path, archive(osv()), stop=stop)


# Download


class Body(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    async def aclose(self):
        self.closed = True


async def test_large_download_is_streamed_to_disk_and_removed_after_reading(cve, ubuntu, tmp_path, monkeypatch):
    body = archive(osv())
    padding = 128 * 1024 * 1024 + (-len(body)) % 4
    stream = Body([body, *[b"\0" * 1024 * 1024] * 128, b"\0" * (padding % (1024 * 1024))])
    sizes = []
    read = ubuntu.build_ubuntu_index

    def measure(path, *args):
        sizes.append(path.stat().st_size)
        return read(path, *args)

    monkeypatch.setattr(ubuntu, "build_ubuntu_index", measure)
    result = await cve.check_host(server(tmp_path, lambda request: httpx.Response(200, stream=stream)), "host-1")
    assert result["error"] is None and found(result["findings"]) == ["CVE-2026-1001"]
    assert sizes == [len(body) + padding] and stream.closed
    assert not list(store(tmp_path).rglob("*.xz"))


async def test_download_limit_stops_a_response_of_unknown_length(cve, ubuntu, tmp_path, monkeypatch):
    monkeypatch.setattr(ubuntu, "MAX_UBUNTU_DOWNLOAD", 100)

    def chunks():
        yield b"a" * 64 * 1024
        pytest.fail("Der Rest der Antwort darf nicht gelesen werden.")

    stream = Body(chunks())
    result = await cve.check_host(server(tmp_path, lambda request: httpx.Response(200, stream=stream)), "host-1")
    assert result["status"] == "error"
    assert "Ubuntu-Download: erreicht 65536 Bytes, Grenze 100 Bytes" in result["error"]
    assert stream.closed and list(store(tmp_path).iterdir()) == []


@pytest.mark.parametrize("error", [ConnectionError("private"), TimeoutError(), httpx.ReadTimeout("private"), httpx.ReadError("private")])
async def test_interrupted_download_is_removed(cve, tmp_path, error):
    stream = Body([b"partial", error])
    result = await cve.check_host(server(tmp_path, lambda request: httpx.Response(200, stream=stream)), "host-1")
    assert result["status"] == "error"
    assert "Internetverbindung" in result["error"] and "erneut" in result["error"]
    assert "private" not in result["error"] and "Grenze" not in result["error"]
    assert stream.closed and list(store(tmp_path).iterdir()) == []


@pytest.mark.parametrize(("status", "text"), [(200, "leer"), (302, "HTTP 302"), (304, "HTTP 304"), (503, "HTTP 503")])
async def test_empty_or_failed_response_has_a_next_step(cve, tmp_path, status, text):
    result = await cve.check_host(server(tmp_path, lambda request: httpx.Response(status)), "host-1")
    assert result["status"] == "error" and text in result["error"] and "erneut" in result["error"]


async def test_download_has_a_total_deadline(cve, ubuntu, tmp_path, monkeypatch):
    clock = [0]
    monkeypatch.setattr(ubuntu, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))

    def chunks(step):
        body = archive(osv())
        for offset in range(0, len(body), 100):
            clock[0] += step
            yield body[offset:offset + 100]

    count = -(-len(archive(osv())) // 100)
    for seconds, expected in ((ubuntu.UBUNTU_DOWNLOAD_SECONDS - 1, "ok"), (ubuntu.UBUNTU_DOWNLOAD_SECONDS + 1, "error")):
        directory = tmp_path / expected
        stream = Body(chunks(seconds / count))
        result = await cve.check_host(server(directory, lambda request, stream=stream: httpx.Response(200, stream=stream)), "host-1")
        assert result["status"] == expected
    assert "Ubuntu-Downloadzeit" in result["error"]


async def test_unwritable_data_folder_has_a_next_step(cve, tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(Path, "mkdir", denied)
    result = await cve.check_host(server(tmp_path, Source(archive(osv()))), "host-1")
    assert result["status"] == "error" and "Speicherplatz und Schreibrechte" in result["error"]


# Stände auf der Platte


async def test_index_survives_a_restart_without_network(cve, ubuntu, tmp_path):
    await cve.check_host(server(tmp_path, Source(archive(osv()))), "host-1")
    ubuntu._FAILURES.clear()
    cve._LOCKS.clear()
    offline = Source(b"")
    offline.error = httpx.ConnectError("offline")
    result = await cve.check_host(server(tmp_path, offline), "host-1")
    assert found(result["findings"]) == ["CVE-2026-1001"] and result["error"] is None
    assert offline.requests == []


async def test_unchanged_archive_is_confirmed_without_reading_it_again(cve, ubuntu, tmp_path, monkeypatch):
    source = Source(archive(osv()))
    await cve.check_host(server(tmp_path, source), "host-1")
    older = expire(ubuntu, tmp_path)
    monkeypatch.setattr(ubuntu, "build_ubuntu_index", Mock(side_effect=AssertionError))
    for _ in range(2):
        result = await cve.check_host(server(tmp_path, source), "host-1")
        assert found(result["findings"]) == ["CVE-2026-1001"] and result["error"] is None
    assert source.requests == [None, '"1"']
    current, good = stands(ubuntu, tmp_path)
    assert current.directory == older.directory and good is None
    assert current.built_at == older.built_at
    assert time.time() - current.checked_at < 60
    assert [path.name for path in store(tmp_path).iterdir() if path.is_dir()] == [current.directory.name]


async def test_new_archive_replaces_the_index_and_keeps_the_previous_one(cve, ubuntu, tmp_path):
    source = Source(archive(osv()))
    previous = []
    for number in range(1001, 1005):
        source.publish(archive(osv(number)), f'"{number}"')
        result = await cve.check_host(server(tmp_path, source), "host-1")
        assert found(result["findings"]) == [f"CVE-2026-{number}"] and result["error"] is None
        previous.append(expire(ubuntu, tmp_path).directory)
    assert {path for path in store(tmp_path).iterdir() if path.is_dir()} == set(previous[-2:])
    assert [index.directory for index in stands(ubuntu, tmp_path)] == [previous[-1], previous[-2]]


@pytest.mark.parametrize("etag", [None, "ohne-Anfuehrungszeichen", '"' + "x" * 300 + '"'])
async def test_missing_or_unusable_etag_leads_to_a_full_download(cve, ubuntu, tmp_path, etag):
    source = Source(archive(osv()), etag)
    for _ in range(2):
        assert (await cve.check_host(server(tmp_path, source), "host-1"))["error"] is None
        expire(ubuntu, tmp_path)
    assert source.requests == [None, None]


async def test_incomplete_index_is_rebuilt_although_the_etag_is_unchanged(cve, ubuntu, tmp_path):
    source = Source(archive(osv(), b"[]"))
    await cve.check_host(server(tmp_path, source), "host-1")
    first = expire(ubuntu, tmp_path)
    assert not first.complete and first.etag == '"1"'
    await cve.check_host(server(tmp_path, source), "host-1")
    assert source.requests == [None, None]
    current, good = stands(ubuntu, tmp_path)
    assert current.directory != first.directory and good is None


@pytest.mark.parametrize("change", ["format", "limits", "manifest"])
async def test_index_of_another_deck_version_is_rebuilt_without_etag(cve, ubuntu, tmp_path, monkeypatch, change):
    source = Source(archive(osv()))
    await cve.check_host(server(tmp_path, source), "host-1")
    first, _ = stands(ubuntu, tmp_path)
    if change == "format":
        monkeypatch.setattr(ubuntu, "INDEX_FORMAT", ubuntu.INDEX_FORMAT + 1)
    elif change == "limits":
        monkeypatch.setattr(ubuntu, "MAX_UBUNTU_MEMBER", ubuntu.MAX_UBUNTU_MEMBER * 2)
    else:
        (first.directory / "manifest.json").write_bytes(b'{"format":1}')
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert found(result["findings"]) == ["CVE-2026-1001"] and result["error"] is None
    assert source.requests == [None, None]
    assert stands(ubuntu, tmp_path)[0].directory != first.directory


def damage(index, kind, release="24.04"):
    path = index.file(release)
    body = path.read_bytes()
    if kind == "missing":
        path.unlink()
    elif kind == "truncated":
        path.write_bytes(body[:-8])
    else:
        path.write_bytes(body[:20] + bytes([body[20] ^ 1]) + body[21:])


@pytest.mark.parametrize("kind", ["missing", "truncated", "changed"])
@pytest.mark.parametrize("stale", [False, True])
async def test_damaged_index_is_rebuilt_during_the_same_check(cve, ubuntu, tmp_path, kind, stale):
    source = Source(archive(osv()))
    await cve.check_host(server(tmp_path, source), "host-1")
    damage(expire(ubuntu, tmp_path) if stale else stands(ubuntu, tmp_path)[0], kind)
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert found(result["findings"]) == ["CVE-2026-1001"]
    assert result["error"] is None
    assert source.requests == [None, None]


async def test_damaged_index_without_network_uses_the_previous_one(cve, ubuntu, tmp_path):
    source = Source(archive(osv()))
    await cve.check_host(server(tmp_path, source), "host-1")
    expire(ubuntu, tmp_path)
    source.publish(archive(osv(), osv(1002)), '"2"')
    await cve.check_host(server(tmp_path, source), "host-1")
    damage(stands(ubuntu, tmp_path)[0], "changed")
    source.error = httpx.ConnectError("offline")
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert result["status"] == "ok" and found(result["findings"]) == ["CVE-2026-1001"]
    assert "letzter geprüfter Stand vor" in result["error"] and "Quelle unvollständig" in result["error"]


@pytest.mark.parametrize("field", [
    {"checked_at": "gestern"}, {"built_at": None}, {"etag": 7}, {"complete": "ja"}, {"limits": []}, {"omitted": []},
    {"omitted": {"Grund": "1"}}, {"omitted_cves": 3}, {"omitted_cves": [3]}, {"releases": {}}, {"releases": []}, {"recent": "1"},
])
async def test_manifest_with_wrong_types_is_rebuilt(cve, ubuntu, tmp_path, field):
    source = Source(archive(osv()))
    await cve.check_host(server(tmp_path, source), "host-1")
    first, _ = stands(ubuntu, tmp_path)
    fields = json.loads(first.manifest())
    if "recent" in field:
        fields["releases"]["24.04"].update(field)
    else:
        fields.update(field)
    (first.directory / "manifest.json").write_text(json.dumps(fields))
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert found(result["findings"]) == ["CVE-2026-1001"] and result["error"] is None
    assert source.requests == [None, None]


async def test_damaged_index_does_not_replace_the_last_intact_one(cve, ubuntu, tmp_path):
    source = Source(archive(osv()))
    await cve.check_host(server(tmp_path, source), "host-1")
    intact = expire(ubuntu, tmp_path, days=4)
    source.publish(archive(osv(), osv(1002)), '"2"')
    await cve.check_host(server(tmp_path, source), "host-1")
    damage(expire(ubuntu, tmp_path), "changed")
    source.publish(archive(osv(events=[{"fixed": "ungültig"}]), osv(1003)), '"3"')
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert found(result["findings"]) == ["CVE-2026-1001", "CVE-2026-1003"]
    assert stands(ubuntu, tmp_path)[1].directory == intact.directory


async def test_failed_publication_leaves_the_reference_untouched(cve, ubuntu, tmp_path, monkeypatch):
    source = Source(archive(osv()))
    await cve.check_host(server(tmp_path, source), "host-1")
    first = expire(ubuntu, tmp_path)
    reference = (store(tmp_path) / "current.json").read_bytes()
    source.publish(archive(osv(1002)), '"2"')

    async def full_disk(*args):
        raise OSError

    monkeypatch.setattr(ubuntu, "_store_source_file", full_disk)
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert found(result["findings"]) == ["CVE-2026-1001"]
    assert "Speicherplatz" in result["error"]
    assert (store(tmp_path) / "current.json").read_bytes() == reference
    assert [path for path in store(tmp_path).iterdir() if path.is_dir()] == [first.directory]


async def test_archives_and_backups_of_earlier_versions_are_removed(cve, ubuntu, tmp_path):
    cache = tmp_path / "cve-cache"
    cache.mkdir()
    old = cve._source_path(cache, ubuntu.UBUNTU_OSV_URL)
    for name in (old.name, f"{old.name}.good", f"{old.name}.24.04.good", f"{old.name}.tmp", "andere-quelle"):
        (cache / name).write_bytes(b"x")
    assert (await cve.check_host(server(tmp_path, Source(archive(osv()))), "host-1"))["status"] == "ok"
    assert {path.name for path in cache.iterdir()} == {"ubuntu-index", "andere-quelle"}


@pytest.mark.parametrize("existing", [False, True])
async def test_leftovers_of_a_killed_build_are_removed_even_if_the_next_one_fails(cve, ubuntu, tmp_path, existing):
    source = Source(archive(osv()))
    kept = set()
    if existing:
        for number in (1001, 1002):
            source.publish(archive(osv(number)), f'"{number}"')
            await cve.check_host(server(tmp_path, source), "host-1")
            kept.add(expire(ubuntu, tmp_path).directory)
    leftover = store(tmp_path) / "stand-abbruch"
    leftover.mkdir(parents=True)
    (leftover / "archiv.tar.xz").write_bytes(b"x")
    source.error = httpx.ConnectError("offline")
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert result["status"] == ("ok" if existing else "error")
    assert {path for path in store(tmp_path).iterdir() if path.is_dir()} == kept


async def test_index_in_use_is_deleted_only_after_the_match(cve, ubuntu, tmp_path, monkeypatch):
    source = Source(archive(osv()))
    matching, resume = threading.Event(), threading.Event()
    rows = ubuntu._index_rows

    def wait_before_reading(index, release, names=None):
        if release == "24.04" and not matching.is_set():
            matching.set()
            assert resume.wait(5)
        yield from rows(index, release, names)

    source.publish(archive(osv(), osv(ecosystem="Ubuntu:22.04:LTS")), '"1"')
    monkeypatch.setattr(ubuntu, "_index_rows", wait_before_reading)
    slow = asyncio.create_task(cve.check_host(server(tmp_path, source), "host-1"))
    try:
        assert await asyncio.to_thread(matching.wait, 5)
        first = stands(ubuntu, tmp_path)[0].directory
        for number in range(2, 5):
            expire(ubuntu, tmp_path)
            source.publish(archive(osv(1000 + number, "Ubuntu:22.04:LTS")), f'"{number}"')
            other = await cve.check_host(server(tmp_path, source, release="22.04"), "host-2")
            assert found(other["findings"]) == [f"CVE-2026-{1000 + number}"]
        assert first.is_dir() and first not in {index.directory for index in stands(ubuntu, tmp_path)}
    finally:
        resume.set()
        result = await slow
    assert found(result["findings"]) == ["CVE-2026-1001"] and result["error"] is None
    await cve.check_host(server(tmp_path, source, release="22.04"), "host-2")
    assert not first.exists()


async def test_invalid_installed_version_fails_only_for_that_server(cve, tmp_path):
    source = Source(archive(osv()))
    result = await cve.check_host(server(tmp_path, source, version="1.0:2.0"), "host-1")
    assert result["status"] == "error" and "Epoch-Feld" in result["error"]
    result = await cve.check_host(server(tmp_path, source), "host-2")
    assert result["status"] == "ok" and found(result["findings"]) == ["CVE-2026-1001"]
    assert len(source.requests) == 1


# Rückfall auf den letzten vollständigen Stand


async def test_previous_index_only_fills_in_the_omitted_advisories(cve, ubuntu, tmp_path):
    # 1001 und 1004 sind später unlesbar, 1002 gilt als nicht mehr betroffen, 1003 wird zurückgezogen.
    source = Source(archive(osv(1001), osv(1002), osv(1003), osv(1004, events=UNFIXED), osv(1005, events=UNFIXED)))
    first = await cve.check_host(server(tmp_path, source), "host-1")
    assert found(first["findings"]) == ["CVE-2026-1001", "CVE-2026-1002", "CVE-2026-1003"]
    assert first["unrated"]["no_fix"] == 2
    good = expire(ubuntu, tmp_path)
    source.publish(archive(
        osv(1001, events=[{"fixed": "ungültig"}]), osv(1003, withdrawn="2026-12-01T00:00:00Z"),
        osv(1004, events=[{"fixed": "ungültig"}]), osv(1006),
    ), '"2"')
    for _ in range(2):
        result = await cve.check_host(server(tmp_path, source), "host-1")
        assert result["status"] == "ok"
        assert found(result["findings"]) == ["CVE-2026-1001", "CVE-2026-1006"]
        assert result["unrated"]["no_fix"] == 1
        assert "2 Meldungen aus dem Ubuntu-Archiv übersprungen" in result["error"]
        assert "Für übersprungene Meldungen gilt der geprüfte Stand vor 1728" in result["error"]
    assert stands(ubuntu, tmp_path)[1].directory == good.directory

    # Ein weiterer unvollständiger Stand verdrängt den letzten vollständigen nicht.
    expire(ubuntu, tmp_path)
    source.publish(archive(osv(1001, events=[{"fixed": "ungültig"}]), osv(1007)), '"3"')
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert found(result["findings"]) == ["CVE-2026-1001", "CVE-2026-1007"]
    assert stands(ubuntu, tmp_path)[1].directory == good.directory


@pytest.mark.parametrize("remaining", ["none", "few"])
async def test_release_whose_advisories_were_omitted_uses_the_previous_index(cve, ubuntu, tmp_path, remaining):
    other = [osv(2000 + number, "Ubuntu:22.04:LTS") for number in range(30)]
    source = Source(archive(osv(), osv(1002), osv(1003, events=UNFIXED), *other))
    await cve.check_host(server(tmp_path, source), "host-1")
    expire(ubuntu, tmp_path)
    unreadable = [osv(number, events=[{"fixed": "ungültig"}]) for number in (1001, 1002)]
    source.publish(archive(*unreadable, *other, *([osv(1003, events=UNFIXED)] if remaining == "few" else [])), '"2"')
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert result["status"] == "ok" and found(result["findings"]) == ["CVE-2026-1001", "CVE-2026-1002"]
    assert result["unrated"]["no_fix"] == 1
    assert "2 Meldungen aus dem Ubuntu-Archiv übersprungen" in result["error"]
    assert "Für Version 24.04 gilt der geprüfte Stand vor 1728" in result["error"]


async def test_incomplete_check_keeps_the_number_of_unfixed_vulnerabilities(cve, tmp_path):
    result = await cve.check_host(server(tmp_path, Source(archive(osv(events=UNFIXED), osv(1002, name="other"), b"[]"))), "host-1")
    assert result["status"] == "error" and result["findings"] == []
    assert result["unrated"]["no_fix"] == 1


async def test_advisory_that_is_omitted_and_withdrawn_stays_closed(cve, ubuntu, tmp_path):
    source = Source(archive(osv(1001), osv(1002)))
    await cve.check_host(server(tmp_path, source), "host-1")
    expire(ubuntu, tmp_path)
    source.publish(archive(osv(1001, events=[{"fixed": "ungültig"}]), osv(1001, withdrawn="2026-12-01T00:00:00Z"), osv(1002)), '"2"')
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert found(result["findings"]) == ["CVE-2026-1002"]


@pytest.mark.parametrize(("limit", "value", "text"), [
    ("MAX_UBUNTU_DOWNLOAD", 100, "Ubuntu-Download"), ("MAX_UBUNTU_TAR", 1024, "Entpacktes Ubuntu-Archiv"),
    ("MAX_UBUNTU_INDEX", 20, "Ubuntu-Index 24.04"), ("MAX_UBUNTU_ENTRIES", 1, "Ubuntu-Paketeinträge"),
    ("MAX_UBUNTU_OMITTED", 0, "Übersprungene Ubuntu-Meldungen"), ("UBUNTU_PARSE_SECONDS", -1, "Ubuntu-Archivzeit"),
    (None, httpx.ReadTimeout("private"), "Internetverbindung"), (None, 503, "HTTP 503"), (None, b"kaputt", "beschädigt oder unvollständig"),
])
async def test_unusable_new_archive_keeps_the_previous_findings_with_their_age(cve, ubuntu, tmp_path, monkeypatch, limit, value, text):
    source = Source(archive(osv()))
    await cve.check_host(server(tmp_path, source), "host-1")
    first = expire(ubuntu, tmp_path)
    source.publish(archive(b"[]", osv(1002), osv(1003)), '"2"')
    if limit:
        monkeypatch.setattr(ubuntu, limit, value)
    elif isinstance(value, bytes):
        source.publish(value, '"2"')
    else:
        source.error = value
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert result["status"] == "ok" and found(result["findings"]) == ["CVE-2026-1001"]
    assert "letzter geprüfter Stand vor 1728" in result["error"]
    assert text in result["error"] and "private" not in result["error"]
    assert stands(ubuntu, tmp_path)[0] == first
    assert [path for path in store(tmp_path).iterdir() if path.is_dir()] == [first.directory]


# Gleichzeitige Prüfungen und Fehlversuche


@pytest.mark.parametrize("failing", [False, True])
async def test_parallel_checks_share_one_download_and_one_build(cve, ubuntu, tmp_path, monkeypatch, failing):
    source = Source(b"kaputt" if failing else archive(osv(), osv(1002, "Ubuntu:22.04:LTS")))
    read = Mock(wraps=ubuntu.build_ubuntu_index)
    monkeypatch.setattr(ubuntu, "build_ubuntu_index", read)
    results = await asyncio.gather(*(
        cve.check_host(server(tmp_path, source, release=release), f"host-{release}-{number}")
        for number, release in enumerate(("24.04", "22.04", "24.04"))
    ))
    assert len(source.requests) == 1 and read.call_count == 1
    if failing:
        assert all(result["status"] == "error" and "beschädigt oder unvollständig" in result["error"] for result in results)
        assert store(tmp_path).is_dir() and list(store(tmp_path).iterdir()) == []
    else:
        assert [found(result["findings"]) for result in results] == [["CVE-2026-1001"], ["CVE-2026-1002"], ["CVE-2026-1001"]]


async def test_unreadable_archive_is_read_again_after_an_hour_or_when_it_changes(cve, ubuntu, tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(ubuntu, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    source = Source(b"kaputt")
    read = Mock(wraps=ubuntu.build_ubuntu_index)
    monkeypatch.setattr(ubuntu, "build_ubuntu_index", read)
    for at, requests, builds in ((0, 1, 1), (60, 2, 1), (3599, 3, 1), (3601, 4, 2)):
        clock[0] = at
        result = await cve.check_host(server(tmp_path, source), "host-1")
        assert result["status"] == "error" and "erst nach einer Stunde erneut" in result["error"]
        assert (len(source.requests), read.call_count) == (requests, builds)
    assert source.requests == [None, '"1"', '"1"', None]
    clock[0] += 60
    source.publish(archive(osv()), '"2"')
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert found(result["findings"]) == ["CVE-2026-1001"] and result["error"] is None
    assert ubuntu._FAILURES == {}


async def test_unreadable_archive_without_etag_is_not_requested_for_an_hour(cve, ubuntu, tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(ubuntu, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    source = Source(b"kaputt", None)
    for at, requests in ((0, 1), (60, 1), (3599, 1), (3601, 2)):
        clock[0] = at
        assert (await cve.check_host(server(tmp_path, source), "host-1"))["status"] == "error"
        assert len(source.requests) == requests


async def test_network_error_does_not_delay_the_next_check(cve, tmp_path):
    source = Source(archive(osv()))
    source.error = httpx.ConnectTimeout("offline")
    result = await cve.check_host(server(tmp_path, source), "host-1")
    assert result["status"] == "error" and "erst nach einer Stunde" not in result["error"]
    source.error = None
    assert found((await cve.check_host(server(tmp_path, source), "host-1"))["findings"]) == ["CVE-2026-1001"]


async def test_match_does_not_block_another_server(cve, ubuntu, tmp_path, monkeypatch):
    source = Source(archive(osv()))
    matching, resume = threading.Event(), threading.Event()
    compare = ubuntu._osv_affected

    def wait_during_match(version, *args):
        if version == "1.0-1":
            matching.set()
            assert resume.wait(5)
        return compare(version, *args)

    monkeypatch.setattr(ubuntu, "_osv_affected", wait_during_match)
    first = asyncio.create_task(cve.check_host(server(tmp_path, source), "host-1"))
    try:
        assert await asyncio.to_thread(matching.wait, 5)
        result = await asyncio.wait_for(cve.check_host(server(tmp_path, source, version="2.0-1"), "host-2"), timeout=5)
        assert result["status"] == "ok" and result["findings"] == []
    finally:
        resume.set()
        result = await first
    assert found(result["findings"]) == ["CVE-2026-1001"]
