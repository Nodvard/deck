"""Docker-Prüfungen, Sicherungen und Wiederaufnahme."""

import asyncio
import json
import shlex
import socket
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import ssh_gate_helpers as gate_helpers
from nodvard_deck.core import ssh
from nodvard_deck.ext.runtime import get_extension_runtime
from nodvard_deck.models import Action
from nodvard_sdk.capabilities import FilePlaceProvider
from nodvard_sdk.errors import ActionBlocked
from sqlalchemy import select
from ssh_gate_helpers import _until

docker_api = gate_helpers.docker_api
extension_imports = gate_helpers.extension_imports
ssh_api = gate_helpers.ssh_api


async def test_image_check_keeps_access_after_http_response(docker_api, monkeypatch, fake_probe):
    from nodvard_deck_ext_docker import image_updates as iu
    from nodvard_deck_ext_docker.operate import OperateExec

    extension = get_extension_runtime().loaded["docker"].instance
    assert isinstance(extension._images._ctx.exec, OperateExec)

    ids = ["a" * 64]
    fake_probe[iu.CMD_LIST_IDS] = (0, ids[0] + "\n", "")
    fake_probe[iu.cmd_inspect_containers(ids)] = (0, "", "")
    response_done = asyncio.Event()
    commands = []
    original = ssh.run

    async def delayed(conn, command, **kwargs):
        result = await original(conn, command, **kwargs)
        commands.append(command)
        if command == iu.CMD_LIST_IDS:
            await response_done.wait()
        return result

    monkeypatch.setattr(ssh, "run", delayed)
    response = await docker_api.client.post(
        "/api/v1/ext/docker/image-updates/check", params={"host_id": docker_api.host.id}, headers=docker_api.headers,
    )
    response_done.set()
    assert response.status_code == 202, response.text
    images = get_extension_runtime().loaded["docker"].instance._images
    await _until(lambda: not images._tasks)
    assert images.snapshot()["hosts"][docker_api.host.id]["error"] is None
    assert commands == [iu.CMD_LIST_IDS, iu.cmd_inspect_containers(ids)]


@pytest.mark.parametrize("home", ["/", "/home/nodvard/"])
async def test_existing_volume_backup_can_be_listed(docker_api, fake_probe, monkeypatch, home):
    from docker_stack_fakes import ps, row
    from nodvard_deck_ext_docker import stack_update, stacks
    from nodvard_deck_ext_docker.stack_actions import DockerStackExecutor
    from nodvard_deck_ext_docker.stack_backup import VolumeBackup
    from nodvard_sdk.capabilities import ActionExecutor

    base = f"{home.rstrip('/')}/nodvard-sicherungen/shop"
    folder = docker_api.root / base.lstrip("/") / "20261101-120000"
    folder.mkdir(parents=True)
    (folder / "shop_data.tar.gz").write_bytes(b"archive")
    fake_probe[stacks.cmd_list("shop")] = (0, ps(row()), "")
    fake_probe[shlex.join(stack_update.cmd_container_images(["shop-web-1"]))] = (0, json.dumps({
        "name": "/shop-web-1", "service": "web", "ref": "busybox:1.37", "image_id": "sha256:" + "a" * 64,
        "running": True, "mounts": [{"Type": "volume", "Name": "shop_data"}],
    }) + "\n", "")
    executor = next(
        impl for impl in get_extension_runtime().capabilities.query(ActionExecutor)
        if isinstance(impl, DockerStackExecutor)
    )
    await executor._adopted.add(docker_api.host.id, stacks.parse_members(ps(row()))[0])
    monkeypatch.setattr(VolumeBackup, "home", AsyncMock(return_value=(home, "1000:1000")))
    response = await docker_api.client.get(
        f"/api/v1/ext/docker/hosts/{docker_api.host.id}/stacks/shop/backups", headers=docker_api.headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["error"] is None
    assert body["folder"] == f"{base}/"
    assert body["backups"][0]["folder"] == f"{base}/20261101-120000"
    assert body["backups"][0]["stamp"] == "20261101-120000"
    assert body["backups"][0]["volumes"][0]["name"] == "shop_data"


@pytest.mark.parametrize("unit", ["docker.service", "containerd.service"])
@pytest.mark.parametrize("answer", ["@@other", "@@own", "@@unknown"])
async def test_service_restart_preflight_preserves_host_protection(ssh_api, fake_probe, db_session, unit, answer):
    from nodvard_deck_ext_system.actions import own_container_probe

    fake_probe[own_container_probe(socket.gethostname().strip())] = (0, answer + "\n", "")
    response = await ssh_api.client.post(
        f"/api/v1/ext/system/hosts/{ssh_api.host.id}/services/restart", headers=ssh_api.headers, json={"unit": unit},
    )
    assert response.status_code == (200 if answer == "@@other" else 409), response.text
    actions = (await db_session.execute(select(Action))).scalars().all()
    assert len(actions) == (1 if answer == "@@other" else 0)
    if actions:
        assert actions[0].status == "proposed"


@pytest.mark.parametrize("cached", [False, True])
async def test_file_places_refreshes_docker_projects(docker_api, fake_probe, monkeypatch, cached):
    from nodvard_deck_ext_docker import commands

    provider = get_extension_runtime().capabilities.provided_by(FilePlaceProvider, "docker")
    ctx = get_extension_runtime().loaded["docker"].ctx
    host = await ctx.hosts.get(docker_api.host.id)
    system_ctx = get_extension_runtime().loaded["system"].ctx
    original = provider.places_for_host

    async def scoped(host_id):
        with pytest.raises(ActionBlocked):
            await ctx.exec.run(host.model_copy(update={"id": "other-host"}), commands.ps_all())
        with pytest.raises(ActionBlocked):
            await system_ctx.exec.run(host, commands.ps_all())
        with pytest.raises(ActionBlocked):
            async with ctx.exec.sftp(host):
                pass
        return await original(host_id)

    monkeypatch.setattr(provider, "places_for_host", scoped)
    if cached:
        provider._catalog._compose_dirs[docker_api.host.id] = (0.0, {"old": "/opt/old"})
    fake_probe[commands.ps_all()] = (0, "aabbccddeeff|web|running|Up 1 hour|nginx|shop||/opt/stacks/shop\n", "")
    response = await docker_api.client.get(
        "/api/v1/files/places", params={"host_id": docker_api.host.id}, headers=docker_api.headers,
    )
    assert response.status_code == 200, response.text
    assert any(place["path"] == "/opt/stacks/shop" for place in response.json())
    assert all(place["path"] != "/opt/old" for place in response.json())
    with pytest.raises(ActionBlocked):
        await ctx.exec.run(host, commands.ps_all())


@pytest.mark.parametrize("outcome", ["pull_failed", "healthy", "crashed"])
async def test_docker_start_resumes_saved_update(docker_api, fake_probe, monkeypatch, outcome):
    from nodvard_deck_ext_docker import applier as ap
    from nodvard_deck_ext_docker import detached as dt
    from nodvard_deck_ext_docker import image_apply as ia
    from nodvard_deck_ext_docker.operate import OperateExec

    loaded = get_extension_runtime().loaded["docker"]
    extension = loaded.instance
    assert isinstance(extension._applier._ctx.exec, OperateExec)
    host_id = docker_api.host.id
    run_id = "imgupd_0123456789abcdef"
    target = ia.classify({
        "id": "a" * 64, "name": "/shop-web-1", "image": "nginx:1.27", "image_id": "sha256:" + "b" * 64,
        "state": "running", "labels": {
            "com.docker.compose.project": "shop", "com.docker.compose.service": "web",
            "com.docker.compose.project.working_dir": "/opt/stacks/shop",
            "com.docker.compose.project.config_files": "/opt/stacks/shop/compose.yaml",
            "com.docker.compose.config-hash": "c" * 64, "com.docker.compose.version": "2.29.1",
        },
    }, own=False)
    extension._applier._store_run({
        "run_id": run_id, "host_id": host_id, "container": target.container,
        "started_at": datetime.now(UTC).isoformat(), "target": ap._target_to_json(target),
    })
    monkeypatch.setattr(ap, "RESUME_DELAY_S", 0)
    monkeypatch.setattr(ap, "RUN_DEADLINE_S", 0.1)
    monkeypatch.setattr(ap, "POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(ap, "ROLLBACK_DEADLINE_S", 0.1)
    monkeypatch.setattr(extension._images, "recheck_container", AsyncMock())
    fake_probe[dt.poll_command(run_id)] = (
        0, f"@@rc={ia.RC_PULL if outcome == 'pull_failed' else 0}\n@@tail\nmanifest unknown\n", "",
    )
    back_id = ap.rollback_run_id(run_id)
    fake_probe[dt.poll_command(back_id)] = (0, "@@unknown\n@@tail\n", "")
    new_image = "sha256:" + "d" * 64
    verify_command = ia.cmd_verify(target, ia.rollback_ref(target.container))

    def state(image_id, *, crashed=False):
        member = {
            "name": target.container, "image_id": image_id, "status": "exited" if crashed else "running",
            "exit_code": 1 if crashed else 0, "health": "healthy", "restarts": 0,
        }
        return json.dumps(member) + f"\n@@image={image_id}\n@@rollback={target.image_id}\n"

    fake_probe[verify_command] = (0, state(new_image, crashed=outcome == "crashed"), "")
    launch = dt.launch_command(back_id, ia.rollback_script(target, ia.rollback_ref(target.container)), target.project)
    fake_probe[launch] = (0, "@@launch\n@@method=systemd\n@@pid=42\n", "")
    original = ssh.run
    commands = []

    async def run(conn, command, **kwargs):
        commands.append(command)
        if command == launch:
            fake_probe[dt.poll_command(back_id)] = (0, "@@rc=0\n@@tail\n", "")
            fake_probe[verify_command] = (0, state(target.image_id), "")
        return await original(conn, command, **kwargs)

    monkeypatch.setattr(ssh, "run", run)
    await extension.on_start(loaded.ctx)
    await asyncio.wait_for(loaded.tasks[-1].task, timeout=10)
    key = f"{host_id}:{target.container}"
    result = extension._applier.snapshot()["applied"][key]
    assert result["ok"] is (outcome == "healthy")
    if outcome == "pull_failed":
        assert result["summary"] == ia.failure_headline(target, ia.describe_pull_failure("manifest unknown", public=True)).splitlines()[0]
    elif outcome == "crashed":
        assert launch in commands
        assert "Automatisch zurück" in result["summary"]
    else:
        assert verify_command in commands
    assert extension._applier._read_runs() == {}


