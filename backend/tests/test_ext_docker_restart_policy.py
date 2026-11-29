"""Neustart-Regel ändern: feste Argumente, volle ID, Selbstschutz, verständliche Gründe, nur über die Freigabe."""

from __future__ import annotations

import json
import re
import sys
from types import SimpleNamespace

import pytest
from docker_stack_fakes import EXT_DIR, docker_on, result  # noqa: F401 - Fixtures

CID = "c" * 64


def _found(cid=CID, image="nginx:1.27", labels=None, auto_remove=False):
    return result(json.dumps({"id": cid, "image": image, "labels": labels, "auto_remove": auto_remove}) + "\n")


@pytest.fixture(autouse=True, scope="module")
def _ext_docker_on_path():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(EXT_DIR / "src"))
        yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_docker"):
            del sys.modules[name]


class Ctx:
    def __init__(self, inspect=None, update=None, tags=("docker",), error=None):
        self.argv_calls: list[list[str]] = []
        self._inspect = inspect or _found()
        self._update = update or result()
        self._error = error
        host = SimpleNamespace(id="h1", name="pi", tags=list(tags))
        self.hosts = SimpleNamespace(get=self._get(host))
        self.settings = SimpleNamespace(get=self._settings)
        self.exec = SimpleNamespace(run_argv=self._run_argv)

    @staticmethod
    def _get(host):
        async def get(ref):
            return host if ref == host.id else None
        return get

    async def _settings(self):
        return {}

    async def _run_argv(self, host, argv, *, stdin=None, timeout_s=60, log_command=None):
        self.argv_calls.append(list(argv))
        if self._error and argv[1] in self._error:
            raise self._error[argv[1]]
        return self._inspect if argv[1] == "inspect" else self._update


async def _run(ctx, container="web", policy="unless-stopped", action="docker.container_restart_policy"):
    from nodvard_deck_ext_docker.restart_policy import DockerRestartPolicyExecutor

    req = SimpleNamespace(action_type=action, host_ref="h1", payload={"container": container, "policy": policy})
    return await DockerRestartPolicyExecutor(ctx).execute(req)


def _inspect_argv(container="web"):
    from nodvard_deck_ext_docker.restart_policy import INSPECT_FORMAT

    return ["docker", "inspect", "--type", "container", "--format", INSPECT_FORMAT, container]


@pytest.mark.asyncio
@pytest.mark.parametrize(("policy", "label"), [("no", "nie"), ("always", "immer"), ("unless-stopped", "außer manuell gestoppt"),
                                               ("on-failure", "bei Fehler")])
async def test_update_names_the_full_id(policy, label):
    ctx = Ctx()
    done = await _run(ctx, policy=policy)
    assert done.success and done.output == f"Die Neustart-Regel von „web“ ist jetzt „{label}“."
    assert ctx.argv_calls == [_inspect_argv(), ["docker", "update", "--restart", policy, CID]]


def test_inspect_reads_only_four_fields():
    from nodvard_deck_ext_docker.restart_policy import INSPECT_FORMAT

    assert set(re.findall(r"\{\{json (\.[\w.]+)\}\}", INSPECT_FORMAT)) == {".Id", ".Config.Image", ".Config.Labels", ".HostConfig.AutoRemove"}
    assert INSPECT_FORMAT.count("{{") == 4


@pytest.mark.asyncio
async def test_compose_containers_get_a_note():
    ctx = Ctx(inspect=_found(labels={"com.docker.compose.project": "shop", "x": "1"}))
    done = await _run(ctx, container="shop-web-1", policy="always")
    assert done.success and done.output.startswith("Die Neustart-Regel von „shop-web-1“ ist jetzt „immer“. Er gehört zum Stack „shop“")
    assert done.output.endswith("steht dort keine, gilt „nie“).")


@pytest.mark.asyncio
@pytest.mark.parametrize(("container", "policy", "error"), [
    ("-f", "always", "Ungültiger Containername."), ("a;b", "always", "Ungültiger Containername."), ("web\n", "always", "Ungültiger Containername."),
    ("web", "on-failure:5", "Unbekannte Neustart-Regel."), ("web", "", "Unbekannte Neustart-Regel."), ("web", "--rm", "Unbekannte Neustart-Regel."),
])
async def test_bad_values_run_nothing(container, policy, error):
    ctx = Ctx()
    done = await _run(ctx, container=container, policy=policy)
    assert not done.success and done.error == error
    assert ctx.argv_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["deck", "dock", "helper", "helper-label"])
async def test_deck_and_its_helper_keep_their_policy(which):
    from nodvard_deck_ext_docker.image_apply import HELPER_IMAGE_TITLE, LABEL_IMAGE_TITLE

    found = {
        "deck": _found(image="ghcr.io/nodvard/deck:0.12.0"),
        "dock": _found(image="ghcr.io/nodvard/dock:0.12.0"),
        "helper": _found(image="ghcr.io/nodvard/deck-updater:1"),
        "helper-label": _found(image="eigenes:1", labels={LABEL_IMAGE_TITLE: HELPER_IMAGE_TITLE}),
    }[which]
    ctx = Ctx(inspect=found)
    done = await _run(ctx)
    assert not done.success and done.error.startswith("Das ist Nodvard Deck selbst oder sein Update-Helfer.")
    assert [argv[1] for argv in ctx.argv_calls] == ["inspect"]


@pytest.mark.asyncio
async def test_the_own_container_keeps_its_policy(monkeypatch):
    from nodvard_deck_ext_docker import restart_policy

    monkeypatch.setattr(restart_policy, "is_own_container", lambda cid: cid == CID)
    ctx = Ctx()
    done = await _run(ctx)
    assert not done.success and done.error.startswith("Das ist Nodvard Deck selbst")
    assert [argv[1] for argv in ctx.argv_calls] == ["inspect"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "error"), [
    (result(""), "Die Angaben zum Container ließen sich nicht lesen. Nichts geändert."),
    (result("kaputt\n"), "Die Angaben zum Container ließen sich nicht lesen. Nichts geändert."),
    (result("[]\n"), "Die Angaben zum Container ließen sich nicht lesen. Nichts geändert."),
    (_found(cid="c" * 12), "Die Angaben zum Container ließen sich nicht lesen. Nichts geändert."),
    (result(stderr="Error response from daemon: No such container: web\n", code=1), "Den Container gibt es nicht (mehr)."),
    (_found(auto_remove=True), "Der Container wurde mit --rm gestartet"),
    (_found(labels={"com.docker.swarm.service.name": "web"}), "Der Container gehört zu einem Swarm-Dienst."),
    (result(code=255), "Docker meldet: Exit-Code 255"),
])
async def test_nothing_changes_without_a_readable_container(answer, error):
    ctx = Ctx(inspect=answer)
    done = await _run(ctx)
    assert not done.success and done.error.startswith(error)
    assert [argv[1] for argv in ctx.argv_calls] == ["inspect"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("stderr", "plain"), [
    ("Error response from daemon: Cannot update container web: Restart policy cannot be updated because AutoRemove is enabled for the container",
     "Der Container wurde mit --rm gestartet"),
    ("Error response from daemon: No such container: " + CID, "Den Container gibt es nicht (mehr)."),
    ("WARNING: Error loading config file: /home/x/.docker/config.json\nError response from daemon: No such container: web",
     "Den Container gibt es nicht (mehr)."),
    ("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?", "Docker läuft auf dem Server nicht"),
    ("WARNING: etwas\nError response from daemon: etwas ganz Neues", "Docker meldet: Error response from daemon: etwas ganz Neues"),
])
async def test_docker_refusals_in_plain_words(stderr, plain):
    ctx = Ctx(update=result(stderr=stderr + "\n", code=1))
    done = await _run(ctx)
    assert not done.success and done.error.startswith(plain) and done.exit_code == 1


@pytest.mark.asyncio
async def test_an_update_without_text_says_where_to_look():
    done = await _run(Ctx(update=result(code=-1)))
    assert done.error == "Docker meldet: Exit-Code -1. Ob Docker die Regel noch geändert hat, zeigen die Details des Containers."


@pytest.mark.asyncio
async def test_a_lost_connection_is_named():
    done = await _run(Ctx(error={"inspect": ConnectionResetError("weg")}))
    assert done.error == "Server nicht erreichbar: weg. Nichts geändert."
    done = await _run(Ctx(error={"update": ConnectionResetError("Ist er an und im Netz?")}))
    assert done.error.startswith("Server nicht erreichbar: Ist er an und im Netz? Ob Docker") and "Details des Containers" in done.error
    done = await _run(Ctx(error={"inspect": TimeoutError()}))
    assert done.error == "Docker hat nach 60 Sekunden nicht geantwortet. Nichts geändert."
    done = await _run(Ctx(error={"update": TimeoutError()}))
    assert done.error.startswith("Docker hat nach 60 Sekunden nicht geantwortet. Ob Docker die Regel noch geändert hat")


@pytest.mark.asyncio
@pytest.mark.parametrize("tags", [("docker-bedienen",), ("nas",)])
async def test_nothing_runs_on_other_servers(tags):
    ctx = Ctx(tags=tags)
    done = await _run(ctx)
    assert not done.success and ctx.argv_calls == []


@pytest.mark.asyncio
async def test_unknown_action_and_dry_run():
    from nodvard_deck_ext_docker.restart_policy import DockerRestartPolicyExecutor

    ctx = Ctx()
    assert not (await _run(ctx, action="container.restart")).success and ctx.argv_calls == []
    report = await DockerRestartPolicyExecutor(ctx).dry_run(
        SimpleNamespace(action_type="docker.container_restart_policy", payload={"container": "web", "policy": "always"}))
    assert report.would_change and report.summary == "Würde die Neustart-Regel von „web“ auf „immer“ setzen."


@pytest.mark.asyncio
async def test_through_the_gate(client, docker_on):
    url = f"/api/v1/hosts/{docker_on.host}/actions/docker.container_restart_policy"
    bad = await client.post(url, json={"payload": {"container": "web", "policy": "on-failure:3"}, "reason": "Test"}, headers=docker_on.owner)
    assert bad.status_code in (400, 422)
    payload = {"container": "shop-web-1", "policy": "always"}
    assert (await client.post(url, json={"payload": payload, "reason": "Test"}, headers=docker_on.viewer)).status_code == 403
    proposed = await client.post(url, json={"payload": payload, "reason": "Test"}, headers=docker_on.owner)
    assert proposed.status_code == 202 and proposed.json()["status"] == "proposed"
    assert docker_on.exec.argv_calls == []
    docker_on.exec.verb = _found()
    done = (await client.post(f"/api/v1/actions/{proposed.json()['id']}/approve", headers=docker_on.owner)).json()
    assert done["status"] == "succeeded" and done["result"]["output"] == "Die Neustart-Regel von „shop-web-1“ ist jetzt „immer“."
    assert docker_on.exec.argv_calls[-1] == ["docker", "update", "--restart", "always", CID]
