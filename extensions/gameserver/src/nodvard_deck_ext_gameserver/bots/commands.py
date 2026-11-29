"""Alle Befehle für Bots als argv-Listen; nichts davon geht durch eine Shell."""
from __future__ import annotations

import hashlib
import json
import posixpath
import re
from dataclasses import dataclass

NAME_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,30}\Z")
LABEL = "nodvard.bot"
SPEC_LABEL = "nodvard.spec"
RUN_LABEL = "nodvard.run"
MEMORY_MB = (128, 4096)
CPUS = (0.25, 4.0)
DEFAULT_MEMORY_MB = 512
DEFAULT_CPUS = 1.0
_SYSTEM_DIRS = ("/", "/etc", "/usr", "/var", "/boot", "/proc", "/sys", "/dev", "/run", "/bin", "/sbin", "/lib", "/root")
_BASE_RE = re.compile(r"\A/[A-Za-z0-9._@+ =/-]+\Z")


def container_name(name: str) -> str:
    return f"nodvard-bot-{name}"


def network_name(name: str) -> str:
    return f"nodvard-bot-{name}"


def base_problem(path: object) -> str | None:
    """Warum dieser Ordner nicht für Bots taugt, oder `None`."""
    if not isinstance(path, str) or not path.startswith("/"):
        return "Der Ordner für Bots muss ein absoluter Pfad sein, der mit / beginnt."
    if posixpath.normpath(path) != path or not _BASE_RE.match(path) or ".." in path.split("/"):
        return "Erlaubt sind Buchstaben ohne Umlaute, Ziffern, Leerzeichen und . _ + @ = -, ohne / am Ende und ohne .. im Pfad."
    if any(path == d or path.startswith(d + "/") for d in _SYSTEM_DIRS):
        return f"{path} ist ein Systemordner oder liegt darin. Nimm einen Ordner im Heimordner."
    return None


def docker_version() -> list[str]:
    return ["docker", "version", "--format", "{{.Server.Version}}"]


def user_ids() -> list[list[str]]:
    return [["id", "-u"], ["id", "-g"]]


def resolve_home() -> list[str]:
    return ["sh", "-c", 'printf %s "$HOME"']


def exists(path: str) -> list[str]:
    return ["test", "-e", path]


def mkdir(path: str, mode: str, *, parents: bool = False) -> list[str]:
    # Ohne -p scheitert mkdir an einem vorhandenen Ordner: so wird nie ein Bot-Ordner überschrieben.
    return ["mkdir", "-m", mode, *(["-p"] if parents else []), "--", path]


def base_stat(path: str) -> list[str]:
    """Besitzer, Modus und Art des Ordners; folgt keiner Verknüpfung."""
    return ["stat", "-c", "%u %a %F", "--", path]


def create_file(path: str, mode: str) -> list[str]:
    return ["install", "-m", mode, "/dev/null", path]


def write_file() -> list[str]:
    return ["tee", "--"]


def write_environment(path: str) -> list[str]:
    return ["dd", f"of={path}", "status=none"]


def chmod(path: str, mode: str) -> list[str]:
    return ["chmod", mode, "--", path]


def file_mode(path: str) -> list[str]:
    return ["stat", "-c", "%a", "--", path]


def remove_file(path: str) -> list[str]:
    return ["rm", "-f", "--", path]


def remove_dir(path: str) -> list[str]:
    return ["rmdir", "--", path]


def network_create(name: str, run_id: str) -> list[str]:
    return ["docker", "network", "create", "--label", f"{LABEL}={name}", "--label", f"{RUN_LABEL}={run_id}", network_name(name)]


def container_owner(name: str, label: str = LABEL) -> list[str]:
    return ["docker", "container", "inspect", "--format", f'{{{{index .Config.Labels "{label}"}}}}', container_name(name)]


def network_owner(name: str, label: str = LABEL) -> list[str]:
    return ["docker", "network", "inspect", "--format", f'{{{{index .Labels "{label}"}}}}', network_name(name)]


def container_exists(name: str) -> list[str]:
    return ["docker", "container", "inspect", "--format", "{{.Id}}", container_name(name)]


def network_exists(name: str) -> list[str]:
    return ["docker", "network", "inspect", "--format", "{{.Id}}", network_name(name)]


def network_remove(name: str) -> list[str]:
    return ["docker", "network", "rm", network_name(name)]


def container_remove(name: str) -> list[str]:
    return ["docker", "rm", "-f", container_name(name)]


@dataclass(frozen=True)
class RunSpec:
    name: str
    base: str
    uid: int
    gid: int
    image: str
    memory_mb: int = DEFAULT_MEMORY_MB
    cpus: float = DEFAULT_CPUS
    autostart: bool = True
    node: bool = False
    run_id: str = ""

    @property
    def folder(self) -> str:
        return posixpath.join(self.base, self.name)

    def spec_hash(self) -> str:
        """Hash über das, was erst nach „Anwenden“ wirkt."""
        raw = json.dumps([self.image, self.memory_mb, self.cpus, self.autostart, self.node], sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


_ENV = {
    "HOME": "/data/home",
    "TMPDIR": "/data/tmp",
    "PIP_CACHE_DIR": "/data/.cache/pip",
    "npm_config_cache": "/data/.cache/npm",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
}


def run_container(spec: RunSpec) -> list[str]:
    folder = spec.folder
    argv = [
        "docker", "run", "-d",
        "--name", container_name(spec.name),
        "--label", f"{LABEL}={spec.name}",
        "--label", f"{SPEC_LABEL}={spec.spec_hash()}",
        "--label", f"{RUN_LABEL}={spec.run_id}",
        "--user", f"{spec.uid}:{spec.gid}",
        "--read-only", "--tmpfs", "/tmp:size=256m,nosuid,noexec",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--init",
        "--memory", f"{spec.memory_mb}m", "--memory-swap", f"{spec.memory_mb}m",
        "--cpus", f"{spec.cpus:g}", "--pids-limit", "256",
        "--restart", "unless-stopped" if spec.autostart else "no",
        "--network", network_name(spec.name),
        "--log-driver", "json-file", "--log-opt", "max-size=10m", "--log-opt", "max-file=3",
        "--env-file", f"{folder}/.env",
    ]
    for key, value in _ENV.items():
        argv += ["-e", f"{key}={value}"]
    argv += ["-v", f"{folder}/code:/app:ro", "-v", f"{folder}/data:/data"]
    if spec.node:
        argv += ["-v", f"{folder}/data/node_modules:/app/node_modules"]
    argv += ["-w", "/app", spec.image, "sh", "/app/.start.sh"]
    return argv


def probe_container(spec: RunSpec) -> list[str]:
    """Kurzer Lauf mit denselben Rechten wie der Bot: Kann er in `data/` schreiben?"""
    return [
        "docker", "run", "--rm", "--user", f"{spec.uid}:{spec.gid}", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--network", "none",
        "-v", f"{spec.folder}/data:/data", spec.image, "touch", "/data/.probe",
    ]


def control(name: str, action: str) -> list[str]:
    if action not in {"start", "stop", "restart"}:
        raise ValueError("Unbekannte Bot-Aktion.")
    return ["docker", action, container_name(name)]


def list_containers() -> list[str]:
    return ["docker", "ps", "-a", "--filter", f"label={LABEL}", "--format", "{{.ID}}"]


def inspect_containers(ids: list[str]) -> list[str]:
    fields = {
        "name": ".Name", "bot": f'(index .Config.Labels "{LABEL}")',
        "spec": f'(index .Config.Labels "{SPEC_LABEL}")', "state": ".State.Status",
        "started_at": ".State.StartedAt", "restart_count": ".RestartCount",
    }
    fmt = "{" + ",".join(f'"{key}":{{{{json {value}}}}}' for key, value in fields.items()) + "}"
    return ["docker", "inspect", "--format", fmt, *ids]


def stats_containers(names: list[str]) -> list[str]:
    return ["docker", "stats", "--no-stream", "--format", "{{json .}}", *names]


def data_sizes(paths: list[str]) -> list[str]:
    return ["du", "-sk", "--", *paths]


def list_folders(base: str) -> list[str]:
    return ["find", base, "-mindepth", "1", "-maxdepth", "1", "-type", "d", "-printf", "%f\\n"]


def read_metadata(path: str) -> list[str]:
    return ["head", "-c", "65537", "--", path]


def remove_tree(path: str) -> list[str]:
    return ["rm", "-rf", "--", path]


LOG_TAIL = 200
CONTAINER_ID_RE = re.compile(r"\A[0-9a-f]{64}\Z")
CONTAINER_USER_RE = re.compile(r"\A[1-9][0-9]{0,9}:[0-9]{1,10}\Z")


def console_target(name: str) -> list[str]:
    """Kennung, Bot-Etikett, Benutzer und Zustand des Containers in einer Zeile."""
    fmt = f'{{{{.Id}}}}|{{{{index .Config.Labels "{LABEL}"}}}}|{{{{.Config.User}}}}|{{{{.State.Running}}}}'
    return ["docker", "container", "inspect", "--format", fmt, container_name(name)]


def logs(container_id: str) -> list[str]:
    if not CONTAINER_ID_RE.match(container_id):
        raise ValueError("Ungültige Container-Kennung.")
    return ["docker", "logs", "-f", "--tail", str(LOG_TAIL), container_id]


def shell(container_id: str, user: str) -> list[str]:
    if not CONTAINER_ID_RE.match(container_id):
        raise ValueError("Ungültige Container-Kennung.")
    if not CONTAINER_USER_RE.match(user):
        raise ValueError("Ungültiger Benutzer des Containers.")
    return ["docker", "exec", "-it", "--user", user, container_id, "sh"]
