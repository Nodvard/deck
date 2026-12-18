"""Shield: einen Ordner mit vielen Funden ausnehmen und die offenen Funde darin schließen."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nodvard_sdk import Actor
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

SRC = Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"
BIN = "/usr/share/exploitdb-bin-sploits/bin-sploits"
CHAIN = [BIN, "/usr/share/exploitdb-bin-sploits", "/usr/share", "/usr", "/"]
MOUNTINFO = (
    "22 28 0:21 / /sys rw,nosuid,nodev,noexec,relatime shared:7 - sysfs sysfs rw\n"
    "28 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw,errors=remount-ro\n"
    "35 28 0:30 / /run rw,nosuid,nodev shared:5 - tmpfs tmpfs rw,size=401932k,mode=755\n"
    "41 28 8:1 / /boot/efi rw,relatime shared:12 - vfat /dev/sda1 rw,fmask=0077\n"
)


@pytest.fixture
async def shield(monkeypatch):
    global ExcludeRefused
    monkeypatch.syspath_prepend(str(SRC))
    from nodvard_deck_ext_shield.defender import Defender, ExcludeRefused
    from nodvard_deck_ext_shield.models import Base, FindingRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    stored: dict = {"exclude_paths": ["/srv/medien"], "auto_quarantine": True}

    @asynccontextmanager
    async def session():
        async with maker() as s:
            yield s
            await s.commit()

    async def get():
        return dict(stored)

    async def update(key, transform):
        if stored.get("fail"):
            raise RuntimeError("Einstellungen gesperrt")
        stored[key] = transform(stored.get(key))
        await defender.sync_excluded_findings()

    known = {"h1": SimpleNamespace(id="h1"), "h2": SimpleNamespace(id="h2")}

    async def hosts():
        return list(known.values())

    async def host(host_id):
        return known.get(host_id)

    async def ssh_identity(host_id):
        return f"server-key-{host_id}" if host_id in known else None

    # Tests können die Antwort für einen Ordner und seine Eltern bis `/` überschreiben.
    stat: dict = {"out": None, "code": 0, "raise": False, "argv": None, "find": "", "find_code": 0,
            "mounts": MOUNTINFO, "mounts_code": 0}

    @contextmanager
    def read_access(_host):
        yield

    async def run_argv(_host, argv, **_kw):
        if argv[2] == "find":
            return SimpleNamespace(exit_code=stat["find_code"], stdout=stat["find"], stderr="")
        if argv[2] == "cat":
            return SimpleNamespace(exit_code=stat["mounts_code"], stdout=stat["mounts"], stderr="")
        stat["argv"] = argv
        if stat["raise"]:
            raise OSError("keine Verbindung")
        out = stat["out"] if stat["out"] is not None else "755 0 directory\n" * len(argv[6:])
        return SimpleNamespace(exit_code=stat["code"], stdout=out, stderr="")

    ctx = SimpleNamespace(
        db=SimpleNamespace(session=session), settings=SimpleNamespace(get=get, update=update),
        hosts=SimpleNamespace(list=hosts, get=host, ssh_identity=ssh_identity),
        exec=SimpleNamespace(read_access=read_access, run_argv=run_argv),
    )
    rows = [
        ("a", "h1", f"{BIN}/40990.zip"), ("b", "h1", f"{BIN}/sub/41000.zip"), ("c", "h1", f"{BIN}-alt/1.zip"),
        ("d", "h2", f"{BIN}/40990.zip"), ("e", "h1", "/srv/upload/evil.sh"), ("f", "h1", "/srv/*/1.zip"),
    ]
    async with maker() as s:
        for fid, host, path in rows:
            s.add(FindingRecord(id=fid, host_id=host, host_name=host, path=path, signature="X", status="detected",
                                detected_at=datetime.now(UTC)))
        await s.commit()
    defender = Defender(ctx)
    try:
        stored["stat"] = stat
        yield defender, stored
    finally:
        await engine.dispose()
        for name in list(sys.modules):
            if name.startswith("nodvard_deck_ext_shield"):
                del sys.modules[name]


async def _status(defender) -> dict[str, str]:
    return {f["id"]: f["status"] for f in await defender.list_findings()}


@pytest.mark.parametrize("other_bytes", [None, BIN.encode() + b"/file-\xff", BIN.encode() + b"/file-\xfe"])
async def test_removing_folder_exclusion_reopens_each_path_identity(shield, other_bytes):
    from nodvard_deck_ext_shield.defender import REALTIME_UNCHECKED
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    path = f"{BIN}/file-\ufffd"
    async with defender._ctx.db.session() as session:
        row = await session.get(FindingRecord, "a")
        row.path, row.path_bytes = path, BIN.encode() + b"/file-\xff"
        session.add(FindingRecord(
            id="unsure", host_id="h1", host_name="h1", path=path, path_bytes=other_bytes,
            signature="X", status="detected", note=REALTIME_UNCHECKED, detected_at=datetime.now(UTC),
        ))
    stored["exclude_paths"] = [BIN]
    await defender.sync_excluded_findings()
    assert (await _status(defender))["a"] == "ignored"
    assert (await _status(defender))["unsure"] == "detected"
    stored["exclude_paths"] = []
    await defender.sync_excluded_findings()
    statuses = await _status(defender)
    assert statuses["a"] == ("ignored" if other_bytes == BIN.encode() + b"/file-\xff" else "detected")
    assert statuses["unsure"] == "detected"


async def test_removing_folder_exclusion_reopens_colliding_confirmed_paths(shield):
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    async with defender._ctx.db.session() as session:
        for finding_id, suffix in (("a", b"\xff"), ("b", b"\xfe")):
            row = await session.get(FindingRecord, finding_id)
            row.path = f"{BIN}/file-\ufffd"
            row.path_bytes = BIN.encode() + b"/file-" + suffix
    stored["exclude_paths"] = [BIN]
    await defender.sync_excluded_findings()
    assert {key: value for key, value in (await _status(defender)).items() if key in {"a", "b"}} == {
        "a": "ignored", "b": "ignored",
    }
    stored["exclude_paths"] = []
    await defender.sync_excluded_findings()
    statuses = await _status(defender)
    assert statuses["a"] == statuses["b"] == "detected"


async def test_parent_folder_with_findings_only_in_a_child_can_be_excluded(shield):
    defender, stored = shield
    async with defender._ctx.db.session() as session:
        from nodvard_deck_ext_shield.models import FindingRecord

        (await session.get(FindingRecord, "a")).path = f"{BIN}/sub/40990.zip"
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 3, 0)
    assert (await _status(defender))["a"] == "ignored"
    assert stored["exclude_paths"] == ["/srv/medien", BIN]


async def test_closes_findings_below_the_folder_and_adds_it_to_the_exclusions(shield):
    defender, stored = shield
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 3, 0)
    assert await _status(defender) == {"a": "ignored", "b": "ignored", "c": "detected", "d": "ignored", "e": "detected", "f": "detected"}
    assert stored["exclude_paths"] == ["/srv/medien", BIN]
    assert stored["auto_quarantine"] is True


@pytest.mark.parametrize("has_child_finding", [False, True])
async def test_old_file_finding_at_the_folder_path_stays_open(shield, has_child_finding):
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    async with defender._ctx.db.session() as session:
        (await session.get(FindingRecord, "a")).path = BIN
        if not has_child_finding:
            (await session.get(FindingRecord, "b")).status = "ignored"

    if has_child_finding:
        assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 2, 0)
        assert (await _status(defender))["b"] == "ignored"
        assert stored["exclude_paths"] == ["/srv/medien", BIN]
    else:
        with pytest.raises(ExcludeRefused, match="kein Fund offen"):
            await defender.exclude_folder_for_findings("h1", BIN)
        assert stored["exclude_paths"] == ["/srv/medien"]
    assert (await _status(defender))["a"] == "detected"


@pytest.fixture
async def extension(shield, monkeypatch):
    import nodvard_deck_ext_shield as module

    defender, _ = shield
    ctx = MagicMock()
    ctx.settings.get = defender._ctx.settings.get
    ctx.db.session = defender._ctx.db.session
    ctx.hosts = defender._ctx.hosts
    for name in ("register_jobs", "register_check_job", "register_report_job"):
        monkeypatch.setattr(module, name, AsyncMock())
    monkeypatch.setattr(module, "Defender", lambda _ctx: defender)
    extension = module.Extension()
    await extension.setup(ctx)
    return extension, ctx


@pytest.mark.parametrize("folder", [BIN, "/usr/share/exploitdb-bin-sploits", BIN + "/"])
async def test_saved_exclusions_close_findings_on_every_server(shield, extension, monkeypatch, folder):
    defender, stored = shield
    instance, ctx = extension
    stored["exclude_paths"] = [folder]
    await instance.on_settings_changed(ctx, dict(stored))
    excluded = {"a", "b", "d"} if folder != "/usr/share/exploitdb-bin-sploits" else {"a", "b", "c", "d"}
    rows = {r["id"]: r for r in await defender.list_findings()}
    assert set(rows) == set("abcdef")
    assert {key for key, row in rows.items() if row["status"] == "ignored"} == excluded
    assert {row["id"] for row in await defender.list_findings(status="detected")} == set("abcdef") - excluded
    assert all("ausgenommen" in rows[key]["note"] and rows[key]["status_changed_at"] for key in excluded)
    await _assert_open_counts(defender, monkeypatch)


async def test_removing_an_exclusion_reopens_only_its_findings(shield, extension, monkeypatch):
    defender, stored = shield
    instance, ctx = extension
    assert await defender.ignore("e")
    stored["exclude_paths"] = [BIN]
    await instance.on_settings_changed(ctx, dict(stored))
    assert (await _status_all(defender))["a"] == "ignored"
    stored["exclude_paths"] = []
    await instance.on_settings_changed(ctx, dict(stored))
    assert await _status_all(defender) == {key: "ignored" if key == "e" else "detected" for key in "abcdef"}
    await _assert_open_counts(defender, monkeypatch)


async def test_saved_exclusion_does_not_match_a_similar_folder(shield, extension):
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    instance, ctx = extension
    async with defender._ctx.db.session() as session:
        for key, path in [("exact", "/usr/share/a/1.zip"), ("nested", "/usr/share/a/sub/2.zip"), ("next", "/usr/share/ab/3.zip")]:
            session.add(FindingRecord(id=key, host_id="h1", host_name="h1", path=path, signature="X",
                                      status="detected", detected_at=datetime.now(UTC)))
    stored["exclude_paths"] = ["/usr/share/a"]
    await instance.on_settings_changed(ctx, dict(stored))
    status = await _status_all(defender)
    assert status["exact"] == status["nested"] == "ignored"
    assert status["next"] == "detected"


async def test_folder_actions_close_distributed_findings_on_every_server(shield):
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    folders = [f"/usr/share/archive-{i}/files" for i in range(150)]
    async with defender._ctx.db.session() as session:
        for i, folder in enumerate(folders):
            for suffix, host_id, path in (
                ("direct", "h1", f"{folder}/1.zip"),
                ("sub", "h1", f"{folder}/sub/2.zip"),
                ("other", "h2", f"{folder}/1.zip"),
            ):
                session.add(FindingRecord(
                    id=f"bulk-{i}-{suffix}", host_id=host_id, host_name=host_id, path=path,
                    signature="X", status="detected", detected_at=datetime.now(UTC),
                ))
        session.add(FindingRecord(
            id="quarantine", host_id="h1", host_name="h1", path=f"{folders[0]}/sicher.zip",
            signature="X", status="quarantined", detected_at=datetime.now(UTC),
        ))

    for folder in folders:
        assert await defender.exclude_folder_for_findings("h1", folder) == (folder, 3, 0)
    status = await _status_all(defender)
    for i in range(len(folders)):
        assert status[f"bulk-{i}-direct"] == status[f"bulk-{i}-sub"] == "ignored"
        assert status[f"bulk-{i}-other"] == "ignored"
    assert status["quarantine"] == "quarantined"
    assert {key: status[key] for key in "abcdef"} == dict.fromkeys("abcdef", "detected")
    assert stored["exclude_paths"] == ["/srv/medien", *folders]


async def test_a_folder_already_excluded_is_not_added_twice(shield):
    defender, stored = shield
    stored["exclude_paths"] = [BIN + "/"]
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 3, 0)
    assert stored["exclude_paths"] == [BIN + "/"]


async def test_folder_action_closes_reopened_findings_inside_an_excluded_parent(shield):
    defender, stored = shield
    stored["exclude_paths"] = ["/usr/share"]
    await defender.sync_excluded_findings()
    assert await defender.reopen("a") == (True, "")
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 1, 0)
    assert (await _status_all(defender))["a"] == "ignored"


@pytest.mark.parametrize("folder", ["/", "relativ", "/usr/../srv/upload", f"{BIN}\n", "/leer/ohne/funde", BIN + "x", "/usr", "/usr/share", "/srv"])
async def test_refuses_folders_that_are_invalid_or_without_open_findings(shield, folder):
    defender, stored = shield
    with pytest.raises(ExcludeRefused):
        await defender.exclude_folder_for_findings("h1", folder)
    assert set((await _status(defender)).values()) == {"detected"}
    assert stored["exclude_paths"] == ["/srv/medien"]


async def test_findings_stay_open_when_saving_the_exclusion_fails(shield):
    defender, stored = shield
    stored["fail"] = True
    with pytest.raises(RuntimeError):
        await defender.exclude_folder_for_findings("h1", BIN)
    assert set((await _status(defender)).values()) == {"detected"}


async def test_the_exclusion_closes_findings_on_every_server(shield, monkeypatch):
    defender, stored = shield
    await defender.exclude_folder_for_findings("h1", BIN)
    assert (await _status(defender))["d"] == "ignored"
    assert BIN in stored["exclude_paths"]
    await _assert_open_counts(defender, monkeypatch)


async def test_pentest_template_covers_the_reported_exploitdb_folder(shield, monkeypatch):
    defender, stored = shield
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDES_KIND
    from nodvard_deck_ext_shield.patching import load_baseline

    async def status(_host, *, refresh=False, **_kwargs):
        return {"os_id": "kali"}

    monkeypatch.setattr(defender, "host_status", status)
    folders, closed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    assert BIN in folders
    assert closed == 2
    assert await _status_all(defender) == {
        "a": "ignored", "b": "ignored", "c": "detected", "d": "detected", "e": "detected", "f": "detected",
    }
    assert (await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND))["folders"] == folders
    assert stored["exclude_paths"] == ["/srv/medien"]

    assert await defender.set_pentest_tool_excludes("h1", "kali", enabled=False) == (folders, 2)
    assert set((await _status_all(defender)).values()) == {"detected"}
    assert await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND) == {}


@pytest.mark.parametrize("problem", ["writable", "mount", "permission", "missing", "removed"])
async def test_pentest_checks_tool_folders_before_saving_them(shield, monkeypatch, problem):
    from nodvard_deck_ext_shield.defender import (
        PENTEST_EXCLUDES_KIND,
        PENTEST_TOOL_FOLDERS,
    )
    from nodvard_deck_ext_shield.patching import load_baseline

    defender, _ = shield
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    run_argv = defender._ctx.exec.run_argv
    if problem == "removed":
        _, closed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
        assert closed == 2

    async def run(host, argv, **kwargs):
        if argv[2] == "stat" and argv[6] == BIN and problem in {"permission", "missing", "removed"}:
            if problem == "removed":
                errors = "".join(f"stat: cannot statx '{folder}': No such file or directory\n" for folder in CHAIN[:2])
                return SimpleNamespace(exit_code=1, stdout="755 0 directory\n" * 3, stderr=errors)
            error = "Permission denied" if problem == "permission" else "No such file or directory"
            return SimpleNamespace(exit_code=1, stdout="755 0 directory\n" * 4,
                                   stderr=f"stat: cannot statx '{BIN}': {error}\n")
        if argv[2:4] == ["find", BIN] and problem == "writable":
            return SimpleNamespace(exit_code=0, stdout=f"{BIN}/cache\n", stderr="")
        if argv[2] == "cat" and problem == "mount":
            return SimpleNamespace(exit_code=0, stdout=f"{MOUNTINFO}50 28 0:30 / {BIN}/mounted rw - tmpfs tmpfs rw\n",
                                   stderr="")
        return await run_argv(host, argv, **kwargs)

    monkeypatch.setattr(defender._ctx.exec, "run_argv", run)
    if problem in {"missing", "removed"}:
        folders, closed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
        assert folders == [folder for folder in PENTEST_TOOL_FOLDERS["kali"] if folder != BIN]
        assert closed == 0
        assert await defender.pentest_tool_folders("h1") == folders
    else:
        with pytest.raises(ExcludeRefused):
            await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
        assert await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND) is None
    assert set((await _status_all(defender)).values()) == {"detected"}


@pytest.mark.parametrize("kind", ["quick", "watch"])
@pytest.mark.parametrize("auto_quarantine", [False, True])
async def test_disabling_pentest_exclusions_reopens_a_file_recreated_after_quarantine(
    shield, monkeypatch, kind, auto_quarantine,
):
    from nodvard_deck_ext_shield import defender as module
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDES_KIND
    from nodvard_deck_ext_shield.patching import load_baseline

    defender, stored = shield
    host = SimpleNamespace(id="h1", name="kali", display_name="Kali")
    path = f"{BIN}/40990.zip"
    now = datetime.now(UTC)
    monkeypatch.setattr(module, "_now", lambda: now)

    async def run(_host, command, **_kwargs):
        mark = re.search(r"@@scan-rc-[0-9a-f]{16}=", command)
        if mark is None:
            return SimpleNamespace(exit_code=0, stdout="", stderr="")
        return SimpleNamespace(
            exit_code=1, stderr="",
            stdout=f"{path}: Test.NewSignature FOUND\nScanned files: 1\nInfected files: 1\n{mark.group()}1\n",
        )

    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    monkeypatch.setattr(defender._ctx.hosts, "get", AsyncMock(return_value=host))
    remote = AsyncMock(side_effect=run)
    monkeypatch.setattr(defender._ctx.exec, "run", remote, raising=False)
    for attr, method in (("audit", "log"), ("notify", "send"), ("ws", "broadcast")):
        monkeypatch.setattr(defender._ctx, attr, SimpleNamespace(**{method: AsyncMock()}), raising=False)

    ok, message = await defender.quarantine("a", actor=None)
    assert ok, message
    older = await defender.finding("a")
    assert older["status"] == "quarantined"
    now += timedelta(seconds=1)
    ids = await defender.start_scans([host], kind, paths=[BIN], trigger="manual", wait=True, auto_quarantine=False)
    assert len(ids) == 1
    newer, = [f for f in await defender.list_findings(status="detected") if f["host_id"] == host.id and f["path"] == path]
    assert newer["scan_id"] == ids[0]

    folders, closed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    assert closed == 2
    assert (await defender.finding(newer["id"]))["status"] == "ignored"
    assert await defender.set_pentest_tool_excludes("h1", "kali", enabled=False) == (folders, 2)
    assert await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND) == {}
    reopened = await defender.finding(newer["id"])
    assert reopened["status"] == "detected" and reopened["note"] is None

    stored["auto_quarantine"] = auto_quarantine
    defender._ctx.notify.send.reset_mock()
    remote.reset_mock()
    ids = await defender.start_scans([host], kind, paths=[BIN], trigger="manual", wait=True)
    assert len(ids) == 1
    following = await defender.finding(newer["id"])
    assert following["status"] == ("quarantined" if auto_quarantine else "detected")
    assert following["scan_id"] == ids[0]
    assert await defender.finding("a") == older
    defender._ctx.notify.send.assert_awaited_once()
    assert remote.await_count == (2 if auto_quarantine else 1)


@pytest.mark.parametrize("kind", ["quick", "watch"])
@pytest.mark.parametrize("auto_quarantine", [False, True])
@pytest.mark.parametrize("quarantined", [False, True])
async def test_disabling_pentest_exclusions_skips_a_file_with_an_active_historical_finding(
    shield, monkeypatch, quarantined, auto_quarantine, kind,
):
    defender, stored = shield
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDES_KIND
    from nodvard_deck_ext_shield.patching import load_baseline

    host = SimpleNamespace(id="h1", name="kali", display_name="Kali")
    path = f"{BIN}/40990.zip"
    stored["auto_quarantine"] = False
    file_present = True

    async def status(_host, *, refresh=False, **_kwargs):
        return {"os_id": "kali"}

    async def run(_host, command, **_kwargs):
        nonlocal file_present

        assert file_present
        mark = re.search(r"@@scan-rc-[0-9a-f]{16}=", command)
        if mark is None:
            file_present = False
            return SimpleNamespace(exit_code=0, stdout="", stderr="")
        return SimpleNamespace(
            exit_code=1, stderr="",
            stdout=f"{path}: Test.NewSignature FOUND\nScanned files: 1\nInfected files: 1\n{mark.group()}1\n",
        )

    monkeypatch.setattr(defender, "host_status", status)
    monkeypatch.setattr(defender._ctx.hosts, "get", AsyncMock(return_value=host))
    remote = AsyncMock(side_effect=run)
    monkeypatch.setattr(defender._ctx.exec, "run", remote, raising=False)
    for attr, method in (("audit", "log"), ("notify", "send"), ("ws", "broadcast")):
        monkeypatch.setattr(defender._ctx, attr, SimpleNamespace(**{method: AsyncMock()}), raising=False)

    assert await defender.ignore("a")
    scan_ids = await defender.start_scans([host], kind, paths=[BIN], trigger="manual", wait=True)
    assert len(scan_ids) == 1
    newer, = [f for f in await defender.list_findings(status="detected") if f["host_id"] == host.id and f["path"] == path]
    assert newer["signature"] == "Test.NewSignature"
    assert newer["scan_id"] == scan_ids[0]
    folders, closed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    assert closed == 2
    assert (await defender.finding(newer["id"]))["status"] == "ignored"
    assert await defender.reopen("a") == (True, "")
    if quarantined:
        remote.reset_mock()
        ok, message = await defender.quarantine("a", actor=None)
        assert ok, message
        remote.assert_awaited_once()
    older = await defender.finding("a")
    newer_before = await defender.finding(newer["id"])

    assert await defender.set_pentest_tool_excludes("h1", "kali", enabled=False) == (folders, 1)
    assert await defender.finding("a") == older
    assert older["status"] == ("quarantined" if quarantined else "detected")
    assert await defender.finding(newer["id"]) == newer_before
    assert (await defender.finding("b"))["status"] == "detected"
    assert await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND) == {}

    file_present = True
    stored["auto_quarantine"] = auto_quarantine
    defender._ctx.notify.send.reset_mock()
    remote.reset_mock()
    scan_ids = await defender.start_scans([host], kind, paths=[BIN], trigger="manual", wait=True)
    assert len(scan_ids) == 1
    following, = [
        f for f in await defender.list_findings()
        if f["path"] == path and f["scan_id"] == scan_ids[0]
        and f["status"] == ("quarantined" if auto_quarantine else "detected")
    ]
    assert following["id"] != newer["id"]
    if quarantined:
        assert await defender.finding("a") == older
    else:
        assert following["id"] == "a"
    defender._ctx.notify.send.assert_awaited_once()
    assert remote.await_count == (2 if auto_quarantine else 1)
    assert file_present is not auto_quarantine


@pytest.mark.parametrize("kind", ["quick", "deep", "custom", "watch"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_pentest_changes_are_refused_until_a_running_scan_finishes(shield, monkeypatch, kind, enabled):
    defender, stored = shield
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDES_KIND
    from nodvard_deck_ext_shield.models import ScanRecord
    from nodvard_deck_ext_shield.patching import load_baseline

    host = SimpleNamespace(id="h1", name="kali", display_name="Kali")
    started, finish = asyncio.Event(), asyncio.Event()
    finding_path = "/usr/share/exploitdb/new.rb" if enabled else "/usr/share/exploitdb-malware/new.rb"

    async def status(_host, *, refresh=False, **_kwargs):
        return {"os_id": "kali"}

    async def run(_host, command, **_kwargs):
        mark = re.search(r"@@scan-rc-[0-9a-f]{16}=", command).group()
        started.set()
        await finish.wait()
        return SimpleNamespace(
            exit_code=1, stderr="",
            stdout=f"{finding_path}: Test.Signature FOUND\nScanned files: 1\nInfected files: 1\n{mark}1\n",
        )

    monkeypatch.setattr(defender, "host_status", status)
    monkeypatch.setattr(defender._ctx.hosts, "get", AsyncMock(return_value=host))
    monkeypatch.setattr(defender._ctx.exec, "run", run, raising=False)
    for attr, method in (("audit", "log"), ("notify", "send"), ("ws", "broadcast")):
        monkeypatch.setattr(defender._ctx, attr, SimpleNamespace(**{method: AsyncMock()}), raising=False)
    quarantine = AsyncMock(return_value=(True, ""))
    monkeypatch.setattr(defender, "quarantine", quarantine)
    if not enabled:
        await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    before = await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND)
    findings = await defender.list_findings()
    stored["auto_quarantine"] = enabled
    task = asyncio.create_task(defender.start_scans([host], kind, paths=["/usr/share"], trigger="manual", wait=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(ExcludeRefused, match="Scan"):
            await defender.set_pentest_tool_excludes("h1", "kali", enabled=enabled)
        assert await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND) == before
        assert await defender.list_findings() == findings
    finally:
        finish.set()
        ids = await asyncio.wait_for(task, timeout=2)
    async with defender._ctx.db.session() as session:
        assert (await session.get(ScanRecord, ids[0])).status == "infected"
    if enabled:
        assert any(f["path"] == finding_path for f in await defender.list_findings())
        quarantine.assert_awaited_once()
    else:
        quarantine.assert_not_awaited()
    await defender.set_pentest_tool_excludes("h1", "kali", enabled=enabled)
    assert bool((await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND)).get("folders")) is enabled


async def test_a_scan_does_not_start_during_a_pentest_change(shield, monkeypatch):
    defender, _ = shield
    from nodvard_deck_ext_shield.models import ScanRecord
    from sqlalchemy import select

    started, finish = asyncio.Event(), asyncio.Event()

    async def status(_host, *, refresh=False, **_kwargs):
        started.set()
        await finish.wait()
        return {"os_id": "kali"}

    monkeypatch.setattr(defender, "host_status", status)
    scan = AsyncMock()
    monkeypatch.setattr(defender, "_run_scan", scan)
    monkeypatch.setattr(defender._ctx, "ws", SimpleNamespace(broadcast=AsyncMock()), raising=False)
    host = SimpleNamespace(id="h1", name="kali", display_name="Kali")
    task = asyncio.create_task(defender.set_pentest_tool_excludes("h1", "kali", enabled=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert await defender.start_scans([host], "deep", paths=["/usr/share"], trigger="manual", wait=True) == []
        scan.assert_not_awaited()
        async with defender._ctx.db.session() as session:
            assert (await session.execute(select(ScanRecord))).scalars().all() == []
    finally:
        finish.set()
        await asyncio.wait_for(task, timeout=2)
    assert len(await defender.start_scans([host], "deep", paths=["/usr/share"], trigger="manual", wait=True)) == 1
    scan.assert_awaited_once()


@pytest.mark.parametrize("pentest", [False, True])
@pytest.mark.parametrize("raises", [False, True])
async def test_a_failed_quarantine_preserves_a_concurrent_folder_exclusion(shield, monkeypatch, pentest, raises):
    defender, _ = shield
    started, finish = asyncio.Event(), asyncio.Event()

    async def run(_host, _command, **_kwargs):
        started.set()
        await finish.wait()
        if raises:
            raise OSError("Quarantäne nicht möglich")
        return SimpleNamespace(exit_code=1, stdout="Quarantäne nicht möglich", stderr="")

    async def status(_host, *, refresh=False, **_kwargs):
        return {"os_id": "kali"}

    monkeypatch.setattr(defender._ctx.exec, "run", run, raising=False)
    monkeypatch.setattr(defender._ctx, "audit", SimpleNamespace(log=AsyncMock()), raising=False)
    monkeypatch.setattr(defender, "host_status", status)
    task = asyncio.create_task(defender.quarantine("a", actor=None))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if pentest:
            await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
        else:
            await defender.exclude_folder_for_findings("h1", BIN)
        assert (await defender.finding("a"))["status"] == "ignored"
    finally:
        finish.set()
        ok, message = await asyncio.wait_for(task, timeout=2)
    assert not ok and "Quarantäne nicht möglich" in message
    if pentest:
        _, reopened = await defender.set_pentest_tool_excludes("h1", "kali", enabled=False)
    else:
        reopened = await defender.reopen_folder("h1", BIN)
    assert reopened == 2
    assert (await defender.finding("a"))["status"] == "detected"


@pytest.mark.parametrize("folder", [False, True])
@pytest.mark.parametrize("raises", [False, True])
async def test_a_failed_quarantine_cannot_overwrite_an_exclusion_after_a_stale_read(
    shield, monkeypatch, folder, raises,
):
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDED_NOTE
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, _ = shield
    original_session = defender._ctx.db.session
    waiting, resume = asyncio.Event(), asyncio.Event()
    task = None
    scan_note = "Scan abgebrochen."
    async with original_session() as current:
        row = await current.get(FindingRecord, "a")
        row.note = scan_note

    @asynccontextmanager
    async def session():
        async with original_session() as current:
            execute = current.execute

            async def delayed_execute(statement, *args, **kwargs):
                if asyncio.current_task() is task and statement.is_update and not waiting.is_set():
                    waiting.set()
                    await asyncio.wait_for(resume.wait(), timeout=5)
                return await execute(statement, *args, **kwargs)

            monkeypatch.setattr(current, "execute", delayed_execute)
            yield current

    async def run(_host, _command, **_kwargs):
        if raises:
            raise OSError("Quarantäne nicht möglich")
        return SimpleNamespace(exit_code=1, stdout="Quarantäne nicht möglich", stderr="")

    monkeypatch.setattr(defender._ctx.db, "session", session)
    monkeypatch.setattr(defender._ctx.exec, "run", run, raising=False)
    monkeypatch.setattr(defender._ctx, "audit", SimpleNamespace(log=AsyncMock()), raising=False)
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    try:
        task = asyncio.create_task(defender.quarantine("a", actor=None))
        await asyncio.wait_for(waiting.wait(), timeout=5)
        if folder:
            folders, closed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
            assert closed == 2
        else:
            assert await defender.ignore("a")
        excluded = await defender.finding("a")
        assert excluded["status"] == "ignored"
        assert excluded["note"] == (PENTEST_EXCLUDED_NOTE.format(folder=BIN) if folder else scan_note)
        resume.set()
        ok, message = await asyncio.wait_for(task, timeout=5)
        assert not ok and "Quarantäne nicht möglich" in message
        assert await defender.finding("a") == excluded
        if folder:
            assert await defender.set_pentest_tool_excludes("h1", "kali", enabled=False) == (folders, 2)
            reopened = await defender.finding("a")
            assert reopened["status"] == "detected" and reopened["note"] is None
    finally:
        resume.set()
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_quarantine_failure_keeps_a_note_changed_after_reading(shield, monkeypatch):
    from sqlalchemy import update

    from nodvard_deck_ext_shield.models import FindingRecord

    defender, _ = shield
    original_session = defender._ctx.db.session
    changed = False

    @asynccontextmanager
    async def session():
        nonlocal changed

        async with original_session() as current:
            get = current.get

            async def stale_get(entity, ident, **kwargs):
                nonlocal changed

                row = await get(entity, ident, **kwargs)
                if not changed and entity is FindingRecord:
                    changed = True
                    await current.execute(
                        update(FindingRecord).where(FindingRecord.id == ident).values(note="Scan abgebrochen.")
                        .execution_options(synchronize_session=False)
                    )
                return row

            monkeypatch.setattr(current, "get", stale_get)
            yield current

    monkeypatch.setattr(defender._ctx.db, "session", session)
    assert await defender._note_quarantine_failure("a", "Quarantäne fehlgeschlagen: keine Verbindung")
    finding = await defender.finding("a")
    assert finding["status"] == "detected"
    assert "Scan abgebrochen." in finding["note"]
    assert "Quarantäne fehlgeschlagen: keine Verbindung" in finding["note"]


async def test_a_timeout_follow_up_cannot_overwrite_a_concurrent_pentest_exclusion(shield, monkeypatch, tmp_path):
    from nodvard_deck.config import Settings
    from nodvard_deck.db.session import create_engine_for
    from nodvard_deck_ext_shield import defender as module
    from nodvard_deck_ext_shield.antivirus import NO_ROOT
    from nodvard_deck_ext_shield.models import Base, FindingRecord

    defender, _ = shield
    async with defender._ctx.db.session() as session:
        original = await session.get(FindingRecord, "a")
    engine = create_engine_for(Settings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'follow.db'}"))
    waiting, resume = asyncio.Event(), asyncio.Event()
    follow = None

    async def pause_follow():
        waiting.set()
        await asyncio.wait_for(resume.wait(), timeout=5)

    class RacingSession(AsyncSession):
        async def get(self, entity, ident, **kwargs):
            row = await super().get(entity, ident, **kwargs)
            if asyncio.current_task() is follow and entity is FindingRecord:
                await pause_follow()
            return row

        async def execute(self, statement, *args, **kwargs):
            if asyncio.current_task() is follow and statement.is_update:
                await pause_follow()
            return await super().execute(statement, *args, **kwargs)

    maker = async_sessionmaker(engine, class_=RacingSession, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with maker.begin() as current:
            yield current

    async def run(_host, command, **_kwargs):
        nonlocal follow
        if "quarantine-state" in command:
            follow = asyncio.current_task()
            return SimpleNamespace(exit_code=1, stdout=NO_ROOT, stderr="")
        raise TimeoutError

    monkeypatch.setattr(module, "QUARANTINE_FOLLOW_INTERVAL_S", 0)
    monkeypatch.setattr(defender._ctx.db, "session", session)
    monkeypatch.setattr(defender._ctx.exec, "run", run, raising=False)
    monkeypatch.setattr(defender._ctx, "audit", SimpleNamespace(log=AsyncMock()), raising=False)
    monkeypatch.setattr(defender._ctx, "ws", SimpleNamespace(broadcast=AsyncMock()), raising=False)
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    task = None
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with session() as current:
            await current.merge(original)

        ok, message = await defender.quarantine("a", actor=None)
        assert not ok and "Deck sieht bis" in message
        task, _ = defender._quarantine_follow["a"]
        await asyncio.wait_for(waiting.wait(), timeout=5)
        folders, closed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
        assert closed == 1
        resume.set()
        await asyncio.wait_for(task, timeout=5)
        assert (await defender.finding("a"))["note"] == module.PENTEST_EXCLUDED_NOTE.format(folder=BIN)
        assert await defender.set_pentest_tool_excludes("h1", "kali", enabled=False) == (folders, 1)
        assert (await defender.finding("a"))["status"] == "detected"
    finally:
        resume.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


@pytest.mark.parametrize("enabled", [False, True])
async def test_pentest_changes_require_switching_realtime_to_interval_first(shield, monkeypatch, enabled):
    defender, _ = shield
    from nodvard_deck_ext_shield import realtime as rt
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDES_KIND
    from nodvard_deck_ext_shield.patching import load_baseline, save_baseline

    async def status(_host, *, refresh=False, **_kwargs):
        return {"os_id": "kali"}

    monkeypatch.setattr(defender, "host_status", status)
    if not enabled:
        await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    before = await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND)
    findings = await defender.list_findings()
    await save_baseline(defender._ctx, "h1", rt.STATE_KIND, {"enabled": True})
    with pytest.raises(ExcludeRefused, match="Intervall"):
        await defender.set_pentest_tool_excludes("h1", "kali", enabled=enabled)
    assert await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND) == before
    assert await defender.list_findings() == findings
    await save_baseline(defender._ctx, "h1", rt.STATE_KIND, {"enabled": False})
    _, changed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=enabled)
    assert changed == 2


async def test_pentest_tool_folders_only_close_matching_findings_on_that_server(shield, monkeypatch):
    defender, _stored = shield
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDES_KIND
    from nodvard_deck_ext_shield.models import FindingRecord
    from nodvard_deck_ext_shield.patching import load_baseline

    async def status(host, *, refresh=False, **_kwargs):
        return {"os_id": "kali" if host.id == "h1" else "debian"}

    monkeypatch.setattr(defender, "host_status", status)
    async with defender._ctx.db.session() as session:
        for n in range(300):
            path = f"/usr/share/exploitdb/exploits/{n}.rb" if n < 298 else f"/home/user/{n}.rb"
            session.add(FindingRecord(
                id=f"bulk-{n}", host_id="h1", host_name="kali", path=path, signature="X", status="detected",
                detected_at=datetime.now(UTC),
            ))
        session.add(FindingRecord(
            id="other-server", host_id="h2", host_name="debian", path="/usr/share/exploitdb/exploits/1.rb",
            signature="X", status="detected", detected_at=datetime.now(UTC),
        ))

    folders, changed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    assert "/usr/share/exploitdb" in folders
    assert changed == 300
    statuses = await _status_all(defender)
    assert statuses["a"] == statuses["b"] == "ignored"
    assert statuses["c"] == statuses["d"] == "detected"
    assert statuses["bulk-0"] == "ignored"
    assert statuses["bulk-299"] == "detected"
    assert statuses["other-server"] == "detected"
    assert (await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND))["folders"] == folders

    _folders, reopened = await defender.set_pentest_tool_excludes("h1", "kali", enabled=False)
    assert reopened == 300
    statuses = await _status_all(defender)
    assert set(statuses.values()) == {"detected"}


@pytest.mark.skipif(sys.platform != "linux", reason="Benötigt Linux-Dateirechte und GNU find.")
@pytest.mark.parametrize("mode", [0o664, 0o646])
async def test_pentest_exclusion_refuses_a_writable_file(shield, monkeypatch, tmp_path, mode):
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDES_KIND, PENTEST_TOOL_FOLDERS
    from nodvard_deck_ext_shield.patching import load_baseline

    defender, _ = shield
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    monkeypatch.setitem(PENTEST_TOOL_FOLDERS, "kali", (BIN,))
    tmp_path.chmod(0o755)
    file = tmp_path / "40990.zip"
    file.write_text("Testdatei", encoding="utf-8")
    file.chmod(mode)
    remote_argv = defender._ctx.exec.run_argv

    async def run_argv(host, argv, **kwargs):
        if argv[2] != "find":
            return await remote_argv(host, argv, **kwargs)
        command = argv.copy()
        command[3] = str(tmp_path)
        command[command.index("-uid") + 1] = str(os.getuid())
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=5)
        return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr)

    monkeypatch.setattr(defender._ctx.exec, "run_argv", run_argv)
    with pytest.raises(ExcludeRefused, match="Datei"):
        await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    assert await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND) is None
    assert (await _status(defender))["a"] == "detected"


async def test_pentest_folder_button_is_refused_for_other_os_ids(shield, monkeypatch):
    defender, _stored = shield

    async def status(_host, *, refresh=False, **_kwargs):
        return {"os_id": "debian"}

    monkeypatch.setattr(defender, "host_status", status)
    with pytest.raises(ExcludeRefused, match="Pentest-System"):
        await defender.set_pentest_tool_excludes("h1", "debian", enabled=True)


@pytest.mark.parametrize("enabled", [False, True])
async def test_pentest_exclusions_and_findings_roll_back_together(shield, monkeypatch, enabled):
    defender, _ = shield
    from sqlalchemy import event

    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDES_KIND
    from nodvard_deck_ext_shield.models import FindingRecord
    from nodvard_deck_ext_shield.patching import load_baseline

    async def status(_host, *, refresh=False, **_kwargs):
        return {"os_id": "kali"}

    monkeypatch.setattr(defender, "host_status", status)
    async with defender._ctx.db.session() as session:
        for fid in ("a", "b"):
            (await session.get(FindingRecord, fid)).path = f"/usr/share/exploitdb/exploits/{fid}.rb"
    if not enabled:
        await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    baseline = await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND)
    findings = await defender.list_findings()

    def fail_after_update(_mapper, _connection, _target):
        raise RuntimeError("Fundzustand konnte nicht gespeichert werden")

    event.listen(FindingRecord, "after_update", fail_after_update)
    try:
        with pytest.raises(RuntimeError, match="Fundzustand"):
            await defender.set_pentest_tool_excludes("h1", "kali", enabled=enabled)
    finally:
        event.remove(FindingRecord, "after_update", fail_after_update)

    assert await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND) == baseline
    assert await defender.list_findings() == findings
    _folders, changed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=enabled)
    assert changed == 2
    assert (await _status_all(defender))["a"] == ("ignored" if enabled else "detected")


@pytest.mark.parametrize("os_id", ["debian", "kali", ""])
async def test_pentest_exclusions_can_be_disabled_after_an_os_change(shield, monkeypatch, os_id):
    defender, _ = shield
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDES_KIND
    from nodvard_deck_ext_shield.models import FindingRecord
    from nodvard_deck_ext_shield.patching import load_baseline

    async def status(_host, *, refresh=False, **_kwargs):
        return {"os_id": "kali"}

    monkeypatch.setattr(defender, "host_status", status)
    async with defender._ctx.db.session() as session:
        (await session.get(FindingRecord, "a")).path = "/usr/share/exploitdb/exploits/1.rb"
    folders, closed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    assert closed == 2
    assert (await _status_all(defender))["a"] == "ignored"

    async def unavailable(_host, *, refresh=False):
        pytest.fail("Zum Abschalten ist keine erneute Systemerkennung nötig.")

    monkeypatch.setattr(defender, "host_status", unavailable)
    assert await defender.set_pentest_tool_excludes("h1", os_id, enabled=False) == (folders, 2)
    assert await load_baseline(defender._ctx, "h1", PENTEST_EXCLUDES_KIND) == {}
    assert (await _status_all(defender))["a"] == "detected"


async def test_a_literal_star_folder_does_not_widen_to_its_parent(shield):
    defender, stored = shield
    with pytest.raises(ExcludeRefused):
        await defender.exclude_folder_for_findings("h1", "/srv/*")
    assert (await _status(defender))["f"] == "detected"
    assert stored["exclude_paths"] == ["/srv/medien"]


async def test_a_literal_star_folder_with_findings_in_the_parent_changes_nothing(shield):
    defender, stored = shield
    async with defender._ctx.db.session() as s:
        from nodvard_deck_ext_shield.models import FindingRecord

        for fid, path in [("g", "/srv/*/2.zip"), ("h", "/srv/direkt.zip")]:
            s.add(FindingRecord(id=fid, host_id="h1", host_name="h1", path=path, signature="X", status="detected",
                                detected_at=datetime.now(UTC)))
    for folder in ("/srv/*", "/srv/*/", "/srv/**"):
        with pytest.raises(ExcludeRefused):
            await defender.exclude_folder_for_findings("h1", folder)
    assert set((await _status(defender)).values()) == {"detected"}
    assert stored["exclude_paths"] == ["/srv/medien"]


@pytest.mark.parametrize("folder", ["/srv/*/.", "/srv/*", "/srv/./", "/srv//x", "/srv/x/..", "/srv/upload/", "/srv/./upload", "/srv//upload"])
async def test_only_a_folder_in_normal_form_is_accepted(shield, folder):
    defender, stored = shield
    async with defender._ctx.db.session() as s:
        from nodvard_deck_ext_shield.models import FindingRecord

        s.add(FindingRecord(id="g", host_id="h1", host_name="h1", path="/srv/*/1.zip", signature="X", status="detected",
                            detected_at=datetime.now(UTC)))
    with pytest.raises(ExcludeRefused):
        await defender.exclude_folder_for_findings("h1", folder)
    assert set((await _status(defender)).values()) == {"detected"}
    assert stored["exclude_paths"] == ["/srv/medien"]


PROTECTED = [
    "/tmp", "/var/tmp", "/dev/shm", "/run", "/etc", "/root", "/home", "/boot", "/bin", "/sbin", "/lib", "/lib64",
    "/usr", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/lib64", "/usr/local/bin", "/var/www", "/srv",
    "/tmp/ablage", "/var/tmp/x", "/dev/shm/x", "/etc/cron.d", "/root/.cache", "/home/anna", "/var/www/html",
    "/usr/share", "/usr/lib/x86_64-linux-gnu", "/srv/upload", "/lib/modules", "/usr/local/bin/tools",
]


@pytest.mark.parametrize("folder", PROTECTED)
async def test_system_folders_and_their_first_level_are_refused(shield, folder):
    defender, stored = shield
    async with defender._ctx.db.session() as s:
        from nodvard_deck_ext_shield.models import FindingRecord

        s.add(FindingRecord(id="g", host_id="h1", host_name="h1", path=f"{folder}/1.zip", signature="X", status="detected",
                            detected_at=datetime.now(UTC)))
    with pytest.raises(ExcludeRefused, match="Systemordner"):
        await defender.exclude_folder_for_findings("h1", folder)
    assert stored["stat"]["argv"] is None
    assert stored["exclude_paths"] == ["/srv/medien"]
    assert (await _status(defender))["g"] == "detected"


async def test_the_folder_from_the_user_report_is_still_accepted(shield):
    defender, stored = shield
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 3, 0)
    assert stored["stat"]["argv"] == ["env", "LC_ALL=C", "stat", "-c", "%a %u %F", "--", *CHAIN]


def _chain(*lines: str) -> str:
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("answer", [
    {"out": _chain("1777 0 directory", *["755 0 directory"] * 4)},
    {"out": _chain("777 0 directory", *["755 0 directory"] * 4)},
    {"out": _chain("757 0 directory", *["755 0 directory"] * 4)},
    {"out": _chain("775 0 directory", *["755 0 directory"] * 4)},
    {"out": _chain("770 0 directory", *["755 0 directory"] * 4)},
    {"out": _chain("755 33 directory", *["755 0 directory"] * 4)},
    {"out": _chain("755 1000 directory", *["755 0 directory"] * 4)},
    {"out": _chain("755 0 directory", "755 0 directory", "775 0 directory", "755 0 directory", "755 0 directory")},
    {"out": _chain("755 0 directory", "755 0 directory", "755 0 directory", "755 1000 directory", "755 0 directory")},
    {"out": _chain("755 0 directory", "755 0 directory", "755 0 directory", "755 0 directory", "1777 0 directory")},
    {"out": _chain("755 0 symbolic link", *["755 0 directory"] * 4)},
    {"out": _chain("755 0 directory", "755 0 symbolic link", "755 0 directory", "755 0 directory", "755 0 directory")},
    {"out": _chain("755 0 directory", "755 0 directory", "755 0 directory", "755 0 symbolic link", "755 0 directory")},
    {"out": _chain("755 0 directory", "755 0 directory", "755 0 directory", "755 0 directory", "755 0 symbolic link")},
    {"out": _chain("644 0 regular file", *["755 0 directory"] * 4)},
    {"out": _chain("755 0 directory", *["755 0 directory"] * 3)},
    {"out": "", "code": 1}, {"out": "stat: cannot statx: No such file or directory\n", "code": 1},
    {"out": "755 directory\n" * 5}, {"out": "755\n"}, {"out": "Ordner\n"}, {"raise": True},
])
async def test_a_folder_others_can_write_to_or_with_unknown_rights_is_refused(shield, answer):
    defender, stored = shield
    stored["stat"].update(answer)
    with pytest.raises(ExcludeRefused):
        await defender.exclude_folder_for_findings("h1", BIN)
    assert set((await _status(defender)).values()) == {"detected"}
    assert stored["exclude_paths"] == ["/srv/medien"]


async def test_a_folder_owned_by_a_service_account_is_refused_with_its_path(shield):
    defender, _ = shield
    folder = "/data/uploads/a"
    async with defender._ctx.db.session() as s:
        from nodvard_deck_ext_shield.models import FindingRecord

        s.add(FindingRecord(id="g", host_id="h1", host_name="h1", path=f"{folder}/1.zip", signature="X", status="detected",
                            detected_at=datetime.now(UTC)))
    defender_stat = shield[1]["stat"]
    defender_stat["out"] = _chain("755 33 directory", "755 0 directory", "755 0 directory", "755 0 directory")
    with pytest.raises(ExcludeRefused, match=r"/data/uploads/a gehört nicht root"):
        await defender.exclude_folder_for_findings("h1", folder)
    assert defender_stat["argv"][-4:] == [folder, "/data/uploads", "/data", "/"]


async def test_a_nested_folder_below_a_protected_one_is_still_refused_by_the_new_list(shield):
    defender, _ = shield
    for folder in ["/var/lib/x", "/var/log/x", "/var/spool/x", "/var/mail/x", "/opt/app", "/mnt/disk", "/media/usb",
                   "/snap/x", "/usr/local/sbin/x", "/proc/1", "/sys/x", "/var/lib", "/opt"]:
        with pytest.raises(ExcludeRefused, match="Systemordner"):
            await defender.exclude_folder_for_findings("h1", folder)


def test_the_protected_lists_of_backend_and_page_match(shield):
    import re

    from nodvard_deck_ext_shield import antivirus as av

    page = (SRC.parent / "frontend" / "src" / "SocPage.tsx").read_text(encoding="utf-8")
    block = re.search(r"const PROTECTED_FOLDERS = new Set\(\[(.*?)\]\);", page, re.DOTALL).group(1)
    assert set(re.findall(r'"(/[^"]*)"', block)) == set(av._PROTECTED_FOLDERS)
    lib = re.search(r"const PROTECTED_LIB = /(.*?)/;", page).group(1).replace("\\/", "/")
    assert lib == av._PROTECTED_LIB.pattern


async def test_an_unknown_host_is_refused(shield):
    defender, _ = shield
    with pytest.raises(ExcludeRefused):
        await defender.exclude_folder_for_findings("h9", BIN)


async def test_a_writable_subfolder_blocks_the_exclusion(shield):
    defender, stored = shield
    stored["stat"]["find"] = f"{BIN}/sub\n"
    with pytest.raises(ExcludeRefused, match="Unterordner"):
        await defender.exclude_folder_for_findings("h1", BIN)
    assert set((await _status(defender)).values()) == {"detected"}
    assert stored["exclude_paths"] == ["/srv/medien"]


async def test_an_unreadable_subfolder_check_blocks_the_exclusion(shield):
    defender, stored = shield
    stored["stat"]["find_code"] = 1
    with pytest.raises(ExcludeRefused, match="nicht prüfen"):
        await defender.exclude_folder_for_findings("h1", BIN)
    assert stored["exclude_paths"] == ["/srv/medien"]


async def test_the_count_only_includes_findings_closed_by_this_call(shield, monkeypatch):
    defender, _ = shield
    from nodvard_deck_ext_shield.models import FindingRecord

    original = defender._ctx.db.session

    from contextlib import asynccontextmanager

    calls = {"n": 0}

    @asynccontextmanager
    async def session():
        calls["n"] += 1
        async with original() as s:
            if calls["n"] == 2:  # zweiter Block: der Fund `a` wurde zwischendurch erledigt
                (await s.get(FindingRecord, "a")).status = "ignored"
            yield s

    monkeypatch.setattr(defender._ctx.db, "session", session)
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 2, 0)


async def test_reopen_folder_reopens_every_finding_the_exclusion_closed(shield):
    defender, stored = shield
    from nodvard_deck_ext_shield.models import FindingRecord

    async with defender._ctx.db.session() as s:
        for i in range(250):
            s.add(FindingRecord(id=f"m{i}", host_id="h1", host_name="h1", path=f"{BIN}/m{i}.zip", signature="X",
                                status="detected", detected_at=datetime.now(UTC)))
    await defender.exclude_folder_for_findings("h1", BIN)
    assert await defender.reopen_folder("h1", BIN) == 252
    status = await _status_all(defender)
    assert {k: v for k, v in status.items() if k not in ("c", "d", "e", "f")} == {k: "detected" for k in status if k not in ("c", "d", "e", "f")}
    assert BIN in stored["exclude_paths"]


async def _status_all(defender) -> dict[str, str]:
    from nodvard_deck_ext_shield.models import FindingRecord
    from sqlalchemy import select

    async with defender._ctx.db.session() as s:
        return {r.id: r.status for r in (await s.execute(select(FindingRecord))).scalars()}


async def _assert_open_counts(defender, monkeypatch):
    hosts = [SimpleNamespace(id=key, name=key, display_name=key, status=SimpleNamespace(value="up")) for key in ("h1", "h2")]
    monkeypatch.setattr(defender, "target_hosts", AsyncMock(return_value=hosts))
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={}))
    rows = await defender.list_findings(status="detected")
    overview = await defender.overview(show_output=True)
    assert overview["summary"]["open_threats"] == len(rows)
    assert {h["host_id"]: h["open_findings"] for h in overview["hosts"]} == {
        h.id: sum(row["host_id"] == h.id for row in rows) for h in hosts
    }


async def test_click_counts_findings_when_the_settings_hook_already_closed_them(shield, extension, monkeypatch):
    defender, stored = shield
    instance, ctx = extension

    async def save(key, transform):
        stored[key] = transform(stored.get(key))
        await instance.on_settings_changed(ctx, await ctx.settings.get())

    monkeypatch.setattr(defender._ctx.settings, "update", save)
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 3, 0)
    assert (await _status_all(defender))["d"] == "ignored"


async def test_overlapping_exclusions_keep_findings_closed_until_the_last_is_removed(shield, extension):
    defender, stored = shield
    instance, ctx = extension
    for folders, status in [([BIN, "/usr/share"], "ignored"), (["/usr/share"], "ignored"), ([], "detected")]:
        stored["exclude_paths"] = folders
        await instance.on_settings_changed(ctx, dict(stored))
        assert (await _status_all(defender))["a"] == status


@pytest.mark.parametrize("status", ["quarantined", "deleted", "restored", "ignored"])
async def test_settings_leave_other_decisions_unchanged(shield, extension, status):
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    instance, ctx = extension
    async with defender._ctx.db.session() as session:
        row = await session.get(FindingRecord, "a")
        row.status, row.note = status, "Von Hand entschieden."
    for folders in ([BIN], []):
        stored["exclude_paths"] = folders
        await instance.on_settings_changed(ctx, dict(stored))
        row = await defender.finding("a")
        assert row["status"] == status and row["note"] == "Von Hand entschieden."
        assert (await _status_all(defender))["b"] == ("ignored" if folders else "detected")


@pytest.mark.parametrize("reopen", ["settings", "single", "folder"])
async def test_folder_exclusions_preserve_existing_notes(shield, extension, reopen):
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    instance, ctx = extension
    async with defender._ctx.db.session() as session:
        (await session.get(FindingRecord, "a")).note = "Der Pfad ist nicht gesichert."
    stored["exclude_paths"] = [BIN]
    await instance.on_settings_changed(ctx, dict(stored))
    row = await defender.finding("a")
    assert row["status"] == "ignored"
    assert row["note"].startswith("Der Pfad ist nicht gesichert.\n")
    if reopen == "settings":
        stored["exclude_paths"] = []
        await instance.on_settings_changed(ctx, dict(stored))
    elif reopen == "single":
        assert await defender.reopen("a") == (True, "")
    else:
        assert await defender.reopen_folder("h1", BIN) == 2
    row = await defender.finding("a")
    assert row["status"] == "detected" and row["note"] == "Der Pfad ist nicht gesichert."


async def test_removing_an_exclusion_does_not_duplicate_an_active_finding(shield, extension):
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    instance, ctx = extension
    stored["exclude_paths"] = [BIN]
    await instance.on_settings_changed(ctx, dict(stored))
    assert (await _status_all(defender))["a"] == "ignored"
    async with defender._ctx.db.session() as session:
        session.add(FindingRecord(id="neu", host_id="h1", host_name="h1", path=f"{BIN}/40990.zip", signature="X",
                                  status="quarantined", detected_at=datetime.now(UTC)))
    stored["exclude_paths"] = []
    await instance.on_settings_changed(ctx, dict(stored))
    assert (await _status_all(defender))["a"] == "ignored"
    assert (await _status_all(defender))["b"] == "detected"


async def test_reopen_folder_leaves_other_hosts_and_manually_ignored_findings_alone(shield):
    defender, _ = shield
    assert await defender.ignore("d")
    await defender.exclude_folder_for_findings("h1", BIN)
    assert await defender.reopen_folder("h1", BIN) == 2
    status = await _status_all(defender)
    assert status["d"] == "ignored" and status["a"] == "detected"
    assert await defender.reopen_folder("h1", BIN) == 0


async def test_reopen_folder_recovers_an_old_file_finding_at_the_folder_path(shield):
    from nodvard_deck_ext_shield.defender import FOLDER_EXCLUDED_NOTE
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, _ = shield
    async with defender._ctx.db.session() as session:
        finding = await session.get(FindingRecord, "a")
        finding.path = BIN
        finding.status = "ignored"
        finding.note = FOLDER_EXCLUDED_NOTE.format(folder=BIN)

    assert await defender.reopen_folder("h1", BIN) == 1
    async with defender._ctx.db.session() as session:
        finding = await session.get(FindingRecord, "a")
        assert finding.status == "detected"
        assert finding.note is None


async def test_reopen_folder_skips_a_file_that_already_has_an_open_finding(shield):
    defender, _ = shield
    from nodvard_deck_ext_shield.models import FindingRecord

    await defender.exclude_folder_for_findings("h1", BIN)
    async with defender._ctx.db.session() as s:
        s.add(FindingRecord(id="neu", host_id="h1", host_name="h1", path=f"{BIN}/40990.zip", signature="X",
                            status="detected", detected_at=datetime.now(UTC)))
    assert await defender.reopen_folder("h1", BIN) == 1


@pytest.mark.parametrize("folder", ["relativ", "/usr/../srv", BIN + "/", "/srv/*"])
async def test_reopen_folder_refuses_invalid_paths(shield, folder):
    defender, _ = shield
    with pytest.raises(ExcludeRefused):
        await defender.reopen_folder("h1", folder)


async def test_unclear_rights_point_to_the_settings_page(shield):
    defender, _ = shield
    shield[1]["stat"]["raise"] = True
    with pytest.raises(ExcludeRefused, match="Ausgenommene Ordner"):
        await defender.exclude_folder_for_findings("h1", BIN)


def _mounted(path: str) -> str:
    return MOUNTINFO + f"77 28 0:52 / {path} rw,relatime shared:40 - nfs4 nas:/export rw,vers=4.2\n"


@pytest.mark.parametrize("sub", [BIN + "/usb", BIN + "/mein\\040nas", BIN + "/a/b"])
async def test_a_mount_below_the_folder_blocks_the_exclusion(shield, sub):
    defender, stored = shield
    stored["stat"]["mounts"] = _mounted(sub)
    with pytest.raises(ExcludeRefused, match="eingehängt"):
        await defender.exclude_folder_for_findings("h1", BIN)
    assert stored["exclude_paths"] == ["/srv/medien"]
    assert set((await _status(defender)).values()) == {"detected"}


async def test_a_mount_beside_or_at_the_folder_does_not_block(shield):
    defender, stored = shield
    stored["stat"]["mounts"] = _mounted(BIN + "-alt") + _mounted(BIN)
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 3, 0)


@pytest.mark.parametrize("code,out", [(1, MOUNTINFO), (0, "")])
async def test_unreadable_mounts_block_the_exclusion(shield, code, out):
    defender, stored = shield
    stored["stat"]["mounts_code"], stored["stat"]["mounts"] = code, out
    with pytest.raises(ExcludeRefused, match="nicht prüfen"):
        await defender.exclude_folder_for_findings("h1", BIN)


async def test_reopen_folder_keeps_hand_ignored_findings_with_another_note(shield):
    defender, _ = shield
    from nodvard_deck_ext_shield.models import FindingRecord

    await defender.exclude_folder_for_findings("h1", BIN)
    async with defender._ctx.db.session() as s:
        (await s.get(FindingRecord, "a")).note = "von Hand ignoriert"
    assert await defender.reopen_folder("h1", BIN) == 1
    status = await _status_all(defender)
    assert status["a"] == "ignored" and status["b"] == "detected"


async def test_reopen_folder_keeps_findings_that_are_no_longer_ignored(shield):
    defender, _ = shield
    from nodvard_deck_ext_shield.models import FindingRecord

    await defender.exclude_folder_for_findings("h1", BIN)
    async with defender._ctx.db.session() as s:
        (await s.get(FindingRecord, "a")).status = "quarantined"
    assert await defender.reopen_folder("h1", BIN) == 1
    assert (await _status_all(defender))["a"] == "quarantined"


async def test_reopen_folder_ignores_the_same_note_on_other_hosts_and_outside_the_folder(shield):
    defender, _ = shield
    from nodvard_deck_ext_shield.defender import FOLDER_EXCLUDED_NOTE
    from nodvard_deck_ext_shield.models import FindingRecord

    note = FOLDER_EXCLUDED_NOTE.format(folder=BIN)
    async with defender._ctx.db.session() as s:
        s.add(FindingRecord(id="x", host_id="h2", host_name="h2", path=f"{BIN}/nur-h2.zip", signature="X",
                            status="ignored", note=note, detected_at=datetime.now(UTC)))
        (await s.get(FindingRecord, "c")).status = "ignored"
        (await s.get(FindingRecord, "c")).note = note
    assert await defender.reopen_folder("h1", BIN) == 0
    status = await _status_all(defender)
    assert status["c"] == "ignored" and status["x"] == "ignored"


@pytest.mark.parametrize("pentest", [False, True])
async def test_a_single_reopen_drops_the_folder_mark_so_a_later_hand_ignore_stays_closed(shield, monkeypatch, pentest):
    defender, _ = shield
    if pentest:
        from nodvard_deck_ext_shield.models import FindingRecord

        async def status(_host, *, refresh=False, **_kwargs):
            return {"os_id": "kali"}

        monkeypatch.setattr(defender, "host_status", status)
        async with defender._ctx.db.session() as session:
            for fid in ("a", "b"):
                (await session.get(FindingRecord, fid)).path = f"/usr/share/exploitdb/exploits/{fid}.rb"
        await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    else:
        await defender.exclude_folder_for_findings("h1", BIN)
    assert await defender.reopen("a") == (True, "")
    assert await defender.ignore("a")
    if pentest:
        _folders, reopened = await defender.set_pentest_tool_excludes("h1", "kali", enabled=False)
        assert reopened == 1
    else:
        assert await defender.reopen_folder("h1", BIN) == 1
    assert (await _status_all(defender))["a"] == "ignored"
    assert (await _status_all(defender))["b"] == "detected"


async def test_removing_an_exclusion_during_the_folder_action_keeps_findings_open(shield, extension, monkeypatch):
    defender, stored = shield
    instance, ctx = extension
    get = defender._ctx.settings.get
    saved = asyncio.Event()
    stale_read = asyncio.Event()
    proceed = asyncio.Event()

    async def save(key, transform):
        stored[key] = transform(stored.get(key))
        await instance.on_settings_changed(ctx, await get())
        saved.set()

    async def settings():
        snapshot = await get()
        if saved.is_set() and asyncio.current_task() is action:
            stale_read.set()
            await proceed.wait()
        return snapshot

    monkeypatch.setattr(defender._ctx.settings, "update", save)
    monkeypatch.setattr(defender._ctx.settings, "get", settings)
    action = asyncio.create_task(defender.exclude_folder_for_findings("h1", BIN))
    read = asyncio.create_task(stale_read.wait())
    tasks = [action, read]
    try:
        await asyncio.wait((action, read), return_when=asyncio.FIRST_COMPLETED, timeout=5)
        assert action.done() or read.done()
        stored["exclude_paths"] = []
        removal = asyncio.create_task(instance.on_settings_changed(ctx, await get()))
        tasks.append(removal)
        if defender._exclusions_lock.locked():
            proceed.set()
        await asyncio.wait_for(removal, timeout=5)
        proceed.set()
        await asyncio.wait_for(action, timeout=5)
        assert stored["exclude_paths"] == []
        assert await _status_all(defender) == dict.fromkeys("abcdef", "detected")
        assert all("ausgenommen" not in (row["note"] or "") for row in await defender.list_findings())
        await _assert_open_counts(defender, monkeypatch)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_failed_quarantine_keeps_the_folder_exclusion_reversible(shield, extension, monkeypatch):
    defender, stored = shield
    instance, ctx = extension
    running = asyncio.Event()
    finish = asyncio.Event()

    async def fail(*args, **kwargs):
        running.set()
        await finish.wait()
        return SimpleNamespace(exit_code=1, stdout="", stderr="Kein Platz.")

    monkeypatch.setattr(defender._ctx.exec, "run", fail, raising=False)
    monkeypatch.setattr(defender._ctx, "audit", SimpleNamespace(log=AsyncMock()), raising=False)
    move = asyncio.create_task(defender.quarantine("a", actor=SimpleNamespace()))
    try:
        await asyncio.wait_for(running.wait(), timeout=5)
        stored["exclude_paths"] = [BIN]
        await instance.on_settings_changed(ctx, dict(stored))
        finish.set()
        assert not (await move)[0]
        stored["exclude_paths"] = []
        await instance.on_settings_changed(ctx, dict(stored))
        row = await defender.finding("a")
        assert row["status"] == "detected"
        assert "Kein Platz." in row["note"]
        assert "ausgenommen" not in row["note"]
    finally:
        move.cancel()
        await asyncio.gather(move, return_exceptions=True)


@pytest.mark.parametrize("other_folders", [[], ["/srv/andere-daten"]])
async def test_saving_other_settings_keeps_a_manually_reopened_finding_open(shield, extension, other_folders):
    defender, stored = shield
    instance, ctx = extension
    stored["exclude_paths"] = [BIN]
    await instance.on_settings_changed(ctx, dict(stored))
    assert await defender.reopen("a") == (True, "")
    stored.update(exclude_paths=[BIN + "/", *other_folders], weekly_report_cron="15 9 * * 5")
    await instance.on_settings_changed(ctx, dict(stored))
    status = await _status_all(defender)
    assert status["a"] == "detected" and status["b"] == "ignored"


@pytest.mark.parametrize("reopen", [False, True])
async def test_start_applies_a_saved_exclusion(shield, extension, monkeypatch, reopen):
    from nodvard_deck_ext_shield.defender import Defender

    defender, stored = shield
    instance, ctx = extension

    def close_background(coro, **kwargs):
        if asyncio.iscoroutine(coro):
            coro.close()

    ctx.spawn = close_background
    monkeypatch.setattr(instance, "_resume_open_incidents", AsyncMock())
    stored["exclude_paths"] = [BIN]
    assert stored["auto_quarantine"] is True
    if reopen:
        await instance.on_settings_changed(ctx, dict(stored))
        assert await defender.reopen("a") == (True, "")
        assert await defender.reopen_folder("h2", BIN) == 1
        defender = instance._defender = Defender(defender._ctx)
    await instance.on_start(ctx)
    status = await _status_all(defender)
    assert status["a"] == status["d"] == ("detected" if reopen else "ignored")
    assert status["b"] == "ignored"
    assert status["c"] == "detected"
    if reopen:
        for folders in ([], [BIN]):
            stored["exclude_paths"] = folders
            await instance.on_settings_changed(ctx, dict(stored))
        status = await _status_all(defender)
        assert status["a"] == status["d"] == "ignored"


async def _add_scan(defender, status, *, kind="quick", host_id="h1"):
    from nodvard_deck_ext_shield.models import ScanRecord

    async with defender._ctx.db.session() as session:
        session.add(ScanRecord(id="scan", host_id=host_id, host_name=host_id, kind=kind, paths=[BIN], trigger="manual",
                               status=status, infected=int(status == "infected"), started_at=datetime.now(UTC)))


@pytest.mark.parametrize(
    "hint", ["ABORTED_NOTE", "UNRELIABLE_NOTE", "REALTIME_UNCHECKED", "REALTIME_OUTSIDE"],
)
@pytest.mark.parametrize("all_unchecked", [False, True])
async def test_folder_action_counts_unchecked_findings_on_all_servers(shield, hint, all_unchecked):
    from nodvard_deck_ext_shield import defender as module
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, _ = shield
    async with defender._ctx.db.session() as session:
        for key in ("a", "b", "c", "d"):
            if all_unchecked or key != "b":
                (await session.get(FindingRecord, key)).note = getattr(module, hint)
        (await session.get(FindingRecord, "e")).status = "quarantined"
        (await session.get(FindingRecord, "e")).path = f"{BIN}/quarantined.bin"
        (await session.get(FindingRecord, "e")).note = getattr(module, hint)

    unchecked = 0 if hint == "REALTIME_OUTSIDE" else 3 if all_unchecked else 2
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 3 - unchecked, unchecked)
    assert (await defender.finding("a"))["status"] == ("detected" if unchecked else "ignored")
    assert (await defender.finding("d"))["status"] == ("detected" if unchecked else "ignored")


async def test_folder_action_keeps_a_daemon_finding_the_fallback_did_not_confirm(shield):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield import defender as module
    from nodvard_deck_ext_shield.models import FindingRecord

    mark = "@@scan-rc-0123456789abcdef="
    output = (
        f"{BIN}/40990.zip: Eicar-Signature FOUND\n@@scan-retry-0123456789abcdef\n"
        f"Scanned files: 1\nInfected files: 0\n{mark}0\n"
    )
    parsed = av.parse_scan_output(output, mark, [BIN])
    assert parsed.unreliable and not parsed.aborted
    note = module._unsure_note(parsed)
    assert note.startswith(av.CLAMD_UNCONFIRMED_HINT)
    defender, _ = shield
    async with defender._ctx.db.session() as session:
        (await session.get(FindingRecord, "a")).note = note
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 2, 1)
    assert (await defender.finding("a"))["status"] == "detected"


async def _record_confirmed_finding(defender, monkeypatch, path, *, host_id="h1"):
    from nodvard_deck_ext_shield import antivirus as av

    host = await defender._ctx.hosts.get(host_id)
    host.name = host.display_name = host_id
    for name, method in (("audit", "log"), ("notify", "send"), ("ws", "broadcast")):
        monkeypatch.setattr(defender._ctx, name, SimpleNamespace(**{method: AsyncMock()}), raising=False)
    await _add_scan(defender, "running", host_id=host_id)
    parsed = av.ScanResult(status="infected", infected=1, findings=[(path, "Confirmed.Signature")])
    await defender._record_scan(host, "scan", "quick", parsed, "", 0, await defender._settings())


@pytest.mark.parametrize("auto_quarantine", [False, True])
async def test_rescan_handles_a_file_at_an_excluded_folder_path(shield, monkeypatch, auto_quarantine):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import UNRELIABLE_NOTE
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    stored["auto_quarantine"] = auto_quarantine

    async def run(_host, _command, *, timeout_s, before_send):
        await before_send()
        return SimpleNamespace(exit_code=0, stdout="@@mode=644", stderr="")

    remote = AsyncMock(side_effect=run)
    monkeypatch.setattr(defender._ctx.exec, "run", remote, raising=False)
    async with defender._ctx.db.session() as session:
        row = await session.get(FindingRecord, "d")
        row.path, row.note = BIN, UNRELIABLE_NOTE

    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 2, 0)
    assert (await defender.finding("d"))["status"] == "detected"
    await _record_confirmed_finding(defender, monkeypatch, BIN, host_id="h2")

    row = await defender.finding("d")
    assert (row["note"], row["scan_id"]) == (None, "scan")
    if auto_quarantine:
        assert row["status"] == "quarantined"
        assert row["quarantine_path"] == f"{av.QUARANTINE_DIR}/{av.quarantine_name('d', BIN)}"
        remote.assert_awaited_once()
        assert remote.await_args.args[0].id == "h2"
    else:
        assert row["status"] == "detected"
        remote.assert_not_awaited()
    defender._ctx.notify.send.assert_awaited_once()


@pytest.mark.parametrize("hint", ["UNRELIABLE_NOTE", "REALTIME_UNCHECKED", "SCAN_CLAMD_INCOMPLETE_MESSAGE"])
async def test_confirmed_rescan_allows_excluding_the_folder_again(shield, monkeypatch, hint):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield import defender as module
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    stored["auto_quarantine"] = False
    async with defender._ctx.db.session() as session:
        (await session.get(FindingRecord, "a")).note = getattr(module, hint, None) or getattr(av, hint)
    assert (await defender.exclude_folder_for_findings("h1", BIN))[2] == 1
    await defender._ctx.settings.update("exclude_paths", lambda current: [folder for folder in current if folder != BIN])
    await _record_confirmed_finding(defender, monkeypatch, f"{BIN}/40990.zip")
    assert (await defender.finding("a"))["note"] is None
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 3, 0)


async def test_other_exclusion_preserves_the_decision_to_reopen_an_unchecked_finding(shield, monkeypatch):
    from nodvard_deck_ext_shield.defender import UNRELIABLE_NOTE
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    stored["auto_quarantine"] = False
    async with defender._ctx.db.session() as session:
        (await session.get(FindingRecord, "a")).note = UNRELIABLE_NOTE
    await defender.exclude_folder_for_findings("h1", BIN)
    assert await defender.ignore("a")
    assert await defender.reopen("a") == (True, "")
    await defender._ctx.settings.update("exclude_paths", lambda current: [*current, "/srv/upload"])
    await _record_confirmed_finding(defender, monkeypatch, f"{BIN}/40990.zip")
    assert (await defender.finding("a"))["status"] == "detected"


@pytest.mark.parametrize("includes_scan_hint", [False, True])
async def test_closing_a_confirmed_finding_keeps_the_quarantine_failure(shield, monkeypatch, includes_scan_hint):
    from nodvard_deck_ext_shield.antivirus import SCAN_ROOT_UNAVAILABLE_MESSAGE
    from nodvard_deck_ext_shield.defender import ABORTED_NOTE, FOLDER_EXCLUDED_NOTE
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, _ = shield
    error = "Quarantäne fehlgeschlagen: Auf dem Server fehlt der Quarantäneordner."
    if includes_scan_hint:
        error = f"{error} {SCAN_ROOT_UNAVAILABLE_MESSAGE}"
    async with defender._ctx.db.session() as session:
        (await session.get(FindingRecord, "a")).note = f"{ABORTED_NOTE}\n\n{error}"
    await defender.exclude_folder_for_findings("h1", BIN)
    await _record_confirmed_finding(defender, monkeypatch, f"{BIN}/40990.zip")
    row = await defender.finding("a")
    assert (row["status"], row["note"]) == ("ignored", f"{error}\n{FOLDER_EXCLUDED_NOTE.format(folder=BIN)}")
    assert await defender.reopen("a") == (True, "")
    assert (await defender.finding("a"))["note"] == error


async def test_exclusion_counts_unchecked_findings_recorded_while_saving(shield, monkeypatch):
    from nodvard_deck_ext_shield import antivirus as av

    defender, _ = shield
    host = await defender._ctx.hosts.get("h1")
    host.name = host.display_name = "h1"
    for name, method in (("audit", "log"), ("notify", "send"), ("ws", "broadcast")):
        monkeypatch.setattr(defender._ctx, name, SimpleNamespace(**{method: AsyncMock()}), raising=False)
    await _add_scan(defender, "running")
    output = f"{BIN}/new.zip: Test.Signature FOUND\n"
    parsed = av.parse_scan_output(output, "@@scan-rc-0123456789abcdef=", [BIN])
    update = defender._ctx.settings.update

    async def update_during_scan(key, transform):
        await update(key, transform)
        await defender._record_scan(host, "scan", "quick", parsed, output, 0, {})

    monkeypatch.setattr(defender._ctx.settings, "update", update_during_scan)
    assert await defender.exclude_folder_for_findings("h1", BIN) == (BIN, 3, 1)


async def test_exclusion_counts_unchecked_findings_recorded_during_audit(shield, monkeypatch):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender_api import build_routers

    defender, _ = shield
    ctx = defender._ctx
    host = await ctx.hosts.get("h1")
    host.name = host.display_name = "h1"
    await _add_scan(defender, "running")
    output = f"{BIN}/new.zip: Test.Signature FOUND\n"
    parsed = av.parse_scan_output(output, "@@scan-rc-0123456789abcdef=", [BIN])

    async def audit(*, action, **_kwargs):
        if action == "shield.folder_excluded":
            await defender._record_scan(host, "scan", "quick", parsed, output, 0, {})

    monkeypatch.setattr(ctx, "api", SimpleNamespace(
        current_actor=lambda: Actor.user("u1", "admin"), require_permission=lambda _permission: lambda: None,
    ), raising=False)
    monkeypatch.setattr(ctx, "audit", SimpleNamespace(log=audit), raising=False)
    monkeypatch.setattr(ctx, "notify", SimpleNamespace(send=AsyncMock()), raising=False)
    monkeypatch.setattr(ctx, "ws", SimpleNamespace(broadcast=AsyncMock()), raising=False)
    app = FastAPI()
    _, manage = build_routers(ctx, defender)
    app.include_router(manage)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/defender/findings/exclude-folder", json={
            "host_id": "h1", "folder": BIN, "all_servers": True,
        })

    assert response.status_code == 200
    assert response.json() == {"ok": True, "folder": BIN, "closed": 3, "unchecked": 1}


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("reopened", [False, True])
@pytest.mark.parametrize("hint", ["ABORTED_NOTE", "UNRELIABLE_NOTE", "REALTIME_UNCHECKED"])
async def test_confirmed_scan_applies_the_folder_exclusion_to_an_unchecked_finding(
    shield, monkeypatch, confirmed, reopened, hint,
):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield import defender as module
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    host = await defender._ctx.hosts.get("h1")
    host.name = host.display_name = "h1"
    async with defender._ctx.db.session() as session:
        row = await session.get(FindingRecord, "a")
        row.path = "/usr/share/adaptixc2/extenders/beacon_agent/objects_tcp/stub.x64.bin"
        row.note = getattr(module, hint)
    folder = "/usr/share/adaptixc2/extenders"
    assert await defender.exclude_folder_for_findings("h1", folder) == (folder, 0, 1)
    if reopened:
        async with defender._ctx.db.session() as session:
            (await session.get(FindingRecord, "a")).reopened_while_excluded = True
    path = (await defender.finding("a"))["path"]
    for name, method in (("audit", "log"), ("notify", "send"), ("ws", "broadcast")):
        monkeypatch.setattr(defender._ctx, name, SimpleNamespace(**{method: AsyncMock()}), raising=False)
    quarantine = AsyncMock()
    monkeypatch.setattr(defender, "quarantine", quarantine)
    await _add_scan(defender, "running")
    parsed = av.ScanResult(
        status="infected", infected=1, findings=[(path, "Confirmed.Signature")],
        unreliable=not confirmed, paths_unsure=not confirmed,
    )
    await defender._record_scan(host, "scan", "quick", parsed, "", 0, dict(stored))

    row = await defender.finding("a")
    assert row["status"] == ("ignored" if confirmed and not reopened else "detected")
    assert row["scan_id"] == "scan"
    if confirmed and not reopened:
        assert row["note"] == module.FOLDER_EXCLUDED_NOTE.format(folder=folder)
        assert row["signature"] == "Confirmed.Signature"
        assert row["status_changed_at"] is not None
        assert await defender.reopen_folder("h1", folder) == 1
    quarantine.assert_not_awaited()


@pytest.mark.parametrize("existing", [False, True])
async def test_unsure_scan_path_in_an_excluded_folder_stays_detected(shield, monkeypatch, existing):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import UNRELIABLE_NOTE
    from nodvard_deck_ext_shield.models import FindingRecord, ScanRecord

    defender, stored = shield
    host = await defender._ctx.hosts.get("h1")
    host.name = host.display_name = "h1"
    host.status = SimpleNamespace(value="up")
    path = "/srv/medien/y"
    if existing:
        async with defender._ctx.db.session() as session:
            session.add(FindingRecord(
                id="old", host_id=host.id, host_name=host.name, path=path, signature="X",
                status="ignored", detected_at=datetime.now(UTC),
            ))
    for name, method in (("audit", "log"), ("notify", "send"), ("ws", "broadcast")):
        monkeypatch.setattr(defender._ctx, name, SimpleNamespace(**{method: AsyncMock()}), raising=False)
    monkeypatch.setattr(defender, "target_hosts", AsyncMock(return_value=[host]))
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={}))
    await _add_scan(defender, "running")
    parsed = av.ScanResult(status="infected", infected=1, findings=[(path, "X")],
                           unreliable=True, paths_unsure=True)
    await defender._record_scan(host, "scan", "quick", parsed, "", 0, dict(stored))

    [finding] = [row for row in await defender.list_findings() if row["scan_id"] == "scan"]
    assert finding["status"] == "detected"
    assert finding["note"] == UNRELIABLE_NOTE
    async with defender._ctx.db.session() as session:
        assert (await session.get(ScanRecord, "scan")).status == "infected"
    assert (await defender.overview(show_output=True))["hosts"][0]["last_scan_outcome"] == "open"


@pytest.mark.parametrize("when", ["start", "settings", "reapply"])
@pytest.mark.parametrize("hint", [
    "UNRELIABLE_NOTE", "ABORTED_NOTE", "REALTIME_LOG_BROKEN", "REALTIME_UNCHECKED",
])
async def test_exclusion_sync_keeps_unsure_findings_open(shield, extension, monkeypatch, when, hint):
    from nodvard_deck_ext_shield import defender as module
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    instance, ctx = extension
    async with defender._ctx.db.session() as session:
        row = await session.get(FindingRecord, "a")
        row.note = getattr(module, hint)
    stored["exclude_paths"] = [BIN]
    if when == "start":
        def close_background(coro, **kwargs):
            if asyncio.iscoroutine(coro):
                coro.close()

        ctx.spawn = close_background
        monkeypatch.setattr(instance, "_resume_open_incidents", AsyncMock())
        await instance.on_start(ctx)
    else:
        await instance.on_settings_changed(ctx, dict(stored))
        if when == "reapply":
            await defender.sync_excluded_findings(reapply=BIN)
    row = await defender.finding("a")
    assert row["status"] == "detected"
    assert row["note"] == getattr(module, hint)
    assert (await defender.finding("b"))["status"] == "ignored"


@pytest.mark.parametrize("when", ["during_scan", "before_quarantine", "removed_before_hook"])
async def test_scan_respects_a_new_exclusion_and_keeps_its_history(shield, extension, monkeypatch, when):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.models import ScanRecord

    defender, stored = shield
    instance, ctx = extension
    host = await defender._ctx.hosts.get("h1")
    host.name = host.display_name = "h1"
    path = f"{BIN}/new.zip"

    async def save_exclusion():
        stored["exclude_paths"] = [BIN]
        await instance.on_settings_changed(ctx, dict(stored))

    async def scan(*args):
        assert BIN not in args[-1]["exclude_paths"]
        if when == "during_scan":
            await save_exclusion()
        elif when == "removed_before_hook":
            stored["exclude_paths"] = [BIN]
        return av.ScanResult(status="infected", infected=1, findings=[(path, "X")]), "scan output", 0

    audit = AsyncMock()
    get_host = defender._ctx.hosts.get

    async def host_for_move(host_id):
        if when == "before_quarantine" and audit.await_count == 1:
            await save_exclusion()
        return await get_host(host_id)

    remote = AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout="", stderr=""))
    monkeypatch.setattr(defender._ctx.hosts, "get", host_for_move)
    monkeypatch.setattr(defender._ctx.exec, "run", remote, raising=False)
    monkeypatch.setattr(defender._ctx, "audit", SimpleNamespace(log=audit), raising=False)
    monkeypatch.setattr(defender._ctx, "ws", SimpleNamespace(broadcast=AsyncMock()), raising=False)
    monkeypatch.setattr(defender._ctx, "notify", SimpleNamespace(send=AsyncMock()), raising=False)
    monkeypatch.setattr(defender, "_scan_on_host", scan)
    if when == "removed_before_hook":
        stored["exclude_paths"] = []
        await instance.on_settings_changed(ctx, dict(stored))
    await _add_scan(defender, "running")
    await defender._run_scan(host, "scan", "quick", [BIN])

    [finding] = [row for row in await defender.list_findings() if row["path"] == path]
    assert finding["status"] == "ignored" and finding["scan_id"] == "scan"
    remote.assert_not_awaited()
    async with defender._ctx.db.session() as session:
        row = await session.get(ScanRecord, "scan")
        assert (row.status, row.infected, row.output_tail) == ("infected", 1, "scan output")
    stored["exclude_paths"] = []
    await instance.on_settings_changed(ctx, dict(stored))
    assert (await defender.finding(finding["id"]))["status"] == "detected"


@pytest.mark.parametrize("save_exclusion", [False, True])
async def test_auto_quarantine_checks_exclusions_after_connecting(shield, extension, monkeypatch, save_exclusion, db_session):
    from exec_gate_helpers import ReadingExec

    defender, stored = shield
    instance, ctx = extension
    host = await defender._ctx.hosts.get("h1")
    host.os_family = "linux"
    connecting = asyncio.Event()
    connected = asyncio.Event()
    channel = SimpleNamespace(write=MagicMock(), write_eof=MagicMock())
    process = SimpleNamespace(wait=AsyncMock(return_value=SimpleNamespace(exit_status=0, stdout="", stderr="")))
    remote = AsyncMock(return_value=(channel, process))
    audit = AsyncMock()
    executor = ReadingExec(ext_id="shield")

    async def connect(_host):
        connecting.set()
        await connected.wait()
        return SimpleNamespace(create_session=remote)

    monkeypatch.setattr(executor, "_connection", connect)
    monkeypatch.setattr(defender._ctx, "exec", executor)
    monkeypatch.setattr(defender._ctx, "audit", SimpleNamespace(log=audit), raising=False)
    move = asyncio.create_task(defender.quarantine("a", actor=None))
    try:
        await asyncio.wait_for(connecting.wait(), timeout=5)
        if save_exclusion:
            stored["exclude_paths"] = [BIN]
            await instance.on_settings_changed(ctx, dict(stored))
            assert (await defender.finding("a"))["status"] == "ignored"
        connected.set()
        ok, _ = await move
        row = await defender.finding("a")
        if save_exclusion:
            remote.assert_not_awaited()
            process.wait.assert_not_awaited()
            audit.assert_not_awaited()
            assert not ok and row["status"] == "ignored" and "ausgenommen" in row["note"]
        else:
            remote.assert_awaited_once()
            process.wait.assert_awaited_once()
            audit.assert_awaited_once()
            assert ok and row["status"] == "quarantined"
    finally:
        move.cancel()
        await asyncio.gather(move, return_exceptions=True)


@pytest.mark.parametrize("active_status", ["detected", "quarantined"])
async def test_an_old_exclusion_does_not_hide_a_new_scan_hit(shield, extension, monkeypatch, active_status):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    instance, ctx = extension
    host = await defender._ctx.hosts.get("h1")
    host.name = host.display_name = "h1"
    stored.update(exclude_paths=[BIN], auto_quarantine=False)
    await instance.on_settings_changed(ctx, dict(stored))
    old = await defender.finding("a")
    async with defender._ctx.db.session() as session:
        session.add(FindingRecord(
            id="newer", host_id=host.id, host_name=host.name, path=old["path"], signature="Y",
            status=active_status, detected_at=datetime.now(UTC),
        ))
    stored["exclude_paths"] = []
    await instance.on_settings_changed(ctx, dict(stored))
    assert (await defender.finding("a"))["status"] == "ignored"
    assert (await defender.finding("newer"))["status"] == active_status
    if active_status == "quarantined":
        await defender.apply_action_result("newer", "delete", True, "")
    else:
        assert await defender.ignore("newer")
    notify = AsyncMock()
    monkeypatch.setattr(defender._ctx, "notify", SimpleNamespace(send=notify), raising=False)
    monkeypatch.setattr(defender._ctx, "audit", SimpleNamespace(log=AsyncMock()), raising=False)
    monkeypatch.setattr(defender._ctx, "ws", SimpleNamespace(broadcast=AsyncMock()), raising=False)
    await _add_scan(defender, "running")
    parsed = av.ScanResult(status="infected", infected=1, findings=[(old["path"], old["signature"])])
    await defender._record_scan(host, "scan", "quick", parsed, "", 0, dict(stored))

    hits = [row for row in await defender.list_findings(status="detected")
            if row["host_id"] == host.id and row["path"] == old["path"]]
    assert [(row["signature"], row["scan_id"]) for row in hits] == [("X", "scan")]
    notify.assert_awaited_once()


@pytest.mark.parametrize("pentest", [False, True])
async def test_overview_distinguishes_excluded_findings_from_manually_ignored_ones(shield, extension, monkeypatch, pentest):
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    instance, ctx = extension
    await _add_scan(defender, "infected")
    async with defender._ctx.db.session() as session:
        (await session.get(FindingRecord, "a")).scan_id = "scan"
    hosts = [SimpleNamespace(id="h1", name="h1", display_name="h1", status=SimpleNamespace(value="up"))]
    monkeypatch.setattr(defender, "target_hosts", AsyncMock(return_value=hosts))
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={}))
    if pentest:
        monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
        await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    else:
        stored["exclude_paths"] = [BIN]
        await instance.on_settings_changed(ctx, dict(stored))
    assert (await defender.overview(show_output=True))["hosts"][0]["last_scan_outcome"] == "excluded"
    assert await defender.reopen("a") == (True, "")
    assert await defender.ignore("a")
    assert (await defender.overview(show_output=True))["hosts"][0]["last_scan_outcome"] == "accepted"


async def test_global_settings_changes_leave_pentest_exclusions_closed(shield, extension, monkeypatch):
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDED_NOTE

    defender, stored = shield
    instance, ctx = extension
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    folders, closed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    assert closed == 2
    for paths in ([], ["/srv/andere-dateien"]):
        stored["exclude_paths"] = paths
        await instance.on_settings_changed(ctx, dict(stored))
        for fid in ("a", "b"):
            row = await defender.finding(fid)
            assert row["status"] == "ignored"
            assert row["note"] == PENTEST_EXCLUDED_NOTE.format(folder=BIN)
        assert (await defender.finding("d"))["status"] == "detected"
    assert await defender.set_pentest_tool_excludes("h1", "kali", enabled=False) == (folders, 2)


@pytest.mark.parametrize("global_first", [False, True])
@pytest.mark.parametrize("remove_global_first", [False, True])
@pytest.mark.parametrize("note", [None, "Quarantäne fehlgeschlagen: Kein Platz."])
async def test_overlapping_global_and_pentest_exclusions_close_findings_until_both_are_removed(
    shield, extension, monkeypatch, global_first, remove_global_first, note,
):
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    instance, ctx = extension
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))

    async def global_exclusion(enabled):
        stored["exclude_paths"] = [BIN] if enabled else []
        await instance.on_settings_changed(ctx, dict(stored))

    if global_first:
        await global_exclusion(True)
    folders, closed = await defender.set_pentest_tool_excludes("h1", "kali", enabled=True)
    assert closed == (0 if global_first else 2)
    if not global_first:
        await global_exclusion(True)
    if note:
        async with defender._ctx.db.session() as session:
            row = await session.get(FindingRecord, "a")
            row.note = f"{note}\n{row.note}"
    if remove_global_first:
        await global_exclusion(False)
        assert (await defender.finding("d"))["status"] == "detected"
    else:
        assert await defender.set_pentest_tool_excludes("h1", "kali", enabled=False) == (folders, 0)
        assert (await defender.finding("d"))["status"] == "ignored"
    for fid in ("a", "b"):
        assert (await defender.finding(fid))["status"] == "ignored"
    if remove_global_first:
        assert await defender.set_pentest_tool_excludes("h1", "kali", enabled=False) == (folders, 2)
    else:
        await global_exclusion(False)
    assert set((await _status_all(defender)).values()) == {"detected"}
    assert (await defender.finding("a"))["note"] == note


@pytest.mark.parametrize("state", ["absent", "checking", None])
async def test_quarantine_follow_up_preserves_a_global_exclusion(shield, extension, state):
    from nodvard_deck_ext_shield import defender as module

    defender, stored = shield
    instance, ctx = extension
    finding = await defender.finding_record("a")
    stored["exclude_paths"] = [BIN]
    await instance.on_settings_changed(ctx, dict(stored))
    assert await defender._settle_quarantine(finding, "quarantaene", state, "")
    expected = {"absent": module.QUARANTINE_LATE_ABSENT, "checking": module.QUARANTINE_LATE_CHECKING}.get(
        state, module.QUARANTINE_LATE_UNKNOWN,
    )
    row = await defender.finding("a")
    assert row["status"] == "ignored"
    assert row["note"] == f"{expected}\n{module.FOLDER_EXCLUDED_NOTE.format(folder=BIN)}"
    stored["exclude_paths"] = []
    await instance.on_settings_changed(ctx, dict(stored))
    row = await defender.finding("a")
    assert (row["status"], row["note"]) == ("detected", expected)


@pytest.mark.parametrize("existing_status", [None, "ignored", "detected"])
@pytest.mark.parametrize("stored_quarantine_setting", [False, True])
async def test_a_finding_outside_the_watcher_stays_open_after_restart(
    shield, extension, monkeypatch, existing_status, stored_quarantine_setting,
):
    from nodvard_deck_ext_shield import antivirus as av
    from nodvard_deck_ext_shield.defender import Defender, REALTIME_OUTSIDE, REALTIME_UNCHECKED
    from nodvard_deck_ext_shield.models import FindingRecord

    defender, stored = shield
    host = await defender._ctx.hosts.get("h1")
    host.name = host.display_name = "h1"
    folder = "/srv/medien/archiv"
    stored["exclude_paths"] = [folder]
    path = f"{folder}/neu.zip"
    error = "Quarantäne fehlgeschlagen: Kein Platz."
    if existing_status:
        async with defender._ctx.db.session() as session:
            session.add(FindingRecord(
                id="old", host_id=host.id, host_name=host.name, path=path, signature="X",
                status=existing_status, detected_at=datetime.now(UTC),
                note=f"{REALTIME_UNCHECKED}\n\n{error}" if existing_status == "detected" else None,
            ))
    for name, method in (("audit", "log"), ("notify", "send"), ("ws", "broadcast")):
        monkeypatch.setattr(defender._ctx, name, SimpleNamespace(**{method: AsyncMock()}), raising=False)
    quarantine = AsyncMock()
    monkeypatch.setattr(defender, "quarantine", quarantine)
    await _add_scan(defender, "running", kind="watch")
    parsed = av.ScanResult(status="infected", infected=1, findings=[(path, "X")], confirmed_paths={path}, outside_watch={path})
    await defender._record_scan(host, "scan", "watch", parsed, "", 1, dict(stored))
    finding, = [row for row in await defender.list_findings() if row["scan_id"] == "scan"]
    assert finding["status"] == "detected"
    quarantine.assert_not_awaited()
    defender._ctx.notify.send.assert_awaited_once()

    instance, ctx = extension

    def close_background(coro, **_kwargs):
        if asyncio.iscoroutine(coro):
            coro.close()

    ctx.spawn = close_background
    monkeypatch.setattr(instance, "_resume_open_incidents", AsyncMock())
    if not stored_quarantine_setting:
        stored.pop("auto_quarantine")
    defender = instance._defender = Defender(defender._ctx)

    async def update(key, transform):
        stored[key] = transform(stored.get(key))
        await instance.on_settings_changed(ctx, dict(stored))

    monkeypatch.setattr(defender._ctx.settings, "update", update)
    await instance.on_start(ctx)
    row = await defender.finding(finding["id"])
    expected_note = f"{REALTIME_OUTSIDE}\n\n{error}" if existing_status == "detected" else REALTIME_OUTSIDE
    assert (row["status"], row["note"]) == ("detected", expected_note)

    assert await defender.exclude_folder_for_findings("h1", folder) == (folder, 1, 0)
    assert (await defender.finding(finding["id"]))["status"] == "ignored"


def test_exclusion_help_explains_what_happens_to_open_findings():
    schema = json.loads((SRC.parent / "settings.schema.json").read_text(encoding="utf-8"))
    description = schema["properties"]["exclude_paths"]["description"]
    assert "Funde mit bestätigten Pfaden in diesen Ordnern auf allen Servern geschlossen" in description
    assert "Ungeprüfte Funde bleiben offen" in description
    assert "wieder geöffnet" in description
