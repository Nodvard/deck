"""Bot-Aktionen über das Aktions-Gate."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any

from nodvard_sdk import ActionRequest, ActionResult, ActionSpec, DryRunReport, Risk
from nodvard_sdk.errors import SecretNotOwned

from . import commands
from .fingerprint import fingerprint
from .host import HostProblem, check_host, probe, tag_of
from .store import BotStore
from .templates import TEMPLATES

log = logging.getLogger(__name__)
CREATE = "gameserver.bot_create"
ACTIONS = {
    "start": ("Bot starten", Risk.LOW),
    "stop": ("Bot stoppen", Risk.MEDIUM),
    "restart": ("Bot neu starten", Risk.LOW),
    "apply": ("Bot-Einstellungen anwenden", Risk.MEDIUM),
    "delete": ("Bot löschen", Risk.HIGH),
}
DEFAULT_BASE_NAME = "nodvard-bots"
_HEAVY_S = 600


def create_spec() -> ActionSpec:
    return ActionSpec(
        action_type=CREATE, label="Bot anlegen", icon="terminal-square", default_risk=Risk.MEDIUM,
        description="Legt auf dem Server einen Ordner für einen neuen Bot an und startet ihn in einem Docker-Container.",
        permissions=["hosts.execute"],
        # Ordner, Image und Härtung legt immer die Bots-Seite fest, nie ein Aufrufer von außen.
        host_bound=False,
        confirm_text=(
            "Auf dem Server entsteht ein Ordner mit dem Code des Bots, dazu ein Docker-Container. Dieser Bot kann Geräte in "
            "deinem Heimnetz erreichen. Fortfahren?"
        ),
    )


def operation_specs() -> list[ActionSpec]:
    return [ActionSpec(
        action_type=f"gameserver.bot_{action}", label=label, default_risk=risk,
        permissions=["hosts.execute"], host_bound=False,
        fingerprint_exclude_fields=["creation_id"] if action == "delete" else [],
        confirm_text="Der Bot wird gestoppt." if action == "stop" else (
            "Der Bot und seine eigenen Geheimnisse werden gelöscht. Manuell angelegte Tresor-Einträge bleiben erhalten. "
            "Die Auswahl bestimmt, ob Code und Daten erhalten bleiben."
            if action == "delete" else None
        ),
    ) for action, (label, risk) in ACTIONS.items()]


def desired_spec(entry: dict[str, Any], base: str, uid: int = 1000, gid: int = 1000, run_id: str = "") -> commands.RunSpec:
    desired = entry.get("desired", {})
    name, template_id, memory, cpus, autostart = validate_request({
        "name": entry["name"], "template": entry["template"],
        **{key: desired[key] for key in ("memory_mb", "cpus", "autostart") if key in desired},
    })
    template = TEMPLATES[template_id]
    return commands.RunSpec(name, base, uid, gid, template.image, memory, cpus, autostart, template.node, run_id)


def secret_names(entry: dict[str, Any]) -> list[str]:
    names = entry.get("secret_names", [])
    if not isinstance(names, list) or any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", n) for n in names):
        raise ValueError("Die Namen der Bot-Geheimnisse sind ungültig.")
    template = TEMPLATES.get(entry.get("template"))
    return sorted(set(names) | set(template.secret_names if template else ()))


def secrets_missing(entry: dict[str, Any]) -> bool:
    """Fehlen hinterlegte Geheimnisse nach einer Übernahme? Ohne Geheimnisnamen fehlt nichts."""
    if not entry.get("secrets_missing"):
        return False
    try:
        return bool(secret_names(entry))
    except ValueError:
        return True


def secrets_unconfirmed(entry: dict[str, Any]) -> bool:
    """Angewendet ohne gemerkten Abdruck: Ob der Container die Werte aus dem Tresor kennt, zeigt erst „Anwenden“."""
    if isinstance(entry.get("applied_secrets_fp"), str) or secrets_missing(entry):
        return False
    try:
        return bool(secret_names(entry))
    except ValueError:
        return True


def metadata(entry: dict[str, Any]) -> str:
    keys = ("name", "template", "desired", "applied_hash", "secret_names", "secrets_version", "applied_secrets_version", "created_at")
    return json.dumps({k: entry[k] for k in keys if k in entry}, indent=2) + "\n"


def validate_request(payload: dict[str, Any]) -> tuple[str, str, int, float, bool]:
    """Name, Vorlage, Speicher, CPU und Autostart aus der Anforderung, oder `ValueError` mit einem Satz."""
    name = str(payload.get("name") or "")
    if not commands.NAME_RE.match(name):
        raise ValueError("Der Name darf nur aus Kleinbuchstaben, Ziffern und - bestehen, höchstens 31 Zeichen, und muss mit Buchstabe oder Ziffer beginnen.")
    template = str(payload.get("template") or "")
    if template not in TEMPLATES:
        raise ValueError("Unbekannte Vorlage.")
    memory = payload.get("memory_mb", commands.DEFAULT_MEMORY_MB)
    cpus = payload.get("cpus", commands.DEFAULT_CPUS)
    autostart = payload.get("autostart", True)
    if isinstance(memory, bool) or not isinstance(memory, int) or not commands.MEMORY_MB[0] <= memory <= commands.MEMORY_MB[1]:
        raise ValueError(f"Der Speicher muss zwischen {commands.MEMORY_MB[0]} und {commands.MEMORY_MB[1]} MB liegen.")
    if isinstance(cpus, bool) or not isinstance(cpus, (int, float)) or not commands.CPUS[0] <= cpus <= commands.CPUS[1]:
        raise ValueError(f"Die CPU-Grenze muss zwischen {commands.CPUS[0]:g} und {commands.CPUS[1]:g} liegen.")
    if not isinstance(autostart, bool):
        raise ValueError("Autostart muss ja oder nein sein.")
    return name, template, memory, float(cpus), autostart


class _Failed(Exception):
    pass


class _Unconfirmed(_Failed):
    pass


class BotActionExecutor:
    action_types = frozenset({CREATE, *(f"gameserver.bot_{a}" for a in ACTIONS)})

    def __init__(self, ctx: Any, store: BotStore, statuses: Any = None) -> None:
        self._ctx = ctx
        self._store = store
        self._statuses = statuses

    async def dry_run(self, req: ActionRequest) -> DryRunReport | None:
        if req.action_type != CREATE:
            name, entry, host = await self._target(req)
            action = req.action_type.removeprefix("gameserver.bot_")
            base = await self._store.base_dir(host.id)
            if action in {"start", "stop", "restart"}:
                argv = [commands.control(name, action)]
            else:
                if problem := commands.base_problem(base):
                    raise _Failed(problem)
                with self._ctx.exec.read_access(host, timeout_s=60):
                    found = await probe(self._ctx, host)
                    exists = await self._object(host, name, "Container")
                    network = await self._object(host, name, "Netz")
                spec = desired_spec(entry, base, found.uid, found.gid)
                argv = [commands.container_remove(name)] if exists else []
                if action == "apply":
                    if not network:
                        argv.insert(0, commands.network_create(name, "<Laufkennung>"))
                    argv.append(commands.run_container(spec))
                else:
                    if network:
                        argv.append(commands.network_remove(name))
                    argv.extend([commands.remove_file(f"{spec.folder}/bot.json"), commands.remove_file(f"{spec.folder}/.env")])
                    if (req.payload or {}).get("remove_data") is True:
                        argv.append(commands.remove_tree(spec.folder))
            return DryRunReport(would_change=True, summary=f"{ACTIONS[action][0]}: „{name}“.", detail={
                "commands": argv, "remove_data": (req.payload or {}).get("remove_data", False),
                "secret_names": secret_names(entry),
            })
        name = str((req.payload or {}).get("name") or "")
        return DryRunReport(would_change=True, summary=f"Bot „{name}“ wird angelegt und gestartet.")

    async def execute(self, req: ActionRequest) -> ActionResult:
        if req.action_type not in self.action_types:
            return ActionResult(success=False, error="Unbekannte Bot-Aktion.")
        name = str((req.payload or {}).get("name" if req.action_type == CREATE else "bot_id") or "")
        async with self._store.operation(name):
            try:
                if req.action_type == CREATE:
                    return await self._create(req)
                return await self._operate(req)
            finally:
                if self._statuses:
                    self._statuses.invalidate(name)

    async def _target(self, req: ActionRequest) -> tuple[str, dict[str, Any], Any]:
        payload = req.payload or {}
        name = str(payload.get("bot_id") or "")
        if not commands.NAME_RE.fullmatch(name):
            raise _Failed("Ungültiger Bot-Name.")
        entry = (await self._store.bots()).get(name)
        if not entry or entry.get("host_id") != req.host_ref or entry.get("name") != name:
            raise _Failed("Bot und Server passen nicht mehr zum Vorschlag.")
        if req.action_type == "gameserver.bot_delete" and (creation_id := payload.get("creation_id")) is not None:
            if creation_id != entry.get("creation_id"):
                raise _Failed("Die Anlegekennung passt nicht zum eingetragenen Bot.")
        host = await self._ctx.hosts.get(req.host_ref)
        if host is None:
            raise _Failed("Der Bot-Server ist nicht mehr vorhanden.")
        check_host(host, tag_of(await self._ctx.settings.get()))
        return name, entry, host

    async def _object(self, host: Any, name: str, kind: str) -> bool:
        argv = commands.container_owner(name) if kind == "Container" else commands.network_owner(name)
        title = "Der Container" if kind == "Container" else "Das Netz"
        result = await self._ctx.exec.run_argv(host, argv, timeout_s=30)
        if result.exit_code != 0:
            if "no such" in (result.stderr or "").lower():
                return False
            raise _Failed(f"{title} ließ sich nicht prüfen.")
        if result.stdout.strip() != name:
            raise _Failed(f"{title} gehört nicht zu diesem Bot.")
        return True

    async def _layout_ready(self, host: Any, spec: commands.RunSpec) -> None:
        await self._check_base(host, spec)
        for path, kind in ((spec.folder, "directory"), (f"{spec.folder}/code", "directory"), (f"{spec.folder}/data", "directory"), (f"{spec.folder}/.env", "regular empty file")):
            result = await self._ctx.exec.run_argv(host, commands.base_stat(path), timeout_s=15)
            parts = result.stdout.strip().split(maxsplit=2)
            allowed = {"regular file", "regular empty file"} if kind != "directory" else {kind}
            if result.exit_code or len(parts) != 3 or parts[0] != str(spec.uid) or parts[2] not in allowed:
                raise _Failed("Der Bot-Ordner ist unvollständig oder enthält eine Verknüpfung. Prüfe ihn auf dem Server.")
        mode = await self._run(host, commands.file_mode(f"{spec.folder}/.env"), "Die Bot-Umgebung prüfen")
        if mode.strip() != "600":
            raise _Failed("Die Bot-Umgebung muss den Dateimodus 600 haben.")

    async def _operate(self, req: ActionRequest) -> ActionResult:
        try:
            name, entry, host = await self._target(req)
            action = req.action_type.removeprefix("gameserver.bot_")
            exists = await self._object(host, name, "Container")
            if action in {"start", "stop", "restart"}:
                if not exists:
                    raise _Failed("Container fehlt. Wähle „Reparieren“.")
                await self._run(host, commands.control(name, action), ACTIONS[action][0], timeout_s=120)
            else:
                base = await self._store.base_dir(host.id)
                if problem := commands.base_problem(base):
                    raise _Failed(problem)
                found = await probe(self._ctx, host)
                spec = desired_spec(entry, base, found.uid, found.gid, uuid.uuid4().hex)
                network = await self._object(host, name, "Netz")
                if action == "apply":
                    await self._apply(host, entry, spec, exists, network)
                else:
                    remove_data = (req.payload or {}).get("remove_data")
                    if not isinstance(remove_data, bool):
                        raise _Failed("Wähle, ob Code und Daten gelöscht werden sollen.")
                    await self._delete(host, entry, spec, exists, network, remove_data)
            try:
                await self._ctx.audit.log(
                    action=("gameserver.bot_start" if action == "start" else "gameserver.bot_stop" if action == "stop" else
                            "gameserver.bot_restart" if action == "restart" else "gameserver.bot_apply" if action == "apply" else "gameserver.bot_delete"),
                    outcome="success", target_type="host", target_id=host.id, detail={"bot": name}, actor=req.proposed_by,
                )
            except Exception:
                log.warning("gameserver_bot_audit_failed bot=%s", name)
            return ActionResult(success=True, exit_code=0, output=f"{ACTIONS[action][0]}: „{name}“ abgeschlossen.")
        except (_Failed, HostProblem) as exc:
            return ActionResult(success=False, error=str(exc))
        except Exception:
            return ActionResult(success=False, error="Die Bot-Aktion ist gescheitert. Prüfe die Verbindung zum Server.")

    async def _apply(self, host: Any, entry: dict[str, Any], spec: commands.RunSpec, exists: bool, network: bool) -> None:
        await self._layout_ready(host, spec)
        names = secret_names(entry)
        if secrets_missing(entry):
            raise _Failed("Setze die Geheimnisse des übernommenen Bots erneut, bevor du ihn anwendest.")
        values: dict[str, str] = {}
        for name in names:
            handle = await self._ctx.secrets.get_handle(f"bot-secret:{spec.name}:{name}")
            async with self._ctx.vault_use(handle) as value:
                if any(c in value for c in "\r\n\0") or len(value) > 4096:
                    raise _Failed("Ein Bot-Geheimnis enthält einen ungültigen Wert.")
                values[name] = str(value)
        # Abdruck genau der Werte, die in die .env gehen: Ändert sich der Tresor danach, passt er nicht mehr.
        applied_fp = await fingerprint(self._ctx, values)
        lines = "".join(f"{name}={value}\n" for name, value in values.items())
        await self._run(host, commands.write_environment(f"{spec.folder}/.env"), "Die Bot-Umgebung schreiben", stdin=lines)
        if (await self._run(host, commands.file_mode(f"{spec.folder}/.env"), "Den Modus der Bot-Umgebung prüfen")).strip() != "600":
            raise _Failed("Die Bot-Umgebung muss nach dem Schreiben den Dateimodus 600 haben.")
        updated = {**entry, "applied_hash": spec.spec_hash(), "applied_secrets_version": entry.get("secrets_version", 0)}
        created: list[tuple[str, str]] = []
        cleanup = {"container": False, "network": False}
        try:
            if not network:
                cleanup["network"] = True
                await self._run(host, commands.network_create(spec.name, spec.run_id), "Das Bot-Netz anlegen")
            if exists:
                await self._run(host, commands.container_remove(spec.name), "Den bisherigen Container entfernen")
            cleanup["container"] = True
            await self._run(host, commands.run_container(spec), "Den Bot neu anlegen", timeout_s=_HEAVY_S)
            await self._write_metadata(host, spec, updated)
            await self._store.update(spec.name, {
                "applied_hash": updated["applied_hash"], "applied_secrets_version": updated["applied_secrets_version"],
                "applied_secrets_fp": applied_fp,
            })
        except Exception:
            left = await asyncio.shield(self._undo(host, spec.name, created, cleanup, spec.run_id))
            raise _Failed("Die Einstellungen ließen sich nicht anwenden. Wähle „Reparieren“, um es erneut zu versuchen." + _leftover(left)) from None
        except BaseException:
            await asyncio.shield(self._undo(host, spec.name, created, cleanup, spec.run_id))
            raise

    async def _write_metadata(self, host: Any, spec: commands.RunSpec, entry: dict[str, Any]) -> None:
        path = f"{spec.folder}/bot.json"
        result = await self._ctx.exec.run_argv(host, commands.base_stat(path), timeout_s=15)
        if result.exit_code == 0 and result.stdout.strip().split(maxsplit=2)[-1] not in {"regular file", "regular empty file"}:
            raise _Failed("Die Bot-Metadaten sind keine gewöhnliche Datei.")
        if result.exit_code != 0:
            await self._run(host, commands.create_file(path, "0600"), "Die Bot-Metadaten anlegen")
        await self._run(host, commands.chmod(path, "0600"), "Den Modus der Bot-Metadaten setzen")
        await self._run(host, commands.write_file() + [path], "Die Bot-Metadaten schreiben", stdin=metadata(entry))
        if (await self._run(host, commands.file_mode(path), "Den Modus der Bot-Metadaten prüfen")).strip() != "600":
            raise _Failed("Die Bot-Metadaten müssen den Dateimodus 600 haben.")

    async def _delete(self, host: Any, entry: dict[str, Any], spec: commands.RunSpec, exists: bool, network: bool, remove_data: bool) -> None:
        names = secret_names(entry)
        base = await self._ctx.exec.run_argv(host, commands.exists(spec.base), timeout_s=15)
        if base.exit_code == 0:
            await self._check_base(host, spec)
        folder = await self._ctx.exec.run_argv(host, commands.base_stat(spec.folder), timeout_s=15)
        if folder.exit_code == 0 and folder.stdout.strip().split(maxsplit=2)[-1] != "directory":
            raise _Failed("Der Bot-Ordner ist kein gewöhnlicher Ordner.")
        if folder.exit_code != 0 and "no such" not in folder.stderr.lower():
            raise _Failed("Der Bot-Ordner ließ sich nicht prüfen.")
        if exists:
            await self._run(host, commands.container_remove(spec.name), "Den Bot-Container löschen")
        if network:
            await self._run(host, commands.network_remove(spec.name), "Das Bot-Netz löschen")
        if folder.exit_code == 0:
            await self._run(host, commands.remove_file(f"{spec.folder}/bot.json"), "Die Bot-Metadaten löschen")
            await self._run(host, commands.remove_file(f"{spec.folder}/.env"), "Die Bot-Umgebung löschen")
            if remove_data:
                await self._run(host, commands.remove_tree(spec.folder), "Code und Daten löschen")
        for name in names:
            try:
                await self._ctx.secrets.delete(f"bot-secret:{spec.name}:{name}")
            except SecretNotOwned:
                # Manuell oder von anderen Modulen verwaltete Einträge bleiben im Tresor.
                pass
        await self._store.remove(spec.name)

    async def _create(self, req: ActionRequest) -> ActionResult:
        started = time.monotonic()
        try:
            name, template_id, memory, cpus, autostart = validate_request(req.payload or {})
        except ValueError as exc:
            return _create_failed(str(exc))
        host = await self._ctx.hosts.get(req.host_ref) if req.host_ref else None
        if host is None:
            return _create_failed("Kein Server für den Bot gewählt.")
        try:
            check_host(host, tag_of(await self._ctx.settings.get()))
            if name in await self._store.bots():
                raise HostProblem(f"Einen Bot „{name}“ gibt es schon.")
            found = await probe(self._ctx, host)
        except HostProblem as exc:
            return _create_failed(str(exc))
        template = TEMPLATES[template_id]
        created: list[tuple[str, str]] = []
        cleanup = {"container": False, "network": False}
        run_id = uuid.uuid4().hex
        try:
            base = await self._base_dir(host)
            spec = commands.RunSpec(name, base, found.uid, found.gid, template.image, memory, cpus, autostart, template.node, run_id)
            await self._lay_out(host, spec, template_id, created)
            await self._start(host, spec, created, cleanup)
            await self._store.add(name, {
                "host_id": host.id, "name": name, "template": template_id, "state": "ready",
                "desired": {"memory_mb": memory, "cpus": cpus, "autostart": autostart},
                "applied_hash": spec.spec_hash(), "secrets_version": 0, "applied_secrets_version": 0,
                "secret_names": list(template.secret_names), "creation_id": run_id,
            })
        except Exception as exc:  # noqa: BLE001 - jeder Fehler endet im Rückbau und als Satz
            left = await asyncio.shield(self._undo(host, name, created, cleanup, run_id))
            text = str(exc) if isinstance(exc, (_Failed, HostProblem)) else "Der Bot ließ sich nicht anlegen. Prüfe die Verbindung zum Server."
            return _create_failed(text, left)
        except BaseException:
            # Auch bei einem Abbruch (Neustart von Deck, Zeitgrenze der Freigabe) nichts Halbes liegen lassen.
            await asyncio.shield(self._undo(host, name, created, cleanup, run_id))
            raise
        try:
            await self._ctx.audit.log(
                action="gameserver.bot_create", outcome="success", target_type="host", target_id=host.id,
                detail={"bot": name, "template": template_id}, actor=req.proposed_by,
            )
        except Exception:
            log.warning("gameserver_bot_audit_failed bot=%s", name)
        return ActionResult(
            success=True, exit_code=0, output=f"Bot „{name}“ in {spec.folder} angelegt und gestartet.",
            duration_ms=int((time.monotonic() - started) * 1000), detail={"created": True, "creation_id": run_id},
        )

    async def _run(self, host: Any, argv: list[str], what: str, *, stdin: str | None = None, timeout_s: int = 60) -> str:
        try:
            result = await self._ctx.exec.run_argv(host, argv, stdin=stdin, timeout_s=timeout_s)
        except Exception:
            raise _Unconfirmed(f"{what} ist gescheitert. Prüfe die Verbindung zum Server.") from None
        if result.exit_code == -1 or getattr(result, "connection_lost", False):
            raise _Unconfirmed(f"{what} ist gescheitert. Der Server hat den Befehl nicht bestätigt.")
        if result.exit_code != 0:
            raise _Failed(f"{what} ist gescheitert (Exit-Code {result.exit_code}).")
        return result.stdout

    async def _base_dir(self, host: Any) -> str:
        known = await self._store.base_dir(host.id)
        if known is not None:
            if problem := commands.base_problem(known):
                raise _Failed(problem)
            return known
        home = (await self._run(host, commands.resolve_home(), "Den Heimordner lesen")).strip()
        base = f"{home}/{DEFAULT_BASE_NAME}"
        if problem := commands.base_problem(base):
            raise _Failed(problem)
        await self._store.set_base_dir(host.id, base)
        return base

    async def _mkdir(self, host: Any, path: str, mode: str, created: list[tuple[str, str]]) -> None:
        try:
            await self._run(host, commands.mkdir(path, mode), f"Den Ordner {path} anlegen")
        except _Unconfirmed:
            # Ohne Bestätigung ist unklar, ob dieser Lauf den Ordner angelegt hat.
            created.append(("unconfirmed", path))
            raise
        created.append(("dir", path))

    async def _file(self, host: Any, path: str, mode: str, content: str | None, created: list[tuple[str, str]]) -> None:
        """Legt die Datei mit ihrem Modus an, bevor etwas hineinkommt."""
        await self._run(host, commands.create_file(path, mode), f"Die Datei {path} anlegen")
        created.append(("file", path))
        if content:
            await self._run(host, commands.write_file() + [path], f"Die Datei {path} schreiben", stdin=content)
        if mode == "0600":
            shown = (await self._run(host, commands.file_mode(path), f"Den Modus von {path} prüfen")).strip()
            if shown != "600":
                raise _Failed(f"Die Datei {path} hat den Modus {shown} statt 600. Deck legt den Bot nicht an, damit nichts offen liegt.")
        elif content is not None:
            await self._run(host, commands.chmod(path, mode), f"Den Modus von {path} setzen")

    async def _lay_out(self, host: Any, spec: commands.RunSpec, template_id: str, created: list[tuple[str, str]]) -> None:
        template = TEMPLATES[template_id]
        if (await self._ctx.exec.run_argv(host, commands.exists(spec.folder), timeout_s=15)).exit_code == 0:
            raise _Failed(f"Den Ordner {spec.folder} gibt es schon. Nodvard Deck überschreibt nie einen bestehenden Ordner; nimm einen anderen Namen.")
        for argv, what in ((commands.container_exists(spec.name), "Einen Container"), (commands.network_exists(spec.name), "Ein Netz")):
            if (await self._ctx.exec.run_argv(host, argv, timeout_s=15)).exit_code == 0:
                raise _Failed(f"{what} namens nodvard-bot-{spec.name} gibt es schon auf dem Server. Nodvard Deck fasst Fremdes nicht an; nimm einen anderen Namen.")
        if (await self._ctx.exec.run_argv(host, commands.exists(spec.base), timeout_s=15)).exit_code != 0:
            await self._mkdir(host, spec.base, "0700", created)
        else:
            await self._check_base(host, spec)
        folder = spec.folder
        await self._mkdir(host, folder, "0700", created)
        await self._mkdir(host, f"{folder}/code", "0755", created)
        await self._mkdir(host, f"{folder}/data", "0700", created)
        if template.node:
            await self._mkdir(host, f"{folder}/code/node_modules", "0755", created)
            await self._mkdir(host, f"{folder}/data/node_modules", "0700", created)
        await self._file(host, f"{folder}/.env", "0600", None, created)
        meta = json.dumps({
            "name": spec.name, "template": template_id, "image": spec.image,
            "desired": {"memory_mb": spec.memory_mb, "cpus": spec.cpus, "autostart": spec.autostart},
            "secret_names": list(template.secret_names),
        }, indent=2) + "\n"
        await self._file(host, f"{folder}/bot.json", "0600", meta, created)
        for relative, (content, mode) in template.files.items():
            await self._file(host, f"{folder}/code/{relative}", mode, content, created)

    async def _check_base(self, host: Any, spec: commands.RunSpec) -> None:
        """Ein vorhandener Basisordner muss dem Zugang gehören und darf für Gruppe und andere nicht beschreibbar sein."""
        result = await self._ctx.exec.run_argv(host, commands.base_stat(spec.base), timeout_s=15)
        parts = (result.stdout or "").strip().split(maxsplit=2)
        if result.exit_code != 0 or len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
            raise _Failed(f"Der Ordner {spec.base} ließ sich nicht prüfen.")
        owner, mode, kind = int(parts[0]), int(parts[1], 8), parts[2]
        if kind != "directory":
            raise _Failed(f"{spec.base} ist kein gewöhnlicher Ordner (Datei oder Verknüpfung). Nimm einen anderen Basisordner.")
        if owner != spec.uid:
            raise _Failed(f"Der Ordner {spec.base} gehört nicht dem Zugang von Nodvard Deck. Nimm einen eigenen Basisordner.")
        if mode & 0o022:
            raise _Failed(f"Der Ordner {spec.base} ist für andere beschreibbar. Entziehe Gruppe und anderen das Schreiben (chmod go-w) und versuche es erneut.")

    async def _start(self, host: Any, spec: commands.RunSpec, created: list[tuple[str, str]], cleanup: dict[str, bool]) -> None:
        created.append(("file", f"{spec.folder}/data/.probe"))
        try:
            await self._run(host, commands.probe_container(spec), "Der Schreibtest im Container", timeout_s=_HEAVY_S)
        except _Failed as exc:
            raise _Failed(f"{exc} Dieser Server ist anders eingerichtet, Deck kann dort noch keine Bots anlegen.") from exc
        await self._run(host, commands.remove_file(f"{spec.folder}/data/.probe"), "Den Schreibtest aufräumen")
        cleanup["network"] = True
        await self._run(host, commands.network_create(spec.name, spec.run_id), "Das Netz des Bots anlegen")
        cleanup["container"] = True
        await self._run(host, commands.run_container(spec), "Der Start des Containers", timeout_s=_HEAVY_S)

    async def _owned(self, host: Any, argv: list[str], run_id: str) -> bool | None:
        """Prüft das Lauf-Label; bei einem unklaren Prüfergebnis kommt None zurück."""
        try:
            result = await self._ctx.exec.run_argv(host, argv, timeout_s=30)
        except Exception:
            return None
        if getattr(result, "connection_lost", False) or getattr(result, "truncated", False):
            return None
        if result.exit_code == 0:
            return (result.stdout or "").strip() == run_id
        kind, name = argv[1], argv[-1]
        error = (result.stderr or "").strip().lower().removeprefix("error response from daemon: ").removeprefix("error: ")
        if result.exit_code == 1 and not result.stdout.strip() and error in {
            f"no such object: {name}", f"no such {kind}: {name}", f"{kind} {name} not found",
        }:
            return False
        return None

    async def _undo(self, host: Any, name: str, created: list[tuple[str, str]], cleanup: dict[str, bool], run_id: str) -> list[str]:
        """Nimmt zurück, was dieser Lauf angelegt hat; gibt zurück, was stehen blieb."""
        left: list[str] = []
        steps: list[tuple[list[str], str]] = []
        for key, inspect, remove, label in (
            ("container", commands.container_owner, commands.container_remove, "Container"),
            ("network", commands.network_owner, commands.network_remove, "Netz"),
        ):
            if cleanup[key]:
                owned = await self._owned(host, inspect(name, commands.RUN_LABEL), run_id)
                if owned is None:
                    left.append(f"{label} (nicht überprüfbar)")
                elif owned:
                    steps.append((remove(name), label))
        for kind, path in reversed(created):
            if kind == "unconfirmed":
                left.append(f"{path} (nicht überprüfbar)")
            else:
                steps.append((commands.remove_file(path) if kind == "file" else commands.remove_dir(path), path))
        for argv, what in steps:
            try:
                result = await self._ctx.exec.run_argv(host, argv, timeout_s=60)
                if result.exit_code != 0:
                    left.append(what)
            except Exception:  # noqa: BLE001 - was bleibt, nennt die Meldung
                left.append(what)
        return left


def _create_failed(error: str, left: list[str] | None = None) -> ActionResult:
    return ActionResult(success=False, error=error + _leftover(left or []), detail={"rollback_complete": not left})


def _leftover(left: list[str]) -> str:
    if not left:
        return ""
    return f" Beim Aufräumen blieben Pfade oder Docker-Objekte übrig oder ungeklärt: {', '.join(left)}. Prüfe sie im Terminal."
