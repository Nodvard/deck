"""Inhaltssuche mit einem lokalen Dateileser anstelle der SFTP-Verbindung."""

from __future__ import annotations

import asyncio
import importlib
import os
import stat
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def terminal_module(monkeypatch):
    source = Path(__file__).resolve().parents[2] / "extensions" / "terminal" / "src"
    monkeypatch.syspath_prepend(str(source))
    yield importlib.import_module("nodvard_deck_ext_terminal")
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_terminal"):
            del sys.modules[name]


class _LocalFile:
    def __init__(self, path):
        self.path = path

    async def __aenter__(self):
        self.file = self.path.open("rb")
        return self

    async def __aexit__(self, *args):
        self.file.close()

    async def read(self, size):
        return self.file.read(size)


class _LocalSftp:
    async def stat(self, path):
        return SimpleNamespace(permissions=Path(path).stat().st_mode)

    def open(self, path, mode):
        assert mode == "rb"
        return _LocalFile(Path(path))


@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "expected"), [
    ("Grüße vom Quetzalcoatl".encode(), True),
    (b"\x00quetzalcoatl", False),
    (b"quetzalcoatl\x00", False),
    (b"anderer Inhalt", False),
])
async def test_content_search_rejects_nul_bytes(terminal_module, tmp_path, content, expected):
    path = tmp_path / "programm"
    path.write_bytes(content)
    source = terminal_module._SshFileSource(None, "test")

    assert await source._content_matches(_LocalSftp(), str(path), "quetzalcoatl") is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("permissions", [stat.S_IFIFO, stat.S_IFSOCK, stat.S_IFCHR, stat.S_IFBLK, None, 0o644])
async def test_content_search_does_not_open_special_or_unknown_files(terminal_module, tmp_path, permissions):
    path = tmp_path / "queue"
    path.write_bytes(b"quetzalcoatl")
    opened = []

    class Sftp(_LocalSftp):
        async def stat(self, path):
            return SimpleNamespace(permissions=permissions)

        def open(self, path, mode):
            opened.append(path)
            return super().open(path, mode)

    source = terminal_module._SshFileSource(None, "test")

    assert await source._content_matches(Sftp(), str(path), "quetzalcoatl") is False
    assert opened == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs brauchen Unix")
@pytest.mark.asyncio
async def test_content_search_skips_a_fifo_without_a_writer(terminal_module, tmp_path):
    path = tmp_path / "queue"
    os.mkfifo(path)
    opened = []

    class Sftp(_LocalSftp):
        def open(self, path, mode):
            opened.append(path)
            raise OSError("Die Test-Pipe darf nicht blockierend geöffnet werden.")

    source = terminal_module._SshFileSource(None, "test")

    assert await source._content_matches(Sftp(), str(path), "quetzalcoatl") is False
    assert opened == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["stat", "open", "read"])
async def test_content_search_times_out(terminal_module, tmp_path, monkeypatch, stage):
    path = tmp_path / "README"
    path.write_bytes(b"quetzalcoatl")
    monkeypatch.setattr(terminal_module, "_CONTENT_TIMEOUT_S", 0.01, raising=False)
    blocked = asyncio.Event()
    closed = []

    class Sftp(_LocalSftp):
        async def stat(self, path):
            if stage == "stat":
                await blocked.wait()
            return await super().stat(path)

        @asynccontextmanager
        async def open(self, path, mode):
            if stage == "open":
                await blocked.wait()
            try:
                yield self
            finally:
                closed.append(path)

        async def read(self, size):
            await blocked.wait()

    source = terminal_module._SshFileSource(None, "test")

    result = await asyncio.wait_for(source._content_matches(Sftp(), str(path), "quetzalcoatl"), timeout=1)

    assert result is False
    assert closed == ([str(path)] if stage == "read" else [])
