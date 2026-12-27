"""Ziel-Prüfung beim Hochladen, Ordner anlegen und Verschieben: Texte passen zu jeder Aktion, bei Ordner anlegen und
Umbenennen zählt nur der Elternordner."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import Mock

import asyncssh
import pytest
from fastapi import HTTPException
from nodvard_deck.api.v1.files import _call

TERMINAL_SRC = Path(__file__).resolve().parents[2] / "extensions" / "terminal" / "src"
FOREIGN = 1000


class _Stop(Exception):
    pass


def _attrs(perm: int, uid: int = 0):
    return SimpleNamespace(uid=uid, permissions=perm)


class _Sftp:
    def __init__(self) -> None:
        self.entries = {
            "/": _attrs(0o40755),
            "/up": _attrs(0o40755),
            "/up/ordner": _attrs(0o40755),
            "/up/datei": _attrs(0o100644),
            "/up/fremd": _attrs(0o120777, uid=FOREIGN),
            "/up/eigen": _attrs(0o120777),
            "/etc": _attrs(0o40755),
            "/C:": _attrs(0o40700),
            "/C:/frei": _attrs(0o40777),
            "/home": _attrs(0o40755),
        }
        self.links = {"/up/fremd": "/etc", "/up/eigen": "/up/ordner"}
        self.probe_folders: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        self.renames: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def realpath(self, path):
        return "/up"

    async def lstat(self, path):
        path = path.removesuffix("/.") or "/"
        if path in self.entries:
            return self.entries[path]
        raise asyncssh.SFTPNoSuchFile("Eintrag fehlt")

    async def readlink(self, path):
        return self.links[path]

    async def open(self, path, *args):
        if ".nodvard-konto-" in path:
            raise asyncssh.SFTPNoSuchFile("Ordner fehlt")
        self.calls.append(("open", path))
        raise _Stop

    async def mkdir(self, path, attrs=None):
        if ".nodvard-konto-" in path:
            assert attrs.permissions == 0o700
            self.probe_folders.add(path)
            return
        self.calls.append(("mkdir", path))
        raise _Stop

    async def rmdir(self, path):
        self.probe_folders.remove(path)

    async def rename(self, src, dst):
        self.calls.append(("rename", dst))
        self.renames.append((src, dst))
        await self.lstat(src)
        raise _Stop


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.syspath_prepend(str(TERMINAL_SRC))
    import nodvard_deck_ext_terminal

    yield nodvard_deck_ext_terminal
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_terminal"):
            del sys.modules[name]


def _source(terminal, sftp, os_family):
    async def get(host_id):
        return SimpleNamespace(os_family=os_family)

    ctx = SimpleNamespace(exec=SimpleNamespace(sftp=lambda host: sftp), hosts=SimpleNamespace(get=get))
    return terminal._SshFileSource(ctx, "h1")


async def _run(source, action, path):
    path = PurePosixPath(path)
    if action == "upload":
        return await source.open_write(path, None)
    if action == "mkdir":
        return await source.mkdir(path)
    return await source.rename(PurePosixPath("/up/datei"), path)


ACTIONS = ["upload", "mkdir", "rename"]
FAMILIES = ["linux", "windows"]


@pytest.mark.parametrize("os_family", FAMILIES)
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("/up/fremd/neu", "_UntrustedLink"),
        ("/home/x/neu", "_SwappableFolder"),
    ],
)
async def test_refusal_text_fits_every_action(terminal, os_family, action, path, error):
    sftp = _Sftp()
    sftp.entries["/home/x"] = _attrs(0o40777, uid=FOREIGN)
    with pytest.raises(getattr(terminal, error)) as err:
        await _run(_source(terminal, sftp, os_family), action, path)
    text = str(err.value)
    assert "hochlad" not in text.lower()
    assert "Lade die Datei" not in text
    assert "Es wurde nichts geändert." in text
    assert sftp.calls == []


@pytest.mark.parametrize("windows", [False, True])
def test_other_texts_are_neutral(terminal, windows):
    texts = [
        str(terminal._LinkLoop()),
        str(terminal._UncheckableLink()),
        str(terminal._NotAFolder()),
        str(terminal._UnreadablePath("Zugriff verweigert")),
        str(terminal._UntrustedLink(False, windows)),
        str(terminal._SwappableFolder(False, windows)),
    ]
    for text in texts:
        assert "hochlad" not in text.lower()
        assert "Lade die Datei" not in text
        assert "geschrieben" not in text
        assert "Zielpfad" not in text


@pytest.mark.parametrize("os_family", FAMILIES)
@pytest.mark.parametrize("action", ["mkdir", "rename"])
async def test_foreign_link_as_last_part_is_not_followed(terminal, os_family, action):
    sftp = _Sftp()
    with pytest.raises(_Stop):
        await _run(_source(terminal, sftp, os_family), action, "/up/fremd")
    assert sftp.calls == [(action, "/up/fremd")]


@pytest.mark.parametrize("action", ["mkdir", "rename"])
async def test_trusted_link_as_parent_is_resolved(terminal, action):
    sftp = _Sftp()
    with pytest.raises(_Stop):
        await _run(_source(terminal, sftp, "linux"), action, "/up/eigen/neu")
    assert sftp.calls == [(action, "/up/ordner/neu")]


@pytest.mark.parametrize("action", ["mkdir", "rename"])
async def test_parent_that_is_a_file_is_refused(terminal, action):
    sftp = _Sftp()
    with pytest.raises(terminal._NotAFolder):
        await _run(_source(terminal, sftp, "linux"), action, "/up/datei/neu")
    assert sftp.calls == []


@pytest.mark.parametrize("action", ["mkdir", "rename"])
@pytest.mark.parametrize(
    ("error", "message"),
    [
        (TimeoutError(), "Server antwortet nicht (Zeitüberschreitung)"),
        (asyncssh.ConnectionLost("Kanal geschlossen"), "Die Verbindung zum Server ist abgebrochen"),
        (asyncssh.SFTPConnectionLost("Kanal geschlossen"), "Die Verbindung zum Server ist abgebrochen"),
        (asyncssh.SFTPNoConnection("Kein Kanal"), "Die Verbindung zum Server ist abgebrochen"),
        (asyncssh.SFTPPermissionDenied("Zugriff verweigert"), "ließ sich auf dem Server nicht prüfen (Zugriff verweigert)"),
    ],
)
async def test_lstat_error_in_file_response(terminal, monkeypatch, action, error, message):
    sftp = _Sftp()
    lstat = sftp.lstat

    async def lstat_with_error(path):
        if path == "/up/neu":
            raise error
        return await lstat(path)

    monkeypatch.setattr(sftp, "lstat", lstat_with_error)
    with pytest.raises(HTTPException) as err:
        await _call(_run(_source(terminal, sftp, "linux"), action, "/up/neu"))
    assert err.value.status_code == 502
    assert message in err.value.detail
    assert sftp.calls == []


@pytest.mark.parametrize("action", ["mkdir", "rename"])
@pytest.mark.parametrize(
    ("error", "message"),
    [
        (TimeoutError(), "Server antwortet nicht (Zeitüberschreitung)"),
        (asyncssh.ConnectionLost("Kanal geschlossen"), "Die Verbindung zum Server ist abgebrochen"),
        (asyncssh.SFTPConnectionLost("Kanal geschlossen"), "Die Verbindung zum Server ist abgebrochen"),
        (asyncssh.SFTPNoConnection("Kein Kanal"), "Die Verbindung zum Server ist abgebrochen"),
        (ConnectionResetError(), "Die Verbindung zum Server ist abgebrochen"),
    ],
)
async def test_readlink_connection_error_in_file_response(terminal, monkeypatch, action, error, message):
    sftp = _Sftp()

    async def readlink_with_error(path):
        assert path == "/up/eigen"
        raise error

    monkeypatch.setattr(sftp, "readlink", readlink_with_error)
    with pytest.raises(HTTPException) as err:
        await _call(_run(_source(terminal, sftp, "linux"), action, "/up/eigen/neu"))
    assert err.value.status_code == 502
    assert message in err.value.detail
    assert sftp.calls == []


@pytest.mark.parametrize("action", ["mkdir", "rename"])
async def test_windows_refusal_is_real_for_a_foreign_folder(terminal, action):
    sftp = _Sftp()
    sftp.entries["/C:/frei/x"] = _attrs(0o40700)
    with pytest.raises(terminal._SwappableFolder, match="Windows-Server") as err:
        await _run(_source(terminal, sftp, "windows"), action, "/C:/frei/x/neu")
    assert "root" not in str(err.value)
    assert sftp.calls == []


@pytest.mark.parametrize("action", ["mkdir", "rename"])
async def test_windows_drive_folder_is_accepted(terminal, action):
    sftp = _Sftp()
    with pytest.raises(_Stop):
        await _run(_source(terminal, sftp, "windows"), action, "/C:/neu")
    assert sftp.calls == [(action, "/C:/neu")]


@pytest.mark.parametrize("os_family", FAMILIES)
async def test_move_refuses_a_source_behind_a_foreign_link(terminal, os_family):
    sftp = _Sftp()
    with pytest.raises(terminal._UntrustedLink, match="Im Pfad liegt eine Verknüpfung") as err:
        await terminal._SshFileSource.rename(
            _source(terminal, sftp, os_family), PurePosixPath("/up/fremd/geheim"), PurePosixPath("/up/ziel")
        )
    assert "Zielpfad" not in str(err.value)
    assert sftp.renames == []


async def test_move_refuses_a_source_in_a_swappable_folder(terminal):
    sftp = _Sftp()
    sftp.entries["/home/x"] = _attrs(0o40777, uid=FOREIGN)
    with pytest.raises(terminal._SwappableFolder, match="Ordner im Pfad") as err:
        await _source(terminal, sftp, "linux").rename(PurePosixPath("/home/x/datei"), PurePosixPath("/up/ziel"))
    assert "Zielpfad" not in str(err.value)
    assert "wähle einen Ordner" not in str(err.value)
    assert sftp.renames == []


async def test_move_refuses_a_foreign_file_in_a_sticky_folder(terminal):
    sftp = _Sftp()
    sftp.entries["/up"] = _attrs(0o41777)
    sftp.entries["/up/datei"] = _attrs(0o100644, uid=FOREIGN)
    with pytest.raises(terminal._SwappableFolder, match="den Eintrag oder einen Ordner im Pfad"):
        await _source(terminal, sftp, "linux").rename(PurePosixPath("/up/datei"), PurePosixPath("/home/ziel"))
    assert sftp.renames == []


async def test_rename_checks_source_exists_before_checking_destination(terminal, monkeypatch):
    sftp = _Sftp()
    sftp.entries["/up"] = _attrs(0o41777)
    lstat = sftp.lstat
    checked = []

    async def record_lstat(path):
        checked.append(path)
        return await lstat(path)

    monkeypatch.setattr(sftp, "lstat", record_lstat)
    source = _source(terminal, sftp, "linux")
    with pytest.raises(HTTPException) as err:
        await _call(source.rename(PurePosixPath("/up/fehlt"), PurePosixPath("/home/neu")))
    assert err.value.status_code == 404
    assert "/up/fehlt" in checked
    assert "/home" not in checked
    assert sftp.renames == []


async def test_rename_refuses_trailing_parent_component(terminal):
    sftp = _Sftp()
    source = _source(terminal, sftp, "linux")
    with pytest.raises(HTTPException) as err:
        await _call(source.rename(PurePosixPath("/up/ordner/.."), PurePosixPath("/home/neu")))
    assert err.value.status_code == 502
    assert "Quellpfad endet mit „..“" in err.value.detail
    assert sftp.calls == []


@pytest.mark.parametrize("src", ["", "."])
async def test_rename_refuses_source_without_a_name(terminal, monkeypatch, src):
    source = _source(terminal, None, "linux")
    connect = Mock(side_effect=AssertionError("SFTP wurde geöffnet"))
    monkeypatch.setattr(source._ctx.exec, "sftp", connect)
    with pytest.raises(terminal._InvalidRenameSource, match="Quellpfad enthält keinen Namen"):
        await source.rename(PurePosixPath(src), PurePosixPath("/home/neu"))
    connect.assert_not_called()


async def test_rename_allows_parent_component_between_folders(terminal):
    sftp = _Sftp()
    with pytest.raises(_Stop):
        await _source(terminal, sftp, "linux").rename(
            PurePosixPath("/up/ordner/../datei"), PurePosixPath("/home/neu")
        )
    assert sftp.renames == [("/up/datei", "/home/neu")]


@pytest.mark.parametrize("origin", ["input", "link", "home"])
async def test_windows_rename_rejects_backslashes_in_checked_source(terminal, monkeypatch, origin):
    sftp = _Sftp()
    folder = r"/C:/ordner\unterordner"
    sftp.entries[folder] = _attrs(0o40755)
    sftp.entries[f"{folder}/datei"] = _attrs(0o100644)
    src = f"{folder}/datei"
    if origin == "link":
        sftp.entries["/C:/link"] = _attrs(0o120777)
        sftp.links["/C:/link"] = folder
        src = "/C:/link/datei"
    elif origin == "home":
        async def realpath(path):
            return folder

        monkeypatch.setattr(sftp, "realpath", realpath)
        src = "datei"

    source = _source(terminal, sftp, "windows")
    with pytest.raises(HTTPException) as err:
        await _call(source.rename(PurePosixPath(src), PurePosixPath("/C:/neu")))
    assert err.value.status_code == 502
    assert "Schrägstriche (/)" in err.value.detail
    assert sftp.renames == []


async def test_posix_rename_accepts_a_backslash_in_a_filename(terminal):
    sftp = _Sftp()
    src = r"/up/datei\alt"
    sftp.entries[src] = _attrs(0o100644)
    with pytest.raises(_Stop):
        await _source(terminal, sftp, "linux").rename(PurePosixPath(src), PurePosixPath("/up/neu"))
    assert sftp.renames == [(src, "/up/neu")]


@pytest.mark.parametrize("path", ["/up/datei", "/home/neu"])
async def test_rename_times_out_with_no_metadata_reply(terminal, monkeypatch, path):
    sftp = _Sftp()
    lstat = sftp.lstat
    cancelled = asyncio.Event()

    async def lstat_without_reply(candidate):
        if candidate == path:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return await lstat(candidate)

    monkeypatch.setattr(terminal, "_RENAME_CHECK_TIMEOUT_S", 0.02, raising=False)
    monkeypatch.setattr(sftp, "lstat", lstat_without_reply)
    source = _source(terminal, sftp, "linux")
    with pytest.raises(HTTPException) as err:
        await asyncio.wait_for(_call(source.rename(PurePosixPath("/up/datei"), PurePosixPath("/home/neu"))), 1)
    assert err.value.status_code == 502
    assert "Zeitüberschreitung" in err.value.detail
    assert cancelled.is_set()
    assert sftp.renames == []


@pytest.mark.parametrize("phase", ["open", "stat"])
async def test_rename_times_out_when_the_login_probe_and_its_cleanup_get_no_reply(terminal, monkeypatch, phase):
    sftp = _Sftp()
    no_reply = asyncio.Event()
    probes = set()

    class Probe:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            await no_reply.wait()

        async def stat(self):
            await no_reply.wait()

    async def open_probe(path, mode):
        assert mode == "xb"
        assert str(PurePosixPath(path).parent) in sftp.probe_folders
        probes.add(path)
        if phase == "open":
            await no_reply.wait()
        return Probe()

    async def remove_probe(path):
        probes.remove(path)
        await no_reply.wait()

    async def remove_folder(path):
        await rmdir(path)
        await no_reply.wait()

    rmdir = sftp.rmdir
    monkeypatch.setattr(terminal, "_RENAME_CHECK_TIMEOUT_S", 0.02, raising=False)
    monkeypatch.setattr(terminal, "_PROBE_CLEANUP_TIMEOUT_S", 0.02, raising=False)
    monkeypatch.setattr(sftp, "open", open_probe)
    monkeypatch.setattr(sftp, "remove", remove_probe, raising=False)
    monkeypatch.setattr(sftp, "rmdir", remove_folder)
    source = _source(terminal, sftp, "linux")
    task = asyncio.create_task(_call(source.rename(PurePosixPath("/up/datei"), PurePosixPath("/home/neu"))))
    try:
        with pytest.raises(HTTPException) as err:
            await asyncio.wait_for(asyncio.shield(task), 1)
        assert err.value.status_code == 502
        assert "Zeitüberschreitung" in err.value.detail
        assert not probes
        assert not sftp.probe_folders
        assert sftp.renames == []
    finally:
        no_reply.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_login_probe_timeout_preserves_an_existing_entry(terminal, monkeypatch):
    sftp = _Sftp()
    occupied = "/tmp/.nodvard-konto-fest"
    existing = _attrs(0o100600)
    sftp.entries[occupied] = existing
    no_reply = asyncio.Event()
    checking = asyncio.Event()

    async def delayed_collision(path, *_args):
        assert path == occupied
        checking.set()
        await no_reply.wait()
        raise asyncssh.SFTPFailure("Eintrag existiert bereits")

    async def remove(path):
        del sftp.entries[path]

    async def rmdir(path):
        pytest.fail(f"Unbestätigter Probeordner wird entfernt: {path}")

    monkeypatch.setattr(terminal.secrets, "token_hex", lambda _n: "fest")
    monkeypatch.setattr(terminal, "_RENAME_CHECK_TIMEOUT_S", 0.02)
    monkeypatch.setattr(terminal, "_PROBE_CLEANUP_TIMEOUT_S", 0.02)
    monkeypatch.setattr(sftp, "open", delayed_collision)
    monkeypatch.setattr(sftp, "mkdir", delayed_collision)
    monkeypatch.setattr(sftp, "remove", remove, raising=False)
    monkeypatch.setattr(sftp, "rmdir", rmdir)
    source = _source(terminal, sftp, "linux")
    with pytest.raises(HTTPException, match="Zeitüberschreitung"):
        await asyncio.wait_for(_call(source.rename(PurePosixPath("/up/datei"), PurePosixPath("/home/neu"))), 1)

    assert checking.is_set()
    assert sftp.entries.get(occupied) is existing
    assert sftp.renames == []


async def test_rename_cleans_up_a_late_login_probe_folder(terminal, monkeypatch):
    sftp = _Sftp()
    mkdir = sftp.mkdir
    created = asyncio.Event()
    reply = asyncio.Event()

    async def delayed_mkdir(path, attrs):
        await mkdir(path, attrs)
        created.set()
        await reply.wait()

    monkeypatch.setattr(sftp, "mkdir", delayed_mkdir)
    source = _source(terminal, sftp, "linux")
    task = asyncio.create_task(source.rename(PurePosixPath("/up/datei"), PurePosixPath("/home/neu")))
    try:
        await asyncio.wait_for(created.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        reply.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    finally:
        reply.set()
        await asyncio.gather(task, return_exceptions=True)

    assert not sftp.probe_folders
    assert sftp.renames == []


@pytest.mark.parametrize("action", ["upload", "rename"])
async def test_file_actions_probe_the_login_when_mkdir_is_denied(terminal, monkeypatch, action):
    sftp = _Sftp()
    sftp.entries["/up"] = _attrs(0o40755, uid=FOREIGN)
    open_file = sftp.open
    probes = set()

    class Probe:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def stat(self):
            return _attrs(0o100600, uid=FOREIGN)

    async def deny_mkdir(path, attrs):
        raise asyncssh.SFTPPermissionDenied("Ordner dürfen nicht angelegt werden")

    async def open_with_probe(path, mode):
        if ".nodvard-konto-" not in path:
            return await open_file(path, mode)
        if PurePosixPath(path).parent != PurePosixPath("/up"):
            raise asyncssh.SFTPPermissionDenied("Hier dürfen keine Dateien angelegt werden")
        assert mode == "xb"
        probes.add(path)
        return Probe()

    async def remove_probe(path):
        probes.remove(path)

    monkeypatch.setattr(sftp, "mkdir", deny_mkdir)
    monkeypatch.setattr(sftp, "open", open_with_probe)
    monkeypatch.setattr(sftp, "remove", remove_probe, raising=False)
    with pytest.raises(_Stop):
        await _run(_source(terminal, sftp, "linux"), action, "/up/neu")
    if action == "rename":
        assert sftp.renames == [("/up/datei", "/up/neu")]
    else:
        assert len(sftp.calls) == 1
        operation, temp_path = sftp.calls[0]
        assert operation == "open"
        assert temp_path.startswith("/up/.neu.nodvard-tmp-")
    assert not probes


async def test_timed_out_file_probe_waits_for_open_and_removes_it(terminal, monkeypatch):
    probes = set()
    opened = asyncio.Event()
    closed = []

    class Probe:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            closed.append(True)

    async def create_probe(path):
        await asyncio.sleep(0.03)
        probes.add(path)
        opened.set()
        return Probe()

    async def open_probe(path, mode):
        assert mode == "xb"
        return await asyncio.shield(asyncio.create_task(create_probe(path)))

    async def remove_probe(path):
        probes.remove(path)

    sftp = SimpleNamespace(open=open_probe, remove=remove_probe)
    monkeypatch.setattr(terminal, "_PROBE_CLEANUP_TIMEOUT_S", 0.1)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await terminal._probe_file_uid(sftp, "/up/.nodvard-konto-uid-test", private=False)

    await asyncio.wait_for(opened.wait(), 1)
    assert closed == [True]
    assert probes == set()


async def test_rename_refuses_to_skip_a_directory_without_search_permission(terminal, monkeypatch):
    sftp = _Sftp()
    sftp.entries["/up/ordner"] = _attrs(0o40700)
    lstat = sftp.lstat

    async def lstat_as_non_root(path):
        if path.startswith("/up/ordner/"):
            raise asyncssh.SFTPPermissionDenied("Zugriff verweigert")
        return await lstat(path)

    monkeypatch.setattr(sftp, "lstat", lstat_as_non_root)
    source = _source(terminal, sftp, "linux")
    with pytest.raises(HTTPException) as err:
        await _call(source.rename(PurePosixPath("/up/ordner/../datei"), PurePosixPath("/home/neu")))
    assert err.value.status_code == 502
    assert "Zugriff verweigert" in err.value.detail
    assert sftp.renames == []


@pytest.mark.parametrize("slow_close", [False, True], ids=["normal-close", "slow-close"])
async def test_move_probes_the_login_once_for_both_paths(terminal, monkeypatch, slow_close):
    sftp = _Sftp()
    sftp.entries["/up"] = _attrs(0o40755, uid=FOREIGN)
    sftp.entries["/home"] = _attrs(0o40755, uid=FOREIGN)
    opened = []
    removed = []

    class Probe:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            if slow_close:
                await asyncio.Event().wait()

        async def stat(self):
            return _attrs(0o100600, uid=FOREIGN)

    async def open_probe(path, mode):
        assert mode == "xb"
        assert str(PurePosixPath(path).parent) in sftp.probe_folders
        opened.append(path)
        return Probe()

    async def remove_probe(path):
        removed.append(path)

    monkeypatch.setattr(terminal, "_PROBE_CLEANUP_TIMEOUT_S", 0.02)
    monkeypatch.setattr(sftp, "open", open_probe)
    monkeypatch.setattr(sftp, "remove", remove_probe, raising=False)
    source = _source(terminal, sftp, "linux")
    with pytest.raises(_Stop):
        await asyncio.wait_for(source.rename(PurePosixPath("/up/datei"), PurePosixPath("/home/ziel")), 1)
    assert sftp.renames == [("/up/datei", "/home/ziel")]
    assert len(opened) == 1
    assert removed == opened
    assert not sftp.probe_folders


async def test_move_keeps_a_link_as_the_source_itself(terminal):
    sftp = _Sftp()
    with pytest.raises(_Stop):
        await _source(terminal, sftp, "linux").rename(PurePosixPath("/up/fremd"), PurePosixPath("/up/ziel"))
    assert sftp.renames == [("/up/fremd", "/up/ziel")]


async def test_move_resolves_a_trusted_link_in_the_source_parent(terminal):
    sftp = _Sftp()
    sftp.entries["/up/ordner/datei"] = _attrs(0o100644)
    with pytest.raises(_Stop):
        await _source(terminal, sftp, "linux").rename(PurePosixPath("/up/eigen/datei"), PurePosixPath("/up/ziel"))
    assert sftp.renames == [("/up/ordner/datei", "/up/ziel")]


@pytest.mark.parametrize(
    ("link", "parent", "alias", "expected"),
    [
        ("/up/ordner", "/up/eigen", "/up/ordner", "/up/ordner/neu"),
        ("ordner", "/up/eigen", "/up/ordner", "/up/ordner/neu"),
        ("/up/ordner", "/up/alias", "/up/eigen", "/up/ordner/neu"),
        ("/up/ordner", "/up/alias", "//up/eigen", "/up/ordner/neu"),
        ("/up/ordner", "/up/alias", "/up/ordner", "/up/alias/neu"),
    ],
    ids=["live-link", "broken-link", "alias-through-source", "alias-double-slash", "alias-stays-valid"],
)
async def test_move_a_link_into_its_target_folder(terminal, monkeypatch, link, parent, alias, expected):
    sftp = _Sftp()
    sftp.links["/up/eigen"] = link
    sftp.entries["/up/alias"] = _attrs(0o120777)
    sftp.links["/up/alias"] = alias
    lstat = sftp.lstat

    async def canonical_lstat(path):
        return await lstat("/" + path.lstrip("/"))

    async def readlink(path):
        return sftp.links["/" + path.lstrip("/")]

    async def rename(src, dst):
        dst = "/" + dst.lstrip("/")
        sftp.entries[dst] = sftp.entries.pop(src)
        sftp.links[dst] = sftp.links.pop(src)

    async def stat(path):
        entry = PurePosixPath("/" + path.lstrip("/"))
        while str(entry.parent) in sftp.links:
            entry = entry.parent.parent / sftp.links[str(entry.parent)] / entry.name
        await sftp.lstat(str(entry))
        return await sftp.lstat(str(entry.parent / sftp.links[str(entry)]))

    monkeypatch.setattr(sftp, "lstat", canonical_lstat)
    monkeypatch.setattr(sftp, "readlink", readlink)
    monkeypatch.setattr(sftp, "rename", rename)
    monkeypatch.setattr(sftp, "stat", stat, raising=False)
    source = _source(terminal, sftp, "linux")
    entry = await _call(source.rename(PurePosixPath("/up/eigen"), PurePosixPath(parent) / "neu"))

    assert "/up/eigen" not in sftp.entries
    assert sftp.links == {"/up/fremd": "/etc", "/up/alias": alias, "/up/ordner/neu": link}
    assert entry.path == expected
    assert entry.name == "neu"
    assert entry.is_dir == link.startswith("/")
    if entry.is_dir:
        assert await _call(source.stat(PurePosixPath(entry.path))) == entry
    else:
        assert (await sftp.lstat(entry.path)).permissions == 0o120777
        assert entry.metadata == {"symlink": True, "broken": True}
