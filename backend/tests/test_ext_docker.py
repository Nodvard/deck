"""Docker-Modul -- `DockerServiceCatalog`. Fake-`ctx`-Unit-Tests wie
`test_ext_shield_watcher.py` -- die reale
`ctx.exec.run()` -> echter SSH-Server-Kette ist bereits bewiesen, hier
geht es um die Docker-ps-Parsing-/URL-Rate-Logik selbst.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import docker_stack_fakes as fakes
import pytest
from docker_stack_fakes import EXT_DIR, FakeSettings
from exec_gate_helpers import ReadingExec
from nodvard_deck.services import extensions as extensions_service

from extension_test_support import enable_module

docker_on = fakes.docker_on
REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"


@pytest.fixture(autouse=True, scope="module")
def _ext_docker_on_path():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(EXT_DIR / "src"))
        yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_docker"):
            del sys.modules[name]


def _catalog(ctx):
    from nodvard_deck_ext_docker.capabilities import DockerServiceCatalog

    return DockerServiceCatalog(ctx)


async def _bootstrap_owner(client, username="owner1", password="correct-horse-battery"):
    await client.post("/api/v1/auth/bootstrap", json={"username": username, "password": password, "setup_code": "TEST-CODE-2345"})
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return login.json()["access_token"]


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class _FakeHost:
    def __init__(self, id: str, name: str, address: str, display_name: str | None = None, *, tags=("docker",)) -> None:
        self.id = id
        self.name = name
        self.address = address
        self.display_name = display_name or name
        self.tags = list(tags)


class _FakeExecResult:
    def __init__(self, exit_code: int, stdout: str, stderr: str = "") -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class _FakeSettingsHandle:
    def __init__(self, data: dict) -> None:
        self._data = data

    async def get(self) -> dict:
        return self._data


class _FakeHostsHandle:
    def __init__(self, hosts: list[_FakeHost]) -> None:
        self._hosts = hosts

    async def list(self, *, tag: str | None = None) -> list[_FakeHost]:
        return [host for host in self._hosts if tag is None or tag in host.tags]


class _FakeExecHandle(ReadingExec):
    def __init__(self, outputs: dict) -> None:
        super().__init__(ext_id="docker")
        self._outputs = outputs

    async def run(self, host, command: str, *, timeout_s: int = 60):  # noqa: ANN001
        result = self._outputs[host.id]
        if isinstance(result, Exception):
            raise result
        return result


class _FakeCtx:
    def __init__(self, *, settings: dict, hosts: list[_FakeHost], outputs: dict) -> None:
        self.settings = _FakeSettingsHandle(settings)
        self.hosts = _FakeHostsHandle(hosts)
        self.exec = _FakeExecHandle(outputs)


def _ps_line(
    name: str, state: str, status: str, ports: str = "", container_id: str = "0123456789ab", image: str = "img:latest",
    project: str | None = None,
) -> str:
    # project=None: altes 6-Felder-Format (ohne Compose-Projekt) -- muss weiter gehen.
    middle = f"{image}|{project}" if project is not None else image
    return f"{container_id}|{name}|{state}|{status}|{middle}|{ports}"


@pytest.mark.asyncio
async def test_lists_running_and_stopped_containers_with_tone():
    host = _FakeHost("h1", "docker", "10.0.0.5")
    ctx = _FakeCtx(
        settings={},
        hosts=[host],
        outputs={"h1": _FakeExecResult(0, "\n".join([
            _ps_line("nginx", "running", "Up 2 hours"),
            _ps_line("worker", "exited", "Exited (1) 3 minutes ago"),
        ]))},
    )
    services = await _catalog(ctx).list_services()
    by_name = {s["name"]: s for s in services}
    assert by_name["nginx"]["tone"] == "good"
    assert by_name["worker"]["tone"] == "neutral"
    assert by_name["nginx"]["host"] == "docker"


@pytest.mark.asyncio
async def test_an_unhealthy_container_is_not_green():
    host = _FakeHost("h1", "server-a", "192.0.2.10")
    ctx = _FakeCtx(
        settings={},
        hosts=[host],
        outputs={"h1": _FakeExecResult(0, "\n".join([
            _ps_line("web", "running", "Up 18 hours (unhealthy)", "0.0.0.0:8080->80/tcp", project="shop"),
            _ps_line("db", "running", "Up 18 hours (healthy)", "5432/tcp", project="shop"),
            _ps_line("cache", "running", "Up 18 hours", project="shop"),
            _ps_line("fresh", "running", "Up 4 seconds (health: starting)", project="shop"),
            _ps_line("job", "exited", "Exited (0) 2 weeks ago", project="shop"),
        ]))},
    )
    tones = {s["name"]: s["tone"] for s in await _catalog(ctx).list_services()}
    assert tones == {"web": "warn", "db": "good", "cache": "good", "fresh": "good", "job": "neutral"}


@pytest.mark.asyncio
async def test_the_dashboard_tile_of_an_unhealthy_container_is_not_green(client, docker_on, monkeypatch):
    lines = [
        _ps_line("web", "running", "Up 18 hours (unhealthy)", project="shop"),
        _ps_line("db", "running", "Up 18 hours (healthy)", project="shop"),
    ]

    async def run(host, command, timeout_s=60):
        return _FakeExecResult(0, "\n".join(lines))

    monkeypatch.setattr(docker_on.handle, "run", run)
    resp = await client.get("/api/v1/ext/docker/widgets/matrix", headers=docker_on.owner)
    assert resp.status_code == 200, resp.text
    assert {row["name"]: row["tone"] for row in resp.json()["data"]} == {"web": "warn", "db": "good"}


@pytest.mark.asyncio
async def test_lines_without_enough_fields_or_a_name_are_skipped():
    host = _FakeHost("h1", "docker", "10.0.0.5")
    lines = ["kaputt|zeile|running", _ps_line("", "running", "Up 2 hours"), _ps_line("nginx", "running", "Up 2 hours")]
    ctx = _FakeCtx(settings={}, hosts=[host], outputs={"h1": _FakeExecResult(0, "\n".join(lines))})
    assert [s["name"] for s in await _catalog(ctx).list_services()] == ["nginx"]


PIHOLE_PORTS = (
    "0.0.0.0:53->53/tcp, :::53->53/tcp, 0.0.0.0:53->53/udp, :::53->53/udp, 0.0.0.0:8088->80/tcp, :::8088->80/tcp"
)


@pytest.mark.parametrize(
    ("ports", "image", "expected"),
    [
        # Live auf dem Pi: vorher öffnete die Kachel :53 (DNS).
        (PIHOLE_PORTS, "pihole/pihole:latest", "http://10.0.0.5:8088/admin/"),
        # Portainer-Agent: keine Weboberfläche.
        ("0.0.0.0:9001->9001/tcp, :::9001->9001/tcp", "portainer/agent:2.21.0", None),
        # Portainer: 8000 ist der Edge-Tunnel, 9443 die Oberfläche (https).
        ("0.0.0.0:8000->8000/tcp, 0.0.0.0:9443->9443/tcp, 0.0.0.0:9000->9000/tcp", "portainer/portainer-ce:latest",
         "https://10.0.0.5:9443"),
        ("0.0.0.0:8000->8000/tcp, 0.0.0.0:9000->9000/tcp", "portainer/portainer-ce:2.19.4", "http://10.0.0.5:9000"),
        # Nach dem Port im Container, nicht dem auf dem Server.
        ("0.0.0.0:2222->22/tcp, 0.0.0.0:3080->3000/tcp", "gitea/gitea:latest", "http://10.0.0.5:3080"),
        ("0.0.0.0:8443->443/tcp", "img:latest", "https://10.0.0.5:8443"),
        # So zeigt Docker den Nginx Proxy Manager mit 80:80 und 81:81: als Bereich.
        ("0.0.0.0:80-81->80-81/tcp, :::80-81->80-81/tcp, 0.0.0.0:443->443/tcp, :::443->443/tcp",
         "jc21/nginx-proxy-manager:latest", "http://10.0.0.5:81"),
        ("0.0.0.0:3000-3001->3000-3001/tcp", "lscr.io/linuxserver/webtop:latest", "http://10.0.0.5:3000"),
        ("0.0.0.0:8080-8081->8080-8081/tcp", "img:latest", "http://10.0.0.5:8080"),
        # Unterschiedlich lange Bereiche: welcher Port wohin gehört, steht nicht fest.
        ("0.0.0.0:8000-8010->8000/tcp", "img:latest", None),
        # Kamera-Streams (RTSP) sind keine Weboberfläche.
        ("0.0.0.0:5000->5000/tcp, 0.0.0.0:8554->8554/tcp, 0.0.0.0:8555->8555/tcp", "ghcr.io/blakeblackshear/frigate:stable",
         "http://10.0.0.5:5000"),
        ("0.0.0.0:8554->8554/tcp", "img:latest", None),
        # code-server spricht auf 8443 http, UniFi https.
        ("0.0.0.0:8443->8443/tcp", "lscr.io/linuxserver/code-server:latest", "http://10.0.0.5:8443"),
        ("0.0.0.0:8443->8443/tcp, 0.0.0.0:8080->8080/tcp", "jacobalberty/unifi:latest", "https://10.0.0.5:8443"),
        ("0.0.0.0:8053->80/tcp", "ghcr.io/pi-hole/pihole:latest", "http://10.0.0.5:8053/admin/"),
        ("0.0.0.0:5000->5000/tcp", "registry:2", None),
        ("0.0.0.0:32400->32400/tcp", "lscr.io/linuxserver/plex:latest", "http://10.0.0.5:32400/web"),
        # Nur Nicht-Web-Ports: keine Adresse statt einer falschen.
        ("0.0.0.0:5432->5432/tcp", "postgres:16", None),
        ("0.0.0.0:1883->1883/tcp, 0.0.0.0:9001->9001/tcp", "eclipse-mosquitto:2", None),
        ("0.0.0.0:51820->51820/udp", "linuxserver/wireguard", None),
        # Unbekannt, aber 8000 bis 8999: fast immer eine Weboberfläche.
        ("0.0.0.0:8123->8123/tcp", "homeassistant/home-assistant", "http://10.0.0.5:8123"),
        ("0.0.0.0:8765->8765/tcp", "img:latest", "http://10.0.0.5:8765"),
        ("0.0.0.0:7000->7000/tcp", "img:latest", None),
        # Nur am Server selbst erreichbar.
        ("127.0.0.1:8080->80/tcp", "img:latest", None),
        # Ports außerhalb von 1 bis 65535 zählen nicht.
        ("0.0.0.0:70000->80/tcp", "img:latest", None),
        ("0.0.0.0:0->80/tcp, 0.0.0.0:8081->80/tcp", "img:latest", "http://10.0.0.5:8081"),
    ],
)
def test_guess_url_picks_the_web_port_by_the_port_inside_the_container(ports, image, expected):
    from nodvard_deck_ext_docker.capabilities import _guess_url

    assert _guess_url(ports, "10.0.0.5", "http", image) == expected


@pytest.mark.parametrize(
    ("image", "key"),
    [
        ("pihole/pihole:latest", "pihole/pihole"),
        ("lscr.io/linuxserver/plex:latest", "linuxserver/plex"),
        ("ghcr.io/linuxserver/plex@sha256:abc", "linuxserver/plex"),
        ("localhost:5000/meins/app:1", "meins/app"),
        ("library/nginx:1.27", "nginx"),
        ("Portainer/Agent:2.21", "portainer/agent"),
        ("", ""),
    ],
)
def test_image_key_drops_registry_tag_and_digest(image, key):
    from nodvard_deck_ext_docker.capabilities import image_key

    assert image_key(image) == key


@pytest.mark.asyncio
async def test_own_tile_url_wins_and_the_detected_one_stays_visible():
    host = _FakeHost("h1", "pi-host", "10.0.0.5")
    ctx = _FakeCtx(
        # Auch was an der Route vorbei in die Einstellungen kam, wird beim Lesen geprüft.
        settings={"url_overrides": {"h1:pihole": "https://pihole.example/admin/", "h1:kaputt": "javascript:alert(1)", "h1:x": 5}},
        hosts=[host],
        outputs={"h1": _FakeExecResult(0, chr(10).join([
            _ps_line("pihole", "running", "Up", PIHOLE_PORTS, image="pihole/pihole:latest"),
            _ps_line("kaputt", "running", "Up", "0.0.0.0:8080->80/tcp"),
        ]))},
    )
    services = {s["name"]: s for s in await _catalog(ctx).list_services()}
    assert services["pihole"]["url"] == "https://pihole.example/admin/"
    assert services["pihole"]["url_detected"] == "http://10.0.0.5:8088/admin/"
    assert services["pihole"]["url_custom"] is True
    assert (services["kaputt"]["url"], services["kaputt"]["url_custom"]) == ("http://10.0.0.5:8080", False)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("ftp://10.0.0.5", "http://"),
        ("http://", "http://"),
        ("http://nutzer:" + "geheim@10.0.0.5", "Passwort"),
        ("http://10.0.0.5:99999", "Port"),
        ("http://10.0.0.5/ a", "Leerzeichen"),
        ("javascript:alert(1)", "http://"),
        ("http://x:0/", "Port"),
        ("http://a\"b<c>/", "Rechnernamen"),
        ("http://x\\y", "Rückwärts"),
        ("http://x/\u202e", "Steuerzeichen"),
        ("http://x/a\u200bb", "Steuerzeichen"),
        ("http://x/\x7f", "Steuerzeichen"),
        ("http://[::1", "ungültig"),
        ("http://[v1.fe80::a]/", "Rechnernamen"),
        ("http://[v1.2001:db8::5]:8080/", "Rechnernamen"),
        ("http://@10.0.0.5", "Passwort"),
        ("  ", "Bitte eine Adresse angeben"),
        ("http://x/" + "a" * 2000, "zu lang"),
    ],
)
def test_clean_tile_url_rejects_what_does_not_belong_in_a_tile(value, message):
    from nodvard_deck_ext_docker.capabilities import clean_tile_url

    with pytest.raises(ValueError, match=message):
        clean_tile_url(value)
    assert clean_tile_url(" https://pihole.example/admin/ ") == "https://pihole.example/admin/"
    assert clean_tile_url("http://[2001:db8::5]:8080/") == "http://[2001:db8::5]:8080/"


@pytest.mark.asyncio
async def test_tile_url_is_saved_reset_and_only_for_docker_hosts(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.services import extensions as extensions_service
    from nodvard_deck.services import hosts as hosts_service

    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    host = await hosts_service.create_host(db_session, name="pi-host", address="10.0.0.5", tags=["docker"])
    other = await hosts_service.create_host(db_session, name="proxmox-knoten", address="10.0.0.6")
    await db_session.commit()
    token = await _bootstrap_owner(client)
    auth = _auth_header(token)
    assert (await enable_module(client, "/api/v1/extensions/docker/enable", headers=auth)).status_code == 200
    base = f"/api/v1/ext/docker/containers/{host.id}/pihole/url"
    ctx = get_extension_runtime().loaded["docker"].instance._ctx

    saved = await client.put(base, json={"url": "http://10.0.0.5:8088/admin/"}, headers=auth)
    assert saved.status_code == 200, saved.text
    assert (await ctx.settings.get())["url_overrides"] == {f"{host.id}:pihole": "http://10.0.0.5:8088/admin/"}

    assert (await client.put(base, json={}, headers=auth)).status_code == 422
    bad = await client.put(base, json={"url": "http://a:" + "b@10.0.0.5"}, headers=auth)
    assert bad.status_code == 422
    assert "Passwort" in bad.text
    assert (await client.put(f"/api/v1/ext/docker/containers/{other.id}/pihole/url", json={"url": "http://x"}, headers=auth)).status_code == 404
    assert (await client.put(f"/api/v1/ext/docker/containers/{host.id}/x;rm/url", json={"url": "http://x"}, headers=auth)).status_code == 400

    reset = await client.put(base, json={"url": None}, headers=auth)
    assert reset.status_code == 200, reset.text
    assert (await ctx.settings.get())["url_overrides"] == {}


def test_guess_url_extracts_first_ipv4_published_port():
    from nodvard_deck_ext_docker.capabilities import _guess_url

    url = _guess_url("0.0.0.0:8080->80/tcp, :::8080->80/tcp", "10.0.0.5", "http")
    assert url == "http://10.0.0.5:8080"


def test_guess_url_returns_none_when_no_port_published():
    from nodvard_deck_ext_docker.capabilities import _guess_url

    assert _guess_url("", "10.0.0.5", "http") is None


def test_guess_url_ignores_ipv6_only_bindings():
    """Live-relevant: manche Container binden NUR auf `:::PORT` (kein IPv4-Host-
    Mapping) -- eine geratene URL wäre dann trotzdem falsch/nicht erreichbar aus
    einem gewöhnlichen Browser heraus, deshalb bewusst kein Fallback auf IPv6."""
    from nodvard_deck_ext_docker.capabilities import _guess_url

    assert _guess_url(":::9000->9000/tcp", "10.0.0.5", "http") is None


@pytest.mark.asyncio
async def test_unreachable_host_shows_a_visible_error_tile_not_raised():
    """Vorher stumm
    verschluckt -- fachlich ununterscheidbar von "keine Container laufen"."""
    host = _FakeHost("h1", "docker", "10.0.0.5")
    ctx = _FakeCtx(settings={}, hosts=[host], outputs={"h1": ConnectionError("no route to host")})
    services = await _catalog(ctx).list_services()
    assert len(services) == 1
    assert services[0]["tone"] == "danger"
    assert "no route to host" in services[0]["status"]
    # "host" muss der ECHTE Host-Anzeigename
    # bleiben, nicht die Fehlermeldung -- ContainersPage.tsx gruppiert danach,
    # eine Fehlermeldung als "Hostname" hätte dort eine eigene falsche Gruppe
    # erzeugt.
    assert services[0]["host"] == "docker"
    # Marker für die Übersicht: Platzhalter, kein Container.
    assert services[0]["unreachable"] is True


@pytest.mark.asyncio
async def test_a_broken_host_does_not_hide_services_on_a_working_one():
    broken = _FakeHost("h1", "docker", "10.0.0.5")
    working = _FakeHost("h2", "docker-lxc", "10.0.0.9")
    ctx = _FakeCtx(
        settings={}, hosts=[broken, working],
        outputs={
            "h1": ConnectionError("no route to host"),
            "h2": _FakeExecResult(0, _ps_line("grafana", "running", "Up")),
        },
    )
    services = await _catalog(ctx).list_services()
    tones = {s["name"]: s["tone"] for s in services}
    assert tones["grafana"] == "good"
    assert any(t == "danger" for t in tones.values())
    assert [s["name"] for s in services if not s.get("unreachable")] == ["grafana"]


def test_port_80_stays_http_even_with_https_as_link_scheme():
    from nodvard_deck_ext_docker.capabilities import _guess_url

    assert _guess_url(PIHOLE_PORTS, "10.0.0.5", "https", "pihole/pihole") == "http://10.0.0.5:8088/admin/"
    assert _guess_url("0.0.0.0:3000->3000/tcp", "10.0.0.5", "https") == "https://10.0.0.5:3000"


@pytest.mark.asyncio
async def test_uses_configured_tag_and_url_scheme():
    host = _FakeHost("h1", "docker-lxc", "10.0.0.9", tags=("docker-hosts",))
    default_host = _FakeHost("h2", "docker-default", "10.0.0.10")
    output = _FakeExecResult(0, _ps_line("grafana", "running", "Up", "0.0.0.0:3000->3000/tcp"))
    ctx = _FakeCtx(
        settings={"docker_host_tag": "docker-hosts", "url_scheme": "https"},
        hosts=[host, default_host],
        outputs={"h1": output, "h2": output},
    )
    services = await _catalog(ctx).list_services()
    assert [(service["host_id"], service["url"]) for service in services] == [("h1", "https://10.0.0.9:3000")]


@pytest.mark.asyncio
async def test_non_zero_exit_code_shows_a_visible_error_tile_not_raised():
    """Der konkrete Fall aus der Checkliste: SSH klappt, aber der Docker-Daemon
    läuft nicht (oder fehlende Rechte) -- `docker ps` selbst schlägt fehl."""
    host = _FakeHost("h1", "docker", "10.0.0.5")
    result = _FakeExecResult(1, "")
    result.stderr = "permission denied"
    ctx = _FakeCtx(settings={}, hosts=[host], outputs={"h1": result})
    services = await _catalog(ctx).list_services()
    assert len(services) == 1
    assert services[0]["tone"] == "danger"
    assert "permission denied" in services[0]["status"]


@pytest.mark.asyncio
async def test_matrix_page_is_registered_after_enabling(client, db_session, test_settings):
    """Das Docker-Modul hatte bisher NUR ein
    Dashboard-Widget, keine eigene Seite -- `GET /pages` muss nach dem Aktivieren
    die neue ContainersPage zeigen, wie es für hello-world/proxmox/backups
    bereits bewiesen ist (test_extensions_api.py)."""
    token = await _bootstrap_owner(client)
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)

    enabled = await enable_module(client, "/api/v1/extensions/docker/enable", headers=_auth_header(token))
    assert enabled.status_code == 200, enabled.text

    pages = await client.get("/api/v1/pages", headers=_auth_header(token))
    assert pages.status_code == 200
    matrix_page = next(p for p in pages.json() if p["ext_id"] == "docker")
    assert matrix_page["path"] == "/matrix"
    assert matrix_page["component"] == "ContainersPage"

    bundle = await client.get("/api/v1/extensions/docker/frontend/index.js")
    assert bundle.status_code == 200
    assert "ContainersPage" in bundle.text


@pytest.mark.asyncio
async def test_container_tool_follows_the_configured_docker_tag(client, db_session, test_settings):
    """Server-Seite: die Kachel "Container" hängt am Docker-Tag. Ändert der Admin
    den Tag, wandert die Kachel mit -- über den jetzt echten on_settings_changed-Hook."""
    from nodvard_deck.ext.runtime import get_extension_runtime

    token = await _bootstrap_owner(client)
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/docker/enable", headers=_auth_header(token))).status_code == 200

    runtime = get_extension_runtime()
    tags = lambda: [t.tags for e, t in runtime.ui.all_host_tools() if e == "docker" and t.id == "containers"]  # noqa: E731
    assert tags() == [["docker", "docker-bedienen"]]

    await runtime.loaded["docker"].ctx.settings.set({"docker_host_tag": "container-host"})
    assert tags() == [["container-host", "docker-bedienen"]]


@pytest.mark.asyncio
async def test_container_tool_promises_nothing_that_operate_servers_lack(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import get_extension_runtime

    token = await _bootstrap_owner(client)
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/docker/enable", headers=_auth_header(token))).status_code == 200

    [tool] = [t for e, t in get_extension_runtime().ui.all_host_tools() if e == "docker" and t.id == "containers"]
    assert "docker-bedienen" in tool.tags
    assert not [word for word in ("löschen", "Konsole", "Docker-Speicher") if word in tool.description]


@pytest.mark.asyncio
async def test_docker_group_requirement_follows_the_configured_docker_tag(client, db_session, test_settings):
    """Der Einrichtungsbefehl für einen Server bietet die Gruppe "docker" nur dort an, wo
    Container verwaltet werden -- und folgt dem eingestellten Tag; ohne die Extension weg."""
    from nodvard_deck.ext.runtime import get_extension_runtime

    token = await _bootstrap_owner(client)
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/docker/enable", headers=_auth_header(token))).status_code == 200

    runtime = get_extension_runtime()
    specs = lambda: [r for e, r in runtime.ui.all_host_requirements() if e == "docker" and r.id == "docker-group"]  # noqa: E731
    [spec] = specs()
    assert spec.id == "docker-group" and spec.unix_group == "docker" and spec.tags == ["docker"]
    assert spec.check_command == "docker ps -q" and spec.needs_root is False
    assert "{user}" in spec.fail_hint and "usermod -aG docker" in spec.fail_hint
    assert "Container-Verwaltung" in spec.label

    await runtime.loaded["docker"].ctx.settings.set({"docker_host_tag": "container-host"})
    [spec] = specs()
    assert spec.tags == ["container-host"], "gleiche ID ersetzt, nicht doppelt"

    assert (await client.post("/api/v1/extensions/docker/disable", headers=_auth_header(token))).status_code == 200
    assert specs() == []


@pytest.mark.asyncio
async def test_operate_requirement_brings_the_helper(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import get_extension_runtime

    token = await _bootstrap_owner(client)
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/docker/enable", headers=_auth_header(token))).status_code == 200
    runtime = get_extension_runtime()
    [spec] = [r for e, r in runtime.ui.all_host_requirements() if e == "docker" and r.id == "docker-operate"]
    assert spec.tags == ["docker-bedienen"] and spec.needs_root is True and spec.unix_group is None
    assert spec.check_command == "sudo -n /usr/local/lib/nodvard-deck/docker-root version"
    script = (REPO_EXTENSIONS_DIR / "docker" / "root-helper" / "docker-root.sh").read_text(encoding="ascii")
    assert runtime.loaded["docker"].root_helper is not None
    assert f"HELPER_VERSION={runtime.loaded['docker'].root_helper.version}\n" in script
    await runtime.loaded["docker"].ctx.settings.set({"docker_operate_tag": "nur-bedienen"})
    [spec] = [r for e, r in runtime.ui.all_host_requirements() if e == "docker" and r.id == "docker-operate"]
    assert spec.tags == ["nur-bedienen"]
    for action, operate in (("container.start", True), ("container.restart", True), ("container.remove", False), ("docker.stack_up", False)):
        _, spec = runtime.actions.get(action)
        assert ("nur-bedienen" in spec.host_tags) is operate, action


# ---------------------------------------------------------------------------
# Container-Verwaltung: Start/Stop/Neustart + Live-Logs
# ---------------------------------------------------------------------------


class _RecordingExec:
    def __init__(self, results: dict[str, _FakeExecResult] | None = None) -> None:
        self.commands: list[str] = []
        self._results = results or {}

    async def run(self, host, command: str, *, timeout_s: int = 60):  # noqa: ANN001
        self.commands.append(command)
        for prefix, result in self._results.items():
            if command.startswith(prefix):
                return result
        if command == _HELPER_VERSION_COMMAND:
            return _FakeExecResult(0, "7\n")
        result = _FakeExecResult(0, "ok\n")
        result.duration_ms = 5
        return result


def _running_state(name: str = "web") -> _FakeExecResult:
    """Antwort auf die Prüfung nach der Aktion: der Container läuft (ohne Healthcheck)."""
    result = _FakeExecResult(0, json.dumps({
        "name": f"/{name}", "image_id": "sha256:" + "c" * 64, "status": "running", "exit_code": 0, "health": None,
        "restarts": 0, "started": "2026-09-24T07:00:00Z",
    }) + "\n")
    result.duration_ms = 5
    return result


@pytest.fixture(autouse=True)
def _quick_after_check(monkeypatch, _ext_docker_on_path):
    """Die Prüfung nach der Aktion wartet sonst 15 s auf die zweite ruhige Lesung."""
    import nodvard_deck_ext_docker.after_check as ac

    monkeypatch.setattr(ac, "CHECK_STABLE_S", 0)
    monkeypatch.setattr(ac, "CHECK_INTERVAL_S", 0)


class _ExecutorCtx:
    def __init__(self, exec_handle: _RecordingExec, *, hosts=None) -> None:
        self.exec = exec_handle
        self.settings = FakeSettings()
        hosts = hosts or [_FakeHost("h1", "pi-host", "192.168.1.72", tags=["docker", "dashboard"])]

        class _Hosts:
            async def get(self, host_id: str):  # noqa: ANN202
                return next((host for host in hosts if host.id == host_id), None)

        self.hosts = _Hosts()


def _request(action_type: str, container: str, *, host_ref: str = "h1"):  # noqa: ANN202
    from nodvard_sdk import ActionRequest, Actor

    return ActionRequest(
        action_type=action_type, payload={"container": container}, host_ref=host_ref,
        proposed_by=Actor.user("u1", "owner1"), reason="Test",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["x; rm -rf /", "$(reboot)", "a b", "-f", "", "../etc", "name`id`"])
async def test_executor_rejects_container_names_that_could_escape_into_the_shell(bad):
    """Der Name landet in einem SSH-Kommando -- alles außer Dockers eigener
    Namensregel wird abgelehnt, BEVOR irgendein Befehl den Host erreicht."""
    from nodvard_deck_ext_docker.capabilities import DockerContainerExecutor

    exec_handle = _RecordingExec()
    result = await DockerContainerExecutor(_ExecutorCtx(exec_handle)).execute(_request("container.restart", bad))
    assert result.success is False
    assert "Ungültiger Containername" in (result.error or "")
    assert exec_handle.commands == []


@pytest.mark.asyncio
async def test_executor_builds_the_exact_docker_command():
    from nodvard_deck_ext_docker.capabilities import DockerContainerExecutor

    exec_handle = _RecordingExec({"docker container inspect": _running_state()})
    executor = DockerContainerExecutor(_ExecutorCtx(exec_handle))
    assert (await executor.execute(_request("container.start", "pihole"))).success
    assert (await executor.execute(_request("container.restart", "npm-nginx-1"))).success
    assert [c for c in exec_handle.commands if not c.startswith("docker container inspect")] == [
        "docker start pihole", "docker restart npm-nginx-1",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tags", [("docker", "dashboard"), ("docker",), ("docker-bedienen",)])
async def test_executor_refuses_to_stop_the_container_the_dashboard_runs_in(monkeypatch, tags):
    """Nodvard Deck läuft selbst als Container auf einem der Server -- "Stoppen" darauf schaltete
    genau die Oberfläche ab, mit der man ihn wieder starten müsste."""
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_identity", lambda: ("3f2a9c1b7d4e", False))
    exec_handle = _RecordingExec({"docker inspect": _FakeExecResult(0, "3f2a9c1b7d4e" * 5 + "0011\n")})
    host = _FakeHost("h1", "pi-host", "10.0.0.5", tags=tags)
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle, hosts=[host])).execute(
        _request("container.stop", "lattice-deploy-test-lattice-1")
    )
    assert result.success is False
    assert "Nodvard Deck selbst" in (result.error or "")
    assert not any(c.startswith(("docker stop", "sh -c ")) for c in exec_handle.commands)


def _inspect_json(image: str, labels=None, *, container_id=None) -> _FakeExecResult:
    return _FakeExecResult(0, json.dumps([{
        "Id": container_id or _OTHER_ID, "Config": {"Image": image, "Labels": labels},
    }]) + "\n")


_BOOT_ID = "e84c9265-475a-4be4-9243-b6b7748f5ff3"
_REMOTE_BOOT_ID = "944d20ce-9e98-4fd0-88d1-0fa156267bea"
_BOOT_ID_COMMAND = "cat /proc/sys/kernel/random/boot_id"
_HELPER_VERSION_COMMAND = "sudo -n /usr/local/lib/nodvard-deck/docker-root version"


@pytest.mark.asyncio
@pytest.mark.parametrize("mount_names", [("hostname",), ("hostname", "hosts", "resolv.conf")])
@pytest.mark.parametrize("has_dockerenv", [False, True])
async def test_foreign_etc_mounts_do_not_confirm_the_own_container_id(monkeypatch, mount_names, has_dockerenv):
    import nodvard_deck_ext_docker.capabilities as caps

    foreign_id = "b" * 64

    def read_text(path, **kwargs):
        if path.name == "cgroup":
            return "0::/\n"
        return "\n".join(
            f"245 147 8:1 /var/lib/docker/containers/{foreign_id}/{name} /etc/{name} rw - ext4 /dev/sda1 rw"
            for name in mount_names
        )

    monkeypatch.setattr(caps.Path, "read_text", read_text)
    monkeypatch.setattr(caps.Path, "exists", lambda path: path.name == ".dockerenv" and has_dockerenv)
    monkeypatch.setattr(caps.socket, "gethostname", lambda: "deck")
    handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(0, _OTHER_ID + "\n"),
        "docker inspect --type container": _inspect_json("local/deck"),
    })
    result = await caps.DockerContainerExecutor(_ExecutorCtx(handle)).execute(_request("container.stop", "deck"))

    assert not result.success
    assert not caps.is_own_container(foreign_id)
    assert handle.commands == [caps.commands.container_id("deck")]


@pytest.mark.asyncio
async def test_executor_refuses_to_stop_its_cgroup_id_with_a_custom_hostname(monkeypatch):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps.socket, "gethostname", lambda: "deck")
    monkeypatch.setattr(caps.Path, "read_text", lambda *a, **kw: f"0::/system.slice/docker-{_OTHER_ID}.scope\n")
    exec_handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(0, _OTHER_ID + "\n"),
        "docker inspect --type container": _inspect_json("ghcr.io/nodvard/deck:0.14.1"),
    })
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle)).execute(_request("container.stop", "deck"))
    assert result.success is False
    assert "Nodvard Deck selbst" in (result.error or "")
    assert not any(c.startswith(("docker stop", "sh -c ")) for c in exec_handle.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("own_mount_visible", [True, False])
@pytest.mark.parametrize("hostname", ["deck", "b" * 12, "b" * 64])
async def test_executor_does_not_stop_deck_with_a_private_cgroup_and_custom_hostname(monkeypatch, own_mount_visible, hostname):
    import nodvard_deck_ext_docker.capabilities as caps

    def read_text(path, **kwargs):
        if path.name == "cgroup":
            return "0::/\n"
        if path.name == "mountinfo" and own_mount_visible:
            return f"245 147 8:1 /var/lib/docker/containers/{_OTHER_ID}/hostname /etc/hostname rw - ext4 /dev/sda1 rw\n"
        if path.name == "boot_id":
            return _BOOT_ID + "\n"
        return ""

    monkeypatch.setattr(caps.socket, "gethostname", lambda: hostname)
    monkeypatch.setattr(caps.Path, "read_text", read_text)
    monkeypatch.setattr(caps.Path, "exists", lambda path: path.name == ".dockerenv")
    exec_handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(0, _OTHER_ID + "\n"),
        "docker inspect --type container": _inspect_json("custom-deck:latest"),
        _BOOT_ID_COMMAND: _FakeExecResult(0, _BOOT_ID + "\n"),
    })
    host = _FakeHost("h1", "Deck-Server", "10.0.0.5", tags=["docker"])
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle, hosts=[host])).execute(_request("container.stop", "deck"))
    assert result.success is False
    assert "ließ sich nicht prüfen" in (result.error or "")
    assert exec_handle.commands == [caps.commands.container_id("deck")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("image", "labels"), [
    ("ghcr.io/nodvard/deck-updater:1", None),
    ("registry.example/tools/updater:1", {"org.opencontainers.image.title": "Nodvard Deck Update-Helfer"}),
])
async def test_executor_refuses_to_stop_the_update_helper(monkeypatch, image, labels):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_identity", lambda: ("b" * 64, True))
    host = _FakeHost("h1", "pi-host", "10.0.0.5", tags=["docker"])
    exec_handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(0, _OTHER_ID + "\n"),
        "docker inspect --type container": _inspect_json(image, labels),
    })
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle, hosts=[host])).execute(
        _request("container.stop", "nodvard-deck-updater-1")
    )
    assert result.success is False
    assert "Update-Helfer" in (result.error or "")
    assert not any(c.startswith(("docker stop", "sh -c ")) for c in exec_handle.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [1, 126])
async def test_executor_does_not_stop_when_the_self_check_fails(exit_code):
    import nodvard_deck_ext_docker.capabilities as caps

    exec_handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(exit_code, ""),
    })
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle)).execute(_request("container.stop", "web"))
    assert result.success is False
    assert "ließ sich nicht prüfen" in (result.error or "")
    assert not any(c.startswith(("docker stop", "sh -c ")) for c in exec_handle.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["", "kurz", "a" * 12, "a" * 65, "Z" * 64, "a" * 64 + "\n" + "b" * 64])
async def test_executor_does_not_stop_when_the_id_is_unreadable(output):
    import nodvard_deck_ext_docker.capabilities as caps

    exec_handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(0, output),
    })
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle)).execute(_request("container.stop", "web"))
    assert result.success is False
    assert "ließ sich nicht prüfen" in (result.error or "")
    assert exec_handle.commands == [caps.commands.container_id("web")]


_OTHER_ID = "0123456789ab" * 5 + "0011"


@pytest.mark.asyncio
@pytest.mark.parametrize("details", [
    _FakeExecResult(1, ""), _FakeExecResult(0, "kein json\n"), _FakeExecResult(0, "[]\n"),
    _FakeExecResult(0, json.dumps([{"Id": _OTHER_ID, "Config": {}}])),
    _FakeExecResult(0, '{"Config": {"Image": "x"}}'),
    _FakeExecResult(0, json.dumps([{"Id": _OTHER_ID, "Config": {"Image": None}}])),
])
async def test_executor_does_not_stop_when_inspect_details_are_unreadable(monkeypatch, details):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_identity", lambda: ("b" * 64, True))
    exec_handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(0, _OTHER_ID + "\n"),
        "docker inspect --type container": details,
    })
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle)).execute(_request("container.stop", "web"))
    assert result.success is False
    assert "ließ sich nicht prüfen" in (result.error or "")
    assert len(exec_handle.commands) == 2
    assert exec_handle.commands[1] == caps.commands.inspect_container(_OTHER_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("inspected_id", [None, "c" * 64])
async def test_stop_requires_details_of_the_resolved_container(monkeypatch, inspected_id):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_identity", lambda: ("b" * 64, True))
    details = [{"Id": inspected_id, "Config": {"Image": "nginx:1", "Labels": {}}}]
    commands = {
        caps.commands.container_id("web"): _FakeExecResult(0, _OTHER_ID + "\n"),
        caps.commands.inspect_container(_OTHER_ID): _FakeExecResult(0, json.dumps(details)),
    }
    handle = _RecordingExec(commands)
    result = await caps.DockerContainerExecutor(_ExecutorCtx(handle)).execute(_request("container.stop", "web"))

    assert not result.success
    assert handle.commands == list(commands)


@pytest.mark.asyncio
async def test_stop_uses_the_id_even_if_the_name_now_points_to_another_container(monkeypatch):
    import nodvard_deck_ext_docker.capabilities as caps

    own_id = "b" * 64
    monkeypatch.setattr(caps, "_own_container_identity", lambda: (own_id, True))
    stopped = _FakeExecResult(0, _OTHER_ID + "\n")
    stopped.duration_ms = 5
    stop = caps.commands.guarded_container_verb("stop", _OTHER_ID)
    exec_handle = _RecordingExec({
        caps.commands.container_id("web"): _FakeExecResult(0, _OTHER_ID + "\n"),
        caps.commands.inspect_container(_OTHER_ID): _inspect_json("nginx:1"),
        caps.commands.inspect_container("web"): _inspect_json("ghcr.io/nodvard/deck:0.14.1"),
        stop: stopped,
    })
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle)).execute(_request("container.stop", "web"))
    assert result.success, result.error
    assert result.output == "web\n"
    assert exec_handle.commands == [
        caps.commands.container_id("web"), caps.commands.inspect_container(_OTHER_ID), stop,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("in_docker", [True, False])
async def test_stop_without_own_id_allows_other_hosts_and_native_deck(monkeypatch, in_docker):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_identity", lambda: ("deck-host", False))
    monkeypatch.setattr(caps.Path, "exists", lambda path: in_docker and path.name == ".dockerenv")
    monkeypatch.setattr(caps.Path, "read_text", lambda path, **kw: _BOOT_ID + "\n")
    host = _FakeHost("h1", "Server", "10.0.0.5", tags=["docker-bedienen"] if in_docker else ["docker", "dashboard"])
    exec_handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(0, _OTHER_ID + "\n"),
        "docker inspect --type container": _inspect_json("nginx:1", {"org.opencontainers.image.title": None}),
        _BOOT_ID_COMMAND: _FakeExecResult(0, (_REMOTE_BOOT_ID if in_docker else _BOOT_ID) + "\n"),
    })
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle, hosts=[host])).execute(_request("container.stop", "web"))
    assert result.success, result.error
    assert (_BOOT_ID_COMMAND in exec_handle.commands) is in_docker
    assert exec_handle.commands[-1] == caps.commands.guarded_container_verb("stop", _OTHER_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("hostname", ["deck-host", "b" * 12, "b" * 64])
@pytest.mark.parametrize("image", ["ghcr.io/nodvard/deck:0.14.1", "registry.example/retagged:1"])
async def test_stop_without_own_id_protects_deck_through_a_remote_docker_context(monkeypatch, hostname, image):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps.socket, "gethostname", lambda: hostname)
    monkeypatch.setattr(caps.Path, "exists", lambda path: path.name == ".dockerenv")
    monkeypatch.setattr(caps.Path, "read_text", lambda path, **kw: _BOOT_ID + "\n")
    id_command = caps.commands.container_id("deck")
    inspect_command = caps.commands.inspect_container(_OTHER_ID)
    exec_handle = _RecordingExec({
        id_command: _FakeExecResult(0, _OTHER_ID + "\n"),
        inspect_command: _inspect_json(image),
        _BOOT_ID_COMMAND: _FakeExecResult(0, _REMOTE_BOOT_ID + "\n"),
    })
    host = _FakeHost("h1", "Server", "10.0.0.5", tags=["docker"])
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle, hosts=[host])).execute(_request("container.stop", "deck"))
    assert not result.success, exec_handle.commands
    assert "ließ sich nicht prüfen" in (result.error or "")
    assert exec_handle.commands == [id_command]


@pytest.mark.asyncio
@pytest.mark.parametrize("operate_only", [False, True])
async def test_short_id_match_with_a_different_ssh_boot_id(monkeypatch, operate_only):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps.socket, "gethostname", lambda: _OTHER_ID[:12])
    monkeypatch.setattr(caps.Path, "exists", lambda path: path.name == ".dockerenv")
    monkeypatch.setattr(caps.Path, "read_text", lambda path, **kw: _BOOT_ID + "\n")
    exec_handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(0, _OTHER_ID + "\n"),
        "docker inspect --type container": _inspect_json("custom-web:1", {"org.opencontainers.image.title": "Web"}),
        _BOOT_ID_COMMAND: _FakeExecResult(0, _REMOTE_BOOT_ID + "\n"),
    })
    host = _FakeHost("h1", "Server", "10.0.0.5", tags=["docker-bedienen" if operate_only else "docker"])
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle, hosts=[host])).execute(_request("container.stop", "web"))
    assert result.success is operate_only, result.error
    assert (caps.commands.guarded_container_verb("stop", _OTHER_ID) in exec_handle.commands) is operate_only


@pytest.mark.asyncio
@pytest.mark.parametrize("image", ["nodvard-deck:latest", "ghcr.io/nodvard/deck:0.14.1", "nginx:1"])
@pytest.mark.parametrize("remote_id", [_OTHER_ID[:12] + "c" * 52, "b" * 64])
async def test_same_container_name_on_another_server_can_be_stopped(monkeypatch, image, remote_id):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_identity", lambda: (_OTHER_ID, True))
    hosts = [
        _FakeHost("h1", "Test-Pi", "10.0.0.5", tags=["docker", "dashboard"]),
        _FakeHost("h2", "Mini (Nodvard OS)", "10.0.0.6", tags=["docker"]),
    ]
    exec_handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(0, remote_id + "\n"),
        "docker inspect --type container": _inspect_json(image, container_id=remote_id),
        "docker container inspect": _running_state("nodvard-deck-1"),
    })
    executor = caps.DockerContainerExecutor(_ExecutorCtx(exec_handle, hosts=hosts))
    remote = await executor.execute(_request("container.stop", "nodvard-deck-1", host_ref="h2"))
    assert remote.success, remote.error
    assert exec_handle.commands[-1] == caps.commands.guarded_container_verb("stop", remote_id)

    exec_handle._results["docker inspect -f"] = _FakeExecResult(0, _OTHER_ID + "\n")
    exec_handle.commands.clear()
    own = await executor.execute(_request("container.stop", "nodvard-deck-1"))
    assert not own.success and "Nodvard Deck selbst" in (own.error or "")
    assert not any(c.startswith(("docker stop", "sh -c ")) for c in exec_handle.commands)
    assert (await executor.execute(_request("container.restart", "nodvard-deck-1"))).success


@pytest.mark.asyncio
async def test_another_container_on_the_deck_server_can_be_stopped(monkeypatch):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_identity", lambda: ("b" * 64, True))
    exec_handle = _RecordingExec({
        "docker inspect -f": _FakeExecResult(0, _OTHER_ID + "\n"),
        "docker inspect --type container": _inspect_json("nodvard-deck:latest"),
    })
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle)).execute(_request("container.stop", "nodvard-deck-1"))
    assert result.success, result.error
    assert exec_handle.commands[-1] == caps.commands.guarded_container_verb("stop", _OTHER_ID)


@pytest.mark.parametrize("cgroup", [
    "12:memory:/docker/{id}\n",
    "0::/system.slice/docker-{id}.scope\n",
])
def test_own_id_comes_from_cgroup_with_a_custom_hostname(monkeypatch, cgroup):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps.Path, "read_text", lambda *a, **kw: cgroup.format(id=_OTHER_ID))
    monkeypatch.setattr(caps.socket, "gethostname", lambda: "deck")
    assert caps._own_container_id() == _OTHER_ID
    assert caps.is_own_container(_OTHER_ID[:12])


@pytest.mark.parametrize("cgroup", ["0::/\n", None])
def test_own_id_falls_back_to_the_container_hostname(monkeypatch, cgroup):
    import nodvard_deck_ext_docker.capabilities as caps

    def read_text(*a, **kw):
        if cgroup is None:
            raise OSError("nicht lesbar")
        return cgroup

    monkeypatch.setattr(caps.Path, "read_text", read_text)
    monkeypatch.setattr(caps.socket, "gethostname", lambda: _OTHER_ID[:12])
    assert caps.is_own_container(_OTHER_ID)


@pytest.mark.parametrize(("hostname", "mount_ids", "expected"), [
    (_OTHER_ID[:12], [_OTHER_ID], (_OTHER_ID, True)),
    (_OTHER_ID, [_OTHER_ID], (_OTHER_ID, True)),
    (_OTHER_ID[:12], [_OTHER_ID, "b" * 64], ("", False)),
    (_OTHER_ID[:12], ["b" * 64], ("", False)),
])
def test_mount_id_needs_one_candidate_and_a_matching_kernel_hostname(monkeypatch, hostname, mount_ids, expected):
    import nodvard_deck_ext_docker.capabilities as caps

    def read_text(path, **kwargs):
        if path.name == "cgroup":
            return "0::/\n"
        return "\n".join(
            f"245 147 8:1 /var/lib/docker/containers/{item}/hosts /etc/hosts rw - ext4 /dev/sda1 rw"
            for item in mount_ids
        )

    monkeypatch.setattr(caps.Path, "read_text", read_text)
    monkeypatch.setattr(caps.socket, "gethostname", lambda: hostname)
    assert caps._own_container_identity() == expected


@pytest.mark.parametrize(("own", "container_id"), [
    (_OTHER_ID, _OTHER_ID[:1]),
    ("nodvard-deck-1", "nodvard-deck-1"),
    (_OTHER_ID + "a", _OTHER_ID),
])
def test_only_docker_ids_identify_the_own_container(monkeypatch, own, container_id):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_id", lambda: own)
    assert not caps.is_own_container(container_id)


@pytest.mark.asyncio
async def test_same_id_on_another_server_does_not_protect_removal(monkeypatch):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_id", lambda: _OTHER_ID[:12])
    host = _FakeHost("h1", "Mini (Nodvard OS)", "10.0.0.6", tags=["docker"])
    exec_handle = _RecordingExec({"docker inspect": _FakeExecResult(0, f"{_OTHER_ID}|exited\n")})
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle, hosts=[host])).execute(
        _request("container.remove", "nodvard-deck-1")
    )
    assert result.success, result.error
    assert exec_handle.commands[-1] == caps.commands.guarded_container_verb("rm", _OTHER_ID)


@pytest.mark.asyncio
async def test_remove_deletes_only_a_stopped_container_and_keeps_volumes():
    """`container.remove` läuft als `docker rm <id>` -- ohne `-f` (Docker lehnt einen laufenden Container
    selbst ab) und ohne `-v` (Volumes bleiben)."""
    from nodvard_deck_ext_docker import capabilities as caps

    exec_handle = _RecordingExec({"docker inspect": _FakeExecResult(0, f"{_OTHER_ID}|exited\n")})
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle)).execute(_request("container.remove", "alt-1"))
    assert result.success, result.error
    # Gelöscht wird die geprüfte volle ID, nicht noch einmal der Name.
    assert exec_handle.commands[-1] == caps.commands.guarded_container_verb("rm", _OTHER_ID)
    assert "--type container" in exec_handle.commands[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("inspect", "expected"),
    [
        (_FakeExecResult(0, "0123456789ab" * 5 + "0011|running\n"), "Erst stoppen"),
        (_FakeExecResult(0, "0123456789ab" * 5 + "0011|paused\n"), "Erst stoppen"),
        (_FakeExecResult(0, "0123456789ab" * 5 + "0011|restarting\n"), "Erst stoppen"),
        (_FakeExecResult(0, "3f2a9c1b7d4e" * 5 + "0011|exited\n"), "Nodvard Deck selbst"),
        (_FakeExecResult(0, "0123456789ab" * 5 + "0011|stopped\n"), "nicht lesbar"),
        (_FakeExecResult(0, "0123456789ab" * 5 + "0011\n"), "nicht lesbar"),
        (_FakeExecResult(0, "kurz|exited\n"), "nicht lesbar"),
        (_FakeExecResult(1, "", "Error: No such container: weg"), "nicht gefunden"),
        (_FakeExecResult(1, "", ""), "fehlgeschlagen"),
    ],
)
async def test_remove_refuses_running_own_or_unreadable_containers(monkeypatch, inspect, expected):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_id", lambda: "3f2a9c1b7d4e")
    exec_handle = _RecordingExec({"docker inspect": inspect})
    result = await caps.DockerContainerExecutor(_ExecutorCtx(exec_handle)).execute(_request("container.remove", "weg"))
    assert result.success is False
    assert expected in (result.error or "")
    assert len(exec_handle.commands) == 1


@pytest.mark.asyncio
async def test_remove_dry_run_says_what_stays():
    from nodvard_deck_ext_docker.capabilities import DockerContainerExecutor

    report = await DockerContainerExecutor(_ExecutorCtx(_RecordingExec())).dry_run(_request("container.remove", "alt-1"))
    assert "löschen" in report.summary and "Volumes" in report.summary


def test_remove_is_a_high_risk_docker_host_action():
    from nodvard_deck_ext_docker.capabilities import container_action_specs
    from nodvard_sdk.types import Risk

    spec = next(s for s in container_action_specs("docker-tag") if s.action_type == "container.remove")
    assert spec.default_risk is Risk.HIGH
    assert spec.host_tags == ["docker-tag"] and spec.host_bound
    assert spec.confirm_text and "Volumes" in spec.confirm_text


@pytest.mark.asyncio
@pytest.mark.parametrize("tags", [("docker", "dashboard"), ("docker",), ("docker-bedienen",)])
@pytest.mark.parametrize("short_ids", [False, True])
async def test_own_container_is_flagged_in_the_listing(monkeypatch, tags, short_ids):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_id", lambda: _OTHER_ID)
    monkeypatch.setattr(caps.Path, "read_text", lambda path, **kw: _BOOT_ID + "\n")
    ctx = _FakeCtx(
        settings={}, hosts=[_FakeHost("h1", "pi-host", "10.0.0.5", tags=tags)], outputs={},
    )
    commands = []
    port_ids = sorted([_OTHER_ID[:12], "b" * 12])
    ports = caps.commands.port_bindings(port_ids)

    async def run(host, command, **kwargs):
        commands.append(command)
        if command == _HELPER_VERSION_COMMAND:
            return _FakeExecResult(0, "3\n" if short_ids else "5\n")
        if command == _BOOT_ID_COMMAND:
            return _FakeExecResult(0, _BOOT_ID + "\n")
        if command == ports:
            return _FakeExecResult(0, "\n".join(f'{cid}|[{{}},"bridge"]' for cid in port_ids))
        assert command == caps.commands.ps_all()
        width = 12 if short_ids else 64
        return _FakeExecResult(0, "\n".join([
            _ps_line("lattice-1", "running", "Up", container_id=_OTHER_ID[:width]),
            _ps_line("pihole", "running", "Up", container_id="b" * width),
        ]))

    monkeypatch.setattr(ctx.exec, "run", run)
    services = {s["name"]: s for s in await caps.DockerServiceCatalog(ctx).list_services()}
    assert services["lattice-1"]["is_self"] is True
    assert services["pihole"]["is_self"] is False
    operate = tags == ("docker-bedienen",)
    assert [row["operate_only"] for row in services.values()] == [operate, operate]
    expected = [caps.commands.ps_all()]
    if operate:
        expected.append(_HELPER_VERSION_COMMAND)
        if not short_ids:
            expected.append(_BOOT_ID_COMMAND)
    expected.append(ports)
    assert commands == expected
    assert [row["network_mode"] for row in services.values()] == ["bridge", "bridge"]
    assert services["pihole"]["host_id"] == "h1"
    assert services["pihole"]["container"] == "pihole"


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_listing_marks_deck_through_a_remote_docker_context(monkeypatch, confirmed):
    import nodvard_deck_ext_docker.capabilities as caps

    def read_text(path, **kwargs):
        if path.name == "cgroup" and confirmed:
            return f"0::/docker/{_OTHER_ID}\n"
        return _BOOT_ID + "\n" if path.name == "boot_id" else ""

    monkeypatch.setattr(caps.Path, "read_text", read_text)
    monkeypatch.setattr(caps.socket, "gethostname", lambda: _OTHER_ID[:12])
    host = _FakeHost("h1", "SSH-Server", "10.0.0.5", tags=["docker"])
    ctx = _FakeCtx(settings={}, hosts=[host], outputs={})

    async def run(host, command, **kwargs):
        if command == _BOOT_ID_COMMAND:
            return _FakeExecResult(0, _REMOTE_BOOT_ID + "\n")
        width = 64 if "--no-trunc" in command.split() else 12
        other_id = _OTHER_ID[:12] + "b" * 52
        return _FakeExecResult(0, "\n".join([
            _ps_line("deck", "running", "Up", container_id=_OTHER_ID[:width]),
            _ps_line("other", "running", "Up", container_id=other_id[:width]),
        ]))

    monkeypatch.setattr(ctx.exec, "run", run)
    services = {s["name"]: s for s in await caps.DockerServiceCatalog(ctx).list_services()}
    assert services["deck"]["is_self"] is True
    if confirmed:
        assert services["other"]["is_self"] is False


@pytest.mark.asyncio
async def test_listing_checks_server_and_id_instead_of_name_image_or_project(monkeypatch):
    import nodvard_deck_ext_docker.capabilities as caps

    monkeypatch.setattr(caps, "_own_container_id", lambda: _OTHER_ID[:12])
    hosts = [
        _FakeHost("h1", "Test-Pi", "10.0.0.5", tags=["docker-bedienen", "dashboard"]),
        _FakeHost("h2", "Mini (Nodvard OS)", "10.0.0.6", tags=["docker-bedienen"]),
    ]
    line = _ps_line("nodvard-deck-1", "running", "Up", container_id=_OTHER_ID[:12], image="nodvard-deck:latest", project="deploy")
    other = _ps_line("deploy-nodvard-deck-1", "running", "Up", container_id="b" * 12, image="nodvard-deck:latest", project="deploy")
    ctx = _FakeCtx(settings={}, hosts=hosts, outputs={
        "h1": _FakeExecResult(0, line + "\n" + other),
        "h2": _FakeExecResult(0, line),
    })
    run = ctx.exec.run

    async def run_with_boot_id(host, command, **kwargs):
        if command == _HELPER_VERSION_COMMAND:
            return _FakeExecResult(0, "4\n")
        if command == _BOOT_ID_COMMAND:
            return _FakeExecResult(0, (_BOOT_ID if host.id == "h1" else _REMOTE_BOOT_ID) + "\n")
        return await run(host, command, **kwargs)

    monkeypatch.setattr(caps.Path, "read_text", lambda path, **kw: _BOOT_ID + "\n")
    monkeypatch.setattr(ctx.exec, "run", run_with_boot_id)
    services = {s["id"]: s for s in await caps.DockerServiceCatalog(ctx).list_services()}
    assert services["h1:nodvard-deck-1"]["is_self"] is True
    assert services["h1:deploy-nodvard-deck-1"]["is_self"] is False
    assert services["h2:nodvard-deck-1"]["is_self"] is False


async def _setup_real_docker_host(running_app, db_session, test_settings, local_ssh_server, docker):  # noqa: ANN202
    """Echte Kette: echte App (running_app), echter SSH-Server mit Fake-`docker`
    (conftest.py `_fake_docker`), echtes Docker-Modul."""
    from httpx import AsyncClient

    from nodvard_deck.services import hosts as hosts_service

    http_base, _ = running_app
    host_addr, port, username, password, _ = local_ssh_server
    host = await hosts_service.create_host(db_session, name="pi-host", address=host_addr, tags=["docker"])
    await hosts_service.add_credential(
        db_session, test_settings, host_id=host.id, kind="ssh_password",
        username=username, port=port, secret_value=password,
    )
    await db_session.commit()

    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    async with AsyncClient(base_url=http_base) as ac:
        token = await _bootstrap_owner(ac)
        enabled = await enable_module(ac, "/api/v1/extensions/docker/enable", headers=_auth_header(token))
        assert enabled.status_code == 200, enabled.text
    return http_base, token, host, docker


@pytest.mark.asyncio
async def test_start_goes_through_the_gate_and_really_reaches_docker(
    running_app, db_session, test_settings, local_ssh_server, fake_docker
):
    from httpx import AsyncClient

    http_base, token, host, docker = await _setup_real_docker_host(
        running_app, db_session, test_settings, local_ssh_server, fake_docker
    )
    async with AsyncClient(base_url=http_base, timeout=30) as ac:
        listing = (await ac.get("/api/v1/ext/docker/widgets/matrix", headers=_auth_header(token))).json()["data"]
        idle = next(s for s in listing if s["name"] == "idle")
        assert (idle["host_id"], idle["container"], idle["state"]) == (host.id, "idle", "exited")

        proposed = await ac.post(
            f"/api/v1/hosts/{host.id}/actions/container.start",
            json={"payload": {"container": "idle"}, "reason": "Über die Docker-Seite ausgelöst."},
            headers=_auth_header(token),
        )
        assert proposed.status_code == 202, proposed.text
        body = proposed.json()
        assert body["status"] == "proposed"
        assert docker["containers"]["idle"] == "exited", "vor der Freigabe darf nichts passieren"

        approved = await ac.post(f"/api/v1/actions/{body['id']}/approve", headers=_auth_header(token))
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "succeeded"

    assert docker["containers"]["idle"] == "running"
    assert "docker start idle" in docker["calls"]


@pytest.mark.asyncio
async def test_portainer_parts_details_storage_and_cleanup_through_the_gate(
    running_app, db_session, test_settings, local_ssh_server, fake_docker
):
    """Details (ohne Env-Werte), Speicher mit freigebbarem Anteil,
    Aufräumen nur nach Freigabe -- und alles nur für Hosts mit dem Docker-Tag."""
    from httpx import AsyncClient

    from nodvard_deck.services import hosts as hosts_service

    http_base, token, host, docker = await _setup_real_docker_host(
        running_app, db_session, test_settings, local_ssh_server, fake_docker
    )
    no_docker = await hosts_service.create_host(db_session, name="proxmox-knoten", address="10.9.9.9")
    await db_session.commit()
    async with AsyncClient(base_url=http_base, timeout=30) as ac:
        auth = _auth_header(token)
        details = await ac.get(f"/api/v1/ext/docker/containers/{host.id}/web/inspect", headers=auth)
        assert details.status_code == 200, details.text
        body = details.json()
        assert "GEHEIM" not in details.text
        assert body["env_keys"] == ["API_TOKEN", "TZ"]
        assert body["ports"] == [{"container": "80/tcp", "published": ["8080"]}]
        assert (await ac.get(f"/api/v1/ext/docker/containers/{host.id}/fehlt/inspect", headers=auth)).status_code == 502
        assert (await ac.get(f"/api/v1/ext/docker/containers/{host.id}/x;rm/inspect", headers=auth)).status_code == 400

        storage = (await ac.get(f"/api/v1/ext/docker/hosts/{host.id}/docker", headers=auth)).json()
        cache = next(d for d in storage["disk"] if d["type"] == "Build Cache")
        assert cache["reclaimable"] == 9_113_000_000
        assert [i["in_use"] for i in storage["images"]] == [False, True]

        # Kein Docker-Tag -> weder Endpunkt noch Aktion.
        assert (await ac.get(f"/api/v1/ext/docker/hosts/{no_docker.id}/docker", headers=auth)).status_code == 404
        offered = {a["action_type"] for a in (await ac.get(f"/api/v1/hosts/{no_docker.id}/actions", headers=auth)).json()}
        assert not offered & {"container.restart", "docker.prune_build_cache"}
        refused = await ac.post(
            f"/api/v1/hosts/{no_docker.id}/actions/docker.prune_build_cache",
            json={"payload": {}, "reason": "Test"}, headers=auth,
        )
        assert refused.status_code == 404

        proposed = await ac.post(
            f"/api/v1/hosts/{host.id}/actions/docker.prune_build_cache",
            json={"payload": {}, "reason": "Test"}, headers=auth,
        )
        assert proposed.status_code == 202, proposed.text
        assert proposed.json()["risk"] == "medium"
        assert "docker builder prune -f" not in docker["calls"], "vor der Freigabe darf nichts passieren"
        approved = (await ac.post(f"/api/v1/actions/{proposed.json()['id']}/approve", headers=auth)).json()
        assert approved["status"] == "succeeded", approved
        assert approved["result"]["output"] == "Freigegeben: 9.113GB"
    assert "docker builder prune -f" in docker["calls"]


@pytest.mark.asyncio
async def test_live_logs_stream_and_the_remote_process_ends_when_the_browser_leaves(
    running_app, db_session, test_settings, local_ssh_server, fake_docker
):
    import asyncio

    from httpx import AsyncClient

    http_base, token, host, docker = await _setup_real_docker_host(
        running_app, db_session, test_settings, local_ssh_server, fake_docker
    )
    async with AsyncClient(base_url=http_base, timeout=30) as ac:
        async with ac.stream(
            "GET", f"/api/v1/ext/docker/containers/{host.id}/web/logs?tail=50",
            headers=_auth_header(token),
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/plain")
            assert resp.headers["cache-control"] == "no-store"
            assert resp.headers["x-accel-buffering"] == "no"
            received = b""
            async for chunk in resp.aiter_bytes():
                received += chunk
                if b"bereit" in received:
                    break
        # Zeilenenden normalisiert (PTY liefert CR LF).
        assert b"\r" not in received
        assert b"web gestartet\n" in received

    assert "docker logs --tail 50 --timestamps --follow web" in docker["calls"]
    for _ in range(100):
        if docker["log_streams"] and docker["log_streams"][0]["closed"]:
            break
        await asyncio.sleep(0.05)
    assert docker["log_streams"][0]["closed"], "entferntes docker logs -f muss enden, wenn niemand mehr zusieht"


@pytest.mark.asyncio
async def test_logs_reject_bad_names_and_require_login(
    running_app, db_session, test_settings, local_ssh_server, fake_docker
):
    from httpx import AsyncClient

    http_base, token, host, docker = await _setup_real_docker_host(
        running_app, db_session, test_settings, local_ssh_server, fake_docker
    )
    async with AsyncClient(base_url=http_base, timeout=30) as ac:
        bad = await ac.get(
            f"/api/v1/ext/docker/containers/{host.id}/a%3Brm%20-rf/logs", headers=_auth_header(token)
        )
        anonymous = await ac.get(f"/api/v1/ext/docker/containers/{host.id}/web/logs")
    assert bad.status_code == 400
    assert anonymous.status_code == 401
    assert not any(c.startswith("docker logs") for c in docker["calls"])


@pytest.mark.asyncio
async def test_logs_since_a_time_and_only_on_docker_hosts(
    running_app, db_session, test_settings, local_ssh_server, fake_docker
):
    from httpx import AsyncClient

    from nodvard_deck.services import hosts as hosts_service

    http_base, token, host, docker = await _setup_real_docker_host(
        running_app, db_session, test_settings, local_ssh_server, fake_docker
    )
    no_docker = await hosts_service.create_host(db_session, name="proxmox-knoten", address="10.9.9.9")
    await db_session.commit()
    async with AsyncClient(base_url=http_base, timeout=30) as ac:
        auth = _auth_header(token)
        base = f"/api/v1/ext/docker/containers/{host.id}/web/logs"
        recent = await ac.get(f"{base}?tail=5000&follow=false&since=24h", headers=auth)
        assert recent.status_code == 200, recent.text
        assert recent.headers["cache-control"] == "no-store"
        assert "web bereit" in recent.text
        for bad in ("1d", "10m%3Bid", "0m", "10m%0A"):
            assert (await ac.get(f"{base}?since={bad}", headers=auth)).status_code == 400, bad
        assert (await ac.get(f"/api/v1/ext/docker/containers/{no_docker.id}/web/logs", headers=auth)).status_code == 404
    assert [c for c in docker["calls"] if c.startswith("docker logs")] == ["docker logs --tail 5000 --timestamps --since 24h web"]


# ---------------------------------------------------------------------------
# CPU/RAM je Container + Image (Portainer-Ersatz)
# ---------------------------------------------------------------------------


def test_parse_stats_line_reads_cpu_and_memory():
    from nodvard_deck_ext_docker.capabilities import parse_stats_line

    name, values = parse_stats_line("pihole|0.47%|45.3MiB / 3.7GiB|1.19%")
    assert name == "pihole"
    assert values["cpu_percent"] == 0.47
    assert values["mem_used"] == int(45.3 * 2**20)
    assert values["mem_limit"] == int(3.7 * 2**30)


def test_memory_is_unknown_not_zero_when_the_host_does_not_account_it():
    """Live auf einem Raspberry Pi: "0B / 0B" -- der Kernel zählt dort keinen Speicher je
    cgroup. Das ist UNBEKANNT, nicht "0 B belegt"."""
    from nodvard_deck_ext_docker.capabilities import parse_stats_line

    _name, values = parse_stats_line("deploy-lattice-1|0.29%|0B / 0B|0.00%")
    assert values == {"cpu_percent": 0.29, "mem_used": None, "mem_limit": None}
    assert parse_stats_line("") is None
    assert parse_stats_line("kaputt") is None


def test_a_stats_line_without_a_name_is_skipped():
    from nodvard_deck_ext_docker.capabilities import parse_stats_line

    assert parse_stats_line(" |0.29%|1MiB / 2MiB|0.00%") is None


@pytest.mark.asyncio
async def test_listing_carries_the_image():
    host = _FakeHost("h1", "pi-host", "10.0.0.5")
    ctx = _FakeCtx(settings={}, hosts=[host], outputs={"h1": _FakeExecResult(0, _ps_line("pihole", "running", "Up", image="pihole/pihole:latest"))})
    services = await _catalog(ctx).list_services()
    assert services[0]["image"] == "pihole/pihole:latest"


@pytest.mark.asyncio
async def test_stats_endpoint_over_real_ssh(running_app, db_session, test_settings, local_ssh_server, fake_docker):
    from httpx import AsyncClient

    http_base, token, host, docker = await _setup_real_docker_host(
        running_app, db_session, test_settings, local_ssh_server, fake_docker
    )
    async with AsyncClient(base_url=http_base, timeout=30) as ac:
        r = await ac.get("/api/v1/ext/docker/stats", headers=_auth_header(token))
        anonymous = await ac.get("/api/v1/ext/docker/stats")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    # Nur der laufende Container ("web"), nicht der gestoppte ("idle").
    assert set(data) == {f"{host.id}:web"}
    assert data[f"{host.id}:web"]["cpu_percent"] == 1.5
    assert anonymous.status_code == 401


@pytest.mark.asyncio
async def test_compose_project_is_listed_and_old_format_still_parses():
    import nodvard_deck_ext_docker.capabilities as caps

    ctx = _FakeCtx(
        settings={}, hosts=[_FakeHost("h1", "docker", "10.0.0.5")],
        outputs={"h1": _FakeExecResult(0, chr(10).join([
            _ps_line("nextcloud-app", "running", "Up", ports="0.0.0.0:8080->80/tcp", project="nextcloud"),
            _ps_line("solo", "running", "Up", project=""),
            _ps_line("alt", "running", "Up", ports="0.0.0.0:9000->9000/tcp"),
        ]))},
    )
    services = {s["name"]: s for s in await caps.DockerServiceCatalog(ctx).list_services()}
    assert services["nextcloud-app"]["compose_project"] == "nextcloud"
    assert services["nextcloud-app"]["url"] == "http://10.0.0.5:8080"
    assert services["solo"]["compose_project"] is None
    assert (services["alt"]["compose_project"], services["alt"]["url"]) == (None, "http://10.0.0.5:9000")


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["uptime-kuma", "deploy"])
async def test_stack_restart_runs_compose_without_a_file(project):
    import nodvard_deck_ext_docker.capabilities as caps
    from nodvard_sdk import ActionRequest, Actor

    exec_handle = _RecordingExec()
    req = ActionRequest(action_type="docker.stack_restart", payload={"project": project}, host_ref="h1",
                        proposed_by=Actor.user("u1", "owner1"), reason="Test")
    result = await caps.DockerMaintenanceExecutor(_ExecutorCtx(exec_handle)).execute(req)
    assert result.success is True and result.output.startswith(f"Stack '{project}' neu gestartet.")
    assert exec_handle.commands[1:] == [f"docker compose -p {project} restart"]
    assert exec_handle.commands[0].startswith("docker ps -q --no-trunc --filter")


@pytest.mark.asyncio
async def test_maintenance_refuses_unknown_actions_and_hosts_before_any_command():
    import nodvard_deck_ext_docker.capabilities as caps
    from nodvard_sdk import ActionRequest, Actor

    def req(action_type, host_ref="h1", payload=None):
        return ActionRequest(action_type=action_type, payload=payload or {}, host_ref=host_ref,
                             proposed_by=Actor.user("u1", "owner1"), reason="Test")

    exec_handle = _RecordingExec()
    executor = caps.DockerMaintenanceExecutor(_ExecutorCtx(exec_handle))
    assert (await executor.execute(req("docker.unbekannt"))).error == "Unbekannte Aktion 'docker.unbekannt'."
    assert (await executor.execute(req("docker.prune_images", host_ref=None))).error == "Aktion ohne Host-Referenz."
    assert (await executor.execute(req("docker.prune_images", host_ref="weg"))).error == "Host 'weg' nicht gefunden."
    assert (await executor.execute(req("docker.stack_restart", "weg", {"project": "shop"}))).error == "Host nicht gefunden."
    assert exec_handle.commands == []
    assert (await executor.dry_run(req("docker.prune_build_cache"))).summary == "Würde ausführen: docker builder prune -f"


@pytest.mark.asyncio
async def test_container_actions_refuse_unknown_actions_and_hosts_before_any_command():
    from nodvard_deck_ext_docker.capabilities import DockerContainerExecutor
    from nodvard_sdk import ActionRequest, Actor

    def req(action_type, host_ref="h1"):
        return ActionRequest(action_type=action_type, payload={"container": "web"}, host_ref=host_ref,
                             proposed_by=Actor.user("u1", "owner1"), reason="Test")

    exec_handle = _RecordingExec()
    executor = DockerContainerExecutor(_ExecutorCtx(exec_handle))
    assert (await executor.execute(req("container.pause"))).error == "Unbekannte Aktion 'container.pause'."
    assert (await executor.execute(req("container.start", None))).error == "Aktion ohne Host-Referenz."
    assert (await executor.execute(req("container.start", "weg"))).error == "Host 'weg' nicht gefunden."
    assert exec_handle.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["x; rm -rf /", "Gross", "", "-a", "a" * 70, "web\n", "web\nrm -rf /"])
async def test_stack_restart_rejects_names_outside_composes_rule(project):
    import nodvard_deck_ext_docker.capabilities as caps
    from nodvard_sdk import ActionRequest, Actor

    exec_handle = _RecordingExec()
    req = ActionRequest(action_type="docker.stack_restart", payload={"project": project}, host_ref="h1",
                        proposed_by=Actor.user("u1", "owner1"), reason="Test")
    result = await caps.DockerMaintenanceExecutor(_ExecutorCtx(exec_handle)).execute(req)
    assert result.success is False and exec_handle.commands == []



def test_name_rules_do_not_accept_a_trailing_newline():
    import nodvard_deck_ext_docker.capabilities as caps

    assert caps.CONTAINER_NAME_RE.match("web") and caps.COMPOSE_PROJECT_RE.match("web")
    for bad in ("web\n", "web\r\n", "web\nx"):
        assert caps.CONTAINER_NAME_RE.match(bad) is None
        assert caps.COMPOSE_PROJECT_RE.match(bad) is None
    # Das JSON-Schema an die Seite bleibt in ECMA-Syntax (kein `\\Z`).
    for spec in caps.container_action_specs():
        assert "\\Z" not in str(spec.params_schema)


@pytest.mark.asyncio
async def test_stack_restart_waits_its_turn_at_the_stack():
    import nodvard_deck_ext_docker.capabilities as caps
    from nodvard_deck_ext_docker.locks import StackLocks
    from nodvard_sdk import ActionRequest, Actor

    exec_handle = _RecordingExec()
    locks = StackLocks()
    req = ActionRequest(action_type="docker.stack_restart", payload={"project": "shop"}, host_ref="h1",
                        proposed_by=Actor.user("u1", "owner1"), reason="Test")
    executor = caps.DockerMaintenanceExecutor(_ExecutorCtx(exec_handle), locks)
    with locks.hold("h1", "shop", "Update") as busy:
        assert busy is None
        refused = await executor.execute(req)
    assert refused.success is False and refused.error == "An diesem Stack läuft gerade schon etwas (Update). Versuch es danach noch einmal."
    assert exec_handle.commands == []
    seen: list[str | None] = []
    real_run = exec_handle.run

    async def watching(host, command, **kwargs):
        seen.append(locks.held("h1", "shop"))
        return await real_run(host, command, **kwargs)

    exec_handle.run = watching
    assert (await executor.execute(req)).success is True
    assert set(seen) == {"Neustart"} and locks.held("h1", "shop") is None


@pytest.mark.asyncio
async def test_stack_restart_quotes_the_project_in_the_command():
    import nodvard_deck_ext_docker.capabilities as caps
    from nodvard_sdk import ActionRequest, Actor

    exec_handle = _RecordingExec()
    # Die Regel lässt nichts Sonderbares durch -- der Befehl ist trotzdem gequotet (zweite Sicherung).
    project = "deploy"
    req = ActionRequest(action_type="docker.stack_restart", payload={"project": project}, host_ref="h1",
                        proposed_by=Actor.user("u1", "owner1"), reason="Test")
    await caps.DockerMaintenanceExecutor(_ExecutorCtx(exec_handle)).execute(req)
    import shlex

    assert shlex.split(exec_handle.commands[1]) == ["docker", "compose", "-p", "deploy", "restart"]
    assert shlex.split(exec_handle.commands[0]) == [
        "docker", "ps", "-q", "--no-trunc", "--filter", "label=com.docker.compose.project=deploy",
        "--filter", "label=com.docker.compose.oneoff=False",
    ]


# ---------------------------------------------------------------------------
# Image-Updates prüfen (Teil C) -- über die echte Kette, nur lesend
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_image_update_check_goes_over_ssh_reads_only_and_follows_the_permissions(
    running_app, db_session, test_settings, local_ssh_server, fake_docker
):
    import asyncio

    from httpx import AsyncClient

    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service, hosts as hosts_service

    http_base, token, host, docker = await _setup_real_docker_host(
        running_app, db_session, test_settings, local_ssh_server, fake_docker
    )
    no_docker = await hosts_service.create_host(db_session, name="proxmox-knoten", address="10.9.9.9")
    roles = await auth_service.ensure_builtin_roles(db_session)
    viewer = User(username="viewer1", password_hash=security.hash_password("whatever123"), is_active=True)
    viewer.roles.append(roles["viewer"])
    db_session.add(viewer)
    await db_session.commit()
    docker["remote_digest"] = "sha256:" + "b" * 64  # die Registry hat etwas Neueres

    base = "/api/v1/ext/docker/image-updates"
    async with AsyncClient(base_url=http_base, timeout=30) as ac:
        auth = _auth_header(token)

        async def check(force: bool = False) -> dict:
            started = await ac.post(f"{base}/check", params={"force": force}, headers=auth)
            assert started.status_code == 202, started.text
            assert started.json()["hosts"][host.id]["checking"] is True
            for _ in range(200):
                snap = (await ac.get(base, headers=auth)).json()
                if not snap["hosts"][host.id]["checking"]:
                    return snap
                await asyncio.sleep(0.05)
            raise AssertionError("Pruefung wurde nicht fertig")

        assert (await ac.get(base, headers=auth)).json() == {"data": {}, "hosts": {}, "cache_ttl_s": 21600, "applying": {}, "applied": {}}
        snap = await check()
        assert snap["hosts"][host.id]["error"] is None
        assert list(snap["data"]) == [f"{host.id}:web"], "nur laufende Container, 'idle' ist gestoppt"
        web = snap["data"][f"{host.id}:web"]
        assert (web["status"], web["image"], web["remote_digest"]) == ("update", "nginx:1.27", "sha256:" + "b" * 64)

        # Update eingespielt (lokal jetzt dieselbe Prüfsumme wie die Registry) -> "aktuell".
        docker["local_digest"] = docker["remote_digest"]
        assert (await check())["data"][f"{host.id}:web"]["status"] == "current"

        # Nur Docker-Hosts; Betrachter dürfen den Stand lesen, aber nichts anstoßen.
        assert (await ac.post(f"{base}/check", params={"host_id": no_docker.id}, headers=auth)).status_code == 404
        assert (await ac.post(f"{base}/check", params={"host_id": "gibt-es-nicht"}, headers=auth)).status_code == 404
        login = await ac.post("/api/v1/auth/login", json={"username": "viewer1", "password": "whatever123"})
        viewer_auth = _auth_header(login.json()["access_token"])
        assert (await ac.get(base, headers=viewer_auth)).status_code == 200
        assert (await ac.post(f"{base}/check", headers=viewer_auth)).status_code == 403
        assert (await ac.get(base)).status_code == 401
        assert (await ac.post(f"{base}/check")).status_code == 401

    # Nichts davon hat etwas verändert: nur lesende docker-Befehle.
    image_calls = [c for c in docker["calls"] if "inspect" in c or c.startswith(("docker ps -q", "docker buildx"))]
    assert image_calls and all(c.startswith(("docker ps -q", "docker container inspect", "docker image inspect", "docker buildx imagetools inspect")) for c in image_calls)
    assert not any(word in c for c in docker["calls"] for word in ("pull", " rm ", "docker start", "docker stop", "docker restart", "docker run"))
    assert docker["containers"] == {"web": "running", "idle": "exited"}


@pytest.mark.asyncio
async def test_image_update_plan_route_follows_the_permissions_and_checks_its_input(
    running_app, db_session, test_settings, local_ssh_server, fake_docker
):
    from httpx import AsyncClient

    from nodvard_deck.core import security
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service, hosts as hosts_service

    http_base, token, host, docker = await _setup_real_docker_host(
        running_app, db_session, test_settings, local_ssh_server, fake_docker
    )
    no_docker = await hosts_service.create_host(db_session, name="proxmox-knoten", address="10.9.9.9")
    roles = await auth_service.ensure_builtin_roles(db_session)
    viewer = User(username="viewer1", password_hash=security.hash_password("whatever123"), is_active=True)
    viewer.roles.append(roles["viewer"])
    db_session.add(viewer)
    await db_session.commit()

    async with AsyncClient(base_url=http_base, timeout=30) as ac:
        auth = _auth_header(token)

        def url(host_id: str, name: str) -> str:
            return f"/api/v1/ext/docker/containers/{host_id}/{name}/image-update/plan"

        # Ein Container, den es nicht gibt (oder den die Prüfung nicht als "Update" kennt): 200 mit Grund, nichts wird verändert.
        unknown = await ac.get(url(host.id, "web"), headers=auth)
        assert unknown.status_code == 200, unknown.text
        assert unknown.json()["ok"] is False and unknown.json()["reason"]
        assert (await ac.get(url(no_docker.id, "web"), headers=auth)).status_code == 404
        assert (await ac.get(url("gibt-es-nicht", "web"), headers=auth)).status_code == 404
        for bad in ("x;rm", "web%0A", "-f", "a b"):
            assert (await ac.get(url(host.id, bad), headers=auth)).status_code == 400, bad
        login = await ac.post("/api/v1/auth/login", json={"username": "viewer1", "password": "whatever123"})
        assert (await ac.get(url(host.id, "web"), headers=_auth_header(login.json()["access_token"]))).status_code == 403
        assert (await ac.get(url(host.id, "web"))).status_code == 401

    assert not any(word in c for c in docker["calls"] for word in (" pull", " up ", " rm ", "docker start", "docker stop", "docker restart", "docker run"))


@pytest.mark.asyncio
async def test_image_update_goes_through_the_gate_and_never_through_the_host_page(
    running_app, db_session, test_settings, local_ssh_server, fake_docker
):
    """Die Aktion `container.image_update` ist nur über die Route der Extension zu haben: sie
    braucht `hosts.execute`, prüft den Namen und die Übersicht (`plan_id`), legt ihren Vorschlag
    im Gate an (Begründung mit den Fakten, Befehl im Payload) und läuft erst nach der Freigabe.
    Auf der Server-Seite (`/hosts/{id}/actions`) taucht sie nicht auf."""
    from httpx import AsyncClient
    from nodvard_deck_ext_docker import applier as ap

    from nodvard_deck.core import security
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import User
    from nodvard_deck.services import auth as auth_service, hosts as hosts_service

    http_base, token, host, docker = await _setup_real_docker_host(
        running_app, db_session, test_settings, local_ssh_server, fake_docker
    )
    no_docker = await hosts_service.create_host(db_session, name="proxmox-knoten", address="10.9.9.9")
    roles = await auth_service.ensure_builtin_roles(db_session)
    viewer = User(username="viewer1", password_hash=security.hash_password("whatever123"), is_active=True)
    viewer.roles.append(roles["viewer"])
    db_session.add(viewer)
    await db_session.commit()

    loaded = get_extension_runtime().loaded["docker"]
    applier = loaded.instance._applier
    plan = _plan(host.id)

    async def canned(_host, container):  # noqa: ANN001, ANN202 - die Übersicht selbst ist in test_ext_docker_apply.py geprüft
        return plan if container == "web" else ap.NotUpdatable("gone", "Container nicht gefunden.")

    applier.plan = canned
    base = f"/api/v1/ext/docker/containers/{host.id}"
    async with AsyncClient(base_url=http_base, timeout=60) as ac:
        auth = _auth_header(token)
        body = {"plan_id": plan.plan_id}

        # Rechte, Eingaben, Host.
        login = await ac.post("/api/v1/auth/login", json={"username": "viewer1", "password": "whatever123"})
        assert (await ac.post(f"{base}/web/image-update", json=body, headers=_auth_header(login.json()["access_token"]))).status_code == 403
        assert (await ac.post(f"{base}/web/image-update", json=body)).status_code == 401
        assert (await ac.post(f"/api/v1/ext/docker/containers/{no_docker.id}/web/image-update", json=body, headers=auth)).status_code == 404
        for bad in ("x;rm", "web%0A", "-f"):
            assert (await ac.post(f"{base}/{bad}/image-update", json=body, headers=auth)).status_code == 400, bad
        assert (await ac.post(f"{base}/web/image-update", json={"plan_id": "zu kurz"}, headers=auth)).status_code == 422
        assert (await ac.post(f"{base}/web/image-update", json={}, headers=auth)).status_code == 422
        assert (await ac.post(f"{base}/anderer/image-update", json=body, headers=auth)).status_code == 409
        stale = await ac.post(f"{base}/web/image-update", json={"plan_id": "0" * 16}, headers=auth)
        assert stale.status_code == 409 and "neu laden" in stale.json()["detail"]

        # Nie über die Server-Seite.
        listed = await ac.get(f"/api/v1/hosts/{host.id}/actions", headers=auth)
        assert "container.image_update" not in {a["action_type"] for a in listed.json()}
        direct = await ac.post(
            f"/api/v1/hosts/{host.id}/actions/container.image_update", json={"payload": {"container": "web"}, "reason": "Test"}, headers=auth,
        )
        assert direct.status_code in (404, 400, 403, 422), direct.text

        # Vorschlag: nichts läuft vor der Freigabe.
        proposed = await ac.post(f"{base}/web/image-update", json=body, headers=auth)
        assert proposed.status_code == 202, proposed.text
        answer = proposed.json()
        assert (answer["status"], answer["risk"]) == ("proposed", "medium")
        action = (await ac.get(f"/api/v1/actions/{answer['action_id']}", headers=auth)).json()
        assert action["action_type"] == "container.image_update" and action["payload"]["command"] == plan.command
        assert action["payload"]["old_image_id"] == plan.target.image_id and action["host_id"] == host.id
        assert "„web“ auf pi-host" in action["reason"] and "nginx:1.27" in action["reason"] and "„webstack“/„web“" in action["reason"]
        assert action["correlation_id"].startswith("imgupd_")
        assert not any("compose" in c or "@@launch" in c for c in docker["calls"]), "vor der Freigabe darf nichts laufen"

        # Freigabe: der Executor baut den Befehl neu, prüft ihn und startet den Lauf -- hier über den
        # echten SSH-Kanal. Der Test-Server kennt den entkoppelten Start nicht und meldet nur `ran:...`;
        # das muss als "nicht gestartet" enden, nicht als Erfolg und nicht als Absturz.
        approved = await ac.post(f"/api/v1/actions/{answer['action_id']}/approve", headers=auth)
        assert approved.status_code == 200, approved.text
        done = approved.json()
        assert done["status"] == "failed", done
        assert done["result"]["error"].startswith("Update-Lauf konnte nicht gestartet werden"), done["result"]

    assert applier.snapshot()["applying"] == {} and applier._busy == {}


@pytest.mark.asyncio
async def test_image_update_settings_are_declared_and_the_job_follows_them(client, db_session, test_settings):
    """Tagesjob: standardmäßig aus, `enabled` + Zeitplan folgen den Einstellungen."""
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_deck.models import Job

    from sqlalchemy import select

    token = await _bootstrap_owner(client)
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/docker/enable", headers=_auth_header(token))).status_code == 200

    async def job() -> Job:
        db_session.expire_all()
        return (await db_session.execute(select(Job).where(Job.ext_id == "docker", Job.ext_job_key == "image-updates"))).scalar_one()

    row = await job()
    assert (row.enabled, row.schedule, row.name) == (False, "0 0 31 2 *", "Image-Updates prüfen")

    ctx = get_extension_runtime().loaded["docker"].ctx
    await ctx.settings.set({"image_updates_enabled": True, "image_updates_cron": "15 5 * * *"})
    row = await job()
    assert (row.enabled, row.schedule) == (True, "15 5 * * *")

    await ctx.settings.set({"image_updates_enabled": False})
    assert (await job()).enabled is False


# ---------------------------------------------------------------------------
# Fehlerwege der Routen (502 mit Grund statt 500) und Grenzen der Kachel-Adressen
# ---------------------------------------------------------------------------


def _docker_module():
    from nodvard_deck.ext.runtime import get_extension_runtime

    return get_extension_runtime().loaded["docker"]


def _plan(host_id: str, *, affected=("web",), warnings=()):
    from nodvard_deck_ext_docker import applier as ap
    from nodvard_deck_ext_docker import image_apply as ia
    from nodvard_sdk.types import Risk

    target = ia.ComposeTarget(
        container="web", container_id="a" * 64, image="nginx:1.27", image_id="sha256:" + "c" * 64, project="webstack", service="web",
        working_dir="/opt/web", config_files=("/opt/web/docker-compose.yml",), env_files=(), config_hash=None,
    )
    command = ia.display_command(target)
    remote = "sha256:" + "b" * 64
    return ap.Plan(
        target=target, host_id=host_id, host_name="pi-host", affected=affected, stopped=(), command=command,
        rollback_ref=ia.rollback_ref("web"), rollback=ia.rollback_commands(target, ia.rollback_ref("web")), risk=Risk.MEDIUM,
        warnings=warnings, remote_digest=remote, registry_at=None, stale=False,
        plan_id=ia.plan_id(command, target.image_id, remote),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [OSError("Verbindung abgelehnt"), TimeoutError(), RuntimeError("vertraulich-f /srv/private/docker")],
)
@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [("GET", "image-update/plan", None), ("POST", "image-update", {"plan_id": "0" * 16})],
)
async def test_image_update_routes_say_502_when_the_plan_cannot_be_made(client, docker_on, monkeypatch, method, suffix, body, error, caplog):
    async def plan(host, container):
        raise error

    monkeypatch.setattr(_docker_module().instance._applier, "plan", plan)

    answer = await client.request(
        method, f"/api/v1/ext/docker/containers/{docker_on.host}/web/{suffix}", json=body, headers=docker_on.owner,
    )

    assert answer.status_code == 502
    assert re.fullmatch(r"Host nicht erreichbar\. Fehlerkennung: [0-9a-f]{32}\.", answer.json()["detail"])
    assert "vertraulich-f" not in answer.text + caplog.text
    assert "/srv/private" not in answer.text


@pytest.mark.asyncio
async def test_image_update_plan_route_answers_with_the_plan(client, docker_on, monkeypatch):
    plan = _plan(docker_on.host, affected=("web", "worker"), warnings=("Der Container wird kurz neu gestartet.",))
    asked = []

    async def canned(host, container):
        asked.append((host.id, container))
        return plan

    monkeypatch.setattr(_docker_module().instance._applier, "plan", canned)

    answer = await client.get(f"/api/v1/ext/docker/containers/{docker_on.host}/web/image-update/plan", headers=docker_on.owner)

    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body == json.loads(json.dumps(plan.as_response()))
    assert (body["ok"], body["plan_id"], body["affected"], body["risk"], body["command"]) == (
        True, plan.plan_id, ["web", "worker"], "medium", plan.command,
    )
    assert asked == [(docker_on.host, "web")]


@pytest.mark.asyncio
@pytest.mark.parametrize("stdout", [
    "", "kein json", "[]", "null", "{}", '{"0": {}}', "[1]", '["text"]', '[{"State": "kaputt"}]',
    '[{"NetworkSettings": {"Ports": {"80/tcp": ["kaputt"]}}}]', '[{"Mounts": ["kaputt"]}]',
])
async def test_inspect_route_says_502_when_the_answer_is_no_inspect_list(client, docker_on, monkeypatch, caplog, stdout):
    from nodvard_deck_ext_docker import commands

    sent = []

    async def run(host, command, timeout_s=60):
        sent.append(command)
        return fakes.result(stdout)

    monkeypatch.setattr(docker_on.handle, "run", run)

    with caplog.at_level("WARNING", logger="nodvard_deck.ext.docker"):
        answer = await client.get(f"/api/v1/ext/docker/containers/{docker_on.host}/web/inspect", headers=docker_on.owner)

    assert (answer.status_code, answer.json()["detail"]) == (502, "Unerwartete Antwort von docker inspect.")
    assert sent == [commands.inspect_container("web")]
    (record,) = [r for r in caplog.records if "docker_inspect_unreadable" in r.getMessage()]
    assert f"host={docker_on.host} container=web" in record.getMessage() and record.exc_info is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stderr", ["Cannot connect to the Docker daemon\n", "", "vertraulich-g /run/docker.sock"],
)
async def test_storage_route_says_502_when_docker_system_df_fails(client, docker_on, monkeypatch, stderr, caplog):
    from nodvard_deck_ext_docker import commands

    async def run(host, command, timeout_s=60):
        return fakes.result("", stderr, 1) if command == commands.system_df() else fakes.result("")

    monkeypatch.setattr(docker_on.handle, "run", run)

    answer = await client.get(f"/api/v1/ext/docker/hosts/{docker_on.host}/docker", headers=docker_on.owner)

    assert answer.status_code == 502
    assert re.fullmatch(r"Speicherbelegung konnte nicht geladen werden\. Fehlerkennung: [0-9a-f]{32}\.", answer.json()["detail"])
    assert "vertraulich-g" not in answer.text + caplog.text
    assert "/run/docker.sock" not in answer.text


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["inspect", "logs"])
async def test_container_diagnostics_hide_remote_errors(client, docker_on, monkeypatch, caplog, endpoint):
    from contextlib import asynccontextmanager

    failure = "vertraulich-docker /run/private/socket"

    async def run(*args, **kwargs):
        return fakes.result("", failure, 1)

    @asynccontextmanager
    async def stream(*args, **kwargs):
        raise RuntimeError(failure)
        yield

    monkeypatch.setattr(docker_on.handle, "run", run)
    monkeypatch.setattr(docker_on.handle, "stream", stream)
    response = await client.get(f"/api/v1/ext/docker/containers/{docker_on.host}/web/{endpoint}", headers=docker_on.owner)
    assert response.status_code == 502
    match = re.search(r"Fehlerkennung: ([0-9a-f]{32})\.", response.json()["detail"])
    assert match and match[1] in caplog.text
    assert "vertraulich-docker" not in response.text + caplog.text
    assert "/run/private" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("dangling_code", "expected"), [(0, ["368f633203d4", "f6ded99b9c2f"]), (1, ["f6ded99b9c2f"])])
async def test_storage_route_lists_dangling_images(client, docker_on, monkeypatch, dangling_code, expected):
    from nodvard_deck_ext_docker import commands

    df = '{"Type":"Images","TotalCount":"2","Active":"1","Size":"669MB","Reclaimable":"11.3MB (1%)"}\n'
    named = '{"ID":"f6ded99b9c2f","Repository":"app-a","Tag":"latest","Size":"658MB","Containers":"1"}\n'
    dangling = '{"ID":"368f633203d4","Repository":"<none>","Tag":"<none>","Size":"11.3MB","Containers":"0"}\n'
    answers = {
        commands.system_df(): fakes.result(df), commands.images(): fakes.result(named),
        commands.dangling_images(): fakes.result(dangling, "boom" if dangling_code else "", dangling_code),
    }

    async def run(host, command, timeout_s=60):
        return answers[command]

    monkeypatch.setattr(docker_on.handle, "run", run)

    answer = await client.get(f"/api/v1/ext/docker/hosts/{docker_on.host}/docker", headers=docker_on.owner)

    assert answer.status_code == 200, answer.text
    images = answer.json()["images"]
    assert [i["id"] for i in images] == expected
    assert [i["dangling"] for i in images] == [True, False][-len(expected):]


@pytest.mark.asyncio
async def test_storage_route_still_answers_when_only_the_image_list_fails(client, docker_on, monkeypatch):
    from nodvard_deck_ext_docker import commands

    df = '{"Type":"Images","TotalCount":"3","Active":"1","Size":"1.5GB","Reclaimable":"1GB (66%)"}\n'
    image = '{"ID":"sha256:0123456789abcdef","Repository":"nginx","Tag":"1.27","Size":"188MB","Containers":"1"}\n'

    async def run(host, command, timeout_s=60):
        return fakes.result(df) if command == commands.system_df() else fakes.result(image, "boom", 1)

    monkeypatch.setattr(docker_on.handle, "run", run)

    answer = await client.get(f"/api/v1/ext/docker/hosts/{docker_on.host}/docker", headers=docker_on.owner)

    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["images"] == []
    assert [(row["type"], row["total"], row["active"]) for row in body["disk"]] == [("Images", 3, 1)]


@pytest.mark.asyncio
async def test_logs_route_says_502_when_the_log_stream_cannot_be_opened(client, docker_on, monkeypatch, caplog):
    from contextlib import asynccontextmanager

    from nodvard_deck_ext_docker import commands

    opened = []

    @asynccontextmanager
    async def stream(host, command):
        opened.append(command)
        raise OSError("Verbindung abgelehnt")
        yield  # pragma: no cover

    monkeypatch.setattr(docker_on.handle, "stream", stream)

    answer = await client.get(f"/api/v1/ext/docker/containers/{docker_on.host}/web/logs?tail=20", headers=docker_on.owner)

    assert answer.status_code == 502
    match = re.fullmatch(r"Logs nicht abrufbar\. Fehlerkennung: ([0-9a-f]{32})\.", answer.json()["detail"])
    assert match and match[1] in caplog.text
    assert "Verbindung abgelehnt" not in answer.text + caplog.text
    assert opened == [commands.logs("web", 20, follow=True)]


@pytest.mark.asyncio
async def test_tile_urls_stop_at_the_limit_but_saved_ones_still_change(client, docker_on):
    from nodvard_deck_ext_docker.capabilities import MAX_URL_OVERRIDES

    ctx = _docker_module().ctx
    full = {f"{docker_on.host}:c{i}": f"http://192.0.2.10:{8000 + i}" for i in range(MAX_URL_OVERRIDES)}
    await ctx.settings.set({"url_overrides": full})
    base = f"/api/v1/ext/docker/containers/{docker_on.host}"

    refused = await client.put(f"{base}/neu/url", json={"url": "http://192.0.2.10:9000"}, headers=docker_on.owner)
    assert refused.status_code == 409, refused.text
    assert str(MAX_URL_OVERRIDES) in refused.json()["detail"]
    assert (await ctx.settings.get())["url_overrides"] == full

    changed = await client.put(f"{base}/c3/url", json={"url": "http://192.0.2.10:9003"}, headers=docker_on.owner)
    assert changed.status_code == 200, changed.text
    saved = (await ctx.settings.get())["url_overrides"]
    assert saved[f"{docker_on.host}:c3"] == "http://192.0.2.10:9003" and len(saved) == MAX_URL_OVERRIDES

    assert (await client.put(f"{base}/c4/url", json={"url": None}, headers=docker_on.owner)).status_code == 200
    freed = await client.put(f"{base}/neu/url", json={"url": "http://192.0.2.10:9000"}, headers=docker_on.owner)
    assert freed.status_code == 200, freed.text
    saved = (await ctx.settings.get())["url_overrides"]
    assert f"{docker_on.host}:neu" in saved and f"{docker_on.host}:c4" not in saved and len(saved) == MAX_URL_OVERRIDES


@pytest.mark.asyncio
async def test_tile_url_is_logged_with_the_origin_only(client, docker_on, monkeypatch):
    logged = []

    async def log(**entry):
        logged.append(entry)

    monkeypatch.setattr(_docker_module().ctx.audit, "log", log)

    answer = await client.put(
        f"/api/v1/ext/docker/containers/{docker_on.host}/pihole/url", json={"url": "http://192.0.2.10:8088/admin/?seite=2"},
        headers=docker_on.owner,
    )

    assert answer.status_code == 200, answer.text
    assert len(logged) == 1
    assert (logged[0]["action"], logged[0]["outcome"], logged[0]["target_id"]) == ("service_matrix.tile_url", "success", f"{docker_on.host}:pihole")
    assert logged[0]["detail"] == {"custom": True, "url": "http://192.0.2.10:8088"}


@pytest.mark.asyncio
async def test_tile_url_is_saved_even_when_the_log_entry_cannot_be_written(client, docker_on, monkeypatch):
    module = _docker_module()

    async def broken(**entry):
        raise RuntimeError("Protokoll nicht beschreibbar")

    monkeypatch.setattr(module.ctx.audit, "log", broken)
    url = "http://192.0.2.10:8088/admin/"

    answer = await client.put(f"/api/v1/ext/docker/containers/{docker_on.host}/pihole/url", json={"url": url}, headers=docker_on.owner)

    assert answer.status_code == 200, answer.text
    assert answer.json() == {"id": f"{docker_on.host}:pihole", "url": url}
    assert (await module.ctx.settings.get())["url_overrides"] == {f"{docker_on.host}:pihole": url}


@pytest.mark.asyncio
async def test_the_connection_test_of_the_module_passes(client, docker_on):
    answer = await client.post("/api/v1/extensions/docker/test", headers=docker_on.owner)

    assert answer.status_code == 200, answer.text
    assert answer.json()["ok"] is True
