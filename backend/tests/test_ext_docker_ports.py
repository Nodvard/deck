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
from test_ext_docker import _FakeCtx, _FakeExecResult, _FakeHost, _ps_line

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
