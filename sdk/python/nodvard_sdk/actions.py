"""Aktionen und das Gate.

Vorschlagen und Ausführen sind getrennte Schritte mit einem gespeicherten Datensatz dazwischen.
"""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from .types import Actor, Risk


class ActionStatus(str, enum.Enum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    EXECUTING = "executing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"
    EXPIRED = "expired"
    DISMISSED = "dismissed"


class GateOutcome(str, enum.Enum):
    ALLOW = "allow"
    REQUIRE_CONFIRMATION = "require_confirmation"
    DENY = "deny"


class ActionSpec(BaseModel):
    """Was eine Extension als ausführbare Aktion anmeldet.

    Der Kern bietet sie generisch an (Host-Seite, Widget-Aktion), ohne zu wissen, was sie fachlich tut.
    """

    action_type: str            # "shell.exec", "vm.start", "script.run"
    label: str
    description: str | None = None
    icon: str | None = None
    default_risk: Risk = Risk.MEDIUM
    params_schema: dict[str, Any] | None = None   # JSON-Schema
    permissions: list[str] = Field(default_factory=list)
    host_bound: bool = True
    """False: nicht auf der Server-Seite und nicht per POST /hosts/{id}/actions/{typ} auslösbar, nur über
    ctx.actions.propose der Extension (etwa wenn sie den Befehl selbst aus eigenen, geprüften Feldern baut)."""

    confirm_text: str | None = None
    host_tags: list[str] = Field(default_factory=list)
    """Nur für Hosts mit mindestens einem dieser Tags angeboten (leer = jeder Host); so erscheint
    "Container neu starten" nicht auf einem Proxmox-Knoten ohne Docker."""

    command_field: str | None = None
    """Payload-Feld, das die Sperrlisten-Prüfung des Gates untersucht. Pflicht, wenn der Payload einen auszuführenden
    Befehl enthält (z. B. "command"): Das Gate rät nicht und prüft auch nicht den ganzen Payload."""

    fingerprint_exclude_fields: list[str] = Field(default_factory=list)
    """Payload-Felder, die bei der Wiederholungssperre nicht zählen, etwa einmalige Bestätigungstoken."""

    require_confirmation: bool = False
    """Die Aktion braucht eine einzelne Freigabe, auch bei Vollautonomie oder einer Dauerfreigabe."""

    caller_permissions: list[str] | None = None
    """Rechte der Aufrufenden bei `ctx.actions.propose`, mit `None` wie in `permissions`."""


# Die Extension prüft, ob die Freigabe noch zum Vorschlag passt (bei Skripten: Inhalt, Parameter, Ziel, Zeitplan,
# Zielserver und Konto unverändert). Das Gate prüft danach selbst, ob `granted_by_user_id` noch aktiv ist und
# Dauerfreigaben sowie Aktionen dieser Risikostufe bestätigen darf.
class StandingApproval(BaseModel):
    """Eine Dauerfreigabe, die ein Mensch vorab erteilt hat (z. B. "dieses Skript darf nach Zeitplan ohne Klick laufen,
    solange es sich nicht ändert"). Die Extension braucht dafür die Berechtigung `actions.standing_approval`.
    Vorschläge einer KI laufen nie über eine Dauerfreigabe."""

    granted_by_user_id: str
    granted_at: datetime
    label: str | None = None
    """Kurzer Text für das Protokoll, z. B. "Skript 'lynis' (Dauerfreigabe)"."""


# KI-Aktionen starten als Vorschlag mit Bestätigung; volle Autonomie gibt es nur per ausdrücklichem Schalter.
class ActionRequest(BaseModel):
    """Ein Vorschlag an das Gate. Niemals direkt ausgeführt."""

    action_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    host_ref: str | None = None
    risk: Risk = Risk.MEDIUM
    proposed_by: Actor
    reason: str
    """Pflichtfeld: jede vorgeschlagene Aktion muss begründet sein (leerer Text ist ein Fehler)."""
    correlation_id: str | None = None
    idempotency_key: str | None = None
    expires_in_s: int | None = None
    # Das Gate hängt an `reason` selbst an, was passiert ist ("ohne Klick, lief mit Dauerfreigabe vom <Datum> durch
    # <Benutzer>" bzw. warum sie nicht galt); `reason` der Extension nennt also nur, WAS laufen soll.
    standing_approval: StandingApproval | None = None
    """Optional: Berufung auf eine Dauerfreigabe (`StandingApproval`). Hält sie der Prüfung im Gate stand, läuft die
    Aktion ohne Klick an, sonst wird es ein normaler Vorschlag. Im `ActionRequest` an den Executor steht das Feld nur,
    wenn die Aktion wirklich ohne Klick anlief; nach einer Freigabe per Klick ist es None."""

    @field_validator("reason")
    @classmethod
    def _reason_not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError(
                "ActionRequest.reason ist Pflicht — jede ausgeführte UND jede "
                "abgelehnte Aktion muss begründet im Audit-Log stehen."
            )
        return v.strip()


class GateDecision(BaseModel):
    """Die Antwort des Kerns auf einen Vorschlag."""

    action_id: str
    outcome: GateOutcome
    status: ActionStatus
    rule: str | None = None
    """Welche Regel gegriffen hat — z. B. 'deny_pattern:rm-rf-root', 'flap_limit',
    'autonomy:propose', 'rbac:actions.approve:high'. Landet im Audit und in der UI."""
    detail: str | None = None
    expires_at: datetime | None = None


REQUEST_WAIT_S: float = 20.0
"""Sekunden, die eine HTTP-Anfrage höchstens auf das Ergebnis einer sofort freigegebenen Aktion wartet; Routen reichen
sie als `ctx.actions.propose(..., wait_s=REQUEST_WAIT_S)` durch. Läuft die Aktion danach noch, meldet die Entscheidung
`executing`."""


class ActionResult(BaseModel):
    success: bool
    exit_code: int | None = None
    output: str | None = None
    error: str | None = None
    duration_ms: int | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class DryRunReport(BaseModel):
    would_change: bool
    summary: str
    detail: dict[str, Any] = Field(default_factory=dict)
