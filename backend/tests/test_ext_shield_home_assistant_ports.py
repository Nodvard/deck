"""Containergebundene Portfreigaben bleiben unabhängig von alten Prozessfreigaben."""

from __future__ import annotations

import importlib.util
import sys
from base64 import b64encode
from pathlib import Path

import pytest


@pytest.fixture
def intrusion(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "extensions/shield/src/nodvard_deck_ext_shield/intrusion.py"
    spec = importlib.util.spec_from_file_location("shield_intrusion", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _cgroups64(groups: dict[int, str], *fds: str) -> str:
    records = [f"{pid}|{b64encode(group.encode()).decode()}" for pid, group in groups.items()]
    return "\n".join(["@@cgroups64", "!socket-fds", *records, *fds, "@@end", ""])


@pytest.mark.parametrize("proto", ["tcp", "udp"])
@pytest.mark.parametrize("foreign", [
    "/user.slice/user-1000.slice/ha-{id}.service",
    "/user.slice/docker/{id}",
    "/docker/{id}-foreign",
    "/system.slice/docker-{id}.scope-foreign",
])
def test_foreign_cgroup_cannot_reuse_container_approval(intrusion, proto, foreign):
    container_id = "a" * 64
    output = (
        "@@uid\n0\n@@ports\n"
        f'{proto} LISTEN 0 128 0.0.0.0:45001 0.0.0.0:* users:(("python3",pid=201,fd=3)) ino:101\n'
        f'{proto} LISTEN 0 128 0.0.0.0:45002 0.0.0.0:* users:(("python3",pid=202,fd=3)) ino:102\n'
        f"@@containers\n{container_id}|/homeassistant|ghcr.io/home-assistant/home-assistant:stable|host|100\n"
        + _cgroups64({100: f"0::/docker/{container_id}", 201: f"0::/docker/{container_id}",
                      202: f"0::{foreign.format(id=container_id)}"}, "fd|201|3|101", "fd|202|3|102")
    )
    ports = {p.port: p for p in intrusion.parse_guard(output).ports}
    assert set(ports) == {45001, 45002}
    known = {ports[45001].approval_key}
    assert ports[45001].container == "homeassistant"
    assert ports[45001].container_id == container_id
    assert ports[45002].container is None
    assert not intrusion.port_is_known(ports[45002], known)


@pytest.mark.parametrize("proto", ["tcp", "udp"])
@pytest.mark.parametrize("path", ["/docker/{id}", "/system.slice/docker-{id}.scope"])
@pytest.mark.parametrize("hierarchy", ["0:", "7:cpu,cpuacct"])
@pytest.mark.parametrize("child", ["", "/workers"])
def test_init_cgroup_and_children_keep_container_grouping(intrusion, proto, path, hierarchy, child):
    container_id = "a" * 64
    root = path.format(id=container_id)
    output = (
        "@@uid\n0\n@@ports\n"
        f'{proto} LISTEN 0 128 0.0.0.0:45002 0.0.0.0:* users:(("python3",pid=201,fd=3)) ino:102\n'
        f"@@containers\n{container_id}|/homeassistant|ghcr.io/home-assistant/home-assistant:stable|host|100\n"
        + _cgroups64({100: f"{hierarchy}:{root}", 201: f"{hierarchy}:{root}{child}"}, "fd|201|3|102")
    )
    [port] = intrusion.parse_guard(output).ports
    assert port.key == f"{proto}/dyn/home-assistant/homeassistant"
    assert port.container_id == container_id
    assert intrusion.port_is_known(port, {port.approval_key})


def test_duplicate_cgroup_hierarchy_invalidates_the_pid(intrusion):
    container_id = "a" * 64
    root = f"/docker/{container_id}"
    output = (
        "@@uid\n0\n@@ports\n"
        'tcp LISTEN 0 128 0.0.0.0:45001 0.0.0.0:* users:(("python3",pid=201,fd=3)) ino:101\n'
        f"@@containers\n{container_id}|/homeassistant|homeassistant/home-assistant:stable|host|100\n"
        + _cgroups64({100: f"0::{root}", 201: f"0::/user.slice/workers\n0::{root}"}, "fd|201|3|101")
    )
    [port] = intrusion.parse_guard(output).ports
    assert port.key == "tcp/45001/python3"
    assert port.container_id is None


@pytest.mark.parametrize("init_group", ["", "0::/", "0::/user.slice", "0::/user.slice/ha-{id}.service"])
def test_missing_or_shared_init_cgroup_cannot_grant_approval(intrusion, init_group):
    container_id = "a" * 64
    groups = [f"201|0::/docker/{container_id}"]
    if init_group:
        groups.append(f"100|{init_group.format(id=container_id)}")
    assert intrusion._home_assistant_pids(
        [f"{container_id}|/homeassistant|homeassistant/home-assistant:stable|host|100"], intrusion._cgroup_paths(groups),
    ) == {}


@pytest.mark.parametrize("membership", [
    "8:pids:/docker/{id}",
    "7:cpu:/docker/{id}",
    "7:cpu,cpuacct:/docker/{id}-foreign",
])
def test_cgroup_hierarchy_and_path_must_match_init(intrusion, membership):
    container_id = "a" * 64
    pids = intrusion._home_assistant_pids(
        [f"{container_id}|/homeassistant|homeassistant/home-assistant:stable|host|100"],
        intrusion._cgroup_paths([f"100|7:cpu,cpuacct:/docker/{container_id}", f"201|{membership.format(id=container_id)}"]),
    )
    assert 201 not in pids


def test_all_container_hierarchies_must_match(intrusion):
    container_id = "a" * 64
    pids = intrusion._home_assistant_pids(
        [f"{container_id}|/homeassistant|homeassistant/home-assistant:stable|host|100"],
        intrusion._cgroup_paths([f"100|7:cpu:/docker/{container_id}", f"100|8:pids:/docker/{container_id}",
                                 f"201|7:cpu:/docker/{container_id}", "201|8:pids:/user.slice"]),
    )
    assert 201 not in pids


def test_unrelated_cgroup_needs_no_container_hierarchy_comparison(intrusion):
    class Memberships(dict):
        lookups = 0

        def get(self, key, default=None):
            self.lookups += 1
            return super().get(key, default)

    container_id = "a" * 64
    container = f"{container_id}|/homeassistant|homeassistant/home-assistant:stable|host|100"
    unrelated = Memberships({("0", ""): "/system.slice/example.service"})
    pids = intrusion._home_assistant_pids([container], {
        100: {("0", ""): f"/docker/{container_id}"},
        201: unrelated,
    })
    assert set(pids) == {100}
    assert unrelated.lookups == 0


def test_port_scan_budget_keeps_other_sections_available(intrusion, monkeypatch):
    monkeypatch.setattr(intrusion, "MAX_PORT_DATA_CHARS", 80, raising=False)
    output = (
        "@@uid\n0\n@@f2b\nrunning\n@@ports\n"
        'tcp LISTEN 0 128 127.0.0.1:8080 0.0.0.0:* users:(("web",pid=201,fd=3))\n'
        'tcp LISTEN 0 128 127.0.0.1:8081 0.0.0.0:* users:(("web",pid=201,fd=4))\n'
        "@@files\n@@end\n"
    )
    snap = intrusion.parse_guard(output)
    assert snap.fail2ban == "running"
    assert snap.ports_unavailable and snap.ports == []


def test_guard_rejects_repeated_sections(intrusion):
    output = "@@uid\n0\n@@ports\n@@files\n@@files\n@@end\n"
    assert not intrusion.guard_complete(output)


def test_cgroup_membership_alone_cannot_confirm_container_socket(intrusion):
    container_id = "a" * 64
    output = (
        "@@uid\n0\n@@ports\n"
        'tcp LISTEN 0 128 0.0.0.0:45002 0.0.0.0:* users:(("python3",pid=201,fd=3))\n'
        f"@@containers\n{container_id}|/homeassistant|homeassistant/home-assistant:stable|host|100\n"
        f"@@cgroups\n100|0::/docker/{container_id}\n201|0::/docker/{container_id}\n@@end\n"
    )
    [port] = intrusion.parse_guard(output).ports
    assert port.container_id is None
    assert not (port.socket_ids - {None})


@pytest.mark.parametrize("pid", ["", "|0", "|invalid"])
def test_unusable_init_pid_cannot_grant_approval(intrusion, pid):
    container_id = "a" * 64
    assert intrusion._home_assistant_pids(
        [f"{container_id}|/homeassistant|homeassistant/home-assistant:stable|host{pid}"],
        intrusion._cgroup_paths([f"201|0::/docker/{container_id}"]),
    ) == {}


@pytest.mark.parametrize("proto", ["tcp", "udp"])
@pytest.mark.parametrize("span", [None, (45000, 45999)])
def test_container_requires_its_own_accepted_key(intrusion, proto, span):
    port = intrusion.Port(proto, "0.0.0.0", 45002, "python3", dynamic=True, span=span,
                          container="ha-second", container_id="b" * 64)
    assert not intrusion.port_is_known(port, {f"{proto}/45001/python3"})
    assert not intrusion.port_is_known(port, {f"{proto}/45002/python3"})
    assert not intrusion.port_is_known(port, {f"{proto}/dyn/home-assistant/ha-first"})
    assert not intrusion.port_is_known(port, {port.key})
    assert intrusion.port_is_known(port, {port.approval_key})


@pytest.mark.parametrize("proto", ["tcp", "udp"])
@pytest.mark.parametrize("is_root", [False, True])
@pytest.mark.parametrize("users", [
    'users:(("x",pid=201",pid=666,fd=3))',
    'users:(("python3",pid=201,fd=3))trailing',
    'users:(("python3",pid=201,fd=3),("x",pid=202",pid=666,fd=4))',
    'users:(("python3",pid=201,fd=3)',
    'users:()',
])
def test_invalid_owners_cannot_reuse_a_container_approval(intrusion, proto, is_root, users):
    container_id = "a" * 64
    output = (
        f"@@uid\n{0 if is_root else 1000}\n@@ports\n"
        f"{proto} LISTEN 0 128 0.0.0.0:45002 0.0.0.0:* {users} ino:102\n"
        f"@@containers\n{container_id}|/homeassistant|ghcr.io/home-assistant/home-assistant:stable|host|100\n"
        + _cgroups64({100: f"0::/docker/{container_id}", 201: f"0::/docker/{container_id}",
                      202: f"0::/docker/{container_id}", 666: "0::/user.slice"}, "fd|201|3|102", "fd|202|4|102")
    )
    [port] = intrusion.parse_guard(output).ports
    assert port.port == 45002
    assert port.container is None
    assert not port.dynamic
    assert not intrusion.port_is_known(port, {
        f"container/{proto}/{container_id}", f"{proto}/dyn/-", f"{proto}/dyn/?",
    })


@pytest.mark.parametrize("users", [
    'users:(("python3",pid=201,fd=3))',
    'users:(("python3",pid=201,fd=3),("worker",pid=202,fd=4))',
    'users:(("worker (ha)",pid=201,fd=3))',
])
def test_valid_owners_keep_container_grouping(intrusion, users):
    container = intrusion.HomeAssistantContainer("a" * 64, "homeassistant")
    [port] = intrusion.parse_ports(
        [f"tcp LISTEN 0 128 0.0.0.0:45002 0.0.0.0:* {users} ino:102"],
        home_assistant_pids={201: container, 202: container},
        socket_fds={(201, "3", "102"), (202, "4", "102")},
    )
    assert port.key == "tcp/dyn/home-assistant/homeassistant"
    assert port.container_id == container.id
    assert port.dynamic


@pytest.mark.parametrize("pids", [(201, 202), (202, 201)])
@pytest.mark.parametrize("other_container_name", [None, "homeassistant-test", "homeassistant"])
def test_shared_listener_needs_one_verified_container_for_all_owners(intrusion, pids, other_container_name):
    first_id, second_id = "a" * 64, "b" * 64
    known = {f"container/tcp/{first_id}", f"container/tcp/{second_id}"}
    containers = {201: intrusion.HomeAssistantContainer(first_id, "homeassistant")}
    if other_container_name is not None:
        containers[202] = intrusion.HomeAssistantContainer(second_id, other_container_name)
    owners = ",".join(f'("python3",pid={pid},fd=3)' for pid in pids)
    [port] = intrusion.parse_ports(
        [f"tcp LISTEN 0 128 0.0.0.0:45002 0.0.0.0:* users:({owners}) ino:102"],
        home_assistant_pids=containers,
        socket_fds={(201, "3", "102"), (202, "3", "102")},
    )
    assert port.key == "tcp/45002/python3"
    assert not intrusion.port_is_known(port, known)
