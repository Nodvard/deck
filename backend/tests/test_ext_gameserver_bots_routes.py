"""Bot-Routen mit Berechtigungen, Gate und bestätigter Suche."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from test_ext_gameserver_bots import EXT_SRC, _Settings, _auth_header, _bots, _enable
from test_ext_gameserver_profiles import _viewer_headers


@pytest.fixture(autouse=True)
def _path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_SRC))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_gameserver"):
            del sys.modules[name]


async def _setup(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import ExtensionRecord
    from nodvard_deck.services import hosts as hosts_service
    from nodvard_deck_ext_gameserver.bots.fingerprint import fingerprint

    host = await hosts_service.create_host(db_session, name="bot-pi", address="10.0.0.15", tags=["bots"])
    host.status = "down"
    await db_session.commit()
    token = await _enable(client, db_session, test_settings)
    # Ein echtes Geheimnis im Tresor samt dem Abdruck, den „Anwenden“ dafür gemerkt hätte.
    created = await client.post("/api/v1/secrets", headers=_auth_header(token), json={
        "label": "bot-secret:eins:DISCORD_TOKEN", "kind": "api_token", "value": "Wert-im-Tresor-4kT9",
    })
    assert created.status_code == 201, created.text
    ctx = get_extension_runtime().loaded["gameserver"].ctx
    applied_fp = await fingerprint(ctx, {"DISCORD_TOKEN": "Wert-im-Tresor-4kT9"})
    record = await db_session.get(ExtensionRecord, "gameserver")
    entry = {
        "name": "eins", "host_id": host.id, "template": "python", "state": "ready",
        "desired": {"memory_mb": 512, "cpus": 1.0, "autostart": True}, "secret_names": ["DISCORD_TOKEN"],
        "applied_hash": "alt", "secrets_version": 1, "applied_secrets_version": 1, "applied_secrets_fp": applied_fp,
    }
    record.settings = {"bots": {"eins": entry}, "bot_hosts": {host.id: {"base_dir": "/home/u/bots"}}, "host_tag": "spiele"}
    await db_session.flush()
    return host, _auth_header(token), record


async def test_bot_watch_is_registered_separately(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import get_extension_runtime

    await _enable(client, db_session, test_settings)
    scheduler = get_extension_runtime().scheduler
    bot_watch = scheduler.get("gameserver", "bots-watch")
    game_watch = scheduler.get("gameserver", "watch")
    assert bot_watch is not None and game_watch is not None and bot_watch is not game_watch


async def test_enable_registers_all_bot_routes(client, db_session, test_settings):
    from nodvard_deck.main import app

    await _enable(client, db_session, test_settings)
    app.openapi_schema = None
    try:
        paths = app.openapi()["paths"]
    finally:
        app.openapi_schema = None
    prefix = "/api/v1/ext/gameserver/bots"
    routes = {path.removeprefix(prefix): set(methods) for path, methods in paths.items() if path.startswith(prefix)}
    assert routes == {
        "": {"get", "post"},
        "/hosts/{host_id}/check": {"post"},
        "/{bot_id}/config": {"put"},
        "/{bot_id}/deletion": {"get"},
        "/{bot_id}/delete": {"post"},
        "/{bot_id}/{action}": {"post"},
        "/hosts/{host_id}/search": {"post"},
        "/hosts/{host_id}/import": {"post"},
        "/hosts/{host_id}/{bot_id}/logs": {"get"},
    }
    assert "202" in paths[prefix]["post"]["responses"]


async def test_bot_list_reports_pending_drift_and_secret_versions(client, db_session, test_settings, monkeypatch):
    from nodvard_deck_ext_gameserver.bots.bot_status import BotStatus

    _, auth, record = await _setup(client, db_session, test_settings)
    async def get(self, host, bots, **kw):
        return {name: {"state": "running", "spec_hash": "anderer-stand", "restart_count": 0} for name in bots}
    monkeypatch.setattr(BotStatus, "get", get)
    url = "/api/v1/ext/gameserver/bots"
    data = (await client.get(url, headers=auth)).json()["bots"][0]
    assert data["pending"] and data["drifted"] and data["status"]["state"] == "running"
    entry = record.settings["bots"]["eins"]
    current_hash = _bots().executor.desired_spec(entry, "/home/u/bots").spec_hash()
    record.settings = {**record.settings, "bots": {"eins": {**entry, "applied_hash": current_hash}}}
    await db_session.flush()
    assert not (await client.get(url, headers=auth)).json()["bots"][0]["pending"]
    record.settings = {**record.settings, "bots": {"eins": {**record.settings["bots"]["eins"], "secrets_version": 2}}}
    await db_session.flush()
    assert (await client.get(url, headers=auth)).json()["bots"][0]["pending"]


@pytest.mark.parametrize("change,unconfirmed", [
    ({}, False),
    ({"applied_secrets_fp": None}, True),
    ({"applied_secrets_fp": None, "secret_names": []}, False),
    ({"applied_secrets_fp": None, "secrets_missing": True}, False),
    ({"applied_secrets_fp": None, "secret_names": ["kein name"]}, True),
])
async def test_bot_applied_without_fingerprint_needs_apply(client, db_session, test_settings, monkeypatch, change, unconfirmed):
    from nodvard_deck_ext_gameserver.bots.bot_status import BotStatus

    _, auth, record = await _setup(client, db_session, test_settings)
    async def get(self, host, bots, **kw):
        return {name: {"state": "running", "restart_count": 0} for name in bots}
    monkeypatch.setattr(BotStatus, "get", get)
    entry = record.settings["bots"]["eins"]
    current_hash = _bots().executor.desired_spec(entry, "/home/u/bots").spec_hash()
    entry = {**entry, "applied_hash": current_hash, **change}
    record.settings = {**record.settings, "bots": {"eins": {k: v for k, v in entry.items() if v is not None}}}
    await db_session.flush()
    data = (await client.get("/api/v1/ext/gameserver/bots", headers=auth)).json()["bots"][0]
    assert data["secrets_unconfirmed"] is unconfirmed and data["pending"] is unconfirmed


@pytest.mark.parametrize("action,risk", [("start", "low"), ("stop", "medium"), ("restart", "low"), ("apply", "medium"), ("delete", "high")])
async def test_routes_propose_bot_actions_with_bound_host(client, db_session, test_settings, monkeypatch, action, risk):
    from nodvard_deck.ext.context import ActionsHandle
    from nodvard_sdk import ActionStatus

    host, auth, _ = await _setup(client, db_session, test_settings)
    proposals = []
    async def propose(self, req, **kw):
        proposals.append(req)
        return SimpleNamespace(action_id="a1", status=ActionStatus.PROPOSED)
    monkeypatch.setattr(ActionsHandle, "propose", propose)
    response = await client.post(f"/api/v1/ext/gameserver/bots/eins/{action}", headers=auth,
                                 **({"json": {"remove_data": False}} if action == "delete" else {}))
    assert response.status_code == 202, response.text
    assert response.json()["risk"] == risk
    assert proposals[0].action_type == f"gameserver.bot_{action}" and proposals[0].host_ref == host.id
    assert proposals[0].payload["bot_id"] == "eins"
    if action == "delete":
        assert "DISCORD_TOKEN" in proposals[0].reason and "behalten" in proposals[0].reason


async def test_config_validates_limits_and_preserves_other_settings(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.ext.context import ExecHandle

    _, auth, record = await _setup(client, db_session, test_settings)
    async def forbidden(*args, **kwargs):
        pytest.fail("Speichern darf keine SSH-Befehle auslösen")
    monkeypatch.setattr(ExecHandle, "run_argv", forbidden)
    url = "/api/v1/ext/gameserver/bots/eins/config"
    desired = {"memory_mb": 1024, "cpus": 2.0, "autostart": False}
    for bad in ({"memory_mb": 127}, {"memory_mb": 4097}, {"memory_mb": True}, {"cpus": 0.24}, {"cpus": 4.1}, {"autostart": "false"}, {"path": "/etc"}):
        assert (await client.put(url, headers=auth, json={**desired, **bad})).status_code == 422
    res = await client.put(url, headers=auth, json=desired)
    assert res.status_code == 200, res.text
    await db_session.refresh(record)
    assert record.settings["bots"]["eins"]["desired"] == desired
    assert record.settings["bots"]["eins"]["applied_hash"] == "alt"
    assert record.settings["host_tag"] == "spiele"


async def test_config_does_not_create_operation_locks_for_unknown_bots(client, db_session, test_settings, monkeypatch):
    _, auth, _ = await _setup(client, db_session, test_settings)
    store_type = _bots().store.BotStore
    original = store_type.operation
    names = []
    def operation(self, name):
        names.append(name)
        return original(self, name)
    monkeypatch.setattr(store_type, "operation", operation)
    desired = {"memory_mb": 1024, "cpus": 2.0, "autostart": False}
    for name in ("unbekannt", "anderer-bot", "noch-einer"):
        response = await client.put(f"/api/v1/ext/gameserver/bots/{name}/config", headers=auth, json=desired)
        assert response.status_code == 404, response.text
    assert names == []
    response = await client.put("/api/v1/ext/gameserver/bots/eins/config", headers=auth, json=desired)
    assert response.status_code == 200, response.text
    assert names == ["eins"]


async def test_viewer_reads_status_but_cannot_operate_or_change_settings(client, db_session, test_settings):
    host, _, _ = await _setup(client, db_session, test_settings)
    auth = await _viewer_headers(client, db_session)
    assert (await client.get("/api/v1/ext/gameserver/bots", headers=auth)).status_code == 200
    for action in ("start", "stop", "restart", "apply", "delete"):
        res = await client.post(f"/api/v1/ext/gameserver/bots/eins/{action}", headers=auth, json={"remove_data": False})
        assert res.status_code == 403, res.text
    assert (await client.get("/api/v1/ext/gameserver/bots/eins/deletion", headers=auth)).status_code == 403
    assert (await client.put("/api/v1/ext/gameserver/bots/eins/config", headers=auth,
                             json={"memory_mb": 512, "cpus": 1.0, "autostart": True})).status_code == 403
    for action in ("search", "import"):
        assert (await client.post(f"/api/v1/ext/gameserver/bots/hosts/{host.id}/{action}", headers=auth,
                                  json={"names": ["neu"]})).status_code == 403


async def test_search_is_read_only_and_import_rereads_metadata(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.ext.context import ExecHandle

    host, auth, record = await _setup(client, db_session, test_settings)
    meta = {"name": "neu", "template": "python", "desired": {"memory_mb": 512, "cpus": 1.0, "autostart": True},
            "secret_names": ["TOKEN"], "token": "darf-nicht-in-settings"}
    calls = []
    async def run(self, host, argv, **kw):
        calls.append(argv)
        if argv[0] == "find":
            out = "neu\nunvollstaendig\nverknuepfung\n"
        elif argv[0] == "head":
            out = json.dumps(meta)
        elif argv[0] == "stat":
            out = "1000 700 directory" if argv[-1] == "/home/u/bots" else (
                "1000 600 regular file" if "/neu/" in argv[-1] else "1000 777 symbolic link")
        else:
            pytest.fail(f"Unerwarteter Befehl: {argv}")
        return SimpleNamespace(exit_code=0, stdout=out, stderr="")
    monkeypatch.setattr(ExecHandle, "run_argv", run)
    base = f"/api/v1/ext/gameserver/bots/hosts/{host.id}"
    response = await client.post(f"{base}/search", headers=auth)
    assert response.status_code == 200, response.text
    assert {r["name"]: r["complete"] for r in response.json()["found"]} == {"neu": True, "unvollstaendig": False, "verknuepfung": False}
    await db_session.refresh(record)
    assert set(record.settings["bots"]) == {"eins"}
    meta["desired"]["memory_mb"] = 1024
    assert (await client.post(f"{base}/import", headers=auth, json={"names": ["verknuepfung"]})).status_code == 422
    response = await client.post(f"{base}/import", headers=auth, json={"names": ["neu"]})
    assert response.status_code == 200, response.text
    await db_session.refresh(record)
    entry = record.settings["bots"]["neu"]
    assert entry["desired"]["memory_mb"] == 1024 and entry["secrets_missing"]
    assert entry["secret_names"] == ["TOKEN"]
    assert "darf-nicht-in-settings" not in json.dumps(record.settings)
    assert record.settings["host_tag"] == "spiele"
    assert all(c[0] in {"find", "head", "stat"} for c in calls)


def _discovery(*, name="neu", metadata_name="neu", metadata_kind="regular file", base_kind="directory", secrets=("TOKEN",)):
    base = "/home/u/bots"
    calls = []
    async def run(host, argv, **kw):
        calls.append(argv)
        if argv[0] == "stat":
            out = "1000 700 " + (base_kind if argv[-1] == base else metadata_kind)
        elif argv[0] == "find":
            out = name + "\n"
        elif argv[0] == "head":
            out = json.dumps({"name": metadata_name, "template": "python", "secret_names": list(secrets)})
        else:
            pytest.fail(f"Unerwarteter Befehl: {argv}")
        return SimpleNamespace(exit_code=0, stdout=out, stderr="")
    ctx = SimpleNamespace(exec=SimpleNamespace(run_argv=run), settings=_Settings({"bot_hosts": {"h1": {"base_dir": base}}}))
    return ctx, _bots().store.BotStore(ctx), SimpleNamespace(id="h1"), calls


@pytest.mark.parametrize(("secrets", "missing"), [((), False), (("TOKEN",), True)])
async def test_discovery_marks_secrets_missing_only_with_secret_names(secrets, missing):
    from nodvard_deck_ext_gameserver.bots.discovery import find_bots

    ctx, store, host, _ = _discovery(secrets=secrets)
    [item] = await find_bots(ctx, store, host)
    assert item["entry"]["secrets_missing"] is missing


async def test_discovery_rejects_metadata_name_that_differs_from_folder():
    from nodvard_deck_ext_gameserver.bots.discovery import find_bots

    ctx, store, host, calls = _discovery(metadata_name="anderer-bot")
    found = await find_bots(ctx, store, host)
    assert found == [{"name": "neu", "base_dir": "/home/u/bots", "complete": False}]
    assert any(c[0] == "head" for c in calls)


@pytest.mark.parametrize("kind", ["symbolic link", "directory"])
async def test_discovery_does_not_read_metadata_links_or_directories(kind):
    from nodvard_deck_ext_gameserver.bots.discovery import find_bots

    ctx, store, host, calls = _discovery(metadata_kind=kind)
    found = await find_bots(ctx, store, host)
    assert found == [{"name": "neu", "base_dir": "/home/u/bots", "complete": False}]
    assert not any(c[0] == "head" for c in calls)


@pytest.mark.parametrize("name", ["../neu", "-neu", "Neu", "neu bot", "n" * 32])
async def test_discovery_skips_invalid_folder_names(name):
    from nodvard_deck_ext_gameserver.bots.discovery import find_bots

    ctx, store, host, calls = _discovery(name=name, metadata_name=name)
    assert await find_bots(ctx, store, host) == []
    assert [c[0] for c in calls] == ["stat", "find"]


async def test_discovery_rejects_base_folder_link_before_listing():
    from nodvard_deck_ext_gameserver.bots.discovery import find_bots

    ctx, store, host, calls = _discovery(base_kind="symbolic link")
    with pytest.raises(ValueError, match="Verknüpfung"):
        await find_bots(ctx, store, host)
    assert [c[0] for c in calls] == ["stat"]
