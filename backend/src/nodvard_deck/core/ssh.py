"""SSH-Schicht des Kerns: gepinnte, gepoolte asyncssh-Verbindungen für Terminal, Skripte und Remediation."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

import asyncssh
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ..db.session import release_connection, session_scope
from ..models import KnownHostKey, Setting
from . import ssh_retry
from .error_text import describe_connection_error

KEEPALIVE_INTERVAL_S = 15.0
KEEPALIVE_COUNT_MAX = 3
"""Ohne Keepalive bemerkt asyncssh einen weggefallenen Host erst nach dem TCP-Timeout (etwa 15 min), so schon nach
45–60 s."""


class SshError(Exception):
    readable = True
    """Der Text ist ein fertiger deutscher Satz für die Oberfläche (siehe `core.error_text`)."""
    key_type: str | None = None
    fingerprint: str | None = None
    """Typ und Fingerabdruck des akzeptierten Server-Schlüssels, wenn der Fehler erst danach kam (z. B. abgelehnte
    Anmeldung)."""


class SshUnreachable(SshError, OSError):
    """Server nicht erreichbar oder Verbindung abgerissen; auch ein `OSError`, damit ein bestehendes `except
    OSError` greift."""


class SshTimeout(SshUnreachable, TimeoutError):
    """Wie `SshUnreachable`, aber der Server hat gar nicht geantwortet (auch ein `TimeoutError`)."""


class SshAuthError(SshError):
    """Der Server hat die Anmeldung abgelehnt (sein Schlüssel war schon geprüft)."""


class SshAuthPaused(SshAuthError):
    pass


AUTH_DENIED = (
    "Zugang abgelehnt. Mögliche Ursachen: falscher oder fehlender Schlüssel, "
    "falsches Passwort, Zwei-Faktor-Anmeldung (2FA), Sperre durch fail2ban oder Duo."
)


class HostKeyUnknown(SshError):
    """Server-Schlüssel noch nicht bestätigt und TOFU aus: Es wurden weder Anmeldedaten gesendet noch etwas
    gespeichert."""

    def __init__(self, host_id: str, key_type: str | None, fingerprint: str | None) -> None:
        super().__init__(
            "Der Server-Schlüssel von diesem Server ist noch nicht bestätigt. "
            "Unter Einstellungen → Server & Zugänge „Verbindung prüfen“ drücken."
        )
        self.host_id = host_id
        self.key_type = key_type
        self.fingerprint = fingerprint


class HostKeyMismatch(SshError):
    """Der Server zeigt einen anderen Schlüssel als den gemerkten (möglicher Angriff oder Neuinstallation)."""

    def __init__(self, host_id: str, key_type: str | None, expected: str | None, actual: str | None) -> None:
        super().__init__(
            f"Host-Schlüssel ({key_type}) für Host '{host_id}' hat sich geändert: "
            f"erwartet {expected!r}, jetzt {actual!r}. Verbindung abgelehnt -- "
            f"möglicher Angriff oder Neuinstallation. Erst nach Prüfung in "
            f"`known_hosts` erneut zulassen."
        )
        self.host_id = host_id
        self.key_type = key_type
        self.expected = expected
        self.actual = actual


class SshTargetChanged(SshError):
    """Die Verbindungsdaten des Servers haben sich während des Aufbaus geändert: kein Ausfall, nur "bitte noch mal"."""


@dataclass(frozen=True)
class ConnectionTarget:
    """Alles, was `connect()` braucht; der Klartext lebt nur kurz (aus dem Tresor) und wird nie gespeichert."""

    host_id: str
    address: str
    port: int
    username: str
    kind: str  # "ssh_key" | "ssh_password"
    secret_value: str = field(repr=False)
    """Passwort oder privater Schlüssel im Klartext; nicht im `repr`, damit er in keinem Traceback landet."""
    generation: int | None = None
    """`SshPool.generation(host_id)` vor dem Lesen der Verbindungsdaten; hat `drop_host()` seitdem zugeschlagen,
    lehnt `get()` das Ziel ab."""
    allow_tofu: bool = True
    """`False`: ein unbekannter Server-Schlüssel wird nicht still gemerkt, die Verbindung scheitert mit
    `HostKeyUnknown`."""
    pinned_fingerprints: tuple[tuple[str, str], ...] | None = None
    """Fest geprüfte Server-Schlüssel für einen an die SSH-Kennung gebundenen Aufruf."""


class _PinningClient(asyncssh.SSHClient):
    def __init__(self, known: dict[str, str], allow_tofu: bool = True) -> None:
        self._known = known
        self._allow_tofu = allow_tofu
        self.offered_type: str | None = None
        self.offered_fingerprint: str | None = None
        self.mismatch = False
        self.unknown = False
        """Ein unbekannter Schlüssel wurde abgelehnt, weil TOFU aus ist."""

    def validate_host_public_key(self, host: str, addr: str, port: int, key: Any) -> bool:
        key_type = key.get_algorithm()
        fingerprint = key.get_fingerprint()
        self.offered_type = key_type
        self.offered_fingerprint = fingerprint

        expected = self._known.get(key_type)
        if expected is None and self._known:
            # Anderer Typ als der gemerkte ist eine Abweichung, nicht "neu": sonst könnte ein Mittelsmann das
            # Pinning umgehen, indem er nur einen anderen Typ anbietet.
            self.mismatch = True
            return False
        if expected is None:
            if not self._allow_tofu:
                # Letzter Moment vor der Anmeldung: nach `False` sieht der Server nie Benutzername, Passwort oder
                # Schlüssel.
                self.unknown = True
                return False
            return True  # TOFU für diesen Schlüsseltyp an diesem Host
        if expected != fingerprint:
            self.mismatch = True
            return False
        return True


# Lehnt jeden Server-Schlüssel ab, damit nach dem Lesen nie Zugangsdaten gesendet werden.
class _InspectClient(asyncssh.SSHClient):
    def __init__(self) -> None:
        self.key_type: str | None = None
        self.fingerprint: str | None = None

    def validate_host_public_key(self, host: str, addr: str, port: int, key: Any) -> bool:
        self.key_type = key.get_algorithm()
        self.fingerprint = key.get_fingerprint()
        return False


_RSA_SIGNATURE_ALGS = ("rsa-sha2-512", "rsa-sha2-256", "ssh-rsa")


def _preferred_host_key_algs(known: dict[str, str]) -> list[str] | None:
    # Der Server nimmt das erste Verfahren der Clientliste, das er kann, und zeigt so bei mehreren Schlüsseln den
    # gemerkten. Die übrigen bleiben erlaubt: zeigt ein Server nur einen anderen Typ, soll das als geänderter
    # Schlüssel gemeldet werden (`_PinningClient`) und nicht als unverständlicher Verschlüsselungsfehler.
    if not known:
        return None
    from asyncssh.public_key import get_default_public_key_algs, get_public_key_algs

    available = {alg.decode("ascii") for alg in get_public_key_algs()}
    preferred: list[str] = []
    for key_type in sorted(known):
        for alg in _RSA_SIGNATURE_ALGS if key_type == "ssh-rsa" else (key_type,):
            if alg in available and alg not in preferred:
                preferred.append(alg)
    rest = [alg.decode("ascii") for alg in get_default_public_key_algs()]
    return preferred + [alg for alg in rest if alg not in preferred]


def _known_summary(known: dict[str, str]) -> str | None:
    return "; ".join(f"{fp} ({key_type})" for key_type, fp in sorted(known.items())) or None


# Der Client bleibt vom Rechner abgeschottet (asyncssh 2.24): `client_keys=None` schaltet auch die Standard-Schlüssel
# aus ~/.ssh und den ssh-agent ab (`[]` lädt die Standard-Schlüssel); `config=[]` liest keine ssh_config;
# `agent_path=None` ignoriert SSH_AUTH_SOCK auch bei eigenem Schlüssel; `gss_host=None` schaltet Kerberos ab.
_ISOLATED_CLIENT: dict[str, Any] = {"config": [], "agent_path": None, "gss_host": None}


async def _known_fingerprints(session: AsyncSession, host_id: str) -> dict[str, str]:
    result = await session.execute(select(KnownHostKey).where(KnownHostKey.host_id == host_id))
    return {row.key_type: row.fingerprint for row in result.scalars().all()}


HOST_KEY_CONFIRM_REQUIRED = "ssh.host_key_confirm_required"
"""Merker je Server in `settings`: Nach „Schlüssel vergessen“ wird kein Schlüssel still gemerkt, bis er
ausdrücklich bestätigt ist."""
HOST_KEY_CONFIRM_SCOPE = "host"


async def host_key_confirm_pending(session: AsyncSession, host_id: str) -> bool:
    """Ob für `host_id` der Merker `HOST_KEY_CONFIRM_REQUIRED` liegt, immer frisch aus der Datenbank."""
    result = await session.execute(
        select(Setting.key).where(
            Setting.key == HOST_KEY_CONFIRM_REQUIRED, Setting.scope == HOST_KEY_CONFIRM_SCOPE,
            Setting.user_id == host_id,
        )
    )
    return result.first() is not None


async def _remember_fingerprint(
    session: AsyncSession, host_id: str, key_type: str, fingerprint: str
) -> None:
    session.add(KnownHostKey(host_id=host_id, key_type=key_type, fingerprint=fingerprint))
    await session.flush()


async def load_known_fingerprints(session: AsyncSession, host_id: str) -> dict[str, str]:
    """Die gemerkten Server-Schlüssel von `host_id` als `{Schlüsseltyp: Fingerabdruck}`."""
    return await _known_fingerprints(session, host_id)


async def _load_host_key_policy(
    session: AsyncSession, target: ConnectionTarget, *, tofu: bool,
) -> tuple[dict[str, str], bool]:
    if target.pinned_fingerprints is not None:
        return dict(target.pinned_fingerprints), False
    allow_tofu = tofu and target.allow_tofu
    known = await _known_fingerprints(session, target.host_id)
    if allow_tofu and not known and await host_key_confirm_pending(session, target.host_id):
        # `target` kann von kurz vor "Schlüssel vergessen" stammen. Den Merker erst nach den gemerkten Schlüsseln lesen:
        # ist der Schlüssel weg, ist der Merker (selber Commit) auch schon zu sehen.
        allow_tofu = False
    return known, allow_tofu


async def connect(
    session: AsyncSession | None, target: ConnectionTarget, *, connect_timeout_s: float = 10.0, tofu: bool = True,
    key_only: bool = False, pinned_fingerprints: dict[str, str] | None = None,
) -> asyncssh.SSHClientConnection:
    """Baut eine gepinnte Verbindung auf; ohne TOFU scheitert ein unbekannter Schlüssel vor der Anmeldung.
    Mit `session=None` liegen DB-Zugriffe außerhalb des Netzaufrufs. `pinned_fingerprints` legt die Schlüssel fest,
    überspringt den DB-Zugriff und schaltet TOFU aus."""
    if pinned_fingerprints is not None:
        known, allow_tofu = pinned_fingerprints, False
    elif session is None:
        async with session_scope() as read_session:
            known, allow_tofu = await _load_host_key_policy(read_session, target, tofu=tofu)
    else:
        known, allow_tofu = await _load_host_key_policy(session, target, tofu=tofu)
    holder: list[_PinningClient] = []

    def _client_factory() -> asyncssh.SSHClient:
        client = _PinningClient(known, allow_tofu)
        holder.append(client)
        return client

    connect_kwargs: dict[str, Any] = dict(
        host=target.address,
        port=target.port,
        username=target.username,
        # Nie `known_hosts=None`: das schaltet die Host-Key-Prüfung ganz ab, asyncssh ruft `validate_host_public_key()`
        # dann nicht auf und akzeptiert jeden Schlüssel. Das leere Tupel (server_keys, ca_keys, revoked_keys) ist
        # nicht-None, also wird für jeden Schlüssel nachgefragt und `_PinningClient` entscheidet.
        known_hosts=([], [], []),
        client_factory=_client_factory,
        connect_timeout=connect_timeout_s,
        keepalive_interval=KEEPALIVE_INTERVAL_S,
        keepalive_count_max=KEEPALIVE_COUNT_MAX,
        **_ISOLATED_CLIENT,
    )
    host_key_algs = _preferred_host_key_algs(known)
    if host_key_algs is not None:
        connect_kwargs["server_host_key_algs"] = host_key_algs
    if target.kind == "ssh_password":
        connect_kwargs["password"] = target.secret_value
        connect_kwargs["client_keys"] = None
    elif target.kind == "ssh_key":
        connect_kwargs["client_keys"] = [asyncssh.import_private_key(target.secret_value)]
    else:
        raise SshError(f"Unbekannte Credential-Art {target.kind!r} für SSH.")

    if key_only:
        if target.kind != "ssh_key":
            raise SshAuthError("Für die Gegenprobe fehlt ein SSH-Schlüssel.")
        connect_kwargs.update(preferred_auth="publickey", password_auth=False, kbdint_auth=False)

    try:
        conn = await asyncssh.connect(**connect_kwargs)
    except (OSError, asyncio.TimeoutError) as exc:
        if isinstance(exc, TimeoutError):
            from ..telemetry.codes import ErrorCode
            from ..telemetry.service import record_error

            await record_error(ErrorCode.SSH_TIMEOUT)
        # Netzfehler: nicht erreichbar, abgelehnt, Name unbekannt, Zeitlimit. Ein `TimeoutError()` hat keinen Text,
        # ohne diese Umwandlung stünde nirgends, warum es nicht geht.
        error_type = SshTimeout if isinstance(exc, TimeoutError) else SshUnreachable
        raise error_type(describe_connection_error(exc, address=target.address, port=target.port, network=True)) from exc
    except asyncssh.Error as exc:
        if holder and holder[0].mismatch:
            client = holder[0]
            raise HostKeyMismatch(
                target.host_id, client.offered_type,
                known.get(client.offered_type or "") or _known_summary(known), client.offered_fingerprint,
            ) from exc
        if holder and holder[0].unknown:
            client = holder[0]
            raise HostKeyUnknown(target.host_id, client.offered_type, client.offered_fingerprint) from exc
        error_class = SshAuthError if isinstance(exc, asyncssh.PermissionDenied) else SshError
        error = error_class(
            AUTH_DENIED if error_class is SshAuthError
            else f"Verbindung zu {target.address}:{target.port} fehlgeschlagen: {exc}"
        )
        if holder:
            # Schlüsseltausch war durch, sonst wäre `offered_*` leer oder der Schlüssel abgelehnt.
            error.key_type = holder[0].offered_type
            error.fingerprint = holder[0].offered_fingerprint
        raise error from exc

    try:
        client = holder[0]
        if client.offered_type is not None and client.offered_type not in known:
            if session is None:
                async with session_scope() as write_session:
                    if target.generation is not None and get_ssh_pool().generation(target.host_id) != target.generation:
                        raise SshTargetChanged(_TARGET_CHANGED_TEXT)
                    current, still_allowed = await _load_host_key_policy(write_session, target, tofu=tofu)
                    expected = current.get(client.offered_type)
                    if current and expected != client.offered_fingerprint:
                        raise HostKeyMismatch(
                            target.host_id, client.offered_type, expected or _known_summary(current),
                            client.offered_fingerprint,
                        )
                    if expected is None:
                        if not still_allowed:
                            raise HostKeyUnknown(target.host_id, client.offered_type, client.offered_fingerprint)
                        await _remember_fingerprint(
                            write_session, target.host_id, client.offered_type, client.offered_fingerprint or "",
                        )
            else:
                await _remember_fingerprint(
                    session, target.host_id, client.offered_type, client.offered_fingerprint or "",
                )
    except BaseException:
        conn.close()
        raise

    return conn


@dataclass(frozen=True)
class HostKeyReport:
    """Was ein Server im Schlüsseltausch gezeigt hat, verglichen mit dem Gemerkten."""

    key_type: str
    fingerprint: str
    """Wie `key.get_fingerprint()`: `SHA256:...`."""
    status: Literal["known", "new", "changed"]
    """`known`: stimmt mit dem Gemerkten dieses Typs überein; `new`: noch nichts gemerkt; `changed`: etwas anderes
    gemerkt oder anderer Typ."""
    expected: str | None = None
    """Gemerkter Fingerabdruck dieses Typs (`known`, `changed`); bei einem anderen Typ alles Gemerkte als
    `SHA256:... (typ)`; bei `new` `None`."""


async def inspect_host_key(
    address: str, port: int, known: dict[str, str], *, timeout_s: float = 10.0
) -> HostKeyReport:
    """Liest den Server-Schlüssel, ohne sich anzumelden und ohne etwas zu speichern; ein anderer Typ als der
    gemerkte gilt als `changed`."""
    holder: list[_InspectClient] = []

    def _client_factory() -> asyncssh.SSHClient:
        client = _InspectClient()
        holder.append(client)
        return client

    try:
        conn = await asyncssh.connect(
            host=address, port=port,
            client_factory=_client_factory,
            known_hosts=([], [], []),  # siehe connect(): nie `None`, sonst wird nichts geprüft
            client_keys=None, password=None,
            connect_timeout=timeout_s,
            login_timeout=timeout_s,
            **_ISOLATED_CLIENT,
            **({"server_host_key_algs": algs} if (algs := _preferred_host_key_algs(known)) else {}),
        )
    except asyncssh.HostKeyNotVerifiable:
        conn = None  # der Normalfall: abgelehnt, nachdem der Schlüssel gesehen wurde
    except (asyncssh.Error, OSError, asyncio.TimeoutError) as exc:
        if not holder or holder[0].key_type is None:
            raise SshError(f"Verbindung zu {address}:{port} fehlgeschlagen: {exc}") from exc
        conn = None
    if conn is not None:  # kann nicht passieren, der Client lehnt immer ab; sicherheitshalber zumachen
        await _close_quietly(conn)
    if not holder or holder[0].key_type is None or holder[0].fingerprint is None:
        raise SshError(f"Der Server {address}:{port} hat keinen Schlüssel gezeigt.")
    key_type, fingerprint = holder[0].key_type, holder[0].fingerprint
    expected = known.get(key_type)
    if expected is None:
        if known:  # anderer Typ als der gemerkte: Abweichung, nicht "neu" (siehe _PinningClient)
            return HostKeyReport(key_type, fingerprint, "changed", _known_summary(known))
        return HostKeyReport(key_type, fingerprint, "new", None)
    return HostKeyReport(key_type, fingerprint, "known" if expected == fingerprint else "changed", expected)


@dataclass
class _Retired:
    host_id: str
    conn: asyncssh.SSHClientConnection
    handle: asyncio.TimerHandle | None = None
    stalled: bool = False


async def _close_quietly(conn: asyncssh.SSHClientConnection) -> None:
    try:
        conn.close()
        await asyncio.wait_for(conn.wait_closed(), timeout=2.0)
    except Exception:  # noqa: BLE001, S110 - Aufräumen darf nicht scheitern
        pass


_TARGET_CHANGED_TEXT = (
    "Die Verbindungsdaten dieses Servers haben sich geändert, während die Verbindung "
    "aufgebaut wurde. Bitte erneut versuchen."
)


async def _store_retry(session: AsyncSession | None, host_id: str, state: ssh_retry.RetryState) -> None:
    """Schreibt den Fehlerstand in eigener, kurzer Transaktion. Die des Aufrufers wird vorher abgeschlossen: Sie kann
    schon schreiben (Umschlüsseln beim Lesen des Zugangs, neu gemerkter Server-Schlüssel) und hielte sonst die
    SQLite-Sperre, auf die `save()` wartet, oder danach während des nächsten SSH-Befehls. Ohne Sitzung (`None`) gibt
    es nichts abzuschließen."""
    if session is not None:
        await release_connection(session)
    await ssh_retry.save(host_id, state)


type _PoolKey = tuple[str, str] | tuple[str, str, str, int, str, tuple[tuple[str, str], ...]]
_RETIRE_GRACE_S = 900.0


class SshPool:
    """Ein Verbindungspool je (Host, Zugangsdaten); tote Verbindungen werden bei der nächsten Anfrage ersetzt."""

    def __init__(self) -> None:
        self._connections: dict[_PoolKey, asyncssh.SSHClientConnection] = {}
        self._dedicated: dict[asyncssh.SSHClientConnection, str] = {}
        # Eine Sperre je (Host, Zugangsdaten): ein nicht erreichbarer Host hält seine bis zum Connect-Timeout,
        # das darf Verbindungen zu anderen Hosts nicht aufhalten.
        self._locks: dict[_PoolKey, asyncio.Lock] = {}
        self._auth_locks: dict[str, asyncio.Lock] = {}
        # Steigt bei jedem drop_host(): ein Aufbau mit den alten Daten (alte Adresse, gelöschter Zugang) darf nicht
        # mehr im Pool landen.
        self._generation: dict[str, int] = {}
        self._retired: list[_Retired] = []

    async def get(
        self,
        session: AsyncSession | None,
        target: ConnectionTarget,
        *,
        credential_id: str,
        connect_timeout_s: float = 10.0,
        close_with: ExitStack | None = None,
    ) -> asyncssh.SSHClientConnection:
        """Mit `close_with` gehört die Verbindung allein dem Aufrufer und endet mit dessen Aufruf."""
        key: _PoolKey = (target.host_id, credential_id)
        if target.pinned_fingerprints is not None:
            # Nur Verbindungen wiederverwenden, die mit genau diesem Ziel und diesen Pins aufgebaut wurden.
            key = (*key, target.address, target.port, target.username, target.pinned_fingerprints)
        conn = self._connections.get(key) if close_with is None else None
        if conn is not None and not conn.is_closed() and not _command_opens_stalled(conn):
            return conn  # Schnellweg: lebende Verbindung, keine Sperre nötig
        # Vor dem Warten auf die Sperre festhalten: wer mit einem alten `target` wartet, darf nach einem
        # drop_host() nicht mit diesem in den Pool.
        generation = target.generation if target.generation is not None else self._generation.get(target.host_id, 0)
        # `setdefault` ohne `await` ist im Event-Loop atomar und braucht keine eigene Sperre.
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock, self._auth_locks.setdefault(target.host_id, asyncio.Lock()):
            # Erneut prüfen: ein paralleler Aufrufer kann die Verbindung inzwischen aufgebaut haben.
            conn = self._connections.get(key) if close_with is None else None
            if conn is not None and not conn.is_closed() and not _command_opens_stalled(conn):
                return conn
            if self._generation.get(target.host_id, 0) != generation:
                raise SshTargetChanged(_TARGET_CHANGED_TEXT)  # schon vor dem Aufbau veraltet
            async with session_scope() as retry_session:
                retry = await ssh_retry.load(retry_session, target.host_id)
            if retry.retry_at > time.time():
                raise SshAuthPaused(
                    f"{AUTH_DENIED} Automatische Anmeldungen pausieren. "
                    "Unter Server & Zugänge kannst du „Jetzt erneut prüfen“ wählen."
                )
            try:
                conn = await connect(session, target, connect_timeout_s=connect_timeout_s)
            except SshAuthError:
                await _store_retry(session, target.host_id, retry.failed())
                raise
            try:
                if retry.failures:
                    await _store_retry(session, target.host_id, ssh_retry.RetryState())
                if self._generation.get(target.host_id, 0) != generation:
                    raise SshTargetChanged(_TARGET_CHANGED_TEXT)
                if close_with is None:
                    old = self._connections.get(key)
                    if old is not None and not old.is_closed():
                        self._retire_connection(target.host_id, old, grace_s=_RETIRE_GRACE_S, stalled=True)
                    self._connections[key] = conn
                else:
                    close_with.callback(self._abort_dedicated, conn)
                    self._dedicated[conn] = target.host_id
            except BaseException:
                conn.close()
                raise
            return conn

    def _abort_dedicated(self, conn: asyncssh.SSHClientConnection) -> None:
        if self._dedicated.pop(conn, None) is not None:
            # Beim Abbruch kann die Bestätigung des Befehlskanals noch ausstehen.
            conn.abort()

    async def reset_auth_retry(self, host_id: str) -> None:
        async with self._auth_locks.setdefault(host_id, asyncio.Lock()):
            await ssh_retry.save(host_id, ssh_retry.RetryState())

    def generation(self, host_id: str) -> int:
        """Stand des Zählers, der bei jedem `drop_host()` steigt (siehe `ConnectionTarget.generation`)."""
        return self._generation.get(host_id, 0)

    async def drop_host(self, host_id: str) -> None:
        """Schließt alle Verbindungen zu `host_id` sofort, für alles, was Vertrauen oder Ziel ändert."""
        self._generation[host_id] = self._generation.get(host_id, 0) + 1
        conns = [self._connections.pop(k) for k in [k for k in self._connections if k[0] == host_id]]
        for conn in [conn for conn, owner in self._dedicated.items() if owner == host_id]:
            self._abort_dedicated(conn)
            conns.append(conn)
        for retired in [r for r in self._retired if r.host_id == host_id]:
            self._retire_done(retired)
            conns.append(retired.conn)
        # Die Sperren bleiben bewusst: eine gelöschte ließe einen Wartenden und einen Neuen gleichzeitig verbinden.
        await asyncio.gather(*(_close_quietly(conn) for conn in conns))

    def retire_host(self, host_id: str, grace_s: float = _RETIRE_GRACE_S) -> None:
        """Nimmt die Verbindungen zu `host_id` aus dem Pool und schließt die alten erst nach `grace_s` Sekunden
        (kein `tail -f` reißt ab)."""
        for key in [k for k in self._connections if k[0] == host_id]:
            self._retire_connection(host_id, self._connections.pop(key), grace_s=grace_s)

    def _retire_connection(
        self, host_id: str, conn: asyncssh.SSHClientConnection, *, grace_s: float, stalled: bool = False,
    ) -> None:
        if stalled:
            # Pro Server bleibt nur eine wegen hängender Kanalöffnungen abgelöste Verbindung offen.
            previous = next((r for r in self._retired if r.host_id == host_id and r.stalled), None)
            if previous is not None:
                self._expire(previous)
        retired = _Retired(host_id, conn, stalled=stalled)
        retired.handle = asyncio.get_running_loop().call_later(grace_s, self._expire, retired)
        self._retired.append(retired)

    def _retire_done(self, retired: _Retired) -> None:
        if retired.handle is not None:
            retired.handle.cancel()
        if retired in self._retired:
            self._retired.remove(retired)

    def _expire(self, retired: _Retired) -> None:
        self._retire_done(retired)
        retired.conn.close()

    async def close_all(self) -> None:
        conns = list(self._connections.values())
        self._connections.clear()
        for conn in list(self._dedicated):
            self._abort_dedicated(conn)
            conns.append(conn)
        for retired in list(self._retired):
            self._retire_done(retired)
            conns.append(retired.conn)
        for conn in conns:
            conn.close()
        for conn in conns:
            try:
                await conn.wait_closed()
            except Exception:  # noqa: BLE001 - Aufräumen darf nicht scheitern
                pass


_pool: SshPool | None = None


def get_ssh_pool() -> SshPool:
    global _pool
    if _pool is None:
        _pool = SshPool()
    return _pool


async def reset_ssh_pool() -> None:
    """Nur für Tests und Shutdown: schließt alle Pool-Verbindungen; der nächste `get_ssh_pool()` baut einen neuen Pool."""
    global _pool
    if _pool is not None:
        await _pool.close_all()
    _pool = None


INLINE_COMMAND_MAX = 8000
"""Längere Befehle gehen über die Standardeingabe: Dropbear bricht bei mehr als 9000 Byte Befehlstext die ganze
Verbindung ab, samt aller Kanäle darauf."""


class CommandTooLong(SshError):
    """Ein Befehl hätte über `INLINE_COMMAND_MAX` Byte auf die Befehlszeile gemusst und wurde nicht gesendet."""

    def __init__(self, size: int) -> None:
        super().__init__(
            f"Der Befehl ist mit {size} Byte zu lang für eine SSH-Befehlszeile (höchstens {INLINE_COMMAND_MAX}), "
            "deshalb wurde er nicht gesendet. Kleine SSH-Server wie Dropbear würden sonst die Verbindung trennen."
        )
        self.size = size


def check_command_line(command: str, *, posix_shell: bool = True) -> None:
    """Wirft `CommandTooLong`, wenn `command` für einen POSIX-Server zu lang für die Befehlszeile ist."""
    size = len(command.encode("utf-8"))
    if posix_shell and size > INLINE_COMMAND_MAX:
        raise CommandTooLong(size)


STDIN_INCOMPLETE = "Nodvard Deck: Befehl kam nicht vollständig an."
"""Feste stderr-Zeile (mit Exit `STDIN_INCOMPLETE_EXIT`), wenn ein Befehl über die Standardeingabe nicht ganz ankam;
ausgeführt wurde dann nichts."""
STDIN_INCOMPLETE_EXIT = 125


def end_mark() -> str:
    """Zufällige Marke um einen Befehl auf der Standardeingabe, damit eine unvollständige Übertragung auffällt."""
    return "@@nodvard-ende-" + secrets.token_hex(16)


def stdin_command(command: str) -> tuple[str, bytes]:
    """Kurzer, fester Befehlstext und Eingabe, mit denen eine POSIX-Login-Shell `command` ganz einliest, auf
    Vollständigkeit prüft und selbst ausführt."""
    # Als Befehlszeile lehnt der Server NUL ab, `$(cat)` ließe es still fallen: Aus `rm\0 -rf` würde ein Befehl, den
    # die Sperrliste so nie gesehen hat.
    if "\x00" in command:
        raise ValueError("Ein Befehl darf kein NUL-Zeichen enthalten.")
    # `eval` statt `sh -s`: Ein Befehl, der stdin liest, äße sonst den Rest des Skripts; so bekommt er sofort EOF und
    # läuft in derselben Shell wie eine Befehlszeile. Die Marke auch vorn zeigt, ob vorher schon etwas (etwa eine
    # ~/.bashrc) von der Standardeingabe gelesen hat.
    end = end_mark()
    text = (
        f"__nd=$(cat) || __nd=; case $__nd in {end}*{end}) ;; "
        f"*) echo '{STDIN_INCOMPLETE}' >&2; exit {STDIN_INCOMPLETE_EXIT};; esac; "
        f'exec </dev/null; __nd=${{__nd#{end}}}; eval "unset __nd; ${{__nd%{end}}}"'
    )
    return text, f"{end}{command}{end}".encode()


class DisconnectedRun(tuple[int, str, str]):
    """Teilausgabe eines Befehls, dessen SSH-Verbindung vor der Rückmeldung geschlossen wurde."""

    __slots__ = ()


class CommandTimeout(TimeoutError):
    def __init__(self, stdout: str, stderr: str) -> None:
        super().__init__()
        self.partial_output = stdout, stderr


_MAX_PENDING_COMMAND_OPENS = 16
_pending_command_opens: dict[int, dict[asyncio.Task, bool]] = {}


def _command_opens_stalled(conn: asyncssh.SSHClientConnection) -> bool:
    pending = _pending_command_opens.get(id(conn))
    return pending is not None and len(pending) >= _MAX_PENDING_COMMAND_OPENS and all(
        abandoned and not task.done() for task, abandoned in pending.items()
    )


class _AbortedCommand(asyncssh.SSHClientProcess[bytes]):
    def __init__(self, error: asyncio.CancelledError | TimeoutError) -> None:
        super().__init__()
        self._error = error

    def connection_made(self, channel: asyncssh.SSHClientChannel[bytes]) -> None:
        super().connection_made(channel)
        channel.abort()
        raise self._error


def _decode_command_output(output: bytes | str | None, *, terminal_controls: bool) -> str:
    if not isinstance(output, bytes):
        return output or ""
    if not terminal_controls:
        return output.decode("utf-8", "replace")
    try:
        return output.decode("utf-8")
    except UnicodeDecodeError:
        # DCS, CSI, OSC und ST können als einzelne C1-Bytes ankommen. Gültiges UTF-8 hat Vorrang.
        text = output.decode("utf-8", "surrogateescape")
        text = text.translate({0xDC90: 0x90, 0xDC9B: 0x9B, 0xDC9C: 0x9C, 0xDC9D: 0x9D})
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


async def _run_limited(
    process: asyncssh.SSHClientProcess[bytes], max_output_bytes: int,
) -> tuple[int | None, bytes, bytes]:
    remaining = max_output_bytes

    async def read(stream: asyncssh.SSHReader[bytes]) -> bytes:
        nonlocal remaining
        output = bytearray()
        while chunk := await stream.read(max(1, min(65536, remaining + 1))):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError(f"SSH-Ausgabe überschreitet {max_output_bytes} Byte.")
            output.extend(chunk)
        return bytes(output)

    readers = [asyncio.create_task(read(stream)) for stream in (process.stdout, process.stderr)]
    try:
        stdout, stderr = await asyncio.gather(*readers)
        await process.wait_closed()
        return process.exit_status, stdout, stderr
    finally:
        process.close()
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


async def run(
    conn: asyncssh.SSHClientConnection, command: str, *, timeout_s: float | None = 60.0, stdin: bytes | None = None,
    posix_shell: bool = True, terminal_controls: bool = False, deadline: float | None = None,
    max_output_bytes: int | None = None,
) -> tuple[int, str, str]:
    """Führt ein lesendes Kommando ohne Nebenwirkung aus und liefert `(exit_code, stdout, stderr)`, nach `stdin` folgt
    EOF; über `INLINE_COMMAND_MAX` Byte geht es bei `posix_shell` über die Standardeingabe, mit eigener Eingabe gibt es
    dann `CommandTooLong`."""
    size = len(command.encode("utf-8"))
    if posix_shell and size > INLINE_COMMAND_MAX:
        if stdin:
            # Die Eingabe gehört dem Befehl, er müsste also auf die Befehlszeile.
            raise CommandTooLong(size)
        command, stdin = stdin_command(command)
    if max_output_bytes is not None and max_output_bytes < 0:
        raise ValueError("Die Obergrenze für die SSH-Ausgabe darf nicht negativ sein.")
    loop = asyncio.get_running_loop()
    now = loop.time()
    if timeout_s is not None:
        command_deadline = now + timeout_s
        deadline = command_deadline if deadline is None else min(deadline, command_deadline)
    if deadline is not None and now >= deadline:
        raise TimeoutError

    pending = _pending_command_opens.get(id(conn))
    if pending is not None and len(pending) >= _MAX_PENDING_COMMAND_OPENS:
        raise SshTimeout("Zu viele SSH-Kanäle warten auf Bestätigung. Bitte später erneut versuchen.")

    caller = asyncio.current_task()
    cancel_count = caller.cancelling() if caller is not None else 0
    # `encoding=None`: bei abweichenden Standard-Kodierungen von Client und Server wirft der Server einen unbehandelten
    # `TypeError`, und die ganze Verbindung fällt mit "Connection lost", nicht nur der Kanal. Rohe Bytes und
    # explizites Dekodieren sind robuster als auf übereinstimmende Kodierungen fremder Server zu bauen.
    process: asyncssh.SSHClientProcess[bytes] | None = None
    abandoned = False

    def make_process() -> asyncssh.SSHClientProcess[bytes]:
        # AsyncSSH ruft die Factory zwischen Kanalbestätigung und Befehlsversand auf.
        nonlocal process
        if abandoned or (caller is not None and caller.cancelling() > cancel_count):
            return _AbortedCommand(asyncio.CancelledError())
        if deadline is not None and loop.time() >= deadline:
            return _AbortedCommand(TimeoutError())
        process = asyncssh.SSHClientProcess()
        return process

    def finish_opening(task: asyncio.Task) -> None:
        del pending[task]
        if not pending:
            del _pending_command_opens[id(conn)]
        if not task.cancelled():
            task.exception()

    # Auch ein abgebrochener Aufruf belegt den Platz bis zum Ende des Kanalaufbaus.
    opening = asyncio.create_task(conn.create_session(make_process, command, encoding=None, env={"TERM": "dumb"}))
    pending = _pending_command_opens.setdefault(id(conn), {})
    pending[opening] = False
    opening.add_done_callback(finish_opening)
    try:
        async with asyncio.timeout_at(deadline):
            channel, running = await asyncio.shield(opening)
            if stdin is not None:
                if stdin:
                    channel.write(stdin)
                channel.write_eof()
            if max_output_bytes is None:
                result = await running.wait()
                status, stdout, stderr = result.exit_status, result.stdout, result.stderr
            else:
                status, stdout, stderr = await _run_limited(running, max_output_bytes)
    except (TimeoutError, asyncio.CancelledError) as exc:
        if process is None:
            # Erst nach der Bestätigung steht die Kanalnummer des Servers für den Abbruch fest.
            abandoned = True
            if not opening.done():
                pending[opening] = True
        else:
            opening.cancel()
            process.channel.abort()
            if isinstance(exc, TimeoutError) and max_output_bytes is None:
                stdout, stderr = process.collect_output()
                if stdout or stderr:
                    raise CommandTimeout(
                        _decode_command_output(stdout, terminal_controls=terminal_controls),
                        _decode_command_output(stderr, terminal_controls=terminal_controls),
                    ) from exc
        raise
    except asyncssh.ChannelOpenError as exc:
        # AsyncSSH meldet auch einen Verbindungsabbruch beim Kanalaufbau als ChannelOpenError.
        if conn.is_closed():
            raise asyncssh.ConnectionLost(exc.reason, exc.lang) from exc
        raise
    output = (
        status if status is not None else -1,
        _decode_command_output(stdout, terminal_controls=terminal_controls),
        _decode_command_output(stderr, terminal_controls=terminal_controls),
    )
    # AsyncSSH meldet ein Exit-Signal als Status -1 und einen Kanal ohne Status als None.
    if status is None and conn.is_closed():
        return DisconnectedRun(output)
    return output


@asynccontextmanager
async def open_shell(
    conn: asyncssh.SSHClientConnection, *, cols: int = 80, rows: int = 24, term_type: str = "xterm",
    command: str | None = None, posix_shell: bool = True,
) -> AsyncIterator[asyncssh.SSHClientProcess]:
    """Interaktive PTY-Sitzung für das Web-Terminal; mit `command` läuft statt der Login-Shell genau dieses Kommando
    (bei `posix_shell` höchstens `INLINE_COMMAND_MAX` Byte, sonst `CommandTooLong`)."""
    # Mit Terminal-Modus geht kein Befehl über die Standardeingabe: Das Terminal schriebe ihn zurück und kürzte lange
    # Zeilen.
    if command is not None:
        check_command_line(command, posix_shell=posix_shell)
    # Ohne Positionsargument startet asyncssh die Login-Shell.
    args = (command,) if command is not None else ()
    process = await conn.create_process(*args, term_type=term_type, term_size=(cols, rows), encoding=None)
    try:
        yield process
    finally:
        process.close()


@asynccontextmanager
async def open_command_stream(
    conn: asyncssh.SSHClientConnection, command: str, *, posix_shell: bool = True
) -> AsyncIterator[asyncssh.SSHClientProcess]:
    """Ein Kommando mit laufend gelesener Ausgabe (etwa `tail -f`), bei `posix_shell` höchstens `INLINE_COMMAND_MAX`
    Byte wie bei `open_shell`; `run()` kehrt bei einem endlosen Strom nie zurück."""
    check_command_line(command, posix_shell=posix_shell)
    # Bewusst mit PTY: ohne bekommt ein entferntes `... -f` beim Schließen des Kanals kein Signal und läuft weiter, bis
    # es das nächste Mal schreibt. Mit PTY hängt sshd die Sitzung auf und der Prozess bekommt SIGHUP. Nebenwirkung:
    # stdout und stderr kommen gemischt, Zeilenenden `\r\n`; der Aufrufer normalisiert sie.
    process = await conn.create_process(command, term_type="dumb", term_size=(250, 50), encoding=None)
    try:
        yield process
    finally:
        process.close()


async def start_sftp(conn: asyncssh.SSHClientConnection) -> asyncssh.SFTPClient:
    """Grundlage für `FileSource` (SFTP)."""
    return await conn.start_sftp_client()


_DROP_INFO_KEY = "nodvard_deck_drop_hosts"
_drop_tasks: set[asyncio.Task[None]] = set()


def drop_host_after_commit(session: AsyncSession, host_id: str) -> None:
    """Nimmt `host_id` nach dem Commit nochmals aus dem Pool, weil ein paralleler Leser bis dahin noch alte Daten
    sieht und neu poolen würde."""
    session.sync_session.info.setdefault(_DROP_INFO_KEY, set()).add(host_id)


def _after_commit(session: Session) -> None:
    host_ids = session.info.pop(_DROP_INFO_KEY, None)
    if not host_ids:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # kein Event-Loop (z. B. synchroner Aufrufer): nichts zu tun
        return
    pool = get_ssh_pool()
    for host_id in host_ids:
        task = loop.create_task(pool.drop_host(host_id))
        _drop_tasks.add(task)
        task.add_done_callback(_drop_tasks.discard)


def _after_rollback(session: Session) -> None:
    session.info.pop(_DROP_INFO_KEY, None)


event.listen(Session, "after_commit", _after_commit)
event.listen(Session, "after_rollback", _after_rollback)
