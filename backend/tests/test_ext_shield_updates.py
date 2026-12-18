"""Update-Zentrale in Nodvard Shield: Update-Stand auswerten, Befehle bauen, Ablauf mit Fake-Kontext."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from exec_gate_helpers import ReadingExec
from shield_test_helpers import FakeActions

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"))

from nodvard_deck.core.deny_patterns import match_deny_patterns  # noqa: E402
from nodvard_deck_ext_shield import updates as up  # noqa: E402
from nodvard_deck_ext_shield.defender import ABORTED_BY_RESTART, SCAN_ABORTED_BY_RESTART  # noqa: E402

BERLIN = ZoneInfo("Europe/Berlin")


@pytest.mark.parametrize(("states", "expected"), [
    ([{"count": 3, "security_count": 2}], "shield.security_updates"),
    ([{"count": 3, "security_count": 0}], "shield.updates_available"),
    ([{"count": 0, "reboot_required": True}], "shield.reboot_required"),
    ([{"error": "Nicht erreichbar", "count": 3, "security_count": 2}], "shield.update_check_failed"),
    ([{"unsupported": True, "security_count": 2}, {"error": "Nicht erreichbar"}], "shield.update_check_failed"),
    ([{"error": "Nicht erreichbar", "security_count": 2}, {"count": 1}], "shield.updates_available"),
])
def test_update_report_type_uses_the_current_readable_state(states, expected):
    from nodvard_deck_ext_shield.patching import update_report_type

    assert update_report_type([(None, state) for state in states]) == expected


def _berlin(hour: int, minute: int = 0, day: int = 2) -> float:
    """Unix-Zeit von `day`. Oktober 2026, `hour:minute` Uhr Berlin (Sommerzeit)."""
    return datetime(2026, 10, day, hour, minute, tzinfo=BERLIN).timestamp()


_BERLIN_0600 = _berlin(6)

APT_STATUS = """@@pm
apt
@@refresh
@@list
base-files/stable 12.4+deb12u7 amd64 [upgradable from: 12.4+deb12u6]
openssl/stable-security 3.0.14-1~deb12u2 amd64 [upgradable from: 3.0.13-1~deb12u1]
libssl3/bookworm-security 3.0.14-1~deb12u2 amd64 [upgradable from: 3.0.13-1~deb12u1]
rc list 0
@@phasing
rc inst 0
inst base-files
inst openssl
inst libssl3
rc all 0
all base-files
all openssl
all libssl3
@@security
@@reboot
no
@@kernel
6.8.12-4-pve
@@kernels
6.8.12-10-pve
6.8.12-4-pve
@@uptime
123456.78
@@unattended
no
@@end
"""


def test_parse_apt_status_detects_security_and_new_kernel():
    st = up.parse_status(APT_STATUS)
    assert st.manager == "apt"
    assert [p.name for p in st.packages] == ["libssl3", "openssl", "base-files"]  # Sicherheit zuerst
    assert st.security_count == 2
    assert st.packages[2].current_version == "12.4+deb12u6" and st.packages[2].new_version == "12.4+deb12u7"
    assert st.reboot_required and "6.8.12-10-pve" in st.reboot_reasons[0]
    assert st.uptime_s == pytest.approx(123456.78)
    assert st.unattended is False
    d = st.as_dict()
    assert (d["count"], d["security_count"]) == (3, 2)


def test_parse_reboot_file_refresh_error_and_other_managers():
    st = up.parse_status(
        "@@pm\napt\n@@refresh\nE: Could not open lock file /var/lib/apt/lists/lock - open (13: Permission denied)\n"
        "@@list\nrc list 0\n@@reboot\nyes\nlinux-image-6.1.0-26-amd64\n@@kernel\n6.1.0-25-amd64\n@@kernels\n6.1.0-25-amd64\n@@end"
    )
    assert st.packages == [] and st.reboot_required and st.reboot_reasons == ["linux-image-6.1.0-26-amd64"]
    assert st.refresh_error and "root" in st.refresh_error

    dnf = up.parse_status(
        "@@pm\ndnf\n@@list\nkernel-core.x86_64   6.8.9-300.fc40   updates\nopenssl-libs.x86_64  1:3.2.1-2.fc40  updates\n"
        "rc list 100\n@@security\nFEDORA-2024-1a2b Important/Sec. openssl-libs-1:3.2.1-2.fc40.x86_64\n@@reboot\nno\n@@end"
    )
    assert [(p.name, p.security) for p in dnf.packages] == [("openssl-libs", True), ("kernel-core", False)]

    apk = up.parse_status("@@pm\napk\n@@list\nbusybox-1.36.1-r15 < 1.36.1-r16\nrc list 0\n@@reboot\nno\n@@end")
    assert (apk.packages[0].name, apk.packages[0].current_version, apk.packages[0].new_version) == ("busybox", "1.36.1-r15", "1.36.1-r16")

    none = up.parse_status("@@pm\nnone\n@@end")
    assert none.manager is None and "Paketmanager" in none.error
    assert none.unsupported is True and none.as_dict()["unsupported"] is True
    assert up.parse_status("@@pm\napt\n@@end").as_dict()["unsupported"] is False


def test_upgrade_commands_are_safe_and_security_only_names_packages():
    sec = up.upgrade_command("apt", "security", ["openssl", "libssl3", "evil; rm -rf /"])
    assert "install --only-upgrade openssl libssl3" in sec and "evil" not in sec
    full = up.upgrade_command("apt", "all")
    assert "upgrade --with-new-pkgs" in full and "--force-confold" in full
    for cmd in (sec, full, up.upgrade_command("apt", "cleanup"), up.upgrade_command("dnf", "security"), up.REBOOT_COMMAND,
                up.status_command(refresh=True)):
        assert match_deny_patterns(cmd) is None, cmd
    with pytest.raises(ValueError):
        up.upgrade_command("apt", "security", [])


def test_package_names_ending_in_a_minus_are_dropped():
    sec = up.upgrade_command("apt", "security", ["openssl", "ca-certificates-", "libc6-"])
    assert "install --only-upgrade openssl" in sec and "certificates" not in sec and "libc6" not in sec
    with pytest.raises(ValueError):
        up.upgrade_command("apt", "security", ["ca-certificates-"])


# --- "Alle Updates" als dist-upgrade (Einstellung, Standard aus) --------------


def test_dist_upgrade_command_is_opt_in_and_only_for_apt_all():
    plain = up.upgrade_command("apt", "all")
    assert plain == up.upgrade_command("apt", "all", dist_upgrade=False)
    assert "dist-upgrade" not in plain and "upgrade --with-new-pkgs" in plain

    dist = up.upgrade_command("apt", "all", dist_upgrade=True)
    assert "command -v pveversion" in dist
    assert f"apt-get {up._APT_OPTS} dist-upgrade" in dist  # gleiche Optionen wie bisher
    # Auf Nicht-Proxmox-Servern bleibt es beim bisherigen Befehl, davor derselbe Start und danach derselbe Schluss.
    assert f"else apt-get {up._APT_OPTS} upgrade --with-new-pkgs; fi" in dist
    assert dist.startswith("export DEBIAN_FRONTEND=noninteractive; apt-get update -q && ")
    assert dist.endswith(plain[plain.index("; R=$?"):])
    assert match_deny_patterns(dist) is None
    # Alles andere ignoriert die Angabe: kein dist-upgrade fuer Sicherheit, Aufraeumen, dnf, apk.
    for manager, mode, pkgs in (("apt", "security", ["openssl"]), ("apt", "cleanup", None), ("dnf", "all", None), ("apk", "all", None)):
        assert up.upgrade_command(manager, mode, pkgs, dist_upgrade=True) == up.upgrade_command(manager, mode, pkgs)


def test_wants_dist_upgrade_needs_the_setting_apt_and_all():
    on, off = {"proxmox_dist_upgrade": True}, {"proxmox_dist_upgrade": False}
    assert up.wants_dist_upgrade(on, "apt", "all") is True
    for settings in ({}, off, {"proxmox_dist_upgrade": None}):
        assert up.wants_dist_upgrade(settings, "apt", "all") is False
    assert up.wants_dist_upgrade(on, "apt", "security") is False
    assert up.wants_dist_upgrade(on, "apt", "cleanup") is False
    assert up.wants_dist_upgrade(on, "dnf", "all") is False


def _apt_stubs(tmp_path: Path, *, pve: bool, apt_rc: int = 0) -> tuple[Path, Path]:
    """apt-get-Attrappe (schreibt ihre Argumente mit) und optional `pveversion`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "apt.log"
    (bin_dir / "apt-get").write_text(f"#!/bin/sh\necho \"apt-get $*\" >> '{log}'\ncase \"$*\" in *upgrade*) exit {apt_rc};; esac\n")
    (bin_dir / "apt-get").chmod(0o755)
    if pve:
        (bin_dir / "pveversion").write_text("#!/bin/sh\necho pve-manager/9.0.3/abc (running kernel: 6.14.8-2-pve)\n")
        (bin_dir / "pveversion").chmod(0o755)
    return bin_dir, log


def _run_upgrade(bin_dir: Path, command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, timeout=30, check=False,
                          env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(bin_dir)})


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize(("pve", "expected"), [(True, "dist-upgrade"), (False, "upgrade --with-new-pkgs")])
def test_dist_upgrade_runs_only_on_proxmox_in_a_real_shell(tmp_path, pve, expected):
    bin_dir, log = _apt_stubs(tmp_path, pve=pve)
    if not pve and shutil.which("pveversion", path=f"{bin_dir}:/usr/bin:/bin"):
        pytest.skip("dieser Rechner ist selbst ein Proxmox-Server")
    out = _run_upgrade(bin_dir, up.upgrade_command("apt", "all", dist_upgrade=True))
    calls = log.read_text().splitlines()
    assert calls[0] == "apt-get update -q"
    assert len(calls) == 2 and calls[1].endswith(expected), calls  # genau ein Upgrade-Aufruf
    assert (calls[1].endswith(" dist-upgrade")) is pve
    assert out.returncode == 0 and up.UPGRADE_DONE in out.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_without_the_setting_proxmox_still_gets_plain_upgrade(tmp_path):
    bin_dir, log = _apt_stubs(tmp_path, pve=True)
    _run_upgrade(bin_dir, up.upgrade_command("apt", "all"))
    assert log.read_text().splitlines()[1].endswith("upgrade --with-new-pkgs")
    assert "dist-upgrade" not in log.read_text()


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_a_failing_dist_upgrade_keeps_its_exit_code(tmp_path):
    """Der Rueckgabecode kommt aus dem if-Zweig durch (`R=$?` steht hinter `fi`)."""
    bin_dir, _log = _apt_stubs(tmp_path, pve=True, apt_rc=100)
    out = _run_upgrade(bin_dir, up.upgrade_command("apt", "all", dist_upgrade=True))
    assert out.returncode == 100 and up.UPGRADE_DONE in out.stdout


# apt haelt Pakete zurueck, deren Update andere Pakete ersetzen/entfernen muesste.
APT_KEPT_BACK = """Reading package lists...
Building dependency tree...
Calculating upgrade...
The following packages have been kept back:
  proxmox-ve pve-manager
The following packages will be upgraded:
  base-files openssl
2 upgraded, 0 newly installed, 0 to remove and 2 not upgraded.
@@upgrade-done
"""


def test_kept_back_packages_are_named_in_the_summary():
    res = up.parse_upgrade_output(APT_KEPT_BACK, 0)
    assert res.ok and res.kept_back == ["proxmox-ve", "pve-manager"]
    assert res.summary == "2 Paket(e) aktualisiert – 2 zurückgehalten (proxmox-ve, pve-manager)"
    # Deutsche Ausgabe, Namen ueber mehrere Zeilen, Reboot-Hinweis am Ende
    de = up.parse_upgrade_output(
        "Die folgenden Pakete wurden zurückgehalten:\n  pve-manager\n  libpve-common-perl\n"
        "Die folgenden Pakete werden aktualisiert:\n  openssl\n1 aktualisiert, 0 neu installiert, 0 zu entfernen und 2 nicht aktualisiert.\n"
        "@@upgrade-done\n@@reboot-required\n", 0)
    assert de.kept_back == ["pve-manager", "libpve-common-perl"]
    assert de.summary == "1 Paket(e) aktualisiert – 2 zurückgehalten (pve-manager, libpve-common-perl) – Neustart nötig"
    # Die vom Abfrage-Befehl gezogene Zeile (Abschnitt steht nicht mehr im Ende des Protokolls)
    marker = up.parse_upgrade_output("@@kept-back: pve-manager proxmox-ve\n12 upgraded, 0 newly installed, 0 to remove and 2 not upgraded.\n", 0)
    assert marker.kept_back == ["pve-manager", "proxmox-ve"] and "2 zurückgehalten" in marker.summary
    # Nichts zurueckgehalten: Zusammenfassung wie bisher. "N not upgraded" allein zaehlt nicht
    # (bei "install --only-upgrade" sind das alle uebrigen offenen Updates).
    plain = up.parse_upgrade_output("1 upgraded, 0 newly installed, 0 to remove and 14 not upgraded.\n", 0)
    assert plain.kept_back == [] and plain.summary == "1 Paket(e) aktualisiert"
    # Lange Listen werden gekuerzt, Doppelte (Abschnitt + Zeile) zaehlen einmal
    many = " ".join(f"pkg{i}" for i in range(8))
    long = up.parse_upgrade_output(f"@@kept-back: {many}\nThe following packages have been kept back:\n  {many}\n", 0)
    assert len(long.kept_back) == 8
    assert long.summary.endswith("8 zurückgehalten (pkg0, pkg1, pkg2, pkg3, pkg4 und 3 weitere)")
    # Bei einem Fehler zaehlt nur der Fehler
    bad = up.parse_upgrade_output(APT_KEPT_BACK + "E: Sub-process /usr/bin/dpkg returned an error code (1)\n", 100)
    assert not bad.ok and bad.kept_back == [] and bad.summary.startswith("E: Sub-process")


# Ausgabe eines Nutzers (Raspberry Pi OS), Rechnername weggelassen.
USER_KEPT_BACK = """NOTE: This is only a simulation!
      apt-get needs root privileges for real execution.
      Keep also in mind that locking is deactivated,
      so don't depend on the relevance to the real current situation!
Reading package lists... Done
Building dependency tree... Done
Reading state information... Done
Calculating upgrade... Done
The following packages have been kept back:
  libcamera-ipa librpicam-app1 rpicam-apps-core
0 upgraded, 0 newly installed, 0 to remove and 3 not upgraded.
"""

# Derselbe Stand in der Form der Prüfung: apt würde keins der drei einspielen, gesperrt ist keins.
KEPT_ONLY_STATUS = """@@pm
apt
@@list
libcamera-ipa/stable 0.5.2+rpt20250903-1 arm64 [upgradable from: 0.5.1+rpt20250722-1]
librpicam-app1/stable 1.9.1-1 arm64 [upgradable from: 1.9.0-1]
rpicam-apps-core/stable 1.9.1-1 arm64 [upgradable from: 1.9.0-1]
rc list 0
@@phasing
rc inst 0
rc all 0
@@held
@@security
@@reboot
no
@@kernel
6.12.47+rpt-rpi-v8
@@kernels
6.12.47+rpt-rpi-v8
@@uptime
86400
@@unattended
no
@@end
"""


def test_the_users_kept_back_packages_are_named_in_the_summary():
    res = up.parse_upgrade_output(USER_KEPT_BACK, 0)
    assert res.kept_back == ["libcamera-ipa", "librpicam-app1", "rpicam-apps-core"]
    assert res.summary == "0 Paket(e) aktualisiert – 3 zurückgehalten (libcamera-ipa, librpicam-app1, rpicam-apps-core)"


def test_a_state_with_only_kept_back_updates_has_nothing_to_install():
    st = up.parse_status(KEPT_ONLY_STATUS).as_dict()
    assert (st["count"], st["installable_count"], st["kept_back_count"], st["held_count"]) == (3, 0, 3, 0)
    assert up.runnable(st, "all") == 0
    assert up.runnable(st, "all", full_upgrade=True) == 3


def test_report_says_how_many_updates_are_held_back():
    from nodvard_deck_ext_shield.patching import build_update_report

    pi = SimpleNamespace(name="pi", display_name="Pi")
    st = up.parse_status(KEPT_ONLY_STATUS).as_dict()
    title, body, level = build_update_report([(pi, st)])
    assert body == "- Pi: 3 Update(s), nicht einspielbar: 3 zurückgehalten"
    assert (title, level) == ("3 Update(s) offen", "info")
    pve = {**st, "pve": True}
    _t, body, _l = build_update_report([(pi, pve)], settings={"proxmox_dist_upgrade": True})
    assert body == "- Pi: 3 Update(s)"  # „Alle einspielen“ nimmt sie dort mit dist-upgrade mit

    mixed = KEPT_ONLY_STATUS.replace("rc all 0\n", "rc all 0\nall libcamera-ipa\n").replace("@@held\n", "@@held\nrpicam-apps-core\n")
    _t, body, _l = build_update_report([(pi, up.parse_status(mixed).as_dict())])
    assert body == "- Pi: 3 Update(s), nicht einspielbar: 1 durch Phasing verzögert, 1 zurückgehalten, 1 gesperrt"


def test_proposals_skip_a_server_whose_updates_are_all_held_back():
    from nodvard_deck_ext_shield.defender_api import _nothing_to_do

    st = up.parse_status(KEPT_ONLY_STATUS).as_dict()
    reason = _nothing_to_do({"status": st, "full_upgrade": False}, "all")
    assert reason == ("Die offenen Updates lassen sich hier gerade nicht einspielen (3 zurückgehalten). "
                      "Was zu tun ist, steht beim Server in der Update-Zentrale.")
    assert _nothing_to_do({"status": st, "full_upgrade": True}, "all") is None  # dist-upgrade auf Proxmox nimmt sie mit
    assert _nothing_to_do({"status": {"manager": "apt", "count": 3, "security_count": 0}}, "all") is None  # älterer Stand
    unknown = {"manager": "apt", "count": 1, "security_count": 1, "installable_count": 1, "phasing": "unavailable"}
    assert _nothing_to_do({"status": unknown}, "security") == up.SECURITY_UNKNOWN_MESSAGE
    assert _nothing_to_do({"status": unknown}, "all") is None


@pytest.mark.asyncio
async def test_a_security_run_never_hands_over_kept_back_or_held_packages():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, save_baseline

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = UpdateCenter(ctx, Defender(ctx))
    packages = [
        {"name": "openssl", "security": True},
        {"name": "libcamera-ipa", "security": True, "kept_back": True},
        {"name": "openssh-server", "security": True, "held": True},
        {"name": "libc6", "security": True, "phased": True},
    ]
    await save_baseline(ctx, "h1", "updates", {"manager": "apt", "count": 4, "security_count": 4, "installable_count": 1,
                                               "packages": packages})
    assert await center.plan(ctx._host, "security") == ("apt", ["openssl"])

    await save_baseline(ctx, "h1", "updates", {"manager": "apt", "count": 3, "security_count": 3, "installable_count": 0,
                                               "packages": packages[1:]})
    with pytest.raises(ValueError, match=r"\(1 durch Phasing verzögert, 1 zurückgehalten, 1 gesperrt\)"):
        await center.plan(ctx._host, "security")

    unknown = {"manager": "apt", "count": 1, "security_count": 1, "installable_count": 1, "phasing": "unavailable",
               "packages": packages[:1]}
    await save_baseline(ctx, "h1", "updates", unknown)
    with pytest.raises(ValueError, match="Probe-Installation nicht durchrechnen"):
        await center.plan(ctx._host, "security")
    assert await center.plan(ctx._host, "all") == ("apt", [])  # upgrade entfernt nie etwas, das geht weiter
    await engine.dispose()


@pytest.mark.asyncio
async def test_the_automatic_run_leaves_a_server_with_only_kept_back_updates_alone():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "all", "auto_updates_host_tag": "auto-update"})
    ok_run = ctx._run

    async def kept_only(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "@@pm" in command:
            ctx.commands.append(command)
            return SimpleNamespace(exit_code=0, stdout=KEPT_ONLY_STATUS, stderr="", duration_ms=5)
        return await ok_run(host, command, timeout_s)

    ctx.exec = ReadingExec(ext_id="shield", run=kept_only)
    await _run_job_handler(UpdateCenter(ctx, Defender(ctx)).auto_update)
    assert not any("@@launch" in c for c in ctx.commands)
    assert "Raspberry Pi: 3 zurückgehalten, nichts eingespielt" in ctx.notes[-1].body

    phased_only = KEPT_ONLY_STATUS.replace("rc all 0\n", "rc all 0\nall libcamera-ipa\nall librpicam-app1\nall rpicam-apps-core\n")

    async def phased(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "@@pm" in command:
            return SimpleNamespace(exit_code=0, stdout=phased_only, stderr="", duration_ms=5)
        return await ok_run(host, command, timeout_s)

    ctx.exec = ReadingExec(ext_id="shield", run=phased)
    await _run_job_handler(UpdateCenter(ctx, Defender(ctx)).auto_update)
    assert "Raspberry Pi: 3 durch Phasing verzögert, nichts eingespielt" in ctx.notes[-1].body

    security_unknown = (KEPT_ONLY_STATUS.replace("rc all 0", "rc all 100")
                        .replace("libcamera-ipa/stable", "libcamera-ipa/stable-security"))

    async def unknown(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "@@pm" in command:
            return SimpleNamespace(exit_code=0, stdout=security_unknown, stderr="", duration_ms=5)
        ctx.commands.append(command)
        return await ok_run(host, command, timeout_s)

    ctx._settings_value = {**ctx._settings_value, "auto_updates_mode": "security"}
    ctx.commands.clear()
    ctx.exec = ReadingExec(ext_id="shield", run=unknown)
    await _run_job_handler(UpdateCenter(ctx, Defender(ctx)).auto_update)
    assert not any("@@launch" in c for c in ctx.commands)
    assert "Raspberry Pi: nichts eingespielt, apt konnte die Probe-Installation nicht durchrechnen" in ctx.notes[-1].body
    await engine.dispose()


@pytest.mark.asyncio
async def test_an_older_state_is_checked_again_before_a_security_plan():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, save_baseline

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = UpdateCenter(ctx, Defender(ctx))
    older = {"manager": "apt", "count": 1, "security_count": 1, "packages": [{"name": "openssl", "security": True}]}
    await save_baseline(ctx, "h1", "updates", older)
    assert await center.plan(ctx._host, "security") == ("apt", ["libssl3", "openssl"])
    assert any("@@pm" in c for c in ctx.commands)  # erst neu geprüft
    await engine.dispose()


@pytest.mark.asyncio
async def test_before_a_security_run_the_server_is_checked_again():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, save_baseline

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = UpdateCenter(ctx, Defender(ctx))
    stale = {"manager": "apt", "count": 3, "security_count": 0, "installable_count": 3, "packages": [
        {"name": n, "security": False} for n in ("libcamera-ipa", "librpicam-app1", "rpicam-apps-core")]}
    await save_baseline(ctx, "h1", "updates", stale)

    async def now_kept_back(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        ctx.commands.append(command)
        return SimpleNamespace(exit_code=0, stdout=KEPT_ONLY_STATUS, stderr="", duration_ms=5)

    ctx.exec = ReadingExec(ext_id="shield", run=now_kept_back)
    assert await center.blocked_packages(ctx._host) == dict.fromkeys(
        ("libcamera-ipa", "librpicam-app1", "rpicam-apps-core"), "zurückgehalten")
    assert ctx.commands == [up.status_command(refresh=True)]  # Paketlisten frisch, wie beim Lauf selbst

    phased_only = KEPT_ONLY_STATUS.replace("rc all 0\n", "rc all 0\nall libcamera-ipa\n")

    async def now_phased(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        return SimpleNamespace(exit_code=0, stdout=phased_only, stderr="", duration_ms=5)

    ctx.exec = ReadingExec(ext_id="shield", run=now_phased)
    assert (await center.blocked_packages(ctx._host))["libcamera-ipa"] == "durch Phasing verzögert"

    async def runs_fail(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        return SimpleNamespace(exit_code=0, stdout=KEPT_ONLY_STATUS.replace("rc all 0", "rc all 100"), stderr="", duration_ms=5)

    ctx.exec = ReadingExec(ext_id="shield", run=runs_fail)
    with pytest.raises(ValueError, match="Probe-Installation"):
        await center.blocked_packages(ctx._host)

    center._busy["h1"] = "all"
    ctx.commands.clear()
    with pytest.raises(ValueError, match="läuft schon ein Update-Lauf"):
        await center.blocked_packages(ctx._host)
    assert ctx.commands == []  # kein apt-get update mitten in einen laufenden Lauf
    center._busy.clear()

    async def unreachable(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        raise OSError("Verbindung abgelehnt")

    ctx.exec = ReadingExec(ext_id="shield", run=unreachable)
    with pytest.raises(ValueError, match="Update-Suche ist fehlgeschlagen") as fehler:
        await center.blocked_packages(ctx._host)
    assert "Verbindung abgelehnt" not in str(fehler.value)  # Fehlertext des Servers bleibt draußen
    await engine.dispose()


@pytest.mark.asyncio
async def test_on_proxmox_with_dist_upgrade_held_back_updates_count_as_installable():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.defender_api import _nothing_to_do
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"proxmox_dist_upgrade": True})
    status = {"text": KEPT_ONLY_STATUS.replace("@@security", "@@pve\nyes\n@@security")}

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        return SimpleNamespace(exit_code=0, stdout=status["text"], stderr="", duration_ms=5)

    ctx.exec = ReadingExec(ext_id="shield", run=run)
    center = UpdateCenter(ctx, Defender(ctx))
    await center.check_host(ctx._host)
    o = await center.overview(show_output=True)
    assert o["hosts"][0]["full_upgrade"] is True
    assert (o["summary"]["packages"], o["summary"]["installable"]) == (3, 3)
    assert o["summary"]["not_installable"] == {"phased": 0, "kept_back": 0, "held": 0, "unknown": 0}
    assert _nothing_to_do(o["hosts"][0], "all") is None

    status["text"] = KEPT_ONLY_STATUS  # derselbe Kernel, aber ohne pveversion (etwa ein Backup Server): kein dist-upgrade
    await center.check_host(ctx._host)
    o = await center.overview(show_output=True)
    assert o["hosts"][0]["full_upgrade"] is False and o["summary"]["installable"] == 0
    assert o["summary"]["not_installable"] == {"phased": 0, "kept_back": 3, "held": 0, "unknown": 0}

    # Ohne Probeläufe: das Sicherheitsupdate ist offen, aber kein gezielter Lauf; die Kopfzahl sagt warum.
    status["text"] = KEPT_ONLY_STATUS.replace("rc all 0", "rc all 100").replace("libcamera-ipa/stable", "libcamera-ipa/stable-security")
    await center.check_host(ctx._host)
    s = (await center.overview(show_output=True))["summary"]
    assert (s["security"], s["installable_security"]) == (1, 0)
    assert s["not_installable_security"] == {"phased": 0, "kept_back": 0, "held": 0, "unknown": 1}
    assert _nothing_to_do(o["hosts"][0], "all") is not None
    await engine.dispose()


def test_kept_back_names_ignore_anything_that_is_not_a_package_name():
    out = "@@kept-back: ok-pkg $(id) ;rm libfoo:amd64\nThe following packages have been kept back:\n  a+b x/y\nfertig\n"
    assert up.parse_kept_back(out) == ["ok-pkg", "libfoo:amd64", "a+b"]


def _kernel_status(running: str, installed: list[str]) -> str:
    return "@@pm\napt\n@@list\nrc list 0\n@@reboot\nno\n@@kernel\n" + running + "\n@@kernels\n" + "\n".join(installed) + "\n@@end\n"


# Auf einem Pi 5 sind beide Kernel-Varianten installiert (rpi-2712 und
# rpi-v8); `sort -V` nannte "6.12.47+rpt-rpi-v8" als neuesten, und der Vergleich mit
# "6.12.47+rpt-rpi-2712" warf TypeError ('v8' gegen 2712) -- die Pruefung scheiterte immer.
@pytest.mark.parametrize(("running", "installed", "reboot", "latest"), [
    # Proxmox: nur die ABI-Nummer aendert sich (4 -> 10), Reihenfolge der Liste egal
    ("6.8.12-4-pve", ["6.8.12-10-pve", "6.8.12-4-pve"], True, "6.8.12-10-pve"),
    ("6.8.12-10-pve", ["6.8.12-4-pve", "6.8.12-10-pve", "6.8.12-9-pve"], False, "6.8.12-10-pve"),
    # Debian
    ("6.1.0-25-amd64", ["6.1.0-25-amd64", "6.1.0-26-amd64"], True, "6.1.0-26-amd64"),
    # Pi 4: laeuft mit rpi-v8, der 2712er-Kernel ist nur mitinstalliert
    ("6.12.47+rpt-rpi-v8", ["6.12.47+rpt-rpi-2712", "6.12.47+rpt-rpi-v8"], False, "6.12.47+rpt-rpi-v8"),
    ("6.12.34+rpt-rpi-v8", ["6.12.34+rpt-rpi-2712", "6.12.34+rpt-rpi-v8", "6.12.47+rpt-rpi-2712", "6.12.47+rpt-rpi-v8"],
     True, "6.12.47+rpt-rpi-v8"),
    # Pi 5: laeuft schon der neueste 2712er -> kein Neustart (und kein Absturz)
    ("6.12.47+rpt-rpi-2712", ["6.12.47+rpt-rpi-2712", "6.12.47+rpt-rpi-v8"], False, "6.12.47+rpt-rpi-2712"),
    ("6.12.34+rpt-rpi-2712", ["6.12.34+rpt-rpi-2712", "6.12.47+rpt-rpi-2712", "6.12.47+rpt-rpi-v8"], True, "6.12.47+rpt-rpi-2712"),
    # Kein Kernel dieser Art in /boot (z. B. im Container) -> nichts zu vergleichen
    ("6.8.12-4-pve", [], False, None),
])
def test_new_kernel_is_only_compared_within_the_same_kind(running, installed, reboot, latest):
    st = up.parse_status(_kernel_status(running, installed))
    assert (st.reboot_required, st.latest_kernel) == (reboot, latest)
    if reboot:
        assert st.reboot_reasons == [f"neuer Kernel {latest} (läuft: {running})"]


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_pi5_kernel_list_from_a_real_shell(tmp_path):
    """Der echte Befehl, nur mit /boot in einem Testordner und einem uname-Stub (Pi 5)."""
    boot = tmp_path / "boot"
    boot.mkdir()
    for k in ("6.12.47+rpt-rpi-2712", "6.12.47+rpt-rpi-v8", "6.12.34+rpt-rpi-2712"):
        (boot / f"vmlinuz-{k}").write_text("")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "uname").write_text("#!/bin/sh\necho 6.12.47+rpt-rpi-2712\n")
    (bindir / "uname").chmod(0o755)
    cmd = up.status_command(refresh=False)
    assert "/boot/vmlinuz-*" in cmd
    cmd = cmd.replace("/boot/vmlinuz-*", f"{boot}/vmlinuz-*")
    out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, timeout=60, check=False,
                         env={"PATH": f"{bindir}:/usr/bin:/bin"})
    assert out.returncode == 0, out.stderr
    st = up.parse_status(out.stdout)
    assert st.kernel == "6.12.47+rpt-rpi-2712" and st.latest_kernel == "6.12.47+rpt-rpi-2712"
    assert not any("Kernel" in r for r in st.reboot_reasons)


def test_version_key_never_compares_numbers_with_text():
    for a, b in [("6.12.47+rpt-rpi-v8", "6.12.47+rpt-rpi-2712"), ("6.8.12-4-pve", "6.8.12-pve"), ("6.1.0-rc1", "6.1.0-1")]:
        assert isinstance(up._version_key(a) > up._version_key(b), bool)
    assert up._version_key("6.8.12-10-pve") > up._version_key("6.8.12-4-pve")


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell (Git-Bash-sh scheitert an Windows-Pfaden)")
def test_status_command_runs_in_a_real_shell():
    out = subprocess.run(["sh", "-c", up.status_command(refresh=False)], capture_output=True, text=True, timeout=60)
    st = up.parse_status(out.stdout)
    assert out.returncode == 0
    assert "@@end" in out.stdout and st.kernel  # uname -r gibt es ueberall


def test_parse_upgrade_output():
    ok = up.parse_upgrade_output("...\n12 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.\n@@upgrade-done\n@@reboot-required\n", 0)
    assert (ok.ok, ok.upgraded, ok.reboot_required) == (True, 13, True)
    assert ok.summary == "13 Paket(e) aktualisiert – Neustart nötig"
    bad = up.parse_upgrade_output("E: dpkg was interrupted, you must manually run 'dpkg --configure -a'\n@@upgrade-done\n", 100)
    assert not bad.ok and bad.summary.startswith("E: dpkg was interrupted")
    # Protokoll und Meldungen bekommen keine Zeile vom Server: bei Erfolg derselbe Text, bei einem Fehler ein fester.
    assert ok.public == ok.summary
    assert bad.public == "Fehlgeschlagen (Rückgabecode 100). Einzelheiten stehen in der Update-Zentrale."
    assert up.parse_upgrade_output("x", None).public == "Fehlgeschlagen. Einzelheiten stehen in der Update-Zentrale."


def test_update_report_levels():
    from nodvard_deck_ext_shield.patching import build_update_report

    h1 = SimpleNamespace(name="a", display_name="pve2")
    h2 = SimpleNamespace(name="b", display_name="Pi")
    title, body, level = build_update_report([
        (h1, {"manager": "apt", "count": 3, "security_count": 2, "reboot_required": True}),
        (h2, {"manager": "apt", "count": 0, "security_count": 0}),
    ])
    assert title == "2 Sicherheitsupdate(s) offen" and level == "warning"
    assert body == "- pve2: 3 Update(s), davon 2 Sicherheit, Neustart nötig"
    assert build_update_report([(h2, {"manager": "apt", "count": 0})])[2] == "none"
    # Ein NAS mit eigener Firmware (kein apt/dnf/apk) ist kein Fehler und kommt nicht jeden Tag als Warnung.
    nas = {"manager": None, "error": "Kein unterstützter Paketmanager (apt, dnf, apk) gefunden.", "unsupported": True}
    assert build_update_report([(h2, nas)])[2] == "none"
    title, body, level = build_update_report([(h1, {"manager": "apt", "count": 1, "security_count": 0}), (h2, nas)])
    assert (title, body, level) == ("1 Update(s) offen", "- pve2: 1 Update(s)", "info")
    # Ein echter Fehler (z. B. Zeitüberschreitung) bleibt eine Warnung.
    assert build_update_report([(h2, {"manager": None, "error": "Zeitüberschreitung"})])[2] == "warning"
    # Auch mit einem alten guten Stand (Paketmanager gesetzt) zählt eine fehlgeschlagene Prüfung als Fehler:
    # ohne Zahlen, mit dem Zeitpunkt des Stands.
    stale = {"manager": "apt", "count": 4, "security_count": 2, "error": "Verbindung abgelehnt", "checked_at": _BERLIN_0600}
    title, body, level = build_update_report([(h2, stale)], zone=ZoneInfo("Europe/Berlin"))
    assert (title, level) == ("Update-Prüfung: 1 Fehler", "warning")
    assert body == "- Pi: Prüfung fehlgeschlagen (Verbindung abgelehnt), Stand von 02.10.2026 06:00"
    title, body, _ = build_update_report([(h1, {"manager": "apt", "count": 1, "security_count": 0}), (h2, stale)], zone=ZoneInfo("Europe/Berlin"))
    assert title == "1 Update(s) offen" and body.splitlines() == ["- pve2: 1 Update(s)", "- Pi: Prüfung fehlgeschlagen (Verbindung abgelehnt), Stand von 02.10.2026 06:00"]
    assert build_update_report([(h2, {**stale, "checked_at": None})])[1] == "- Pi: Prüfung fehlgeschlagen (Verbindung abgelehnt)"
    assert build_update_report([(h2, stale)])[1].endswith("Stand von 02.10.2026 04:00 UTC")  # ohne Zone: UTC, so beschriftet


# --- Ablauf mit Fake-Kontext -------------------------------------------------------

# Antworten des Servers auf die Abfrage eines entkoppelten Laufs (detached.py).
POLL_RUNNING = "@@running\n@@tail\nUnpacking openssl ...\n"
POLL_DONE = ("@@rc=0\n@@summary\n2 upgraded, 0 newly installed, 0 to remove\n@@tail\nSetting up openssl ...\n"
             "2 upgraded, 0 newly installed, 0 to remove\n@@upgrade-done\n")
POLL_LOST = "@@lost\n@@summary\n@@tail\nSetting up docker-ce ...\n"
POLL_UNKNOWN = "@@unknown\n@@tail\n"
LAUNCH_OK = "@@launch\n@@method=systemd\n@@pid=42\n"


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    """Die Abfrage-Pausen (10 s) und die Wartezeit beim Wiederaufnehmen weglassen."""
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "POLL_INTERVAL_S", 0)
    monkeypatch.setattr(patching, "RESUME_DELAY_S", 0)
    monkeypatch.setattr(patching, "LATE_POLL_INTERVAL_S", 0)
    monkeypatch.setattr(patching, "LATE_FOLLOW_S", 0)  # Nachfrage nach der Wartezeit: einmal, dann Schluss
    return patching


class _Ctx:
    def __init__(self, sessionmaker, settings=None):
        from nodvard_sdk import Host

        self._sm = sessionmaker
        self._settings_value = settings or {}
        self.commands: list[str] = []
        self.audits: list[dict] = []
        self.notes: list = []
        self.after_upgrade = False
        # Entkoppelte Laeufe: Antwort auf den Start und die Abfragen der Reihe nach
        # (Text oder Ausnahme; die letzte Antwort bleibt stehen).
        self.launch_reply: str | Exception = LAUNCH_OK
        self.polls: list[str | Exception] = [POLL_RUNNING, POLL_DONE]
        self.timeouts: list[int] = []
        self.center = None
        self.busy_seen: list[dict] = []
        self._host = Host(id="h1", name="pi", display_name="Raspberry Pi", address="10.0.0.2", tags=["auto-update"])
        self.core_settings: dict[str, object] = {"system.timezone": "Europe/Berlin"}
        self.settings = SimpleNamespace(get=self._settings, core=self._core_setting)
        self.hosts = SimpleNamespace(list=self._list, get=self._get)
        self.exec = ReadingExec(ext_id="shield", run=self._run)
        self.db = SimpleNamespace(session=self._session)
        self.audit = SimpleNamespace(log=self._audit)
        self.notify = SimpleNamespace(send=self._notify)
        self.ws = SimpleNamespace(broadcast=self._ws)
        self.requirements: list = []
        self.ui = SimpleNamespace(register_host_requirement=self.requirements.append)

    async def _settings(self):
        return self._settings_value

    async def _core_setting(self, key):
        # Wie der Kern (`ext/context.py`, `SettingsHandle.core`): die gespeicherte Zeile `{"value": ...}`
        return {"value": self.core_settings[key]} if key in self.core_settings else None

    async def _list(self, tag=None):
        return [self._host]

    async def _get(self, host_id):
        return self._host if host_id == "h1" else None

    async def _run(self, host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        self.commands.append(command)
        self.timeouts.append(timeout_s)
        if "@@launch" in command:
            if "only-upgrade" in command:
                self.after_upgrade = True
            if isinstance(self.launch_reply, Exception):
                raise self.launch_reply
            return SimpleNamespace(exit_code=0, stdout=self.launch_reply, stderr="", duration_ms=5)
        if "@@running" in command:
            if self.center is not None:
                self.busy_seen.append(dict(self.center._busy))
            reply = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
            if isinstance(reply, Exception):
                raise reply
            if isinstance(reply, SimpleNamespace):  # fertige Antwort (z. B. Kanal verloren: -1, leer)
                return reply
            return SimpleNamespace(exit_code=0, stdout=reply, stderr="", duration_ms=5)
        if "only-upgrade" in command:
            self.after_upgrade = True
            return SimpleNamespace(exit_code=0, stdout="2 upgraded, 0 newly installed, 0 to remove\n@@upgrade-done\n", stderr="", duration_ms=5)
        if "@@pm" in command:
            text = APT_STATUS
            if self.after_upgrade:
                text = text.replace("openssl/stable-security", "#").replace("libssl3/bookworm-security", "#")
            return SimpleNamespace(exit_code=0, stdout=text, stderr="", duration_ms=5)
        return SimpleNamespace(exit_code=0, stdout="", stderr="", duration_ms=5)

    @asynccontextmanager
    async def _session(self):
        async with self._sm() as s:
            yield s
            await s.commit()

    async def _audit(self, **kw):
        self.audits.append(kw)

    async def _notify(self, n):
        self.notes.append(n)

    async def _ws(self, *a, **k):
        return None


async def _engine():
    from nodvard_deck_ext_shield.models import Base
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_check_then_security_upgrade_is_recorded_and_rechecked():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = UpdateCenter(ctx, Defender(ctx))
    host = ctx._host

    [st] = await center.check([host])
    assert (st["count"], st["security_count"]) == (3, 2)
    o = await center.overview(show_output=True)
    assert o["summary"] == {"hosts": 1, "checked": 1, "up_to_date": 0, "packages": 3, "security": 2, "installable": 3,
                            "installable_security": 2, "reboot": 1, "errors": 0,
                            "not_installable": {"phased": 0, "kept_back": 0, "held": 0, "unknown": 0},
                            "not_installable_security": {"phased": 0, "kept_back": 0, "held": 0, "unknown": 0}}

    command = await center.command_for(host, "security")
    assert "install --only-upgrade libssl3 openssl" in command
    ok, summary, _out, _rc = await center.execute(host, "security", command=command, trigger="manual")
    assert ok and summary == "2 Paket(e) aktualisiert"
    assert any("sudo -n" in c and "only-upgrade" in c for c in ctx.commands)  # laeuft als root
    # Entkoppelt gestartet (systemd-run), dann abgefragt -- nie im Kanal
    [launch] = [c for c in ctx.commands if "@@launch" in c]
    assert "systemd-run --unit=lattice-upgrade-upd_" in launch and "only-upgrade" in launch
    assert sum("@@running" in c for c in ctx.commands) == 2
    o = await center.overview(show_output=True)
    assert o["hosts"][0]["status"]["security_count"] == 0
    assert o["runs"][0]["status"] == "ok" and o["runs"][0]["mode_label"] == "Sicherheitsupdates"
    assert ctx.audits[-1]["action"] == "shield.updates_security"
    await engine.dispose()


@pytest.mark.asyncio
async def test_server_without_a_known_package_manager_is_unsupported_not_failed():
    """Ohne Proxmox/Debian: ein NAS mit eigener Firmware. Die Update-Zentrale sagt „nicht unterstützt“, zählt es
    nicht als Fehler und meldet bei den automatischen Updates nichts."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update"})

    async def nas(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        ctx.commands.append(command)
        return SimpleNamespace(exit_code=0, stdout="@@pm\nnone\n@@end\n", stderr="", duration_ms=5)

    ctx.exec = ReadingExec(ext_id="shield", run=nas)
    center = UpdateCenter(ctx, Defender(ctx))
    [st] = await center.check([ctx._host])
    assert st["unsupported"] is True and st["manager"] is None
    # "Kein Paketmanager" ist ein gültiges Ergebnis: geprüft, nicht "noch nie erfolgreich geprüft"
    assert isinstance(st["checked_at"], float) and st["attempted_at"] == st["checked_at"]
    summary = (await center.overview(show_output=True))["summary"]
    assert (summary["errors"], summary["checked"], summary["hosts"]) == (0, 0, 1)

    assert await _run_job_handler(center.auto_update) == {"hosts": 1, "failed": 0}
    assert ctx.notes == []
    await engine.dispose()


@pytest.mark.asyncio
async def test_update_search_limits_the_whole_transport_and_keeps_servers_independent(monkeypatch):
    from nodvard_sdk import Host
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    slow = Host(id="h2", name="slow", display_name="Langsam", address="10.0.0.3", tags=[])
    cancelled = asyncio.Event()

    async def transport(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if host.id == "h1":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        await asyncio.sleep(0)
        return SimpleNamespace(exit_code=0, stdout=APT_STATUS, stderr="", duration_ms=10)

    monkeypatch.setattr(patching, "CHECK_TIMEOUT", 0.03)
    ctx.exec = ReadingExec(ext_id="shield", run=transport)
    first, second = await asyncio.wait_for(UpdateCenter(ctx, Defender(ctx)).check([ctx._host, slow]), timeout=0.5)

    assert first["error_kind"] == "timeout"
    assert first["checked_at"] is None and "Update-Suche" in first["error"]
    assert second["count"] == 3 and second["error"] is None
    assert cancelled.is_set()
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_server_that_turns_out_to_have_no_known_package_manager_replaces_its_old_state():
    """Der alte Stand (apt) bleibt nur bei einem Fehlschlag stehen. "Kein Paketmanager" ist keiner:
    sonst zeigte die Karte ewig die Pakete eines Servers, auf dem es keinen Paketmanager mehr gibt."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = UpdateCenter(ctx, Defender(ctx))
    assert (await center.check_host(ctx._host))["count"] == 3

    async def nas(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        return SimpleNamespace(exit_code=0, stdout="@@pm\nnone\n@@end\n", stderr="", duration_ms=5)

    ctx.exec = ReadingExec(ext_id="shield", run=nas)
    st = await center.check_host(ctx._host)
    assert st["unsupported"] is True and st["manager"] is None and st["count"] == 0 and st["checked_at"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_overview_config_tells_the_page_about_the_dist_upgrade_option():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    for settings, want in (({}, False), ({"proxmox_dist_upgrade": True}, True), ({"proxmox_dist_upgrade": False}, False)):
        ctx = _Ctx(sm, settings)
        assert (await UpdateCenter(ctx, Defender(ctx)).overview(show_output=True))["config"]["proxmox_dist_upgrade"] is want
    await engine.dispose()


@pytest.mark.asyncio
async def test_auto_update_runs_only_on_tagged_hosts_and_reports():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update"})
    center = UpdateCenter(ctx, Defender(ctx))
    res = await _run_job_handler(center.auto_update)
    assert res == {"hosts": 1, "failed": 0}
    assert ctx.notes and "Raspberry Pi: 2 Paket(e) aktualisiert" in ctx.notes[-1].body
    assert ctx.notes[-1].payload["host_id"] == "h1"  # ein Server im Bericht: die nächtliche Meldung gehört ihm
    assert not any("shutdown" in c for c in ctx.commands)  # ohne auto_reboot kein Neustart
    assert any("systemd-run" in c and "only-upgrade" in c and "sudo -n" in c for c in ctx.commands)

    ctx2 = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_host_tag": "gibt-es-nicht"})
    assert (await UpdateCenter(ctx2, Defender(ctx2)).auto_update())["hosts"] == 0
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("dashboard", [False, True])
async def test_registered_auto_update_authorizes_only_enabled_host_commands(monkeypatch, dashboard, db_session):
    from contextvars import copy_context
    from unittest.mock import AsyncMock, Mock

    from nodvard_deck.core import gate, ssh
    from nodvard_deck.ext.context import ExecHandle, _PermissionChecker
    from nodvard_sdk.errors import ActionBlocked
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.defender_api import register_jobs
    from nodvard_deck_ext_shield.patching import AUTO_UPDATES_OFF, UpdateCenter, reboot_as_root

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_reboot": True, "auto_updates_host_tag": "auto-update"})
    if dashboard:
        ctx._host.tags.append("dashboard")
    handle = ExecHandle(_PermissionChecker("shield", ["hosts.read", "hosts.execute"]), settings=None)
    handle._connection = AsyncMock(side_effect=lambda host, **kwargs: host)
    ctx.exec = handle
    contexts = []

    async def transport(host, command, **kwargs):
        if "@@launch" in command or "shutdown" in command:
            contexts.append(copy_context())
            for host_id, ext_id, operation in (
                ("other-host", "shield", "command"), (host.id, "docker", "command"), (host.id, "shield", "sftp"),
            ):
                with pytest.raises(ActionBlocked):
                    gate.require_execution(host_id, ext_id=ext_id, operation=operation)
        reply = await ctx._run(host, command, timeout_s=kwargs["timeout_s"])
        if "docker inspect" in command:
            reply.stdout = "@@other\n"
        if "@@pm" in command:
            reply.stdout = reply.stdout.replace("@@reboot\nno", "@@reboot\nyes")
        return reply.exit_code, reply.stdout, reply.stderr

    monkeypatch.setattr(ssh, "run", transport)
    center = UpdateCenter(ctx, Defender(ctx))
    monkeypatch.setattr(center, "schedule_catch_up", Mock())
    monkeypatch.setattr(center, "_recheck_after_reboot", Mock())
    jobs = []
    ctx.scheduler = SimpleNamespace(register_job=AsyncMock(side_effect=jobs.append), validate_schedule=Mock())
    try:
        await register_jobs(ctx, center._defender, center)
        job = next(job for job in jobs if job.id == "defender-updates-auto")
        for enabled in (None, False):
            if enabled is not None:
                ctx._settings_value["auto_updates_enabled"] = enabled
            assert await _run_job_handler(job.handler) == {"hosts": 0, "failed": 0, "skipped": AUTO_UPDATES_OFF}
            assert ctx.commands == []
            with pytest.raises(ActionBlocked):
                await handle.run(ctx._host, reboot_as_root(up.REBOOT_COMMAND))

        ctx._settings_value["auto_updates_enabled"] = True
        await register_jobs(ctx, center._defender, center)
        job = next(job for job in reversed(jobs) if job.id == "defender-updates-auto")
        assert job.enabled
        assert await _run_job_handler(job.handler) == {"hosts": 1, "failed": 0}
        assert [(a["action"], a["outcome"]) for a in ctx.audits] == [
            ("shield.updates_security", "success"), ("shield.updates_reboot", "success"),
        ]
        assert len(contexts) == 2
        for context in contexts:
            with pytest.raises(ActionBlocked):
                context.run(gate.require_execution, ctx._host.id, ext_id="shield")
        ctx._settings_value["auto_updates_enabled"] = False
        commands = list(ctx.commands)
        assert await _run_job_handler(job.handler) == {"hosts": 0, "failed": 0, "skipped": AUTO_UPDATES_OFF}
        assert ctx.commands == commands
        with pytest.raises(ActionBlocked):
            await handle.run(ctx._host, reboot_as_root(up.REBOOT_COMMAND))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_auto_update_does_nothing_while_the_automation_is_off():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import AUTO_UPDATES_OFF, UpdateCenter

    engine, sm = await _engine()
    for settings in ({}, {"auto_updates_enabled": False, "auto_updates_host_tag": "auto-update", "auto_reboot": True}):
        ctx = _Ctx(sm, settings)
        res = await _run_job_handler(UpdateCenter(ctx, Defender(ctx)).auto_update)
        assert res == {"hosts": 0, "failed": 0, "skipped": AUTO_UPDATES_OFF}
        assert ctx.commands == [] and ctx.notes == []
    await engine.dispose()


@pytest.mark.asyncio
async def test_auto_update_report_over_several_servers_names_all_of_them():
    """Der nächtliche Bericht über mehrere Server trägt alle (`host_ids`); ein Wartungsfenster hält ihn nur zurück, wenn
    es für alle gilt."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter
    from nodvard_sdk import Host

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update"})
    pve2 = Host(id="h2", name="pve2", display_name="pve2", address="10.0.0.3", tags=["auto-update"])
    ctx.hosts.list = lambda tag=None: _hosts(ctx._host, pve2)
    res = await _run_job_handler(UpdateCenter(ctx, Defender(ctx)).auto_update)
    assert res["hosts"] == 2
    assert ctx.notes[-1].title.startswith("Automatische Updates: 2 Server")
    assert ctx.notes[-1].payload["host_ids"] == ["h1", "h2"] and "host_id" not in ctx.notes[-1].payload
    await engine.dispose()


@pytest.mark.asyncio
async def test_the_automatic_run_never_uses_dist_upgrade_even_when_the_setting_is_on():
    """dist-upgrade darf Pakete entfernen und gehört nur in eine freigegebene Aktion, der nächtliche Lauf ignoriert die
    Einstellung."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "all", "auto_updates_host_tag": "auto-update", "proxmox_dist_upgrade": True})
    center = UpdateCenter(ctx, Defender(ctx))
    ctx.polls = [POLL_RUNNING, POLL_DONE]
    res = await _run_job_handler(center.auto_update)
    assert res == {"hosts": 1, "failed": 0}
    [launch] = [c for c in ctx.commands if "@@launch" in c]
    assert "upgrade --with-new-pkgs" in launch and "dist-upgrade" not in launch and "pveversion" not in launch
    assert "sudo -n" in launch  # läuft wie immer als root
    await engine.dispose()


def test_briefing_mentions_updates():
    from nodvard_deck_ext_shield.defender import build_briefing

    overview = {"summary": {"score": 90, "protected": 1, "hosts": 1, "open_threats": 0, "quarantined": 0, "findings_30d": 0}, "hosts": []}
    updates = {"summary": {"checked": 1, "packages": 3, "security": 2, "reboot": 1},
               "hosts": [{"host_name": "pve2", "status": {"security_count": 2}}]}
    title, body, level = build_briefing(overview, [], updates)
    assert "Updates: 3 offen, davon 2 Sicherheit · Neustart nötig: 1 Server" in body
    assert "pve2: 2 Sicherheitsupdate(s)" in body and level == "warning"


@pytest.mark.parametrize(("line", "expected"), [
    ("E: Failed to fetch https://enterprise.proxmox.com/debian/pve/dists/bookworm/InRelease  401  Unauthorized", True),
    ("Err:5 https://ENTERPRISE.proxmox.com/debian/ceph-quincy bookworm InRelease", True),
    ("Err:5 https://enterprise.proxmox.com:443/debian/pve bookworm InRelease", True),
    # Teilstring an anderer Stelle: kein Proxmox-Enterprise-Fehler.
    ("Err:1 https://enterprise.proxmox.com.example.net/debian stable InRelease", False),
    ("Err:1 https://mirror.example.org/enterprise.proxmox.com/debian stable InRelease", False),
    ("E: enterprise.proxmox.com ist nicht erreichbar", False),
    ("Err:1 https://[::1 kaputt", False),
])
def test_proxmox_enterprise_is_recognized_by_the_host_of_the_address(line, expected):
    assert up._names_host(line, up.PROXMOX_ENTERPRISE_HOST) is expected


def test_refresh_errors_name_the_real_cause():
    base = "@@pm\napt\n@@refresh\n{}\n@@list\nrc list 0\n@@reboot\nno\n@@end"
    pve = up.parse_status(base.format(
        "E: Failed to fetch https://enterprise.proxmox.com/debian/pve/dists/bookworm/InRelease  401  Unauthorized [IP: 1.2.3.4 443]"))
    assert "Abo" in pve.refresh_error
    lookalike = up.parse_status(base.format("Err:1 https://enterprise.proxmox.com.example.net/debian stable InRelease  404"))
    assert lookalike.refresh_error.startswith("Nicht alle Paketquellen erreichbar")
    other = up.parse_status(base.format("Err:1 http://deb.example.org stable InRelease\n  Temporary failure resolving 'deb.example.org'"))
    assert other.refresh_error.startswith("Nicht alle Paketquellen erreichbar: Err:1")
    root = up.parse_status(base.format("E: Could not open lock file /var/lib/apt/lists/lock - open (13: Permission denied)"))
    assert "root-Rechte" in root.refresh_error


@pytest.mark.asyncio
async def test_runs_left_over_from_a_restart_are_marked_as_aborted_on_start():
    """Wird das Dashboard mitten in einem Scan oder Update-Lauf neu
    gestartet, kommt der Lauf nie zurueck. Beim Start werden solche Reste als
    abgebrochen markiert, statt fuer immer auf "laeuft" zu stehen."""
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield import Extension
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import ScanRecord, UpdateRunRecord
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    spawned: list[str] = []

    def _spawn(coro, name=None):
        spawned.append(name)
        if asyncio.iscoroutine(coro):
            coro.close()  # Hintergrund-Schleifen interessieren hier nicht

    ctx.spawn = _spawn
    started = datetime(2026, 9, 28, 3, 30, tzinfo=UTC)
    async with sm() as s:
        s.add_all([
            ScanRecord(id="scan_run", host_id="h1", host_name="Raspberry Pi", kind="watch", paths=["/tmp"], trigger="schedule",
                       status="running", infected=0, started_at=started),
            ScanRecord(id="scan_done", host_id="h1", host_name="Raspberry Pi", kind="quick", paths=["/tmp"], trigger="manual",
                       status="clean", infected=0, started_at=started, finished_at=started),
            UpdateRunRecord(id="upd_run", host_id="h1", host_name="Raspberry Pi", mode="security", trigger="schedule",
                            status="running", upgraded=0, started_at=started),
            # Laeuft entkoppelt auf dem Server weiter -> nicht abbrechen, wieder aufnehmen
            UpdateRunRecord(id="upd_0123456789abcdef", host_id="h1", host_name="Raspberry Pi", mode="all", trigger="manual",
                            status="running", upgraded=0, started_at=started, remote_id="upd_0123456789abcdef"),
            UpdateRunRecord(id="upd_done", host_id="h1", host_name="Raspberry Pi", mode="all", trigger="manual",
                            status="ok", upgraded=3, summary="3 Paket(e) aktualisiert", started_at=started, finished_at=started),
        ])
        await s.commit()

    ext = Extension()
    ext._defender = Defender(ctx)
    ext._updates = UpdateCenter(ctx, ext._defender)
    ext._watcher = SimpleNamespace(run_forever=lambda: asyncio.sleep(0))
    await ext.on_start(ctx)

    async with sm() as s:
        scan = await s.get(ScanRecord, "scan_run")
        run = await s.get(UpdateRunRecord, "upd_run")
        assert (scan.status, scan.error) == (
            "error", SCAN_ABORTED_BY_RESTART,
        )
        assert scan.finished_at is not None
        assert (run.status, run.summary) == ("error", ABORTED_BY_RESTART)
        assert run.finished_at is not None
        # Abgeschlossene Laeufe bleiben unberuehrt.
        done_scan = await s.get(ScanRecord, "scan_done")
        done_run = await s.get(UpdateRunRecord, "upd_done")
        assert (done_scan.status, done_scan.error) == ("clean", None)
        assert (done_run.status, done_run.summary) == ("ok", "3 Paket(e) aktualisiert")
        remote = await s.get(UpdateRunRecord, "upd_0123456789abcdef")
        assert (remote.status, remote.summary) == ("running", None)
    assert "shield-docker-watcher" in spawned and "shield-update-resume" in spawned
    # on_start meldet die Gruppe "docker" fuer die Container-Wache mit dem eingestellten Tag.
    assert [(r.id, r.unix_group, r.tags) for r in ctx.requirements] == [("docker-group", "docker", ["docker"])]
    await engine.dispose()


# --- Nach "Neu starten" nicht weiter "Neustart noetig" zeigen -----------------

REBOOTED_STATUS = APT_STATUS.replace("@@kernel\n6.8.12-4-pve", "@@kernel\n6.8.12-10-pve").replace("123456.78", "42.0")


class _RebootCtx(_Ctx):
    """Wie `_Ctx`, aber nach dem Neustart-Befehl meldet der Server den neuen Kernel und
    eine kurze Laufzeit -- sobald `back_online` gesetzt ist."""

    def __init__(self, sessionmaker, settings=None):
        super().__init__(sessionmaker, settings)
        self.rebooted = False
        self.back_online = asyncio.Event()
        self.back_online.set()

    async def _run(self, host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "shutdown -r" in command:
            self.commands.append(command)
            self.rebooted = True
            return SimpleNamespace(exit_code=0, stdout="Shutdown scheduled", stderr="", duration_ms=5)
        if "@@pm" in command and self.rebooted:
            self.commands.append(command)
            await self.back_online.wait()
            return SimpleNamespace(exit_code=0, stdout=REBOOTED_STATUS, stderr="", duration_ms=5)
        return await super()._run(host, command, timeout_s, terminal_controls=terminal_controls)


@pytest.mark.asyncio
async def test_a_check_before_the_server_went_down_keeps_the_reboot_note():
    import time

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import (
        REBOOT_PENDING,
        UpdateCenter,
        load_baseline,
        save_baseline,
    )

    engine, sm = await _engine()
    ctx = _RebootCtx(sm)
    center = UpdateCenter(ctx, Defender(ctx))
    host = ctx._host
    [st] = await center.check([host])
    assert st["reboot_required"] and (await center.overview(show_output=True))["summary"]["reboot"] == 1

    # Neustart ausgeloest (shutdown -r +1), der Server laeuft aber noch -- eine Pruefung
    # in dieser Minute sieht noch den alten Kernel und eine lange Laufzeit.
    since = time.time() - 300
    await save_baseline(ctx, "h1", "updates", {**st, "reboot_pending_since": since})
    [st] = await center.check([host], refresh=False)
    assert st["reboot_required"] and st["reboot_pending_since"] == since
    o = await center.overview(show_output=True)
    assert o["summary"]["reboot"] == 0  # nicht mehr als "Neustart noetig" gezaehlt
    assert o["hosts"][0]["status"]["reboot_pending_since"] == since

    # Der alte Merker enthält keine Bestätigung und bleibt selbst bei kurzer Laufzeit erhalten.
    await center.forget_status(host, recheck=False)
    [row] = (await center.overview(show_output=True))["hosts"]
    assert row["status"] is None and row["reboot_pending_since"] == since
    ctx.rebooted = True
    [st] = await center.check([host], refresh=False)
    assert not st["reboot_required"] and st["reboot_pending_since"] == since

    ctx.rebooted = False
    await save_baseline(ctx, "h1", REBOOT_PENDING, {"since": time.time() - 3 * 3600})
    [st] = await center.check([host], refresh=False)
    assert st["reboot_required"] and "reboot_pending_since" not in st
    assert (await center.overview(show_output=True))["summary"]["reboot"] == 1
    assert await load_baseline(ctx, "h1", "updates") == st
    await engine.dispose()


@pytest.mark.asyncio
async def test_reboot_is_rechecked_once_the_server_is_back(monkeypatch):
    from datetime import timedelta

    from nodvard_deck_ext_shield import defender, patching
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, load_baseline

    now = defender._now()
    monkeypatch.setattr(defender, "_now", lambda: now)
    monkeypatch.setattr(patching, "RECHECK_AFTER_REBOOT_S", 0)
    engine, sm = await _engine()
    ctx = _RebootCtx(sm)
    center = UpdateCenter(ctx, Defender(ctx))
    host = ctx._host
    await center.check([host])

    ctx.back_online.clear()  # der Server ist nach dem Neustart erst einmal weg
    ok, summary, _out, _rc = await center.execute(host, "reboot", command=up.REBOOT_COMMAND, trigger="manual")
    assert ok and summary == "Neustart in einer Minute."
    st = await load_baseline(ctx, "h1", "updates")
    assert st["reboot_required"] and "reboot_pending_since" not in st
    assert (await center.overview(show_output=True))["hosts"][0]["status"]["reboot_pending_since"]
    assert (await center.overview(show_output=True))["summary"]["reboot"] == 0

    now += timedelta(minutes=4)
    ctx.back_online.set()
    await asyncio.wait_for(asyncio.gather(*list(center._rechecks)), timeout=10)
    st = await load_baseline(ctx, "h1", "updates")
    assert not st["reboot_required"] and "reboot_pending_since" not in st and st["kernel"] == "6.8.12-10-pve"
    assert not center._rechecks  # erledigte Nachpruefungen werden nicht aufgehoben
    await engine.dispose()


@pytest.mark.asyncio
async def test_daily_check_skips_a_server_that_is_being_checked_but_still_reports_it():
    """Laeuft um 06:00 noch eine Pruefung fuer einen Server, ueberspringt
    check() ihn -- der Tagesjob paarte danach Server und Ergebnisse mit strict=True und
    brach mit ValueError ab (keine Meldung an diesem Tag)."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, save_baseline
    from nodvard_sdk import Host

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    pve2 = Host(id="h2", name="pve2", display_name="pve2", address="10.0.0.3")
    ctx.hosts.list = lambda tag=None: _hosts(ctx._host, pve2)
    await save_baseline(ctx, "h2", "updates", {"manager": "apt", "count": 1, "security_count": 0, "reboot_required": True})
    center = UpdateCenter(ctx, Defender(ctx))
    center._checking.add("h2")  # z. B. eine manuelle "Pruefen"-Anfrage laeuft noch

    res = await center.scheduled_check()
    assert res["title"] == "2 Sicherheitsupdate(s) offen"
    assert ctx.notes[-1].payload["notification_type"] == "shield.security_updates"
    body = ctx.notes[-1].body
    assert "- Raspberry Pi: 3 Update(s), davon 2 Sicherheit, Neustart nötig" in body
    assert "- pve2 (gespeicherter Stand, in diesem Lauf nicht geprüft): 1 Update(s), Neustart nötig" in body
    assert sum("@@pm" in c for c in ctx.commands) == 1  # pve2 wurde nicht doppelt geprueft
    assert ctx.notes[-1].payload["host_ids"] == ["h1", "h2"]  # Sammelbericht: still nur, wenn beide im Fenster liegen
    assert "host_id" not in ctx.notes[-1].payload
    await engine.dispose()


@pytest.mark.asyncio
async def test_scheduled_check_report_of_a_single_server_belongs_to_that_host():
    """Genau ein Server im Tagesbericht -> die Meldung traegt seine
    Host-ID, damit ein Wartungsfenster sie stumm schalten kann."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    await UpdateCenter(ctx, Defender(ctx)).scheduled_check()
    assert ctx.notes[-1].payload["host_id"] == "h1"
    assert ctx.notes[-1].payload["path"].endswith("?tab=updates")
    await engine.dispose()


@pytest.mark.asyncio
async def test_daily_report_keeps_naming_a_server_that_is_down_after_one_good_check(monkeypatch):
    """Nach einer guten Pruefung blieb der Stand samt Paketmanager erhalten, der Tagesbericht zaehlte
    einen Server nur ohne Paketmanager als fehlgeschlagen: ein dauerhaft nicht erreichbarer Server
    stand nie mehr als Fehler da, sondern mit alten Zahlen oder als "Alle Server aktuell"."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter
    from nodvard_sdk import Severity
    from nodvard_sdk.errors import NodvardError

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = UpdateCenter(ctx, Defender(ctx))
    clock = _pin_clock(monkeypatch, _berlin(6, day=1))
    await center.check_host(ctx._host)  # ein guter Lauf: 3 Updates, davon 2 Sicherheit

    async def down(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        raise ConnectionError("Server nicht erreichbar")

    ctx.exec = ReadingExec(ext_id="shield", run=down)
    for day in (2, 3, 4):  # drei Tage in Folge nicht erreichbar
        clock["t"] = _berlin(6, day=day)
        with pytest.raises(NodvardError, match="Raspberry Pi: .*Server nicht erreichbar"):
            await center.scheduled_check()
        note = ctx.notes[-1]
        assert note.title == "Update-Prüfung: 1 Fehler"
        assert note.payload["notification_type"] == "shield.update_check_failed"
        assert note.severity == Severity.WARNING
        assert note.body.startswith("- Raspberry Pi: Prüfung fehlgeschlagen (")
        assert "Server nicht erreichbar" in note.body
        assert note.body.endswith("), Stand von 01.10.2026 06:00")  # Zeit der letzten guten Pruefung, in der Zone des Dashboards
        assert "Sicherheit" not in note.body  # die alten Zahlen zaehlen nicht mit
    await engine.dispose()


async def _hosts(*hosts):
    return list(hosts)


# --- Tagespruefung: Erfolg und Versuch trennen, ausgebliebene Server nachholen --------------


@pytest.mark.asyncio
async def test_a_failed_check_keeps_the_time_of_the_last_success_and_names_the_attempt(monkeypatch):
    """Frueher stand nach einem Fehlschlag "gerade geprueft" neben altem Stand: `checked_at` wurde bei
    jedem Versuch ueberschrieben. Jetzt bleibt es der Zeitpunkt der letzten erfolgreichen Pruefung."""
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = UpdateCenter(ctx, Defender(ctx))
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr("nodvard_deck_ext_shield.defender._now", lambda: datetime.fromtimestamp(clock["t"], UTC))

    good = await center.check_host(ctx._host)
    assert (good["checked_at"], good["attempted_at"], good["error"]) == (1_000_000.0, 1_000_000.0, None)

    ok_run = ctx._run

    async def down(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        raise ConnectionError("Server nicht erreichbar")

    ctx.exec = ReadingExec(ext_id="shield", run=down)
    clock["t"] += 3 * 3600
    failed = await center.check_host(ctx._host)
    assert "Server nicht erreichbar" in failed["error"]
    assert failed["checked_at"] == 1_000_000.0 and failed["attempted_at"] == 1_000_000.0 + 3 * 3600
    assert failed["count"] == 3  # der letzte gute Stand bleibt sichtbar

    # Auch ein zweiter Fehlschlag in Folge verliert den guten Stand nicht
    clock["t"] += 3600
    again = await center.check_host(ctx._host)
    assert again["checked_at"] == 1_000_000.0 and again["attempted_at"] == 1_000_000.0 + 4 * 3600 and again["count"] == 3

    ctx.exec = ReadingExec(ext_id="shield", run=ok_run)
    clock["t"] += 3600
    back = await center.check_host(ctx._host)
    assert back["error"] is None and back["checked_at"] == back["attempted_at"] == 1_000_000.0 + 5 * 3600
    # Der Versuch liegt nach dem zuletzt faelligen Zeitpunkt: nichts ausgeblieben
    assert patching.check_overdue(back, back["attempted_at"] - 60) is False
    assert patching.check_overdue(back, back["attempted_at"] + 60) is True
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_server_that_never_got_a_good_check_has_no_success_time():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm)

    async def down(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        raise ConnectionError("keine Verbindung")

    ctx.exec = ReadingExec(ext_id="shield", run=down)
    st = await UpdateCenter(ctx, Defender(ctx)).check_host(ctx._host)
    assert st["checked_at"] is None and st["attempted_at"] and st["error"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_an_older_state_without_the_phasing_check_gets_it_with_the_next_check():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, save_baseline

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    older = up.parse_status(APT_STATUS).as_dict()
    del older["phased_count"], older["phasing"]
    for pkg in older["packages"]:
        del pkg["phased"]
    await save_baseline(ctx, "h1", "updates", {**older, "checked_at": 1.0, "attempted_at": 1.0})
    center = UpdateCenter(ctx, Defender(ctx))
    shown = (await center.overview(show_output=True))["hosts"][0]["status"]
    assert "phasing" not in shown and "phased_count" not in shown

    recording = (Path(__file__).parent / "fixtures" / "shield_apt" / "ubuntu-24.04.txt").read_text(encoding="utf-8")

    async def ubuntu(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        return SimpleNamespace(exit_code=0, stdout=recording, stderr="", duration_ms=5)

    ctx.exec = ReadingExec(ext_id="shield", run=ubuntu)
    await center.check_host(ctx._host)
    shown = (await center.overview(show_output=True))["hosts"][0]["status"]
    assert (shown["phasing"], shown["phased_count"], shown["count"]) == ("checked", 4, 9)
    await engine.dispose()


def test_check_overdue_compares_the_last_attempt_with_the_last_due_time():
    from nodvard_deck_ext_shield.patching import check_overdue

    due = 5_000_000.0
    assert check_overdue(None, due) is False and check_overdue({}, due) is False
    assert check_overdue({"checked_at": due + 60}, due) is False
    assert check_overdue({"checked_at": due - 60}, due) is True
    assert check_overdue({"checked_at": due - 60}, None) is False  # kein lesbarer Zeitplan
    # Stand von vor dem Update kennt nur `checked_at`; ein juengerer Fehlversuch zaehlt als Versuch
    assert check_overdue({"checked_at": due - 5 * 86400, "attempted_at": due + 60}, due) is False
    assert check_overdue({"checked_at": due - 5 * 86400, "attempted_at": due - 60}, due) is True
    assert check_overdue({"checked_at": None, "attempted_at": None}, due) is False


def test_last_due_is_the_latest_scheduled_moment_in_the_schedule_zone():
    from nodvard_deck_ext_shield.patching import last_due

    assert last_due("0 6 * * *", _berlin(6, 5), BERLIN) == _berlin(6)
    assert last_due("0 6 * * *", _berlin(6), BERLIN) == _berlin(6)  # genau zur Zeit: faellig
    assert last_due("0 6 * * *", _berlin(5, 59), BERLIN) == _berlin(6, day=1)  # heute noch nicht dran: gestern
    assert last_due("0 */6 * * *", _berlin(13), BERLIN) == _berlin(12)
    assert last_due("15 4,16 * * *", _berlin(10), BERLIN) == _berlin(4, 15)
    assert last_due("*/20 * * * *", _berlin(9, 50), BERLIN) == _berlin(9, 40)
    assert last_due("10-30/10 5 * * *", _berlin(8), BERLIN) == _berlin(5, 30)
    # Die Zone entscheidet: 06:00 Uhr in UTC ist eine andere Zeit als 06:00 Uhr in Berlin
    assert last_due("0 6 * * *", _berlin(8, 5), ZoneInfo("UTC")) == datetime(2026, 10, 2, 6, tzinfo=UTC).timestamp()
    # Ueber eine Zeitumstellung hinweg (Ende der Sommerzeit am 25.10.2026)
    after = datetime(2026, 10, 26, 6, 5, tzinfo=BERLIN).timestamp()
    assert last_due("0 6 * * *", after, BERLIN) == datetime(2026, 10, 26, 6, tzinfo=BERLIN).timestamp()
    assert last_due("0 6 * * *", datetime(2026, 10, 26, 5, tzinfo=BERLIN).timestamp(), BERLIN) == datetime(2026, 10, 25, 6, tzinfo=BERLIN).timestamp()
    for cron in ("0 6 * * 1", "0 6 1 * *", "kaputt", "61 6 * * *", "0 25 * * *", "0 6 * * * *", "0 */0 * * *", "a-b 6 * * *", "30-10 6 * * *", ""):
        assert last_due(cron, _berlin(7), BERLIN) is None, cron


@pytest.mark.asyncio
async def test_schedule_zone_reads_the_zone_set_in_the_dashboard_through_the_real_core(db_session):
    """Der Kern speichert Einstellungen als `{"value": ...}`, und `ctx.settings.core()` gibt genau das
    zurueck. Die eingestellte Zone muss trotzdem ankommen, sonst rechnet die Pruefung in der
    Vorgabe-Zone statt in der Zone, in der der Zeitplaner laeuft."""
    from nodvard_deck.core import timezone as tz_service
    from nodvard_deck.ext.context import SettingsHandle
    from nodvard_deck_ext_shield.patching import schedule_zone

    ctx = SimpleNamespace(settings=SettingsHandle(None, "shield"))
    assert await schedule_zone(ctx) == ZoneInfo("Europe/Berlin")  # nichts eingestellt: Vorgabe
    await tz_service.set_timezone(db_session, "Asia/Tokyo")
    assert await ctx.settings.core("system.timezone") == {"value": "Asia/Tokyo"}
    assert await schedule_zone(ctx) == ZoneInfo("Asia/Tokyo")


@pytest.mark.asyncio
async def test_schedule_zone_prefers_the_core_setting_and_skips_unknown_names(monkeypatch):
    from nodvard_deck_ext_shield.patching import DEFAULT_ZONE, schedule_zone

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    for name in ("NODVARD_DECK_TIMEZONE", "LATTICE_TIMEZONE", "TZ"):
        monkeypatch.delenv(name, raising=False)
    assert await schedule_zone(ctx) == ZoneInfo("Europe/Berlin")
    monkeypatch.setenv("LATTICE_TIMEZONE", "Asia/Seoul")
    assert await schedule_zone(ctx) == ZoneInfo("Europe/Berlin"), "der alte Name wird nicht mehr gelesen"
    ctx.core_settings["system.timezone"] = "Asia/Tokyo"
    assert await schedule_zone(ctx) == ZoneInfo("Asia/Tokyo")
    # Nichts oder Unbrauchbares gespeichert: Umgebung, zuletzt die Vorgabe des Kerns
    ctx.core_settings["system.timezone"] = "Mars/Base"
    monkeypatch.setenv("TZ", "America/New_York")
    assert await schedule_zone(ctx) == ZoneInfo("America/New_York")
    monkeypatch.setenv("NODVARD_DECK_TIMEZONE", "Europe/Lisbon")
    assert await schedule_zone(ctx) == ZoneInfo("Europe/Lisbon")
    monkeypatch.setenv("NODVARD_DECK_TIMEZONE", "unsinn")
    monkeypatch.setenv("TZ", "auch/unsinn")
    assert await schedule_zone(ctx) == ZoneInfo(DEFAULT_ZONE)
    ctx.settings = SimpleNamespace(get=ctx._settings)  # alter Kern ohne `core`
    assert await schedule_zone(ctx) == ZoneInfo(DEFAULT_ZONE)
    await engine.dispose()


def _pin_clock(monkeypatch, t: float) -> dict[str, float]:
    clock = {"t": t}
    monkeypatch.setattr("nodvard_deck_ext_shield.defender._now", lambda: datetime.fromtimestamp(clock["t"], UTC))
    return clock


@pytest.mark.asyncio
async def test_overview_flags_a_server_whose_daily_check_did_not_happen(monkeypatch):
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, save_baseline
    from nodvard_sdk import Host

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    pve2 = Host(id="h2", name="pve2", display_name="pve2", address="10.0.0.3")
    ctx.hosts.list = lambda tag=None: _hosts(ctx._host, pve2)
    center = UpdateCenter(ctx, Defender(ctx))
    clock = _pin_clock(monkeypatch, _berlin(6, 30))
    await save_baseline(ctx, "h1", "updates", {"manager": "apt", "count": 0, "security_count": 0, "checked_at": _berlin(6, 1), "attempted_at": _berlin(6, 1)})
    await save_baseline(ctx, "h2", "updates", {"manager": "apt", "count": 0, "security_count": 0, "checked_at": _berlin(6, 1, day=1)})

    async def flags():
        return {r["host_id"]: r["check_overdue"] for r in (await center.overview(show_output=True))["hosts"]}

    assert await flags() == {"h1": False, "h2": True}

    # Direkt nach dem Zeitpunkt laeuft die Tagespruefung noch: noch kein Hinweis
    clock["t"] = _berlin(6, 5)
    assert await flags() == {"h1": False, "h2": False}
    # Ein Server, der gerade geprueft wird, bekommt keinen Hinweis
    clock["t"] = _berlin(6, 30)
    center._checking.add("h2")
    assert await flags() == {"h1": False, "h2": False}
    center._checking.discard("h2")

    # Ein Versuch heute nach dem Zeitpunkt (auch ein fehlgeschlagener) genuegt
    await save_baseline(ctx, "h2", "updates", {"manager": "apt", "count": 0, "checked_at": _berlin(6, 1, day=1), "attempted_at": _berlin(6, 2), "error": "weg"})
    assert await flags() == {"h1": False, "h2": False}
    await save_baseline(ctx, "h2", "updates", {"manager": "apt", "count": 0, "checked_at": _berlin(6, 1, day=1)})

    # Ausgeschaltete oder nur woechentliche Pruefung: ein alter Stand ist gewollt, kein Hinweis
    for settings in ({"updates_check_enabled": False}, {"updates_check_cron": "0 6 * * 0"}):
        ctx._settings_value = settings
        assert await flags() == {"h1": False, "h2": False}, settings
    ctx._settings_value = {"updates_check_cron": "0 */6 * * *"}  # der letzte Zeitpunkt war 06:00 Uhr
    assert await flags() == {"h1": False, "h2": True}
    clock["t"] = _berlin(12, 30)  # 12:00 Uhr verpasst: auch h1 (letzter Versuch 06:01 Uhr)
    assert await flags() == {"h1": True, "h2": True}
    await engine.dispose()


def test_overdue_applies_only_to_an_enabled_daily_or_more_frequent_check():
    from nodvard_deck_ext_shield.patching import overdue_applies

    assert overdue_applies({}) and overdue_applies({"updates_check_cron": "15 4 * * *"})
    assert overdue_applies({"updates_check_cron": "0 */6 * * *"})
    assert not overdue_applies({"updates_check_enabled": False})
    assert not overdue_applies({"updates_check_cron": "0 6 * * 1"}) and not overdue_applies({"updates_check_cron": "0 6 1 * *"})
    assert not overdue_applies({"updates_check_cron": "kaputt"})


@pytest.mark.asyncio
async def test_one_server_failing_inside_the_check_does_not_stop_the_others(monkeypatch):
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter
    from nodvard_sdk import Host
    from nodvard_sdk.errors import NodvardError

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    pve2 = Host(id="h2", name="pve2", display_name="pve2", address="10.0.0.3")
    ctx.hosts.list = lambda tag=None: _hosts(ctx._host, pve2)
    real_save = patching.save_baseline

    async def flaky(c, host_id, kind, data):
        if host_id == "h2":
            raise RuntimeError("Datenbank gesperrt")
        await real_save(c, host_id, kind, data)

    monkeypatch.setattr(patching, "save_baseline", flaky)
    center = UpdateCenter(ctx, Defender(ctx))
    with pytest.raises(NodvardError, match=f"pve2: {patching.CHECK_FAILED_MESSAGE}"):
        await center.scheduled_check()
    assert ctx.notes[-1].payload["host_ids"] == ["h1", "h2"]
    body = ctx.notes[-1].body
    assert "- Raspberry Pi: 3 Update(s), davon 2 Sicherheit" in body
    assert f"- pve2: Prüfung fehlgeschlagen ({patching.CHECK_FAILED_MESSAGE})" in body
    assert "Datenbank gesperrt" not in body
    await engine.dispose()


@pytest.mark.asyncio
async def test_after_a_start_the_missed_daily_check_is_made_up_for(monkeypatch):
    """Der Zeitplaner holt einen verpassten Lauf nicht nach (Dashboard lief um 06:00 nicht): Server mit
    ausgebliebener Pruefung werden kurz nach dem Start nachgeholt, frische nicht."""
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, save_baseline
    from nodvard_sdk import Host

    monkeypatch.setattr(patching, "CATCH_UP_DELAY_S", 0)
    clock = _pin_clock(monkeypatch, _berlin(9))
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    pve2 = Host(id="h2", name="pve2", display_name="pve2", address="10.0.0.3")
    ctx.hosts.list = lambda tag=None: _hosts(ctx._host, pve2)
    old = _berlin(6, 1, day=1)  # gestern, kurz nach der Pruefzeit
    await save_baseline(ctx, "h1", "updates", {"manager": "apt", "count": 0, "checked_at": old})
    await save_baseline(ctx, "h2", "updates", {"manager": "apt", "count": 0, "checked_at": _berlin(6, 1), "attempted_at": _berlin(6, 1)})
    center = UpdateCenter(ctx, Defender(ctx))

    center.schedule_catch_up()
    center.schedule_catch_up()  # doppelt aufgerufen (Start und Einstellungsaenderung): nur ein Lauf
    await center._catch_up
    assert sum("@@pm" in c for c in ctx.commands) == 1  # nur h1
    assert (await patching.load_baseline(ctx, "h1", "updates"))["checked_at"] == clock["t"] > old
    assert (await patching.load_baseline(ctx, "h2", "updates"))["count"] == 0

    # Mit ausgeschalteter Tagespruefung wird nichts nachgeholt
    ctx.commands.clear()
    ctx._settings_value = {"updates_check_enabled": False}
    await save_baseline(ctx, "h1", "updates", {"manager": "apt", "count": 0, "checked_at": old})
    center.schedule_catch_up()
    await center._catch_up
    assert ctx.commands == []

    # Woechentlicher Zeitplan: nach einem Tag ist nichts ausgeblieben
    ctx._settings_value = {"updates_check_cron": "0 6 * * 0"}
    center.schedule_catch_up()
    await center._catch_up
    assert ctx.commands == []
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "attempt", "expect_catch_up"), [
    # Dashboard um 06:00 kurz aus, Start um 06:05: der Versuch von gestern (06:02) liegt vor dem Zeitpunkt von heute
    (_berlin(6, 5), _berlin(6, 2, day=1), True),
    # Auch ein langsamer gestriger Lauf (fertig erst 06:04) aendert daran nichts
    (_berlin(6, 1), _berlin(6, 4, day=1), True),
    # Start vor der Pruefzeit: heute ist noch nichts faellig
    (_berlin(5, 30), _berlin(6, 2, day=1), False),
    # Heute schon geprueft (Start nach der Pruefzeit, Lauf lief)
    (_berlin(6, 5), _berlin(6, 1), False),
    # Gestern Abend von Hand geprueft, um 06:00 nichts: ausgeblieben
    (_berlin(9), _berlin(21, day=1), True),
])
async def test_catch_up_follows_the_schedule_not_a_fixed_age(monkeypatch, start, attempt, expect_catch_up):
    """Eine feste Altersgrenze (frueher 30 Stunden) holte im Hauptfall nichts nach: der Versuch von
    gestern ist beim Start knapp 24 Stunden alt."""
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, save_baseline

    monkeypatch.setattr(patching, "CATCH_UP_DELAY_S", 0)
    _pin_clock(monkeypatch, start)
    engine, sm = await _engine()
    ctx = _Ctx(sm)  # Zeitplan der Tagespruefung: Vorgabe, 06:00 Uhr in der Zone des Dashboards
    await save_baseline(ctx, "h1", "updates", {"manager": "apt", "count": 0, "checked_at": attempt, "attempted_at": attempt})
    center = UpdateCenter(ctx, Defender(ctx))
    center.schedule_catch_up()
    await center._catch_up
    assert sum("@@pm" in c for c in ctx.commands) == (1 if expect_catch_up else 0)
    await engine.dispose()


@pytest.mark.asyncio
async def test_catch_up_leaves_servers_alone_that_the_running_daily_check_still_has_to_do(monkeypatch):
    """Laeuft die Tagespruefung gerade (z. B. Einstellung kurz nach 06:00 Uhr geaendert), warten Server
    noch auf ihre Reihe -- ihr letzter Versuch liegt vor dem Zeitpunkt. Das Nachholen darf sie nicht
    parallel ein zweites Mal pruefen, und die Seite meldet sie nicht als ausgeblieben."""
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, save_baseline
    from nodvard_sdk import Host

    monkeypatch.setattr(patching, "CATCH_UP_DELAY_S", 0)
    monkeypatch.setattr(patching, "MAX_PARALLEL", 1)
    clock = _pin_clock(monkeypatch, _berlin(6, 1))
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    pve2 = Host(id="h2", name="pve2", display_name="pve2", address="10.0.0.3")
    ctx.hosts.list = lambda tag=None: _hosts(ctx._host, pve2)
    for host_id in ("h1", "h2"):
        await save_baseline(ctx, host_id, "updates", {"manager": "apt", "count": 0, "checked_at": _berlin(6, 1, day=1), "attempted_at": _berlin(6, 1, day=1)})
    center = UpdateCenter(ctx, Defender(ctx))
    gate, seen, plain = asyncio.Event(), [], ctx._run

    async def slow(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "@@pm" in command:
            seen.append(host.id)
            if host.id == "h1":
                await gate.wait()
        return await plain(host, command, timeout_s)

    ctx.exec = ReadingExec(ext_id="shield", run=slow)
    daily = asyncio.ensure_future(center.scheduled_check())
    for _ in range(50):
        if seen:
            break
        await asyncio.sleep(0)
    assert seen == ["h1"]  # h2 wartet auf seine Reihe

    clock["t"] = _berlin(6, 30)  # ein langsamer Lauf, laenger als die Schonfrist der Seite
    assert {r["host_id"]: r["check_overdue"] for r in (await center.overview(show_output=True))["hosts"]} == {"h1": False, "h2": False}
    center.schedule_catch_up()
    await center._catch_up
    assert seen == ["h1"]
    gate.set()
    await daily
    assert seen == ["h1", "h2"]  # jeder Server genau einmal
    await engine.dispose()


@pytest.mark.asyncio
async def test_stopping_the_extension_cancels_a_pending_catch_up(monkeypatch):
    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter, save_baseline

    monkeypatch.setattr(patching, "CATCH_UP_DELAY_S", 0.05)
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    await save_baseline(ctx, "h1", "updates", {"manager": "apt", "count": 0, "checked_at": time.time() - 3 * 86400})
    center = UpdateCenter(ctx, Defender(ctx))
    center.schedule_catch_up()
    center.cancel_catch_up()
    await asyncio.sleep(0.1)
    assert center._catch_up.cancelled() and ctx.commands == []
    center.cancel_catch_up()  # zweimal ist harmlos
    await engine.dispose()




# --- Updates laufen entkoppelt auf dem Server ------------------------------


async def _center(ctx_cls=None, **kw):
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = (ctx_cls or _Ctx)(sm, **kw)
    center = UpdateCenter(ctx, Defender(ctx))
    ctx.center = center
    await center.check([ctx._host])
    ctx.commands.clear()
    ctx.timeouts.clear()
    return engine, ctx, center


async def _runs(ctx):
    from nodvard_deck_ext_shield.models import UpdateRunRecord
    from sqlalchemy import select

    async with ctx._sm() as s:
        return list((await s.execute(select(UpdateRunRecord).order_by(UpdateRunRecord.started_at))).scalars())


@pytest.mark.asyncio
async def test_parallel_update_plans_share_one_package_check(monkeypatch, _no_waiting):
    patching = _no_waiting
    engine, ctx, center = await _center()
    host = ctx._host
    await patching.save_baseline(ctx, host.id, "updates", {"error": "Verbindung weg"})
    load_baseline = patching.load_baseline
    all_plans_read = asyncio.Event()
    reads = 0

    async def load(*args):
        nonlocal reads
        data = await load_baseline(*args)
        reads += 1
        if reads == 3:
            all_plans_read.set()
        return data

    async def run(host, command, **kwargs):
        assert command == up.status_command(refresh=True)
        await all_plans_read.wait()
        return await ctx._run(host, command, **kwargs)

    monkeypatch.setattr(patching, "load_baseline", load)
    ctx.exec = ReadingExec(ext_id="shield", run=run)
    try:
        plans = await asyncio.wait_for(asyncio.gather(*(center.plan(host, "all") for _ in range(3))), timeout=3)
        assert plans == [("apt", [])] * 3
        assert ctx.commands == [up.status_command(refresh=True)]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_auto_update_continues_when_the_first_package_check_is_still_locked(monkeypatch, _no_waiting):
    patching = _no_waiting
    engine, ctx, center = await _center(settings={"auto_updates_enabled": True})
    host = ctx._host
    other = host.model_copy(update={"id": "h2", "display_name": "Zweiter Server"})
    storing = asyncio.Event()
    release = asyncio.Event()
    save_baseline = patching.save_baseline

    async def save(ctx, host_id, kind, data):
        if host_id == host.id:
            storing.set()
            await release.wait()
        await save_baseline(ctx, host_id, kind, data)

    async def run(host, command, **kwargs):
        return SimpleNamespace(exit_code=0, stdout="@@pm\napt\n@@list\nrc list 0\n@@end\n", stderr="")

    async def target_hosts():
        return [host, other]

    monkeypatch.setattr(center._defender, "target_hosts", target_hosts)
    monkeypatch.setattr(patching, "save_baseline", save)
    monkeypatch.setattr(patching, "CHECK_TIMEOUT", 0.05)
    ctx.exec = ReadingExec(ext_id="shield", run=run)
    first = asyncio.create_task(center.check_host(host, refresh=False))
    try:
        await asyncio.wait_for(storing.wait(), timeout=1)
        assert await asyncio.wait_for(center.auto_update(), timeout=1) == {"hosts": 2, "failed": 1}
        assert not first.done()
        assert (await patching.load_baseline(ctx, other.id, "updates"))["manager"] == "apt"
    finally:
        release.set()
        await first
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("release_after_timeout", "excluded"), [
    (True, False), (False, False), (False, True),
], ids=["sperre-wird-frei", "sperre-bleibt", "neustart-ausgeschlossen"])
async def test_auto_update_uses_a_fresh_package_check_before_reboot(monkeypatch, _no_waiting, release_after_timeout, excluded):
    patching = _no_waiting
    settings = {"auto_updates_enabled": True, "auto_reboot": True}
    engine, ctx, center = await _center(settings=settings)
    if excluded:
        settings["auto_reboot_skip_hosts"] = [ctx._host.name]
    storing = asyncio.Event()
    release = asyncio.Event()
    save_baseline = patching.save_baseline
    competing_check = None

    async def save(ctx, host_id, kind, data):
        if kind == "updates" and asyncio.current_task() is competing_check:
            storing.set()
            await release.wait()
        await save_baseline(ctx, host_id, kind, data)

    async def run(host, command, **kwargs):
        nonlocal competing_check
        if "docker inspect" in command:
            return SimpleNamespace(exit_code=0, stdout="@@other\n", stderr="")
        if "@@launch" in command:
            competing_check = asyncio.create_task(center.check_host(host))
            await storing.wait()
            lock = center._check_locks[host.id]
            acquire = lock.acquire

            async def acquire_after_update():
                try:
                    return await acquire()
                except asyncio.CancelledError:
                    if release_after_timeout:
                        release.set()
                    raise

            monkeypatch.setattr(lock, "acquire", acquire_after_update)
        res = await ctx._run(host, command, **kwargs)
        if "@@pm" in command and not ctx.after_upgrade:
            res.stdout = res.stdout.replace("6.8.12-10-pve\n", "")
        return res

    monkeypatch.setattr(patching, "save_baseline", save)
    monkeypatch.setattr(patching, "CHECK_TIMEOUT", 0.05)
    ctx.exec = ReadingExec(ext_id="shield", run=run)
    try:
        result = await asyncio.wait_for(_run_job_handler(center.auto_update), timeout=3)
        assert [row.status for row in await _runs(ctx)] == (["ok", "ok"] if release_after_timeout else ["ok"])
        assert any("shutdown" in command for command in ctx.commands) == release_after_timeout
        assert result == {"hosts": 1, "failed": 0 if release_after_timeout else 1}
        if not release_after_timeout:
            assert "Nachprüfung fehlgeschlagen" in ctx.notes[0].body
            assert ("automatische Neustart wurde ausgelassen" in ctx.notes[0].body) is not excluded
            release.set()
            await competing_check
            await asyncio.wait_for(asyncio.gather(*center._rechecks), timeout=1)
            checked = await patching.load_baseline(ctx, ctx._host.id, "updates")
            assert checked["security_count"] == 0
    finally:
        release.set()
        if competing_check is not None:
            await competing_check
        rechecks = list(center._rechecks)
        for task in rechecks:
            task.cancel()
        await asyncio.gather(*rechecks, return_exceptions=True)
        await engine.dispose()


def _polls(ctx):
    return [c for c in ctx.commands if "@@running" in c]


@pytest.mark.asyncio
async def test_shield_stop_cancels_pending_package_recheck(_no_waiting):
    from nodvard_deck_ext_shield import Extension

    patching = _no_waiting
    engine, ctx, center = await _center()
    host = ctx._host
    extension = Extension()
    extension._updates = center
    before = await patching.load_baseline(ctx, host.id, "updates")
    lock = center._check_locks.setdefault(host.id, asyncio.Lock())
    task = None
    try:
        async with lock:
            center._recheck_after_update(host)
            (task,) = center._rechecks
            await asyncio.sleep(0)
            assert not task.done()
            await extension.on_stop(ctx)
            assert task.cancelled()
            center._recheck_after_update(host)
            assert not center._rechecks
        assert ctx.commands == []
        assert await patching.load_baseline(ctx, host.id, "updates") == before
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_dropped_connection_between_polls_does_not_fail_the_update():
    engine, ctx, center = await _center()
    ctx.polls = [POLL_RUNNING, OSError("Verbindung zurückgesetzt"), TimeoutError(), POLL_RUNNING, POLL_DONE]
    command = await center.command_for(ctx._host, "security")
    ok, summary, out, rc = await center.execute(ctx._host, "security", command=command, trigger="manual")
    assert (ok, summary, rc) == (True, "2 Paket(e) aktualisiert", 0)
    assert "@@upgrade-done" in out
    assert len(_polls(ctx)) == 5 and all("sudo -n" in c for c in _polls(ctx))
    # Start und Abfragen sind kurze Aufrufe -- keiner haengt 45 Minuten am Kanal.
    assert max(ctx.timeouts) < 45 * 60
    assert all(b == {"h1": "security"} for b in ctx.busy_seen) and center._busy == {}
    [run] = await _runs(ctx)
    assert (run.status, run.remote_id, run.upgraded) == ("ok", run.id, 2)
    assert run.id in _polls(ctx)[0]  # Abfrage nach genau diesem Lauf
    assert ctx.audits[-1]["action"] == "shield.updates_security"
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_run_that_died_on_the_server_is_reported_with_a_dpkg_hint():
    from nodvard_deck_ext_shield.patching import LOST_MESSAGE

    engine, ctx, center = await _center()
    ctx.polls = [POLL_RUNNING, POLL_LOST, POLL_LOST]
    ok, summary, out, rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert (ok, summary, rc) == (False, LOST_MESSAGE, None)
    assert "dpkg --configure -a" in summary and "docker-ce" in out
    [run] = await _runs(ctx)
    assert run.status == "error" and "docker-ce" in run.output_tail
    [hidden] = (await center.overview(show_output=False))["runs"]
    assert hidden["summary"] == "Der Update-Lauf wurde auf dem Server abgebrochen. Der Ausgang ist unklar. Prüfe den Update-Stand auf dem Server."
    await engine.dispose()


@pytest.mark.asyncio
async def test_after_the_wait_limit_the_run_is_left_alone_on_the_server(monkeypatch):
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    engine, ctx, center = await _center()
    ctx.polls = [POLL_RUNNING]
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert not ok and "noch weiterlaufen" in summary and "/var/lib/nexus-updates/upd_" in summary
    # Start, eine Abfrage, danach nur noch die Pruefung -- kein Abbruch-Befehl (kill/systemctl stop).
    assert ["@@launch" in c for c in ctx.commands[:1]] == [True]
    assert len(_polls(ctx)) == 1 and "@@pm" in ctx.commands[-1] and len(ctx.commands) == 3
    assert not any("kill" in c or "systemctl stop" in c for c in ctx.commands)
    # Der Server bleibt belegt, solange die gedrosselte Nachfrage laeuft.
    assert center._busy == {"h1": "all"} and len(center._late) == 1
    await asyncio.gather(*center._late)
    assert center._busy == {} and len(_polls(ctx)) == 2
    [run] = await _runs(ctx)
    assert run.status == "error" and "noch weiterlaufen" in run.summary  # Eintrag bleibt, keine Meldung
    assert "meldet das Ergebnis" not in run.summary
    assert not ctx.notes
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_run_that_finishes_after_the_wait_limit_is_corrected_and_reported(monkeypatch):
    """Ein langer Lauf (Kernel, Docker, langsame SD-Karte) wird nach der Wartezeit nicht
    fuer immer als Fehler gefuehrt: die Nachfrage berichtigt den Eintrag und meldet ihn."""
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patching, "LATE_FOLLOW_S", 3600)
    engine, ctx, center = await _center()
    ctx.center = center
    ctx.polls = [POLL_RUNNING, POLL_RUNNING, POLL_DONE]
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert not ok and "noch weiterlaufen" in summary
    # Zweiter Lauf wird waehrend der Nachfrage abgelehnt.
    assert center._busy == {"h1": "all"}
    assert (await center.execute(ctx._host, "all", command="x", trigger="manual"))[1] == patching.BUSY_MESSAGE
    await asyncio.gather(*center._late)
    assert center._busy == {}
    [run] = await _runs(ctx)
    assert (run.status, run.summary, run.upgraded) == ("ok", "2 Paket(e) aktualisiert", 2)
    assert run.error_kind is None
    assert [a["action"] for a in ctx.audits] == ["shield.updates_all"] * 2
    [note] = ctx.notes
    assert note.title == "Alle Updates auf Raspberry Pi: fertig" and "länger gedauert" in note.body
    assert note.payload["host_id"] == "h1"  # sonst kommt sie im Wartungsfenster trotzdem als Push
    await engine.dispose()


@pytest.mark.asyncio
async def test_without_root_or_without_a_started_run_nothing_is_polled():
    from nodvard_deck_ext_shield.antivirus import NO_ROOT, NO_ROOT_MESSAGE

    engine, ctx, center = await _center()
    ctx.launch_reply = f"{NO_ROOT}\n"
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert (ok, summary) == (False, NO_ROOT_MESSAGE) and not _polls(ctx)

    # Nur die enge Regel und ein altes Hilfsskript: kein „keine root-Rechte“, sondern „neu einrichten“.
    ctx.launch_reply = f"{NO_ROOT}\n@@noroot-helper 3\n"
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert not ok and summary.startswith("Das Hilfsskript auf dem Server ist veraltet (Version 3,") and not _polls(ctx)

    ctx.launch_reply = "@@launch\nmkdir: cannot create directory '/var/lib/nexus-updates': Read-only file system\n@@nopid\n"
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert not ok and summary == ("Update-Lauf konnte nicht gestartet werden: mkdir: cannot create directory "
                                  "'/var/lib/nexus-updates': Read-only file system")
    assert not _polls(ctx)
    assert [r.status for r in await _runs(ctx)] == ["error", "error", "error"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_slow_start_without_pid_is_checked_on_the_server(monkeypatch):
    """`@@nopid` mit `@@method=...`: systemd-run/setsid lief, nur die pid-Datei kam nicht in
    5 s (langsamer Pi). Der Lauf kann laufen -- nicht abbrechen, sondern nachsehen."""
    from nodvard_deck_ext_shield import patching

    engine, ctx, center = await _center()
    ctx.launch_reply = "@@launch\n@@method=systemd\n@@nopid\n"
    ctx.polls = [POLL_UNKNOWN, POLL_RUNNING, POLL_DONE]
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert ok and summary == "2 Paket(e) aktualisiert" and len(_polls(ctx)) == 3

    # Taucht der Lauf gar nicht auf, gilt er nach der Karenz als nicht gestartet.
    monkeypatch.setattr(patching, "UNKNOWN_GRACE_S", 0)
    ctx.polls = [POLL_UNKNOWN]
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert not ok and "nicht gefunden" in summary and center._busy == {}
    [missing] = [row for row in (await center.overview(show_output=False))["runs"] if row["status"] == "error"]
    assert missing["summary"] == "Der Update-Lauf wurde auf dem Server nicht gefunden. Der Ausgang ist unklar. Prüfe den Update-Stand auf dem Server."
    await engine.dispose()


@pytest.mark.asyncio
async def test_an_empty_poll_answer_is_a_lost_connection_not_an_unknown_run(monkeypatch):
    """Verliert ssh.run den Kanal, kommt Rueckgabecode -1 mit leerer Ausgabe. Das darf
    weder einen bestaetigten Lauf noch (beim Wiederaufnehmen) einen laufenden Lauf abbrechen."""
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "UNKNOWN_GRACE_S", 0)
    engine, ctx, center = await _center()
    ctx.polls = [SimpleNamespace(exit_code=-1, stdout="", stderr=""), POLL_RUNNING, SimpleNamespace(exit_code=-1, stdout="", stderr=""), POLL_DONE]
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert ok and summary == "2 Paket(e) aktualisiert" and len(_polls(ctx)) == 4

    rid = "upd_0123456789abcdef"
    await _add_running(ctx, rid, remote_id=rid)
    ctx.commands.clear()
    ctx.polls = [SimpleNamespace(exit_code=-1, stdout="", stderr=""), POLL_RUNNING, POLL_DONE]
    assert await center.resume_interrupted() == 1
    assert len(_polls(ctx)) == 3
    assert {r.id: r.status for r in await _runs(ctx)}[rid] == "ok"
    await engine.dispose()


@pytest.mark.asyncio
async def test_two_simultaneous_calls_start_only_one_run():
    from nodvard_deck_ext_shield.patching import BUSY_MESSAGE

    engine, ctx, center = await _center()
    command = up.upgrade_command("apt", "all")
    results = await asyncio.gather(*(center.execute(ctx._host, "all", command=command, trigger=t) for t in ("manual", "schedule")))
    assert sorted(r[1] == BUSY_MESSAGE for r in results) == [False, True]
    assert len([c for c in ctx.commands if "@@launch" in c]) == 1 and len(await _runs(ctx)) == 1
    assert center._busy == {}
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_lost_launch_answer_is_checked_on_the_server(monkeypatch):
    """Reisst die Verbindung genau beim Start ab, kann der Lauf trotzdem laufen: erst
    nachsehen. Nur wenn der Server ihn nicht kennt, gilt der Start als gescheitert."""
    from nodvard_deck_ext_shield import patching

    engine, ctx, center = await _center()
    ctx.launch_reply = ConnectionResetError("Verbindung weg")
    ctx.polls = [POLL_DONE]
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert ok and summary == "2 Paket(e) aktualisiert"

    monkeypatch.setattr(patching, "UNKNOWN_GRACE_S", 0)
    ctx.polls = [POLL_UNKNOWN]
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert (ok, summary) == (False, "Start fehlgeschlagen: Die Verbindung zum Server ist abgebrochen (Verbindung weg).")
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_reply", [OSError("Verbindung fehlgeschlagen"), SimpleNamespace(exit_code=-1, stdout="", stderr="")])
async def test_an_unreachable_server_is_followed_in_the_background_after_the_start_grace(monkeypatch, poll_reply):
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "REACH_GRACE_S", 0)
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0.3)  # steht fuer 45 Minuten
    engine, ctx, center = await _center()
    ctx.launch_reply = ConnectionResetError("Verbindung weg")
    ctx.polls = [poll_reply, POLL_DONE]
    ok, summary, _out, rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert not ok and rc is None and "der Lauf kann" in summary
    [run] = await _runs(ctx)
    await asyncio.gather(*center._late)
    [finished] = await _runs(ctx)
    assert (finished.id, finished.status, finished.late_until) == (run.id, "ok", None)
    assert len(_polls(ctx)) == 2 and not center.busy(ctx._host.id)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("replies", "expected_status", "poll_count"), [
    ([POLL_UNKNOWN, POLL_UNKNOWN, POLL_DONE], "error", 3),
    ([POLL_UNKNOWN, POLL_RUNNING, POLL_UNKNOWN, POLL_DONE], "ok", 5),
    ([POLL_UNKNOWN, OSError("Verbindung weg"), POLL_UNKNOWN, POLL_DONE], "ok", 5),
])
async def test_background_poll_releases_the_server_after_confirmed_unknown(monkeypatch, _no_waiting, replies, expected_status, poll_count):
    patching = _no_waiting
    monkeypatch.setattr(patching, "REACH_GRACE_S", 0)
    monkeypatch.setattr(patching, "LATE_FOLLOW_S", 10)
    engine, ctx, center = await _center()
    try:
        ctx.launch_reply = ConnectionResetError("Verbindung weg")
        ctx.polls = [OSError("Server nicht erreichbar"), *replies]
        ok, summary, _, rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
        assert not ok and rc is None and "der Lauf kann" in summary
        assert center.busy(ctx._host.id)
        await asyncio.gather(*center._late)

        [finished] = await _runs(ctx)
        assert (finished.status, finished.late_until) == (expected_status, None)
        assert len(_polls(ctx)) == poll_count
        if expected_status == "error":
            assert "nicht gefunden" in finished.summary
        assert not center.busy(ctx._host.id)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_once_the_server_answered_a_failed_start_is_followed_for_the_full_time(monkeypatch):
    """Hat nach einem gescheiterten Start auch nur eine Nachfrage eine Antwort gebracht,
    laeuft der Lauf womoeglich: wie bisher lange warten und Verbindungsfehler aussitzen."""
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "REACH_GRACE_S", 0)
    engine, ctx, center = await _center()
    ctx.launch_reply = ConnectionResetError("Verbindung weg")
    ctx.polls = [POLL_RUNNING, OSError("weg"), TimeoutError(), POLL_DONE]
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert ok and summary == "2 Paket(e) aktualisiert" and len(_polls(ctx)) == 4
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_failed_start_is_saved_at_once_so_a_restart_keeps_the_short_wait(monkeypatch):
    """Der Lauf speichert die fehlende Startantwort vor der ersten Abfrage."""
    engine, ctx, center = await _center()
    ctx.launch_reply = ConnectionResetError("Verbindung weg")
    seen: list[tuple[str, str | None]] = []
    real_wait = center._wait_detached

    async def spy(*a, **kw):
        run = (await _runs(ctx))[-1]
        seen.append((run.status, run.summary))
        return await real_wait(*a, **kw)

    monkeypatch.setattr(center, "_wait_detached", spy)
    ctx.polls = [POLL_UNKNOWN]
    monkeypatch.setattr("nodvard_deck_ext_shield.patching.UNKNOWN_GRACE_S", 0)
    await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert seen == [("running", "Start fehlgeschlagen: Die Verbindung zum Server ist abgebrochen (Verbindung weg).")]
    # Ein gelungener Start schreibt nichts vorab.
    seen.clear()
    ctx.launch_reply = LAUNCH_OK
    ctx.polls = [POLL_DONE]
    await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert seen == [("running", None)]
    for task in list(center._rechecks):
        task.cancel()
    await engine.dispose()


@pytest.mark.asyncio
async def test_after_a_restart_a_run_without_start_reply_keeps_following_a_silent_server(monkeypatch):
    from nodvard_deck_ext_shield import defender, patching

    monkeypatch.setattr(patching, "REACH_GRACE_S", 0)
    monkeypatch.setattr(patching, "RESUME_MIN_WAIT_S", 0.3)  # steht fuer 5 Minuten
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0.3)  # steht fuer 45 Minuten
    engine, ctx, _ = await _center()
    rid = "upd_0123456789abcdef"
    await _add_running(ctx, rid, remote_id=rid, minutes_ago=0)
    async with ctx._sm() as s:
        from nodvard_deck_ext_shield.models import UpdateRunRecord

        (await s.get(UpdateRunRecord, rid)).summary = "Start fehlgeschlagen: Verbindung weg"
        await s.commit()
    ctx.polls = [OSError("Verbindung fehlgeschlagen"), POLL_DONE]
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    ctx.center = center

    assert await center.resume_interrupted() == 1
    await asyncio.gather(*center._late)
    [finished] = await _runs(ctx)
    assert (finished.id, finished.status, finished.late_until) == (rid, "ok", None)
    assert len(_polls(ctx)) == 2 and not center.busy(ctx._host.id)
    assert [n.title for n in ctx.notes] == [
        "Sicherheitsupdates auf Raspberry Pi: Ausgang unbekannt",
        "Sicherheitsupdates auf Raspberry Pi: fertig",
    ]
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_started_run_is_followed_even_if_the_server_stops_answering(monkeypatch):
    """Ist der Start gelungen, laeuft der Lauf sicher: die Schonfrist gilt nur nach einem
    gescheiterten Start, sonst bleibt es bei der vollen Wartezeit und der spaeten Nachfrage."""
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "REACH_GRACE_S", 0)
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0.2)
    engine, ctx, center = await _center()
    ctx.polls = [OSError("Verbindung weg")]
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert not ok and "noch weiterlaufen" in summary and "Verbindung weg" in summary
    assert center._busy == {"h1": "all"} and len(center._late) == 1
    await asyncio.gather(*center._late)
    await engine.dispose()


@pytest.mark.asyncio
async def test_no_second_run_while_one_is_busy_and_reboot_stays_in_the_channel():
    from nodvard_deck_ext_shield.patching import BUSY_MESSAGE

    engine, ctx, center = await _center()
    center._busy["h1"] = "all"
    assert await center.execute(ctx._host, "security", command="x", trigger="manual") == (False, BUSY_MESSAGE, "", None)
    assert not ctx.commands and not await _runs(ctx)
    center._busy.clear()

    ok, _summary, _out, _rc = await center.execute(ctx._host, "reboot", command=up.REBOOT_COMMAND, trigger="manual")
    assert ok and len(ctx.commands) == 1 and "shutdown -r" in ctx.commands[0] and "systemd-run" not in ctx.commands[0]
    assert ctx.timeouts == [60]
    [run] = await _runs(ctx)
    assert run.remote_id is None  # Neustart wird nach einem Dashboard-Neustart nicht wieder aufgenommen
    for task in list(center._rechecks):
        task.cancel()
    await engine.dispose()


async def _add_running(ctx, run_id, *, mode="security", remote_id=None, host_id="h1", minutes_ago=10):
    from datetime import UTC, datetime, timedelta

    from nodvard_deck_ext_shield.models import UpdateRunRecord

    async with ctx._sm() as s:
        s.add(UpdateRunRecord(id=run_id, host_id=host_id, host_name="Raspberry Pi", mode=mode, trigger="manual", status="running",
                              upgraded=0, started_at=datetime.now(UTC) - timedelta(minutes=minutes_ago), remote_id=remote_id))
        await s.commit()


@pytest.mark.asyncio
async def test_resumed_runs_save_package_checks_in_order(monkeypatch, _no_waiting):
    patching = _no_waiting
    engine, ctx, center = await _center()
    first, second = "upd_1111111111111111", "upd_2222222222222222"
    await _add_running(ctx, first, remote_id=first)
    await _add_running(ctx, second, remote_id=second)
    probing_docker = asyncio.Event()
    newer_saved = asyncio.Event()
    package_reads = 0
    save_baseline = patching.save_baseline

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        nonlocal package_reads
        assert terminal_controls
        if "@@running" in command:
            if second in command:
                await probing_docker.wait()
            return SimpleNamespace(exit_code=0, stdout=POLL_DONE, stderr="")
        assert "@@pm" in command
        package_reads += 1
        status = APT_STATUS.replace("openssl", "docker-ce") if package_reads == 1 else APT_STATUS
        return SimpleNamespace(exit_code=0, stdout=status, stderr="")

    async def check_dashboard(host):
        probing_docker.set()
        try:
            await asyncio.wait_for(newer_saved.wait(), 0.25)
        except TimeoutError:
            pass
        return True

    async def save(ctx, host_id, kind, data):
        await save_baseline(ctx, host_id, kind, data)
        if "docker_packages" not in data:
            newer_saved.set()

    ctx.exec = ReadingExec(ext_id="shield", run=run)
    monkeypatch.setattr(center, "_is_dashboard_host", check_dashboard)
    monkeypatch.setattr(patching, "save_baseline", save)
    try:
        assert await asyncio.wait_for(center.resume_interrupted(), 5) == 2
        assert package_reads == 2
        assert {r.status for r in await _runs(ctx)} == {"ok"}
        state = await patching.load_baseline(ctx, ctx._host.id, "updates")
        assert state is not None
        assert {package["name"] for package in state["packages"]} == {"openssl", "base-files", "libssl3"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_after_a_dashboard_restart_the_run_is_resumed_and_reported_once():
    """Docker-Update auf dem Raspberry Pi: dockerd startet neu, der Dashboard-Container mit.
    Nach dem Neustart fragt das Dashboard den Lauf weiter ab, schliesst ihn ab wie
    sonst (Audit, neue Pruefung) und meldet das Ergebnis einmal per Push."""
    engine, ctx, center = await _center()
    rid = "upd_0123456789abcdef"
    await _add_running(ctx, rid, remote_id=rid)
    ctx.after_upgrade = True  # auf dem Server ist das Update inzwischen durch
    ctx.polls = [OSError("Netz noch nicht da"), POLL_RUNNING, POLL_DONE]

    assert await center.resume_interrupted() == 1
    assert len(_polls(ctx)) == 3 and all(rid in c for c in _polls(ctx))
    assert not any("@@launch" in c for c in ctx.commands)  # nie ein zweiter Start
    assert all(b == {"h1": "security"} for b in ctx.busy_seen) and center._busy == {}
    [run] = await _runs(ctx)
    assert (run.status, run.summary, run.upgraded) == ("ok", "2 Paket(e) aktualisiert", 2)
    assert ctx.audits[-1]["action"] == "shield.updates_security" and ctx.audits[-1]["correlation_id"] == rid
    [note] = ctx.notes
    assert note.title == "Sicherheitsupdates auf Raspberry Pi: fertig"
    assert note.body == "2 Paket(e) aktualisiert\nDas Dashboard wurde währenddessen neu gestartet."
    # Mit Server-Bezug, sonst kann ein Wartungsfenster die Meldung nie stummschalten.
    assert note.payload == {"notification_type": "shield.update_result", "path": "/ext/shield/soc?tab=updates", "tags": ["package"], "host_id": "h1"}
    assert (await center.overview(show_output=True))["hosts"][0]["status"]["security_count"] == 0  # neu geprueft
    await engine.dispose()


@pytest.mark.asyncio
async def test_the_server_counts_as_busy_while_a_resume_is_still_waiting(monkeypatch):
    """In der Wartezeit vor dem Wiederaufnehmen darf kein zweiter Lauf starten."""
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "RESUME_DELAY_S", 0.3)
    engine, ctx, center = await _center()
    rid = "upd_0123456789abcdef"
    await _add_running(ctx, rid, remote_id=rid)
    ctx.polls = [POLL_DONE]
    task = asyncio.ensure_future(center.resume_interrupted())
    await asyncio.sleep(0.1)
    assert center._busy == {"h1": "security"} and not ctx.commands
    assert (await center.execute(ctx._host, "all", command="x", trigger="manual"))[1] == patching.BUSY_MESSAGE
    assert await task == 1
    assert center._busy == {} and [r.status for r in await _runs(ctx)] == ["ok"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_resume_without_a_run_on_the_server_or_without_the_server_marks_it_aborted():
    engine, ctx, center = await _center()
    await _add_running(ctx, "upd_1111111111111111", remote_id="upd_1111111111111111")
    await _add_running(ctx, "upd_2222222222222222", remote_id="upd_2222222222222222", host_id="weg")
    await _add_running(ctx, "upd_3333333333333333", mode="reboot")  # ohne remote_id: macht abort_interrupted_runs
    ctx.polls = [POLL_UNKNOWN]

    assert await center.resume_interrupted() == 2
    polls = _polls(ctx)
    assert len(polls) == 2 and all("upd_1111111111111111" in cmd for cmd in polls)
    runs = {r.id: r for r in await _runs(ctx)}
    missing = runs["upd_1111111111111111"]
    assert (missing.status, missing.summary) == ("error", "Der Update-Lauf wurde auf dem Server nicht gefunden.")
    deleted = runs["upd_2222222222222222"]
    assert (deleted.status, deleted.summary) == ("error", ABORTED_BY_RESTART)
    assert runs["upd_3333333333333333"].status == "running"
    assert [n.title for n in ctx.notes] == ["Sicherheitsupdates auf Raspberry Pi: fehlgeschlagen"]
    assert center._busy == {}

    assert await center.abort_interrupted_runs() == 1
    runs = {r.id: r for r in await _runs(ctx)}
    assert runs["upd_3333333333333333"].status == "error"
    hidden = {row["id"]: row["summary"] for row in (await center.overview(show_output=False))["runs"]}
    assert hidden[missing.id].startswith("Der Update-Lauf wurde auf dem Server nicht gefunden.")
    assert hidden[deleted.id] == hidden["upd_3333333333333333"]
    assert "Neustart von Nodvard Deck" in hidden[deleted.id]
    await engine.dispose()


# --- Zeilen vom Server stehen nur im Ergebnis der Aktion --------------------------

SERVER_LINE = "E: Unable to locate package GEHEIM-AUS-DER-AUSGABE"
POLL_FAILED = f"@@rc=100\n@@summary\n@@tail\n{SERVER_LINE}\n@@upgrade-done\n"
PUBLIC_FAILURE = "Fehlgeschlagen (Rückgabecode 100). Einzelheiten stehen in der Update-Zentrale."


@pytest.mark.parametrize("line", [ABORTED_BY_RESTART, "Der Update-Lauf wurde auf dem Server nicht gefunden."])
async def test_failed_update_output_cannot_determine_the_hidden_reason(line):
    engine, ctx, center = await _center()
    try:
        ctx.polls = [f"@@rc=100\n@@summary\n@@tail\n{line}\n"]
        await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
        [detail] = (await center.overview(show_output=True))["runs"]
        assert detail["status"] == "error" and detail["summary"] == line
        [hidden] = (await center.overview(show_output=False))["runs"]
        assert hidden["summary"] == "Update fehlgeschlagen."
    finally:
        await engine.dispose()


def _nothing_from_the_server(ctx, secret="GEHEIM-AUS-DER-AUSGABE"):
    """Protokoll (Audit) und Meldungen (Push) tragen keine Zeile vom Server."""
    for row in ctx.audits:
        assert secret not in (row["reason"] or "") and secret not in str(row["detail"])
    for note in ctx.notes:
        assert secret not in note.title and secret not in note.body


@pytest.mark.asyncio
async def test_a_failed_update_keeps_the_server_line_in_the_result_but_not_in_the_log():
    engine, ctx, center = await _center()
    ctx.polls = [POLL_FAILED]
    ok, summary, out, rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert (ok, rc) == (False, 100)
    assert summary == SERVER_LINE and "GEHEIM-AUS-DER-AUSGABE" in out, "das Ergebnis der Aktion bleibt vollstaendig"
    [row] = ctx.audits
    assert row["outcome"] == "failure" and row["reason"] == f"Alle Updates auf Raspberry Pi: {PUBLIC_FAILURE}"
    _nothing_from_the_server(ctx)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_start_error_line_is_not_written_to_the_log():
    engine, ctx, center = await _center()
    ctx.launch_reply = "@@launch\nmkdir: cannot create directory '/var/lib/nexus-updates': GEHEIM-AUS-DER-AUSGABE\n@@nopid\n"
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert not ok and "GEHEIM-AUS-DER-AUSGABE" in summary
    assert ctx.audits[-1]["reason"] == (
        "Alle Updates auf Raspberry Pi: Update-Lauf konnte nicht gestartet werden. Einzelheiten stehen in der Update-Zentrale."
    )
    _nothing_from_the_server(ctx)
    await engine.dispose()


class _FailingReboot(_Ctx):
    async def _run(self, host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "shutdown -r" in command:
            self.commands.append(command)
            return SimpleNamespace(exit_code=1, stdout="Failed to connect to bus: GEHEIM-AUS-DER-AUSGABE", stderr="", duration_ms=5)
        return await super()._run(host, command, timeout_s, terminal_controls=terminal_controls)


@pytest.mark.asyncio
async def test_a_failed_reboot_keeps_the_server_line_in_the_result_but_not_in_the_log():
    engine, ctx, center = await _center(_FailingReboot)
    ok, summary, _out, rc = await center.execute(ctx._host, "reboot", command=up.REBOOT_COMMAND, trigger="manual")
    assert (ok, rc) == (False, 1) and "GEHEIM-AUS-DER-AUSGABE" in summary
    assert ctx.audits[-1]["reason"] == "Neustart auf Raspberry Pi: Neustart fehlgeschlagen. Einzelheiten stehen in der Update-Zentrale."
    _nothing_from_the_server(ctx)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_failure_reported_after_a_dashboard_restart_names_no_server_line():
    engine, ctx, center = await _center()
    rid = "upd_0123456789abcdef"
    await _add_running(ctx, rid, remote_id=rid)
    ctx.polls = [POLL_FAILED]
    assert await center.resume_interrupted() == 1
    [note] = ctx.notes
    assert note.title == "Sicherheitsupdates auf Raspberry Pi: fehlgeschlagen"
    assert note.body == f"{PUBLIC_FAILURE}\nDas Dashboard wurde währenddessen neu gestartet."
    _nothing_from_the_server(ctx)
    [run] = await _runs(ctx)
    assert run.summary == SERVER_LINE, "die Update-Zentrale selbst zeigt den Lauf weiter vollstaendig"
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_failure_found_after_the_wait_limit_names_no_server_line(monkeypatch):
    from nodvard_deck_ext_shield import patching

    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    monkeypatch.setattr(patching, "LATE_FOLLOW_S", 3600)
    engine, ctx, center = await _center()
    ctx.center = center
    ctx.polls = [POLL_RUNNING, POLL_RUNNING, POLL_FAILED]
    ok, summary, _out, _rc = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="manual")
    assert not ok and "noch weiterlaufen" in summary
    await asyncio.gather(*center._late)
    [note] = ctx.notes
    assert note.title == "Alle Updates auf Raspberry Pi: fehlgeschlagen"
    assert note.body == f"{PUBLIC_FAILURE}\nDer Lauf hat länger gedauert, als das Dashboard gewartet hat."
    _nothing_from_the_server(ctx)
    await engine.dispose()


@pytest.mark.asyncio
async def test_the_automatic_run_reports_a_failure_without_the_server_line():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update"})
    center = UpdateCenter(ctx, Defender(ctx))
    ctx.polls = [POLL_RUNNING, POLL_FAILED]
    assert await _run_job_handler(center.auto_update) == {"hosts": 1, "failed": 1}
    [note] = ctx.notes
    assert note.title == "Automatische Updates: 1 Server, 1 Fehler"
    assert note.body == f"- Raspberry Pi: FEHLGESCHLAGEN – {PUBLIC_FAILURE}"
    _nothing_from_the_server(ctx)
    await engine.dispose()


async def _run_job_handler(handler, trigger="schedule"):
    from nodvard_sdk.context import _JOB_TRIGGER

    token = _JOB_TRIGGER.set(trigger)
    try:
        return await handler()
    finally:
        _JOB_TRIGGER.reset(token)


@pytest.mark.asyncio
async def test_scheduled_auto_update_restarts_dashboard_last():
    """Der Dashboard-Server kommt zuletzt. Beim Zeitplanlauf startet er erst nach der Zusammenfassung neu."""
    import re

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter
    from nodvard_sdk import Host

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update", "auto_reboot": True})
    ctx._host = Host(id="h1", name="pi", display_name="Raspberry Pi", address="10.0.0.2", tags=["auto-update", "dashboard"])
    pve2 = Host(id="h2", name="pve2", display_name="pve2", address="10.0.0.3", tags=["auto-update"])
    ctx.hosts.list = lambda tag=None: _hosts(ctx._host, pve2)
    events: list[tuple[str, str]] = []
    run_orig, notify_orig = ctx.exec.run, ctx.notify.send

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "@@pm" in command:
            events.append(("check", host.id))
        if "shutdown" in command:
            events.append(("reboot", host.id))
        if "docker inspect" in command:  # Docker antwortet und kennt den Container nicht: ein anderer Server
            return SimpleNamespace(exit_code=0, stdout="@@other\n", stderr="", duration_ms=1)
        res = await run_orig(host, command, timeout_s)
        if "@@pm" in command:  # beide Server brauchen einen Neustart
            res.stdout = re.sub(r"@@reboot\n\w+", "@@reboot\nyes\nlinux-image-6.1.0-26-amd64", res.stdout)
        return res

    async def notify(n):
        events.append(("notify", n.title))
        await notify_orig(n)

    ctx.exec.run, ctx.notify.send = run, notify
    res = await _run_job_handler(UpdateCenter(ctx, Defender(ctx)).auto_update)

    assert res == {"hosts": 2, "failed": 0}
    checks = [h for kind, h in events if kind == "check"]
    assert checks.index("h2") < checks.index("h1")  # der Dashboard-Server kommt zuletzt
    effects = [e for e in events if e[0] != "check"]
    await engine.dispose()
    assert effects == [
        ("reboot", "h2"),
        ("notify", "Automatische Updates: 2 Server"),
        ("reboot", "h1"),
        ("notify", "Automatische Updates: Neustart von Raspberry Pi"),
    ]
    assert "Neustart folgt nach dieser Meldung (hier läuft das Dashboard)" in ctx.notes[0].body
    assert ctx.notes[-1].payload["host_id"] == "h1" and "Dashboard" in ctx.notes[-1].body


@pytest.mark.asyncio
async def test_auto_update_never_reboots_a_server_from_the_no_reboot_list():
    """Updates kommen auch dort, nur der Neustart fällt weg; die Meldung sagt, dass einer nötig ist. Der Name zählt
    wie bei den System-Warnungen ohne Groß-/Kleinschreibung, auch der Anzeigename."""
    import re

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter
    from nodvard_sdk import Host

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update", "auto_reboot": True,
                    "auto_reboot_skip_hosts": [" NAS-Box ", ""]})
    ctx._host = Host(id="h1", name="pve1", display_name="pve1", address="10.0.0.2", tags=["auto-update"])
    nas = Host(id="h2", name="nas", display_name="nas-box", address="10.0.0.3", tags=["auto-update"])
    ctx.hosts.list = lambda tag=None: _hosts(ctx._host, nas)
    reboots: list[str] = []
    run_orig = ctx.exec.run

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "shutdown" in command:
            reboots.append(host.id)
        res = await run_orig(host, command, timeout_s)
        if "@@pm" in command:  # beide Server brauchen einen Neustart
            res.stdout = re.sub(r"@@reboot\n\w+", "@@reboot\nyes\nlinux-image-6.1.0-26-amd64", res.stdout)
        return res

    ctx.exec.run = run
    center = UpdateCenter(ctx, Defender(ctx))
    res = await _run_job_handler(center.auto_update)

    assert res == {"hosts": 2, "failed": 0}
    assert reboots == ["h1"]
    body = ctx.notes[0].body
    assert "- nas-box: " in body and "Neustart nötig, für diesen Server aber ausgeschaltet – bitte selbst neu starten." in body
    assert (await center.overview(show_output=True))["config"]["auto_reboot_skip"] == ["nas-box"]
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_reply", ["@@unknown\n", "", RuntimeError("Zeitüberschreitung"), TimeoutError()])
async def test_auto_update_treats_an_unknown_server_like_the_dashboard_host(probe_reply):
    """Ist nicht feststellbar, ob das Dashboard auf dem Server läuft (Docker nur mit sudo erreichbar, kein Docker, nicht
    erreichbar), gilt das nicht als "anderer Server": Er kommt zuletzt, und sein Neustart folgt erst nach der Zusammenfassung.
    Nur wo Docker antwortet und den Container nicht kennt, startet der Server sofort neu."""
    import re

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter
    from nodvard_sdk import Host

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update", "auto_reboot": True})
    ctx._host = Host(id="h1", name="pi", display_name="Raspberry Pi", address="10.0.0.2", tags=["auto-update"])
    pve2 = Host(id="h2", name="pve2", display_name="pve2", address="10.0.0.3", tags=["auto-update"])
    ctx.hosts.list = lambda tag=None: _hosts(ctx._host, pve2)
    events: list[tuple[str, str]] = []
    run_orig, notify_orig = ctx.exec.run, ctx.notify.send

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "@@pm" in command:
            events.append(("check", host.id))
        if "shutdown" in command:
            events.append(("reboot", host.id))
        if "docker inspect" in command:  # h1: nicht feststellbar, h2: Docker antwortet, den Container gibt es dort nicht
            if host.id == "h2":
                return SimpleNamespace(exit_code=0, stdout="@@other\n", stderr="", duration_ms=1)
            if isinstance(probe_reply, Exception):
                raise probe_reply
            return SimpleNamespace(exit_code=0, stdout=probe_reply, stderr="", duration_ms=1)
        res = await run_orig(host, command, timeout_s)
        if "@@pm" in command:  # beide Server brauchen einen Neustart
            res.stdout = re.sub(r"@@reboot\n\w+", "@@reboot\nyes\nlinux-image-6.1.0-26-amd64", res.stdout)
        return res

    async def notify(n):
        events.append(("notify", n.title))
        await notify_orig(n)

    ctx.exec.run, ctx.notify.send = run, notify
    res = await _run_job_handler(UpdateCenter(ctx, Defender(ctx)).auto_update)

    assert res == {"hosts": 2, "failed": 0}
    checks = [h for kind, h in events if kind == "check"]
    assert checks.index("h2") < checks.index("h1")  # der nicht eindeutig andere Server kommt zuletzt
    assert [e for e in events if e[0] != "check"] == [
        ("reboot", "h2"),  # Docker sagt sicher "anderer Server": Neustart sofort
        ("notify", "Automatische Updates: 2 Server"),
        ("reboot", "h1"),  # nicht feststellbar: der Neustart wird nur verschoben, er fällt nicht weg
        ("notify", "Automatische Updates: Neustart von Raspberry Pi"),
    ]
    assert "Neustart folgt nach dieser Meldung (ob hier das Dashboard läuft, ließ sich nicht prüfen)" in ctx.notes[0].body
    assert "(hier läuft das Dashboard)" not in ctx.notes[0].body  # nichts behaupten, was niemand weiß
    assert "Ob hier das Dashboard läuft, ließ sich nicht prüfen" in ctx.notes[-1].body
    await engine.dispose()


@pytest.mark.asyncio
async def test_the_sure_dashboard_host_reboots_after_the_unclear_ones():
    """Startet der sichere Dashboard-Server neu, endet die Schleife: Er kommt deshalb auch hinter die unklaren Server."""
    import re

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter
    from nodvard_sdk import Host

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update", "auto_reboot": True})
    ctx._host = Host(id="h1", name="deck", display_name="Deck", address="10.0.0.2", tags=["auto-update", "dashboard"])
    unclear = Host(id="h2", name="nas", display_name="NAS", address="10.0.0.3", tags=["auto-update"])
    other = Host(id="h3", name="pve", display_name="PVE", address="10.0.0.4", tags=["auto-update"])
    ctx.hosts.list = lambda tag=None: _hosts(ctx._host, unclear, other)
    reboots: list[str] = []
    run_orig = ctx.exec.run

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "shutdown" in command:
            reboots.append(host.id)
        if "docker inspect" in command:
            reply = "@@other\n" if host.id == "h3" else "@@unknown\n"
            return SimpleNamespace(exit_code=0, stdout=reply, stderr="", duration_ms=1)
        res = await run_orig(host, command, timeout_s)
        if "@@pm" in command:
            res.stdout = re.sub(r"@@reboot\n\w+", "@@reboot\nyes\nlinux-image-6.1.0-26-amd64", res.stdout)
        return res

    ctx.exec.run = run
    res = await _run_job_handler(UpdateCenter(ctx, Defender(ctx)).auto_update)

    assert res == {"hosts": 3, "failed": 0}
    assert reboots == ["h3", "h2", "h1"]
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("polls", "wait_limit", "tags"), [
    ([POLL_RUNNING, POLL_FAILED], None, ["auto-update"]),
    ([POLL_RUNNING, POLL_LOST, POLL_LOST], None, ["auto-update"]),
    ([POLL_RUNNING], 0, ["auto-update"]),
    ([POLL_RUNNING, POLL_FAILED], None, ["auto-update", "dashboard"]),
], ids=["fehlgeschlagen", "verloren", "wartezeit", "dashboard-server"])
async def test_auto_update_never_reboots_after_an_unclean_run(monkeypatch, polls, wait_limit, tags):
    """Ein Neustart auf einen halben oder noch laufenden Lauf kann die Paketverwaltung beschädigen."""
    import re

    from nodvard_deck_ext_shield import patching
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    if wait_limit is not None:
        monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", wait_limit)
    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update", "auto_reboot": True})
    ctx._host.tags = tags
    ctx.polls = polls
    run_orig = ctx.exec.run

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "docker inspect" in command:
            return SimpleNamespace(exit_code=0, stdout="@@other\n", stderr="", duration_ms=1)
        res = await run_orig(host, command, timeout_s)
        if "@@pm" in command:
            res.stdout = re.sub(r"@@reboot\n\w+", "@@reboot\nyes\nlinux-image-6.1.0-26-amd64", res.stdout)
        return res

    ctx.exec.run = run
    center = UpdateCenter(ctx, Defender(ctx))
    res = await _run_job_handler(center.auto_update)
    await asyncio.gather(*center._late)

    assert res == {"hosts": 1, "failed": 1}
    assert not any("shutdown" in c for c in ctx.commands)
    [note] = ctx.notes
    assert "Neustart nötig, aber ausgelassen, weil das letzte Update nicht sauber durchgelaufen ist" in note.body
    await engine.dispose()


def _pending_reboot(ctx):
    import re

    run_orig = ctx.exec.run

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "docker inspect" in command:
            return SimpleNamespace(exit_code=0, stdout="@@other\n", stderr="", duration_ms=1)
        res = await run_orig(host, command, timeout_s)
        if "@@pm" in command:
            res.stdout = re.sub(r"@@reboot\n\w+", "@@reboot\nyes\nlinux-image-6.1.0-26-amd64", res.stdout)
        return res

    ctx.exec.run = run


@pytest.fixture
def update_job_modules():
    from nodvard_deck_ext_shield import defender, defender_api, patching

    return defender, defender_api, patching


@pytest.fixture
async def manual_update_job(update_job_modules, monkeypatch, db_session):
    from unittest.mock import AsyncMock, Mock

    from nodvard_deck.ext.context import ActionsHandle, _PermissionChecker
    from nodvard_deck.ext.runtime import ExtensionRuntime

    defender, defender_api, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "all"})
    ctx.scheduler = SimpleNamespace(register_job=AsyncMock(), validate_schedule=Mock())
    ctx.actions = ActionsHandle(_PermissionChecker("shield", ["hosts.execute"]), "shield", ExtensionRuntime(), None)
    for spec in defender_api.ACTION_SPECS:
        ctx.actions.register(spec)
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    monkeypatch.setattr(center, "schedule_catch_up", Mock())

    async def register():
        await defender_api.register_jobs(ctx, center._defender, center)
        return next(call.args[0].handler for call in reversed(ctx.scheduler.register_job.await_args_list)
                    if call.args[0].id == "defender-updates-auto")

    try:
        yield ctx, center, register
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("autonomy", ["full", "propose"])
@pytest.mark.parametrize("deck_first", [True, False])
async def test_manual_update_job_orders_hosts_and_waits_only_for_immediate_actions(
    manual_update_job, db_session, monkeypatch, autonomy, deck_first,
):
    from unittest.mock import AsyncMock

    from nodvard_deck.core import gate
    from nodvard_deck.models import Host as HostRecord
    from nodvard_deck.services.settings import set_global
    from nodvard_sdk import ActionResult

    ctx, _, register = manual_update_job
    deck = ctx._host.model_copy(update={"tags": ["auto-update", "dashboard"]})
    remote = ctx._host.model_copy(update={"id": "h2", "name": "remote", "display_name": "Remote"})
    hosts = (deck, remote) if deck_first else (remote, deck)
    ctx.hosts.list = lambda tag=None: _hosts(*hosts)
    db_session.add_all([HostRecord(id=h.id, name=h.name, address=h.address) for h in (deck, remote)])
    await set_global(db_session, "autonomy.mode", autonomy)
    await set_global(db_session, "autonomy.max_risk", "medium")
    await db_session.commit()
    events = []
    action_ids = []

    async def execute(request):
        events.append(("start", request.host_ref))
        return ActionResult(success=request.host_ref == deck.id)

    monkeypatch.setattr(gate, "find_executor", AsyncMock(return_value=SimpleNamespace(execute=execute)))
    propose = ctx.actions.propose

    async def observe(request, **kwargs):
        events.append(("proposal", request.host_ref))
        decision = await propose(request, **kwargs)
        events.append((decision.status.value, request.host_ref))
        action_ids.append(decision.action_id)
        return decision

    monkeypatch.setattr(ctx.actions, "propose", observe)
    handler = await register()
    result = await asyncio.wait_for(_run_job_handler(handler, "manual"), timeout=5)
    job_events = events.copy()
    for action_id in action_ids:
        await gate.wait_for_action(action_id, timeout=5)
    if autonomy == "full":
        assert job_events == [("proposal", "h2"), ("start", "h2"), ("failed", "h2"),
                              ("proposal", "h1"), ("start", "h1"), ("succeeded", "h1")]
        assert result == {"hosts": 2, "failed": 1}
    else:
        assert job_events == [("proposal", "h2"), ("proposed", "h2"), ("proposal", "h1"), ("proposed", "h1")]
        assert result == {"hosts": 2, "failed": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("poll_result", [POLL_DONE, POLL_FAILED], ids=["fertig", "fehlgeschlagen"])
async def test_update_action_keeps_result_and_reboot_approval(update_job_modules, monkeypatch, late, poll_result):
    from unittest.mock import AsyncMock

    _, _, patching = update_job_modules
    engine, ctx, center = await _center()
    ctx.actions = SimpleNamespace(finish_interrupted=AsyncMock(return_value=True))
    ctx.polls = [POLL_RUNNING, poll_result] if late else [poll_result]
    if late:
        monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    try:
        result = await center.execute_action(
            ctx._host, "all", command=up.upgrade_command("apt", "all"),
            plan=up.upgrade_args("apt", "all", []), action_id="a1", defer_reboot=True,
        )
        if late:
            assert not result.success and result.detail == {"outcome_pending": True}
        else:
            assert result.success is (poll_result == POLL_DONE)
        await asyncio.gather(*center._late)

        [record] = await _runs(ctx)
        assert record.action_id == "a1" and record.status == ("ok" if poll_result == POLL_DONE else "error")
        assert record.late_until is None and not center.busy(ctx._host.id)
        assert await patching.load_baseline(ctx, ctx._host.id, patching.REBOOT_APPROVAL) == {"required": True}
        if late:
            ctx.actions.finish_interrupted.assert_awaited_once()
            action_id, finished = ctx.actions.finish_interrupted.await_args.args
            assert action_id == "a1" and finished.success is (poll_result == POLL_DONE)
            assert finished.exit_code == (0 if poll_result == POLL_DONE else 100)
            assert record.action_result is None
        else:
            assert record.action_result == result.model_dump(mode="json")
            ctx.actions.finish_interrupted.assert_not_awaited()
        assert sum("@@launch" in command for command in ctx.commands) == 1
    finally:
        for task in list(center._late):
            task.cancel()
        await asyncio.gather(*center._late, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("second_start", ["job", "bulk", "single"])
async def test_overlapping_update_proposals_create_one_open_action(
    update_job_modules, manual_update_job, db_session, monkeypatch, second_start,
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_deck.models import Host as HostRecord
    from nodvard_sdk import Actor

    _, defender_api, _ = update_job_modules
    ctx, center, register = manual_update_job
    db_session.add(HostRecord(id=ctx._host.id, name=ctx._host.name, address=ctx._host.address))
    await db_session.commit()
    first_entered, release = asyncio.Event(), asyncio.Event()
    propose = ctx.actions.propose

    async def pause_first(request, **kwargs):
        if not first_entered.is_set():
            first_entered.set()
            await release.wait()
        return await propose(request, **kwargs)

    monkeypatch.setattr(ctx.actions, "propose", pause_first)
    first = asyncio.create_task(_run_job_handler(await register(), "manual"))
    try:
        await asyncio.wait_for(first_entered.wait(), timeout=5)
        if second_start == "job":
            result = await asyncio.wait_for(_run_job_handler(await register(), "manual"), timeout=5)
            assert result == {"hosts": 1, "failed": 0}
        else:
            ctx.api = SimpleNamespace(current_actor=lambda: Actor.extension("shield"),
                                      require_permission=lambda permission: lambda: None)
            _, manage = defender_api.build_routers(ctx, center._defender, center)
            app = FastAPI()
            app.include_router(manage)
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                path = "/defender/updates/propose-all" if second_start == "bulk" else f"/defender/hosts/{ctx._host.id}/upgrade"
                response = await asyncio.wait_for(client.post(path, json={"mode": "all"}), timeout=5)
            if second_start == "bulk":
                assert response.status_code == 200
                assert response.json()["counts"]["skipped"] == 1
            else:
                assert response.status_code == 409
    finally:
        release.set()
        await asyncio.wait_for(first, timeout=5)
    actions = await ctx.actions.list()
    assert len(actions) == 1
    [action] = actions
    assert action.host_id == ctx._host.id and action.status == "proposed"


@pytest.mark.asyncio
async def test_single_upgrade_conflicts_with_a_pending_job_proposal(update_job_modules, manual_update_job, db_session):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_deck.models import Host as HostRecord
    from nodvard_sdk import Actor

    _, defender_api, _ = update_job_modules
    ctx, center, register = manual_update_job
    db_session.add(HostRecord(id=ctx._host.id, name=ctx._host.name, address=ctx._host.address))
    await db_session.commit()
    await _run_job_handler(await register(), "manual")
    [original] = await ctx.actions.list()
    assert original.status == "proposed"
    ctx.api = SimpleNamespace(current_actor=lambda: Actor.extension("shield"),
                              require_permission=lambda permission: lambda: None)
    _, manage = defender_api.build_routers(ctx, center._defender, center)
    app = FastAPI()
    app.include_router(manage)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/defender/hosts/{ctx._host.id}/upgrade", json={"mode": "security"})

    assert response.status_code == 409
    assert "wartet schon auf Freigabe" in response.json()["detail"]
    [remaining] = await ctx.actions.list()
    assert remaining.id == original.id


@pytest.mark.asyncio
@pytest.mark.parametrize("open_status", ["proposed", "approved", "executing"])
async def test_manual_job_finds_open_upgrade_behind_newer_actions(
    update_job_modules, manual_update_job, db_session, open_status,
):
    from datetime import timedelta

    from sqlalchemy import select

    from nodvard_deck.models import Action, Host as HostRecord

    _, defender_api, _ = update_job_modules
    ctx, _, register = manual_update_job
    host_id = ctx._host.id
    db_session.add_all([HostRecord(id=host_id, name=ctx._host.name, address=ctx._host.address),
                        HostRecord(id="h2", name="anderer", address="10.0.0.3")])
    await db_session.flush()
    now = datetime.now(UTC)

    def row(host, kind, status, created_at, expires_at=None):
        return Action(ext_id="shield", action_type=kind, host_id=host, status=status, created_at=created_at,
                      expires_at=expires_at, proposed_by_type="extension", proposed_by_id="shield", reason="Test")

    upgrade = defender_api.ACTION_UPGRADE
    expired = now - timedelta(minutes=5)
    original = row(host_id, upgrade, open_status, now - timedelta(days=1),
                   None if open_status == "proposed" else expired)
    db_session.add(original)
    newer_per_kind = 201
    for i in range(newer_per_kind):
        db_session.add_all([
            row("h2", upgrade, "proposed", now),
            row(host_id, defender_api.ACTION_REBOOT, "proposed", now),
            row(host_id, upgrade, "succeeded", now),
            row(host_id, upgrade, "proposed", now - timedelta(seconds=i), expired),
        ])
    await db_session.commit()

    assert await _run_job_handler(await register(), "manual") == {"hosts": 1, "failed": 0}
    matching = await db_session.scalars(select(Action).where(Action.host_id == host_id, Action.action_type == upgrade))
    assert len(matching.all()) == 2 * newer_per_kind + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("first_from_job", [True, False])
async def test_job_and_update_center_share_the_upgrade_retry_limit(
    update_job_modules, manual_update_job, db_session, first_from_job,
):
    from nodvard_deck.core import flap
    from nodvard_deck.models import Host as HostRecord
    from nodvard_sdk import ActionStatus, Actor

    _, defender_api, _ = update_job_modules
    ctx, center, _ = manual_update_job
    db_session.add(HostRecord(id=ctx._host.id, name=ctx._host.name, address=ctx._host.address))
    await db_session.commit()
    commands = defender_api.ActionCommands(center._defender)

    async def propose(mode, from_job):
        decision, _ = await commands.propose_upgrade(
            ctx, center, ctx._host, mode, Actor.extension("shield"), wait_s=None, from_job=from_job,
        )
        return decision

    await center.check_host(ctx._host)
    for attempt in range(flap.MAX_COUNT):
        decision = await propose("all", first_from_job if attempt % 2 == 0 else not first_from_job)
        assert decision.status == ActionStatus.PROPOSED

    for from_job in (True, False):
        decision = await propose("all", from_job)
        assert (decision.status, decision.rule) == (ActionStatus.DENIED, "flap_limit")
    assert (await propose("security", True)).status == ActionStatus.PROPOSED


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_result", [POLL_DONE, POLL_FAILED], ids=["fertig", "fehlgeschlagen"])
async def test_check_started_during_update_keeps_reboot_approval(update_job_modules, monkeypatch, poll_result):
    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    ctx.polls = [poll_result]
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    polling, finish_update = asyncio.Event(), asyncio.Event()
    probing, finish_check = asyncio.Event(), asyncio.Event()
    original_run = ctx.exec.run
    close_run = center._close_run
    saved = asyncio.Event()
    updated = False
    rebooted = False

    async def close(*args, **kwargs):
        result = await close_run(*args, **kwargs)
        saved.set()
        return result

    monkeypatch.setattr(center, "_close_run", close)

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        nonlocal updated
        if "@@running" in command:
            polling.set()
            await finish_update.wait()
            updated = True
        if "@@pm" in command:
            data = APT_STATUS if updated else DOCKER_STATUS
            if not updated or rebooted:
                data = data.replace("6.8.12-10-pve\n", "")
            return SimpleNamespace(exit_code=0, stdout=data, stderr="", duration_ms=1)
        if "docker inspect" in command:
            probing.set()
            await finish_check.wait()
            return SimpleNamespace(exit_code=0, stdout="@@other\n", stderr="", duration_ms=1)
        return await original_run(host, command, timeout_s, terminal_controls=terminal_controls)

    ctx.exec.run = run
    command = up.upgrade_command("apt", "all", [])
    update = asyncio.create_task(center.execute(ctx._host, "all", command=command, trigger="manual", defer_reboot=True))
    check = None
    try:
        await asyncio.wait_for(polling.wait(), timeout=5)
        check = asyncio.create_task(center.check_host(ctx._host))
        await asyncio.wait_for(probing.wait(), timeout=5)
        finish_update.set()
        await asyncio.wait_for(saved.wait(), timeout=5)
        finish_check.set()
        assert (await asyncio.wait_for(check, timeout=5))["reboot_required"] is False
        ok, *_ = await asyncio.wait_for(update, timeout=5)
        assert ok is (poll_result == POLL_DONE)
        assert await patching.load_baseline(ctx, ctx._host.id, patching.REBOOT_APPROVAL)

        rebooted = True
        assert (await center.check_host(ctx._host))["reboot_required"] is False
        assert await patching.load_baseline(ctx, ctx._host.id, patching.REBOOT_APPROVAL) is None
    finally:
        finish_update.set()
        finish_check.set()
        await asyncio.gather(*(task for task in (update, check) if task is not None), return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
async def test_reboot_approval_outlives_check_started_during_late_follow(update_job_modules, monkeypatch):
    from datetime import timedelta

    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    host_id = ctx._host.id
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(defender, "_now", lambda: now)
    try:
        await patching.save_baseline(ctx, host_id, patching.REBOOT_APPROVAL, {"required": True})
        async with ctx.db.session() as db:
            db.add(patching.UpdateRunRecord(id="upd1", host_id=host_id, host_name=ctx._host.name, mode="all", trigger="manual",
                                           status="error", started_at=now, finished_at=now, late_until=now + timedelta(seconds=60)))
        check_started = now + timedelta(seconds=30)
        await center._clear_reboot_approval(host_id, check_started)
        assert await patching.load_baseline(ctx, host_id, patching.REBOOT_APPROVAL)

        now += timedelta(seconds=60)
        await center._end_late("upd1")
        [run] = await _runs(ctx)
        assert run.late_until is None and run.error_kind == "no_reply"
        [hidden] = (await center.overview(show_output=False))["runs"]
        assert "Ausgang ist unklar" in hidden["summary"]
        await center._clear_reboot_approval(host_id, check_started)
        assert await patching.load_baseline(ctx, host_id, patching.REBOOT_APPROVAL)

        await center._clear_reboot_approval(host_id, now + timedelta(seconds=1))
        assert await patching.load_baseline(ctx, host_id, patching.REBOOT_APPROVAL) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("last_poll", [POLL_DONE, POLL_FAILED, POLL_RUNNING], ids=["fertig", "fehlgeschlagen", "abgelaufen"])
@pytest.mark.parametrize("save_mode", ["db-bereit", "db-ausfall", "commit-verzoegert"])
async def test_check_started_after_late_deadline_keeps_approval_until_saved(
    update_job_modules, monkeypatch, last_poll, save_mode,
):
    from datetime import timedelta
    from sqlite3 import OperationalError

    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    ctx.polls = [POLL_RUNNING, last_poll]
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(defender, "_now", lambda: now)
    monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    last_request, finish_poll = asyncio.Event(), asyncio.Event()
    check_started, finish_check = asyncio.Event(), asyncio.Event()
    saving, finish_save = asyncio.Event(), asyncio.Event()
    saved = asyncio.Event()
    saving_db, retrying, finish_retry = asyncio.Event(), asyncio.Event(), asyncio.Event()
    run, close_run, end_late = ctx.exec.run, center._close_run, center._end_late
    session = ctx.db.session
    late = None
    check = None
    fresh = False

    @asynccontextmanager
    async def delay_save():
        writing = asyncio.current_task() is late and saving.is_set()
        if writing and save_mode == "db-ausfall" and saving_db.is_set():
            retrying.set()
            await finish_retry.wait()
        async with session() as db:
            yield db
            if writing and not saving_db.is_set():
                saving_db.set()
                if save_mode == "db-ausfall":
                    raise OperationalError("Datenbank vorübergehend nicht verfügbar")
                await finish_retry.wait()

    async def remote(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "@@running" in command and len(ctx.polls) == 1:
            last_request.set()
            await finish_poll.wait()
        if "@@pm" in command and asyncio.current_task() is check:
            check_started.set()
            await finish_check.wait()
            return SimpleNamespace(exit_code=0, stdout=APT_STATUS.replace("6.8.12-10-pve\n", ""), stderr="")
        result = await run(host, command, timeout_s, terminal_controls=terminal_controls)
        if "@@pm" in command and fresh:
            result.stdout = result.stdout.replace("6.8.12-10-pve\n", "")
        return result

    async def pause_save(run_id, result, output, **kwargs):
        if not result.timed_out:
            saving.set()
            await finish_save.wait()
        closed = await close_run(run_id, result, output, **kwargs)
        if not result.timed_out:
            saved.set()
        return closed

    async def pause_end(run_id, **kwargs):
        saving.set()
        await finish_save.wait()
        closed = await end_late(run_id, **kwargs)
        saved.set()
        return closed

    ctx.exec.run = remote
    monkeypatch.setattr(center, "_close_run", pause_save)
    monkeypatch.setattr(center, "_end_late", pause_end)
    if save_mode != "db-bereit":
        ctx.db.session = delay_save
    try:
        ok, *_ = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"),
                                      trigger="manual", defer_reboot=True)
        assert not ok
        await asyncio.wait_for(last_request.wait(), timeout=5)
        [late] = center._late
        [record] = await _runs(ctx)
        now = record.late_until + timedelta(seconds=1)
        if save_mode == "commit-verzoegert":
            finish_poll.set()
            finish_save.set()
            await asyncio.wait_for(saving_db.wait(), timeout=5)
            now += timedelta(seconds=1)
        closing_at = now
        check = asyncio.create_task(center.check_host(ctx._host))
        await asyncio.wait_for(check_started.wait(), timeout=5)
        finish_poll.set()
        await asyncio.wait_for(saving.wait(), timeout=5)
        if save_mode == "db-ausfall":
            finish_save.set()
            await asyncio.wait_for(saving_db.wait(), timeout=5)
            retry = asyncio.create_task(retrying.wait())
            try:
                done, _ = await asyncio.wait({retry, late}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
                assert done
            finally:
                retry.cancel()
                await asyncio.gather(retry, return_exceptions=True)
        if save_mode == "commit-verzoegert":
            closing_at -= timedelta(seconds=1)
            finish_retry.set()
            await asyncio.wait_for(saved.wait(), timeout=5)
        finish_check.set()
        assert (await asyncio.wait_for(check, timeout=5))["reboot_required"] is False
        assert await patching.load_baseline(ctx, ctx._host.id, patching.REBOOT_APPROVAL)

        now += timedelta(seconds=1)
        if save_mode != "commit-verzoegert":
            closing_at = now
        finish_save.set()
        finish_retry.set()
        await asyncio.wait_for(late, timeout=5)
        assert not center.busy(ctx._host.id)
        [record] = await _runs(ctx)
        assert record.late_until is None and record.finished_at == closing_at
        assert record.status == ("ok" if last_poll == POLL_DONE else "error")
        if last_poll == POLL_FAILED:
            assert SERVER_LINE in (record.summary or "")
        assert await patching.load_baseline(ctx, ctx._host.id, patching.REBOOT_APPROVAL)
        now += timedelta(seconds=1)
        fresh = True
        assert (await center.check_host(ctx._host))["reboot_required"] is False
        assert await patching.load_baseline(ctx, ctx._host.id, patching.REBOOT_APPROVAL) is None
    finally:
        finish_poll.set()
        finish_check.set()
        finish_save.set()
        finish_retry.set()
        await asyncio.gather(*center._late, *([check] if check is not None else []), return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_read", [None, 1, 2], ids=["db-bereit", "erste-abfrage", "zweite-abfrage"])
async def test_restart_closes_expired_late_follow_before_clearing_reboot_approval(
    update_job_modules, monkeypatch, failed_read,
):
    from datetime import timedelta
    from sqlite3 import OperationalError

    from sqlalchemy import event

    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _RebootCtx(sm)
    ctx.rebooted = True
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(defender, "_now", lambda: now)
    run_id = "upd_0123456789abcdef"
    try:
        await patching.save_baseline(ctx, ctx._host.id, patching.REBOOT_APPROVAL, {"required": True})
        async with ctx.db.session() as db:
            db.add(patching.UpdateRunRecord(
                id=run_id, remote_id=run_id, host_id=ctx._host.id, host_name=ctx._host.name, mode="all", trigger="manual",
                status="error", started_at=now, finished_at=now, late_until=now + timedelta(seconds=1),
            ))
        now += timedelta(seconds=2)
        await center._clear_reboot_approval(ctx._host.id, now)
        assert await patching.load_baseline(ctx, ctx._host.id, patching.REBOOT_APPROVAL)
        reads = 0

        def fail_read(_conn, _cursor, statement, _params, _context, _executemany):
            nonlocal reads
            if statement.startswith("SELECT") and patching.UpdateRunRecord.__tablename__ in statement:
                reads += 1
                if reads == failed_read:
                    raise OperationalError("Datenbank vorübergehend nicht verfügbar")

        event.listen(engine.sync_engine, "before_cursor_execute", fail_read)
        try:
            assert await asyncio.wait_for(center.resume_interrupted(), timeout=5) == 1
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", fail_read)
        assert reads == (3 if failed_read is None else failed_read + 3)
        [record] = await _runs(ctx)
        assert record.late_until is None and record.finished_at == now
        assert not ctx.commands and not center.busy(ctx._host.id)
        now += timedelta(seconds=1)
        assert (await center.check_host(ctx._host))["reboot_required"] is False
        assert await patching.load_baseline(ctx, ctx._host.id, patching.REBOOT_APPROVAL) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["security", "all"])
async def test_manual_update_job_submits_an_action(update_job_modules, monkeypatch, mode):
    from unittest.mock import AsyncMock, Mock

    from nodvard_deck.core.gate import authorized_ssh
    from nodvard_sdk import ActionStatus, GateDecision, GateOutcome

    defender, defender_api, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": mode, "proxmox_dist_upgrade": True})
    ctx.scheduler = SimpleNamespace(register_job=AsyncMock(), validate_schedule=Mock())
    ctx.actions = FakeActions(execution_id=lambda: None, list=AsyncMock(return_value=[]), propose=AsyncMock(return_value=GateDecision(
        action_id="a1", outcome=GateOutcome.REQUIRE_CONFIRMATION, status=ActionStatus.PROPOSED,
    )))
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    monkeypatch.setattr(center, "schedule_catch_up", Mock())
    try:
        await defender_api.register_jobs(ctx, center._defender, center)
        job = next(call.args[0] for call in ctx.scheduler.register_job.await_args_list
                   if call.args[0].id == "defender-updates-auto")
        original_run = ctx.exec.run
        write_attempts = 0

        async def read_only(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
            nonlocal write_attempts
            if "@@pm" not in command and "docker inspect" not in command:
                write_attempts += 1
                return SimpleNamespace(exit_code=1, stdout="@@launch\n@@nopid\n", stderr="", duration_ms=1)
            return await original_run(host, command, timeout_s, terminal_controls=terminal_controls)

        ctx.exec.run = read_only
        result = await _run_job_handler(job.handler, "manual")
        assert write_attempts == 0
        assert result == {"hosts": 1, "failed": 0}
        ctx.actions.check_permissions.assert_awaited_once_with(["hosts.execute"])
        request = ctx.actions.propose.await_args.args[0]
        assert request.action_type == defender_api.ACTION_UPGRADE
        assert request.host_ref == ctx._host.id and request.risk.value == "medium"
        assert request.payload["mode"] == mode and request.payload["manager"] == "apt"
        assert not request.payload.get("dist_upgrade")
        assert request.payload["defer_reboot"] is True
        assert not await _runs(ctx)

        ctx.actions.list.return_value = [SimpleNamespace(
            host_id=ctx._host.id, action_type=request.action_type, status="proposed", expires_at=None, payload=request.payload,
        )]
        assert await _run_job_handler(job.handler, "manual") == result
        assert ctx.actions.propose.await_count == 1

        assert await patching.load_baseline(ctx, ctx._host.id, "reboot_approval") is None
        ctx.exec.run = original_run
        with authorized_ssh(ctx._host.id, operations=frozenset({"command"}), ext_id=defender_api.EXT_ID):
            executed = await defender_api.DefenderExecutor(ctx, center._defender, center).execute(request)
        assert executed.success
        assert await patching.load_baseline(ctx, ctx._host.id, "reboot_approval")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("dashboard", [False, True])
async def test_manual_job_persists_reboot_approval_across_scheduled_runs(update_job_modules, dashboard):
    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_reboot": True})
    ctx.after_upgrade = True
    if dashboard:
        ctx._host.tags.append("dashboard")
    original_run = ctx.exec.run
    _pending_reboot(ctx)
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    try:
        await _run_job_handler(center.auto_update, "manual")
        assert await patching.load_baseline(ctx, ctx._host.id, "reboot_approval")
        ctx.notes.clear()
        center = patching.UpdateCenter(ctx, defender.Defender(ctx))
        await _run_job_handler(center.auto_update)
        assert "Neustart über die Update-Zentrale freigeben" in ctx.notes[0].body
        assert not any("shutdown" in command for command in ctx.commands)

        async def after_reboot(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
            res = await original_run(host, command, timeout_s, terminal_controls=terminal_controls)
            res.stdout = res.stdout.replace("6.8.12-10-pve\n", "")
            return res

        ctx.exec.run = after_reboot
        assert (await center.check_host(ctx._host))["reboot_required"] is False
        assert await patching.load_baseline(ctx, ctx._host.id, "reboot_approval") is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("dashboard", [False, True])
async def test_automatic_reboot_and_manual_approval_are_ordered_per_host(update_job_modules, monkeypatch, dashboard):
    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_reboot": True})
    ctx.after_upgrade = True
    if dashboard:
        ctx._host.tags.append("dashboard")
    _pending_reboot(ctx)
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    reboot_prepared, continue_reboot = asyncio.Event(), asyncio.Event()
    manual_checked = asyncio.Event()
    order = []
    broadcast, run, save = ctx.ws.broadcast, ctx.exec.run, patching.save_baseline

    async def pause_reboot(channel, payload):
        if payload.get("status") == "running":
            reboot_prepared.set()
            await continue_reboot.wait()
        await broadcast(channel, payload)

    async def remote(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "shutdown" in command:
            order.append("reboot")
        result = await run(host, command, timeout_s, terminal_controls=terminal_controls)
        if "@@pm" in command and asyncio.current_task() is manual:
            manual_checked.set()
        return result

    async def save_approval(ctx, host_id, kind, data):
        await save(ctx, host_id, kind, data)
        if kind == patching.REBOOT_APPROVAL:
            order.append("approval")

    ctx.ws.broadcast, ctx.exec.run = pause_reboot, remote
    monkeypatch.setattr(patching, "save_baseline", save_approval)
    manual = None
    scheduled = asyncio.create_task(_run_job_handler(center.auto_update))
    try:
        await asyncio.wait_for(reboot_prepared.wait(), timeout=5)
        manual = asyncio.create_task(_run_job_handler(center.auto_update, "manual"))
        await asyncio.wait_for(manual_checked.wait(), timeout=5)
        # Bei einer gemeinsamen Sperre wartet der Job bis zum Neustart.
        await asyncio.wait({manual}, timeout=0.5)
        continue_reboot.set()
        assert await asyncio.wait_for(manual, timeout=5) == {"hosts": 1, "failed": 0}
        assert await asyncio.wait_for(scheduled, timeout=5) == {"hosts": 1, "failed": 0}
        assert order in (["approval"], ["reboot", "approval"])
        assert await patching.load_baseline(ctx, ctx._host.id, patching.REBOOT_APPROVAL)
    finally:
        continue_reboot.set()
        await asyncio.gather(*(task for task in (scheduled, manual) if task is not None), return_exceptions=True)
        rechecks = list(center._rechecks)
        for task in rechecks:
            task.cancel()
        await asyncio.gather(*rechecks, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("dashboard", [False, True])
async def test_manual_job_does_not_install_after_concurrent_automatic_reboot(
    update_job_modules, manual_update_job, db_session, monkeypatch, dashboard,
):
    from unittest.mock import AsyncMock

    from nodvard_deck.core import gate
    from nodvard_deck.models import Host as HostRecord
    from nodvard_deck.services.settings import set_global

    _, defender_api, _ = update_job_modules
    ctx, center, register = manual_update_job
    ctx._settings_value.update(auto_reboot=True, auto_updates_mode="security")
    if dashboard:
        ctx._host.tags.append("dashboard")
    db_session.add(HostRecord(id=ctx._host.id, name=ctx._host.name, address=ctx._host.address))
    await set_global(db_session, "autonomy.mode", "full")
    await set_global(db_session, "autonomy.max_risk", "medium")
    await db_session.commit()
    monkeypatch.setattr(gate, "find_executor", AsyncMock(return_value=defender_api.DefenderExecutor(ctx, center._defender, center)))
    monkeypatch.setattr(center, "_recheck_after_reboot", lambda host: None)
    _pending_reboot(ctx)
    run, require_approval = ctx.exec.run, center._require_reboot_approval
    reboot_started, finish_reboot, manual_checked = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def remote(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "shutdown" in command:
            reboot_started.set()
            await finish_reboot.wait()
        return await run(host, command, timeout_s, terminal_controls=terminal_controls)

    async def request_approval(host_id):
        manual_checked.set()
        await reboot_started.wait()
        await require_approval(host_id)

    ctx.exec.run = remote
    monkeypatch.setattr(center, "_require_reboot_approval", request_approval)
    handler = await register()
    manual = asyncio.create_task(_run_job_handler(handler, "manual"))
    scheduled = None
    try:
        await asyncio.wait_for(manual_checked.wait(), timeout=5)
        ctx.after_upgrade = True
        scheduled = asyncio.create_task(_run_job_handler(handler))
        await asyncio.wait_for(reboot_started.wait(), timeout=5)
        ctx.after_upgrade = False
        finish_reboot.set()
        assert await asyncio.wait_for(scheduled, timeout=5) == {"hosts": 1, "failed": 0}
        assert await asyncio.wait_for(manual, timeout=5) == {"hosts": 1, "failed": 0}
        assert not any("@@launch" in command for command in ctx.commands)
        assert [row.mode for row in await _runs(ctx)] == ["reboot"]
        assert not await ctx.actions.list()
    finally:
        reboot_started.set()
        finish_reboot.set()
        await asyncio.gather(*(task for task in (scheduled, manual) if task is not None), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_ends", ["boot", "timeout"])
async def test_install_waits_for_a_queued_reboot_even_with_a_stale_check(update_job_modules, monkeypatch, pending_ends):
    from datetime import timedelta

    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _RebootCtx(sm)
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(defender, "_now", lambda: now)
    monkeypatch.setattr(center, "_recheck_after_reboot", lambda host: None)
    check_started, finish_check = asyncio.Event(), asyncio.Event()
    run = ctx.exec.run

    async def stale_check(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        result = await run(host, command, timeout_s, terminal_controls=terminal_controls)
        if "@@pm" in command:
            check_started.set()
            await finish_check.wait()
            result.stdout = result.stdout.replace("123456.78", "")
        return result

    ctx.exec.run = stale_check
    check = asyncio.create_task(center.check_host(ctx._host))
    try:
        await asyncio.wait_for(check_started.wait(), timeout=5)
        now += timedelta(seconds=1)
        assert (await center.execute(ctx._host, "reboot", command=up.REBOOT_COMMAND, trigger="manual"))[0]
        finish_check.set()
        await asyncio.wait_for(check, timeout=5)
        ctx.exec.run = run
        install = up.upgrade_command("apt", "all")
        ok, summary, *_ = await center.execute(ctx._host, "all", command=install, trigger="schedule")
        assert not ok and "Neustart" in summary
        assert not any("@@launch" in command for command in ctx.commands)
        if pending_ends == "boot":
            now += timedelta(seconds=120)
            await center.check_host(ctx._host)
        else:
            now += timedelta(seconds=patching.REBOOT_PENDING_MAX_S)
        assert (await center.execute(ctx._host, "all", command=install, trigger="manual"))[0]
    finally:
        finish_check.set()
        await asyncio.gather(check, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reboot_exit", [0, 1, -1])
async def test_reboot_without_a_package_check_leaves_status_empty(update_job_modules, monkeypatch, reboot_exit):
    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    monkeypatch.setattr(center, "_recheck_after_reboot", lambda host: None)

    async def remote(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        assert "shutdown" in command
        return SimpleNamespace(exit_code=reboot_exit, stdout="", stderr="")

    ctx.exec.run = remote
    try:
        ok, *_ = await center.execute(ctx._host, "reboot", command=up.REBOOT_COMMAND, trigger="manual")
        assert ok is (reboot_exit == 0)
        overview = await center.overview(show_output=True)
        [row] = overview["hosts"]
        assert row["status"] is None
        assert overview["summary"]["checked"] == 0
        assert (row.get("reboot_pending_since") is not None) is (reboot_exit != 1)
        assert await patching.load_baseline(ctx, ctx._host.id, "updates") is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [{}, {"reboot_pending_since": 1.0}])
async def test_overview_ignores_legacy_status_without_packages(update_job_modules, legacy):
    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    try:
        await patching.save_baseline(ctx, ctx._host.id, "updates", legacy)
        assert (await center.overview(show_output=True))["hosts"][0]["status"] is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["ok", "missing-exit", "timeout", "connection-lost"])
async def test_boot_before_reboot_reply_does_not_unlock_installation(update_job_modules, monkeypatch, reply):
    from datetime import timedelta

    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(defender, "_now", lambda: now)
    monkeypatch.setattr(center, "_recheck_after_reboot", lambda host: None)
    run = ctx.exec.run
    uptime = 10

    async def remote(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        nonlocal now
        if "shutdown" in command:
            now += timedelta(seconds=20)
            if reply == "timeout":
                raise TimeoutError
            if reply == "connection-lost":
                raise ConnectionResetError
            return SimpleNamespace(exit_code=0 if reply == "ok" else -1, stdout="", stderr="")
        res = await run(host, command, timeout_s, terminal_controls=terminal_controls)
        if "@@pm" in command:
            res.stdout = res.stdout.replace("123456.78", str(uptime))
        return res

    ctx.exec.run = remote
    try:
        ok, *_ = await center.execute(ctx._host, "reboot", command=up.REBOOT_COMMAND, trigger="manual")
        assert ok is (reply == "ok")
        center = patching.UpdateCenter(ctx, defender.Defender(ctx))
        now += timedelta(seconds=5)
        assert (await center.check_host(ctx._host))["reboot_pending_since"]
        install = up.upgrade_command("apt", "all")
        ok, summary, *_ = await center.execute(ctx._host, "all", command=install, trigger="schedule")
        assert not ok and summary == patching.REBOOT_PENDING_MESSAGE
        assert not any("@@launch" in command for command in ctx.commands)

        now += timedelta(seconds=120)
        uptime = 5
        st = await center.check_host(ctx._host)
        assert ("reboot_pending_since" not in st) is (reply == "ok")
        if reply != "ok":
            now += timedelta(seconds=patching.REBOOT_PENDING_MAX_S)
            assert "reboot_pending_since" not in (await center.check_host(ctx._host))
        assert (await center.execute(ctx._host, "all", command=install, trigger="manual"))[0]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["auth", "connection", "host-key"])
async def test_ssh_failure_before_reboot_dispatch_allows_updates(update_job_modules, monkeypatch, failure, db_session):
    from nodvard_deck.core import gate, ssh

    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    host = ctx._host
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    exec_handle = ReadingExec(ext_id="shield")
    failures = {
        "auth": ssh.SshAuthError("Anmeldung abgelehnt"),
        "connection": ssh.SshTimeout("Verbindungsaufbau fehlgeschlagen"),
        "host-key": ssh.HostKeyUnknown(host.id, None, None),
    }

    async def unexpected_dispatch(*args, **kwargs):
        pytest.fail("SSH-Befehl trotz fehlender Verbindung erreicht")

    monkeypatch.setattr(exec_handle, "_connection", AsyncMock(side_effect=failures[failure]))
    monkeypatch.setattr(ssh, "run", unexpected_dispatch)
    run = ctx.exec.run
    try:
        ctx.exec.run = exec_handle.run
        with gate.authorized_ssh(host.id, operations=frozenset({"command"}), ext_id="shield", timeout_s=60):
            assert not (await center.execute(host, "reboot", command=up.REBOOT_COMMAND, trigger="manual"))[0]
        exec_handle._connection.assert_awaited_once_with(host)
        ctx.exec.run = run
        center = patching.UpdateCenter(ctx, defender.Defender(ctx))
        assert "reboot_pending_since" not in (await center.check_host(host))
        assert (await center.execute(host, "all", command=up.upgrade_command("apt", "all"), trigger="manual"))[0]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reboot_exit", [-1, 1], ids=["keine-antwort", "fehlgeschlagen"])
async def test_install_after_reboot_depends_on_whether_the_server_rejected_it(update_job_modules, reboot_exit):
    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    run = ctx.exec.run

    async def remote(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "shutdown" in command:
            return SimpleNamespace(exit_code=reboot_exit, stdout="", stderr="")
        return await run(host, command, timeout_s, terminal_controls=terminal_controls)

    ctx.exec.run = remote
    try:
        assert not (await center.execute(ctx._host, "reboot", command=up.REBOOT_COMMAND, trigger="manual"))[0]
        center = patching.UpdateCenter(ctx, defender.Defender(ctx))
        ok, *_ = await center.execute(ctx._host, "all", command=up.upgrade_command("apt", "all"), trigger="schedule")
        assert ok is (reboot_exit == 1)
        assert any("@@launch" in command for command in ctx.commands) is (reboot_exit == 1)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["running", "late"])
async def test_resume_retry_leaves_new_runs_to_their_own_tasks(update_job_modules, monkeypatch, phase):
    from sqlite3 import OperationalError

    from sqlalchemy import event

    _, _, patching = update_job_modules
    engine, ctx, center = await _center()
    old_id = "upd_0123456789abcdef"
    await _add_running(ctx, old_id, remote_id=old_id, host_id="weg")
    ctx.polls = [POLL_DONE]
    if phase == "late":
        ctx.polls.insert(0, POLL_RUNNING)
        monkeypatch.setattr(patching, "UPGRADE_TIMEOUT", 0)
    retry_wait, allow_retry = asyncio.Event(), asyncio.Event()
    resume_wait, allow_resume = asyncio.Event(), asyncio.Event()
    poll_wait, allow_poll = asyncio.Event(), asyncio.Event()
    run, sleep = ctx.exec.run, asyncio.sleep
    read_failed = False

    def fail_read(_conn, _cursor, statement, _params, _context, _executemany):
        nonlocal read_failed
        if not read_failed and statement.startswith("SELECT") and patching.UpdateRunRecord.__tablename__ in statement:
            read_failed = True
            raise OperationalError("Datenbank vorübergehend nicht verfügbar")

    async def pause(delay):
        if delay == 60:
            retry_wait.set()
            await allow_retry.wait()
        elif delay == 5:
            resume_wait.set()
            await allow_resume.wait()
        else:
            await sleep(delay)

    async def remote(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "@@running" in command and len(ctx.polls) == 1:
            poll_wait.set()
            await allow_poll.wait()
        return await run(host, command, timeout_s, terminal_controls=terminal_controls)

    event.listen(engine.sync_engine, "before_cursor_execute", fail_read)
    monkeypatch.setattr(patching, "LATE_POLL_INTERVAL_S", 60)
    monkeypatch.setattr(patching, "ACTION_SAVE_RETRY_DELAY_S", 60)
    monkeypatch.setattr(patching, "RESUME_DELAY_S", 5)
    monkeypatch.setattr(patching.asyncio, "sleep", pause)
    ctx.exec.run = remote
    resume = asyncio.create_task(center.resume_interrupted())
    update = None
    try:
        await asyncio.wait_for(retry_wait.wait(), timeout=5)
        update = asyncio.create_task(center.execute(ctx._host, "all", command="true", trigger="manual"))
        await asyncio.wait_for(poll_wait.wait(), timeout=5)
        if phase == "late":
            assert not (await asyncio.wait_for(update, timeout=5))[0]
        allow_retry.set()
        await asyncio.wait_for(resume_wait.wait(), timeout=5)
        if phase == "running":
            allow_poll.set()
            assert (await asyncio.wait_for(update, timeout=5))[0]
        allow_resume.set()
        resumed = await asyncio.wait_for(resume, timeout=5)

        old, current = await _runs(ctx)
        assert old.summary == ABORTED_BY_RESTART
        if phase == "late":
            assert current.late_until is not None and center.provisional(current.id)
            [late] = center._late
            allow_poll.set()
            await asyncio.wait_for(late, timeout=5)
            _, current = await _runs(ctx)
        assert (current.status, current.summary, current.upgraded) == ("ok", "2 Paket(e) aktualisiert", 2)
        assert resumed == 1
    finally:
        tasks = [resume, *center._late, *([update] if update is not None else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["no-host", "running", "late"])
@pytest.mark.parametrize("action_id", [None, "a1"])
async def test_resume_keeps_a_result_saved_during_its_wait(update_job_modules, monkeypatch, phase, action_id):
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from nodvard_sdk import ActionResult

    defender, _, patching = update_job_modules
    engine, ctx, center = await _center()
    run_id = "upd_0123456789abcdef"
    await _add_running(ctx, run_id, remote_id=run_id, host_id="weg" if phase == "no-host" else "h1")
    ctx.actions = SimpleNamespace(finish_interrupted=AsyncMock())
    async with ctx.db.session() as db:
        record = await db.get(patching.UpdateRunRecord, run_id)
        record.action_id = action_id
        if phase == "late":
            record.status = "error"
            record.late_until = defender._now() + timedelta(minutes=5)
    resume_wait, allow_resume = asyncio.Event(), asyncio.Event()
    sleep = asyncio.sleep

    async def pause(delay):
        if delay == 5:
            resume_wait.set()
            await allow_resume.wait()
        else:
            await sleep(delay)

    monkeypatch.setattr(patching, "RESUME_DELAY_S", 5)
    monkeypatch.setattr(patching.asyncio, "sleep", pause)
    ctx.polls = [POLL_DONE]
    resume = asyncio.create_task(center.resume_interrupted())
    try:
        await asyncio.wait_for(resume_wait.wait(), timeout=5)
        async with ctx.db.session() as db:
            record = await db.get(patching.UpdateRunRecord, run_id)
            record.status = "ok"
            record.summary = "4 Paket(e) aktualisiert"
            record.upgraded = 4
            record.finished_at = defender._now()
            record.late_until = None
            saved_result = ActionResult(success=True, output="4 Paket(e) aktualisiert", exit_code=0).model_dump(mode="json")
            record.action_result = saved_result if action_id else None
        allow_resume.set()
        await asyncio.wait_for(resume, timeout=5)
        [record] = await _runs(ctx)
        assert (record.status, record.summary, record.upgraded) == ("ok", "4 Paket(e) aktualisiert", 4)
        assert record.action_result == (saved_result if action_id else None)
        ctx.actions.finish_interrupted.assert_not_awaited()
        assert not ctx.notes and not ctx.audits and not center.busy("h1")
    finally:
        resume.cancel()
        await asyncio.gather(resume, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("confirmed", "interrupted"), [
    (True, None), (False, None), (True, "before_audit"), (True, "after_audit"), (False, "after_audit"),
])
async def test_only_saved_reboot_confirmation_explains_the_next_boot(
    update_job_modules, db_session, monkeypatch, confirmed, interrupted,
):
    from datetime import timedelta

    from nodvard_deck.ext.context import AuditHandle, _PermissionChecker
    from nodvard_deck.models import AuditEntry, Host, Notification
    from nodvard_deck.services import reboots
    from sqlalchemy import select

    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _RebootCtx(sm)
    ctx.audit = AuditHandle(_PermissionChecker("shield", ["audit.write"]), "shield")
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    monkeypatch.setattr(center, "_recheck_after_reboot", lambda host: None)
    if interrupted:
        async def stop_run(*args, **kwargs):
            raise asyncio.CancelledError

        monkeypatch.setattr(center, "_audit_run" if interrupted == "before_audit" else "_settle", stop_run)
    now = defender._now()
    monkeypatch.setattr(defender, "_now", lambda: now)
    host = Host(id=ctx._host.id, name=ctx._host.name, address=ctx._host.address)
    db_session.add(host)
    await db_session.commit()
    if not confirmed:
        async def fail(*args, **kwargs):
            return SimpleNamespace(exit_code=1, stdout="", stderr="Neustart abgelehnt")

        ctx.exec.run = fail
    try:
        t0 = int(now.timestamp())
        await reboots.observe({host.id: (t0, 10000)})
        if interrupted:
            with pytest.raises(asyncio.CancelledError):
                await center._scheduled_reboot(ctx._host)
        else:
            result = await center._scheduled_reboot(ctx._host)
            assert result.ok is confirmed
        if interrupted == "before_audit":
            assert ctx.rebooted
            marker = await patching.load_baseline(ctx, host.id, patching.REBOOT_PENDING)
            assert marker["confirmed_at"] is None
        saved = confirmed and interrupted != "before_audit"
        confirmations = await db_session.scalars(select(AuditEntry).where(
            AuditEntry.target_id == host.id, AuditEntry.detail[reboots.PLANNED_REBOOT_AT].as_float().is_not(None),
        ))
        assert len(confirmations.all()) == int(saved)
        now += timedelta(seconds=90)
        await reboots.observe({host.id: (t0 + 90, 30)})
        notices = (await db_session.scalars(select(Notification))).all()
        assert len(notices) == (0 if saved else 1)
        if saved:
            await reboots.observe({host.id: (t0 + 120, 10)})
            assert len((await db_session.scalars(select(Notification))).all()) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_writes", [1, 2])
async def test_confirmed_reboot_survives_database_write_failures(update_job_modules, monkeypatch, failed_writes):
    from datetime import timedelta
    from sqlite3 import OperationalError

    from sqlalchemy import event

    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _RebootCtx(sm)
    host = ctx._host
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    answered_at = now = defender._now()
    failures = 0

    def fail_confirmation(_conn, _cursor, statement, _params, _context, _executemany):
        nonlocal failures, now
        if (ctx.rebooted and failures < failed_writes
                and statement.startswith(f"UPDATE {patching.BaselineRecord.__tablename__}")):
            failures += 1
            now += timedelta(seconds=2)
            raise OperationalError("Datenbank vorübergehend nicht verfügbar")

    event.listen(engine.sync_engine, "before_cursor_execute", fail_confirmation)
    monkeypatch.setattr(defender, "_now", lambda: now)
    monkeypatch.setattr(patching, "RECHECK_AFTER_REBOOT_S", 0)
    ctx.back_online.clear()
    try:
        ok, summary, _, code = await asyncio.wait_for(
            center.execute(host, "reboot", command=up.REBOOT_COMMAND, trigger="manual"), timeout=5,
        )
        assert (ok, summary, code) == (True, "Neustart in einer Minute.", 0)
        [record] = await _runs(ctx)
        assert (record.status, record.summary) == ("ok", summary)
        assert failures == failed_writes and sum("shutdown -r" in command for command in ctx.commands) == 1
        marker = await patching.load_baseline(ctx, host.id, patching.REBOOT_PENDING)
        assert marker == {"since": answered_at.timestamp(), "confirmed_at": answered_at.timestamp()}
        [recheck] = center._rechecks
        now = answered_at + timedelta(seconds=43)
        ctx.back_online.set()
        await asyncio.wait_for(recheck, timeout=5)
        assert await patching.load_baseline(ctx, host.id, patching.REBOOT_PENDING) is None
        state = await patching.load_baseline(ctx, host.id, "updates")
        assert state["reboot_required"] is False
    finally:
        for task in list(center._rechecks):
            task.cancel()
        await asyncio.gather(*center._rechecks, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("before_dispatch", [False, True])
async def test_rejected_reboot_unlocks_updates_after_a_database_write_failure(update_job_modules, before_dispatch):
    from sqlite3 import OperationalError

    from nodvard_deck.core.ssh import SshAuthError
    from sqlalchemy import event

    defender, _, patching = update_job_modules
    engine, sm = await _engine()
    ctx = _Ctx(sm)
    center = patching.UpdateCenter(ctx, defender.Defender(ctx))
    run = ctx.exec.run
    dispatched = 0
    failed = False

    def fail_delete(_conn, _cursor, statement, _params, _context, _executemany):
        nonlocal failed
        if not failed and statement.startswith(f"DELETE FROM {patching.BaselineRecord.__tablename__}"):
            failed = True
            raise OperationalError("Datenbank vorübergehend nicht verfügbar")

    async def remote(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        nonlocal dispatched
        if "shutdown -r" in command:
            dispatched += 1
            if before_dispatch:
                raise SshAuthError("Anmeldung abgelehnt")
            return SimpleNamespace(exit_code=1, stdout="", stderr="Neustart abgelehnt")
        return await run(host, command, timeout_s, terminal_controls=terminal_controls)

    event.listen(engine.sync_engine, "before_cursor_execute", fail_delete)
    ctx.exec.run = remote
    try:
        ok, summary, _, code = await center.execute(ctx._host, "reboot", command=up.REBOOT_COMMAND, trigger="manual")
        reason = "Anmeldung abgelehnt" if before_dispatch else "Neustart abgelehnt"
        assert (ok, summary, code) == (False, reason, None if before_dispatch else 1)
        assert failed and dispatched == 1 and not center._rechecks
        assert await patching.load_baseline(ctx, ctx._host.id, patching.REBOOT_PENDING) is None
        assert (await center.execute(ctx._host, "all", command="true", trigger="manual"))[0]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True], ids=["nachpruefung", "nach-der-zusammenfassung"])
async def test_auto_update_does_not_reboot_after_a_newer_failed_manual_update(monkeypatch, deferred):
    settings = {"auto_updates_enabled": True, "auto_reboot": True}
    engine, ctx, center = await _center(settings=settings)
    host = ctx._host
    _pending_reboot(ctx)
    if deferred:
        host.tags.append("dashboard")
    ctx.polls = [POLL_DONE, POLL_FAILED]
    check_host, notify = center.check_host, ctx.notify.send
    monkeypatch.setattr(center, "_recheck_after_reboot", Mock())

    async def manual_update():
        command = up.upgrade_command("apt", "security", ["openssl"])
        ok, _, _, code = await center.execute(host, "security", command=command, trigger="manual")
        assert not ok and code == 100

    async def check(host, *, refresh=True, retry_lock=False):
        if retry_lock and not deferred:
            await manual_update()
        return await check_host(host, refresh=refresh, retry_lock=retry_lock)

    async def send(note):
        await notify(note)
        if deferred and note.payload["notification_type"] == "shield.auto_updates":
            await manual_update()

    monkeypatch.setattr(center, "check_host", check)
    ctx.notify.send = send
    try:
        await _run_job_handler(center.auto_update)
        assert [(row.trigger, row.status) for row in await _runs(ctx)] == [("schedule", "ok"), ("manual", "error")]
        assert not any("shutdown" in command for command in ctx.commands)
        assert "ausgelassen" in ctx.notes[-1].body and ctx.notes[-1].severity.value == "warning"
        assert not center.busy(host.id)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True], ids=["nachpruefung", "nach-der-zusammenfassung"])
async def test_auto_update_does_not_repeat_a_manual_reboot(monkeypatch, _no_waiting, deferred):
    settings = {"auto_updates_enabled": True, "auto_reboot": True}
    engine, ctx, center = await _center(settings=settings)
    host = ctx._host
    _pending_reboot(ctx)
    if deferred:
        host.tags.append("dashboard")
    ctx.polls = [POLL_DONE]
    monkeypatch.setattr(center, "_recheck_after_reboot", Mock())
    notify = ctx.notify.send

    async def manual_reboot():
        ok, _, _, _ = await center.execute(host, "reboot", command=up.REBOOT_COMMAND, trigger="manual")
        assert ok

    async def broadcast(channel, data):
        if not deferred and data.get("status") == "ok" and not any("shutdown" in cmd for cmd in ctx.commands):
            await manual_reboot()

    async def send(note):
        await notify(note)
        if deferred and note.payload["notification_type"] == "shield.auto_updates":
            await manual_reboot()

    ctx.ws.broadcast = broadcast
    ctx.notify.send = send
    try:
        result = await center.auto_update()
        assert result == {"hosts": 1, "failed": 0}
        assert len([command for command in ctx.commands if "shutdown" in command]) == 1
        assert [(row.trigger, row.mode, row.status) for row in await _runs(ctx)] == [
            ("schedule", "security", "ok"), ("manual", "reboot", "ok"),
        ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_status", [True, False], ids=["mit-paketstand", "erste-pruefung"])
@pytest.mark.parametrize("trigger", ["manual", "schedule"])
async def test_docker_probe_preserves_a_reboot_scheduled_during_the_check(monkeypatch, _no_waiting, has_status, trigger):
    patching = _no_waiting
    engine, ctx, center = await _center()
    host = ctx._host
    if not has_status:
        await patching.drop_baseline(ctx, host.id, "updates")
    probe_started, release_probe = asyncio.Event(), asyncio.Event()
    run = ctx.exec.run

    async def run_with_docker_packages(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        if "@@pm" in command:
            assert terminal_controls
            status = DOCKER_STATUS.replace("@@reboot\nno", "@@reboot\nyes")
            return SimpleNamespace(exit_code=0, stdout=status, stderr="", duration_ms=1)
        return await run(host, command, timeout_s, terminal_controls=terminal_controls)

    async def probe(host):
        probe_started.set()
        await release_probe.wait()
        return True

    ctx.exec.run = run_with_docker_packages
    monkeypatch.setattr(center, "_is_dashboard_host", probe)
    monkeypatch.setattr(center, "_recheck_after_reboot", Mock())
    check = asyncio.create_task(center.check_host(host))
    try:
        async with asyncio.timeout(5):
            await probe_started.wait()
            ok, *_ = await center.execute(host, "reboot", command=up.REBOOT_COMMAND, trigger="manual")
            assert ok
            marked = await patching.load_baseline(ctx, host.id, patching.REBOOT_PENDING)
            if not has_status:
                overview = await center.overview(show_output=True)
                assert overview["hosts"][0]["status"] is None
                assert overview["summary"]["checked"] == 0
            release_probe.set()
            checked = await check
            ok, summary, *_ = await center.execute(host, "reboot", command=up.REBOOT_COMMAND, trigger=trigger)

        assert ok is (trigger == "schedule")
        assert summary == (patching.REBOOT_ALREADY_PENDING if trigger == "schedule" else patching.REBOOT_PENDING_MESSAGE)
        assert sum("shutdown" in command for command in ctx.commands) == 1
        assert checked["reboot_pending_since"] == marked["since"]
        states, pending = await patching.load_update_states(ctx)
        assert states[host.id] == checked and pending[host.id] == marked["since"]
        saved = await patching.load_baseline(ctx, host.id, "updates")
        assert saved == {key: value for key, value in checked.items() if key != "reboot_pending_since"}
        ok, summary, *_ = await center.execute(host, "all", command="true", trigger="schedule")
        assert not ok and summary == patching.REBOOT_PENDING_MESSAGE
        assert not any("@@launch" in command for command in ctx.commands)
    finally:
        check.cancel()
        await asyncio.gather(check, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
async def test_auto_update_reboots_a_server_with_nothing_to_do():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update", "auto_reboot": True})
    ctx.after_upgrade = True
    _pending_reboot(ctx)
    assert await _run_job_handler(UpdateCenter(ctx, Defender(ctx)).auto_update) == {"hosts": 1, "failed": 0}
    assert any("shutdown" in c for c in ctx.commands)
    assert ctx.notes[0].body.startswith("- Raspberry Pi: aktuell\n  ↳ Neustart:")
    await engine.dispose()


@pytest.mark.asyncio
async def test_after_a_failed_run_the_next_night_waits_for_a_clean_run_before_rebooting():
    """Ein abgebrochener Lauf kann Pakete halb eingerichtet haben, ohne dass die nächste Prüfung noch etwas findet."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update", "auto_reboot": True})
    _pending_reboot(ctx)
    center = UpdateCenter(ctx, Defender(ctx))
    ctx.polls = [POLL_RUNNING, POLL_FAILED]
    await _run_job_handler(center.auto_update)
    assert "Neustart nötig, aber ausgelassen" in ctx.notes[0].body and ctx.notes[0].severity.value == "warning"

    ctx.after_upgrade = True  # die nächste Prüfung findet nichts mehr
    ctx.notes.clear()
    assert await _run_job_handler(center.auto_update) == {"hosts": 1, "failed": 0}
    assert not any("shutdown" in c for c in ctx.commands)
    assert "- Raspberry Pi: aktuell\n  ↳ Neustart nötig, aber ausgelassen" in ctx.notes[0].body
    assert ctx.notes[0].severity.value == "info", "derselbe Lauf warnt nicht jede Nacht neu"

    ctx.polls = [POLL_RUNNING, POLL_DONE]
    ok, *_ = await center.execute(ctx._host, "security", command=up.upgrade_command("apt", "security", ["openssl"]),
                                  trigger="manual")
    assert ok
    await _run_job_handler(center.auto_update)
    assert any("shutdown" in c for c in ctx.commands)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_skipped_reboot_warns_again_only_after_another_unclean_run():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update", "auto_reboot": True})
    _pending_reboot(ctx)
    center = UpdateCenter(ctx, Defender(ctx))
    ctx.polls = [POLL_RUNNING, POLL_FAILED]
    ok, *_ = await center.execute(ctx._host, "security", command=up.upgrade_command("apt", "security", ["openssl"]),
                                  trigger="manual")
    assert not ok
    ctx.after_upgrade = True

    severities = []
    for _night in range(3):
        ctx.notes.clear()
        await _run_job_handler(center.auto_update)
        severities.append(ctx.notes[0].severity.value)
    assert severities == ["warning", "info", "info"]

    ctx.after_upgrade = False
    ctx.polls = [POLL_RUNNING, POLL_FAILED]
    ok, *_ = await center.execute(ctx._host, "security", command=up.upgrade_command("apt", "security", ["openssl"]),
                                  trigger="manual")
    assert not ok
    ctx.after_upgrade = True
    ctx.notes.clear()
    await _run_job_handler(center.auto_update)
    assert ctx.notes[0].severity.value == "warning"
    assert not any("shutdown" in c for c in ctx.commands)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_server_never_rebooted_automatically_raises_no_warning_after_an_unclean_run():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm, {"auto_updates_enabled": True, "auto_updates_mode": "security", "auto_updates_host_tag": "auto-update", "auto_reboot": True,
                    "auto_reboot_skip_hosts": ["h1"]})
    _pending_reboot(ctx)
    center = UpdateCenter(ctx, Defender(ctx))
    ctx.polls = [POLL_RUNNING, POLL_FAILED]
    await _run_job_handler(center.auto_update)

    ctx.after_upgrade = True
    ctx.notes.clear()
    await _run_job_handler(center.auto_update)
    assert "für diesen Server aber ausgeschaltet" in ctx.notes[0].body and "ausgelassen" not in ctx.notes[0].body
    assert ctx.notes[0].severity.value == "info"
    await engine.dispose()


def test_the_container_probe_has_no_sudo_fallback():
    from nodvard_deck_ext_shield.patching import own_container_probe

    assert "sudo" not in own_container_probe("abc123")


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_the_container_probe_without_docker_rights_says_unknown_and_never_tries_sudo(tmp_path):
    """Ist Docker nur mit sudo lesbar, bleibt es bei "nicht feststellbar": das Dashboard-Konto holt sich keine Rechte dazu."""
    import shlex

    from nodvard_deck_ext_shield.patching import own_container_probe

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sudo_called = tmp_path / "sudo-called"
    # Wuerde die Probe `sudo` anfassen, klappte `docker` dort und die Antwort lautete `@@own`.
    for name, body in (("docker", "echo 'permission denied' >&2; exit 1"),
                       ("sudo", f"touch {shlex.quote(str(sudo_called))}\necho sha256:abc")):
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)
    out = subprocess.run(["/bin/sh", "-c", own_container_probe("ab12cd34ef56")], capture_output=True, text=True,
                         env={"PATH": f"{bin_dir}:/usr/bin:/bin"}, timeout=30, check=False)
    assert out.stdout.strip() == "@@unknown"
    assert not sudo_called.exists()


def test_the_container_probe_quotes_the_id_and_only_a_hit_counts():
    from nodvard_deck_ext_shield.patching import own_container_probe

    cmd = own_container_probe("abc123; rm -rf /")
    assert "'abc123; rm -rf /'" in cmd and "@@own" in cmd and "@@other" in cmd and "@@unknown" in cmd


def test_docker_packages_names_only_what_restarts_the_docker_service():
    from nodvard_deck_ext_shield import updates as up

    packages = [
        {"name": "docker-ce", "security": True}, {"name": "docker-ce-cli", "security": True},
        {"name": "containerd.io", "security": False}, {"name": "runc", "security": True},
        {"name": "docker-compose-plugin", "security": False}, {"name": "openssl", "security": True},
        {"name": "docker-ce", "security": True}, "kaputt", {"security": True},
    ]
    assert up.docker_packages(packages) == {"all": ["containerd.io", "docker-ce"], "security": ["docker-ce"]}
    assert up.docker_packages([]) == {"all": [], "security": []}


DOCKER_STATUS = APT_STATUS.replace(
    "rc list 0\n@@phasing\n",
    "docker-ce/bookworm-security 5:27.3.1-1~debian.12~bookworm amd64 [upgradable from: 5:27.3.0-1~debian.12~bookworm]\n"
    "containerd.io/bookworm 1.7.22-1 amd64 [upgradable from: 1.7.21-1]\nrc list 0\n@@phasing\n",
).replace("rc inst 0\n", "rc inst 0\ninst docker-ce\ninst containerd.io\n").replace(
    "rc all 0\n", "rc all 0\nall docker-ce\nall containerd.io\n")


@pytest.mark.asyncio
@pytest.mark.parametrize(("probe", "deck_host"), [("@@own\n", True), ("@@other\n", False), ("@@unknown\n", None), ("", None)])
async def test_the_check_notes_docker_packages_and_whether_deck_runs_on_that_server(probe, deck_host):
    """Vor dem Einspielen soll die Seite sagen können: Hier läuft Nodvard Deck, nach dem Update ist es kurz weg. Das weiß
    die Prüfung, und sie fragt nur nach, wenn überhaupt ein Docker-Paket wartet."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    ctx._host = ctx._host.model_copy(update={"tags": []})
    status = {"text": APT_STATUS}

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        ctx.commands.append(command)
        if "docker inspect" in command:
            return SimpleNamespace(exit_code=0, stdout=probe, stderr="", duration_ms=1)
        if "@@pm" in command:
            return SimpleNamespace(exit_code=0, stdout=status["text"], stderr="", duration_ms=5)
        return SimpleNamespace(exit_code=0, stdout="", stderr="", duration_ms=5)

    ctx.exec = ReadingExec(ext_id="shield", run=run)
    center = UpdateCenter(ctx, Defender(ctx))

    plain = await center.check_host(ctx._host)
    assert "docker_packages" not in plain and "deck_host" not in plain
    assert not any("docker inspect" in c for c in ctx.commands)

    status["text"] = DOCKER_STATUS
    st = await center.check_host(ctx._host)
    assert st["docker_packages"] == {"all": ["containerd.io", "docker-ce"], "security": ["docker-ce"]}
    assert st["deck_host"] is deck_host
    assert sum("docker inspect" in c for c in ctx.commands) == 1
    # Die Seite liest es aus der Übersicht.
    row = (await center.overview(show_output=True))["hosts"][0]
    assert (row["status"]["docker_packages"]["all"], row["status"]["deck_host"]) == (["containerd.io", "docker-ce"], deck_host)

    # Nach dem Einspielen ist nichts mehr offen: Die Angaben fallen weg.
    status["text"] = APT_STATUS
    assert "docker_packages" not in await center.check_host(ctx._host)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_server_marked_as_dashboard_host_needs_no_probe():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.patching import UpdateCenter

    engine, sm = await _engine()
    ctx = _Ctx(sm)
    ctx._host = ctx._host.model_copy(update={"tags": ["dashboard"]})

    async def run(host, command, timeout_s=60, *, terminal_controls=False, dedicated_connection=False):
        ctx.commands.append(command)
        return SimpleNamespace(exit_code=0, stdout=DOCKER_STATUS if "@@pm" in command else "", stderr="", duration_ms=5)

    ctx.exec = ReadingExec(ext_id="shield", run=run)
    st = await UpdateCenter(ctx, Defender(ctx)).check_host(ctx._host)
    assert st["deck_host"] is True
    assert not any("docker inspect" in c for c in ctx.commands)
    await engine.dispose()


_HELPER_SCRIPT = Path(__file__).resolve().parents[2] / "extensions/shield/root-helper/shield-root.sh"


def _refresh_awk(source: str) -> str:
    """Das awk-Programm aus dem apt-Zweig von `refresh-packages` bzw. `REFRESH_COMMAND`."""
    m = re.search(r"""awk\s+-v\s+failed="\$(?:[a-zA-Z_]\w*|\{[a-zA-Z_]\w*\})"\s+'([^']*)'""", source)
    assert m, "awk-Programm im apt-Zweig nicht gefunden"
    return m.group(1)


@pytest.mark.skipif(not shutil.which("awk"), reason="braucht awk")
@pytest.mark.parametrize("source", ["helper", "command"])
def test_refresh_awk_program_keeps_errors_and_drops_progress(source, tmp_path):
    text = _HELPER_SCRIPT.read_text(encoding="utf-8") if source == "helper" else up.REFRESH_COMMAND
    program = tmp_path / "refresh.awk"
    program.write_text(_refresh_awk(text) + "\n", encoding="ascii", newline="\n")
    repo_error = "Err:4 https://user:" "geheim@repo.example/debian bookworm InRelease"
    fetch_warning = "W: Failed to fetch https://repo.example/debian/dists/x"
    dcs_warning = "W: Failed to fetch https://repo.example/debian/dists/y"
    sample = ("Hit:1 http://deb.debian.org/debian bookworm InRelease\nGet:2 http://x/y z\nIgn:3 http://x/y z\n"
              f"{repo_error}\n  401  Unauthorized\n\x1b(B{fetch_warning}\n"
              f"W: \x1bP1;2|Terminaldaten\x1b\\{dcs_warning.removeprefix('W: ')}\n"
              "W: Some index files failed to download.\nE: Fehler\nReading package lists...\n")
    for failed, expected in [
        ("0", [repo_error, fetch_warning, dcs_warning, "W: Some index files failed to download.", "E: Fehler"]),
        ("100", [repo_error, "  401  Unauthorized", fetch_warning, dcs_warning,
                 "W: Some index files failed to download.", "E: Fehler", "Reading package lists..."]),
    ]:
        out = subprocess.run(["awk", "-v", f"failed={failed}", "-f", str(program)], input=sample, capture_output=True,
                             text=True, timeout=10, check=False, env={**os.environ, "LC_ALL": "C"})
        assert out.returncode == 0 and not out.stderr, out.stderr
        assert out.stdout.splitlines() == expected


def test_failed_phasing_run_hides_credentials_and_is_bounded(tmp_path):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("braucht eine POSIX-Shell")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    warning = "E: Failed to fetch https://repo.example/debian/dists/x  Permission denied"
    lines = "\n".join([warning.replace("https://", "https://user:" "geheim@", 1)]
                      + [f"E: Fehler {i} " + "x" * 800 for i in range(40)])
    (bindir / "apt-get").write_text(f"#!/bin/sh\ncat >&2 <<'X'\n{lines}\nX\nexit 100\n", encoding="utf-8", newline="\n")
    (bindir / "apt-get").chmod(0o755)
    script = 'export PATH="$PWD/bin:/usr/bin:/bin"; ' + up.PHASING_COMMAND + "\n"
    out = subprocess.run([shell, "-s"], cwd=tmp_path, input=script, capture_output=True, text=True, timeout=15, check=False)
    assert out.returncode == 0, out.stderr
    assert "geheim" not in out.stdout and "user:" not in out.stdout
    assert warning in out.stdout
    got = out.stdout.splitlines()
    assert got[:2] == ["@@phasing", "rc inst 100"] and "rc all 100" in got
    assert len(got) == 3 + 2 * 20
    assert all(len(line) <= 500 for line in got)
    status = up.parse_status("@@pm\napt\n@@list\nrc list 0\n" + out.stdout + "@@end\n")
    assert status.error is None and status.error_kind is None and status.phasing == "unavailable"
