"""Virenschutz-Ablauf: Scans ausführen, Funde speichern und in Quarantäne verschieben, Härtungs-Audits, Schutzstatus."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from asyncssh import ChannelOpenError, ConnectionLost
from nodvard_sdk import Notification, Severity, current_job_is_shutting_down
from nodvard_sdk.errors import ActionBlocked, HostUnreachable
from sqlalchemy import and_, case, delete, func, or_, select, text, true, update
from sqlalchemy.orm import aliased

from . import antivirus as av
from . import audit_job as aj
from . import detached as dt
from . import protection
from . import realtime as rt
from .history import occurrences_of
from .hostscope import host_scope
from .ids import EXT_ID, LOGGER, SOC_PATH
from .lynis_text import lynis_help
from .models import (
    ACTIVE_FINDING_STATUSES,
    AuditRecord,
    BaselineRecord,
    FindingRecord,
    FindingRevisionRecord,
    IncidentRecord,
    ScanRecord,
    SecurityEventRecord,
    _advance_finding_revision,
)
from .patching import (
    auto_update_hosts,
    last_run_status,
    load_baseline,
    load_baselines,
    load_update_states,
    no_auto_reboot,
    save_baseline,
    schedule_zone,
)
from .steps import MINUTE_STEPS, minute_step

if TYPE_CHECKING:
    from nodvard_sdk import Actor, ExtensionContext, Host

SCAN_TIMEOUTS = {"quick": 60 * 60, "deep": 4 * 60 * 60, "watch": 5 * 60, "custom": 60 * 60}
STATUS_TIMEOUT = 20
STATUS_CHECK_FAILED = "Statusabfrage fehlgeschlagen."
# Härtungs-Audit (`audit_job.py`): Obergrenze je Lauf auf dem Server (`timeout` dort). Ist ein Lauf danach noch nicht zu
# Ende (`timeout` fehlt oder half nicht), beendet ihn das Dashboard nach der Frist selbst (`audit_job.stop_command`).
AUDIT_LIMIT_S = aj.LIMIT_S
AUDIT_STOP_GRACE_S = 5 * 60
AUDIT_LAUNCH_TIMEOUT_S = 90  # Ordner anlegen, Lauf abkoppeln, bis 5 s auf die pid warten
AUDIT_POLL_INTERVAL_S = 30
AUDIT_POLL_TIMEOUT_S = 30
AUDIT_STOP_TIMEOUT_S = 60
AUDIT_UNKNOWN_GRACE_S = 60  # so lange darf ein gerade gestarteter Lauf auf dem Server noch "unbekannt" sein
AUDIT_REACH_GRACE_S = 3 * 60  # nach einem gescheiterten Start: so lange muss sich der Server wenigstens einmal melden
AUDIT_RESUME_DELAY_S = 5  # nach dem Start des Dashboards kurz warten, bis Netz und SSH da sind
# Stand eines laufenden (oder wartenden) Audits je Server in der Baselines-Tabelle (`<host_id>:audit_run`): überdauert einen
# Neustart. Ist der Lauf fertig, steht das Ergebnis in `AuditRecord` (gleiche ID) und die Zeile ist weg.
AUDIT_STATE_KIND = "audit_run"
_AUDIT_ID_RE = re.compile(r"^audit_[0-9a-f]{16}$")
# Das Hilfsskript prüft die Datei vorher selbst; ohne clamd lädt clamscan dafür die ganze Datenbank (auf einem
# kleinen Rechner gut eine Minute).
QUARANTINE_TIMEOUT = 300
# Ohne Rückmeldung kann das Verschieben auf dem Server weiterlaufen (ClamAV prüft die Datei zweimal):
# so lange und so oft nachsehen, ob sie in der Quarantäne ankommt.
QUARANTINE_FOLLOW_S = 20 * 60
QUARANTINE_FOLLOW_INTERVAL_S = 30
QUARANTINE_STATE_TIMEOUT = 60
MAX_PARALLEL = 3
# So lange wartet ein Scan (nicht der Wächter) auf die Sperre des Servers (`av.guard_command`): etwas länger, als ein
# Wächter-Lauf höchstens dauert.
SCAN_LOCK_WAIT_S = SCAN_TIMEOUTS["watch"] + 60
# Obergrenze für das Fenster des Wächters (`_watch_minutes`), damit er nach langer Pause nicht die letzten Tage prüft.
WATCH_MAX_WINDOW_MIN = 6 * 60
# Setzt der Wächter so lange aus, dass sein Fenster die Grenze erreicht, gehen Dateien ungeprüft verloren: Dann gibt es
# eine sichtbare Fehlerzeile (höchstens eine je `WATCH_MAX_WINDOW_MIN`), sonst bliebe unbemerkt, dass der Wächter nicht
# mehr läuft (Sperre dauerhaft belegt: toter Netzlaufwerk-Scan, fehlendes `timeout`).
_WATCH_MAX_WINDOW_TEXT = av.duration_text(WATCH_MAX_WINDOW_MIN * 60)
WATCH_BLOCKED_MESSAGE = (
    f"Der Echtzeit-Wächter konnte seit etwa {_WATCH_MAX_WINDOW_TEXT} nicht prüfen: Auf dem Server lief die ganze Zeit ein "
    f"anderer Scan, oder einer hängt dort. Dateien, die vor mehr als {_WATCH_MAX_WINDOW_TEXT} geändert wurden, prüft der "
    "Wächter nicht mehr nach. Sieh auf dem Server nach, ob ein Scan hängt (zum Beispiel an einem Netzlaufwerk, das nicht mehr "
    "erreichbar ist), und starte danach einen Schnellscan."
)

PENTEST_SYSTEMS = frozenset({"kali", "parrot", "blackarch"})
_PENTEST_COMMON_FOLDERS = (
    "/usr/share/exploitdb", "/usr/share/webshells", "/usr/share/hoaxshell", "/usr/share/phpsploit",
    "/usr/share/isr-evilgrade", "/usr/share/b374k",
)
PENTEST_TOOL_FOLDERS = {
    "kali": (*_PENTEST_COMMON_FOLDERS, "/usr/share/exploitdb-bin-sploits/bin-sploits"),
    "parrot": _PENTEST_COMMON_FOLDERS,
    "blackarch": _PENTEST_COMMON_FOLDERS,
}
PENTEST_EXCLUDES_KIND = "pentest_tool_excludes"
PENTEST_EXCLUDED_NOTE = "Werkzeug-Ordner {folder} ist auf diesem Pentest-System von den Scans ausgenommen."
PENTEST_EXCLUDED_NOTES = frozenset(
    PENTEST_EXCLUDED_NOTE.format(folder=folder)
    for folders in PENTEST_TOOL_FOLDERS.values() for folder in folders
)
_FOLDER_MISSING = "Der Ordner ist auf dem Server nicht vorhanden."
_PENTEST_SSH_CHANGED = "Das SSH-Ziel hat sich geändert oder sein Schlüssel ist unbekannt. Bitte prüfe den Zugang und versuche es erneut."
_PENTEST_INTERVAL_REQUIRED = (
    "Bitte schalte den Echtzeit-Wächter zuerst auf Intervall, ändere die Werkzeug-Ausnahmen "
    "und schalte Echtzeit danach wieder ein."
)
_REALTIME_EXCLUDES_STALE = (
    "Der SSH-Zugang hat sich geändert. Shield prüft im Intervall. "
    "Bitte wende die Echtzeit-Konfiguration erneut an."
)

# Ein Lauf, dessen Fund-Zeilen nicht verlässlich lesbar waren (`ScanResult.unreliable`): Hinweis am Scan, Notiz an jedem
# Fund und Text der Push-Meldung. Unsichere Funde werden nicht automatisch verschoben.
UNRELIABLE_HINT = (
    f"{av.AMBIGUOUS_FINDINGS_HINT} "
    "Diese unsicheren Funde wurden nicht automatisch verschoben – bitte auf dem Server nachsehen."
)
ABORTED_NOTE = "Der Scan wurde abgebrochen, bevor er fertig war."
_ABORT_PATH_HINT = "Der Pfad ist deshalb nicht gesichert: Bitte vor dem Verschieben auf dem Server nachsehen."
_NOTE_SEPARATOR = "\n\n"
UNRELIABLE_NOTE = (
    "Der Pfad ist nicht gesichert: Die Ausgabe von ClamAV war nicht eindeutig lesbar (zum Beispiel ein "
    "Zeilenumbruch im Dateinamen). Bitte vor dem Verschieben auf dem Server nachsehen."
)

REALTIME_LOG_BROKEN = "Das Protokoll des Echtzeit-Wächters kam nicht vollständig zurück."
NO_EXECUTE_NOTE = (
    "Nicht automatisch in die Quarantäne verschoben: Wer diesen Scan gestartet hat, darf keine Befehle auf Servern "
    "ausführen. Bitte von jemandem mit diesem Recht prüfen und verschieben lassen."
)
_REALTIME_UNCHECKED_REASON = "Der Fund aus dem Protokoll des Echtzeit-Wächters konnte nicht noch einmal geprüft werden."
# Frühere Fassung, steht noch in gespeicherten Notizen.
_REALTIME_UNCHECKED_REASONS = (
    _REALTIME_UNCHECKED_REASON,
    "clamd konnte den Fund aus dem Protokoll des Echtzeit-Wächters nicht noch einmal prüfen.",
)
REALTIME_UNCHECKED = (
    f"{_REALTIME_UNCHECKED_REASON} Ungeprüfte Funde werden nicht automatisch verschoben. Bitte auf dem Server nachsehen."
)
REALTIME_UNREADABLE = (
    "Im Protokoll des Echtzeit-Wächters stehen {count} Fund-Zeile(n), die Nodvard Deck nicht lesen kann. Bitte auf dem "
    "Server in /var/log/clamav/nodvard-onaccess.log nachsehen."
)
REALTIME_OUTSIDE = (
    "Der Echtzeit-Wächter meldet einen Fund außerhalb der eingestellten Ordner oder in einer Ausnahme. "
    "Dieser Fund wird nicht automatisch verschoben. Bitte sieh auf dem Server nach."
)

_QUARANTINE_FAILURE_PREFIX = "Quarantäne fehlgeschlagen: "
QUARANTINE_NO_ANSWER = "Nach {duration} kam keine Rückmeldung vom Server."
QUARANTINE_FOLLOWING = (
    "Die Datei kann trotzdem noch in die Quarantäne kommen, das Verschieben läuft auf dem Server womöglich weiter. "
    "Deck sieht bis {until} Uhr nach und trägt das Ergebnis hier ein."
)
QUARANTINE_FOLLOWING_MARK = QUARANTINE_FOLLOWING.split("{until}")[1]
QUARANTINE_STILL_FOLLOWING = (
    "Deck sieht noch bis {until} Uhr nach, ob die Datei vom letzten Versuch in die Quarantäne kam – erst danach ist ein "
    "neuer Versuch möglich."
)
QUARANTINE_STILL_RUNNING = "Für diesen Fund läuft gerade schon ein Versuch – bitte warten, bis er fertig ist."
QUARANTINE_LATE_ABSENT = (
    "Quarantäne fehlgeschlagen: Der Server hat nicht rechtzeitig geantwortet, und die Datei ist auch danach nicht in "
    "der Quarantäne angekommen. Bitte erneut versuchen."
)
QUARANTINE_LATE_CHECKING = (
    f"Die Datei liegt noch im Prüfordner der Quarantäne ({av.QUARANTINE_DIR}/{av.CHECK_DIR_NAME}). Bitte auf dem Server "
    "nachsehen."
)
RESTORED_ELSEWHERE = "Zurückgelegt an den hinterlegten Ort {place} (laut Fund: {path})."
FOLDER_EXCLUDED_NOTE = "Der Ordner {folder} ist auf allen Servern von den Scans ausgenommen."
RESTORED_ELSEWHERE_MARK = RESTORED_ELSEWHERE.split("{place}")[0]
QUARANTINE_LATE_UNKNOWN = (
    f"Ob die Datei in die Quarantäne kam, ließ sich nicht feststellen. Bitte auf dem Server unter {av.QUARANTINE_DIR} "
    "und am ursprünglichen Ort nachsehen."
)


def _is_folder_note(note: str, template: str = FOLDER_EXCLUDED_NOTE) -> bool:
    head, _, tail = template.partition("{folder}")
    note = note.rsplit("\n", 1)[-1]
    return note.startswith(head) and note.endswith(tail)


def _without_folder_note(note: str | None) -> str | None:
    if note and any(_is_folder_note(note, template) for template in (FOLDER_EXCLUDED_NOTE, PENTEST_EXCLUDED_NOTE)):
        return note.rpartition("\n")[0] or None
    return note


def _with_folder_note(note: str | None, folder_note: str) -> str:
    return f"{note}\n{folder_note}" if note else folder_note


def _exclusion_folders(settings: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        folder for path in settings.get("exclude_paths") or []
        if av.scan_exclude_regex(path) and (folder := av.exclude_folder(path)) is not None
    )


def _matching_folder(path: str, folders: tuple[str, ...]) -> str | None:
    return next((folder for folder in folders if path == folder or path.startswith(folder + "/")), None)


def _is_path_unsure_note(part: str) -> bool:
    if part.startswith((UNRELIABLE_NOTE, ABORTED_NOTE, REALTIME_LOG_BROKEN, *_REALTIME_UNCHECKED_REASONS)):
        return True
    scan_hints = (av.SCAN_CLAMD_INCOMPLETE_MESSAGE, av.SCAN_ROOT_UNAVAILABLE_MESSAGE, av.CLAMD_UNCONFIRMED_HINT)
    # Ein Schnellscan kann den Abschnitt vor die gespeicherte Meldung setzen.
    return part.startswith(scan_hints) or (
        part.startswith("Ordner ") and any(hint in part for hint in scan_hints)
    )


def _path_unsure(note: str | None) -> bool:
    return bool(note and any(_is_path_unsure_note(part) for part in note.split(_NOTE_SEPARATOR)))


KIND_LABEL = {"quick": "Schnellscan", "deep": "Tiefenscan", "watch": "Echtzeit-Wächter", "custom": "Scan"}
# Die "großen" Scans: je Server läuft höchstens einer davon, und der Minuten-Wächter wartet, bis er fertig ist
# (jeder clamscan lädt die ganze Datenbank, ~1 GB RAM).
BIG_SCAN_KINDS = ("quick", "deep", "custom")

_log = logging.getLogger(LOGGER)

# Scans und Update-Läufe leben als Hintergrund-Task im Prozess: Nach einem Neustart kommt ein abgebrochener Lauf nie zurück.
RESTART_REASON = "Nodvard Deck wurde neu gestartet."
_CONNECTION_ABORT = "Die Verbindung zum Server ist abgebrochen"
CONNECTION_REASON = f"{_CONNECTION_ABORT}."
ABORTED_BY_RESTART = f"Abgebrochen. Grund: {RESTART_REASON}"
SCAN_ABORTED_BY_RESTART = f"{ABORTED_BY_RESTART} Der Scan auf dem Server kann noch laufen."
SCAN_START_ERROR_PREFIX = "Scan nicht gestartet. "
SCAN_NOT_STARTED = f"{SCAN_START_ERROR_PREFIX}Der Server hat die SSH-Anfrage zum Start nicht bestätigt."
SCAN_CONNECTION_NOT_STARTED = f"{SCAN_START_ERROR_PREFIX}{CONNECTION_REASON}"
_LEGACY_ABORTED_BY_RESTART = "Abgebrochen – Dashboard wurde neu gestartet"
ABORTED_BY_USER = "Abgebrochen. Der Scan auf dem Server kann noch laufen."


# Grenzen wie in settings.schema.json. Ein älter gespeicherter Wert (0, -5, 5000) landete sonst im Befehl; über 1000 MB
# läge `--max-scansize` (das Vierfache) jenseits dessen, was ClamAV annimmt.
def max_filesize_mb(settings: dict[str, Any]) -> int:
    return max(1, min(1000, int(settings.get("max_filesize_mb") or 50)))


def scan_timeout(kind: str, settings: dict[str, Any]) -> int:
    if kind == "quick":
        return max(20, min(240, int(settings.get("quick_scan_timeout_min") or 60))) * 60
    return deep_scan_timeout_s(settings) if kind == "deep" else SCAN_TIMEOUTS.get(kind, 3600)


def watch_interval_min(settings: dict[str, Any]) -> int:
    return minute_step(int(settings.get("watch_interval_min") or 10), 2)


def deep_scan_timeout_s(settings: dict[str, Any]) -> int:
    return max(1, min(168, int(settings.get("deep_scan_timeout_hours") or 4))) * 60 * 60


def _unreliable_hint(parsed: av.ScanResult) -> str:
    """Hinweistext zu ungeprüften Dateien oder unsicheren Funden."""
    batch_saved = parsed.watch_batch is not None
    if parsed.hint:
        if parsed.skipped:
            skipped = av.skipped_message(
                parsed.skipped, batch_saved=batch_saved, scan_failed=parsed.section_incomplete,
            )
            if skipped not in parsed.hint:
                return f"{parsed.hint} {skipped}"
        return parsed.hint
    if not parsed.skipped:
        return UNRELIABLE_HINT
    if not parsed.paths_unsure:
        return av.skipped_message(parsed.skipped, moved=True, batch_saved=batch_saved)
    return f"{av.skipped_message(parsed.skipped, batch_saved=batch_saved)} {UNRELIABLE_HINT}"


def _section_reason(part: av.ScanResult) -> str:
    if part.error and part.hint and part.error in part.hint:
        return part.hint
    return " ".join(dict.fromkeys(filter(None, (part.error, part.hint)))) or "Der Abschnitt wurde nicht vollständig geprüft."


def _unsure_note(parsed: av.ScanResult, previous_note: str | None = None) -> str:
    """Notiz am Fund, wenn der Pfad nicht gesichert ist."""
    if not parsed.aborted:
        return parsed.hint or UNRELIABLE_NOTE
    reason = f" Grund: {parsed.abort_reason}" if parsed.abort_reason else " Der Grund ist unbekannt."
    note = f"{ABORTED_NOTE}{reason}"
    if previous_note != UNRELIABLE_NOTE:
        path_hint = UNRELIABLE_NOTE if parsed.ambiguous_output else _ABORT_PATH_HINT
        note = f"{note} {path_hint}"
    return f"{note}{_NOTE_SEPARATOR}{previous_note}" if previous_note else note


def _without_scan_abort(note: str | None) -> str | None:
    if note and note.startswith(ABORTED_NOTE):
        return note.partition(_NOTE_SEPARATOR)[2] or None
    return note


def _without_resolved_scan_notes(note: str | None) -> str | None:
    if not note:
        return None
    return _NOTE_SEPARATOR.join(
        part for part in note.split(_NOTE_SEPARATOR)
        if part != REALTIME_OUTSIDE and not _is_path_unsure_note(part)
    ) or None


def _with_unclear_refind_warning(note: str | None, warning: str) -> str:
    if not note:
        return warning
    if warning in note:
        return note
    if not note.startswith(ABORTED_NOTE):
        return f"{warning}{_NOTE_SEPARATOR}{note}"
    abort, separator, rest = note.partition(_NOTE_SEPARATOR)
    abort = abort.removesuffix(f" {_ABORT_PATH_HINT}")
    return f"{abort} {warning}{separator}{rest}"


def _with_quarantine_follow_result(note: str | None, result: str) -> str:
    if not note:
        return result
    parts = note.split(_NOTE_SEPARATOR)
    following = QUARANTINE_FOLLOWING_MARK in note
    for index, part in enumerate(parts):
        if (
            QUARANTINE_FOLLOWING_MARK in part
            or (following and part.startswith(f"{_CONNECTION_ABORT} ("))
            or part in (QUARANTINE_LATE_CHECKING, QUARANTINE_LATE_UNKNOWN)
            or part.startswith(_QUARANTINE_FAILURE_PREFIX)
        ):
            # Scan-Hinweise stehen davor, der Quarantänetext am Ende kann Leerzeilen enthalten.
            return _NOTE_SEPARATOR.join([*parts[:index], result])
    if result in parts:
        return note
    return f"{note}{_NOTE_SEPARATOR}{result}"


def _now() -> datetime:
    return datetime.now(UTC)


def watcher_matches_ssh_target(state: dict[str, Any], identity: str | None) -> bool:
    """Vergleicht Adresse, Port und Server-Schlüssel unabhängig vom SSH-Zugang."""
    saved = state.get("ssh_identity")
    return (
        isinstance(saved, str) and bool(saved) and identity is not None
        and saved.partition(".")[0] == identity.partition(".")[0]
    )


def _ts(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def scan_outcome(statuses: dict[str, int] | None) -> str | None:
    """Zeigt bei einem befallenen Scan zuerst offene Funde, Quarantäne und Ordnerausschlüsse."""
    if not statuses:
        return None
    if statuses.get("detected"):
        return "open"
    if statuses.get("quarantined"):
        return "quarantined"
    if statuses.get("excluded"):
        return "excluded"
    if statuses.get("ignored") or statuses.get("restored"):
        return "accepted"
    return "cleaned"


def scan_out(r: ScanRecord, *, show_output: bool) -> dict[str, Any]:
    return {
        "id": r.id, "host_id": r.host_id, "host_name": r.host_name, "kind": r.kind, "kind_label": KIND_LABEL.get(r.kind, r.kind),
        "paths": r.paths, "trigger": r.trigger, "status": r.status, "files_scanned": r.files_scanned,
        "infected": r.infected, "error": r.error if show_output else None,
        "output_tail": r.output_tail if show_output else None, "output_hidden": not show_output,
        "progress": r.output_tail if show_output and r.kind == "quick" and r.status == "running" else None,
        "started_at": _ts(r.started_at), "finished_at": _ts(r.finished_at),
    }


def finding_out(r: FindingRecord) -> dict[str, Any]:
    return {
        "id": r.id, "scan_id": r.scan_id, "host_id": r.host_id, "host_name": r.host_name, "path": r.path,
        "signature": r.signature, "status": r.status, "quarantine_path": r.quarantine_path, "note": r.note,
        "detected_at": _ts(r.detected_at), "status_changed_at": _ts(r.status_changed_at),
    }


def audit_out(r: AuditRecord, *, show_output: bool) -> dict[str, Any]:
    return {
        "id": r.id, "host_id": r.host_id, "host_name": r.host_name, "status": r.status,
        "hardening_index": r.hardening_index, "warnings": r.warnings, "suggestions": r.suggestions,
        "error": r.error if show_output else None, "output_hidden": not show_output, "created_at": _ts(r.created_at),
        # Deutsche Texte zu den bekannten Lynis-Kennungen dieses Audits (lynis_text.py), nach Kennung.
        "help": lynis_help([*(r.warnings or []), *(r.suggestions or [])]),
    }


def audit_run_out(state: dict[str, Any]) -> dict[str, Any]:
    """Ein laufendes Audit für die Seite: `requested_at`, `started_at` (None bis zum Start), Auslöser und `waiting`
    (wartet auf einen freien Platz, es laufen schon `MAX_PARALLEL` andere)."""
    return {
        "run_id": state.get("run_id"), "requested_at": state.get("requested_at"), "started_at": state.get("started_at"),
        "trigger": state.get("trigger"), "waiting": bool(state.get("waiting")),
    }


def _valid_audit_state(data: Any) -> bool:
    return (
        isinstance(data, dict) and isinstance(data.get("run_id"), str) and bool(_AUDIT_ID_RE.match(data["run_id"]))
        and isinstance(data.get("requested_at"), int | float)
        and (data.get("started_at") is None or isinstance(data.get("started_at"), int | float))
    )


class ExcludeRefused(Exception):
    """Der Ordner darf nicht ausgenommen werden; die Meldung nennt den Grund."""


class _QuarantineExcluded(Exception):
    """Der Ordnerausschluss verhindert die automatische Quarantäne."""


def _mount_points(mountinfo: str) -> list[str]:
    """Einhängepunkte aus `/proc/self/mountinfo`, Oktal-Escapes (\\040 für Leerzeichen) aufgelöst."""
    points = []
    for line in mountinfo.splitlines():
        fields = line.split(" ")
        if len(fields) > 4:
            points.append(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4]))
    return points


class Defender:
    def __init__(self, ctx: ExtensionContext) -> None:
        self._ctx = ctx
        self._running: dict[tuple[str, str], str] = {}  # (host_id, kind) → scan_id
        self._protection_changing: set[str] = set()
        self._status_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._readiness_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        # Seit wann der Minuten-Wächter wegen eines anderen Scans aussetzt, solange noch keine Zeile vorliegt.
        self._watch_busy_since: dict[str, datetime] = {}
        self._section_scans: set[str] = set()
        self._watch_deferred_since: dict[str, datetime] = {}
        # Laufende (oder wartende) Audits je Server, derselbe Stand wie in der Baselines-Tabelle (`AUDIT_STATE_KIND`).
        self._audits: dict[str, dict[str, Any]] = {}
        # Höchstens so viele Audits starten gleichzeitig (Server auf derselben Hardware, z. B. VMs eines Proxmox).
        self._audit_slots = asyncio.Semaphore(MAX_PARALLEL)
        self._audit_tasks: set[asyncio.Future[Any]] = set()
        # Funde, bei denen nach einer Zeitüberschreitung noch nachgesehen wird, ob sie in die Quarantäne kamen.
        self._quarantine_follow: dict[str, tuple[asyncio.Future[Any], str]] = {}
        self._quarantining: set[str] = set()  # Funde, deren Verschieben gerade läuft: ein zweiter Klick wartet
        self._exclusions_lock = asyncio.Lock()
        self._synced_folders: tuple[str, ...] | None = None
        # Beim Start aus der Datenbank geholte Audits, die `resume_audits` weiter abfragt.
        self._audits_to_resume: list[tuple[str, dict[str, Any]]] = []

    # --- Ziele -----------------------------------------------------------------

    async def _settings(self) -> dict[str, Any]:
        return await self._ctx.settings.get()

    async def settle_auto_quarantine(self) -> bool | None:
        """Speichert den Schalter einmalig: an, wo Shield schon gearbeitet hat (bisheriger Standard), sonst aus."""
        if "auto_quarantine" in await self._settings():
            return None
        # Nur eigene Daten zählen: Einstellungen lassen sich auch speichern, bevor Shield je eingeschaltet war.
        used = False
        async with self._ctx.db.session() as session:
            for model in (ScanRecord, FindingRecord, AuditRecord, BaselineRecord, SecurityEventRecord, IncidentRecord):
                if (await session.execute(select(model.id).limit(1))).first() is not None:
                    used = True
                    break
        await self._ctx.settings.update("auto_quarantine", lambda current: used if current is None else current)
        return used

    async def target_hosts(self) -> list[Host]:
        """Alle verwalteten Linux-Server mit Zugangsdaten; optional nur mit Markierung."""
        settings = await self._settings()
        tag = (settings.get("av_host_tag") or "").strip() or None
        hosts = await self._ctx.hosts.list(tag=tag)
        return [h for h in hosts if h.os_family == "linux" and h.is_managed and h.has_credential]

    # --- Scans -----------------------------------------------------------------

    def is_running(self, host_id: str, kind: str) -> bool:
        return (host_id, kind) in self._running

    def _big_scan_running(self, host_id: str) -> bool:
        return any(self.is_running(host_id, k) for k in BIG_SCAN_KINDS)

    @contextlib.contextmanager
    def protection_change(self, host_id: str) -> Iterator[None]:
        """Hält Werkzeug-Ausnahmen und Echtzeit-Umschaltungen je Server bis zum Speichern auseinander."""
        if host_id in self._protection_changing:
            raise ExcludeRefused("Auf diesem Server wird der Virenschutz gerade umgestellt. Bitte warte einen Moment.")
        self._protection_changing.add(host_id)
        try:
            yield
        finally:
            self._protection_changing.discard(host_id)

    async def abort_interrupted_scans(self) -> int:
        """Beim Start: Scans, die beim letzten Beenden noch liefen, als abgebrochen markieren (sonst "läuft" ewig)."""
        async with self._ctx.db.session() as session:
            result = await session.execute(
                update(ScanRecord).where(ScanRecord.status == "running")
                .values(status="error", error=SCAN_ABORTED_BY_RESTART, finished_at=_now())
            )
            return result.rowcount or 0

    async def start_scans(
        self, hosts: list[Host], kind: str, *, paths: list[str] | None, trigger: str, wait: bool = False,
        auto_quarantine: bool = True, watch_between_sections: bool = False,
    ) -> list[str]:
        """Legt je Server einen Scan an; `wait=True` wartet bis zum gespeicherten Ergebnis.

        `auto_quarantine=False` lässt Funde liegen, auch wenn die Einstellung sie sonst sofort verschiebt."""
        settings = await self._settings()
        if paths is None:
            paths = {
                "quick": settings.get("quick_scan_paths") or av.QUICK_PATHS,
                "deep": settings.get("deep_scan_paths") or av.DEEP_PATHS,
                "watch": settings.get("watch_paths") or av.WATCH_PATHS,
            }.get(kind, av.QUICK_PATHS)
        ids: list[str] = []
        todo: list[tuple[Host, str]] = []
        watch_window = watch_interval_min(settings) + 2 if kind == "watch" else None
        async with self._ctx.db.session() as session:
            for host in hosts:
                if host.id in self._protection_changing or self.is_running(host.id, kind):
                    continue
                between_sections = kind == "watch" and watch_between_sections and host.id in self._section_scans
                if kind != "watch" and self._big_scan_running(host.id):
                    continue
                if between_sections and not settings.get("realtime_enabled", True):
                    continue
                scan_id = _new_id("scan")
                session.add(ScanRecord(
                    id=scan_id, host_id=host.id, host_name=host.display_name or host.name, kind=kind,
                    paths=list(paths), trigger=trigger, status="running", infected=0, started_at=_now(),
                    watch_window_min=watch_window, watch_complete=False if kind == "watch" else None,
                ))
                self._running[host.id, kind] = scan_id
                ids.append(scan_id)
                todo.append((host, scan_id))
        if todo:
            run = self._run_many(todo, kind, list(paths), auto_quarantine, watch_between_sections)
            if wait:
                await run
            else:
                asyncio.ensure_future(run)
        return ids

    async def _run_many(
        self, todo: list[tuple[Host, str]], kind: str, paths: list[str], auto_quarantine: bool = True,
        watch_between_sections: bool = False,
    ) -> None:
        sem = asyncio.Semaphore(MAX_PARALLEL)

        async def one(host: Host, scan_id: str) -> None:
            try:
                async with sem:
                    await self._run_scan(host, scan_id, kind, paths, auto_quarantine, watch_between_sections)
            finally:
                self._running.pop((host.id, kind), None)

        try:
            await asyncio.gather(*(one(h, s) for h, s in todo), return_exceptions=True)
        except asyncio.CancelledError:
            from nodvard_deck.core.scheduler import get_scheduler_service

            restarting = current_job_is_shutting_down() or get_scheduler_service().is_shutting_down
            error = SCAN_ABORTED_BY_RESTART if restarting else ABORTED_BY_USER
            async with self._ctx.db.session() as session:
                await session.execute(
                    update(ScanRecord).where(ScanRecord.id.in_([s for _, s in todo]), ScanRecord.status == "running")
                    .values(status="error", error=error, finished_at=_now())
                )
            raise
        await self._ctx.ws.broadcast("defender", {"scans": [s for _, s in todo]})

    @staticmethod
    async def _drop_previous_capped_watch_row(session: Any, scan: ScanRecord) -> None:
        """Entfernt die vorige reine Limitmeldung, wenn kein Stapelfortschritt verloren geht."""
        previous = (await session.execute(
            select(ScanRecord).where(
                ScanRecord.host_id == scan.host_id, ScanRecord.kind == "watch", ScanRecord.id != scan.id,
            )
            .order_by(ScanRecord.started_at.desc()).limit(1)
        )).scalar_one_or_none()
        if (previous is not None and previous.status == "error" and (previous.error or "").startswith(av.SKIPPED_PREFIX)
                and (previous.watch_batch is None or scan.watch_batch is not None)):
            await session.delete(previous)

    async def _watch_minutes(self, host_id: str, scan_id: str, interval_min: int) -> int:
        """Sucht ab dem letzten vollständigen Lauf oder holt das erste ausgefallene Fenster nach."""
        base = interval_min + 2
        lookback = 2
        history = select(ScanRecord.started_at).where(
            ScanRecord.host_id == host_id, ScanRecord.kind == "watch", ScanRecord.id != scan_id,
        )
        incomplete = or_(
            ScanRecord.error.in_((SCAN_ABORTED_BY_RESTART, _LEGACY_ABORTED_BY_RESTART,
                                  ABORTED_BY_USER, WATCH_BLOCKED_MESSAGE)),
            ScanRecord.error.startswith(SCAN_START_ERROR_PREFIX),
            ScanRecord.error.startswith("Zeitüberschreitung:"),
            ScanRecord.error.startswith("Der Scan wurde abgebrochen"),
            ScanRecord.error.contains(av.SCAN_REST_UNCHECKED),
            ScanRecord.error.contains(av.SKIPPED_PREFIX),
            *(ScanRecord.error.contains(error) for error in av.SCAN_MEMORY_ERRORS),
        )
        async with self._ctx.db.session() as session:
            last = (await session.execute(
                history.where(
                    ScanRecord.status != "running", ScanRecord.start_failed.is_(False),
                    or_(
                        ScanRecord.watch_complete.is_(True),
                        and_(ScanRecord.watch_complete.is_(None), or_(ScanRecord.error.is_(None), ~incomplete)),
                    ),
                )
                .order_by(ScanRecord.started_at.desc()).limit(1)
            )).scalar_one_or_none()
            if last is None:
                first = (await session.execute(
                    history.add_columns(ScanRecord.watch_window_min).order_by(ScanRecord.started_at).limit(1)
                )).one_or_none()
                if first is None:
                    last = self._watch_deferred_since.get(host_id) or self._watch_busy_since.get(host_id)
                    if last is None:
                        return base
                    lookback = base
                else:
                    last, saved_window = first
                    # Ohne gespeicherten Wert deckt das größte einstellbare Intervall auch ältere Läufe ab.
                    lookback = saved_window if saved_window is not None else MINUTE_STEPS[-1] + 2
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        since = int(max(0.0, (_now() - last).total_seconds()) // 60) + lookback
        return min(max(base, since), WATCH_MAX_WINDOW_MIN)

    async def _watch_batch(self, host_id: str) -> str | None:
        async with self._ctx.db.session() as session:
            return (await session.execute(
                select(ScanRecord.watch_batch).where(
                    ScanRecord.host_id == host_id, ScanRecord.kind == "watch", ScanRecord.watch_batch.is_not(None),
                ).order_by(ScanRecord.started_at.desc()).limit(1)
            )).scalar_one_or_none()

    async def _recently_blocked(self, host_id: str, scan_id: str) -> bool:
        """Gab es für diesen Server in den letzten `WATCH_MAX_WINDOW_MIN` Minuten schon `WATCH_BLOCKED_MESSAGE`?"""
        async with self._ctx.db.session() as session:
            row = (await session.execute(
                select(ScanRecord.id)
                .where(ScanRecord.host_id == host_id, ScanRecord.kind == "watch", ScanRecord.id != scan_id,
                       ScanRecord.error == WATCH_BLOCKED_MESSAGE,
                       ScanRecord.started_at >= _now() - timedelta(minutes=WATCH_MAX_WINDOW_MIN))
                .limit(1)
            )).scalar_one_or_none()
        return row is not None

    async def _run_scan(
        self, host: Host, scan_id: str, kind: str, paths: list[str], auto_quarantine: bool = True,
        watch_between_sections: bool = False,
    ) -> None:
        settings = await self._settings()
        minutes = 0
        collected = await self._collect_realtime(host, settings) if kind == "watch" else None
        if collected is not None:
            parsed, output = collected
        elif kind == "quick" and settings.get("quick_scan_sections", False):
            folders, identity = await self._pentest_tool_scope(host.id)
            settings = {**settings, "exclude_paths": [*(settings.get("exclude_paths") or []), *folders]}
            binding = {"expected_ssh_identity": identity} if folders else {}
            self._section_scans.add(host.id)
            try:
                parsed, output, minutes = await self._quick_scan(host, scan_id, paths, settings, **binding)
            finally:
                self._section_scans.discard(host.id)
        else:
            folders, identity = await self._pentest_tool_scope(host.id)
            settings = {**settings, "exclude_paths": [*(settings.get("exclude_paths") or []), *folders]}
            binding: dict[str, Any] = {"expected_ssh_identity": identity} if folders else {}
            if watch_between_sections:
                binding["watch_between_sections"] = True
            parsed, output, minutes = await self._scan_on_host(host, scan_id, kind, paths, settings, **binding)
        await self._record_scan(host, scan_id, kind, parsed, output, minutes, settings, may_quarantine=auto_quarantine)

    async def _quick_progress(self, scan_id: str, text: str, files: int | None) -> None:
        async with self._ctx.db.session() as session:
            scan = await session.get(ScanRecord, scan_id)
            if scan is not None and scan.status == "running":
                scan.output_tail = text
                scan.files_scanned = files
        await self._ctx.ws.broadcast("defender", {"scan": scan_id})

    async def _quick_scan(
        self, host: Host, scan_id: str, paths: list[str], settings: dict[str, Any],
        *, expected_ssh_identity: str | None = None,
    ) -> tuple[av.ScanResult, str, int]:
        result = av.ScanResult(status="clean", files_scanned=0)
        outputs = []
        notices = []
        if not paths:
            return av.ScanResult(status="error", error="Keine Ordner für den Schnellscan angegeben."), "", 0
        for i, path in enumerate(paths, 1):
            if host.id in self._watch_deferred_since:
                await self.start_scans([host], "watch", paths=None, trigger="schedule", wait=True, watch_between_sections=True)
            progress = f"Ordner {i} von {len(paths)}: {path}"
            await self._quick_progress(scan_id, progress, result.files_scanned)
            binding = {"expected_ssh_identity": expected_ssh_identity} if expected_ssh_identity else {}
            part, output, _ = await self._scan_on_host(host, scan_id, "quick", [path], settings, **binding)
            outputs.append(f"{progress}\n{output}")
            result.findings = list(dict.fromkeys([*result.findings, *part.findings]))
            result.infected += part.infected
            result.files_scanned = (
                result.files_scanned + part.files_scanned
                if result.files_scanned is not None and part.files_scanned is not None else None
            )
            result.errors.extend(part.errors)
            result.confirmed_paths.update(part.confirmed_paths)
            if not part.unreliable:
                result.confirmed_paths.update(path for path, _ in part.findings)
            result.unreliable |= part.unreliable
            result.paths_unsure |= part.paths_unsure
            result.ambiguous_output |= part.ambiguous_output
            result.skipped += part.skipped
            if result.infected:
                result.status = "infected"
            if part.section_incomplete:
                reason = _section_reason(part)
                notices.append(f"{progress}. {reason}")
                result.error = " ".join(notices)
                result.status = "infected" if result.infected else "error"
                result.section_incomplete = True
            elif part.status == "error" or part.aborted or part.timed_out:
                reason = _section_reason(part)
                notices.append(f"{progress}. {reason}")
                result.error = " ".join(notices)
                if av.SCAN_TIMEOUT_HELP not in result.error:
                    result.error += f" {av.SCAN_TIMEOUT_HELP}"
                result.status = "infected" if result.infected else "error"
                result.aborted = result.unreliable = result.paths_unsure = True
                result.confirmed_paths.clear()
                result.timed_out = part.timed_out
                result.abort_reason = part.abort_reason
                result.hint = f"{result.error} {av.aborted_message()}"
                break
        if result.section_incomplete and not result.aborted:
            result.hint = result.error
        return result, "\n".join(outputs)[-4000:], 0

    async def _collect_realtime(self, host: Host, settings: dict[str, Any]) -> tuple[av.ScanResult, str] | None:
        """Holt neue Funde aus dem Protokoll des Echtzeit-Wächters und prüft jeden noch einmal über clamd.

        `None`, wenn der Wächter dort nicht in Echtzeit läuft: Dann prüft dieser Lauf im Minuten-Takt."""
        state = (await load_baseline(self._ctx, host.id, rt.STATE_KIND)) or {}
        if not state.get("enabled"):
            return None
        expected = await self._realtime_tool_identity(host.id, state)
        if expected and expected != await self._ctx.hosts.ssh_identity(host.id):
            return None
        line = ((await load_baseline(self._ctx, host.id, rt.POSITION_KIND)) or {}).get("line")
        if isinstance(line, bool) or not isinstance(line, int) or not 0 <= line <= rt.MAX_LINE:
            line = 0
        command = av.via_helper(["realtime-log", str(line)], rt.log_command(line), version=av.HELPER_REALTIME_LOG_VERSION)
        binding = {"expected_ssh_identity": expected} if expected else {}
        try:
            with self._ctx.exec.read_access(host):
                res = await self._ctx.exec.run(host, rt.encode_probe(command), timeout_s=STATUS_TIMEOUT, **binding)
        except Exception as exc:  # noqa: BLE001 - wie bei einem Scan: der Fehler steht sichtbar am Lauf
            if isinstance(exc, ActionBlocked) and exc.rule == "ssh_target_changed":
                return None
            return av.ScanResult(status="error", error=_describe(exc, timeout_s=STATUS_TIMEOUT)), ""
        stdout = rt.decode_probe(res.stdout or "")
        chunk = rt.parse_log(stdout)
        if chunk is None:
            display = rt.display_text(stdout)
            if av.NO_ROOT in display.split("\n"):
                return av.ScanResult(status="error", error=av.no_root_message(display)), ""
            return av.ScanResult(status="error", error=REALTIME_LOG_BROKEN), display[-4000:]
        # Der Rückfall steht in einer eigenen Zeile (`DOWN_KIND`), nicht im Schalter: Schaltet jemand während des Laufs aus,
        # schriebe der Lauf sonst „eingeschaltet“ zurück. `changed_at` bindet ihn an genau dieses Einschalten.
        down = (await load_baseline(self._ctx, host.id, rt.DOWN_KIND)) or {}
        if not chunk.active and not chunk.lines:
            # clamonacc läuft nicht (etwa nach einem Absturz), und das Protokoll ist abgeholt: Minuten-Takt. Das zeigt
            # `/realtime/readiness`, eingeschaltet bleibt der Wächter (läuft clamonacc wieder, gilt Echtzeit).
            _log.warning("shield_realtime_inactive host=%s", host.id)
            if not down.get("since") or down.get("changed_at") != state.get("changed_at"):
                marker = {"since": _now().isoformat(), "changed_at": state.get("changed_at")}
                await save_baseline(self._ctx, host.id, rt.DOWN_KIND, marker)
            return None
        if chunk.active and down:
            await save_baseline(self._ctx, host.id, rt.DOWN_KIND, {})
        candidates = rt.found_lines(chunk.lines)
        checkable: list[str] = []
        unchecked_paths: set[str] = set()
        for path, _ in candidates:
            try:
                rt.validate_confirm_paths([path])
            except ValueError:
                unchecked_paths.add(path)
            else:
                checkable.append(path)
        confirmed, failed_paths = await self._confirm_realtime(host, checkable, **binding)
        unchecked_paths.update(failed_paths)
        if expected and expected != await self._ctx.hosts.ssh_identity(host.id):
            return None
        findings = [(path, rt.display_text(confirmed[path])) for path, _ in candidates if path in confirmed]
        confirmed_paths = set(confirmed)
        outside_watch: set[str] = set()
        if confirmed:
            watch = settings.get("watch_paths") or av.WATCH_PATHS
            exclude_paths = list(settings.get("exclude_paths") or [])
            exclude_paths.extend(await self.pentest_tool_folders(host.id, ssh_identity=expected))
            if state.get("ssh_identity") and state["ssh_identity"] == await self._ctx.hosts.ssh_identity(host.id):
                exclude_paths.extend(state.get("exclude") or [])
            exclude = [folder for path in exclude_paths if (folder := av.exclude_folder(path, allow_root=True)) is not None]
            outside_watch = {path for path, _ in findings if rt.outside_watch(path, watch, exclude)}
        findings.extend(
            (path, rt.display_text(signature)) for path, signature in candidates if path in unchecked_paths
        )
        await save_baseline(self._ctx, host.id, rt.POSITION_KIND, {"line": chunk.end})
        unsure = bool(unchecked_paths)
        unreadable = rt.unreadable_found(chunk.lines)
        parsed = av.ScanResult(
            status="infected" if findings else ("error" if unreadable else "clean"), findings=findings,
            infected=len(findings), unreliable=unsure, paths_unsure=unsure, hint=REALTIME_UNCHECKED if unsure else None,
            confirmed_paths=confirmed_paths, outside_watch=outside_watch,
            error=REALTIME_UNREADABLE.format(count=unreadable) if unreadable else None,
        )
        summary = f"Protokoll des Echtzeit-Wächters, Zeilen {chunk.start + 1} bis {chunk.end}: "
        summary += f"{len(candidates)} Fund-Zeile(n), {len(confirmed_paths)} bestätigt"
        if unchecked_paths:
            summary += f", {len(unchecked_paths)} nicht gegengeprüft"
        return parsed, rt.display_text("\n".join([summary, *chunk.lines[-50:]]))

    async def _confirm_realtime(
        self, host: Host, paths: list[str], *, expected_ssh_identity: str | None = None,
    ) -> tuple[dict[str, str], set[str]]:
        """Liefert die bestätigten Funde und die Pfade aus nicht auswertbaren Prüfgruppen."""
        confirmed: dict[str, str] = {}
        unchecked: set[str] = set()
        binding = {"expected_ssh_identity": expected_ssh_identity} if expected_ssh_identity else {}
        for i in range(0, len(paths), rt.CONFIRM_BATCH):
            batch = paths[i:i + rt.CONFIRM_BATCH]
            try:
                command = rt.encode_probe(rt.confirm_probe(batch))
            except ValueError:
                unchecked.update(batch)
                continue
            try:
                with self._ctx.exec.read_access(host):
                    res = await self._ctx.exec.run(host, command, timeout_s=SCAN_TIMEOUTS["watch"], **binding)
            except Exception:  # noqa: BLE001 - dann gilt der Fund als nicht gegengeprüft
                _log.warning("shield_realtime_confirm_failed host=%s", host.id, exc_info=True)
                unchecked.update(paths[i:])
                break
            if getattr(res, "connection_lost", False):
                unchecked.update(paths[i:])
                break
            found = rt.parse_confirm(rt.decode_probe(res.stdout or ""), batch)
            if found is None:
                unchecked.update(batch)
            else:
                confirmed.update(found)
        return confirmed, unchecked

    async def _scan_on_host(
        self, host: Host, scan_id: str, kind: str, paths: list[str], settings: dict[str, Any],
        *, expected_ssh_identity: str | None = None, watch_between_sections: bool = False,
    ) -> tuple[av.ScanResult, str, int]:
        """Der Scan oder Minuten-Lauf des Wächters auf dem Server; zurück: Ergebnis, Ausgabe, Fenster in Minuten."""
        max_mb = max_filesize_mb(settings)
        limit = scan_timeout(kind, settings)
        # Zufallsmarke je Lauf, im Befehl und bei der Auswertung dieselbe; ein Dateiname kann sie nicht erraten.
        mark = av.new_rc_mark()
        minutes = 0
        exclude = settings.get("exclude_paths") or []
        if kind == "watch":
            minutes = await self._watch_minutes(host.id, scan_id, watch_interval_min(settings))
            between_sections = watch_between_sections and host.id in self._section_scans
            if self._big_scan_running(host.id) and not between_sections:
                if host.id in self._section_scans:
                    self._watch_deferred_since.setdefault(host.id, _now())
                _log.debug("shield_watch_skipped_big_scan_running host=%s", host.id)
                return av.ScanResult(status="error", busy=True), "", minutes
            # Die Einstellung gilt nur für den Wächter.
            use_clamd = bool(settings.get("watch_use_clamdscan", False))
            resume = await self._watch_batch(host.id)
            command = av.build_watch_command(paths, minutes=minutes, max_filesize_mb=max_mb, use_clamd=use_clamd,
                                             mark=mark, skip_folders=exclude, resume=resume)
            args = av.watch_helper_args(paths, minutes=minutes, max_filesize_mb=max_mb, use_clamd=use_clamd, mark=mark,
                                        skip_folders=exclude, limit_s=limit, resume=resume)
        else:
            command = av.build_scan_command(paths, max_filesize_mb=max_mb, exclude=exclude, mark=mark,
                                            use_clamd=kind == "quick")
            args = av.scan_helper_args(paths, max_filesize_mb=max_mb, exclude=exclude, mark=mark, limit_s=limit,
                                       wait_s=SCAN_LOCK_WAIT_S, use_clamd=kind == "quick")
        # Nie zwei Läufe zugleich auf einem Server (auch nicht aus einem zweiten Dashboard oder einem Lauf, der einen
        # Neustart überdauert hat): Der Wächter setzt aus, ein Scan wartet. Dazu ein Zeitlimit auf dem Server selbst.
        command = av.guard_command(command, mark=mark, limit_s=limit, wait_s=None if kind == "watch" else SCAN_LOCK_WAIT_S)
        # Das Hilfsskript bekommt dieselben Angaben und baut denselben Lauf (`scan`/`watch`), sonst der alte Weg.
        if args is None:
            command = av.as_root(command, required=False)
        else:
            version = {
                "quick": av.HELPER_QUICK_SCAN_VERSION, "watch": av.HELPER_WATCH_VERSION,
            }.get(kind, av.HELPER_SCAN_VERSION)
            command = av.via_helper(args, command, version=version, required=False)
        try:
            binding = {"expected_ssh_identity": expected_ssh_identity} if expected_ssh_identity else {}
            with self._ctx.exec.read_access(host):
                result = await self._ctx.exec.run(host, command, timeout_s=limit, **binding)
            output = (result.stdout or "") + (result.stderr or "")
            # Die Wurzeln sind genau die Pfade, die der Befehl gescannt hat: Funde außerhalb davon sind nie echt.
            abort_reason = CONNECTION_REASON if getattr(result, "connection_lost", False) else None
            cut = abort_reason is not None or (result.exit_code or 0) < 0 or getattr(result, "truncated", False)
            parsed = av.parse_scan_output(
                av.complete_lines(output) if cut else output, mark, roots=paths, limit_s=limit,
                abort_reason=abort_reason, kind=kind,
            )
            if getattr(result, "truncated", False) or abort_reason:
                parsed.watch_batch = None
                if kind == "watch":
                    parsed.section_incomplete = True
            if result.exit_code == 127:
                parsed = av.ScanResult(status="error", error=av.NOT_INSTALLED_MESSAGE)
        except Exception as exc:  # noqa: BLE001 - jeder Fehler landet sichtbar am Scan
            output = ""
            if isinstance(exc, ChannelOpenError):
                error = SCAN_NOT_STARTED
            elif isinstance(exc, ConnectionLost) and isinstance(exc.__cause__, ChannelOpenError):
                error = SCAN_CONNECTION_NOT_STARTED
            elif getattr(exc, "readable", False) or isinstance(exc, HostUnreachable):
                error = _describe(exc, timeout_s=limit)
            elif isinstance(exc, TimeoutError) and _lost_in_flight(exc):
                error = (
                    f"Zeitüberschreitung: Deck hat nach {av.duration_text(limit)} aufgehört, auf den Scan zu warten. "
                    "Der Scan auf dem Server kann noch laufen."
                )
                output = "".join(getattr(exc, "partial_output", ()))
                if output:
                    partial = av.parse_scan_output(
                        av.complete_lines(output), mark, roots=paths, limit_s=limit, abort_reason=error, kind=kind,
                    )
                    if partial.infected:
                        return partial, output, minutes
            else:
                error = _describe(exc, timeout_s=limit)
            if isinstance(exc, TimeoutError) and not getattr(exc, "readable", False):
                error += f" {av.scan_timeout_help(kind)}"
            parsed = av.ScanResult(
                status="error", error=error,
                start_failed=error.startswith(SCAN_START_ERROR_PREFIX)
                or getattr(exc, "readable", False) or isinstance(exc, HostUnreachable),
            )
        return parsed, output, minutes

    async def _current_host(self, scan_id: str, host: Host) -> Host:
        """Der Server, dem der Scan jetzt gehört (nach einem Merge der Zielserver)."""
        async with self._ctx.db.session() as session:
            scan = await session.get(ScanRecord, scan_id)
        return await self._ctx.hosts.get(scan.host_id if scan is not None else host.id) or host

    async def _original_path_missing(self, host: Host, path: str) -> bool:
        try:
            with self._ctx.exec.read_access(host):
                result = await self._ctx.exec.run_argv(host, ["env", "LC_ALL=C", "stat", "--", path], timeout_s=STATUS_TIMEOUT)
            if result.exit_code != 1 or result.connection_lost or result.truncated:
                return False
            reason = result.stderr.rstrip()
            if reason.endswith(": No such file or directory"):
                return True
            if not reason.endswith(": Permission denied"):
                return False
            command = av.via_helper(["original-path-state", path], None,
                                    version=av.HELPER_ORIGINAL_PATH_VERSION, helper_only=True)
            with self._ctx.exec.read_access(host):
                result = await self._ctx.exec.run(host, command, timeout_s=STATUS_TIMEOUT)
        except Exception:  # noqa: BLE001 - bei fehlender Rückmeldung bleibt der Fund offen
            return False
        return (
            result.exit_code == 0 and not result.connection_lost and not result.truncated
            and result.stdout.strip() == "@@path=absent"
        )

    async def _quarantined_during_scan(
        self, host: Host, scan_id: str, findings: list[tuple[str, str]],
    ) -> dict[tuple[str, str], tuple[str, datetime]]:
        """Findet während des Scans verschobene Funde, deren ursprünglicher Pfad jetzt fehlt."""
        wanted = {(path, sig[:255]) for path, sig in findings}
        async with self._ctx.db.session() as session:
            rows = (await session.execute(
                select(FindingRecord.id, FindingRecord.path, FindingRecord.signature, FindingRecord.status_changed_at)
                .join(ScanRecord, ScanRecord.host_id == FindingRecord.host_id)
                .where(ScanRecord.id == scan_id, ScanRecord.host_id == host.id, FindingRecord.status == "quarantined",
                       FindingRecord.status_changed_at >= ScanRecord.started_at)
                .order_by(FindingRecord.status_changed_at.desc())
            )).all()
        confirmed = {}
        missing = {}
        for finding_id, path, sig, changed_at in rows:
            key = (path, sig)
            if key not in wanted or key in confirmed:
                continue
            if path not in missing:
                missing[path] = await self._original_path_missing(host, path)
            if missing[path]:
                confirmed[key] = (finding_id, changed_at)
        return confirmed

    async def _record_scan(
        self, host: Host, scan_id: str, kind: str, parsed: av.ScanResult, output: str, minutes: int,
        settings: dict[str, Any], *, may_quarantine: bool = True,
    ) -> None:
        """Schreibt das Ergebnis an den Scan, legt Funde an, verschiebt sie (wenn erlaubt) und meldet sie."""
        busy = kind == "watch" and parsed.busy
        if busy:
            self._watch_busy_since.setdefault(host.id, _now())
        warn_gap = (
            kind == "watch" and host.id in self._watch_busy_since and minutes >= WATCH_MAX_WINDOW_MIN
            and not await self._recently_blocked(host.id, scan_id)
        )
        if busy:
            if not warn_gap:
                # Der nächste Lauf holt die Zeit seit der letzten ausgeführten Prüfung nach.
                async with self._ctx.db.session() as session:
                    scan = await session.get(ScanRecord, scan_id)
                    if scan is not None:
                        await session.delete(scan)
                _log.info("shield_watch_skipped_host_busy host=%s", host.id)
                await self._ctx.ws.broadcast("defender", {"scan": scan_id, "skipped": True})
                return
            # So lange belegt, dass Dateien ungeprüft verloren gehen: sichtbar als Fehler.
            _log.warning("shield_watch_blocked_host_busy host=%s", host.id)
            parsed, output = av.ScanResult(status="error", error=WATCH_BLOCKED_MESSAGE), ""

        watch_host_id = host.id
        host = await self._current_host(scan_id, host)
        quarantined_matches = {}
        if kind in BIG_SCAN_KINDS:
            candidates = [(path, sig) for path, sig in parsed.findings
                          if not parsed.paths_unsure or path in parsed.confirmed_paths]
            if candidates:
                quarantined_matches = await self._quarantined_during_scan(host, scan_id, candidates)
        already_quarantined: set[tuple[str, str]] = set()
        quarantine_ids: list[str] = []
        known_findings: list[tuple[str, str]] = []  # von dir ignoriert oder wiederhergestellt: kein neuer Fund
        excluded_findings: set[tuple[str, str]] = set()
        async with self._exclusions_lock, self._ctx.db.session() as session:
            folders = _exclusion_folders(await self._settings())
            await self._sync_folders(folders)
            # Erst die Schreibsperre, dann lesen: Ein Merge kann den Scan danach bis zum Speichern nicht mehr verschieben.
            await session.execute(update(ScanRecord).where(ScanRecord.id == scan_id).values(id=scan_id))
            scan = await session.get(ScanRecord, scan_id)
            if scan is None:
                return
            host_id = scan.host_id
            scan.status = parsed.status
            scan.files_scanned = parsed.files_scanned
            scan.start_failed = parsed.start_failed
            scan.infected = parsed.infected
            scan.error = parsed.error or ("; ".join(parsed.errors[:3]) if parsed.errors else None)
            hint = _unreliable_hint(parsed)
            unsure_note = _unsure_note(parsed) if parsed.paths_unsure else None
            held_note = None if may_quarantine or not settings.get("auto_quarantine", False) else NO_EXECUTE_NOTE
            if parsed.unreliable and parsed.status == "infected":
                scan.error = hint
            elif parsed.outside_watch and not scan.error:
                scan.error = REALTIME_OUTSIDE
            scan.output_tail = output[-4000:] if output else None
            scan.finished_at = _now()
            if kind == "watch":
                scan.watch_complete = parsed.status in {"clean", "infected"} and not (
                    parsed.skipped or parsed.unreliable or parsed.section_incomplete or parsed.aborted
                )
                scan.watch_batch = parsed.watch_batch
                if minutes:
                    scan.watch_window_min = minutes
            if kind == "watch" and parsed.status == "error" and parsed.skipped:
                await self._drop_previous_capped_watch_row(session, scan)
            if warn_gap and not busy:
                session.add(ScanRecord(
                    id=_new_id("scan"), host_id=host_id, host_name=scan.host_name, kind=kind, paths=scan.paths,
                    trigger=scan.trigger, status="error", infected=0, error=WATCH_BLOCKED_MESSAGE,
                    started_at=scan.started_at, finished_at=scan.finished_at, watch_window_min=minutes,
                    watch_complete=False,
                ))
            for path, sig in parsed.findings:
                confirmed = path in parsed.confirmed_paths
                can_move = not parsed.unreliable or confirmed
                outside_watch = path in parsed.outside_watch
                path_note = REALTIME_OUTSIDE if outside_watch else None if confirmed else unsure_note
                note = path_note or held_note
                shown_path = rt.display_text(path)
                path_bytes = path.encode("utf-8", "surrogateescape") if shown_path != path else None
                folder = None if path_note or path in folders else _matching_folder(path, folders)
                if folder is not None:
                    excluded_findings.add((path, sig))
                existing = (await session.execute(
                    select(FindingRecord).where(
                        FindingRecord.host_id == host_id, FindingRecord.path == shown_path,
                        FindingRecord.path_bytes == path_bytes, FindingRecord.status == "detected",
                    ).order_by(FindingRecord.detected_at.desc())
                )).scalars().first()
                if existing is not None:
                    was_unsure = _path_unsure(existing.note)
                    existing.scan_id = scan_id
                    if parsed.aborted and not confirmed:
                        existing.note = _unsure_note(parsed, _without_scan_abort(existing.note))
                    elif parsed.paths_unsure and not confirmed:
                        existing.note = _with_unclear_refind_warning(existing.note, _unsure_note(parsed))
                    else:
                        existing.signature = sig[:255]
                        previous_note = _without_resolved_scan_notes(existing.note)
                        existing.note = (
                            _with_unclear_refind_warning(previous_note, path_note)
                            if path_note else previous_note or held_note
                        )
                    if folder is not None and was_unsure and can_move and not existing.reopened_while_excluded:
                        existing.status = "ignored"
                        existing.note = _with_folder_note(existing.note, FOLDER_EXCLUDED_NOTE.format(folder=folder))
                        existing.status_changed_at = _now()
                    if folder is None and not outside_watch and can_move:
                        quarantine_ids.append(existing.id)
                    continue
                # Erledigte Funde derselben Datei und Signatur werden dem jüngsten Scan zugeordnet.
                # Ein ungesicherter Pfad darf keinen neuen Fund als bekannt tarnen.
                known = None
                if not path_note:
                    candidates = (await session.execute(
                        select(FindingRecord).where(
                            FindingRecord.host_id == host_id, FindingRecord.path == shown_path,
                            FindingRecord.path_bytes == path_bytes,
                            FindingRecord.signature == sig[:255], FindingRecord.status.in_(("ignored", "restored")),
                            or_(FindingRecord.note.is_(None), FindingRecord.note.not_in(PENTEST_EXCLUDED_NOTES)),
                        ).order_by(FindingRecord.detected_at.desc())
                    )).scalars()
                    # Nach dem Aufheben eines Ausschlusses zählt dessen alter Eintrag nur noch zum Verlauf.
                    known = next((
                        row for row in candidates
                        if not (row.note and _is_folder_note(row.note, PENTEST_EXCLUDED_NOTE))
                        and (folder is not None or not (
                            row.status == "ignored" and row.note and _is_folder_note(row.note)
                        ))
                    ), None)
                if known is not None:
                    known.scan_id = scan_id
                    if known.status == "ignored" and known.note and _is_folder_note(known.note):
                        mark = known.note.rsplit("\n", 1)[-1]
                        known.note = _with_folder_note(_without_resolved_scan_notes(_without_folder_note(known.note)), mark)
                        excluded_findings.add((path, sig))
                    else:
                        known.note = _without_resolved_scan_notes(known.note)
                        known_findings.append((path, sig))
                    continue
                moved = quarantined_matches.get((path, sig[:255]))
                if moved is not None:
                    finding_id, changed_at = moved
                    previous = await session.get(FindingRecord, finding_id)
                    if (previous is not None and previous.host_id == host_id and previous.status == "quarantined"
                            and previous.status_changed_at == changed_at):
                        previous.scan_id = scan_id
                        already_quarantined.add((path, sig))
                        continue
                fid = _new_id("f")
                if folder is not None:
                    note = _with_folder_note(note, FOLDER_EXCLUDED_NOTE.format(folder=folder))
                session.add(FindingRecord(
                    id=fid, scan_id=scan_id, host_id=host_id, host_name=host.display_name or host.name,
                    path=shown_path, path_bytes=path_bytes,
                    signature=sig[:255], status="ignored" if folder is not None else "detected", detected_at=_now(),
                    status_changed_at=_now() if folder is not None else None, note=note,
                ))
                if folder is None and not outside_watch and can_move:
                    quarantine_ids.append(fid)

        if kind == "watch" and minutes and not busy and not parsed.start_failed:
            self._watch_busy_since.pop(watch_host_id, None)
            self._watch_deferred_since.pop(watch_host_id, None)
        if parsed.status == "infected":
            skipped = set(known_findings) | excluded_findings | already_quarantined
            fresh = [(p, s) for p, s in parsed.findings if (p, s) not in skipped]
            await self._ctx.audit.log(
                action=f"{EXT_ID}.malware_found", outcome="success", target_type="host", target_id=host_id,
                reason=f"{parsed.infected} Fund(e) bei {KIND_LABEL.get(kind, kind)}",
                detail={"scan_id": scan_id, "findings": [{"path": rt.display_text(p), "signature": s} for p, s in parsed.findings[:20]],
                        "unreliable": parsed.unreliable, "known": len(known_findings) + len(already_quarantined)},
                correlation_id=scan_id,
            )
            quarantined = 0
            # Nie automatisch, wenn die Pfade nicht verlässlich sind: Ein Dateiname mit Zeilenumbruch kann einen Fund für
            # einen fremden Pfad vortäuschen (`/etc/passwd: ... FOUND`), und die Quarantäne läuft als root. Dann
            # entscheidet der Mensch (die Funde tragen eine Notiz).
            if may_quarantine and settings.get("auto_quarantine", False):
                for fid in quarantine_ids:
                    ok, _msg = await self.quarantine(fid, actor=None, automatic=True)
                    quarantined += int(ok)
            if parsed.unreliable:
                body = f"ClamAV meldet {parsed.infected} Fund(e). {hint}"
                if quarantined:
                    body += f"\n{quarantined} in Quarantäne verschoben."
                elif parsed.can_confirm_findings:
                    body += "\n" + (held_note or "Noch nicht in Quarantäne – bitte prüfen.")
            else:
                names = ", ".join(f"{p} ({s})" for p, s in fresh[:3])
                body = (
                    f"{len(fresh)} Fund(e): {names}"
                    + (f"\n{quarantined} in Quarantäne verschoben." if quarantined else "\nNoch nicht in Quarantäne – bitte prüfen.")
                )
                if held_note:
                    body += f"\n{held_note}"
                if parsed.outside_watch:
                    body += f"\n{REALTIME_OUTSIDE}"
                if known_findings:
                    body += f"\n{len(known_findings)} bekannte(r) Fund(e) ausgelassen (von dir ignoriert oder wiederhergestellt)."
                if already_quarantined:
                    body += f"\n{len(already_quarantined)} Fund(e) waren bereits in Quarantäne."
            if fresh or parsed.unreliable:  # nur bekannte Funde: kein Alarm, sie sind entschieden
                await self._ctx.notify.send(Notification(
                    title=f"Schadsoftware auf {host.display_name or host.name} gefunden",
                    body=body,
                    severity=Severity.CRITICAL,
                    # Absichtlich ohne `host_id`: Ein Fund ist nie Wartungslärm, ein Wartungsfenster (Tiefenscan
                    # sonntags 03:30) darf ihn nicht stummschalten (hostscope.py).
                    payload={"notification_type": "shield.malware", "path": f"{SOC_PATH}?tab=quarantine", "tags": ["biohazard"],
                             "actions": [{"label": "Quarantäne öffnen", "path": f"{SOC_PATH}?tab=quarantine"}]},
                ))
        await self._ctx.ws.broadcast("defender", {"scan": scan_id, "status": parsed.status})

    # --- Quarantäne --------------------------------------------------------------

    async def _finding(self, finding_id: str) -> FindingRecord | None:
        async with self._ctx.db.session() as session:
            return await session.get(FindingRecord, finding_id)

    async def finding_record(self, finding_id: str) -> FindingRecord | None:
        """Frische Zeile für den Befehlsbau der Aktionen."""
        return await self._finding(finding_id)

    async def quarantine(self, finding_id: str, *, actor: Actor | None, automatic: bool = False) -> tuple[bool, str]:
        # Bewusst ohne Freigabe: Ein Fund muss sofort unschädlich werden, nicht erst am nächsten Morgen. Das ist umkehrbar
        # (Wiederherstellen) und steht im Audit-Log; Löschen, Wiederherstellen und Installieren gehen dagegen durchs Gate.
        finding = await self._finding(finding_id)
        if finding is None:
            return False, "Unbekannter Fund."
        if finding.status != "detected":
            return False, "Dieser Fund ist nicht (mehr) offen."
        if finding.path_bytes is not None:
            return False, "Der Dateiname konnte nicht unverändert gelesen werden. Bitte auf dem Server nachsehen."
        if finding_id in self._quarantine_follow:
            return False, QUARANTINE_STILL_FOLLOWING.format(until=self._quarantine_follow[finding_id][1])
        if finding_id in self._quarantining:
            return False, QUARANTINE_STILL_RUNNING
        # Ohne await zwischen Prüfung und Eintrag: Zwei gleichzeitige Klicks starten nie zwei Läufe. Frei wird der Fund erst,
        # wenn eine Nachschau eingetragen ist.
        self._quarantining.add(finding_id)
        try:
            return await self._move_to_quarantine(finding, actor, automatic=automatic)
        finally:
            self._quarantining.discard(finding_id)

    async def _move_to_quarantine(
        self, finding: FindingRecord, actor: Actor | None, *, automatic: bool = False,
    ) -> tuple[bool, str]:
        finding_id = finding.id
        host = await self._ctx.hosts.get(finding.host_id)
        if host is None:
            return False, "Server nicht mehr bekannt."

        async def check_exclusion() -> None:
            folders = _exclusion_folders(await self._settings())
            if finding.path not in folders and _matching_folder(finding.path, folders) is not None:
                raise _QuarantineExcluded("Der Ordner ist von den Scans ausgenommen.")

        if automatic:
            folders = await self.pentest_tool_folders(host.id)
            if any(finding.path == folder or finding.path.startswith(folder + "/") for folder in folders):
                return False, "Der Ordner ist auf diesem Server von der automatischen Quarantäne ausgenommen."
        qname = av.quarantine_name(finding.id, finding.path)
        unanswered = False
        try:
            if actor is None:
                await check_exclusion()
            command = av.via_helper(
                av.quarantine_args(finding.path, qname), av.quarantine_command(finding.path, qname),
                version=av.HELPER_QUARANTINE_VERSION,
            )
            options = {"before_send": check_exclusion} if actor is None else {}
            with self._ctx.exec.read_access(host):
                result = await self._ctx.exec.run(host, command, timeout_s=QUARANTINE_TIMEOUT, **options)
            unanswered = getattr(result, "connection_lost", False)
            ok = not unanswered and result.exit_code == 0
            if unanswered:
                message = CONNECTION_REASON
            else:
                message = av.helper_text(result.stdout or result.stderr or "").strip()
                if av.NO_ROOT in message:
                    message = av.no_root_message(result.stdout)
        except _QuarantineExcluded as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001
            ok, message = False, _describe(exc, timeout_s=QUARANTINE_TIMEOUT)
            # Nur wenn der Befehl losgeschickt war und die Antwort ausblieb, kann das Verschieben weiterlaufen; eine
            # abgelehnte Anmeldung, ein fremder Schlüssel oder ein nicht erreichbarer Server kommen nie bis dahin.
            unanswered = _lost_in_flight(exc)
            if unanswered and isinstance(exc, TimeoutError):
                message = QUARANTINE_NO_ANSWER.format(duration=av.duration_text(QUARANTINE_TIMEOUT))
        until = ""
        if unanswered:
            until = (_now() + timedelta(seconds=QUARANTINE_FOLLOW_S)).astimezone(await schedule_zone(self._ctx)).strftime("%H:%M")
            message = f"{message} {QUARANTINE_FOLLOWING.format(until=until)}"
        if ok:
            async with self._exclusions_lock, self._ctx.db.session() as session:
                row = await session.get(FindingRecord, finding_id)
                if row is not None:
                    row.status = "quarantined"
                    row.quarantine_path = f"{av.QUARANTINE_DIR}/{qname}"
                    row.original_mode = av.parse_mode(message)
                    row.note = None
                    row.status_changed_at = _now()
        else:
            await self._note_quarantine_failure(
                finding_id, message if unanswered else f"Quarantäne fehlgeschlagen: {message[-300:]}",
            )
        await self._ctx.audit.log(
            action=f"{EXT_ID}.quarantine", outcome="success" if ok else "failure", target_type="host", target_id=finding.host_id,
            reason=finding.path, detail={"finding_id": finding_id, "signature": finding.signature, "automatic": actor is None},
            correlation_id=finding.scan_id, **({"actor": actor} if actor is not None else {}),
        )
        if unanswered:
            task = asyncio.ensure_future(self._follow_quarantine(host, finding, qname, actor))
            self._quarantine_follow[finding_id] = (task, until)
            task.add_done_callback(lambda _t: self._quarantine_follow.pop(finding_id, None))
        return ok, "In Quarantäne verschoben." if ok else message

    async def _follow_quarantine(self, host: Host, finding: FindingRecord, qname: str, actor: Actor | None) -> None:
        """Prüft nach einer fehlenden Rückmeldung, ob die Datei in der Quarantäne ankam, und trägt das Ergebnis ein."""
        command = av.via_helper(
            av.quarantine_state_args(qname), av.quarantine_state_command(qname), version=av.HELPER_QUARANTINE_STATE_VERSION,
        )
        deadline = time.monotonic() + QUARANTINE_FOLLOW_S
        state, output, written = None, "", False
        try:
            # „Nicht da“ zählt erst am Ende: Vorher kann ClamAV die Datei noch an ihrem Ort prüfen.
            while time.monotonic() < deadline:
                await asyncio.sleep(QUARANTINE_FOLLOW_INTERVAL_S)
                try:
                    with self._ctx.exec.read_access(host):
                        res = await self._ctx.exec.run(host, command, timeout_s=QUARANTINE_STATE_TIMEOUT)
                except Exception:  # noqa: BLE001 - Server noch nicht wieder erreichbar: weiter nachsehen
                    _log.debug("shield_quarantine_follow_unreachable host=%s finding=%s", host.id, finding.id)
                    # Was eine frühere Abfrage sah, gilt ohne neue Antwort nicht mehr.
                    state, output = None, ""
                    continue
                output = res.stdout or ""
                if av.NO_ROOT in output:
                    # Ohne root antwortet jede weitere Abfrage genauso.
                    state = None
                    break
                state = av.parse_quarantine_state(output)
                if state == "quarantined":
                    break
            written = await self._settle_quarantine(finding, qname, state, output)
            if written and state == "quarantined":
                await self._ctx.audit.log(
                    action=f"{EXT_ID}.quarantine", outcome="success", target_type="host", target_id=finding.host_id,
                    reason=finding.path,
                    detail={"finding_id": finding.id, "signature": finding.signature, "automatic": actor is None, "late": True},
                    correlation_id=finding.scan_id, **({"actor": actor} if actor is not None else {}),
                )
            await self._ctx.ws.broadcast("defender", {"finding": finding.id})
        except BaseException:
            # Abgebrochen (Neustart, Erweiterung aus) oder gescheitert: das Versprechen am Fund nicht stehen lassen.
            if not written:
                _log.warning("shield_quarantine_follow_stopped host=%s finding=%s", host.id, finding.id, exc_info=True)
                with contextlib.suppress(Exception):
                    await asyncio.shield(self._note_quarantine_failure(finding.id, QUARANTINE_LATE_UNKNOWN))
            raise

    async def _settle_quarantine(self, finding: FindingRecord, qname: str, state: str | None, output: str) -> bool:
        """Trägt das Ergebnis der Nachschau am Fund ein; `False`, wenn der Fund inzwischen anders erledigt ist."""
        if state != "quarantined":
            note = {"absent": QUARANTINE_LATE_ABSENT, "checking": QUARANTINE_LATE_CHECKING}.get(state, QUARANTINE_LATE_UNKNOWN)
            return await self._note_quarantine_failure(finding.id, note)
        async with self._exclusions_lock, self._ctx.db.session() as session:
            # Scans können die Notiz parallel ergänzen. Erst die Schreibsperre holen, dann die Notiz lesen.
            await session.execute(update(FindingRecord).where(FindingRecord.id == finding.id).values(id=finding.id))
            row = await session.get(FindingRecord, finding.id)
            # Wer den Fund inzwischen ignoriert hat, bekommt trotzdem die Wahrheit: Die Datei liegt in der Quarantäne.
            if row is None or row.status not in ("detected", "ignored"):
                return False
            row.status = "quarantined"
            row.quarantine_path = f"{av.QUARANTINE_DIR}/{qname}"
            row.original_mode = av.parse_mode(output)
            row.note = None
            row.status_changed_at = _now()
        return True

    async def _note_quarantine_failure(self, finding_id: str, note: str) -> bool:
        while True:
            async with self._ctx.db.session() as session:
                row = await session.get(FindingRecord, finding_id)
                if row is None:
                    return False
                mark = row.note.rsplit("\n", 1)[-1] if row.note and _is_folder_note(row.note) else None
                if row.status != "detected" and not (row.status == "ignored" and mark):
                    return False
                updated = _with_quarantine_follow_result(_without_folder_note(row.note), note)
                if mark:
                    updated = _with_folder_note(updated, mark)
                result = await session.execute(
                    update(FindingRecord).where(
                        FindingRecord.id == finding_id, FindingRecord.status == row.status,
                        FindingRecord.note == row.note,
                    ).values(note=updated, status_changed_at=_now()).returning(FindingRecord.host_id)
                )
                host_id = result.scalar_one_or_none()
                if host_id is not None:
                    connection = await session.connection()
                    await connection.run_sync(_advance_finding_revision, host_id, row.status in ACTIVE_FINDING_STATUSES)
                    return True

    async def drop_stale_follow_notes(self) -> int:
        """Beim Start: Eine Nachschau aus der Zeit vor dem Neustart läuft nicht mehr; ihr Versprechen am Fund wird ersetzt."""
        stale = (
            FindingRecord.status.in_(("detected", "ignored")),
            FindingRecord.note.contains(QUARANTINE_FOLLOWING_MARK),
        )
        async with self._ctx.db.session() as session:
            await session.execute(update(FindingRecord).where(*stale).values(id=FindingRecord.id))
            rows = (await session.execute(select(FindingRecord).where(*stale))).scalars().all()
            for row in rows:
                previous = _without_folder_note(row.note)
                note = _with_quarantine_follow_result(previous, QUARANTINE_LATE_UNKNOWN)
                if row.note and previous != row.note:
                    note = _with_folder_note(note, row.note.rsplit("\n", 1)[-1])
                row.note = note
                row.status_changed_at = _now()
            return len(rows)

    def cancel_quarantine_follow(self) -> None:
        """Beim Beenden der Erweiterung: nicht weiter nachsehen; der Fund bekommt den Hinweis, selbst nachzusehen."""
        for task, _until in list(self._quarantine_follow.values()):
            task.cancel()

    async def apply_action_result(
        self, finding_id: str, action: str, ok: bool, message: str, *, restored_to: str | None = None,
    ) -> None:
        """Zieht den Fund nach Wiederherstellen oder Löschen (über das Gate) nach; `restored_to` ist der Ort aus der
        Ablage auf dem Server."""
        async with self._ctx.db.session() as session:
            row = await session.get(FindingRecord, finding_id)
            if row is None:
                return
            if ok:
                row.status = "restored" if action == "restore" else "deleted"
                row.status_changed_at = _now()
                row.note = None
                if restored_to is not None and restored_to != row.path:
                    row.note = RESTORED_ELSEWHERE.format(place=restored_to, path=row.path)
            else:
                row.note = f"{'Wiederherstellen' if action == 'restore' else 'Löschen'} fehlgeschlagen: {message[-300:]}"

    async def ignore(self, finding_id: str) -> bool:
        async with self._exclusions_lock, self._ctx.db.session() as session:
            row = await session.get(FindingRecord, finding_id)
            if row is None or row.status != "detected":
                return False
            row.status = "ignored"
            row.status_changed_at = _now()
            return True

    async def sync_excluded_findings(self, *, reapply: str | None = None, startup: bool = False) -> None:
        """Gleicht geänderte Ordnerausschlüsse ab und wendet auf Wunsch einen vorhandenen erneut an."""
        async with self._exclusions_lock:
            folders = _exclusion_folders(await self._settings())
            await self._sync_folders(folders, reapply=reapply, startup=startup)

    async def _sync_folders(
        self, folders: tuple[str, ...], *, reapply: str | None = None, startup: bool = False,
    ) -> None:
        """Schreibt den gelesenen Stand unter der Ausschlusssperre."""
        previous = self._synced_folders
        reapplied = (reapply,) if not startup and reapply is not None and reapply in folders else ()
        if previous is not None and set(folders) == set(previous) and not reapplied:
            return
        async with self._ctx.db.session() as session:
            rows = (await session.execute(
                select(FindingRecord).where(FindingRecord.status.in_(("detected", "ignored", "quarantined")))
                .order_by(FindingRecord.detected_at.desc())
            )).scalars().all()
            active = {(r.host_id, r.path, r.path_bytes) for r in rows if r.status in ACTIVE_FINDING_STATUSES}
            for row in rows:
                marked = row.status == "ignored" and row.note and _is_folder_note(row.note)
                if row.status != "detected" and not marked:
                    continue
                covering_folder = _matching_folder(row.path, folders)
                folder = None if _path_unsure(row.note) or row.path in folders else covering_folder
                if folder is not None:
                    already_covered = (
                        row.reopened_while_excluded
                        or _matching_folder(row.path, previous or ()) is not None
                        or REALTIME_OUTSIDE in (row.note or "").split(_NOTE_SEPARATOR)
                    )
                    if not marked and already_covered and not _matching_folder(row.path, reapplied):
                        continue
                    note = _with_folder_note(_without_folder_note(row.note), FOLDER_EXCLUDED_NOTE.format(folder=folder))
                    if row.status != "ignored" or row.note != note:
                        row.status = "ignored"
                        row.note = note
                        row.reopened_while_excluded = False
                        row.status_changed_at = _now()
                elif row.status == "detected" and row.reopened_while_excluded and covering_folder is None:
                    row.reopened_while_excluded = False
                elif marked and (row.host_id, row.path, row.path_bytes) not in active:
                    pentest = _matching_folder(row.path, tuple(await self.pentest_tool_folders(row.host_id)))
                    row.note = _without_folder_note(row.note)
                    if pentest is not None:
                        row.note = _with_folder_note(row.note, PENTEST_EXCLUDED_NOTE.format(folder=pentest))
                    else:
                        row.status = "detected"
                        active.add((row.host_id, row.path, row.path_bytes))
                    row.status_changed_at = _now()
        self._synced_folders = folders

    async def _folder_problem(
        self, host: Host | None, normal: str, *, expected_ssh_identity: str | None = None,
    ) -> str | None:
        """Grund, warum der Ordner nicht ausgenommen werden darf, sonst `None`. Fragt die Rechte auf dem Server ab."""
        if av.is_protected_folder(normal):
            return ("Systemordner und ihre direkten Unterordner lassen sich nicht per Klick ausnehmen. "
                    "Das geht nur bewusst unter Einstellungen, „Ausgenommene Ordner“.")
        if host is None:
            return "Der Server ist nicht mehr bekannt."
        unclear = ("Die Rechte des Ordners ließen sich auf dem Server nicht prüfen. Darum wird er nicht ausgenommen. "
                   "Das geht nur bewusst unter Einstellungen, „Ausgenommene Ordner“.")
        binding = {"expected_ssh_identity": expected_ssh_identity} if expected_ssh_identity else {}

        async def probe(argv: list[str]):
            try:
                with self._ctx.exec.read_access(host):
                    return await self._ctx.exec.run_argv(host, argv, timeout_s=20, **binding)
            except Exception as exc:
                if isinstance(exc, ActionBlocked) and exc.rule == "ssh_target_changed":
                    raise ExcludeRefused(_PENTEST_SSH_CHANGED) from exc
                return None

        # Der Ordner und jeder Elternordner bis `/` in einem Aufruf: Ein Elternordner, in dem andere schreiben dürfen,
        # ließe den Ordner umbenennen oder austauschen. Ohne -L, damit ein Link in der Kette auffällt.
        chain = [normal]
        while chain[-1].count("/") > 1:
            chain.append(chain[-1].rpartition("/")[0])
        chain.append("/")
        res = await probe(["env", "LC_ALL=C", "stat", "-c", "%a %u %F", "--", *chain])
        if res is None:
            return unclear
        lines = (res.stdout or "").strip().splitlines()
        errors = (res.stderr or "").strip().splitlines()
        if (
            res.exit_code == 1 and errors and len(lines) + len(errors) == len(chain)
            and all(line.startswith("stat: cannot stat") and line.endswith(": No such file or directory") for line in errors)
        ):
            return _FOLDER_MISSING
        parsed = [re.fullmatch(r"([0-7]{3,4}) (\d+) (.+)", line.strip()) for line in lines]
        if res.exit_code != 0 or len(parsed) != len(chain) or not all(parsed):
            return unclear
        for path, found in zip(chain, parsed, strict=True):
            mode, owner, kind = int(found[1], 8), int(found[2]), found[3]
            if kind == "symbolic link":
                return unclear
            if kind != "directory":
                return "Das ist kein Ordner auf dem Server." if path == normal else unclear
            if owner != 0 or mode & 0o022:
                return (f"{path} gehört nicht root oder ist für andere Konten beschreibbar. Dort könnten Dateien "
                        "untergeschoben werden, darum wird der Ordner nicht per Klick ausgenommen. Das geht nur "
                        "bewusst unter Einstellungen, „Ausgenommene Ordner“.")
        # Die Ausnahme gilt für den ganzen Baum. Andere Konten dürfen weder Ordner noch Dateien ändern können.
        res = await probe([
            "env", "LC_ALL=C", "find", normal, "-xdev", "(", "-type", "d", "-o", "-type", "f", ")",
            "(", "-perm", "/022", "-o", "!", "-uid", "0", ")", "-print", "-quit",
        ])
        if res is None or res.exit_code != 0:
            return unclear
        if (res.stdout or "").strip():
            return ("Unter dem Ordner liegt ein Unterordner oder eine Datei, die anderen Konten gehört oder für sie "
                    "beschreibbar ist. Darum wird der Ordner nicht per Klick ausgenommen. Das geht nur bewusst unter "
                    "Einstellungen, „Ausgenommene Ordner“.")
        # `find -xdev` überspringt eingehängte Dateisysteme (NFS, USB, Bind-Mounts), die Ausnahme gälte aber auch dort.
        res = await probe(["env", "LC_ALL=C", "cat", "/proc/self/mountinfo"])
        mounts = _mount_points(res.stdout or "") if res is not None and res.exit_code == 0 else None
        if not mounts:
            return unclear
        if any(m.startswith(normal + "/") for m in mounts):
            return ("Unter dem Ordner ist ein weiteres Laufwerk oder Netzlaufwerk eingehängt, dessen Rechte sich hier "
                    "nicht prüfen lassen. Darum wird er nicht per Klick ausgenommen. Das geht nur bewusst unter "
                    "Einstellungen, „Ausgenommene Ordner“.")
        return None

    async def exclude_folder_for_findings(
        self, host_id: str, folder: str, *, actor: Actor | None = None,
    ) -> tuple[str, int, int]:
        """Gibt Pfad, geschlossene und ungeprüfte Funde auf allen Servern zurück."""
        # Fundpfade sind wörtlich: Angenommen wird nur ein Pfad in Normalform ohne Sternchen, sonst gälte beim Scan ein anderer Ordner.
        normal = av.exclude_folder(folder)
        if normal is None or normal != folder or "*" in folder or av.exclude_folder(normal) != normal:
            raise ExcludeRefused("Das ist kein gültiger voller Ordnerpfad. Ordner mit * im Namen lassen sich nicht ausnehmen.")
        if len(normal.encode("utf-8", "replace")) > av.MAX_EXCLUDE_BYTES:
            raise ExcludeRefused("Der Pfad ist zu lang.")
        # Ohne offene Datenbank-Sitzung: Die Rechteprüfung geht über SSH.
        problem = await self._folder_problem(await self._ctx.hosts.get(host_id), normal)
        if problem is not None:
            raise ExcludeRefused(problem)
        prefix = normal + "/"
        # Erst die Ausnahme, dann die Funde: Scheitert das Speichern, bleiben die Funde offen.
        def add(current: Any) -> list[str]:
            listed = [e for e in (current or []) if isinstance(e, str)]
            folders = _exclusion_folders({"exclude_paths": listed})
            return listed if normal in folders else [*listed, normal]

        async with self._ctx.db.session() as session:
            rows = (await session.execute(
                select(FindingRecord).where(FindingRecord.status == "detected")
            )).scalars().all()
            inside = [r for r in rows if r.path.startswith(prefix)]
        if not any(r.host_id == host_id for r in inside):
            raise ExcludeRefused("In diesem Ordner ist kein Fund offen.")
        await self._ctx.settings.update("exclude_paths", add)
        # Nur die ausdrückliche Ordneraktion schließt auch Funde außerhalb des Echtzeit-Wächters.
        await self.sync_excluded_findings(reapply=normal)
        inside_ids = {row.id for row in inside}
        async with self._ctx.db.session() as session:
            rows = (await session.execute(
                select(FindingRecord).where(
                    func.substr(FindingRecord.path, 1, len(prefix)) == prefix, FindingRecord.status == "ignored",
                )
            )).scalars().all()
            closed = sum(r.id in inside_ids and bool(r.note) and _is_folder_note(r.note) for r in rows)
        if actor is not None:
            await self._ctx.audit.log(
                action=f"{EXT_ID}.folder_excluded", outcome="success",
                reason=f"{host_id}:{normal} ({closed} Funde)", actor=actor,
            )
        # Während des Audit-Eintrags können Scans weitere Funde speichern.
        async with self._exclusions_lock, self._ctx.db.session() as session:
            notes = await session.scalars(select(FindingRecord.note).where(
                func.substr(FindingRecord.path, 1, len(prefix)) == prefix, FindingRecord.status == "detected",
            ))
            unchecked = sum(_path_unsure(note) for note in notes)
        return normal, closed, unchecked

    async def set_pentest_tool_excludes(self, host_id: str, os_id: str, *, enabled: bool) -> tuple[list[str], int]:
        """Aktiviert Werkzeug-Ausnahmen für Pentest-Systeme oder nimmt gespeicherte Ausnahmen zurück."""
        host = await self._ctx.hosts.get(host_id)
        if host is None:
            raise ExcludeRefused("Der Server wurde nicht gefunden.")
        with self.protection_change(host.id):
            if self._running:
                async with self._ctx.db.session() as session:
                    await self._require_no_active_scan(session, host.id)
            return await self._set_pentest_tool_excludes(host, os_id, enabled=enabled)

    async def _require_no_active_scan(self, session: Any, host_id: str) -> None:
        running = any(running_host == host_id for running_host, _ in self._running)
        if not running and self._running:
            # Nach einem Merge steht im Scan der Zielserver, auch während die Quarantäne noch läuft.
            scan = select(ScanRecord.id).where(
                ScanRecord.host_id == host_id, ScanRecord.id.in_(list(self._running.values())),
            ).limit(1)
            running = await session.scalar(scan) is not None
        if running:
            raise ExcludeRefused("Auf diesem Server läuft noch ein Scan. Bitte ändere den Virenschutz danach.")

    async def pentest_tool_folders(self, host_id: str, *, ssh_identity: str | None = None) -> list[str]:
        """Liefert die für das angegebene oder aktuelle SSH-Ziel geprüften Werkzeug-Ordner."""
        folders, _ = await self._pentest_tool_scope(host_id, ssh_identity=ssh_identity)
        return folders

    async def _pentest_tool_scope(
        self, host_id: str, *, ssh_identity: str | None = None,
    ) -> tuple[list[str], str | None]:
        data = await load_baseline(self._ctx, host_id, PENTEST_EXCLUDES_KIND) or {}
        checked = data.get("checked") or {}
        if not checked:
            return [], None
        identity = ssh_identity if ssh_identity is not None else await self._ctx.hosts.ssh_identity(host_id)
        if identity is None:
            return [], None
        return [folder for folder in data.get("folders", []) if identity in checked.get(folder, [])], identity

    async def _realtime_tool_identity(self, host_id: str, state: dict[str, Any]) -> str | None:
        identity = state.get("ssh_identity")
        if not state.get("enabled") or not identity:
            return None
        folders = await self.pentest_tool_folders(host_id, ssh_identity=identity)
        return identity if any(folder in (state.get("exclude") or []) for folder in folders) else None

    async def realtime_reconfigure_note(self, host_id: str, state: dict[str, Any]) -> str | None:
        expected = await self._realtime_tool_identity(host_id, state)
        if expected and expected != await self._ctx.hosts.ssh_identity(host_id):
            return _REALTIME_EXCLUDES_STALE
        return None

    async def _realtime_reset_needed(self, host_id: str, state: dict[str, Any]) -> bool:
        if not state.get("enabled"):
            return False
        identity = await self._ctx.hosts.ssh_identity(host_id)
        return identity is not None and not watcher_matches_ssh_target(state, identity)

    async def reset_realtime_binding(self, host_id: str, changed_at: str | None) -> None:
        with self.protection_change(host_id):
            async with self._ctx.db.session() as session:
                # Die SSH-Bindung und die Merkzeilen dürfen während des Rücksetzens nicht umziehen.
                await session.execute(text("BEGIN IMMEDIATE"))
                host = await self._ctx.hosts.get(host_id)
                if host is None or host.id != host_id:
                    raise ExcludeRefused("Der Server wurde zusammengeführt oder entfernt. Bitte lade die Seite neu.")
                await self._require_no_active_scan(session, host_id)
                row = await session.get(BaselineRecord, f"{host_id}:{rt.STATE_KIND}")
                if row is None or (row.data or {}).get("changed_at") != changed_at:
                    raise ExcludeRefused("Der Stand des Echtzeit-Wächters hat sich geändert. Bitte lade die Seite neu.")
                if not await self._realtime_reset_needed(host_id, row.data or {}):
                    raise ExcludeRefused("Für diesen Wächter lässt sich die Bindung gerade nicht lösen. Prüfe das SSH-Ziel.")
                now = _now()
                row.data = {"enabled": False, "changed_at": now.isoformat()}
                row.updated_at = now
                await session.execute(delete(BaselineRecord).where(
                    BaselineRecord.host_id == host_id, BaselineRecord.kind.in_([rt.POSITION_KIND, rt.DOWN_KIND]),
                ))
            self.forget_readiness(host_id)

    async def _set_pentest_tool_excludes(self, host: Host, os_id: str, *, enabled: bool) -> tuple[list[str], int]:
        host_id = host.id
        realtime = await load_baseline(self._ctx, host_id, rt.STATE_KIND) or {}
        if realtime.get("enabled"):
            raise ExcludeRefused(_PENTEST_INTERVAL_REQUIRED)
        identity = None
        if enabled:
            if os_id not in PENTEST_SYSTEMS:
                raise ExcludeRefused("Dieser Server ist kein unterstütztes Pentest-System.")
            identity = await self._ctx.hosts.ssh_identity(host_id)
            if identity is None:
                await self.host_status(host, refresh=True)
                self.forget_status(host_id)
                identity = await self._ctx.hosts.ssh_identity(host_id)
            if identity is None:
                raise ExcludeRefused(_PENTEST_SSH_CHANGED)
            current = await self.host_status(host, refresh=True, expected_ssh_identity=identity)
            if identity != await self._ctx.hosts.ssh_identity(host_id):
                raise ExcludeRefused(_PENTEST_SSH_CHANGED)
            if current.get("os_id") != os_id:
                raise ExcludeRefused("Das erkannte System passt nicht mehr. Bitte lade die Seite neu.")
            folders = []
            for folder in PENTEST_TOOL_FOLDERS[os_id]:
                problem = await self._folder_problem(host, folder, expected_ssh_identity=identity)
                if problem == _FOLDER_MISSING:
                    continue
                if problem is not None:
                    raise ExcludeRefused(f"{folder}: {problem}")
                folders.append(folder)
        global_folders = _exclusion_folders(await self._settings())
        changed = 0
        async with self._ctx.db.session() as session:
            # Die SQLite-Schreibsperre hält einen Host-Merge bis zum Speichern auf.
            await session.execute(text("BEGIN IMMEDIATE"))
            current_host = await self._ctx.hosts.get(host_id)
            if current_host is None or current_host.id != host_id:
                raise ExcludeRefused(
                    "Der Server wurde zusammengeführt oder entfernt. Bitte lade die Seite neu und versuche es erneut."
                )
            await self._require_no_active_scan(session, host_id)
            realtime_row = await session.get(BaselineRecord, f"{host_id}:{rt.STATE_KIND}")
            if realtime_row is not None and (realtime_row.data or {}).get("enabled"):
                raise ExcludeRefused(_PENTEST_INTERVAL_REQUIRED)
            if enabled and identity != await self._ctx.hosts.ssh_identity(host_id):
                raise ExcludeRefused(_PENTEST_SSH_CHANGED)
            baseline_id = f"{host_id}:{PENTEST_EXCLUDES_KIND}"
            baseline = await session.get(BaselineRecord, baseline_id)
            saved = baseline.data if baseline is not None else {}
            previous_folders = list((saved or {}).get("folders") or [])
            if not enabled:
                folders = previous_folders
            active_folders = set(folders) if enabled else set()
            affected_folders = dict.fromkeys([*folders, *previous_folders])
            data = {"folders": folders, "checked": {folder: [identity] for folder in folders}} if enabled else {}
            # Ausnahme und Fundzustände müssen gemeinsam gespeichert oder zurückgerollt werden.
            if baseline is None:
                session.add(BaselineRecord(
                    id=baseline_id, host_id=host_id, kind=PENTEST_EXCLUDES_KIND, data=data, updated_at=_now(),
                ))
            else:
                baseline.data, baseline.updated_at = data, _now()
            rows = (await session.execute(select(FindingRecord).where(FindingRecord.host_id == host_id))).scalars().all()
            for row in rows:
                folder = next(
                    (f for f in affected_folders if row.path == f or row.path.startswith(f + "/")),
                    None,
                )
                if folder is None:
                    continue
                note = PENTEST_EXCLUDED_NOTE.format(folder=folder)
                if folder in active_folders and row.status == "detected":
                    row.status, row.note, row.status_changed_at = "ignored", note, _now()
                    changed += 1
                elif (
                    folder not in active_folders and row.status == "ignored" and row.note
                    and row.note.rsplit("\n", 1)[-1] == note
                ):
                    # Eine ältere Quarantäne betrifft keine später neu angelegte Datei.
                    other = (await session.execute(
                        select(FindingRecord.id).where(
                            FindingRecord.host_id == host_id, FindingRecord.path == row.path,
                            FindingRecord.path_bytes == row.path_bytes, FindingRecord.id != row.id,
                            or_(
                                FindingRecord.status == "detected",
                                and_(
                                    FindingRecord.status == "quarantined",
                                    or_(FindingRecord.status_changed_at.is_(None),
                                        FindingRecord.status_changed_at >= row.detected_at),
                                ),
                            ),
                        ).limit(1)
                    )).scalar_one_or_none()
                    if other is not None:
                        continue
                    global_folder = _matching_folder(row.path, global_folders)
                    row.status = "ignored" if global_folder is not None else "detected"
                    row.note = _without_folder_note(row.note)
                    if global_folder is not None:
                        row.note = _with_folder_note(row.note, FOLDER_EXCLUDED_NOTE.format(folder=global_folder))
                    row.status_changed_at = _now()
                    if not enabled and global_folder is None:
                        changed += 1
        return folders, changed

    async def reopen_folder(self, host_id: str, folder: str) -> int:
        """Öffnet alle Funde wieder, die das Ausnehmen von `folder` auf diesem Server geschlossen hat. Gibt die Zahl zurück."""
        normal = av.exclude_folder(folder)
        if normal is None or normal != folder or "*" in folder:
            raise ExcludeRefused("Das ist kein gültiger voller Ordnerpfad.")
        prefix = normal + "/"
        async with self._exclusions_lock, self._ctx.db.session() as session:
            folders = _exclusion_folders(await self._settings())
            rows = (await session.execute(
                select(FindingRecord).where(
                    FindingRecord.host_id == host_id, FindingRecord.status == "ignored",
                )
            )).scalars().all()
            reopened = 0
            for row in rows:
                if (row.path != normal and not row.path.startswith(prefix)) or not row.note:
                    continue
                if row.note.rsplit("\n", 1)[-1] != FOLDER_EXCLUDED_NOTE.format(folder=normal):
                    continue
                # Je Datei höchstens ein offener Fund, wie bei `reopen`.
                other = (await session.execute(
                    select(FindingRecord.id).where(
                        FindingRecord.host_id == host_id, FindingRecord.path == row.path,
                        FindingRecord.path_bytes == row.path_bytes, FindingRecord.id != row.id,
                        FindingRecord.status.in_(("detected", "quarantined")),
                    ).limit(1)
                )).scalar_one_or_none()
                if other is not None:
                    continue
                row.status = "detected"
                row.note = _without_folder_note(row.note)
                row.reopened_while_excluded = _matching_folder(row.path, folders) is not None
                row.status_changed_at = _now()
                reopened += 1
            return reopened

    async def reopen(self, finding_id: str) -> tuple[bool, str]:
        """Nimmt ein Ignorieren oder Wiederherstellen zurück: Der Fund ist wieder offen und der nächste Scan meldet ihn."""
        async with self._exclusions_lock, self._ctx.db.session() as session:
            folders = _exclusion_folders(await self._settings())
            await session.execute(update(FindingRecord).where(FindingRecord.id == finding_id).values(id=finding_id))
            row = await session.get(FindingRecord, finding_id)
            if row is None or row.status not in ("ignored", "restored"):
                return False, "Dieser Fund ist weder ignoriert noch wiederhergestellt."
            # Je Datei höchstens ein offener Fund: Der Scan ordnet eine Meldung genau einem offenen Fund zu.
            other = (await session.execute(
                select(FindingRecord.id).where(
                    FindingRecord.host_id == row.host_id, FindingRecord.path == row.path,
                    FindingRecord.path_bytes == row.path_bytes, FindingRecord.id != row.id,
                    FindingRecord.status.in_(("detected", "quarantined")),
                ).limit(1)
            )).scalar_one_or_none()
            if other is not None:
                return False, ("Für diese Datei gibt es schon einen offenen Fund oder sie liegt in der Quarantäne. "
                               "Bitte den bei „Offen & in Quarantäne“ bearbeiten.")
            # Wohin die Datei zurückgelegt wurde, gilt für den wieder offenen Fund nicht mehr.
            if row.note and row.note.startswith(RESTORED_ELSEWHERE_MARK):
                row.note = None
            else:
                row.note = _without_folder_note(row.note)
            row.status = "detected"
            row.reopened_while_excluded = _matching_folder(row.path, folders) is not None
            row.status_changed_at = _now()
            # Eine Nachschau, die nicht mehr läuft, verspricht am wieder offenen Fund nichts mehr.
            if row.note and QUARANTINE_FOLLOWING_MARK in row.note and finding_id not in self._quarantine_follow:
                row.note = _with_quarantine_follow_result(row.note, QUARANTINE_LATE_UNKNOWN)
            return True, ""

    # --- Audits ----------------------------------------------------------------

    # Lynis läuft entkoppelt auf dem Server (`audit_job.py`), weil es weit über eine halbe Stunde brauchen kann; das
    # Dashboard fragt alle `AUDIT_POLL_INTERVAL_S` Sekunden nach. Der Stand steht sofort in Speicher und Datenbank (kein
    # zweiter Lauf per Klick, `resume_audits` setzt nach einem Neustart fort).

    def audit_run(self, host_id: str) -> dict[str, Any] | None:
        """Das laufende (oder wartende) Audit eines Servers für die Seite, sonst None."""
        state = self._audits.get(host_id)
        return audit_run_out(state) if state is not None else None

    def _claim_audits(self, hosts: list[Host], trigger: str) -> tuple[list[tuple[Host, dict[str, Any]]], list[tuple[Host, dict[str, Any]]]]:
        """Belegt die Server sofort, ohne await dazwischen: So starten zwei gleichzeitige Anforderungen (zwei Klicks,
        Klick und Zeitplan) nie zwei Läufe. Rückgabe: neu angeforderte und schon laufende, je mit ihrem Stand."""
        fresh: list[tuple[Host, dict[str, Any]]] = []
        already: list[tuple[Host, dict[str, Any]]] = []
        now = _now().timestamp()
        for host in hosts:
            current = self._audits.get(host.id)
            if current is not None:
                already.append((host, current))
                continue
            state: dict[str, Any] = {
                "run_id": _new_id("audit"), "host_name": host.display_name or host.name, "trigger": trigger,
                "requested_at": now, "started_at": None,
            }
            self._audits[host.id] = state
            fresh.append((host, state))
        return fresh, already

    def _release_audit(self, host_id: str, state: dict[str, Any]) -> None:
        if self._audits.get(host_id) is state:
            del self._audits[host_id]

    async def _begin_audits(self, hosts: list[Host], trigger: str) -> tuple[
        list[tuple[Host, dict[str, Any]]], list[tuple[Host, dict[str, Any]]], asyncio.Future[Any] | None,
    ]:
        fresh, already = self._claim_audits(hosts, trigger)
        try:
            for host, state in fresh:
                await save_baseline(self._ctx, host.id, AUDIT_STATE_KIND, dict(state))
        except BaseException:
            for host, state in fresh:
                self._release_audit(host.id, state)
                try:  # sonst startete der nächste Start des Dashboards ein Audit, das hier als gescheitert galt
                    await self._drop_audit_state(host.id, state["run_id"])
                except Exception:  # noqa: BLE001 - die Datenbank klemmt ohnehin
                    _log.exception("shield_audit_state_cleanup_failed host=%s", host.id)
            raise
        batch = None
        if fresh:
            batch = asyncio.ensure_future(self._audit_batch(fresh))
            self._audit_tasks.add(batch)  # Referenz halten, sonst kann der Task mitten im Lauf verschwinden
            batch.add_done_callback(self._audit_tasks.discard)
            await self._ctx.ws.broadcast("defender", {"audits_started": [h.id for h, _ in fresh]})
        return fresh, already, batch

    async def start_audits(self, hosts: list[Host], *, trigger: str = "manual") -> dict[str, Any]:
        """Fordert je Server ein Audit an und kehrt sofort zurück. Läuft schon eines, startet kein zweites: Es steht
        unter `running` (und in `audits` mit `already_running`)."""
        fresh, already, _batch = await self._begin_audits(hosts, trigger)
        audits = [
            {"host_id": h.id, "host_name": h.display_name or h.name, **audit_run_out(st), "already_running": False}
            for h, st in fresh
        ] + [
            {"host_id": h.id, "host_name": h.display_name or h.name, **audit_run_out(st), "already_running": True}
            for h, st in already
        ]
        return {"started": [h.id for h, _ in fresh], "running": [h.id for h, _ in already], "audits": audits}

    async def run_audits(self, hosts: list[Host], *, trigger: str = "schedule") -> list[tuple[Host, av.LynisResult]]:
        """Wie `start_audits`, wartet aber, bis die neu angeforderten Audits fertig sind (Zeitplan); sie laufen auch
        zu Ende, wenn das Warten abgebrochen wird."""
        _fresh, _already, batch = await self._begin_audits(hosts, trigger)
        if batch is None:
            return []
        return await asyncio.shield(batch)

    def cancel_audit_tasks(self) -> None:
        """Beim Beenden der Erweiterung: nicht weiter nachfragen. Die Läufe auf den Servern gehen weiter; ihr Stand bleibt
        in der Datenbank, und der nächste Start nimmt sie wieder auf (`load_running_audits`, `resume_audits`)."""
        for task in list(self._audit_tasks):
            task.cancel()

    async def load_running_audits(self) -> int:
        """Beim Start, vor der ersten Anfrage: noch laufende oder wartende Audits wieder eintragen, sonst startete ein
        Klick einen zweiten Lauf. Abgefragt werden sie von `resume_audits`."""
        states = await load_baselines(self._ctx, AUDIT_STATE_KIND)
        loaded = 0
        for host_id, data in states.items():
            if not _valid_audit_state(data):
                await self._drop_audit_state(host_id, None)
                continue
            if host_id in self._audits:
                continue
            self._audits[host_id] = data
            self._audits_to_resume.append((host_id, data))
            loaded += 1
        return loaded

    async def resume_audits(self) -> int:
        """Hintergrund-Aufgabe nach dem Start: die von `load_running_audits` geholten Audits weiter abfragen (ein
        wartendes startet jetzt) und wie sonst abschließen, mit Meldung."""
        pending, self._audits_to_resume = self._audits_to_resume, []
        if not pending:
            return 0
        items: list[tuple[Host, dict[str, Any]]] = []
        try:
            await asyncio.sleep(AUDIT_RESUME_DELAY_S)
            for host_id, state in pending:
                if self._audits.get(host_id) is not state:
                    continue
                host = await self._ctx.hosts.get(host_id)
                if host is None:  # Server inzwischen gelöscht: nichts mehr abzufragen
                    await self._drop_audit_state(host_id, state["run_id"])
                    self._release_audit(host_id, state)
                    continue
                items.append((host, state))
        except BaseException:
            # Nicht dauerhaft als "läuft" stehen lassen; der Stand in der Datenbank bleibt für den nächsten Start.
            for host_id, state in pending:
                self._release_audit(host_id, state)
            raise
        if items:
            await self._audit_batch(items, resumed=True)
        return len(items)

    async def _drop_audit_state(self, host_id: str, run_id: str | None) -> None:
        async with self._ctx.db.session() as session:
            row = await session.get(BaselineRecord, f"{host_id}:{AUDIT_STATE_KIND}")
            if row is not None and (run_id is None or (row.data or {}).get("run_id") == run_id):
                await session.delete(row)

    async def _audit_batch(self, items: list[tuple[Host, dict[str, Any]]], *, resumed: bool = False) -> list[tuple[Host, av.LynisResult]]:
        results = await asyncio.gather(*(self._audit_one(h, st) for h, st in items), return_exceptions=True)
        pairs = [(h, r) for (h, _), r in zip(items, results, strict=True) if isinstance(r, av.LynisResult)]
        await self._ctx.ws.broadcast("defender", {"audits": len(pairs)})
        await self._notify_audits(pairs, resumed=resumed)
        return pairs

    async def _audit_one(self, host: Host, state: dict[str, Any]) -> av.LynisResult:
        run_id = state["run_id"]
        try:
            try:
                if state.get("started_at") is None:
                    if self._audit_slots.locked():
                        state["waiting"] = True  # nur für die Seite ("wartet seit ...")
                    async with self._audit_slots:
                        state.pop("waiting", None)
                        state["started_at"] = _now().timestamp()
                        await save_baseline(self._ctx, host.id, AUDIT_STATE_KIND, dict(state))
                        await self._ctx.ws.broadcast("defender", {"audit": run_id, "status": "running"})
                        result = await self._launch_audit(host, run_id, state["started_at"])
                else:
                    # Lief schon vor dem Neustart des Dashboards: nur weiter abfragen. Kennt der Server ihn nicht, wurde
                    # er nie gestartet.
                    result = await self._wait_audit(host, run_id, float(state["started_at"]), unknown_grace_s=0,
                                                    unknown_summary=ABORTED_BY_RESTART)
            except Exception as exc:  # noqa: BLE001 - jeder Fehler landet sichtbar am Audit
                _log.exception("shield_audit_failed host=%s run_id=%s", host.id, run_id)
                result = av.LynisResult(status="error", error=_describe(exc))
            try:
                await self._record_audit(host, state, result)
            except Exception:  # noqa: BLE001 - der Server darf nicht dauerhaft als "läuft" stehen bleiben
                _log.exception("shield_audit_record_failed host=%s run_id=%s", host.id, run_id)
            return result
        finally:
            self._release_audit(host.id, state)

    async def _launch_audit(self, host: Host, run_id: str, started_ts: float) -> av.LynisResult:
        launch = aj.launch_as_root(run_id, limit_s=AUDIT_LIMIT_S)
        unknown = aj.NOT_STARTED_MESSAGE
        reach_grace_s = None
        try:
            with self._ctx.exec.read_access(host):
                res = await self._ctx.exec.run(host, launch, timeout_s=AUDIT_LAUNCH_TIMEOUT_S, terminal_controls=True)
        except Exception as exc:  # noqa: BLE001
            # Der Start kann trotzdem geklappt haben (Verbindung erst danach weg): nachsehen. Meldet sich der Server
            # aber gar nicht mehr, nicht drei Stunden lang "läuft" zeigen.
            unknown = f"Das Audit konnte nicht gestartet werden: {_describe(exc)}"
            reach_grace_s = AUDIT_REACH_GRACE_S
        else:
            out, err = dt.command_streams(res.stdout, res.stderr)
            if av.NO_ROOT in out or av.NO_ROOT in err:
                return av.LynisResult(status="error", error=av.no_root_message(f"{out}\n{err}"))
            info = dt.parse_launch(out)
            if not info.started and info.method is None:  # schon der Ordner scheiterte: nichts gestartet
                lines = [ln for ln in f"{out}\n{err}".strip().splitlines() if not ln.startswith("@@")]
                reason = lines[-1][:200] if lines else "keine Rückmeldung"
                return av.LynisResult(status="error", error=f"Das Audit konnte auf dem Server nicht gestartet werden: {reason}")
        return await self._wait_audit(host, run_id, started_ts, unknown_grace_s=AUDIT_UNKNOWN_GRACE_S,
                                      unknown_summary=unknown, reach_grace_s=reach_grace_s)

    async def _poll_audit(self, host: Host, run_id: str) -> dt.Poll | av.LynisResult | None:
        """Eine Abfrage: der Stand (`dt.Poll`), ein den Lauf beendender Fehler (keine root-Rechte) oder None ohne Antwort."""
        try:
            with self._ctx.exec.read_access(host):
                res = await self._ctx.exec.run(
                    host, aj.poll_as_root(run_id), timeout_s=AUDIT_POLL_TIMEOUT_S, terminal_controls=True,
                )
        except Exception:  # noqa: BLE001 - Verbindung weg: weiter nachfragen
            return None
        out, err = dt.command_streams(res.stdout, res.stderr)
        if av.NO_ROOT in out or av.NO_ROOT in err:
            return av.LynisResult(status="error", error=av.no_root_message(f"{out}\n{err}"))
        poll = dt.parse_poll(out)
        return None if poll.state == "noreply" else poll

    async def _wait_audit(self, host: Host, run_id: str, started_ts: float, *, unknown_grace_s: float,
                          unknown_summary: str, reach_grace_s: float | None = None) -> av.LynisResult:
        """Fragt nach, bis der Lauf fertig ist; Verbindungsfehler werden ausgesessen. Ist die Obergrenze samt Frist erreicht
        (ab `started_ts`, auch über einen Neustart hinweg), wird der Lauf auf dem Server beendet (`_stop_audit`)."""
        deadline = started_ts + AUDIT_LIMIT_S + AUDIT_STOP_GRACE_S
        unknown_until = time.monotonic() + unknown_grace_s
        reach_until = None if reach_grace_s is None else time.monotonic() + reach_grace_s
        reached = False
        lost = 0
        while True:
            poll = await self._poll_audit(host, run_id)
            if isinstance(poll, av.LynisResult):
                return poll
            if poll is not None:
                reached = True
                if poll.state == "done":
                    return aj.parse_result(poll.output)
                lost = lost + 1 if poll.state == "lost" else 0
                if lost >= 2:  # zweimal hintereinander: kein Zufall beim Nachsehen
                    return av.LynisResult(status="error", error=aj.LOST_MESSAGE)
                if poll.state == "unknown" and time.monotonic() >= unknown_until:
                    return av.LynisResult(status="error", error=unknown_summary)
            if reach_until is not None and not reached and time.monotonic() >= reach_until:
                return av.LynisResult(status="error", error=unknown_summary)
            if _now().timestamp() >= deadline:
                return await self._stop_audit(host, run_id)
            await asyncio.sleep(AUDIT_POLL_INTERVAL_S)

    async def _stop_audit(self, host: Host, run_id: str) -> av.LynisResult:
        """Beendet einen Lauf über der Obergrenze auf dem Server (Lynis samt Unterprozessen, `audit_job.stop_command`)."""
        try:
            with self._ctx.exec.read_access(host):
                res = await self._ctx.exec.run(
                    host, aj.stop_as_root(run_id), timeout_s=AUDIT_STOP_TIMEOUT_S, terminal_controls=True,
                )
        except Exception as exc:  # noqa: BLE001
            return av.LynisResult(status="error", error=aj.unreachable_at_limit_message(_describe(exc), AUDIT_LIMIT_S))
        out, err = dt.command_streams(res.stdout, res.stderr)
        if av.NO_ROOT in out or av.NO_ROOT in err:
            return av.LynisResult(status="error", error=av.no_root_message(f"{out}\n{err}"))
        words = out.split()
        if "@@stopped" in words:
            _log.warning("shield_audit_stopped_at_limit host=%s run_id=%s", host.id, run_id)
            return av.LynisResult(status="error", error=aj.too_long_message(AUDIT_LIMIT_S))
        if "@@stuck" in words:
            return av.LynisResult(status="error", error=aj.stuck_message(AUDIT_LIMIT_S))
        # Der Lauf war gerade eben zu Ende: sein Ergebnis gilt.
        poll = await self._poll_audit(host, run_id)
        if isinstance(poll, av.LynisResult):
            return poll
        if poll is not None and poll.state == "done":
            return aj.parse_result(poll.output)
        return av.LynisResult(status="error", error=aj.LOST_MESSAGE)

    async def _record_audit(self, host: Host, state: dict[str, Any], result: av.LynisResult) -> None:
        """Speichert das Ergebnis (ID = Lauf-ID, ein zweites Speichern ändert nichts) und entfernt den Stand "läuft"
        in derselben Transaktion."""
        run_id = state["run_id"]
        async with self._ctx.db.session() as session:
            if await session.get(AuditRecord, run_id) is None:
                session.add(AuditRecord(
                    id=run_id, host_id=host.id, host_name=host.display_name or host.name or state.get("host_name") or host.id,
                    status=result.status, hardening_index=result.hardening_index,
                    warnings=result.warnings[:100], suggestions=result.suggestions[:200],
                    error=result.error, created_at=_now(),
                ))
            row = await session.get(BaselineRecord, f"{host.id}:{AUDIT_STATE_KIND}")
            if row is not None and (row.data or {}).get("run_id") == run_id:
                await session.delete(row)
        await self._ctx.ws.broadcast("defender", {"audit": run_id, "status": result.status})

    async def _notify_audits(self, results: list[tuple[Host, av.LynisResult]], *, resumed: bool = False) -> None:
        warnings = sum(len(r.warnings) for _, r in results if r.status == "ok")
        failed = sum(r.status != "ok" for _, r in results)
        if warnings or failed:
            lines = [
                f"- {h.display_name or h.name}: " + (
                    f"Index {r.hardening_index}, {len(r.warnings)} Warnung(en)" if r.status == "ok" else "Audit fehlgeschlagen."
                )
                for h, r in results
            ]
            if failed:
                lines.append("Den Grund zeigt der Bereich „Härtung“, wenn du Serverbefehle ausführen darfst.")
            if resumed:
                lines.append("Das Dashboard wurde währenddessen neu gestartet.")
            await self._ctx.notify.send(Notification(
                title=f"Härtungs-Audit: {warnings} Warnung(en), {failed} Fehler",
                body="\n".join(lines), severity=Severity.WARNING,
                payload={"notification_type": "shield.audit", "path": f"{SOC_PATH}?tab=hardening", "tags": ["shield"], **host_scope(h.id for h, _ in results)},
            ))

    # --- Status / Übersicht --------------------------------------------------------

    def forget_status(self, host_id: str) -> None:
        """Verwirft den gemerkten Stand eines Servers (etwa nach Installation), statt ihn bis zu 10 Minuten zu zeigen."""
        self._status_cache.pop(host_id, None)

    async def host_status(
        self, host: Host, *, refresh: bool = False, expected_ssh_identity: str | None = None,
    ) -> dict[str, Any]:
        cached = self._status_cache.get(host.id)
        if cached and not refresh and expected_ssh_identity is None and cached[0] > _now().timestamp() - 600:
            return cached[1]
        try:
            binding = {"expected_ssh_identity": expected_ssh_identity} if expected_ssh_identity else {}
            with self._ctx.exec.read_access(host):
                res = await self._ctx.exec.run(
                    host, av.STATUS_COMMAND, timeout_s=STATUS_TIMEOUT, terminal_controls=True, **binding,
                )
            st = av.parse_status(res.stdout or "")
            if getattr(res, "exit_code", 0) != 0 or not st.complete:
                self._status_cache.pop(host.id, None)
                return {"reachable": False, "error": "Virenschutzstatus konnte nicht vollständig gelesen werden.",
                        "clamav_installed": False, "lynis_installed": False}
            data = {
                "reachable": True, "clamav_installed": st.clamav_installed, "clamav_version": st.clamav_version,
                "signature_version": st.signature_version, "signature_date": st.signature_date,
                "signature_ts": protection.parse_signature_date(st.signature_date),
                "freshclam_active": st.freshclam_active, "lynis_installed": st.lynis_installed,
                "lynis_version": st.lynis_version, "quarantine_files": st.quarantine_files, "os_id": st.os_id,
                "rpm_ostree": st.rpm_ostree,
            }
            if st.init_system is not None:
                data["init_system"] = st.init_system
        except Exception as exc:
            if isinstance(exc, ActionBlocked) and exc.rule == "ssh_target_changed":
                raise ExcludeRefused(_PENTEST_SSH_CHANGED) from exc
            data = {"reachable": False, "error": _describe(exc, timeout_s=STATUS_TIMEOUT), "clamav_installed": False,
                    "lynis_installed": False}
        finally:
            if expected_ssh_identity is not None:
                self.forget_status(host.id)
        if expected_ssh_identity is None:
            self._status_cache[host.id] = (_now().timestamp(), data)
        return data

    def forget_readiness(self, host_id: str) -> None:
        """Verwirft die gemerkte Eignung für Echtzeit, etwa nachdem der Wächter umgestellt wurde."""
        self._readiness_cache.pop(host_id, None)

    async def realtime_readiness(
        self, host: Host, *, refresh: bool = False, expected_ssh_identity: str | None = None,
    ) -> dict[str, Any]:
        """Ob der Viren-Wächter auf dem Server in Echtzeit laufen könnte; liest nur, zehn Minuten gemerkt."""
        cached = self._readiness_cache.get(host.id)
        if cached and not refresh and expected_ssh_identity is None and cached[0] > _now().timestamp() - 600:
            return cached[1]
        try:
            binding = {"expected_ssh_identity": expected_ssh_identity} if expected_ssh_identity else {}
            with self._ctx.exec.read_access(host):
                res = await self._ctx.exec.run(
                    host, rt.READINESS_COMMAND, timeout_s=STATUS_TIMEOUT, terminal_controls=True, **binding,
                )
            data = {"reachable": True, **rt.readiness_dict(rt.parse_readiness(res.stdout or ""))}
        except Exception as exc:  # noqa: BLE001
            reason = STATUS_CHECK_FAILED
            if isinstance(exc, ActionBlocked) and exc.rule == "ssh_target_changed" and exc.detail:
                reason = exc.detail
            data = {"reachable": False, "possible": False, "error": _describe(exc, timeout_s=STATUS_TIMEOUT),
                    "reasons": [reason], "notes": []}
        if expected_ssh_identity is None:
            self._readiness_cache[host.id] = (_now().timestamp(), data)
        else:
            self.forget_readiness(host.id)
        return data

    async def overview(self, *, refresh: bool = False, show_output: bool) -> dict[str, Any]:
        hosts = await self.target_hosts()
        known_ids = {h.id for h in await self._ctx.hosts.list()}
        hosts = [h for h in hosts if h.id in known_ids]
        host_ids = [h.id for h in hosts]
        statuses = await asyncio.gather(*(self.host_status(h, refresh=refresh) for h in hosts))
        async with self._ctx.db.session() as session:
            last_scans: dict[str, ScanRecord] = {}
            for row in (await session.execute(
                select(ScanRecord).where(ScanRecord.host_id.in_(host_ids), ScanRecord.kind.in_(("quick", "deep", "custom")))
                .order_by(ScanRecord.started_at.desc()).limit(500)
            )).scalars():
                last_scans.setdefault(row.host_id, row)
            # Für den Schutzwert zählt der letzte fertige Scan: Ein gerade laufender (oder abgebrochener) soll den Wert
            # nicht senken, solange der vorige noch frisch ist (eigene Abfrage, damit viele neue Läufe ihn nicht verdrängen).
            last_done_at: dict[str, datetime] = {}
            for host_id, started_at in (await session.execute(
                select(ScanRecord.host_id, func.max(ScanRecord.started_at)).where(
                    ScanRecord.kind.in_(("quick", "deep", "custom")), ScanRecord.status.in_(("clean", "infected")),
                ).group_by(ScanRecord.host_id)
            )).all():
                last_done_at[host_id] = started_at
            last_audits: dict[str, AuditRecord] = {}
            last_ok_audits: dict[str, AuditRecord] = {}
            for row in (await session.execute(select(AuditRecord).where(AuditRecord.host_id.in_(host_ids))
                                              .order_by(AuditRecord.created_at.desc()).limit(500))).scalars():
                last_audits.setdefault(row.host_id, row)
                if row.status == "ok" and row.hardening_index is not None:
                    last_ok_audits.setdefault(row.host_id, row)
            counts: dict[str, int] = {}
            open_by_host: dict[str, int] = {}
            for host_id, status, count in (await session.execute(
                select(FindingRecord.host_id, FindingRecord.status, func.count())
                .where(FindingRecord.host_id.in_(known_ids))
                .group_by(FindingRecord.host_id, FindingRecord.status)
            )).all():
                counts[status] = counts.get(status, 0) + count
                if status == "detected":
                    open_by_host[host_id] = count
            # Was aus den Funden des letzten befallenen Scans wurde. Ein späterer Lauf (etwa der Wächter) hängt
            # wiedergefundene Funde an sich selbst (`scan_id`); darum zählen alle Läufe des Servers ab dem Scanstart.
            infected_last = {s.host_id: s for s in last_scans.values() if s.status == "infected"}
            scan_findings: dict[str, dict[str, int]] = {}
            if infected_last:
                earliest = min(s.started_at for s in infected_last.values())
                for host_id, finding_status, note, started_at in (await session.execute(
                    select(FindingRecord.host_id, FindingRecord.status, FindingRecord.note, ScanRecord.started_at)
                    .join(ScanRecord, ScanRecord.id == FindingRecord.scan_id)
                    .where(FindingRecord.host_id.in_(list(infected_last)), ScanRecord.started_at >= earliest)
                )).all():
                    if started_at >= infected_last[host_id].started_at:
                        if finding_status == "ignored" and note and any(
                            _is_folder_note(note, template) for template in (FOLDER_EXCLUDED_NOTE, PENTEST_EXCLUDED_NOTE)
                        ):
                            finding_status = "excluded"
                        counted = scan_findings.setdefault(host_id, {})
                        counted[finding_status] = counted.get(finding_status, 0) + 1
            since = _now() - timedelta(days=30)
            recent = (await session.execute(
                select(func.count()).select_from(FindingRecord).where(FindingRecord.host_id.in_(known_ids), FindingRecord.detected_at >= since)
            )).scalar_one()
            critical_events = (await session.execute(
                select(func.count()).select_from(SecurityEventRecord).where(
                    SecurityEventRecord.acknowledged.is_(False), SecurityEventRecord.severity == "critical",
                    SecurityEventRecord.host_id.in_(host_ids),
                )
            )).scalar_one() if host_ids else 0

        rows = []
        now = _now().timestamp()
        realtime_states = await load_baselines(self._ctx, rt.STATE_KIND)
        for host, st in zip(hosts, statuses, strict=True):
            if not show_output and st.get("error"):
                st = {**st, "error": STATUS_CHECK_FAILED}
            scan = last_scans.get(host.id)
            audit = last_audits.get(host.id)
            ok_audit = last_ok_audits.get(host.id)
            pentest = await load_baseline(self._ctx, host.id, PENTEST_EXCLUDES_KIND) or {}
            realtime = realtime_states.get(host.id) or {}
            reset_needed = await self._realtime_reset_needed(host.id, realtime)
            rows.append({
                "host_id": host.id, "host_name": host.display_name or host.name, "host_status": host.status.value,
                **st,
                **protection.signature_info(st.get("signature_ts"), now),
                "last_scan": scan_out(scan, show_output=show_output) if scan else None,
                "last_completed_scan_at": _ts(last_done_at.get(host.id)),
                "open_findings": int(open_by_host.get(host.id, 0)),
                "last_scan_outcome": scan_outcome(scan_findings.get(host.id)) if scan and scan.status == "infected" else None,
                "last_audit": {"status": audit.status, "hardening_index": audit.hardening_index, "warnings": len(audit.warnings),
                               "created_at": _ts(audit.created_at), "error": audit.error if show_output else None,
                               "output_hidden": not show_output} if audit else None,
                # Letztes erfolgreiches Audit: bleibt sichtbar, wenn das neueste gescheitert ist.
                "last_ok_audit": {"status": ok_audit.status, "hardening_index": ok_audit.hardening_index, "warnings": len(ok_audit.warnings),
                                  "created_at": _ts(ok_audit.created_at), "error": None} if ok_audit else None,
                "scanning": self._big_scan_running(host.id),
                "auditing": host.id in self._audits,
                # Laufendes (oder wartendes) Audit: seit wann, damit die Seite "läuft seit ..." zeigen kann.
                "audit_run": self.audit_run(host.id),
                "pentest_system": st.get("os_id") in PENTEST_SYSTEMS,
                "pentest_tools_excluded": bool(pentest.get("folders")),
                "realtime_configured": bool(realtime),
                "realtime_requested": bool(realtime.get("enabled")),
                "realtime_notice": await self.realtime_reconfigure_note(host.id, realtime),
                "realtime_reset": {"changed_at": realtime.get("changed_at")} if reset_needed else None,
            })

        open_threats = int(counts.get("detected", 0))
        protected = sum(1 for r in rows if r.get("clamav_installed"))
        indices = [r["last_ok_audit"]["hardening_index"] for r in rows if r.get("last_ok_audit")]
        settings = await self._settings()
        updates_state, _ = await load_update_states(self._ctx)
        # Der Schutzwert zählt auch Updates, Einbruchschutz und SSH-Einstellungen (protection.posture_penalty).
        penalty, reasons = protection.posture_penalty(
            [r["host_id"] for r in rows], updates_state, await load_baselines(self._ctx, "guard"), int(critical_events),
        )
        held_reboots: set[str] = set()
        if settings.get("auto_updates_enabled", False) and settings.get("auto_reboot", False):
            for h in auto_update_hosts(hosts, settings):
                st = updates_state.get(h.id) or {}
                # Nur ein gescheiterter Lauf hält den Neustart auf; ein laufender ist noch kein Grund zur Sorge.
                if (st.get("reboot_required") and not st.get("reboot_pending_since") and not no_auto_reboot(h, settings)
                        and await last_run_status(self._ctx, h.id) == "error"):
                    held_reboots.add(h.id)
        reasons = protection.signature_reasons(rows) + _scan_reasons(rows) + reasons
        return {
            "hosts": rows,
            "open_findings_by_host": dict(sorted(open_by_host.items())),
            "summary": {
                # "hosts" sind nur die prüfbaren Server (Linux, verwaltet, mit SSH-Zugang, ggf. passende Markierung);
                # "hosts_known" alle eingerichteten: Die Seite unterscheidet "keiner angelegt" von "keiner prüfbar".
                "hosts": len(rows), "hosts_known": len(known_ids), "protected": protected, "open_threats": open_threats,
                "quarantined": int(counts.get("quarantined", 0)),
                "neutralized_total": int(counts.get("quarantined", 0)) + int(counts.get("deleted", 0)),
                "findings_30d": int(recent),
                "avg_hardening": round(sum(indices) / len(indices)) if indices else None,
                "stale_signatures": sum(1 for r in rows if r.get("clamav_installed") and r.get("signature_stale") is True),
                "score": max(0, _score(rows, open_threats, indices) - penalty),
                # Was den Wert drückt, als kurze Sätze mit Punkten (offene Funde, Signaturen, Updates, Einbruchschutz, SSH).
                "score_reasons": ([f"{'1 offene Bedrohung' if open_threats == 1 else f'{open_threats} offene Bedrohungen'} (−{min(40, open_threats * 20)})"] if open_threats else [])
                + reasons,
            },
            "attention": protection.attention_items(rows, frozenset(held_reboots)),
            "config": {
                "auto_quarantine": settings.get("auto_quarantine", False),
                "realtime_enabled": settings.get("realtime_enabled", True),
                "watch_interval_min": watch_interval_min(settings),
                "quick_scan_cron": settings.get("quick_scan_cron") or DEFAULT_CRONS["quick"],
                "deep_scan_cron": settings.get("deep_scan_cron") or DEFAULT_CRONS["deep"],
                "audit_cron": settings.get("audit_cron") or DEFAULT_CRONS["audit"],
            },
        }

    async def send_briefing(self, updates: dict[str, Any] | None = None, guard: tuple[str | None, list[str]] | None = None) -> dict[str, Any]:
        overview = await self.overview(refresh=True, show_output=False)
        waiting = await self._waiting_approvals()
        crashes = await self._container_crashes()
        title, body, level = build_briefing(overview, await self._ctx.hosts.list(), updates, guard, waiting=waiting, crashes=crashes)
        sev = {"critical": Severity.CRITICAL, "warning": Severity.WARNING}.get(level, Severity.INFO)
        result = await self._ctx.notify.send(Notification(
            title=title, body=body, severity=sev,
            payload={"notification_type": "shield.briefing", "path": SOC_PATH, "tags": ["coffee"], "actions": briefing_buttons(waiting, crashes)},
        ))
        return {"title": title, "body": body, "level": level, "push": push_state(result)}

    async def _waiting_approvals(self) -> int | None:
        """Wie viele Aktionen (aller Module) auf eine Freigabe warten; `None`, wenn das nicht lesbar ist."""
        try:
            return int(await self._ctx.actions.waiting_count())
        except Exception:  # noqa: BLE001 - der Lagebericht kommt trotzdem, nur ohne diese Zeile
            _log.warning("shield_briefing_waiting_count_failed", exc_info=True)
            return None

    async def _container_crashes(self) -> list[dict[str, Any]]:
        """Abstürze der Container-Wache der letzten `BRIEFING_CRASH_WINDOW_H` Stunden je Container (Server + Name): Anzahl
        samt Wiederholungen und ob einer noch unbearbeitet ist (wie `IncidentHistory.merge_into_active`). Offene zuerst,
        dann die meisten; ohne lesbare Datenbank kommt der Bericht ohne diese Zeile."""
        since = _now() - timedelta(hours=BRIEFING_CRASH_WINDOW_H)
        try:
            async with self._ctx.db.session() as session:
                rows = (await session.execute(
                    select(IncidentRecord).where(IncidentRecord.is_crash.is_(True), IncidentRecord.created_at >= since)
                    .order_by(IncidentRecord.created_at.desc()).limit(500)
                )).scalars().all()
        except Exception:  # noqa: BLE001 - der Lagebericht kommt trotzdem, nur ohne diese Zeile
            _log.warning("shield_briefing_crashes_failed", exc_info=True)
            return []
        by_target: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            entry = by_target.setdefault((r.host_name, r.target), {"host": r.host_name, "target": r.target, "count": 0, "open": False})
            entry["count"] += occurrences_of(r.details if isinstance(r.details, dict) else None)
            unhandled = r.status in ("open", "proposed") or (r.status == "reviewed" and r.status_changed_at is None)
            entry["open"] = entry["open"] or unhandled
        return sorted(by_target.values(), key=lambda e: (not e["open"], -e["count"], e["host"], e["target"]))

    # --- Listen -----------------------------------------------------------------

    async def list_scans(
        self, *, host: str | None = None, limit: int = 100, include_watch: bool = False, show_output: bool,
    ) -> list[dict[str, Any]]:
        ids = [h.id for h in await self._ctx.hosts.list()]
        stmt = select(ScanRecord).where(ScanRecord.host_id.in_(ids)).order_by(ScanRecord.started_at.desc()).limit(limit)
        if host:
            stmt = stmt.where(ScanRecord.host_id == host)
        if not include_watch:
            stmt = stmt.where((ScanRecord.kind != "watch") | (ScanRecord.status != "clean"))
        async with self._ctx.db.session() as session:
            return [scan_out(r, show_output=show_output) for r in (await session.execute(stmt)).scalars()]

    async def list_findings(
        self, *, host: str | None = None, status: str | None = None, limit: int = 200,
    ) -> list[dict[str, Any]]:
        ids = [h.id for h in await self._ctx.hosts.list()]
        base = select(FindingRecord).where(FindingRecord.host_id.in_(ids)).order_by(FindingRecord.detected_at.desc())
        if host:
            base = base.where(FindingRecord.host_id == host)
        async with self._ctx.db.session() as session:
            if status:
                return [finding_out(r) for r in (await session.execute(base.where(FindingRecord.status == status).limit(limit))).scalars()]
            # Aktive und erledigte Funde getrennt begrenzen.
            active = FindingRecord.status.in_(ACTIVE_FINDING_STATUSES)
            rows = list((await session.execute(base.where(active).limit(ACTIVE_FINDINGS_LIMIT))).scalars())
            rows += list((await session.execute(base.where(~active).limit(limit))).scalars())
            rows.sort(key=lambda r: r.detected_at, reverse=True)
            return [finding_out(r) for r in rows]

    async def findings_page(
        self, *, host: str | None = None, status: str | None = None, active_only: bool = False,
        before: tuple[datetime, str] | None = None, limit: int | None = None,
        active: bool | None = None, offset: int = 0, cursor: str | None = None,
    ) -> dict[str, Any]:
        if limit is None:
            limit = 200 if active is not None else 5000
        if active is not None:
            return await self._active_findings_page(active=active, host=host, offset=offset, limit=limit, cursor=cursor)
        ids = [h.id for h in await self._ctx.hosts.list()]
        base = select(FindingRecord).where(FindingRecord.host_id.in_(ids))
        if host:
            base = base.where(FindingRecord.host_id == host)
        if status:
            base = base.where(FindingRecord.status == status)
        if active_only:
            base = base.where(FindingRecord.status.in_(ACTIVE_FINDING_STATUSES))
        page = base.order_by(FindingRecord.detected_at.desc(), FindingRecord.id.desc())
        if before is not None:
            detected_at, finding_id = before
            page = page.where(or_(
                FindingRecord.detected_at < detected_at,
                and_(FindingRecord.detected_at == detected_at, FindingRecord.id < finding_id),
            ))
        async with self._ctx.db.session() as session:
            total = (await session.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
            rows = (await session.execute(page.limit(limit + 1))).scalars().all()
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = f"{last.detected_at.astimezone(UTC).isoformat()}|{last.id}"
        return {"items": [finding_out(r) for r in rows[:limit]], "total": total, "next_cursor": next_cursor}

    async def _active_findings_page(
        self, *, active: bool, host: str | None = None, offset: int = 0, limit: int = 200, cursor: str | None = None,
    ) -> dict[str, Any]:
        cursor_at = None
        cursor_id = None
        if cursor is not None:
            try:
                stamp, cursor_id = cursor.split("|", 1)
                cursor_at = datetime.fromisoformat(stamp)
                if cursor_at.tzinfo is None or not cursor_id or len(cursor_id) > 64:
                    raise ValueError
                cursor_at = cursor_at.astimezone(UTC)
            except (ValueError, OverflowError) as exc:
                raise ValueError("Ungültige Seitenmarke für die Funde. Bitte die Liste neu laden.") from exc
        ids = [h.id for h in await self._ctx.hosts.list()]
        if host:
            ids = [host] if host in ids else []
        where = [FindingRecord.host_id.in_(ids)]
        if active:
            where.append(FindingRecord.status.in_(ACTIVE_FINDING_STATUSES))
        revision_column = FindingRevisionRecord.active_revision if active else FindingRevisionRecord.revision
        counter = select(func.coalesce(func.sum(revision_column), 0)).where(
            FindingRevisionRecord.host_key.in_(ids)
        ).scalar_subquery()
        totals = select(
            func.count().label("total"), counter.label("counter"),
        ).select_from(FindingRecord).where(*where).cte("finding_totals")
        stmt = select(FindingRecord).where(*where).order_by(FindingRecord.detected_at.desc(), FindingRecord.id).limit(limit + 1)
        if cursor_at is not None:
            # Die Seitenmarke bleibt gültig, auch wenn der letzte geladene Fund inzwischen erledigt wurde.
            stmt = stmt.where(or_(
                FindingRecord.detected_at < cursor_at,
                (FindingRecord.detected_at == cursor_at) & (FindingRecord.id > cursor_id),
            ))
        elif offset:
            # Hinter dem Listenende überspringt LIMIT 0 die Seitensuche in SQLite.
            total = select(totals.c.total).scalar_subquery()
            stmt = stmt.limit(case((total > offset, limit + 1), else_=0)).offset(offset)
        page = aliased(FindingRecord, stmt.cte())
        order = (page.detected_at.desc(), page.id)
        # Seite, Gesamtzahl und Revisionszähler stammen aus demselben SQLite-Stand.
        query = select(page, totals.c.total, totals.c.counter).select_from(totals).outerjoin(page, true()).order_by(*order)
        async with self._ctx.db.session() as session:
            results = (await session.execute(query)).all()
            first = results[0]
            rows = [row for row, _, _ in results if row is not None]
            has_more = len(rows) > limit
            rows = rows[:limit]
            next_cursor = f"{rows[-1].detected_at.isoformat()}|{rows[-1].id}" if has_more else None
            revision = sha256(repr((active, sorted(set(ids)), first.total, first.counter)).encode()).hexdigest()
            return {
                "items": [finding_out(row) for row in rows], "total": int(first.total), "offset": offset, "limit": limit,
                "next_cursor": next_cursor, "revision": revision,
            }

    async def latest_audits(self, *, show_output: bool) -> list[dict[str, Any]]:
        ids = [h.id for h in await self._ctx.hosts.list()]
        async with self._ctx.db.session() as session:
            rows = (await session.execute(select(AuditRecord).where(AuditRecord.host_id.in_(ids))
                                          .order_by(AuditRecord.created_at.desc()).limit(500))).scalars()
            latest: dict[str, AuditRecord] = {}
            for r in rows:
                latest.setdefault(r.host_id, r)
            return [audit_out(r, show_output=show_output) for r in latest.values()]

    async def finding(self, finding_id: str) -> dict[str, Any] | None:
        row = await self._finding(finding_id)
        return finding_out(row) if row else None


# Obergrenze für offene Funde und Quarantäne in der bisherigen Fundliste.
ACTIVE_FINDINGS_LIMIT = 5000

DEFAULT_CRONS = {"quick": "0 2 * * *", "deep": "30 3 * * 0", "audit": "0 1 * * *", "briefing": "0 7 * * *"}


def push_state(result: Any) -> str:
    """Was mit der Meldung auf dem Weg aufs Handy passiert ist: sent, suppressed, skipped, not_delivered oder unknown."""
    delivered = getattr(result, "delivered", None)
    if result is None or delivered is None:
        return "unknown"  # ältere Kerne liefern kein Ergebnis
    if getattr(result, "suppressed", False):
        return "suppressed"  # Wartungsfenster; die Meldung steht trotzdem unter "Meldungen"
    if delivered:
        return "sent"
    # skipped: Mindest-Stufe des Kanals nicht erreicht. not_delivered: keiner eingerichtet oder einer ausgefallen,
    # und ein Ausfall geht vor, auch wenn ein anderer Kanal nur übersprungen hat.
    return "skipped" if getattr(result, "skipped", None) is True else "not_delivered"


BRIEFING_CRASH_WINDOW_H = 24
BRIEFING_MAX_BUTTONS = 3


def briefing_buttons(waiting: int | None, crashes: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Knöpfe der Meldung (höchstens `BRIEFING_MAX_BUTTONS`): erst, was wartet (Freigaben, Abstürze), dann feste Reiter."""
    urgent: list[dict[str, str]] = []
    if waiting:
        urgent.append({"label": "Freigaben", "path": "/actions"})
    if crashes:
        urgent.append({"label": "Container-Wache", "path": f"{SOC_PATH}?tab=containers"})
    fixed = [{"label": "Updates", "path": f"{SOC_PATH}?tab=updates"}, {"label": "Einbruchschutz", "path": f"{SOC_PATH}?tab=guard"}]
    return (urgent + fixed)[:BRIEFING_MAX_BUTTONS]


def build_briefing(
    overview: dict[str, Any], hosts_all: list[Any], updates: dict[str, Any] | None = None,
    guard: tuple[str | None, list[str]] | None = None, *, waiting: int | None = None,
    crashes: list[dict[str, Any]] | None = None,
) -> tuple[str, str, str]:
    """Titel, Text und Stufe des Lageberichts; ein Blick aufs Handy soll genügen.

    Der Titel nennt keine Tageszeit, denn der Bericht kommt auch auf Knopfdruck um 21:45 Uhr."""
    sm = overview["summary"]
    down = [h.display_name or h.name for h in hosts_all if getattr(h.status, "value", h.status) == "down"]
    if not hosts_all:
        lines = ["Server: noch keiner eingerichtet – füge unter Einstellungen → Server & Zugänge den ersten hinzu."]
    else:
        lines = [f"Server: {len(hosts_all) - len(down)}/{len(hosts_all)} erreichbar" + (f" – aus/weg: {', '.join(down[:6])}" if down else "")]
    if sm["hosts"] == 0:
        # Ohne prüfbaren Server gibt es nichts zu bewerten, kein "Schutzwert 0/100". Offene Funde aus älteren Scans
        # bleiben aber offen (auch wenn der Server fehlt) und gehören in den Bericht.
        lines.append("Virenschutz: noch nichts zu prüfen – geprüft werden Linux-Server mit SSH-Zugang (und, falls eingestellt, der passenden Markierung).")
        if sm["open_threats"]:
            lines.append(f"Bedrohungen: {sm['open_threats']} offen, {sm['quarantined']} in Quarantäne, {sm['findings_30d']} Funde in 30 Tagen")
    else:
        # Der Schutzwert zählt mehr als den Virenschutz (Updates, SSH, Ereignisse), deshalb nicht "Virenschutz: …".
        lines.append(f"Schutzwert {sm['score']}/100 · Virenschutz: {sm['protected']}/{sm['hosts']} Server mit ClamAV")
        lines.append(f"Bedrohungen: {sm['open_threats']} offen, {sm['quarantined']} in Quarantäne, {sm['findings_30d']} Funde in 30 Tagen")
    if sm.get("avg_hardening") is not None:
        lines.append(f"Härtung: Ø {sm['avg_hardening']}/100 (Lynis)")
    problems = []
    if updates and updates.get("summary", {}).get("checked"):
        us = updates["summary"]
        lines.append(
            f"Updates: {us['packages']} offen" + (f", davon {us['security']} Sicherheit" if us["security"] else "")
            + (f" · Neustart nötig: {us['reboot']} Server" if us["reboot"] else "")
        )
        for h in updates.get("hosts", []):
            st = h.get("status") or {}
            if st.get("security_count"):
                problems.append(f"{h['host_name']}: {st['security_count']} Sicherheitsupdate(s)")
    if guard and guard[0]:
        lines.append(guard[0])
        problems.extend(guard[1])
    # Vergessene Freigaben und Sorgenkinder der Container-Wache sollen auffallen.
    if waiting:
        lines.append(
            f"Freigaben: {waiting} Vorschlag wartet" if waiting == 1 else f"Freigaben: {waiting} Vorschläge warten"
        )
        lines[-1] += " auf deine Bestätigung (unter „Aktionen“)"
    if crashes:
        parts = [f"{c['target']} auf {c['host']} {c['count']}×" + (" (noch offen)" if c["open"] else "") for c in crashes[:4]]
        more = f" und {len(crashes) - 4} weitere" if len(crashes) > 4 else ""
        lines.append(f"Container-Abstürze ({BRIEFING_CRASH_WINDOW_H} h): " + ", ".join(parts) + more)
    attention = bool(waiting) or any(c["open"] for c in crashes or [])
    for h in overview["hosts"]:
        scan = h.get("last_scan") or {}
        # Alte Signaturen und ausgeschaltetes Update sind fast immer dasselbe Problem: ein Eintrag je Server, sonst
        # verdrängen sie bei mehreren Servern die übrigen Punkte (die Liste ist auf sechs begrenzt).
        sig_problem = protection.signature_problem(h)
        if not h.get("clamav_installed") and h.get("reachable") is not False:
            problems.append(f"{h['host_name']}: kein ClamAV")
        elif scan.get("status") == "error":
            problems.append(f"{h['host_name']}: letzter Scan fehlgeschlagen")
        elif h.get("freshclam_active") is False and not sig_problem:
            problems.append(f"{h['host_name']}: Signatur-Update aus")
        if sig_problem:
            problems.append(sig_problem + (", Signatur-Update aus" if h.get("freshclam_active") is False else ""))
    if problems:
        lines.append("Zu tun: " + "; ".join(problems[:6]))
    level = "critical" if sm["open_threats"] else ("warning" if (down or problems or attention) else "info")
    if level == "critical":
        title = "Lagebericht – Bedrohung offen!"
    elif level == "warning":
        title = "Lagebericht – es gibt etwas zu tun"
    elif not hosts_all:
        title = "Lagebericht – noch kein Server eingerichtet"
    elif sm["hosts"] == 0:
        # Server sind da, aber keiner ist prüfbar (z. B. ohne SSH-Zugang): "alles im grünen Bereich" wäre gelogen.
        title = "Lagebericht – noch nichts geprüft"
    else:
        title = "Lagebericht – alles im grünen Bereich"
    return title, "\n".join(lines), level


def _completed_scan_at(row: dict[str, Any]) -> float | None:
    """Beginn des letzten fertigen Scans (sauber oder mit Fund); ein laufender zählt nicht, sonst fiele der Schutzwert
    währenddessen und spränge danach zurück."""
    if "last_completed_scan_at" in row:
        return row["last_completed_scan_at"]
    scan = row.get("last_scan") or {}
    return scan.get("started_at") if scan.get("status") in ("clean", "infected") else None


SCAN_FRESH_S = 8 * 86400
"""So lange zählt ein fertiger Scan als aktuell."""
SCAN_FRESH_POINTS = 25


def _scan_fresh(row: dict[str, Any], now: float) -> bool:
    return (_completed_scan_at(row) or 0) > now - SCAN_FRESH_S


def _scan_reasons(rows: list[dict[str, Any]]) -> list[str]:
    """Sätze für „Was den Schutzwert senkt“ zum Scannen: Server ohne fertigen Scan in 8 Tagen (mit Abzug) und Server mit
    gescheitertem letztem Scan (ohne Abzug, es zählt der vorige; ein dauerhaft scheiternder Scan soll aber auffallen)."""
    if not rows:
        return []
    now = _now().timestamp()
    out: list[str] = []
    stale = [r for r in rows if not _scan_fresh(r, now)]
    if stale:
        points = round(SCAN_FRESH_POINTS * len(stale) / len(rows))
        names = ", ".join(r["host_name"] for r in stale[:3]) + (f" und {len(stale) - 3} weitere" if len(stale) > 3 else "")
        out.append(f"Kein fertiger Scan in den letzten 8 Tagen: {names} (−{points})")
    failed = [r for r in rows if (r.get("last_scan") or {}).get("status") == "error"]
    for r in failed[:3]:
        out.append(f"Letzter Scan auf {r['host_name']} fehlgeschlagen")
    return out


def _score(rows: list[dict[str, Any]], open_threats: int, indices: list[int]) -> int:
    """Grobe Schutz-Note 0-100 aus Abdeckung, aktuellen Scans, offenen Funden, Härtungsindex und veralteten Signaturen."""
    if not rows:
        return 0
    now = _now().timestamp()
    covered = sum(1 for r in rows if r.get("clamav_installed")) / len(rows)
    fresh = sum(1 for r in rows if _scan_fresh(r, now)) / len(rows)
    hardening = (sum(indices) / len(indices) / 100) if indices else 0.5
    score = 40 * covered + SCAN_FRESH_POINTS * fresh + 25 * hardening + 10
    score -= min(40, open_threats * 20)
    score -= protection.signature_penalty(rows)
    return max(0, min(100, round(score)))


def _lost_in_flight(exc: BaseException) -> bool:
    """Riss die Verbindung ab oder blieb die Antwort aus, nachdem der Befehl losgeschickt war?"""
    if getattr(exc, "readable", False):
        return False  # Fehler beim Verbindungsaufbau aus dem Kern: Der Befehl ging nie hinaus.
    if isinstance(exc, TimeoutError | ConnectionError):
        return True
    return any(cls.__module__.split(".")[0] == "asyncssh" for cls in type(exc).__mro__)


def _describe(exc: BaseException, *, timeout_s: float | None = None) -> str:
    """Lesbarer Grund zu einer Ausnahme aus `ctx.exec.run` (und dem Weg dorthin); bei Zeitlimit mit Dauer `timeout_s`."""
    text = str(exc).strip()
    # SSH-Fehler (`core.ssh.SshError`) tragen `readable` und schon einen deutschen Satz. Sie gehen dem `TimeoutError`
    # vor: `SshTimeout` ist auch einer, und "Server nicht erreichbar" soll nicht wie "Lauf dauerte zu lange" aussehen.
    if getattr(exc, "readable", False) and text:
        return text
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        if timeout_s:
            return f"Zeitüberschreitung: Der Vorgang dauerte länger als {av.duration_text(timeout_s)} und wurde abgebrochen."
        return "Zeitüberschreitung – der Vorgang hat zu lange gebraucht."
    # Verbindungsfehler wie `ConnectionLost` kommen aus der SSH-Bibliothek ohne deutschen Text an.
    if isinstance(exc, ConnectionError) or any(cls.__module__.split(".")[0] == "asyncssh" for cls in type(exc).__mro__):
        return f"{_CONNECTION_ABORT} ({text})." if text else CONNECTION_REASON
    return text or type(exc).__name__
