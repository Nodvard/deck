import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


LXC_CPU_SOURCE = "@@cpu_source\nfuse.lxcfs /proc/stat 41"


@pytest.fixture(autouse=True)
def system_path(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions/system/src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_system"):
            del sys.modules[name]


@pytest.fixture
def lxc_stat():
    samples = []
    for n in range(2):
        cores = [f"cpu{i} {1000 + n * i * 10} 0 {500 + n * 10} {8000 + n * (90 - i * 10)} 0 0 0 0 0 0"
                 for i in range(8)]
        total = f"cpu  {8000 + n * 280} 0 {4000 + n * 80} {64000 + n * 440} 0 0 0 0 0 0"
        samples.append([total, *cores])
    return samples


@pytest.mark.parametrize("virt,kind", [("lxc", "server"), ("lxc-libvirt", "server"), ("", "lxc")])
def test_lxc_cpu_from_two_samples(lxc_stat, virt, kind):
    from nodvard_deck_ext_system.live import metrics_from_live, parse_live
    from nodvard_deck_ext_system.sysinfo import parse_system_info

    host = SimpleNamespace(kind=kind)
    text = "\n".join([
        "@@virt", virt, LXC_CPU_SOURCE, "@@t0", "1234.00", "@@stat0", *lxc_stat[0],
        "@@t1", "1235.00", LXC_CPU_SOURCE, "@@stat1", *lxc_stat[1],
        "@@fs", "/dev/root ext4 1000 910 90 91% /",
        "/dev/data btrfs 1000 600 400 60% /srv",
        "/dev/data btrfs 1000 600 400 60% /srv/snapshots",
        "/dev/efi vfat 1000 900 100 90% /boot/efi", "@@dfstatus", "ok", "@@dfcomplete", "@@end",
    ])
    live = parse_live(text, host=host)
    assert live["cpu"]["total"] == {"percent": 45.0, "user": 35.0, "system": 10.0, "iowait": 0.0, "steal": 0.0}
    assert live["cpu"]["cores"] == 8
    assert live["cpu"]["per_core"] == [
        {"id": i, "percent": float(10 + i * 10), "freq_mhz": None} for i in range(8)
    ]
    values = metrics_from_live(live)
    assert values["cpu_percent"] == 45.0
    assert {key: value for key, value in values.items() if key.startswith("fs_used_percent:")} == {
        "fs_used_percent:/": 91.0, "fs_used_percent:/srv": 60.0,
    }
    info = parse_system_info("\n".join([
        "@@virt", virt, "@@cpus", "8", LXC_CPU_SOURCE, "@@cpu", lxc_stat[0][0],
        LXC_CPU_SOURCE, "@@cpu", lxc_stat[1][0], "@@end",
    ]), host=host)
    assert info["cpu_percent"] == 45.0


@pytest.mark.parametrize("source", ["", "proc / 30", "fuse.lxcfs /proc/meminfo 41"])
def test_lxc_ignores_cpu_without_guest_source(lxc_stat, source):
    from nodvard_deck_ext_system.live import metrics_from_live, parse_live
    from nodvard_deck_ext_system.sysinfo import parse_system_info

    prefix = f"@@virt\nlxc\n{LXC_CPU_SOURCE}\n@@cpu_source\n{source}\n"
    info = parse_system_info(prefix + "\n".join(["@@cpu", lxc_stat[0][0], lxc_stat[1][0], "@@end"]))
    live = parse_live(prefix + "\n".join(["@@stat0", *lxc_stat[0], "@@stat1", *lxc_stat[1], "@@end"]))

    assert info["cpu_percent"] is None
    assert live["cpu"]["total"] is None
    assert [core["percent"] for core in live["cpu"]["per_core"]] == [None] * 8
    assert "cpu_percent" not in metrics_from_live(live)
    assert "cpu_iowait_percent" not in metrics_from_live(live)


@pytest.mark.skipif(not shutil.which("sh") or not shutil.which("awk"), reason="braucht sh und awk")
@pytest.mark.parametrize(("mount_id", "source"), [(41, "fuse.lxcfs /proc/stat 41\n"), (42, "proc /stat 42\n"), (30, "")])
def test_cpu_source_uses_the_open_files_mount(tmp_path, mount_id, source):
    from nodvard_deck_ext_system.sysinfo import CPU_SAMPLE_CMD

    (tmp_path / "stat").touch()
    (tmp_path / "fdinfo").write_text(f"pos:\t0\nflags:\t0100000\nmnt_id:\t{mount_id}\n", encoding="ascii")
    (tmp_path / "mountinfo").write_text(
        "30 20 0:25 / /proc rw - proc proc rw\n"
        "41 30 0:35 /proc/stat /proc/stat rw shared:2 - fuse.lxcfs lxcfs rw\n"
        "42 41 0:25 /stat /proc/stat rw - proc proc rw\n",
        encoding="ascii",
    )
    script = (CPU_SAMPLE_CMD.replace("/proc/self/fdinfo/3", "fdinfo")
              .replace("/proc/self/mountinfo", "mountinfo").replace("3</proc/stat", "3<stat")
              + "read_cpu cpu head -n 1\n")
    result = subprocess.run([shutil.which("sh"), "-c", script], cwd=tmp_path, check=True,
                            capture_output=True, text=True, timeout=5)

    assert result.stdout == "@@cpu_source\n" + source + "@@cpu\n"


@pytest.mark.skipif(not shutil.which("sh") or not shutil.which("awk"), reason="braucht sh und awk")
@pytest.mark.parametrize("view", ["info", "live"])
@pytest.mark.parametrize("mount_change", ["none", "after_check", "between_samples", "other_lxcfs"])
def test_cpu_samples_follow_their_open_file(tmp_path, lxc_stat, view, mount_change):
    from nodvard_deck_ext_system.live import LIVE_SCRIPT, metrics_from_live, parse_live
    from nodvard_deck_ext_system.sysinfo import SCRIPT, VIRT_CMD, _sections, parse_system_info

    first_stat = [*lxc_stat[0], "btime 1700000000"]
    (tmp_path / "stat").write_text("\n".join(first_stat) + "\n", encoding="ascii")
    (tmp_path / "node-stat").write_text(
        "cpu 9000 0 5000 65000 0 0 0 0 0 0\ncpu0 3000 0 1000 10000 0 0 0 0 0 0\nbtime 1600000000\n",
        encoding="ascii",
    )
    next_stat = lxc_stat[1] if mount_change in ("none", "other_lxcfs") else [
        "cpu 9200 0 5020 65800 0 0 0 0 0 0", "cpu0 3100 0 1010 10200 0 0 0 0 0 0",
    ]
    boot_time = 1700000000 if mount_change in ("none", "other_lxcfs") else 1600000000
    next_stat = [*next_stat, f"btime {boot_time}"]
    (tmp_path / "next-stat").write_text("\n".join(next_stat) + "\n", encoding="ascii")
    (tmp_path / "fdinfo").write_text("mnt_id:\t41\n", encoding="ascii")
    (tmp_path / "node-fdinfo").write_text("mnt_id:\t30\n", encoding="ascii")
    (tmp_path / "other-fdinfo").write_text("mnt_id:\t43\n", encoding="ascii")
    (tmp_path / "mountinfo").write_text(
        "30 20 0:25 / /proc rw - proc proc rw\n"
        "41 30 0:35 /proc/stat /proc/stat rw - fuse.lxcfs lxcfs rw\n"
        "43 41 0:36 /proc/stat /proc/stat rw - fuse.lxcfs lxcfs rw\n",
        encoding="ascii",
    )
    hooks = ""
    if mount_change == "after_check":
        # Der offene Deskriptor behält die Gastdatei, auch wenn der Pfad schon zum Knoten führt.
        hooks = """awk() {
    command awk "$@" || return
    if [ -f node-stat ]; then
        mv stat guest-stat && mv node-stat stat && mv node-fdinfo fdinfo
    fi
}
"""
    hooks += "sleep() { mv -f next-stat stat; "
    if mount_change == "between_samples":
        hooks += "mv node-fdinfo fdinfo; "
    if mount_change == "other_lxcfs":
        hooks += "mv other-fdinfo fdinfo; "
    hooks += "}\n"

    script = SCRIPT if view == "info" else LIVE_SCRIPT
    script = script.split("echo @@mem;", 1)[0].replace(VIRT_CMD, "echo @@virt; echo lxc\n")
    script = "\n".join(
        line for line in script.splitlines()
        if not line.startswith("echo @@") or line.startswith(("echo @@virt", "echo @@cpu", "echo @@stat"))
    ) + "\n"
    script = (script.replace("/proc/self/fdinfo/3", "fdinfo").replace("/proc/self/mountinfo", "mountinfo")
              .replace("</proc/stat", "<stat").replace(" /proc/stat\n", " stat\n")
              .replace(" /proc/stat;", " stat;") + "echo @@end\n")
    result = subprocess.run([shutil.which("sh"), "-c", hooks + script], cwd=tmp_path, check=True,
                            capture_output=True, text=True, timeout=20)

    expected = 45.0 if mount_change == "none" else None
    sections = _sections(result.stdout)
    if view == "info":
        assert parse_system_info(result.stdout)["cpu_percent"] == expected
        assert sections["cpu"] == [lxc_stat[0][0], next_stat[0]]
    else:
        live = parse_live(result.stdout)
        assert metrics_from_live(live).get("cpu_percent") == expected
        if expected is None:
            assert all(core["percent"] is None for core in live["cpu"]["per_core"])
        assert sections["stat0"] == first_stat
        assert sections["stat1"] == next_stat
        expected_boot = 1700000000 if mount_change in ("none", "other_lxcfs") else None
        assert live["boot_time_s"] == expected_boot
        assert "boot_time_s" not in metrics_from_live(live)


@pytest.mark.parametrize(("source", "expected"), [
    ("fuse.lxcfs /proc/stat 41", (1700000000.0, 120.0)),
    ("proc /stat 42", None),
    ("", None),
])
async def test_lxc_ssh_boot_time_requires_the_guest_stat_mount(source, expected):
    from nodvard_deck_ext_system import SshMetricsProvider

    async def run(host, command, **kwargs):
        stdout = f"@@virt\nlxc\n@@uptime\n120.0\n@@cpu_source\n{source}\n@@stat\nbtime 1700000000\n"
        return SimpleNamespace(stdout=stdout, exit_code=0)

    provider = SshMetricsProvider(SimpleNamespace(exec=SimpleNamespace(run=run)))
    assert await provider.boot_sample(SimpleNamespace(kind="lxc")) == expected


@pytest.mark.parametrize(("virt", "stat", "uptime", "boot", "boot_uptime"), [
    ("none", "", "120", None, 120),
    ("none", "btime 1700000000", "", 1700000000, None),
    ("lxc", "", "600", None, None),
])
async def test_live_sample_forwards_only_guest_boot_measurements(virt, stat, uptime, boot, boot_uptime):
    from nodvard_deck_ext_system import SshMetricsProvider

    async def run(host, command, **kwargs):
        stdout = f"@@virt\n{virt}\n@@t1\n{uptime}\n@@stat1\n{stat}\n@@end\n"
        return SimpleNamespace(stdout=stdout, exit_code=0)

    provider = SshMetricsProvider(SimpleNamespace(exec=SimpleNamespace(run=run)))
    values = await provider.sample(SimpleNamespace(id="guest", kind="server", metadata={}))
    assert values.get("uptime_s") == (float(uptime) if uptime else None)
    assert values.get("boot_time_s") == boot
    assert values.get("boot_uptime_s") == boot_uptime


@pytest.mark.parametrize("virt", ["lxc", "none"])
def test_backwards_cpu_counter_is_missing(virt):
    from nodvard_deck_ext_system.live import metrics_from_live, parse_live
    from nodvard_deck_ext_system.sysinfo import parse_system_info

    prefix = f"@@virt\n{virt}\n{LXC_CPU_SOURCE}\n{LXC_CPU_SOURCE}\n"
    before = "cpu 100 0 100 100 30 0 0 0"
    after = "cpu 90 0 115 190 30 0 0 0"
    info = parse_system_info(f"{prefix}@@cpu\n{before}\n{after}\n@@end\n")
    live = parse_live(f"{prefix}@@stat0\n{before}\n{before.replace('cpu ', 'cpu0 ')}\n"
                      f"@@stat1\n{after}\n{after.replace('cpu ', 'cpu0 ')}\n@@end\n")

    assert (info["cpu_percent"], live["cpu"]["total"]) == (None, None)
    assert live["cpu"]["per_core"][0]["percent"] is None
    assert "cpu_percent" not in metrics_from_live(live)
    assert "cpu_iowait_percent" not in metrics_from_live(live)


@pytest.mark.parametrize("virt", ["lxc", "none"])
def test_decreasing_iowait_keeps_cpu_usage(virt):
    from nodvard_deck_ext_system.live import metrics_from_live, parse_live
    from nodvard_deck_ext_system.sysinfo import parse_system_info

    prefix = f"@@virt\n{virt}\n{LXC_CPU_SOURCE}\n{LXC_CPU_SOURCE}\n"
    before = "cpu 100 0 100 100 30 0 0 0"
    after = "cpu 115 0 100 190 25 0 0 0"
    info = parse_system_info(f"{prefix}@@cpu\n{before}\n{after}\n@@end\n")
    live = parse_live(f"{prefix}@@stat0\n{before}\n{before.replace('cpu ', 'cpu0 ')}\n"
                      f"@@stat1\n{after}\n{after.replace('cpu ', 'cpu0 ')}\n@@end\n")

    assert info["cpu_percent"] == 15.0
    assert live["cpu"]["per_core"][0]["percent"] == 15.0
    assert metrics_from_live(live) == {"cpu_percent": 15.0, "cpu_iowait_percent": 0.0}


@pytest.mark.parametrize("invalid", ["²", "kaputt", "9" * 4301], ids=["unicode", "text", "zu-lang"])
def test_invalid_cpu_sample_is_missing(lxc_stat, invalid):
    from nodvard_deck_ext_system.live import parse_live
    from nodvard_deck_ext_system.sysinfo import parse_system_info

    prefix = f"@@virt\nlxc\n{LXC_CPU_SOURCE}\n{LXC_CPU_SOURCE}\n"
    broken = [f"cpu  {invalid} 0 4000 64000 0 0 0 0", lxc_stat[0][1].replace("1000", invalid)]
    info = parse_system_info(prefix + "\n".join(["@@cpu", broken[0], lxc_stat[1][0], "@@end"]))
    live = parse_live(prefix + "\n".join(["@@stat0", *broken, lxc_stat[0][2], "@@stat1", *lxc_stat[1], "@@end"]))

    assert info["cpu_percent"] is None
    assert live["cpu"]["total"] is None
    assert [core["percent"] for core in live["cpu"]["per_core"]] == [None, 20.0]
