"""Aktions-Gate: Sperrliste, Anti-Flapping, Autonomie-Entscheidung und Audit für Vorschläge von Extensions und Nutzern."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from nodvard_sdk import (
    ActionRequest,
    ActionResult,
    ActionSpec,
    Actor,
    GateDecision,
    GateOutcome,
    HostProvider,
    Risk,
    StandingApproval,
)
from nodvard_sdk.actions import REQUEST_WAIT_S, ActionStatus
from nodvard_sdk.capabilities import ActionExecutor
from nodvard_sdk.errors import error_message
from nodvard_sdk.types import Event
from sqlalchemy import or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import utcnow
from ..db.session import release_connection, session_scope
from ..models import Action, Host
from . import deny_patterns, known_actors
from .action_output import audit_result
from .events import get_event_bus
from .flap import check_and_record as _flap_check_and_record
from .host_actions import provider_action_specs, undeclared_field

logger = logging.getLogger("nodvard_deck.gate")

_RISK_ORDER = {Risk.LOW: 0, Risk.MEDIUM: 1, Risk.HIGH: 2, Risk.CRITICAL: 3}

DEFAULT_EXPIRES_IN_S = 24 * 60 * 60
"""Unbestätigte Vorschläge verfallen nach 24 h."""


def _actor_from_row(action: Action) -> Actor:
    from nodvard_sdk import ActorType

    return Actor(type=ActorType(action.proposed_by_type), id=action.proposed_by_id)


def _via(ext_id: str, proposer: Actor) -> dict[str, str]:
    """Nennt im Protokoll das Modul, wenn der Vorschlag nicht unter dessen heutiger Kennung kommt."""
    # `core` tragen die Aktionen aus der Oberfläche (api/v1/hosts.py); dahinter steht kein Modul.
    own = ext_id == "core" or (proposer.type.value == "extension" and proposer.id == ext_id)
    return {} if own else {"via": ext_id}


def describe_error(exc: BaseException) -> str:
    """Lesbarer Grund für das Protokoll; manche Ausnahmen (vor allem Zeitüberschreitungen) haben einen leeren Text."""
    text = str(exc).strip()
    if getattr(exc, "readable", False) and text:
        return text  # z. B. SshUnreachable: der Text sagt schon auf Deutsch, was los ist
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return error_message(exc, "Zeitüberschreitung. Der Befehl hat zu lange gebraucht.")
    return error_message(exc)


def _audit_error_for(exc: BaseException) -> str:
    from .ssh import SshUnreachable

    if isinstance(exc, SshUnreachable):
        return "Die Verbindung zum Server ist fehlgeschlagen."
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "Zeitüberschreitung – der Befehl hat zu lange gebraucht."
    # Bewusst ohne den Text der Ausnahme: Ein Executor kann Inhalte vom Server hineinschreiben.
    return f"Die Ausführung ist mit einem Fehler beendet worden ({type(exc).__name__}). Einzelheiten stehen in der Aktion."


async def _extra_deny_patterns(session: AsyncSession) -> tuple[deny_patterns.DenyPattern, ...]:
    from ..services import settings as settings_service

    raw = await settings_service.get_global(session, "security.deny_patterns", [])
    if not isinstance(raw, list):
        logger.warning("gate_invalid_deny_patterns")
        return ()
    out = []
    for i, pattern_text in enumerate(raw):
        if not isinstance(pattern_text, str):
            logger.warning("gate_invalid_deny_pattern index=%d", i + 1)
            continue
        try:
            compiled = deny_patterns.compile_custom_pattern(pattern_text)
        except ValueError:
            logger.warning("gate_invalid_deny_pattern index=%d", i + 1)
            continue
        out.append(deny_patterns.DenyPattern(f"custom-{i}", compiled, pattern_text, origin="added"))
    return tuple(out)


async def find_executor(action_type: str, *, ext_id: str | None = None) -> ActionExecutor | None:
    """Sucht den ActionExecutor optional innerhalb der zuständigen Erweiterung."""
    from ..ext.runtime import get_extension_runtime

    runtime = get_extension_runtime()
    allowed = {ext_id} if ext_id is not None else None
    for impl in runtime.capabilities.query(ActionExecutor, allowed_ext_ids=allowed):
        if action_type in impl.action_types:
            return impl
    return None


WAIT_S = REQUEST_WAIT_S
"""So lange wartet eine Anfrage höchstens auf das Ergebnis; längere Ausführungen laufen im Hintergrund weiter, weil
Browser und Proxys lange Anfragen abbrechen."""

CANCELLED_ERROR = (
    "Abgebrochen: das Dashboard wurde beendet – Ausgang unbekannt, bitte auf dem Server prüfen."
)
"""Der Befehl kann auf dem Server weitergelaufen oder fertig geworden sein; das Dashboard weiß es nicht mehr."""

EXECUTE_TIMEOUT_S = 60 * 60.0
"""Notbremse um jede Ausführung: Ein Executor ohne eigenes Timeout bliebe sonst bis zum nächsten Neustart auf
`executing`."""

EXECUTE_TIMEOUT_ERROR = (
    "Zeitüberschreitung: keine Rückmeldung nach 60 Minuten – Ausgang unbekannt, bitte auf dem Server prüfen."
)

_RECORD_RETRY_DELAYS_S: tuple[float, ...] = (1.0, 3.0, 10.0)
"""Wartezeiten zwischen den Versuchen, das Ergebnis zu speichern, falls SQLite gesperrt ist; niemand wartet mehr
auf die Anfrage."""

_running: dict[str, asyncio.Task[None]] = {}
"""Laufende Ausführungen je Aktion; die Event-Loop hält Tasks nur schwach, ohne diese Referenz könnte der GC einen
laufenden Task einsammeln."""

_cleanups: set[asyncio.Task[None]] = set()


@dataclass
class _Execution:
    action_id: str
    host_id: str | None
    action_type: str
    risk: Risk
    active: bool = True
    caller_user_ids: frozenset[str] = frozenset()


_execution: ContextVar[_Execution | None] = ContextVar("nodvard_action_execution", default=None)


def current_execution_id() -> str | None:
    execution = _execution.get()
    return execution.action_id if execution is not None and execution.active else None


def caller_user_ids() -> frozenset[str]:
    execution = _execution.get()
    origin = execution.caller_user_ids if execution is not None else frozenset()
    return known_actors.user_ids() | origin


def guest_ops_problem(host_id: str, *, rollback: bool = False) -> str | None:
    execution = _execution.get()
    if execution is None or not execution.active or not host_id or execution.host_id != host_id:
        return "Für diesen Gast fehlt eine aktive Aktionsfreigabe. Die Aktion über ctx.actions.propose() vorschlagen."
    if rollback and execution.risk != Risk.HIGH:
        return "Zurücksetzen auf einen Snapshot ist nur während einer Aktion der Risikostufe HIGH erlaubt."
    if _RISK_ORDER[execution.risk] < _RISK_ORDER[Risk.MEDIUM]:
        return "Gast-Eingriffe sind erst während einer Aktion ab Risikostufe MEDIUM erlaubt."
    return None


@dataclass
class _SshAccess:
    host_id: str | None
    operations: frozenset[str]
    ext_id: str | None
    expires_at: float | None = None
    active: bool = True
    parent: _SshAccess | None = None


_ssh_access: ContextVar[_SshAccess | None] = ContextVar("nodvard_ssh_access", default=None)


def _ssh_access_active(access: _SshAccess) -> bool:
    return (
        access.active and (access.expires_at is None or time.monotonic() < access.expires_at)
        and (access.parent is None or _ssh_access_active(access.parent))
    )


@contextmanager
def delegated_ssh_read(consumer_ext_id: str, provider_ext_id: str) -> Iterator[None]:
    """Überträgt einen gültigen Lesekontext nur für den Aufruf des registrierten Anbieters."""
    parent = _ssh_access.get()
    if (
        parent is None or not _ssh_access_active(parent)
        or parent.ext_id not in (None, consumer_ext_id) or "command" not in parent.operations
    ):
        yield
        return
    access = _SshAccess(
        host_id=parent.host_id, operations=frozenset({"command"}), ext_id=provider_ext_id,
        expires_at=parent.expires_at, parent=parent,
    )
    token = _ssh_access.set(access)
    try:
        yield
    finally:
        access.active = False
        _ssh_access.reset(token)


@contextmanager
def authorized_ssh(
    host_id: str | None, *, operations: frozenset[str], ext_id: str | None = None,
    timeout_s: float | None = None,
) -> Iterator[None]:
    """Bindet einen autorisierten SSH-Zugriff an Server, Modul, Zugriffsart und optional eine Frist."""
    access = _SshAccess(
        host_id=host_id, operations=operations, ext_id=ext_id,
        expires_at=None if timeout_s is None else time.monotonic() + timeout_s,
    )
    token = _ssh_access.set(access)
    try:
        yield
    finally:
        access.active = False
        _ssh_access.reset(token)


@contextmanager
def without_execution() -> Iterator[None]:
    """Ohne Aktionsfreigabe und SSH-Zugriff des Aufrufers."""
    execution_token = _execution.set(None)
    access_token = _ssh_access.set(None)
    try:
        yield
    finally:
        _ssh_access.reset(access_token)
        _execution.reset(execution_token)


def blocked(rule: str, detail: str) -> Exception:
    """Ablehnung des Kerns mit festem Text; `readable` lässt ihn in Aktion und Antwort stehen (`describe_error`)."""
    from nodvard_sdk.errors import ActionBlocked

    exc = ActionBlocked(rule, detail)
    exc.readable = True  # type: ignore[attr-defined]
    return exc


def require_execution(host_id: str, *, operation: str = "command", ext_id: str | None = None) -> None:
    """Verlangt eine Aktionsfreigabe oder einen passenden, autorisierten API-Zugriff."""
    execution = _execution.get()
    access = _ssh_access.get()
    executing = execution is not None and execution.active
    host_matches = bool(host_id and host_id.strip()) and (not executing or execution.host_id == host_id)
    if host_matches and executing and access is None:
        return
    if (
        host_matches
        and access is not None and _ssh_access_active(access) and access.host_id == host_id
        and operation in access.operations and access.ext_id in (None, ext_id)
    ):
        return
    raise blocked(
        "action_gate", "Für diesen Server fehlt eine Aktionsfreigabe. Die Aktion über ctx.actions.propose() vorschlagen."
    )


def _request_from_row(action: Action) -> ActionRequest:
    return ActionRequest(
        action_type=action.action_type,
        payload=action.payload,
        host_ref=action.host_id,
        risk=Risk(action.risk),
        proposed_by=_actor_from_row(action),
        reason=action.reason,
        correlation_id=action.correlation_id,
        idempotency_key=action.idempotency_key,
        standing_approval=_standing_from_row(action),
    )


def _standing_from_row(action: Action) -> StandingApproval | None:
    decision = action.gate_decision or {}
    info = decision.get("standing_approval")
    if decision.get("rule") != "standing_approval" or not isinstance(info, dict):
        return None
    try:
        granted_at = datetime.fromisoformat(str(info.get("granted_at")))
    except ValueError:
        # Schreibt nur das Gate selbst; im Zweifel trotzdem als Dauerfreigabe kennzeichnen.
        granted_at = action.approved_at or utcnow()
    return StandingApproval(
        granted_by_user_id=str(info.get("granted_by") or ""), granted_at=granted_at,
        label=None if info.get("label") is None else str(info["label"]),
    )


def start_execution(action_id: str) -> asyncio.Task[None]:
    """Startet eine committete `executing`-Aktion als Hintergrund-Task; läuft schon einer, kommt er zurück."""
    task = _running.get(action_id)
    if task is not None and not task.done():
        return task
    task = asyncio.create_task(_run_action(action_id), name=f"nodvard-deck-action-{action_id}")
    _running[action_id] = task

    def _forget(done: asyncio.Task[None]) -> None:
        if _running.get(action_id) is done:
            del _running[action_id]

    task.add_done_callback(_forget)
    return task


def is_running(action_id: str) -> bool:
    task = _running.get(action_id)
    return task is not None and not task.done()


async def wait_for_action(action_id: str, timeout: float | None) -> bool:
    """Wartet höchstens `timeout` Sekunden auf die Ausführung und gibt `True` zurück, wenn sie fertig ist oder hier
    nicht läuft."""
    task = _running.get(action_id)
    if task is None or task.done():
        return True
    # `asyncio.wait()` bricht die Task nie ab: Bei Zeitablauf oder Abbruch des Aufrufers läuft die Aktion weiter.
    done, _ = await asyncio.wait({task}, timeout=timeout)
    return task in done


async def shutdown_running(timeout: float = 5.0) -> None:
    """Bricht laufende Ausführungen ab, sie vermerken sich selbst als `failed`; den Rest fängt
    `fail_interrupted_on_boot()` auf."""
    tasks = {t for t in _running.values() if not t.done()}
    for task in tasks:
        task.cancel()
    tasks.update(t for t in _cleanups if not t.done())
    if tasks:
        await asyncio.wait(tasks, timeout=timeout)
    _running.clear()


async def _execute(
    executor: ActionExecutor, request: ActionRequest, people: list[tuple[str, str]], action_id: str,
    caller_ids: frozenset[str] = frozenset(),
) -> ActionResult:
    with known_actors.known_while(people):
        execution = _Execution(
            action_id=action_id, host_id=request.host_ref, action_type=request.action_type, risk=request.risk,
            caller_user_ids=caller_ids,
        )
        token = _execution.set(execution)
        access_token = _ssh_access.set(None)
        try:
            return await executor.execute(request)
        finally:
            execution.active = False
            _ssh_access.reset(access_token)
            _execution.reset(token)


async def _wait_for_cleanup(task: asyncio.Task[ActionResult]) -> None:
    current = asyncio.current_task()
    if current is not None:
        _cleanups.add(current)
        current.add_done_callback(_cleanups.discard)
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            pass
    if not task.cancelled():
        task.exception()


async def _run_action(action_id: str) -> None:
    outcome: tuple[ActionStatus, dict[str, Any], str | None] | None = None
    try:
        # Eigene kurze Sessions statt der Anfrage-Session: Ein Executor ist Extension-Code und öffnet evtl. selbst eine
        # `session_scope()` mit Schreibzugriff; SQLite (ein Schreiber zur Zeit) blockierte sie gegen eine offene
        # Transaktion. Darum ist während der Ausführung keine Transaktion offen.
        async with session_scope() as session:
            action = await session.get(Action, action_id)
            if action is None or action.status != ActionStatus.EXECUTING.value:
                return
            request = _request_from_row(action)
            executor_ext_id = action.gate_decision.get("executor_ext_id")
            people = [(action.proposed_by_type, action.proposed_by_id)]
            caller_ids = frozenset(action.gate_decision.get("caller_user_ids", ()))
            if action.approved_by_user_id:
                people.append(("user", action.approved_by_user_id))
            # So ist auch während einer langen Ausführung sichtbar, seit wann sie läuft.
            action.executed_at = utcnow()

        executor = (
            await find_executor(request.action_type, ext_id=executor_ext_id)
            if executor_ext_id is not None else await find_executor(request.action_type)
        )
        if executor is None:
            error = f"Kein ActionExecutor für '{request.action_type}'."
            outcome = ActionStatus.FAILED, {"success": False, "error": error}, error
        else:
            deadline = asyncio.timeout(EXECUTE_TIMEOUT_S)
            task = asyncio.create_task(
                _execute(executor, request, people, action_id, caller_ids), name=f"nodvard-deck-executor-{action_id}",
            )
            try:
                async with deadline:
                    try:
                        res = await asyncio.shield(task)
                    except asyncio.CancelledError:
                        task.cancel()
                        await _wait_for_cleanup(task)
                        raise
                outcome = (
                    ActionStatus.SUCCEEDED if res.success else ActionStatus.FAILED,
                    res.model_dump(mode="json"),
                    None,
                )
            except Exception as exc:  # noqa: BLE001 - darf das Protokoll nie verschlucken
                reason = describe_error(exc)
                logger.warning("gate_execute_raised action_id=%s action_type=%s reason=%s", action_id, request.action_type, reason)
                if deadline.expired():
                    outcome = ActionStatus.FAILED, {
                        "success": False, "error": EXECUTE_TIMEOUT_ERROR, "detail": {"outcome_pending": True},
                    }, EXECUTE_TIMEOUT_ERROR
                else:
                    outcome = ActionStatus.FAILED, {"success": False, "error": reason}, _audit_error_for(exc)
        await _record_outcome(action_id, outcome[0], outcome[1], gate_error=outcome[2])
    except asyncio.CancelledError:
        # Beim Beenden: Steht das Ergebnis schon fest (abgebrochen erst beim Speichern), zählt es, sonst ist der Ausgang
        # unbekannt.
        if outcome is not None:
            try:
                await _record_outcome(action_id, outcome[0], outcome[1], gate_error=outcome[2], publish=False)
            except Exception:  # noqa: BLE001 - dann bleibt nur der Abbruch-Vermerk
                logger.exception("gate_record_outcome_on_cancel_failed action_id=%s", action_id)
        await _record_outcome_safely(
            action_id, {"success": False, "error": CANCELLED_ERROR}, gate_error=CANCELLED_ERROR, publish=False
        )
        raise
    except Exception as exc:
        reason = describe_error(exc)
        logger.warning("gate_background_failed action_id=%s reason=%s", action_id, reason)
        result: dict[str, Any] = {"success": False, "error": reason}
        if outcome is not None:
            result["detail"] = {"outcome_pending": True}
        await _record_outcome_safely(action_id, result, gate_error=_audit_error_for(exc))


async def _record_outcome_safely(
    action_id: str, result: dict[str, Any], *, gate_error: str | None = None, publish: bool = True
) -> None:
    try:
        await _record_outcome(action_id, ActionStatus.FAILED, result, gate_error=gate_error, publish=publish)
    except Exception:  # letzte Rettung ist fail_interrupted_on_boot()
        logger.exception("gate_record_outcome_failed action_id=%s", action_id)


async def _record_outcome(
    action_id: str, status: ActionStatus, result: dict[str, Any], *, gate_error: str | None = None, publish: bool = True
) -> None:
    from ..services import audit as audit_service

    outcome = "success" if status == ActionStatus.SUCCEEDED else "failure"
    delays = list(_RECORD_RETRY_DELAYS_S)
    while True:
        try:
            async with session_scope() as session:
                # Bewacht auf `executing`: Hat jemand anderes die Aktion schon abgeschlossen, bleibt dessen Ergebnis
                # stehen.
                action, moved = await _atomic_transition(
                    session, action_id, from_status=ActionStatus.EXECUTING.value, to_status=status.value,
                    result=result, finished_at=utcnow(),
                )
                if not moved or action is None:
                    return
                await audit_service.log(
                    session,
                    actor_type="system",
                    actor_id="gate",
                    action="action.executed",
                    outcome=outcome,
                    target_type="action",
                    target_id=action.id,
                    reason=action.reason,
                    # Nur Erfolg, Exitcode und Längen: Die Ausgabe kann Inhalte vom Server enthalten und steht nur in
                    # der Aktion (Abruf mit `hosts.execute`); dazu der feste Grund des Gates (`gate_error`).
                    detail={
                        "action_type": action.action_type,
                        "result": audit_result(result, gate_error=gate_error),
                    },
                    correlation_id=action.correlation_id,
                )
                event_payload = {
                    "action_id": action.id,
                    "ext_id": action.ext_id,
                    "action_type": action.action_type,
                    "host_id": action.host_id,
                    "payload": action.payload,
                    "outcome": outcome,
                }
                correlation_id = action.correlation_id
            break
        except OperationalError as exc:
            if "locked" not in str(exc) or not delays:
                raise
            logger.warning("gate_record_outcome_locked action_id=%s retry_in=%ss", action_id, delays[0])
            await asyncio.sleep(delays.pop(0))

    if not publish:
        return
    # Erst nach dem Commit, damit ein Abonnent mit eigener Session die Schreibsperre frei findet und den Endstatus
    # liest. Der Bus entkoppelt die Extensions: Eine reagiert auf wiederholte Ausführungen, ohne die auslösende zu
    # kennen.
    await get_event_bus().publish(
        Event(name="action.executed", payload=event_payload, correlation_id=correlation_id)
    )


async def _start_and_wait(session: AsyncSession, action: Action, wait_s: float | None) -> Action:
    # Der Commit vorab ist Pflicht: Der Hintergrund-Task liest die Zeile über eine eigene Verbindung, die
    # Schreibsperre muss frei sein.
    await session.commit()
    start_execution(action.id)
    await wait_for_action(action.id, wait_s)
    await session.refresh(action)
    return action


async def _persist_denied(
    session: AsyncSession, *, ext_id: str, request: ActionRequest, rule: str, detail: str | None,
    action_source: dict[str, str],
) -> GateDecision:
    from ..services import audit as audit_service

    row = Action(
        ext_id=ext_id,
        action_type=request.action_type,
        host_id=request.host_ref,
        payload=request.payload,
        risk=request.risk.value,
        status=ActionStatus.DENIED.value,
        proposed_by_type=request.proposed_by.type.value,
        proposed_by_id=request.proposed_by.id,
        reason=request.reason,
        gate_decision={"rule": rule, "detail": detail, **action_source},
        correlation_id=request.correlation_id,
        idempotency_key=request.idempotency_key,
    )
    session.add(row)
    await session.flush()
    await audit_service.log(
        session,
        actor_type=request.proposed_by.type.value,
        actor_id=request.proposed_by.id,
        action="action.denied",
        outcome="denied",
        target_type="action",
        target_id=row.id,
        reason=request.reason,
        detail={"rule": rule, "gate_detail": detail, **_via(ext_id, request.proposed_by)},
        correlation_id=request.correlation_id,
    )
    return GateDecision(
        action_id=row.id, outcome=GateOutcome.DENY, status=ActionStatus.DENIED, rule=rule, detail=detail
    )


STANDING_APPROVAL_PERMISSION = "actions.standing_approval"
"""Wer eine Dauerfreigabe erteilen darf (bei den eingebauten Rollen Owner und Admin), zugleich die Berechtigung
einer Extension dafür."""


_RISK_WORDS = {Risk.LOW: "niedrigem", Risk.MEDIUM: "mittlerem", Risk.HIGH: "hohem", Risk.CRITICAL: "kritischem"}


async def standing_approval_problem(
    session: AsyncSession, *, granted_by_user_id: str, risk: Risk, from_ai: bool = False
) -> tuple[str, str | None] | None:
    """`None`, wenn die Dauerfreigabe für Stufe `risk` gilt, sonst `(Grund, Berechtigung)`, der Grund nennt die
    Berechtigung bewusst nicht."""
    # Prüft, was nur der Kern weiß: Gibt es die Person noch, ist sie aktiv, darf sie heute noch Dauerfreigaben erteilen
    # und diese Stufe bestätigen? Wird sie herabgestuft oder gesperrt, läuft wieder alles über den Klick. Die Anzeige
    # nutzt dieselbe Prüfung, damit sie nie "gilt" zeigt, wo das Gate ablehnen würde.
    from ..models import User
    from ..services.auth import user_has_permission

    if from_ai:
        # Vorschläge einer KI nie ohne Klick, egal was mitgeschickt wird.
        return "Vorschläge der KI laufen nie über eine Dauerfreigabe.", None
    user = await session.get(User, granted_by_user_id)
    if user is None or not user.is_active:
        return "Die Person, die die Dauerfreigabe erteilt hat, gibt es nicht mehr oder sie ist gesperrt.", None
    if not user_has_permission(user, STANDING_APPROVAL_PERMISSION):
        return (
            (
                "Die Person, die die Dauerfreigabe erteilt hat, ist kein Owner oder Admin mehr und darf "
                "keine Dauerfreigaben mehr erteilen."
            ),
            STANDING_APPROVAL_PERMISSION,
        )
    permission = f"actions.approve:{risk.value}"
    if not user_has_permission(user, permission):
        return (
            (
                "Die Person, die die Dauerfreigabe erteilt hat, hat keine Berechtigung mehr für Freigaben "
                f"mit {_RISK_WORDS.get(risk, risk.value)} Risiko."
            ),
            permission,
        )
    return None


async def _standing_note(session: AsyncSession, granted_by_user_id: str, granted_at: Any) -> str:
    from zoneinfo import ZoneInfo

    from ..models import User
    from .timezone import get_timezone

    try:
        # Das Datum steht in der eingestellten Zeitzone, nicht in der des Prozesses.
        zone = ZoneInfo(await get_timezone(session))
    except Exception:  # noqa: BLE001 – ein Anzeigedatum darf den Vorschlag nie kippen
        zone = None
    when = granted_at if granted_at.tzinfo is not None else granted_at.replace(tzinfo=timezone.utc)
    date = when.astimezone(zone).strftime("%d.%m.%Y") if zone is not None else when.strftime("%d.%m.%Y")
    user = await session.get(User, granted_by_user_id)
    who = (user.username if user is not None else None) or granted_by_user_id
    return f"vom {date} durch {who}"


async def propose(
    session: AsyncSession, *, ext_id: str, request: ActionRequest, command_field: str | None,
    wait_s: float | None = None, fingerprint_exclude_fields: Sequence[str] = (),
    spec: ActionSpec | None = None,
    executor_ext_id: str | None = None,
    require_confirmation: bool = False,
) -> GateDecision:
    """Prüft Sperrliste, Anti-Flapping, Autonomie und Audit für einen Vorschlag; die Berechtigungen prüft der
    Aufrufer vorher."""
    from ..services import settings as settings_service

    now = utcnow()
    action_source: dict[str, str] = {}
    if executor_ext_id is not None:
        action_source["executor_ext_id"] = executor_ext_id
        if spec is not None:
            action_source["action_label"] = spec.label

    command = request.payload.get(command_field) if command_field else None
    if isinstance(command, str) and command.strip():
        extra = await _extra_deny_patterns(session)
        denied = await deny_patterns.check_command(command, extra)
        if denied is not None:
            rule, detail = denied
            return await _persist_denied(
                session, ext_id=ext_id, request=request,
                rule=rule, detail=detail, action_source=action_source,
            )

    fingerprint_payload = {
        key: value for key, value in request.payload.items() if key not in fingerprint_exclude_fields
    }
    if command_field is None:
        if spec is None:
            from ..ext.runtime import get_extension_runtime

            entry = get_extension_runtime().actions.get(request.action_type)
            spec = entry[1] if entry is not None else None
        if spec is not None and (spec.host_bound or spec.params_schema is not None):
            properties = {} if spec.params_schema is None else spec.params_schema.get("properties")
            if isinstance(properties, dict):
                fingerprint_payload = {key: value for key, value in fingerprint_payload.items() if key in properties}
                for key, definition in properties.items():
                    if isinstance(definition, dict) and definition.get("x-fingerprint-optional-string") is True:
                        value = fingerprint_payload.pop(key, None)
                        if value:
                            fingerprint_payload[key] = str(value)

    os_family = None
    if isinstance(command, str) and request.host_ref is not None:
        os_family = await session.scalar(select(Host.os_family).where(Host.id == request.host_ref))
    # SSH setzt für hinterlegte Nicht-Windows-Hosts eine POSIX-Shell voraus.
    fingerprint, blocked = await _flap_check_and_record(
        session, host_id=request.host_ref, action_type=request.action_type,
        payload=fingerprint_payload,
        command_field=command_field, posix_shell=os_family is not None and os_family != "windows",
    )
    if blocked:
        return await _persist_denied(
            session, ext_id=ext_id, request=request, rule="flap_limit",
            detail=f"Bereits mehrfach in kurzer Zeit versucht (Fingerprint {fingerprint[:12]}...).",
            action_source=action_source,
        )

    mode = await settings_service.get_global(session, "autonomy.mode", "propose")
    max_risk_raw = await settings_service.get_global(session, "autonomy.max_risk", "low")
    try:
        max_risk = Risk(max_risk_raw)
    except ValueError:
        max_risk = Risk.LOW
    auto_allow = not require_confirmation and mode == "full" and _RISK_ORDER[request.risk] <= _RISK_ORDER[max_risk]
    rule = "autonomy:full" if auto_allow else "autonomy:propose"
    gate_decision: dict[str, Any] = {}
    approved_by_user_id: str | None = None
    standing = request.standing_approval
    reason = request.reason
    if standing is not None and not require_confirmation:
        # Eine gültige Dauerfreigabe ersetzt den Klick, unabhängig von der Automatik-Einstellung;
        # Sperrliste und Anti-Flapping (oben) gelten trotzdem.
        from nodvard_sdk import ActorType

        found = await standing_approval_problem(
            session, granted_by_user_id=standing.granted_by_user_id, risk=request.risk,
            from_ai=request.proposed_by.type == ActorType.AI,
        )
        standing_info = {
            "granted_by": standing.granted_by_user_id,
            "granted_at": standing.granted_at.isoformat(),
            "label": standing.label,
        }
        # Den Hinweis erst nach der Prüfung setzen, damit "lief ohne Klick" nur an Aktionen steht, die wirklich ohne
        # Klick anliefen.
        note = await _standing_note(session, standing.granted_by_user_id, standing.granted_at)
        if found is None:
            auto_allow = True
            rule = "standing_approval"
            approved_by_user_id = standing.granted_by_user_id
            gate_decision["standing_approval"] = standing_info
            reason = f"{reason} – ohne Klick, lief mit Dauerfreigabe {note}"
        else:
            problem, permission = found
            rejected_info: dict[str, Any] = {**standing_info, "problem": problem}
            if permission is not None:
                rejected_info["permission"] = permission
            gate_decision["standing_approval_rejected"] = rejected_info
            reason = f"{reason} – Dauerfreigabe {note} gilt nicht: {problem}"
            if not auto_allow:
                # Läuft sie trotzdem an (Automatik "Selbstständig handeln"), wartet sie auf keinen Klick, also nicht
                # dazu auffordern.
                reason += " Bitte selbst freigeben."
    gate_decision = {"rule": rule, **gate_decision, **action_source}
    if command_field is not None:
        gate_decision["command_field"] = command_field
    if user_ids := caller_user_ids():
        gate_decision["caller_user_ids"] = sorted(user_ids)

    row = Action(
        ext_id=ext_id,
        action_type=request.action_type,
        host_id=request.host_ref,
        payload=request.payload,
        risk=request.risk.value,
        status=ActionStatus.EXECUTING.value if auto_allow else ActionStatus.PROPOSED.value,
        proposed_by_type=request.proposed_by.type.value,
        proposed_by_id=request.proposed_by.id,
        reason=reason,
        gate_decision=gate_decision,
        correlation_id=request.correlation_id,
        idempotency_key=request.idempotency_key,
        expires_at=None if auto_allow else now + timedelta(seconds=request.expires_in_s or DEFAULT_EXPIRES_IN_S),
    )
    if auto_allow:
        row.approved_at = now
        row.approved_by_user_id = approved_by_user_id
    session.add(row)
    await session.flush()

    from ..services import audit as audit_service

    await audit_service.log(
        session,
        actor_type=request.proposed_by.type.value,
        actor_id=request.proposed_by.id,
        action="action.approved" if auto_allow else "action.proposed",
        outcome="proposed",
        target_type="action",
        target_id=row.id,
        reason=reason,
        detail={**gate_decision, **_via(ext_id, request.proposed_by)},
        correlation_id=request.correlation_id,
    )

    if auto_allow:
        await _start_and_wait(session, row, wait_s)
        return GateDecision(
            action_id=row.id, outcome=GateOutcome.ALLOW, status=ActionStatus(row.status),
            rule=rule, detail=None,
        )

    rejected = gate_decision.get("standing_approval_rejected")
    return GateDecision(
        action_id=row.id, outcome=GateOutcome.REQUIRE_CONFIRMATION, status=ActionStatus.PROPOSED,
        rule="autonomy:propose", detail=rejected["problem"] if rejected else None, expires_at=row.expires_at,
    )


async def _atomic_transition(
    session: AsyncSession, action_id: str, *, from_status: str, to_status: str,
    from_interrupted: bool = False, **extra_values: Any,
) -> tuple[Action | None, bool]:
    action = await session.get(Action, action_id)
    if action is None:
        return None, False
    # Status und vorläufiges Ergebnis schützen vor konkurrierenden Abschlüssen.
    statement = update(Action).where(Action.id == action_id, Action.status == from_status)
    if from_interrupted:
        statement = statement.where(
            Action.result["exit_code"].as_integer().is_(None),
            or_(
                Action.result["error"].as_string().in_((CANCELLED_ERROR, INTERRUPTED_ERROR, EXECUTE_TIMEOUT_ERROR)),
                Action.result["detail"]["outcome_pending"].as_boolean().is_(True),
            ),
        )
    result = await session.execute(statement.values(status=to_status, **extra_values))
    await session.refresh(action)
    return action, result.rowcount == 1


def proposal_expired(action: Action, now: datetime) -> bool:
    return action.status == ActionStatus.PROPOSED.value and action.expires_at is not None and action.expires_at < now


async def _legacy_host_action_conflict(session: AsyncSession, action: Action) -> bool:
    if action.ext_id != "core" or action.host_id is None or "executor_ext_id" in action.gate_decision:
        return False
    from ..ext.runtime import get_extension_runtime

    runtime = get_extension_runtime()
    entry = runtime.actions.get(action.action_type)
    if entry is None:
        return False
    host = await session.get(Host, action.host_id)
    if host is None or host.provider_ext_id is None or host.provider_ext_id == entry[0]:
        return False
    provider = runtime.capabilities.provided_by(HostProvider, host.provider_ext_id)
    if provider is None:
        return False
    await release_connection(session)
    return any(spec.action_type == action.action_type for spec in await provider.host_actions(host.provider_ref))


async def _undeclared_host_action_field(session: AsyncSession, action: Action) -> str | None:
    """Prüft Vorschläge der Server-Route gegen die heutige Aktionsart; ohne auffindbare Aktionsart `None`."""
    if action.ext_id != "core" or action.host_id is None or not action.payload:
        return None
    host = await session.get(Host, action.host_id)
    if host is None:
        return None
    from ..ext.runtime import get_extension_runtime

    owner = action.gate_decision.get("executor_ext_id")
    spec: ActionSpec | None = None
    if host.provider_ext_id is not None and owner in (None, host.provider_ext_id):
        await release_connection(session)
        spec = next((s for s in await provider_action_specs(host) if s.action_type == action.action_type), None)
    entry = get_extension_runtime().actions.get(action.action_type)
    if spec is None and entry is not None and owner in (None, entry[0]):
        spec = entry[1]
    return undeclared_field(action.payload, spec) if spec is not None else None


async def approve(
    session: AsyncSession, action_id: str, *, user_id: str, wait_s: float | None = None
) -> tuple[Action | None, bool]:
    """Gibt `(Zeile, hat_dieser_Aufruf_die_Ausführung_ausgelöst)` zurück, damit ein Doppelklick 409 statt 200
    bekommt."""
    now = utcnow()
    action = await session.get(Action, action_id)
    if action is None:
        return None, False

    if proposal_expired(action, now):
        action, expired = await _atomic_transition(
            session, action_id, from_status=ActionStatus.PROPOSED.value, to_status=ActionStatus.EXPIRED.value
        )
        if expired and action is not None:
            await _audit_expired(session, action)
        return action, False

    if action.status == ActionStatus.PROPOSED.value:
        from ..ext.runtime import get_extension_runtime
        from ..services import audit as audit_service

        denied = None
        if await _legacy_host_action_conflict(session, action):
            denied = (
                "host_action_owner_conflict",
                "Für diesen älteren Vorschlag ist der Anbieter nicht eindeutig. Bitte die Aktion erneut vorschlagen.",
            )
        elif (unknown := await _undeclared_host_action_field(session, action)) is not None:
            # Der Feldname kommt vom Vorschlagenden, der Satz geht an den Freigebenden.
            shown = unknown if unknown.isprintable() else json.dumps(unknown)
            denied = (
                "host_action_undeclared_field",
                f"Das Feld „{shown}“ ist für diese Aktion nicht vorgesehen. Bitte die Aktion erneut vorschlagen.",
            )
        else:
            command_field = action.gate_decision.get("command_field")
            if command_field is None and "executor_ext_id" not in action.gate_decision:
                entry = get_extension_runtime().actions.get(action.action_type)
                command_field = entry[1].command_field if entry is not None else None
            command = action.payload.get(command_field) if command_field else None
            if isinstance(command, str) and command.strip():
                denied = await deny_patterns.check_command(command, await _extra_deny_patterns(session))
        if denied is not None:
            rule, detail = denied
            decision = {**action.gate_decision, "rule": rule, "detail": detail}
            action, moved = await _atomic_transition(
                session, action_id, from_status=ActionStatus.PROPOSED.value, to_status=ActionStatus.DENIED.value,
                gate_decision=decision,
            )
            if moved and action is not None:
                await audit_service.log(
                    session, actor_type="user", actor_id=user_id, action="action.denied", outcome="denied",
                    target_type="action", target_id=action.id, reason=action.reason,
                    detail={"rule": rule, "gate_detail": detail},
                    correlation_id=action.correlation_id,
                )
            return action, False

    action, moved = await _atomic_transition(
        session, action_id, from_status=ActionStatus.PROPOSED.value, to_status=ActionStatus.EXECUTING.value,
        approved_by_user_id=user_id, approved_at=now,
    )
    if not moved or action is None:
        return action, False

    from ..services import audit as audit_service

    await audit_service.log(
        session, actor_type="user", actor_id=user_id, action="action.approved", outcome="proposed",
        target_type="action", target_id=action.id, correlation_id=action.correlation_id,
    )
    await _start_and_wait(session, action, wait_s)
    return action, True


async def reject(session: AsyncSession, action_id: str, *, user_id: str, reason: str) -> tuple[Action | None, bool]:
    """Rückgabe wie `approve()`: `(Zeile, hat_dieser_Aufruf_abgelehnt)`."""
    action, moved = await _atomic_transition(
        session, action_id, from_status=ActionStatus.PROPOSED.value, to_status=ActionStatus.DENIED.value,
        approved_by_user_id=user_id, approved_at=utcnow(),
    )
    if not moved or action is None:
        return action, False

    action.gate_decision = {**action.gate_decision, "rule": "user:reject", "user_reason": reason}
    await session.flush()

    from ..services import audit as audit_service

    await audit_service.log(
        session, actor_type="user", actor_id=user_id, action="action.denied", outcome="denied",
        target_type="action", target_id=action.id, reason=reason, correlation_id=action.correlation_id,
    )
    return action, True


async def dismiss(session: AsyncSession, action_id: str, *, user_id: str) -> tuple[Action | None, bool]:
    """Rückgabe wie `approve()`: `(Zeile, hat_dieser_Aufruf_verworfen)`."""
    action, moved = await _atomic_transition(
        session, action_id, from_status=ActionStatus.PROPOSED.value, to_status=ActionStatus.DISMISSED.value,
        approved_by_user_id=user_id, approved_at=utcnow(),
    )
    if not moved or action is None:
        return action, False

    from ..services import audit as audit_service

    await audit_service.log(
        session, actor_type="user", actor_id=user_id, action="action.dismissed", outcome="denied",
        target_type="action", target_id=action.id, correlation_id=action.correlation_id,
    )
    return action, True


INTERRUPTED_ERROR = "Durch Neustart unterbrochen – Ausgang unbekannt, bitte auf dem Server prüfen."


async def fail_interrupted_on_boot(session: AsyncSession) -> int:
    """Setzt beim Start noch `executing` stehende Aktionen auf `failed`; muss vor dem Laden der Extensions laufen."""
    from ..services import audit as audit_service

    rows = (
        await session.execute(select(Action).where(Action.status == ActionStatus.EXECUTING.value))
    ).scalars().all()
    failed = 0
    for row in rows:
        result = {"success": False, "error": INTERRUPTED_ERROR}
        _, moved = await _atomic_transition(
            session, row.id, from_status=ActionStatus.EXECUTING.value, to_status=ActionStatus.FAILED.value,
            result=result, finished_at=utcnow(),
        )
        if not moved:
            continue
        failed += 1
        await audit_service.log(
            session, actor_type="system", actor_id="gate", action="action.executed", outcome="failure",
            target_type="action", target_id=row.id, reason=row.reason,
            detail={"action_type": row.action_type, "result": audit_result(result, gate_error=INTERRUPTED_ERROR)},
            correlation_id=row.correlation_id,
        )
    return failed


async def finish_interrupted(session: AsyncSession, action_id: str, result: ActionResult) -> bool:
    """Ersetzt den unbekannten Ausgang einer unterbrochenen oder vorläufig fehlgeschlagenen Aktion."""
    from ..services import audit as audit_service

    if result.detail.get("outcome_pending") is True:
        return False
    status = ActionStatus.SUCCEEDED if result.success else ActionStatus.FAILED
    values = result.model_dump(mode="json")
    action, moved = await _atomic_transition(
        session, action_id, from_status=ActionStatus.FAILED.value, to_status=status.value,
        from_interrupted=True, result=values, finished_at=utcnow(),
    )
    if not moved or action is None:
        return False
    await audit_service.log(
        session, actor_type="system", actor_id="gate", action="action.executed",
        outcome="success" if result.success else "failure", target_type="action", target_id=action.id,
        reason=action.reason, detail={"action_type": action.action_type, "result": audit_result(values)},
        correlation_id=action.correlation_id,
    )
    return True


async def _audit_expired(session: AsyncSession, action: Action) -> None:
    from ..services import audit as audit_service

    await audit_service.log(
        session, actor_type="system", actor_id="gate", action="action.expired", outcome="denied",
        target_type="action", target_id=action.id, reason=action.reason, correlation_id=action.correlation_id,
    )


async def expire_stale(session: AsyncSession) -> int:
    """Markiert unbestätigte Vorschläge nach `expires_at` (Standard 24 h) als `expired`, je mit einer Audit-Zeile."""
    now = utcnow()
    rows = (
        await session.execute(
            select(Action).where(Action.status == ActionStatus.PROPOSED.value, Action.expires_at.is_not(None), Action.expires_at < now)
        )
    ).scalars().all()
    expired = 0
    for row in rows:
        _, moved = await _atomic_transition(
            session, row.id, from_status=ActionStatus.PROPOSED.value, to_status=ActionStatus.EXPIRED.value
        )
        if not moved:
            continue
        expired += 1
        await _audit_expired(session, row)
    return expired
