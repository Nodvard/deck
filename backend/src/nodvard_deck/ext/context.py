"""Setzt `nodvard_sdk.ExtensionContext` im Kern um (docs/02-EXTENSION-API.md §2), jeder Handle prüft seine
Berechtigung zuerst."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import hashlib
import hmac
import http.cookiejar
import ipaddress
import json
import logging
import re
import shlex
import socket
import ssl
import time
import unicodedata
import zlib
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import asyncssh
import httpcore
import httpx
from asyncssh.misc import async_context_manager
from fastapi import Request
from nodvard_sdk import (
    Actor,
    ConnectorType,
    DiscoveredHost,
    Event,
    ExecResult,
    ExtensionManifest,
    GateDecision,
    GuestInfo,
    GuestReadError,
    GuestResult,
    GuestSnapshot,
    Host as SdkHost,
    HostStatus,
    HostRequirementSpec,
    HostToolSpec,
    JobSpec,
    Notification as SdkNotification,
    NotifyResult,
    PageSpec,
    Risk,
    Severity,
    StorageFree,
    WidgetSpec,
)
from nodvard_sdk.actions import ActionRequest, ActionResult, ActionSpec
from nodvard_sdk.context import SecretHandleRef
from nodvard_sdk.errors import (
    CertificateMismatch,
    HostUnreachable,
    HttpResponseTooLarge,
    PermissionDenied,
    TargetAddressBlocked,
)
from nodvard_sdk.http import sha256_fingerprint
from nodvard_sdk.types import PeerCertificate
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from ..core import known_actors, rbac, ssh, vault
from ..core.events import get_event_bus
from ..core.ssh_identity import ssh_identity
from ..db.base import refresh_relationships, utcnow
from ..db.session import get_engine, release_connection, session_scope
from ..edition import of as edition_of
from ..models import Action, Host, HostMerge, HostTag, Secret, Setting, User
from ..services import audit as audit_service
from ..services import extension_settings
from ..services.hosts import host_to_sdk as _host_to_sdk
from .runtime import ExtensionRuntime, LoadedExtension, SpawnTarget, SupervisedTask, background_context
from .tables import GUARD_OPTION, TableGuard, validate_table_prefix

logger = logging.getLogger("nodvard_deck.ext")

_SFTP_CLOSE_TIMEOUT_S = 2.0
# Gegenprobe nach dem SSH-Härten: Zwei volle Versuche passen hinein, und bis zum Rückweg des Servers nach 60 Sekunden
# bleibt genug Abstand.
_PROBE_TOTAL_S = 33.0
_PROBE_ATTEMPT_S = 16.0
_PROBE_CONNECT_S = 10.0
_PROBE_MIN_ATTEMPT_S = 5.0
_guest_ops_caller: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "nodvard_guest_ops_caller", default=None,
)

PUBLIC_ROUTES_PERMISSION = "api.public"
"""Manifest-Berechtigung für `ctx.api.include_router(..., public=True)`."""


class _PermissionChecker:
    def __init__(self, ext_id: str, granted_permissions: list[str]) -> None:
        self.ext_id = ext_id
        self._granted = tuple(granted_permissions)

    def allows(self, permission: str) -> bool:
        return rbac.has_permission(self._granted, permission)

    def require(self, permission: str) -> None:
        if not self.allows(permission):
            raise PermissionDenied(self.ext_id, permission)


class _AccessWatch:
    def __init__(self, watch: Any, permission: str) -> None:
        self._watch = watch
        self._permission = permission

    async def ended_reason(self) -> str | None:
        """`None`, solange der Zugriff gilt, sonst der Grund als Satz."""
        async with session_scope() as session:
            return await self._watch.ended_reason(session, permission=self._permission)


class ApiHandle:
    """Hängt die Routen einer Erweiterung unter `/api/v1/ext/<id>/...` ein; jede Route verlangt Anmeldung, außer
    mit `public=True`."""

    def __init__(self, loaded: LoadedExtension, perm: _PermissionChecker) -> None:
        self._loaded = loaded
        self._perm = perm
        # Router mit Anmeldepflicht; `check_routes` prüft sie nach setup() erneut, weil eine Erweiterung nach
        # include_router() weitere Routen anhängen kann.
        self._guarded: list[Any] = []
        # Adress-Präfixe mit `public=True`, die der Kern beim Einschalten ins Protokoll schreibt.
        self.public_prefixes: list[str] = []
        # Jeder eingehängte Router mit Präfix und Zugriffsprüfung, für die alten Adressen aus `adopts.routes`.
        self.included: list[tuple[Any, str, list[Any]]] = []

    def check_routes(self) -> None:
        """Wirft `InvalidRegistration`, wenn ein geschützter Router eine Route ohne Anmeldeprüfung hat."""
        unguarded = [desc for router in self._guarded for desc in _unguarded_routes(router)]
        if unguarded:
            from nodvard_sdk.errors import InvalidRegistration

            raise InvalidRegistration(
                f"Extension '{self._loaded.manifest.id}': Diese Routen können keine Anmeldung "
                f"prüfen: {', '.join(unguarded)}. Nur normale FastAPI-Routen (@router.get usw.) "
                "lassen sich schützen. WebSockets, router.add_route() und router.mount() nur mit "
                "include_router(..., public=True) einhängen und selbst absichern."
            )

    @property
    def current_actor(self) -> Any:  # noqa: ANN401 - eine FastAPI-Dependency
        """Der angemeldete Nutzer als `Actor`, per `Depends(ctx.api.current_actor)`; 401 ohne gültigen Token."""
        from fastapi import Depends
        from nodvard_sdk import Actor

        from ..api.deps import get_current_user

        # `Depends` als Default statt `Annotated`: Mit `from __future__ import annotations` wäre ein lokal
        # importierter Typ für FastAPI nur ein String und damit ein Query-Parameter.
        # Gemerkt wird der Nutzer in `get_current_user`, nicht hier: Diese Funktion kann eine Erweiterung selbst aufrufen.
        async def _current_actor(user: Any = Depends(get_current_user)) -> Actor:  # noqa: B008
            return Actor.user(user.id, user.username)

        return _current_actor

    @property
    def secret_change_confirmation(self) -> Any:
        """Passwort und gegebenenfalls Code wie beim Tresor prüfen, bevor die Erweiterung hinterlegte Zugangsdaten
        ersetzt oder löscht; die Funktion liefert `None` (bestätigt) oder die fertige Antwort."""
        from fastapi import Depends, HTTPException
        from fastapi.responses import JSONResponse

        from ..api.deps import get_current_user
        from ..api.errors import CodedHTTPException
        from ..api.v1.auth import confirm_stored_secret_change
        from ..config import get_settings
        from ..db.session import get_session, release_connection

        # Dieselbe Session wie in `get_current_user` (gleiche Dependency samt `scope`).
        async def _confirmation(
            request: Request,
            session: Any = Depends(get_session, scope="function"),  # noqa: B008
            settings: Any = Depends(get_settings),  # noqa: B008
            user: Any = Depends(get_current_user),  # noqa: B008
        ) -> Any:
            async def confirm(password: str, code: str, detail: str) -> Any:
                try:
                    return await confirm_stored_secret_change(
                        request, session, settings, user, password or "", code or "", "tresor_ersetzen", detail,
                    )
                except CodedHTTPException as exc:
                    return exc.response()
                except HTTPException as exc:
                    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
                finally:
                    # Danach spricht die Erweiterung meist mit einem Fremddienst.
                    await release_connection(session)

            return confirm

        return _confirmation

    def require_permission(self, permission: str) -> Any:
        """FastAPI-Dependency für eine Berechtigung des angemeldeten Nutzers."""
        from ..api.deps import require_permission

        return require_permission(permission)

    def access_watch(self, permission: str) -> Any:
        """FastAPI-Dependency für lange Antworten: liefert eine Prüfung, ob Konto, Recht und Anmeldung noch gelten."""
        from fastapi import Depends

        from ..api.deps import get_current_session_id, require_permission
        from ..services import session_guard

        async def _watch(
            user: Any = Depends(require_permission(permission)),  # noqa: B008
            login_id: str | None = Depends(get_current_session_id),
        ) -> _AccessWatch:
            watch = session_guard.SessionWatch(
                user_id=user.id, stamp=session_guard.credential_stamp(user), login_id=login_id,
            )
            return _AccessWatch(watch, permission)

        return _watch

    def include_router(
        self,
        router: Any,
        *,
        prefix: str = "",
        tags: list[str] | None = None,
        permission: str | None = None,
        public: bool = False,
        ssh_preflight: bool = False,
        ssh_read: bool = False,
    ) -> None:
        """Registriert den Router (montiert wird erst nach setup()); `permission` verlangt Anmeldung und Recht,
        `public=True` nichts."""
        # Ohne `permission` und `public` genügt eine gültige Anmeldung (keine Berechtigung); Routen mit Daten setzen
        # `permission=`. `public=True` braucht `api.public` im Manifest und schließt `permission` aus.
        # Grenze: Der Host prüft nach `setup()` und `on_start()` (`check_routes`) und lehnt WebSocket,
        # `add_route()` und `mount()` ab; Routen, die später (etwa aus einem Hintergrundtask) an einen montierten Router
        # kommen, sieht er nicht, sie müssen sich selbst absichern.
        if ssh_preflight and (public or permission != "hosts.execute"):
            from nodvard_sdk.errors import InvalidRegistration

            raise InvalidRegistration("SSH-Vorprüfungen brauchen permission='hosts.execute'.")
        if ssh_read and (public or permission is None):
            from nodvard_sdk.errors import InvalidRegistration

            raise InvalidRegistration("SSH-Lesezugriffe brauchen eine geschützte Route mit Berechtigung.")
        if public and permission is not None:
            from nodvard_sdk.errors import InvalidRegistration

            raise InvalidRegistration(
                f"Extension '{self._loaded.manifest.id}': include_router(public=True) "
                f"verträgt sich nicht mit permission='{permission}'."
            )
        if public:
            self._perm.require(PUBLIC_ROUTES_PERMISSION)
        if self._loaded.router is None:
            from fastapi import APIRouter

            self._loaded.router = APIRouter()

        dependencies = []
        if public:
            full_prefix = f"{self._loaded.manifest.api_prefix}{prefix}"
            if full_prefix not in self.public_prefixes:
                self.public_prefixes.append(full_prefix)
            logger.warning(
                "Extension '%s' hängt öffentliche Routen ein (ohne Anmeldung erreichbar): %s",
                self._loaded.manifest.id,
                full_prefix,
            )
        elif permission is not None:
            from fastapi import Depends

            from ..api.deps import require_permission

            dependencies.append(Depends(require_permission(permission)))
            if permission in ("hosts.read", "hosts.execute") or ssh_read:
                from ..core import gate

                async def _read_access(request: Request):
                    if request.method in ("GET", "HEAD") or ssh_preflight:
                        from fastapi import HTTPException

                        path_host = request.path_params.get("host_id")
                        query_hosts = request.query_params.getlist("host_id")
                        hosts = ([path_host] if path_host is not None else []) + query_hosts
                        if hosts and (len(query_hosts) > 1 or len(set(hosts)) != 1 or not hosts[0].strip()):
                            raise HTTPException(status_code=400, detail="Der Server muss eindeutig angegeben sein.")
                        if not hosts:
                            yield
                            return
                        operations = {"command"}
                        if permission == "hosts.execute":
                            operations.add("sftp_read")
                        with gate.authorized_ssh(
                            hosts[0], operations=frozenset(operations),
                            ext_id=self._loaded.manifest.id,
                        ):
                            yield
                    else:
                        yield

                dependencies.append(Depends(_read_access))
        else:
            from fastapi import Depends

            from ..api.deps import get_current_user

            dependencies.append(Depends(get_current_user))
        if not public:
            self._guarded.append(router)
            self.check_routes()
        from ..api.responses import error_responses

        responses = {} if public else error_responses(401, 403, 507)
        self._loaded.router.include_router(
            router, prefix=prefix, tags=tags, dependencies=dependencies, responses=responses,
        )
        self.included.append((router, prefix, dependencies))


def _unguarded_routes(router: Any) -> list[str]:
    # FastAPI übernimmt Abhängigkeiten nur für `APIRoute`: Starlette-Routen (`add_route`), `mount()` und WebSockets
    # fallen heraus, unbekannte Arten zählen als ungeschützt. Unter-Router werden mitgesucht (je nach FastAPI-Version
    # als Platzhalter mit `original_router` oder schon aufgelöst).
    from fastapi.routing import APIRoute

    found: list[str] = []
    for route in getattr(router, "routes", []):
        if isinstance(route, APIRoute):
            continue
        nested = getattr(route, "original_router", None)
        if nested is not None:
            found.extend(_unguarded_routes(nested))
            continue
        found.append(f"{type(route).__name__} {getattr(route, 'path', '?') or '/'}")
    return found


class UiHandle:
    def __init__(self, runtime: ExtensionRuntime, ext_id: str) -> None:
        self._runtime = runtime
        self._ext_id = ext_id

    def register_page(self, spec: PageSpec) -> None:
        self._runtime.ui.register_page(self._ext_id, spec)

    def register_widget(self, spec: WidgetSpec) -> None:
        self._runtime.ui.register_widget(self._ext_id, spec)

    def unregister_widget(self, widget_id: str) -> bool:
        return self._runtime.ui.unregister_widget(self._ext_id, widget_id)

    def register_host_tool(self, spec: HostToolSpec) -> None:
        self._runtime.ui.register_host_tool(self._ext_id, spec)

    def register_host_requirement(self, spec: HostRequirementSpec) -> None:
        self._runtime.ui.register_host_requirement(self._ext_id, spec)

    def register_nav(self, *, section: str, order: int = 100) -> None:
        """Legt nur eine Nav-Sektion an; sonst ergibt sich die Navigation aus `nav_section`/`nav_order` der Seiten."""
        return None


class CapabilitiesHandle:
    def __init__(
        self, runtime: ExtensionRuntime, ext_id: str, requires: list[str], perm: _PermissionChecker | None = None,
    ) -> None:
        self._runtime = runtime
        self._ext_id = ext_id
        self._allowed = {r.split(">=", 1)[0].split("==", 1)[0].strip() for r in requires}
        self._perm = perm if perm is not None else _PermissionChecker(ext_id, [])

    def provide(self, implementation: Any) -> None:
        from nodvard_sdk import ALL_CAPABILITIES
        from nodvard_sdk.capabilities import (
            ActionExecutor,
            CommandRunner,
            ConsoleTarget,
            NotificationChannel,
            ScopedTerminalTarget,
            TerminalTarget,
        )

        matched = [proto for proto in ALL_CAPABILITIES if isinstance(implementation, proto)]
        if not matched:
            from nodvard_sdk.errors import InvalidRegistration

            raise InvalidRegistration(
                f"Extension '{self._ext_id}': {implementation!r} erfüllt kein bekanntes "
                f"Capability-Protokoll (nodvard_sdk.ALL_CAPABILITIES)."
            )
        permissions = {
            NotificationChannel: "notify.send",
            ActionExecutor: "hosts.execute",
            CommandRunner: "hosts.execute",
            TerminalTarget: "hosts.execute",
            ScopedTerminalTarget: "hosts.execute",
            ConsoleTarget: "hosts.execute",
        }
        for proto in matched:
            if permission := permissions.get(proto):
                self._perm.require(permission)
        for proto in matched:
            self._runtime.capabilities.provide(self._ext_id, proto, implementation)

    async def query(self, protocol: type) -> list[Any]:
        """Capabilities aus `requires`, ohne Ausführungszugriff des Kerns."""
        from nodvard_sdk.capabilities import (
            ActionExecutor,
            CommandRunner,
            ConsoleTarget,
            GuestOps,
            NotificationChannel,
            ScopedTerminalTarget,
            ServiceCatalog,
            TerminalTarget,
        )

        core_only = (ActionExecutor, CommandRunner, TerminalTarget, ScopedTerminalTarget, ConsoleTarget)
        if not self._perm.allows("notify.send"):
            core_only += (NotificationChannel,)
        if protocol in core_only:
            return []
        allowed = self._allowed | {self._runtime.canonical(ext_id) for ext_id in self._allowed}

        if protocol is GuestOps:
            return [
                _DelegatedGuestOps(impl, self._ext_id, provider_id)
                for provider_id, impl in self._runtime.capabilities.query_named(protocol)
                if provider_id in allowed
            ]
        if protocol is ServiceCatalog:
            return [
                _DelegatedServiceCatalog(impl, self._ext_id, provider_id)
                for provider_id, impl in self._runtime.capabilities.query_named(protocol)
                if provider_id in allowed and not isinstance(impl, core_only)
            ]
        return [
            impl for impl in self._runtime.capabilities.query(protocol, allowed_ext_ids=allowed)
            if not isinstance(impl, core_only)
        ]


class _DelegatedServiceCatalog:
    def __init__(self, implementation: Any, consumer_ext_id: str, provider_ext_id: str) -> None:
        self._implementation = implementation
        self._consumer_ext_id = consumer_ext_id
        self._provider_ext_id = provider_ext_id

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _DelegatedServiceCatalog):
            other = other._implementation
        return self._implementation == other

    def __hash__(self) -> int:
        return hash(self._implementation)

    async def list_services(self) -> list[dict[str, Any]]:
        from ..core import gate

        with gate.delegated_ssh_read(self._consumer_ext_id, self._provider_ext_id):
            return await self._implementation.list_services()


class _DelegatedGuestOps:
    def __init__(self, implementation: Any, consumer_ext_id: str, provider_ext_id: str) -> None:
        self._implementation = implementation
        self._consumer_ext_id = consumer_ext_id
        self._provider_ext_id = provider_ext_id

    async def guest_info(self, host: SdkHost) -> GuestInfo | None:
        return await self._implementation.guest_info(host)

    async def snapshots(self, host: SdkHost) -> list[GuestSnapshot] | GuestReadError:
        return await self._implementation.snapshots(host)

    async def storage_free(self, host: SdkHost) -> StorageFree | None:
        return await self._implementation.storage_free(host)

    async def busy(self, host: SdkHost) -> str | GuestReadError | None:
        return await self._implementation.busy(host)

    async def snapshot_and_wait(self, host: SdkHost, name: str, timeout_s: float) -> GuestResult:
        return await self._change("snapshot_and_wait", host, name, timeout_s)

    async def delete_snapshot(self, host: SdkHost, name: str) -> GuestResult:
        return await self._change("delete_snapshot", host, name)

    async def power(self, host: SdkHost, action: str, timeout_s: float) -> GuestResult:
        return await self._change("power", host, action, timeout_s)

    async def rollback_and_restore(self, host: SdkHost, name: str, restore_power: str) -> GuestResult:
        return await self._change("rollback_and_restore", host, name, restore_power)

    async def _change(self, method: str, host: SdkHost, *args: Any) -> GuestResult:
        from ..core import gate

        problem = gate.guest_ops_problem(host.id, rollback=method == "rollback_and_restore")
        if problem is not None:
            return GuestResult(success=False, error=problem)
        token = _guest_ops_caller.set((self._consumer_ext_id, self._provider_ext_id))
        try:
            return await getattr(self._implementation, method)(host, *args)
        finally:
            _guest_ops_caller.reset(token)


class HostsHandle:
    def __init__(self, perm: _PermissionChecker, ext_id: str) -> None:
        self._perm = perm
        self._ext_id = ext_id

    async def list(self, *, tag: str | None = None, group: str | None = None) -> list[SdkHost]:
        """Die Server, optional nach `tag` oder `group` gefiltert (delegiert an `services.hosts.list_hosts`)."""
        from ..services import hosts as hosts_service

        self._perm.require("hosts.read")
        async with session_scope() as session:
            hosts = await hosts_service.list_hosts(session, tag=tag, group=group)
            return [_host_to_sdk(h) for h in hosts]

    async def get(self, host_id: str) -> SdkHost | None:
        self._perm.require("hosts.read")
        async with session_scope() as session:
            host = await session.get(Host, host_id)
            if host is None:
                merged = await session.get(HostMerge, host_id)
                if merged is not None:
                    host = await session.get(Host, merged.host_id)
            return _host_to_sdk(host) if host else None

    async def ssh_identity(self, host_id: str) -> str | None:
        """Kennung des SSH-Ziels aus Adresse, Zugang und gemerkten Server-Schlüsseln."""
        from ..services import hosts as hosts_service

        self._perm.require("hosts.read")
        async with session_scope() as session:
            host = await session.get(Host, host_id)
            if host is None:
                return None
            keys = await ssh.load_known_fingerprints(session, host_id)
            if not keys:
                return None
            credential = await hosts_service.default_credential(session, host_id)
            account = (credential.username, credential.port, credential.id) if credential else None
            return ssh_identity(host.address, account, keys)

    async def by_name(self, name: str) -> SdkHost | None:
        self._perm.require("hosts.read")
        async with session_scope() as session:
            result = await session.execute(select(Host).where(Host.name == name))
            host = result.scalar_one_or_none()
            return _host_to_sdk(host) if host else None

    async def upsert_discovered(self, hosts: list[DiscoveredHost]) -> list[SdkHost]:
        self._perm.require("hosts.write")
        out: list[SdkHost] = []
        async with session_scope() as session:
            for dh in hosts:
                result = await session.execute(
                    select(Host).where(
                        Host.provider_ext_id == self._ext_id, Host.provider_ref == dh.provider_ref
                    )
                )
                host = result.scalar_one_or_none()
                if host is None:
                    host = Host(
                        name=dh.name,
                        display_name=dh.display_name or dh.name,
                        address=dh.address,
                        os_family=dh.os_family,
                        kind=dh.kind,
                        status=dh.status.value,
                        provider_ext_id=self._ext_id,
                        provider_ref=dh.provider_ref,
                        host_metadata={**dh.metadata, **_placement(dh)},
                    )
                    session.add(host)
                    await session.flush()
                    # `lazy="selectin"` braucht bei einem frisch angelegten Objekt ein explizites Refresh, sonst gibt es
                    # MissingGreenlet beim Zugriff auf `.tags` und `.credentials` (`_host_to_sdk` liest beide).
                    await refresh_relationships(session, host, "tags", "credentials")
                    for tag in dh.tags:
                        host.tags.append(HostTag(tag=tag, managed_by_ext_id=self._ext_id))
                    await session.flush()
                else:
                    manual_entry = (host.host_metadata or {}).get("manual_entry")
                    if not manual_entry:
                        host.display_name = dh.display_name or host.display_name
                    # Proxmox kennt die Gast-IP einer VM oder eines LXC nicht und liefert als Platzhalter die Adresse
                    # der API; ein unbedingtes Überschreiben setzte bei jedem Abgleich eine von Hand korrigierte Gast-IP
                    # darauf zurück. Eine vom Gast gemeldete Adresse (`address_verified`) gilt immer.
                    if not manual_entry and (host.kind not in ("vm", "lxc") or dh.address_verified):
                        if host.address != dh.address:
                            # Wie bei einer Änderung von Hand; bei Gästen (Adresse vom Gast, wechselt per DHCP) mit
                            # `spare_pinned`, Gründe in `forget_address_bound_access`.
                            from ..services import hosts as hosts_service

                            old_address = host.address
                            removed = await hosts_service.forget_address_bound_access(
                                session, host, spare_pinned=host.kind in ("vm", "lxc")
                            )
                            if removed:
                                await audit_service.log(
                                    session, actor_type="extension", actor_id=self._ext_id, action="host.updated",
                                    outcome="success", target_type="host", target_id=host.id,
                                    detail={
                                        "changed": {"address": {"from": old_address, "to": dh.address}},
                                        "password_credentials_removed": removed,
                                    },
                                )
                        host.address = dh.address
                    # Wartung setzt der Mensch, nicht der Anbieter: wie bei `set_status` bleibt sie stehen.
                    if host.status != HostStatus.MAINTENANCE.value:
                        host.status = dh.status.value
                    # Was dem Kern gehört (Beleg der letzten SSH-Anmeldung, letzte eigene Einrichtung) behalten.
                    from ..services.hosts import CORE_METADATA_KEYS

                    kept = {k: v for k, v in (host.host_metadata or {}).items() if k in CORE_METADATA_KEYS}
                    host.host_metadata = {**dh.metadata, **kept, **_placement(dh)}
                    # Nur übernehmen, wenn der Anbieter es ausdrücklich meldet,
                    # sonst bliebe eine manuelle Korrektur nicht stehen.
                    if "os_family" in dh.model_fields_set:
                        host.os_family = dh.os_family
                    # Mengenabgleich statt Ersetzen, damit die Beziehung (`cascade="all, delete-orphan"`) verschwundene
                    # Tags entfernt. Nur Tags der eigenen Extension (`managed_by_ext_id`) fliegen raus: Manuelle oder
                    # fremde Tags (etwa "gameserver" auf einem entdeckten Host) bleiben.
                    current = {t.tag: t for t in host.tags}
                    target = set(dh.tags)
                    for tag_str, tag_row in list(current.items()):
                        if tag_row.managed_by_ext_id == self._ext_id and tag_str not in target:
                            host.tags.remove(tag_row)
                    still_present = {t.tag for t in host.tags}
                    for tag_str in target - still_present:
                        host.tags.append(HostTag(tag=tag_str, managed_by_ext_id=self._ext_id))
                    await session.flush()
                out.append(_host_to_sdk(host))
            from ..services.host_merge import merge_discovered

            merged = await merge_discovered(session)
            if merged:
                out = [_host_to_sdk(await session.get(Host, merged.get(host.id, host.id))) for host in out]
        return out

    async def mark_gone(self, provider_refs: list[str]) -> int:
        self._perm.require("hosts.write")
        if not provider_refs:
            return 0
        marked = 0
        async with session_scope() as session:
            rows = (await session.execute(
                select(Host).where(Host.provider_ext_id == self._ext_id, Host.provider_ref.in_(list(provider_refs)))
            )).scalars().all()
            for host in rows:
                if (host.host_metadata or {}).get(GONE_KEY):
                    continue
                host.host_metadata = {**(host.host_metadata or {}), GONE_KEY: utcnow().isoformat()}
                marked += 1
        return marked

    async def set_status(self, provider_refs: list[str], status: HostStatus) -> int:
        self._perm.require("hosts.write")
        target = HostStatus(status)
        # Wartung ist kein Befund des Anbieters, und einen Host in Wartung lässt diese Methode stehen: einmal gesetzt,
        # käme ein Modul davon nicht mehr weg.
        if target is HostStatus.MAINTENANCE:
            raise ValueError("Den Zustand „Wartung“ setzt ein Modul nicht über set_status.")
        if not provider_refs:
            return 0
        changed = 0
        async with session_scope() as session:
            rows = (await session.execute(
                select(Host).where(Host.provider_ext_id == self._ext_id, Host.provider_ref.in_(list(provider_refs)))
            )).scalars().all()
            for host in rows:
                if host.status in (target.value, HostStatus.MAINTENANCE.value):
                    continue
                if (host.host_metadata or {}).get(GONE_KEY):
                    continue
                host.status = target.value
                changed += 1
        return changed


# Schlüssel in `Host.host_metadata`, die der Kern aus den gleichnamigen Feldern von `DiscoveredHost` füllt (bei jedem
# Abgleich neu, ein weggefallenes Feld verschwindet mit). `api/v1/hosts.py` liest sie für `HostOut`.
PLACEMENT_KEYS = ("parent_ref", "parent_label", "power_state")
# Seit wann der Anbieter den Host nicht mehr kennt (ISO-Zeit, `HostsHandle.mark_gone`); der nächste Abgleich, der ihn
# wieder meldet, ersetzt die Metadaten und nimmt die Markierung damit weg.
GONE_KEY = "gone_since"


def _placement(dh: DiscoveredHost) -> dict[str, str]:
    return {key: value for key in PLACEMENT_KEYS if isinstance(value := getattr(dh, key), str) and value}


_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")


def _join_argv(argv: Sequence[str]) -> str:
    # `shlex.join` quotet unsichere Wörter, eine POSIX-Shell macht daraus wieder genau diese Wörter. Abgewiesen werden
    # eine Zeichenkette (wäre auch eine `Sequence[str]`), NUL und ein erstes Wort wie `x=y`, das die Shell als
    # Variable setzte.
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise TypeError("argv muss eine Liste von Wörtern sein, keine Zeichenkette.")
    words = list(argv)
    for word in words:
        if not isinstance(word, str):
            raise TypeError(f"argv darf nur Zeichenketten enthalten, nicht {type(word).__name__}.")
        if "\x00" in word:
            raise ValueError("argv darf kein NUL-Zeichen enthalten.")
    if not words or not words[0]:
        raise ValueError("argv braucht als erstes Wort das Programm.")
    if _ASSIGNMENT_RE.match(words[0]):
        raise ValueError("Das erste Wort von argv darf keine Variablenzuweisung (NAME=wert) sein.")
    return shlex.join(words)


class SshSession:
    def __init__(
        self, handle: Any, conn: Any, target: ssh.ConnectionTarget, timeout_s: float, *,
        credential_id: str | None = None, key_target: ssh.ConnectionTarget | None = None,
        key_credential_id: str | None = None,
    ) -> None:
        self._handle, self._conn, self._target = handle, conn, key_target or target
        self._timeout_s = timeout_s
        self.username = target.username
        self.credential_id = credential_id
        self.key_credential_id = key_credential_id if key_target is not None else (
            credential_id if target.kind == "ssh_key" else None
        )
        self.public_key = (
            " ".join(asyncssh.import_private_key(target.secret_value).export_public_key().decode().split()[:2])
            if target.kind == "ssh_key" else None
        )
        self.key_public_key = (
            " ".join(asyncssh.import_private_key(self._target.secret_value).export_public_key().decode().split()[:2])
            if self._target.kind == "ssh_key" else None
        )

    def _require_execution(self) -> None:
        from ..core import gate

        self._handle._perm.require("hosts.execute")
        gate.require_execution(self._target.host_id, ext_id=self._handle._perm.ext_id)

    async def run(self, command: str, *, timeout_s: int = 30, terminal_controls: bool = False) -> ExecResult:
        self._require_execution()
        await self._handle._reject_denied(command)
        self._require_execution()
        result = await ssh.run(self._conn, command, timeout_s=timeout_s, terminal_controls=terminal_controls)
        code, out, err = result
        return ExecResult(
            exit_code=code, stdout=out, stderr=err, duration_ms=0,
            connection_lost=isinstance(result, ssh.DisconnectedRun),
        )

    async def verify_key(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _PROBE_TOTAL_S
        closing: list[asyncio.Task[None]] = []
        try:
            for attempt in range(5):
                try:
                    return await self._verify_key_once(min(deadline, loop.time() + _PROBE_ATTEMPT_S), closing)
                except (ssh.SshUnreachable, ConnectionError, TimeoutError, asyncssh.ConnectionLost):
                    spare = deadline - loop.time() - _PROBE_MIN_ATTEMPT_S
                    if attempt == 4 or spare < 0:
                        raise
                    await asyncio.sleep(min(0.3 * 2**attempt, spare))
        except TimeoutError as exc:
            raise ssh.SshTimeout("Zeitlimit bei der SSH-Gegenprobe.") from exc
        finally:
            # Das Schließen zählt zu keiner Frist und ändert am Ergebnis nichts.
            await asyncio.gather(*closing, return_exceptions=True)

    async def _verify_key_once(self, deadline: float, closing: list[asyncio.Task[None]]) -> None:
        self._require_execution()
        async with asyncio.timeout_at(deadline):
            try:
                async with asyncio.timeout(_PROBE_CONNECT_S):
                    conn = await ssh.connect(None, self._target, connect_timeout_s=self._timeout_s, tofu=False, key_only=True)
            except ssh.SshError as exc:
                if isinstance(exc.__cause__, asyncssh.ConnectionLost):
                    raise ssh.SshUnreachable(str(exc)) from exc
                raise
            try:
                result = await ssh.run(conn, "true", timeout_s=None)
            finally:
                closing.append(asyncio.create_task(ssh._close_quietly(conn)))
        if isinstance(result, ssh.DisconnectedRun):
            raise ssh.SshUnreachable("Die SSH-Verbindung wurde bei der Gegenprobe getrennt.")
        code, _, _ = result
        if code != 0:
            raise ssh.SshAuthError("Die SSH-Gegenprobe ist fehlgeschlagen.")


@dataclass(frozen=True)
class _ReadAccess:
    host_id: str
    task: asyncio.Task | None
    connect: Callable[[], Awaitable[asyncssh.SSHClientConnection]] | None
    deadline: float | None


class ExecHandle:
    """Der gemeinsame SSH-Layer (`core/ssh.py`) für Extensions; der Klartext der Zugangsdaten lebt nur im
    Aufrufrahmen."""

    def __init__(self, perm: _PermissionChecker, settings: Any) -> None:
        self._perm = perm
        self._settings = settings
        self._read_access = contextvars.ContextVar[_ReadAccess | None]("read_access", default=None)

    def _active_read_access(self, host: SdkHost) -> _ReadAccess | None:
        access = self._read_access.get()
        if access is not None and access.host_id == host.id and access.task is asyncio.current_task():
            return access
        return None

    @contextlib.contextmanager
    def read_access(
        self, host: SdkHost, *, timeout_s: float = 30.0, dedicated_connection: bool = False,
        deadline: float | None = None,
    ) -> Iterator[None]:
        """Begrenzt Leseabfragen im Hintergrund auf diesen Server und höchstens 60 Sekunden."""
        from ..core import gate

        self._perm.require("hosts.read")
        self._perm.require("hosts.execute")
        if not 0 < timeout_s <= 60:
            raise ValueError("Ein Lesekontext darf höchstens 60 Sekunden gelten.")
        with gate.authorized_ssh(
            host.id, operations=frozenset({"command"}), ext_id=self._perm.ext_id, timeout_s=timeout_s,
        ):
            if not dedicated_connection and deadline is None:
                yield
                return
            parent = self._active_read_access(host)
            if parent is not None and parent.deadline is not None:
                deadline = parent.deadline if deadline is None else min(parent.deadline, deadline)
            with contextlib.ExitStack() as cleanup:
                conn: asyncssh.SSHClientConnection | None = None

                async def connection() -> asyncssh.SSHClientConnection:
                    nonlocal conn
                    if conn is None:
                        conn = await self._connection(host, close_with=cleanup)
                    return conn

                connect = connection if dedicated_connection else (parent.connect if parent is not None else None)
                token = self._read_access.set(_ReadAccess(host.id, asyncio.current_task(), connect, deadline))
                try:
                    yield
                finally:
                    self._read_access.reset(token)

    async def _resolve(
        self, host: SdkHost, *, credential_id: str | None = None,
    ) -> tuple[ssh.ConnectionTarget, str, Any]:
        from ..models import HostCredential
        from ..services import hosts as hosts_service

        settings = self._settings
        async with session_scope() as session:
            db_host = await session.get(Host, host.id)
            if db_host is None:
                raise HostUnreachable(f"Host '{host.id}' existiert nicht (mehr).")
            credential = (
                await session.get(HostCredential, credential_id) if credential_id is not None
                else await hosts_service.default_credential(session, host.id)
            )
            if credential_id is not None and (
                credential is None or credential.host_id != host.id or credential.kind not in {"ssh_key", "ssh_password"}
            ):
                raise HostUnreachable("Der gewählte SSH-Zugang gehört nicht zu diesem Server oder existiert nicht mehr.")
            if credential is None:
                # Typisch für einen von Hand angelegten Server, der schon getaggt, aber noch ohne SSH-Zugang ist.
                raise HostUnreachable(
                    f"Für „{host.display_name or host.name}“ ist noch kein SSH-Zugang eingerichtet "
                    "(Einstellungen → Server & Zugänge)."
                )
            target = await hosts_service.resolve_connection_target(session, settings, db_host, credential)
            return target, credential.id, settings

    async def _connection(
        self, host: SdkHost, *, expected_ssh_identity: str | None = None,
        close_with: contextlib.ExitStack | None = None,
    ) -> asyncssh.SSHClientConnection:
        from ..core import gate
        from ..services import hosts as hosts_service

        target, credential_id, settings = await self._resolve(host)
        try:
            async with session_scope() as session:
                if expected_ssh_identity is not None:
                    keys = await ssh.load_known_fingerprints(session, target.host_id)
                    account = (target.username, target.port, credential_id)
                    if ssh_identity(target.address, account, keys) != expected_ssh_identity:
                        raise gate.blocked(
                            "ssh_target_changed", "Das SSH-Ziel hat sich geändert. Bitte prüfe den Zugang und versuche es erneut.",
                        )
                    target = replace(target, pinned_fingerprints=tuple(sorted(keys.items())))
                    await release_connection(session)
                conn = await ssh.get_ssh_pool().get(
                    session if close_with is None else None, target, credential_id=credential_id,
                    connect_timeout_s=settings.ssh_connect_timeout_s,
                    close_with=close_with,
                )
                # Eine angemeldete Verbindung ist der Beleg, dass der Zugang klappt (für das Abzeichen „Zugang“).
                # Geschrieben wird nur, wenn der Beleg noch fehlt, und nur für den Zugang, mit dem verbunden wurde.
                db_host = await session.get(Host, host.id)
                credential = await hosts_service.default_credential(session, host.id)
                if (
                    db_host is not None and credential is not None and credential.id == credential_id
                    and hosts_service.login_confirmed_at(db_host, credential) is None
                ):
                    hosts_service.record_login_ok(db_host, credential)
                return conn
        except (ssh.SshAuthError, ssh.HostKeyMismatch):
            # Anmeldung abgelehnt oder anderer Server-Schlüssel: der frühere Beleg gilt nicht mehr. Eigene
            # Sitzung, weil die obige beim Fehler zurückgerollt wird.
            async with session_scope() as session:
                db_host = await session.get(Host, host.id)
                if db_host is not None:
                    hosts_service.clear_login_ok(db_host)
            raise

    @asynccontextmanager
    async def ssh_session(
        self, host: SdkHost, *, credential_id: str | None = None, key_credential_id: str | None = None,
    ) -> AsyncIterator[SshSession]:
        from ..core import gate

        self._perm.require("hosts.execute")
        gate.require_execution(host.id, ext_id=self._perm.ext_id)
        target, resolved_id, settings = (
            await self._resolve(host, credential_id=credential_id) if credential_id is not None
            else await self._resolve(host)
        )
        key_target = None
        if key_credential_id is not None:
            key_target = target if key_credential_id == resolved_id else (
                await self._resolve(host, credential_id=key_credential_id)
            )[0]
            if key_target.kind != "ssh_key":
                raise ValueError("Als Ziel muss ein SSH-Schlüssel gewählt werden.")
            if (key_target.username, key_target.port) != (target.username, target.port):
                raise ValueError("SSH-Zugang und Zielschlüssel müssen denselben Benutzer und Port verwenden.")
        conn = await ssh.get_ssh_pool().get(
            None, target, credential_id=resolved_id, connect_timeout_s=settings.ssh_connect_timeout_s,
        )
        yield SshSession(
            self, conn, target, settings.ssh_connect_timeout_s, credential_id=resolved_id,
            key_target=key_target, key_credential_id=key_credential_id,
        )

    async def run(
        self, host: SdkHost, command: str, *, timeout_s: int = 60, user: str | None = None,
        log_command: str | None = None, expected_ssh_identity: str | None = None, terminal_controls: bool = False,
        before_send: Callable[[], Awaitable[None]] | None = None, dedicated_connection: bool = False,
        max_output_bytes: int | None = None,
    ) -> ExecResult:
        """Führt eine autorisierte Leseabfrage oder freigegebene Aktion aus; `log_command` maskiert die Audit-Zeile."""
        self._perm.require("hosts.execute")
        if user is not None:
            # Befehle laufen immer mit dem hinterlegten Zugang. Still als dieser statt als `user` zu laufen, könnte
            # root sein, wo der Aufrufer bewusst einen schwächeren Benutzer wollte.
            raise ValueError(
                f"ctx.exec.run: Ein eigener Benutzer ('{user}') wird nicht unterstützt, Befehle laufen mit dem "
                "hinterlegten Zugang des Servers."
            )
        return await self._run(
            host, command, timeout_s=timeout_s, log_command=log_command, stdin=None,
            expected_ssh_identity=expected_ssh_identity, terminal_controls=terminal_controls,
            before_send=before_send, dedicated_connection=dedicated_connection, max_output_bytes=max_output_bytes,
        )

    async def run_argv(
        self, host: SdkHost, argv: Sequence[str], *, stdin: str | bytes | None = None, timeout_s: int = 60,
        log_command: str | None = None, expected_ssh_identity: str | None = None,
    ) -> ExecResult:
        """Wie `run()`, aber der Kern setzt die Kommandozeile aus `argv` zusammen; `stdin` geht nie auf die
        Kommandozeile oder in die Audit-Zeile."""
        self._perm.require("hosts.execute")
        command = _join_argv(argv)
        if stdin is None or isinstance(stdin, bytes):
            data = stdin
        elif isinstance(stdin, str):
            data = stdin.encode("utf-8")
        else:
            raise TypeError(f"stdin muss str oder bytes sein, nicht {type(stdin).__name__}.")
        return await self._run(
            host, command, timeout_s=timeout_s, log_command=log_command, stdin=data,
            expected_ssh_identity=expected_ssh_identity,
        )

    async def _run(
        self, host: SdkHost, command: str, *, timeout_s: int, log_command: str | None, stdin: bytes | None,
        expected_ssh_identity: str | None = None, terminal_controls: bool = False,
        before_send: Callable[[], Awaitable[None]] | None = None, dedicated_connection: bool = False,
        max_output_bytes: int | None = None,
    ) -> ExecResult:
        from ..core import gate

        await self._reject_denied(command, log_command=log_command)
        gate.require_execution(host.id, ext_id=self._perm.ext_id)

        with contextlib.ExitStack() as cleanup:
            connection_options: dict[str, Any] = {}
            if expected_ssh_identity is not None:
                connection_options["expected_ssh_identity"] = expected_ssh_identity
            if dedicated_connection:
                connection_options["close_with"] = cleanup
            access = self._active_read_access(host)
            if access is not None and access.connect is not None and not connection_options:
                conn = await access.connect()
            else:
                conn = await self._connection(host, **connection_options)
            if before_send is not None:
                await before_send()
            started = time.monotonic()
            deadline_options = {"deadline": access.deadline} if access is not None and access.deadline is not None else {}
            limits = {"max_output_bytes": max_output_bytes} if max_output_bytes is not None else {}
            result = await ssh.run(
                conn, command, timeout_s=timeout_s, stdin=stdin, posix_shell=host.os_family != "windows",
                terminal_controls=terminal_controls, **deadline_options, **limits,
            )
        exit_code, stdout, stderr = result
        return ExecResult(
            exit_code=exit_code, stdout=stdout, stderr=stderr,
            duration_ms=int((time.monotonic() - started) * 1000),
            connection_lost=isinstance(result, ssh.DisconnectedRun),
        )

    async def _reject_denied(self, command: str, *, log_command: str | None = None) -> None:
        from ..core import deny_patterns, gate
        from ..services import audit as audit_service

        try:
            async with session_scope() as session:
                extra = await gate._extra_deny_patterns(session)
        except Exception as exc:
            raise gate.blocked(
                "deny_pattern:custom-load",
                "Die eigenen Sperrmuster konnten nicht geladen werden. Der Befehl wurde nicht gesendet.",
            ) from exc
        denied = await deny_patterns.check_command(command, extra)
        if denied is None:
            return
        rule, detail = denied
        async with session_scope() as session:
            await audit_service.log(
                session, actor_type="extension", actor_id=self._perm.ext_id,
                action="exec.denied", outcome="denied",
                reason=detail,
                detail={
                    "command": command if log_command is None else log_command,
                    "rule": rule,
                },
            )
        raise gate.blocked(rule, detail)

    def stream(self, host: SdkHost, command: str) -> Any:
        """Wie `run()` (Berechtigung und Sperrliste beim Betreten geprüft), aber mit laufender Ausgabe; beim
        Verlassen endet der Prozess."""
        self._perm.require("hosts.execute")

        @asynccontextmanager
        async def _cm():
            from ..core import gate

            await self._reject_denied(command)
            gate.require_execution(host.id, ext_id=self._perm.ext_id)
            conn = await self._connection(host)
            async with ssh.open_command_stream(conn, command, posix_shell=host.os_family != "windows") as process:

                async def _chunks():
                    while True:
                        data = await process.stdout.read(65536)
                        if not data:
                            return
                        yield data

                yield _chunks()

        return _cm()

    def stream_argv(self, host: SdkHost, argv: Sequence[str]) -> Any:
        """Wie `stream()`, die Kommandozeile setzt der Kern aus `argv` zusammen (wie `run_argv()`)."""
        self._perm.require("hosts.execute")
        return self.stream(host, _join_argv(argv))

    def open_shell(self, host: SdkHost, *, cols: int, rows: int, command: str | None = None) -> Any:
        self._perm.require("hosts.execute")

        if command is not None and not command.strip():
            raise ValueError("open_shell: leeres Kommando (ohne Kommando `command` weglassen).")

        @asynccontextmanager
        async def _cm():
            from ..core import gate

            if command is not None:
                await self._reject_denied(command)
            gate.require_execution(host.id, operation="shell", ext_id=self._perm.ext_id)
            conn = await self._connection(host)
            async with ssh.open_shell(
                conn, cols=cols, rows=rows, command=command, posix_shell=host.os_family != "windows"
            ) as process:
                yield process

        return _cm()

    def sftp(self, host: SdkHost) -> Any:
        self._perm.require("hosts.execute")

        @asynccontextmanager
        async def _cm():
            from nodvard_sdk.errors import ActionBlocked

            from ..core import gate

            read_only = False
            try:
                gate.require_execution(host.id, operation="sftp", ext_id=self._perm.ext_id)
            except ActionBlocked:
                gate.require_execution(host.id, operation="sftp_read", ext_id=self._perm.ext_id)
                read_only = True
            conn = await self._connection(host)
            sftp_client = await ssh.start_sftp(conn)
            try:
                yield _ReadOnlySftp(sftp_client) if read_only else sftp_client
            finally:
                sftp_client.exit()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(sftp_client.wait_closed(), timeout=_SFTP_CLOSE_TIMEOUT_S)

        return _cm()


class _ReadOnlySftp:
    """Begrenzt SFTP-Vorprüfungen auf Dateiinhalte, Pfade und Dateiattribute."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def realpath(self, path: str) -> Any:
        return await self._client.realpath(path)

    async def stat(self, path: str) -> Any:
        return await self._client.stat(path)

    async def lstat(self, path: str) -> Any:
        return await self._client.lstat(path)

    async def listdir(self, path: str) -> Any:
        return await self._client.listdir(path)

    def open(self, path: str, mode: str = "r") -> Any:
        from ..core import gate

        if mode not in ("r", "rb"):
            raise gate.blocked("action_gate", "Dieser SFTP-Zugriff erlaubt nur das Lesen von Dateien.")
        return self._open(path, mode)

    @async_context_manager
    async def _open(self, path: str, mode: str) -> Any:
        return _ReadOnlySftpFile(await self._client.open(path, mode))


class _ReadOnlySftpFile:
    """Gibt von einem geöffneten SFTP-Dateihandle nur lesende Methoden weiter."""

    def __init__(self, handle: Any) -> None:
        self._handle = handle

    async def __aenter__(self) -> _ReadOnlySftpFile:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def read(self, *args: Any, **kwargs: Any) -> Any:
        return await self._handle.read(*args, **kwargs)

    async def seek(self, *args: Any, **kwargs: Any) -> int:
        return await self._handle.seek(*args, **kwargs)

    async def tell(self) -> int:
        return await self._handle.tell()

    async def stat(self, *args: Any, **kwargs: Any) -> Any:
        return await self._handle.stat(*args, **kwargs)

    async def close(self) -> None:
        await self._handle.close()


async def _is_login_secret(session: Any, secret: Secret) -> bool:
    if secret.label.startswith("totp:"):
        return True
    # Auch unbestätigte oder verwaiste Einträge bleiben unberührt (wie `_refuse_login_secret` in `api/v1/secrets.py`).
    owner_of = await session.execute(select(User.id).where(User.totp_secret_id == secret.id).limit(1))
    return owner_of.first() is not None


class CallerPermissionDenied(PermissionDenied):
    def __init__(self, ext_id: str, permission: str) -> None:
        super().__init__(ext_id, permission)
        self.args = (f"Dir fehlt die Berechtigung: {permission}",)


class ProposerDenied(PermissionDenied):
    """`PermissionDenied` für `ctx.actions.propose` mit einem Vorschlagenden, den der Kern nicht zulässt."""

    def __init__(self, ext_id: str, permission: str) -> None:
        super().__init__(ext_id, permission)
        message = (
            f"Extension '{ext_id}' darf keinen Vorschlag im Namen von {permission} anlegen. Ein Mensch kommt nur aus der "
            "laufenden Anfrage (Depends(ctx.api.current_actor)), eine Erweiterung nur unter ihrer eigenen Kennung."
        )
        self.args = (message,)


class SecretsHandle:
    """Lesen nach `secrets.read:<label>`, ersetzen und löschen nur eigene Geheimnisse; Anmelde-Geheimnisse sind
    tabu (Authenticator-Austausch)."""

    def __init__(self, perm: _PermissionChecker, ext_id: str, settings: Any, *, own_ids: Sequence[str] = ()) -> None:
        self._perm = perm
        self._ext_id = ext_id
        self._settings = settings
        # Eigene tragen als `owner_ext_id` die Kennung, die Speicher-Kennung oder eine alte (`legacy_ids`).
        self._own_ids = {ext_id, *own_ids}

    async def _secret(self, session: Any, label: str, *, change: bool) -> Secret | None:
        from nodvard_sdk.errors import SecretNotOwned

        secret = (await session.execute(select(Secret).where(Secret.label == label))).scalar_one_or_none()
        if secret is None:
            return None
        if await _is_login_secret(session, secret):
            logger.warning("Erweiterung %s: Zugriff auf ein Anmelde-Geheimnis abgelehnt (%s)", self._ext_id, label)
            raise SecretNotOwned(self._ext_id, label, login_secret=True)
        if change and secret.owner_ext_id not in self._own_ids:
            logger.warning("Erweiterung %s: fremdes Geheimnis nicht geaendert (%s)", self._ext_id, label)
            raise SecretNotOwned(self._ext_id, label)
        return secret

    async def get_handle(self, label: str) -> SecretHandleRef:
        self._perm.require(f"secrets.read:{label}")
        async with session_scope() as session:
            secret = await self._secret(session, label, change=False)
            if secret is None:
                from nodvard_sdk.errors import SecretUnavailable

                raise SecretUnavailable(f"Secret '{label}' existiert nicht.")
            return vault.SecretHandle(id=secret.id, label=secret.label, kind=secret.kind)

    async def create(self, *, label: str, kind: str, value: str, description: str | None = None) -> SecretHandleRef:
        self._perm.require(f"secrets.read:{label}")
        async with session_scope() as session:
            keyring = vault.load_keyring(self._settings)
            secret = await vault.create_secret(
                session,
                keyring,
                label=label,
                kind=kind,
                plaintext=value,
                owner_ext_id=self._ext_id,
                description=description or "",
            )
            await audit_service.log(
                session, actor_type="extension", actor_id=self._ext_id, action="extension.secret_set",
                outcome="success", target_type="extension", target_id=self._ext_id,
                detail={"label": label, "replaced": False},
            )
            return vault.SecretHandle(id=secret.id, label=secret.label, kind=secret.kind)

    async def exists(self, label: str) -> bool:
        self._perm.require(f"secrets.read:{label}")
        async with session_scope() as session:
            secret = (await session.execute(select(Secret).where(Secret.label == label))).scalar_one_or_none()
            # Anmelde-Geheimnisse gibt es für Erweiterungen nicht, auch nicht als „vorhanden“.
            return secret is not None and not await _is_login_secret(session, secret)

    async def _usable(self, session: Any, handle: SecretHandleRef) -> SecretHandleRef:
        """Das gespeicherte Geheimnis zu `handle.id`, wenn diese Erweiterung es lesen darf (ein Handle kann sie selbst
        bauen); Fehler nennen nur das Label aus dem Handle."""
        from nodvard_sdk.errors import SecretNotOwned, SecretUnavailable

        secret = await session.get(Secret, handle.id)
        if secret is None:
            raise SecretUnavailable(f"Secret '{handle.label}' existiert nicht.")
        try:
            self._perm.require(f"secrets.read:{secret.label}")
        except PermissionDenied:
            raise PermissionDenied(self._ext_id, f"secrets.read:{handle.label}") from None
        if await _is_login_secret(session, secret):
            logger.warning(
                "Erweiterung %s: Zugriff auf ein Anmelde-Geheimnis abgelehnt (%s)", self._ext_id, secret.label
            )
            raise SecretNotOwned(self._ext_id, handle.label, login_secret=True)
        return vault.SecretHandle(id=secret.id, label=secret.label, kind=secret.kind)

    async def replace(self, *, label: str, value: str) -> SecretHandleRef:
        """Ersetzt den Wert in derselben Transaktion; im Protokoll steht wie über die Einstellungsseite nur das
        Label."""
        self._perm.require(f"secrets.read:{label}")
        async with session_scope() as session:
            secret = await self._secret(session, label, change=True)
            if secret is None:
                from nodvard_sdk.errors import SecretUnavailable

                raise SecretUnavailable(f"Secret '{label}' existiert nicht.")
            handle = vault.SecretHandle(id=secret.id, label=secret.label, kind=secret.kind)
            keyring = vault.load_keyring(self._settings)
            await vault.replace_secret_value(session, keyring, handle.id, value)
            await audit_service.log(
                session, actor_type="extension", actor_id=self._ext_id, action="extension.secret_set",
                outcome="success", target_type="extension", target_id=self._ext_id,
                detail={"label": label, "replaced": True},
            )
            return handle

    async def delete(self, label: str) -> bool:
        self._perm.require(f"secrets.read:{label}")
        async with session_scope() as session:
            secret = await self._secret(session, label, change=True)
            if secret is None:
                return False
            await vault.delete_secret(session, secret.id)
            await session.flush()
            await audit_service.log(
                session, actor_type="extension", actor_id=self._ext_id, action="extension.secret_removed",
                outcome="success", target_type="extension", target_id=self._ext_id, detail={"label": label},
            )
            return True


CORE_SETTINGS_FOR_EXTENSIONS = frozenset({"system.timezone", "maintenance.windows"})
"""Kern-Einstellungen, die jede Erweiterung lesen darf, alle anderen (etwa Selbstständigkeit oder Proxys) keine."""


class CoreSettingDenied(PermissionDenied):
    """`PermissionDenied` für `ctx.settings.core`: Hier hilft kein Recht im Manifest, die Meldung nennt die lesbaren."""

    def __init__(self, ext_id: str, permission: str) -> None:
        super().__init__(ext_id, permission)
        key = permission.removeprefix("settings.core:")
        allowed = ", ".join(sorted(CORE_SETTINGS_FOR_EXTENSIONS))
        self.args = (f"Extension '{ext_id}' darf die Kern-Einstellung '{key}' nicht lesen. Lesbar sind nur: {allowed}.",)


class SettingsHandle:
    def __init__(self, loaded: LoadedExtension, ext_id: str, *, store_id: str | None = None) -> None:
        self._loaded = loaded
        self._ext_id = ext_id
        # Die Registry-Zeile, in der die Einstellungen liegen (siehe `LoadedExtension.store_id`).
        self._store_id = store_id or ext_id
        # Ein set() aus dem Hook (gleicher Task oder dessen Kinder) löst ihn nicht erneut aus; unabhängige Änderungen
        # anderer Aufrufer warten, bis der laufende Hook fertig ist, und bekommen dann ihren eigenen.
        self._in_hook: contextvars.ContextVar[bool] = contextvars.ContextVar(f"settings_hook_{ext_id}", default=False)
        self._hook_lock = asyncio.Lock()

    def declare(self, schema: dict[str, Any]) -> None:
        self._loaded.settings_schema = schema

    async def check_test_limit(self, *, actor: Actor) -> None:
        from ..services import extension_test
        from ..services.auth import user_has_permission

        if not known_actors.is_known(str(getattr(actor.type, "value", actor.type)), actor.id):
            raise PermissionDenied(self._ext_id, "extensions.manage")
        async with session_scope() as session:
            user = await session.get(User, actor.id)
            if user is None or not user_has_permission(user, "extensions.manage"):
                raise PermissionDenied(self._ext_id, "extensions.manage")
        extension_test.check_rate_limit(actor.id)

    async def save_test_result(self, *, ok: bool, message: str, actor: Actor, kind: str = "ok") -> None:
        from ..services import extension_setup
        from ..services.auth import user_has_permission

        if not known_actors.is_known(str(getattr(actor.type, "value", actor.type)), actor.id):
            raise PermissionDenied(self._ext_id, "extensions.manage")
        async with session_scope() as session:
            user = await session.get(User, actor.id)
            if user is None or not user_has_permission(user, "extensions.manage"):
                raise PermissionDenied(self._ext_id, "extensions.manage")
            await extension_setup.record_test(
                session, self._ext_id, ok=ok, message=message, actor_id=actor.id,
                mode="connection", kind=kind,
            )

    async def get(self) -> dict[str, Any]:
        from ..services.extensions import get_record

        async with session_scope() as session:
            record = await get_record(session, self._store_id)
            return dict(record.settings) if record else {}

    @asynccontextmanager
    async def locked(self) -> AsyncIterator[None]:
        async with extension_settings.lock_for(self._store_id):
            yield

    async def set(self, values: dict[str, Any]) -> None:
        """Speichert die Werte ohne Schema-Validierung (`declare()`) und ruft danach `on_settings_changed`."""
        async def change(_session: AsyncSession, _current: dict[str, Any]) -> dict[str, Any]:
            return values

        await self._change(change)

    async def update(self, key: str, transform: Callable[[Any], Any]) -> None:
        """Ändert einen Schlüssel unter der gemeinsamen Einstellungssperre."""
        async def change(_session: AsyncSession, values: dict[str, Any]) -> dict[str, Any]:
            values[key] = transform(values.get(key))
            return values

        await self._change(change)

    async def update_for_host(self, key: str, host_id: str, transform: Callable[[Any, str], Any]) -> str | None:
        _PermissionChecker(self._ext_id, self._loaded.granted_permissions).require("hosts.read")
        resolved_id = None

        async def change(session: AsyncSession, values: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal resolved_id
            query = select(Host.id)
            resolved_id = await session.scalar(query.where(Host.id == host_id))
            if resolved_id is None:
                resolved_id = await session.scalar(query.join(HostMerge, HostMerge.host_id == Host.id).where(
                    HostMerge.source_id == host_id,
                ))
            if resolved_id is None:
                return None

            previous = values.get(key)
            values[key] = transform(previous, resolved_id)
            if self._store_id == "system":
                if key == "warn_metric_by_host":
                    await extension_settings.record_alarm_rule_edits(session, resolved_id, previous, values[key])
                elif key == "warn_temp_by_host":
                    await extension_settings.record_temp_limit_edit(session, resolved_id, previous, values[key])
            return values

        await self._change(change, for_host=True)
        return resolved_id

    async def _change(
        self, transform: Callable[[AsyncSession, dict[str, Any]], Awaitable[dict[str, Any] | None]],
        *, for_host: bool = False,
    ) -> None:
        from ..services.extensions import get_record

        async with extension_settings.lock_for(self._store_id):
            async with session_scope() as session:
                await extension_settings.reserve_merge_settings_write(session, self._store_id, for_host=for_host)
                record = await get_record(session, self._store_id)
                current = dict(record.settings or {}) if record else {}
                before = json.dumps(current, sort_keys=True)
                values = await transform(session, current)
                if values is None:
                    return
                if record is not None:
                    # Der JSON-Speicher wandelt auch Zahlenschlüssel in Text um.
                    stored = json.loads(json.dumps(values))
                    if json.dumps(stored, sort_keys=True) != before:
                        record.settings = values
                        flag_modified(record, "settings")
                        await session.flush()

        await self._notify_changed(values)

    async def _notify_changed(self, values: dict[str, Any]) -> None:
        hook = getattr(self._loaded.instance, "on_settings_changed", None)
        if hook is None or self._in_hook.get():
            return
        async with self._hook_lock:
            token = self._in_hook.set(True)
            try:
                # Wie beim Einschalten: Der Hook läuft nicht im Namen dessen, der speichert.
                with known_actors.known_while(()):
                    await hook(self._loaded.ctx, dict(values))
            except Exception:
                logger.exception("on_settings_changed von %s ist fehlgeschlagen", self._ext_id)
            finally:
                self._in_hook.reset(token)

    async def core(self, key: str) -> Any:
        if key not in CORE_SETTINGS_FOR_EXTENSIONS:
            raise CoreSettingDenied(self._ext_id, f"settings.core:{key}")
        async with session_scope() as session:
            result = await session.execute(
                select(Setting).where(Setting.key == key, Setting.scope == "global", Setting.user_id == "")
            )
            row = result.scalar_one_or_none()
            return row.value if row else None


class SchedulerHandle:
    """`register_job()` legt die `jobs`-Zeile an (Upsert über `ext_id` und `spec.id`) und meldet den Handler an."""

    # Anders als im SDK-Protokoll ist `register_job` hier `async`: Die DB-Zeile ist echtes I/O, und ein
    # `ensure_future` im Hintergrund verlöre Fehler und jeden festen Zeitpunkt, ab dem sich der Aufrufer auf die
    # Zeile verlassen kann. Das Protokoll ist trotzdem erfüllt, `@runtime_checkable` prüft keine Signaturen.

    def __init__(
        self, perm: _PermissionChecker, ext_id: str, runtime: ExtensionRuntime, *, store_id: str | None = None
    ) -> None:
        self._perm = perm
        self._ext_id = ext_id
        self._runtime = runtime
        # Jobs hängen an der Speicher-Kennung (`jobs.ext_id`, Handler-Bestand): Nach einer Umbenennung laufen
        # dieselben Jobzeilen samt Verlauf weiter.
        self._store_id = store_id or ext_id

    async def register_job(self, spec: JobSpec) -> None:
        from ..core.scheduler import get_scheduler_service
        from ..services import jobs as jobs_service

        self._perm.require("schedule.register")
        async with session_scope() as session:
            row = await jobs_service.upsert_job(
                session, ext_id=self._store_id, ext_job_key=spec.id, name=spec.name, kind="ext",
                schedule=spec.schedule, params=spec.params, enabled=spec.enabled,
            )
            job_id = row.id

        self._runtime.scheduler.register(
            self._store_id,
            spec.id,
            spec.handler,
            manual_permission=getattr(spec, "manual_permission", None),
            manual_permissions=tuple(getattr(spec, "manual_permissions", ())),
        )

        async with session_scope() as session:
            job = await jobs_service.get_job(session, job_id)
            await get_scheduler_service().schedule(job, spec.handler)

    def validate_schedule(self, schedule: str) -> None:
        """Dieselbe Prüfung wie beim Anmelden (`core.cron.cron_trigger`), ohne Nebenwirkung."""
        from ..core.cron import cron_trigger

        cron_trigger(schedule)

    async def trigger(self, job_id: str, **params: Any) -> str:
        """`job_id` ist `spec.id`, der Schlüssel der Extension, nicht die generierte `Job.id` (die sie nie sieht)."""
        from ..services import jobs as jobs_service
        from ..core.scheduler import get_scheduler_service

        from nodvard_sdk.errors import NodvardError

        self._perm.require("schedule.register")
        handler = self._runtime.scheduler.get(self._store_id, job_id)
        if handler is None:
            raise NodvardError(f"Job '{job_id}' ist für Extension '{self._ext_id}' nicht registriert.")

        async with session_scope() as session:
            job = await jobs_service.get_job_by_key(session, ext_id=self._store_id, ext_job_key=job_id)
        if job is None:
            raise NodvardError(f"Job '{job_id}' existiert nicht (mehr) in der DB.")

        return await get_scheduler_service().trigger_now(job, handler, params=params or None)


CORE_EVENT_NAMESPACES = frozenset({*rbac.EVENT_PREFIX_PERMISSIONS, *rbac.PUBLIC_EVENT_PREFIXES, "system"})


def _event_namespace(name: str, *, pattern: bool = False) -> str:
    suffix = r"[a-zA-Z0-9_.*?\[\]!-]+" if pattern else r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*"
    if not re.fullmatch(rf"[a-zA-Z][a-zA-Z0-9_-]*\.{suffix}", name):
        raise ValueError("Ereignisnamen brauchen einen Namensraum und einen Namen, getrennt durch einen Punkt.")
    return name.split(".", 1)[0]


class EventsHandle:
    def __init__(
        self, perm: _PermissionChecker, ext_id: str, *, own_ids: Sequence[str] = (), legacy_subscriptions: bool = False,
    ) -> None:
        self._perm = perm
        self._ext_id = ext_id
        self._own_ids = {ext_id, *own_ids}
        self._legacy_subscriptions = legacy_subscriptions
        self._subscriptions: list[tuple[str, Callable[[Event], Awaitable[None]]]] = []

    async def publish(self, event: Event) -> None:
        namespace = _event_namespace(event.name)
        if namespace in CORE_EVENT_NAMESPACES:
            raise ValueError("Dieser Ereignisnamensraum ist dem Kern vorbehalten.")
        if namespace not in self._own_ids:
            self._perm.require(f"events.publish:{event.name}")
        await get_event_bus().publish(event)

    def subscribe(self, pattern: str, handler: Callable[[Event], Awaitable[None]]) -> None:
        from ..core import gate

        if not self._legacy_subscriptions:
            namespace = None if pattern == "*" else _event_namespace(pattern, pattern=True)
            if namespace in CORE_EVENT_NAMESPACES or namespace not in self._own_ids:
                self._perm.require(f"events.subscribe:{pattern}")

        async def deliver(event: Event) -> None:
            with background_context(), gate.without_execution():
                await handler(self._visible(event))

        get_event_bus().subscribe(pattern, deliver)
        self._subscriptions.append((pattern, deliver))

    def _visible(self, event: Event) -> Event:
        """`action.executed` ohne den Payload der Aktion (etwa einen Befehl), außer für das vorschlagende Modul und
        Module, die selbst Befehle ausführen dürfen."""
        if event.name != "action.executed" or "payload" not in event.payload:
            return event
        if event.payload.get("ext_id") in self._own_ids or self._perm.allows("hosts.execute"):
            return event
        return event.model_copy(update={"payload": {k: v for k, v in event.payload.items() if k != "payload"}})

    def unsubscribe_all(self) -> None:
        """Beim Entladen, sonst feuern die Handler der alten Instanz nach dem nächsten setup() doppelt."""
        bus = get_event_bus()
        for pattern, handler in self._subscriptions:
            bus.unsubscribe(pattern, handler)
        self._subscriptions.clear()


class NotifyHandle:
    def __init__(self, perm: _PermissionChecker, ext_id: str) -> None:
        self._perm = perm
        self._ext_id = ext_id

    async def send(
        self, notification: SdkNotification, *, raise_on_failure: bool = False, retry_notification_id: str | None = None,
    ) -> NotifyResult:
        from ..services import notifications as notifications_service

        self._perm.require("notify.send")
        async with session_scope() as session:
            row, suppressed, statuses = await notifications_service._deliver_attempt(
                session,
                title=notification.title,
                body=notification.body,
                severity=notification.severity.value,
                source_ext_id=self._ext_id,
                correlation_id=notification.correlation_id,
                payload=notification.payload,
                raise_on_failure=raise_on_failure,
                retry_notification_id=retry_notification_id,
            )
        return self._result_from_statuses(row.id, suppressed, statuses)

    async def retry(
        self, notification_id: str, *, correlation_id: str | None = None, raise_on_failure: bool = False,
        body: str | None = None,
    ) -> NotifyResult | None:
        from ..models import Notification
        from ..services import notification_types
        from ..services import notifications as notifications_service
        from ..services import settings as settings_service

        self._perm.require("notify.send")
        async with session_scope() as session:
            row = await session.get(Notification, notification_id)
            if row is None or row.source_ext_id != self._ext_id:
                return None
            if correlation_id is not None and row.correlation_id != correlation_id:
                return None
            previous = await self._delivery_result(session, row.id, False)
            if previous.delivered:
                return previous
            if await notifications_service.would_suppress(session, row.payload):
                return NotifyResult(notification_id=row.id, suppressed=True, delivered=False)
            preferences = await settings_service.get_global(session, notification_types.SETTING_KEY, {})
            delivery = notifications_service.PreparedDelivery(row, False, preferences)
            if body is not None and body != row.body:
                row.body = body
                await session.commit()
            else:
                await release_connection(session)
            statuses = await notifications_service.dispatch(
                session, delivery, raise_on_failure=raise_on_failure, publish_notification=False,
            )
            return self._result_from_statuses(row.id, False, statuses)

    @staticmethod
    async def _delivery_result(session: AsyncSession, notification_id: str, suppressed: bool) -> NotifyResult:
        from ..models import NotificationDelivery

        statuses = (await session.scalars(
            select(NotificationDelivery.status).where(NotificationDelivery.notification_id == notification_id)
        )).all()
        return NotifyHandle._result_from_statuses(notification_id, suppressed, statuses)

    @staticmethod
    def _result_from_statuses(notification_id: str, suppressed: bool, statuses: Sequence[str]) -> NotifyResult:
        delivered = any(s == "sent" for s in statuses)
        # "Übersprungen" nur, wenn das der ganze Grund ist: Ist daneben ein Kanal ausgefallen, wäre
        # `skipped=True` eine Entwarnung ("liegt nur unter der Mindest-Stufe"), die den Ausfall versteckt.
        skipped = not delivered and any(s == "skipped" for s in statuses) and not any(s == "failed" for s in statuses)
        return NotifyResult(notification_id=notification_id, suppressed=suppressed, delivered=delivered, skipped=skipped)

    async def send_once_per_day(self, notification: SdkNotification, *, day: date, key: str) -> bool:
        from ..services import notifications as notifications_service

        self._perm.require("notify.send")
        async with session_scope() as session:
            return await notifications_service.deliver_once_per_day(
                session, notification, source_ext_id=self._ext_id, day=day, key=key,
            )

    async def would_suppress(self, *, host_id: str | None = None, host_ids: Sequence[str] | None = None) -> bool:
        """Nur lesen: dieselbe Prüfung wie in `send()`, ohne Verlaufseintrag."""
        from ..services import notifications as notifications_service

        self._perm.require("notify.send")
        payload: dict[str, Any] = {}
        if host_id is not None:
            payload["host_id"] = host_id
        if host_ids is not None:
            # Ob die Liste taugt, entscheidet dieselbe Prüfung wie in send().
            payload["host_ids"] = host_ids
        async with session_scope() as session:
            return await notifications_service.would_suppress(session, payload)


# Namensräume im Protokoll, die nur der Kern beschreibt, weil er sie wieder liest: `mfa.failed` und
# `auth.totp_check_failed` holen beim Start die Sperre nach falschen Zwei-Faktor-Codes zurück (ein gefälschter Eintrag
# sperrte den Owner bis zu 24 Stunden aus), `login.failed`/`login.locked` bestimmen, welche Namen das Protokoll
# verbirgt, `system.update.*` hält fest, ob ein Update-Ergebnis schon protokolliert ist, `user.*` ist die Spur der
# Kontenverwaltung. `AuditHandle.log()` lehnt sie ab.
CORE_AUDIT_PREFIXES = ("mfa.", "auth.", "login.", "system.", "user.")


class AuditHandle:
    def __init__(self, perm: _PermissionChecker, ext_id: str) -> None:
        self._perm = perm
        self._ext_id = ext_id

    async def log(
        self,
        *,
        action: str,
        outcome: str,
        target_type: str | None = None,
        target_id: str | None = None,
        reason: str | None = None,
        detail: dict[str, Any] | None = None,
        correlation_id: str | None = None,
        actor: Any | None = None,  # noqa: ANN401 - nodvard_sdk.Actor
    ) -> None:
        """Schreibt einen Eintrag; mit `actor` steht der Mensch darin, wenn der Kern ihn gerade kennt
        (`core.known_actors`), sonst nur in `detail.on_behalf_of`. Namen aus `CORE_AUDIT_PREFIXES` sind dem Kern
        vorbehalten (`ValueError`)."""
        self._perm.require("audit.write")
        # Groß-/Kleinschreibung und Leerzeichen zählen nicht: Die Abfrage des Kerns unterscheidet sie teils nicht.
        if str(action).strip().casefold().startswith(CORE_AUDIT_PREFIXES):
            raise ValueError(
                f"Die Aktion '{str(action)[:60]}' ist dem Kern vorbehalten (Namen mit "
                f"{', '.join(repr(p) for p in CORE_AUDIT_PREFIXES)} am Anfang). Eine Erweiterung schreibt "
                "Einträge unter eigenem Namen, etwa '<kennung>.<ereignis>'."
            )
        actor_type, actor_id = "extension", self._ext_id
        caller = _guest_ops_caller.get()
        if caller is not None and caller[1] == self._ext_id:
            detail = {**(detail or {}), "caller_ext_id": caller[0]}
        if actor is not None and getattr(actor, "type", None) is not None:
            claimed = (str(getattr(actor.type, "value", actor.type)), str(actor.id))
            if known_actors.is_known(*claimed):
                actor_type, actor_id = claimed
                detail = {**(detail or {}), "via": self._ext_id}
            else:
                detail = {**(detail or {}), "on_behalf_of": f"{claimed[0]}/{claimed[1]}"}
        async with session_scope() as session:
            await audit_service.log(
                session,
                actor_type=actor_type,
                actor_id=actor_id,
                action=action,
                outcome=outcome,
                target_type=target_type,
                target_id=target_id,
                reason=reason,
                detail=detail,
                correlation_id=correlation_id,
            )


class WsHandle:
    def __init__(self, ext_id: str, widgets: Callable[[], Sequence[WidgetSpec]] | None = None) -> None:
        self._ext_id = ext_id
        self._widgets = widgets

    async def broadcast(self, channel: str, payload: dict[str, Any]) -> None:
        """Sendet auf `ext.<Kennung>.<Kanal>`, auch nach einer Umbenennung nur unter der heutigen Kennung.

        Empfänger sind Konten, die eine Kachel dieses Moduls mit dem Kanal sehen dürfen; ohne Kachel nur `*`."""
        from ..core.rbac import has_all
        from ..core.ws_hub import get_ws_hub

        name = f"ext.{self._ext_id}.{channel}"
        needed = [
            list(spec.permissions)
            for spec in (self._widgets() if self._widgets else ())
            if spec.refresh.ws_channel == name
        ]

        def audience(_user_id: str, permissions: list[str]) -> bool:
            return "*" in permissions or any(has_all(permissions, required) for required in needed)

        await get_ws_hub().publish(name, payload, audience=audience)


class ConnectorsHandle:
    def __init__(self, ext_id: str, *, own_ids: Sequence[str] = ()) -> None:
        self._ext_id = ext_id
        # Instanzen liegen unter der Kennung, mit der sie angelegt wurden, nach einer Umbenennung auch unter den alten.
        self._own_ids = sorted({ext_id, *own_ids})
        self._types: dict[str, ConnectorType] = {}

    def register_type(self, connector_type: ConnectorType) -> None:
        self._types[connector_type.id] = connector_type

    async def instances(self, type_id: str | None = None) -> list[Any]:
        from ..models import ConnectorInstance

        async with session_scope() as session:
            stmt = select(ConnectorInstance).where(ConnectorInstance.ext_id.in_(self._own_ids))
            if type_id:
                stmt = stmt.where(ConnectorInstance.type_id == type_id)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_client(self, instance_id: str) -> Any:
        raise NotImplementedError(
            "ctx.connectors.get_client() braucht die $secret-Referenz-Auflösung über "
            "den Vault -- noch nicht gebaut, erster Bedarf voraussichtlich mit einer "
            "späteren KI-/Connector-Extension."
        )


class ActionsHandle:
    """`propose()` prüft die Berechtigungen der Extension (Schritte 1+2 in docs/01 §4); das Gate kennt nur Aktionen."""

    def __init__(
        self, perm: _PermissionChecker, ext_id: str, runtime: ExtensionRuntime, settings: Any,
        *, own_ids: Sequence[str] = (),
    ) -> None:
        self._perm = perm
        self._ext_id = ext_id
        self._runtime = runtime
        self._settings = settings
        # Kennungen, unter denen diese Erweiterung Aktionen vorgeschlagen hat: die heutige und nach einer Umbenennung
        # die alten; neue Aktionen tragen die heutige.
        self._own_ids = sorted({ext_id, *own_ids})

    def register(self, spec: ActionSpec) -> None:
        self._runtime.actions.register(self._ext_id, spec)

    def execution_id(self) -> str | None:
        from ..core import gate as gate_service

        return gate_service.current_execution_id()

    async def check_permissions(self, permissions: Sequence[str]) -> None:
        """Prüft die Rechte der Erweiterung und der Menschen im laufenden Aufruf."""
        await self._check_permissions(permissions, () if self.execution_id() is not None else permissions)

    async def _check_permissions(self, extension_permissions: Sequence[str], caller_permissions: Sequence[str]) -> None:
        from ..core import gate as gate_service
        from ..services.auth import user_has_permission

        for permission in extension_permissions:
            self._perm.require(permission)
        user_ids = gate_service.caller_user_ids()
        if not caller_permissions or not user_ids:
            return
        async with session_scope() as session:
            for user_id in user_ids:
                user = await session.get(User, user_id)
                for permission in caller_permissions:
                    if user is None or not user.is_active or not user_has_permission(user, permission):
                        raise CallerPermissionDenied(self._ext_id, permission)

    async def propose(self, request: ActionRequest, *, wait_s: float | None = None) -> GateDecision:
        """`wait_s` begrenzt bei Vollautonomie das Warten auf das Ergebnis; `None` wartet bis zum Ende."""
        from ..core import gate as gate_service

        self._check_proposer(request.proposed_by)
        entry = self._runtime.actions.get(request.action_type)
        spec = entry[1] if entry is not None else None
        extension_permissions = spec.permissions if spec is not None else ["hosts.execute"]
        caller_permissions = spec.caller_permissions if spec is not None else None
        await self._check_permissions(
            extension_permissions, extension_permissions if caller_permissions is None else caller_permissions,
        )
        if request.standing_approval is not None:
            # Ohne Klick nur, wenn das Manifest es ausdrücklich anmeldet; die Freigabe selbst prüft danach das Gate.
            self._perm.require(gate_service.STANDING_APPROVAL_PERMISSION)

        async with session_scope() as session:
            return await gate_service.propose(
                session,
                ext_id=self._ext_id,
                request=request,
                command_field=spec.command_field if spec is not None else None,
                fingerprint_exclude_fields=spec.fingerprint_exclude_fields if spec is not None else (),
                require_confirmation=spec.require_confirmation if spec is not None else False,
                wait_s=wait_s,
            )

    def _check_proposer(self, actor: Actor) -> None:
        """Ein Mensch schlägt nur vor, wenn der Kern ihn gerade kennt (`core.known_actors`), eine Erweiterung nur unter
        ihrer eigenen Kennung; KI und Zeitplan sind frei."""
        kind = str(getattr(actor.type, "value", actor.type))
        if (
            (kind == "user" and known_actors.is_known(kind, str(actor.id)))
            or (kind == "extension" and actor.id in self._own_ids)
            or kind in ("ai", "scheduler")
        ):
            return
        raise ProposerDenied(self._ext_id, f"{kind}/{actor.id}")

    async def check_standing_approval(self, granted_by_user_id: str, *, risk: Risk) -> str | None:
        """Ob eine Dauerfreigabe von `granted_by_user_id` heute für die Stufe `risk` gälte (`None` = ja, sonst der
        Grund), nur lesend."""
        from ..core import gate as gate_service

        self._perm.require(gate_service.STANDING_APPROVAL_PERMISSION)
        async with session_scope() as session:
            found = await gate_service.standing_approval_problem(
                session, granted_by_user_id=granted_by_user_id, risk=risk
            )
        return None if found is None else found[0]

    async def list(
        self, *, correlation_id: str | None = None, limit: int = 20, host_id: str | None = None,
        action_type: str | None = None, open_only: bool = False,
    ) -> list[Action]:
        """Die jüngsten eigenen Aktionen, mit Filtern vor der Begrenzung."""
        stmt = select(Action).where(Action.ext_id.in_(self._own_ids))
        if correlation_id is not None:
            stmt = stmt.where(Action.correlation_id == correlation_id)
        if host_id is not None:
            stmt = stmt.where(Action.host_id == host_id)
        if action_type is not None:
            stmt = stmt.where(Action.action_type == action_type)
        if open_only:
            stmt = stmt.where(
                Action.status.in_(("proposed", "approved", "executing")),
                or_(Action.status != "proposed", Action.expires_at.is_(None), Action.expires_at >= utcnow()),
            )
        stmt = stmt.order_by(Action.created_at.desc()).limit(max(1, min(limit, 200)))
        async with session_scope() as session:
            return list((await session.execute(stmt)).scalars().all())

    async def waiting_count(self) -> int:
        """Zahl der Aktionen mit Status `proposed` aller Erweiterungen (wie `GET /overview`); braucht `hosts.read`."""
        from sqlalchemy import func

        self._perm.require("hosts.read")
        async with session_scope() as session:
            stmt = select(func.count()).select_from(Action).where(Action.status == "proposed")
            return int((await session.execute(stmt)).scalar_one())

    async def proposer_labels(self, rows: list[Action]) -> dict[str, str]:
        """`{action_id: Name des Vorschlagenden}`, aufgelöst nur für Zeilen dieser Extension anhand der Datenbank."""
        # Von `rows` zählt nur die `id`: Mit einer selbstgebauten Zeile ließe sich sonst jede Nutzer-ID in einen Namen
        # umsetzen. Wer den Namen sieht, prüft der Kern hier nicht (er kennt den Aufrufer nicht): Die Route der
        # Extension muss selbst abgesichert sein.
        from sqlalchemy import select

        from ..services.actor_labels import load_actor_labels, raw_actor

        out = {row.id: raw_actor(row.proposed_by_type, row.proposed_by_id) for row in rows}
        if not out:
            return {}
        stmt = select(Action).where(Action.id.in_(list(out)), Action.ext_id.in_(self._own_ids))
        async with session_scope() as session:
            own = list((await session.execute(stmt)).scalars().all())
            labels = await load_actor_labels(session, own, viewer=None)
        out.update({row.id: labels.proposed_by(row) for row in own})
        return out

    async def may_decide(self, actor: Actor, action_id: str) -> bool:
        """Ob `actor` die eigene Aktion freigeben dürfte; dieselbe Prüfung wie die Freigabe-Route, fremde Aktionen nie."""
        from ..services.auth import user_has_permission

        if str(getattr(actor.type, "value", actor.type)) != "user":
            return False
        async with session_scope() as session:
            row = await session.get(Action, action_id)
            if row is None or row.ext_id not in self._own_ids:
                return False
            user = await session.get(User, str(actor.id))
            return user is not None and user.is_active and user_has_permission(user, f"actions.approve:{row.risk}")

    async def result(self, action_id: str) -> Action | None:
        """Nur eigene Aktionen; ein erratenes fremdes `action_id` wäre ein Informationsleck."""
        async with session_scope() as session:
            row = await session.get(Action, action_id)
            if row is None or row.ext_id not in self._own_ids:
                return None
            return row

    async def finish_interrupted(self, action_id: str, result: ActionResult) -> bool:
        """Übernimmt ein belegtes Ergebnis nur für eine eigene Aktion mit unbekanntem Ausgang."""
        from ..core import gate as gate_service

        async with session_scope() as session:
            row = await session.get(Action, action_id)
            if row is None or row.ext_id not in self._own_ids:
                return False
            moved = await gate_service.finish_interrupted(session, action_id, result)
        if moved:
            await get_event_bus().publish(Event(name="action.corrected", payload={"action_id": action_id}))
        return moved


class WebSocketRedirectRefused(ConnectionError):
    """Der Server hat beim WebSocket-Handshake mit einer Weiterleitung (3xx) geantwortet, der nie gefolgt wird."""

    readable = True

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(
            f"Der Server hat die Verbindung auf eine andere Adresse umgeleitet (HTTP {status_code}). "
            "Solchen Umleitungen folgt Nodvard Deck aus Sicherheitsgründen nicht. "
            "Prüfe die eingetragene Adresse des Servers."
        )


@functools.lru_cache(maxsize=1)
def _websocket_connect_class() -> type:
    # Die Bibliothek folgt 3xx bis zu zehnmal, prüft aber nur die Start-Adresse gegen `_require_target_allowed`: Ein
    # Server könnte so auf eine Adresse umlenken, die die Erweiterung nicht erreichen dürfte. `process_redirect()` ist
    # dafür die vorgesehene Stelle: Eine zurückgegebene Ausnahme wird statt eines zweiten Verbindungsaufbaus ausgelöst.
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus

    # Die Zielprüfung hängt an `open_tcp_connection()` (ab websockets 17); ohne sie liefe sie nie.
    if not callable(getattr(connect, "open_tcp_connection", None)):
        raise RuntimeError(
            "Diese websockets-Version erlaubt keine Prüfung der Zieladresse beim Verbinden; ctx.http.websocket bleibt aus."
        )

    class _ConnectWithoutRedirects(connect):
        def __init__(self, *args: Any, address_check: Callable[[str, int], Awaitable[list[str]]], **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._address_check = address_check

        async def open_tcp_connection(self) -> Any:
            # Verbunden wird nur mit geprüften Adressen, der Reihe nach; der Name im TLS-Handshake bleibt der aus der URL.
            loop = asyncio.get_running_loop()
            deadline = None if self.open_timeout is None else loop.time() + self.open_timeout
            addresses = await self._address_check(self.ws_uri.host, self.ws_uri.port)
            for index, address in enumerate(addresses):
                self.create_connection_kwargs["host"] = address
                budget = _attempt_budget(deadline, len(addresses) - index)
                try:
                    return await asyncio.wait_for(super().open_tcp_connection(), budget)
                except ssl.SSLError:
                    # Ein Zertifikatsfehler (auch `CertificateMismatch`) ist die Antwort, keine Frage der Adresse.
                    raise
                except (OSError, TimeoutError):
                    if index == len(addresses) - 1:
                        raise
            raise AssertionError("unerreichbar")

        def process_redirect(self, exc: Exception) -> Exception | str:
            if isinstance(exc, InvalidStatus) and 300 <= exc.response.status_code < 400:
                return WebSocketRedirectRefused(exc.response.status_code)
            return exc

    return _ConnectWithoutRedirects


def _attempt_budget(deadline: float | None, left: int) -> float | None:
    """Zeit für einen Verbindungsversuch: ein Teil des Rests, damit eine stumme Adresse die übrigen nicht aufbraucht."""
    if deadline is None:
        return None
    remaining = deadline - asyncio.get_running_loop().time()
    if left <= 1:
        return remaining
    return min(remaining, max(1.0, remaining / left))


class _CheckedBackend(httpcore.AsyncNetworkBackend):
    """Netz-Backend von httpcore, das nur mit geprüften Adressen verbindet, der Reihe nach wie beim Auflösen."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend, address_check: Callable[[str, int], Awaitable[list[str]]]) -> None:
        self._inner = inner
        self._address_check = address_check

    async def connect_tcp(
        self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        try:
            addresses = await asyncio.wait_for(self._address_check(host, port), timeout)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("Der Name ließ sich nicht rechtzeitig auflösen.") from exc
        except OSError as exc:
            raise httpcore.ConnectError(str(exc) or type(exc).__name__) from exc
        for index, address in enumerate(addresses):
            budget = _attempt_budget(deadline, len(addresses) - index)
            if budget is not None and budget <= 0:
                raise httpcore.ConnectTimeout("Zeitlimit beim Verbinden erreicht.")
            try:
                return await asyncio.wait_for(
                    self._inner.connect_tcp(
                        address, port, timeout=budget, local_address=local_address, socket_options=socket_options
                    ),
                    budget,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, TimeoutError) as exc:
                if index == len(addresses) - 1:
                    if isinstance(exc, TimeoutError):
                        raise httpcore.ConnectTimeout("Zeitlimit beim Verbinden erreicht.") from exc
                    raise
        raise AssertionError("unerreichbar")

    async def connect_unix_socket(self, path: str, timeout: float | None = None, socket_options: Any = None) -> Any:
        raise httpcore.ConnectError("ctx.http verbindet nur über TCP.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _direct_transport(
    address_check: Callable[[str, int], Awaitable[list[str]]], *, verify: bool | ssl.SSLContext = True
) -> httpx.AsyncHTTPTransport:
    # httpx liest Proxys nur, wenn der Client den Transport selbst anlegt. `trust_env=False` am Client wäre falsch: Es
    # schaltet auch `SSL_CERT_FILE`/`SSL_CERT_DIR` ab, und ein Betreiber mit eigener Zertifizierungsstelle verlöre sie.
    # Sonst gilt, was `httpx.AsyncClient()` selbst angelegt hätte; Weiterleitungen folgt der Client weiter nicht.
    transport = httpx.AsyncHTTPTransport(verify=verify)
    # httpx reicht kein eigenes Netz-Backend durch; der Pool nimmt es, und die Tests gegen echte Server bewachen das.
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        raise RuntimeError(
            "Diese httpx-Version erlaubt keine Prüfung der Zieladresse beim Verbinden; ctx.http bleibt deshalb aus."
        )
    pool._network_backend = _CheckedBackend(pool._network_backend, address_check)
    return transport


def _format_sha256(digest: bytes) -> str:
    return ":".join(f"{b:02X}" for b in digest)


def _pin_digest(value: str) -> bytes:
    return bytes.fromhex(sha256_fingerprint(value).replace(":", ""))


def _pinned_sslobject_class(expected: bytes) -> type[ssl.SSLObject]:
    # asyncio (`websockets`) und anyio (`httpx`/`httpcore`) bauen ihre TLS-Verbindung über `SSLContext.wrap_bio()`, das
    # `SSLContext.sslobject_class` nutzt (laut Python-Doku für Unterklassen gedacht). Beide rufen `do_handshake()` vor
    # dem ersten Anwendungsbyte: Passt das Zertifikat nicht, scheitert der Handshake (`CertificateMismatch`, ein
    # `ssl.SSLError`) und nichts von der Anfrage verlässt die Maschine. `write()` verweigert zusätzlich alles ohne
    # passendes Zertifikat, falls eine Schicht je ohne Handshake schriebe.

    class _PinnedSSLObject(ssl.SSLObject):
        _nodvard_pin_ok = False

        def do_handshake(self) -> None:
            super().do_handshake()
            der = self.getpeercert(binary_form=True)
            actual = hashlib.sha256(der).digest() if der else b""
            if not der or not hmac.compare_digest(actual, expected):
                raise CertificateMismatch(_format_sha256(expected), _format_sha256(actual) if der else "")
            self._nodvard_pin_ok = True

        def write(self, data: Any) -> int:
            if not self._nodvard_pin_ok:
                raise CertificateMismatch(_format_sha256(expected), "")
            return super().write(data)

    return _PinnedSSLObject


def _pinned_ssl_context(expected: bytes) -> ssl.SSLContext:
    # Ein einfacher `ssl.SSLContext` ohne Unterklasse: anyio ruft `wrap_bio()` nur für genau diese Klasse direkt auf.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.sslobject_class = _pinned_sslobject_class(expected)
    return context


def _unverified_ssl_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


_CERT_TEXT_LIMIT = 200
_CERT_MAX_NAMES = 10


def _cert_text(value: Any, limit: int = _CERT_TEXT_LIMIT) -> str | None:
    # Die Felder kommen ungeprüft vom Server: einzeilig, ohne Steuer- und Formatzeichen, gekürzt.
    if not isinstance(value, str):
        return None
    text = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in value)
    text = " ".join(text.split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _describe_certificate(der: bytes, *, trusted: bool) -> PeerCertificate:
    sha256 = _format_sha256(hashlib.sha256(der).digest())
    subject = issuer = not_after = None
    names: list[str] = []
    try:
        from cryptography import x509

        cert = x509.load_der_x509_certificate(der)
        subject = _cert_text(cert.subject.rfc4514_string())
        issuer = _cert_text(cert.issuer.rfc4514_string())
        not_after = cert.not_valid_after_utc.isoformat()
        try:
            alt = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        except x509.ExtensionNotFound:
            alt = None
        if alt is not None:
            for entry in alt:
                value = getattr(entry, "value", None)
                text = _cert_text(str(value), 100) if value is not None else None
                if text and len(names) < _CERT_MAX_NAMES:
                    names.append(text)
    except Exception:  # noqa: BLE001, S110 - nur Anzeige; ein ungewöhnliches Zertifikat bleibt beim Fingerabdruck
        pass
    return PeerCertificate(
        sha256=sha256, trusted=trusted, subject=subject, issuer=issuer, not_after=not_after, alt_names=tuple(names)
    )


async def _read_peer_certificate(
    host: str, addresses: Sequence[str], port: int, context: ssl.SSLContext, timeout_s: float
) -> bytes:
    # Nur der TLS-Handshake: Verbindung auf, Zertifikat lesen, Verbindung zu. Es geht keine Anfrage hinaus.

    async def _open() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        deadline = asyncio.get_running_loop().time() + timeout_s
        for index, address in enumerate(addresses):
            budget = _attempt_budget(deadline, len(addresses) - index)
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(
                        address, port, ssl=context, server_hostname=host, ssl_handshake_timeout=timeout_s
                    ),
                    budget,
                )
            except ssl.SSLError:
                raise
            except (OSError, TimeoutError):
                if index == len(addresses) - 1:
                    raise
        raise OSError("Keine Adresse zum Verbinden.")

    async def _handshake() -> bytes:
        _reader, writer = await _open()
        try:
            ssl_object = writer.get_extra_info("ssl_object")
            der = ssl_object.getpeercert(binary_form=True) if ssl_object is not None else None
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
        if not der:
            raise ssl.SSLError("Der Server hat kein Zertifikat gezeigt.")
        return der

    return await asyncio.wait_for(_handshake(), timeout=timeout_s)


_MAX_PINNED_CLIENTS = 8
"""So viele Clients mit gepinntem Zertifikat hält ein Handle offen (je Fingerabdruck einer); der älteste geht zu."""

HTTP_MAX_RESPONSE_BYTES = 128 * 1024 * 1024
"""Größte Antwort bei `ctx.http.get`, `post` und `request`, vor und nach dem Entpacken."""

_LIMIT_HTTP_RESPONSE = "nodvard.limit_http_response"
_HTTP_COMPRESSION = {"gzip": zlib.MAX_WBITS | 16, "deflate": zlib.MAX_WBITS}
_HTTP_DECODE_CHUNK_BYTES = 16 * 1024
_HTTP_MAX_GZIP_MEMBERS = 1024


class _HttpResponseTooLarge(httpx.ProtocolError, HttpResponseTooLarge):
    pass


def _http_response_too_large(request: httpx.Request, limit: int) -> _HttpResponseTooLarge:
    return _HttpResponseTooLarge(
        f"Die HTTP-Antwort ist zu groß (höchstens {limit} Bytes).", request=request,
    )


class _BoundedHttpDecoder:
    def __init__(self, encoding: str, request: httpx.Request, limit: int, *, wbits: int | None = None) -> None:
        self._request = request
        self._encoding = encoding
        self._decoder = zlib.decompressobj(_HTTP_COMPRESSION[encoding] if wbits is None else wbits)
        self._limit = limit
        self._remaining = limit
        self._gzip_members = 1

    def decode(self, data: bytes) -> bytes:
        try:
            return self._decode_block(data)
        except zlib.error as exc:
            raise httpx.DecodingError(str(exc), request=self._request) from exc

    def _decode_block(self, data: bytes) -> bytes:
        parts: list[bytes] = []
        remaining = memoryview(data)
        # zlib kopiert die Bytes hinter jedem gzip-Abschnitt in unused_data.
        while remaining:
            chunk: bytes | memoryview = remaining[:_HTTP_DECODE_CHUNK_BYTES]
            remaining = remaining[_HTTP_DECODE_CHUNK_BYTES:]
            while chunk:
                if self._decoder.eof:
                    if self._encoding != "gzip":
                        raise httpx.DecodingError(
                            "Unerwartete Daten nach Ende der HTTP-Komprimierung.", request=self._request,
                        )
                    if self._gzip_members >= _HTTP_MAX_GZIP_MEMBERS:
                        raise httpx.DecodingError(
                            "Die HTTP-Antwort enthält zu viele gzip-Abschnitte.", request=self._request,
                        )
                    self._gzip_members += 1
                    self._decoder = zlib.decompressobj(_HTTP_COMPRESSION["gzip"])
                decoded = self._decode_chunk(chunk)
                if decoded:
                    parts.append(decoded)
                chunk = self._decoder.unused_data
        return b"".join(parts)

    def finish(self) -> bytes:
        if not self._decoder.eof:
            raise httpx.DecodingError(
                f"Unvollständiger {self._encoding}-Abschnitt in der HTTP-Antwort.", request=self._request,
            )
        return b""

    def _decode_chunk(self, data: bytes | memoryview) -> bytes:
        # Ein zusätzliches Byte erkennt eine Überschreitung, auch wenn das Budget schon null ist.
        decoded = self._decoder.decompress(data, self._remaining + 1)
        self._remaining -= len(decoded)
        if self._remaining < 0:
            raise _http_response_too_large(self._request, self._limit)
        return decoded


class _DeflateHttpDecoder:
    def __init__(self, request: httpx.Request, limit: int) -> None:
        self._decoder: _BoundedHttpDecoder | None = None
        self._candidates = {
            _BoundedHttpDecoder("deflate", request, limit): bytearray(),
            _BoundedHttpDecoder("deflate", request, limit, wbits=-zlib.MAX_WBITS): bytearray(),
        }

    def decode(self, data: bytes) -> bytes:
        if self._decoder is not None:
            return self._decoder.decode(data)
        return self._choose(data)

    def finish(self) -> bytes:
        if self._decoder is not None:
            return self._decoder.finish()
        return self._choose(None)

    def _choose(self, data: bytes | None) -> bytes:
        # Raw-Deflate kann auch nach dem ersten Teilstück wie zlib aussehen.
        errors: list[Exception] = []
        for decoder, buffered in list(self._candidates.items()):
            try:
                buffered.extend(decoder.finish() if data is None else decoder.decode(data))
            except (httpx.DecodingError, _HttpResponseTooLarge) as exc:
                errors.append(exc)
                del self._candidates[decoder]
        if not self._candidates:
            raise errors[0]
        if data is not None and len(self._candidates) > 1:
            return b""
        # Falls beide vollständig sind, hat das standardisierte zlib-Format Vorrang.
        self._decoder, buffered = next(iter(self._candidates.items()))
        self._candidates.clear()
        return bytes(buffered)


async def _read_limited_http_response(response: httpx.Response) -> None:
    request = response.request
    limit = request.extensions.get(_LIMIT_HTTP_RESPONSE)
    if limit is None:
        return
    if response.is_stream_consumed:
        if len(response.content) > limit:
            raise _http_response_too_large(request, limit)
        return

    encodings = []
    if request.method != "HEAD" and response.status_code >= 200 and response.status_code not in (204, 205, 304):
        encodings = [
            value for entry in response.headers.get_list("content-encoding", split_commas=True)
            if (value := entry.strip().lower()) not in ("", "identity")
        ]
    # Auch ein Stapel von Decodern belegt Speicher, bevor das erste Byte entpackt ist.
    if len(encodings) > 4 or any(value not in _HTTP_COMPRESSION for value in encodings):
        raise httpx.DecodingError("Die HTTP-Antwort verwendet eine nicht unterstützte Kodierung.", request=request)
    decoders = [
        _DeflateHttpDecoder(request, limit) if value == "deflate" else _BoundedHttpDecoder(value, request, limit)
        for value in reversed(encodings)
    ]

    received = 0
    body = bytearray()
    async for chunk in response.aiter_raw():
        received += len(chunk)
        if received > limit:
            raise _http_response_too_large(request, limit)
        for decoder in decoders:
            if not chunk:
                break
            chunk = decoder.decode(chunk)
        if len(body) + len(chunk) > limit:
            raise _http_response_too_large(request, limit)
        body.extend(chunk)
    if received:
        chunk = b""
        for decoder in decoders:
            if chunk:
                chunk = decoder.decode(chunk)
            chunk += decoder.finish()
        body.extend(chunk)
    response._content = bytes(body)


class _NoCookies(http.cookiejar.DefaultCookiePolicy):
    # Cookies für eine einzelne Anfrage setzt der Aufrufer selbst.

    def set_ok(self, cookie: http.cookiejar.Cookie, request: Any) -> bool:
        return False

    def return_ok(self, cookie: http.cookiejar.Cookie, request: Any) -> bool:
        return False


class OutboundNameDenied(PermissionDenied):
    """`PermissionDenied` für einen DNS-Namen bei nur bereichsgebundenem `net.outbound`: Hier hilft das freie Recht."""

    def __init__(self, ext_id: str, ranges: tuple[str, ...], host: str | None) -> None:
        super().__init__(ext_id, "net.outbound")
        self.ranges = ranges
        self.host = host
        rights = ", ".join(f"net.outbound:{cidr}" for cidr in ranges)
        scope = "diesem Bereich" if len(ranges) == 1 else "diesen Bereichen"
        if host is None:
            text = (
                f"Die Erweiterung '{ext_id}' hat eine Adresse ohne Rechner aufgerufen; mit {rights} geht nur eine "
                f"IP-Adresse aus {scope}."
            )
        else:
            # Der Rat steht vorn, weil Transporte den Satz kürzen; Steuerzeichen im Namen kommen nicht ins Protokoll.
            target = f"'{host}'" if host.isprintable() and len(host) <= 253 else "diese Adresse"
            text = (
                f"Für {target} braucht die Erweiterung '{ext_id}' das freie Recht net.outbound: Mit {rights} geht "
                f"nur eine IP-Adresse aus {scope}."
            )
        self.args = (text,)

    def __reduce__(self) -> tuple[Any, ...]:
        return (self.__class__, (self.ext_id, self.ranges, self.host), dict(self.__dict__))


_LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(n) for n in ("127.0.0.0/8", "0.0.0.0/8", "169.254.0.0/16", "::1/128", "::/128", "fe80::/10")
)
"""Deck selbst, link-lokal und unspezifiziert: nur mit einem Eintrag `net.outbound:<cidr>` innerhalb dieser Netze."""

_IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def outbound_scope(permission: str) -> _IpNetwork | None:
    """Liefert das Netz einer auf IP-Adressen beschränkten HTTP-Freigabe."""
    base, _, scope = permission.partition(":")
    if base != "net.outbound" or not scope:
        return None
    try:
        return ipaddress.ip_network(scope, strict=False)
    except ValueError:
        return None


def is_local_scope(network: _IpNetwork) -> bool:
    return any(network.version == local.version and network.subnet_of(local) for local in _LOCAL_NETWORKS)


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


def _plain(ip: _IpAddress) -> _IpAddress:
    """IPv4 in IPv6 (mapped, kompatibel, NAT64, 6to4) als die eingebettete IPv4-Adresse; `::` und `::1` bleiben IPv6."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return ip
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip in _NAT64 or (ip in _IPV4_COMPATIBLE and int(ip) > 1):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def _kind(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "eine Adresse, die nur Deck selbst oder der eigene Netzabschnitt erreicht"
    if ip.is_loopback:
        return "eine Adresse von Deck selbst"
    if ip.is_link_local:
        return "eine Adresse, die nur im eigenen Netzabschnitt erreichbar ist"
    return "eine Platzhalter-Adresse ohne Ziel im Heimnetz"


_LOCAL_DENIED_LOG_EVERY_S = 600.0
_local_denied_logged: OrderedDict[tuple[str, str, str], float] = OrderedDict()


def _log_local_denied(ext_id: str, address: str, host: str) -> None:
    # Kacheln fragen alle paar Sekunden: je Erweiterung, Name und Adresse eine Zeile je zehn Minuten.
    key = (ext_id, address, host)
    now = time.monotonic()
    last = _local_denied_logged.get(key)
    if last is not None and now - last < _LOCAL_DENIED_LOG_EVERY_S:
        return
    _local_denied_logged[key] = now
    _local_denied_logged.move_to_end(key)
    while len(_local_denied_logged) > 256:
        _local_denied_logged.popitem(last=False)
    logger.warning(
        "Erweiterung '%s': Verbindung zu %s (%s) gesperrt. Meist steht in den Einstellungen des Moduls localhost "
        "oder eine ähnliche Adresse; braucht das Modul die Adresse wirklich, gehört net.outbound:%s ins Manifest.",
        ext_id, address, host if host.isprintable() else "?", address,
    )


_HOME_ADVICE = "Trag die Adresse des Rechners im Heimnetz ein, nicht localhost oder 127.0.0.1"


def _advice(address: str, host: str | None) -> str:
    """Rat für den Anwender je nach Art der Adresse; `host` nur, wenn der Aufruf einen Namen nannte."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return _HOME_ADVICE
    if ip.is_link_local:
        return "Gib dem Gerät eine feste Adresse im Heimnetz und trag diese ein"
    if ip.is_unspecified:
        if host is not None:
            # So beantworten DNS-Filter gesperrte Namen.
            return "Vermutlich sperrt ein DNS-Filter (etwa Pi-hole) diesen Namen, prüfe dort die Sperrliste"
        return "Trag statt der Platzhalter-Adresse die echte Adresse des Rechners ein"
    if host is not None and not _is_localhost_name(host):
        return f"{_HOME_ADVICE} oder prüfe, ob ein DNS-Filter oder ein hosts-Eintrag den Namen umlenkt"
    return _HOME_ADVICE


def _is_localhost_name(host: str) -> bool:
    name = host.lower().rstrip(".")
    return name in {"localhost", "localhost4", "localhost6", "ip6-localhost", "ip6-loopback"} or name.endswith(
        ".localhost"
    )


class OutboundLocalDenied(TargetAddressBlocked):
    """`TargetAddressBlocked` mit dem Satz für Anwender, gebaut aus Adresse und gegebenenfalls Name."""

    def __init__(self, ext_id: str, address: str, host: str | None = None) -> None:
        self.host = host
        # Der Satz landet über die Module beim Anwender; den nötigen Eintrag fürs Manifest schreibt das Protokoll.
        # Der Rat steht vorn: Die Module kürzen den Satz (oft auf 160 Zeichen).
        named = bool(host) and host != address and host.isprintable() and len(host) <= 253
        target = f"'{host}' zeigt auf {address}, also auf" if named else f"{address} ist"
        text = f"{_advice(address, host if named else None)}: {target} {_kind(address)}."
        super().__init__(ext_id, address, text)

    def __reduce__(self) -> tuple[Any, ...]:
        return (self.__class__, (self.ext_id, self.address, self.host), dict(self.__dict__))


class HttpHandle:
    """Ausgehende HTTP-Aufrufe einer Extension, geprüft gegen ihre `net.outbound`-Berechtigungen."""

    def __init__(self, perm: _PermissionChecker, granted_permissions: list[str]) -> None:
        self._perm = perm
        self._cidrs = [
            p.split(":", 1)[1] if ":" in p else None
            for p in granted_permissions
            if p == "net.outbound" or p.startswith("net.outbound:")
        ]
        # Eigener Transport ohne Proxy aus der Umgebung: Die Zielprüfung sieht nur die URL, und ein Proxy bekäme
        # `Authorization` und das Ziel, ohne dass die Erweiterung dafür freigegeben wurde.
        self._client = self._new_client()
        self._insecure_client: httpx.AsyncClient | None = None
        self._cookie_free_clients: dict[bool, httpx.AsyncClient] = {}
        self._pinned_clients: OrderedDict[bytes, httpx.AsyncClient] = OrderedDict()
        self._closing: set[asyncio.Future[Any]] = set()

    def _new_client(
        self, *, verify: bool | ssl.SSLContext = True, cookies: http.cookiejar.CookieJar | None = None,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=_direct_transport(self._checked_addresses, verify=verify),
            cookies=cookies,
            # HTTPX kann Zwischenantworten einer Anmeldung schon vor der Rückgabe lesen.
            event_hooks={"response": [_read_limited_http_response]},
        )

    def _require_target_allowed(self, url: str) -> None:
        if not self._cidrs:
            self._perm.require("net.outbound")
            return

        host = urlsplit(url).hostname
        try:
            ip = ipaddress.ip_address(host) if host else None
        except ValueError:
            ip = None

        if ip is None:
            # Einen DNS-Namen prüft nur das freie Recht: Aufgelöst und gegen den Bereich geprüft, könnte er beim
            # Verbinden schon auf eine andere Adresse zeigen.
            if None in self._cidrs:
                return
            ranges = tuple(dict.fromkeys(c for c in self._cidrs if c))
            if not ranges:
                raise PermissionDenied(self._perm.ext_id, "net.outbound")
            raise OutboundNameDenied(self._perm.ext_id, ranges, host or None)

        for cidr in self._cidrs:
            if cidr is None or ip in ipaddress.ip_network(cidr, strict=False):
                return
        raise PermissionDenied(self._perm.ext_id, f"net.outbound:{host}")

    def _local_allowed(self, ip: _IpAddress) -> bool:
        ip = _plain(ip)
        local = next((net for net in _LOCAL_NETWORKS if net.version == ip.version and ip in net), None)
        if local is None:
            return True
        for cidr in self._cidrs:
            if cidr is None:
                continue
            net = ipaddress.ip_network(cidr, strict=False)
            if net.version == ip.version and ip in net and net.subnet_of(local):  # type: ignore[arg-type]
                return True
        return False

    async def _checked_addresses(self, host: str, port: int) -> list[str]:
        """Löst `host` auf und gibt die erlaubten Adressen in der Reihenfolge des Auflösens zurück; verbunden wird
        nur mit ihnen."""
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        allowed: list[str] = []
        refused = None
        for _family, _type, _proto, _name, sockaddr in infos:
            address = str(sockaddr[0])
            ip = ipaddress.ip_address(address)
            if self._local_allowed(ip):
                if address not in allowed:
                    allowed.append(address)
            elif refused is None:
                refused = str(_plain(ip)).split("%", 1)[0]
        if allowed:
            return allowed
        refused = refused or host
        _log_local_denied(self._perm.ext_id, refused, host)
        raise OutboundLocalDenied(self._perm.ext_id, refused, host)

    def _client_for(
        self, *, insecure_tls: bool, pinned_sha256: str | None = None, url: str = "", use_cookie_jar: bool = True,
    ) -> httpx.AsyncClient:
        if pinned_sha256 is not None:
            return self._pinned_client(url, pinned_sha256, insecure_tls=insecure_tls)
        if insecure_tls:
            self._perm.require("net.outbound.insecure_tls")
        if not use_cookie_jar:
            if insecure_tls not in self._cookie_free_clients:
                self._cookie_free_clients[insecure_tls] = self._new_client(
                    verify=not insecure_tls,
                    cookies=http.cookiejar.CookieJar(policy=_NoCookies()),
                )
            return self._cookie_free_clients[insecure_tls]
        if not insecure_tls:
            return self._client
        # httpx erlaubt `verify=` nur bei der Konstruktion, daher ein zweiter, lazy angelegter Client (etwa für das
        # selbstsignierte Standardzertifikat von Proxmox). Die eigene Berechtigung macht das im Manifest sichtbar und
        # bestätigungspflichtig: `net.outbound` allein erlaubt nicht, die Zertifikatsprüfung abzuschalten.
        if self._insecure_client is None:
            self._insecure_client = self._new_client(verify=False)
        return self._insecure_client

    @staticmethod
    def _check_pin_use(url: str, *, insecure_tls: bool, schemes: tuple[str, ...]) -> None:
        if insecure_tls:
            raise ValueError(
                "pinned_sha256 und insecure_tls schliessen sich aus: mit einem gepinnten Zertifikat wird genau "
                "dieses geprueft, insecure_tls wuerde jede Pruefung abschalten."
            )
        if urlsplit(url).scheme.lower() not in schemes:
            raise ValueError("pinned_sha256 geht nur mit einer verschluesselten Adresse (https:// bzw. wss://).")

    def _pinned_client(self, url: str, pinned_sha256: str, *, insecure_tls: bool) -> httpx.AsyncClient:
        # Für Ziele mit selbstsigniertem Zertifikat, an die etwas wirklich Geheimes geht (etwa ein einmal benutztes
        # Administrator-Passwort): Der Vergleich läuft im TLS-Handshake vor dem ersten Byte der Anfrage, bei Abweichung
        # gibt es `CertificateMismatch`. Je Fingerabdruck ein eigener Client, damit keine Pool-Verbindung eines anderen
        # Fingerabdrucks wiederverwendet wird. Ohne Prüfung über Zertifizierungsstellen braucht es wie `insecure_tls` die
        # Berechtigung `net.outbound.insecure_tls`.
        self._check_pin_use(url, insecure_tls=insecure_tls, schemes=("https",))
        expected = _pin_digest(pinned_sha256)
        self._perm.require("net.outbound.insecure_tls")
        client = self._pinned_clients.get(expected)
        if client is not None:
            self._pinned_clients.move_to_end(expected)
            return client
        client = self._new_client(
            verify=_pinned_ssl_context(expected),
            cookies=http.cookiejar.CookieJar(policy=_NoCookies()),
        )
        self._pinned_clients[expected] = client
        while len(self._pinned_clients) > _MAX_PINNED_CLIENTS:
            _old_key, old = self._pinned_clients.popitem(last=False)
            closing = asyncio.ensure_future(old.aclose())
            self._closing.add(closing)
            closing.add_done_callback(self._closing.discard)
        return client

    @staticmethod
    def _refuse_redirects(kwargs: dict[str, Any]) -> None:
        # `_require_target_allowed()` sieht nur die Adresse des Aufrufs: Folgte httpx einer 3xx-Antwort, ginge die
        # nächste Anfrage samt `Authorization` an ein ungeprüftes Ziel, und ein Server könnte die Erweiterung so aus
        # ihren `net.outbound:<cidr>`-Bereichen lenken. 3xx-Antworten kommen unverändert zurück (wie bei `websocket()`).
        value = kwargs.get("follow_redirects", False)
        if value is httpx.USE_CLIENT_DEFAULT or not value:
            return
        raise ValueError(
            "ctx.http folgt keinen Weiterleitungen, follow_redirects=True ist nicht erlaubt: das Ziel einer "
            "Weiterleitung würde nie gegen die erlaubten Adressen (net.outbound) geprüft. Eine Antwort mit "
            "Status 3xx kommt unverändert zurück; die Erweiterung fragt die neue Adresse selbst ab."
        )

    async def get(self, url: str, *, insecure_tls: bool = False, pinned_sha256: str | None = None, **kwargs: Any) -> Any:
        return await self.request("GET", url, insecure_tls=insecure_tls, pinned_sha256=pinned_sha256, **kwargs)

    async def post(self, url: str, *, insecure_tls: bool = False, pinned_sha256: str | None = None, **kwargs: Any) -> Any:
        return await self.request("POST", url, insecure_tls=insecure_tls, pinned_sha256=pinned_sha256, **kwargs)

    async def request(
        self, method: str, url: str, *, insecure_tls: bool = False, pinned_sha256: str | None = None,
        use_cookie_jar: bool = True, max_response_bytes: int | None = None, **kwargs: Any,
    ) -> Any:
        self._require_target_allowed(url)
        self._refuse_redirects(kwargs)
        limit = HTTP_MAX_RESPONSE_BYTES
        if max_response_bytes is not None:
            if type(max_response_bytes) is not int or max_response_bytes <= 0:
                raise ValueError("max_response_bytes muss eine positive ganze Zahl sein.")
            limit = min(limit, max_response_bytes)
        client = self._client_for(
            insecure_tls=insecure_tls, pinned_sha256=pinned_sha256, url=url, use_cookie_jar=use_cookie_jar,
        )
        headers = httpx.Headers(kwargs.pop("headers", None))
        headers.setdefault("Accept-Encoding", ", ".join(_HTTP_COMPRESSION))
        extensions = {**(kwargs.pop("extensions", None) or {}), _LIMIT_HTTP_RESPONSE: limit}
        return await client.request(method, url, headers=headers, extensions=extensions, **kwargs)

    async def peer_certificate(self, url: str, *, timeout_s: float = 10.0) -> PeerCertificate:
        """Liest das Zertifikat des Ziels ohne Anfrage: erst streng, sonst ohne Prüfung nur zum Lesen, direkt und
        ohne Proxy."""
        self._require_target_allowed(url)
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("https", "wss"):
            raise ValueError("Ein Zertifikat gibt es nur bei verschluesselten Adressen (https:// oder wss://).")
        host = parts.hostname
        if not host:
            raise ValueError("Die Adresse nennt keinen Rechner.")
        port = parts.port or 443
        addresses = await asyncio.wait_for(self._checked_addresses(host, port), timeout_s)
        try:
            der = await _read_peer_certificate(host, addresses, port, httpx.create_ssl_context(), timeout_s)
            trusted = True
        except ssl.SSLCertVerificationError:
            der = await _read_peer_certificate(host, addresses, port, _unverified_ssl_context(), timeout_s)
            trusted = False
        return _describe_certificate(der, trusted=trusted)

    def stream(
        self, method: str, url: str, *, insecure_tls: bool = False, pinned_sha256: str | None = None,
        use_cookie_jar: bool = True, **kwargs: Any,
    ) -> contextlib.AbstractAsyncContextManager[httpx.Response]:
        """Streamt die Antwort statt sie ganz zu lesen (Wrapper um `AsyncClient.stream()`), etwa für große Dateien."""
        self._require_target_allowed(url)
        self._refuse_redirects(kwargs)
        client = self._client_for(
            insecure_tls=insecure_tls, pinned_sha256=pinned_sha256, url=url, use_cookie_jar=use_cookie_jar,
        )
        return client.stream(method, url, **kwargs)

    def websocket(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        subprotocols: list[str] | None = None,
        insecure_tls: bool = False,
        open_timeout_s: float = 10.0,
        pinned_sha256: str | None = None,
    ):  # noqa: ANN201 - AsyncContextManager[websockets ClientConnection]
        """Ausgehender WebSocket mit denselben Prüfungen wie die HTTP-Methoden (Ziel, `insecure_tls`,
        `pinned_sha256`)."""
        self._require_target_allowed(url)
        ssl_context: ssl.SSLContext | None = None
        # Gepinnt (nur `wss://`): Der TLS-Handshake scheitert mit `CertificateMismatch` vor den Kopfzeilen.
        if pinned_sha256 is not None:
            self._check_pin_use(url, insecure_tls=insecure_tls, schemes=("wss",))
            expected = _pin_digest(pinned_sha256)
            self._perm.require("net.outbound.insecure_tls")
            ssl_context = _pinned_ssl_context(expected)
        elif url.startswith("wss://"):
            if insecure_tls:
                self._perm.require("net.outbound.insecure_tls")
                ssl_context = ssl.create_default_context()
                ssl_context.check_hostname = False
                ssl_context.verify_mode = ssl.CERT_NONE
            else:
                ssl_context = ssl.create_default_context()

        # `max_size`: Ein Bildschirm-Update ist ein einzelner großer Frame, das Standardlimit (1 MiB) bräche eine
        # Konsole mit hoher Auflösung mitten in der Sitzung ab; ganz ohne Grenze könnte ein übernommener Server den
        # Speicher des ganzen Prozesses füllen (siehe `WEBSOCKET_MAX_MESSAGE_BYTES`). `compression=None`: RFB-Rahmen sind schon kodiert,
        # permessage-deflate kostet nur CPU. `proxy=None`: Seit websockets 15 nutzt `connect()` sonst `HTTP_PROXY`,
        # `WS_PROXY` und Co., und die Verbindung samt Zugangs-Header ginge an eine Stelle, die die Erweiterung nie
        # freigegeben bekam (deshalb `websockets>=15` in `backend/pyproject.toml`; ältere scheiterten mit `TypeError`).
        # Antwortet der Server beim Handshake mit 3xx, wirft `async with` `WebSocketRedirectRefused`.
        return _websocket_connect_class()(
            url,
            additional_headers=headers,
            subprotocols=subprotocols,  # type: ignore[arg-type]
            ssl=ssl_context,
            open_timeout=open_timeout_s,
            max_size=WEBSOCKET_MAX_MESSAGE_BYTES,
            compression=None,
            proxy=None,
            address_check=self._checked_addresses,
        )

    async def aclose(self) -> None:
        await self._client.aclose()
        if self._insecure_client is not None:
            await self._insecure_client.aclose()
        for client in self._cookie_free_clients.values():
            await client.aclose()
        self._cookie_free_clients.clear()
        while self._pinned_clients:
            _key, client = self._pinned_clients.popitem(last=False)
            await client.aclose()
        if self._closing:
            await asyncio.gather(*self._closing, return_exceptions=True)


WEBSOCKET_MAX_MESSAGE_BYTES = 64 * 1024 * 1024
"""Größte Nachricht einer ausgehenden WebSocket-Verbindung (`ctx.http.websocket`): ein unkomprimiertes Bild in 4K
(etwa 32 MiB) passt, eine größere beendet die Verbindung, statt den Speicher zu füllen."""


class DbHandle:
    """`ctx.db`: Sessions, in denen SQLite jede Anweisung auf die Tabellen der Extension beschränkt."""

    # Schutz vor Fehlern und eingeschleustem SQL, keine Sandbox: Extension-Code läuft im selben Prozess.

    def __init__(
        self, ext_id: str, table_prefix: str | tuple[str, ...], *, known_prefixes: set[str] | None = None,
        table_owners: dict[str, str] | None = None,
    ) -> None:
        self._ext_id = ext_id
        self._table_prefix = table_prefix
        self._known_prefixes = known_prefixes if known_prefixes is not None else set()
        self._table_owners = table_owners if table_owners is not None else {}

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        prefixes = (self._table_prefix,) if isinstance(self._table_prefix, str) else tuple(self._table_prefix)
        guard = TableGuard(
            self._ext_id, prefixes, known_prefixes=self._known_prefixes, table_owners=self._table_owners,
        )
        engine = get_engine().execution_options(**{GUARD_OPTION: guard})
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise
        finally:
            guard.open = False

    def declare_tables(self, metadata: Any) -> None:
        """Prüft die `MetaData` der Extension gegen `ext_<id>_` und wirft bei Abweichung `TablePrefixViolation`,
        was das Laden verhindert."""
        validate_table_prefix(
            self._ext_id, metadata.tables.keys(), expected_prefix=self._table_prefix,
            known_prefixes=self._known_prefixes, table_owners=self._table_owners,
        )


@dataclass
class Context:
    ext_id: str
    version: str
    data_dir: PurePosixPath
    instance_file: PurePosixPath
    api: ApiHandle
    ui: UiHandle
    connectors: ConnectorsHandle
    capabilities: CapabilitiesHandle
    actions: ActionsHandle
    hosts: HostsHandle
    exec: ExecHandle
    secrets: SecretsHandle
    settings: SettingsHandle
    scheduler: SchedulerHandle
    events: EventsHandle
    notify: NotifyHandle
    audit: AuditHandle
    ws: WsHandle
    db: DbHandle
    http: HttpHandle
    logger: Any
    _loaded: LoadedExtension
    _perm: _PermissionChecker
    _app_settings: Any
    """Die beim Laden aktiven `Settings`, nicht `config.get_settings()` (das ignorierte die des laufenden Hosts)."""

    @property
    def product_name(self) -> str:
        return edition_of(self._app_settings).product_name

    def vault_use(self, handle: SecretHandleRef):  # noqa: ANN201
        @asynccontextmanager
        async def _cm():
            keyring = vault.load_keyring(self._app_settings)
            async with session_scope() as session:
                checked = await self.secrets._usable(session, handle)
                async with vault.vault_use(
                    session, keyring, checked, actor_type="extension", actor_id=self.ext_id
                ) as value:
                    yield value

        return _cm()

    def spawn(
        self,
        coro: SpawnTarget,
        *,
        name: str,
        restart: bool = True,
        restart_delay_s: float = 5.0,
    ) -> None:
        task = SupervisedTask(
            ext_id=self.ext_id, name=name, target=coro, restart=restart, restart_delay_s=restart_delay_s
        )
        task.start()
        self._loaded.tasks.append(task)

    def notify_sync(self, title: str, body: str, severity: Severity = Severity.INFO) -> None:
        import asyncio

        asyncio.ensure_future(
            self.notify.send(SdkNotification(title=title, body=body, severity=severity))
        )


def build_context(
    runtime: ExtensionRuntime,
    loaded: LoadedExtension,
    manifest: ExtensionManifest,
    granted_permissions: list[str],
    ext_data_dir: Path,
    settings: Any,
) -> Context:
    """Einstellungen und Jobs hängen an der Speicher-Kennung `loaded.store_id`, alles andere an `manifest.id`."""
    store = loaded.store_id or manifest.id
    perm = _PermissionChecker(manifest.id, granted_permissions)
    ext_data_dir.mkdir(parents=True, exist_ok=True)
    return Context(
        ext_id=manifest.id,
        version=manifest.version,
        data_dir=PurePosixPath(str(ext_data_dir)),
        instance_file=PurePosixPath(settings.instance_file.as_posix()),
        api=ApiHandle(loaded, perm),
        ui=UiHandle(runtime, manifest.id),
        connectors=ConnectorsHandle(manifest.id, own_ids=[store, *manifest.legacy_ids]),
        capabilities=CapabilitiesHandle(runtime, manifest.id, manifest.requires, perm),
        actions=ActionsHandle(perm, manifest.id, runtime, settings, own_ids=[store, *manifest.legacy_ids]),
        hosts=HostsHandle(perm, manifest.id),
        exec=ExecHandle(perm, settings),
        secrets=SecretsHandle(perm, manifest.id, settings, own_ids=[store, *manifest.legacy_ids]),
        settings=SettingsHandle(loaded, manifest.id, store_id=store),
        scheduler=SchedulerHandle(perm, manifest.id, runtime, store_id=store),
        events=EventsHandle(
            perm,
            manifest.id,
            own_ids=[store, *manifest.legacy_ids],
            legacy_subscriptions=not any(p.partition(":")[0] == "events.subscribe" for p in manifest.permissions),
        ),
        notify=NotifyHandle(perm, manifest.id),
        audit=AuditHandle(perm, manifest.id),
        ws=WsHandle(manifest.id, lambda: [spec for ext_id, spec in runtime.ui.all_widgets() if ext_id == manifest.id]),
        db=DbHandle(
            manifest.id, manifest.table_prefixes, known_prefixes=runtime.table_prefixes,
            table_owners=runtime.table_owners,
        ),
        http=HttpHandle(perm, granted_permissions),
        logger=logging.getLogger(f"nodvard_deck.ext.{manifest.id}"),
        _loaded=loaded,
        _perm=perm,
        _app_settings=settings,
    )
