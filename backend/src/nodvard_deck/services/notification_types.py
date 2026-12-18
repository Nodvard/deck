"""Meldungsarten und Vorgaben für den Push-Versand."""

import json
import re
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from ..edition import DECK, Edition

SETTING_KEY = "notifications.push_types"
Priority = Literal["min", "low", "default", "high", "urgent"]

TYPES = {
    "account.password_attempts": "Passwort wird durchprobiert",
    "account.totp_attempts": "Zwei-Faktor-Code wird durchprobiert",
    "account.recovery_used": "Wiederherstellungs-Code benutzt",
    "account.changed": "Kontozugang geändert",
    "deck.backup_failed": "Deck-Sicherung fehlgeschlagen",
    "deck.extension_removed": "Erweiterung in installierter Version nicht enthalten",
    "deck.extension_permissions": "Modul wartet auf die Bestätigung neuer Rechte",
    "deck.security_update": "Deck-Sicherheitsupdate verfügbar",
    "deck.update_result": "Deck-Update abgeschlossen oder abgebrochen",
    "host.down": "Server nicht erreichbar",
    "host.up": "Server wieder erreichbar",
    "host.ping_down": "Ping oder ersatzweise Port-Prüfung ausgefallen",
    "host.ping_up": "Ping oder ersatzweise Port-Prüfung wieder erreichbar",
    "host.packet_loss": "Paketverlust",
    "host.packet_loss_up": "Paketverlust beendet",
    "host.reboot": "Ungeplanter Neustart oder wieder stabil",
    "host.metrics_missing": "Server liefert keine Messwerte",
    "host.metrics_recovered": "Server liefert wieder Messwerte",
    "secret.soon": "Zugang läuft in höchstens 14 Tagen ab",
    "secret.due": "Zugang läuft in höchstens 3 Tagen ab",
    "secret.expired": "Zugang abgelaufen",
}


class PushPreference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = True
    priority: Priority | None = None


class NotificationTypeOut(BaseModel):
    id: str
    label: str


def _edition_label(label: str, edition: Edition) -> str:
    if edition.choose_modules:
        return label
    return re.sub(r"\bDeck\b", edition.product_name.removeprefix("Nodvard "), label)


def _extension_in_edition(ext_dir: Path, edition_id: str) -> bool:
    try:
        data = tomllib.loads((ext_dir / "extension.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    ext = data.get("extension")
    editions = ext.get("editions") if isinstance(ext, dict) else None
    return isinstance(editions, list) and edition_id in editions


def catalog(extensions_dir: Path, *, edition: Edition | None = None) -> dict[str, str]:
    current = edition or DECK
    types = {
        key: _edition_label(label, current)
        for key, label in TYPES.items()
        if current.repo_tools or key != "deck.update_result"
    }
    for path in sorted(extensions_dir.glob("*/notification-types.json")):
        if not current.choose_modules and not _extension_in_edition(path.parent, current.id):
            continue
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(entries, dict):
            continue
        for key, label in entries.items():
            if isinstance(key, str) and isinstance(label, str):
                types.setdefault(key, _edition_label(label, current))
    return types


def defaults(types: dict[str, str] | None = None) -> dict[str, dict]:
    return {key: PushPreference().model_dump() for key in (types if types is not None else TYPES)}


def preferences_or_empty(stored: object) -> dict[str, Any]:
    return stored if isinstance(stored, dict) else {}


def with_defaults(stored: object, types: dict[str, str]) -> dict[str, dict]:
    return defaults(types) | preferences_or_empty(stored)
