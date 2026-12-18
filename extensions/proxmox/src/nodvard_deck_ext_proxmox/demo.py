"""Lesedaten für Knoten und Gäste aus dem Demo-Seed."""

from __future__ import annotations

import ipaddress
from typing import Any

from .guest_config import summarize_config

TASK_UPID_PREFIX = "UPID:demo-heimserver:demo:"


def is_demo_host(host: Any) -> bool:
    if host.provider_ext_id or (host.metadata or {}).get("demo_fixture") not in ("node", "guest"):
        return False
    try:
        return ipaddress.ip_address(host.address) in ipaddress.ip_network("192.0.2.0/24")
    except ValueError:
        return False


def host_row(host: Any) -> dict[str, Any]:
    kind = "node" if host.kind == "hypervisor" else "lxc" if host.kind == "lxc" else "qemu"
    suffix = "" if kind == "node" else f"/{int(host.address.rsplit('.', 1)[1]) + 90}"
    return {
        "id": host.id, "name": host.name, "display_name": host.display_name or host.name,
        "address": host.address, "status": host.status.value, "kind": host.kind,
        "provider_ext_id": None, "provider_ref": f"Demo/{kind}/demo-heimserver{suffix}",
        "metadata": {**host.metadata, "connection": "Demo"},
    }


def guest_details(host: Any) -> dict[str, Any]:
    lxc = host.kind == "lxc"
    config = {
        "name": host.name, "hostname": host.name, "cores": 4, "sockets": 1,
        "cpu": "x86-64-v2-AES", "memory": 4096, "balloon": 2048, "swap": 1024,
        "ostype": "debian" if lxc else "l26", "onboot": 1, "startup": "order=2",
        "template": int(bool(host.metadata.get("template"))), "agent": 1,
        "bios": "ovmf", "machine": "q35", "unprivileged": 1, "features": "nesting=1",
        "rootfs" if lxc else "scsi0": "demo-speicher:101/disk-0,size=32G",
        "net0": f"name=eth0,type=veth,hwaddr=02:00:00:00:00:15,bridge=vmbr0,ip={host.address}/24,gw=192.0.2.1"
        if lxc else "virtio=02:00:00:00:00:11,bridge=vmbr0",
    }
    result = {
        **summarize_config("lxc" if lxc else "qemu", config), "agent_responding": host.status.value == "up",
        "running": host.status.value == "up", "other_ips": [],
    }
    result["networks"][0]["ips"] = [f"{host.address}/24"] if host.status.value == "up" else []
    return result


def snapshots(host: Any) -> list[dict[str, Any]]:
    if host.name != "demo-webserver":
        return []
    return [{"name": "vor-update", "description": "Vor dem Paketupdate", "snaptime": host.metadata["demo_time"] - 86400,
             "parent": None, "with_ram": False}]


async def node(ctx: Any) -> Any:
    if getattr(ctx, "hosts", None) is None:
        return None
    return next((h for h in await ctx.hosts.list() if is_demo_host(h) and h.kind == "hypervisor"), None)


def disks() -> list[dict[str, Any]]:
    return [
        {"connection": "Demo", "node": "demo-heimserver", "devpath": f"/dev/sd{letter}",
         "model": f"Beispiel-SSD {letter.upper()}", "type": "ssd", "size": 512 * 1024**3,
         "health": health, "life_left_percent": life, "temperature_c": temp, "power_on_hours": 2400,
         "summary": f"SSD · {life} % Restlebensdauer · {temp} °C", "badge": badge, "tone": tone}
        for letter, health, life, temp, badge, tone in (
            ("a", "PASSED", 96, 38, "gesund", "good"),
            ("b", "PASSED", 24, 42, "24 % Rest", "warn"),
            ("c", "FAILED", 5, 65, "SMART: FAILED", "danger"),
            ("d", "UNKNOWN", 80, 35, "unbekannt", "neutral"),
        )
    ]


def node_health() -> dict[str, Any]:
    gib = 1024**3
    return {
        "connection": "Demo", "node": "demo-heimserver", "cpu_model": "Beispiel-Prozessor",
        "cpu_cores": 8, "cpu_threads": 16, "cpu_sockets": 1, "loadavg": [0.32, 0.28, 0.25],
        "io_wait_percent": 1.2, "mem_total": 16 * gib, "mem_available": 10 * gib,
        "swap_total": 2 * gib, "swap_used": 0, "rootfs_total": 100 * gib, "rootfs_used": 40 * gib,
        "ksm_shared": gib, "uptime_s": 259200, "pve_version": "9.1.1", "kernel": "6.17.2-1-pve",
        "boot_mode": "EFI", "disks": disks(), "disks_error": None, "zfs": [], "zfs_error": None,
    }


def tasks(timestamp: int) -> list[dict[str, Any]]:
    return [
        {"connection": "Demo", "node": "demo-heimserver", "upid": f"{TASK_UPID_PREFIX}{i}", "example": True,
         "type": "vzdump", "type_label": "Backup", "guest_id": "101", "guest_name": "Beispiel-Webserver",
         "user": "demo@pve", "status": result, "running": result is None,
         "ok": result == "OK" if result else None, "starttime": timestamp - (i + 1) * 3600,
         "endtime": timestamp - (i + 1) * 3600 + 300 if result else None,
         "duration_s": 300 if result else None}
        for i, result in enumerate((None, "OK", "WARNINGS: 1", "No space left on device"))
    ]


def storage() -> list[dict[str, Any]]:
    return [
        {"id": f"Demo/demo-heimserver/{name}", "connection": "Demo", "node": "demo-heimserver",
         "storage": name, "type": "dir", "content": ["images", "backup"],
         "content_labels": ["Gast-Disks", "Sicherungen"], "nodes": ["demo-heimserver"], "connections": ["Demo"],
         "shared": False, "active": active, "total": 100 * 1024**3, "used": percent * 1024**3,
         "avail": (100 - percent) * 1024**3, "used_percent": percent if active else None, "tone": tone,
         "volumes": [{"volid": f"{name}:101/disk-0", "vmid": "101", "name": "Beispiel-Webserver",
                      "content": "images", "size": 32 * 1024**3}] if active else [],
         "other": {}, "content_error": None if active else "Beispiel-Speicher ist offline"}
        for name, percent, active, tone in (
            ("demo-speicher", 40, True, "good"), ("demo-voll", 92, True, "warn"),
            ("demo-offline", 0, False, "danger"),
        )
    ]


def updates(timestamp: int) -> dict[str, Any]:
    return {
        "connection": "Demo", "node": "demo-heimserver", "example": True, "error": None, "count": 1,
        "pve_version": "9.1.1", "running_kernel": "6.17.2-1-pve", "newest_kernel": "6.17.2-1-pve",
        "reboot_pending": False, "kernel_update": False, "observed_at": timestamp, "stale": False,
        "last_check": timestamp - 3600, "last_check_ok": True, "last_check_status": "OK",
        "last_check_age_s": 3600, "last_check_stale": False,
        "summary": "1 Paket-Update verfügbar", "badge": "1", "tone": "warn",
        "packages": [{"package": "curl", "title": "curl", "old_version": "8.14.1-1", "version": "8.14.1-2",
                      "origin": "Debian", "new_package": False}],
    }
