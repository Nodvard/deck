from __future__ import annotations

import asyncio
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nodvard_deck.core import ssh
from nodvard_deck.db.base import utcnow
from nodvard_deck.db.host_merge_v1 import merge_matches, restore_merges
from nodvard_deck.models import Host, KnownHostKey
from nodvard_deck.services import hosts
from nodvard_sdk import ActionRequest, Actor, DiscoveredHost
from sqlalchemy import select
from test_ext_context import _build

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "shield"
TOOL_FOLDER = "/usr/share/exploitdb"


@pytest.fixture
def shield(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    from nodvard_deck_ext_shield import antivirus, defender, defender_api, guard, intrusion, models, patching

    yield SimpleNamespace(
        antivirus=antivirus, defender=defender, defender_api=defender_api, guard=guard, intrusion=intrusion,
        models=models, patching=patching,
    )
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


@pytest.mark.asyncio
async def test_merge_keeps_file_baseline_and_reports_changes(db_session, tmp_path, shield):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    await db_session.commit()
    _, _, discovery = _build(tmp_path, permissions=["hosts.read", "hosts.write"])
    source = (await discovery.hosts.upsert_discovered([DiscoveredHost(
        name="pve", address="192.0.2.20", provider_ref="node/100",
        metadata={"identity_addresses": ["192.0.2.20"]},
    )]))[0]
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    _, _, ctx = _build(
        tmp_path / "shield", ext_id=manifest["id"], legacy_ids=manifest["legacy_ids"], permissions=["audit.write"],
    )
    accepted = {"/etc/passwd": {"sha256": "a" * 64, "mode": "644", "owner": "root"}}
    await shield.patching.save_baseline(ctx, source.id, "files", {"accepted": accepted, "alerted": {}})

    host = await hosts.create_host(db_session, name="von-hand", address=source.address)
    await db_session.commit()
    snap = shield.intrusion.parse_guard(
        "@@uid\n0\n@@ssh\n\n@@f2b\nnone\n@@ports\n\n@@files\n"
        + "b" * 64 + " 644 root 1 10 - /etc/passwd\n@@bins\n\n@@end\n",
    )
    events = await shield.guard.Guard(ctx, None)._compare(hosts.host_to_sdk(host), snap, {})
    assert [event["kind"] for event in events] == ["file_changed"]
    baseline = await shield.patching.load_baseline(ctx, host.id, "files")
    assert baseline["accepted"] == accepted
    assert await shield.patching.load_baseline(ctx, source.id, "files") is None
    event = (await db_session.execute(select(shield.models.SecurityEventRecord))).scalar_one()
    assert event.host_id == host.id and not event.acknowledged


@pytest.mark.asyncio
@pytest.mark.parametrize("collision", [False, True])
async def test_baseline_keys_and_collisions_survive_merge_and_restore(db_session, shield, collision):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    db_session.add_all([
        Host(id="source", name="pve", address="192.0.2.20", provider_ext_id="test-ext", provider_ref="node/100",
             host_metadata={"identity_addresses": ["192.0.2.20"]}),
        Host(id="manual", name="von-hand", address="192.0.2.20"),
        shield.models.BaselineRecord(
            id="source:files", host_id="source", kind="files", data={"accepted": "source"}, updated_at=utcnow(),
        ),
        shield.models.BaselineRecord(
            id="independent", host_id="source", kind="guard", data={"checked_at": 1}, updated_at=utcnow(),
        ),
    ])
    if collision:
        db_session.add(shield.models.BaselineRecord(
            id="manual:files", host_id="manual", kind="files", data={"accepted": "manual"}, updated_at=utcnow(),
        ))
    await db_session.flush()
    table = shield.models.BaselineRecord.__table__
    before = list((await db_session.execute(select(table).order_by(table.c.id))).mappings())

    assert await connection.run_sync(merge_matches) == {"source": "manual"}
    rows = list((await db_session.execute(select(table).order_by(table.c.id))).mappings())
    assert [(row["id"], row["host_id"]) for row in rows] == [("independent", "manual"), ("manual:files", "manual")]
    assert rows[1]["data"] == {"accepted": "manual" if collision else "source"}

    await connection.run_sync(restore_merges)
    assert list((await db_session.execute(select(table).order_by(table.c.id))).mappings()) == before


@pytest.fixture
async def pentest_merge(db_session, test_settings, tmp_path, shield):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    db_session.add_all([
        Host(id="source", name="entdeckt", address="192.0.2.20", provider_ext_id="test-ext", provider_ref="node/100",
             host_metadata={"identity_addresses": ["192.0.2.20"]}),
        Host(id="target", name="von-hand", address="192.0.2.20"),
        KnownHostKey(host_id="source", key_type="ssh-ed25519", fingerprint="test-server-key"),
        KnownHostKey(host_id="target", key_type="ssh-ed25519", fingerprint="test-server-key"),
        shield.models.FindingRecord(
            id="finding", host_id="source", host_name="entdeckt", path=f"{TOOL_FOLDER}/fund.txt",
            signature="Test", status="detected", detected_at=utcnow(),
        ),
    ])
    await db_session.commit()
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    _, _, ctx = _build(
        tmp_path, ext_id=manifest["id"], legacy_ids=manifest["legacy_ids"], permissions=["hosts.read", "hosts.execute"],
        settings=test_settings,
    )

    async def merge():
        conn = await db_session.connection()
        assert await conn.run_sync(merge_matches) == {"source": "target"}
        await db_session.commit()

    return shield.defender.Defender(ctx), ctx, merge


@pytest.mark.asyncio
@pytest.mark.parametrize(("target_folders", "restore"), [
    ([], False), (["/usr/share/webshells"], False), (["/usr/share/webshells"], True),
])
async def test_merge_keeps_pentest_exclusions_and_allows_disabling_via_alias(
    db_session, shield, pentest_merge, monkeypatch, target_folders, restore,
):
    defender, ctx, merge = pentest_merge
    kind = shield.defender.PENTEST_EXCLUDES_KIND
    monkeypatch.setitem(shield.defender.PENTEST_TOOL_FOLDERS, "kali", (TOOL_FOLDER,))
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    monkeypatch.setattr(defender, "_folder_problem", AsyncMock(return_value=None))
    assert await defender.set_pentest_tool_excludes("source", "kali", enabled=True) == ([TOOL_FOLDER], 1)
    source_data = await shield.patching.load_baseline(ctx, "source", kind)
    target_data = {"folders": target_folders} if target_folders else {}
    await shield.patching.save_baseline(ctx, "target", kind, target_data)

    await merge()

    expected = [*target_folders, TOOL_FOLDER]
    assert (await shield.patching.load_baseline(ctx, "target", kind))["folders"] == expected
    assert await defender.pentest_tool_folders("target") == [TOOL_FOLDER]
    finding = (await defender.list_findings())[0]
    assert (finding["host_id"], finding["status"]) == ("target", "ignored")

    if restore:
        connection = await db_session.connection()
        await connection.run_sync(restore_merges)
        await db_session.commit()
        assert await shield.patching.load_baseline(ctx, "target", kind) == target_data
        assert await shield.patching.load_baseline(ctx, "source", kind) == source_data
        finding = (await defender.list_findings())[0]
        assert (finding["host_id"], finding["status"]) == ("source", "ignored")
    else:
        assert await defender.set_pentest_tool_excludes("source", "kali", enabled=False) == (expected, 1)
        assert await shield.patching.load_baseline(ctx, "target", kind) == {}
        finding = (await defender.list_findings())[0]
        assert (finding["host_id"], finding["status"], finding["note"]) == ("target", "detected", None)


@pytest.mark.asyncio
async def test_pentest_change_refuses_to_save_when_host_merged_during_checks(shield, pentest_merge, monkeypatch):
    defender, ctx, merge = pentest_merge
    kind = shield.defender.PENTEST_EXCLUDES_KIND
    monkeypatch.setitem(shield.defender.PENTEST_TOOL_FOLDERS, "kali", (TOOL_FOLDER,))
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))

    async def check_folder(host, folder, **_kwargs):
        assert folder == TOOL_FOLDER
        if host.id == "source":
            await merge()
        return None

    check = AsyncMock(side_effect=check_folder)
    monkeypatch.setattr(defender, "_folder_problem", check)
    with pytest.raises(shield.defender.ExcludeRefused, match="zusammengeführt"):
        await defender.set_pentest_tool_excludes("source", "kali", enabled=True)
    assert await shield.patching.load_baseline(ctx, "source", kind) is None
    assert await shield.patching.load_baseline(ctx, "target", kind) is None
    finding = (await defender.list_findings())[0]
    assert (finding["host_id"], finding["status"]) == ("target", "detected")

    assert await defender.set_pentest_tool_excludes("source", "kali", enabled=True) == ([TOOL_FOLDER], 1)
    assert [call.args[0].id for call in check.await_args_list] == ["source", "target"]
    assert (await shield.patching.load_baseline(ctx, "target", kind))["folders"] == [TOOL_FOLDER]


@pytest.mark.asyncio
async def test_scan_respects_target_exclusion_after_merge(shield, pentest_merge, monkeypatch):
    defender, ctx, merge = pentest_merge
    monkeypatch.setitem(shield.defender.PENTEST_TOOL_FOLDERS, "kali", (TOOL_FOLDER,))
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    monkeypatch.setattr(defender, "_folder_problem", AsyncMock(return_value=None))
    await defender.set_pentest_tool_excludes("target", "kali", enabled=True)
    monkeypatch.setattr(ctx.settings, "get", AsyncMock(return_value={"auto_quarantine": True}))
    monkeypatch.setattr(ctx.audit, "log", AsyncMock())
    monkeypatch.setattr(ctx.notify, "send", AsyncMock())
    remote = AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout="", stderr=""))
    monkeypatch.setattr(ctx.exec, "run", remote)

    async def scan(host, _scan_id, _kind, _paths, settings):
        assert host.id == "source" and TOOL_FOLDER not in settings["exclude_paths"]
        await merge()
        return shield.antivirus.ScanResult(
            status="infected", infected=2,
            findings=[(f"{TOOL_FOLDER}/fund.txt", "Test"), (f"{TOOL_FOLDER}-alt/fund.txt", "Test")],
        ), "", 0

    monkeypatch.setattr(defender, "_scan_on_host", scan)
    source = await ctx.hosts.get("source")
    await defender.start_scans([source], "deep", paths=["/usr/share"], trigger="manual", wait=True)

    remote.assert_awaited_once()
    assert remote.await_args.args[0].id == "target"
    assert f"{TOOL_FOLDER}-alt/fund.txt" in remote.await_args.args[1]
    findings = await defender.list_findings()
    assert {finding["host_id"] for finding in findings} == {"target"}
    assert {finding["path"]: finding["status"] for finding in findings} == {
        f"{TOOL_FOLDER}/fund.txt": "detected", f"{TOOL_FOLDER}-alt/fund.txt": "quarantined",
    }


@pytest.mark.asyncio
async def test_target_refuses_new_exclusions_during_automatic_quarantine_after_merge(shield, pentest_merge, monkeypatch):
    defender, ctx, merge = pentest_merge
    monkeypatch.setitem(shield.defender.PENTEST_TOOL_FOLDERS, "kali", (TOOL_FOLDER,))
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    monkeypatch.setattr(defender, "_folder_problem", AsyncMock(return_value=None))
    monkeypatch.setattr(ctx.settings, "get", AsyncMock(return_value={"auto_quarantine": True}))
    monkeypatch.setattr(ctx.audit, "log", AsyncMock())
    monkeypatch.setattr(ctx.notify, "send", AsyncMock())
    started, finish = asyncio.Event(), asyncio.Event()
    path = f"{TOOL_FOLDER}/fund.txt"

    async def scan(_host, _scan_id, _kind, _paths, _settings):
        await merge()
        return shield.antivirus.ScanResult(status="infected", infected=1, findings=[(path, "Test")]), "", 0

    async def move(host, command, **_kwargs):
        assert host.id == "target" and path in command
        started.set()
        await finish.wait()
        return SimpleNamespace(exit_code=0, stdout="", stderr="")

    monkeypatch.setattr(defender, "_scan_on_host", scan)
    monkeypatch.setattr(ctx.exec, "run", move)
    source = await ctx.hosts.get("source")
    task = asyncio.create_task(defender.start_scans([source], "deep", paths=["/usr/share"], trigger="manual", wait=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        with pytest.raises(shield.defender.ExcludeRefused, match="Scan"):
            await defender.set_pentest_tool_excludes("target", "kali", enabled=True)
    finally:
        finish.set()
        await asyncio.wait_for(task, timeout=3)
    assert (await defender.finding("finding"))["status"] == "quarantined"
    assert await defender.set_pentest_tool_excludes("target", "kali", enabled=True) == ([TOOL_FOLDER], 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("before_status", [True, False])
async def test_os_detection_and_folder_checks_use_the_same_ssh_target(
    db_session, test_settings, shield, pentest_merge, monkeypatch, before_status,
):
    defender, ctx, _merge = pentest_merge
    kind = shield.defender.PENTEST_EXCLUDES_KIND
    monkeypatch.setitem(shield.defender.PENTEST_TOOL_FOLDERS, "kali", (TOOL_FOLDER,))
    await hosts.add_credential(
        db_session, test_settings, host_id="target", kind="ssh_password", username="root", port=22,
        secret_value="test",
    )
    await db_session.commit()
    read_identity = ctx.hosts.ssh_identity

    async def change_address():
        target = await db_session.get(Host, "target")
        target.address = "192.0.2.21"
        await db_session.commit()

    async def identity_then_move(host_id):
        identity = await read_identity(host_id)
        await change_address()
        return identity

    async def run_status(_conn, command, **_kwargs):
        assert command == shield.antivirus.STATUS_COMMAND
        await change_address()
        return 0, "@@os\nkali\n", ""

    if before_status:
        monkeypatch.setattr(ctx.hosts, "ssh_identity", identity_then_move)
    connect = AsyncMock(return_value=object())
    run = AsyncMock(side_effect=run_status)
    monkeypatch.setattr(ssh.get_ssh_pool(), "get", connect)
    monkeypatch.setattr(ssh, "run", run)
    with pytest.raises(shield.defender.ExcludeRefused, match="SSH-Ziel"):
        await defender.set_pentest_tool_excludes("target", "kali", enabled=True)
    assert connect.await_count == run.await_count == (0 if before_status else 1)
    assert await shield.patching.load_baseline(ctx, "target", kind) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("source_newer", [True, False])
async def test_merge_keeps_newer_realtime_state_until_disabled(
    db_session, test_settings, shield, pentest_merge, monkeypatch, source_newer,
):
    defender, ctx, merge = pentest_merge
    kind = shield.defender.rt.STATE_KIND
    logins = {}
    for host_id in ("source", "target"):
        logins[host_id] = await hosts.add_credential(
            db_session, test_settings, host_id=host_id, kind="ssh_password", username="root", port=22, secret_value="test",
        )
    await db_session.commit()
    monkeypatch.setitem(shield.defender.PENTEST_TOOL_FOLDERS, "kali", (TOOL_FOLDER,))
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    monkeypatch.setattr(defender, "_folder_problem", AsyncMock(return_value=None))
    await defender.set_pentest_tool_excludes("source", "kali", enabled=True)
    older, newer = ("target", "source") if source_newer else ("source", "target")
    active = {
        "enabled": True, "exclude": [TOOL_FOLDER], "changed_at": "2026-10-16T06:00:00+00:00",
        "ssh_identity": await ctx.hosts.ssh_identity(newer),
    }
    await shield.patching.save_baseline(ctx, newer, kind, active)
    await shield.patching.save_baseline(ctx, older, kind, {
        "enabled": False, "changed_at": "2026-10-16T05:00:00+00:00", "ssh_identity": await ctx.hosts.ssh_identity(older),
    })
    if source_newer:
        assert await hosts.delete_credential(db_session, "target", logins["target"].id)
        await db_session.commit()

    await merge()

    assert (await hosts.default_credential(db_session, "target")).id == logins[newer].id
    assert await ctx.hosts.ssh_identity("target") == active["ssh_identity"]
    with pytest.raises(shield.defender.ExcludeRefused, match="Intervall"):
        await defender.set_pentest_tool_excludes("target", "kali", enabled=False)
    assert await shield.patching.load_baseline(ctx, "target", kind) == active
    await shield.patching.save_baseline(ctx, "target", kind, {"enabled": False})
    assert await defender.set_pentest_tool_excludes("target", "kali", enabled=False) == ([TOOL_FOLDER], 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["address", "key", "credential"])
async def test_scan_requires_rechecking_exclusions_after_ssh_change(
    db_session, test_settings, shield, pentest_merge, monkeypatch, change,
):
    defender, ctx, _merge = pentest_merge
    monkeypatch.setitem(shield.defender.PENTEST_TOOL_FOLDERS, "kali", (TOOL_FOLDER,))
    monkeypatch.setattr(defender, "host_status", AsyncMock(return_value={"os_id": "kali"}))
    check_folder = AsyncMock(return_value=None)
    monkeypatch.setattr(defender, "_folder_problem", check_folder)
    scan = AsyncMock(return_value=(shield.antivirus.ScanResult(status="clean"), "", 0))
    monkeypatch.setattr(defender, "_scan_on_host", scan)
    if change == "credential":
        for is_default in (True, False):
            credential = await hosts.add_credential(
                db_session, test_settings, host_id="target", kind="ssh_password", username="root", port=22,
                secret_value="test", is_default=is_default,
            )
        await db_session.commit()
    await defender.set_pentest_tool_excludes("target", "kali", enabled=True)

    async def exclusions():
        await defender.start_scans([await ctx.hosts.get("target")], "deep", paths=["/usr/share"], trigger="manual", wait=True)
        return scan.await_args.args[-1]["exclude_paths"]

    assert TOOL_FOLDER in await exclusions()
    if change == "address":
        await hosts.update_host(db_session, "target", address="192.0.2.21")
    elif change == "credential":
        await hosts.make_default_credential(db_session, "target", credential.id)
    else:
        key = (await db_session.scalars(select(KnownHostKey).where(KnownHostKey.host_id == "target"))).one()
        key.fingerprint = "replacement-server-key"
    await db_session.commit()
    assert TOOL_FOLDER not in await exclusions()
    await defender.set_pentest_tool_excludes("target", "kali", enabled=True)
    assert TOOL_FOLDER in await exclusions()
    assert check_folder.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("username", ["first", "second"])
async def test_scan_with_exclusions_refuses_a_new_default_login_before_connecting(
    db_session, test_settings, shield, pentest_merge, monkeypatch, username,
):
    defender, ctx, _merge = pentest_merge

    async def add_login(username, *, default):
        return await hosts.add_credential(
            db_session, test_settings, host_id="target", kind="ssh_password", username=username, port=22,
            secret_value="test", is_default=default,
        )

    first = await add_login("first", default=True)
    second = await add_login(username, default=False)
    await db_session.commit()
    identity = await ctx.hosts.ssh_identity("target")
    await shield.patching.save_baseline(ctx, "target", shield.defender.PENTEST_EXCLUDES_KIND, {
        "folders": [TOOL_FOLDER], "checked": {TOOL_FOLDER: [identity]},
    })
    connect = AsyncMock(return_value=object())
    run = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(ssh.get_ssh_pool(), "get", connect)
    monkeypatch.setattr(ssh, "run", run)
    scan = defender._scan_on_host

    async def change_login_after_selecting_folders(host, scan_id, kind, paths, settings, **kwargs):
        assert TOOL_FOLDER in settings["exclude_paths"]
        first.is_default, second.is_default = False, True
        await db_session.commit()
        return await scan(host, scan_id, kind, paths, settings, **kwargs)

    monkeypatch.setattr(defender, "_scan_on_host", change_login_after_selecting_folders)
    target = await ctx.hosts.get("target")
    await defender.start_scans([target], "deep", paths=["/usr/share"], trigger="manual", wait=True)

    [result] = await defender.list_scans(host=target.id, show_output=True)
    assert result["status"] == "error" and "SSH-Ziel" in result["error"]
    connect.assert_not_awaited()
    run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("source_port", "legacy"), [(22, False), (2222, False), (22, True)])
async def test_merge_uses_the_confirmed_realtime_endpoint_after_login_removal(
    db_session, test_settings, shield, pentest_merge, monkeypatch, source_port, legacy,
):
    defender, ctx, merge = pentest_merge
    api = shield.defender_api
    kind = shield.defender.rt.STATE_KIND
    source_login = await hosts.add_credential(
        db_session, test_settings, host_id="source", kind="ssh_password", username="root", port=source_port,
        secret_value="test",
    )
    await hosts.add_credential(
        db_session, test_settings, host_id="target", kind="ssh_password", username="root", port=22,
        secret_value="test",
    )
    await db_session.commit()
    monkeypatch.setattr(ctx.settings, "get", AsyncMock(return_value={}))
    executor = api.DefenderExecutor(ctx, defender)

    async def switch(host_id, enabled):
        host = await ctx.hosts.get(host_id)
        payload = {"enable": enabled, "watch": ["/tmp"], "exclude": [], "max_mb": 50}
        if enabled:
            payload["ssh_identity"] = await ctx.hosts.ssh_identity(host.id)
        payload["command"] = await api.ActionCommands(defender).build(api.ACTION_REALTIME, host, payload)
        marker = "@@realtime-on" if enabled else "@@realtime-off"
        monkeypatch.setattr(ctx.exec, "run", AsyncMock(return_value=SimpleNamespace(
            exit_code=0, stdout=marker + "\n", stderr="", duration_ms=0,
        )))
        result = await executor.execute(ActionRequest(
            action_type=api.ACTION_REALTIME, host_ref=host_id, proposed_by=Actor.extension("shield"),
            reason="Wächter umstellen", payload=payload,
        ))
        assert result.success, result.error
        return await shield.patching.load_baseline(ctx, host_id, kind)

    active = await switch("target", True)
    disabled = await switch("source", False)
    if legacy:
        disabled.pop("ssh_identity", None)
        await shield.patching.save_baseline(ctx, "source", kind, disabled)
    await hosts.delete_credential(db_session, "source", source_login.id)
    source_key = (await db_session.scalars(select(KnownHostKey).where(KnownHostKey.host_id == "source"))).one()
    await db_session.delete(source_key)
    await db_session.commit()

    await merge()

    assert await shield.patching.load_baseline(ctx, "target", kind) == (disabled if source_port == 22 and not legacy else active)


@pytest.mark.asyncio
async def test_merge_waits_for_realtime_to_stop_on_a_different_address(db_session, shield, pentest_merge):
    _defender, ctx, merge = pentest_merge
    await hosts.update_host(db_session, "source", address="192.0.2.21")
    await db_session.commit()
    kind = shield.defender.rt.STATE_KIND
    await shield.patching.save_baseline(ctx, "source", kind, {"enabled": True})

    connection = await db_session.connection()
    assert await connection.run_sync(merge_matches) == {}
    await db_session.commit()

    await shield.patching.save_baseline(ctx, "source", kind, {"enabled": False})
    await merge()
    assert await shield.patching.load_baseline(ctx, "target", kind) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target_port", [2222, 22, None])
async def test_merge_waits_after_the_running_watchers_default_login_is_deleted(
    db_session, test_settings, shield, pentest_merge, target_port,
):
    _defender, ctx, _merge = pentest_merge
    source_login = await hosts.add_credential(
        db_session, test_settings, host_id="source", kind="ssh_password", username="root", port=22, secret_value="test",
    )
    if target_port is not None:
        await hosts.add_credential(
            db_session, test_settings, host_id="target", kind="ssh_password", username="root", port=target_port,
            secret_value="test",
        )
    await db_session.commit()
    identity = await ctx.hosts.ssh_identity("source")
    assert identity is not None
    kind = shield.defender.rt.STATE_KIND
    active = {"enabled": True, "ssh_identity": identity, "exclude": [TOOL_FOLDER]}
    await shield.patching.save_baseline(ctx, "source", kind, active)
    assert await shield.patching.load_baseline(ctx, "target", kind) is None
    assert await hosts.delete_credential(db_session, "source", source_login.id)
    await db_session.commit()
    assert await hosts.default_credential(db_session, "source") is None

    connection = await db_session.connection()
    assert await connection.run_sync(merge_matches) == {}
    await db_session.commit()

    assert await shield.patching.load_baseline(ctx, "source", kind) == active
    assert await shield.patching.load_baseline(ctx, "target", kind) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("target_has_default", "bound"), [(False, False), (False, True), (True, False)])
async def test_merge_preserves_the_running_realtime_watchers_login(
    db_session, test_settings, shield, pentest_merge, target_has_default, bound,
):
    _defender, ctx, merge = pentest_merge
    source_credential = await hosts.add_credential(
        db_session, test_settings, host_id="source", kind="ssh_password", username="root", port=22, secret_value="test",
    )
    if target_has_default:
        await hosts.add_credential(
            db_session, test_settings, host_id="target", kind="ssh_password", username="reader", port=22,
            secret_value="test",
        )
    await db_session.commit()
    kind = shield.defender.rt.STATE_KIND
    active = {"enabled": True, "changed_at": "2026-10-16T06:00:00+00:00"}
    if bound:
        active["ssh_identity"] = await ctx.hosts.ssh_identity("source")
        assert active["ssh_identity"] is not None
    await shield.patching.save_baseline(ctx, "source", kind, active)

    if target_has_default:
        await shield.patching.save_baseline(ctx, "target", kind, {"enabled": False, "changed_at": "2026-10-16T05:00:00+00:00"})
        connection = await db_session.connection()
        assert await connection.run_sync(merge_matches) == {}
        await db_session.commit()
        assert await shield.patching.load_baseline(ctx, "source", kind) == active
        await shield.patching.save_baseline(ctx, "source", kind, {"enabled": False})
    await merge()
    target_credential = await hosts.default_credential(db_session, "target")
    if target_has_default:
        assert target_credential.username == "reader"
    else:
        assert target_credential.id == source_credential.id
        assert await shield.patching.load_baseline(ctx, "target", kind) == active
        if bound:
            assert await ctx.hosts.ssh_identity("target") == active["ssh_identity"]


@pytest.mark.asyncio
async def test_scan_result_uses_merge_target(db_session, tmp_path, shield, monkeypatch):
    connection = await db_session.connection()
    await connection.run_sync(shield.models.Base.metadata.create_all)
    source = Host(
        id="source", name="entdeckt", address="192.0.2.20", provider_ext_id="test-ext", provider_ref="node/100",
        host_metadata={"identity_addresses": ["192.0.2.20"]},
    )
    target = Host(id="target", name="von-hand", address="192.0.2.20")
    db_session.add_all([
        source,
        target,
        shield.models.ScanRecord(
            id="scan", host_id=source.id, host_name=source.name, kind="quick", paths=["/tmp"], trigger="manual",
            status="running", infected=0, started_at=utcnow(),
        ),
    ])
    await db_session.flush()
    await db_session.refresh(source, ["tags", "credentials"])
    scanned_host = hosts.host_to_sdk(source)

    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    _, _, ctx = _build(
        tmp_path, ext_id=manifest["id"], legacy_ids=manifest["legacy_ids"], permissions=["hosts.read", "audit.write"],
    )
    real_get = ctx.hosts.get

    async def get_then_merge(host_id):
        found = await real_get(host_id)
        assert await connection.run_sync(merge_matches) == {source.id: target.id}
        await db_session.commit()
        return found

    monkeypatch.setattr(ctx.hosts, "get", get_then_merge)
    monkeypatch.setattr(ctx.audit, "log", AsyncMock())
    monkeypatch.setattr(ctx.notify, "send", AsyncMock())
    result = shield.antivirus.ScanResult(
        status="infected", infected=1, files_scanned=1, findings=[("/tmp/eicar", "Test.Eicar")],
    )
    defender = shield.defender.Defender(ctx)
    await defender._record_scan(
        scanned_host, "scan", "quick", result, "", 0, {"auto_quarantine": False},
    )

    finding = (await db_session.execute(select(shield.models.FindingRecord))).scalar_one()
    scan = await db_session.get(shield.models.ScanRecord, "scan")
    saved = await defender.list_findings(status="detected")
    assert finding.host_id == target.id
    assert scan is not None and scan.host_id == target.id and scan.status == "infected"
    assert [row["host_id"] for row in saved] == [target.id]


@pytest.mark.asyncio
async def test_findings_survive_a_merge_that_races_the_scan_write(tmp_path, shield, monkeypatch):
    import sqlite3

    from nodvard_deck.config import Settings
    from nodvard_deck.db.session import create_engine_for, reset_engine_cache, set_engine_for_testing
    from nodvard_deck.models import Base
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker

    path = tmp_path / "race.db"
    engine = create_engine_for(Settings(database_url=f"sqlite+aiosqlite:///{path}"))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(shield.models.Base.metadata.create_all)
        set_engine_for_testing(engine)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            session.add_all([
                Host(id="source", name="entdeckt", address="192.0.2.20"),
                Host(id="target", name="von-hand", address="192.0.2.21"),
                shield.models.ScanRecord(
                    id="scan", host_id="source", host_name="entdeckt", kind="quick", paths=["/tmp"], trigger="manual",
                    status="running", infected=0, started_at=utcnow(),
                ),
            ])
            await session.commit()
            source = await session.get(Host, "source")
            await session.refresh(source, ["tags", "credentials"])
            scanned_host = hosts.host_to_sdk(source)

        manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
        _, _, ctx = _build(
            tmp_path / "ctx", ext_id=manifest["id"], legacy_ids=manifest["legacy_ids"],
            permissions=["hosts.read", "audit.write"],
        )
        monkeypatch.setattr(ctx.audit, "log", AsyncMock())
        monkeypatch.setattr(ctx.notify, "send", AsyncMock())

        merged = []
        armed = {"on": False}

        def merge_from_second_connection(_conn, _cursor, statement, *_rest):
            # Der Merge kommt gleichzeitig über eine eigene Verbindung, sobald die erste Anweisung am Scan gelaufen ist.
            if not armed["on"] or "ext_nexus_soc_scans" not in statement:
                return
            armed["on"] = False
            other = sqlite3.connect(path, timeout=0.3)
            try:
                other.execute("UPDATE ext_nexus_soc_scans SET host_id = 'target' WHERE host_id = 'source'")
                other.execute("DELETE FROM hosts WHERE id = 'source'")
                other.commit()
                merged.append(True)
            except sqlite3.OperationalError:
                merged.append(False)
            finally:
                other.close()

        real_get = ctx.hosts.get

        async def get_then_arm(host_id):
            found = await real_get(host_id)
            armed["on"] = True
            return found

        monkeypatch.setattr(ctx.hosts, "get", get_then_arm)
        event.listen(engine.sync_engine, "after_cursor_execute", merge_from_second_connection)
        result = shield.antivirus.ScanResult(
            status="infected", infected=1, files_scanned=1, findings=[("/tmp/eicar", "Test.Eicar")],
        )
        await shield.defender.Defender(ctx)._record_scan(
            scanned_host, "scan", "quick", result, "", 0, {"auto_quarantine": False},
        )

        async with async_sessionmaker(engine)() as session:
            host_ids = set((await session.execute(select(Host.id))).scalars())
            finding = (await session.execute(select(shield.models.FindingRecord))).scalar_one()
        assert merged, "der Merge wurde nicht ausgelöst"
        assert merged == [False] or finding.host_id == "target"
        assert finding.host_id in host_ids
    finally:
        await engine.dispose()
        reset_engine_cache()
