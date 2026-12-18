"""Bots im Gameserver-Modul: Befehle, Vorlagen, Speicher, Anlegen gegen ein echtes Dateisystem, Seite und Server-Zuordnung."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from nodvard_deck.models import ExtensionRecord
from nodvard_deck.services import extensions as extensions_service
from nodvard_deck.services import hosts as hosts_service
from test_ext_gameserver import (
    REPO_EXTENSIONS_DIR,
    _auth_header,
    _bootstrap_owner,
)

from extension_test_support import enable_module

EXT_SRC = REPO_EXTENSIONS_DIR / "gameserver" / "src"


@pytest.fixture(autouse=True)
def _gameserver_on_path():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(EXT_SRC))
        yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_gameserver"):
            del sys.modules[name]


def _bots():
    from nodvard_deck_ext_gameserver.bots import (
        commands,
        executor,
        host,
        store,
        templates,
    )

    return SimpleNamespace(commands=commands, executor=executor, host=host, store=store, templates=templates)


def _spec(b, **over):
    values = {"name": "mein-bot", "base": "/home/u/nodvard-bots", "uid": 1000, "gid": 1000, "image": "python:3.13-slim"}
    return b.commands.RunSpec(**{**values, **over})


# --- Befehle ---------------------------------------------------------------------------------------------------------


def test_run_command_has_every_hardening_and_nothing_forbidden():
    b = _bots()
    argv = b.commands.run_container(_spec(b))
    joined = " ".join(argv)
    for wanted in (
        "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges:true", "--init", "--user 1000:1000",
        "--memory 512m", "--memory-swap 512m", "--cpus 1", "--pids-limit 256", "--restart unless-stopped",
        "--network nodvard-bot-mein-bot", "--env-file /home/u/nodvard-bots/mein-bot/.env",
        "-v /home/u/nodvard-bots/mein-bot/code:/app:ro", "-v /home/u/nodvard-bots/mein-bot/data:/data",
        "--label nodvard.bot=mein-bot", "HOME=/data/home",
    ):
        assert wanted in joined, wanted
    for forbidden in ("--privileged", "docker.sock", "--network host", "--network=host"):
        assert forbidden not in joined, forbidden
    assert not {"--cap-add", "-p", "--publish", "--pid", "--ipc", "--device", "--volumes-from"} & set(argv)
    assert argv[-3:] == ["python:3.13-slim", "sh", "/app/.start.sh"]
    assert not any("~" in word for word in argv)


def test_autostart_off_and_node_mount():
    b = _bots()
    off = b.commands.run_container(_spec(b, autostart=False))
    assert off[off.index("--restart") + 1] == "no"
    node = b.commands.run_container(_spec(b, node=True, image="node:22-slim"))
    assert "/home/u/nodvard-bots/mein-bot/data/node_modules:/app/node_modules" in node
    assert not any("node_modules" in word for word in b.commands.run_container(_spec(b)))


def test_spec_hash_follows_what_needs_applying():
    b = _bots()
    assert _spec(b).spec_hash() == _spec(b, uid=2000).spec_hash()
    assert _spec(b).spec_hash() != _spec(b, memory_mb=1024).spec_hash()
    assert _spec(b).spec_hash() != _spec(b, autostart=False).spec_hash()


@pytest.mark.parametrize("name", ["a", "mein-bot", "bot-1", "0bot", "a" * 31])
def test_valid_names(name):
    assert _bots().commands.NAME_RE.match(name)


@pytest.mark.parametrize("name", ["", "-bot", "Bot", "a:b", "a b", "a/b", "../x", "a" * 32, "ä", "a\n"])
def test_invalid_names(name):
    assert not _bots().commands.NAME_RE.match(name)


def test_base_must_be_absolute_and_not_a_system_folder():
    problem = _bots().commands.base_problem
    assert problem("/home/pi/nodvard-bots") is None
    for bad in ("~/nodvard-bots", "nodvard-bots", "/", "/etc/bots", "/var/lib/x", "/home/pi/../etc", "/home/pi/x/", "/home/$USER/x", "/home/pi/x\n", None, 7):
        assert problem(bad), bad


# --- Vorlagen --------------------------------------------------------------------------------------------------------


def test_four_templates_with_start_script_and_fixed_image():
    t = _bots().templates.TEMPLATES
    assert list(t) == ["python", "node", "discord-python", "discord-node"]
    for template in t.values():
        content, mode = template.files[".start.sh"]
        assert mode == "0755" and content.startswith("#!/bin/sh\nset -e\nmkdir -p /data/home /data/tmp /data/.cache")
        assert template.image in ("python:3.13-slim", "node:22-slim") and ":" in template.image
    assert t["python"].files["requirements.txt"][0] == "" and "main.py" in t["python"].files
    assert "discord.py" in t["discord-python"].files["requirements.txt"][0]
    assert "discord.js" in t["discord-node"].files["package.json"][0]
    assert json.loads(t["node"].files["package.json"][0])["dependencies"] == {}
    assert json.loads(t["discord-node"].files["package.json"][0])["dependencies"]["discord.js"]
    for key in ("discord-python", "discord-node"):
        assert "DISCORD_TOKEN" in "".join(c for c, _ in t[key].files.values())
        assert t[key].secret_names == ("DISCORD_TOKEN",)
    assert t["node"].node and t["discord-node"].node and not t["python"].node


def _run_node_start(tmp_path: Path, template_id: str, *, source_lock: str | None = None):
    app = tmp_path / "app"
    data = tmp_path / "data"
    bin_dir = tmp_path / "bin"
    for folder in (app, data, bin_dir):
        folder.mkdir(exist_ok=True)
    package = app / "package.json"
    if not package.exists():
        package.write_text('{"dependencies":{"fixture":"1"}}\n')
    lock = app / "package-lock.json"
    if source_lock is None:
        lock.unlink(missing_ok=True)
    else:
        lock.write_text(source_lock)
    log = tmp_path / "commands.log"
    (bin_dir / "npm").write_text(
        "#!/bin/sh\n"
        "echo npm-$1 >> \"$COMMAND_LOG\"\n"
        "if [ \"$1\" = ci ]; then\n"
        "  cmp \"$APP/package.json\" \"$DATA/package-lock.json\" >/dev/null || exit 1\n"
        "else\n"
        "  cp \"$APP/package.json\" \"$DATA/package-lock.json\"\n"
        "fi\n"
    )
    (bin_dir / "node").write_text("#!/bin/sh\necho node >> \"$COMMAND_LOG\"\n")
    for command in (bin_dir / "npm", bin_dir / "node"):
        command.chmod(0o755)
    start = _bots().templates.TEMPLATES[template_id].files[".start.sh"][0]
    script = tmp_path / "start.sh"
    script.write_text(start.replace("/app", str(app)).replace("/data", str(data)))
    script.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "APP": str(app),
        "DATA": str(data),
        "COMMAND_LOG": str(log),
    }
    result = subprocess.run([str(script)], capture_output=True, text=True, check=False, env=env)
    return result, package, data / "package-lock.json", log


@pytest.mark.parametrize("template_id", ["node", "discord-node"])
def test_node_start_reinstalls_after_manifest_change_without_source_lock(tmp_path, template_id):
    if sys.platform == "win32":
        pytest.skip("braucht eine POSIX-Shell")
    first, package, data_lock, log = _run_node_start(tmp_path, template_id)
    assert first.returncode == 0 and data_lock.is_file()
    package.write_text('{"dependencies":{"fixture":"2"}}\n')
    second, _, _, _ = _run_node_start(tmp_path, template_id)
    assert second.returncode == 0
    assert log.read_text().splitlines() == ["npm-install", "node", "npm-install", "node"]


@pytest.mark.parametrize("template_id", ["node", "discord-node"])
def test_node_start_uses_source_lock_and_stops_on_mismatch(tmp_path, template_id):
    if sys.platform == "win32":
        pytest.skip("braucht eine POSIX-Shell")
    package = '{"dependencies":{"fixture":"1"}}\n'
    matching, _, _, log = _run_node_start(tmp_path, template_id, source_lock=package)
    assert matching.returncode == 0
    assert log.read_text().splitlines() == ["npm-ci", "node"]

    mismatched, _, _, log = _run_node_start(tmp_path, template_id, source_lock="{}\n")
    assert mismatched.returncode != 0
    assert log.read_text().splitlines() == ["npm-ci", "node", "npm-ci"]


# --- Speicher --------------------------------------------------------------------------------------------------------


class _Settings:
    def __init__(self, data=None):
        self.data = dict(data or {})

    async def get(self):
        value = {k: v for k, v in self.data.items()}
        await asyncio.sleep(0)  # Wechsel erzwingen: ohne Sperre verlöre die zweite Änderung die erste
        return value

    async def set(self, values):
        await asyncio.sleep(0)
        self.data = dict(values)


async def test_parallel_changes_lose_nothing_and_keep_other_keys():
    b = _bots()
    settings = _Settings({"servers": {"h1": {"profile": "x"}}, "host_tag": "gameserver"})
    store = b.store.BotStore(SimpleNamespace(settings=settings))
    await asyncio.gather(*(store.add(f"bot-{i}", {"host_id": "h"}) for i in range(5)), store.set_base_dir("h", "/home/u/nodvard-bots"))
    assert sorted(settings.data["bots"]) == [f"bot-{i}" for i in range(5)]
    assert settings.data["servers"] == {"h1": {"profile": "x"}} and settings.data["host_tag"] == "gameserver"
    assert settings.data["bot_hosts"] == {"h": {"base_dir": "/home/u/nodvard-bots"}}


async def test_duplicate_and_invalid_names_are_refused():
    b = _bots()
    store = b.store.BotStore(SimpleNamespace(settings=_Settings()))
    await store.add("eins", {})
    with pytest.raises(ValueError, match="gibt es schon"):
        await store.add("eins", {})
    with pytest.raises(ValueError, match="Ungültiger"):
        await store.add("Zwei:x", {})


# --- Anlegen gegen ein echtes Dateisystem ----------------------------------------------------------------------------


class _LocalExec:
    """Führt die Dateibefehle wirklich aus (mkdir, install, tee, stat, chmod, rm); Docker und `id` werden gespielt."""

    def __init__(self, home: Path, *, uid=1000, docker=None):
        self.home = home
        self.uid = uid
        self.docker_handler = docker or (lambda argv: (0, "", ""))
        self.calls: list[list[str]] = []
        # ("container" | "network", Name) -> Wert des Labels nodvard.bot ("" = fremd)
        self.objects: dict[tuple[str, str], str] = {}
        self.run_labels: dict[tuple[str, str], str] = {}
        self.base_owner: int | None = None
        self.mode_shown: str | None = None

    async def run_argv(self, host, argv, *, stdin=None, timeout_s=60, log_command=None):
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "docker" and argv[1] in ("container", "network") and argv[2] == "inspect":
            kind, full = argv[1], argv[-1]
            if (kind, full) not in self.objects:
                error = (
                    f"Error response from daemon: network {full} not found"
                    if kind == "network" and "nodvard.run" in argv[-2] else f"Error: No such object: {full}"
                )
                return SimpleNamespace(exit_code=1, stdout="", stderr=error)
            value = self.run_labels.get((kind, full), "") if "nodvard.run" in argv[-2] else self.objects[(kind, full)] or "abc123"
            return SimpleNamespace(exit_code=0, stdout=value, stderr="")
        if argv[0] == "docker":
            code, out, err = self.docker_handler(argv)
            name = argv[argv.index("--name") + 1] if "--name" in argv else None
            if code == 0 and argv[1:3] == ["network", "create"]:
                self.objects[("network", argv[-1])] = argv[argv.index("--label") + 1].split("=", 1)[1]
                self.run_labels[("network", argv[-1])] = next((a.split("=", 1)[1] for a in argv if a.startswith("nodvard.run=")), "")
            if argv[1] == "run" and "-d" in argv and (code == 0 or getattr(self, "leak_container", False)):
                self.objects[("container", name)] = argv[argv.index("--label") + 1].split("=", 1)[1]
                self.run_labels[("container", name)] = next((a.split("=", 1)[1] for a in argv if a.startswith("nodvard.run=")), "")
            if argv[1:3] == ["network", "rm"]:
                self.objects.pop(("network", argv[-1]), None)
            if argv[1:3] == ["rm", "-f"]:
                self.objects.pop(("container", argv[-1]), None)
            if argv[1] == "run" and "--rm" in argv and code == 0:
                data = Path(argv[argv.index("-v") + 1].split(":")[0])
                (data / ".probe").touch()
            return SimpleNamespace(exit_code=code, stdout=out, stderr=err)
        if argv[:2] == ["id", "-u"]:
            return SimpleNamespace(exit_code=0, stdout=f"{self.uid}\n", stderr="")
        if argv[:2] == ["id", "-g"]:
            return SimpleNamespace(exit_code=0, stdout="1000\n", stderr="")
        done = subprocess.run(  # noqa: ASYNC221 - echte Dateibefehle, kurz
            argv, input=stdin, capture_output=True, text=True, check=False, env={**os.environ, "HOME": str(self.home)})
        out = done.stdout
        if argv[:3] == ["stat", "-c", "%u %a %F"] and done.returncode == 0:
            owner = self.base_owner if self.base_owner is not None else self.uid
            out = f"{owner} {out.split(maxsplit=1)[1]}"
        if argv[:3] == ["stat", "-c", "%a"] and self.mode_shown is not None:
            out = self.mode_shown + "\n"
        return SimpleNamespace(exit_code=done.returncode, stdout=out, stderr=done.stderr)

    def read_access(self, host, timeout_s=30):
        import contextlib

        return contextlib.nullcontext()


def _ctx(tmp_path, *, host=None, uid=1000, docker=None, settings=None):
    if sys.platform == "win32":
        pytest.skip("braucht POSIX-Dateibefehle (mkdir -m, install, tee)")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    host = host or SimpleNamespace(id="h1", name="bot-pi", display_name="bot-pi", tags=["bots"], os_family="linux")
    audit: list[dict] = []

    async def audit_log(**kwargs):
        audit.append(kwargs)

    settings = settings or _Settings({"bot_host_tag": "bots"})
    ctx = SimpleNamespace(
        exec=_LocalExec(home, uid=uid, docker=docker), settings=settings,
        hosts=SimpleNamespace(get=lambda _id: _async(host)), audit=SimpleNamespace(log=audit_log),
    )
    ctx.audit_calls = audit
    return ctx, home, host


async def _async(value):
    return value


def _req(**over):
    payload = {"name": "mein-bot", "template": "python", **over.pop("payload", {})}
    return SimpleNamespace(
        action_type=over.pop("action_type", "gameserver.bot_create"),
        host_ref=over.pop("host_ref", "h1"), payload=payload, proposed_by=SimpleNamespace(type="user", id="u1"),
    )


def _executor(ctx):
    b = _bots()
    store = b.store.BotStore(ctx)
    return b.executor.BotActionExecutor(ctx, store), store


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


async def test_create_lays_out_folder_with_exact_modes_and_starts_the_container(tmp_path):
    ctx, home, _ = _ctx(tmp_path)
    executor, store = _executor(ctx)
    result = await executor.execute(_req())
    assert result.success, result.error
    folder = home / "nodvard-bots" / "mein-bot"
    assert _mode(home / "nodvard-bots") == 0o700
    assert _mode(folder) == 0o700 and _mode(folder / "data") == 0o700 and _mode(folder / "code") == 0o755
    assert _mode(folder / ".env") == 0o600 and (folder / ".env").read_text() == ""
    assert _mode(folder / "bot.json") == 0o600
    assert json.loads((folder / "bot.json").read_text())["template"] == "python"
    assert _mode(folder / "code" / ".start.sh") == 0o755 and _mode(folder / "code" / "main.py") == 0o644
    assert "Hallo" in (folder / "code" / "main.py").read_text()
    assert not (folder / "data" / ".probe").exists()
    runs = [c for c in ctx.exec.calls if c[:2] == ["docker", "run"] and "-d" in c]
    assert len(runs) == 1 and f"{folder}/code:/app:ro" in " ".join(runs[0])
    network = next(c for c in ctx.exec.calls if c[:3] == ["docker", "network", "create"])
    run_label = next(a for a in runs[0] if a.startswith("nodvard.run="))
    assert len(run_label.split("=", 1)[1]) == 32
    assert network == ["docker", "network", "create", "--label", "nodvard.bot=mein-bot", "--label", run_label, "nodvard-bot-mein-bot"]
    bots = await store.bots()
    assert bots["mein-bot"]["state"] == "ready" and bots["mein-bot"]["host_id"] == "h1"
    assert bots["mein-bot"]["creation_id"] == result.detail["creation_id"] == run_label.split("=", 1)[1]
    assert bots["mein-bot"]["secret_names"] == []
    assert ctx.settings.data["bot_hosts"] == {"h1": {"base_dir": str(home / "nodvard-bots")}}
    assert ctx.audit_calls[0]["action"] == "gameserver.bot_create"


async def test_node_template_gets_empty_mount_points(tmp_path):
    ctx, home, _ = _ctx(tmp_path)
    executor, _ = _executor(ctx)
    assert (await executor.execute(_req(payload={"template": "discord-node"}))).success
    folder = home / "nodvard-bots" / "mein-bot"
    assert (folder / "code" / "node_modules").is_dir() and (folder / "data" / "node_modules").is_dir()
    assert _mode(folder / "data" / "node_modules") == 0o700


async def test_existing_folder_aborts_without_any_change(tmp_path):
    ctx, home, _ = _ctx(tmp_path)
    folder = home / "nodvard-bots" / "mein-bot"
    folder.mkdir(parents=True)
    (folder / "mein-code.py").write_text("wichtig")
    executor, store = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success and "überschreibt nie" in result.error
    assert _tree(home) == ["nodvard-bots", "nodvard-bots/mein-bot", "nodvard-bots/mein-bot/mein-code.py"]
    assert (folder / "mein-code.py").read_text() == "wichtig"
    assert await store.bots() == {}
    assert not any(c[:2] == ["docker", "run"] for c in ctx.exec.calls)


@pytest.mark.parametrize("fails", ["probe", "network", "start"])
async def test_every_failure_point_rolls_back(tmp_path, fails):
    def docker(argv):
        if fails == "probe" and argv[1] == "run" and "--rm" in argv:
            return 1, "", "touch: Permission denied"
        if fails == "network" and argv[1:3] == ["network", "create"]:
            return 1, "", "network failed"
        if fails == "start" and argv[1] == "run" and "-d" in argv:
            return 125, "", "image not found"
        return 0, "", ""

    ctx, home, _ = _ctx(tmp_path, docker=docker)
    executor, store = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success
    assert _tree(home) == []  # auch der selbst angelegte Basisordner ist wieder weg
    assert await store.bots() == {}
    calls = ctx.exec.calls
    assert ctx.exec.objects == {}
    assert result.detail.get("rollback_complete") is True
    if fails == "start":
        assert ["docker", "network", "rm", "nodvard-bot-mein-bot"] in calls
    if fails == "network":
        assert not any(c[:3] == ["docker", "network", "rm"] for c in calls)


async def test_lost_mkdir_status_leaves_base_unconfirmed(tmp_path):
    ctx, home, _ = _ctx(tmp_path)
    executor, store = _executor(ctx)
    original = ctx.exec.run_argv
    base = home / "nodvard-bots"

    async def lose_mkdir_status(host, argv, **kwargs):
        result = await original(host, argv, **kwargs)
        if argv[0] == "mkdir" and argv[-1] == str(base):
            assert result.exit_code == 0
            return SimpleNamespace(exit_code=-1, stdout="", stderr="", connection_lost=True)
        return result

    ctx.exec.run_argv = lose_mkdir_status
    result = await executor.execute(_req())
    assert not result.success and result.detail["rollback_complete"] is False
    assert str(base) in result.error and "nicht überprüfbar" in result.error
    assert base.is_dir() and await store.bots() == {}


@pytest.mark.parametrize("fails", ["remove", "inspect", "inspect-disconnected", "inspect-other-object", "inspect-ambiguous"])
async def test_failed_start_reports_network_left_without_bot_folder(tmp_path, fails):
    ctx, home, _ = _ctx(tmp_path, docker=lambda argv: (125, "", "start failed") if "-d" in argv else (0, "", ""))
    executor, store = _executor(ctx)
    original = ctx.exec.run_argv
    network = ("network", "nodvard-bot-mein-bot")

    async def fail_network_cleanup(host, argv, **kwargs):
        if fails.startswith("inspect") and argv[:3] == ["docker", "network", "inspect"] and "nodvard.run" in argv[-2]:
            error = {
                "inspect": "dial unix /var/run/docker.sock: no such file or directory",
                "inspect-disconnected": f"Error response from daemon: network {argv[-1]} not found",
                "inspect-other-object": "Error: No such object: anderes-netz",
                "inspect-ambiguous": f"Error: No such network: {argv[-1]}\nError: Permission denied",
            }[fails]
            lost = fails == "inspect-disconnected"
            return SimpleNamespace(exit_code=-1 if lost else 1, stdout="", stderr=error, connection_lost=lost)
        if fails == "remove" and argv[:3] == ["docker", "network", "rm"]:
            assert network in ctx.exec.objects
            return SimpleNamespace(exit_code=1, stdout="", stderr="network removal failed")
        return await original(host, argv, **kwargs)

    ctx.exec.run_argv = fail_network_cleanup
    result = await executor.execute(_req())
    assert not result.success
    assert await store.bots() == {}
    assert not (home / "nodvard-bots").exists()
    assert network in ctx.exec.objects
    assert result.detail.get("rollback_complete") is False


async def test_half_created_container_of_this_run_is_removed(tmp_path):
    ctx, home, _ = _ctx(tmp_path, docker=lambda argv: (125, "", "start failed") if "-d" in argv else (0, "", ""))
    ctx.exec.leak_container = True
    executor, _ = _executor(ctx)
    assert not (await executor.execute(_req())).success
    assert ["docker", "rm", "-f", "nodvard-bot-mein-bot"] in ctx.exec.calls and ctx.exec.objects == {}
    assert _tree(home) == []


@pytest.mark.parametrize("kind", ["container", "network"])
async def test_foreign_container_or_network_aborts_untouched(tmp_path, kind):
    ctx, home, _ = _ctx(tmp_path)
    ctx.exec.objects[(kind, "nodvard-bot-mein-bot")] = ""
    executor, store = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success and "nodvard-bot-mein-bot" in result.error
    assert not any(c[:2] == ["docker", "rm"] or c[:3] == ["docker", "network", "rm"] for c in ctx.exec.calls)
    assert not any(c[:2] == ["docker", "run"] for c in ctx.exec.calls)
    assert ctx.exec.objects == {(kind, "nodvard-bot-mein-bot"): ""}
    assert _tree(home) == [] and await store.bots() == {}


async def test_foreign_object_appearing_during_start_is_not_removed(tmp_path):
    def docker(argv):
        if argv[1:3] == ["network", "create"]:
            return 1, "", "network with name already exists"
        return 0, "", ""

    ctx, _, _ = _ctx(tmp_path, docker=docker)
    ctx.exec.objects[("network", "nodvard-bot-mein-bot")] = ""
    executor, _ = _executor(ctx)
    original = ctx.exec.run_argv
    seen = {"n": 0}

    async def hide_first(host, argv, **kw):
        if argv[:3] == ["docker", "network", "inspect"] and "{{.Id}}" in argv and seen["n"] == 0:
            seen["n"] += 1
            return SimpleNamespace(exit_code=1, stdout="", stderr="No such network")
        return await original(host, argv, **kw)

    ctx.exec.run_argv = hide_first
    assert not (await executor.execute(_req())).success
    assert not any(c[:3] == ["docker", "network", "rm"] for c in ctx.exec.calls)
    assert ("network", "nodvard-bot-mein-bot") in ctx.exec.objects


@pytest.mark.parametrize("problem", ["mode", "link", "owner"])
async def test_existing_base_folder_must_be_safe(tmp_path, problem):
    ctx, home, _ = _ctx(tmp_path)
    base = home / "nodvard-bots"
    if problem == "link":
        (home / "elsewhere").mkdir()
        base.symlink_to(home / "elsewhere")
    else:
        base.mkdir()
        base.chmod(0o777 if problem == "mode" else 0o755)
    if problem == "owner":
        ctx.exec.base_owner = 4242
    before = _tree(home)
    executor, store = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success and str(base) in result.error
    assert _tree(home) == before and await store.bots() == {}
    assert not any(c[:2] == ["docker", "run"] for c in ctx.exec.calls)


@pytest.mark.parametrize("mode", [0o700, 0o750, 0o755])
async def test_existing_base_folder_with_safe_mode_is_used(tmp_path, mode):
    ctx, home, _ = _ctx(tmp_path)
    (home / "nodvard-bots").mkdir()
    (home / "nodvard-bots").chmod(mode)
    executor, _ = _executor(ctx)
    assert (await executor.execute(_req())).success


async def test_folder_appearing_after_the_check_is_never_overwritten(tmp_path):
    ctx, home, _ = _ctx(tmp_path)
    folder = home / "nodvard-bots" / "mein-bot"

    original = ctx.exec.run_argv

    async def late(host, argv, **kw):
        if argv[0] == "mkdir" and argv[-1] == str(folder):
            folder.mkdir()
            (folder / "fremd.txt").write_text("wichtig")
        return await original(host, argv, **kw)

    ctx.exec.run_argv = late
    executor, store = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success
    assert (folder / "fremd.txt").read_text() == "wichtig" and _tree(folder) == ["fremd.txt"]
    assert await store.bots() == {}


async def test_wrong_file_mode_after_creating_aborts_and_rolls_back(tmp_path):
    ctx, home, _ = _ctx(tmp_path)
    ctx.exec.mode_shown = "644"
    executor, store = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success and "Modus 644 statt 600" in result.error
    assert _tree(home) == [] and await store.bots() == {}
    assert not any(c[:2] == ["docker", "run"] for c in ctx.exec.calls)


async def test_profile_save_and_bot_create_lose_nothing_together():
    b = _bots()
    settings = _Settings({"bot_host_tag": "bots"})
    store = b.store.BotStore(SimpleNamespace(settings=settings))

    def save_profile(values):
        values["servers"] = {"h1": {"profile": "valheim-windows"}}

    await asyncio.gather(store.add("bot-eins", {"host_id": "h"}), store.update_settings(save_profile), store.add("bot-zwei", {"host_id": "h"}))
    assert sorted(settings.data["bots"]) == ["bot-eins", "bot-zwei"]
    assert settings.data["servers"] == {"h1": {"profile": "valheim-windows"}}


async def test_rollback_keeps_a_base_folder_that_already_existed(tmp_path):
    ctx, home, _ = _ctx(tmp_path, docker=lambda argv: (1, "", "kaputt") if argv[1] == "run" else (0, "", ""))
    (home / "nodvard-bots").mkdir()
    (home / "nodvard-bots" / "anderer-bot").mkdir()
    executor, _ = _executor(ctx)
    assert not (await executor.execute(_req())).success
    assert _tree(home) == ["nodvard-bots", "nodvard-bots/anderer-bot"]


async def test_cancel_during_start_still_rolls_back(tmp_path):
    started = asyncio.Event()

    def docker(argv):
        return 0, "", ""

    ctx, home, _ = _ctx(tmp_path, docker=docker)
    original = ctx.exec.run_argv

    async def slow(host, argv, **kw):
        if argv[:2] == ["docker", "network"] and argv[2] == "create":
            started.set()
            await asyncio.sleep(30)
        return await original(host, argv, **kw)

    ctx.exec.run_argv = slow
    executor, _ = _executor(ctx)
    task = asyncio.ensure_future(executor.execute(_req()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _tree(home) == []


async def test_root_access_is_refused(tmp_path):
    ctx, home, _ = _ctx(tmp_path, uid=0)
    executor, _ = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success and "root-Zugang" in result.error
    assert _tree(home) == []


async def test_windows_host_and_wrong_tag_are_refused(tmp_path):
    win = SimpleNamespace(id="h1", name="w", display_name="w", tags=["bots"], os_family="windows")
    ctx, _, _ = _ctx(tmp_path, host=win)
    executor, _ = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success and "nur auf Linux-Servern" in result.error
    untagged = SimpleNamespace(id="h1", name="w", display_name="w", tags=["gameserver"], os_family="linux")
    ctx, _, _ = _ctx(tmp_path, host=untagged)
    executor, _ = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success and "nicht als Bot-Server markiert" in result.error
    assert not ctx.exec.calls


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [("permission denied while trying to connect", "nicht frei benutzen"), ("docker: command not found", "Docker nicht erreichbar")],
)
async def test_docker_without_access_or_missing_is_refused(tmp_path, stderr, expected):
    ctx, home, _ = _ctx(tmp_path, docker=lambda argv: (1, "", stderr))
    executor, _ = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success and expected in result.error.replace("ist nicht", "nicht").replace("Docker ist nicht erreichbar", "Docker nicht erreichbar")
    assert not any(c[0] == "sudo" for c in ctx.exec.calls)
    assert _tree(home) == []


@pytest.mark.parametrize(
    "payload",
    [{"name": "Bad Name"}, {"template": "ruby"}, {"memory_mb": 64}, {"memory_mb": 99999}, {"cpus": 0}, {"cpus": 9}, {"autostart": "ja"}, {"memory_mb": True}],
)
async def test_invalid_requests_change_nothing(tmp_path, payload):
    ctx, home, _ = _ctx(tmp_path)
    executor, _ = _executor(ctx)
    assert not (await executor.execute(_req(payload=payload))).success
    assert not ctx.exec.calls and _tree(home) == []


async def test_existing_bot_name_is_refused(tmp_path):
    ctx, _, _ = _ctx(tmp_path, settings=_Settings({"bot_host_tag": "bots", "bots": {"mein-bot": {"host_id": "h1"}}}))
    executor, _ = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success and "gibt es schon" in result.error


async def test_stored_base_folder_is_used_and_checked(tmp_path):
    ctx, _, _ = _ctx(tmp_path, settings=_Settings({"bot_host_tag": "bots", "bot_hosts": {"h1": {"base_dir": "/etc/bots"}}}))
    executor, _ = _executor(ctx)
    result = await executor.execute(_req())
    assert not result.success and "Systemordner" in result.error


async def test_no_value_leaves_the_machine_through_a_shell(tmp_path):
    ctx, _, _ = _ctx(tmp_path)
    executor, _ = _executor(ctx)
    assert (await executor.execute(_req())).success
    shells = [c for c in ctx.exec.calls if c[0] in ("sh", "bash") and c != ["sh", "-c", 'printf %s "$HOME"']]
    assert shells == []


# --- Seite und Server-Zuordnung --------------------------------------------------------------------------------------


async def _enable(client, db_session, test_settings):
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    token = await _bootstrap_owner(client)
    enabled = await enable_module(client, "/api/v1/extensions/gameserver/enable", headers=_auth_header(token))
    assert enabled.status_code == 200, enabled.text
    return token


async def test_bots_page_is_registered_after_enabling(client, db_session, test_settings):
    token = await _enable(client, db_session, test_settings)
    pages = [p for p in (await client.get("/api/v1/pages", headers=_auth_header(token))).json() if p["ext_id"] == "gameserver"]
    by_id = {p["path"]: p for p in pages}
    assert set(by_id) == {"/gameservers", "/bots"}
    assert by_id["/gameservers"]["component"] == "GameServerPage" and by_id["/bots"]["component"] == "BotsPage"
    assert by_id["/gameservers"]["nav_order"] < by_id["/bots"]["nav_order"]
    assert by_id["/gameservers"]["nav_section"] == by_id["/bots"]["nav_section"]
    bundle = await client.get("/api/v1/extensions/gameserver/frontend/index.js")
    assert "BotsPage" in bundle.text and "GameServerPage" in bundle.text

    await client.post("/api/v1/extensions/gameserver/disable", headers=_auth_header(token))
    after = (await client.get("/api/v1/pages", headers=_auth_header(token))).json()
    assert not [p for p in after if p["ext_id"] == "gameserver"]


async def test_page_needs_hosts_read(client, db_session, test_settings):
    token = await _enable(client, db_session, test_settings)
    pages = (await client.get("/api/v1/pages", headers=_auth_header(token))).json()
    bots = next(p for p in pages if p["ext_id"] == "gameserver" and p["path"] == "/bots")
    assert bots["permissions"] == ["hosts.read"]


async def test_host_tags_keep_game_servers_and_bots_apart(client, db_session, test_settings):
    only_bots = await hosts_service.create_host(db_session, name="nur-bots", address="10.0.0.1", tags=["bots"])
    only_game = await hosts_service.create_host(db_session, name="nur-spiel", address="10.0.0.2", tags=["gameserver"])
    both = await hosts_service.create_host(db_session, name="beides", address="10.0.0.3", tags=["gameserver", "bots"])
    windows = await hosts_service.create_host(db_session, name="win", address="10.0.0.4", tags=["bots"], os_family="windows")
    for host in (only_bots, only_game, both, windows):
        host.status = "down"
    await db_session.commit()
    token = await _enable(client, db_session, test_settings)
    auth = _auth_header(token)

    game = {s["host_id"] for s in (await client.get("/api/v1/ext/gameserver/servers", headers=auth)).json()}
    assert game == {only_game.id, both.id}
    bots = (await client.get("/api/v1/ext/gameserver/bots", headers=auth)).json()
    assert {h["host_id"] for h in bots["hosts"]} == {only_bots.id, both.id}
    assert bots["tag"] == "bots" and bots["bots"] == []

    # Nur markierte Linux-Server: andere Hosts bekommen keinen Befehl.
    for host in (only_game, windows):
        res = await client.post(f"/api/v1/ext/gameserver/bots/hosts/{host.id}/check", headers=auth)
        assert res.status_code == 404, host.name
        res = await client.post(
            "/api/v1/ext/gameserver/bots", headers=auth, json={"name": "x", "template": "python", "host_id": host.id},
        )
        assert res.status_code == 404, host.name


async def test_custom_tag_applies_only_to_bots(client, db_session, test_settings):
    custom = await hosts_service.create_host(db_session, name="eigener-tag", address="10.0.0.5", tags=["botserver"])
    await db_session.commit()
    token = await _enable(client, db_session, test_settings)
    record = await db_session.get(ExtensionRecord, "gameserver")
    record.settings = {"bot_host_tag": "botserver"}
    await db_session.flush()
    bots = (await client.get("/api/v1/ext/gameserver/bots", headers=_auth_header(token))).json()
    assert [h["host_id"] for h in bots["hosts"]] == [custom.id] and bots["tag"] == "botserver"
    games = (await client.get("/api/v1/ext/gameserver/servers", headers=_auth_header(token))).json()
    assert games == []


async def test_create_validates_before_proposing(client, db_session, test_settings):
    host = await hosts_service.create_host(db_session, name="bot-pi", address="10.0.0.1", tags=["bots"])
    await db_session.commit()
    token = await _enable(client, db_session, test_settings)
    auth = _auth_header(token)
    body = {"name": "mein-bot", "template": "python", "host_id": host.id}
    assert (await client.post("/api/v1/ext/gameserver/bots", headers=auth, json={**body, "name": "Falsch!"})).status_code == 422
    assert (await client.post("/api/v1/ext/gameserver/bots", headers=auth, json={**body, "template": "ruby"})).status_code == 422
    assert (await client.post("/api/v1/ext/gameserver/bots", headers=auth, json={**body, "memory_mb": 1})).status_code == 422
    assert (await client.post("/api/v1/ext/gameserver/bots", headers=auth, json={**body, "extra": 1})).status_code == 422
    record = await db_session.get(ExtensionRecord, "gameserver")
    record.settings = {"bots": {"mein-bot": {"host_id": host.id}}}
    await db_session.flush()
    assert (await client.post("/api/v1/ext/gameserver/bots", headers=auth, json=body)).status_code == 409


async def test_viewer_cannot_create_bots(client, db_session, test_settings):
    token = await _enable(client, db_session, test_settings)
    res = await client.post("/api/v1/ext/gameserver/bots", json={"name": "x", "template": "python", "host_id": "h"})
    assert res.status_code in (401, 403)
    assert token
