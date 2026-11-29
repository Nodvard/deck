"""Welche Server für Bots taugen und was der Docker-Probelauf dort ergibt."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from nodvard_sdk.errors import error_message

from . import commands

DEFAULT_TAG = "bots"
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
    try:
        version = await ctx.exec.run_argv(host, commands.docker_version(), timeout_s=30)
    except Exception as exc:
        raise HostProblem(f"Server nicht erreichbar: {error_message(exc)}") from exc
    if version.exit_code != 0:
        text = (version.stderr or "").lower()
        if "permission denied" in text:
            raise HostProblem(DOCKER_DENIED)
        raise HostProblem(NO_DOCKER)
    numbers: list[int] = []
    for argv in commands.user_ids():
        result = await ctx.exec.run_argv(host, argv, timeout_s=15)
        out = result.stdout.strip()
        if result.exit_code != 0 or not out.isdigit():
            raise HostProblem("Die Benutzernummer des Zugangs ließ sich nicht lesen.")
        numbers.append(int(out))
    if numbers[0] == 0:
        raise HostProblem(ROOT_REFUSED)
    return Probe(version.stdout.strip(), numbers[0], numbers[1])
