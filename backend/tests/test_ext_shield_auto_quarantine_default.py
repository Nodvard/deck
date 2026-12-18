"""Shield: automatische Quarantäne ab Werk aus, bestehende Installationen behalten ihr Verhalten."""

from __future__ import annotations

import shutil
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nodvard_sdk import Host
from shield_helper_kit import SH, run_sh, stubs
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from extension_test_support import enable_module

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "shield"
NOW = datetime.now(UTC)


@pytest.fixture
def mods(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    from nodvard_deck_ext_shield import antivirus, defender, models

    yield SimpleNamespace(av=antivirus, defender=defender, models=models)
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


@pytest.fixture
async def shield(mods):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(mods.models.Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    stored: dict = {}
    host = Host(id="h1", name="pi", display_name="pi", address="192.0.2.10")
    notes: list = []

    @asynccontextmanager
    async def session():
        async with maker() as s:
            yield s
            await s.commit()

    async def get():
        return dict(stored)

    async def update(key, transform):
        stored[key] = transform(stored.get(key))

    async def noop(*_a, **_k):
        return None

    async def send(note):
        notes.append(note)

    async def host_get(host_id):
        return host if host_id == host.id else None

    async def host_list(tag=None):
        return [host]

    ctx = SimpleNamespace(
        db=SimpleNamespace(session=session), settings=SimpleNamespace(get=get, update=update),
        hosts=SimpleNamespace(get=host_get, list=host_list), audit=SimpleNamespace(log=noop),
        notify=SimpleNamespace(send=send), ws=SimpleNamespace(broadcast=noop),
    )
    defender = mods.defender.Defender(ctx)
    moved: list[str] = []

    async def quarantine(finding_id, *, actor, automatic):
        assert automatic
        moved.append(finding_id)
        return True, "verschoben"

    defender.quarantine = quarantine
    try:
        yield SimpleNamespace(defender=defender, stored=stored, maker=maker, host=host, moved=moved, notes=notes, mods=mods)
    finally:
        await engine.dispose()


def _rows(models) -> dict:
    return {
        "scan": models.ScanRecord(id="s0", host_id="h1", host_name="pi", kind="quick", paths=["/tmp"], trigger="schedule",
                                  status="clean", infected=0, started_at=NOW),
        "finding": models.FindingRecord(id="f0", host_id="h1", host_name="pi", path="/tmp/x", signature="X",
                                        status="ignored", detected_at=NOW),
        "audit": models.AuditRecord(id="a0", host_id="h1", host_name="pi", status="ok", created_at=NOW),
        "baseline": models.BaselineRecord(id="h1:ports", host_id="h1", kind="ports", data={}, updated_at=NOW),
        "event": models.SecurityEventRecord(id="e0", host_id="h1", host_name="pi", kind="logins", severity="info", title="t",
                                          created_at=NOW),
        "incident": models.IncidentRecord(id="i0", host_id="h1", host_name="pi", target="web", message="t", status="open",
                                          created_at=NOW),
    }


async def _add(shield, row) -> None:
    async with shield.maker() as s:
        s.add(row)
        await s.commit()


async def test_fresh_installation_stores_off(shield):
    assert await shield.defender.settle_auto_quarantine() is False
    assert shield.stored == {"auto_quarantine": False}


@pytest.mark.parametrize("kind", ["scan", "finding", "audit", "baseline", "event", "incident"])
async def test_installation_with_shield_data_keeps_quarantine_on(shield, kind):
    await _add(shield, _rows(shield.mods.models)[kind])
    assert await shield.defender.settle_auto_quarantine() is True
    assert shield.stored == {"auto_quarantine": True}


async def test_settings_saved_before_the_first_start_do_not_count(shield):
    shield.stored["quick_scan_cron"] = "30 3 * * *"
    assert await shield.defender.settle_auto_quarantine() is False
    assert shield.stored == {"quick_scan_cron": "30 3 * * *", "auto_quarantine": False}


@pytest.mark.parametrize("value", [True, False])
async def test_a_saved_value_is_never_changed(shield, value):
    shield.stored["auto_quarantine"] = value
    await _add(shield, _rows(shield.mods.models)["scan"])
    assert await shield.defender.settle_auto_quarantine() is None
    assert shield.stored == {"auto_quarantine": value}


async def test_settling_twice_keeps_the_first_decision(shield):
    assert await shield.defender.settle_auto_quarantine() is False
    await _add(shield, _rows(shield.mods.models)["scan"])
    assert await shield.defender.settle_auto_quarantine() is None
    assert shield.stored == {"auto_quarantine": False}


async def _record(shield, kind: str, settings: dict) -> None:
    await _add(shield, shield.mods.models.ScanRecord(
        id="s1", host_id="h1", host_name="pi", kind=kind, paths=["/tmp"], trigger="schedule", status="running",
        infected=0, started_at=NOW,
    ))
    result = shield.mods.av.ScanResult(status="infected", infected=1, files_scanned=1, findings=[("/tmp/eicar", "Test.Eicar")])
    await shield.defender._record_scan(shield.host, "s1", kind, result, "", 10, settings)


@pytest.mark.parametrize("kind", ["quick", "deep", "watch"])
async def test_scheduled_scan_and_watcher_without_saved_value_leave_findings_open(shield, kind):
    await _record(shield, kind, {})
    assert shield.moved == []
    findings = await shield.defender.list_findings()
    assert [(f["status"], f["note"]) for f in findings] == [("detected", None)]
    assert "Noch nicht in Quarantäne" in shield.notes[0].body


@pytest.mark.parametrize("kind", ["quick", "watch"])
async def test_switched_on_quarantine_still_moves_findings(shield, kind):
    await _record(shield, kind, {"auto_quarantine": True})
    assert len(shield.moved) == 1


@pytest.mark.parametrize(("extra", "may_confirm"), [
    ("", True),
    ("@@scan-size-skipped-0123456789abcdef=1\n", True),
    ("Unusual file names: 1\n", False),
])
async def test_deep_scan_findings_can_be_checked_even_with_unknown_scan_limits(shield, extra, may_confirm):
    scan = _rows(shield.mods.models)["scan"]
    scan.kind = "deep"
    await _add(shield, scan)
    mark = "@@scan-rc-0123456789abcdef="
    output = f"/tmp/fund: Test.Eicar FOUND\n@@scan-limits-unverified-0123456789abcdef\n{extra}{mark}1\n"
    parsed = shield.mods.av.parse_scan_output(output, mark, roots=scan.paths)

    await shield.defender._record_scan(shield.host, scan.id, "deep", parsed, output, 0, {"auto_quarantine": True})

    [stored] = await shield.defender.list_scans(show_output=True)
    [finding] = await shield.defender.list_findings()
    assert (stored["status"], stored["files_scanned"]) == ("infected", None)
    assert "Größenlimits" in stored["error"]
    assert shield.moved == ([finding["id"]] if may_confirm else [])
    assert ("1 in Quarantäne verschoben" in shield.notes[0].body) is may_confirm


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("find") is None, reason="braucht eine POSIX-Shell und find")
async def test_quick_scan_daemon_finding_is_submitted_for_quarantine(shield, tmp_path):
    scan = _rows(shield.mods.models)["scan"]
    infected = tmp_path / "fund"
    infected.touch()
    scan.paths = [str(infected)]
    await _add(shield, scan)
    bin_dir = stubs(tmp_path, {"clamdscan": """[ "$1" != --ping ] || exit 0
for a in "$@"; do
    case $a in --file-list=*) IFS= read -r path < "${a#--file-list=}";; esac
done
test -r "$path" || exit 2
printf '%s: Test.Signature FOUND\n' "$path"
exit 1
""", "clamscan": "exit 99"})
    mark = "@@scan-rc-0123456789abcdef="
    av = shield.mods.av
    cmd = av.build_scan_command(scan.paths, mark=mark, use_clamd=True)
    rc, output = run_sh([SH, "-c", cmd], f"{bin_dir}:/usr/bin:/bin")
    assert rc == 0
    parsed = av.parse_scan_output(output, mark, scan.paths)
    await shield.defender._record_scan(shield.host, scan.id, "quick", parsed, output, 0, {"auto_quarantine": True})

    [stored] = await shield.defender.list_scans(show_output=True)
    [finding] = await shield.defender.list_findings()
    assert (stored["status"], stored["files_scanned"]) == ("infected", None)
    assert "Größenlimits" in stored["error"]
    assert shield.moved == [finding["id"]]


@pytest.mark.parametrize("summary_count", [1, 2], ids=["eindeutig", "mehrdeutig"])
async def test_automatic_quarantine_moves_only_the_confirmed_quick_scan_finding(shield, summary_count):
    await _add(shield, shield.mods.models.ScanRecord(
        id="s1", host_id="h1", host_name="pi", kind="quick", paths=["/tmp"], trigger="schedule",
        status="running", infected=0, started_at=NOW,
    ))
    mark = "@@scan-rc-0123456789abcdef="
    output = (
        "/tmp/gone: Test.Eicar FOUND\n/tmp/confirmed: Test.Eicar FOUND\n"
        "@@scan-clamd-fallback-0123456789abcdef\n"
        "/tmp/confirmed: Test.Eicar FOUND\n"
        "WARNING: Can't open file /tmp/gone: No such file or directory\n"
        f"Scanned files: 1\nInfected files: {summary_count}\nTotal errors: 1\n{mark}1\n"
    )
    result = shield.mods.av.parse_scan_output(output, mark, ["/tmp"])
    await shield.defender._record_scan(shield.host, "s1", "quick", result, output, 0, {"auto_quarantine": True})

    findings = {f["path"]: f for f in await shield.defender.list_findings()}
    assert findings["/tmp/gone"]["note"]
    if summary_count == 1:
        assert shield.moved == [findings["/tmp/confirmed"]["id"]]
        assert findings["/tmp/confirmed"]["note"] is None
        assert "1 in Quarantäne verschoben" in shield.notes[0].body
    else:
        assert shield.moved == [] and findings["/tmp/confirmed"]["note"]


async def test_confirmed_section_reuses_a_finding_quarantined_during_the_scan(shield):
    models = shield.mods.models
    await _add(shield, models.ScanRecord(
        id="s1", host_id="h1", host_name="pi", kind="quick", paths=["/tmp"], trigger="schedule",
        status="running", infected=0, started_at=NOW,
    ))
    await _add(shield, models.FindingRecord(
        id="f1", scan_id="w1", host_id="h1", host_name="pi", path="/tmp/confirmed", signature="Test.Eicar",
        status="quarantined", detected_at=NOW, status_changed_at=NOW,
    ))
    shield.defender._original_path_missing = AsyncMock(return_value=True)
    result = shield.mods.av.ScanResult(
        status="infected", infected=2, findings=[("/tmp/confirmed", "Test.Eicar"), ("/tmp/unsure", "Test.Eicar")],
        unreliable=True, paths_unsure=True, confirmed_paths={"/tmp/confirmed"},
    )

    await shield.defender._record_scan(shield.host, "s1", "quick", result, "", 0, {"auto_quarantine": True})

    shield.defender._original_path_missing.assert_awaited_once_with(shield.host, "/tmp/confirmed")
    findings = await shield.defender.list_findings()
    assert len(findings) == 2 and shield.moved == []
    confirmed, = [finding for finding in findings if finding["path"] == "/tmp/confirmed"]
    assert confirmed["id"] == "f1" and confirmed["scan_id"] == "s1" and confirmed["status"] == "quarantined"
    unsure, = [finding for finding in findings if finding["path"] == "/tmp/unsure"]
    assert unsure["status"] == "detected" and unsure["note"]


async def test_held_note_only_when_quarantine_is_switched_on(shield):
    await _add(shield, shield.mods.models.ScanRecord(
        id="s1", host_id="h1", host_name="pi", kind="quick", paths=["/tmp"], trigger="manual", status="running",
        infected=0, started_at=NOW,
    ))
    result = shield.mods.av.ScanResult(status="infected", infected=1, files_scanned=1, findings=[("/tmp/eicar", "Test.Eicar")])
    await shield.defender._record_scan(shield.host, "s1", "quick", result, "", 10, {}, may_quarantine=False)
    findings = await shield.defender.list_findings()
    assert [f["note"] for f in findings] == [None]


async def test_mixed_sections_only_warn_about_the_unconfirmed_findings(shield):
    from unittest.mock import AsyncMock

    av = shield.mods.av
    await _add(shield, shield.mods.models.ScanRecord(
        id="s1", host_id="h1", host_name="pi", kind="quick", paths=["/tmp", "/srv"], trigger="manual",
        status="running", infected=0, started_at=NOW,
    ))
    partial = av.ScanResult(status="infected", infected=1, findings=[("/tmp/unsicher", "Test")],
                            unreliable=True, paths_unsure=True, ambiguous_output=True)
    complete = av.ScanResult(status="infected", infected=1, findings=[("/srv/bestaetigt", "Test")])
    shield.defender._scan_on_host = AsyncMock(side_effect=[(partial, "", 0), (complete, "", 0)])
    result, output, _ = await shield.defender._quick_scan(shield.host, "s1", ["/tmp", "/srv"], {})
    await shield.defender._record_scan(shield.host, "s1", "quick", result, output, 0, {"auto_quarantine": True})

    findings = {row["path"]: row for row in await shield.defender.list_findings()}
    assert shield.moved == [findings["/srv/bestaetigt"]["id"]]
    scan, = await shield.defender.list_scans(show_output=True)
    for message in (scan["error"], shield.notes[0].body):
        assert "Diese unsicheren Funde wurden nicht automatisch verschoben" in message
        assert "Es wurde nichts automatisch verschoben" not in message
    assert "1 in Quarantäne verschoben" in shield.notes[0].body


async def test_unreadable_finding_after_timeout_keeps_both_messages(shield):
    await _add(shield, shield.mods.models.ScanRecord(
        id="s1", host_id="h1", host_name="pi", kind="deep", paths=["/tmp"], trigger="manual", status="running",
        infected=0, started_at=NOW,
    ))
    mark = "@@scan-rc-0123456789abcdef="
    output = "/tmp/datei\ufffd.log: Test.Signature FOUND\n@@scan-timeout-0123456789abcdef\n"
    result = shield.mods.av.parse_scan_output(output, mark, ["/tmp"], shield.mods.defender.SCAN_TIMEOUTS["deep"])
    await shield.defender._record_scan(shield.host, "s1", "deep", result, output, 0, {"auto_quarantine": True})

    scan, = await shield.defender.list_scans(show_output=True)
    note, = shield.notes
    assert (scan["status"], scan["infected"]) == ("infected", 1)
    assert not await shield.defender.list_findings()
    assert shield.moved == []
    for message in (scan["error"], note.body):
        assert "nach etwa 4 Stunden abgebrochen" in message
        assert "nicht eindeutig lesbar" in message


def test_schema_default_is_off():
    import json

    schema = json.loads((EXT_DIR / "settings.schema.json").read_text(encoding="utf-8"))
    spec = schema["properties"]["auto_quarantine"]
    assert spec["default"] is False
    assert spec["description"].startswith("Ab Werk aus")


@pytest.fixture
async def shield_tables(db_session):
    import importlib.util

    name = "_shield_models_for_auto_quarantine_tests"
    spec = importlib.util.spec_from_file_location(name, EXT_DIR / "src" / "nodvard_deck_ext_shield" / "models.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        conn = await db_session.connection()
        await conn.run_sync(module.Base.metadata.create_all)
        yield module
    finally:
        sys.modules.pop(name, None)


async def _enable_shield(client, db_session, test_settings, before: dict | None = None) -> dict:
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import ExtensionRecord
    from nodvard_deck.services import extensions as extensions_service

    test_settings.extensions_dir = EXT_DIR.parent
    await extensions_service.discover_and_sync(db_session, test_settings)
    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})
    owner = {"Authorization": f"Bearer {login.json()['access_token']}"}
    if before:
        saved = await client.put("/api/v1/extensions/shield/settings", json={"values": before}, headers=owner)
        assert saved.status_code == 200, saved.text
    enabled = await enable_module(client, "/api/v1/extensions/shield/enable", headers=owner)
    assert enabled.status_code == 200, enabled.text
    db_session.expire_all()
    record = await db_session.get(ExtensionRecord, get_extension_runtime().store_id("shield"))
    return dict(record.settings or {})


@pytest.mark.asyncio
async def test_real_app_fresh_installation_starts_with_quarantine_off(client, db_session, test_settings, shield_tables):
    assert (await _enable_shield(client, db_session, test_settings))["auto_quarantine"] is False


@pytest.mark.asyncio
async def test_real_app_setting_saved_before_enabling_keeps_quarantine_off(client, db_session, test_settings, shield_tables):
    settings = await _enable_shield(client, db_session, test_settings, before={"quick_scan_cron": "30 3 * * *"})
    assert settings["quick_scan_cron"] == "30 3 * * *"
    assert settings["auto_quarantine"] is False


@pytest.mark.asyncio
async def test_real_app_installation_with_scans_keeps_quarantine_on(client, db_session, test_settings, shield_tables):
    db_session.add(shield_tables.ScanRecord(
        id="s0", host_id="h1", host_name="pi", kind="quick", paths=["/tmp"], trigger="schedule", status="clean",
        infected=0, started_at=NOW,
    ))
    await db_session.commit()
    assert (await _enable_shield(client, db_session, test_settings))["auto_quarantine"] is True


async def test_a_value_saved_meanwhile_is_kept(shield):
    shield.stored["auto_quarantine"] = True

    async def read_before_the_save():
        return {}

    shield.defender._settings = read_before_the_save
    await shield.defender.settle_auto_quarantine()
    assert shield.stored == {"auto_quarantine": True}


async def test_overview_shows_quarantine_off_without_saved_value(shield):
    assert (await shield.defender.overview(show_output=True))["config"]["auto_quarantine"] is False
