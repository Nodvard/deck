"""Dateien der Bots im Dateimanager: Pfadprüfung, Sperren und Grenzen gegen einen echten SFTP-Server."""
from __future__ import annotations

import os
import stat
import sys
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_ext_gameserver_bots import EXT_SRC, _auth_header, _enable, _Settings

from extension_test_support import enable_module

SECRET = "TOKEN=wert-aus-der-env"


@pytest.fixture(autouse=True)
def _path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_SRC))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_gameserver"):
            del sys.modules[name]


def _files():
    from nodvard_deck_ext_gameserver.bots import files

    return files


# --- Pfad zerlegen ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["", ".", "/", "//", "/./"])
def test_root_paths(path):
    assert _files().locate(path) == _files().Location()


def test_path_is_split_into_bot_area_and_rest():
    f = _files()
    assert f.locate("/eins") == f.Location("eins")
    assert f.locate(PurePosixPath("/eins/code/src/main.py")) == f.Location("eins", "code", ("src", "main.py"))
    assert f.locate("/eins/data/node_modules/x") == f.Location("eins", "data", ("node_modules", "x"))


@pytest.mark.parametrize("path", [
    "/eins/code/../../zwei/code/x", "/eins/..", "/../etc/passwd", "/eins/code/..", "/eins/code/a\x00b", "/eins/code/a\nb",
    "/eins/code/a\x7fb", "/eins/code/" + "n" * 256, "/eins/code/" + "/".join(["d"] * 33), "/eins/code/" + "x/" * 2100,
    "/eins/code/" + "/".join(["n" * 250] * 20),
])
def test_paths_that_leave_or_break_the_tree_are_refused(path):
    with pytest.raises(HTTPException) as refused:
        _files().locate(path)
    assert refused.value.status_code == 400


@pytest.mark.parametrize("path", [
    "/eins/.env", "/eins/bot.json", "/eins/code/.env", "/eins/code/bot.json", "/eins/data/sub/.env", "/eins/data/.env/x",
    "/eins/code/sub/bot.json", "/eins/code/node_modules", "/eins/code/node_modules/pkg/index.js",
])
def test_locked_names_are_refused_at_every_level(path):
    with pytest.raises(HTTPException) as refused:
        _files().locate(path)
    assert refused.value.status_code == 403


@pytest.mark.parametrize("path", ["/etc/passwd", "/Eins/code", "/eins;id/code", "/eins/andere", "/eins/Code/x", "/home/u/.ssh/id"])
def test_paths_outside_code_and_data_of_a_bot_do_not_exist(path):
    with pytest.raises(FileNotFoundError):
        _files().locate(path)


# --- Gegen den echten SFTP-Server ------------------------------------------------------------------------------------


async def _setup(client, db_session, test_settings, local_ssh_server, *, tags=("bots",)):
    from nodvard_deck.models import ExtensionRecord
    from nodvard_deck.services import hosts as hosts_service

    address, port, username, password, root = local_ssh_server
    host = await hosts_service.create_host(db_session, name="bot-pi", address=address, tags=list(tags))
    await hosts_service.add_credential(
        db_session, test_settings, host_id=host.id, kind="ssh_password", username=username, port=port, secret_value=password,
    )
    host.status = "up"
    await db_session.commit()
    token = await _enable(client, db_session, test_settings)
    record = await db_session.get(ExtensionRecord, "gameserver")
    record.settings = {
        "bots": {
            "eins": {"name": "eins", "host_id": host.id, "template": "python", "state": "ready"},
            "zwei": {"name": "zwei", "host_id": "anderer-server", "template": "python", "state": "ready"},
        },
        "bot_hosts": {host.id: {"base_dir": "/bots"}},
    }
    await db_session.commit()
    for name in ("eins", "zwei"):
        (root / "bots" / name / "code" / "src").mkdir(parents=True)
        (root / "bots" / name / "data").mkdir()
        (root / "bots" / name / ".env").write_text(SECRET)
        (root / "bots" / name / "bot.json").write_text("{}")
    (root / "bots" / "eins" / "code" / "main.py").write_text("print('hallo')\n")
    (root / "bots" / "eins" / "code" / "src" / "util.py").write_text("x = 1\n")
    (root / "bots" / "zwei" / "code" / "fremd.py").write_text("fremder Bot\n")
    (root / "outside.txt").write_text("außerhalb\n")
    return SimpleNamespace(
        host=host, auth=_auth_header(token), root=root, bot=root / "bots" / "eins", record=record,
        base=f"/api/v1/files/gs-bots:{host.id}",
    )


async def _names(client, env, path):
    response = await client.get(f"{env.base}/list", params={"path": path}, headers=env.auth)
    assert response.status_code == 200, response.text
    return [item["name"] for item in response.json()["items"]]


async def _download(client, env, path, **headers):
    return await client.get(f"{env.base}/download", params={"path": path}, headers={**env.auth, **headers})


async def test_source_appears_for_the_bot_server_only(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    sources = (await client.get("/api/v1/files/sources", headers=env.auth)).json()
    mine = [s for s in sources if s["source_id"].startswith("gs-bots:")]
    assert [s["source_id"] for s in mine] == [f"gs-bots:{env.host.id}"] and mine[0]["label"] == "Bots auf bot-pi"
    assert mine[0]["caps"]["write"] is True and mine[0]["caps"]["remove"] is True and mine[0]["caps"]["search"] is False


async def test_source_is_gone_when_the_server_loses_its_mark(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    env.record.settings = {**env.record.settings, "bot_host_tag": "andere"}
    await db_session.commit()
    sources = (await client.get("/api/v1/files/sources", headers=env.auth)).json()
    assert not [s for s in sources if s["source_id"].startswith("gs-bots:")]
    assert (await client.get(f"{env.base}/list", params={"path": "/"}, headers=env.auth)).status_code == 404


async def test_tree_shows_only_bots_of_this_server_and_their_two_folders(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    assert await _names(client, env, "/") == ["eins"]
    assert await _names(client, env, "/eins") == ["code", "data"]
    assert await _names(client, env, "/eins/code") == ["src", "main.py"]
    assert await _names(client, env, "/eins/code/src") == ["util.py"]
    stat_entry = await client.get(f"{env.base}/stat", params={"path": "/eins/code/main.py"}, headers=env.auth)
    assert stat_entry.json()["path"] == "/eins/code/main.py" and stat_entry.json()["size"] == 15


async def test_file_is_downloaded_whole_and_in_ranges(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    whole = await _download(client, env, "/eins/code/main.py")
    assert whole.status_code == 200 and whole.text == "print('hallo')\n"
    part = await _download(client, env, "/eins/code/main.py", Range="bytes=7-11")
    assert part.status_code == 206 and part.text == "hallo"


async def test_bot_of_another_server_is_unknown_here(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    for path in ("/zwei", "/zwei/code", "/zwei/code/fremd.py"):
        listed = await client.get(f"{env.base}/list", params={"path": path}, headers=env.auth)
        assert listed.status_code == 404, path
    assert (await _download(client, env, "/zwei/code/fremd.py")).status_code == 404


@pytest.mark.parametrize("path", ["/eins/.env", "/eins/bot.json", "/eins/code/.env", "/eins/data/tief/.env"])
async def test_env_and_metadata_cannot_be_read(client, db_session, test_settings, local_ssh_server, path):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    (env.bot / "code" / ".env").write_text(SECRET)
    (env.bot / "data" / "tief").mkdir()
    (env.bot / "data" / "tief" / ".env").write_text(SECRET)
    for route in ("download", "stat", "list"):
        response = await client.get(f"{env.base}/{route}", params={"path": path}, headers=env.auth)
        assert response.status_code == 403 and SECRET not in response.text, route


async def test_listing_hides_locked_names_links_and_special_files(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    code, data = env.bot / "code", env.bot / "data"
    (code / ".env").write_text(SECRET)
    (code / "bot.json").write_text("{}")
    (code / "node_modules").mkdir()
    (code / "link.py").symlink_to("main.py")
    (code / "zeile\nzwei").write_text("x")
    os.mkfifo(data / "pipe")
    (data / "node_modules").mkdir()
    (data / "db.sqlite").write_bytes(b"\x00" * 8)
    assert await _names(client, env, "/eins/code") == ["src", "main.py"]
    assert await _names(client, env, "/eins/data") == ["node_modules", "db.sqlite"]


async def test_links_are_refused_wherever_they_stand(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    data = env.bot / "data"
    (data / "datei-link").symlink_to(env.root / "outside.txt")
    (data / "nachbar").symlink_to(env.root / "bots" / "zwei" / "code")
    (data / "eigener").symlink_to(env.bot / "code" / "main.py")
    for path in ("/eins/data/datei-link", "/eins/data/nachbar", "/eins/data/nachbar/fremd.py", "/eins/data/eigener"):
        for route in ("download", "stat", "list"):
            response = await client.get(f"{env.base}/{route}", params={"path": path}, headers=env.auth)
            assert response.status_code == 403, (route, path, response.text)
            assert "außerhalb" not in response.text and "fremder Bot" not in response.text


async def test_linked_bot_folder_or_area_is_refused(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    bots = dict(env.record.settings["bots"])
    for name in ("drei", "vier"):
        bots[name] = {"name": name, "host_id": env.host.id, "template": "python", "state": "ready"}
    env.record.settings = {**env.record.settings, "bots": bots}
    await db_session.commit()
    (env.root / "bots" / "drei").symlink_to(env.root / "bots" / "zwei")
    (env.root / "bots" / "vier").mkdir()
    (env.root / "bots" / "vier" / "code").symlink_to(env.root / "bots" / "zwei" / "code")
    for path in ("/drei/code", "/drei/code/fremd.py", "/vier/code", "/vier/code/fremd.py"):
        response = await client.get(f"{env.base}/list", params={"path": path}, headers=env.auth)
        assert response.status_code == 403, (path, response.text)
        assert (await _download(client, env, path)).status_code == 403


async def test_special_files_are_never_opened(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    os.mkfifo(env.bot / "data" / "pipe")
    for route in ("download", "stat"):
        response = await client.get(f"{env.base}/{route}", params={"path": "/eins/data/pipe"}, headers=env.auth)
        assert response.status_code == 403, response.text


async def test_download_has_a_size_limit(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    monkeypatch.setattr(_files(), "MAX_READ_BYTES", 10)
    (env.bot / "data" / "passt.bin").write_bytes(b"a" * 10)
    (env.bot / "data" / "gross.bin").write_bytes(b"a" * 11)
    assert (await _download(client, env, "/eins/data/passt.bin")).content == b"a" * 10
    assert (await _download(client, env, "/eins/data/gross.bin")).status_code == 413


async def test_folder_continues_after_the_page_limit(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    monkeypatch.setattr(_files(), "MAX_ENTRIES", 3)
    for index in range(3):
        (env.bot / "data" / f"d{index}").write_text("x")
    assert len(await _names(client, env, "/eins/data")) == 3
    (env.bot / "data" / "d3").write_text("x")
    response = await client.get(f"{env.base}/list", params={"path": "/eins/data"}, headers=env.auth)
    assert response.status_code == 200
    page = response.json()
    assert [entry["name"] for entry in page["items"]] == ["d0", "d1", "d2"]
    assert page["total"] == 4 and page["next_cursor"]
    (env.bot / "data" / "aaa").write_text("x")
    response = await client.get(
        f"{env.base}/list", params={"path": "/eins/data", "cursor": page["next_cursor"]}, headers=env.auth,
    )
    assert response.status_code == 200
    assert [entry["name"] for entry in response.json()["items"]] == ["d3"]
    assert response.json()["next_cursor"] is None
    assert response.json()["total"] == 4
    response = await client.get(
        f"{env.base}/list", params={"path": "/eins/data", "paged": "true"}, headers=env.auth,
    )
    assert response.status_code == 200
    assert response.json()["total"] == 5
    assert [entry["name"] for entry in response.json()["items"]] == ["aaa", "d0", "d1", "d2", "d3"]


@pytest.mark.parametrize("swap,status", [("device", 403), ("bigger", 413)])
async def test_file_swapped_after_the_check_is_not_delivered(client, db_session, test_settings, local_ssh_server, monkeypatch, swap, status):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    f = _files()
    monkeypatch.setattr(f, "MAX_READ_BYTES", 100)
    target = env.bot / "data" / "log.txt"
    target.write_text("harmlos")
    checked = f.resolve

    calls = []

    async def resolve_then_swap(sftp, base, location):
        result = await checked(sftp, base, location)
        calls.append(location)
        if len(calls) < 2:
            return result
        target.unlink()
        if swap == "device":
            target.symlink_to("/dev/null")
        else:
            target.write_bytes(b"b" * 101)
        return result

    monkeypatch.setattr(f, "resolve", resolve_then_swap)
    response = await _download(client, env, "/eins/data/log.txt")
    assert response.status_code == status, response.text


async def test_listing_a_file_and_downloading_a_folder_are_refused(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    listed = await client.get(f"{env.base}/list", params={"path": "/eins/code/main.py"}, headers=env.auth)
    assert listed.status_code == 400 and listed.json()["detail"] == "Das ist kein Ordner."
    for path in ("/eins/code/src", "/eins/code", "/eins", "/"):
        assert (await _download(client, env, path)).status_code == 400, path
    for route in ("stat", "download"):
        assert (await client.get(f"{env.base}/{route}", params={"path": "/zwei"}, headers=env.auth)).status_code == 404


async def test_missing_file_is_a_plain_404(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    for path in ("/eins/code/fehlt.py", "/eins/code/main.py/unter", "/eins/code/fehlt/x"):
        response = await _download(client, env, path)
        assert response.status_code == 404 and str(env.root) not in response.text, response.text


async def test_file_permission_alone_does_not_open_the_source(client, db_session, test_settings, local_ssh_server):
    from test_ext_gameserver_profiles import _viewer_headers

    env = await _setup(client, db_session, test_settings, local_ssh_server)
    viewer = await _viewer_headers(client, db_session)
    sources = await client.get("/api/v1/files/sources", headers=viewer)
    assert sources.status_code == 200 and not [s for s in sources.json() if s["source_id"].startswith("gs-bots:")]
    for route in ("download", "list", "stat"):
        response = await client.get(f"{env.base}/{route}", params={"path": "/eins/code/main.py"}, headers=viewer)
        assert response.status_code == 403 and "hallo" not in response.text
    for call in _changes(client, env, viewer):
        assert (await call).status_code == 403
    assert _tree(env.bot / "code") == ["main.py", "src", "src/util.py"]


# --- Schreiben, nur in code/ ------------------------------------------------------------------------------------------


def _tree(folder):
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))


def _upload(client, env, path, content=b"neu", auth=None):
    return client.post(f"{env.base}/upload", params={"path": path}, headers=auth or env.auth, content=content)


def _post(client, env, route, auth=None, **body):
    return client.post(f"{env.base}/{route}", headers=auth or env.auth, json=body)


def _changes(client, env, auth=None, base="/eins/code"):
    return [
        _upload(client, env, f"{base}/main.py", auth=auth),
        _upload(client, env, f"{base}/neu.py", auth=auth),
        _post(client, env, "mkdir", auth, path=f"{base}/neu"),
        _post(client, env, "rename", auth, src=f"{base}/main.py", dst=f"{base}/anders.py"),
        _post(client, env, "remove", auth, path=f"{base}/main.py", recursive=True),
    ]


async def _audit(db_session, action):
    from nodvard_deck.models import AuditEntry
    from sqlalchemy import select

    return list((await db_session.execute(select(AuditEntry).where(AuditEntry.action == action))).scalars())


async def _add_bot(db_session, env, name):
    bots = {**env.record.settings["bots"], name: {"name": name, "host_id": env.host.id, "template": "python", "state": "ready"}}
    env.record.settings = {**env.record.settings, "bots": bots}
    await db_session.commit()
    (env.root / "bots" / name / "code").mkdir(parents=True)
    (env.root / "bots" / name / "data").mkdir()


async def test_new_file_is_written_with_plain_mode_and_logged(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    response = await _upload(client, env, "/eins/code/src/neu.py", b"GEHEIMER_INHALT = 1\n")
    assert response.status_code == 200, response.text
    assert response.json()["path"] == "/eins/code/src/neu.py" and "Neustart" in response.json()["metadata"]["notice"]
    written = env.bot / "code" / "src" / "neu.py"
    assert written.read_bytes() == b"GEHEIMER_INHALT = 1\n" and stat.S_IMODE(written.stat().st_mode) == 0o644
    assert _tree(env.bot / "code") == ["main.py", "src", "src/neu.py", "src/util.py"]
    (entry,) = await _audit(db_session, "gameserver.bot_file_create")
    assert entry.target_id == env.host.id and entry.detail["bot"] == "eins" and entry.detail["path"] == "/eins/code/src/neu.py"
    assert "GEHEIMER_INHALT" not in str(entry.detail)
    (core,) = await _audit(db_session, "files.upload")
    assert core.actor_type == "user" and core.detail == {"path": "/eins/code/src/neu.py"}


async def test_existing_file_is_replaced_and_keeps_its_mode(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    start = env.bot / "code" / ".start.sh"
    start.write_text("alt\n")
    start.chmod(0o755)
    assert (await _upload(client, env, "/eins/code/.start.sh", b"neu\n")).status_code == 200
    assert start.read_text() == "neu\n" and stat.S_IMODE(start.stat().st_mode) == 0o755
    assert _tree(env.bot / "code") == [".start.sh", "main.py", "src", "src/util.py"]
    assert len(await _audit(db_session, "gameserver.bot_file_change")) == 1
    assert not await _audit(db_session, "gameserver.bot_file_create")


async def test_replacing_drops_setuid_bits(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    tool = env.bot / "code" / "tool"
    tool.write_text("alt")
    tool.chmod(0o6755)
    assert (await _upload(client, env, "/eins/code/tool")).status_code == 200
    assert stat.S_IMODE(tool.stat().st_mode) == 0o755


async def test_temporary_name_is_random_and_never_opens_what_is_already_there(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    code = env.bot / "code"
    (code / ".deck-fest.tmp").write_text("fremd")
    assert (await _upload(client, env, "/eins/code/main.py")).status_code == 200
    assert (code / ".deck-fest.tmp").read_text() == "fremd"
    monkeypatch.setattr(_files().secrets, "token_hex", lambda size: "fest")
    (code / ".deck-fest.tmp").unlink()
    (code / ".deck-fest.tmp").symlink_to(env.root / "outside.txt")
    assert (await _upload(client, env, "/eins/code/main.py", b"zweiter")).status_code != 200
    assert (env.root / "outside.txt").read_text() == "außerhalb\n" and (code / "main.py").read_text() == "neu"


async def test_announced_size_over_the_limit_is_refused_before_anything_is_touched(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    f = _files()
    monkeypatch.setattr(f, "MAX_WRITE_BYTES", 5)
    looked = []
    checked = f._lstat

    async def spy(sftp, path):
        looked.append(path)
        return await checked(sftp, path)

    monkeypatch.setattr(f, "_lstat", spy)
    assert (await _upload(client, env, "/eins/code/gross.py", b"123456")).status_code == 413
    assert looked == []
    assert (await _upload(client, env, "/eins/code/passt.py", b"12345")).status_code == 200
    assert len(looked) == 1


async def test_stream_over_the_limit_leaves_the_old_file_and_no_rest(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    monkeypatch.setattr(_files(), "MAX_WRITE_BYTES", 5)

    async def body():
        yield b"1234"
        yield b"5678"

    response = await client.post(f"{env.base}/upload", params={"path": "/eins/code/main.py"}, headers=env.auth, content=body())
    assert response.status_code == 413, response.text
    assert (env.bot / "code" / "main.py").read_text() == "print('hallo')\n"
    assert _tree(env.bot / "code") == ["main.py", "src", "src/util.py"]
    assert not await _audit(db_session, "gameserver.bot_file_change")


@pytest.mark.parametrize("base,status", [
    ("/eins/data", {403}), ("/zwei/code", {404}), ("/eins", {403, 404}), ("", {403, 404}), ("/eins/code/node_modules", {403}),
])
async def test_nothing_changes_outside_code_of_a_bot_of_this_server(client, db_session, test_settings, local_ssh_server, base, status):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    for folder in (env.bot / "data", env.root / "bots" / "zwei" / "code", env.bot / "code" / "node_modules"):
        (folder / "main.py").parent.mkdir(exist_ok=True)
        (folder / "main.py").write_text("bleibt\n")
    before = _tree(env.root)
    for call in _changes(client, env, base=base):
        response = await call
        assert response.status_code in status, response.text
    assert _tree(env.root) == before
    assert (env.bot / "data" / "main.py").read_text() == "bleibt\n"


@pytest.mark.parametrize("name", [".env", "bot.json"])
async def test_locked_names_cannot_be_written_created_removed_or_used_as_a_new_name(client, db_session, test_settings, local_ssh_server, name):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    (env.bot / "code" / name).write_text(SECRET)
    calls = [
        _upload(client, env, f"/eins/code/{name}"), _upload(client, env, f"/eins/{name}"),
        _upload(client, env, f"/eins/code/src/{name}"),
        _post(client, env, "mkdir", path=f"/eins/code/{name}"),
        _post(client, env, "rename", src="/eins/code/main.py", dst=f"/eins/code/{name}"),
        _post(client, env, "rename", src="/eins/code/main.py", dst=f"/eins/code/src/{name}"),
        _post(client, env, "rename", src=f"/eins/code/{name}", dst="/eins/code/offen.txt"),
        _post(client, env, "remove", path=f"/eins/code/{name}"), _post(client, env, "remove", path=f"/eins/{name}"),
    ]
    for call in calls:
        assert (await call).status_code == 403
    assert (env.bot / "code" / name).read_text() == SECRET and (env.bot / name).exists()
    assert _tree(env.bot / "code") == sorted([name, "main.py", "src", "src/util.py"])


async def test_code_folder_itself_cannot_be_removed_or_renamed(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    assert (await _post(client, env, "remove", path="/eins/code", recursive=True)).status_code == 403
    assert (await _post(client, env, "rename", src="/eins/code", dst="/eins/code/src/code")).status_code == 403
    assert (await _post(client, env, "rename", src="/eins/code/src", dst="/eins/code")).status_code == 403
    assert _tree(env.bot / "code") == ["main.py", "src", "src/util.py"]


async def test_writing_never_goes_through_or_onto_a_link(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    code, outside = env.bot / "code", env.root / "outside.txt"
    neighbour = env.root / "bots" / "zwei" / "code"
    (code / "nachbar").symlink_to(neighbour)
    (code / "link.py").symlink_to(outside)
    os.mkfifo(code / "pipe")
    calls = [
        _upload(client, env, "/eins/code/nachbar/fremd.py"), _upload(client, env, "/eins/code/nachbar/neu.py"),
        _upload(client, env, "/eins/code/link.py"), _upload(client, env, "/eins/code/pipe"), _upload(client, env, "/eins/code/src"),
        _post(client, env, "mkdir", path="/eins/code/nachbar/neu"),
        _post(client, env, "rename", src="/eins/code/main.py", dst="/eins/code/nachbar/main.py"),
        _post(client, env, "rename", src="/eins/code/nachbar/fremd.py", dst="/eins/code/geholt.py"),
        _post(client, env, "rename", src="/eins/code/link.py", dst="/eins/code/kopie.py"),
        _post(client, env, "remove", path="/eins/code/nachbar/fremd.py"),
        _post(client, env, "remove", path="/eins/code/nachbar", recursive=True),
        _post(client, env, "remove", path="/eins/code/link.py"),
    ]
    for index, call in enumerate(calls):
        response = await call
        assert response.status_code == 403, (index, response.text)
    assert outside.read_text() == "außerhalb\n" and _tree(neighbour) == ["fremd.py", "src"]
    assert (neighbour / "fremd.py").read_text() == "fremder Bot\n"
    assert (code / "link.py").is_symlink() and (code / "src").is_dir() and (code / "main.py").exists()


async def test_target_inside_a_file_is_refused(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    assert (await _upload(client, env, "/eins/code/main.py/unter.py")).status_code == 400
    assert (await _post(client, env, "mkdir", path="/eins/code/main.py/unter")).status_code == 400
    assert (await _post(client, env, "rename", src="/eins/code/src/util.py", dst="/eins/code/main.py/util.py")).status_code == 400


async def test_folder_is_created_once(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    created = await _post(client, env, "mkdir", path="/eins/code/lib")
    assert created.status_code == 200 and created.json()["is_dir"] is True and created.json()["path"] == "/eins/code/lib"
    assert stat.S_IMODE((env.bot / "code" / "lib").stat().st_mode) == 0o755
    for path in ("/eins/code/lib", "/eins/code/main.py"):
        again = await _post(client, env, "mkdir", path=path)
        assert again.status_code == 409 and again.json()["detail"] == _files().EXISTS
    assert (env.bot / "code" / "main.py").read_text() == "print('hallo')\n"
    assert [entry.detail["path"] for entry in await _audit(db_session, "gameserver.bot_file_create")] == ["/eins/code/lib"]


async def test_rename_moves_inside_code_and_is_logged(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    moved = await _post(client, env, "rename", src="/eins/code/main.py", dst="/eins/code/src/start.py")
    assert moved.status_code == 200 and moved.json()["path"] == "/eins/code/src/start.py"
    assert _tree(env.bot / "code") == ["src", "src/start.py", "src/util.py"]
    (entry,) = await _audit(db_session, "gameserver.bot_file_rename")
    assert entry.detail["bot"] == "eins" and entry.detail["path"] == "/eins/code/main.py" and entry.detail["to"] == "/eins/code/src/start.py"
    assert (await _post(client, env, "rename", src="/eins/code/fehlt.py", dst="/eins/code/x.py")).status_code == 404


async def test_rename_never_overwrites_leaves_code_or_changes_the_bot(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    await _add_bot(db_session, env, "drei")
    (env.bot / "data" / "db.sqlite").write_text("daten")
    cases = [
        ("/eins/code/main.py", "/eins/code/src/util.py", 409), ("/eins/code/main.py", "/eins/code/src", 409),
        ("/eins/code/main.py", "/drei/code/main.py", 403), ("/eins/code/main.py", "/eins/data/main.py", 403),
        ("/eins/data/db.sqlite", "/eins/code/db.sqlite", 403), ("/eins/code/src", "/eins/code/src/tiefer", 400),
        ("/eins/code/src", "/eins/code/src", 400),
    ]
    for src, dst, status in cases:
        response = await _post(client, env, "rename", src=src, dst=dst)
        assert response.status_code == status, (src, dst, response.text)
    assert _tree(env.bot / "code") == ["main.py", "src", "src/util.py"] and _tree(env.root / "bots" / "drei" / "code") == []
    assert (env.bot / "code" / "src" / "util.py").read_text() == "x = 1\n" and (env.bot / "data" / "db.sqlite").exists()
    assert not await _audit(db_session, "gameserver.bot_file_rename")


async def test_file_and_empty_folder_are_removed(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    (env.bot / "code" / "leer").mkdir()
    assert (await _post(client, env, "remove", path="/eins/code/main.py")).status_code == 200
    assert (await _post(client, env, "remove", path="/eins/code/leer")).status_code == 200
    assert _tree(env.bot / "code") == ["src", "src/util.py"]
    assert [entry.detail["path"] for entry in await _audit(db_session, "gameserver.bot_file_delete")] == ["/eins/code/main.py", "/eins/code/leer"]
    assert (await _post(client, env, "remove", path="/eins/code/main.py")).status_code == 404


async def test_filled_folder_needs_the_explicit_recursive_flag(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    refused = await _post(client, env, "remove", path="/eins/code/src")
    assert refused.status_code == 409 and refused.json()["detail"] == "Der Ordner ist nicht leer."
    assert _tree(env.bot / "code") == ["main.py", "src", "src/util.py"]
    (env.bot / "code" / "src" / "tief").mkdir()
    (env.bot / "code" / "src" / "tief" / "x.py").write_text("x")
    assert (await _post(client, env, "remove", path="/eins/code/src", recursive=True)).status_code == 200
    assert _tree(env.bot / "code") == ["main.py"]


async def test_removing_a_folder_does_not_follow_links_inside(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    neighbour = env.root / "bots" / "zwei" / "code"
    (env.bot / "code" / "src" / "nachbar").symlink_to(neighbour)
    (env.bot / "code" / "src" / "datei").symlink_to(env.root / "outside.txt")
    assert (await _post(client, env, "remove", path="/eins/code/src", recursive=True)).status_code == 200
    assert _tree(env.bot / "code") == ["main.py"]
    assert _tree(neighbour) == ["fremd.py", "src"] and (env.root / "outside.txt").read_text() == "außerhalb\n"


async def test_folder_with_a_locked_file_inside_stays(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    (env.bot / "code" / "src" / "tief").mkdir()
    (env.bot / "code" / "src" / "tief" / ".env").write_text(SECRET)
    assert (await _post(client, env, "remove", path="/eins/code/src", recursive=True)).status_code == 403
    assert _tree(env.bot / "code") == ["main.py", "src", "src/tief", "src/tief/.env", "src/util.py"]


@pytest.mark.parametrize("limit", ["MAX_TREE_ENTRIES", "MAX_DEPTH"])
async def test_too_large_or_too_deep_folder_is_not_removed_in_parts(client, db_session, test_settings, local_ssh_server, monkeypatch, limit):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    monkeypatch.setattr(_files(), limit, 3)
    deep = env.bot / "code" / "src" / "a" / "b" / "c" / "d"
    deep.mkdir(parents=True)
    (deep / "x.py").write_text("x")
    before = _tree(env.bot / "code")
    assert (await _post(client, env, "remove", path="/eins/code/src", recursive=True)).status_code == 413
    assert _tree(env.bot / "code") == before


# --- Tausch während des Zugriffs, schwierige Namen ---------------------------------------------------------------------


def _victim(env):
    victim = env.root / "victim"
    victim.mkdir()
    (victim / "id_rsa").write_text("wichtig")
    return victim


def _big(env, *folders):
    big = env.bot / "code" / "big"
    for name in folders:
        (big / name).mkdir(parents=True)
        (big / name / "id_rsa").write_text("x")
    return big


def _trash(env):
    return [path for path in env.bot.iterdir() if path.name.startswith(".deck-trash-")]


async def test_folder_leaves_code_before_it_is_counted_and_removed(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    f = _files()
    big, scan, seen = _big(env, "aa", "zz"), f._scan, []

    async def spy(sftp, folder, limit):
        seen.append((folder, big.exists()))
        return await scan(sftp, folder, limit)

    monkeypatch.setattr(f, "_scan", spy)
    assert (await _post(client, env, "remove", path="/eins/code/big", recursive=True)).status_code == 200
    assert len(seen) == 3 and all(b"/eins/.deck-trash-" in folder and not there for folder, there in seen)
    assert not big.exists() and not _trash(env)


async def test_folder_swapped_while_counting_is_not_followed(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    f = _files()
    victim, scan, calls = _victim(env), f._scan, []
    _big(env, "sub")

    async def scan_then_swap(sftp, folder, limit):
        names = await scan(sftp, folder, limit)
        calls.append(folder)
        if len(calls) == 1:
            (trash,) = _trash(env)
            (trash / "sub").rename(env.bot / "data" / "weg")
            (trash / "sub").symlink_to(victim)
        return names

    monkeypatch.setattr(f, "_scan", scan_then_swap)
    response = await _post(client, env, "remove", path="/eins/code/big", recursive=True)
    assert response.status_code == 409 and response.json()["detail"] == f.CHANGED
    assert len(calls) == 1 and (victim / "id_rsa").read_text() == "wichtig"
    assert not _trash(env) and (env.bot / "code" / "big" / "sub").is_symlink()
    assert not await _audit(db_session, "gameserver.bot_file_delete")


async def test_folder_swapped_while_removing_is_not_followed(client, db_session, test_settings, local_ssh_server, monkeypatch):
    import asyncssh

    env = await _setup(client, db_session, test_settings, local_ssh_server)
    victim, remove, swapped = _victim(env), asyncssh.SFTPClient.remove, []
    _big(env, "aa", "zz")

    async def remove_then_swap(self, path):
        await remove(self, path)
        if not swapped:
            (trash,) = _trash(env)
            other = "zz" if b"/aa/" in path else "aa"
            swapped.append(other)
            (trash / other).rename(env.bot / "data" / "weg")
            (trash / other).symlink_to(victim)

    monkeypatch.setattr(asyncssh.SFTPClient, "remove", remove_then_swap)
    response = await _post(client, env, "remove", path="/eins/code/big", recursive=True)
    assert swapped and response.status_code == 409 and response.json()["detail"] == _files().CHANGED
    assert (victim / "id_rsa").read_text() == "wichtig"


async def test_upload_does_not_land_in_a_folder_swapped_after_the_check(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    f = _files()
    neighbour, checked, swapped = env.root / "bots" / "zwei" / "code", f._lstat, []

    async def lstat_then_swap(sftp, path):
        result = await checked(sftp, path)
        if not swapped:
            swapped.append(path)
            (env.bot / "code" / "src").rename(env.bot / "data" / "weg")
            (env.bot / "code" / "src").symlink_to(neighbour)
        return result

    monkeypatch.setattr(f, "_lstat", lstat_then_swap)
    response = await _upload(client, env, "/eins/code/src/fremd.py", b"vom Deck-Nutzer\n")
    assert swapped and response.status_code == 403
    assert (neighbour / "fremd.py").read_text() == "fremder Bot\n" and _tree(neighbour) == ["fremd.py", "src"]
    assert not await _audit(db_session, "gameserver.bot_file_change")


async def test_upload_into_a_folder_that_moved_is_refused(monkeypatch):
    f = _files()
    sftp = _Sftp()
    parents = iter(["/home/u/bots/eins/code", "/home/u/bots/eins/woanders"])

    async def parent(*args):
        return next(parents)

    async def missing(*args):
        return None

    monkeypatch.setattr(f, "_parent", parent)
    monkeypatch.setattr(f, "_lstat", missing)
    sftp.open = lambda path, mode: _Handle()
    sftp.posix_rename = sftp.remove = _record(sftp.touched)

    async def body():
        yield b"x"

    with pytest.raises(HTTPException) as refused:
        await _source(sftp=sftp).open_write(PurePosixPath("/eins/code/neu.py"), body())
    assert refused.value.status_code == 409 and [call[0] for call in sftp.touched] == ["remove"]


async def test_temporary_name_that_is_taken_is_neither_followed_nor_removed(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    f = _files()
    monkeypatch.setattr(f.secrets, "token_hex", lambda size: "ab" * size)
    planted = env.bot / "code" / ".deck-abababababababab.tmp"
    planted.symlink_to(env.root / "outside.txt")
    response = await _upload(client, env, "/eins/code/neu.py", b"vom Deck-Nutzer\n")
    assert response.status_code >= 400 and "outside" not in response.text
    assert (env.root / "outside.txt").read_text() == "außerhalb\n" and planted.is_symlink()
    assert not (env.bot / "code" / "neu.py").exists()


async def _swap_on_second_resolve(env, monkeypatch, swap):
    f = _files()
    checked, calls = f.resolve, []

    async def resolve_then_swap(sftp, base, location):
        result = await checked(sftp, base, location)
        calls.append(location)
        swap(len(calls))
        return result

    monkeypatch.setattr(f, "resolve", resolve_then_swap)
    return calls


async def test_file_swapped_for_a_link_to_a_plain_file_is_not_delivered(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    target = env.bot / "data" / "log.txt"
    target.write_text("harmlos")

    def swap(call):
        if call == 2:
            target.unlink()
            target.symlink_to(env.bot / ".env")

    calls = await _swap_on_second_resolve(env, monkeypatch, swap)
    response = await _download(client, env, "/eins/data/log.txt")
    assert len(calls) == 2 and response.status_code == 403 and "wert-aus-der-env" not in response.text


async def test_opened_file_must_be_the_one_that_was_checked(client, db_session, test_settings, local_ssh_server, monkeypatch):
    import asyncssh

    env = await _setup(client, db_session, test_settings, local_ssh_server)
    target, parked = env.bot / "data" / "log.txt", env.bot / "data" / "geparkt"
    target.write_text("harmlos")
    opened = asyncssh.SFTPClientFile.stat

    def swap(call):
        if call == 2:
            target.rename(parked)
            target.symlink_to(env.bot / ".env")

    async def stat_then_swap_back(self, *args, **kwargs):
        result = await opened(self, *args, **kwargs)
        target.unlink()
        parked.rename(target)
        return result

    calls = await _swap_on_second_resolve(env, monkeypatch, swap)
    monkeypatch.setattr(asyncssh.SFTPClientFile, "stat", stat_then_swap_back)
    response = await _download(client, env, "/eins/data/log.txt")
    assert len(calls) == 3 and response.status_code == 409 and "wert-aus-der-env" not in response.text


async def test_new_folder_gets_no_second_call_that_could_follow_a_link(client, db_session, test_settings, local_ssh_server, monkeypatch):
    import asyncssh

    env = await _setup(client, db_session, test_settings, local_ssh_server)
    secret, mkdir = env.bot / ".env", asyncssh.SFTPClient.mkdir
    secret.chmod(0o600)

    async def mkdir_then_swap(self, path, *args, **kwargs):
        await mkdir(self, path, *args, **kwargs)
        (env.bot / "code" / "lib").rmdir()
        (env.bot / "code" / "lib").symlink_to(secret)

    monkeypatch.setattr(asyncssh.SFTPClient, "mkdir", mkdir_then_swap)
    await _post(client, env, "mkdir", path="/eins/code/lib")
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600


async def test_name_that_is_not_utf8_is_left_out_and_does_not_block_the_folder(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    for area in ("data", "code/src"):
        os.close(os.open(os.fsencode(env.bot / area) + b"/kaputt-\xff\xfe", os.O_CREAT | os.O_WRONLY))
    (env.bot / "data" / "gut.txt").write_text("x")
    assert await _names(client, env, "/eins/data") == ["gut.txt"]
    assert (await _post(client, env, "remove", path="/eins/code/src")).status_code == 409
    assert (await _post(client, env, "remove", path="/eins/code/src", recursive=True)).status_code == 200
    assert _tree(env.bot / "code") == ["main.py"]


@pytest.mark.parametrize("route,body", [
    ("mkdir", b'{"path": "/eins/code/a\\ud800b"}'),
    ("remove", b'{"path": "/eins/code/a\\ud800b"}'),
    ("rename", b'{"src": "/eins/code/main.py", "dst": "/eins/code/a\\ud800b"}'),
])
async def test_lone_surrogate_in_a_path_is_refused(client, db_session, test_settings, local_ssh_server, route, body):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    response = await client.post(f"{env.base}/{route}", headers={**env.auth, "content-type": "application/json"}, content=body)
    assert response.status_code in (400, 422), response.text
    assert _tree(env.bot / "code") == ["main.py", "src", "src/util.py"]


def test_name_length_counts_bytes():
    f = _files()
    assert f.locate("/eins/code/" + "ä" * 127).rest == ("ä" * 127,)
    with pytest.raises(HTTPException) as refused:
        f.locate("/eins/code/" + "ä" * 128)
    assert refused.value.status_code == 400


async def test_huge_folder_is_not_read_to_the_end(client, db_session, test_settings, local_ssh_server, monkeypatch):
    import asyncssh
    from nodvard_deck.api.v1 import files

    env = await _setup(client, db_session, test_settings, local_ssh_server)
    monkeypatch.setattr(files, "_MAX_LIST_ENTRIES", 3)
    for index in range(400):
        (env.bot / "data" / f"d{index:04}").write_text("x")
    scandir, seen = asyncssh.SFTPClient.scandir, []

    async def counting(self, path="."):
        async for name in scandir(self, path):
            seen.append(name.filename)
            yield name

    monkeypatch.setattr(asyncssh.SFTPClient, "scandir", counting)
    response = await client.get(f"{env.base}/list", params={"path": "/eins/data"}, headers=env.auth)
    assert response.status_code == 413 and 3 < len(seen) <= 6


# --- Ohne Server: Bindung, Zustand, Fehler des Servers ---------------------------------------------------------------


def _attrs(mode, size=0):
    return SimpleNamespace(permissions=mode, size=size, mtime=1_700_000_000)


class _Sftp:
    def __init__(self, *, real=None, error=None):
        self.real = real or {}
        self.error = error
        self.opened: list[str] = []
        self.touched: list[str] = []
        self.checked: list[str] = []

    async def lstat(self, path):
        self.checked.append(f"lstat {path}")
        if self.error:
            raise self.error
        return _attrs(stat.S_IFREG | 0o644, 3) if path.endswith(".py") else _attrs(stat.S_IFDIR | 0o755)

    async def realpath(self, path):
        self.checked.append(f"realpath {path}")
        return self.real.get(path, path)

    def open(self, path, mode):
        self.opened.append(path)
        raise AssertionError("darf nicht geöffnet werden")

    async def statvfs(self, path):
        self.touched.append(f"statvfs {path}")
        return SimpleNamespace(frsize=4096, bsize=0, bavail=10)


class _Handle:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def write(self, chunk):
        return None

    async def chmod(self, mode):
        return None


def _record(calls):
    async def call(*args):
        calls.append(("remove" if len(args) == 1 else "posix_rename", *args))

    return call


def _source(*, host=None, settings=None, sftp=None):
    from nodvard_deck_ext_gameserver.bots.store import BotStore

    f = _files()
    data = {
        "bots": {"eins": {"name": "eins", "host_id": "h1"}, "falsch": {"name": "anders", "host_id": "h1"}},
        "bot_hosts": {"h1": {"base_dir": "/home/u/bots"}},
        **(settings or {}),
    }
    found = SimpleNamespace(id="h1", name="pi", tags=["bots"], os_family="linux") if host is None else host

    class _Hosts:
        async def get(self, host_id):
            return found or None

    class _Exec:
        def sftp(self, host):
            class _Cm:
                async def __aenter__(self):
                    return sftp or _Sftp()

                async def __aexit__(self, *exc):
                    return False

            return _Cm()

    ctx = SimpleNamespace(settings=_Settings(data), hosts=_Hosts(), exec=_Exec())
    return f.BotFileSource(ctx, BotStore(ctx), "h1", label="Bots auf pi")


def test_source_asks_for_the_execute_permission():
    source = _source()
    assert source.required_permission == "hosts.execute" and source.host_id == "h1"
    assert all([source.caps.write, source.caps.rename, source.caps.remove, source.caps.mkdir]) and not source.caps.search


@pytest.mark.parametrize("host,settings,status", [
    (SimpleNamespace(id="h1", name="pi", tags=["docker"], os_family="linux"), None, 403),
    (SimpleNamespace(id="h1", name="pi", tags=["bots"], os_family="windows"), None, 403),
    (False, None, 404),
    (None, {"bot_hosts": {}}, 409),
    (None, {"bot_hosts": {"h1": {"base_dir": "bots"}}}, 409),
    (None, {"bot_hosts": {"h1": {"base_dir": "/etc/bots"}}}, 409),
    (None, {"bot_hosts": {"h1": {"base_dir": "/home/u/../bots"}}}, 409),
])
async def test_every_access_checks_server_and_base_folder_again(host, settings, status):
    source = _source(host=host, settings=settings)
    for call in (source.stat(PurePosixPath("/")), source.list_dir(PurePosixPath("/eins/code")), source.stat(PurePosixPath("/eins/code/a.py"))):
        with pytest.raises(HTTPException) as refused:
            await call
        assert refused.value.status_code == status
    assert (await source.info()).healthy is False


async def test_entry_stored_under_another_name_is_no_bot():
    source = _source()
    assert [entry.name for entry in (await source.list_dir(PurePosixPath("/"))).items] == ["eins"]
    with pytest.raises(FileNotFoundError):
        await source.list_dir(PurePosixPath("/falsch/code"))


async def test_path_that_resolves_elsewhere_is_refused():
    sftp = _Sftp(real={"/home/u/bots/eins/code/a.py": "/home/u/bots/zwei/code/a.py"})
    with pytest.raises(HTTPException) as refused:
        await _source(sftp=sftp).stat(PurePosixPath("/eins/code/a.py"))
    assert refused.value.status_code == 403
    chunks = _source(sftp=sftp).open_read(PurePosixPath("/eins/code/a.py"))
    with pytest.raises(HTTPException):
        await chunks.__anext__()
    assert sftp.opened == []


async def test_base_folder_behind_a_link_still_resolves():
    real = {"/home/u/bots": "/mnt/platte/bots", "/home/u/bots/eins/code/a.py": "/mnt/platte/bots/eins/code/a.py"}
    entry = await _source(sftp=_Sftp(real=real)).stat(PurePosixPath("/eins/code/a.py"))
    assert entry.path == "/eins/code/a.py" and entry.size == 3


@pytest.mark.parametrize("code,expected", [(2, FileNotFoundError), (3, HTTPException)])
async def test_server_errors_become_fixed_sentences(code, expected):
    error = RuntimeError("open /home/u/bots/eins/code/a.py: geheimer Servertext")
    error.code = code
    with pytest.raises(expected) as caught:
        await _source(sftp=_Sftp(error=error)).stat(PurePosixPath("/eins/code/a.py"))
    assert "geheimer Servertext" not in str(getattr(caught.value, "detail", caught.value))


async def test_folder_is_never_opened_as_a_file():
    sftp = _Sftp()
    with pytest.raises(HTTPException) as refused:
        await _source(sftp=sftp).open_read(PurePosixPath("/eins/code/src")).__anext__()
    assert refused.value.status_code == 400 and sftp.opened == []


async def test_growing_file_stops_at_the_size_limit(monkeypatch):
    monkeypatch.setattr(_files(), "MAX_READ_BYTES", 10)

    class _Handle:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def stat(self):
            return _attrs(stat.S_IFREG | 0o644, 3)

        async def read(self, size):
            return b"x" * min(size, 4)

    sftp = _Sftp()
    sftp.open = lambda path, mode: _Handle()
    chunks = [chunk async for chunk in _source(sftp=sftp).open_read(PurePosixPath("/eins/code/a.py"))]
    assert len(b"".join(chunks)) == 10


@pytest.mark.parametrize("path", ["/eins/data/a.py", "/eins/code", "/eins", "/"])
@pytest.mark.parametrize("call", ["open_write", "mkdir", "remove", "rename_from", "rename_to", "free_bytes"])
async def test_changing_methods_refuse_outside_code(call, path):
    sftp = _Sftp()
    source = _source(sftp=sftp)
    target, inside = PurePosixPath(path), PurePosixPath("/eins/code/a.py")
    args = {
        "open_write": (target, None), "mkdir": (target,), "remove": (target,), "rename_from": (target, inside),
        "rename_to": (inside, target), "free_bytes": (target,),
    }[call]
    with pytest.raises(HTTPException) as refused:
        await getattr(source, call.split("_from")[0].split("_to")[0])(*args)
    assert refused.value.status_code == 403 and sftp.touched == [] and sftp.checked == []
    assert ("„data“" in refused.value.detail) == path.startswith("/eins/data")


class _WriteSftp:
    """Ordner überall, `a.py` gibt es, `neu` nicht; `denied` verweigert die Auskunft."""

    def __init__(self, *, denied=(), fail=None):
        self.calls: list = []
        self.denied = denied
        self.fail = fail

    async def lstat(self, path):
        if path.endswith(self.denied) and self.denied:
            error = RuntimeError("permission denied")
            error.code = 3
            raise error
        if path.endswith("/neu") and ("mkdir", path) not in self.calls:
            error = RuntimeError("no such file")
            error.code = 2
            raise error
        return _attrs(stat.S_IFREG | 0o644, 3) if path.endswith(".py") else _attrs(stat.S_IFDIR | 0o755)

    async def realpath(self, path):
        return path

    async def mkdir(self, path):
        self.calls.append(("mkdir", path))

    async def chmod(self, path, mode):
        self.calls.append(("chmod", path, mode))

    async def rename(self, src, dst):
        self.calls.append(("rename", src, dst))

    async def remove(self, path):
        self.calls.append(("remove", path))

    def open(self, path, mode):
        sftp = self
        sftp.calls.append(("open", path, mode))

        class _Handle:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def chmod(self, mode):
                sftp.calls.append(("fchmod", mode))

            async def write(self, chunk):
                sftp.calls.append(("write", chunk))
                if sftp.fail:
                    raise sftp.fail

        return _Handle()


async def _one(chunk=b"inhalt"):
    yield chunk


async def test_temporary_file_is_private_before_the_first_byte_and_removed_on_cancel():
    import asyncio

    sftp = _WriteSftp(fail=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await _source(sftp=sftp).open_write(PurePosixPath("/eins/code/a.py"), _one())
    opened = sftp.calls[0]
    assert opened[0] == "open" and opened[2] == "xb" and opened[1].startswith("/home/u/bots/eins/code/.deck-")
    assert sftp.calls[1:] == [("fchmod", 0o600), ("write", b"inhalt"), ("remove", opened[1])]


@pytest.mark.parametrize("call", ["mkdir", "rename", "open_write"])
async def test_unreadable_target_does_not_count_as_free(call):
    sftp = _WriteSftp(denied="/ziel.py")
    source = _source(sftp=sftp)
    target = PurePosixPath("/eins/code/ziel.py")
    args = {"mkdir": (target,), "rename": (PurePosixPath("/eins/code/a.py"), target), "open_write": (target, _one())}[call]
    with pytest.raises(HTTPException) as refused:
        await getattr(source, call)(*args)
    assert refused.value.status_code == 403 and sftp.calls == []


async def test_change_stands_when_the_log_entry_fails():
    sftp = _WriteSftp()
    source = _source(sftp=sftp)

    class _Audit:
        async def log(self, **entry):
            raise RuntimeError("Protokoll voll")

    source._ctx.audit = _Audit()
    entry = await source.mkdir(PurePosixPath("/eins/code/neu"))
    assert entry.is_dir and ("mkdir", "/home/u/bots/eins/code/neu") in sftp.calls


async def test_free_space_is_asked_in_the_checked_folder():
    sftp = _Sftp()
    assert await _source(sftp=sftp).free_bytes(PurePosixPath("/eins/code/src/neu.py")) == 4096 * 10
    assert sftp.touched == ["statvfs /home/u/bots/eins/code/src"]
    assert "lstat /home/u/bots/eins/code/src" in sftp.checked and "realpath /home/u/bots/eins/code/src" in sftp.checked


async def test_extension_loads_with_the_file_source(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_sdk import FileSource, FileSourceProvider

    await _enable(client, db_session, test_settings)
    providers = get_extension_runtime().capabilities.query(FileSourceProvider, allowed_ext_ids=None)
    assert "BotFiles" in [type(provider).__name__ for provider in providers]
    assert isinstance(_source(), FileSource)


# --- Dieselbe Datei unter der SSH-Quelle --------------------------------------------------------------------------------


async def _with_terminal(client, db_session, test_settings, local_ssh_server):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    assert (await enable_module(client, "/api/v1/extensions/terminal/enable", headers=env.auth)).status_code == 200
    env.ssh = f"ssh-sftp:{env.host.id}"
    return env


def _transfer(client, env, source_from, path_from, source_to, path_to):
    body = {"from": {"source": source_from, "path": path_from}, "to": {"source": source_to, "path": path_to}}
    return client.post("/api/v1/files/transfer", headers=env.auth, json=body)


async def test_only_the_ssh_source_stands_for_the_paths_of_the_server(client, db_session, test_settings, local_ssh_server):
    env = await _with_terminal(client, db_session, test_settings, local_ssh_server)
    sources = (await client.get("/api/v1/files/sources", headers=env.auth)).json()
    mine = {s["source_id"]: (s["host_id"], s["host_paths"]) for s in sources if s["host_id"] == env.host.id}
    assert mine == {f"gs-bots:{env.host.id}": (env.host.id, False), env.ssh: (env.host.id, True)}


@pytest.mark.parametrize("direction", ["bot-to-ssh", "ssh-to-bot"])
async def test_copy_onto_the_same_file_under_the_ssh_source_is_refused(client, db_session, test_settings, local_ssh_server, direction):
    env = await _with_terminal(client, db_session, test_settings, local_ssh_server)
    bot = (f"gs-bots:{env.host.id}", "/eins/code/main.py")
    ssh = (env.ssh, "/bots/eins/code/main.py")
    first, second = (bot, ssh) if direction == "bot-to-ssh" else (ssh, bot)
    response = await _transfer(client, env, *first, *second)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Quelle und Ziel sind dieselbe Datei."
    assert (env.bot / "code" / "main.py").read_text() == "print('hallo')\n"


async def test_copy_to_another_file_under_the_ssh_source_is_allowed(client, db_session, test_settings, local_ssh_server):
    env = await _with_terminal(client, db_session, test_settings, local_ssh_server)
    response = await _transfer(client, env, f"gs-bots:{env.host.id}", "/eins/code/main.py", env.ssh, "/kopie.py")
    assert response.status_code in (200, 202), response.text


async def test_identity_is_none_for_folders_of_the_tree_and_locked_names(client, db_session, test_settings, local_ssh_server):
    await _setup(client, db_session, test_settings, local_ssh_server)
    from nodvard_deck.api.v1.files import _authorized_source
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_sdk import FileSourceProvider

    (provider,) = [
        p for p in get_extension_runtime().capabilities.query(FileSourceProvider, allowed_ext_ids=None)
        if type(p).__name__ == "BotFiles"
    ]
    (source,) = await provider.file_sources()
    source = _authorized_source(source)
    for path in ("/", "/eins", "/eins/.env", "/eins/code/fehlt.py", "/zwei/code/fremd.py"):
        assert await source.file_identity(PurePosixPath(path)) is None, path
    identity = await source.file_identity(PurePosixPath("/eins/code/main.py"))
    assert identity["path"] == "/bots/eins/code/main.py" and identity["size"] == 15


# --- Tausch zwischen Prüfung und Zugriff -------------------------------------------------------------------------------


def _decoy(env, name="id_rsa"):
    victim = _victim(env)
    src = env.bot / "code" / "src"
    (src / name).write_text("vom Bot, gleicher Name")
    os.utime(victim / "id_rsa", (1_000_000_000, 1_000_000_000))
    return victim, src


def _link_away(src, victim):
    def swap(call):
        if call == 1 and not src.is_symlink():
            src.rename(src.parent / "weg")
            src.symlink_to(victim)

    return swap


async def test_listing_of_a_folder_swapped_after_the_check_is_not_shown(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    victim, src = _decoy(env)
    await _swap_on_second_resolve(env, monkeypatch, _link_away(src, victim))
    response = await client.get(f"{env.base}/list", params={"path": "/eins/code/src"}, headers=env.auth)
    assert response.status_code == 403
    assert "id_rsa" not in response.text


async def test_new_folder_that_landed_elsewhere_is_reported(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    victim, src = _decoy(env)
    await _swap_on_second_resolve(env, monkeypatch, _link_away(src, victim))
    response = await _post(client, env, "mkdir", path="/eins/code/src/neu")
    assert response.status_code == 409 and response.json()["detail"] == _files().CHANGED
    assert not await _audit(db_session, "gameserver.bot_file_create")


@pytest.mark.parametrize("kind", ["file", "folder", "tree"])
async def test_removing_through_a_swapped_folder_keeps_the_foreign_entry(client, db_session, test_settings, local_ssh_server, monkeypatch, kind):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    victim, src = _decoy(env)
    name = {"file": "id_rsa", "folder": "leer", "tree": "voll"}[kind]
    if kind != "file":
        (src / name).mkdir()
        (victim / name).mkdir()
    if kind == "tree":
        (src / name / "x.py").write_text("x")
        (victim / name / "schluessel").write_text("wichtig")
    if kind != "file":
        os.utime(victim / name, (1_000_000_000, 1_000_000_000))
    await _swap_on_second_resolve(env, monkeypatch, _link_away(src, victim))
    response = await _post(client, env, "remove", path=f"/eins/code/src/{name}", recursive=kind == "tree")
    assert response.status_code == 409 and response.json()["detail"] == _files().KEPT
    (trash,) = _trash(env)
    kept = trash / "schluessel" if kind == "tree" else trash
    assert kept.exists() and (kind == "folder" or kept.read_text() == "wichtig")
    assert not (env.bot / "code" / "weg" / name).is_symlink() and not await _audit(db_session, "gameserver.bot_file_delete")


async def test_moving_through_a_swapped_folder_does_not_bring_a_foreign_file_into_code(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    victim, src = _decoy(env)
    await _swap_on_second_resolve(env, monkeypatch, _link_away(src, victim))
    response = await _post(client, env, "rename", src="/eins/code/src/id_rsa", dst="/eins/code/neu")
    assert response.status_code == 409 and response.json()["detail"] == _files().KEPT
    assert not (env.bot / "code" / "neu").exists()
    (trash,) = _trash(env)
    assert trash.read_text() == "wichtig" and not await _audit(db_session, "gameserver.bot_file_rename")


async def test_move_into_a_folder_swapped_after_the_check_is_reported(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    victim, src = _decoy(env)
    swap = _link_away(src, victim)
    await _swap_on_second_resolve(env, monkeypatch, lambda call: swap(1) if call == 3 else None)
    response = await _post(client, env, "rename", src="/eins/code/main.py", dst="/eins/code/src/start.py")
    assert response.status_code == 409 and response.json()["detail"] == _files().KEPT
    (trash,) = _trash(env)
    assert trash.read_text() == "print('hallo')\n" and not (victim / "start.py").exists()
    assert not await _audit(db_session, "gameserver.bot_file_rename")


async def test_failed_move_puts_the_entry_back(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    f = _files()
    take_out = f._take_out

    async def take_out_then_fill(*args):
        moved = await take_out(*args)
        (env.bot / "code" / "src" / "start.py").write_text("schon da")
        return moved

    monkeypatch.setattr(f, "_take_out", take_out_then_fill)
    response = await _post(client, env, "rename", src="/eins/code/main.py", dst="/eins/code/src/start.py")
    assert response.status_code == 409 and response.json()["detail"] == f.EXISTS
    assert (env.bot / "code" / "main.py").read_text() == "print('hallo')\n" and not _trash(env)
    assert (env.bot / "code" / "src" / "start.py").read_text() == "schon da"


async def test_folder_filled_after_the_check_is_not_removed(client, db_session, test_settings, local_ssh_server, monkeypatch):
    env = await _setup(client, db_session, test_settings, local_ssh_server)
    f = _files()
    (env.bot / "code" / "leer").mkdir()
    take_out = f._take_out

    async def take_out_then_fill(*args):
        moved = await take_out(*args)
        (env.root / moved.lstrip("/") / "neu.py").write_text("x")
        return moved

    monkeypatch.setattr(f, "_take_out", take_out_then_fill)
    response = await _post(client, env, "remove", path="/eins/code/leer")
    assert response.status_code == 409 and response.json()["detail"] == "Der Ordner ist nicht leer."
    assert (env.bot / "code" / "leer" / "neu.py").exists() and not _trash(env)

@pytest.mark.parametrize("paged, page_size", [(True, 500), (False, 2000)])
async def test_bot_folder_with_100000_files_is_complete_and_stably_ordered(client, db_session, test_settings, local_ssh_server, monkeypatch, paged, page_size):
    import asyncssh

    env = await _setup(client, db_session, test_settings, local_ssh_server)
    original = asyncssh.SFTPClient.scandir
    read = 0

    async def scandir(sftp, path):
        nonlocal read
        if path == b"/bots/eins/data":
            for i in reversed(range(100_000)):
                read += 1
                yield SimpleNamespace(filename=f"datei{i:06d}".encode(), attrs=SimpleNamespace(permissions=stat.S_IFREG | 0o644, size=1, mtime=None))
            for name in (b".env", b"bot.json", b".", b"..", b"\xff"):
                yield SimpleNamespace(filename=name, attrs=SimpleNamespace(permissions=stat.S_IFREG | 0o644, size=1, mtime=None))
        else:
            async for entry in original(sftp, path):
                yield entry

    monkeypatch.setattr(asyncssh.SFTPClient, "scandir", scandir)
    seen = []
    cursor = None
    for _ in range(100_000 // page_size):
        params = {"path": "/eins/data"}
        if paged:
            params["paged"] = "true"
        if cursor:
            params["cursor"] = cursor
        response = await client.get(f"{env.base}/list", params=params, headers=env.auth)
        assert response.status_code == 200, response.text
        page = response.json()
        assert len(page["items"]) == page_size and page["total"] == 100_000
        seen.extend(entry["name"] for entry in page["items"])
        cursor = page["next_cursor"]
    assert cursor is None
    assert seen == [f"datei{i:06d}" for i in range(100_000)]
    assert read == 100_000
    response = await client.get(f"{env.base}/list", params={"path": "/eins/data", "cursor": '["/zwei/data", true, "x"]'}, headers=env.auth)
    assert response.status_code == 400
