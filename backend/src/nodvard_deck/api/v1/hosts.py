"""Server, Gruppen und Zugangsdaten (docs/04-API.md, Abschnitt 3)."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import sqlite3
import unicodedata
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import asyncssh
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from nodvard_sdk import ActionRequest, ActionSpec, Actor, GateOutcome, HostProvider, Risk
from nodvard_sdk.errors import error_message
from nodvard_sdk.types import public_guest_metadata
from pydantic import BaseModel, Field, ValidationInfo, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ...core import gate as gate_service
from ...core import ssh, ssh_retry
from ...core.error_text import describe_connection_error, is_expected_connection_error
from ...core.host_actions import provider_action_specs, undeclared_field
from ...core.metrics_history import (
    get_metrics_collector,
    guest_metrics_fallback,
    metrics_provider_owner,
    resolve_metrics_provider,
    without_filesystem_metrics,
)
from ...core.schema_check import SchemaError, check_value
from ...db.session import release_connection
from ...ext.runtime import get_extension_runtime
from ...models import Action, Host, HostCredential, HostGroup, HostMerge, KnownHostKey, User
from ...services import audit as audit_service
from ...services import extensions as extensions_service
from ...services import hosts as hosts_service
from ...services.actor_labels import load_user_labels, raw_actor
from ...services.auth import user_has_permission
from ...services.os_updates import OsUpdateStateOut
from ..deps import CurrentUser, SessionDep, SettingsDep, require_permission
from ..models import RequestModel
from ..responses import error_responses
from .actions import ActionOut, action_out, mark_running
from .auth import confirm_stored_secret_change
from .secrets import SecretConfirm

router = APIRouter(tags=["hosts"])
logger = logging.getLogger("nodvard_deck.hosts")
_HISTORY_FALLBACK_TIMEOUT_S = 2

CredentialKind = Literal["ssh_key", "ssh_password", "api_token"]

WriteUser = Annotated[User, Depends(require_permission("hosts.write"))]


async def _audit(
    session: SessionDep, user: User, action: str, *, target_id: str, target_type: str = "host",
    detail: dict[str, Any] | None = None,
) -> None:
    """Eintrag im Protokoll für eine erfolgreiche Änderung. NIE Zugangsdaten, Schlüssel oder Passwörter in `detail`,
    nur Kennungen und Metadaten."""
    await audit_service.log(
        session, actor_type="user", actor_id=user.id, action=action, outcome="success",
        target_type=target_type, target_id=target_id, detail=detail,
    )


class ActionSpecOut(BaseModel):
    action_type: str
    label: str
    description: str | None
    icon: str | None
    default_risk: str
    permissions: list[str]
    host_bound: bool
    confirm_text: str | None
    command_field: str | None
    params_schema: dict[str, Any] | None = None
    # "host": der HostProvider bietet sie genau für DIESEN Host an (VM starten, ...);
    # "global": für jeden Host registriert (Shell-Befehl, Container-Aktionen, ...).
    # Die Server-Seite zeigt "host" als Knöpfe, "global" unter "Weitere Aktionen".
    source: Literal["host", "global"] = "global"

    @classmethod
    def from_spec(cls, spec: Any, *, source: Literal["host", "global"] = "global") -> "ActionSpecOut":  # noqa: ANN401 - nodvard_sdk.actions.ActionSpec
        return cls(
            action_type=spec.action_type, label=spec.label, description=spec.description,
            icon=spec.icon, default_risk=spec.default_risk.value, permissions=list(spec.permissions),
            host_bound=spec.host_bound, confirm_text=spec.confirm_text, command_field=spec.command_field,
            params_schema=spec.params_schema, source=source,
        )


class TriggerActionIn(RequestModel):
    payload: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1)
    correlation_id: str | None = None


class HostCredentialSummary(BaseModel):
    """Der Standard-Zugang eines Servers: nur Art, Benutzer und Port, nie ein Geheimnis."""

    id: str
    kind: str
    username: str
    port: int


class ManualEntryOut(BaseModel):
    id: str
    name: str
    display_name: str
    address: str


class GuestObservationOut(BaseModel):
    source: str
    order: int


class HostMetadataOut(BaseModel):
    """Öffentlicher Gastzustand ohne interne Metadaten des Anbieters."""

    template: bool = False
    lock: str | None = None
    observed_at: float | None = None
    observation: GuestObservationOut | None = None


class HostOut(BaseModel):
    id: str
    name: str
    display_name: str
    address: str
    os_family: str
    kind: str | None
    tags: list[str]
    managed_tags: list[str] = Field(default_factory=list)
    """Die Markierungen, die eine Erweiterung verwaltet (Teilmenge von `tags`); von Hand nicht änderbar."""
    credential: HostCredentialSummary | None = None
    """Der Standard-Zugang, `null` ohne Zugang."""
    is_managed: bool
    enabled: bool
    status: str
    last_seen_at: datetime | None
    """Wann der Server zuletzt geantwortet hat. Das sagt nur, dass der SSH-Port Verbindungen annimmt,
    nicht, dass die Anmeldung klappt (dafür `login_ok_at`)."""
    provider_ext_id: str | None
    provider_ref: str | None
    metadata: HostMetadataOut = Field(default_factory=HostMetadataOut)
    manual_entry: ManualEntryOut | None = None
    created_at: datetime
    updated_at: datetime
    login_ok_at: datetime | None = None
    """Wann sich Nodvard Deck zuletzt wirklich mit dem Standard-Zugang angemeldet hat, `null`: noch nie
    (oder der Zugang bzw. die Adresse wurde seitdem geändert, oder die letzte Anmeldung scheiterte)."""
    category: str = "server"
    """Art für Gruppen und Plaketten, aus `kind`: `vm`, `lxc` oder `server` (alles andere, auch ein Hypervisor-Knoten
    und jeder von Hand angelegte Server ohne Art)."""
    parent_label: str | None = None
    """Bei einem Gast: auf welchem Host er läuft, so wie der Anbieter ihn nennt (etwa der Knotenname); sonst `null`."""
    power_state: str | None = None
    """Vom Anbieter gemeldet: `running`, `stopped` oder `paused`; `null`, wenn unbekannt (etwa bei von Hand angelegten
    Servern). Ein gestoppter Gast ist ausgeschaltet, nicht gestört; `status` ist dann `down` wie bisher."""
    gone_since: datetime | None = None
    """Seit wann der Anbieter den Server nicht mehr kennt (etwa ein in Proxmox gelöschter Gast), sonst `null`. `status`
    wird dann nicht mehr nachgeführt; die Oberfläche bietet an, den Server zu entfernen."""
    sudo_full_wanted: bool = False
    """Die volle sudo-Regel ist hier gewollt (eigene Befehle mit sudo): „Verbindung prüfen“ und die Übersicht raten dann
    nicht, sie zu entfernen."""
    os_update: OsUpdateStateOut | None = None
    """Von einem gekoppelten Nodvard-OS-Gerät gemeldeter, nur lesbarer Update-Zustand."""

    @classmethod
    def from_model(cls, host: Host) -> "HostOut":
        default = next((c for c in host.credentials if c.is_default), None)
        placement = host.host_metadata or {}
        return cls(
            metadata=HostMetadataOut(**public_guest_metadata(placement)),
            category=host_category(host.kind),
            parent_label=_text_or_none(placement.get("parent_label")),
            power_state=_text_or_none(placement.get("power_state")),
            manual_entry=placement.get("manual_entry"),
            gone_since=_time_or_none(placement.get("gone_since")),
            sudo_full_wanted=hosts_service.full_sudo_wanted(host),
            os_update=_os_update_or_none(placement.get(hosts_service.OS_UPDATE_KEY), host.address),
            login_ok_at=hosts_service.login_confirmed_at(host, default),
            managed_tags=[t.tag for t in host.tags if t.managed_by_ext_id is not None],
            credential=(
                HostCredentialSummary(id=default.id, kind=default.kind, username=default.username, port=default.port)
                if default is not None else None
            ),
            id=host.id, name=host.name, display_name=host.display_name, address=host.address,
            os_family=host.os_family, kind=host.kind, tags=[t.tag for t in host.tags],
            is_managed=host.is_managed, enabled=host.enabled, status=host.status,
            last_seen_at=host.last_seen_at, provider_ext_id=host.provider_ext_id,
            provider_ref=host.provider_ref, created_at=host.created_at, updated_at=host.updated_at,
        )


def host_category(kind: str | None) -> str:
    """`vm`, `lxc` oder `server` (siehe `HostOut.category`)."""
    return kind if kind in ("vm", "lxc") else "server"


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _time_or_none(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _os_update_or_none(value: object, address: str) -> OsUpdateStateOut | None:
    if not isinstance(value, dict) or value.get("_host_address", address) != address:
        return None
    try:
        return OsUpdateStateOut.model_validate(value)
    except ValueError:
        return None


_TAG_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
MAX_TAGS = 20


def _validate_tags(tags: list[str] | None) -> list[str] | None:
    """Getrimmt und kleingeschrieben, `[a-z0-9][a-z0-9_-]{0,31}`, höchstens 20, Duplikate entfallen."""
    if tags is None:
        return None
    out: list[str] = []
    for raw in tags:
        tag = raw.strip().lower()
        if not _TAG_RE.fullmatch(tag):
            raise ValueError(
                f"Ungültige Markierung {raw!r}: nur Kleinbuchstaben, Ziffern, - und _ (höchstens 32 Zeichen)."
            )
        if tag not in out:
            out.append(tag)
    if len(out) > MAX_TAGS:
        raise ValueError(f"Höchstens {MAX_TAGS} Markierungen erlaubt.")
    return out


_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_HOSTNAME_LABEL_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_NAME_ERROR = "Kurzname: nur Kleinbuchstaben, Ziffern, - und _ (höchstens 64 Zeichen)."
_ADDRESS_ERROR = "Adresse: nur IP-Adresse oder Rechnername, ohne http:// und ohne Port."


def _validate_name(value: str) -> str:
    name = value.strip().lower()
    if not _NAME_RE.fullmatch(name):
        raise ValueError(_NAME_ERROR)
    return name


# Ergänzt die Kategorien Cc und Cf um Füllzeichen und die übrigen Default_Ignorable_Code_Point.
_INVISIBLE_NAME_CHARS = re.compile(
    r"[\u034f\u115f\u1160\u17b4-\u17b5\u180b-\u180f\u2065\u2800\u3164"
    r"\ufe00-\ufe0f\uffa0\ufff0-\ufff8\U000e0000-\U000e0fff]"
)


def _validate_display_name(value: str) -> str:
    if not any(
        unicodedata.category(ch) not in {"Cc", "Cf", "Zs", "Zl", "Zp"}
        and not _INVISIBLE_NAME_CHARS.fullmatch(ch)
        for ch in value
    ):
        raise ValueError("Der Anzeigename ist leer oder unsichtbar. Bitte mindestens ein sichtbares Zeichen eingeben.")
    return value


def _validate_address(value: str) -> str:
    """IP-Adresse (nicht `0.0.0.0`/`::`, keine Multicast-Adresse) oder Rechnername nach RFC 1123 (Labels aus Buchstaben,
    Ziffern, `-`, zusammen höchstens 253 Zeichen). Kein Schema, kein `user@`, kein Pfad, kein Leerzeichen, kein Port."""
    # Ein Punkt am Ende ("pve.fritz.box.") kennzeichnet einen vollqualifizierten Namen; weglassen.
    address = value.strip().lower().removesuffix(".")
    if not address or "%" in address:
        raise ValueError(_ADDRESS_ERROR)
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.is_unspecified or ip.is_multicast:
            raise ValueError(_ADDRESS_ERROR)
        return address
    labels = address.split(".")
    # Ein rein numerischer letzter Teil ("999.1.1.1", "1.2.3") ist eine kaputte IP-Adresse, kein Rechnername.
    if len(address) > 253 or labels[-1].isdigit() or not all(_HOSTNAME_LABEL_RE.fullmatch(label) for label in labels):
        raise ValueError(_ADDRESS_ERROR)
    return address


class HostCreate(RequestModel):
    # Die Länge prüft der Validator (mit deutscher Meldung), kein `Field(max_length=...)`.
    name: str
    display_name: str = ""
    address: str
    os_family: str = "linux"
    kind: str | None = None
    tags: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return _validate_name(value)

    @field_validator("display_name")
    @classmethod
    def _check_display_name(cls, value: str) -> str:
        return _validate_display_name(value) if value else value

    @field_validator("address")
    @classmethod
    def _check_address(cls, value: str) -> str:
        return _validate_address(value)

    @field_validator("tags")
    @classmethod
    def _check_tags(cls, value: list[str]) -> list[str]:
        return _validate_tags(value) or []


class HostUpdate(RequestModel):
    display_name: str | None = None
    address: str | None = None
    confirm_reachability_address: bool = False
    """Bestätigt die mitgesendete Adresse eines Proxmox-Gasts auch bei unveränderter Adresse."""
    os_family: str | None = None
    kind: str | None = None
    enabled: bool | None = None
    is_managed: bool | None = None
    tags: list[str] | None = None
    """Setzt die MANUELLEN Markierungen exakt auf diese Liste; von Erweiterungen verwaltete bleiben unberührt."""
    sudo_full_wanted: bool | None = None
    current_password: str = Field(default="", max_length=1024)
    """Nur nötig, wenn eine neue Adresse gespeicherte SSH-Passwörter löscht (sonst 403 `confirm_required`)."""
    totp_code: str = Field(default="", max_length=64)

    @field_validator("display_name")
    @classmethod
    def _check_display_name(cls, value: str | None) -> str | None:
        return None if value is None else _validate_display_name(value)

    @field_validator("address")
    @classmethod
    def _check_address(cls, value: str | None) -> str | None:
        return None if value is None else _validate_address(value)

    @field_validator("tags")
    @classmethod
    def _check_tags(cls, value: list[str] | None) -> list[str] | None:
        return _validate_tags(value)


class HostStatusOut(BaseModel):
    status: str
    last_seen_at: datetime | None
    checked_live: bool
    detail: str | None = None


class HostMetricsOut(BaseModel):
    values: dict[str, float]
    sampled_at: datetime


class HostLatestMetricsOut(BaseModel):
    """Letzter Messwert eines Servers aus dem Verlauf (Cockpit): Prozentwerte fertig gerechnet, `None` = nicht gemessen."""

    cpu: float | None = None
    mem: float | None = None
    disk: float | None = None
    mem_used_bytes: float | None = None
    mem_total_bytes: float | None = None
    disk_used_bytes: float | None = None
    disk_total_bytes: float | None = None
    uptime_s: float | None = None
    at: datetime
    age_s: int
    stale: bool


class HostsLatestMetricsOut(BaseModel):
    hosts: dict[str, HostLatestMetricsOut]
    stale_after_s: int


class CredentialOut(BaseModel):
    id: str
    host_id: str
    kind: str
    username: str
    port: int
    is_default: bool
    created_at: datetime

    @classmethod
    def from_model(cls, c: HostCredential) -> "CredentialOut":
        return cls(
            id=c.id, host_id=c.host_id, kind=c.kind, username=c.username,
            port=c.port, is_default=c.is_default, created_at=c.created_at,
        )


# Auch Windows-Benutzer: "Max Mustermann", "user@domain.local", "DOMAIN\\user". Keine Steuerzeichen,
# Zeilenumbrüche oder Anführungszeichen; beginnt nicht mit "-" (würde wie ein Schalter aussehen).
_SSH_USER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@\\ -]{0,63}")


def validate_ssh_username(value: str) -> str:
    name = value.strip()
    if not _SSH_USER_RE.fullmatch(name):
        raise ValueError("Benutzername: Nur Buchstaben, Ziffern, _, -, ., @, \\ und Leerzeichen (höchstens 64 Zeichen).")
    return name


def validate_ssh_port(value: int) -> int:
    if not 1 <= value <= 65535:
        raise ValueError("SSH-Port: eine Zahl von 1 bis 65535.")
    return value


def _validate_ssh_key(value: str) -> str:
    """Muss sich mit asyncssh als privater Schlüssel ohne Passphrase einlesen lassen."""
    # Die Ausnahme selbst wird NIE weitergereicht (sie könnte Schlüsselmaterial enthalten), nur eine feste Meldung.
    # Zeilenenden und Rand aufräumen: Einfügen aus Windows bringt \r\n mit.
    key = value.replace("\r\n", "\n").replace("\r", "\n").strip() + "\n"
    try:
        asyncssh.import_private_key(key)
    except asyncssh.KeyImportError as exc:
        if "passphrase" in str(exc).lower():
            raise ValueError(
                "Der Schlüssel ist mit einer Passphrase geschützt – Nodvard Deck braucht einen Schlüssel ohne Passphrase."
            ) from None
        raise ValueError("Das ist kein gültiger privater SSH-Schlüssel.") from None
    except Exception:  # noqa: BLE001 - egal was asyncssh wirft: nie den Text weitergeben
        raise ValueError("Das ist kein gültiger privater SSH-Schlüssel.") from None
    return key


class CredentialCreate(RequestModel):
    kind: CredentialKind
    username: str = "root"
    port: int = 22
    secret_value: str = Field(min_length=1)
    is_default: bool = True

    @field_validator("username")
    @classmethod
    def _check_username(cls, value: str) -> str:
        return validate_ssh_username(value)

    @field_validator("port")
    @classmethod
    def _check_port(cls, value: int) -> int:
        return validate_ssh_port(value)

    @field_validator("secret_value")
    @classmethod
    def _check_secret(cls, value: str, info: ValidationInfo) -> str:
        # `kind` steht in der Feldreihenfolge VOR `secret_value`; war es selbst ungültig, fehlt es hier und der Fehler
        # dort reicht.
        if info.data.get("kind") == "ssh_key":
            return _validate_ssh_key(value)
        return value


class GroupOut(BaseModel):
    id: str
    name: str
    description: str

    @classmethod
    def from_model(cls, g: HostGroup) -> "GroupOut":
        return cls(id=g.id, name=g.name, description=g.description)


def _strip(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


class GroupCreate(RequestModel):
    name: str = Field(min_length=1, max_length=64)
    description: str = Field("", max_length=255)

    _strip_name = field_validator("name", mode="before")(_strip)


class GroupUpdate(RequestModel):
    name: str | None = Field(None, min_length=1, max_length=64)
    description: str | None = Field(None, max_length=255)

    _strip_name = field_validator("name", mode="before")(_strip)


@router.get(
    "/hosts",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 507),
)
async def list_hosts(
    session: SessionDep, tag: str | None = None, group: str | None = None, status_: str | None = None
) -> list[HostOut]:
    hosts = await hosts_service.list_hosts(session, tag=tag, group=group, status=status_)
    return [HostOut.from_model(h) for h in hosts]


@router.post("/hosts", status_code=status.HTTP_201_CREATED, responses=error_responses(401, 403, 409, 507))
async def create_host(payload: HostCreate, session: SessionDep, user: WriteUser) -> HostOut:
    try:
        host = await hosts_service.create_host(
            session, name=payload.name, display_name=payload.display_name, address=payload.address,
            os_family=payload.os_family, kind=payload.kind, tags=payload.tags,
        )
    except hosts_service.HostServiceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await _audit(
        session, user, "host.created", target_id=host.id,
        detail={
            "name": host.name, "address": host.address, "os_family": host.os_family, "kind": host.kind,
            "tags": [t.tag for t in host.tags],
        },
    )
    return HostOut.from_model(host)


@router.get(
    "/hosts/{host_id}",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 507),
)
async def get_host(host_id: str, session: SessionDep) -> HostOut:
    host = await session.get(Host, host_id)
    if host is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
    return HostOut.from_model(host)


def _manual_tags(host: Host) -> list[str]:
    return sorted(t.tag for t in host.tags if t.managed_by_ext_id is None)


@router.get(
    "/hosts/{host_id}/ssh-retry",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 507),
)
async def get_ssh_retry(host_id: str, session: SessionDep) -> ssh_retry.RetryState:
    if await session.get(Host, host_id) is None:
        raise HTTPException(status_code=404, detail="Unbekannter Host.")
    return await ssh_retry.load(session, host_id)


@router.post(
    "/hosts/{host_id}/ssh-retry",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(401, 403, 404, 507),
)
async def reset_ssh_retry(host_id: str, session: SessionDep, user: WriteUser) -> None:
    if await session.get(Host, host_id) is None:
        raise HTTPException(status_code=404, detail="Unbekannter Host.")
    await release_connection(session)
    await ssh.get_ssh_pool().reset_auth_retry(host_id)
    await _audit(session, user, "host.ssh_retry_reset", target_id=host_id)


@router.patch(
    "/hosts/{host_id}",
    response_model=HostOut,
    responses=error_responses(400, 401, 403, 404, 429, 502, 503, 507),
)
async def patch_host(
    host_id: str, payload: HostUpdate, request: Request, session: SessionDep, settings: SettingsDep, user: WriteUser,
) -> HostOut | JSONResponse:
    fields = payload.model_dump(exclude_unset=True, exclude={"current_password", "totp_code"})
    full_wanted = fields.pop("sudo_full_wanted", None)
    before = await session.get(Host, host_id)
    if before is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
    if (
        payload.confirm_reachability_address and payload.address is not None
        and not hosts_service.supports_reachability_confirmation(before, kind=payload.kind)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Die Adresse kann zurzeit nicht bestätigt werden. Prüfe, ob die zuständige Erweiterung aktiv ist.",
        )
    old = {key: getattr(before, key) for key in ("display_name", "address", "os_family", "kind", "enabled", "is_managed")}
    old["tags"] = _manual_tags(before)
    old["sudo_full_wanted"] = hosts_service.full_sudo_wanted(before)
    confirmation_key = hosts_service.MANUAL_REACHABILITY_ADDRESS_KEY
    old[confirmation_key] = (before.host_metadata or {}).get(confirmation_key)
    password_credentials = {c.id for c in before.credentials if c.kind == "ssh_password"}
    if password_credentials and fields.get("address") is not None and fields["address"] != before.address:
        # Eine neue Adresse löscht die gespeicherten SSH-Passwörter (`forget_address_bound_access`): wie jedes Löschen
        # gespeicherter Zugangsdaten nur mit Passwort und gegebenenfalls Code.
        refused = await confirm_stored_secret_change(
            request, session, settings, user, payload.current_password, payload.totp_code, "tresor_loeschen",
            "Mit der neuen Adresse werden die gespeicherten SSH-Passwörter dieses Servers gelöscht. Bitte das aktuelle "
            "Passwort eingeben.",
        )
        if refused is not None:
            return refused
    host = await hosts_service.update_host(session, host_id, **fields)
    if host is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
    if full_wanted is not None:
        hosts_service.set_full_sudo_wanted(host, full_wanted)
        await session.flush()
    new = {key: getattr(host, key) for key in ("display_name", "address", "os_family", "kind", "enabled", "is_managed")}
    new["tags"] = _manual_tags(host)
    new["sudo_full_wanted"] = hosts_service.full_sudo_wanted(host)
    new[confirmation_key] = (host.host_metadata or {}).get(confirmation_key)
    changed = {key: {"from": old[key], "to": new[key]} for key in old if old[key] != new[key]}
    removed = len(password_credentials - {c.id for c in host.credentials})
    confirmed = (
        payload.confirm_reachability_address and payload.address is not None
        and hosts_service.supports_reachability_confirmation(host)
        and new[confirmation_key] == payload.address
    )
    if changed or confirmed:
        detail: dict[str, Any] = {"changed": changed}
        if confirmed:
            detail["confirmed_reachability_address"] = new[confirmation_key]
        if removed:
            detail["password_credentials_removed"] = removed
        await _audit(session, user, "host.updated", target_id=host.id, detail=detail)
    return HostOut.from_model(host)


@router.delete(
    "/hosts/{host_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses=error_responses(400, 401, 403, 404, 409, 429, 503, 507),
)
async def delete_host(
    host_id: str,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    user: WriteUser,
    payload: Annotated[SecretConfirm | None, Body()] = None,
) -> JSONResponse | None:
    """Löscht den Server samt Zugängen und deren Geheimnissen; hat er gespeicherte Zugänge, nur mit Passwort und
    gegebenenfalls Code im Body (403 `confirm_required`), wie das Löschen eines einzelnen Zugangs."""
    host = await session.get(Host, host_id)
    if host is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
    if host.credentials:
        confirm = payload or SecretConfirm()
        refused = await confirm_stored_secret_change(
            request, session, settings, user, confirm.current_password, confirm.totp_code, "tresor_loeschen",
            "Mit dem Server werden auch seine gespeicherten Zugänge gelöscht. Bitte das aktuelle Passwort eingeben.",
        )
        if refused is not None:
            return refused
    detail = {"name": host.name, "address": host.address, "provider_ext_id": host.provider_ext_id}
    try:
        deleted = await hosts_service.delete_host(session, host_id)
    except hosts_service.HostBusyError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
    await _audit(session, user, "host.deleted", target_id=host_id, detail=detail)
    return None


class KnownHostKeyOut(BaseModel):
    key_type: str
    fingerprint: str
    first_seen_at: datetime
    accepted_by_user_id: str | None
    accepted_by_label: str | None
    """Name dessen, der den Schlüssel bestätigt hat; `null` bei automatischem Merken (erster Kontakt). Fremde Namen
    sieht nur, wer `users.read` oder Aktionen freigeben darf, sonst steht hier `user/<id>` (wie bei den Aktionen)."""


@router.get(
    "/hosts/{host_id}/known-hosts",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 507),
)
async def list_known_host_keys(host_id: str, session: SessionDep, user: CurrentUser) -> list[KnownHostKeyOut]:
    """Die gemerkten Server-Schlüssel (Fingerabdrücke) dieses Servers, Grundlage zum bewussten Vergessen eines
    geänderten Schlüssels (`DELETE .../known-hosts/{key_type}`)."""
    if await session.get(Host, host_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
    rows = (
        await session.execute(select(KnownHostKey).where(KnownHostKey.host_id == host_id).order_by(KnownHostKey.key_type))
    ).scalars().all()
    names = await load_user_labels(
        session, [r.accepted_by_user_id for r in rows if r.accepted_by_user_id], viewer=user
    )
    return [
        KnownHostKeyOut(
            key_type=r.key_type, fingerprint=r.fingerprint, first_seen_at=r.first_seen_at,
            accepted_by_user_id=r.accepted_by_user_id,
            accepted_by_label=(
                None if r.accepted_by_user_id is None
                else names.get(r.accepted_by_user_id) or raw_actor("user", r.accepted_by_user_id)
            ),
        )
        for r in rows
    ]


# API-Vertrag: Einzelabfrage über SSH oder HostProvider.host_status() für externe Clients.
@router.get(
    "/hosts/{host_id}/status",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 502, 503, 507),
)
async def get_host_status(host_id: str, session: SessionDep, settings: SettingsDep) -> HostStatusOut:
    """Prüft mit Zugangsdaten per kurzer SSH-Verbindung; ohne Zugangsdaten fragt es den `HostProvider` des Hosts
    (`host_status()`), falls einer registriert ist. Ohne beides bleibt der zuletzt gespeicherte Status."""
    host = await session.get(Host, host_id)
    if host is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")

    credential = await hosts_service.default_credential(session, host_id)
    if credential is None:
        if host.provider_ext_id and host.provider_ref:
            provider = get_extension_runtime().capabilities.provided_by(HostProvider, host.provider_ext_id)
            if provider is not None:
                from ...db import utcnow

                await release_connection(session)
                try:
                    live_status = await provider.host_status(host.provider_ref)
                except Exception as exc:  # noqa: BLE001 - ein Provider-Fehler ist kein Server-Fehler, nur unbekannter Status
                    return HostStatusOut(
                        status=host.status, last_seen_at=host.last_seen_at, checked_live=False, detail=error_message(exc)
                    )
                host.status = live_status.value
                host.last_seen_at = utcnow()
                await session.flush()
                return HostStatusOut(status=host.status, last_seen_at=host.last_seen_at, checked_live=True)
        return HostStatusOut(status=host.status, last_seen_at=host.last_seen_at, checked_live=False)

    from ...db import utcnow

    try:
        target = await hosts_service.resolve_connection_target(session, settings, host, credential)
        conn = await ssh.get_ssh_pool().get(
            session, target, credential_id=credential.id, connect_timeout_s=settings.ssh_connect_timeout_s
        )
        exit_code, _, _ = await ssh.run(conn, "true", timeout_s=5.0)
        host.status = "up" if exit_code == 0 else "down"
        if exit_code == 0:
            hosts_service.record_login_ok(host, credential)
        host.last_seen_at = utcnow()
        await session.flush()
        return HostStatusOut(status=host.status, last_seen_at=host.last_seen_at, checked_live=True)
    except (ssh.HostKeyMismatch, ssh.HostKeyUnknown) as exc:
        # Geänderter oder (bei `ssh_confirm_new_host_keys`) noch nicht bestätigter Server-Schlüssel:
        # weder "oben" noch "unten", sondern ein Fall für "Verbindung prüfen".
        host.status = "unknown"
        if isinstance(exc, ssh.HostKeyMismatch):
            hosts_service.clear_login_ok(host)  # die frühere Anmeldung galt einem anderen Gegenüber
        await session.flush()
        return HostStatusOut(status=host.status, last_seen_at=host.last_seen_at, checked_live=True, detail=str(exc))
    except ssh.SshTargetChanged as exc:
        # Die Verbindungsdaten wurden gerade geändert, das heißt nicht "Server down".
        return HostStatusOut(status=host.status, last_seen_at=host.last_seen_at, checked_live=False, detail=str(exc))
    except (ssh.SshError, asyncssh.Error, OSError) as exc:
        # Eine tote gepoolte Verbindung wirft beim Befehl TimeoutError (ein OSError), ConnectionLost oder
        # ChannelOpenError statt SshError; das heißt genauso "nicht erreichbar", kein Serverfehler.
        host.status = "down"
        if isinstance(exc, ssh.SshAuthError):
            hosts_service.clear_login_ok(host)  # Anmeldung abgelehnt: der frühere Beleg gilt nicht mehr
        await session.flush()
        detail = describe_connection_error(exc)
        return HostStatusOut(status=host.status, last_seen_at=host.last_seen_at, checked_live=True, detail=detail)


@router.get(
    "/hosts/{host_id}/metrics",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 502, 503, 507),
)
async def get_host_metrics(host_id: str, session: SessionDep, user: CurrentUser) -> HostMetricsOut:
    """Momentaufnahme der Messwerte eines Servers über seinen `MetricsProvider` (404 ohne Anbieter), keine Historie."""
    # Kein "proxmox" im Kern: der Endpunkt kennt nur das Protokoll, nie eine konkrete Extension.
    host = await session.get(Host, host_id)
    if host is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
    sdk_host = hosts_service.host_to_sdk(host)
    # Das Cockpit fragt jeden Knoten alle 15 s; die Antwort des Anbieters kann Sekunden dauern.
    await release_connection(session)
    provider = await resolve_metrics_provider(sdk_host, host.provider_ext_id)
    if provider is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Kein MetricsProvider für diesen Host registriert.")

    fallback = guest_metrics_fallback(sdk_host, provider)
    if fallback is not None:
        metadata = sdk_host.metadata
        power_state = get_metrics_collector().power_state(host_id, metadata)
        if power_state != metadata.get("power_state"):
            sdk_host = sdk_host.model_copy(update={"metadata": {**metadata, "power_state": power_state}})

    from ...db import utcnow

    async def sample(source: Any) -> dict[str, float]:
        owner = metrics_provider_owner(source)
        if owner is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Kein eindeutiger MetricsProvider registriert.",
            )
        with gate_service.authorized_ssh(
            host_id, operations=frozenset({"command"}), ext_id=owner,
        ):
            return await source.sample(sdk_host)

    try:
        try:
            values = await sample(provider)
        except Exception as exc:
            if fallback is None or not is_expected_connection_error(exc):
                raise
            values = await sample(fallback)
    except Exception as exc:  # noqa: BLE001 - nur "Server nicht erreichbar" wird zur sauberen Antwort, alles andere bleibt ein Fehler
        if not is_expected_connection_error(exc):
            raise
        # Ausgeschalteter oder nicht erreichbarer Server ist kein Programmfehler; ein 500 mit Traceback im Protokoll
        # würde `deploy_pi.sh` als gescheiterten Start werten.
        reason = describe_connection_error(exc, address=host.address)
        logger.info("host_metrics_unreachable host=%s reason=%s", host_id, reason)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=reason) from exc
    if not user_has_permission(user, "hosts.execute"):
        values = without_filesystem_metrics(values)
    return HostMetricsOut(values=values, sampled_at=utcnow())


def _percent(used: float | None, total: float | None) -> float | None:
    if used is None or not total or total <= 0:
        return None
    return round(min(100.0, max(0.0, 100 * used / total)), 1)


@router.get(
    "/hosts/metrics/latest",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 502, 507),
)
async def get_hosts_latest_metrics(session: SessionDep) -> HostsLatestMetricsOut:
    """Letzte Messwerte ALLER Server in einer Abfrage, für die Auslastungs-Karten im Cockpit. Nur Server mit einem Wert
    der letzten `LATEST_WINDOW_S` Sekunden stehen drin, `stale` ab `STALE_AFTER_S`."""
    # Das Cockpit liest gesammelte Messwerte und feste Beispielwerte.
    import time as _time

    from ...core.demo_seed import still_demo_hosts
    from ...core.metrics_history import LATEST_WINDOW_S, STALE_AFTER_S, demo_latest_metrics

    collector = get_metrics_collector()
    enabled = (await session.execute(select(Host.id, Host.host_metadata).where(Host.enabled.is_(True)))).all()
    host_ids = []
    for host_id, metadata in enabled:
        metadata = metadata or {}
        if not metadata.get("gone_since") and collector.power_state(host_id, metadata) not in ("stopped", "paused"):
            host_ids.append(host_id)
    aliases = (await session.execute(select(HostMerge.source_id, HostMerge.host_id).where(HostMerge.host_id.in_(host_ids)))).all()
    metric_ids = host_ids + [source_id for source_id, _ in aliases]
    now = int(_time.time())
    found = await asyncio.to_thread(collector.store.latest, metric_ids, now, max_age_s=LATEST_WINDOW_S)
    for host_id, values in collector.current(metric_ids, now, max_age_s=LATEST_WINDOW_S).items():
        stored = found.setdefault(host_id, {})
        for metric, sample in values.items():
            if metric not in stored or sample[0] > stored[metric][0]:
                stored[metric] = sample
    for source_id, host_id in aliases:
        for metric, sample in found.pop(source_id, {}).items():
            values = found.setdefault(host_id, {})
            if metric not in values or sample[0] > values[metric][0]:
                values[metric] = sample
    examples = await still_demo_hosts(session)
    if examples:
        for host_id, values in demo_latest_metrics(
            (hosts_service.host_to_sdk(host) for host in examples if host.enabled), now,
        ).items():
            found.setdefault(host_id, values)
    out: dict[str, HostLatestMetricsOut] = {}
    for host_id, values in found.items():
        at = max(ts for ts, _ in values.values())
        age = max(0, now - at)
        stale = age > STALE_AFTER_S
        v = {
            name: value for name, (timestamp, value) in values.items()
            if stale or now - timestamp <= STALE_AFTER_S
        }
        cpu = v.get("cpu_percent")
        out[host_id] = HostLatestMetricsOut(
            cpu=None if cpu is None else round(min(100.0, max(0.0, cpu)), 1),
            mem=_percent(v.get("mem_used_bytes"), v.get("mem_total_bytes")),
            disk=_percent(v.get("root_used_bytes"), v.get("root_total_bytes")),
            mem_used_bytes=v.get("mem_used_bytes"), mem_total_bytes=v.get("mem_total_bytes"),
            disk_used_bytes=v.get("root_used_bytes"), disk_total_bytes=v.get("root_total_bytes"),
            uptime_s=v.get("uptime_s"),
            at=datetime.fromtimestamp(at, UTC), age_s=age, stale=stale,
        )
    return HostsLatestMetricsOut(hosts=out, stale_after_s=STALE_AFTER_S)


class HostMetricsHistoryOut(BaseModel):
    range: str
    source: Literal["provider", "lattice"]
    step_s: int
    timestamps: list[int]
    series: dict[str, list[float | None]]
    max: dict[str, list[float | None]] = Field(default_factory=dict)
    ping_available_latest: float | None = None
    """Letzter Ping-Zustand im Zeitraum: -1 ausgeschaltet, 0 keine Messung möglich, 1 gemessen."""
    ping_error_latest: Literal["unresolved", "timeout"] | None = None
    unavailable_sources: list[Literal["provider", "lattice"]] = Field(default_factory=list)
    includes_provider_history: bool = Field(default=False, exclude_if=lambda included: not included)


@router.get(
    "/hosts/{host_id}/metrics/history",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 422, 502, 507),
)
async def get_host_metrics_history(
    host_id: str, session: SessionDep, user: CurrentUser, range: str = "1h",  # noqa: A002 - Query-Name
    include_partial: bool = False,
) -> HostMetricsHistoryOut:
    """Verlauf vom Anbieter oder aus eigenen Messungen, bei Linux-Gästen bei Bedarf ergänzt."""
    import time as _time

    from ...core.metrics_history import RANGES, combine_history

    def response(
        source: Literal["provider", "lattice"], data: dict[str, Any], *, includes_provider_history: bool = False,
    ) -> HostMetricsHistoryOut:
        out = HostMetricsHistoryOut(range=range, source=source, includes_provider_history=includes_provider_history, **data)
        if not user_has_permission(user, "hosts.execute"):
            out.series = without_filesystem_metrics(out.series)
            out.max = without_filesystem_metrics(out.max)
        return out

    def provider_response(data: dict[str, Any], local: dict[str, Any] | None) -> HostMetricsHistoryOut:
        if local is None:
            return response("provider", {**data, "unavailable_sources": ["lattice"]})
        _merge_reachability_history(data, local)
        return response("provider", {
            **data,
            "ping_available_latest": local["ping_available_latest"],
            "ping_error_latest": local["ping_error_latest"],
        })

    if range not in RANGES:
        raise HTTPException(status_code=422, detail=f"Zeitraum: {', '.join(RANGES)}.")
    host = await session.get(Host, host_id)
    if host is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
    sdk_host = hosts_service.host_to_sdk(host)
    aliases = list((await session.execute(select(HostMerge.source_id).where(HostMerge.host_id == host.id))).scalars())
    await release_connection(session)
    provider = await resolve_metrics_provider(sdk_host, sdk_host.provider_ext_id)
    history = getattr(provider, "history", None)
    fallback = getattr(guest_metrics_fallback(sdk_host, provider), "history", None) if history is None else None
    collector = get_metrics_collector()
    now = int(_time.time())
    local_error = None
    try:
        local = await asyncio.to_thread(
            collector.store.query_hosts, host_id, aliases, range, now,
            interval_s=max(collector.interval_s, 1), raw_retention_s=collector.raw_retention_s,
        )
    except (OSError, sqlite3.Error) as exc:
        if history is None and fallback is None:
            raise
        logger.warning("metrics_history_store_unavailable")
        local = None
        local_error = exc

    if history is not None:
        try:
            data = await history(sdk_host, range)
        except Exception as exc:  # noqa: BLE001 - Anbieter-Fehler ist kein Server-Fehler
            if include_partial and local is not None and (
                local["ping_available_latest"] is not None
                or any(
                    value is not None
                    for metric, series in local["series"].items() if metric.startswith(("ping_", "port_"))
                    for value in series
                )
            ):
                return response("lattice", {**local, "unavailable_sources": ["provider"]})
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=error_message(exc, "Verlauf nicht abrufbar.")) from None
        return provider_response(data, local)
    fallback_failed = False
    if fallback is not None:
        try:
            async with asyncio.timeout(_HISTORY_FALLBACK_TIMEOUT_S):
                provider_data = await fallback(sdk_host, range)
        except Exception:  # noqa: BLE001 - eigene Messungen bleiben verfügbar
            logger.debug("host_metrics_history_fallback_unavailable host=%s", host_id)
            fallback_failed = True
        else:
            if provider_data["series"]:
                if local is None or not any(value is not None for series in local["series"].values() for value in series):
                    return provider_response(provider_data, local)
                combined = combine_history(local, provider_data, range, now)
                if combined is not None:
                    return response("lattice", combined, includes_provider_history=True)
    if local is None:
        assert local_error is not None
        raise local_error
    if provider is None and not local["series"] and local["ping_available_latest"] is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Kein MetricsProvider für diesen Host registriert.")
    if fallback_failed:
        # `local` ist hier immer gesetzt: Ohne lesbare eigene Messungen endet die Anfrage schon oben mit `local_error`.
        missing = {*local.get("unavailable_sources", []), "provider"}
        local = {**local, "unavailable_sources": [name for name in ("provider", "lattice") if name in missing]}
    return response("lattice", local)


def _merge_reachability_history(data: dict, local: dict) -> None:
    provider_times = data["timestamps"]
    step = data["step_s"] if provider_times and data["step_s"] > 0 else local["step_s"]
    origin = provider_times[0] if provider_times else 0
    aligned_times = [ts - (ts - origin) % step for ts in local["timestamps"]]
    means = {}
    maxima = {}
    for metric, values in local["series"].items():
        if not metric.startswith(("ping_", "port_")):
            continue
        buckets: dict[int, list[float]] = {}
        peaks: dict[int, list[float]] = {}
        for bucket, value, peak in zip(aligned_times, values, local["max"][metric], strict=True):
            if value is not None:
                buckets.setdefault(bucket, []).append(value)
                if peak is not None:
                    peaks.setdefault(bucket, []).append(peak)
        if buckets:
            means[metric] = {ts: sum(samples) / len(samples) for ts, samples in buckets.items()}
            maxima[metric] = {ts: max(samples) for ts, samples in peaks.items()}
    if not means:
        return

    # Das lokale Raster enthält auch Lücken zwischen Messungen, selbst wenn kein RRD-Punkt dafür vorliegt.
    missing_times = set(aligned_times).difference(provider_times)
    axis = sorted(set(provider_times) | missing_times) if missing_times else provider_times
    data["step_s"] = step
    data["timestamps"] = axis
    for field, local_values in (("series", means), ("max", maxima)):
        columns = data.setdefault(field, {})
        if axis is not provider_times:
            for metric, values in columns.items():
                by_time = dict(zip(provider_times, values, strict=True))
                columns[metric] = [by_time.get(ts) for ts in axis]
        columns.update({metric: [values.get(ts) for ts in axis] for metric, values in local_values.items()})


async def _resolve_action_spec(host: Host, action_type: str) -> tuple[str, ActionSpec] | None:
    owner = host.provider_ext_id
    if owner is not None:
        for spec in await provider_action_specs(host):
            if spec.action_type == action_type:
                return owner, spec
    entry = get_extension_runtime().actions.get(action_type)
    if entry is not None and _offered_for(entry[1], host):
        return entry
    return None


def _offered_for(spec: Any, host: Host) -> bool:  # noqa: ANN401 - nodvard_sdk.actions.ActionSpec
    """Liste UND Auslösen prüfen dasselbe: `host_bound=False` heißt "nur über die Extension selbst" (nie als Formular
    auf der Server-Seite, nie per POST hier); `ActionSpec.host_tags` nur für Hosts mit einem dieser Tags."""
    if not getattr(spec, "host_bound", True):
        return False
    wanted = getattr(spec, "host_tags", None) or []
    return not wanted or bool({t.tag for t in host.tags} & set(wanted))


@router.get(
    "/hosts/{host_id}/actions",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 502, 507),
)
async def list_host_actions(host_id: str, session: SessionDep) -> list[ActionSpecOut]:
    host = await session.get(Host, host_id)
    if host is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")

    runtime = get_extension_runtime()
    provider_specs: list[ActionSpec] = []
    if host.provider_ext_id is not None:
        await release_connection(session)
        provider_specs = await provider_action_specs(host)
    provider_types = {spec.action_type for spec in provider_specs}
    specs = [
        ActionSpecOut.from_spec(spec) for spec in runtime.actions.all_host_bound()
        if spec.action_type not in provider_types and _offered_for(spec, host)
    ]
    return specs + [ActionSpecOut.from_spec(spec, source="host") for spec in provider_specs]


CATEGORY_ORDER = {"control": 0, "monitoring": 1, "services": 2, "data": 3, "settings": 4}


class HostToolOut(BaseModel):
    ext_id: str
    id: str
    title: str
    description: str | None
    icon: str | None
    category: str
    href: str
    order: int


@router.get(
    "/hosts/{host_id}/tools",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 507),
)
async def list_host_tools(host_id: str, session: SessionDep, user: CurrentUser) -> list[HostToolOut]:
    """Werkzeug-Kacheln der Server-Seite: was Extensions per `ctx.ui.register_host_tool()` für passende Hosts anbieten,
    gefiltert nach Host-Art, Tags, Herkunft und den Rechten des Nutzers."""
    host = await session.get(Host, host_id)
    if host is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")
    tags = {t.tag for t in host.tags}
    tools: list[HostToolOut] = []
    for ext_id, spec in get_extension_runtime().ui.all_host_tools():
        if spec.kinds and host.kind not in spec.kinds:
            continue
        if spec.tags and not tags.intersection(spec.tags):
            continue
        if spec.own_hosts_only and host.provider_ext_id != ext_id:
            continue
        if spec.os_families and host.os_family not in spec.os_families:
            continue
        if any(not user_has_permission(user, perm) for perm in spec.permissions):
            continue
        tools.append(HostToolOut(
            ext_id=ext_id, id=spec.id, title=spec.title, description=spec.description, icon=spec.icon,
            category=spec.category, href=f"/ext/{ext_id}{spec.path.replace('{host_id}', host.id)}", order=spec.order,
        ))
    tools.sort(key=lambda t: (CATEGORY_ORDER.get(t.category, 9), t.order, t.title))
    return tools


@router.post(
    "/hosts/{host_id}/actions/{action_type}",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses={**error_responses(401, 403, 404, 422, 507), 202: {"model": ActionOut, "description": "Aktion angenommen."}},
)
async def trigger_host_action(
    host_id: str,
    action_type: str,
    payload: TriggerActionIn,
    session: SessionDep,
    user: CurrentUser,
    response: Response,
    wait: float | None = Query(None, ge=0, le=gate_service.WAIT_S),
) -> ActionOut:
    """Ein Nutzer löst eine Aktion direkt aus (docs/04-API.md §3). Wird sie sofort ausgeführt, läuft das im Hintergrund:
    fertig innerhalb von `wait` Sekunden (Standard 20) -> 200, sonst 202 mit Status 'executing'."""
    # Geht durch dasselbe `core.gate` wie `ctx.actions.propose()` (Sperrliste, Anti-Flapping, Autonomie); nur der
    # Vorschlagende ist ein Nutzer. Bei Vollautonomie führt ein Klick low-risk-Aktionen sofort aus, sonst bleibt die
    # Aktion wie ein KI-Vorschlag `proposed`.
    host = await session.get(Host, host_id)
    if host is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannter Host.")

    # Die Aktion kann beim Anbieter nachgeschlagen werden, noch vor der Rechteprüfung.
    await release_connection(session)
    resolved = await _resolve_action_spec(host, action_type)
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Aktion '{action_type}' ist auf diesem Host nicht verfügbar.",
        )
    executor_ext_id, spec = resolved

    required_permissions = spec.permissions or ["hosts.execute"]
    for perm in required_permissions:
        if not user_has_permission(user, perm):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Berechtigung '{perm}' fehlt.")

    # Passen die Angaben nicht zum `params_schema` der Aktion, gibt es gleich 422 mit einem verständlichen Text: keine
    # Action-Zeile, nichts geht ans Gate. Die Prüfung ist schmal (`core.schema_check`); der Ausführer prüft verbindlich.
    if spec.params_schema:
        try:
            check_value(payload.payload, spec.params_schema)
        except SchemaError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Ungültige Angaben für „{spec.label}“: {exc}",
            ) from exc
    # Ein Feld, das kein Ausführer liest, könnte bei der Freigabe ein anderes Ziel vortäuschen.
    if (unknown := undeclared_field(payload.payload, spec)) is not None:
        raise HTTPException(
            status_code=422,
            detail=f"Ungültige Angaben für „{spec.label}“: Das Feld „{unknown}“ ist hier nicht vorgesehen.",
        )

    request = ActionRequest(
        action_type=action_type,
        payload=payload.payload,
        host_ref=host_id,
        risk=spec.default_risk if isinstance(spec.default_risk, Risk) else Risk(spec.default_risk),
        proposed_by=Actor.user(user.id, user.username),
        reason=payload.reason,
        correlation_id=payload.correlation_id,
    )
    decision = await gate_service.propose(
        session, ext_id="core", request=request, command_field=spec.command_field, spec=spec,
        executor_ext_id=executor_ext_id,
        require_confirmation=spec.require_confirmation,
        wait_s=gate_service.WAIT_S if wait is None else min(wait, gate_service.WAIT_S),
    )

    action = await session.get(Action, decision.action_id)
    assert action is not None  # core.gate legt IMMER eine Zeile an, auch bei Ablehnung
    if decision.outcome == GateOutcome.DENY:
        response.status_code = status.HTTP_403_FORBIDDEN
    elif decision.outcome == GateOutcome.ALLOW:
        response.status_code = status.HTTP_200_OK
        mark_running(response, action)
    else:
        response.status_code = status.HTTP_202_ACCEPTED
    return await action_out(session, action, user)


# Antworten enthalten nur Metadaten, nie den Klartext (docs/03 §3, Invariante 1).
@router.get(
    "/hosts/{host_id}/credentials",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 507),
)
async def list_credentials(host_id: str, session: SessionDep) -> list[CredentialOut]:
    return [CredentialOut.from_model(c) for c in await hosts_service.list_credentials(session, host_id)]


@router.post(
    "/hosts/{host_id}/credentials",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(401, 403, 404, 502, 507),
)
async def create_credential(
    host_id: str,
    payload: CredentialCreate,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    user: WriteUser,
) -> CredentialOut:
    try:
        credential = await hosts_service.add_credential(
            session, settings, host_id=host_id, kind=payload.kind, username=payload.username,
            port=payload.port, secret_value=payload.secret_value, is_default=payload.is_default,
            created_by_user_id=user.id,
        )
    except hosts_service.HostServiceError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    await _audit(
        session, user, "host.credential_added", target_id=host_id,
        detail={
            "credential_id": credential.id, "kind": credential.kind, "username": credential.username,
            "port": credential.port, "is_default": credential.is_default,
        },
    )
    if credential.kind in ("ssh_key", "ssh_password"):
        await extensions_service.auto_enable_for(request.app, session, settings, "host_credential", user_id=user.id)
    return CredentialOut.from_model(credential)


@router.delete(
    "/hosts/{host_id}/credentials/{credential_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses=error_responses(400, 401, 403, 404, 429, 503, 507),
)
async def delete_credential(
    host_id: str,
    credential_id: str,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    user: WriteUser,
    payload: Annotated[SecretConfirm | None, Body()] = None,
) -> JSONResponse | None:
    """Löscht einen Zugang samt Geheimnis; wie „Löschen“ auf der Seite Tresor nur mit Passwort und gegebenenfalls Code
    im Body (403 `confirm_required`)."""
    credential = await session.get(HostCredential, credential_id)
    if credential is None or credential.host_id != host_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannte Zugangsdaten.")
    confirm = payload or SecretConfirm()
    refused = await confirm_stored_secret_change(
        request, session, settings, user, confirm.current_password, confirm.totp_code, "tresor_loeschen",
        "Zum Löschen dieses Zugangs bitte das aktuelle Passwort eingeben.",
    )
    if refused is not None:
        return refused
    detail = {
        "credential_id": credential.id, "kind": credential.kind, "username": credential.username,
        "port": credential.port,
    }
    if not await hosts_service.delete_credential(session, host_id, credential_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannte Zugangsdaten.")
    await _audit(session, user, "host.credential_deleted", target_id=host_id, detail=detail)
    return None


@router.delete(
    "/hosts/{host_id}/known-hosts/{key_type}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(401, 403, 404, 507),
)
async def clear_known_host_key(host_id: str, key_type: str, session: SessionDep, user: WriteUser) -> None:
    """Admin-Weg, eine per `HostKeyMismatch` sichtbar gewordene Änderung NACH manueller Prüfung erneut zuzulassen."""
    known = (
        await session.execute(
            select(KnownHostKey).where(KnownHostKey.host_id == host_id, KnownHostKey.key_type == key_type)
        )
    ).scalars().first()
    detail = {"key_type": key_type, "fingerprint": known.fingerprint if known is not None else None}
    if not await hosts_service.clear_known_host_key(session, host_id, key_type):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Kein gespeicherter Schlüssel dieses Typs.")
    await _audit(session, user, "host.known_key_forgotten", target_id=host_id, detail=detail)


@router.get(
    "/host-groups",
    dependencies=[Depends(require_permission("hosts.read"))],
    responses=error_responses(401, 403, 404, 507),
)
async def list_groups(session: SessionDep) -> list[GroupOut]:
    return [GroupOut.from_model(g) for g in await hosts_service.list_groups(session)]


@router.post("/host-groups", status_code=status.HTTP_201_CREATED, responses=error_responses(401, 403, 404, 409, 507))
async def create_group(payload: GroupCreate, session: SessionDep, user: WriteUser) -> GroupOut:
    try:
        group = await hosts_service.create_group(session, name=payload.name, description=payload.description)
    except IntegrityError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Gruppenname bereits vergeben.") from exc
    await _audit_group(session, user, group.id, "created", name=group.name)
    return GroupOut.from_model(group)


async def _audit_group(session: SessionDep, user: User, group_id: str, change: str, **detail: Any) -> None:
    await _audit(
        session, user, "host.group_changed", target_id=group_id, target_type="host_group",
        detail={"change": change, **detail},
    )


@router.patch("/host-groups/{group_id}", responses=error_responses(401, 403, 404, 409, 507))
async def patch_group(group_id: str, payload: GroupUpdate, session: SessionDep, user: WriteUser) -> GroupOut:
    existing = await session.get(HostGroup, group_id)
    old_name = existing.name if existing is not None else None
    old_description = existing.description if existing is not None else None
    try:
        group = await hosts_service.update_group(session, group_id, **payload.model_dump(exclude_unset=True))
    except hosts_service.HostServiceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if group is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannte Gruppe.")
    if group.name != old_name:
        # Wurde die Beschreibung im selben Zug geändert, steht das im selben Eintrag.
        extra = {"description_changed": True} if group.description != old_description else {}
        await _audit_group(session, user, group.id, "renamed", **{"from": old_name, "to": group.name}, **extra)
    elif group.description != old_description:
        await _audit_group(session, user, group.id, "description_changed", name=group.name)
    return GroupOut.from_model(group)


@router.delete(
    "/host-groups/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(401, 403, 404, 507),
)
async def delete_group(group_id: str, session: SessionDep, user: WriteUser) -> None:
    """Löscht nur die Gruppe und ihre Zuordnungen, nie die Server darin. Skripte, die die Gruppe als Ziel hatten, lösen
    sie danach zu einer leeren Liste auf."""
    existing = await session.get(HostGroup, group_id)
    name = existing.name if existing is not None else None
    if not await hosts_service.delete_group(session, group_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unbekannte Gruppe.")
    await _audit_group(session, user, group_id, "deleted", name=name)


@router.post(
    "/host-groups/{group_id}/members/{host_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(401, 403, 404, 507),
)
async def add_group_member(group_id: str, host_id: str, session: SessionDep, user: WriteUser) -> None:
    try:
        added = await hosts_service.add_group_member(session, group_id, host_id)
    except hosts_service.HostServiceError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if added:
        await _audit_group(session, user, group_id, "member_added", host_id=host_id)


@router.delete(
    "/host-groups/{group_id}/members/{host_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(401, 403, 404, 507),
)
async def remove_group_member(group_id: str, host_id: str, session: SessionDep, user: WriteUser) -> None:
    if await hosts_service.remove_group_member(session, group_id, host_id):
        await _audit_group(session, user, group_id, "member_removed", host_id=host_id)
