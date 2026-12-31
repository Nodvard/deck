"""Docker-Modul: belegte Ports je Container (`published_ports`) und die Server-Adresse in jeder Zeile von
`list_services()`. Beides braucht der Adress-Check der Netzwerk-Erweiterung. Gestoppte Container zeigen in
`docker ps` keine Ports; ihre Zuordnung kommt einmal aus `docker inspect` und danach aus dem Speicher."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from exec_gate_helpers import ReadingExec
from docker_stack_fakes import EXT_DIR
from test_ext_docker import _FakeCtx, _FakeExecResult, _FakeHost, _auth_header, _bootstrap_owner, _ps_line

ID_RUN = "aaaaaaaaaaaa"
ID_STOP = "bbbbbbbbbbbb"
ID_NEW = "cccccccccccc"


@pytest.fixture(autouse=True, scope="module")
def _ext_docker_on_path():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(EXT_DIR / "src"))
        yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_docker"):
            del sys.modules[name]


def _caps():
    from nodvard_deck_ext_docker import capabilities

    return capabilities


@pytest.mark.parametrize(
    ("ports", "expected"),
    [
        ("0.0.0.0:8080->80/tcp, :::8080->80/tcp", [8080]),
        ("[::]:2283->2283/tcp", [2283]),
        ("0.0.0.0:8000-8002->8000-8002/tcp", [8000, 8001, 8002]),
        ("127.0.0.1:5432->5432/tcp", []),
        ("[::1]:5432->5432/tcp, 0.0.0.0:8080->80/tcp", [8080]),
        ("0.0.0.0:53->53/udp, 0.0.0.0:53->53/tcp, 0.0.0.0:8081->80/tcp", [53, 8081]),
        ("0.0.0.0:5353->5353/udp", []),
        ("80/tcp", []),
        ("", []),
        ("0.0.0.0:0->80/tcp, 0.0.0.0:9000-8000->80-81/tcp, 0.0.0.0:70000->80/tcp, 0.0.0.0:8080->80/tcp", [8080]),
    ],
)
def test_published_ports_reads_what_docker_ps_shows(ports, expected):
    assert _caps().published_ports(ports) == expected


def test_a_huge_range_is_capped():
    ports = _caps().published_ports("0.0.0.0:1-65535->1-65535/tcp")
    assert len(ports) == 256 and ports[0] == 1


def test_parse_container_config_handles_legacy_port_bindings():
    stdout = "\n".join([
        f"{ID_STOP}0123456789|" + json.dumps({"2283/tcp": [{"HostIp": "", "HostPort": "2283"}], "53/udp": [{"HostIp": "", "HostPort": "53"}]}),
        f"{ID_NEW}0123456789|" + json.dumps({"80/tcp": [{"HostIp": "", "HostPort": ""}], "81/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8181"}]}),
        "kaputt|{",
        "zzzz|{}",
    ])
    assert _caps().parse_container_config(stdout) == {ID_STOP: ([2283], None), ID_NEW: ([], None)}


def test_helper_keeps_port_objects_readable_after_rollback():
    script = (EXT_DIR / "root-helper" / "docker-root.sh").read_text(encoding="ascii")
    template = next(line for line in script.splitlines() if line.startswith("PORTS_FORMAT=")).split("'")[1]
    bindings = {"80/tcp": [{"HostIp": "", "HostPort": "8080"}]}
    output = (template.replace("{{.Id}}", ID_STOP).replace("{{json .HostConfig.PortBindings}}", json.dumps(bindings))
              .replace("{{json .HostConfig.NetworkMode}}", '"bridge"').replace("{{println}}", "\n"))
    # Ältere Leser werten nur Zeilen mit einer Container-ID und einem Port-Objekt aus.
    legacy = [json.loads(line.split("|", 1)[1]) for line in output.splitlines() if line.startswith(ID_STOP + "|")]
    assert legacy == [bindings]
    assert _caps().parse_container_config(output) == {ID_STOP: ([8080], "bridge")}


def test_parse_container_config_skips_unusable_port_bindings():
    # `null`: keine Zuordnung gesetzt.
    stdout = "\n".join([
        f"{ID_STOP}0123456789|null",
        f"{ID_NEW}0123456789|" + json.dumps({
            "80/tcp": ["8080", None, {"HostIp": "", "HostPort": "70000"}, {"HostIp": "", "HostPort": "0"},
                       {"HostIp": "", "HostPort": "65535"}, {"HostIp": "", "HostPort": "8081"}],
            "81/tcp": "kaputt",
        }),
    ])
    assert _caps().parse_container_config(stdout) == {ID_STOP: ([], None), ID_NEW: ([8081, 65535], None)}


class _CountingExec(ReadingExec):
    def __init__(self, ps: str, inspect: str) -> None:
        super().__init__(ext_id="docker")
        self.ps = ps
        self.inspect = inspect
        self.commands: list[str] = []

    async def run(self, host, command: str, *, timeout_s: int = 60):
        self.commands.append(command)
        if command.startswith("docker inspect"):
            return _FakeExecResult(0, self.inspect)
        return _FakeExecResult(0, self.ps)


def _ctx(exec_handle: _CountingExec) -> _FakeCtx:
    ctx = _FakeCtx(settings={}, hosts=[_FakeHost("h1", "docker", "10.0.0.5")], outputs={})
    ctx.exec = exec_handle
    return ctx


@pytest.mark.asyncio
async def test_rows_carry_address_and_ports_and_stopped_containers_are_inspected_once():
    ps = "\n".join([
        _ps_line("nginx", "running", "Up 2 hours", ports="0.0.0.0:8080->80/tcp", container_id=ID_RUN),
        _ps_line("immich", "exited", "Exited (0) 1 hour ago", container_id=ID_STOP),
    ])
    inspect = f"{ID_STOP}ffff|" + json.dumps({"2283/tcp": [{"HostIp": "", "HostPort": "2283"}]})
    exec_handle = _CountingExec(ps, inspect)
    catalog = _caps().DockerServiceCatalog(_ctx(exec_handle))

    rows = {r["name"]: r for r in await catalog.list_services()}
    assert rows["nginx"]["host_address"] == "10.0.0.5"
    assert rows["nginx"]["published_ports"] == [8080]
    assert rows["immich"]["published_ports"] == [2283], "aus der Container-Konfiguration, docker ps zeigt nichts"
    inspects = [c for c in exec_handle.commands if c.startswith("docker inspect")]
    expected_format = _caps().commands.PORTS_FORMAT
    assert inspects == [f"docker inspect --type container --format '{expected_format}' {ID_STOP}"]

    await catalog.list_services()
    assert sum(c.startswith("docker inspect") for c in exec_handle.commands) == 1, "danach aus dem Speicher"

    # Ein neuer gestoppter Container wird einmal nachgelesen, der verschwundene vergessen.
    exec_handle.ps = _ps_line("neu", "created", "Created", container_id=ID_NEW)
    exec_handle.inspect = f"{ID_NEW}ffff|" + json.dumps({"9000/tcp": [{"HostIp": "", "HostPort": "9001"}]})
    rows = {r["name"]: r for r in await catalog.list_services()}
    assert rows["neu"]["published_ports"] == [9001]
    assert exec_handle.commands[-1].endswith(ID_NEW)
    assert set(catalog._container_config["h1"]) == {ID_NEW}


@pytest.mark.asyncio
async def test_catalog_reads_the_network_mode_when_no_ports_are_published():
    ps = "\n".join([
        _ps_line("proxy", "running", "Up 2 hours", container_id=ID_RUN),
        _ps_line("bridge-proxy", "running", "Up 2 hours", container_id=ID_STOP),
        _ps_line("unknown", "running", "Up 2 hours", container_id=ID_NEW),
    ])
    inspect = f'{ID_RUN}ffff|[null,"host"]\n{ID_STOP}ffff|[null,"bridge"]\n{ID_NEW}ffff|null'
    exec_handle = _CountingExec(ps, inspect)
    catalog = _caps().DockerServiceCatalog(_ctx(exec_handle))

    for _ in range(2):
        rows = {r["name"]: r for r in await catalog.list_services()}
        assert [rows[name]["network_mode"] for name in ("proxy", "bridge-proxy", "unknown")] == ["host", "bridge", None]
        assert all(row["published_ports"] == [] for row in rows.values())
    inspects = [cmd for cmd in exec_handle.commands if cmd.startswith("docker inspect")]
    assert len(inspects) == 1 and ".HostConfig.NetworkMode" in inspects[0]


@pytest.mark.asyncio
async def test_catalog_reads_the_network_mode_after_a_helper_update(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "NETWORK_MODE_RETRY_S", 0, raising=False)
    ps = _ps_line("proxy", "running", "Up 2 hours", container_id=ID_RUN)
    exec_handle = _CountingExec(ps, f"{ID_RUN}ffff|null")
    catalog = caps.DockerServiceCatalog(_ctx(exec_handle))

    assert (await catalog.list_services())[0]["network_mode"] is None
    exec_handle.inspect = f'{ID_RUN}ffff|[null,"host"]'
    assert (await catalog.list_services())[0]["network_mode"] == "host"
    assert (await catalog.list_services())[0]["network_mode"] == "host"
    assert sum(cmd.startswith("docker inspect") for cmd in exec_handle.commands) == 2


@pytest.mark.asyncio
async def test_catalog_distinguishes_loopback_wildcard_and_lan_bindings():
    ps = "\n".join([
        _ps_line("local", "running", "Up", ports="127.0.0.1:3000->80/tcp, [::1]:4000->80/tcp", container_id=ID_RUN),
        _ps_line("all", "running", "Up", ports="0.0.0.0:8000-8001->80-81/tcp, :::8000->80/tcp", container_id=ID_NEW),
        _ps_line("lan", "exited", "Exited", container_id=ID_STOP),
    ])
    inspect = f"{ID_STOP}|" + json.dumps([{"80/tcp": [
        {"HostIp": "10.0.0.5", "HostPort": "3000"}, {"HostIp": "127.0.0.1", "HostPort": "3001"},
        {"HostIp": "", "HostPort": "3002"},
    ]}, "bridge"])
    catalog = _caps().DockerServiceCatalog(_ctx(_CountingExec(ps, inspect)))
    for _ in range(2):
        rows = {r["name"]: r for r in await catalog.list_services()}
        assert rows["local"]["published_ports"] == []
        assert rows["local"]["loopback_ports"] == {"127.0.0.1": [3000], "::1": [4000]}
        assert rows["all"]["loopback_ports"] == {"127.0.0.1": [8000, 8001], "::1": [8000]}
        assert rows["lan"]["published_ports"] == [3000, 3002]
        assert rows["lan"]["loopback_ports"] == {"127.0.0.1": [3001, 3002], "::1": [3002]}


@pytest.mark.asyncio
async def test_slow_inspects_leave_time_for_later_servers(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_BUDGET_S", 0.2)

    class _SlowFirst(_CountingExec):
        async def run(self, host, command: str, *, timeout_s: int = 60):
            if command.startswith("docker inspect") and host.id != "h9":
                await asyncio.sleep(1)
            return await super().run(host, command, timeout_s=timeout_s)

    ps = _ps_line("web", "exited", "Exited", container_id=ID_STOP)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 10)]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _SlowFirst(ps, f'{ID_STOP}|' + json.dumps({"80/tcp": [{"HostPort": "8080"}]}))
    rows = await asyncio.wait_for(caps.DockerServiceCatalog(ctx).list_services(), timeout=0.6)
    assert rows[-1]["host_id"] == "h9"
    assert rows[-1]["published_ports"] == [8080]


@pytest.mark.asyncio
async def test_late_listings_keep_a_share_of_the_inspect_budget(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_BUDGET_S", 1.0)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 10)]

    class _Staggered(_SlowPs):
        async def run(self, host, command: str, *, timeout_s: int = 60):
            if command.startswith("docker inspect"):
                await asyncio.sleep(0.15 if host == hosts[-1] else 0.47)
            elif host in hosts[4:]:
                await asyncio.sleep(0.55)
            return await super().run(host, command, timeout_s=timeout_s)

    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _Staggered(slow=set(), delay=0)
    rows = await caps.DockerServiceCatalog(ctx).list_services()
    assert rows[-1]["published_ports"] == [8080]


@pytest.mark.asyncio
async def test_slow_inspects_leave_the_list_of_all_servers_readable(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_BUDGET_S", 0.04, raising=False)

    class _SlowInspect(_CountingExec):
        async def run(self, host, command: str, *, timeout_s: int = 60):
            if command.startswith("docker inspect"):
                await asyncio.sleep(0.1)
            return await super().run(host, command, timeout_s=timeout_s)

    ps = _ps_line("proxy", "running", "Up 2 hours", container_id=ID_RUN)
    exec_handle = _SlowInspect(ps, f'{ID_RUN}ffff|[null,"host"]')
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 10)]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = exec_handle
    rows = await asyncio.wait_for(caps.DockerServiceCatalog(ctx).list_services(), timeout=0.5)

    assert {row["host_id"] for row in rows} == {host.id for host in hosts}
    assert all(row["name"] == "proxy" and row["network_mode"] is None for row in rows)


class _SlowPs(_CountingExec):
    """`docker ps` dauert auf den genannten Servern `delay` Sekunden."""

    def __init__(self, *, slow: set[str], delay: float) -> None:
        super().__init__(
            _ps_line("web", "exited", "Exited", container_id=ID_STOP),
            f"{ID_STOP}|" + json.dumps({"80/tcp": [{"HostPort": "8080"}]}),
        )
        self.slow = slow
        self.delay = delay
        self.inspected: set[str] = set()

    async def run(self, host, command: str, *, timeout_s: int = 60):
        if command.startswith("docker inspect"):
            self.inspected.add(host.id)
        elif host.id in self.slow:
            await asyncio.sleep(self.delay)
        return await super().run(host, command, timeout_s=timeout_s)


@pytest.mark.asyncio
async def test_slow_listings_do_not_add_up_against_the_port_lookup(monkeypatch):
    """Vier langsame Server verbrauchen nicht die Frist der anderen."""
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_CUTOFF_S", 2.0)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 7)]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _SlowPs(slow={"h1", "h2", "h3", "h4"}, delay=0.55)
    rows = await caps.DockerServiceCatalog(ctx).list_services()
    assert [(row["host_id"], row["published_ports"]) for row in rows] == [(host.id, [8080]) for host in hosts]


@pytest.mark.asyncio
async def test_a_listing_past_the_cutoff_only_loses_its_own_ports(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_CUTOFF_S", 1.0)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 7)]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _SlowPs(slow={"h1"}, delay=1.2)
    rows = await caps.DockerServiceCatalog(ctx).list_services()
    assert [(row["host_id"], row["published_ports"]) for row in rows] == [
        ("h1", []), *((host.id, [8080]) for host in hosts[1:]),
    ]
    assert ctx.exec.inspected == {host.id for host in hosts[1:]}


@pytest.mark.asyncio
async def test_servers_that_were_slow_are_read_last(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_CUTOFF_S", 0.5)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 11)]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _SlowPs(slow={f"h{i}" for i in range(1, 9)}, delay=0.3)
    catalog = caps.DockerServiceCatalog(ctx)
    await catalog.list_services()
    rows = await catalog.list_services()
    assert [row["host_id"] for row in rows] == [host.id for host in hosts]
    assert [row["published_ports"] for row in rows[-2:]] == [[8080], [8080]]


class _OpenInspects(_CountingExec):
    """Nur die genannten Server brauchen ein `docker inspect`."""

    def __init__(self, delay: float, *, inspect_hosts: set[str] | None = None, list_delay: float = 0) -> None:
        super().__init__(
            _ps_line("web", "running", "Up", ports="0.0.0.0:80->80/tcp", container_id=ID_RUN),
            f"{ID_STOP}|" + json.dumps({"80/tcp": [{"HostPort": "8080"}]}),
        )
        self.delay = delay
        self.inspect_hosts = inspect_hosts or {"h1"}
        self.inspected_hosts: list[str] = []
        self.list_delay = list_delay

    async def run(self, host, command: str, *, timeout_s: int = 60):
        if host.id not in self.inspect_hosts:
            if self.list_delay:
                await asyncio.sleep(self.list_delay)
            return await super().run(host, command, timeout_s=timeout_s)
        if command.startswith("docker inspect"):
            await asyncio.sleep(self.delay)
            self.inspected_hosts.append(host.id)
            return await super().run(host, command, timeout_s=timeout_s)
        return _FakeExecResult(0, _ps_line("db", "exited", "Exited", container_id=ID_STOP))


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "delay"), [(9, 0.5), (40, 0.25)])
async def test_one_slow_inspect_gets_the_time_the_other_servers_leave(monkeypatch, count, delay):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_BUDGET_S", 1.0)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, count + 1)]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _OpenInspects(delay)
    rows = await caps.DockerServiceCatalog(ctx).list_services()
    assert (rows[0]["host_id"], rows[0]["published_ports"]) == ("h1", [8080])
    assert all(row["published_ports"] == [80] for row in rows[1:])


@pytest.mark.asyncio
async def test_slow_listings_without_inspects_do_not_shorten_the_only_lookup(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_BUDGET_S", 0.3)

    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 10)]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _OpenInspects(0.15, list_delay=0.18)
    rows = await caps.DockerServiceCatalog(ctx).list_services()
    assert rows[0]["published_ports"] == [8080]


class _RetryInspects(_OpenInspects):
    def __init__(self) -> None:
        super().__init__(0.6, inspect_hosts={"h1", "h2"})
        self.started: set[str] = set()
        self.expired: set[str] = set()
        self.listings = asyncio.Event()

    async def run(self, host, command: str, *, timeout_s: int = 60):
        if host.id not in self.inspect_hosts:
            await self.listings.wait()
        elif command.startswith("docker inspect") and host.id not in self.started:
            # Die übrigen Listen kommen erst nach beiden Zeitüberschreitungen zurück.
            self.started.add(host.id)
            try:
                await self.listings.wait()
            except asyncio.CancelledError:
                self.expired.add(host.id)
                if self.expired == self.inspect_hosts:
                    self.listings.set()
                raise
        return await super().run(host, command, timeout_s=timeout_s)


@pytest.mark.asyncio
async def test_two_slow_inspects_share_the_time_left_by_ten_listings(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_BUDGET_S", 3.0)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 13)]

    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _RetryInspects()
    rows = await asyncio.wait_for(caps.DockerServiceCatalog(ctx).list_services(), timeout=10)
    assert ctx.exec.expired == {"h1", "h2"}
    assert [row["published_ports"] for row in rows] == [[8080], [8080]] + [[80]] * 10


@pytest.mark.asyncio
async def test_overview_keeps_services_when_more_than_four_listings_hang(client, monkeypatch):
    from nodvard_deck.api.v1 import overview
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_sdk import ServiceCatalog

    monkeypatch.setattr(overview, "_cache", {"at": 0.0, "value": None})
    monkeypatch.setattr(overview, "SOURCE_TIMEOUT_S", 0.5)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 8)]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _SlowPs(slow={host.id for host in hosts[2:]}, delay=10)
    ctx.exec.ps = _ps_line("web", "running", "Up", ports="0.0.0.0:80->80/tcp")
    catalog = _caps().DockerServiceCatalog(ctx)
    get_extension_runtime().capabilities.provide("docker", ServiceCatalog, catalog)
    token = await _bootstrap_owner(client)

    response = await client.get("/api/v1/overview", headers=_auth_header(token))
    assert response.status_code == 200
    body = response.json()
    assert not any(error.startswith("Dienste:") for error in body["errors"])
    assert {row["host_id"] for row in body["services"] if not row["unreachable"]} == {"h1", "h2"}
    assert set(body["services_unreachable_hosts"]) == {host.name for host in hosts[2:]}

    suggestions = await client.get("/api/v1/apps/suggestions", headers=_auth_header(token))
    assert suggestions.status_code == 200
    result = suggestions.json()
    assert {item["host"] for item in result["suggestions"] if item["name"] == "web"} == {"docker-1", "docker-2"}
    assert any("dienste von „docker“" in error.lower() for error in result["errors"])


@pytest.mark.asyncio
async def test_app_suggestions_warn_when_docker_ps_times_out_before_catalog_deadline(client, monkeypatch):
    from nodvard_deck.api.v1 import overview
    from nodvard_deck.core.ssh import CommandTimeout
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_sdk import ServiceCatalog

    monkeypatch.setattr(overview, "_cache", {"at": 0.0, "value": None})
    monkeypatch.setattr(overview, "SOURCE_TIMEOUT_S", 12.0)
    hosts = [_FakeHost("h1", "docker-1", "10.0.0.1"), _FakeHost("h2", "docker-2", "10.0.0.2")]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={
        "h1": _FakeExecResult(0, _ps_line("web", "running", "Up", ports="0.0.0.0:80->80/tcp")),
        "h2": CommandTimeout("", ""),
    })
    get_extension_runtime().capabilities.provide("docker", ServiceCatalog, _caps().DockerServiceCatalog(ctx))
    token = await _bootstrap_owner(client)

    response = await client.get("/api/v1/apps/suggestions", headers=_auth_header(token))
    assert response.status_code == 200
    result = response.json()
    assert any(item["name"] == "web" and item["host"] == "docker-1" for item in result["suggestions"])
    assert any("dienste von „docker“" in error.lower() for error in result["errors"])


@pytest.mark.asyncio
@pytest.mark.parametrize("timed", [False, True])
async def test_catalog_keeps_the_reason_for_exec_timeouts(timed):
    from nodvard_deck.core.ssh import CommandTimeout, SshTimeout

    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 4)]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={
        "h1": SshTimeout("Der Server antwortet nicht."), "h2": CommandTimeout("", ""), "h3": OSError(),
    })
    catalog = _caps().DockerServiceCatalog(ctx)
    rows = await catalog.list_services_with_timeout(timeout=10) if timed else await catalog.list_services()
    assert all(row["unreachable"] for row in rows)
    assert [row["status"] for row in rows] == [
        "Nicht erreichbar: Der Server antwortet nicht.",
        "Nicht erreichbar: Der Docker-Befehl hat das Zeitlimit überschritten. Prüfe, ob Docker auf dem Server reagiert.",
        "Nicht erreichbar: Die Abfrage ist fehlgeschlagen. Prüfe die Verbindung zum Server.",
    ]


@pytest.mark.asyncio
async def test_timed_catalog_keeps_rows_waiting_for_retry_and_marks_unfinished_hosts(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_BUDGET_S", 0.1)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 8)]

    started = set()

    class _HangingPs(_OpenInspects):
        async def run(self, host, command: str, *, timeout_s: int = 60):
            started.add(host.id)
            if host.id == "h2":
                raise asyncio.CancelledError
            if host.id != "h1":
                await asyncio.sleep(10)
            return await super().run(host, command, timeout_s=timeout_s)

    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _HangingPs(10)
    rows = await asyncio.wait_for(caps.DockerServiceCatalog(ctx).list_services_with_timeout(timeout=0.3), timeout=1)
    assert rows[0]["name"] == "db" and rows[0]["ports_unknown"]
    assert rows[1]["unreachable"] and rows[1]["status"] == "Die Abfrage der Container wurde abgebrochen. Lade die Liste erneut."
    assert started == {host.id for host in hosts[:6]}
    assert [(row["host"], row["status"]) for row in rows[2:] if row["unreachable"]] == [
        (host.name, "Keine Antwort innerhalb des Zeitlimits. Prüfe, ob der Server läuft und erreichbar ist.")
        for host in hosts[2:6]
    ] + [(hosts[6].name, "Die Abfrage kam vor Ablauf des Zeitlimits nicht an die Reihe. Lade die Liste erneut.")]


@pytest.mark.asyncio
async def test_timed_catalog_keeps_own_container_when_host_check_hangs(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "_own_container_id", lambda: ID_RUN)

    async def hang(*args):
        await asyncio.sleep(10)

    monkeypatch.setattr(caps, "_may_be_own_docker_host", hang)
    host = _FakeHost("h1", "docker", "10.0.0.1", tags=("docker-bedienen",))
    ps = _ps_line("deck", "running", "Up", ports="0.0.0.0:80->80/tcp", container_id=ID_RUN)
    ctx = _FakeCtx(settings={}, hosts=[host], outputs={"h1": _FakeExecResult(0, ps)})
    rows = await asyncio.wait_for(caps.DockerServiceCatalog(ctx).list_services_with_timeout(timeout=0.1), timeout=0.5)
    assert rows[0]["name"] == "deck" and rows[0]["is_self"]


@pytest.mark.asyncio
async def test_retry_stops_at_cutoff_even_if_other_servers_are_still_pending():
    budget = _caps()._InspectBudget(cutoff=asyncio.get_running_loop().time() + 0.1, hosts=5)
    assert not await asyncio.wait_for(budget.retry(), timeout=0.5)


@pytest.mark.asyncio
async def test_overview_keeps_all_services_when_two_port_lookups_retry(client, monkeypatch):
    from nodvard_deck.api.v1 import overview
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_sdk import ServiceCatalog

    caps = _caps()
    monkeypatch.setattr(overview, "_cache", {"at": 0.0, "value": None})
    monkeypatch.setattr(overview, "SOURCE_TIMEOUT_S", 12.0)
    monkeypatch.setattr(caps, "CATALOG_INSPECT_BUDGET_S", 3.0)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 10)]
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _RetryInspects()
    token = await _bootstrap_owner(client)
    get_extension_runtime().capabilities.provide("docker", ServiceCatalog, caps.DockerServiceCatalog(ctx))

    response = await client.get("/api/v1/overview", headers=_auth_header(token))
    assert response.status_code == 200
    body = response.json()
    assert ctx.exec.expired == {"h1", "h2"}
    assert sorted(ctx.exec.inspected_hosts) == ["h1", "h2"]
    assert {row["host_id"] for row in body["services"]} == {host.id for host in hosts}
    assert not any(error.startswith("Dienste:") for error in body["errors"])


@pytest.mark.asyncio
async def test_first_listing_reaches_the_last_server_before_the_cutoff(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_CUTOFF_S", 0.82)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 18)]

    class _SlowPorts(_SlowPs):
        async def run(self, host, command: str, *, timeout_s: int = 60):
            if command.startswith("docker inspect") and host.id in self.slow:
                await asyncio.sleep(0.06)
            return await super().run(host, command, timeout_s=timeout_s)

    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _SlowPorts(slow={host.id for host in hosts[:-1]}, delay=0.18)
    rows = await caps.DockerServiceCatalog(ctx).list_services()
    assert rows[-1]["host_id"] == "h17" and rows[-1]["published_ports"] == [8080]
    assert all(row["published_ports"] == [8080] for row in rows)


@pytest.mark.asyncio
async def test_inspect_budget_includes_the_last_partial_group(monkeypatch):
    caps = _caps()
    monkeypatch.setattr(caps, "CATALOG_INSPECT_BUDGET_S", 3.0)
    hosts = [_FakeHost(f"h{i}", f"docker-{i}", f"10.0.0.{i}") for i in range(1, 14)]

    class _ThreeGroups(_SlowPs):
        async def run(self, host, command: str, *, timeout_s: int = 60):
            if host in hosts[:4]:
                return _FakeExecResult(0, _ps_line("web", "running", "Up", ports="0.0.0.0:80->80/tcp"))
            if command.startswith("docker inspect"):
                self.inspected.add(host.id)
                await asyncio.sleep(1.05)
            return await super().run(host, command, timeout_s=timeout_s)

    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={})
    ctx.exec = _ThreeGroups(slow=set(), delay=0)
    rows = await caps.DockerServiceCatalog(ctx).list_services()
    assert ctx.exec.inspected == {host.id for host in hosts[4:]}
    assert rows[-1]["published_ports"] == []
    assert rows[-1]["ports_unknown"] is True


@pytest.mark.asyncio
async def test_a_failing_inspect_keeps_the_listing_and_is_retried():
    ps = _ps_line("immich", "exited", "Exited (0) 1 hour ago", container_id=ID_STOP)

    class _Failing(_CountingExec):
        async def run(self, host, command: str, *, timeout_s: int = 60):
            if command.startswith("docker inspect"):
                self.commands.append(command)
                raise TimeoutError("zu langsam")
            return await super().run(host, command, timeout_s=timeout_s)

    exec_handle = _Failing(ps, "")
    catalog = _caps().DockerServiceCatalog(_ctx(exec_handle))
    rows = await catalog.list_services()
    assert [r["name"] for r in rows] == ["immich"] and rows[0]["published_ports"] == []
    await catalog.list_services()
    assert sum(c.startswith("docker inspect") for c in exec_handle.commands) == 2, "nichts gemerkt, also neuer Versuch"


@pytest.mark.asyncio
async def test_missing_network_mode_keeps_known_loopback_ports():
    ps = _ps_line("web", "running", "Up", ports="127.0.0.1:3000->80/tcp", container_id=ID_RUN)
    catalog = _caps().DockerServiceCatalog(_ctx(_CountingExec(ps, "")))
    row, = await catalog.list_services()
    assert row["loopback_ports"]["127.0.0.1"] == [3000]
    assert row["network_mode"] is None
    assert not row.get("ports_unknown")


@pytest.mark.asyncio
async def test_readable_lines_count_even_if_one_container_vanished():
    """Zwischen `docker ps` und `docker inspect` verschwindet ein Container: Exit 1, die anderen Zeilen gelten trotzdem."""
    ps = "\n".join([
        _ps_line("immich", "exited", "Exited (0) 1 hour ago", container_id=ID_STOP),
        _ps_line("weg", "exited", "Exited (0) 1 hour ago", container_id=ID_NEW),
        _ps_line("loop", "restarting", "Restarting (1) 3 seconds ago", container_id=ID_RUN),
    ])

    class _Partial(_CountingExec):
        async def run(self, host, command: str, *, timeout_s: int = 60):
            if command.startswith("docker inspect"):
                self.commands.append(command)
                lines = [
                    f"{ID_STOP}ffff|" + json.dumps({"2283/tcp": [{"HostIp": "", "HostPort": "2283"}]}),
                    f"{ID_RUN}ffff|" + json.dumps({"80/tcp": [{"HostIp": "", "HostPort": "8088"}]}),
                ]
                return _FakeExecResult(1, "\n".join(lines))
            return await super().run(host, command, timeout_s=timeout_s)

    exec_handle = _Partial(ps, "")
    catalog = _caps().DockerServiceCatalog(_ctx(exec_handle))
    rows = {r["name"]: r for r in await catalog.list_services()}
    assert rows["immich"]["published_ports"] == [2283]
    assert rows["loop"]["published_ports"] == [8088], "auch ein Container, der staendig neu startet, zeigt in ps keine Ports"
    assert rows["weg"]["published_ports"] == []
    assert rows["weg"]["ports_unknown"] is True
    assert not rows["immich"].get("ports_unknown")
    assert not rows["loop"].get("ports_unknown")
    await catalog.list_services()
    inspects = [c for c in exec_handle.commands if c.startswith("docker inspect")]
    assert len(inspects) == 2 and inspects[-1].endswith(ID_NEW), "nur der fehlende wird erneut gelesen"


@pytest.mark.asyncio
async def test_an_unreachable_server_keeps_its_address():
    class _Down(_CountingExec):
        async def run(self, host, command: str, *, timeout_s: int = 60):
            raise ConnectionError("weg")

    rows = await _caps().DockerServiceCatalog(_ctx(_Down("", ""))).list_services()
    assert len(rows) == 1 and rows[0]["unreachable"] is True and rows[0]["host_address"] == "10.0.0.5"


def test_module_level_names_of_the_catalog_are_defined_once():
    """Eine zweite Konstante gleichen Namens weiter unten im Modul (etwa aus einem anderen Zweig) überschriebe die erste
    still -- so wäre die Port-Prüfung gestoppter Container bei kurzen IDs nie gelaufen."""
    import ast

    module = _caps()
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            names.extend(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
    assert sorted({n for n in names if names.count(n) > 1}) == []
