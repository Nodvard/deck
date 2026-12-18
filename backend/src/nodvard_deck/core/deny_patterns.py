"""Die Sperrliste des Gates (Standard von `security.deny_patterns`); sie darf ergänzt, aber nicht geleert werden."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from contextlib import suppress
from dataclasses import dataclass


@dataclass(frozen=True)
class DenyPattern:
    id: str
    pattern: re.Pattern[str]
    description: str
    origin: str = "ported"      # "ported" = Grundbestand | "added" = Ergänzung


def compile_pattern(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


_p = compile_pattern


def compile_custom_pattern(pattern: str) -> re.Pattern[str]:
    try:
        return _p(pattern)
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError(str(exc)) from exc


# Schmale Sperrliste statt Fähigkeits-Whitelist: Die KI soll handlungsfähig bleiben, Sicherheit kommt aus
# Nachvollziehbarkeit (Protokoll, Freigabe) und nicht aus Einschränkung. Die Muster sind eng gefasst und getestet; beim
# Ändern erst den Regressionstest anfassen.
PORTED_DENY_PATTERNS: tuple[DenyPattern, ...] = (
    # `(\s|$)`: Auch `rm -rf /` am Ende des Befehls muss greifen, ein Pflichtzeichen nach dem Schrägstrich ließ es
    # durch.
    DenyPattern("rm-rf-root", _p(r"rm\s+-rf\s+/(\s|$)"),
                "Löschen des Wurzelverzeichnisses"),
    DenyPattern("rm-rf-root-glob", _p(r"rm\s+-rf\s+/\*"),
                "Löschen aller Einträge unter /"),
    DenyPattern("rm-rf-system", _p(r"rm\s+-rf\s+/(bin|boot|etc|home|lib|opt|root|sbin|srv|usr|var)(\s|/?$)"),
                "Löschen eines Systemverzeichnisses"),
    DenyPattern("mkfs", _p(r"\bmkfs(\.\w+)?\b"),
                "Dateisystem neu anlegen"),
    DenyPattern("dd-to-device", _p(r"\bdd\s+[^\n]*of=/dev/(?!null)"),
                "Direktes Überschreiben eines Blockgeräts (/dev/null ausgenommen)"),
    DenyPattern("fork-bomb", _p(r":\(\)\s*\{[^}]*:\|:[^}]*\}\s*;\s*:"),
                "Fork-Bomb"),
    DenyPattern("redirect-to-disk", _p(r">\s*/dev/sd[a-z]\d*\b"),
                "Umleitung direkt auf eine Festplatte"),
    DenyPattern("mkswap", _p(r"\bmkswap\b"),
                "Swap-Signatur schreiben"),
    DenyPattern("userdel-root", _p(r"\buserdel\s+root\b"),
                "Root-Benutzer löschen"),
    DenyPattern("iptables-flush", _p(r"iptables\s+-F\b"),
                "Alle Firewall-Regeln verwerfen"),
    DenyPattern("ufw-disable", _p(r"ufw\s+disable\b"),
                "Firewall abschalten"),
    DenyPattern("kill-ssh-access", _p(r"systemctl\s+(disable|stop|mask)\s+(ssh|sshd)\b"),
                "SSH-Zugang kappen"),
    DenyPattern("chmod-777-root", _p(r"chmod\s+-R\s+777\s+/\s*$"),
                "Rechte auf / vollständig öffnen"),
    DenyPattern("curl-pipe-shell", _p(r"curl[^|;]*\|\s*(sudo\s+)?(ba)?sh\b"),
                "Skript aus dem Netz direkt in eine Shell pipen"),
    DenyPattern("wget-pipe-shell", _p(r"wget[^|;]*\|\s*(sudo\s+)?(ba)?sh\b"),
                "Skript aus dem Netz direkt in eine Shell pipen"),
)

# Ergänzungen zum Grundbestand, bewusst getrennt gehalten.
ADDED_DENY_PATTERNS: tuple[DenyPattern, ...] = (
    DenyPattern("wipefs", _p(r"\bwipefs\b"),
                "Dateisystem-Signaturen löschen", origin="added"),
    DenyPattern("zpool-destroy", _p(r"\bzpool\s+destroy\b"),
                "ZFS-Pool zerstören", origin="added"),
    DenyPattern("lvm-force-remove", _p(r"\b(lvremove|vgremove|pvremove)\b[^\n]*-[a-zA-Z]*f"),
                "LVM-Struktur erzwungen entfernen (local-lvm hält alle VM-Disks)", origin="added"),
    DenyPattern("authorized-keys-truncate", _p(r"(?<!>)>\s*\S*authorized_keys\b"),
                "authorized_keys überschreiben statt anhängen (>> bleibt erlaubt)", origin="added"),
)

DEFAULT_DENY_PATTERNS: tuple[DenyPattern, ...] = (
    *PORTED_DENY_PATTERNS,
    *ADDED_DENY_PATTERNS,
)

# Bewusst nicht gesperrt: reboot, shutdown, systemctl restart, docker restart/stop, pct stop, qm stop, apt upgrade.
# Sie sind reversibel und gehören zur Remediation; der Schutz dagegen ist das Anti-Flapping, nicht ein Verbot.
#
# Ebenfalls nicht hier: der Name eines bestimmten Zugangsdienstes in "kill-ssh-access". Wer einen weiteren Dienst
# schützen will, ergänzt das über `security.deny_patterns`.


# Ebenfalls nicht hier: die Prüfung auf feste Hostnamen einer Installation (Fehlschluss "Host offline -> restart
# <hostname>_server"). Sie ist keine generische Regel und gehört in eine Erweiterung.


def match_deny_patterns(command: str) -> DenyPattern | None:
    """Erster Treffer in der eingebauten Sperrliste."""
    for dp in DEFAULT_DENY_PATTERNS:
        if dp.pattern.search(command):
            return dp
    return None


CUSTOM_CHECK_QUEUE_TIMEOUT_S = 3.0
CUSTOM_CHECK_TIMEOUT_S = 3.0
_custom_check_slots = asyncio.Semaphore(4)
_CUSTOM_CHECK_SCRIPT = """
import json
import re
import sys

command, patterns = json.load(sys.stdin)
for index, pattern in enumerate(patterns):
    if re.search(pattern, command, re.IGNORECASE):
        print(index)
        break
"""


async def _search_custom(command: str, extra: tuple[DenyPattern, ...]) -> DenyPattern | None:
    """Prüft eigene Muster in einem Prozess, der bei Fristablauf beendet werden kann."""
    async with asyncio.timeout(CUSTOM_CHECK_QUEUE_TIMEOUT_S) as deadline, _custom_check_slots:
        deadline.reschedule(asyncio.get_running_loop().time() + CUSTOM_CHECK_TIMEOUT_S)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-S", "-c", _CUSTOM_CHECK_SCRIPT,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            data = json.dumps((command, [item.pattern.pattern for item in extra])).encode("ascii")
            output, _ = await process.communicate(data)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if process.returncode:
            raise OSError("Sperrmusterprüfung fehlgeschlagen")
        return extra[int(output)] if output else None


async def check_command(command: str, extra: tuple[DenyPattern, ...]) -> tuple[str, str] | None:
    """Liefert Regel und Grund für die Ablehnung eines Befehls."""
    matched = match_deny_patterns(command)
    if matched is None and extra:
        try:
            matched = await _search_custom(command, extra)
        except TimeoutError:
            return "deny_pattern:custom-check", "Die Prüfung der eigenen Sperrmuster hat zu lange gedauert."
        except (OSError, NotImplementedError):
            return "deny_pattern:custom-check", "Die eigenen Sperrmuster konnten nicht geprüft werden."
    if matched is not None:
        return f"deny_pattern:{matched.id}", matched.description
    return None
