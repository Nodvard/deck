"""Welche Server für Bots taugen und was der Docker-Probelauf dort ergibt."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from nodvard_sdk.errors import error_message
from nodvard_sdk.types import ExecResult

from . import commands

DEFAULT_TAG = "bots"
_MAX_ID = 2**32 - 1
NOT_LINUX = "Bots laufen nur auf Linux-Servern mit Docker."
NO_DOCKER = (
    "Auf diesem Server ist Docker nicht erreichbar. Installiere Docker und nimm den Zugang von Nodvard Deck in die "
    "Gruppe docker auf, dann klappt es."
)
DOCKER_DENIED = (
    "Auf diesem Server darf Nodvard Deck Docker nicht frei benutzen (Modus „Nur bedienen“ oder der Zugang ist nicht in "
    "der Gruppe docker). Bots brauchen den vollen Docker-Zugang."
)
ROOT_REFUSED = "Mit einem root-Zugang legt Deck keine Bots an. Nimm einen normalen Benutzer als Zugang des Servers."


class HostProblem(Exception):
    """Der Server taugt (noch) nicht für Bots; der Text sagt warum."""


class ProbeProblem(HostProblem):
    """Die Bot-Prüfung ist gescheitert und hat eine Meldung ohne interne Details."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Probe:
    docker_version: str
    uid: int
    gid: int


def tag_of(settings: dict[str, Any]) -> str:
    return str(settings.get("bot_host_tag") or DEFAULT_TAG)


def check_host(host: Any, tag: str) -> None:
    if tag not in (host.tags or []):
        raise HostProblem("Dieser Server ist nicht als Bot-Server markiert.")
    if host.os_family != "linux":
        raise HostProblem(NOT_LINUX)


async def probe(ctx: Any, host: Any) -> Probe:
    """Nur lesend: Docker ohne sudo erreichbar, Benutzer- und Gruppennummer des Zugangs."""
    async def query(argv: list[str], timeout_s: int) -> ExecResult:
        try:
            return await ctx.exec.run_argv(host, argv, timeout_s=timeout_s)
        except Exception as exc:
            reason = error_message(exc, "Server nicht erreichbar. Prüfe den Zugang in den Server-Einstellungen.")
            raise ProbeProblem(reason) from exc

    version = await query(commands.docker_version(), timeout_s=30)
    if version.exit_code != 0:
        text = (version.stderr or "").lower()
        if "permission denied" in text:
            raise ProbeProblem(DOCKER_DENIED)
        raise ProbeProblem(NO_DOCKER)
    numbers: list[int] = []
    for argv, field in zip(commands.user_ids(), ("Benutzernummer", "Gruppennummer"), strict=True):
        result = await query(argv, timeout_s=15)
        out = result.stdout.strip()
        number = int(out) if len(out) <= 10 and out.isascii() and out.isdecimal() else None
        if result.exit_code != 0 or number is None or number > _MAX_ID:
            raise ProbeProblem(f"Die {field} des Zugangs ließ sich nicht lesen.")
        numbers.append(number)
    if numbers[0] == 0:
        raise ProbeProblem(ROOT_REFUSED)
    return Probe(version.stdout.strip(), numbers[0], numbers[1])
