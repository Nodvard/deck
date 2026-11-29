"""Shell im Container eines Bots über das Terminal des Kerns (`ScopedTerminalTarget`, scope `bot`)."""
from __future__ import annotations

import shlex
from contextlib import AsyncExitStack
from typing import Any

from . import commands
from .host import HostProblem, check_host, tag_of
from .logs import LogRefused, read_target
from .store import BotStore


class ShellRefused(RuntimeError):
    """Fertiger Satz für die Fehlermeldung des Terminals."""

    readable = True


class _ShellSession:
    def __init__(self, process: Any, stack: AsyncExitStack) -> None:
        self._process = process
        self._stack = stack

    async def read(self):
        while True:
            data = await self._process.stdout.read(65536)
            if not data:
                return
            yield data

    async def write(self, data: bytes) -> None:
        self._process.stdin.write(data)
        await self._process.stdin.drain()

    async def resize(self, cols: int, rows: int) -> None:
        self._process.change_terminal_size(cols, rows)

    async def close(self) -> None:
        await self._stack.aclose()

    @property
    def exit_code(self) -> int | None:
        return self._process.exit_status


class BotShell:
    """Shell als der Benutzer des Bots; eine Bequemlichkeit, keine Sicherheitsgrenze."""

    scope = "bot"

    def __init__(self, ctx: Any, store: BotStore) -> None:
        self._ctx = ctx
        self._store = store

    async def can_open_in(self, host: Any, ref: str) -> bool:
        if not host.has_credential or not isinstance(ref, str) or not commands.NAME_RE.fullmatch(ref):
            return False
        entry = (await self._store.bots()).get(ref)
        if not entry or entry.get("host_id") != host.id or entry.get("name") != ref:
            return False
        try:
            check_host(host, tag_of(await self._ctx.settings.get()))
        except HostProblem:
            return False
        return True

    async def open_in(self, host: Any, ref: str, *, cols: int, rows: int) -> _ShellSession:
        if not await self.can_open_in(host, ref):
            raise ShellRefused("Diesen Bot gibt es auf dem Server nicht (mehr).")
        try:
            target = await read_target(self._ctx, host, ref)
        except LogRefused as exc:
            raise ShellRefused(str(exc)) from None
        if not target.running:
            raise ShellRefused("Der Bot läuft gerade nicht. Starte ihn, dann gibt es eine Shell.")
        try:
            # Über die geprüfte Kennung, damit kein anderer Container unter dem Namen dazwischenkommt.
            command = shlex.join(commands.shell(target.container_id, target.user))
        except ValueError:
            raise ShellRefused("Der Container läuft nicht als der Benutzer des Bots. Wähle „Reparieren“.") from None
        stack = AsyncExitStack()
        try:
            process = await stack.enter_async_context(self._ctx.exec.open_shell(host, cols=cols, rows=rows, command=command))
        except BaseException:
            await stack.aclose()
            raise
        return _ShellSession(process, stack)
