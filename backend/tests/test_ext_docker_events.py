"""Docker-Ereignisse: feste Argumente, nur ausgewählte Felder, verständliche Fehler, nur mit `hosts.execute`."""

from __future__ import annotations

import json
import sys
from http import HTTPStatus
from types import SimpleNamespace

import pytest
from docker_stack_fakes import EXT_DIR, docker_on, result  # noqa: F401 - Fixtures

CID = "c" * 64


@pytest.fixture(autouse=True, scope="module")
def _ext_docker_on_path():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(EXT_DIR / "src"))
        yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_docker"):
            del sys.modules[name]


def _line(kind, action, when, actor_id=CID, nano=0, **attrs):
    return json.dumps({"Type": kind, "Action": action, "Actor": {"ID": actor_id, "Attributes": attrs}, "time": when,
                       **({"timeNano": when * 10**9 + nano} if isinstance(when, int) else {})})

def test_the_command_is_fixed():
    from nodvard_deck_ext_docker.events import cmd_events

    assert cmd_events(24) == ["docker", "events", "--since", "24h", "--until", "0s", "--format", "{{json .}}"]
    assert cmd_events(168)[3] == "168h"
    for hours in (0, 2, -1, 10_000):
        with pytest.raises(ValueError):
            cmd_events(hours)

def test_events_keep_only_what_the_page_shows():
    from nodvard_deck_ext_docker.events import parse_events

    secret = "x" * 8
    text = "\n".join([
        _line("container", "start", 100, name="web", image="nginx:1.27", **{"com.docker.compose.project": "shop", "traefik.auth": secret}),
        _line("container", "die", 110, name="web", image="nginx:1.27", exitCode="137"),
        _line("container", "kill", 105, name="web", signal="9"),
        _line("container", "health_status: unhealthy", 120, name="web"),
        _line("container", "exec_start: /bin/sh -c curl localhost", 121, name="web"),
        _line("container", "oom", 130, name="web"),
        _line("image", "pull", 90, actor_id="nginx:1.27", name="nginx"),
        _line("image", "delete", 91, actor_id="sha256:" + "e" * 64, name="sha256:" + "e" * 64),
        _line("volume", "create", 92, actor_id="a_rather_long_volume_name_data", driver="local"),
        _line("network", "connect", 95, actor_id="n" * 64, name="shop_default", container=CID, type="bridge"),
        _line("network", "connect", 96, actor_id="n" * 64, name="shop_default", container="d" * 64),
        _line("plugin", "enable", 80, name="x"),
        _line("container", "start", "gestern", name="web"),
        _line("container", "start", 98, name="böse\x1b[31m"),
        "kaputt", "[]", "",
    ])
    found = parse_events(text)
    events = found["events"]
    assert found["oldest"] == 80
    assert [e["time"] for e in events] == sorted([e["time"] for e in events], reverse=True)
    assert secret not in json.dumps(events) and "traefik" not in json.dumps(events) and "curl" not in json.dumps(events)
    by_action = {(e["type"], e["action"], e["time"]): e for e in events}
    assert by_action[("container", "start", 100)] == {"time": 100, "type": "container", "action": "start", "name": "web", "image": "nginx:1.27",
                                                     "stack": "shop"}
    assert by_action[("container", "die", 110)]["exit_code"] == 137
    assert by_action[("container", "kill", 105)]["signal"] == "9"
    assert by_action[("container", "health_status", 120)]["health"] == "unhealthy"
    assert ("container", "oom", 130) in by_action
    assert by_action[("image", "pull", 90)]["name"] == "nginx:1.27"
    assert by_action[("image", "delete", 91)]["name"] == "e" * 12
    assert by_action[("volume", "create", 92)]["name"] == "a_rather_long_volume_name_data"
    assert by_action[("network", "connect", 95)] == {"time": 95, "type": "network", "action": "connect", "name": "web", "network": "shop_default"}
    assert by_action[("network", "connect", 96)]["name"] == "d" * 12
    assert by_action[("container", "start", 98)]["name"] == CID[:12]
    assert not any(e["action"].startswith("exec") or e["type"] == "plugin" for e in events)
    assert len(events) == 11


def test_same_second_keeps_dockers_order_newest_first():
    from nodvard_deck_ext_docker.events import parse_events

    text = "\n".join([_line("container", "kill", 100, nano=1, name="web", signal="15"), _line("container", "die", 100, nano=2, name="web")])
    assert [e["action"] for e in parse_events(text)["events"]] == ["die", "kill"]
    assert parse_events("") == {"events": [], "oldest": None}

def test_the_list_is_capped():
    from nodvard_deck_ext_docker.events import MAX_EVENTS, parse_events

    events = parse_events("\n".join(_line("container", "start", n, name="web") for n in range(MAX_EVENTS + 5)))["events"]
    assert len(events) == MAX_EVENTS and events[0]["time"] == MAX_EVENTS + 4

class _Exec:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    async def run_argv(self, host, argv, *, stdin=None, timeout_s=60, log_command=None):
        self.calls.append((list(argv), timeout_s))
        if self.error:
            raise self.error
        return self.answer


@pytest.mark.asyncio
async def test_route_documents_errors(client, docker_on, monkeypatch):
    from nodvard_deck.main import app

    monkeypatch.setattr(app, "openapi_schema", None)
    answer = await client.get("/api/v1/system/openapi.json", headers=docker_on.owner)
    assert answer.status_code == 200
    paths = answer.json()["paths"]
    expected = {str(code): {"description": HTTPStatus(code).phrase, "content": {"application/json": {}}}
                for code in (422, 502)}
    for extension in ("docker", "service-matrix"):
        responses = paths[f"/api/v1/ext/{extension}/hosts/{{host_id}}/events"]["get"]["responses"]
        assert {code: responses.get(code) for code in expected} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("exec_", "error"), [
    (_Exec(error=TimeoutError()), "Docker hat nach 30 Sekunden nicht geantwortet."),
    (_Exec(error=ConnectionResetError("weg")), "Server nicht erreichbar: weg"),
    (_Exec(answer=result(stderr="permission denied while trying to connect to the Docker daemon socket\n", code=1)),
     "Docker läuft auf dem Server nicht, oder der Zugang darf Docker nicht benutzen (Gruppe docker)."),
    (_Exec(answer=result(stderr="Error response from daemon: etwas Neues\n", code=1)), "Docker meldet: Error response from daemon: etwas Neues"),
    (_Exec(answer=result(code=1)), "Docker meldet: Exit-Code 1"),
])
async def test_read_errors_are_named(exec_, error):
    from nodvard_deck_ext_docker.events import EventsProblem, read_events

    with pytest.raises(EventsProblem) as caught:
        await read_events(SimpleNamespace(exec=exec_), SimpleNamespace(id="h1"), 24)
    assert str(caught.value) == error
    assert exec_.calls[0][1] == 30


@pytest.mark.asyncio
async def test_the_route(client, db_session, docker_on):
    from nodvard_deck.services import hosts as hosts_service
    from nodvard_deck_ext_docker.events import cmd_events

    operate = await hosts_service.create_host(db_session, name="nur-bedienen", address="10.0.0.7", tags=["docker-bedienen"])
    await db_session.commit()
    url = f"/api/v1/ext/docker/hosts/{docker_on.host}/events"
    assert (await client.get(url, headers=docker_on.viewer)).status_code == 403
    assert (await client.get(f"/api/v1/ext/docker/hosts/{docker_on.other}/events", headers=docker_on.owner)).status_code == 404
    assert (await client.get(f"/api/v1/ext/docker/hosts/{operate.id}/events", headers=docker_on.owner)).status_code == 409
    assert (await client.get(url, params={"host_id": docker_on.other}, headers=docker_on.owner)).status_code == 400
    assert (await client.get(f"{url}?hours=5", headers=docker_on.owner)).status_code == 422
    docker_on.exec.verb = result(_line("container", "die", 100, name="web", exitCode="1") + "\n")
    body = (await client.get(f"{url}?hours=168", headers=docker_on.owner)).json()
    assert body["hours"] == 168 and body["events"][0]["exit_code"] == 1 and body["oldest"] == 100
    assert docker_on.exec.argv_calls[-1] == cmd_events(168)
    docker_on.exec.verb = result(stderr="Error response from daemon: kaputt\n", code=1)
    answer = await client.get(url, headers=docker_on.owner)
    assert answer.status_code == 502 and answer.json()["detail"] == "Docker meldet: Error response from daemon: kaputt"
