"""Capability-Protokolle: Der Kern kennt keine Extension, nur diese Protokolle, und ruft sie auf.

Eine Extension meldet eine Implementierung an: `ctx.capabilities.provide(NextcloudSource(ctx, connector))`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import PurePosixPath
from typing import Any, Protocol, runtime_checkable

from pydantic import SecretStr

from .actions import ActionRequest, ActionResult, ActionSpec, DryRunReport
from .types import (
    AppSuggestion,
    ConnectorHealth,
    DiscoveredHost,
    ExecResult,
    FileEntry,
    FilePlace,
    FileSourceCaps,
    GuestInfo,
    GuestReadError,
    GuestResult,
    GuestSnapshot,
    Host,
    HostStatus,
    Notification,
    Page,
    SourceInfo,
    StorageFree,
)


@runtime_checkable
class HostProvider(Protocol):
    """Entdeckt Hosts; die Host-Identität gehört trotzdem dem Kern.

    Der Kern gleicht die Rückgabe gegen seine `hosts`-Tabelle ab (Schlüssel: provider_ext_id + provider_ref).
    """

    provider_id: str

    async def discover_hosts(self) -> list[DiscoveredHost]:
        pass

    async def host_status(self, provider_ref: str) -> HostStatus:
        pass

    async def host_actions(self, provider_ref: str) -> list[ActionSpec]:
        pass

    # Optional: `async host_updates(provider_ref) -> list[str] | None`: Paketnamen aus derselben Quelle wie beim
    # Anbieter. `None`, wenn er Updates dieses Hosts nicht kennt; Lesefehler werden als Ausnahme gemeldet.


@runtime_checkable
class HostReachabilityProvider(Protocol):
    """Gibt Adressen eigener Hosts zur Erreichbarkeitsprüfung durch den Kern frei."""

    def reachability_targets(self, hosts: list[Host], settings: dict[str, Any]) -> dict[str, str | None]:
        """Freigegebene Host-IDs und optionale Zielkennungen aus Hostdaten und Einstellungen, ohne E/A."""

    def supports_reachability_confirmation(self, host: Host) -> bool:
        """Darf der Nutzer die Adresse bestätigen? Dann speichert der Kern sie als `manual_reachability_address`."""


@runtime_checkable
class MetricsProvider(Protocol):
    """Momentaufnahmen für Kacheln und Kurven."""

    async def sample(self, host: Host) -> dict[str, float]:
        pass

    async def metric_names(self) -> list[str]:
        pass

    # Optional: `async def history(self, host: Host, range_name: str) -> dict`, wenn die Quelle selbst Historie hat
    # (Proxmox-RRD). `range_name` ist "1h", "6h", "24h", "7d" oder "30d". Rückgabe: `{"step_s", "timestamps", "series",
    # "max"}` mit einer Werteliste je Metrik (`None` = Lücke). Ohne `history` sammelt der Kern selbst über `sample()`
    # in einen eigenen Speicher (nicht die relationale DB).

    # Optional: `async def sample_many(self, hosts: list[Host]) -> dict[str, dict[str, float]]` liefert dasselbe wie
    # `sample()` für viele Hosts in einem Aufruf, Schlüssel ist `Host.id`. `{}` heißt „gerade kein Wert“ (z. B.
    # gestoppt), ein fehlender Host „nicht gefragt oder nicht erreichbar“. Für Anbieter mit `history` holt der Kern
    # alle `interval_s` den aktuellen Wert ihrer Hosts für die Übersicht: mit `sample_many`, sonst je Host `sample()`.
    # Anbieter ohne `history` fragt er nie über `sample_many`.

    # Optional: `sample_many_with_power_state(hosts)` ersetzt `sample_many` im Sammler und liefert
    # `(messwerte, gastzustände)`. Gastzustände sind nach `Host.id` indiziert und enthalten nur in derselben Abfrage
    # beobachtete Werte (`running`, `stopped`, `paused`). Sie steuern die Warnung bei fehlenden Messwerten.

    # Optional: `sample_many_with_timestamps(hosts)` hat Vorrang und liefert `(messwerte, gastzustände, zeitpunkte)`.
    # `zeitpunkte` enthält den Empfang der jeweiligen Messung als Unix-Sekunden (`int`) je `Host.id`.
    # Optional: `sample_many_with_observations(hosts)` hat Vorrang und liefert dasselbe Tupel mit Unix-Sekunden
    # (`float`) auch für beobachtete Gastzustände ohne Messwerte.

    # Optional: `async def supports(self, host: Host) -> bool`. Hat ein Host keinen
    # eigenen Anbieter (kein provider_ext_id, z. B. ein Raspberry Pi), fragt der Kern
    # die Anbieter, die das anbieten -- etwa einen, der per SSH misst.


@runtime_checkable
class ActionExecutor(Protocol):
    """Führt aus, was das Gate freigegeben hat — und nur das.

    Extensions rufen das nie selbst auf. Sie gehen über ctx.actions.propose().
    """

    action_types: frozenset[str]

    async def execute(self, req: ActionRequest) -> ActionResult:
        pass

    async def dry_run(self, req: ActionRequest) -> DryRunReport | None:
        pass


@runtime_checkable
class TerminalSession(Protocol):
    async def read(self) -> AsyncIterator[bytes]:
        pass

    async def write(self, data: bytes) -> None:
        pass

    async def resize(self, cols: int, rows: int) -> None:
        pass

    async def close(self) -> None:
        pass

    @property
    def exit_code(self) -> int | None:
        pass


@runtime_checkable
class TerminalTarget(Protocol):
    async def can_open(self, host: Host) -> bool:
        pass

    async def open(
        self, host: Host, *, user: str | None, cols: int, rows: int
    ) -> TerminalSession:
        pass


@runtime_checkable
class ScopedTerminalTarget(Protocol):
    """Eine Shell IN etwas auf einem Host (etwa einem Container) statt auf dem Host selbst; `scope` sagt, worin
    (z. B. `"container"`), `ref` welches (z. B. der Name). Was als `ref` gilt, prüft der Anbieter selbst, bevor er es
    irgendwo einsetzt. Der Kern öffnet die Sitzung wie ein normales Terminal (`POST /terminal/sessions`)."""

    scope: str

    async def can_open_in(self, host: Host, ref: str) -> bool:
        pass

    async def open_in(self, host: Host, ref: str, *, cols: int, rows: int) -> TerminalSession:
        pass


# Der Kern pumpt nur Bytes zwischen Browser und Sitzung und kennt das Protokoll nicht. Das dauerhafte Zugangsdatum
# bleibt im Vault.
@runtime_checkable
class ConsoleSession(Protocol):
    """Byte-Kanal zum BILDSCHIRM eines Hosts (VM-/Container-Konsole), anders als `TerminalSession` ein Grafikprotokoll;
    `protocol` sagt dem Browser-Client, wie er die Bytes deutet (aktuell nur `"vnc"`, RFB für noVNC).
    `password`: Einmal-Kennwort für die RFB-VNC-Auth, nur für diese Sitzung gültig, kein dauerhaftes Zugangsdatum."""

    protocol: str
    password: str | None

    async def read(self) -> AsyncIterator[bytes]:
        pass

    async def write(self, data: bytes) -> None:
        pass

    async def close(self) -> None:
        pass


@runtime_checkable
class ConsoleTarget(Protocol):
    """Wer den Bildschirm eines Hosts liefern kann (z. B. ein Hypervisor für seine VMs)."""

    # Die Namen weichen bewusst von `can_open`/`open` des `TerminalTarget` ab: `@runtime_checkable` prüft nur
    # Attributnamen, bei gleichen Namen würde jedes SSH-Terminal auch als Konsole gelten (und umgekehrt) und der Kern
    # lieferte eine Shell-Sitzung als Bildschirm-Strom aus.
    async def console_available(self, host: Host) -> bool:
        pass

    async def open_console(self, host: Host) -> ConsoleSession:
        pass


@runtime_checkable
class FileSource(Protocol):
    """Eine Quelle in der Seitenleiste des Dateimanagers; der Kern baut daraus Explorer, Suche, serverseitiges
    Drag & Drop (`open_read(A)` -> `open_write(B)`) und das Info-Panel, ohne zu wissen, was dahinter steckt.
    `open_write` ersetzt das Ziel erst, wenn alles angekommen ist, und schneidet es nie vorab ab."""

    # Optional: `required_permission: str | None`. Der Kern zeigt und öffnet eine Quelle nur Nutzern, die diese
    # Berechtigung selbst haben (SSH: `"hosts.execute"`, Nextcloud: `"files.nextcloud"`); `files.read` und `files.write`
    # allein reichen nicht. Fehlt die Angabe (oder ist sie `None`), gilt die Quelle als geschützt: nur Owner und admin.
    # Eine Quelle ohne fremde Zugangsdaten, die jeder mit Dateizugriff benutzen darf, nennt `"files.read"`. Kein
    # Pflichtmitglied, weil `@runtime_checkable` sonst jede ältere Quelle ohne das Attribut abwiese; der Kern liest es
    # per `getattr(source, "required_permission", None)`.
    #
    # Optional: `async file_identity(path) -> dict | None`. Damit erkennt der Kern vor einem Transfer, ob Quelle und
    # Ziel dieselbe Datei sind (Link, `..`-Umweg, zweiter Eintrag für denselben Rechner); sonst würde das Schreiben die
    # Quelle selbst überschreiben. Rückgabe: `path` (aufgelöster, absoluter Pfad) und, soweit bekannt, `size`, `mtime`,
    # `uid`, `gid`, `mode` sowie `machine` (feste Kennung des Rechners, etwa `/etc/machine-id`); `None`, wenn es die
    # Datei nicht gibt oder die Quelle es nicht ermitteln kann. Innerhalb derselben Quelle entscheidet `path`. Über zwei
    # Quellen hinweg sind zwei verschiedene `machine`-Kennungen immer zwei Dateien; bei gleicher oder unbekannter
    # Kennung müssen außer `path` auch alle fünf Werte übereinstimmen (geklonte Rechner teilen oft dieselbe Kennung).
    # Kein Pflichtmitglied; der Kern liest es mit `getattr(source, "file_identity", None)`.
    #
    # Optional: `async free_bytes(path) -> int | None`. Freier Platz (in Bytes) dort, wohin `path` geschrieben würde. Damit
    # lehnt der Kern einen Upload mit bekannter Größe vorab ab (507), statt das Ziel halb vollzuschreiben; `None`, wenn die
    # Quelle es nicht weiß. Kein Pflichtmitglied; der Kern liest es mit `getattr(source, "free_bytes", None)`.
    #
    # Optional: `host_id: str | None`. Steht die Quelle für einen Server (etwa SFTP auf einen Host), nennt sie hier
    # seine Kennung; der Dateimanager zeigt dann Status und Betriebssystem des Servers neben der Quelle. Kein
    # Pflichtmitglied; der Kern liest es mit `getattr(source, "host_id", None)`.
    #
    # Optional: `host_paths: bool`. Zeigt eine Quelle mit `host_id` nicht die Pfade des Servers selbst, sondern eigene
    # (etwa nur die Ordner eines Bots), setzt sie `False`. Dann öffnet der Dateimanager weder wichtige Orte noch Links
    # auf den Server in ihr. Ohne Angabe gilt `True`.

    source_id: str
    label: str
    icon: str
    caps: FileSourceCaps

    async def stat(self, path: PurePosixPath) -> FileEntry:
        pass

    # Optional: `async list_dir_snapshot(path, *, limit) -> Page[FileEntry]` liest den Ordner bis zur angegebenen Grenze.
    async def list_dir(
        self, path: PurePosixPath, *, cursor: str | None = None
    ) -> Page[FileEntry]:
        pass

    async def open_read(
        self, path: PurePosixPath, *, offset: int = 0
    ) -> AsyncIterator[bytes]:
        pass

    async def open_write(
        self, path: PurePosixPath, stream: AsyncIterator[bytes], *, size: int | None
    ) -> FileEntry:
        pass

    async def mkdir(self, path: PurePosixPath) -> FileEntry:
        pass

    async def remove(self, path: PurePosixPath, *, recursive: bool = False) -> None:
        pass

    async def rename(self, src: PurePosixPath, dst: PurePosixPath) -> FileEntry:
        pass

    async def search(
        self, query: str, *, root: PurePosixPath
    ) -> AsyncIterator[FileEntry]:
        """Nach Teilergebnissen ausgelassene Bereiche mit `nodvard_sdk.errors.FileSearchIncomplete` melden.

        Bietet die Quelle optional `search_page` mit derselben Signatur an, nutzt Deck sie für paginierte Suchen.
        """

    async def info(self) -> SourceInfo:
        pass


# `ctx.capabilities.provide(FileSource)` direkt reicht für eine Extension mit genau einer, zur Setup-Zeit feststehenden
# Quelle (z. B. ein konfigurierter Nextcloud-Server). Ändert sich die Menge der Quellen zur Laufzeit, ohne dass die
# Extension neu lädt, braucht sie diesen Anbieter; der Leitfall ist SSH: Jeder Host mit Zugangsdaten ist eine eigene
# Quelle, und Hosts werden jederzeit angelegt oder entfernt.
@runtime_checkable
class FileSourceProvider(Protocol):
    """Liefert die aktuell verfügbaren `FileSource`-Instanzen dieser Extension.

    Der Kern ruft `file_sources()` bei jeder `GET /files/sources`-Anfrage frisch auf, nicht nur bei `setup()`.
    """

    async def file_sources(self) -> list["FileSource"]:
        pass


# Der Kern fragt alle Anbieter gleichzeitig (`GET /files/places`), gibt jedem eine Zeitgrenze, lässt Fehler eines
# Anbieters nur dessen Orte kosten, entdoppelt nach Pfad und begrenzt die Zahl. Er zeigt Orte nur Nutzern, die zu diesem
# Server auch eine Dateiquelle öffnen dürfen.
@runtime_checkable
class FilePlaceProvider(Protocol):
    """Nennt wichtige Orte eines Servers, die der Dateimanager als Abkürzungen zeigt („Wichtige Orte“).
    `places_for_host(host_id)` liefert sie für genau diesen Server (Kennung wie `Host.id`), sonst eine leere Liste.
    Nur schon vorhandenes Wissen: keine eigenen Befehle auf dem Server, nur um Orte zu raten."""

    async def places_for_host(self, host_id: str) -> list["FilePlace"]:
        pass


# Der Kern fragt alle Anbieter gleichzeitig (`GET /apps/suggestions`) mit einer Zeitgrenze, lässt Fehler eines Anbieters
# nur dessen Vorschläge kosten, prüft jede Adresse wie bei einer von Hand angelegten App, lässt schon angelegte weg,
# entdoppelt und begrenzt die Zahl.
@runtime_checkable
class AppSuggestionProvider(Protocol):
    """Schlägt App-Kacheln vor: Adressen, die die Erweiterung schon kennt (z. B. Proxy-Hosts), ohne Suche im Netz.
    Ein Vorschlag wird erst zur App, wenn ein Nutzer mit `apps.write` ihn speichert."""

    async def app_suggestions(self) -> list["AppSuggestion"]:
        pass


@runtime_checkable
class AIProvider(Protocol):
    provider_id: str
    model: str

    async def complete(
        self, prompt: str, *, system: str | None = None, **kwargs: Any
    ) -> str:
        pass

    async def stream(
        self, prompt: str, *, system: str | None = None, **kwargs: Any
    ) -> AsyncIterator[str]:
        pass

    async def health(self) -> ConnectorHealth:
        pass


NotificationTarget = Callable[[Notification], Awaitable[None]]


@runtime_checkable
class NotificationChannel(Protocol):
    channel_id: str
    label: str

    async def send(self, notification: Notification) -> None:
        pass

    async def test(self) -> ConnectorHealth:
        pass

    # Optional: delivery_targets() liefert {stabile Zielkennung: Sendefunktion} für gespeicherten Versand.
    # Die Kennungen dürfen keine Zugangsdaten enthalten. Sendefunktionen verhalten sich wie send().


@runtime_checkable
class ServiceCatalog(Protocol):
    """Speist den App-Launcher mit erkannten Diensten, optional mit stabiler `catalog_id` (str) je Katalog.

    Die `catalog_id` ist innerhalb der Erweiterung eindeutig. Ohne sie dient die Klasse als Kennung.
    """

    async def list_services(self) -> list[dict[str, Any]]:
        """Je Dienst eine Zeile (`id`, `name`, `host`, `state`, `tone`, `url`, ...). Ein Server, dessen Dienste nicht
        gelesen werden konnten, kommt als Platzhalterzeile mit `unreachable=True` (`host` = Servername) statt als
        Ausnahme, damit die anderen sichtbar bleiben; Leser zählen sie als Warnung, nicht als Dienst."""


@runtime_checkable
class BackupProvider(Protocol):
    async def list_jobs(self) -> list[dict[str, Any]]:
        """Je Job (und Gast) eine Zeile mit `last_status` (`ok`, `failed`, `running`, `unknown`). Eine Verbindung, die
        nicht antwortet, kommt als Zeile mit `last_status="unreachable"` (`connection` = Name, `job_ref` leer) statt als
        Ausnahme, damit die anderen sichtbar bleiben; Leser behandeln sie als Warnung, nicht als Job."""

    async def job_history(self, job_ref: str) -> list[dict[str, Any]]:
        pass

    async def retry(self, job_ref: str) -> ActionRequest:
        """Gibt einen *Vorschlag* zurück, keine Ausführung; vor `ctx.actions.propose()` setzt der Aufrufer `proposed_by`
        selbst (eigene Kennung oder Nutzer der Anfrage), sonst `PermissionDenied`."""


@runtime_checkable
class SearchProvider(Protocol):
    async def search(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        pass


@runtime_checkable
class CommandRunner(Protocol):
    """Der gemeinsame Ausführungs-Layer (`ctx.exec`): Web-Terminal, Skript-Ausführung und KI-Remediation nutzen ihn."""

    async def run(
        self, host: Host, command: str, *, timeout_s: int = 60, user: str | None = None
    ) -> ExecResult:
        pass


# Erweiterungen importieren einander nicht, und Geheimnisse gehen nie über den Ereignis-Bus. Der Anbieter (wer den
# Zugang anlegt) findet Empfänger über `ctx.capabilities.query(ConnectionReceiver)`, also nur bei Erweiterungen, die er
# in `requires` nennt; ist der Empfänger ausgeschaltet, ist die Liste leer, und der Anbieter lässt diesen Teil weg.
# `requires` macht den Empfänger nicht zur Pflicht. Der Empfänger legt das Geheimnis in seinen eigenen Tresor-Eintrag
# (`ctx.secrets`, wie sein Einstellungsformular) und gibt es nie zurück, nie in eine Meldung und nie weiter.
#
# Der Empfänger prüft nicht, wer ihn aufruft: Der Anbieter sichert seinen eigenen Weg dorthin ab (etwa eine Route nur
# für Admins mit Protokoll-Eintrag) und fragt nur Empfänger der Art ab, die er kennt (`connection_kind`).
@runtime_checkable
class ConnectionReceiver(Protocol):
    """Übernimmt eine fertige Verbindung (Adresse und API-Token), die eine ANDERE Erweiterung für sie angelegt hat, etwa
    ein eigener Zugang für ein zweites Modul beim Verbinden eines Servers mit Passwort. Das Geheimnis geht als Argument
    in genau einen Aufruf und wird nie zurückgegeben oder weitergereicht."""

    connection_kind: str
    """Welche Art Verbindung angenommen wird, zwischen Anbieter und Empfänger vereinbart (z. B. `"proxmox"`)."""

    async def connection_conflict(self, *, name: str, base_url: str) -> str | None:
        """`None`, wenn eine Verbindung `name` zu `base_url` angenommen werden kann; sonst ein deutscher Satz, warum
        nicht (etwa: der Name gehört schon zu einem anderen Server). Ändert nichts -- der Anbieter fragt, bevor er
        beim Server etwas anlegt."""

    # Gibt es zu der Adresse schon eine Verbindung, wird ihr Geheimnis in einem Schritt ersetzt und ihr Name bleibt. Ein
    # Empfänger schwächt eine vorhandene Verbindung nie still ab (prüft sie das Zertifikat oder hat sie einen gemerkten
    # Fingerabdruck, bleibt das so; ist sie aus, bleibt sie aus) und nimmt nur, was auch von Hand eingetragen werden
    # könnte; sonst lehnt er ab.
    #
    # `pinned_sha256` (wahlweise, wie bei `ctx.http`): der Fingerabdruck des Zertifikats, den die Person beim Anbieter
    # ausdrücklich bestätigt hat. Der Empfänger merkt ihn sich (die Verbindung spricht dann nur mit genau diesem
    # Zertifikat) und ersetzt dabei einen alten; "Selbstsigniertes Zertifikat erlauben" gilt dann nicht. Ein Anbieter,
    # der ihn nicht kennt, lässt ihn weg.
    #
    # Scheitert etwas, bleibt der alte Stand, und es kommt eine Ausnahme, deren Text der Anbieter nicht an Nutzer
    # weitergibt (`SecretNotOwned`: unter dem Namen liegt ein Geheimnis, das nicht dem Empfänger gehört; es bleibt
    # unverändert).
    async def receive_connection(
        self, *, name: str, base_url: str, token_id: str, token_secret: SecretStr, tls_insecure_skip_verify: bool,
        pinned_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Trägt die Verbindung ein (zu dieser Adresse schon eine: neuer Token, Name bleibt; sonst neue unter `name`).
        Rückgabe: `{"name": <Name der Verbindung>, "replaced_token_id": <bisherige Token-ID oder None>}`, wahlweise dazu
        `tls_insecure_skip_verify`, `tls_fingerprint_sha256` und `enabled` (was danach tatsächlich gilt)."""

    async def received_token_ids(self) -> list[str]:
        """Die Token-IDs aller eingetragenen Verbindungen (nie ein Geheimnis): woran der Anbieter erkennt, welche der
        Tokens, die er beim Server angelegt hat, noch benutzt werden."""


@runtime_checkable
class ConnectionReceiverWithSecretConfirmation(ConnectionReceiver, Protocol):
    """Empfänger, der vor dem Ersetzen oder Löschen eines hinterlegten Geheimnisses eine Bestätigung verlangt."""

    async def receive_connection(
        self, *, name: str, base_url: str, token_id: str, token_secret: SecretStr, tls_insecure_skip_verify: bool,
        pinned_sha256: str | None = None, secret_change_confirmed: bool = False,
    ) -> dict[str, Any]:
        """Verlangt für Änderungen am hinterlegten Geheimnis `secret_change_confirmed=True` nach Prüfung über
        `ctx.api.secret_change_confirmation` durch den Anbieter und lehnt sonst ohne Änderung ab."""

    async def stored_secret_at_stake(self, *, name: str | None, base_url: str) -> bool:
        """Ob ein hinterlegtes Geheimnis betroffen wäre (`name=None`: nur Verbindungen zu `base_url` prüfen)."""


# Der Anbieter prüft in jeder Methode selbst Host, Snapshot-Namen (Präfix `nodvard-upd-`) und Aktion, schaltet nie hart aus
# und protokolliert jede Änderung. `ctx.capabilities.query(GuestOps)` bindet Änderungen an die aktive Freigabe für
# diesen Gast ab MEDIUM, Zurücksetzen nur an HIGH. Der Anbieter muss in `requires` stehen.
@runtime_checkable
class GuestOps(Protocol):
    """Begrenzte Eingriffe in Gäste eines Hypervisors: Zustand lesen, Update-Snapshots, Starten, Herunterfahren."""

    async def guest_info(self, host: Host) -> GuestInfo | None:
        pass

    async def snapshots(self, host: Host) -> list[GuestSnapshot] | GuestReadError:
        """Snapshots ohne den Pseudo-Eintrag des laufenden Zustands; `GuestReadError` bei einem Lesefehler."""

    async def storage_free(self, host: Host) -> StorageFree | None:
        """`None`, wenn der Platz nicht zu ermitteln ist."""

    async def busy(self, host: Host) -> str | GuestReadError | None:
        """Ein Satz bei laufender Sicherung oder Gast-Aufgabe, `None` bei freiem Knoten, `GuestReadError` bei Lesefehlern."""

    async def snapshot_and_wait(self, host: Host, name: str, timeout_s: float) -> GuestResult:
        """Legt den Snapshot an und meldet Erfolg erst, wenn die Aufgabe mit `OK` endete und der Snapshot gelistet ist.
        Läuft sie länger als `timeout_s`, ist das ein Fehler."""

    async def delete_snapshot(self, host: Host, name: str) -> GuestResult:
        pass

    async def power(self, host: Host, action: str, timeout_s: float) -> GuestResult:
        """`action` ist `start` oder `shutdown`; hartes Ausschalten gibt es nicht."""

    async def rollback_and_restore(self, host: Host, name: str, restore_power: str) -> GuestResult:
        """Rollt auf den Snapshot zurück und bringt den Gast danach in den Zustand `restore_power` (`running` oder
        `stopped`)."""


ALL_CAPABILITIES: tuple[type, ...] = (
    HostProvider,
    HostReachabilityProvider,
    MetricsProvider,
    ActionExecutor,
    TerminalTarget,
    ScopedTerminalTarget,
    ConsoleTarget,
    FileSource,
    FileSourceProvider,
    FilePlaceProvider,
    AppSuggestionProvider,
    AIProvider,
    NotificationChannel,
    ServiceCatalog,
    BackupProvider,
    SearchProvider,
    CommandRunner,
    ConnectionReceiver,
    ConnectionReceiverWithSecretConfirmation,
    GuestOps,
)
"""Der Kern iteriert hierüber, um zu erkennen, welche Capability eine Registrierung
erfüllt. Neue Protokolle müssen hier eingetragen werden, sonst sieht der Loader sie nicht."""
