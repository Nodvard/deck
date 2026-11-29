"""Simulierte Docker-Daten für den Beispiel-Server."""

from __future__ import annotations

from typing import Any


def is_demo_host(host: Any) -> bool:
    return (
        getattr(host, "name", None) == "demo-webserver"
        and getattr(host, "address", None) == "192.0.2.11"
        and {"demo", "web"}.issubset(set(getattr(host, "tags", None) or []))
    )


def containers(host: Any, *, operate_only: bool = False) -> list[dict[str, Any]]:
    common = {
        "host": host.display_name or host.name, "host_id": host.id, "host_address": host.address,
        "is_self": False, "operate_only": operate_only, "url": None, "url_detected": None, "url_custom": False,
        "published_ports": [],
    }
    rows = [
        ("beispiel-web", "running", "Up 3 days (healthy)", "nginx:1.27-alpine", True, "good"),
        ("beispiel-datenbank", "running", "Up 3 days (healthy)", "postgres:17-alpine", False, "good"),
        ("beispiel-archiv", "exited", "Exited (0) 5 hours ago", "alpine:3.21", False, "neutral"),
    ]
    return [
        {
            **common, "id": f"{host.id}:{name}", "name": name, "container": name, "state": state,
            "status": status, "image": image, "compose_project": "beispiel-stack",
            "update_available": update, "tone": tone,
        }
        for name, state, status, image, update, tone in rows
    ]


def stats(host: Any) -> dict[str, Any]:
    values = {
        "beispiel-web": (1.8, 96 * 1024**2),
        "beispiel-datenbank": (0.7, 384 * 1024**2),
        "beispiel-archiv": (None, None),
    }
    return {
        "data": {
            f"{host.id}:{name}": {"cpu_percent": cpu, "mem_used": memory, "mem_limit": 2 * 1024**3}
            for name, (cpu, memory) in values.items()
        },
        "restarts": {}, "started_at": {},
        "hosts": {host.id: {"virtualization": "vm", "cpus": 4, "mem_total": 8 * 1024**3, "docker_version": "27.5.1"}},
    }


def image_updates(host: Any) -> dict[str, Any]:
    return {
        "data": {f"{host.id}:beispiel-web": {
            "image": "nginx:1.27-alpine", "status": "update",
            "reason": None, "remote_digest": "sha256:" + "1" * 64,
            "registry_at": "2026-11-26T08:00:00+00:00", "stale": False,
            "apply": {"mode": "compose", "project": "beispiel-stack"},
        }},
        "hosts": {host.id: {"checking": False, "checked_at": "2026-11-26T08:00:00+00:00", "error": None}},
    }


def stack_overview() -> dict[str, Any]:
    members = [
        {"name": "beispiel-web", "service": "web", "state": "running", "status": "Up 3 days (healthy)"},
        {"name": "beispiel-datenbank", "service": "datenbank", "state": "running", "status": "Up 3 days (healthy)"},
        {"name": "beispiel-archiv", "service": "archiv", "state": "exited", "status": "Exited (0) 5 hours ago"},
    ]
    return {"stacks": [{
        "project": "beispiel-stack", "state": "partial", "running": 2, "problems": 0, "total": 3,
        "containers": members, "source": "compose", "working_dir": "/srv/beispiel-stack",
        "config_files": ["/srv/beispiel-stack/compose.yaml"], "is_self": False,
        "changes": {"changed": [], "added": [], "removed": []}, "changed": False, "check_error": None,
        "adopted": False, "adoption_note": None,
    }], "check_error": None}


def stack_usage() -> dict[str, dict[str, Any]]:
    return {"beispiel-stack": {"cpu_percent": 2.5, "mem_used": 480 * 1024**2}}
