"""Proxmox-Gäste in der Update-Zentrale: Erkennung, Weg zum Gast, Standardauswahl (nur lesend)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import tomllib
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from nodvard_sdk import Host
from nodvard_sdk.capabilities import GuestOps
from nodvard_sdk.types import GuestInfo, GuestReadError

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "shield"


@pytest.fixture(autouse=True)
def _shield_on_path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


def _guests():
    from nodvard_deck_ext_shield import guests

    return guests


def _guest(vmid="101", kind="lxc", cred=True, tags=(), os_family="linux", node="pve", **extra) -> Host:
    return Host(
        id=f"g{vmid}", name=f"proxmox-a-{kind}-{vmid}", display_name=f"gast-{vmid}", address="10.0.0.5",
        os_family=os_family, kind=kind, provider_ext_id="proxmox", provider_ref=f"a/{kind}/{node}/{vmid}",
        has_credential=cred, tags=list(tags), metadata={"connection": "a", "node": node, "vmid": vmid, **extra},
    )


def _node(cred=True, name="pve") -> Host:
    return Host(
        id=f"n-{name}", name=f"proxmox-a-{name}", display_name=name, address="10.0.0.2", kind="proxmox",
        provider_ext_id="proxmox", provider_ref=f"a/node/{name}", has_credential=cred,
    )


class FakeOps:
    def __init__(self, infos=None, busy=None, fail=False):
        self.infos = infos or {}
        self._busy = busy or {}
        self.fail = fail
        self.calls: list[str] = []

    async def guest_info(self, host):
        self.calls.append(f"info:{host.id}")
        if self.fail:
            raise RuntimeError("kaputt")
        return self.infos.get(host.id)

    async def busy(self, host):
        self.calls.append(f"busy:{host.id}")
        return self._busy.get(host.id)


def _ctx(hosts, ops):
    async def query(protocol):
        assert protocol is GuestOps
        return [ops] if ops is not None else []

    async def list_hosts(**_):
        return hosts

    return SimpleNamespace(hosts=SimpleNamespace(list=list_hosts), capabilities=SimpleNamespace(query=query))


def _info(power="running", locked=None) -> GuestInfo:
    return GuestInfo(kind="lxc", vmid="101", node="pve", power=power, locked=locked)


def test_manifest_requires_proxmox():
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))
    assert "proxmox" in manifest["extension"]["requires"]


@pytest.mark.parametrize(
    ("guest", "node", "way"),
    [
        (_guest(cred=True), None, "ssh"),
        (_guest(cred=False), _node(), "pct"),
        (_guest(cred=False), _node(cred=False), "none"),
        (_guest(cred=False), None, "none"),
        (_guest(kind="vm", cred=False), _node(), "none"),
        (_guest(kind="vm", cred=True), None, "ssh"),
        (_guest(os_family="windows", kind="vm"), None, "none"),
    ],
)
def test_choose_way(guest, node, way):
    assert _guests().choose_way(guest, node)[0] == way


def test_missing_node_names_the_node():
    way, note = _guests().choose_way(_guest(cred=False, node="berg"), None)
    assert way == "none" and "berg" in note and "Server & Zugänge" in note


def test_is_guest_skips_nodes_other_providers_and_gone():
    g = _guests()
    assert g.is_guest(_guest())
    assert not g.is_guest(_node())
    assert not g.is_guest(_guest().model_copy(update={"provider_ext_id": "docker"}))
    assert not g.is_guest(_guest(gone_since="2026-01-01"))


@pytest.mark.parametrize(
    ("way", "power", "tags", "selected"),
    [
        ("ssh", "running", (), True),
        ("pct", "running", (), True),
        ("ssh", "stopped", (), False),
        ("none", "running", (), False),
        ("ssh", "running", ("DB",), False),
        ("ssh", "running", ("nextcloud",), False),
    ],
)
def test_default_selection(way, power, tags, selected):
    assert _guests().default_selected(_guest(tags=tags), way, power) is selected


async def test_overview_rows():
    hosts = [
        _node(),
        _guest("101", cred=True),
        _guest("102", cred=False),
        _guest("103", kind="vm", cred=False),
        _guest("104", cred=True, tags=("db",)),
        _node(name="leer"),
    ]
    infos = {h.id: _info() for h in hosts if h.id.startswith("g")}
    infos["g102"] = _info("stopped")
    ops = FakeOps(infos)
    result = await _guests().Guests(_ctx(hosts, ops)).overview({"g101": {"count": 4, "manager": "apt", "checked_at": 1.0}})
    rows = {r["vmid"]: r for r in result["guests"]}
    assert set(rows) == {"101", "102", "103", "104"}
    assert rows["101"]["way"] == "ssh" and rows["101"]["selected"] and rows["101"]["updates"] == 4
    assert rows["101"]["updates_unchecked"] is False
    assert rows["102"]["way"] == "pct" and not rows["102"]["selected"] and "ausgeschaltet" in rows["102"]["note"]
    assert rows["103"]["way"] == "none" and "SSH" in rows["103"]["note"]
    assert not rows["104"]["selected"] and "Daten" in rows["104"]["note"]
    assert result["summary"] == {"guests": 4, "reachable": 3, "no_access": 1, "selected": 1}
    assert result["available"] is True


async def test_no_proxmox_module_is_empty_not_an_error():
    result = await _guests().Guests(_ctx([_node(), _guest()], None)).overview()
    assert result["available"] is False
    assert [r["note"] for r in result["guests"]] == ["Der Zustand des Gasts ist bei Proxmox gerade nicht lesbar."]
    assert not any(r["selected"] for r in result["guests"])


async def test_no_guests_returns_empty_list():
    result = await _guests().Guests(_ctx([_node()], FakeOps())).overview()
    assert result["guests"] == [] and result["summary"]["guests"] == 0


async def test_unreadable_guest_is_not_selected_and_does_not_break_others():
    hosts = [_guest("101"), _guest("102")]
    ops = FakeOps({"g102": _info()})
    rows = {r["vmid"]: r for r in (await _guests().Guests(_ctx(hosts, ops)).overview())["guests"]}
    assert rows["101"]["power"] == "unknown" and not rows["101"]["selected"] and rows["101"]["note"]
    assert rows["102"]["selected"]


async def test_exception_in_ops_is_contained():
    result = await _guests().Guests(_ctx([_guest()], FakeOps(fail=True))).overview()
    row = result["guests"][0]
    assert row["power"] == "unknown" and not row["selected"]


async def test_backup_lock_and_busy_are_reported():
    hosts = [_guest("101"), _guest("102")]
    ops = FakeOps({"g101": _info(locked="backup"), "g102": _info()}, busy={"g102": "Auf dem Knoten läuft eine Sicherung."})
    rows = {r["vmid"]: r for r in (await _guests().Guests(_ctx(hosts, ops)).overview())["guests"]}
    assert "Sicherung" in rows["101"]["note"] and rows["101"]["locked"] == "backup"
    assert rows["102"]["note"] == "Auf dem Knoten läuft eine Sicherung."


async def test_guests_route_turns_busy_read_error_into_note(monkeypatch):
    from nodvard_deck_ext_shield import defender_api

    hosts = [_guest("101"), _guest("102")]
    ops = FakeOps(
        {"g101": _info(), "g102": _info()},
        busy={"g101": GuestReadError(error="beliebiges internes Detail")},
    )
    ctx = _ctx(hosts, ops)
    ctx.api = SimpleNamespace(
        current_actor=lambda: None, require_permission=lambda _permission: lambda: None,
    )

    async def no_baselines(*_args):
        return {}

    monkeypatch.setattr(defender_api, "load_baselines", no_baselines)
    read, _manage = defender_api.build_routers(ctx, SimpleNamespace(), None, None)
    app = FastAPI()
    app.include_router(read, prefix="/api/v1/ext/shield")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/ext/shield/defender/guests")

    assert response.status_code == 200
    rows = {row["vmid"]: row for row in response.json()["guests"]}
    assert rows["101"]["note"] == "Der Zustand des Gasts ist bei Proxmox gerade nicht lesbar."
    assert rows["101"]["selected"] is False
    assert rows["102"]["note"] is None
    assert rows["102"]["selected"] is True


async def test_overview_never_changes_anything():
    ops = FakeOps({"g101": _info()})
    await _guests().Guests(_ctx([_guest()], ops)).overview()
    assert all(call.split(":")[0] in ("info", "busy") for call in ops.calls)


def test_guests_route_is_on_the_read_router():
    from nodvard_deck_ext_shield.defender_api import build_routers

    read, manage = build_routers(MagicMock(), SimpleNamespace(), None, None)
    assert "/defender/guests" in {r.path for r in read.routes}
    assert "/defender/guests" not in {r.path for r in manage.routes}


@pytest.mark.parametrize(
    "state",
    [
        None,
        {"count": 0},
        {"count": 0, "manager": None, "checked_at": 5.0},
        {"count": 0, "manager": "apt", "checked_at": None},
    ],
)
async def test_never_checked_guest_is_not_shown_as_current(state):
    states = {"g101": state} if state is not None else {}
    result = await _guests().Guests(_ctx([_node(), _guest("101")], FakeOps({"g101": _info()}))).overview(states)
    row = result["guests"][0]
    assert row["way"] == "ssh"
    assert row["updates"] is None and row["updates_unchecked"] is True


async def test_checked_guest_without_updates_is_current():
    state = {"g101": {"count": 0, "manager": "apt", "checked_at": 5.0}}
    result = await _guests().Guests(_ctx([_node(), _guest("101")], FakeOps({"g101": _info()}))).overview(state)
    assert result["guests"][0]["updates"] == 0
    assert result["guests"][0]["updates_unchecked"] is False


async def test_guest_without_ssh_way_has_no_update_state():
    result = await _guests().Guests(_ctx([_node(), _guest("103", kind="vm", cred=False)], FakeOps({"g103": _info()}))).overview({})
    assert result["guests"][0]["updates_unchecked"] is False
