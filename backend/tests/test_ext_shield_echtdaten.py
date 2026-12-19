"""Echtdaten-Auswertung mit lokalen CVE-Antworten."""

from __future__ import annotations

import bz2
import hashlib
import importlib.util
import io
import json
import lzma
import sys
import tarfile
import weakref
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "extensions/shield/src"))
    spec = importlib.util.spec_from_file_location("shield_echtdaten", ROOT / "scripts/shield_echtdaten_pruefen.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


@pytest.mark.parametrize(("value", "expected"), [(0, True), (79, True), (80, True), (81, False), (101, False)])
def test_percent_and_warning_exit_code(probe, value, expected):
    audit = probe.cve.SourceAudit(entries=1, complete=True)
    audit.measure("JSON-Werte", value, 100, "eintrag.json")
    result = probe.summarize("ubuntu", audit, 2.5, 4096)
    assert result["limits"]["JSON-Werte"]["percent"] == value
    assert result["ok"] is expected
    assert probe.exit_code([result]) == int(not expected)


@pytest.mark.parametrize(("entries", "complete", "error"), [(1, False, None), (0, True, None), (1, True, "Abbruch")])
def test_incomplete_empty_or_failed_source_is_red(probe, entries, complete, error):
    result = probe.summarize("debian", probe.cve.SourceAudit(entries=entries, complete=complete), 1, 200, error)
    assert not result["ok"]
    assert probe.exit_code([result]) == 1
    assert probe.exit_code([]) == 1


def test_summary_preserves_maxima_skips_and_error_in_one_line(probe):
    audit = probe.cve.SourceAudit(download_bytes=123)
    audit.entry({"ä": [1, 2]})
    audit.entry(None)
    audit.measure("Datei", 9, 10, "groß.json")
    audit.measure("Datei", 1, 10, "klein.json")
    audit.skipped["Zurückgezogen"] += 2
    result = probe.summarize("ubuntu", audit, 1.25, 456, "kaputt\nspäter")
    assert result["largest_values"] == 5
    assert result["largest_chars"] == 4
    assert result["entries"] == 2
    assert result["skipped"] == {"Zurückgezogen": 2}
    line = probe.format_result(result)
    for text in ("123 Byte", "1.25 s", "gelesen 2", "Zurückgezogen: 2", "90.00 %", "groß.json", "456 Byte", "vollständig nein"):
        assert text in line
    assert "\n" not in line


def test_json_filter_and_new_registered_sources(probe, monkeypatch, capsys):
    monkeypatch.setitem(probe.cve.SOURCE_READERS, "weitere", object())
    called = []

    def run(name):
        called.append(name)
        return probe.summarize(name, probe.cve.SourceAudit(entries=1, complete=True), 1, 100)

    monkeypatch.setattr(probe, "run_source", run)
    assert probe.main(["--json", "--quelle", "weitere"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is True
    assert [row["source"] for row in result["sources"]] == ["weitere"]
    assert called == ["weitere"]
    called.clear()
    assert probe.main([]) == 0
    assert called == list(probe.cve.SOURCE_READERS)
    assert len(capsys.readouterr().out.splitlines()) == len(called)


def test_failed_worker_is_reported(probe, monkeypatch):
    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="", stderr="Abgebrochen", returncode=-9))
    result = probe.run_source("ubuntu")
    assert result["error"] == "Abgebrochen"
    assert probe.exit_code([result]) == 1


def test_ubuntu_worker_allows_both_source_deadlines(probe, monkeypatch):
    def run(command, **kwargs):
        assert kwargs["timeout"] > probe.cve.UBUNTU_DOWNLOAD_SECONDS + probe.cve.UBUNTU_PARSE_SECONDS
        raise probe.subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(probe.subprocess, "run", run)
    result = probe.run_source("ubuntu")
    assert "Zeitlimit" in result["error"]
    assert str(probe.SOURCE_TIMEOUT_SECONDS) not in result["error"]


def test_worker_start_failure_is_reported(probe, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("Start fehlgeschlagen")

    monkeypatch.setattr(probe.subprocess, "run", fail)
    result = probe.run_source("debian")
    assert result["error"] == "Start fehlgeschlagen"
    assert probe.exit_code([result]) == 1


def test_worker_timeout_keeps_remaining_sources_in_report(probe, monkeypatch, capsys):
    monkeypatch.setattr(probe, "SOURCE_TIMEOUT_SECONDS", 0.1)
    original_run = probe.subprocess.run
    caches = []

    def run(command, **kwargs):
        caches.append(Path(command[command.index("--cache-dir") + 1]))
        if command[-2] == "debian":
            return original_run([sys.executable, "-c", "import time; time.sleep(2)"], **kwargs)
        name = command[-2]
        result = probe.summarize(name, probe.cve.SourceAudit(entries=1, complete=True), 1, 100)
        return SimpleNamespace(stdout=json.dumps(result), stderr="", returncode=0)

    monkeypatch.setattr(probe.subprocess, "run", run)
    assert probe.main(["--json", "--quelle", "debian", "--quelle", "ubuntu"]) == 1
    failed, succeeded = json.loads(capsys.readouterr().out)["sources"]
    assert failed["source"] == "debian" and not failed["complete"]
    assert "Zeitlimit" in failed["error"]
    assert succeeded["source"] == "ubuntu" and succeeded["ok"]
    assert all(not cache.exists() for cache in caches)


def test_memory_peak_reports_process_bytes(probe):
    assert probe.memory_peak() > 0


async def test_check_source_uses_a_fresh_cache_and_preserves_errors(probe, monkeypatch):
    directories = []

    async def read(ctx, inventory):
        directories.append(Path(ctx.data_dir))
        assert not list(Path(ctx.data_dir).iterdir())
        audit = probe.cve._SOURCE_AUDIT.get()
        audit.entry({"cve": "CVE-2026-1234"})
        raise probe.cve.SourceError("Unvollständig")

    monkeypatch.setitem(probe.cve.SOURCE_READERS, "probe", read)
    monkeypatch.setattr(probe, "memory_peak", lambda: 1234)
    for _ in range(2):
        result = await probe.check_source("probe")
        assert result["error"] == "SourceError: Unvollständig"
        assert result["entries"] == 1 and not result["complete"]
        assert result["peak_memory_bytes"] == 1234
        assert probe.exit_code([result]) == 1
    assert directories[0] != directories[1]
    assert all(not directory.exists() for directory in directories)


def test_one_failed_source_does_not_stop_the_others(probe, monkeypatch, capsys):
    called = []

    def run(name):
        called.append(name)
        return probe.summarize(name, probe.cve.SourceAudit(entries=1, complete=name != "debian"), 1, 100)

    monkeypatch.setattr(probe, "run_source", run)
    assert probe.main(["--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert called == list(probe.cve.SOURCE_READERS)
    assert result["ok"] is False
    assert len(result["sources"]) == len(called)


def archive(records, *, extra=False):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:xz") as tar:
        for index, record in enumerate(records):
            body = json.dumps(record, ensure_ascii=False).encode()
            info = tarfile.TarInfo(f"{index}.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        if extra:
            info = tarfile.TarInfo("Hinweis.txt")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    return stream.getvalue()


def osv(**changes):
    return {
        "id": "UBUNTU-CVE-2026-1234",
        "affected": [{"package": {"name": "example", "ecosystem": "Ubuntu:24.04"},
                      "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "2"}]}]}],
        **changes,
    }


async def audit_bytes(probe, tmp_path, name, handler):
    audit = probe.cve.SourceAudit()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ctx = SimpleNamespace(data_dir=tmp_path, http=http)
        await probe.cve.audit_source(ctx, name, audit)
    return audit


async def test_ubuntu_reads_whole_archive_and_reports_skips(probe, tmp_path):
    withdrawn = osv(withdrawn="2026-01-01T00:00:00Z")
    body = archive([osv(), withdrawn, {"id": "USN-1"}], extra=True)
    audit = await audit_bytes(probe, tmp_path, "ubuntu", lambda request: httpx.Response(200, content=body))
    assert audit.complete
    assert audit.entries == 3
    assert audit.download_bytes == len(body)
    assert audit.skipped == {"Zurückgezogen": 1, "Keine CVE-Kennung": 1, "Keine JSON-Datei": 1}
    assert audit.limits["JSON-Werte"]["value"] == probe.cve._json_size(withdrawn)[0]
    assert audit.limits["JSON-Werte"]["entry"] == "1.json"
    assert "Index 24.04" in audit.limits
    assert probe.summarize("ubuntu", audit, 1, 100)["ok"]


@pytest.mark.parametrize(("phase", "fraction", "expected"), [
    ("Download", 0.8, 0), ("Download", 0.95, 1), ("Entpacken", 0.8, 0), ("Entpacken", 0.95, 1),
])
async def test_ubuntu_time_limits_affect_exit_code(probe, tmp_path, monkeypatch, phase, fraction, expected):
    body = archive([osv()])
    elapsed = 0
    cve = probe.cve
    seconds = fraction * (cve.UBUNTU_DOWNLOAD_SECONDS if phase == "Download" else cve.UBUNTU_PARSE_SECONDS)
    monkeypatch.setattr(cve, "time", SimpleNamespace(time=cve.time.time, monotonic=lambda: elapsed))
    parse = cve._read_ubuntu_json

    def respond(request):
        nonlocal elapsed
        if phase == "Download":
            elapsed += seconds
        return httpx.Response(200, content=body)

    def read_record(*args):
        nonlocal elapsed
        record = parse(*args)
        if phase == "Entpacken":
            elapsed += seconds
        return record

    monkeypatch.setattr(cve, "_read_ubuntu_json", read_record)
    audit = await audit_bytes(probe, tmp_path, "ubuntu", respond)
    assert audit.complete
    assert probe.exit_code([probe.summarize("ubuntu", audit, seconds, 100)]) == expected


def test_ubuntu_index_releases_raw_record_before_parsing_the_next(probe, monkeypatch):
    class Record(dict):
        pass

    cve = probe.cve
    parse = cve._read_ubuntu_json
    records = []

    def read_record(*args):
        assert all(record() is None for record in records)
        record = Record(parse(*args))
        records.append(weakref.ref(record))
        return record

    monkeypatch.setattr(cve, "_read_ubuntu_json", read_record)
    monkeypatch.setattr(cve, "_UBUNTU_INDEX", None)
    cve._ubuntu_index(archive([osv(), osv(id="UBUNTU-CVE-2026-1235")]), "24.04")
    assert len(records) == 2


async def test_ubuntu_uses_real_json_limits_and_keeps_partial_metrics(probe, tmp_path, monkeypatch):
    monkeypatch.setattr(probe.cve, "MAX_UBUNTU_JSON_VALUES", 30)
    oversized = osv()
    oversized["affected"][0]["versions"] = ["1"] * 100
    body = archive([osv(), oversized])
    audit = probe.cve.SourceAudit()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))) as http:
        with pytest.raises(probe.cve.SourceError, match="zu viele JSON-Werte"):
            await probe.cve.audit_source(SimpleNamespace(data_dir=tmp_path, http=http), "ubuntu", audit)
    assert not audit.complete
    assert audit.entries == 1
    assert audit.limits["JSON-Werte"]["value"] == 31
    assert probe.exit_code([probe.summarize("ubuntu", audit, 1, 100)]) == 1


async def test_ubuntu_audit_uses_each_packages_json_budget(probe, tmp_path, monkeypatch):
    cve = probe.cve
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_VALUES", 64)
    monkeypatch.setattr(cve, "MAX_UBUNTU_JSON_CHARS", 512)
    record = osv(details="x" * 1024)
    record["affected"] *= 10
    body = archive([record])
    audit = await audit_bytes(probe, tmp_path, "ubuntu", lambda request: httpx.Response(200, content=body))
    assert audit.complete and audit.entries == 1
    assert audit.limits["JSON-Werte"]["value"] < 64
    assert audit.limits["JSON-Zeichen"]["value"] < 512
    assert audit.limits["Index 24.04"]["value"] > 0


@pytest.mark.parametrize("value", [None, "2026-02-30"])
async def test_ubuntu_audit_keeps_withdrawn_date_validation(probe, tmp_path, value):
    body = archive([osv(withdrawn=value)])
    with pytest.raises(probe.cve.SourceError, match="Rückzugszeitpunkt"):
        await audit_bytes(probe, tmp_path, "ubuntu", lambda request: httpx.Response(200, content=body))


@pytest.mark.parametrize("first", [True, False])
async def test_ubuntu_audit_counts_withdrawals_for_every_release(probe, tmp_path, monkeypatch, first):
    cve = probe.cve
    withdrawn = osv(id="UBUNTU-CVE-2026-9999", withdrawn="2026-01-01T00:00:00Z", affected=[])
    other = osv()
    other["affected"][0]["package"]["ecosystem"] = "Ubuntu:26.04:LTS"
    records = [osv(), other]
    records.insert(0 if first else 2, withdrawn)
    body = archive(records)
    audit = await audit_bytes(probe, tmp_path, "ubuntu", lambda request: httpx.Response(200, content=body))
    for version in ("24.04", "26.04"):
        entries, _ = cve._ubuntu_index(body, version, {})
        size = sys.getsizeof(entries) + sum(map(cve._ubuntu_entry_size, entries))
        assert audit.limits[f"Index {version}"]["value"] == size
    monkeypatch.setattr(cve, "MAX_UBUNTU_INDEX", size - 1)
    with pytest.raises(cve.SourceError, match="Speichergrenze"):
        await audit_bytes(probe, tmp_path, "ubuntu", lambda request: httpx.Response(200, content=body))


async def test_ubuntu_reports_index_limits_for_all_releases(probe, tmp_path, monkeypatch):
    record = osv()
    other = osv()
    other["affected"][0]["package"]["ecosystem"] = "Ubuntu:26.04:LTS"
    entry = next(probe.cve._ubuntu_record_entries(record, {"Ubuntu:24.04"}))
    size = sys.getsizeof((None,)) + probe.cve._ubuntu_entry_size(entry)
    monkeypatch.setattr(probe.cve, "MAX_UBUNTU_INDEX", int(size / 0.9))
    body = archive([record, other])
    audit = await audit_bytes(probe, tmp_path, "ubuntu", lambda request: httpx.Response(200, content=body))
    assert audit.complete
    assert audit.limits["Index 24.04"]["value"] == size
    assert audit.limits["Index 26.04"]["value"] == size
    assert probe.exit_code([probe.summarize("ubuntu", audit, 1, 100)]) == 1


async def test_ubuntu_detects_invalid_late_entry_and_archive_tail(probe, tmp_path):
    for index, body in enumerate((archive([osv(), osv(affected=[{"package": {"name": "example", "ecosystem": "Ubuntu:24.04"}, "versions": ["bad"]}])]), archive([osv()])[:-20])):
        with pytest.raises(probe.cve.SourceError):
            await audit_bytes(probe, tmp_path / str(index), "ubuntu", lambda request: httpx.Response(200, content=body))


async def test_ubuntu_reports_oversized_member_before_reading_it(probe, tmp_path):
    info = tarfile.TarInfo("groß.json")
    info.size = probe.cve.MAX_UBUNTU_MEMBER + 1
    body = lzma.compress(info.tobuf(format=tarfile.USTAR_FORMAT) + b"\0" * 1024)
    audit = probe.cve.SourceAudit()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))) as http:
        with pytest.raises(probe.cve.SourceError, match="64 MiB"):
            await probe.cve.audit_source(SimpleNamespace(data_dir=tmp_path, http=http), "ubuntu", audit)
    assert audit.limits["Archivdatei"]["value"] == info.size
    assert audit.limits["Archivdatei"]["entry"] == "groß.json"
    assert not audit.complete


async def test_debian_reads_all_packages_and_non_cve_entries(probe, tmp_path):
    data = {"a": {"CVE-2026-1234": {"releases": {"bookworm": {"status": "open"}}}},
            "z": {"TEMP-1": {}, "CVE-2026-5678": {"releases": {}}}}
    body = json.dumps(data).encode()
    audit = await audit_bytes(probe, tmp_path, "debian", lambda request: httpx.Response(200, content=body))
    assert audit.complete and audit.entries == 3
    assert audit.skipped == {"Keine CVE-Kennung": 1}
    assert audit.download_bytes == len(body)


async def test_debian_rejects_feed_without_releases(probe, tmp_path):
    data = {"a": {"CVE-2026-1234": {"releases": {}}}, "z": {"CVE-2026-5678": {"releases": {}}}}
    with pytest.raises(probe.cve.SourceError, match="keine auswertbaren Debian-Versionen"):
        await audit_bytes(probe, tmp_path, "debian", lambda request: httpx.Response(200, json=data))


async def test_debian_audit_counts_unreadable_fixed_versions_without_failing(probe, tmp_path):
    data = {"example": {"CVE-2026-1001": {"releases": {
        "bookworm": {"status": "resolved", "fixed_version": "not-a-version"},
        "trixie": {"status": "open", "fixed_version": "2.0.37-"},
        "forky": {"status": "undetermined", "fixed_version": "1:0.23.0+dfsg-"},
        "sid": {"status": "resolved", "fixed_version": "2.0.37-1"},
    }}}}
    audit = await audit_bytes(probe, tmp_path, "debian", lambda request: httpx.Response(200, json=data))
    assert audit.complete and audit.entries == 1
    assert audit.skipped == {"Ungültige Korrekturversion, gilt als betroffen ohne bekannte Korrektur": 2}


async def test_download_stops_reading_when_size_limit_is_exceeded(probe, tmp_path, monkeypatch):
    class Body(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"a" * 6
            yield b"b" * 6
            pytest.fail("Der Download wurde nach Überschreiten der Grenze weitergelesen.")

        async def aclose(self):
            self.closed = True

    body = Body()
    monkeypatch.setattr(probe.cve, "MAX_SOURCE_BYTES", 10)
    with pytest.raises(probe.cve.SourceLimitError, match="CVE-Download.*11 Bytes, Grenze 10 Bytes"):
        await audit_bytes(probe, tmp_path, "debian", lambda request: httpx.Response(200, stream=body))
    assert body.closed
    assert not list(tmp_path.rglob("*"))


def fedora_update(version, number, **changes):
    return {
        "alias": "FEDORA-2026-" + hashlib.sha1(f"{version}-{number}".encode()).hexdigest()[:10], "release": {"version": version, "name": f"F{version}"},
        "status": "stable", "type": "security", "notes": "CVE-2026-1234",
        "builds": [{"nvr": f"example-1.0-2.fc{version}", "epoch": 0}],
        **changes,
    }


@pytest.mark.parametrize("epoch", ["bad", True, False])
async def test_fedora_audit_rejects_malformed_epoch(probe, tmp_path, epoch):
    row = fedora_update("43", 1, builds=[{"nvr": "example-1.0-2.fc43", "epoch": epoch}])
    with pytest.raises(probe.cve.SourceError, match="Epoch"):
        await audit_bytes(probe, tmp_path, "fedora", lambda request: httpx.Response(200, json={
            "pages": 1, "updates": [row],
        }))


async def test_fedora_measures_pagination_per_release(probe, tmp_path, monkeypatch):
    monkeypatch.setattr(probe.cve, "MAX_FEDORA_PAGES", 4, raising=False)
    queries = []

    def respond(request):
        release = request.url.params.get("releases")
        page = int(request.url.params["page"])
        queries.append((release, page))
        if release is None:
            pages = 4
            release = "F43" if page <= 2 else "F44"
            number = (page - 1) % 2 + 1
        else:
            pages = 2
            number = 3 - page
        return httpx.Response(200, json={"pages": pages, "updates": [fedora_update(release[1:], number)]})

    audit = await audit_bytes(probe, tmp_path, "fedora", respond)
    assert all((release, page) in queries for release in ("F43", "F44") for page in (1, 2))
    assert audit.limits["Seiten Fedora 43"] == {"value": 2, "limit": 4, "entry": ""}
    assert audit.limits["Seiten Fedora 44"] == {"value": 2, "limit": 4, "entry": ""}
    assert audit.entries == 4
    assert probe.summarize("fedora", audit, 1, 100)["ok"]


async def test_fedora_overview_releases_previous_pages(probe, tmp_path, monkeypatch):
    monkeypatch.setattr(probe.cve, "MAX_FEDORA_DATA_BYTES", 40000)

    def respond(request):
        release = request.url.params.get("releases")
        version = release[1:] if release else str(42 + int(request.url.params["page"]))
        row = fedora_update(version, 1, description="x" * 22000)
        return httpx.Response(200, json={"pages": 1 if release else 3, "updates": [row]})

    audit = await audit_bytes(probe, tmp_path, "fedora", respond)
    assert audit.entries == 3
    assert probe.summarize("fedora", audit, 1, 100)["ok"]


async def test_fedora_overview_limits_retained_aliases(probe, tmp_path, monkeypatch):
    monkeypatch.setattr(probe.cve, "MAX_FEDORA_DATA_BYTES", 40000)
    pages = []

    def respond(request):
        assert "releases" not in request.url.params
        page = int(request.url.params["page"])
        pages.append(page)
        row = fedora_update("43", page, alias=f"{page}-" + "x" * 10000)
        return httpx.Response(200, json={"pages": 5, "updates": [row]})

    with pytest.raises(probe.cve.SourceLimitError, match="Fedora-Speichergrenze"):
        await audit_bytes(probe, tmp_path, "fedora", respond)
    assert pages == [1, 2, 3, 4]


async def test_fedora_audit_accepts_new_stable_update_after_overview(probe, tmp_path):
    def respond(request):
        rows = [fedora_update("43", 1)]
        if request.url.params.get("releases"):
            rows.append(fedora_update("43", 2))
        return httpx.Response(200, json={"pages": 1, "updates": rows})

    audit = await audit_bytes(probe, tmp_path, "fedora", respond)
    assert audit.complete and audit.entries == 2


async def test_fedora_discovers_release_by_version_without_name(probe, tmp_path):
    queried = []

    def respond(request):
        release = request.url.params.get("releases")
        if release is None:
            rows = [
                fedora_update("43", 1),
                fedora_update("44", 1, release={"version": 44}),
                fedora_update("9", 1, release={"version": "9", "name": "EPEL-9"}),
            ]
        else:
            queried.append(release)
            rows = [fedora_update(release[1:], 1)]
        return httpx.Response(200, json={"pages": 1, "updates": rows})

    audit = await audit_bytes(probe, tmp_path, "fedora", respond)
    assert queried == ["F43", "F44"]
    assert audit.complete and audit.entries == 2


async def test_fedora_discovers_only_regular_fedora_releases(probe, tmp_path):
    queried = []

    def respond(request):
        release = request.url.params.get("releases")
        if release is None:
            rows = [fedora_update("43", 1)] + [
                fedora_update(version, 2, release={"version": version, "name": name})
                for version, name in (("43", "F43F"), ("28", "F28M"), ("29", "F29C"), ("6", "EL-6"), ("eln", "ELN"))
            ]
        else:
            queried.append(release)
            rows = [fedora_update("43", 1)]
        return httpx.Response(200, json={"pages": 1, "updates": rows})

    audit = await audit_bytes(probe, tmp_path, "fedora", respond)
    assert queried == ["F43"]
    assert audit.complete and audit.entries == 1


async def test_fedora_audit_rejects_update_without_cve_and_without_wellformed_id(probe, tmp_path):
    row = fedora_update("43", 1, notes="Update auf 1.0", alias="FEDORA-2026-zz")
    with pytest.raises(probe.cve.SourceError, match="unvollständige oder doppelte Einträge"):
        await audit_bytes(probe, tmp_path, "fedora", lambda request: httpx.Response(200, json={"pages": 1, "updates": [row]}))


async def test_fedora_audit_counts_repeated_rows_and_updates_without_cve(probe, tmp_path):
    rows = [fedora_update("43", number, notes="Update auf 1.0" if number == 2 else "CVE-2026-1234") for number in (1, 2, 3)]

    def respond(request):
        if request.url.params.get("releases"):
            return httpx.Response(200, json={"pages": 1, "updates": rows})
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"pages": 2, "updates": rows[:2] if page == 1 else rows[1:]})

    audit = await audit_bytes(probe, tmp_path, "fedora", respond)
    assert audit.complete and audit.entries == 3
    assert audit.skipped == {
        "Doppelt gelieferte Updates (identisch)": 1,
        "Sicherheitsupdate ohne CVE-Kennung, unter der Update-Kennung gemeldet": 1,
    }
    assert probe.summarize("fedora", audit, 1, 100)["ok"]


@pytest.mark.parametrize("release", [None, {}, {"name": "F44"}, {"version": "rawhide"}])
async def test_fedora_rejects_unassigned_overview_rows(probe, tmp_path, release):
    def respond(request):
        if request.url.params.get("releases"):
            rows = [fedora_update("43", 1)]
        else:
            rows = [fedora_update("43", 1), fedora_update("44", 1, release=release)]
        return httpx.Response(200, json={"pages": 1, "updates": rows})

    with pytest.raises(probe.cve.SourceError, match="ohne gültige Fedora-Version"):
        await audit_bytes(probe, tmp_path, "fedora", respond)


async def test_fedora_uses_all_pages_and_checks_tail(probe, tmp_path):
    requests = []

    def respond(request):
        requests.append(request)
        page = request.url.params["page"]
        return httpx.Response(200, json={"pages": 2, "updates": [fedora_update("43", page)]})

    audit = await audit_bytes(probe, tmp_path, "fedora", respond)
    assert audit.complete and audit.entries == 2
    assert [(request.url.params.get("releases"), request.url.params["page"]) for request in requests] == [
        (None, "1"), (None, "2"), ("F43", "1"), ("F43", "2"),
    ]
    assert audit.limits["Seiten Fedora 43"]["value"] == 2


@pytest.mark.parametrize("release_updates", [(1,), (1, 3)], ids=["missing", "replaced"])
async def test_fedora_audit_rejects_missing_overview_updates(probe, tmp_path, release_updates):
    def respond(request):
        updates = release_updates if request.url.params.get("releases") else (1, 2)
        return httpx.Response(200, json={"pages": 1, "updates": [fedora_update("43", number) for number in updates]})

    with pytest.raises(probe.cve.SourceError, match="Sicherheitsupdates.*Übersicht"):
        await audit_bytes(probe, tmp_path, "fedora", respond)


async def test_fedora_partial_pagination_fails(probe, tmp_path):
    def respond(request):
        rows = [fedora_update("43", 1)] if request.url.params["page"] == "1" else []
        return httpx.Response(200, json={"pages": 3, "updates": rows})

    with pytest.raises(probe.cve.SourceError, match="unvollständig"):
        await audit_bytes(probe, tmp_path, "fedora", respond)


@pytest.mark.parametrize("budget", ["MAX_FEDORA_DATA_BYTES", "MAX_FEDORA_DISCOVERY_PAGES"])
async def test_fedora_audit_rejects_partial_sources_with_notices_active(probe, tmp_path, monkeypatch, budget):
    cve = probe.cve
    monkeypatch.setattr(cve, budget, 1)
    notices = cve._SourceNotices()
    token = cve._SOURCE_NOTICES.set(notices)
    audit = cve.SourceAudit()
    body = {"pages": 2, "updates": [fedora_update("43", 1)]}
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))) as http:
            with pytest.raises(cve.SourceLimitError, match="Grenze 1"):
                await cve.audit_source(SimpleNamespace(data_dir=tmp_path, http=http), "fedora", audit)
        assert cve._SOURCE_NOTICES.get() is notices
    finally:
        cve._SOURCE_NOTICES.reset(token)
    assert not audit.complete
    assert notices.total == 0


@pytest.mark.parametrize(("last_pages", "last_rows"), [
    (2, []), (1, [fedora_update("43", 2)]), (3, [fedora_update("43", 2)]),
])
async def test_fedora_rejects_missing_last_page_and_changed_page_count(probe, tmp_path, last_pages, last_rows):
    def respond(request):
        page = int(request.url.params["page"])
        if page == 2:
            return httpx.Response(200, json={"pages": last_pages, "updates": last_rows})
        return httpx.Response(200, json={"pages": 2 if page == 1 else last_pages, "updates": [fedora_update("43", page)]})

    with pytest.raises(probe.cve.SourceError, match="unvollständig"):
        await audit_bytes(probe, tmp_path, "fedora", respond)


async def test_ubuntu_rejects_archive_without_usable_entries(probe, tmp_path):
    body = archive([osv(withdrawn="2026-01-01T00:00:00Z"), {"id": "USN-1"}])
    with pytest.raises(probe.cve.SourceError, match="keine auswertbaren"):
        await audit_bytes(probe, tmp_path, "ubuntu", lambda request: httpx.Response(200, content=body))


async def test_ubuntu_rejects_non_text_cve_id_in_mixed_archive(probe, tmp_path):
    body = archive([osv(), osv(id=1234)])
    cve = probe.cve
    inventory = cve.Inventory("ubuntu", "24.04", "noble", (cve.Package("example", "1", "example", "1", "amd64"),))
    with pytest.raises(cve.SourceError) as host_error:
        cve.match_ubuntu_osv(inventory, body)
    with pytest.raises(cve.SourceError, match="ungültige CVE-Kennung") as audit_error:
        await audit_bytes(probe, tmp_path, "ubuntu", lambda request: httpx.Response(200, content=body))
    assert str(host_error.value) == str(audit_error.value)


OVAL = b"""<oval_definitions>
<definitions><definition id="d"><metadata><reference ref_id="CVE-2026-1001"/></metadata>
<criteria><criterion test_ref="t"/></criteria></definition></definitions>
<tests><rpminfo_test id="t"><object object_ref="o"/><state state_ref="s"/></rpminfo_test></tests>
<objects><rpminfo_object id="o"><name>example</name></rpminfo_object></objects>
<states><rpminfo_state id="s"><arch operation="pattern match">^x86_64$</arch></rpminfo_state></states>
</oval_definitions>"""


@pytest.mark.parametrize(("tag", "attribute"), [
    (b'<criteria', b'operator="XOR"'),
    (b'<rpminfo_test', b'state_operator="XOR"'),
    (b'<rpminfo_state', b'operator="XOR"'),
    (b'<rpminfo_test', b'check="only one"'),
])
async def test_rhel_audit_rejects_unsupported_oval_operator(probe, tmp_path, tag, attribute):
    body = bz2.compress(OVAL.replace(tag, tag + b' ' + attribute))
    cve = probe.cve
    package = cve.Package("example", "1-1.el9", "example", "1-1.el9", "x86_64")
    with pytest.raises(cve.Unsupported):
        cve.match_rhel_oval(cve.Inventory("rhel", "9", "", (package,)), body)

    def respond(request):
        if request.url.path.endswith(".bz2"):
            return httpx.Response(200, content=body)
        pytest.fail("Der unbekannte OVAL-Operator wurde akzeptiert.")

    with pytest.raises(cve.SourceError, match="OVAL.*Operator"):
        await audit_bytes(probe, tmp_path, "rhel", respond)


@pytest.mark.parametrize(("reference", "missing"), [
    (b'test_ref="t"', b'test_ref="missing"'),
    (b'object_ref="o"', b'object_ref="missing"'),
    (b'<name>example</name>', b''),
    (b'<name>example</name>', b'<name var_ref="var">example</name>'),
])
async def test_rhel_audit_rejects_unresolved_oval_reference(probe, tmp_path, reference, missing):
    body = bz2.compress(OVAL.replace(reference, missing))

    def respond(request):
        if request.url.path.endswith(".bz2"):
            return httpx.Response(200, content=body)
        pytest.fail("Die unvollständige OVAL-Regel wurde akzeptiert.")

    with pytest.raises(probe.cve.SourceError, match="OVAL.*Verweis"):
        await audit_bytes(probe, tmp_path, "rhel", respond)


@pytest.mark.parametrize("pattern", [b"[", b"a" * 1001], ids=["invalid", "too-long"])
async def test_rhel_audit_rejects_unusable_package_name_patterns(probe, tmp_path, pattern):
    name = b'<name operation="pattern match">' + pattern + b'</name>'
    body = bz2.compress(OVAL.replace(b'<name>example</name>', name))

    def respond(request):
        if request.url.path.endswith(".bz2"):
            return httpx.Response(200, content=body)
        pytest.fail("Das unbrauchbare Paketnamensmuster wurde akzeptiert.")

    with pytest.raises(probe.cve.SourceError, match="OVAL.*Paketnamensmuster"):
        await audit_bytes(probe, tmp_path, "rhel", respond)


@pytest.mark.parametrize("pattern", [b"[", b"a" * 1001], ids=["invalid", "too-long"])
def test_rhel_audit_rejects_unusable_state_patterns(probe, pattern):
    body = bz2.compress(OVAL.replace(b"^x86_64$", pattern))
    with pytest.raises(probe.cve.SourceError, match="OVAL.*Zustandsmuster"):
        probe.cve._audit_oval_rules(body)


def test_rhel_oval_rejects_trailing_compressed_data(probe):
    with pytest.raises(probe.cve.SourceError, match="unvollständig"):
        probe.cve._oval_document(bz2.compress(OVAL) + bz2.compress(b"rest")[:-5])


def test_oval_shared_reader_checks_complete_compression_and_limits(probe):
    body = bz2.compress(b'<oval_definitions><definitions><definition id="one"><metadata/></definition></definitions></oval_definitions>')
    audit = probe.cve.SourceAudit()
    token = probe.cve._SOURCE_AUDIT.set(audit)
    try:
        root = probe.cve._oval_document(body)
    finally:
        probe.cve._SOURCE_AUDIT.reset(token)
    assert root.tag == "oval_definitions"
    assert audit.entries == 1
    assert audit.skipped == {"Keine CVE-Kennung": 1}
    assert audit.limits["XML"]["value"] > 0
    with pytest.raises(probe.cve.SourceError):
        probe.cve._oval_document(body[:-5])


@pytest.mark.parametrize(("budget", "measurement"), [
    ("MAX_OVAL_ELEMENTS", "OVAL-Prüfdaten"), ("MAX_OVAL_TEXT_CHARS", "OVAL-Prüftexte"),
])
def test_oval_audit_keeps_the_runtime_tree_and_text_limits(probe, monkeypatch, budget, measurement):
    cve = probe.cve
    monkeypatch.setattr(cve, budget, 1)
    audit = cve.SourceAudit()
    token = cve._SOURCE_AUDIT.set(audit)
    try:
        with pytest.raises(cve.SourceLimitError, match="Grenze 1"):
            cve._audit_oval_rules(bz2.compress(OVAL))
    finally:
        cve._SOURCE_AUDIT.reset(token)
    assert audit.limits[measurement]["value"] > 1
    assert audit.limits[measurement]["limit"] == 1


@pytest.mark.parametrize(("release", "bad_threats"), [
    pytest.param("10.1", None, id="rhel-10"),
    pytest.param("9.6", None, id="rhel-9"),
    pytest.param("10.1", {}, id="invalid-threats"),
    pytest.param("10.1", [{"category": "impact", "product_ids": "combined"}], id="invalid-threat-products"),
])
async def test_rhel_reads_both_oval_feeds_and_csaf(probe, tmp_path, release, bad_threats):
    urls = []
    oval = bz2.compress(OVAL.replace(b'<name>example</name>', b'<name operation="pattern match">^example$</name>'))
    advisory = {
        "document": {"tracking": {"id": "RHSA-2026:1001"}},
        "product_tree": {
            "branches": [
                {"product": {"product_id": "os", "product_identification_helper": {"cpe": f"cpe:/o:redhat:enterprise_linux:{release}"}}},
                {"product": {"product_id": "rpm", "product_identification_helper": {"purl": "pkg:rpm/redhat/example@1-1.el10?arch=x86_64"}}},
            ],
            "relationships": [{"category": "default_component_of", "product_reference": "rpm", "relates_to_product_reference": "os",
                               "full_product_name": {"product_id": "combined"}}],
        },
        "vulnerabilities": [{"cve": "CVE-2026-1234", "product_status": {"fixed": ["combined"]}}],
    }

    def respond(request):
        urls.append(str(request.url))
        assert request.extensions["timeout"]["read"] == 60.0
        if request.url.path.endswith(".bz2"):
            return httpx.Response(200, content=oval)
        if request.url.path.endswith("/csaf.json"):
            return httpx.Response(200, json=[{"RHSA": "RHSA-2026:1001", "released_packages": ["example-1-1.el10.x86_64"]}])
        return httpx.Response(200, json=advisory)

    if bad_threats is not None:
        advisory["vulnerabilities"][0]["threats"] = bad_threats
        cve = probe.cve
        version = "0:0.9-1.el10"
        package = cve.Package("example", version, "example", version, "x86_64")
        inventory = cve.Inventory("rhel", release, "", (package,))
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            with pytest.raises(cve.SourceError, match="ungültige Liste"):
                await cve.rpm_findings(SimpleNamespace(data_dir=tmp_path, http=http), inventory)
        with pytest.raises(cve.SourceError, match="ungültige Liste"):
            await audit_bytes(probe, tmp_path, "rhel", respond)
        return
    if release == "9.6":
        with pytest.raises(probe.cve.SourceError, match="passende RHEL-Version"):
            await audit_bytes(probe, tmp_path, "rhel", respond)
        return
    audit = await audit_bytes(probe, tmp_path, "rhel", respond)
    assert audit.complete and audit.entries == 3
    assert len(urls) == 4
    assert any("RHEL8" in url for url in urls) and any("RHEL9" in url for url in urls)
    assert audit.limits["CSAF-Sicherheitsmeldungen"]["value"] == 1
    assert audit.limits["CSAF-Seiten"]["value"] == 1


def test_weekly_workflow_exists():
    workflow = (ROOT / ".github/workflows/shield-echtdaten.yml").read_text(encoding="utf-8")
    assert "schedule:" in workflow and 'cron: "17 5 * * 1"' in workflow
    assert "workflow_dispatch:" in workflow and "shell: bash" in workflow
    assert "python scripts/shield_echtdaten_pruefen.py --json" in workflow


def test_release_instructions_require_all_sources():
    path = ROOT / "docs/VEROEFFENTLICHEN.md"
    if not path.exists():
        pytest.skip("Die Veröffentlichungsanleitung liegt nur im privaten Repository.")
    docs = path.read_text(encoding="utf-8")
    assert "vor jedem Release grün" in docs
    assert "--quelle ubuntu" in docs and "--json" in docs
