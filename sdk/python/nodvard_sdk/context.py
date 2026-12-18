"""Der ExtensionContext, das einzige Objekt, das eine Extension vom Kern bekommt (hier nur das Protokoll).

Jeder Handle ist permission-geprüft und auditiert. Nicht verfügbar: Kern-Tabellen, asyncio-Loop, andere Extensions.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from contextvars import ContextVar
from datetime import date
from pathlib import PurePosixPath
from typing import Any, AsyncContextManager, ContextManager, Protocol, runtime_checkable

from .actions import ActionRequest, ActionResult, ActionSpec, GateDecision
from .types import (
    Actor,
    ConnectorHealth,
    DiscoveredHost,
    Event,
    ExecResult,
    Host,
    HostStatus,
    Notification,
    NotifyResult,
    PeerCertificate,
    Risk,
    Severity,
)
from .widgets import HostRequirementSpec, HostToolSpec, PageSpec, WidgetSpec

# ---------------------------------------------------------------------------
# Teil-Handles
# ---------------------------------------------------------------------------


class ApiHandle(Protocol):
    current_actor: Any
    """FastAPI-Dependency `Depends(ctx.api.current_actor)`: `Actor.user(...)` des Angemeldeten für `proposed_by` und das
    Audit-Log, gültig nur in dieser Anfrage und in daraus mit `asyncio.create_task` gestarteten Tasks (alle Ausnahmen in
    docs/02 §3, „Wer vorschlägt“)."""

    secret_change_confirmation: Any
    """FastAPI-Dependency `Depends(ctx.api.secret_change_confirmation)`: eine Funktion
    `await confirm(password, code, detail)`, die vor dem Ersetzen oder Löschen hinterlegter Zugangsdaten Passwort und
    gegebenenfalls Zwei-Faktor-Code des Angemeldeten prüft wie der Tresor. `None` heißt bestätigt, sonst kommt die
    fertige Antwort zurück (ohne Passwort 403 `confirm_required` mit `detail`). Ältere Kerne haben sie nicht."""

    def require_permission(self, permission: str) -> Any:
        """FastAPI-Dependency für ein persönliches Recht; ohne Anmeldung 401, ohne Recht 403."""

    def access_watch(self, permission: str) -> Any:
        """FastAPI-Dependency für Antworten, die lange offen bleiben (Live-Log): prüft das Recht wie
        `require_permission` und liefert ein Objekt, dessen `await ended_reason()` `None` ergibt, solange Konto, Recht
        und Anmeldung noch gelten, sonst den Grund als Satz."""

    # Ohne `permission` verlangt der Kern nur eine gültige Anmeldung (401 ohne Token), keine bestimmte Berechtigung.
    # Routen, die Daten zeigen oder etwas ändern, setzen deshalb `permission=` oder prüfen selbst.
    #
    # `public=True` ist die Ausnahme für Routen, die bewusst jeder erreichen soll (z. B. ein Webhook): Der Kern prüft
    # dann nichts. Es braucht die Manifest-Berechtigung `api.public` (sonst `PermissionDenied`), und der Host schreibt
    # die öffentlichen Präfixe beim Einschalten ins Protokoll. Zusammen mit `permission` ist es ein Fehler
    # (`InvalidRegistration`).
    #
    # Die Anmeldeprüfung greift nur bei normalen FastAPI-Routen (`@router.get` usw.). WebSocket-Routen,
    # `router.add_route()` und `router.mount()` (z. B. StaticFiles) lehnt der Kern ohne `public=True` mit
    # `InvalidRegistration` ab; mit `public=True` muss die Erweiterung sie selbst absichern (z. B. mit einem
    # Einmal-Ticket wie das Terminal).
    #
    # Der Host prüft die Router nach `setup()` und `on_start()`. Was später zur Laufzeit an einen montierten Router
    # kommt (etwa aus einem Hintergrundtask), sieht er nicht: Solche Routen sichern sich selbst ab.
    # `ssh_preflight=True` erlaubt lesende SSH-Vorprüfungen auch vor POST-Aktionen; verlangt `hosts.execute`.
    # `ssh_read=True` erlaubt GET-/HEAD-Leseabfragen mit einer fachlichen Router-Berechtigung.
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
        """Montiert einen FastAPI-Router unter /api/v1/ext/<ext_id><prefix>. Mit `permission` übernimmt der Kern
        Bearer-Anmeldung und RBAC-Prüfung dieser Berechtigung für alle Routen des Routers, ohne sie verlangt er
        mindestens eine gültige Anmeldung. `public=True` nimmt Routen von der Prüfung aus und braucht `api.public`."""


class UiHandle(Protocol):
    def register_page(self, spec: PageSpec) -> None:
        pass

    def register_widget(self, spec: WidgetSpec) -> None:
        """Meldet eine Kachel an; dieselbe `id` erneut registriert ersetzt sie (z. B. in `on_settings_changed`)."""

    def unregister_widget(self, widget_id: str) -> bool:
        """Nimmt eine eigene Kachel wieder aus dem Katalog; `False`, wenn es keine mit dieser `id` gab."""

    def register_nav(self, *, section: str, order: int = 100) -> None:
        pass

    def register_host_tool(self, spec: HostToolSpec) -> None:
        """Werkzeug-Kachel auf der Server-Seite passender Hosts (siehe HostToolSpec)."""

    def register_host_requirement(self, spec: HostRequirementSpec) -> None:
        """Meldet, was diese Extension auf passenden Servern braucht (Gruppe, root ohne Passwort, ein lesender
        Prüfbefehl), siehe `HostRequirementSpec`. Wer dieselbe `id` erneut meldet, ersetzt die alte Meldung (z. B.
        in `on_settings_changed`)."""


@runtime_checkable
class ConnectorType(Protocol):
    """Ein Verbindungs-*Typ*. Instanzen legt der Nutzer in der UI an."""

    id: str
    label: str
    icon: str
    schema: dict[str, Any]
    secret_fields: list[str]

    async def test(self, config: dict[str, Any]) -> ConnectorHealth:
        pass

    async def build(self, config: dict[str, Any]) -> Any:
        pass


class ConnectorsHandle(Protocol):
    def register_type(self, connector_type: ConnectorType) -> None:
        pass

    async def instances(self, type_id: str | None = None) -> list[Any]:
        pass

    async def get_client(self, instance_id: str) -> Any:
        pass


class CapabilitiesHandle(Protocol):
    def provide(self, implementation: Any) -> None:
        """NotificationChannel braucht notify.send, ActionExecutor, CommandRunner, TerminalTarget,
        ScopedTerminalTarget und ConsoleTarget brauchen hosts.execute. Fehlende Rechte im Manifest
        ergänzen und bestätigen lassen, sonst wirft provide() PermissionDenied."""

    async def query(self, protocol: type) -> list[Any]:
        """Liefert Implementierungen aus requires, Push-Kanäle nur mit eigenem notify.send.
        Ausführungs- und Terminalprotokolle bleiben dem Kern vorbehalten."""


class ActionsHandle(Protocol):
    def register(self, spec: ActionSpec) -> None:
        pass

    async def check_permissions(self, permissions: Sequence[str]) -> None:
        """Prüft Rechte der Erweiterung und der aufrufenden Nutzer, sonst `PermissionDenied`."""

    def execution_id(self) -> str | None:
        """Kennung der gerade ausgeführten Aktion, außerhalb eines Executors `None`."""

    # Die Extension führt nie selbst aus. Eine sofort freigegebene Aktion (Modus `full`) läuft im Hintergrund:
    # HTTP-Routen übergeben `REQUEST_WAIT_S` und bekommen danach ggf. `executing`, Hintergrund-Jobs mit Bedarf am
    # Ergebnis `None`.
    async def propose(self, request: ActionRequest, *, wait_s: float | None = None) -> GateDecision:
        """Der einzige Weg zu einer zustandsverändernden Aktion (`proposed`, `approved` oder `denied`); als
        `proposed_by` gilt ein Mensch nur, wenn der Kern ihn gerade kennt, eine Erweiterung nur mit eigener Kennung, KI
        und Zeitplan frei, sonst `PermissionDenied`."""

    async def result(self, action_id: str) -> Any:
        pass

    async def finish_interrupted(self, action_id: str, result: ActionResult) -> bool:
        """Belegt das Ergebnis einer eigenen Aktion nach Abbruch oder mit `detail.outcome_pending = True`."""

    async def check_standing_approval(self, granted_by_user_id: str, *, risk: Risk) -> str | None:
        """Gälte eine Dauerfreigabe (`StandingApproval`) von `granted_by_user_id` heute für Aktionen der Stufe `risk`?
        `None` = ja, sonst der Grund in einfachen Worten (Person gesperrt, kein Owner/Admin mehr ...). Dieselbe Prüfung
        wie im Gate, nur lesend; braucht die Berechtigung `actions.standing_approval`."""

    async def list(
        self, *, correlation_id: str | None = None, limit: int = 20, host_id: str | None = None,
        action_type: str | None = None, open_only: bool = False,
    ) -> list[Any]:
        """Jüngste eigene Aktionen nach optionalen Filtern; `open_only` umfasst gültige Vorschläge,
        freigegebene und laufende Aktionen."""

    async def may_decide(self, actor: Actor, action_id: str) -> bool:
        """Ob `actor` (ein Mensch) die eigene Aktion `action_id` freigeben dürfte, nach derselben Regel wie die
        Freigabe-Route (`actions.approve:<Stufe>`); für fremde oder unbekannte Aktionen immer `False`."""

    async def waiting_count(self) -> int:
        """Wie viele Aktionen (aller Erweiterungen und des Kerns) auf eine Freigabe warten, dieselbe Zahl wie die Kachel
        „wartet auf Freigabe“; nur die Zahl, nichts über fremde Aktionen (etwa für einen Lagebericht über vergessene
        Freigaben). Braucht die Berechtigung `hosts.read`."""

    # Ob eine Zeile zur eigenen Extension gehört, entscheidet die Datenbank, nicht die übergebene Zeile.
    async def proposer_labels(self, rows: list[Any]) -> dict[str, str]:
        """Lesbare Namen der Vorschlagenden zu Zeilen aus `list()`/`result()`: `{action_id: "admin" | "Skripte" | ...}`.
        Nicht auflösbar (gelöschter Nutzer) und fremde Zeilen bekommen den rohen Wert `art/kennung`. Die Namen gehen an
        jeden, den die Route der Extension durchlässt, die Route also absichern (z. B. `hosts.execute`)."""


class HostsHandle(Protocol):
    async def list(
        self, *, tag: str | None = None, group: str | None = None
    ) -> list[Host]:
        pass

    async def get(self, host_id: str) -> Host | None:
        pass

    async def ssh_identity(self, host_id: str) -> str | None:
        """Kennung des SSH-Ziels, sobald Deck dessen Server-Schlüssel kennt; braucht `hosts.read`."""

    async def by_name(self, name: str) -> Host | None:
        pass

    async def upsert_discovered(self, hosts: list[DiscoveredHost]) -> list[Host]:
        """Gleicht entdeckte Hosts gegen die Kern-Tabelle ab (Schlüssel: ext + ref)."""

    async def mark_gone(self, provider_refs: list[str]) -> int:
        """Markiert eigene Hosts (Schlüssel: ext + ref) als beim Anbieter nicht mehr vorhanden; die Oberfläche bietet
        an, sie zu entfernen. Nur für vollständig gelesene Bereiche, nie für eine nicht erreichbare Verbindung. Ein
        späteres `upsert_discovered` mit derselben Kennung hebt es auf. Gibt die Zahl neu markierter Hosts zurück."""

    async def set_status(self, provider_refs: list[str], status: HostStatus) -> int:
        """Setzt nur den Zustand eigener Hosts (Schlüssel: ext + ref) und gibt die Zahl der geänderten zurück; Hosts in
        Wartung oder mit `gone_since` bleiben stehen, `MAINTENANCE` als Ziel lehnt die Methode mit `ValueError` ab."""


class SshSession(Protocol):
    username: str
    public_key: str | None
    key_public_key: str | None
    credential_id: str
    key_credential_id: str | None

    async def run(self, command: str, *, timeout_s: int = 30, terminal_controls: bool = False) -> ExecResult:
        pass

    async def verify_key(self) -> None:
        """Neue Verbindung mit dem gewählten Schlüssel und geprüftem Server-Schlüssel, ohne Passwort."""


class ExecHandle(Protocol):
    def ssh_session(
        self, host: Host, *, credential_id: str | None = None, key_credential_id: str | None = None,
    ) -> AsyncContextManager[SshSession]:
        """Hält Anmeldung und Zielschlüssel fest; Änderungen brauchen das Aktions-Gate."""

    def read_access(
        self, host: Host, *, timeout_s: float = 30.0, dedicated_connection: bool = False,
        deadline: float | None = None,
    ) -> ContextManager[None]:
        """Lesekontext für Hintergrundabfragen, höchstens 60 Sekunden, mit `hosts.read` und `hosts.execute`.
        `dedicated_connection` teilt eine eigene Verbindung im selben Task. `deadline` setzt für `run()` und `run_argv()`
        im selben Task eine absolute Frist nach `loop.time()`. Erlaubt keine Shell oder SFTP-Schreibzugriffe."""

    # `log_command` ist nur relevant, wenn die Sperrliste greift.
    # `terminal_controls=True` dekodiert einzelne C1-Steuerbytes für die Auswertung von Statusprotokollen.
    # `before_send` prüft nach dem Verbindungsaufbau den aktuellen Zustand und kann per Ausnahme abbrechen.
    # `dedicated_connection=True` schließt die eigene SSH-Verbindung beim Ende des Aufrufs, auch bei Abbruch.
    # `max_output_bytes` begrenzt stdout und stderr zusammen; bei Überschreitung kommt ein `ValueError`.
    async def run(
        self, host: Host, command: str, *, timeout_s: int = 60, user: str | None = None,
        log_command: str | None = None, expected_ssh_identity: str | None = None, terminal_controls: bool = False,
        before_send: Callable[[], Awaitable[None]] | None = None, dedicated_connection: bool = False,
        max_output_bytes: int | None = None,
    ) -> ExecResult:
        """Lesende Kommandos mit dem Standardzugang, Änderungen laufen über `ctx.actions.propose()`.
        `log_command` maskiert die Audit-Zeile, POSIX-Kommandos über 8000 Byte gehen per stdin, `user` gibt `ValueError`.
        `expected_ssh_identity` aus `ctx.hosts.ssh_identity()` stoppt abweichende SSH-Ziele mit `ActionBlocked`."""

    def stream(self, host: Host, command: str) -> AsyncContextManager[AsyncIterator[bytes]]:
        """Wie `run()` für *lesende* Kommandos mit laufender Ausgabe, die nicht von selbst enden (Live-Logs), beim
        Verlassen endet der entfernte Prozess; über 8000 Byte (außer an Windows-Server) scheitert `command` vor dem
        Senden mit lesbarem Text."""

    async def run_argv(
        self, host: Host, argv: Sequence[str], *, stdin: str | bytes | None = None, timeout_s: int = 60,
        log_command: str | None = None, expected_ssh_identity: str | None = None,
    ) -> ExecResult:
        """Wie `run()`, aber der Kern setzt die Kommandozeile mit POSIX-Quoting aus `argv` zusammen (Eingaben mit `--`
        abtrennen, ungültige Wörter geben vor jeder Verbindung `TypeError`/`ValueError`), und `stdin` geht samt EOF
        nur auf die Standardeingabe, dann darf die Kommandozeile höchstens 8000 Byte haben (außer an Windows-Server)."""

    def stream_argv(self, host: Host, argv: Sequence[str]) -> AsyncContextManager[AsyncIterator[bytes]]:
        """Wie `stream()`, mit `argv` wie bei `run_argv()` (ohne Standardeingabe)."""

    def open_shell(
        self, host: Host, *, cols: int, rows: int, command: str | None = None
    ) -> AsyncContextManager[Any]:
        """Interaktive Sitzung mit PTY, ohne `command` mit der Login-Shell des Hosts, sonst mit genau diesem Kommando
        (z. B. eine Shell in einem Container), geprüft gegen die Sperrliste wie bei `run()` und mit höchstens 8000 Byte
        wie bei `stream()`."""

    def sftp(self, host: Host) -> AsyncContextManager[Any]:
        pass


@runtime_checkable
class SecretHandleRef(Protocol):
    """Eine Referenz, kein Wert. Der Klartext existiert nur in ctx.vault_use()."""

    id: str
    label: str
    kind: str


class SecretsHandle(Protocol):
    async def get_handle(self, label: str) -> SecretHandleRef:
        """Verweis auf das Geheimnis mit diesem Label (Recht `secrets.read:<label>`). Ein Geheimnis der
        Zwei-Faktor-Anmeldung eines Kontos bekommt keine Erweiterung (`SecretNotOwned`)."""

    async def create(
        self, *, label: str, kind: str, value: str, description: str | None = None
    ) -> SecretHandleRef:
        pass

    async def exists(self, label: str) -> bool:
        """Ob es ein Geheimnis mit diesem Label gibt (Recht `secrets.read:<label>`, ältere Kerne prüfen es nicht)."""

    # Anders als Löschen und neu Anlegen steht das Geheimnis nie zwischendurch leer da.
    async def replace(self, *, label: str, value: str) -> SecretHandleRef:
        """Ersetzt den Wert eines vorhandenen Geheimnisses in einem Schritt (Recht `secrets.read:<label>`, wie bei
        `create`); scheitert es, bleibt der alte Wert. `SecretUnavailable`, wenn es unter dem Label keines gibt;
        `SecretNotOwned`, wenn es nicht dieser Erweiterung gehört (unverändert). Ältere Kerne haben sie nicht."""

    # Gedacht für Zugangsdaten, die zu einem Ziel gehören, das die Extension gerade entfernt oder umstellt.
    async def delete(self, label: str) -> bool:
        """Löscht das Geheimnis mit diesem Label (Recht `secrets.read:<label>`, wie `get_handle`): `True`, wenn es eines
        gab, sonst `False` (kein Fehler). Nur eigene Geheimnisse, sonst `SecretNotOwned` und es bleibt stehen.
        Ältere Kerne haben die Methode nicht."""


class SettingsHandle(Protocol):
    def declare(self, schema: dict[str, Any]) -> None:
        pass

    async def get(self) -> dict[str, Any]:
        pass

    def locked(self) -> AsyncContextManager[None]:
        """Schützt kurze Lesevorgänge vor Änderungen über die Erweiterungseinstellungen.
        `set` und `update` erst nach dem Block aufrufen. Ältere Kerne haben die Methode nicht."""

    async def set(self, values: dict[str, Any]) -> None:
        pass

    async def update(self, key: str, transform: Callable[[Any], Any]) -> None:
        """Ändert einen Schlüssel atomar. `transform` erhält den aktuellen Wert oder `None` und liefert den neuen.
        Die Funktion läuft synchron; danach folgt `on_settings_changed`. Ältere Kerne haben die Methode nicht."""

    async def update_for_host(self, key: str, host_id: str, transform: Callable[[Any, str], Any]) -> str | None:
        """Ändert mit `hosts.read` einen Schlüssel atomar und gibt die aufgelöste Server-ID zurück.
        `transform` erhält den Wert und die gültige ID. Bei unbekanntem Server gibt die Methode `None` zurück."""

    async def check_test_limit(self, *, actor: Actor) -> None:
        """Begrenzt Verbindungstests auf zehn je Minute und angemeldetem Modulverwalter (HTTP 429)."""

    async def save_test_result(self, *, ok: bool, message: str, actor: Actor, kind: str = "ok") -> None:
        """Speichert und protokolliert einen Verbindungstest für einen angemeldeten Modulverwalter."""

    async def core(self, key: str) -> Any:
        """Liest eine freigegebene Kern-Einstellung, `system.timezone` oder `maintenance.windows`; jede andere wirft
        `PermissionDenied` (ältere Kerne lieferten jede)."""


_JOB_TRIGGER: ContextVar[str | None] = ContextVar("nodvard_job_trigger", default=None)
"""Setzt der Kern-Scheduler für die Dauer eines Job-Laufs (siehe `current_job_trigger`)."""
_JOB_ACTOR: ContextVar[Actor | None] = ContextVar("nodvard_job_actor", default=None)
_JOB_SHUTDOWN_CHECK: ContextVar[Callable[[], bool] | None] = ContextVar("nodvard_job_shutdown_check", default=None)
_JOB_LOG: ContextVar[Callable[[str], None] | None] = ContextVar("nodvard_job_log", default=None)


def log_job_message(message: str) -> None:
    """Schreibt eine Zeile ins Protokoll des laufenden Jobs."""
    write = _JOB_LOG.get()
    if write is not None:
        write(" ".join(message.splitlines()))


def current_job_is_shutting_down() -> bool:
    """Ob Nodvard Deck den Scheduler gerade herunterfährt, etwa zum Einordnen eines Job-Abbruchs."""
    check = _JOB_SHUTDOWN_CHECK.get()
    return check is not None and check()


def current_job_trigger() -> str | None:
    """Wie der laufende Job gestartet wurde: "schedule" (nach Zeitplan), "manual" ("Jetzt ausführen") oder `None`
    außerhalb eines Job-Laufs. Damit kann ein `JobSpec.handler` z. B. eine Dauerfreigabe nur für echte
    Zeitplan-Läufe nutzen."""
    return _JOB_TRIGGER.get()


def current_job_actor() -> Actor | None:
    """Gibt den angemeldeten Nutzer eines manuellen Jobstarts über die Jobliste zurück, sonst `None`."""
    return _JOB_ACTOR.get()


@runtime_checkable
class JobSpec(Protocol):
    id: str
    name: str
    schedule: str  # Crontab, 5 Felder; Wochentag: 0 und 7 = Sonntag, 1 = Montag
    handler: Callable[..., Awaitable[Any]]
    params: dict[str, Any]
    enabled: bool


@runtime_checkable
class JobSpecWithManualPermission(JobSpec, Protocol):
    """Zusätzliches Nutzerrecht für `POST /jobs/{id}/run` (`None` ohne Zusatzrecht)."""

    manual_permission: str | None


@runtime_checkable
class JobSpecWithManualPermissions(JobSpec, Protocol):
    """Weitere nötige Nutzerrechte für den manuellen Start, zusätzlich zu `manual_permission`."""

    manual_permissions: tuple[str, ...]


class SchedulerHandle(Protocol):
    async def register_job(self, spec: JobSpec) -> None:
        """Meldet einen Job im Kern an, optional mit Zusatzrechten für manuelle Starts."""

    def validate_schedule(self, schedule: str) -> None:
        """Prüft einen Cron-Ausdruck (5 Felder) genau so, wie `register_job()` ihn braucht, ohne etwas anzumelden:
        `ValueError` mit deutscher Meldung, wenn er sich nicht planen lässt. Für Zeitpläne, die eine Erweiterung selbst
        speichert: erst prüfen, dann speichern, sonst scheitert `register_job()` beim nächsten Start."""

    async def trigger(self, job_id: str, **params: Any) -> str:
        """Die Erweiterung prüft bei Nutzeraufrufen selbst die Rechte, auch die manuellen Zusatzrechte."""


class EventsHandle(Protocol):
    async def publish(self, event: Event) -> None:
        """Eigener Namensraum oder `events.publish:<name>`; Kernereignisse bleiben dem Kern vorbehalten."""

    def subscribe(
        self, pattern: str, handler: Callable[[Event], Awaitable[None]]
    ) -> None:
        """Deklariert das Manifest Abo-Rechte, brauchen fremde Namen ein passendes `events.subscribe:<pattern>`.
        Handler übernehmen keine Aktionsfreigabe und erhalten eigene Ereigniskopien; `action.executed` enthält den
        Aktionspayload nur für das vorschlagende Modul oder mit `hosts.execute`."""


class NotifyHandle(Protocol):
    # `None` als Rückgabe (ältere Kerne, Test-Doubles) wie `suppressed=False` und `delivered=None` (unbekannt)
    # behandeln; die Felder von `NotifyResult` stehen dort.
    async def send(
        self, notification: Notification, *, raise_on_failure: bool = False, retry_notification_id: str | None = None,
    ) -> NotifyResult | None:
        """Legt die Benachrichtigung an und stellt sie über die Kanäle zu; ein ausgefallener Kanal stoppt den Aufrufer
        nicht. `raise_on_failure=True` wirft `NotificationNotDelivered`, wenn es Kanäle gab, aber keiner zugestellt hat
        (kein Kanal oder Wartungsfenster: kein Fehler). Mit `retry_notification_id` aus diesem Fehler wird der
        vorhandene eigene Verlaufseintrag erneut zugestellt. Liefert `NotifyResult`, ältere Kerne und Test-Doubles `None`."""

    async def retry(
        self, notification_id: str, *, correlation_id: str | None = None, raise_on_failure: bool = False,
        body: str | None = None,
    ) -> NotifyResult | None:
        """Versucht Push für eine eigene Meldung erneut, optional mit aktualisiertem `body`;
        bei fehlender Meldung oder abweichender Zuordnung kommt `None`."""

    async def send_once_per_day(self, notification: Notification, *, day: date, key: str) -> bool:
        """Liefert True bei einer neuen Tagesmeldung; bei bestehendem Schlüssel False und setzt offenen Versand fort."""

    # Für Wächter, die eine im Fenster stumme Meldung nach dem Fenster einmal hörbar nachholen wollen, ohne bei jeder
    # Prüfung einen Verlaufseintrag zu erzeugen.
    async def would_suppress(self, *, host_id: str | None = None, host_ids: Sequence[str] | None = None) -> bool:
        """Würde eine Meldung mit diesem Host-Bezug (`payload["host_id"]` bzw. `payload["host_ids"]`) jetzt still
        geschaltet? Dieselbe Regel wie `send()`, legt aber nichts an; ohne Host-Bezug immer `False`."""


class AuditHandle(Protocol):
    """Aktionen, die mit `mfa.`, `auth.`, `login.` oder `system.` beginnen, schreibt nur der Kern (er liest
    sie wieder, etwa für die Sperre nach falschen Zwei-Faktor-Codes): `log()` wirft dafür `ValueError` und
    schreibt nichts. Eine Erweiterung nimmt ihre eigene Kennung als Anfang (`<kennung>.<ereignis>`)."""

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
        actor: Actor | None = None,
    ) -> None:
        """Schreibt einen Eintrag unter der Erweiterung; `actor` gilt nur, wenn der Kern den Menschen gerade kennt
        (Nutzer der Anfrage, Vorschlagende oder Freigebende der laufenden Aktion), sonst `detail.on_behalf_of`."""


class WsHandle(Protocol):
    async def broadcast(self, channel: str, payload: dict[str, Any]) -> None:
        """Kanal wird automatisch zu ext.<ext_id>.<channel> erweitert, auch nach einer Umbenennung nur mit der
        heutigen Kennung."""


class DbHandle(Protocol):
    def session(self) -> AsyncContextManager[Any]:
        """AsyncSession nur innerhalb von `async with` und nur für Tabellen mit dem Präfix der Extension; andere
        Tabellen, PRAGMA, ATTACH und Schemaänderungen lehnt SQLite ab (`sqlalchemy.exc.DatabaseError`)."""


# Proxys aus der Umgebung (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`) werden nie benutzt: Jede Anfrage geht direkt an die
# geprüfte Adresse, auch mit `insecure_tls=True`. `SSL_CERT_FILE` und `SSL_CERT_DIR` gelten weiter.
#
# Weiterleitungen (3xx) werden nie verfolgt: Die Antwort kommt unverändert zurück, die Erweiterung fragt die neue
# Adresse selbst ab. `follow_redirects=True` wirft `ValueError` (die Zielprüfung kennt nur die Adresse des Aufrufs,
# nicht das Ziel einer Weiterleitung), auch mit `insecure_tls` und bei `stream()`; `False` ist erlaubt.
#
# `pinned_sha256` (SHA-256-Fingerabdruck, Schreibweise wie bei `sha256_fingerprint()`) bindet den Aufruf an genau
# dieses Zertifikat: Der Kern vergleicht es mit dem, das der Server im TLS-Handshake zeigt, und bricht vor dem ersten
# Byte der Anfrage mit `CertificateMismatch` ab. Weil das gepinnte Zertifikat die Prüfung über Zertifizierungsstellen
# und Rechnernamen ersetzt, braucht es ebenfalls `net.outbound.insecure_tls`. Für `http://`-Adressen (dort gibt es kein
# Zertifikat) und zusammen mit `insecure_tls=True` wirft es `ValueError`. Woher der Fingerabdruck kommt (etwa von einem
# Menschen mit dem Server verglichen), entscheidet die Erweiterung; `peer_certificate()` liefert ihn, ohne etwas zu
# senden. Solche Aufrufe merken sich keine Cookies des Servers (ein Cookie geht nur mit, wenn der Aufruf ihn selbst
# setzt). Ältere Kerne lehnen den Parameter mit `TypeError` ab, statt ungeprüft zu senden.
class HttpHandle(Protocol):
    """Ausgehende HTTP-Aufrufe mit `net.outbound`; mit nur `net.outbound:<cidr>` gehen nur IP-Adressen aus diesen
    Bereichen, ein DNS-Name braucht das freie Recht, und `insecure_tls=True` (je Aufruf) braucht zusätzlich
    `net.outbound.insecure_tls`, sonst `PermissionDenied`.

    Loopback, link-lokale und unspezifizierte Adressen sind auch mit dem freien Recht gesperrt, geprüft an der
    aufgelösten Adresse; erlaubt nur mit einem Eintrag `net.outbound:<cidr>` ganz in so einem Netz."""

    async def get(
        self, url: str, *, insecure_tls: bool = False, pinned_sha256: str | None = None, **kwargs: Any
    ) -> Any:
        pass

    async def post(
        self, url: str, *, insecure_tls: bool = False, pinned_sha256: str | None = None, **kwargs: Any
    ) -> Any:
        pass

    async def request(
        self, method: str, url: str, *, insecure_tls: bool = False, pinned_sha256: str | None = None,
        use_cookie_jar: bool = True, max_response_bytes: int | None = None, **kwargs: Any,
    ) -> Any:
        """`use_cookie_jar=False` überspringt den Cookie-Speicher und erlaubt explizit gesetzte Cookies.
        `max_response_bytes` kann das Antwortlimit vor und nach dem Entpacken senken.
        Wird es überschritten, löst der Aufruf `HttpResponseTooLarge` aus `nodvard_sdk.errors` aus.
        """

    def stream(
        self, method: str, url: str, *, insecure_tls: bool = False, pinned_sha256: str | None = None,
        use_cookie_jar: bool = True, **kwargs: Any,
    ) -> AsyncContextManager[Any]:
        """Streamt die Antwort mit denselben Ziel-, TLS- und Cookie-Regeln wie `request()`.

        `use_cookie_jar=False` überspringt den Cookie-Speicher, erlaubt aber explizit gesetzte Cookies.
        """

    # Erst mit der üblichen Prüfung (Zertifizierungsstellen wie bei jedem `ctx.http`-Aufruf, Rechnername); scheitert
    # sie, noch einmal ohne Prüfung, nur um das Zertifikat zu lesen (`trusted=False`). Dieselbe Zielprüfung
    # (`net.outbound`) wie jeder Aufruf, kein Proxy aus der Umgebung.
    async def peer_certificate(self, url: str, *, timeout_s: float = 10.0) -> PeerCertificate:
        """Holt das Zertifikat, das der Server unter `url` (`https://` oder `wss://`) zeigt: nur der TLS-Handshake, ohne
        Anfrage, Kopfzeilen oder Zugangsdaten. Nicht erreichbar oder kein TLS: `OSError` bzw. `TimeoutError`;
        eine andere Adresse als `https://`/`wss://`: `ValueError`."""

    # Proxys aus der Umgebung (`HTTP_PROXY`, `HTTPS_PROXY`, `WS_PROXY`, `WSS_PROXY`, `SOCKS_PROXY`) werden nie benutzt.
    # Die Zielprüfung kennt nur die Start-Adresse, deshalb entsteht nach einer Weiterleitung keine zweite Verbindung.
    def websocket(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        subprotocols: list[str] | None = None,
        insecure_tls: bool = False,
        open_timeout_s: float = 10.0,
        pinned_sha256: str | None = None,
    ) -> AsyncContextManager["WebSocketConnection"]:
        """Ausgehende WebSocket-Verbindung (`ws://`/`wss://`) mit denselben `net.outbound`-/`insecure_tls`-Prüfungen wie
        die HTTP-Methoden, immer direkt an die geprüfte Adresse. Eine Weiterleitung (3xx) beim Verbindungsaufbau wird
        nie verfolgt: `async with` wirft ein `ConnectionError` mit fertigem deutschem Text."""


class WebSocketConnection(Protocol):
    async def send(self, data: bytes | str) -> None:
        pass

    async def recv(self) -> bytes | str:
        pass

    async def close(self) -> None:
        pass

    def __aiter__(self) -> Any:
        pass


# ---------------------------------------------------------------------------
# Der Kontext
# ---------------------------------------------------------------------------


# Andere Extensions erreicht eine Extension nur über `ctx.events` und deklarierte `requires`. Die Implementierung des
# Protokolls liegt im Kern unter `nodvard_deck/ext/context.py`.
@runtime_checkable
class ExtensionContext(Protocol):
    ext_id: str
    version: str
    data_dir: PurePosixPath
    """Beschreibbares Verzeichnis unter /data/ext/<ext_id>/ — z. B. für das Git-Repo
    des Script-Repositories."""
    instance_file: PurePosixPath
    """Kennungsdatei einer Installation ohne Docker (`NODVARD_DECK_INSTANCE_FILE`), immer absolut. Derselbe Pfad gilt
    auf fremden Servern, wenn ein Modul dort nach einer Deck-Installation sucht."""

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

    def vault_use(self, handle: SecretHandleRef) -> AsyncContextManager[str]:
        """Materialisiert einen Secret-Wert nur innerhalb des Blocks (`async with ctx.vault_use(h) as key:`), mit dem
        Recht `secrets.read:<label>` für das gespeicherte Geheimnis zu `h.id`. Die Nutzung wird protokolliert (ohne den
        Wert), je Secret und Modul höchstens einmal pro Stunde."""

    def spawn(
        self,
        coro: Coroutine[Any, Any, Any] | Callable[[], Coroutine[Any, Any, Any]],
        *,
        name: str,
        restart: bool = True,
        restart_delay_s: float = 5.0,
    ) -> None:
        """Überwachter Hintergrundtask statt `asyncio.create_task()`: Der Kern bricht ihn beim Stop sauber ab und meldet
        wiederholte Abstürze als Extension-Gesundheitsproblem. Neu starten kann er ihn nach einem Absturz nur, wenn
        `coro` eine Fabrik ist (`ctx.spawn(self._loop, ...)` statt `ctx.spawn(self._loop(), ...)`): Eine fertige
        Coroutine lässt sich nicht zweimal abwarten, ihr Absturz wird nur geloggt."""

    def notify_sync(
        self, title: str, body: str, severity: Severity = Severity.INFO
    ) -> None:
        pass
