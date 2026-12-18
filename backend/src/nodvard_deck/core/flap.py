"""Anti-Flapping im Gate: Dieselbe Aktion (Fingerprint) darf im Zeitfenster nur begrenzt oft laufen, für jeden Aufrufer.
Der Fingerprint ist ein SHA-256 über (Host, Aktionstyp, normalisierte Payload) und erfasst auch strukturierte Payloads,
nicht nur wortgleiche Befehle."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from typing import Any

from sqlalchemy import func, insert, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import new_id, utcnow
from ..models import ActionFlapHistory

MAX_COUNT = 3
WINDOW_SECONDS = 900.0


def _normalize_command(command: str) -> str:
    if "\r" in command:
        return command
    line, newline, tail = command.lstrip(" \t\n").partition("\n")
    if tail.strip(" \t\n"):
        return command
    has_regex_operator = "=~" in line
    out: list[str] = []
    quote = ""
    escaped = False
    space = False
    for index, char in enumerate(line):
        if not quote and not escaped and char in " \t":
            space = True
            continue
        if space and out:
            out.append(" ")
        space = False
        out.append(char)
        if escaped:
            escaped = False
        # Das zweite Dollarzeichen von $$ beginnt kein Zitat.
        elif (char == "\\" and quote != "'") or (not quote and line.startswith("$$", index)):
            escaped = True
        elif not quote and line.startswith("$'", index):
            quote = "$'"
            escaped = True
        # In Bash-Regulärausdrücken kann auch unzitierter Leerraum zum Muster gehören.
        elif has_regex_operator and not quote and line.startswith("[[", index):
            return command
        # Ersetzungen und mehrzeilige Shell-Eingaben haben eigene Regeln.
        elif quote not in ("'", "$'") and (
            char == "`"
            or (char == "$" and line.startswith(("$(", "${"), index))
            or (not quote and line.startswith(("<(", ">("), index))
            or (newline and not quote and line.startswith("<<", index))
        ):
            return command
        elif quote:
            if char == quote[-1]:
                quote = ""
        elif char in "'\"":
            quote = char
    if newline and (quote or escaped):
        return command
    return "".join(out)


def fingerprint(
    host_id: str | None, action_type: str, payload: dict[str, Any], *, command_field: str | None = None,
    posix_shell: bool = False,
) -> str:
    command = payload.get(command_field) if command_field else None
    if command_field is not None and isinstance(command, str):
        command_payload = {command_field: _normalize_command(command) if posix_shell else command}
        script_id = payload.get("script_id")
        if action_type == "script.run" and payload.get("secret_params") and isinstance(script_id, str):
            command_payload["script_id"] = script_id
        payload = command_payload
    normalized = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    raw = f"{host_id or ''}::{action_type}::{normalized}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def check_and_record(
    session: AsyncSession, *, host_id: str | None, action_type: str, payload: dict[str, Any],
    command_field: str | None = None, posix_shell: bool = False,
) -> tuple[str, bool]:
    """Gibt `(fingerprint, blocked)` zurück. Gezählt werden nicht geblockte Versuche im Zeitfenster; ist das Limit
    erreicht, wird dieser Versuch als `blocked` aufgezeichnet und zählt selbst nicht als erlaubter Versuch."""
    fp = fingerprint(host_id, action_type, payload, command_field=command_field, posix_shell=posix_shell)
    now = utcnow()
    history = ActionFlapHistory.__table__
    count = select(func.count()).where(
        history.c.fingerprint == fp,
        history.c.ts >= now - timedelta(seconds=WINDOW_SECONDS),
        history.c.blocked.is_(False),
    ).scalar_subquery()
    # SQLite hält beim INSERT bereits die Schreibsperre, wenn es das Kontingent liest.
    values = select(
        literal(new_id()), literal(host_id), literal(fp),
        literal(now, type_=history.c.ts.type), count >= MAX_COUNT,
    )
    statement = insert(history).from_select(
        [history.c.id, history.c.host_id, history.c.fingerprint, history.c.ts, history.c.blocked],
        values,
    ).returning(history.c.blocked)
    await session.flush()
    result = await session.execute(statement)
    return fp, result.scalar_one()
