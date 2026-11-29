"""Ziel-Prüfung beim Hochladen, Ordner anlegen und Verschieben: Texte passen zu jeder Aktion, bei Ordner anlegen und
Umbenennen zählt nur der Elternordner."""

from __future__ import annotations

import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

TERMINAL_SRC = Path(__file__).resolve().parents[2] / "extensions" / "terminal" / "src"
FOREIGN = 1000


class _NoSuchFile(Exception):
    code = 2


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
        self.calls: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def realpath(self, path):
        return "/up"

    async def lstat(self, path):
        if path in self.entries:
            return self.entries[path]
        raise _NoSuchFile()

    async def readlink(self, path):
        return self.links[path]

    async def open(self, path, *args):
        if ".nodvard-konto-" in path:
            raise _NoSuchFile()
        self.calls.append(("open", path))
        raise _Stop

    async def mkdir(self, path):
        self.calls.append(("mkdir", path))
        raise _Stop

    async def rename(self, src, dst):
        self.calls.append(("rename", dst))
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
    return await source.rename(PurePosixPath("/up/quelle"), path)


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
    assert "nichts geändert" in text or "ändert Deck das Ziel nicht" in text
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
