"""Live-Detail eines Linux-Servers wie im Task-Manager, aus `/proc` und `/sys` in einem SSH-Aufruf, ohne root."""

from __future__ import annotations

import math
import re
from fractions import Fraction
from typing import Any

from .sysinfo import (
    CPU_SAMPLE_CMD,
    DF_CMD,
    VIRT_CMD,
    cpu_counters,
    cpu_deltas,
    df_state,
    has_lxcfs_cpu,
    important_disks,
    is_lxc,
    is_pve_config_fs,
    parse_network_mounts,
)

# Raten (CPU, Platten- und Netz-Durchsatz, Prozess-CPU) brauchen zwei Messpunkte: Das Skript liest die Zähler, schläft 1
# s und liest sie erneut. Die echte Zeitspanne kommt aus `/proc/uptime`, nicht aus der Annahme „genau 1 s“.
_SNAPSHOT = r"""echo @@t{n}; cut -d' ' -f1 /proc/uptime
read_cpu stat{n} grep -E '^(cpu|btime )'
echo @@net{n}; tail -n +3 /proc/net/dev
echo @@dsk{n}; cat /proc/diskstats
echo @@proc{n}; cat /proc/[0-9]*/stat 2>/dev/null
"""

LIVE_SCRIPT = (
    VIRT_CMD
    + CPU_SAMPLE_CMD
    + _SNAPSHOT.format(n=0)
    + "sleep 1\n"
    + _SNAPSHOT.format(n=1)
    + r"""echo @@sys; getconf PAGESIZE; getconf CLK_TCK
echo @@mem; cat /proc/meminfo
echo @@load; cat /proc/loadavg
echo @@model; grep -m1 -E '^(model name|Model|Hardware)' /proc/cpuinfo
echo @@freq; for f in /sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq; do [ -r "$f" ] && echo "${f#/sys/devices/system/cpu/cpu}" | cut -d/ -f1 | tr '\n' ' ' && cat "$f"; done 2>/dev/null
echo @@temps; for z in /sys/class/thermal/thermal_zone*; do [ -r "$z/temp" ] && echo "zone $(cat $z/type) $(cat $z/temp)"; done 2>/dev/null; for h in /sys/class/hwmon/hwmon*; do n=$(cat $h/name 2>/dev/null); for t in $h/temp*_input; do [ -r "$t" ] || continue; l=${t%_input}_label; if [ -r "$l" ]; then lab=$(cat $l); else lab=$(basename ${t%_input}); fi; echo "hwmon $n|$lab|$(cat $t)"; done; done 2>/dev/null
echo @@fans; for h in /sys/class/hwmon/hwmon*; do n=$(cat $h/name 2>/dev/null); for t in $h/fan*_input; do [ -r "$t" ] || continue; echo "$n|$(basename ${t%_input})|$(cat $t)"; done; done 2>/dev/null
echo @@links; for n in /sys/class/net/*; do echo "$(basename $n) $(cat $n/speed 2>/dev/null || echo -) $(cat $n/operstate 2>/dev/null)"; done
echo @@fs; {DF_CMD}
echo @@users; ps -eo pid=,user= 2>/dev/null
echo @@throttled; vcgencmd get_throttled 2>/dev/null
echo @@end
""".replace("{DF_CMD}", DF_CMD)
)

BOOT_TIME_SCRIPT = (
    VIRT_CMD + CPU_SAMPLE_CMD
    + "echo @@uptime; cut -d' ' -f1 /proc/uptime\n"
    + "read_cpu stat grep '^btime ' || :\n"
)

_KB = 1024
_SECTOR = 512
_PHYSICAL_DISK = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")
_VIRTUAL_NIC = re.compile(r"^(lo|veth.*|br-.*|docker\d*|virbr.*|tap.*|fwbr.*|fwpr.*|fwln.*|ifb\d+|tailscale\d*|wg\d*|tun\d*|vmbr\d+v\d+)$")
_THROTTLE_BITS = {
    0: "Unterspannung", 1: "Takt begrenzt", 2: "gedrosselt", 3: "Temperaturgrenze",
    16: "Unterspannung (seit Start)", 17: "Takt begrenzt (seit Start)",
    18: "gedrosselt (seit Start)", 19: "Temperaturgrenze (seit Start)",
}


def _sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if line.startswith("@@"):
            current = line[2:].strip()
            sections.setdefault(current, [])
        elif current is not None and line.strip():
            sections[current].append(line)
    return sections


def _boot_time(sections: dict[str, list[str]], section: str, *, lxc: bool, samples: int) -> int | None:
    sources = sections.get("cpu_source", [])
    if lxc and (len(sources) != samples or not re.fullmatch(r"fuse\.lxcfs /proc/stat [0-9]+", sources[-1])):
        return None
    for line in sections.get(section, []):
        if match := re.fullmatch(r"btime ([0-9]{1,12})", line):
            return int(match[1]) or None
    return None


def parse_boot_sample(text: str, host: Any) -> tuple[float | None, float | None] | None:
    sections = _sections(text)
    lxc = is_lxc(sections, host)
    started = _boot_time(sections, "stat", lxc=lxc, samples=1)
    uptime = _uptime(next(iter(sections.get("uptime", ())), None))
    if started is None and (lxc or uptime is None):
        return None
    return started, uptime


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _uptime(value: str | None) -> float | None:
    seconds = _float(value)
    return seconds if seconds is not None and math.isfinite(seconds) and seconds >= 0 else None


def _proc_counter(value: str) -> bool:
    return len(value) <= 20 and value.isascii() and value.isdecimal()


def _cpu_lines(lines: list[str]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for line in lines:
        parts = line.split()
        if parts and re.fullmatch(r"cpu[0-9]{0,10}", parts[0]):
            out[parts[0]] = cpu_counters(parts[1:])
    return out


def _cpu_usage(a: list[int], b: list[int]) -> dict[str, float] | None:
    """Felder von `/proc/stat`: user nice system idle iowait irq softirq steal ..."""
    delta = cpu_deltas(a, b)
    if len(delta) < 5:
        return None
    total = sum(delta[:8])
    if total <= 0:
        return None

    def pct(*idx: int) -> float:
        return round(100.0 * sum(delta[i] for i in idx if i < len(delta)) / total, 1)

    return {
        "percent": round(100.0 - pct(3, 4), 1),
        "user": pct(0, 1),
        "system": pct(2, 5, 6),
        "iowait": pct(4),
        "steal": pct(7),
    }


def _net(lines: list[str]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for line in lines:
        name, _, rest = line.partition(":")
        values = [int(v) for v in rest.split() if v.isdigit()]
        if name.strip() and len(values) >= 16:
            out[name.strip()] = values
    return out


def _diskstats(lines: list[str]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for line in lines:
        parts = line.split()
        if len(parts) >= 14 and _PHYSICAL_DISK.match(parts[2]):
            out[parts[2]] = [int(v) for v in parts[3:14]]
    return out


def _procs(lines: list[str]) -> dict[int, tuple[str, int, int]]:
    """`/proc/<pid>/stat` als pid: (Name, utime + stime, rss_pages)."""
    # `comm` darf Leerzeichen und Klammern enthalten, deshalb wird an der letzten ')' getrennt.
    out: dict[int, tuple[str, int, int]] = {}
    for line in lines:
        head, sep, tail = line.rpartition(")")
        if not sep:
            continue
        pid_str, _, name = head.partition(" (")
        fields = tail.split()
        if not pid_str.strip().isdigit() or len(fields) < 22:
            continue
        # `tail` beginnt bei Feld 3 (state): utime ist Feld 14 (Index 11), stime 12, rss Feld 24 (Index 21).
        try:
            out[int(pid_str)] = (name, int(fields[11]) + int(fields[12]), int(fields[21]))
        except ValueError:
            continue
    return out


def _meminfo(lines: list[str]) -> dict[str, int]:
    mem: dict[str, int] = {}
    for line in lines:
        key, _, rest = line.partition(":")
        fields = rest.split(maxsplit=1)
        if fields and _proc_counter(fields[0]):
            mem[key.strip()] = int(fields[0]) * _KB
    return mem


def _temperatures(lines: list[str]) -> list[dict[str, Any]]:
    """Temperaturen aus `thermal_zone*` und `hwmon*`, ohne die doppelt gemeldeten Sensoren."""
    zones: list[dict[str, Any]] = []
    hwmon: list[dict[str, Any]] = []
    for line in lines:
        if line.startswith("zone "):
            parts = line.split()
            if len(parts) >= 3 and parts[-1].lstrip("-").isdigit():
                zones.append({"source": "thermal", "label": " ".join(parts[1:-1]), "celsius": round(int(parts[-1]) / 1000, 1)})
        elif line.startswith("hwmon "):
            chunks = line[len("hwmon "):].split("|")
            if len(chunks) == 3 and chunks[2].strip().lstrip("-").isdigit():
                hwmon.append({"source": chunks[0].strip(), "label": chunks[1].strip(), "celsius": round(int(chunks[2].strip()) / 1000, 1)})
    # Derselbe Sensor kommt oft unter zwei Namen (Pi: thermal_zone "cpu-thermal" und hwmon "cpu_thermal/temp1"), wegen
    # zwei Lesezeitpunkten mit leicht anderem Wert. Ein unbeschrifteter hwmon-Eintrag ("temp1") fällt weg, wenn es eine
    # thermal_zone gleichen Namens oder Werts gibt; beschriftete ("Core 0", "Composite") bleiben immer.
    def _norm(name: str) -> str:
        return re.sub(r"[^a-z0-9]", "", name.lower())

    zone_names = {_norm(z["label"]) for z in zones}
    zone_values = {z["celsius"] for z in zones}
    hwmon = [
        h for h in hwmon
        if not (re.fullmatch(r"temp\d+", h["label"]) and (_norm(h["source"]) in zone_names or h["celsius"] in zone_values))
    ]
    return [t for t in zones + hwmon if -40 < t["celsius"] < 150]


def _throttled(lines: list[str]) -> dict[str, Any] | None:
    for line in lines:
        if line.startswith("throttled="):
            try:
                value = int(line.split("=", 1)[1], 16)
            except ValueError:
                return None
            return {"raw": hex(value), "flags": [label for bit, label in _THROTTLE_BITS.items() if value & (1 << bit)]}
    return None


def parse_live(text: str, *, host: Any = None) -> dict[str, Any]:
    s = _sections(text)
    lxc = is_lxc(s, host)
    t0, t1 = _uptime((s.get("t0") or [None])[0]), _uptime((s.get("t1") or [None])[0])
    dt = (t1 - t0) if t0 is not None and t1 is not None and t1 > t0 else 1.0
    sysconf = s.get("sys", [])
    page_size = int(sysconf[0]) if sysconf and sysconf[0].isdigit() else 4096
    clk_tck = int(sysconf[1]) if len(sysconf) > 1 and sysconf[1].isdigit() else 100

    # CPU gesamt + je Kern
    c0, c1 = _cpu_lines(s.get("stat0", [])), _cpu_lines(s.get("stat1", []))
    cpu_available = not lxc or has_lxcfs_cpu(s)
    total = _cpu_usage(c0.get("cpu", []), c1.get("cpu", [])) if cpu_available else None
    freqs: dict[str, float] = {}
    for line in s.get("freq", []):
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            freqs[parts[0]] = round(int(parts[1]) / 1000)
    cores = []
    for name in sorted((k for k in c1 if k != "cpu" and k in c0), key=lambda k: int(k[3:])):
        usage = _cpu_usage(c0[name], c1[name]) if cpu_available else None
        core_id = name[3:]
        cores.append({"id": int(core_id),
                      "percent": usage["percent"] if usage else None,
                      "freq_mhz": None if lxc else freqs.get(core_id)})
    model_line = (s.get("model") or [""])[0]
    load = [v for v in (_float(x) for x in ((s.get("load") or [""])[0].split()[:3])) if v is not None]

    # Speicher
    m = _meminfo(s.get("mem", []))
    memory = None
    if "MemTotal" in m:
        available = m.get("MemAvailable", m.get("MemFree", 0))
        memory = {
            "total": m["MemTotal"], "used": m["MemTotal"] - available, "available": available,
            "free": m.get("MemFree"), "buffers": m.get("Buffers"),
            "cached": (m.get("Cached", 0) + m.get("SReclaimable", 0)) if "Cached" in m else None,
            "shared": m.get("Shmem"), "dirty": m.get("Dirty"),
            "swap_total": m.get("SwapTotal"),
            "swap_used": (m["SwapTotal"] - m["SwapFree"]) if "SwapTotal" in m and "SwapFree" in m else None,
        }

    # Platten
    d0, d1 = _diskstats(s.get("dsk0", [])), _diskstats(s.get("dsk1", []))
    disks = []
    for name in sorted(d1):
        if name not in d0:
            continue
        a, b = d0[name], d1[name]
        disks.append({
            "name": name,
            "read_bps": round((b[2] - a[2]) * _SECTOR / dt),
            "write_bps": round((b[6] - a[6]) * _SECTOR / dt),
            "read_iops": round((b[0] - a[0]) / dt, 1),
            "write_iops": round((b[4] - a[4]) / dt, 1),
            # Wie die „Aktive Zeit“ im Task-Manager: Anteil der Zeit mit laufendem I/O.
            "busy_percent": min(100.0, round((b[9] - a[9]) / (dt * 10), 1)),
        })

    # Netzwerk
    n0, n1 = _net(s.get("net0", [])), _net(s.get("net1", []))
    links = {}
    for line in s.get("links", []):
        parts = line.split()
        if parts:
            speed = parts[1] if len(parts) > 1 else "-"
            links[parts[0]] = {"speed_mbps": int(speed) if speed.lstrip("-").isdigit() and int(speed) > 0 else None,
                               "state": parts[2] if len(parts) > 2 else None}
    network = []
    for name in sorted(n1):
        if name not in n0:
            continue
        a, b = n0[name], n1[name]
        network.append({
            "name": name, "virtual": bool(_VIRTUAL_NIC.match(name)),
            "rx_bps": round((b[0] - a[0]) / dt), "tx_bps": round((b[8] - a[8]) / dt),
            "rx_total": b[0], "tx_total": b[8],
            "errors": b[2] + b[10], "drops": b[3] + b[11],
            **links.get(name, {"speed_mbps": None, "state": None}),
        })

    # Dateisysteme
    filesystems = []
    for line in s.get("fs", []):
        parts = line.split()
        if len(parts) < 7 or not parts[2].isdigit():
            continue
        if is_pve_config_fs(parts[1], " ".join(parts[6:])):
            continue
        size, used, avail = (int(parts[i]) * _KB for i in (2, 3, 4))
        filesystems.append({"device": parts[0], "fstype": parts[1], "mount": " ".join(parts[6:]),
                            "size": size, "used": used, "available": avail,
                            "percent": round(100.0 * used / (used + avail), 1) if used + avail else 0.0})

    # Prozesse: CPU wie im Task-Manager als Anteil an allen Kernen.
    p0, p1 = _procs(s.get("proc0", [])), _procs(s.get("proc1", []))
    users: dict[int, str] = {}
    for line in s.get("users", []):
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            users[int(parts[0])] = parts[1]
    ncores = max(1, len(cores))
    processes = []
    for pid, (name, ticks, rss) in p1.items():
        prev = p0.get(pid)
        cpu = ((ticks - prev[1]) / clk_tck / dt * 100.0 / ncores) if prev else 0.0
        processes.append({"pid": pid, "name": name, "user": users.get(pid),
                          "cpu_percent": round(max(cpu, 0.0), 1), "mem_bytes": rss * page_size})
    processes.sort(key=lambda p: (p["cpu_percent"], p["mem_bytes"]), reverse=True)

    fans = []
    for line in s.get("fans", []):
        chunks = line.split("|")
        if len(chunks) == 3 and chunks[2].strip().isdigit():
            fans.append({"label": f"{chunks[0]} {chunks[1]}".strip(), "rpm": int(chunks[2])})

    boot_time = _boot_time(s, "stat1", lxc=lxc, samples=2)
    uptime = t1 if t1 is not None else t0
    return {
        "complete": "end" in s,
        "interval_s": round(dt, 2),
        "boot_time_s": boot_time,
        "boot_uptime_s": uptime if not lxc or boot_time is not None else None,
        "uptime_s": int(uptime) if uptime is not None else None,
        "cpu": {
            "model": model_line.split(":", 1)[1].strip() if ":" in model_line else None,
            "cores": len(cores),
            "total": total,
            "per_core": cores,
            "load": [] if lxc else load,
        },
        "memory": memory,
        "temperatures": [] if lxc else _temperatures(s.get("temps", [])),
        "fans": [] if lxc else fans,
        "disks": [] if lxc else disks,
        "network": network,
        "filesystems": filesystems,
        "filesystems_complete": "dfcomplete" in s,
        "network_mounts": parse_network_mounts(s.get("netmounts", [])),
        **df_state(s),
        "processes": processes[:25],
        "process_count": len(p1),
        "throttled": None if lxc else _throttled(s.get("throttled", [])),
    }


def metrics_from_live(live: dict[str, Any]) -> dict[str, float]:
    """Flache Werte für Live-Ringe und Verlauf, mit denselben Schlüsseln wie der Proxmox-Anbieter."""
    values: dict[str, float] = {}
    total = live["cpu"].get("total")
    if total:
        values["cpu_percent"] = total["percent"]
        values["cpu_iowait_percent"] = total["iowait"]
    for key, value in zip(("load_1", "load_5", "load_15"), live["cpu"].get("load") or []):
        values[key] = value
    mem = live.get("memory")
    if mem:
        values["mem_total_bytes"] = float(mem["total"])
        values["mem_used_bytes"] = float(mem["used"])
        if mem.get("swap_total"):
            values["swap_total_bytes"] = float(mem["swap_total"])
            values["swap_used_bytes"] = float(mem["swap_used"] or 0)
    physical = [n for n in live["network"] if not n["virtual"]]
    if physical:
        values["net_in_bps"] = float(sum(n["rx_bps"] for n in physical))
        values["net_out_bps"] = float(sum(n["tx_bps"] for n in physical))
    if live["disks"]:
        values["disk_read_bps"] = float(sum(d["read_bps"] for d in live["disks"]))
        values["disk_write_bps"] = float(sum(d["write_bps"] for d in live["disks"]))
        values["disk_busy_percent"] = max(d["busy_percent"] for d in live["disks"])
    if live["temperatures"]:
        values["temp_c"] = max(t["celsius"] for t in live["temperatures"])
    root = next((f for f in live["filesystems"] if f["mount"] == "/"), None)
    if root:
        values["root_used_bytes"] = float(root["used"])
        values["root_total_bytes"] = float(root["size"])
    # Nur eine vollständige Liste erlaubt dem Verlauf, fehlende Einhängepunkte zu ersetzen.
    if live.get("filesystems_complete"):
        for disk in important_disks(live["filesystems"]):
            values[f"fs_used_percent:{disk['mount']}"] = float(disk["percent"])
    if live.get("uptime_s") is not None:
        values["uptime_s"] = float(live["uptime_s"])
    return values


def alarm_values(text: str, *, host: Any = None) -> dict[str, float | Fraction]:
    s = _sections(text)
    c0, c1 = _cpu_lines(s.get("stat0", [])), _cpu_lines(s.get("stat1", []))
    values: dict[str, float | Fraction] = {}
    if not is_lxc(s, host):
        a, b = c0.get("cpu", []), c1.get("cpu", [])
        if len(a) >= 5 and len(b) >= 5 and all(y >= x for x, y in zip(a, b)):
            usage = _cpu_usage(a, b)
            if usage:
                values["cpu"] = usage["percent"]
        cores = sum(name != "cpu" for name in c1)
        load = _float((s.get("load") or [""])[0].split(" ")[0])
        if cores and load is not None and load >= 0 and math.isfinite(load / cores * 100):
            # /proc/loadavg liefert zwei Dezimalstellen; der Grenzvergleich bleibt exakt.
            values["load"] = Fraction(str(load)) * 100 / cores
    mem = _meminfo(s.get("mem", []))
    available = mem.get("MemAvailable", mem.get("MemFree"))
    total = mem.get("MemTotal", 0)
    if total > 0 and available is not None and 0 <= available <= total:
        values["ram"] = Fraction(100 * (total - available), total)
    total, free = mem.get("SwapTotal"), mem.get("SwapFree")
    if total == 0:
        values["swap"] = 0
    elif total is not None and free is not None and 0 <= free <= total:
        values["swap"] = Fraction(100 * (total - free), total)
    return values
