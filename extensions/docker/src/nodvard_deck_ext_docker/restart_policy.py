"""Die Neustart-Regel eines Containers über die Freigabe ändern (docker update --restart), mit fester ID statt Name."""

from __future__ import annotations

import json
from typing import Any

from nodvard_sdk.actions import ActionRequest, ActionResult, ActionSpec, DryRunReport
from nodvard_sdk.types import Risk

from .capabilities import _json_pattern, is_own_container
from .commands import CONTAINER_NAME_RE
from .image_apply import LABEL_SWARM, is_helper_labels, is_self_image
from .network_actions import FULL_ID_RE
from .operate import still_full

RESTART_POLICY = "docker.container_restart_policy"
POLICIES = {"no": "nie", "always": "immer", "unless-stopped": "außer manuell gestoppt", "on-failure": "bei Fehler"}
TIMEOUT_S = 60
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
# Nur diese Felder kommen vom Server, nicht die ganze inspect-Antwort mit den Werten der Umgebungsvariablen.
INSPECT_FORMAT = (
    '{"id":{{json .Id}},"image":{{json .Config.Image}},"labels":{{json .Config.Labels}},'
    '"auto_remove":{{json .HostConfig.AutoRemove}}}'
)

_SCHEMA = {
    "type": "object",
    "properties": {
        "container": {"type": "string", "pattern": _json_pattern(CONTAINER_NAME_RE)},
        "policy": {"type": "string", "enum": list(POLICIES)},
    },
    "required": ["container", "policy"],
}


def restart_policy_specs(tag: str = "docker") -> list[ActionSpec]:
    """Nur für Server mit dem Docker-Tag; im Modus „Nur bedienen“ lehnt der Ausführer ab."""
    return [
        ActionSpec(
            action_type=RESTART_POLICY, label="Neustart-Regel ändern", icon="refresh-cw",
            description="Legt fest, ob Docker einen Container nach einem Absturz oder Neustart des Servers wieder startet "
            "(docker update --restart).",
            default_risk=Risk.MEDIUM, permissions=["hosts.execute"], host_bound=True, host_tags=[tag],
            params_schema=_SCHEMA,
            confirm_text="Docker startet den Container danach nach der neuen Regel. Mit „nie“ kommt er nach einem Neustart des "
            "Servers nicht von selbst zurück. Fortfahren?",
        ),
    ]


def cmd_inspect(container: str) -> list[str]:
    if not CONTAINER_NAME_RE.match(container):
        raise ValueError("Ungültiger Containername.")
    return ["docker", "inspect", "--type", "container", "--format", INSPECT_FORMAT, container]


def cmd_update(policy: str, container_id: str) -> list[str]:
    if policy not in POLICIES:
        raise ValueError("Unbekannte Neustart-Regel.")
    if not FULL_ID_RE.match(container_id):
        raise ValueError("Ungültige Container-ID.")
    return ["docker", "update", "--restart", policy, container_id]


AUTO_REMOVE = "Der Container wurde mit --rm gestartet und verschwindet beim Stoppen. Eine Neustart-Regel geht dafür nicht."
CHECK_DETAILS = "Ob Docker die Regel noch geändert hat, zeigen die Details des Containers."
_REFUSALS = (
    ("autoremove", AUTO_REMOVE),
    ("no such container", "Den Container gibt es nicht (mehr)."),
    ("cannot connect to the docker daemon", "Docker läuft auf dem Server nicht, oder der Zugang darf Docker nicht benutzen (Gruppe docker)."),
    ("permission denied while trying to connect", "Docker läuft auf dem Server nicht, oder der Zugang darf Docker nicht benutzen (Gruppe docker)."),
)


def _plain(stderr: str, exit_code: int) -> str:
    """Dockers englische Ablehnung als Satz mit Grund; unbekannte kommen als „Docker meldet: …“, ohne Text mit dem Exit-Code."""
    lowered = (stderr or "").lower()
    known = next((plain for marker, plain in _REFUSALS if marker in lowered), None)
    if known:
        return known
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip() and not line.strip().upper().startswith("WARNING")]
    return f"Docker meldet: {lines[0][:300]}" if lines else f"Docker meldet: Exit-Code {exit_code}"


def _broken(exc: BaseException, after: str) -> str:
    """Der Grund, wenn der Aufruf selbst abbricht: das eigene Zeitlimit oder eine abgerissene Verbindung."""
    if type(exc) is TimeoutError:
        return f"Docker hat nach {TIMEOUT_S} Sekunden nicht geantwortet. {after}"
    why = str(exc).strip() or type(exc).__name__
    return f"Server nicht erreichbar: {why}{'' if why.endswith(('.', '!', '?')) else '.'} {after}"


def compose_note(labels: dict[str, Any]) -> str:
    project = labels.get(COMPOSE_PROJECT_LABEL)
    if not isinstance(project, str) or not project:
        return ""
    return (f" Er gehört zum Stack „{project}“: Erstellt Compose ihn neu, etwa nach einer Änderung an der Datei oder einem Update, "
            "gilt wieder die Regel aus der Compose-Datei (restart:, steht dort keine, gilt „nie“).")


class DockerRestartPolicyExecutor:
    """Ändert die Neustart-Regel, nur nach dem Gate; Name und Regel werden hier noch einmal geprüft."""

    action_types = frozenset({RESTART_POLICY})

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx

    async def execute(self, req: ActionRequest) -> ActionResult:
        if req.action_type not in self.action_types:
            return ActionResult(success=False, error=f"Unbekannte Aktion '{req.action_type}'.")
        host = await self._ctx.hosts.get(req.host_ref) if req.host_ref else None
        if host is None:
            return ActionResult(success=False, error="Server nicht gefunden.")
        if why := await still_full(self._ctx, host):
            return ActionResult(success=False, error=why)
        payload = req.payload or {}
        container, policy = str(payload.get("container") or ""), str(payload.get("policy") or "")
        if policy not in POLICIES:
            return ActionResult(success=False, error="Unbekannte Neustart-Regel.")
        if not CONTAINER_NAME_RE.match(container):
            return ActionResult(success=False, error="Ungültiger Containername.")
        found, why = await self._container(host, container)
        if why:
            return ActionResult(success=False, error=why)
        try:
            result = await self._ctx.exec.run_argv(host, cmd_update(policy, found["id"]), timeout_s=TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - als Grund zeigen
            return ActionResult(success=False, error=_broken(exc, CHECK_DETAILS))
        if result.exit_code != 0:
            error = _plain(result.stderr, result.exit_code)
            if not (result.stderr or "").strip():
                error = f"{error}. {CHECK_DETAILS}"
            return ActionResult(success=False, exit_code=result.exit_code, error=error, duration_ms=result.duration_ms)
        done = f"Die Neustart-Regel von „{container}“ ist jetzt „{POLICIES[policy]}“.{compose_note(found['labels'])}"
        return ActionResult(success=True, exit_code=0, output=done, duration_ms=result.duration_ms)

    async def _container(self, host: Any, container: str) -> tuple[dict[str, Any], str | None]:
        """ID, Image und Labels des Containers oder der Grund, warum seine Regel bleibt, wie sie ist."""
        try:
            found = await self._ctx.exec.run_argv(host, cmd_inspect(container), timeout_s=TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - als Grund zeigen
            return {}, _broken(exc, "Nichts geändert.")
        if found.exit_code != 0:
            return {}, _plain(found.stderr, found.exit_code)
        try:
            data = json.loads(found.stdout)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not FULL_ID_RE.match(data["id"]):
            return {}, "Die Angaben zum Container ließen sich nicht lesen. Nichts geändert."
        labels = data.get("labels") if isinstance(data.get("labels"), dict) else {}
        image = data.get("image") if isinstance(data.get("image"), str) else ""
        if is_own_container(data["id"]) or is_self_image(image) or is_helper_labels(labels):
            return {}, ("Das ist Nodvard Deck selbst oder sein Update-Helfer. Deren Neustart-Regel steht in ihrer Compose-Datei "
                        "und wird dort geändert.")
        if any(labels.get(key) for key in LABEL_SWARM):
            return {}, "Der Container gehört zu einem Swarm-Dienst. Dessen Neustart-Regel legt der Dienst fest, nicht der Container."
        if data.get("auto_remove") is True:
            return {}, AUTO_REMOVE
        return {"id": data["id"], "labels": labels}, None

    async def dry_run(self, req: ActionRequest) -> DryRunReport | None:
        payload = req.payload or {}
        policy = POLICIES.get(str(payload.get("policy") or ""), "?")
        return DryRunReport(would_change=True, summary=f"Würde die Neustart-Regel von „{payload.get('container') or '?'}“ auf „{policy}“ setzen.")
