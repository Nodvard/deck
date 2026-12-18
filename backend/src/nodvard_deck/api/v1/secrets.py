"""Secrets-Metadaten: keine Antwort enthält `ciphertext` oder Klartext, auch nicht für den Owner (docs/04-API.md)."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core import vault
from ...db.session import release_connection
from ...ext.runtime import get_extension_runtime
from ...models import Host, HostCredential, Secret, SecretUsage, User
from ...services import audit as audit_service
from ...services import extension_settings, extension_setup
from ...services import extensions as extensions_service
from ...services import pelican_updates
from ..deps import SessionDep, SettingsDep, require_permission
from ..models import RequestModel
from ..responses import error_responses
from .auth import confirm_stored_secret_change

router = APIRouter(prefix="/secrets", tags=["secrets"])

SecretKind = Literal["password", "ssh_private_key", "api_token", "totp", "generic"]


class SecretUsageOut(BaseModel):
    """Ein Verwender des Secrets. `type`: `extension` (Modul), `host` (Server-Zugang), `login`
    (Zwei-Faktor eines Kontos); weitere Arten können dazukommen. `last_used_at` nur, wenn eine
    Nutzung festgehalten wurde (höchstens einmal je Stunde, siehe `core.vault.USE_NOTE_INTERVAL`)."""

    type: str
    id: str
    name: str
    last_used_at: datetime | None = None


# Die erlaubten Felder stehen einzeln da, das ORM-Objekt wird nie ungefiltert serialisiert.
class SecretOut(BaseModel):
    id: str
    label: str
    kind: str
    key_version: int
    owner_ext_id: str | None
    description: str
    created_by_user_id: str | None
    created_at: datetime
    rotated_at: datetime | None
    last_used_at: datetime | None
    expires_at: datetime | None = None
    target_extension_id: str | None = None
    target: extension_setup.VaultSecretTarget | None = None
    used_by: list[SecretUsageOut] = []
    bound: list[SecretUsageOut] = []
    """Nur die festen Bindungen aus `used_by` (Besitzer-Modul, Server-Zugang, Zwei-Faktor). Solange hier etwas steht,
    lehnt `DELETE` mit 409 ab; eine nur festgehaltene Nutzung steht allein in `used_by` und sperrt nicht."""

    @classmethod
    def from_model(
        cls, secret: Secret, used_by: list[SecretUsageOut] | None = None, bound: list[SecretUsageOut] | None = None,
        *, vault_target: tuple[str, extension_setup.VaultSecretTarget | None] | None = None,
    ) -> SecretOut:
        target_extension_id, target = vault_target if vault_target is not None else (None, None)
        return cls(
            id=secret.id,
            label=secret.label,
            kind=secret.kind,
            key_version=secret.key_version,
            owner_ext_id=secret.owner_ext_id,
            description=secret.description,
            created_by_user_id=secret.created_by_user_id,
            created_at=secret.created_at,
            rotated_at=secret.rotated_at,
            last_used_at=secret.last_used_at,
            expires_at=secret.expires_at,
            target_extension_id=target_extension_id,
            target=target,
            used_by=used_by or [],
            bound=bound or [],
        )


class SecretExpiry(RequestModel):
    @field_validator("expires_at", mode="before", check_fields=False)
    @classmethod
    def _expiry_type(cls, value):
        if value is not None and not isinstance(value, (str, datetime)):
            raise ValueError("Das Ablaufdatum muss ein Datum als Text sein.")
        return value


class SecretCreate(SecretExpiry):
    label: str = Field(min_length=1, max_length=128)
    kind: SecretKind
    value: str = Field(min_length=1)
    description: str = ""
    expires_at: datetime | None = Field(default=None, strict=False)


class SecretConfirm(RequestModel):
    """Bestätigung für Ersetzen und Löschen: das eigene Passwort und, wenn Zwei-Faktor an ist, der Code aus der App."""

    current_password: str = Field(default="", max_length=1024)
    totp_code: str = Field(default="", max_length=64)


class SecretValueUpdate(SecretConfirm):
    value: str = Field(min_length=1)
    target_revision: str | None = Field(default=None, min_length=64, max_length=64)


class SecretPatch(SecretExpiry):
    """Nur die angegebenen Felder ändern sich; `expires_at: null` entfernt das Ablaufdatum. Eine Zeit
    ohne Zeitzone gilt als UTC."""

    description: str | None = Field(default=None, max_length=255)
    expires_at: datetime | None = Field(default=None, strict=False)


_USAGE_ORDER = {"login": 0, "host": 1, "extension": 2}


def _in_order(entries: Iterable[SecretUsageOut]) -> list[SecretUsageOut]:
    """Konto, Server, Modul, Rest; darin nach Name."""
    return sorted(entries, key=lambda u: (_USAGE_ORDER.get(u.type, 9), u.type, u.name.lower(), u.id))


async def _used_by(
    session: AsyncSession, secret_ids: list[str], *, bound_only: bool = False,
) -> dict[str, tuple[list[SecretUsageOut], list[SecretUsageOut]]]:
    """Secret-ID -> (alle Verwender, davon die festen Bindungen), je sortiert. Fest gebunden sind Besitzer-Modul,
    Server-Zugang und Zwei-Faktor; in der ersten Liste stehen dazu die festgehaltenen Nutzungen aus `secret_usages`
    (nicht mit `bound_only`). Eine Nutzung ist nur ein Hinweis, sie sperrt das Löschen nicht."""
    found: dict[str, dict[tuple[str, str], SecretUsageOut]] = {sid: {} for sid in secret_ids}
    fixed: dict[str, set[tuple[str, str]]] = {sid: set() for sid in secret_ids}
    if not secret_ids:
        return {}
    runtime = get_extension_runtime()

    def extension(ext_id: str) -> tuple[str, str]:
        """(heutige Kennung, Name), auch für eine alte Kennung oder ein Modul, das gerade nicht geladen ist."""
        current = runtime.canonical(ext_id)
        loaded = runtime.loaded.get(current)
        manifest = loaded.manifest if loaded is not None else getattr(runtime.discovered.get(current), "manifest", None)
        return current, (getattr(manifest, "name", None) or current)

    def put(
        secret_id: str, type_: str, id_: str, name: str, last_used_at: datetime | None = None, *, bound: bool = True,
    ) -> None:
        if bound:
            fixed[secret_id].add((type_, id_))
        entry = found[secret_id].get((type_, id_))
        if entry is None:
            found[secret_id][(type_, id_)] = SecretUsageOut(type=type_, id=id_, name=name, last_used_at=last_used_at)
        elif last_used_at is not None and (entry.last_used_at is None or last_used_at > entry.last_used_at):
            entry.last_used_at = last_used_at

    owners = await session.execute(
        select(Secret.id, Secret.owner_ext_id).where(Secret.id.in_(secret_ids), Secret.owner_ext_id.is_not(None))
    )
    for secret_id, owner in owners.all():
        put(secret_id, "extension", *extension(owner))

    hosts = await session.execute(
        select(HostCredential.secret_id, Host.id, Host.name, Host.display_name)
        .join(Host, Host.id == HostCredential.host_id)
        .where(HostCredential.secret_id.in_(secret_ids))
    )
    for secret_id, host_id, name, display_name in hosts.all():
        put(secret_id, "host", host_id, display_name or name)

    logins = await session.execute(
        select(User.totp_secret_id, User.id, User.username).where(User.totp_secret_id.in_(secret_ids))
    )
    for secret_id, user_id, username in logins.all():
        put(secret_id, "login", user_id, username)

    if not bound_only:
        usages = await session.execute(select(SecretUsage).where(SecretUsage.secret_id.in_(secret_ids)))
        for usage in usages.scalars().all():
            if usage.consumer_type == "extension":
                put(
                    usage.secret_id, "extension", *extension(usage.consumer_id), last_used_at=usage.last_used_at,
                    bound=False,
                )
            else:
                put(
                    usage.secret_id, usage.consumer_type, usage.consumer_id, usage.consumer_id,
                    last_used_at=usage.last_used_at, bound=False,
                )

    return {
        sid: (_in_order(entries.values()), _in_order(entries[key] for key in fixed[sid]))
        for sid, entries in found.items()
    }


def _as_utc(value: datetime | None) -> datetime | None:
    """In UTC; ohne Zeitzone gilt die Zeit als UTC. Ein Datum am Rand des Kalenders (Jahr 1 oder 9999 mit
    Versatz) lässt sich nicht umrechnen: 422 statt eines Absturzes."""
    if value is None:
        return None
    try:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    except (OverflowError, ValueError) as exc:
        raise HTTPException(
            status_code=422, detail="Dieses Ablaufdatum lässt sich nicht verwenden."
        ) from exc


async def _vault_targets(
    session: AsyncSession, labels: Iterable[str],
) -> dict[str, tuple[str, extension_setup.VaultSecretTarget | None]]:
    from .extension_settings import vault_target_candidate

    values_by_extension = {}
    targets = {}
    for label in labels:
        candidate = vault_target_candidate(label)
        if candidate is None:
            continue
        ext_id, schema = candidate
        if ext_id not in values_by_extension:
            record = await extensions_service.get_record(session, ext_id)
            values_by_extension[ext_id] = dict(record.settings or {}) if record else {}
        values = values_by_extension[ext_id]
        slot = extension_setup.secret_slot_for(schema, values, label)
        if slot and slot.get("x-secret-vault-target-revision"):
            targets[label] = ext_id, extension_setup.vault_secret_target(schema, values, slot)
    return targets


@router.get("", dependencies=[Depends(require_permission("secrets.read"))], responses=error_responses(401, 403, 507))
async def list_secrets(session: SessionDep) -> list[SecretOut]:
    result = await session.execute(select(Secret).order_by(Secret.label))
    secrets = list(result.scalars().all())
    users = await _used_by(session, [s.id for s in secrets])
    targets = await _vault_targets(session, (s.label for s in secrets))
    return [SecretOut.from_model(s, *users[s.id], vault_target=targets.get(s.label)) for s in secrets]


@router.post("", status_code=status.HTTP_201_CREATED, responses=error_responses(401, 403, 409, 422, 507))
async def create_secret(
    payload: SecretCreate,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    user: Annotated[User, Depends(require_permission("secrets.write"))],
) -> SecretOut:
    existing = await session.execute(select(Secret.id).where(Secret.label == payload.label))
    if existing.first() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Label '{payload.label}' bereits vergeben.",
        )

    keyring = vault.load_keyring(settings)
    secret = await vault.create_secret(
        session,
        keyring,
        label=payload.label,
        kind=payload.kind,
        plaintext=payload.value,
        description=payload.description,
        created_by_user_id=user.id,
        expires_at=_as_utc(payload.expires_at),
    )
    await _audit(session, request, user, "secret.created", secret, kind=secret.kind)
    await extensions_service.notify_secret_changed(session, [secret.label])
    targets = await _vault_targets(session, [secret.label])
    return SecretOut.from_model(secret, vault_target=targets.get(secret.label))


async def _audit(session: AsyncSession, request: Request, user: User, action: str, secret: Secret, **detail) -> None:
    """Protokoll-Eintrag zu einem Eintrag des Tresors, mit Label und nie mit dem Wert."""
    await audit_service.log(
        session, actor_type="user", actor_id=user.id, action=action, outcome="success", target_type="secret",
        target_id=secret.id, detail={"label": secret.label, **detail},
        ip=request.client.host if request.client else None, user_agent=request.headers.get("user-agent"),
    )


LOGIN_SECRET_MESSAGE = (
    "Dieser Eintrag gehört zur Zwei-Faktor-Anmeldung eines Kontos und lässt sich hier weder "
    "ändern noch löschen. Abschalten geht unter „Mein Konto“ bzw. bei anderen Nutzern unter "
    "„Benutzer“ mit „Zwei-Faktor zurücksetzen“."
)


async def _refuse_managed_secret(session: SessionDep, secret_id: str) -> None:
    """Fest gebundene Systemzugänge können nur an ihrer Quelle geändert werden."""
    # Ersetzt hätte jeder mit `secrets.write` einen eigenen Authenticator für ein fremdes Konto; gelöscht käme der
    # Besitzer nicht mehr hinein.
    owner_of = await session.execute(select(User.id).where(User.totp_secret_id == secret_id).limit(1))
    if owner_of.first() is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=LOGIN_SECRET_MESSAGE)
    if await pelican_updates.is_connection_secret(session, secret_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Der Inhaber verwaltet diesen Pelican-Schlüssel unter Einstellungen > System > Updates.",
        )


@router.put(
    "/{secret_id}/value",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses=error_responses(400, 401, 403, 404, 409, 429, 503, 507),
)
async def replace_secret_value(
    secret_id: str,
    payload: SecretValueUpdate,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    user: Annotated[User, Depends(require_permission("secrets.write"))],
) -> JSONResponse | None:
    """Ersetzt den Wert; verlangt das eigene Passwort und, wenn Zwei-Faktor an ist, den Code aus der App."""
    from .extension_settings import vault_target_candidate

    secret = await session.get(Secret, secret_id)
    if secret is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Diesen Eintrag gibt es nicht (mehr).")
    label = secret.label
    target_candidate = vault_target_candidate(label)
    candidate = target_candidate or vault_target_candidate(label, require_revision=False)
    lock = nullcontext()
    if candidate is not None:
        await release_connection(session)
        lock = extension_settings.lock_for(get_extension_runtime().store_id(candidate[0]))
    async with lock:
        await _refuse_managed_secret(session, secret_id)
        if candidate is not None:
            ext_id, schema = candidate
            secret = await session.get(Secret, secret_id, populate_existing=True)
            if secret is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Diesen Eintrag gibt es nicht (mehr).")
            record = await extensions_service.get_record(session, ext_id)
            values = dict(record.settings or {}) if record else {}
            slot = extension_setup.secret_slot_for(schema, values, label)
            target_slot = slot if slot and slot.get("x-secret-vault-target-revision") else None
            revision = extension_setup.secret_target_revision(schema, values, target_slot) if target_slot else None
            if target_candidate is not None and payload.target_revision is not None and payload.target_revision != revision:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Das Ziel für diese Zugangsdaten wurde geändert. Bitte öffne das Formular erneut und prüfe das Ziel.",
                )
            invalid_target = target_slot is not None and (
                extension_setup.secret_target_missing(schema, values, target_slot)
                or extension_setup.secret_name_twice(values, target_slot)
            )
            if invalid_target:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Bitte öffne die Einstellungen der Erweiterung, prüfe das Ziel und ersetze dort die Zugangsdaten.",
                )
        refused = await confirm_stored_secret_change(
            request, session, settings, user, payload.current_password, payload.totp_code, "tresor_ersetzen",
            "Zum Ersetzen bitte das aktuelle Passwort eingeben.",
        )
        if refused is not None:
            return refused
        await vault.replace_secret_value(session, vault.load_keyring(settings), secret_id, payload.value)
        await _audit(session, request, user, "secret.replaced", secret)
        if candidate is not None:
            if slot is not None:
                await extension_setup.clear_last_test(session, ext_id)
            await session.commit()
    await extensions_service.notify_secret_changed(session, [label])
    return None


@router.patch("/{secret_id}", responses=error_responses(401, 403, 404, 409, 422, 507))
async def update_secret(
    secret_id: str,
    payload: SecretPatch,
    request: Request,
    session: SessionDep,
    user: Annotated[User, Depends(require_permission("secrets.write"))],
) -> SecretOut:
    """Beschreibung und Ablaufdatum ändern; der Wert bleibt (dafür `PUT /{secret_id}/value`)."""
    await _refuse_managed_secret(session, secret_id)
    secret = await session.get(Secret, secret_id)
    if secret is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Diesen Eintrag gibt es nicht (mehr).")
    if "description" in payload.model_fields_set:
        secret.description = (payload.description or "").strip()
    if "expires_at" in payload.model_fields_set:
        secret.expires_at = _as_utc(payload.expires_at)
    await session.flush()
    await _audit(session, request, user, "secret.updated", secret, fields=sorted(payload.model_fields_set))
    users = await _used_by(session, [secret.id])
    targets = await _vault_targets(session, [secret.label])
    return SecretOut.from_model(secret, *users[secret.id], vault_target=targets.get(secret.label))


IN_USE_MESSAGE = (
    "Dieser Eintrag wird noch benutzt. Erst dort austauschen oder entfernen (beim Modul in dessen Einstellungen, beim "
    "Server unter Zugang), dann lässt er sich hier löschen."
)


@router.delete(
    "/{secret_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses=error_responses(400, 401, 403, 409, 429, 503, 507),
)
async def delete_secret(
    secret_id: str,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    user: Annotated[User, Depends(require_permission("secrets.write"))],
    payload: Annotated[SecretConfirm | None, Body()] = None,
) -> JSONResponse | None:
    """Löscht einen Eintrag, an den nichts mehr fest gebunden ist (Besitzer-Modul, Server-Zugang; sonst 409 mit diesen
    Bindungen in `used_by`), mit Passwort und gegebenenfalls Code. Eine nur festgehaltene Nutzung sperrt nicht.

    Ein schon gelöschter oder unbekannter Eintrag ist kein Fehler."""
    await _refuse_managed_secret(session, secret_id)
    # Gesperrt nur durch feste Bindungen: Ein von Hand angelegter Eintrag, den ein Modul einmal gelesen hat, bliebe sonst
    # für immer liegen, denn die festgehaltene Nutzung verschwindet nie von selbst.
    _, used = (await _used_by(session, [secret_id], bound_only=True))[secret_id]
    if used:
        return JSONResponse(
            {"detail": IN_USE_MESSAGE, "code": "secret_in_use", "used_by": [u.model_dump(mode="json") for u in used]},
            status_code=status.HTTP_409_CONFLICT,
        )
    confirm = payload or SecretConfirm()
    refused = await confirm_stored_secret_change(
        request, session, settings, user, confirm.current_password, confirm.totp_code, "tresor_loeschen",
        "Zum Löschen bitte das aktuelle Passwort eingeben.",
    )
    if refused is not None:
        return refused
    secret = await session.get(Secret, secret_id)
    if secret is not None:
        label = secret.label
        await _audit(session, request, user, "secret.deleted", secret)
        await vault.delete_secret(session, secret_id)
        await extensions_service.notify_secret_changed(session, [label])
    return None
