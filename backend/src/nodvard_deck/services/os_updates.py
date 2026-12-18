"""Liest die öffentlichen Statusdateien eines Nodvard-OS-Geräts."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

import asyncssh
from pydantic import BaseModel

from ..core import ssh

_MAX_BYTES = 8192
_PHASES = {"idle", "preparing", "snapshotting", "updating", "checking", "rolling_back"}
_RESULTS = {
    "succeeded": "success",
    "failed": "failed",
    "rolled_back": "rolled_back",
    "rollback_failed": "rollback_failed",
}


class OsAvailableUpdateOut(BaseModel):
    version: str


class OsUpdateAttemptOut(BaseModel):
    at: datetime
    result: str
    version: str | None = None
    message: str | None = None


class OsUpdateStateOut(BaseModel):
    current_version: str
    available_update: OsAvailableUpdateOut | None = None
    last_update_attempt: OsUpdateAttemptOut | None = None


async def _read_document(sftp: asyncssh.SFTPClient, path: str) -> dict[str, Any]:
    attrs = await sftp.lstat(path)
    if attrs.type != asyncssh.FILEXFER_TYPE_REGULAR or attrs.size is None or attrs.size > _MAX_BYTES:
        raise ValueError
    handle = await sftp.open(path, "rb")
    raw = await handle.read(_MAX_BYTES + 1)
    await handle.close()
    if len(raw) > _MAX_BYTES:
        raise ValueError
    document = json.loads(raw)
    if not isinstance(document, dict) or type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        raise ValueError
    return document


def _short_text(value: object, max_length: int) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= max_length and value.isprintable():
        return value
    return None


def _update_attempt(report: dict[str, Any]) -> OsUpdateAttemptOut | None:
    state = report.get("state")
    if not isinstance(state, str) or type(report.get("reboot_required")) is not bool:
        raise ValueError
    if state in _PHASES:
        return None
    at = report.get("updated_at")
    result = _RESULTS.get(state)
    if result is None or not isinstance(at, str):
        raise ValueError
    timestamp = datetime.fromisoformat(at)
    if timestamp.tzinfo is None:
        raise ValueError
    return OsUpdateAttemptOut(
        at=timestamp, result=result, version=_short_text(report.get("target_version"), 64),
        message=_short_text(report.get("message"), 512),
    )


async def read_state(conn: asyncssh.SSHClientConnection, *, timeout_s: float = 3.0) -> OsUpdateStateOut | None:
    sftp = None
    try:
        async with asyncio.timeout(min(timeout_s, 3.0)):
            sftp = await ssh.start_sftp(conn)
            release = await _read_document(sftp, "/etc/nodvard-release")
            version = _short_text(release.get("version"), 64)
            if version is None:
                return None
            report = await _read_document(sftp, "/var/lib/nodvard/update.json")
            # Die Zielversion gehört zum Versuch. Der Bericht meldet keine Update-Angebote.
            return OsUpdateStateOut(current_version=version, last_update_attempt=_update_attempt(report))
    except TimeoutError:
        raise
    except (asyncssh.Error, OSError, ValueError, RecursionError):
        return None
    finally:
        # Nach einem Zeitlimit kann auch die Bestätigung beim Schließen ausbleiben.
        if sftp is not None:
            sftp.exit()
