"""system-Extension: Parser gegen die ECHTE Ausgabe eines Raspberry Pi
(Debian 13), Grenzfaelle, Registrierung."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from extension_test_support import enable_module, extension_path
from nodvard_deck.services import extensions as extensions_service

REPO_EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"
_extension_path = extension_path("system")

PI = """@@os
Debian GNU/Linux 13 (trixie)
@@kernel
6.18.39+rpt-rpi-v8
@@arch
aarch64
@@hostname
Raspberry Pi
@@uptime
70454.95
@@load
0.58 1.00 0.76
@@cpus
4
@@cpu
cpu  1215487 607 419623 26328615 27883 0 21499 0 0 0
cpu  1215494 607 419627 26329004 27883 0 21500 0 0 0
@@mem
MemTotal:        3885880 kB
MemAvailable:    2171408 kB
SwapTotal:       2097148 kB
SwapFree:         609720 kB
@@disks
/dev/sda2      ext4   244500116 68310968 163696436      30% /
/dev/sda1      vfat      523244    68472    454772      14% /boot/firmware
/dev/mmcblk0p1 ext4    61200196     2072  58056904       1% /mnt/sd_backup
@@failed
@@updates
linux-base-rpi-2712/stable
linux-image-rpi-v8/stable
openssl/stable-security
@@reboot
no
@@temp
44303
@@end
"""


def test_parses_the_real_pi_output():
    from nodvard_deck_ext_system.sysinfo import parse_system_info, summary_findings

    info = parse_system_info(PI)
    assert info["complete"] is True
    assert (info["os"], info["kernel"], info["arch"], info["hostname"]) == (
        "Debian GNU/Linux 13 (trixie)", "6.18.39+rpt-rpi-v8", "aarch64", "Raspberry Pi",
    )
    assert (info["uptime_s"], info["load"], info["cpus"]) == (70454, [0.58, 1.0, 0.76], 4)
    assert info["cpu_percent"] == 3.0  # 12 aktive von 401 Ticks
    assert info["mem_total"] == 3885880 * 1024
    assert info["swap_used"] == (2097148 - 609720) * 1024
    assert [d["mount"] for d in info["disks"]] == ["/", "/boot/firmware", "/mnt/sd_backup"]
    assert info["disks"][0]["percent"] == 29.4 and info["disks"][0]["tone"] == "good"
    assert info["failed_units"] == []
    assert info["updates"] == [
        {"package": "linux-base-rpi-2712", "security": False},
        {"package": "linux-image-rpi-v8", "security": False},
        {"package": "openssl", "security": True},
    ]
    assert (info["reboot_required"], info["temperature_c"]) == (False, 44.3)
    assert [f["text"] for f in summary_findings(info)] == ["1 Sicherheits-Update(s) ausstehend"]


def test_swap_warning_requires_high_swap_and_scarce_available_ram():
    from nodvard_deck_ext_system.sysinfo import parse_system_info, summary_findings

    info = parse_system_info(PI)
    info["updates"] = []
    assert info["swap_used"] / info["swap_total"] > 0.5
    assert summary_findings(info) == []

    info["mem_available"] = info["mem_total"] * 0.2
    assert summary_findings(info) == [
        {"tone": "warn", "text": "Swap zu 71 % belegt, RAM knapp"},
    ]

    info["mem_available"] = None
    assert summary_findings(info) == []


@pytest.mark.parametrize("virt", ["lxc", "lxc-libvirt"])
def test_lxc_info_omits_node_measurements(virt):
    from nodvard_deck_ext_system.sysinfo import parse_system_info

    info = parse_system_info(PI + f"@@virt\n{virt}\n")
    assert info["temperature_c"] is None
    assert info["cpu_percent"] is None
    assert info["load"] == []
    assert info["mem_total"] == 3885880 * 1024
    assert info["disks"][0]["mount"] == "/"


def test_running_services_are_listed_sorted_and_only_services():
    from nodvard_deck_ext_system.sysinfo import parse_system_info

    info = parse_system_info("@@os\nDebian\n@@services\nnginx.service\ncron.service\nnginx.service\nfoo.mount\n@@updates\n@unsupported\n@@end\n")
    assert info["running_units"] == ["cron.service", "nginx.service"]
    # Ohne den Abschnitt (kein systemd): leer, kein Fehler.
    assert parse_system_info(PI)["running_units"] == []


def test_script_lists_running_services():
    from nodvard_deck_ext_system.sysinfo import SCRIPT

    assert "@@services" in SCRIPT and "--state=running" in SCRIPT


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize(("active", "expected"), [(True, ["nginx.service"]), (False, ["clamav-freshclam-once.service", "nginx.service"])])
def test_failed_services_ignore_freshclam_once_only_while_daemon_runs(tmp_path, active, expected):
    from nodvard_deck_ext_system.sysinfo import FAILED_UNITS_CMD

    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = list-units ]; then printf 'clamav-freshclam-once.service loaded failed failed\\nnginx.service loaded failed failed\\n'; exit 0; fi\n"
        f"[ \"$*\" = 'is-active --quiet clamav-freshclam' ] && exit {0 if active else 3}\n"
        "exit 1\n"
    )
    systemctl.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:/usr/bin:/bin"}
    out = subprocess.run(["/bin/sh", "-c", FAILED_UNITS_CMD], env=env, capture_output=True, text=True, check=True)

    assert out.stdout.splitlines() == expected


# Antwortet wie apt auf einem deutsch eingestellten Debian 13: die Marke ist übersetzt, nur mit LC_ALL=C englisch.
FAKE_APT = """#!/bin/sh
if [ "$LC_ALL" = C ]; then echo "Listing..."; mark="upgradable from"; else echo "Auflistung…"; mark="aktualisierbar von"; fi
echo "libssl3t64/stable-security 3.5.4-1~deb13u1 amd64 [$mark: 3.5.1-1+deb13u1]"
echo "zfsutils-linux/stable 2.3.4-pve1 amd64 [$mark: 2.3.3-pve1]"
"""


@pytest.mark.skipif(shutil.which("sh") is None, reason="braucht eine POSIX-Shell")
def test_updates_are_found_on_a_server_with_german_system_language(tmp_path):
    from nodvard_deck_ext_system.sysinfo import SCRIPT, parse_system_info

    apt = tmp_path / "apt"
    apt.write_bytes(FAKE_APT.encode("utf-8"))
    apt.chmod(0o755)
    section = SCRIPT[SCRIPT.index("echo @@updates"):SCRIPT.index("echo @@reboot")]
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "LANG": "de_DE.UTF-8", "LANGUAGE": "de"}
    env.pop("LC_ALL", None)
    done = subprocess.run([shutil.which("sh"), "-c", section], capture_output=True, text=True, timeout=30, check=True, env=env)
    assert parse_system_info(done.stdout + "@@end\n")["updates"] == [
        {"package": "libssl3t64", "security": True},
        {"package": "zfsutils-linux", "security": False},
    ]


def test_missing_tools_leave_only_their_section_empty():
    from nodvard_deck_ext_system.sysinfo import parse_system_info, summary_findings

    info = parse_system_info(
        "@@os\nAlpine Linux v3.20\n@@disks\n/dev/vda1 ext4 1000 950 50 95% /\n@@failed\nnginx.service\n"
        "@@updates\n@unsupported\n@@reboot\nyes\n@@temp\n@@end\n"
    )
    assert info["updates"] is None
    assert info["cpu_percent"] is None and info["swap_used"] is None and info["temperature_c"] is None
    texts = [f["text"] for f in summary_findings(info)]
    assert texts == ["/ zu 95 % voll", "1 Dienst(e) fehlgeschlagen: nginx.service", "Neustart nötig (nach Updates)"]


def _with_kernels(running: str, installed: list[str], reboot_file: str = "no") -> str:
    return (
        f"@@os\nDebian\n@@kernel\n{running}\n@@reboot\n{reboot_file}\n@@kernels\n"
        + "".join(f"{k}\n" for k in installed) + "@@end\n"
    )


def test_newer_installed_kernel_means_reboot_even_without_reboot_required_file():
    """Proxmox und Debian legen /var/run/reboot-required nicht an: ein
    neuerer installierter Kernel derselben Art zaehlt trotzdem als "Neustart noetig".
    Versionsvergleich numerisch ("-10-" ist neuer als "-4-"), nicht als Text."""
    from nodvard_deck_ext_system.sysinfo import parse_system_info, summary_findings

    proxmox = parse_system_info(_with_kernels("6.8.12-4-pve", ["6.8.12-10-pve", "6.8.12-4-pve", "6.8.12-9-pve"]))
    assert proxmox["reboot_required"] is True
    assert proxmox["newest_kernel"] == "6.8.12-10-pve"
    assert "Neustart nötig: neuer Kernel 6.8.12-10-pve installiert" in [f["text"] for f in summary_findings(proxmox)]

    debian = parse_system_info(_with_kernels("6.1.0-25-amd64", ["6.1.0-25-amd64", "6.1.0-26-amd64"]))
    assert debian["reboot_required"] is True and debian["newest_kernel"] == "6.1.0-26-amd64"

    # Der alte Kernel wurde schon entfernt, laeuft aber noch.
    removed = parse_system_info(_with_kernels("6.8.12-4-pve", ["6.8.12-10-pve"]))
    assert removed["reboot_required"] is True


def test_running_newest_kernel_is_no_reboot():
    from nodvard_deck_ext_system.sysinfo import parse_system_info, summary_findings

    current = parse_system_info(_with_kernels("6.8.12-10-pve", ["6.8.12-4-pve", "6.8.12-10-pve"]))
    assert current["reboot_required"] is False and current["newest_kernel"] is None
    assert summary_findings(current) == []
    # Keine Kernel-Liste (z. B. kein /boot/vmlinuz-*): nur die Datei zaehlt.
    assert parse_system_info(_with_kernels("6.8.12-4-pve", []))["reboot_required"] is False
    assert parse_system_info(_with_kernels("6.8.12-4-pve", [], reboot_file="yes"))["reboot_required"] is True


def test_raspberry_pi_compares_only_kernels_of_the_same_flavor():
    """Pi 5: 2712- und v8-Kernel liegen nebeneinander in /boot; nur die laufende Art
    zaehlt, und der Vergleich darf nicht an gemischten Text/Zahl-Teilen scheitern."""
    from nodvard_deck_ext_system.sysinfo import parse_system_info

    pi5 = parse_system_info(_with_kernels("6.12.47+rpt-rpi-2712", ["6.12.47+rpt-rpi-2712", "6.12.47+rpt-rpi-v8"]))
    assert pi5["reboot_required"] is False
    pi5_old = parse_system_info(_with_kernels(
        "6.12.34+rpt-rpi-2712", ["6.12.34+rpt-rpi-2712", "6.12.34+rpt-rpi-v8", "6.12.47+rpt-rpi-2712", "6.12.47+rpt-rpi-v8"],
    ))
    assert pi5_old["reboot_required"] is True and pi5_old["newest_kernel"] == "6.12.47+rpt-rpi-2712"
    pi4 = parse_system_info(_with_kernels("6.18.39+rpt-rpi-v8", ["6.18.39+rpt-rpi-2712", "6.18.39+rpt-rpi-v8", "6.12.47+rpt-rpi-v8"]))
    assert pi4["reboot_required"] is False
    # Aelteres Raspberry-Pi-OS-Schema ("-v8+"): kein Absturz, richtig erkannt.
    old_pi = parse_system_info(_with_kernels("6.1.21-v8+", ["6.1.21-v8+", "6.1.63-v8+", "6.1.63-v7l+"]))
    assert old_pi["reboot_required"] is True and old_pi["newest_kernel"] == "6.1.63-v8+"


def test_script_lists_installed_kernels():
    from nodvard_deck_ext_system.sysinfo import SCRIPT

    assert "@@kernels" in SCRIPT and "/boot/vmlinuz-" in SCRIPT


def test_truncated_output_is_marked_incomplete():
    from nodvard_deck_ext_system.sysinfo import parse_system_info

    assert parse_system_info("@@os\nDebian\n@@kernel\n6.1\n")["complete"] is False


@pytest.mark.asyncio
async def test_page_and_linux_only_host_tool_are_registered(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import get_extension_runtime

    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    token = (await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})).json()["access_token"]
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    enabled = await enable_module(client, "/api/v1/extensions/system/enable", headers={"Authorization": f"Bearer {token}"})
    assert enabled.status_code == 200, enabled.text

    pages = (await client.get("/api/v1/pages", headers={"Authorization": f"Bearer {token}"})).json()
    assert any(p["ext_id"] == "system" and p["component"] == "SystemPage" for p in pages)
    tools = [t for e, t in get_extension_runtime().ui.all_host_tools() if e == "system"]
    assert [(t.id, t.os_families) for t in tools] == [("system", ["linux"])]
    # Ohne Login kein Zugriff.
    assert (await client.get("/api/v1/ext/system/hosts/x/info")).status_code == 401


@pytest.mark.asyncio
async def test_system_asks_for_root_to_restart_services(client, db_session, test_settings):
    from nodvard_deck.ext.runtime import get_extension_runtime

    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    token = (await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})).json()["access_token"]
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/system/enable", headers={"Authorization": f"Bearer {token}"})).status_code == 200

    specs = [r for e, r in get_extension_runtime().ui.all_host_requirements() if e == "system"]
    assert [(r.id, r.needs_root, r.root_reason, r.tags, r.os_families) for r in specs] == [
        ("root", True, "Dienste neu starten", [], ["linux"]),
    ]


def test_widget_cache_is_dropped_when_the_server_list_changes():
    """Ein neuer Server darf nicht bis zu 5 Minuten im Widget „Server-Zustand“ fehlen."""
    from types import SimpleNamespace

    from nodvard_deck_ext_system import WidgetCache, hosts_key

    def host(id_: str, name: str, address: str = "192.168.2.10") -> SimpleNamespace:
        return SimpleNamespace(id=id_, name=name, display_name=name.title(), address=address)

    cache = WidgetCache(300)
    empty = hosts_key([])
    assert cache.get(empty, now=0) is None
    cache.put(empty, now=0, rows=[])
    assert cache.get(empty, now=100) == [], "gleiche Serverliste, noch frisch: aus dem Speicher"
    assert cache.get(empty, now=301) is None, "nach fünf Minuten wird neu gefragt"

    cache.put(empty, now=1000, rows=[])
    with_pi = hosts_key([host("h1", "bastel-pi")])
    assert cache.get(with_pi, now=1001) is None, "ein neuer Server macht den Speicher ungültig"
    cache.put(with_pi, now=1001, rows=[{"name": "Bastel-Pi"}])
    assert cache.get(with_pi, now=1002) == [{"name": "Bastel-Pi"}]
    # Neue Adresse oder anderer Name: ebenfalls neu abfragen.
    assert cache.get(hosts_key([host("h1", "bastel-pi", "192.168.2.11")]), now=1003) is None
    assert cache.get(hosts_key([host("h1", "anderer-name")]), now=1003) is None
    # Die Reihenfolge der Liste spielt keine Rolle.
    both = [host("h1", "bastel-pi"), host("h2", "nas")]
    assert hosts_key(both) == hosts_key(list(reversed(both)))


def test_error_text_is_plain_german_even_without_an_exception_message():
    import asyncio

    from nodvard_deck_ext_system import error_text

    assert "TimeoutError" not in error_text(TimeoutError())
    assert error_text(TimeoutError()) == "keine Antwort innerhalb der Zeitgrenze – ist der Server an?"
    assert error_text(asyncio.TimeoutError()) == error_text(TimeoutError())
    assert error_text(ConnectionRefusedError()).startswith("Verbindung abgelehnt")
    import re
    for error in (RuntimeError("vertraulich /etc/private"), RuntimeError("")):
        assert re.fullmatch(r"Die Anfrage ist fehlgeschlagen\. Fehlerkennung: [0-9a-f]{32}\.", error_text(error))
    assert "Error" not in error_text(OSError())


def test_widget_row_worst_first_and_unreachable_is_danger():
    from types import SimpleNamespace

    from nodvard_deck_ext_system import widget_row
    from nodvard_deck_ext_system.sysinfo import parse_system_info, summary_findings

    host = SimpleNamespace(id="h1", name="heimserver", display_name="Heimserver")
    info = parse_system_info(PI)
    info["mem_available"] = info["mem_total"] * 0.2
    info["findings"] = summary_findings(info)
    assert widget_row(host, info, None) == {
        "name": "Heimserver", "host_id": "h1", "kind": "Server", "summary": "Swap zu 71 % belegt, RAM knapp",
        "badge": "2 Befunde", "tone": "warn",
        "reachable": True,
        "cpu_percent": 3.0, "mem_percent": 80,  # für die Server-Kacheln der System-Seite
    }
    ok = {**info, "findings": []}
    assert widget_row(host, ok, None)["summary"] == "Debian GNU/Linux 13 (trixie) – alles in Ordnung"
    assert widget_row(host, None, "nicht erreichbar: timeout")["tone"] == "danger"
    assert "cpu_percent" not in widget_row(host, None, "nicht erreichbar: timeout")
    # Ohne Speicherangaben (oder mit 0) keine Prozentzahl statt einer Division durch null.
    assert widget_row(host, {**ok, "mem_total": 0, "mem_available": 0}, None)["mem_percent"] is None
    assert widget_row(host, {**ok, "mem_total": None}, None)["mem_percent"] is None


def test_widget_row_names_the_kind_and_the_host_a_guest_runs_on():
    from types import SimpleNamespace

    from nodvard_deck_ext_system import kind_label, widget_row

    lxc = SimpleNamespace(id="h2", name="dns", display_name="DNS", kind="lxc", metadata={"parent_label": "pve1"})
    assert widget_row(lxc, None, "nicht erreichbar: timeout")["kind"] == "LXC auf pve1"
    assert kind_label(SimpleNamespace(kind="vm", metadata={})) == "VM"
    # Wie `kindLabel` der Oberfläche: ein Hypervisor-Knoten heißt „Knoten“, auch mit einem (fremden) Elternhost.
    assert kind_label(SimpleNamespace(kind="hypervisor", metadata={"parent_label": "x"})) == "Knoten"
    assert kind_label(SimpleNamespace(kind="node", metadata=None)) == "Knoten"
    # Ein von Hand angelegter Server bleibt ein Server.
    assert kind_label(SimpleNamespace(kind=None, metadata=None)) == "Server"
    assert kind_label(SimpleNamespace(kind="server", metadata={"parent_label": "x"})) == "Server"


def test_switched_off_guest_gets_a_neutral_row_and_changes_the_cache_key():
    from types import SimpleNamespace

    from nodvard_deck_ext_system import hosts_key, off_row, switched_off

    def host(power_state: str | None) -> SimpleNamespace:
        meta = {"parent_label": "pve1", **({"power_state": power_state} if power_state else {})}
        return SimpleNamespace(id="h3", name="dns", display_name="DNS", address="192.168.2.20", kind="lxc", metadata=meta)

    assert [switched_off(host(state)) for state in ("stopped", "paused", "running", None)] == [True, True, False, False]
    assert switched_off(SimpleNamespace(metadata=None)) is False
    assert off_row(host("stopped")) == {
        "name": "DNS", "host_id": "h3", "kind": "LXC auf pve1", "summary": "ausgeschaltet", "badge": "aus", "tone": "neutral",
    }
    # Schaltet der Anbieter einen Gast an oder aus, gilt der Zwischenspeicher nicht mehr.
    assert hosts_key([host("running")]) != hosts_key([host("stopped")])

    # Beim Anbieter nicht mehr vorhanden: auch nicht fragen, neutral mit eigenem Text.
    gone = SimpleNamespace(
        id="h4", name="alt", display_name=None, address="192.168.2.21", kind="vm",
        metadata={"parent_label": "pve1", "power_state": "running", "gone_since": "2026-10-16T08:00:00+00:00"},
    )
    assert switched_off(gone) is True
    assert off_row(gone) == {
        "name": "alt", "host_id": "h4", "kind": "VM auf pve1", "summary": "beim Anbieter nicht mehr vorhanden",
        "badge": "nicht mehr vorhanden", "tone": "neutral",
    }


@pytest.mark.asyncio
async def test_health_widget_skips_switched_off_guests_and_lists_them_last(client, db_session, test_settings, monkeypatch):
    from types import SimpleNamespace

    from nodvard_deck.ext.runtime import get_extension_runtime

    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    token = (await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/system/enable", headers=headers)).status_code == 200

    def host(hid: str, name: str, kind: str | None, **metadata: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=hid, name=name, display_name=name, address=f"192.168.2.{len(hid) + 10}", os_family="linux", has_credential=True,
            kind=kind, metadata=metadata,
        )

    hosts = [
        host("h-off", "aus-lxc", "lxc", parent_label="pve1", power_state="stopped"),
        host("h-pause", "pause-vm", "vm", parent_label="pve1", power_state="paused"),
        host("h-node", "pve1", "hypervisor"),
        host("h-on", "an-lxc", "lxc", parent_label="pve1", power_state="running"),
    ]
    ctx = get_extension_runtime().loaded["system"].ctx
    asked: list[str] = []

    async def fake_list(*_args, **_kwargs):
        return hosts

    async def fake_run(host, command, timeout_s=60):
        asked.append(host.id)
        return SimpleNamespace(exit_code=0, stdout="@@os\nDebian\n@@end\n", stderr="", duration_ms=1)

    monkeypatch.setattr(ctx.hosts, "list", fake_list)
    monkeypatch.setattr(ctx.exec, "run", fake_run)
    res = await client.get("/api/v1/ext/system/widgets/health", headers=headers)
    assert res.status_code == 200, res.text
    rows = res.json()["data"]

    assert sorted(asked) == ["h-node", "h-on"], "ausgeschaltete Gäste werden nicht per SSH gefragt"
    assert [(r["name"], r["kind"], r["tone"]) for r in rows] == [
        ("pve1", "Knoten", "good"), ("an-lxc", "LXC auf pve1", "good"),
        ("pause-vm", "VM auf pve1", "neutral"), ("aus-lxc", "LXC auf pve1", "neutral"),
    ]
    assert {r["badge"] for r in rows if r["tone"] == "neutral"} == {"aus"}


def test_widget_row_text_is_the_worst_finding_not_the_first():
    """Platte zu 82 % voll (warn) steht in der Liste VOR dem ausgefallenen
    Dienst (danger) -- die rote Kachel zeigte trotzdem den Platten-Text."""
    from types import SimpleNamespace

    from nodvard_deck_ext_system import widget_row
    from nodvard_deck_ext_system.sysinfo import parse_system_info, summary_findings

    host = SimpleNamespace(id="h1", name="heimserver", display_name="Heimserver")
    info = parse_system_info(
        "@@os\nDebian\n@@disks\n/dev/sda2 ext4 1000 820 180 82% /\n@@failed\nnginx.service\n@@reboot\nno\n@@end\n"
    )
    info["findings"] = summary_findings(info)
    assert [f["tone"] for f in info["findings"]] == ["warn", "danger"]
    row = widget_row(host, info, None)
    assert (row["summary"], row["tone"], row["badge"]) == ("1 Dienst(e) fehlgeschlagen: nginx.service", "danger", "2 Befunde")


@pytest.mark.asyncio
async def test_host_without_own_provider_gets_metrics_from_a_supporting_provider(client, db_session):
    """Der Pi hat keinen provider_ext_id -- bisher 404, jetzt misst ein Anbieter, der
    `supports()` bejaht. Ein Anbieter ohne `supports` wird nie ungefragt benutzt."""
    from nodvard_deck.ext.runtime import get_extension_runtime
    from nodvard_sdk.capabilities import MetricsProvider

    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    token = (await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})).json()["access_token"]
    pi_id = (await client.post("/api/v1/hosts", json={"name": "pi-host", "address": "10.0.0.2"}, headers={"Authorization": f"Bearer {token}"})).json()["id"]

    class _NoSupports:
        async def sample(self, host):
            raise AssertionError("darf nicht gefragt werden")

        async def metric_names(self):
            return []

    class _Ssh:
        async def supports(self, host):
            return host.os_family == "linux"

        async def sample(self, host):
            return {"cpu_percent": 12.5}

        async def metric_names(self):
            return ["cpu_percent"]

    caps = get_extension_runtime().capabilities
    caps.provide("fremd", MetricsProvider, _NoSupports())
    caps.provide("system", MetricsProvider, _Ssh())
    r = await client.get(f"/api/v1/hosts/{pi_id}/metrics", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    assert r.json()["values"] == {"cpu_percent": 12.5}



DF_FINDINGS = [
    ("timeout", "Plattenbelegung nicht gelesen: keine Antwort in der Zeitgrenze, wahrscheinlich hängt ein Laufwerk"),
    ("failed", "Plattenbelegung konnte nicht gelesen werden"),
    ("unavailable", "Plattenbelegung konnte auf dem Server nicht gemessen werden"),
]


def _df_output(status: str | None) -> str:
    marker = f"@@dfstatus\n{status}\n" if status else ""
    return f"@@os\nDebian\n@@disks\n{marker}@@netmounts\n@@reboot\nno\n@@end\n"


@pytest.mark.parametrize(("status", "text"), DF_FINDINGS)
def test_failed_disk_query_is_a_warning_not_all_clear(status, text):
    from types import SimpleNamespace

    from nodvard_deck_ext_system import widget_row
    from nodvard_deck_ext_system.sysinfo import parse_system_info, summary_findings

    info = parse_system_info(_df_output(status))
    info["findings"] = summary_findings(info)
    assert info["findings"] == [{"tone": "warn", "text": text}]
    row = widget_row(SimpleNamespace(id="h1", name="pve1", display_name="pve1"), info, None)
    assert (row["summary"], row["tone"], row["badge"]) == (text, "warn", "1 Befund")


@pytest.mark.parametrize("status", ["ok", None])
def test_disk_query_that_worked_or_has_no_marker_is_no_finding(status):
    from nodvard_deck_ext_system.sysinfo import parse_system_info, summary_findings

    assert summary_findings(parse_system_info(_df_output(status))) == []


@pytest.mark.parametrize("status", ["ok", "timeout", "failed", "unavailable", None])
def test_df_status_is_the_same_in_both_parsers(status):
    from nodvard_deck_ext_system.live import parse_live
    from nodvard_deck_ext_system.sysinfo import parse_system_info

    for parsed in (parse_system_info(_df_output(status)), parse_live(_df_output(status))):
        assert parsed["df_status"] == status
        assert parsed["df_failed"] is (status not in ("ok", None))


@pytest.mark.asyncio
async def test_widget_and_page_report_a_failed_disk_query(client, db_session, test_settings, monkeypatch):
    from types import SimpleNamespace

    from nodvard_deck.ext.runtime import get_extension_runtime

    await client.post("/api/v1/auth/bootstrap", json={"username": "owner1", "password": "correct-horse-battery", "setup_code": "TEST-CODE-2345"})
    token = (await client.post("/api/v1/auth/login", json={"username": "owner1", "password": "correct-horse-battery"})).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    test_settings.extensions_dir = REPO_EXTENSIONS_DIR
    await extensions_service.discover_and_sync(db_session, test_settings)
    assert (await enable_module(client, "/api/v1/extensions/system/enable", headers=headers)).status_code == 200
    host = SimpleNamespace(
        id="h-node", name="pve1", display_name="pve1", address="192.168.2.10", os_family="linux", has_credential=True,
        kind="hypervisor", metadata={},
    )
    ctx = get_extension_runtime().loaded["system"].ctx

    async def fake_list(*_args, **_kwargs):
        return [host]

    async def fake_get(*_args, **_kwargs):
        return host

    async def fake_run(host, command, timeout_s=60):
        return SimpleNamespace(exit_code=0, stdout=_df_output("timeout"), stderr="", duration_ms=1)

    monkeypatch.setattr(ctx.hosts, "list", fake_list)
    monkeypatch.setattr(ctx.hosts, "get", fake_get)
    monkeypatch.setattr(ctx.exec, "run", fake_run)
    text = DF_FINDINGS[0][1]

    res = await client.get("/api/v1/ext/system/widgets/health", headers=headers)
    assert res.status_code == 200, res.text
    assert [(r["summary"], r["tone"], r["badge"]) for r in res.json()["data"]] == [(text, "warn", "1 Befund")]

    res = await client.get("/api/v1/ext/system/hosts/h-node/info", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["df_status"], body["df_failed"], body["disks"]) == ("timeout", True, [])
    assert body["findings"] == [{"tone": "warn", "text": text}]


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [{"power_state": "stopped"}, {"power_state": "paused"}, {"gone_since": "2026-12-01"}])
async def test_ssh_metrics_do_not_read_an_inactive_guest(metadata):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from nodvard_deck_ext_system import SshMetricsProvider

    run = AsyncMock()
    provider = SshMetricsProvider(SimpleNamespace(exec=SimpleNamespace(run=run)))
    host = SimpleNamespace(id="gast", kind="vm", metadata=metadata)
    assert await provider.sample(host) == {}
    run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("os_family, has_credential, credential_kind, demo, expected", [
    ("linux", True, None, False, True),
    ("linux", True, "ssh_key", False, True),
    ("linux", True, "ssh_password", False, True),
    ("linux", True, "api_token", False, False),
    ("linux", False, None, False, False),
    ("linux", False, "ssh_key", False, False),
    ("linux", False, None, True, True),
    ("linux", True, "api_token", True, True),
    ("windows", True, "ssh_key", False, False),
    ("windows", False, None, True, False),
])
async def test_ssh_metrics_supports_demo_hosts_and_checks_real_credentials(
    os_family, has_credential, credential_kind, demo, expected,
):
    from types import SimpleNamespace

    from nodvard_deck_ext_system import SshMetricsProvider

    host = SimpleNamespace(
        os_family=os_family, has_credential=has_credential, credential_kind=credential_kind,
        metadata={"demo_fixture": "server"} if demo else {}, provider_ext_id=None, address="192.0.2.10",
    )
    assert await SshMetricsProvider(None).supports(host) is expected
