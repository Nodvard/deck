"""Feste Lesedaten für Server aus dem Demo-Seed."""

from __future__ import annotations

import ipaddress
from typing import Any

from .sysinfo import parse_system_info

_INFO = """@@os
Debian GNU/Linux 13
@@kernel
6.12.0-amd64
@@arch
x86_64
@@hostname
demo-heimserver
@@uptime
259200
@@load
0.32 0.28 0.25
@@cpus
8
@@cpu
cpu  100 0 100 800 0 0 0 0 0 0
cpu  115 0 107 878 0 0 0 0 0 0
@@mem
MemTotal:       16777216 kB
MemAvailable:   10485760 kB
SwapTotal:       2097152 kB
SwapFree:        2097152 kB
@@disks
/dev/sda2 ext4 104857600 41943040 62914560 40% /
/dev/sdb1 ext4 536870912 187904819 348966093 35% /srv/daten
@@dfstatus
ok
@@failed
beispiel-sync.service
@@services
cron.service
beispiel-web.service
@@updates
@@reboot
no
@@temp
47000
@@end
"""


def is_demo_host(host: Any) -> bool:
    if (getattr(host, "metadata", None) or {}).get("demo_fixture") != "node" or host.provider_ext_id:
        return False
    try:
        return ipaddress.ip_address(host.address.strip()) in ipaddress.ip_network("192.0.2.0/24")
    except ValueError:
        return False


def system_info() -> dict[str, Any]:
    return parse_system_info(_INFO)


def live_info() -> dict[str, Any]:
    gib = 1024**3
    return {
        "complete": True, "interval_s": 3, "uptime_s": 259200,
        "cpu": {"model": "Beispiel-Prozessor", "cores": 8,
                "total": {"percent": 22.0, "user": 15.0, "system": 7.0, "iowait": 0.0, "steal": 0.0},
                "per_core": [{"id": i, "percent": 18.0 + i, "freq_mhz": 3200} for i in range(8)],
                "load": [0.32, 0.28, 0.25]},
        "memory": {"total": 16 * gib, "used": 6 * gib, "available": 10 * gib, "free": 8 * gib,
                   "buffers": 0, "cached": 2 * gib, "shared": 0, "dirty": 0,
                   "swap_total": 2 * gib, "swap_used": 0},
        "temperatures": [{"source": "cpu", "label": "CPU", "celsius": 47.0}], "fans": [],
        "disks": [{"name": "sda", "read_bps": 2048, "write_bps": 4096,
                   "read_iops": 2.0, "write_iops": 3.0, "busy_percent": 4.0}],
        "network": [{"name": "eth0", "virtual": False, "rx_bps": 8192, "tx_bps": 4096,
                     "rx_total": 8 * gib, "tx_total": 3 * gib, "errors": 0, "drops": 0,
                     "speed_mbps": 1000, "state": "up"}],
        "filesystems": [{"device": "/dev/sda2", "fstype": "ext4", "mount": "/", "size": 100 * gib,
                         "used": 40 * gib, "available": 60 * gib, "percent": 40.0}],
        "network_mounts": [], "df_status": "ok", "df_failed": False,
        "processes": [{"pid": 1000, "name": "beispiel-web", "user": "demo", "cpu_percent": 1.2,
                       "mem_bytes": 256 * 1024**2}], "process_count": 96, "throttled": None,
    }
