"""Docker-Befehle aus festen Wörtern und geprüften Werten, zusammengesetzt mit `shlex.join`."""

from __future__ import annotations

import re
import shlex

CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}\Z")
"""Dockers Namensregel (`[a-zA-Z0-9][a-zA-Z0-9_.-]+`). `\\Z` statt `$`: ein Zeilenumbruch am Ende ist kein Treffer."""
COMPOSE_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}\Z")
"""Composes Regel für Projektnamen."""
DOCKER_ID_RE = re.compile(r"^[0-9a-f]{12,64}\Z")
"""Kurze (`docker ps`) oder volle Container-ID."""
FULL_CONTAINER_ID_RE = re.compile(r"[0-9a-f]{64}")
IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")
NETWORK_ID_RE = re.compile(r"^[0-9a-f]{64}\Z")
"""Nur volle IDs: ein Netz, das inzwischen unter demselben Namen neu angelegt wurde, bleibt unberührt."""
VOLUME_NAME_RE = CONTAINER_NAME_RE
"""Docker prüft Volume-Namen mit derselben Regel wie Containernamen; anonyme Volumes heißen 64 Hex-Zeichen."""
NETWORK_IN_USE = 3
"""Exit-Code von `network_remove`, wenn noch ein Container am Netz hängt; seine Namen stehen dann in stdout."""

PS_FORMAT = (
    '{{.ID}}|{{.Names}}|{{.State}}|{{.Status}}|{{.Image}}|{{.Label "com.docker.compose.project"}}|{{.Ports}}'
    '|{{.Label "com.docker.compose.project.working_dir"}}'
)
"""`.ID` dient zur Selbsterkennung. Ein `|` im Projektordner verschiebt keine anderen Felder, da der Ordner am Ende steht."""
STATS_FORMAT = "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}"
# Ältere Leser erkennen die erste Zeile und überspringen die zweite.
PORTS_FORMAT = "{{.Id}}|{{json .HostConfig.PortBindings}}{{println}}mode:{{.Id}}|{{json .HostConfig.NetworkMode}}"
HOST_BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
MAX_LOG_TAIL = 5000
LOG_SINCE_RE = re.compile(r"^[1-9][0-9]{0,3}[mh]\Z")
"""Zeitraum für `docker logs --since` in Minuten oder Stunden, etwa `10m` oder `168h`."""

VERBS = frozenset({"start", "stop", "restart", "rm"})
PRUNE = {
    "docker.prune_images": ("image", "prune", "-f"),
    "docker.prune_unused_images": ("image", "prune", "-a", "-f"),
    "docker.prune_build_cache": ("builder", "prune", "-f"),
}
PICK_SHELL = "if command -v bash >/dev/null 2>&1; then exec bash; else exec sh; fi"
"""bash, wenn es sie gibt, sonst sh; hat das Image keine Shell, zeigt das Terminal Dockers eigene Meldung."""
DETECT_COMMAND = (
    "if command -v apt-get >/dev/null 2>&1; then echo apt; "
    "elif command -v dnf >/dev/null 2>&1; then echo dnf; "
    "elif command -v apk >/dev/null 2>&1; then echo apk; "
    "elif command -v pacman >/dev/null 2>&1; then echo pacman; fi"
)
COMPOSE_PACKAGES = {
    "apt": ("docker-compose-plugin", "docker-compose-v2"),
    "dnf": ("docker-compose-plugin",),
    "apk": ("docker-cli-compose",),
    "pacman": ("docker-compose",),
}
COMPOSE_INSTALL_ARGS = {
    # Direkt hinter `sudo -n`, damit eine sudo-Regel auf genau diesen Befehl reicht. Ohne Terminal und mit geschlossener
    # Eingabe nimmt debconf die Vorgaben; dpkg behält geänderte Konfigurationsdateien.
    "apt": (
        "apt-get", "-y", "--no-remove",
        "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold", "install",
    ),
    "dnf": ("dnf", "-y", "install"),
    "apk": ("apk", "add"),
    "pacman": ("pacman", "-S", "--needed", "--noconfirm"),
}
COMPOSE_INSTALL_PROGRAMS = {"apt": "/usr/bin/apt-get", "dnf": "/usr/bin/dnf", "apk": "/sbin/apk", "pacman": "/usr/bin/pacman"}
"""Wo der Paketmanager liegt; diesen Pfad nennen die sudo-Regeln für die Installation."""
COMPOSE_QUERY_ARGS = {
    "apt": ("apt-cache", "policy"),
    "dnf": ("dnf", "list", "--available"),
    "apk": ("apk", "search", "--exact"),
    "pacman": ("pacman", "-Si"),
}


def _docker(*args: str) -> str:
    return shlex.join(["docker", *args])


def _name(value: str) -> str:
    if not CONTAINER_NAME_RE.match(value):
        raise ValueError(f"Ungültiger Containername: {value!r}")
    return value


def _ids(values: list[str]) -> list[str]:
    if not values or not all(DOCKER_ID_RE.match(v) for v in values):
        raise ValueError(f"Ungültige Container-IDs: {values!r}")
    return values


def ps_all() -> str:
    return _docker("ps", "-a", "--no-trunc", "--format", PS_FORMAT)


def stats() -> str:
    return _docker("stats", "--no-stream", "--format", STATS_FORMAT)


def port_bindings(ids: list[str]) -> str:
    """Port-Zuordnung und Netzwerkmodus aus der Container-Konfiguration."""
    return _docker("inspect", "--type", "container", "--format", PORTS_FORMAT, *_ids(ids))


def system_df() -> str:
    return _docker("system", "df", "--format", "{{json .}}")


def system_df_verbose() -> str:
    """Images, Container, Volumes und Build-Cache mit Größe und Nutzung, als ein JSON-Objekt."""
    return _docker("system", "df", "-v", "--format", "{{json .}}")


def networks() -> str:
    return _docker("network", "ls", "--no-trunc", "--format", "{{json .}}")


def image_remove(image_id: str) -> str:
    """Ohne `-f`: ein Image, das ein Container nutzt (auch ein gestoppter), lehnt Docker selbst ab."""
    if not IMAGE_ID_RE.match(image_id):
        raise ValueError(f"Ungültige Image-ID: {image_id!r}")
    return _docker("image", "rm", image_id)


def volume_remove(name: str) -> str:
    """Ohne `-f`: ein Volume, das ein Container nutzt, lehnt Docker selbst ab."""
    if not VOLUME_NAME_RE.match(name):
        raise ValueError(f"Ungültiger Volume-Name: {name!r}")
    return _docker("volume", "rm", name)


def network_remove(network_id: str) -> str:
    """Löscht das Netz nur, wenn kein Container daran hängt; `docker network rm` sieht nur laufende, und ein nie gestarteter
    findet sich nur unter dem Namen oder der ID, mit der er angelegt wurde."""
    if not NETWORK_ID_RE.match(network_id):
        raise ValueError(f"Ungültige Netz-ID: {network_id!r}")
    name = _docker("network", "inspect", "--format", "{{.Name}}", network_id)
    # Die CLI legt Container immer mit dem Namen an; über die API mit einer ID, die nicht 12 oder 64 Zeichen lang ist,
    # bliebe einer unsichtbar.
    users = _docker(
        "ps", "-a", "--format", "{{.Names}}", "--filter", f"network={network_id}", "--filter", f"network={network_id[:12]}",
    )
    script = (
        f'name=$({name}) || exit 1; used=$({users} --filter "network=$name") || exit 1; '
        f'[ -z "$used" ] || {{ echo "$used"; exit {NETWORK_IN_USE}; }}; '
        f'{_docker("network", "rm", network_id)} >/dev/null && printf \'%s\\n\' "$name"'
    )
    return shlex.join(["sh", "-c", script])


def images() -> str:
    return _docker("images", "--format", "{{json .}}")


def dangling_images() -> str:
    """Images ohne Namen, also genau die, die `docker image prune` entfernt; Docker 29 lässt sie in `docker images` weg."""
    return _docker("images", "--filter", "dangling=true", "--format", "{{json .}}")


def image_names() -> str:
    """Wie `images`, mit vollen IDs zum Abgleich mit `docker system df -v`."""
    return _docker("images", "--no-trunc", "--format", "{{json .}}")


def image_ids() -> str:
    return _docker("image", "ls", "-a", "-q", "--no-trunc")


def inspect_container(name: str) -> str:
    return _docker("inspect", "--type", "container", _name(name))


def container_id(name: str) -> str:
    return _docker("inspect", "-f", "{{.Id}}", _name(name))


def container_full_id(name: str) -> str:
    return _docker("inspect", "--type", "container", "-f", "{{.Id}}", _name(name))


def container_id_image(name: str) -> str:
    return _docker("inspect", "--type", "container", "-f", "{{.Id}}|{{.Config.Image}}", _name(name))


def container_id_state(name: str) -> str:
    return _docker("inspect", "--type", "container", "-f", "{{.Id}}|{{.State.Status}}", _name(name))


def container_verb(verb: str, target: str) -> str:
    """`docker start|stop|restart|rm <Name oder ID>`, ohne `-f` und ohne `-v`."""
    if verb not in VERBS:
        raise ValueError(f"Unbekanntes Verb: {verb!r}")
    return _docker(verb, _name(target))


# Docker kann eine verschwundene ID als Namen eines anderen Containers auflösen.
_REQUIRE_CONTAINER_ID = (
    'found=$(docker ps -aq --no-trunc --filter "id=$1") || exit $?; '
    '[ "$found" = "$1" ] || { printf "%s\\n" "Container-ID ist nicht mehr vorhanden." >&2; exit 1; }; '
)
_REQUIRE_UNAMBIGUOUS_ID = _REQUIRE_CONTAINER_ID + (
    'named=$(docker ps -aq --no-trunc --filter "name=^/?${1}$") || exit $?; '
    '[ -z "$named" ] || [ "$named" = "$1" ] || '
    '{ printf "%s\\n" "Ein anderer Container trägt die Ziel-ID als Namen." >&2; exit 1; }; '
)
STOP_BY_ID_SCRIPT = _REQUIRE_CONTAINER_ID + (
    'before=$(docker inspect --type container --format \'{{.Id}}|{{.HostConfig.AutoRemove}}\' -- "$1") || exit $?; '
    '[ "$before" = "$1|true" ] || [ "$before" = "$1|false" ] || '
    '{ printf "%s\\n" "Container-ID vor dem Stopp nicht bestätigt." >&2; exit 1; }; '
    'named=$(docker ps -aq --no-trunc --filter "name=^/?${1}$") || exit $?; '
    '[ -z "$named" ] || '
    '{ printf "%s\\n" "Ein Container hat die Ziel-ID als Namen." >&2; exit 1; }; '
    'docker stop -- "$1" >/dev/null || exit $?; '
    'if state=$(docker inspect --type container --format \'{{.Id}}|{{.State.Running}}\' -- "$1" 2>/dev/null); then '
    '[ "$state" = "$1|false" ]; '
    'else '
    '[ "$before" = "$1|true" ] && '
    'left=$(docker ps -aq --no-trunc --filter "id=$1") && [ -z "$left" ] && '
    'named=$(docker ps -aq --no-trunc --filter "name=^/?${1}$") && [ -z "$named" ]; '
    'fi || '
    '{ printf "%s\\n" "Container mit der Ziel-ID ist nach dem Stopp nicht sicher gestoppt." >&2; exit 1; }; '
    'printf "%s\\n" "$1"'
)


def guarded_container_verb(verb: str, container_id: str) -> str:
    """Prüft die volle ID und Namenskollisionen vor dem Stoppen oder Löschen."""
    if verb not in ("stop", "rm") or not FULL_CONTAINER_ID_RE.fullmatch(container_id):
        raise ValueError("Für Stoppen und Löschen ist eine vollständige Container-ID nötig.")
    script = STOP_BY_ID_SCRIPT if verb == "stop" else _REQUIRE_UNAMBIGUOUS_ID + 'exec docker rm -- "$1"'
    return shlex.join(["sh", "-c", script, "docker", container_id])


def logs(name: str, tail: int, *, follow: bool, since: str | None = None) -> str:
    if isinstance(tail, bool) or not isinstance(tail, int) or not 0 <= tail <= MAX_LOG_TAIL:
        raise ValueError(f"Ungültige Zeilenzahl: {tail!r}")
    if since is not None and not (isinstance(since, str) and LOG_SINCE_RE.match(since)):
        raise ValueError(f"Ungültiger Zeitraum: {since!r}")
    return _docker(
        "logs", "--tail", str(tail), "--timestamps", *(["--since", since] if since else []),
        *(["--follow"] if follow else []), _name(name),
    )


def restart_counts() -> str:
    """Wie oft Docker jeden Container nach seinem Ende von selbst wieder gestartet hat (`RestartCount`), in einem Aufruf."""
    inspect = _docker("inspect", "--type", "container", "--format", "{{.Name}}|{{.RestartCount}}")
    return shlex.join(["sh", "-c", f'ids=$({_docker("ps", "-aq")}) && [ -n "$ids" ] && {inspect} $ids'])


def info() -> str:
    """Was der Docker-Dienst sieht, unter anderem CPU-Zahl und Arbeitsspeicher; im LXC-Container dessen Grenzen."""
    return _docker("info", "--format", "{{json .}}")


def virtualization() -> str:
    """`lxc`, `kvm`, `none` usw.; ohne systemd fehlt das Programm, dann bleibt die Umgebung unbekannt."""
    return shlex.join(["systemd-detect-virt"])


def host_boot_id() -> str:
    return shlex.join(["cat", HOST_BOOT_ID_PATH])


def compose_restart(project: str) -> str:
    """Ohne Compose-Datei: Compose v2 findet die Container über ihre Labels."""
    if not COMPOSE_PROJECT_RE.match(project):
        raise ValueError(f"Ungültiger Projektname: {project!r}")
    return _docker("compose", "-p", project, "restart")


def compose_install_detect() -> str:
    return DETECT_COMMAND


def _compose_package(manager: str, package: str) -> None:
    if package not in COMPOSE_PACKAGES.get(manager, ()):
        raise ValueError(f"Ungültiges Compose-Paket: {manager!r}, {package!r}")


def compose_install_query(manager: str, package: str) -> list[str]:
    _compose_package(manager, package)
    return ["env", "LC_ALL=C", *COMPOSE_QUERY_ARGS[manager], package]


def compose_install_uid() -> list[str]:
    return ["id", "-u"]


def compose_install(manager: str, package: str, *, sudo: bool) -> list[str]:
    """Ohne `env` und ohne Shell; beim Aufruf muss die Standardeingabe geschlossen sein."""
    _compose_package(manager, package)
    return [*(["sudo", "-n"] if sudo else []), *COMPOSE_INSTALL_ARGS[manager], package]


def compose_install_sudo_rule(manager: str, package: str, user: str) -> str:
    """Die sudoers-Zeile für genau den Installationsbefehl; in sudoers brauchen `\\`, `,`, `:` und `=` einen Backslash."""
    words = [re.sub(r"([\\,:=])", r"\\\1", word) for word in compose_install(manager, package, sudo=False)[1:]]
    return f"{user} ALL=(root) NOPASSWD: {' '.join([COMPOSE_INSTALL_PROGRAMS[manager], *words])}"


def package_manager_sudo_rule(manager: str, user: str) -> str:
    """Die breite Regel auf den Paketmanager mit beliebigen Argumenten. Sie reicht auch, ist aber praktisch root:
    apt-get startet etwa mit `-o APT::Update::Pre-Invoke::=…` jeden Befehl."""
    return f"{user} ALL=(root) NOPASSWD: {COMPOSE_INSTALL_PROGRAMS[manager]}"


def compose_version() -> list[str]:
    return ["docker", "compose", "version", "--short"]


def has_compose_v2(version: str) -> bool:
    major = re.match(r"v?(\d+)\.", version.strip() + ".")
    return major is not None and int(major.group(1)) >= 2


def prune(action_type: str) -> str | None:
    args = PRUNE.get(action_type)
    return _docker(*args) if args else None


def shell(name: str) -> str:
    """`docker exec -it <name> sh -c '<bash, sonst sh>'`."""
    return _docker("exec", "-it", _name(name), "sh", "-c", PICK_SHELL)
