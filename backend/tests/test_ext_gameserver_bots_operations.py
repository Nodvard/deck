"""Betriebsaktionen, Status, Wiederherstellung und gemeinsame Einstellungs-Sperre."""
from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from types import SimpleNamespace

import pytest

from test_ext_gameserver_bots import EXT_SRC, _Settings, _auth_header, _bots, _ctx, _enable, _executor, _req


@pytest.fixture(autouse=True)
def _path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_SRC))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_gameserver"):
            del sys.modules[name]


def _operation(action, **payload):
    return _req(action_type=f"gameserver.bot_{action}", payload={"bot_id": "mein-bot", **payload})


async def _created(tmp_path):
    ctx, home, host = _ctx(tmp_path)
    executor, store = _executor(ctx)
    assert (await executor.execute(_req())).success
    ctx.exec.calls.clear()
    return ctx, home, host, executor, store


def test_operation_types_risks_and_permissions():
    from nodvard_sdk import Risk

    module = _bots().executor
    specs = {s.action_type: s for s in module.operation_specs()}
    assert set(specs) == {f"gameserver.bot_{a}" for a in ("start", "stop", "restart", "apply", "delete")}
    assert {key: s.default_risk for key, s in specs.items()} == {
        "gameserver.bot_start": Risk.LOW, "gameserver.bot_stop": Risk.MEDIUM,
        "gameserver.bot_restart": Risk.LOW, "gameserver.bot_apply": Risk.MEDIUM, "gameserver.bot_delete": Risk.HIGH,
    }
    assert all(s.permissions == ["hosts.execute"] and not s.host_bound for s in specs.values())
    assert set(specs) | {module.CREATE} == module.BotActionExecutor.action_types


@pytest.mark.parametrize("action", ["start", "stop", "restart"])
async def test_control_uses_argv_without_recreating_or_applying(tmp_path, action):
    ctx, _, _, executor, store = await _created(tmp_path)
    await store.update("mein-bot", {"desired": {"memory_mb": 1024, "cpus": 2.0, "autostart": False}})
    before = (await store.bots())["mein-bot"]["applied_hash"]
    assert (await executor.execute(_operation(action))).success
    assert ["docker", action, "nodvard-bot-mein-bot"] in ctx.exec.calls
    assert not any(c[:2] == ["docker", "run"] or c[0] in {"tee", "sh", "bash"} for c in ctx.exec.calls)
    assert (await store.bots())["mein-bot"]["applied_hash"] == before
    assert ctx.audit_calls[-1]["action"] == f"gameserver.bot_{action}"


@pytest.mark.parametrize("autostart", [True, False])
async def test_apply_recreates_from_settings_and_commits_hash_after_run(tmp_path, autostart):
    ctx, home, _, executor, store = await _created(tmp_path)
    desired = {"memory_mb": 1024, "cpus": 2.0, "autostart": autostart}
    await store.update("mein-bot", {"desired": desired})
    old_hash = (await store.bots())["mein-bot"]["applied_hash"]
    original = ctx.exec.run_argv

    async def observe(host, argv, **kw):
        if argv[:2] == ["docker", "run"]:
            assert (await store.bots())["mein-bot"]["applied_hash"] == old_hash
        return await original(host, argv, **kw)

    ctx.exec.run_argv = observe
    result = await executor.execute(_operation("apply", memory_mb=128, cpus=0.25, autostart=not autostart))
    assert result.success, result.error
    run = next(c for c in ctx.exec.calls if c[:2] == ["docker", "run"])
    assert run[run.index("--memory") + 1] == "1024m"
    assert run[run.index("--cpus") + 1] == "2"
    assert run[run.index("--restart") + 1] == ("unless-stopped" if autostart else "no")
    assert ctx.exec.calls.index(["docker", "rm", "-f", "nodvard-bot-mein-bot"]) < ctx.exec.calls.index(run)
    entry = (await store.bots())["mein-bot"]
    assert entry["applied_hash"] != old_hash
    assert entry["applied_hash"] == _bots().executor.desired_spec(entry, str(home / "nodvard-bots")).spec_hash()
    meta = json.loads((home / "nodvard-bots/mein-bot/bot.json").read_text())
    assert meta["desired"] == desired and meta["applied_hash"] == entry["applied_hash"]


async def test_failed_apply_keeps_applied_hash_and_existing_network(tmp_path):
    ctx, home, _, executor, store = await _created(tmp_path)
    old = (await store.bots())["mein-bot"]["applied_hash"]
    await store.update("mein-bot", {"desired": {"memory_mb": 2048}})
    ctx.exec.docker_handler = lambda argv: (125, "vertrauliche Ausgabe", "vertraulicher Fehler") if "-d" in argv else (0, "", "")
    ctx.exec.leak_container = True
    result = await executor.execute(_operation("apply"))
    assert not result.success
    assert "vertraulich" not in str(result)
    assert (await store.bots())["mein-bot"]["applied_hash"] == old
    assert ("network", "nodvard-bot-mein-bot") in ctx.exec.objects
    assert not any(c[:3] == ["docker", "network", "rm"] for c in ctx.exec.calls)
    assert (home / "nodvard-bots/mein-bot/code/main.py").exists()


async def test_repair_recreates_missing_container_and_network(tmp_path):
    ctx, _, _, executor, _ = await _created(tmp_path)
    ctx.exec.objects.clear()
    result = await executor.execute(_operation("apply"))
    assert result.success, result.error
    assert set(ctx.exec.objects) == {("network", "nodvard-bot-mein-bot"), ("container", "nodvard-bot-mein-bot")}
    assert not any(c[:2] == ["docker", "rm"] for c in ctx.exec.calls)


@pytest.mark.parametrize("action", ["start", "stop", "restart", "apply", "delete"])
@pytest.mark.parametrize("problem", ["foreign", "host", "tag"])
async def test_actions_revalidate_ownership_and_host(tmp_path, action, problem):
    ctx, _, host, executor, store = await _created(tmp_path)
    if problem == "foreign":
        ctx.exec.objects[("container", "nodvard-bot-mein-bot")] = "anderer-bot"
    elif problem == "host":
        await store.update("mein-bot", {"host_id": "anderer-host"})
    else:
        host.tags = ["gameserver"]
    result = await executor.execute(_operation(action, remove_data=True))
    assert not result.success
    assert not any(c[0] in {"tee", "rm", "mkdir", "install"} or c[1] in {"start", "stop", "restart", "run", "rm"} for c in ctx.exec.calls)


@pytest.mark.parametrize("remove_data", [False, True])
@pytest.mark.parametrize("container_missing", [False, True])
async def test_delete_always_cleans_secrets_network_and_metadata(tmp_path, remove_data, container_missing):
    ctx, home, _, executor, store = await _created(tmp_path)
    if container_missing:
        ctx.exec.objects.pop(("container", "nodvard-bot-mein-bot"))
    deleted = []
    async def delete(label):
        deleted.append(label)
        return True
    ctx.secrets = SimpleNamespace(delete=delete)
    await store.update("mein-bot", {"secret_names": ["TOKEN", "OTHER"]})
    result = await executor.execute(_operation("delete", remove_data=remove_data))
    assert result.success, result.error
    assert deleted == ["bot-secret:mein-bot:OTHER", "bot-secret:mein-bot:TOKEN"]
    assert ctx.exec.objects == {} and await store.bots() == {}
    folder = home / "nodvard-bots/mein-bot"
    assert not (folder / "bot.json").exists() and not (folder / ".env").exists()
    assert (folder / "code/main.py").exists() is (not remove_data)
    assert (folder / "data").exists() is (not remove_data)


@pytest.mark.parametrize("template", ["discord-python", "discord-node"])
@pytest.mark.parametrize("remove_data", [False, True])
async def test_delete_discord_bot_keeps_manual_token_and_removes_owned_secrets(
    tmp_path, client, db_session, test_settings, template, remove_data,
):
    from test_ext_context import _build
    from test_secrets_api import _bootstrap_owner

    ctx, home, _ = _ctx(tmp_path)
    executor, store = _executor(ctx)
    assert (await executor.execute(_req(payload={"template": template}))).success
    token = await _bootstrap_owner(client)
    label = "bot-secret:mein-bot:DISCORD_TOKEN"
    response = await client.post(
        "/api/v1/secrets", headers=_auth_header(token),
        json={"label": label, "kind": "api_token", "value": "test-token"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["owner_ext_id"] is None
    await db_session.commit()
    _, _, vault_ctx = _build(
        tmp_path, ext_id="gameserver", permissions=["secrets.read:bot-secret:*"], settings=test_settings,
    )
    ctx.secrets = vault_ctx.secrets
    ctx.vault_use = vault_ctx.vault_use
    await ctx.secrets.create(label="bot-secret:mein-bot:OTHER", kind="generic", value="test-other")
    await store.update("mein-bot", {"secret_names": ["OTHER"]})
    result = await executor.execute(_operation("apply"))
    assert result.success, result.error
    folder = home / "nodvard-bots/mein-bot"
    assert (folder / ".env").read_text() == "DISCORD_TOKEN=test-token\nOTHER=test-other\n"
    await store.update("mein-bot", {"secret_names": ["OTHER", "MISSING"]})

    result = await executor.execute(_operation("delete", remove_data=remove_data))

    assert result.success, result.error
    assert await store.bots() == {} and ctx.exec.objects == {}
    assert not (folder / "bot.json").exists() and not (folder / ".env").exists()
    main = folder / "code" / ("main.py" if template == "discord-python" else "index.js")
    assert main.exists() is (not remove_data)
    assert (folder / "data").exists() is (not remove_data)
    response = await client.get("/api/v1/secrets", headers=_auth_header(token))
    assert response.status_code == 200, response.text
    remaining = {secret["label"]: secret for secret in response.json()}
    assert remaining[label]["id"] == (await ctx.secrets.get_handle(label)).id
    assert remaining[label]["owner_ext_id"] is None
    assert "bot-secret:mein-bot:OTHER" not in remaining
    assert "bot-secret:-:fingerprint-key" in remaining
    async with ctx.vault_use(await ctx.secrets.get_handle(label)) as value:
        assert value == "test-token"


async def test_delete_requires_explicit_data_choice(tmp_path):
    ctx, _, _, executor, store = await _created(tmp_path)
    result = await executor.execute(_operation("delete"))
    assert not result.success and "Code und Daten" in result.error
    assert await store.bots()
    assert not any(c[:2] == ["docker", "rm"] for c in ctx.exec.calls)


async def test_delete_checks_creation_identity_before_running_commands(tmp_path):
    ctx, _, _, executor, store = await _created(tmp_path)
    await store.update("mein-bot", {"creation_id": "1" * 32})
    result = await executor.execute(_operation("delete", remove_data=True, creation_id="2" * 32))
    assert not result.success
    assert ctx.exec.calls == []
    assert (await store.bots())["mein-bot"]["creation_id"] == "1" * 32

    result = await executor.execute(_operation("delete", remove_data=True, creation_id="1" * 32))
    assert result.success, result.error
    assert await store.bots() == {}


@pytest.mark.parametrize("target,remove_data", [("bot.json", False), (".env", False), ("", True)])
async def test_failed_file_deletion_keeps_secrets_and_entry(tmp_path, target, remove_data):
    ctx, home, _, executor, store = await _created(tmp_path)
    await store.update("mein-bot", {"secret_names": ["TOKEN"]})
    before = (await store.bots())["mein-bot"]
    deleted = []
    async def delete(label):
        deleted.append(label)
        return True
    ctx.secrets = SimpleNamespace(delete=delete)
    folder = home / "nodvard-bots/mein-bot"
    path = str(folder / target) if target else str(folder)
    original = ctx.exec.run_argv
    async def fail(host, argv, **kw):
        if argv[0] == "rm" and argv[-1] == path:
            return SimpleNamespace(exit_code=1, stdout="", stderr="Permission denied")
        return await original(host, argv, **kw)
    ctx.exec.run_argv = fail
    result = await executor.execute(_operation("delete", remove_data=remove_data))
    assert not result.success and "löschen" in result.error
    assert deleted == []
    assert (await store.bots())["mein-bot"] == before
    assert (folder / "code/main.py").exists() and (folder / "data").exists()


async def test_recovered_bot_does_not_reuse_old_secrets(tmp_path):
    ctx, _, _, executor, store = await _created(tmp_path)
    await store.update("mein-bot", {"secret_names": ["TOKEN"], "secrets_missing": True})
    result = await executor.execute(_operation("apply"))
    assert not result.success and "Geheimnisse" in result.error
    assert not any(c[0] == "tee" or c[:2] == ["docker", "rm"] for c in ctx.exec.calls)


async def test_recovered_bot_needs_every_secret_set_again(tmp_path):
    ctx, _, _, _, store = await _created(tmp_path)
    await store.update("mein-bot", {
        "secret_names": ["TOKEN", "OTHER"], "secrets_missing": True,
    })
    assert await store.secret_changed("bot-secret:mein-bot:TOKEN")
    entry = (await store.bots())["mein-bot"]
    assert entry["secrets_missing"] and entry["confirmed_secret_names"] == ["TOKEN"]
    assert await store.secret_changed("bot-secret:mein-bot:OTHER")
    entry = (await store.bots())["mein-bot"]
    assert "secrets_missing" not in entry and "confirmed_secret_names" not in entry


@pytest.mark.parametrize("template", ["discord-python", "discord-node"])
@pytest.mark.parametrize("names", [None, [], ["OTHER"]])
async def test_discord_secret_change_registers_missing_template_names(template, names):
    entry = {"template": template, "secrets_missing": True}
    if names is not None:
        entry["secret_names"] = names
    ctx = SimpleNamespace(settings=_Settings({"bots": {"mein-bot": entry}}))
    store = _bots().store.BotStore(ctx)
    assert await store.secret_changed("bot-secret:mein-bot:DISCORD_TOKEN")
    entry = (await store.bots())["mein-bot"]
    assert set(entry["secret_names"]) == {"DISCORD_TOKEN", *(names or [])}
    assert entry["secrets_version"] == 1
    if names:
        assert entry["secrets_missing"]
        assert await store.secret_changed("bot-secret:mein-bot:OTHER")
    assert "secrets_missing" not in (await store.bots())["mein-bot"]


@pytest.mark.parametrize("template", ["discord-python", "discord-node"])
@pytest.mark.parametrize("names", [None, [], ["OTHER"]])
def test_discord_required_secret_names(template, names):
    entry = {"template": template}
    if names is not None:
        entry["secret_names"] = names
    assert _bots().executor.secret_names(entry) == sorted({"DISCORD_TOKEN", *(names or [])})


@pytest.mark.parametrize("template", ["discord-python", "discord-node"])
async def test_discord_creation_persists_required_secret_names(tmp_path, template):
    ctx, home, _ = _ctx(tmp_path)
    executor, _ = _executor(ctx)
    result = await executor.execute(_req(payload={"template": template}))
    assert result.success, result.error
    meta = json.loads((home / "nodvard-bots/mein-bot/bot.json").read_text())
    assert meta["secret_names"] == ["DISCORD_TOKEN"]


@pytest.mark.parametrize("template", ["discord-python", "discord-node"])
@pytest.mark.parametrize("names", [None, []])
async def test_discord_import_applies_token_from_vault(tmp_path, template, names):
    from nodvard_deck_ext_gameserver.bots.discovery import find_bots

    ctx, home, host = _ctx(tmp_path)
    executor, store = _executor(ctx)
    assert (await executor.execute(_req(payload={"template": template}))).success
    path = home / "nodvard-bots/mein-bot/bot.json"
    meta = json.loads(path.read_text())
    meta.pop("secret_names", None)
    if names is not None:
        meta["secret_names"] = names
    path.write_text(json.dumps(meta))
    await store.remove("mein-bot")
    [found] = await find_bots(ctx, store, host)
    assert found["complete"]
    await store.add("mein-bot", found["entry"])
    ctx.exec.calls.clear()
    result = await executor.execute(_operation("apply"))
    assert not result.success and "Geheimnisse" in result.error
    assert not any(c[0] == "dd" or c[:2] == ["docker", "rm"] for c in ctx.exec.calls)
    values = {"bot-secret:mein-bot:DISCORD_TOKEN": "test-token", "bot-secret:-:fingerprint-key": "test-key"}
    async def get_handle(label):
        assert label in values
        return label
    @contextlib.asynccontextmanager
    async def use(handle):
        yield values[handle]
    ctx.secrets = SimpleNamespace(get_handle=get_handle)
    ctx.vault_use = use
    assert await store.secret_changed("bot-secret:mein-bot:DISCORD_TOKEN")
    result = await executor.execute(_operation("apply"))
    assert result.success, result.error
    assert (path.parent / ".env").read_text() == "DISCORD_TOKEN=test-token\n"
    assert json.loads(path.read_text())["secret_names"] == ["DISCORD_TOKEN"]
    entry = (await store.bots())["mein-bot"]
    assert not entry.get("secrets_missing")
    assert entry["secrets_version"] == entry["applied_secrets_version"] == 1
    assert entry["applied_secrets_fp"]


async def test_recovered_bot_without_secrets_can_be_applied(tmp_path):
    ctx, _, _, executor, store = await _created(tmp_path)
    await store.update("mein-bot", {"secret_names": [], "secrets_missing": True})
    result = await executor.execute(_operation("apply"))
    assert result.success, result.error
    assert any(c[:2] == ["docker", "run"] for c in ctx.exec.calls)


def test_secrets_missing_needs_secret_names_and_fails_closed_on_bad_names():
    check = _bots().executor.secrets_missing
    assert not check({"secrets_missing": True, "secret_names": []})
    assert not check({"secrets_missing": False, "secret_names": ["TOKEN"]})
    assert check({"secrets_missing": True, "secret_names": ["TOKEN"]})
    assert check({"secrets_missing": True, "secret_names": ["kein name"]})


async def test_apply_checks_environment_mode_after_writing(tmp_path):
    ctx, _, _, executor, store = await _created(tmp_path)
    before = (await store.bots())["mein-bot"]["applied_hash"]
    original = ctx.exec.run_argv
    async def changed_mode(host, argv, **kw):
        result = await original(host, argv, **kw)
        if argv[0] == "dd":
            ctx.exec.mode_shown = "644"
        return result
    ctx.exec.run_argv = changed_mode
    result = await executor.execute(_operation("apply"))
    assert not result.success and "600" in result.error
    assert not any(c[:2] == ["docker", "rm"] for c in ctx.exec.calls)
    assert (await store.bots())["mein-bot"]["applied_hash"] == before


async def test_apply_rejects_metadata_with_wrong_mode_after_writing(tmp_path):
    ctx, _, _, executor, store = await _created(tmp_path)
    before = (await store.bots())["mein-bot"]["applied_hash"]
    await store.update("mein-bot", {"desired": {"memory_mb": 1024}})
    original = ctx.exec.run_argv
    async def changed_mode(host, argv, **kw):
        result = await original(host, argv, **kw)
        if argv[0] == "tee" and argv[-1].endswith("/bot.json"):
            ctx.exec.mode_shown = "644"
        return result
    ctx.exec.run_argv = changed_mode
    assert not (await executor.execute(_operation("apply"))).success
    assert (await store.bots())["mein-bot"]["applied_hash"] == before
    assert ("container", "nodvard-bot-mein-bot") not in ctx.exec.objects
    assert ("network", "nodvard-bot-mein-bot") in ctx.exec.objects


@pytest.mark.parametrize("kind", ["network", "container"])
async def test_rollback_keeps_same_bot_label_from_another_run(tmp_path, kind):
    ctx, _, _ = _ctx(tmp_path)
    original = ctx.exec.run_argv
    async def race(host, argv, **kw):
        matches = argv[:3] == ["docker", "network", "create"] if kind == "network" else argv[:2] == ["docker", "run"] and "-d" in argv
        if matches:
            ctx.exec.objects[(kind, "nodvard-bot-mein-bot")] = "mein-bot"
            ctx.exec.run_labels[(kind, "nodvard-bot-mein-bot")] = "anderer-lauf"
            return SimpleNamespace(exit_code=1, stdout="", stderr="Name vergeben")
        return await original(host, argv, **kw)
    ctx.exec.run_argv = race
    executor, store = _executor(ctx)
    assert not (await executor.execute(_req())).success
    assert ctx.exec.objects[(kind, "nodvard-bot-mein-bot")] == "mein-bot"
    assert await store.bots() == {}
    forbidden = ["docker", "network", "rm"] if kind == "network" else ["docker", "rm", "-f"]
    assert not any(c[:3] == forbidden for c in ctx.exec.calls)


@pytest.mark.parametrize("exception", [False, True])
async def test_create_never_returns_or_logs_write_output(tmp_path, caplog, exception):
    marker = "Ausgabe-mit-vertraulichem-Inhalt"
    ctx, _, _ = _ctx(tmp_path)
    original = ctx.exec.run_argv
    async def fail(host, argv, **kw):
        if argv[0] == "tee":
            if exception:
                raise RuntimeError(marker)
            return SimpleNamespace(exit_code=1, stdout=marker, stderr=marker)
        return await original(host, argv, **kw)
    ctx.exec.run_argv = fail
    executor, _ = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success
    assert marker not in str(result) + caplog.text + str(ctx.audit_calls)


@pytest.mark.parametrize("write_fails", [False, True])
async def test_apply_writes_vault_environment_without_exposing_values(tmp_path, caplog, write_fails):
    ctx, home, _, executor, store = await _created(tmp_path)
    marker = "vertraulicher-testwert-mit-$-und-\""
    handle = SimpleNamespace(label="bot-secret:mein-bot:TOKEN")
    key = SimpleNamespace(label="bot-secret:-:fingerprint-key")
    async def get_handle(label):
        assert label in {handle.label, key.label}
        return handle if label == handle.label else key
    @contextlib.asynccontextmanager
    async def vault_use(ref):
        assert ref in (handle, key)
        yield marker if ref is handle else "schluessel"
    ctx.secrets = SimpleNamespace(get_handle=get_handle)
    ctx.vault_use = vault_use
    await store.update("mein-bot", {"secret_names": ["TOKEN"], "secrets_version": 4})
    original = ctx.exec.run_argv
    writes = []
    async def run(host, argv, **kw):
        if argv[0] == "dd":
            writes.append(argv)
        if write_fails and argv[0] == "dd":
            return SimpleNamespace(exit_code=1, stdout=marker, stderr=marker)
        result = await original(host, argv, **kw)
        if argv[0] == "dd":
            assert result.stdout == "" and result.stderr == ""
        return result
    ctx.exec.run_argv = run
    report = await executor.dry_run(_operation("apply"))
    result = await executor.execute(_operation("apply"))
    assert result.success is (not write_fails)
    assert writes == [["dd", f"of={home / 'nodvard-bots/mein-bot/.env'}", "status=none"]]
    assert not any(c[0] == "tee" and c[-1].endswith("/.env") for c in ctx.exec.calls)
    entry = (await store.bots())["mein-bot"]
    assert entry["applied_secrets_version"] == (0 if write_fails else 4)
    assert ("applied_secrets_fp" in entry) is (not write_fails)
    if not write_fails:
        env = home / "nodvard-bots/mein-bot/.env"
        assert env.read_text() == f"TOKEN={marker}\n" and env.stat().st_mode & 0o777 == 0o600
    assert marker not in str(result) + str(report) + caplog.text + str(ctx.exec.calls) + str(ctx.audit_calls) + str(ctx.settings.data)
    assert marker not in (home / "nodvard-bots/mein-bot/bot.json").read_text()


@pytest.mark.parametrize("kind", ["file", "link"])
async def test_delete_rejects_bot_folder_with_wrong_type(tmp_path, kind):
    ctx, home, _, executor, store = await _created(tmp_path)
    folder = home / "nodvard-bots/mein-bot"
    saved = home / "saved"
    folder.rename(saved)
    if kind == "link":
        folder.symlink_to(saved, target_is_directory=True)
    else:
        folder.write_text("behalten")
    result = await executor.execute(_operation("delete", remove_data=True))
    assert not result.success and "gewöhnlicher Ordner" in result.error
    assert not any(c[0] == "rm" or c[:2] == ["docker", "rm"] for c in ctx.exec.calls)
    assert (saved / "code/main.py").exists() and await store.bots()


@pytest.mark.parametrize("action", ["apply", "delete"])
@pytest.mark.parametrize("base,expected", [("/etc/bots", "Systemordner"), ("../bots", "absoluter Pfad")])
async def test_apply_and_delete_reject_unsafe_base_paths(tmp_path, action, base, expected):
    ctx, _, host, executor, store = await _created(tmp_path)
    await store.set_base_dir(host.id, base)
    result = await executor.execute(_operation(action, remove_data=True))
    assert not result.success and expected in result.error
    assert ctx.exec.calls == [_bots().commands.container_owner("mein-bot")]
    assert await store.bots()


@pytest.mark.parametrize("action", ["apply", "delete"])
@pytest.mark.parametrize("problem", ["file", "link", "owner", "mode"])
async def test_apply_and_delete_recheck_base_folder(tmp_path, action, problem):
    ctx, home, _, executor, store = await _created(tmp_path)
    base = home / "nodvard-bots"
    if problem in {"file", "link"}:
        saved = home / "saved"
        base.rename(saved)
        if problem == "link":
            base.symlink_to(saved, target_is_directory=True)
        else:
            base.write_text("behalten")
    elif problem == "owner":
        ctx.exec.base_owner = 4242
    else:
        base.chmod(0o777)
    result = await executor.execute(_operation(action, remove_data=True))
    assert not result.success and str(base) in result.error
    assert not any(c[0] in {"dd", "tee", "rm"} or c[:2] == ["docker", "rm"] for c in ctx.exec.calls)
    assert await store.bots()


@pytest.mark.parametrize("relative", ["", "code", "data", ".env"])
@pytest.mark.parametrize("problem", ["missing", "link", "type", "owner"])
async def test_apply_checks_layout_before_writing(tmp_path, relative, problem):
    ctx, home, _, executor, store = await _created(tmp_path)
    folder = home / "nodvard-bots/mein-bot"
    path = folder / relative
    if problem == "owner":
        original = ctx.exec.run_argv
        async def wrong_owner(host, argv, **kw):
            result = await original(host, argv, **kw)
            if argv == _bots().commands.base_stat(str(path)):
                result.stdout = "4242 " + result.stdout.split(maxsplit=1)[1]
            return result
        ctx.exec.run_argv = wrong_owner
    else:
        saved = home / "saved"
        path.rename(saved)
        if problem == "link":
            path.symlink_to(saved, target_is_directory=saved.is_dir())
        elif problem == "type":
            if saved.is_dir():
                path.write_text("behalten")
            else:
                path.mkdir()
    before = (await store.bots())["mein-bot"]
    result = await executor.execute(_operation("apply"))
    assert not result.success and "Bot-Ordner" in result.error
    assert not any(c[0] in {"dd", "tee"} or c[:2] == ["docker", "rm"] for c in ctx.exec.calls)
    assert (await store.bots())["mein-bot"] == before


def _vault(ctx, value):
    async def get_handle(label):
        return label
    @contextlib.asynccontextmanager
    async def use(handle):
        yield value
    ctx.secrets = SimpleNamespace(get_handle=get_handle)
    ctx.vault_use = use


async def test_apply_rejects_environment_mode_before_writing(tmp_path):
    ctx, home, _, executor, _ = await _created(tmp_path)
    env = home / "nodvard-bots/mein-bot/.env"
    env.chmod(0o644)
    result = await executor.execute(_operation("apply"))
    assert not result.success and "600" in result.error
    assert not any(c[0] in {"dd", "tee"} or c[:2] == ["docker", "rm"] for c in ctx.exec.calls)


@pytest.mark.parametrize("value", ["eins\nzwei", "eins\rzwei", "eins\0zwei", "x" * 4097])
async def test_apply_rejects_invalid_secret_values_before_writing(tmp_path, value):
    ctx, home, _, executor, store = await _created(tmp_path)
    _vault(ctx, value)
    await store.update("mein-bot", {"secret_names": ["TOKEN"]})
    result = await executor.execute(_operation("apply"))
    assert not result.success and "ungültigen Wert" in result.error
    assert (home / "nodvard-bots/mein-bot/.env").read_text() == ""
    assert not any(c[0] in {"dd", "tee"} or c[:2] == ["docker", "rm"] for c in ctx.exec.calls)


@pytest.mark.parametrize("names", ["TOKEN", [42], [""], ["1TOKEN"], ["BAD=NAME"], ["TOKEN\nOTHER"], ["T" * 65]])
async def test_apply_rejects_invalid_secret_names_before_writing(tmp_path, names):
    ctx, home, _, executor, store = await _created(tmp_path)
    _vault(ctx, "wert")
    await store.update("mein-bot", {"secret_names": names})
    result = await executor.execute(_operation("apply"))
    assert not result.success
    assert (home / "nodvard-bots/mein-bot/.env").read_text() == ""
    assert not any(c[0] in {"dd", "tee"} or c[:2] == ["docker", "rm"] for c in ctx.exec.calls)


async def test_apply_does_not_write_metadata_through_a_link(tmp_path):
    ctx, home, _, executor, store = await _created(tmp_path)
    path = home / "nodvard-bots/mein-bot/bot.json"
    saved = home / "saved.json"
    path.rename(saved)
    before = saved.read_text()
    old_hash = (await store.bots())["mein-bot"]["applied_hash"]
    path.symlink_to(saved)
    result = await executor.execute(_operation("apply"))
    assert not result.success
    assert saved.read_text() == before and path.is_symlink()
    assert not any(c[0] in {"tee", "chmod", "install"} and c[-1] == str(path) for c in ctx.exec.calls)
    assert (await store.bots())["mein-bot"]["applied_hash"] == old_hash


@pytest.mark.parametrize("remove_data", [False, True])
async def test_delete_removes_files_and_containers_before_secrets(tmp_path, remove_data):
    ctx, home, _, executor, store = await _created(tmp_path)
    folder = home / "nodvard-bots/mein-bot"
    deleted = []
    async def delete(label):
        assert ctx.exec.objects == {}
        assert not (folder / ".env").exists() and not (folder / "bot.json").exists()
        assert folder.exists() is (not remove_data)
        deleted.append(label)
        return True
    ctx.secrets = SimpleNamespace(delete=delete)
    await store.update("mein-bot", {"secret_names": ["TOKEN"]})
    result = await executor.execute(_operation("delete", remove_data=remove_data))
    assert result.success, result.error
    assert deleted == ["bot-secret:mein-bot:TOKEN"] and await store.bots() == {}


@pytest.mark.parametrize("kind", ["container", "network"])
async def test_failed_container_or_network_deletion_keeps_secrets(tmp_path, kind):
    ctx, home, _, executor, store = await _created(tmp_path)
    deleted = []
    async def delete(label):
        deleted.append(label)
        return True
    ctx.secrets = SimpleNamespace(delete=delete)
    await store.update("mein-bot", {"secret_names": ["TOKEN"]})
    before = (await store.bots())["mein-bot"]
    original = ctx.exec.run_argv
    command = _bots().commands.container_remove("mein-bot") if kind == "container" else _bots().commands.network_remove("mein-bot")
    async def fail(host, argv, **kw):
        if argv == command:
            return SimpleNamespace(exit_code=1, stdout="", stderr="Permission denied")
        return await original(host, argv, **kw)
    ctx.exec.run_argv = fail
    result = await executor.execute(_operation("delete", remove_data=True))
    assert not result.success and "löschen" in result.error
    assert deleted == [] and (await store.bots())["mein-bot"] == before
    assert (home / "nodvard-bots/mein-bot/.env").exists()


async def test_profile_route_uses_shared_store_lock(client, db_session, test_settings, monkeypatch):
    from nodvard_deck.services import hosts as hosts_service

    b = _bots()
    stores = []
    entered = asyncio.Event()
    original = b.store.BotStore.__init__
    update = b.store.BotStore.update_settings
    def capture(self, ctx):
        original(self, ctx)
        stores.append(self)
    monkeypatch.setattr(b.store.BotStore, "__init__", capture)
    async def tracked(self, change):
        entered.set()
        return await update(self, change)
    monkeypatch.setattr(b.store.BotStore, "update_settings", tracked)
    host = await hosts_service.create_host(db_session, name="spiel", address="10.0.0.12", tags=["gameserver"])
    await db_session.commit()
    token = await _enable(client, db_session, test_settings)
    assert len(stores) == 1
    store = stores[0]
    async with store._lock:
        request = asyncio.create_task(client.put(
            f"/api/v1/ext/gameserver/servers/{host.id}/config", headers=_auth_header(token),
            json={"profile": "valheim-windows", "values": {}},
        ))
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert not request.done(), "Die Profil-Route schreibt an der gemeinsamen Sperre vorbei."
    response = await request
    assert response.status_code == 200, response.text
    assert (await store._ctx.settings.get())["servers"][host.id]["profile"] == "valheim-windows"
