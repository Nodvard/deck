"""Gemeinsame Statusabfragen und Zustandswechsel des Bot-Wächters."""
from __future__ import annotations

import contextlib
import json
import sys
from types import SimpleNamespace

import pytest

from test_ext_gameserver_bots import EXT_SRC, _Settings, _async, _bots


@pytest.fixture(autouse=True)
def _path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_SRC))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_gameserver"):
            del sys.modules[name]


def _entry(name="eins", **over):
    return {"name": name, "host_id": "h1", "template": "python", "desired": {"autostart": True}, **over}


def _host(**over):
    return SimpleNamespace(id="h1", status="up", os_family="linux", tags=["bots"], **over)


async def test_status_batches_containers_and_metrics_only_on_request(monkeypatch):
    from nodvard_deck_ext_gameserver.bots import bot_status

    calls = []
    async def run(host, argv, **kw):
        calls.append(argv)
        if argv[1] == "ps":
            out = "012345abcdef\n012345abcdee\n"
        elif argv[1] == "inspect":
            out = "\n".join(json.dumps({"bot": name, "name": f"/nodvard-bot-{name}", "state": "running", "spec": "hash",
                                       "restart_count": 3, "started_at": "2026-11-14T10:00:00Z"}) for name in ("eins", "zwei"))
        elif argv[1] == "stats":
            out = json.dumps({"Name": "nodvard-bot-eins", "CPUPerc": "2%", "MemUsage": "32MiB / 512MiB"})
        elif argv[0] == "du":
            out = "4\t/home/u/bots/eins/data\n"
        else:
            raise AssertionError(argv)
        return SimpleNamespace(exit_code=0, stdout=out, stderr="")
    ctx = SimpleNamespace(settings=_Settings({"bot_hosts": {"h1": {"base_dir": "/home/u/bots"}}}),
                          exec=SimpleNamespace(run_argv=run, read_access=lambda *a, **kw: contextlib.nullcontext()))
    statuses = bot_status.BotStatus(ctx, _bots().store.BotStore(ctx))
    bots = {n: _entry(n) for n in ("eins", "zwei", "drei")}
    host = _host()
    first = await statuses.get(host, bots)
    assert first["eins"]["state"] == "running" and first["eins"]["restart_count"] == 3
    assert first["drei"]["state"] == "missing"
    assert len(calls) == 2 and calls[0] == _bots().commands.list_containers()
    await statuses.get(host, bots)
    assert len(calls) == 2
    full = await statuses.get(host, bots, metrics=True)
    assert len([c for c in calls if c[1] == "ps"]) == 2
    assert full["eins"]["cpu"] == "2%" and full["eins"]["data_bytes"] == 4096
    assert len([c for c in calls if c[1] == "stats"]) == 1
    statuses.invalidate("eins")
    await statuses.get(host, bots)
    assert len([c for c in calls if c[1] == "ps"]) == 3


async def test_status_error_cache_lasts_sixty_seconds(monkeypatch):
    from nodvard_deck_ext_gameserver.bots import bot_status

    now = [0.0]
    monkeypatch.setattr(bot_status.time, "monotonic", lambda: now[0])
    calls = []
    async def run(*args, **kw):
        calls.append(1)
        return SimpleNamespace(exit_code=1, stdout="", stderr="Fehler")
    ctx = SimpleNamespace(exec=SimpleNamespace(run_argv=run, read_access=lambda *a, **kw: contextlib.nullcontext()))
    statuses = bot_status.BotStatus(ctx, None)
    assert (await statuses.get(_host(), {"eins": _entry()}))["eins"]["state"] == "unknown"
    now[0] = 21
    await statuses.get(_host(), {"eins": _entry()})
    assert len(calls) == 1
    now[0] = 61
    await statuses.get(_host(), {"eins": _entry()})
    assert len(calls) == 2


@pytest.mark.parametrize("container_id", ["--help", "a" * 11, "a" * 65, "A" * 12, "g" * 12, "012345abcdef;id"])
async def test_status_rejects_invalid_container_ids_before_inspect(container_id):
    from nodvard_deck_ext_gameserver.bots.bot_status import BotStatus

    calls = []
    async def run(host, argv, **kw):
        calls.append(argv)
        return SimpleNamespace(exit_code=0, stdout=f"012345abcdef\n{container_id}\n" if argv[1] == "ps" else "", stderr="")
    ctx = SimpleNamespace(exec=SimpleNamespace(run_argv=run, read_access=lambda *a, **kw: contextlib.nullcontext()))
    result = await BotStatus(ctx, None).get(_host(), {"eins": _entry()})
    assert result["eins"]["state"] == "unknown" and result["eins"]["error"]
    assert calls == [_bots().commands.list_containers()]


@pytest.mark.parametrize("container_name", ["/fremder-container", "/nodvard-bot-zwei", "nodvard-bot-eins"])
async def test_status_does_not_accept_foreign_container_names(container_name):
    from nodvard_deck_ext_gameserver.bots.bot_status import BotStatus

    calls = []
    async def run(host, argv, **kw):
        calls.append(argv)
        out = "012345abcdef\n" if argv[1] == "ps" else json.dumps({
            "bot": "eins", "name": container_name, "state": "running", "spec": "hash",
            "restart_count": 3, "started_at": "2026-11-14T10:00:00Z",
        })
        return SimpleNamespace(exit_code=0, stdout=out, stderr="")
    ctx = SimpleNamespace(exec=SimpleNamespace(run_argv=run, read_access=lambda *a, **kw: contextlib.nullcontext()))
    result = await BotStatus(ctx, None).get(_host(), {"eins": _entry()})
    assert result["eins"]["state"] == "missing" and result["eins"]["restart_count"] == 0
    assert len(calls) == 2


def _watch_ctx(tmp_path, *, autostart=True):
    sent = []
    window = [False]
    current = {"state": "stopped", "restart_count": 0, "error": None}
    host = _host()
    async def send(notification):
        sent.append(notification)
        return SimpleNamespace(suppressed=False)
    async def get(host, bots, **kw):
        assert kw == {"fresh": True}
        return {name: dict(current) for name in bots}
    async def hosts(*, tag):
        assert tag == "bots"
        return [host]
    ctx = SimpleNamespace(data_dir=tmp_path, settings=_Settings({"bots": {"eins": _entry(desired={"autostart": autostart})}}),
                          hosts=SimpleNamespace(list=hosts), notify=SimpleNamespace(send=send, would_suppress=lambda **kw: _async(window[0])))
    return ctx, _bots().store.BotStore(ctx), SimpleNamespace(get=get), sent, window, current, host


async def test_watch_stopped_after_two_checks_persists_and_rearms(tmp_path):
    from nodvard_deck_ext_gameserver.bots.watch import run_bot_watch

    ctx, store, statuses, sent, _, current, _ = _watch_ctx(tmp_path)
    game = tmp_path / "watch-state.json"
    game.write_text('{"spiel": 7}')
    assert (await run_bot_watch(ctx, store, statuses))["notified"] == 0
    assert (await run_bot_watch(ctx, store, statuses))["notified"] == 1
    await run_bot_watch(ctx, store, statuses)
    assert [n.correlation_id for n in sent] == ["gameserver-bot-down:eins"]
    assert json.loads((tmp_path / "watch-bots.json").read_text())["eins"]["state"] == "stopped"
    assert game.read_text() == '{"spiel": 7}'
    current["state"] = "running"
    await run_bot_watch(ctx, store, statuses)
    current["state"] = "stopped"
    await run_bot_watch(ctx, store, statuses)
    await run_bot_watch(ctx, store, statuses)
    assert len(sent) == 2


async def test_watch_does_not_notify_in_maintenance_and_reports_afterwards(tmp_path):
    from nodvard_deck_ext_gameserver.bots.watch import run_bot_watch

    ctx, store, statuses, sent, window, _, _ = _watch_ctx(tmp_path)
    window[0] = True
    for _ in range(3):
        await run_bot_watch(ctx, store, statuses)
    assert sent == []
    window[0] = False
    await run_bot_watch(ctx, store, statuses)
    assert len(sent) == 1


async def test_watch_ignores_deliberate_stop_but_missing_only_once(tmp_path):
    from nodvard_deck_ext_gameserver.bots.watch import run_bot_watch

    ctx, store, statuses, sent, _, current, _ = _watch_ctx(tmp_path, autostart=False)
    for _ in range(3):
        await run_bot_watch(ctx, store, statuses)
    assert sent == []
    current["state"] = "missing"
    await run_bot_watch(ctx, store, statuses)
    current["state"] = "running"
    await run_bot_watch(ctx, store, statuses)
    current["state"] = "missing"
    for _ in range(3):
        await run_bot_watch(ctx, store, statuses)
    assert [n.correlation_id for n in sent] == ["gameserver-bot-missing:eins"]


async def test_watch_restart_jump_requires_five_in_ten_minutes(tmp_path, monkeypatch):
    from nodvard_deck_ext_gameserver.bots import watch

    now = [1000.0]
    monkeypatch.setattr(watch.time, "time", lambda: now[0])
    ctx, store, statuses, sent, _, current, _ = _watch_ctx(tmp_path)
    current.update(state="running", restart_count=2)
    await watch.run_bot_watch(ctx, store, statuses)
    now[0] += 300
    current["restart_count"] = 6
    await watch.run_bot_watch(ctx, store, statuses)
    assert sent == []
    current["restart_count"] = 7
    await watch.run_bot_watch(ctx, store, statuses)
    await watch.run_bot_watch(ctx, store, statuses)
    assert [n.correlation_id for n in sent] == ["gameserver-bot-loop:eins"]
    now[0] += 601
    current["restart_count"] = 20
    await watch.run_bot_watch(ctx, store, statuses)
    assert len(sent) == 1
    now[0] += 10
    current["restart_count"] = 25
    await watch.run_bot_watch(ctx, store, statuses)
    assert len(sent) == 2
    current["restart_count"] = 0
    await watch.run_bot_watch(ctx, store, statuses)
    current["restart_count"] = 5
    await watch.run_bot_watch(ctx, store, statuses)
    assert len(sent) == 3


@pytest.mark.parametrize("host_state", ["down", "maintenance"])
async def test_watch_skips_hosts_outside_live_statuses(tmp_path, host_state):
    from nodvard_deck_ext_gameserver.bots.watch import run_bot_watch

    ctx, store, statuses, sent, _, _, host = _watch_ctx(tmp_path)
    host.status = host_state
    async def forbidden(*args, **kw):
        pytest.fail("Host darf nicht abgefragt werden")
    statuses.get = forbidden
    assert await run_bot_watch(ctx, store, statuses) == {"checked": 0, "notified": 0}
    assert not sent
