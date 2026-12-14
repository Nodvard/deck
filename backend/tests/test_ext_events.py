import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from exec_gate_helpers import execute_approved
from nodvard_deck.core import gate, ssh
from nodvard_deck.core.events import EventBus, get_event_bus
from nodvard_deck.core.ws_hub import WsHub
from nodvard_deck.ext.context import EventsHandle, ExecHandle, _PermissionChecker
from nodvard_sdk import Event, Host, load_manifest
from nodvard_sdk.errors import ActionBlocked, PermissionDenied


@pytest.fixture
def bus(monkeypatch):
    bus = EventBus()
    bus._publish_ws = AsyncMock()
    monkeypatch.setattr("nodvard_deck.ext.context.get_event_bus", lambda: bus)
    return bus


@pytest.mark.parametrize("source", ["action", "ssh"])
@pytest.mark.parametrize("fail", [False, True])
async def test_event_handlers_have_no_ssh_approval_from_the_publisher(db_session, monkeypatch, bus, source, fail):
    host = Host(id="h1", name="Server", display_name="Server", address="192.0.2.1")
    perm = _PermissionChecker("receiver", ["hosts.execute", "events.subscribe:test-ext.*"])
    events = EventsHandle(perm, "receiver")
    execute = ExecHandle(perm, settings=None)
    execute._connection = AsyncMock(return_value=object())
    monkeypatch.setattr(ssh, "run", AsyncMock(return_value=(0, "", "")))
    blocked = []
    executions = []
    tasks = []

    async def attempt(label):
        executions.append(gate.current_execution_id())
        try:
            await execute.run(host, "touch /tmp/ereignis")
        except ActionBlocked as exc:
            blocked.append((label, exc.rule))

    async def handler(event):
        await attempt("handler")
        tasks.append(asyncio.create_task(attempt("task")))
        if fail:
            raise RuntimeError("Behandler fehlgeschlagen")

    events.subscribe("test-ext.*", handler)

    async def publish():
        before = gate.current_execution_id()
        gate.require_execution(host.id, ext_id="test-ext")
        await bus.publish(Event(name="test-ext.changed"))
        await asyncio.gather(*tasks)
        gate.require_execution(host.id, ext_id="test-ext")
        assert gate.current_execution_id() == before

    if source == "action":
        await execute_approved(db_session, publish, host_id=host.id)
    else:
        with gate.authorized_ssh(host.id, operations=frozenset({"command"})):
            await publish()

    assert blocked == [("handler", "action_gate"), ("task", "action_gate")]
    assert executions == [None, None]
    execute._connection.assert_not_awaited()
    ssh.run.assert_not_awaited()


@pytest.mark.parametrize("name,permissions,error", [
    ("other.changed", [], PermissionDenied),
    ("test-ext-other.changed", [], PermissionDenied),
    ("other.changed", ["events.subscribe:other.*"], PermissionDenied),
    ("other.changed", ["events.publish:other.created"], PermissionDenied),
    ("action.executed", ["*"], ValueError),
    ("host.status_changed", ["events.publish:host.*"], ValueError),
    ("job.finished", ["*"], ValueError),
    ("notification.created", ["*"], ValueError),
    ("audit.created", ["*"], ValueError),
    ("system.started", ["*"], ValueError),
    ("extension.enabled", ["*"], ValueError),
    ("changed", ["*"], ValueError),
    ("test-ext.*", ["*"], ValueError),
    ("test-ext.", ["*"], ValueError),
])
async def test_publish_rejects_foreign_or_invalid_event_names(bus, name, permissions, error):
    events = EventsHandle(_PermissionChecker("test-ext", permissions), "test-ext")
    received = AsyncMock()
    bus.subscribe("*", received)

    with pytest.raises(error):
        await events.publish(Event(name=name))

    received.assert_not_awaited()
    bus._publish_ws.assert_not_awaited()


@pytest.mark.parametrize("pattern,permissions,error", [
    ("other.*", [], PermissionDenied),
    ("test-ext-other.*", [], PermissionDenied),
    ("action.*", ["hosts.execute"], PermissionDenied),
    ("other.*", ["events.publish:other.*"], PermissionDenied),
    ("other.*", ["events.subscribe:other.changed"], PermissionDenied),
    ("*", [], PermissionDenied),
    ("test-ext*.*", ["*"], ValueError),
    ("changed", ["*"], ValueError),
    ("test-ext.", ["*"], ValueError),
])
def test_subscribe_rejects_foreign_or_invalid_patterns(bus, pattern, permissions, error):
    events = EventsHandle(_PermissionChecker("test-ext", permissions), "test-ext")

    with pytest.raises(error):
        events.subscribe(pattern, AsyncMock())

    assert bus.matching_handlers("other.changed") == []
    assert bus.matching_handlers("test-ext.changed") == []
    assert events._subscriptions == []


@pytest.mark.parametrize("namespace", ["test-ext", "old-ext", "stored-ext"])
async def test_own_event_names_and_aliases_need_no_extra_permission(bus, namespace):
    events = EventsHandle(_PermissionChecker("test-ext", []), "test-ext", own_ids=["old-ext", "stored-ext"])
    received = AsyncMock()
    events.subscribe(f"{namespace}.*", received)
    event = Event(name=f"{namespace}.changed")

    await events.publish(event)

    received.assert_awaited_once_with(event)
    events.unsubscribe_all()
    await events.publish(event)
    received.assert_awaited_once()


@pytest.mark.parametrize("permissions", [
    ["events.publish:other.changed", "events.subscribe:other.*"],
    ["events.publish:other.*", "events.subscribe:*"],
])
async def test_foreign_events_use_scoped_permissions(bus, permissions):
    events = EventsHandle(_PermissionChecker("test-ext", permissions), "test-ext")
    received = AsyncMock()
    events.subscribe("other.*", received)
    event = Event(name="other.changed")

    await events.publish(event)

    received.assert_awaited_once_with(event)


@pytest.mark.parametrize("ext_id,own_ids,name", [
    ("system", [], "system.started"),
    ("test-ext", ["action"], "action.executed"),
])
async def test_core_namespaces_need_subscription_permission_even_for_own_ids(bus, ext_id, own_ids, name):
    events = EventsHandle(_PermissionChecker(ext_id, []), ext_id, own_ids=own_ids)

    with pytest.raises(ValueError):
        await events.publish(Event(name=name))
    with pytest.raises(PermissionDenied):
        events.subscribe(name, AsyncMock())


async def test_global_subscription_requires_and_accepts_explicit_permission(bus):
    events = EventsHandle(_PermissionChecker("test-ext", ["events.subscribe:*"]), "test-ext")
    received = AsyncMock()
    events.subscribe("*", received)

    await bus.publish(Event(name="host.changed"))
    await bus.publish(Event(name="other.changed"))

    assert [call.args[0].name for call in received.await_args_list] == ["host.changed", "other.changed"]


@pytest.mark.parametrize("name", ["test-ext.changed", "extension.enabled"])
async def test_handler_changes_do_not_reach_other_subscribers_or_websocket(monkeypatch, name):
    hub = WsHub()
    socket = AsyncMock()
    hub.subscribe(hub.connect(socket, user_id="u1"), "events")
    monkeypatch.setattr("nodvard_deck.core.ws_hub.get_ws_hub", lambda: hub)
    bus = get_event_bus()
    events = EventsHandle(_PermissionChecker("test-ext", ["events.subscribe:extension.enabled"]), "test-ext")
    received = AsyncMock()

    async def change(event):
        event.name = "extension.disabled"
        event.payload["module"]["id"] = "other"
        event.correlation_id = "other"

    events.subscribe(name, change)
    events.subscribe(name, received)
    event = Event(name=name, payload={"module": {"id": "test-ext"}}, correlation_id="original")
    original = event.model_copy(deep=True)
    if name == "extension.enabled":
        await bus.publish(event)
    else:
        await events.publish(event)

    if name == "extension.enabled":
        socket.send_json.assert_awaited_once_with({
            "type": "event",
            "channel": "events",
            "payload": {"name": name, "data": original.payload, "correlation_id": original.correlation_id},
        })
    else:
        socket.send_json.assert_not_awaited()
    received.assert_awaited_once_with(original)
    assert event == original


@pytest.mark.parametrize("extension,operation,name", [
    ("documents", "subscribe", "inventory.item_deleted"),
    ("documents", "subscribe", "inventory.started"),
    ("documents", "publish", "inventory.items_check_requested"),
    ("hello-world", "publish", "hello.tick"),
    ("scripts", "subscribe", "action.executed"),
    ("shield", "subscribe", "action.executed"),
])
async def test_bundled_modules_can_use_their_declared_events(bus, extension, operation, name):
    path = Path(__file__).resolve().parents[2] / "extensions" / extension / "extension.toml"
    manifest = load_manifest(path)
    events = EventsHandle(_PermissionChecker(manifest.id, manifest.permissions), manifest.id)
    received = AsyncMock()
    event = Event(name=name)

    if operation == "publish":
        bus.subscribe(name, received)
        await events.publish(event)
    else:
        events.subscribe(name, received)
        await bus.publish(event)

    received.assert_awaited_once_with(event)
