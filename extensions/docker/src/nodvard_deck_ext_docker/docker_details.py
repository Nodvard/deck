"""Container-Details und Docker-Speicher (Belegung, Images) für das Docker-Modul, rein lesend bis auf das Aufräumen
(`docker.prune_*`, über das Gate)."""

from __future__ import annotations

import json
from typing import Any

from .capabilities import parse_size

_ZERO_TIME = "0001-01-01T00:00:00Z"
DF_LABEL = {"Images": "Images", "Containers": "Container", "Local Volumes": "Volumes", "Build Cache": "Build-Cache"}


def _time(value: Any) -> str | None:
    return value if value and value != _ZERO_TIME else None


# So meldet Docker einen Port, der auf allen Adressen veröffentlicht ist (nur ein Vergleichswert, `nosec B104` für Bandit).
_ALL_ADDRESSES = frozenset({None, "", "0.0.0.0", "::"})  # nosec B104


def _ports(raw_ports: dict[str, Any] | None) -> list[dict[str, Any]]:
    """`{"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}, ...]}` -> je Container-Port die veröffentlichten Host-Ports.
    IPv4/IPv6-Dubletten sind zusammengefasst; ein nicht veröffentlichter Port bleibt mit leerer Liste (nur im Docker-Netz)."""
    ports: list[dict[str, Any]] = []
    for container_port, bindings in sorted((raw_ports or {}).items()):
        published = sorted({
            (b.get("HostPort") if b.get("HostIp") in _ALL_ADDRESSES else f"{b.get('HostIp')}:{b.get('HostPort')}")
            for b in (bindings or [])
            if b.get("HostPort")
        })
        ports.append({"container": container_port, "published": published})
    return ports


# `docker-root inspect` liefert nur Felder für die Anzeige und die Stopp-Prüfung, Umgebungsvariablen nur mit Namen.
# Das Skript verwendet dasselbe Format.
DETAILS_FORMAT = (
    '[{"Id":{{json .Id}},"Name":{{json .Name}},"Image":{{json .Image}},"Created":{{json .Created}},'
    '"RestartCount":{{json .RestartCount}},"State":{{with .State}}{"Running":{{json .Running}},'
    '"StartedAt":{{json .StartedAt}},"FinishedAt":{{json .FinishedAt}},"ExitCode":{{json .ExitCode}},'
    '"OOMKilled":{{json .OOMKilled}},'
    '"Health":{{if .Health}}{"Status":{{json .Health.Status}}}{{else}}null{{end}}}{{end}},'
    '"HostConfig":{{with .HostConfig}}{"RestartPolicy":{"Name":{{json .RestartPolicy.Name}}},'
    '"Privileged":{{json .Privileged}},"NetworkMode":{{json .NetworkMode}},"Memory":{{json .Memory}},'
    '"PortBindings":{{json .PortBindings}}}{{end}},'
    '"NetworkSettings":{{with .NetworkSettings}}{"Ports":{{json .Ports}},'
    '"Networks":{ {{- $f := 1}}{{range $n, $v := .Networks}}{{if not $f}},{{end}}{{$f = 0}}'
    '{{json $n}}:{"IPAddress":{{json $v.IPAddress}}}{{end -}} }}{{end}},'
    '"Mounts":[{{range $i, $m := .Mounts}}{{if $i}},{{end}}{"Type":{{json .Type}},"Name":{{json .Name}},'
    '"Source":{{json .Source}},"Destination":{{json .Destination}},"RW":{{json .RW}}}{{end}}],'
    '"Config":{"Image":{{json .Config.Image}},'
    '"Env":[{{range $i, $e := .Config.Env}}{{if $i}},{{end}}{{json (index (split . "=") 0)}}{{end}}],'
    '"Labels":{{with .Config.Labels}}{"com.docker.compose.project":{{json (index . "com.docker.compose.project")}},'
    '"com.docker.compose.service":{{json (index . "com.docker.compose.service")}},'
    '"com.docker.compose.project.working_dir":{{json (index . "com.docker.compose.project.working_dir")}},'
    '"org.opencontainers.image.title":{{json (index . "org.opencontainers.image.title")}}}'
    '{{else}}{"org.opencontainers.image.title":null}{{end}}}}]'
)


def summarize_inspect(raw: dict[str, Any]) -> dict[str, Any]:
    # Nur ausgewählte Felder (Positivliste). Umgebungsvariablen nur mit Namen, nie mit Wert: Passwörter stehen auch unter
    # harmlos wirkenden Namen (etwa in der Adresse unter `DATABASE_URL`). Befehlszeile und Entrypoint fehlen deshalb auch.
    state = raw.get("State") or {}
    config = raw.get("Config") or {}
    host_config = raw.get("HostConfig") or {}
    network = raw.get("NetworkSettings") or {}
    labels = config.get("Labels") or {}
    restart = host_config.get("RestartPolicy") or {}
    image_id = str(raw.get("Image") or "")
    project = labels.get("com.docker.compose.project")
    return {
        "name": str(raw.get("Name") or "").lstrip("/"),
        "image": config.get("Image"),
        "image_id": image_id.removeprefix("sha256:")[:12] or None,
        "created": _time(raw.get("Created")),
        "started_at": _time(state.get("StartedAt")),
        "finished_at": _time(state.get("FinishedAt")) if not state.get("Running") else None,
        "running": bool(state.get("Running")),
        "exit_code": state.get("ExitCode") if not state.get("Running") else None,
        "oom_killed": bool(state.get("OOMKilled")),
        "health": (state.get("Health") or {}).get("Status"),
        "restart_policy": restart.get("Name") or "no",
        "restart_count": int(raw.get("RestartCount") or 0),
        "privileged": bool(host_config.get("Privileged")),
        "network_mode": host_config.get("NetworkMode"),
        "memory_limit": host_config.get("Memory") or None,
        "ports": _ports(network.get("Ports") if state.get("Running") else {
            **(network.get("Ports") or {}), **(host_config.get("PortBindings") or {}),
        }),
        "ports_unknown": (
            not state.get("Running") and host_config.get("NetworkMode") != "host" and "PortBindings" not in host_config
        ),
        "mounts": [
            {
                "type": m.get("Type"),
                "source": m.get("Name") if m.get("Type") == "volume" else m.get("Source"),
                "destination": m.get("Destination"),
                "read_only": not m.get("RW", True),
            }
            for m in raw.get("Mounts") or []
        ],
        "networks": [
            {"name": name, "ip": (net or {}).get("IPAddress") or None}
            for name, net in sorted((network.get("Networks") or {}).items())
        ],
        "env_keys": sorted({str(e).split("=", 1)[0] for e in config.get("Env") or [] if str(e)}),
        "compose": {
            "project": project,
            "service": labels.get("com.docker.compose.service"),
            "working_dir": labels.get("com.docker.compose.project.working_dir"),
        } if project else None,
    }


def _json_lines(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def parse_system_df(text: str) -> list[dict[str, Any]]:
    """`docker system df --format '{{json .}}'` -> Belegung je Art, mit freigebbarem Anteil."""
    rows = []
    for row in _json_lines(text):
        kind = row.get("Type")
        if kind not in DF_LABEL:
            continue
        reclaimable = str(row.get("Reclaimable") or "").split(" ", 1)[0]
        rows.append({
            "type": kind,
            "label": DF_LABEL[kind],
            "total": int(row["TotalCount"]) if str(row.get("TotalCount", "")).isdigit() else None,
            "active": int(row["Active"]) if str(row.get("Active", "")).isdigit() else None,
            "size": parse_size(str(row.get("Size") or "")),
            "reclaimable": parse_size(reclaimable) if reclaimable else None,
        })
    return rows


def parse_images(text: str, dangling: str = "") -> list[dict[str, Any]]:
    """`docker images --format '{{json .}}'`, dazu dieselbe Liste mit `--filter dangling=true`: Docker 29 zeigt Images
    ohne Namen nur noch so. "Containers" kennt erst neueres Docker; älteres liefert "N/A", dann bleibt `in_use` offen."""
    images = []
    seen: set[tuple[str, str, str]] = set()
    for row in _json_lines(text) + _json_lines(dangling):
        repo, tag = row.get("Repository") or "<none>", row.get("Tag") or "<none>"
        image_id = str(row.get("ID") or "").removeprefix("sha256:")[:12]
        if (image_id, repo, tag) in seen:
            continue
        seen.add((image_id, repo, tag))
        containers = str(row.get("Containers") or "")
        images.append({
            "id": image_id,
            "name": (f"{repo}:{tag}" if tag != "<none>" else repo) if repo != "<none>" else None,
            "dangling": repo == "<none>" and tag == "<none>",
            "size": parse_size(str(row.get("Size") or "")),
            "created": row.get("CreatedSince"),
            "in_use": int(containers) > 0 if containers.isdigit() else None,
        })
    images.sort(key=lambda i: (i["in_use"] is not False, -(i["size"] or 0)))
    return images
