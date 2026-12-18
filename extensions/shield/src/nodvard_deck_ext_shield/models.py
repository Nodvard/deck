"""Tabellen der Erweiterung mit eigener Base und den Spalten ihrer Migrationen."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from nodvard_deck.db.base import UTCDateTime
from sqlalchemy import JSON, Boolean, Connection, Integer, LargeBinary, String, Text, event, false, inspect
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class IncidentRecord(Base):
    __tablename__ = "ext_nexus_soc_incidents"

    # Dieselbe ID steht als `correlation_id` im Kern-Audit-Log.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[str | None] = mapped_column(String(64), index=True)
    host_name: Mapped[str] = mapped_column(String(255), index=True)
    target: Mapped[str] = mapped_column(String(255), index=True)
    message: Mapped[str] = mapped_column(Text())
    is_crash: Mapped[bool] = mapped_column(Boolean(), default=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSON(), default=dict)
    # open | proposed | reviewed | resolved | dismissed
    status: Mapped[str] = mapped_column(String(20), index=True)
    ai_summary: Mapped[str | None] = mapped_column(Text())
    action_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    status_changed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class IncidentQueueRecord(Base):
    """Noch nicht gemeldeter Vorfall des Sammelfensters; wird nach einem Neustart wieder aufgenommen."""

    __tablename__ = "ext_nexus_soc_incident_queue"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # = Vorfall-ID
    host_id: Mapped[str | None] = mapped_column(String(64))
    host_name: Mapped[str] = mapped_column(String(255))
    target: Mapped[str] = mapped_column(String(255))
    message: Mapped[str] = mapped_column(Text())
    details: Mapped[dict[str, Any]] = mapped_column(JSON(), default=dict)
    # offen | verarbeitet | fehlgeschlagen
    status: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    # Für das Aufräumen alter Einträge.
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Nach MAX_ATTEMPTS Fehlversuchen wird der Eintrag "fehlgeschlagen".
    attempts: Mapped[int] = mapped_column(Integer(), default=0)
    # Ein erneuter Versuch schlägt nichts ein zweites Mal vor, sondern meldet mit diesem Stand weiter.
    action_id: Mapped[str | None] = mapped_column(String(64))
    ai_summary: Mapped[str | None] = mapped_column(Text())
    # Wird vor dem Vorschlag gesetzt (bei voller Autonomie führt das Gate ihn sofort aus). Fehlt danach
    # `action_id`, ist unklar, ob er entstand: dann nur melden, nie ein zweiter Vorschlag.
    proposal_started: Mapped[bool] = mapped_column(Boolean(), default=False)


# Virenschutz: Scans, Funde, Härtungs-Audits.


class ScanRecord(Base):
    __tablename__ = "ext_nexus_soc_scans"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[str] = mapped_column(String(64), index=True)
    host_name: Mapped[str] = mapped_column(String(255))
    # quick | deep | watch | custom
    kind: Mapped[str] = mapped_column(String(16), index=True)
    paths: Mapped[list[str]] = mapped_column(JSON(), default=list)
    # manual | schedule
    trigger: Mapped[str] = mapped_column(String(16))
    # running | clean | infected | error
    status: Mapped[str] = mapped_column(String(16), index=True)
    files_scanned: Mapped[int | None] = mapped_column(Integer())
    start_failed: Mapped[bool] = mapped_column(Boolean(), default=False, server_default="0")
    watch_window_min: Mapped[int | None] = mapped_column(Integer())
    watch_complete: Mapped[bool | None] = mapped_column(Boolean())
    watch_batch: Mapped[str | None] = mapped_column(String(16))
    infected: Mapped[int] = mapped_column(Integer(), default=0)
    error: Mapped[str | None] = mapped_column(Text())
    output_tail: Mapped[str | None] = mapped_column(Text())
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class FindingRecord(Base):
    __tablename__ = "ext_nexus_soc_findings"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scan_id: Mapped[str | None] = mapped_column(String(64), index=True)
    host_id: Mapped[str] = mapped_column(String(64), index=True)
    host_name: Mapped[str] = mapped_column(String(255))
    path: Mapped[str] = mapped_column(Text())
    path_bytes: Mapped[bytes | None] = mapped_column(LargeBinary())  # Nur wenn der Anzeigename Bytes ersetzt.
    signature: Mapped[str] = mapped_column(String(255))
    # detected | quarantined | restored | deleted | ignored
    status: Mapped[str] = mapped_column(String(16), index=True)
    quarantine_path: Mapped[str | None] = mapped_column(Text())
    original_mode: Mapped[str | None] = mapped_column(String(8))
    note: Mapped[str | None] = mapped_column(Text())
    reopened_while_excluded: Mapped[bool] = mapped_column(Boolean(), server_default=false())
    detected_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    status_changed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


ACTIVE_FINDING_STATUSES = ("detected", "quarantined")


class FindingRevisionRecord(Base):
    __tablename__ = "ext_shield_finding_revisions"

    # Der Schlüssel bleibt beim Server-Merge stehen. Dort ändern sich Serverauswahl oder Fundzahl.
    host_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer())
    active_revision: Mapped[int] = mapped_column(Integer())


def _advance_finding_revision(connection: Connection, host_key: str, active: bool) -> None:
    counters = FindingRevisionRecord.__table__.c
    connection.execute(
        insert(FindingRevisionRecord)
        .values(host_key=host_key, revision=1, active_revision=int(active))
        .on_conflict_do_update(
            index_elements=[counters.host_key],
            set_={"revision": counters.revision + 1, "active_revision": counters.active_revision + int(active)},
        )
    )


@event.listens_for(FindingRecord, "after_insert")
@event.listens_for(FindingRecord, "after_delete")
def _track_finding_membership(_mapper, connection: Connection, row: FindingRecord) -> None:
    _advance_finding_revision(connection, row.host_id, row.status in ACTIVE_FINDING_STATUSES)


@event.listens_for(FindingRecord, "after_update")
def _track_finding_change(_mapper, connection: Connection, row: FindingRecord) -> None:
    attrs = inspect(row).attrs
    # Nur Felder der API-Antwort ändern den Listenstand.
    fields = ("id", "scan_id", "host_id", "host_name", "path", "signature", "status", "quarantine_path",
              "note", "detected_at", "status_changed_at")
    if not any(attrs[field].history.has_changes() for field in fields):
        return
    previous_status = next(iter(attrs.status.history.deleted), row.status)
    previous_host = next(iter(attrs.host_id.history.deleted), row.host_id)
    was_active = previous_status in ACTIVE_FINDING_STATUSES
    is_active = row.status in ACTIVE_FINDING_STATUSES
    if previous_host != row.host_id:
        _advance_finding_revision(connection, previous_host, was_active)
    else:
        is_active = is_active or was_active
    _advance_finding_revision(connection, row.host_id, is_active)


class AuditRecord(Base):
    __tablename__ = "ext_nexus_soc_audits"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[str] = mapped_column(String(64), index=True)
    host_name: Mapped[str] = mapped_column(String(255))
    # ok | error
    status: Mapped[str] = mapped_column(String(16))
    hardening_index: Mapped[int | None] = mapped_column(Integer())
    warnings: Mapped[list[str]] = mapped_column(JSON(), default=list)
    suggestions: Mapped[list[str]] = mapped_column(JSON(), default=list)
    error: Mapped[str | None] = mapped_column(Text())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)


# Update-Zentrale, Einbruchschutz und Datei-Wächter.


class UpdateRunRecord(Base):
    """Ein Einspiel-Lauf (Updates, Aufräumen, Neustart), manuell oder automatisch."""

    __tablename__ = "ext_nexus_soc_update_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[str] = mapped_column(String(64), index=True)
    host_name: Mapped[str] = mapped_column(String(255))
    # all | security | cleanup | reboot
    mode: Mapped[str] = mapped_column(String(16))
    # manual | schedule
    trigger: Mapped[str] = mapped_column(String(16))
    # running | ok | error
    status: Mapped[str] = mapped_column(String(16), index=True)
    upgraded: Mapped[int] = mapped_column(Integer(), default=0)
    summary: Mapped[str | None] = mapped_column(Text())
    output_tail: Mapped[str | None] = mapped_column(Text())
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Name des entkoppelten Laufs auf dem Server (`detached.py`); gesetzt heißt: nach einem Neustart wieder aufnehmen.
    remote_id: Mapped[str | None] = mapped_column(String(64))
    # Freigegebene Aktion, deren entkoppelter Lauf hier fortgesetzt wird.
    action_id: Mapped[str | None] = mapped_column(String(64), index=True)
    # Belegtes Ergebnis, bis die freigegebene Aktion nach einem Neustart abgeglichen ist.
    action_result: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    # Bis dahin fragt die Update-Zentrale nach ihrer Wartezeit noch nach; der Fehler an der Zeile ist so lange vorläufig.
    late_until: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # restart | lost | missing | no_reply. Die Zusammenfassung kann beliebige Serverausgabe enthalten.
    error_kind: Mapped[str | None] = mapped_column(String(16))


class GuestRunRecord(Base):
    """Ein Update-Lauf eines Proxmox-Gasts mit Snapshot vorher."""

    __tablename__ = "ext_shield_guest_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str | None] = mapped_column(String(64), index=True)
    host_id: Mapped[str] = mapped_column(String(64), index=True)
    host_name: Mapped[str] = mapped_column(String(255))
    connection: Mapped[str] = mapped_column(String(255))
    node: Mapped[str] = mapped_column(String(255))
    # lxc | qemu
    kind: Mapped[str] = mapped_column(String(8))
    vmid: Mapped[str] = mapped_column(String(16))
    # ssh | pct | agent
    way: Mapped[str] = mapped_column(String(8))
    was_running: Mapped[bool] = mapped_column(Boolean(), default=True)
    # Gesetzt, solange Deck den Snapshot dieses Laufs bei Proxmox erwartet.
    snapshot: Mapped[str | None] = mapped_column(String(40))
    # queued | snapshotting | starting | updating | checking | stopping | ok | error | rolled_back
    status: Mapped[str] = mapped_column(String(16), index=True)
    upgraded: Mapped[int] = mapped_column(Integer(), default=0)
    summary: Mapped[str | None] = mapped_column(Text())
    output_tail: Mapped[str | None] = mapped_column(Text())
    # Zeile des Einspiel-Laufs in `ext_nexus_soc_update_runs`, wenn Deck den Gast direkt aktualisiert.
    update_run_id: Mapped[str | None] = mapped_column(String(64))
    proposed_by: Mapped[str | None] = mapped_column(String(128))
    approved_by: Mapped[str | None] = mapped_column(String(128))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class BaselineRecord(Base):
    """Zuletzt gesehener oder bestätigter Stand je Server und Art (updates, ports, logins, files, guard)."""

    __tablename__ = "ext_nexus_soc_baselines"

    id: Mapped[str] = mapped_column(String(160), primary_key=True)  # "<host_id>:<kind>"
    host_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON(), default=dict)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class SecurityEventRecord(Base):
    """Sicherheitsereignis aus Einbruchschutz oder Datei-Wächter."""

    __tablename__ = "ext_nexus_soc_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[str] = mapped_column(String(64), index=True)
    host_name: Mapped[str] = mapped_column(String(255))
    kind: Mapped[str] = mapped_column(String(32), index=True)
    # info | warning | critical
    severity: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(255))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON(), default=dict)
    acknowledged: Mapped[bool] = mapped_column(Boolean(), default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)


class WeeklyReportRecord(Base):
    __tablename__ = "ext_shield_weekly_reports"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    period_start: Mapped[datetime] = mapped_column(UTCDateTime)
    period_end: Mapped[datetime] = mapped_column(UTCDateTime)
    data: Mapped[dict[str, Any]] = mapped_column(JSON())
    notified_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
