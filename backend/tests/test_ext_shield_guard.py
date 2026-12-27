"""Einbruchschutz und Datei-Waechter in Nodvard Shield: Auswertung und Ablauf mit Fake-Kontext."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from base64 import b64encode
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from shield_test_helpers import FakeActions
from exec_gate_helpers import ReadingExec
from nodvard_deck.core.deny_patterns import match_deny_patterns

SHA_A = "a" * 64
SHA_B = "b" * 64


@pytest.fixture(autouse=True)
def _shield_imports(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"))

    def shield_modules():
        return [name for name in sys.modules if name == "nodvard_deck_ext_shield"
                or name.startswith("nodvard_deck_ext_shield.")]

    previous = {name: sys.modules.pop(name) for name in shield_modules()}
    try:
        yield
    finally:
        for name in shield_modules():
            del sys.modules[name]
        sys.modules.update(previous)


@pytest.fixture
def ix(_shield_imports):
    from nodvard_deck_ext_shield import intrusion

    return intrusion


@pytest.fixture
def shield_guard(_shield_imports):
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    return Guard, Defender


def _output(*, ssh: str = "", f2b: str = "none", ports: str = "", containers: str = "", cgroups: str = "",
            files: str = "", bins: str = "") -> str:
    proof = ["!socket-fds"]
    for row in cgroups.splitlines():
        pid, path = row.split("|", 1)
        proof.append(f"{pid}|{b64encode(path.encode()).decode()}")
    if cgroups:
        rows = []
        for line in ports.splitlines():
            owners = re.findall(r"pid=(\d+),fd=(\d+)", line)
            if owners:
                inode = line.split()[4].rsplit(":", 1)[1]
                line += f" ino:{inode} sk:1"
                proof.extend(f"fd|{pid}|{fd}|{inode}" for pid, fd in owners)
            rows.append(line)
        ports = "\n".join(rows)
    evidence = "\n".join(proof)
    return (f"@@uid\n0\n@@ssh\n{ssh}\n@@f2b\n{f2b}\n@@ports\n{ports}\n@@containers\n{containers}"
            f"\n@@cgroups64\n{evidence}\n@@files\n{files}\n@@bins\n{bins}\n@@end\n")


SSH_LINES = "\n".join([
    "1758800000.100000 pve2 sshd[100]: Invalid user admin from 203.0.113.9 port 40000",
    "1758800001.100000 pve2 sshd[100]: Failed password for invalid user admin from 203.0.113.9 port 40000 ssh2",
    "1758800002.100000 pve2 sshd[101]: Failed password for root from 203.0.113.9 port 40001 ssh2",
    "1758800003.100000 pve2 sshd[102]: Failed password for root from 198.51.100.7 port 50000 ssh2",
    "1758800004.100000 pve2 sshd[103]: Connection closed by authenticating user root 198.51.100.7 port 50001 [preauth]",
    "1758800100.100000 pve2 sshd[104]: Accepted publickey for root from 192.168.1.20 port 51000 ssh2: ED25519 SHA256:x",
    "Sep 25 10:00:00 pve2 sshd[105]: Accepted password for anna from 192.168.1.21 port 51001 ssh2",
])


F2B = """running
@@jail sshd
Status for the jail: sshd
|- Filter
|  |- Currently failed:	1
|  |- Total failed:	57
|  `- Journal matches:	_SYSTEMD_UNIT=sshd.service + _COMM=sshd
`- Actions
   |- Currently banned:	2
   |- Total banned:	9
   `- Banned IP list:	198.51.100.7 2001:db8::1"""

PORTS = "\n".join([
    'tcp   LISTEN 0      128          0.0.0.0:22        0.0.0.0:*    users:(("sshd",pid=812,fd=3))',
    'tcp   LISTEN 0      128             [::]:22           [::]:*    users:(("sshd",pid=812,fd=4))',
    'tcp   LISTEN 0      4096       127.0.0.1:5432      0.0.0.0:*    users:(("postgres",pid=900,fd=5))',
    'udp   UNCONN 0      0            0.0.0.0:68        0.0.0.0:*    users:(("dhclient",pid=77,fd=6))',
])


@pytest.mark.parametrize(("rows", "readable"), [
    ("", True), ("==> /var/log/auth.log <==", True), ("!partial", True),
    ("!unavailable", False),
    ("1700000000 host sshd[1]: Accepted publickey for root from 192.0.2.1 port 22 ssh2\n!unavailable", False),
])
def test_ssh_log_found_means_a_readable_source(ix, rows, readable):
    snap = ix.parse_guard(_output(ssh=rows))
    assert snap.ssh_log_found is readable
    assert bool(snap.ssh_window_error) is not readable
    assert snap.failed_total == 0
    assert snap.logins == []


def test_missing_ssh_section_is_not_a_readable_source(ix):
    snap = ix.parse_guard("@@uid\n0\n@@end\n")
    assert not snap.ssh_log_found


def test_parse_ssh_counts_each_attempt_once_and_keeps_logins(ix):
    failures, logins = ix.parse_ssh(SSH_LINES.splitlines())
    assert failures["203.0.113.9"].count == 2 and failures["203.0.113.9"].users == {"admin", "root"}
    assert failures["198.51.100.7"].count == 2
    assert failures["203.0.113.9"].last_ts == pytest.approx(1758800002.1)
    assert [(lg.user, lg.ip, lg.method) for lg in logins] == [
        ("root", "192.168.1.20", "publickey"), ("anna", "192.168.1.21", "password"),
    ]
    assert logins[1].ts is None  # auth.log-Format ohne Unix-Zeit


@pytest.mark.parametrize("output", [
    b"@@uid\n\x1b[0m0\n@@files\n@@end\n",
    b"\x1b[0m@@uid\n0\n@@files\n\x1b[0m@@end\n",
    b"Willkommen\n\x1b[0m@@uid\n\x1b[0m0\n@@files\n@@end\n",
])
def test_guard_recognizes_root_with_shell_control_sequences(ix, output):
    text = output.decode()
    assert ix.parse_guard(text).is_root
    assert ix.guard_complete(text)


@pytest.mark.parametrize("uid", [
    "Willkommen im LXC\n0", "Last login: Thu Dec 10 20:22:00\n\n0",
    "\x1b[0mMeldung\r\n\t0\r", "1000\n0",
])
def test_guard_uses_the_uid_after_login_messages(ix, uid):
    snap = ix.parse_guard(_output().replace("@@uid\n0\n", f"@@uid\n{uid}\n"))
    assert snap.is_root and snap.root_error is None


@pytest.mark.parametrize("uid", ["Willkommen\n1000", "0\n1000"])
def test_guard_does_not_take_a_banner_uid_for_root(ix, uid):
    snap = ix.parse_guard(_output().replace("@@uid\n0\n", f"@@uid\n{uid}\n"))
    assert not snap.is_root and snap.root_error is None


@pytest.mark.parametrize("uid,detail", [
    (None, "UID-Abschnitt fehlt"), ("", "Ausgabe war leer"),
    ("root", "keine gültige UID"), ("0\nvertraulicher Banner", "keine gültige UID"),
    ("０", "keine gültige UID"),
])
def test_guard_reports_an_unusable_uid_without_banner_content(ix, uid, detail):
    section = "" if uid is None else f"@@uid\n{uid}\n"
    snap = ix.parse_guard(_output().replace("@@uid\n0\n", section))
    assert not snap.is_root and "id -u" in snap.root_error and detail in snap.root_error
    assert "vertraulich" not in snap.root_error


def test_parse_fail2ban_ports_and_files(ix):
    snap = ix.parse_guard(_output(
        ssh=SSH_LINES, f2b=F2B, ports=PORTS,
        files=f"{SHA_A} 644 root 1758800000 1238 - /etc/passwd",
        bins=f"{SHA_B} 755 root 1758800000 99000 pkg-ok /usr/bin/sudo",
    ))
    assert snap.is_root and snap.fail2ban == "running"
    assert snap.jails["sshd"]["total_failed"] == 57 and snap.jails["sshd"]["currently_banned"] == 2
    assert snap.banned == {"198.51.100.7", "2001:db8::1"}
    assert [(p.port, p.proto, p.process, p.public) for p in snap.ports] == [
        (22, "tcp", "sshd", True), (68, "udp", "dhclient", True), (5432, "tcp", "postgres", False),
    ]
    assert snap.files["/etc/passwd"].sha256 == SHA_A and not snap.files["/etc/passwd"].binary
    assert snap.files["/usr/bin/sudo"].binary and snap.files["/usr/bin/sudo"].verify == "pkg-ok"


@pytest.mark.parametrize(("proto", "address", "table", "encoded", "endian"), [
    ("tcp", "127.0.0.1", "tcp", "0100007F", "1"),
    ("tcp", "0.0.0.0%eth0", "tcp", "00000000", "1"),
    ("udp", "*", "udp6", "00000000000000000000000000000000", "1"),
    ("udp", "[::1]", "udp6", "00000000000000000000000000000001", "256"),
    ("udp", "[::%eth0]", "udp6", "00000000000000000000000000000000", "1"),
    ("tcp", "[2001:db8::1]", "tcp6", "B80D0120000000000000000001000000", "1"),
])
@pytest.mark.parametrize("proof", ["matching", "other-inode", "ambiguous", "unavailable"])
def test_plain_port_scan_needs_independent_inode_evidence(ix, proto, address, table, encoded, endian, proof):
    group = f"0::/docker/{SHA_A}"
    instance = f"{SHA_A}|/ha|homeassistant/home-assistant:stable|host|100"
    listener = _ss(proto, 45001, "python3", address).replace("pid=11", "pid=200")
    scan = _output(ports=listener, containers=instance, cgroups=f"100|{group}\n200|{group}")
    scan = scan.replace(" ino:45001 sk:1", "")
    state = "0A" if proto == "tcp" else "07"
    row = f"proc|{table}|{encoded}:AFC9|{state}|"
    proc = {"matching": [f"{row}45001"], "other-inode": [f"{row}45002"],
            "ambiguous": [f"{row}45001", f"{row}45002"], "unavailable": []}[proof]
    scan = scan.replace("@@ports\n", f"@@ports\n!proc-net:{endian}\n" + "".join(f"{line}\n" for line in proc))
    [port] = ix.parse_guard(scan).ports
    assert port.container_id == (SHA_A if proof == "matching" else None)


@pytest.mark.parametrize("address", ["0.0.0.0%lo", "[::%lo]", "[::1%lo]"])
def test_ports_bound_to_loopback_device_are_local(ix, address):
    line = PORTS.splitlines()[0].replace("0.0.0.0:22", f"{address}:22")
    port, = ix.parse_ports([line])
    assert not port.public
    assert port.address == address


@pytest.mark.parametrize("reverse", [False, True])
def test_public_binding_wins_over_loopback_device(ix, reverse):
    line = PORTS.splitlines()[0]
    lines = [line, line.replace("0.0.0.0:22", "0.0.0.0%lo:22")]
    port, = ix.parse_ports(lines[::-1] if reverse else lines)
    assert port.public
    assert port.address == "0.0.0.0"


@pytest.mark.parametrize("address", ["0.0.0.0%eth0", "[::%eth0]", "0.0.0.0%lo0", "0.0.0.0%lo:1"])
def test_other_device_bindings_stay_public(ix, address):
    line = PORTS.splitlines()[0].replace("0.0.0.0:22", f"{address}:22")
    port, = ix.parse_ports([line])
    assert port.public


def test_diff_files_rates_changes(ix):
    accepted = {
        "/etc/passwd": {"sha256": SHA_A, "mode": "644", "owner": "root"},
        "/usr/bin/sudo": {"sha256": SHA_A, "mode": "4755", "owner": "root"},
        "/usr/bin/ps": {"sha256": SHA_A, "mode": "755", "owner": "root"},
        "/etc/cron.d/old": {"sha256": SHA_A, "mode": "644", "owner": "root"},
    }
    current = ix.parse_files([
        f"{SHA_A} 666 root 1 10 - /etc/passwd",
        f"{SHA_B} 644 root 1 10 - /root/.ssh/authorized_keys",
    ], binary=False)
    current.update(ix.parse_files([
        f"{SHA_B} 4755 root 1 10 pkg-ok /usr/bin/sudo",
        f"{SHA_B} 755 root 1 10 pkg-mismatch /usr/bin/ps",
    ], binary=True))
    changes = {c.path: c for c in ix.diff_files(accepted, current)}
    assert changes["/etc/passwd"].note == "Rechte 644 → 666 geändert" and changes["/etc/passwd"].severity == "warning"
    assert changes["/root/.ssh/authorized_keys"].change == "added" and "SSH-Schlüssel" in changes["/root/.ssh/authorized_keys"].note
    assert changes["/usr/bin/sudo"].auto_accept and changes["/usr/bin/sudo"].severity == "info"
    assert changes["/usr/bin/ps"].severity == "critical" and "Rootkit" in changes["/usr/bin/ps"].note
    assert changes["/etc/cron.d/old"].change == "removed"


@pytest.mark.parametrize(("mode", "owner"), [("4755", "root"), ("755", "deck")])
@pytest.mark.parametrize("sha", [SHA_A, SHA_B], ids=["gleicher-inhalt", "neuer-inhalt"])
def test_package_checksum_does_not_confirm_changed_metadata(ix, mode, owner, sha):
    path = "/usr/bin/ls"
    accepted = {path: {"sha256": SHA_A, "mode": "755", "owner": "root"}}
    current = ix.parse_files([f"{sha} {mode} {owner} 1 10 pkg-ok {path}"], binary=True)
    [change] = ix.diff_files(accepted, current)
    assert change.severity == "warning"
    assert not change.auto_accept


def test_guard_keeps_watching_a_file_with_non_utf8_name(ix):
    raw_path = b"/etc/cron.d/job-\xff"
    legacy_path = raw_path.decode("utf-8", errors="replace")
    old = ix.parse_guard(_output(files=f"{SHA_A} 644 root 1 10 - {legacy_path}"))
    accepted = {path: ix.file_entry_dict(entry) for path, entry in old.files.items()}
    path64 = b64encode(raw_path).decode("ascii")
    same = ix.parse_guard(_output(files=f"{SHA_A} 644 root 1 10 - b64:{path64}"))
    changed = ix.parse_guard(_output(files=f"{SHA_B} 644 root 2 10 - b64:{path64}"))
    ix.migrate_file_keys(accepted, same.files)
    assert ix.diff_files(accepted, same.files) == []
    assert [(change.path, change.change) for change in ix.diff_files(accepted, changed.files)] == [(f"b64:{path64}", "changed")]
    assert ix.parse_files([f"{SHA_A} 644 root 1 10 - b64:{b64encode(b'b64:invalid').decode()}"], binary=False) == {}


def test_legacy_replacement_character_does_not_replace_an_exact_filename(ix):
    exact = "/etc/cron.d/job-�"
    line = f"{SHA_A} 644 root 1 10 - {exact}"
    accepted = {path: ix.file_entry_dict(entry) for path, entry in ix.parse_files([line], binary=False).items()}
    raw = b"/etc/cron.d/job-\xff"
    encoded = b64encode(raw).decode()
    current = ix.parse_files([line, f"{SHA_B} 644 root 1 10 - b64:{encoded}"], binary=False)
    ix.migrate_file_keys(accepted, current)
    [change] = ix.diff_files(accepted, current)
    assert (change.path, change.change) == (f"b64:{encoded}", "added")


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0)])
async def test_guard_compares_and_accepts_each_raw_filename(shield_guard, order):
    Guard, Defender = shield_guard
    names = [b"/etc/cron.d/job-\xff", b"/etc/cron.d/job-\xfe", "/etc/cron.d/job-�".encode()]

    def scan(hashes):
        return _output(files="\n".join(
            f"{hashes[i]} 644 root 1 10 - b64:{b64encode(names[i]).decode()}" for i in order
        ))

    first = scan([SHA_A] * 3)
    changed = scan([SHA_B, SHA_B, SHA_A])
    remaining = scan([SHA_B, "c" * 64, SHA_A])
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [first, changed, changed, remaining])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [event] = await guard.list_events()
        changes = event["detail"]["changes"]
        assert len(changes) == 2 and {c["change"] for c in changes} == {"changed"}
        assert len({c["path"] for c in changes}) == 2
        assert await guard.acknowledge(event["id"])
        assert (await guard.overview())["hosts"][0]["view"]["files_pending"] == []
        assert await guard.inspect(ctx._host) == {"events": 1}
        [event] = await guard.list_events()
        [change] = event["detail"]["changes"]
        assert change["path"] in {c["path"] for c in changes}
        assert change["change"] == "changed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("exact_present", [False, True])
async def test_ambiguous_legacy_file_event_stays_open(shield_guard, exact_present, bulk):
    from datetime import timedelta

    from nodvard_deck_ext_shield.guard import GuardUnavailable
    from nodvard_deck_ext_shield.models import SecurityEventRecord

    Guard, Defender = shield_guard
    path = "/etc/cron.d/job-\ufffd"
    other = "/etc/cron.d/other"
    before = _output(files=f"{SHA_A} 644 root 1 10 - {path}\n{SHA_A} 644 root 1 10 - {other}")
    changed = [f"{SHA_B} 644 root 2 10 - {name}" for name in (path, other)]
    raw = b64encode(b"/etc/cron.d/job-\xff").decode()
    current = _output(files="\n".join([
        *(changed if exact_present else changed[1:]),
        f"{SHA_A} 644 root 3 10 - b64:{raw}",
    ]))
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [before, _output(files="\n".join(changed)), current, current])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [event] = await guard.list_events()
        async with ctx.db.session() as session:
            row = await session.get(SecurityEventRecord, event["id"])
            row.detail = {"changes": [
                {key: value for key, value in change.items() if key != "file_key"}
                for change in row.detail["changes"]
            ]}
        stored = await load_files(ctx)
        if bulk:
            assert await guard.acknowledge_all(event_ids={event["id"]}) == (0, 1)
        else:
            with pytest.raises(GuardUnavailable, match="eindeutig"):
                await guard.acknowledge(event["id"])
        assert [e["id"] for e in await guard.list_events()] == [event["id"]]
        assert await load_files(ctx) == stored
        assert await guard.inspect(ctx._host) == {"events": 1}
        new = next(e for e in await guard.list_events() if e["id"] != event["id"])
        if bulk:
            async with ctx.db.session() as session:
                old_row = await session.get(SecurityEventRecord, event["id"])
                new_row = await session.get(SecurityEventRecord, new["id"])
                old_row.created_at = new_row.created_at + timedelta(seconds=1)
            assert await guard.acknowledge_all(event_ids={event["id"], new["id"]}) == (1, 1)
        else:
            assert await guard.acknowledge(new["id"])
        assert (await load_files(ctx))["accepted"][f"b64:{raw}"]["sha256"] == SHA_A
    finally:
        await engine.dispose()


def test_commands_are_safe(ix):
    cmd = ix.guard_command(["/etc/passwd", "/home/*/.ssh/authorized_keys", "/tmp/x; rm -rf /", "/etc/../../x"])
    assert "rm -rf" not in cmd and "/etc/../../x" not in cmd and "/home/*/.ssh/authorized_keys" in cmd
    assert match_deny_patterns(cmd) is None
    assert ix.ban_command("203.0.113.9") == "fail2ban-client set sshd banip 203.0.113.9"
    assert ix.ban_command("2001:db8::1", unban=True) == "fail2ban-client set sshd unbanip 2001:db8::1"
    for bad in ("1.2.3.4; reboot", "evil"):
        with pytest.raises(ValueError):
            ix.ban_command(bad)


# Der Benutzername kommt vom Angreifer. "x from fe80::1%$(...)" als Name
# ergab bisher die "IP" fe80::1%$(...) (IPv6-Scope-ID laesst ipaddress durch), und
# "Sperren" fuehrte das $(...) als root aus.
INJECTED_SSH = [
    "1758800000.100000 pve2 sshd[100]: Invalid user x from fe80::1%$(touch${IFS}zz_pwned_marker) from 203.0.113.5 port 4242",
    # Per `logger -t sshd` kann jeder lokale Nutzer beliebige Zeilen ins Journal schreiben.
    "1758800001.100000 pve2 sshd[101]: Failed password for root from fe80::1%$(id) port 22 ssh2",
    "1758800002.100000 pve2 sshd[102]: Connection closed by authenticating user root fe80::1%a;id port 22 [preauth]",
    "1758800003.100000 pve2 sshd[103]: Accepted password for root from fe80::1%`id` port 22 ssh2",
]


def test_injected_scope_id_never_shows_up_as_an_address(ix):
    failures, logins = ix.parse_ssh(INJECTED_SSH)
    assert not [ip for ip in failures if "%" in ip or "$" in ip]
    assert not [lg.ip for lg in logins if "%" in lg.ip]
    _state, jails = ix.parse_jails(["running", "@@jail sshd", "`- Banned IP list:\tfe80::1%$(id) 198.51.100.7"])
    assert jails["sshd"]["banned"] == ["198.51.100.7"]


def test_attacker_chosen_username_cannot_fake_addresses_or_logins(ix):
    """Der Benutzername steht mitten in der Zeile: er darf weder eine fremde Adresse
    zum Angreifer machen (der Admin sperrt sich sonst selbst aus) noch eine Anmeldung
    vortaeuschen (die Adresse gaelte danach als bekannt, ein echter Einbruch von dort
    meldete sich nicht mehr)."""
    lines = [
        "1758800000.1 pve2 sshd[1]: Invalid user x from 192.168.1.20 port 1 from 203.0.113.5 port 4242",
        "1758800001.1 pve2 sshd[2]: Invalid user x Accepted password for root from 198.51.100.1 port 1 from 203.0.113.5 port 4243",
        ("1758800002.1 pve2 sshd[3]: Failed password for invalid user x Connection closed by authenticating user root "
         "192.168.1.21 port 1 from 203.0.113.5 port 4244 ssh2"),
        ("1758800003.1 pve2 sshd-session[4]: Invalid user x]: Accepted password for root from 198.51.100.2 port 1 "
         "from 203.0.113.5 port 4245"),
        "Sep 25 10:00:00 pve2 sshd[5]: Invalid user a b from 203.0.113.5",  # aelteres sshd ohne Port
    ]
    failures, logins = ix.parse_ssh(lines)
    assert logins == []
    assert set(failures) == {"203.0.113.5"} and failures["203.0.113.5"].count == 4
    assert "x from 192.168.1.20 port 1" in failures["203.0.113.5"].users


@pytest.mark.parametrize("bad", ["fe80::1%$(id)", "fe80::1%eth0", "fe80::1%a;id", "fe80::1%`id`", "", " 1.2.3.4"])
def test_ban_command_rejects_scope_ids_and_junk(ix, bad):
    with pytest.raises(ValueError):
        ix.ban_command(bad)


@pytest.mark.parametrize("jail", ["sshd; id", "-x", "", "sshd$(id)", "a" * 65])
def test_ban_command_rejects_bad_jail_names(ix, jail):
    with pytest.raises(ValueError):
        ix.ban_command("203.0.113.9", jail)


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_ban_command_never_executes_anything_in_a_real_shell(ix, tmp_path):
    from nodvard_deck_ext_shield.antivirus import as_root

    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "fail2ban-client"
    stub.write_text("#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\"; done > \"$ARGS_FILE\"\n")
    stub.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "ARGS_FILE": str(tmp_path / "args")}
    fake_root = "id() { echo 0; }; "  # wie beim Dashboard als root: as_root nimmt den direkten Zweig
    candidates = [
        ("203.0.113.9", "sshd"), ("2001:db8::1", "sshd"),
        ("fe80::1%$(touch${IFS}zz_pwned_marker)", "sshd"), ("fe80::1%`touch${IFS}zz_pwned_marker`", "sshd"),
        ("fe80::1%a;touch${IFS}zz_pwned_marker", "sshd"), ("203.0.113.9", "sshd;touch${IFS}zz_pwned_marker"),
        ("203.0.113.9", "$(touch${IFS}zz_pwned_marker)"),
    ]
    ran = []
    for ip, jail in candidates:
        try:
            cmd = ix.ban_command(ip, jail)
        except ValueError:
            continue
        out = subprocess.run(["sh", "-c", fake_root + as_root(cmd)], cwd=tmp_path, env=env, capture_output=True, text=True,
                             timeout=30, check=False)
        assert out.returncode == 0, out.stderr
        assert (tmp_path / "args").read_text().splitlines() == ["set", jail, "banip", ip]
        ran.append(ip)
    assert not (tmp_path / "zz_pwned_marker").exists()
    assert ran == ["203.0.113.9", "2001:db8::1"]


def test_ban_route_refuses_injected_addresses_before_proposing():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from nodvard_deck_ext_shield.defender_api import build_routers
    from nodvard_sdk import Actor, Host

    proposed = []

    async def _get(host_id):
        return Host(id="h1", name="pve2", display_name="pve2", address="10.0.0.2") if host_id == "h1" else None

    async def _propose(req, **_kwargs):
        proposed.append(req)
        return SimpleNamespace(action_id="a1", status=SimpleNamespace(value="proposed"))

    ctx = SimpleNamespace(api=SimpleNamespace(current_actor=lambda: Actor.user("u1", "anna"), require_permission=lambda permission: lambda: None), hosts=SimpleNamespace(get=_get),
                          actions=FakeActions(propose=_propose))
    _, manage = build_routers(ctx, SimpleNamespace())
    app = FastAPI()
    app.include_router(manage)
    client = TestClient(app)
    bad = client.post("/defender/hosts/h1/ban", json={"ip": "fe80::1%$(id)"})
    assert bad.status_code == 400 and bad.json()["detail"] == "Ungültige IP-Adresse."
    bad_jail = client.post("/defender/hosts/h1/ban", json={"ip": "203.0.113.9", "jail": "sshd;id"})
    assert bad_jail.status_code == 400 and bad_jail.json()["detail"] == "Ungültiger Jail-Name."
    assert proposed == []
    ok = client.post("/defender/hosts/h1/ban", json={"ip": " 2001:db8::1 ", "unban": True})
    assert ok.status_code == 200, ok.text
    # jail und unban stehen mit im Payload -- daraus baut der Executor den Befehl neu.
    assert proposed[0].payload == {"command": "fail2ban-client set sshd unbanip 2001:db8::1", "ip": "2001:db8::1",
                                   "jail": "sshd", "unban": True}


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell (Git-Bash-sh scheitert an Windows-Pfaden)")
def test_guard_command_runs_in_a_real_shell(ix, tmp_path):
    f = tmp_path / "watched.conf"
    f.write_text("x=1\n")
    env = _guard_test_env(tmp_path)
    calls = tmp_path / "docker.calls"
    env["DOCKER_CALLS"] = str(calls)
    docker = tmp_path / "bin" / "docker"
    docker.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$DOCKER_CALLS\"\n")
    out = subprocess.run(["sh", "-c", ix.guard_command([str(f)])], env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    snap = ix.parse_guard(out.stdout)
    assert str(f) in snap.files and snap.files[str(f)].size == 4
    assert not snap.containers_unavailable
    assert calls.read_text().splitlines() == ["ps -q"]


# Ohne root scheitert `fail2ban-client ping` am Socket-Recht (rc 255) --
# das wurde bisher als "gestoppt" gewertet und loeste taeglich einen Fehlalarm aus.
F2B_NO_ACCESS = "ERROR Permission denied to socket: /var/run/fail2ban/fail2ban.sock, (you must be root)"
F2B_NOT_RUNNING = "ERROR Failed to access socket path: /var/run/fail2ban/fail2ban.sock. Is fail2ban running?"


def _guard_test_env(tmp_path: Path) -> dict[str, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("docker", "ss", "sshd", "fail2ban-client", "journalctl"):
        stub = bindir / name
        stub.write_text("#!/bin/sh\n" + ("echo leer\n" if name == "journalctl" else "exit 0\n"))
        stub.chmod(0o755)
    return {"PATH": f"{bindir}:/usr/bin:/bin"}


def _f2b_stub(tmp_path: Path, *, ping_output: str, ping_rc: int) -> dict[str, str]:
    env = _guard_test_env(tmp_path)
    bindir = tmp_path / "bin"
    stub = bindir / "fail2ban-client"
    stub.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = ping ]; then\n"
        f"  if [ {ping_rc} -eq 0 ]; then echo 'Server replied: pong'; else echo '{ping_output}' >&2; fi\n"
        f"  exit {ping_rc}\n"
        "fi\n"
        "if [ \"$1\" = status ] && [ -z \"$2\" ]; then printf 'Status\\n|- Number of jail:\\t1\\n`- Jail list:\\tsshd\\n'; exit 0; fi\n"
        "printf 'Status for the jail: %s\\n`- Actions\\n   |- Currently banned:\\t1\\n   `- Banned IP list:\\t203.0.113.9\\n' \"$2\"\n"
    )
    stub.chmod(0o755)
    return env


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
@pytest.mark.parametrize(("ping_output", "ping_rc", "expected"), [
    (F2B_NO_ACCESS, 255, "noaccess"),
    (F2B_NOT_RUNNING, 255, "stopped"),
    ("", 0, "running"),
])
def test_guard_command_tells_missing_rights_from_a_stopped_fail2ban(ix, tmp_path, ping_output, ping_rc, expected):
    env = _f2b_stub(tmp_path, ping_output=ping_output, ping_rc=ping_rc)
    out = subprocess.run(["sh", "-c", ix.guard_command([])], cwd=tmp_path, env=env, capture_output=True, text=True,
                         timeout=60, check=False)
    assert out.returncode == 0, out.stderr
    snap = ix.parse_guard(out.stdout)
    assert snap.fail2ban == expected
    if expected == "running":
        assert snap.banned == {"203.0.113.9"}
    else:
        assert snap.jails == {}


@pytest.mark.skipif(sys.platform == "win32", reason="braucht eine echte POSIX-Shell")
def test_guard_command_ignores_section_markers_smuggled_in_via_a_process_name(ix, tmp_path):
    """Gleiche Fehlerart wie bei der Scan-Marke im Dateinamen: Der Prozessname in `ss -p` kommt vom
    Programm selbst und darf Zeilenumbrueche enthalten ("a\\n@@ssh\\nb"). Ohne Filter fiele daraus eine Zeile
    `@@ssh` in die Ausgabe, die Auswertung finge den Abschnitt neu an, und alle SSH-Fehlversuche
    und Anmeldungen waeren weg (ebenso `@@f2b` fuer Fail2ban)."""
    env = _f2b_stub(tmp_path, ping_output="", ping_rc=0)
    bindir = tmp_path / "bin"
    (bindir / "ss").write_text(
        "#!/bin/sh\n"
        "cat <<'EOF'\n"
        'tcp LISTEN 0 128 0.0.0.0:4444 0.0.0.0:* users:(("a\n'
        "@@ssh\n"
        "@@f2b\n"
        'b",pid=9,fd=3))\n'
        'tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n'
        "EOF\n"
    )
    (bindir / "journalctl").write_text(
        "#!/bin/sh\necho '{\"__REALTIME_TIMESTAMP\":\"1758800002100000\",\"SYSLOG_IDENTIFIER\":\"sshd\","
        "\"MESSAGE\":\"Failed password for root from 198.51.100.7 port 50000 ssh2\"}'\n"
    )
    for name in ("ss", "journalctl"):
        (bindir / name).chmod(0o755)
    out = subprocess.run(["sh", "-c", ix.guard_command([])], cwd=tmp_path, env=env, capture_output=True, text=True,
                         timeout=60, check=False)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.splitlines()
    assert lines.count("@@ssh") == 1 and lines.count("@@f2b") == 1  # nur die echten Abschnittsmarken
    snap = ix.parse_guard(out.stdout)
    assert set(snap.failures) == {"198.51.100.7"}  # die SSH-Fehlversuche sind noch da
    assert (snap.fail2ban, snap.banned) == ("running", {"203.0.113.9"})  # ebenso Fail2ban
    assert {p.port for p in snap.ports} == {4444, 22}  # der Port des Angreifers bleibt sichtbar


def test_parse_guard_keeps_the_unreadable_fail2ban_state(ix):
    assert ix.parse_guard(_output(f2b="noaccess")).fail2ban == "noaccess"
    assert ix.parse_guard(_output(f2b="stopped")).fail2ban == "stopped"
    assert ix.parse_guard(_output(f2b="kaputt")).fail2ban == "none"


# --- Ablauf ---------------------------------------------------------------------


class _Ctx:
    def __init__(self, sessionmaker, outputs: list[str | bytes], settings=None):
        from nodvard_sdk import Host

        self._sm = sessionmaker
        self.outputs = outputs
        self.commands: list[str] = []
        self.audits: list[dict] = []
        self.notes: list = []
        self._settings_value = settings or {"bruteforce_threshold": 3}
        self._host = Host(id="h1", name="pve2", display_name="pve2", address="10.0.0.2")
        self.settings = SimpleNamespace(get=self._settings)
        self.hosts = SimpleNamespace(list=self._list, get=self._get)
        self.exec = ReadingExec(ext_id="shield", run=self._run)
        self.db = SimpleNamespace(session=self._session)
        self.audit = SimpleNamespace(log=self._audit)
        self.notify = SimpleNamespace(send=self._notify)
        self.ws = SimpleNamespace(broadcast=self._ws)

    async def _settings(self):
        return self._settings_value

    async def _list(self, tag=None):
        return [self._host]

    async def _get(self, host_id):
        return self._host if host_id == "h1" else None

    async def _run(self, host, command, timeout_s=60, *, terminal_controls=False):
        from nodvard_deck.core.ssh import _decode_command_output

        self.commands.append(command)
        out = self.outputs[0] if len(self.outputs) == 1 else self.outputs.pop(0)
        return SimpleNamespace(
            exit_code=0, stdout=_decode_command_output(out, terminal_controls=terminal_controls), stderr="", duration_ms=5,
        )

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
async def test_guard_detects_root_after_a_raw_csi_byte(shield_guard):
    Guard, Defender = shield_guard
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [b"\x9b0m" + _output().encode()])
        guard = Guard(ctx, Defender(ctx))

        assert await guard.inspect(ctx._host) == {"events": 0}
        assert (await guard.overview())["hosts"][0]["view"]["is_root"] is True
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("uid", ["", "root", "0\nvertraulicher Banner"])
async def test_guard_shows_the_failed_uid_check(shield_guard, uid):
    Guard, Defender = shield_guard
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output().replace("@@uid\n0\n", f"@@uid\n{uid}\n")])
        guard = Guard(ctx, Defender(ctx))
        result = await guard.inspect(ctx._host)
        assert "id -u" in result["error"] and "vertraulich" not in result["error"]
        assert (await guard.overview())["hosts"][0]["view"]["error"] == result["error"]
        assert not ctx.notes and not await guard.list_events()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_warning_events_belong_to_their_host_so_a_maintenance_window_can_silence_them():
    """Ein neuer Port (Warnung) nach einem Dienst-Neustart im Wartungsfenster
    darf stumm bleiben -- die Meldung traegt die Host-ID des Servers."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    base_ports = 'tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=3))'
    second = _output(ports=base_ports + '\ntcp LISTEN 0 128 0.0.0.0:8080 0.0.0.0:* users:(("app",pid=66,fd=3))')
    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(ports=base_ports), second])
    guard = Guard(ctx, Defender(ctx))

    await guard.inspect(ctx._host)
    assert (await guard.inspect(ctx._host))["events"] == 1
    assert len(ctx.notes) == 1 and ctx.notes[0].severity.value == "warning"
    assert ctx.notes[0].payload["host_id"] == "h1"
    await engine.dispose()


@pytest.mark.asyncio
async def test_first_look_only_learns_then_changes_raise_events_once():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    base_ports = 'tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=3))'
    first = _output(ports=base_ports, files=f"{SHA_A} 644 root 1 10 - /etc/passwd",
                    ssh="1758800100.1 pve2 sshd[1]: Accepted publickey for root from 192.168.1.20 port 1 ssh2")
    second = _output(
        ports=base_ports + '\ntcp LISTEN 0 128 0.0.0.0:4444 0.0.0.0:* users:(("nc",pid=66,fd=3))',
        files=f"{SHA_B} 644 root 2 11 - /etc/passwd",
        ssh="\n".join([
            "1758800100.1 pve2 sshd[1]: Accepted publickey for root from 192.168.1.20 port 1 ssh2",
            "1758800200.1 pve2 sshd[2]: Accepted password for root from 45.66.77.88 port 2 ssh2",
            "1758800201.1 pve2 sshd[3]: Failed password for root from 203.0.113.9 port 3 ssh2",
            "1758800202.1 pve2 sshd[4]: Failed password for root from 203.0.113.9 port 4 ssh2",
            "1758800203.1 pve2 sshd[5]: Failed password for root from 203.0.113.9 port 5 ssh2",
        ]),
    )
    engine, sm = await _engine()
    ctx = _Ctx(sm, [first, second, second])
    guard = Guard(ctx, Defender(ctx))

    assert (await guard.inspect(ctx._host))["events"] == 0  # erster Blick: nur merken
    assert (await guard.inspect(ctx._host))["events"] == 4
    kinds = {e["kind"]: e for e in await guard.list_events()}
    assert set(kinds) == {"new_port", "new_login_ip", "bruteforce", "file_changed"}
    assert kinds["new_port"]["title"] == "Neuer offener Port: 4444/tcp (nc)"
    assert kinds["bruteforce"]["severity"] == "critical"  # ohne laufendes Fail2ban
    assert kinds["new_login_ip"]["detail"]["logins"][0]["ip"] == "45.66.77.88"
    assert ctx.notes and "4 Sicherheitsereignisse auf pve2" == ctx.notes[0].title
    # Kritisches (hier: Angriff auf SSH ohne Fail2ban) traegt keinen Host-Bezug und wird
    # deshalb nie von einem Wartungsfenster stumm geschaltet.
    assert ctx.notes[0].severity.value == "critical" and "host_id" not in ctx.notes[0].payload

    assert (await guard.inspect(ctx._host))["events"] == 0  # dieselben Befunde melden nicht erneut

    o = await guard.overview()
    view = o["hosts"][0]["view"]
    assert [p["port"] for p in view["ports"] if p["new"]] == [4444]
    assert view["files_pending"] == ["/etc/passwd"] and view["failed_24h"] == 3
    assert o["summary"]["open_events"] == 4

    # Bestaetigen uebernimmt den neuen Stand
    assert await guard.acknowledge(kinds["new_port"]["id"])
    assert await guard.acknowledge(kinds["file_changed"]["id"])
    view = (await guard.overview())["hosts"][0]["view"]
    assert view["files_pending"] == []
    assert (await guard.inspect(ctx._host))["events"] == 0
    view = (await guard.overview())["hosts"][0]["view"]
    assert not any(p["new"] for p in view["ports"])
    assert "shield.guard_acknowledged" in [a["action"] for a in ctx.audits]
    await engine.dispose()


FILES_BEFORE = f"{SHA_A} 644 root 1 10 - /etc/passwd\n{SHA_A} 640 root 1 10 - /etc/shadow"
PASSWD_CHANGED = f"{SHA_B} 644 root 2 11 - /etc/passwd\n{SHA_A} 640 root 1 10 - /etc/shadow"
BOTH_CHANGED = f"{SHA_B} 644 root 2 11 - /etc/passwd\n{SHA_B} 640 root 2 11 - /etc/shadow"


async def _two_file_events(ctx):
    """Zwei offene Ereignisse zu geänderten Dateien auf demselben Server."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    ctx.outputs[:] = [_output(files=FILES_BEFORE), _output(files=PASSWD_CHANGED), _output(files=BOTH_CHANGED)]
    guard = Guard(ctx, Defender(ctx))
    for _ in range(3):
        await guard.inspect(ctx._host)
    events = sorted(await guard.list_events(), key=lambda e: e["title"])
    assert [e["title"] for e in events] == ["Wichtige Datei geändert: /etc/passwd", "Wichtige Datei geändert: /etc/shadow"]
    return guard, events


async def _files(ctx):
    from nodvard_deck_ext_shield.patching import load_baseline

    return await load_baseline(ctx, "h1", "files"), await load_baseline(ctx, "h1", "guard")


@pytest.mark.asyncio
async def test_a_cut_off_answer_raises_no_file_alarm():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import GUARD_INCOMPLETE, Guard

    whole = _output(files=FILES_BEFORE)
    cut = whole[: whole.index("/etc/passwd\n") + len("/etc/passwd\n")]
    engine, sm = await _engine()
    ctx = _Ctx(sm, [whole, cut])
    guard = Guard(ctx, Defender(ctx))

    await guard.inspect(ctx._host)
    assert await guard.inspect(ctx._host) == {"error": GUARD_INCOMPLETE}
    files, view = await _files(ctx)
    assert await guard.list_events() == [] and not ctx.notes
    assert set(files["accepted"]) == {"/etc/passwd", "/etc/shadow"} and view["error"] == GUARD_INCOMPLETE
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [OSError("timeout"), "@@uid\n0\n@@ssh\n", _output().replace("@@uid\n0\n", "@@uid\n1000\n")],
    ids=["nicht-erreichbar", "abgebrochen", "ohne-root"],
)
async def test_acknowledging_a_file_change_keeps_it_open_when_the_server_does_not_deliver(reply):
    from nodvard_deck_ext_shield.guard import GuardUnavailable

    engine, sm = await _engine()
    ctx = _Ctx(sm, [])
    guard, events = await _two_file_events(ctx)
    before = await _files(ctx)

    async def run(host, command, timeout_s=60):
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(exit_code=0, stdout=reply, stderr="", duration_ms=5)

    ctx.exec.run = run
    with pytest.raises(GuardUnavailable, match="Das Ereignis bleibt offen"):
        await guard.acknowledge(events[0]["id"])
    assert len(await guard.list_events()) == 2
    assert await _files(ctx) == before  # nichts aus dem bestätigten Stand entfernt
    calls = []
    ctx.exec.run = lambda host, command, timeout_s=60: calls.append(command) or run(host, command, timeout_s)
    assert await guard.acknowledge_all() == (0, 2)
    assert len(calls) == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_guard_reports_file_removal_only_with_root(shield_guard):
    Guard, Defender = shield_guard
    passwd = f"{SHA_A} 644 root 1 10 - /etc/passwd"
    shadow = f"{SHA_A} 640 root 1 10 - /etc/shadow"
    first = _output(files=f"{passwd}\n{shadow}")
    without_shadow = _output(files=passwd)
    limited = without_shadow.replace("@@uid\n0\n", "@@uid\n1000\n")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [first, limited, without_shadow])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 0}
        files, _ = await _files(ctx)
        assert "/etc/shadow" in files["accepted"]
        view = (await guard.overview())["hosts"][0]["view"]
        assert view["is_root"] is False
        assert await guard.inspect(ctx._host) == {"events": 1}
        [event] = await guard.list_events()
        [change] = event["detail"]["changes"]
        assert (change["path"], change["change"]) == ("/etc/shadow", "removed")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_acknowledging_a_file_change_of_a_removed_server_still_works():
    engine, sm = await _engine()
    ctx = _Ctx(sm, [])
    guard, events = await _two_file_events(ctx)
    ctx.hosts.get = lambda host_id: _none()
    assert await guard.acknowledge(events[0]["id"])
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("monitored", [False, True])
async def test_overview_counts_open_events_of_previously_monitored_hosts(monkeypatch, monitored):
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        guard, events = await _two_file_events(ctx)
        assert await guard.acknowledge(events[0]["id"])

        async def target_hosts():
            return [ctx._host.model_copy(update={"id": "h2"})] if monitored else []

        monkeypatch.setattr(guard._defender, "target_hosts", target_hosts)
        [event] = await guard.list_events()
        overview = await guard.overview()
        assert overview["summary"]["open_events"] == 1
        assert overview["open_events_by_host"] == {event["host_id"]: 1}
        assert [row["open_events"] for row in overview["hosts"]] == ([0] if monitored else [])
    finally:
        await engine.dispose()


async def _none():
    return None


@pytest.mark.asyncio
async def test_two_acknowledgements_at_once_both_stick():
    import asyncio

    engine, sm = await _engine()
    ctx = _Ctx(sm, [])
    guard, events = await _two_file_events(ctx)
    arrived, both = [], asyncio.Event()

    async def run(host, command, timeout_s=60):
        # Beide Bestätigungen warten gleichzeitig auf den Server.
        arrived.append(command)
        if len(arrived) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 2)
        return SimpleNamespace(exit_code=0, stdout=_output(files=BOTH_CHANGED), stderr="", duration_ms=5)

    ctx.exec.run = run
    assert await asyncio.gather(*(guard.acknowledge(e["id"]) for e in events)) == [True, True]
    files, view = await _files(ctx)
    assert files["alerted"] == {} and view["files_pending"] == []
    assert {p: e["sha256"] for p, e in files["accepted"].items()} == {"/etc/passwd": SHA_B, "/etc/shadow": SHA_B}
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_check_during_an_acknowledgement_keeps_what_it_found():
    import asyncio

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    group_changed = f"{SHA_B} 644 root 2 11 - /etc/passwd\n{SHA_B} 644 root 2 11 - /etc/group"
    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(files=f"{SHA_A} 644 root 1 10 - /etc/passwd\n{SHA_A} 644 root 1 10 - /etc/group"),
                    _output(files=f"{SHA_B} 644 root 2 11 - /etc/passwd\n{SHA_A} 644 root 1 10 - /etc/group")])
    guard = Guard(ctx, Defender(ctx))
    await guard.inspect(ctx._host)
    await guard.inspect(ctx._host)
    [passwd] = await guard.list_events()
    in_ack, release = asyncio.Event(), asyncio.Event()

    async def run(host, command, timeout_s=60, *, terminal_controls=False):
        if not in_ack.is_set():
            in_ack.set()
            await asyncio.wait_for(release.wait(), 2)
        return SimpleNamespace(exit_code=0, stdout=_output(files=group_changed), stderr="", duration_ms=5)

    ctx.exec.run = run
    ack = asyncio.ensure_future(guard.acknowledge(passwd["id"]))
    await in_ack.wait()
    assert (await guard.inspect(ctx._host))["events"] == 1  # /etc/group geändert, während der Server antwortet
    release.set()
    assert await ack
    files, view = await _files(ctx)
    assert files["accepted"]["/etc/passwd"]["sha256"] == SHA_B
    assert files["alerted"] == {"/etc/group": f"{SHA_B}644root"} and view["files_pending"] == ["/etc/group"]
    assert (await guard.inspect(ctx._host))["events"] == 0  # nicht noch einmal gemeldet
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_check_waits_while_an_acknowledgement_writes():
    import asyncio

    engine, sm = await _engine()
    ctx = _Ctx(sm, [])
    guard, _events = await _two_file_events(ctx)
    before = await _files(ctx)
    lock = guard._lock("h1")
    await lock.acquire()
    check = asyncio.ensure_future(guard.inspect(ctx._host))
    done, _ = await asyncio.wait({check}, timeout=0.3)
    assert not done and await _files(ctx) == before
    lock.release()
    await check
    await engine.dispose()


@pytest.mark.asyncio
async def test_failed_file_commit_does_not_invalidate_parallel_acknowledgment(monkeypatch):
    from nodvard_deck_ext_shield.models import BaselineRecord
    from sqlalchemy.ext.asyncio import AsyncSession

    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        guard, (passwd, shadow) = await _two_file_events(ctx)
        commit = AsyncSession.commit

        async def fail_files(session):
            if any(isinstance(row, BaselineRecord) and row.kind == "files" for row in session.dirty):
                raise OSError("Platte voll")
            await commit(session)

        async def run(host, command, timeout_s=60):
            ctx.exec.run = ctx._run
            with monkeypatch.context() as patch:
                patch.setattr(AsyncSession, "commit", fail_files)
                with pytest.raises(OSError, match="Platte voll"):
                    await guard.acknowledge(passwd["id"])
            assert (await load_files(ctx))["accepted"]["/etc/passwd"]["sha256"] == SHA_A
            return SimpleNamespace(stdout=_output(files=BOTH_CHANGED))

        ctx.exec.run = run
        assert await guard.acknowledge(passwd["id"])
        assert (await load_files(ctx))["accepted"]["/etc/passwd"]["sha256"] == SHA_B
        assert [event["id"] for event in await guard.list_events()] == [shadow["id"]]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_if_saving_fails_the_event_stays_open():
    from nodvard_deck_ext_shield import guard as guard_mod

    engine, sm = await _engine()
    ctx = _Ctx(sm, [])
    guard, events = await _two_file_events(ctx)
    ctx.outputs[:] = [_output(files=BOTH_CHANGED)]
    save = guard_mod.save_baseline

    async def broken(ctx_, host_id, kind, data):
        if kind == "files":
            raise OSError("Platte voll")
        await save(ctx_, host_id, kind, data)

    guard_mod.save_baseline = broken
    try:
        with pytest.raises(OSError):
            await guard.acknowledge(events[0]["id"])
    finally:
        guard_mod.save_baseline = save
    assert len(await guard.list_events()) == 2
    assert await guard.acknowledge(events[0]["id"])  # ein zweiter Versuch geht
    await engine.dispose()


@pytest.mark.asyncio
async def test_ports_and_a_double_click_need_no_answer_from_the_server():
    import asyncio

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    base_ports = 'tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=3))'
    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(ports=base_ports, files=FILES_BEFORE),
                    _output(ports=base_ports + '\ntcp LISTEN 0 128 0.0.0.0:4444 0.0.0.0:* users:(("nc",pid=66,fd=3))',
                            files=PASSWD_CHANGED)])
    guard = Guard(ctx, Defender(ctx))
    await guard.inspect(ctx._host)
    await guard.inspect(ctx._host)
    kinds = {e["kind"]: e["id"] for e in await guard.list_events()}

    async def unreachable(host, command, timeout_s=60):
        raise OSError("timeout")

    ctx.exec.run = unreachable
    assert await asyncio.gather(guard.acknowledge(kinds["new_port"]), guard.acknowledge(kinds["new_port"])) in (
        [True, False], [False, True])
    assert [a["action"] for a in ctx.audits].count("shield.guard_acknowledged") == 1
    assert [e["kind"] for e in await guard.list_events()] == ["file_changed"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_acknowledge_all_reports_what_it_did_and_what_stays_open():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    base_ports = 'tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=3))'
    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(ports=base_ports, files=FILES_BEFORE),
                    _output(ports=base_ports + '\ntcp LISTEN 0 128 0.0.0.0:4444 0.0.0.0:* users:(("nc",pid=66,fd=3))',
                            files=PASSWD_CHANGED)])
    guard = Guard(ctx, Defender(ctx))
    await guard.inspect(ctx._host)
    await guard.inspect(ctx._host)

    async def unreachable(host, command, timeout_s=60):
        raise OSError("timeout")

    ctx.exec.run = unreachable
    assert await guard.acknowledge_all() == (1, 1)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("later_passwd", [
    f"{'c' * 64} 644 root 3 12 - /etc/passwd",
    f"{SHA_B} 600 root 2 11 - /etc/passwd",
    f"{SHA_B} 644 deck 2 11 - /etc/passwd",
    "",
])
async def test_bulk_acknowledgment_leaves_unreported_file_states_open(later_passwd):
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        guard, (passwd, _) = await _two_file_events(ctx)
        through = await guard.event_cutoff()
        later = _output(files="\n".join(filter(None, [later_passwd, BOTH_CHANGED.splitlines()[1]])))
        ctx.outputs[:] = [later, later]

        assert await guard.acknowledge_all(through=through) == (1, 1)
        assert [event["id"] for event in await guard.list_events()] == [passwd["id"]]
        files, _ = await _files(ctx)
        assert files["accepted"]["/etc/passwd"]["sha256"] == SHA_A
        assert files["accepted"]["/etc/shadow"]["sha256"] == SHA_B
        assert await guard.inspect(ctx._host) == {"events": 1}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_snapshot_leaves_legacy_warning_for_individual_acknowledgment():
    from nodvard_deck_ext_shield.models import SecurityEventRecord

    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        guard, (passwd, _) = await _two_file_events(ctx)
        async with ctx.db.session() as session:
            row = await session.get(SecurityEventRecord, passwd["id"])
            [change] = row.detail["changes"]
            row.detail = {"changes": [{key: value for key, value in change.items() if key != "file_state"}]}
        ctx.outputs[:] = [_output(files=BOTH_CHANGED)] * 2

        assert await guard.acknowledge_all(through=await guard.event_cutoff()) == (1, 1)
        assert (await load_files(ctx))["accepted"]["/etc/passwd"]["sha256"] == SHA_A
        assert await guard.acknowledge(passwd["id"])
        assert (await load_files(ctx))["accepted"]["/etc/passwd"]["sha256"] == SHA_B
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_acknowledgment_keeps_only_the_unreadable_file_open():
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        guard, (passwd, shadow) = await _two_file_events(ctx)
        limited = _output(files=BOTH_CHANGED.splitlines()[0]).replace("@@uid\n0\n", "@@uid\n1000\n")
        ctx.commands.clear()
        ctx.outputs[:] = [limited]
        assert await guard.acknowledge_all() == (1, 1)
        assert len(ctx.commands) == 1
        assert [event["id"] for event in await guard.list_events()] == [shadow["id"]]
        assert passwd["id"] in {event["id"] for event in await guard.list_events(include_acknowledged=True)
                                if event["acknowledged"]}
        ctx.outputs[:] = [_output(files=BOTH_CHANGED)]
        assert await guard.acknowledge_all() == (1, 0)
        assert len(ctx.commands) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_acknowledgment_refreshes_after_a_concurrent_file_confirmation(monkeypatch):
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        guard, (passwd, shadow) = await _two_file_events(ctx)
        newer = BOTH_CHANGED.replace(f"{SHA_B} 644", f"{SHA_C} 644")
        ctx.outputs[:] = [_output(files=BOTH_CHANGED)]
        log = ctx.audit.log

        async def log_and_confirm(**kwargs):
            await log(**kwargs)
            if kwargs.get("correlation_id") != shadow["id"]:
                return
            ctx.outputs[:] = [_output(files=newer)]
            assert await guard.inspect(ctx._host) == {"events": 1}
            new_passwd, _ = await guard.list_events()
            ctx.outputs[:] = [_output(files=newer), _output(files=newer)]
            assert await guard.acknowledge(new_passwd["id"])

        monkeypatch.setattr(ctx.audit, "log", log_and_confirm)
        assert await guard.acknowledge_all(event_ids={passwd["id"], shadow["id"]}) == (2, 0)
        files, _ = await _files(ctx)
        assert files["accepted"]["/etc/passwd"]["sha256"] == SHA_C
        assert await guard.list_events() == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", ["none", "modified", "removed", "legacy-removed", "legacy-removed-parallel"])
async def test_bulk_acknowledgment_preserves_a_newer_file_baseline(shield_guard, concurrent):
    from datetime import UTC, datetime, timedelta

    from nodvard_deck_ext_shield.intrusion import file_path
    from nodvard_deck_ext_shield.models import SecurityEventRecord
    from nodvard_deck_ext_shield.patching import save_baseline
    from nodvard_sdk import Host

    Guard, Defender = shield_guard
    legacy = concurrent.startswith("legacy-")
    removed = concurrent == "removed" or legacy
    parallel = concurrent == "legacy-removed-parallel"
    raw_path = b"/etc/cron.d/job-\xff"
    path = raw_path.decode("utf-8", errors="replace") if legacy else "/etc/passwd"
    file_key = f"b64:{b64encode(raw_path).decode()}" if legacy else path
    first_path = "/etc/shadow" if removed else path
    first_file = f"{SHA_B} 644 root 2 11 - {first_path}"
    latest = "c" * 64
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        guard = Guard(ctx, Defender(ctx))
        other = Host(id="h2", name="zweiter", display_name="zweiter", address="192.0.2.2")
        hosts = {"h1": ctx._host, "h2": other}

        async def host_by_id(host_id):
            return hosts.get(host_id)

        ctx.hosts.get = host_by_id
        for host_id in hosts:
            initial_path = first_path if host_id == "h1" else path
            await save_baseline(ctx, host_id, "files", {
                "accepted": {initial_path: _state(SHA_A, "644", "root")}, "alerted": {},
            })
        now = datetime.now(UTC)
        events = [("first", "h1"), ("other", "h2"), ("old", "h1"), ("single", "h1")]
        if parallel:
            events.append(("literal", "h1"))
        async with ctx.db.session() as session:
            for age, (event_id, host_id) in enumerate(events):
                change = {"path": first_path if event_id == "first" else path}
                if legacy and event_id == "old":
                    change = {"path": file_path(file_key), "file_key": file_key}
                elif event_id == "literal":
                    change["file_key"] = path
                session.add(SecurityEventRecord(
                    id=event_id, host_id=host_id, host_name=hosts[host_id].name, kind="file_changed",
                    severity="warning", title="Datei geändert",
                    detail={"changes": [change]},
                    created_at=now - timedelta(seconds=age),
                ))
        calls = []

        async def run(host, command, timeout_s=60, *, terminal_controls=False):
            calls.append(host.id)
            files = f"{SHA_B} 644 root 2 11 - {path}"
            if host.id == "h2":
                if concurrent != "none":
                    assert await guard.acknowledge("single")
            elif removed:
                read = calls.count("h1")
                if parallel and read == 2:
                    assert await guard.acknowledge("literal")
                files = f"{first_file}\n{SHA_B} 644 root 2 11 - {file_key}" if read == 1 else first_file
            elif concurrent == "modified" and calls.count("h1") > 1:
                files = f"{latest} 644 root 2 11 - {path}"
            return SimpleNamespace(stdout=_output(files=files))

        ctx.exec.run = run
        result = await guard.acknowledge_all(event_ids={"first", "other", "old"})
        assert calls == ["h1", "h2"] + ["h1"] * (2 if parallel else int(concurrent != "none"))
        accepted = (await load_files(ctx))["accepted"]
        if removed:
            assert file_key not in accepted
            assert await guard.inspect(ctx._host) == {"events": 0}
        else:
            assert accepted[path]["sha256"] == (latest if concurrent == "modified" else SHA_B)
        assert result == ((3, 0) if concurrent == "none" else (2, 1))
        assert [event["id"] for event in await guard.list_events()] == (["single"] if concurrent == "none" else ["old"])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_repeated_legacy_deletion_invalidates_intervening_bulk_snapshot(shield_guard):
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield.guard import GuardStaleFiles
    from nodvard_deck_ext_shield.intrusion import file_path
    from nodvard_deck_ext_shield.models import SecurityEventRecord
    from nodvard_deck_ext_shield.patching import save_baseline

    Guard, Defender = shield_guard
    raw = b"/etc/cron.d/job-\xff"
    key = "b64:" + b64encode(raw).decode()
    legacy = {"path": raw.decode(errors="replace")}
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        guard = Guard(ctx, Defender(ctx))
        await save_baseline(ctx, "h1", "files", {"accepted": {}, "alerted": {}})
        changes = {
            "first": legacy, "second": legacy, "unrelated": {"path": "/etc/passwd"},
            "raw": {"path": file_path(key), "file_key": key},
        }
        async with ctx.db.session() as session:
            for event_id, change in changes.items():
                session.add(SecurityEventRecord(
                    id=event_id, host_id="h1", host_name="pve2", kind="file_changed",
                    severity="warning", title="Datei geändert", detail={"changes": [change]}, created_at=datetime.now(UTC),
                ))
        snapshots = {}
        passwd = f"{SHA_A} 644 root 2 11 - /etc/passwd"

        async def run(host, command, timeout_s=60):
            ctx.exec.run = ctx._run
            ctx.outputs[:] = [_output(files=passwd), _output(files=f"{passwd}\n{SHA_B} 644 root 2 11 - {key}")]
            assert await guard.acknowledge("first")
            assert await guard._acknowledge("unrelated", None, file_snapshots=snapshots)
            assert key in snapshots["h1"].snapshot.files
            return SimpleNamespace(stdout=_output(files=passwd))

        ctx.exec.run = run
        assert await guard.acknowledge("second")
        with pytest.raises(GuardStaleFiles):
            await guard._acknowledge("raw", None, file_snapshots=snapshots)
        assert key not in (await load_files(ctx))["accepted"]
        assert [event["id"] for event in await guard.list_events()] == ["raw"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_confirmed_deletions_do_not_accumulate_stored_revisions(shield_guard):
    from nodvard_deck_ext_shield.patching import save_baseline

    Guard, Defender = shield_guard
    engine, sm = await _engine()
    try:
        present = _output(files=FILES_BEFORE)
        removed = _output(files=FILES_BEFORE.splitlines()[0])
        ctx = _Ctx(sm, [present, removed, removed])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        files = await load_files(ctx)
        files["ack_revisions"] = {"/etc/cron.d/old-job": 1}
        await save_baseline(ctx, "h1", "files", files)
        assert await guard.inspect(ctx._host) == {"events": 1}
        [event] = await guard.list_events()
        assert await guard.acknowledge(event["id"])
        files = await load_files(ctx)
        assert set(files["accepted"]) == {"/etc/passwd"}
        assert not files.get("ack_revisions")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_two_file_acknowledgments_with_the_same_snapshot_both_close(shield_guard):
    Guard, Defender = shield_guard
    latest = PASSWD_CHANGED.replace(SHA_B, "c" * 64)
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output(files=files) for files in (FILES_BEFORE, PASSWD_CHANGED, latest)])
        guard = Guard(ctx, Defender(ctx))
        for expected in (0, 1, 1):
            assert await guard.inspect(ctx._host) == {"events": expected}
        first, second = await guard.list_events()
        first_read = True

        async def run(host, command, timeout_s=60):
            nonlocal first_read
            if first_read:
                first_read = False
                assert await guard.acknowledge(second["id"])
            return SimpleNamespace(stdout=_output(files=latest))

        ctx.exec.run = run
        assert await guard.acknowledge(first["id"])
        assert await guard.list_events() == []
        assert (await load_files(ctx))["accepted"]["/etc/passwd"]["sha256"] == "c" * 64
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_acknowledge_all_for_one_server_leaves_the_others_open():
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard
    from nodvard_deck_ext_shield.models import SecurityEventRecord

    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output()])
    async with sm() as session:
        for event_id, host_id in (("e1", "h1"), ("e2", "h2"), ("e3", "h1")):
            session.add(SecurityEventRecord(id=event_id, host_id=host_id, host_name=host_id, kind="login",
                                            severity="critical", title="Anmeldung", detail={},
                                            created_at=datetime.now(UTC)))
        await session.commit()
    guard = Guard(ctx, Defender(ctx))
    assert await guard.acknowledge_all(host_id="h1") == (2, 0)
    assert [e["id"] for e in await guard.list_events()] == ["e2"]
    await engine.dispose()


def test_acknowledge_routes_say_what_stays_open():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from nodvard_deck_ext_shield.defender_api import build_routers
    from nodvard_deck_ext_shield.guard import GuardUnavailable
    from nodvard_sdk import Actor

    async def acknowledge(event_id, actor=None):
        raise GuardUnavailable("pve2 ist gerade nicht erreichbar (timeout). Das Ereignis bleibt offen.")

    hosts_asked: list[str | None] = []

    async def acknowledge_all(actor=None, host_id=None, *, event_ids=None, through=None):
        hosts_asked.append(host_id)
        return 3, 1

    ctx = SimpleNamespace(api=SimpleNamespace(current_actor=lambda: Actor.user("u1", "anna"), require_permission=lambda permission: lambda: None))
    guard = SimpleNamespace(acknowledge=acknowledge, acknowledge_all=acknowledge_all)
    _, manage = build_routers(ctx, SimpleNamespace(), guard=guard)
    app = FastAPI()
    app.include_router(manage)
    client = TestClient(app)
    one = client.post("/defender/events/ev1/acknowledge")
    assert one.status_code == 503 and one.json()["detail"].startswith("pve2 ist gerade nicht erreichbar")
    assert client.post("/defender/events/acknowledge-all").json() == {"acknowledged": 3, "kept_open": 1}
    client.post("/defender/events/acknowledge-all?host=h2")
    assert hosts_asked == [None, "h2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_snapshot", [False, True])
async def test_bulk_acknowledgment_respects_its_scope_and_recounts_open_events(monkeypatch, use_snapshot):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_sdk import Actor
    from nodvard_deck_ext_shield.defender import Defender, _now
    from nodvard_deck_ext_shield.defender_api import build_routers
    from nodvard_deck_ext_shield.guard import Guard, _FileSnapshot
    from nodvard_deck_ext_shield.models import SecurityEventRecord
    from nodvard_deck_ext_shield.patching import load_baseline, save_baseline

    engine, sm = await _engine()
    ctx = _Ctx(sm, [])
    ctx.api = SimpleNamespace(current_actor=lambda: Actor.user("u1", "anna"), require_permission=lambda permission: lambda: None)
    defender = Defender(ctx)
    guard = Guard(ctx, defender)
    read, manage = build_routers(ctx, defender, guard=guard)
    app = FastAPI()
    app.include_router(read)
    app.include_router(manage)

    async def put(event_id, kind, detail):
        async with ctx.db.session() as session:
            session.add(SecurityEventRecord(id=event_id, host_id="h1", host_name="Server", kind=kind,
                                            severity="warning", title=event_id, detail=detail, created_at=_now()))

    changes = {"changes": [{"path": "/etc/example"}]}
    other_state = {"sha256": SHA_B, "mode": "644", "owner": "root"}
    try:
        await save_baseline(ctx, "h1", "files", {"accepted": {}, "alerted": {}})
        await put("overlap", "file_changed", changes)
        await put("port", "new_port", {"ports": [{"key": "tcp:8080", "container": "app"}]})
        await put("file", "file_changed", {"changes": [{"path": "/etc/other", "file_state": other_state}]})
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            params = {}
            if use_snapshot:
                snapshot = await client.get("/defender/events/acknowledge-all/snapshot")
                assert snapshot.status_code == 200
                params = snapshot.json()
                await put("late", "file_changed", changes)

            async def current_files(host):
                assert await guard.acknowledge("port")
                return _FileSnapshot("Server", True, {"/etc/example": {"sha256": "neu"}, "/etc/other": other_state})

            monkeypatch.setattr(guard, "_current_files", current_files)
            response = await client.post("/defender/events/acknowledge-all", params=params)
        expected = {"acknowledged": 1, "kept_open": 1} if use_snapshot else {"acknowledged": 2, "kept_open": 0}
        assert response.json() == expected
        assert {e["id"] for e in await guard.list_events()} == ({"overlap", "late"} if use_snapshot else set())
        accepted = {"/etc/other": other_state}
        if not use_snapshot:
            accepted["/etc/example"] = {"sha256": "neu"}
        assert (await load_baseline(ctx, "h1", "files"))["accepted"] == accepted
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_events_filter_before_paginating_with_equal_timestamps():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_sdk import Actor
    from nodvard_deck_ext_shield.defender import Defender, _now
    from nodvard_deck_ext_shield.defender_api import build_routers
    from nodvard_deck_ext_shield.guard import Guard
    from nodvard_deck_ext_shield.models import SecurityEventRecord

    engine, sm = await _engine()
    ctx = _Ctx(sm, [])
    ctx.api = SimpleNamespace(current_actor=lambda: Actor.user("u1", "anna"), require_permission=lambda permission: lambda: None)
    defender = Defender(ctx)
    read, _ = build_routers(ctx, defender, guard=Guard(ctx, defender))
    app = FastAPI()
    app.include_router(read)
    try:
        created_at = _now()
        async with ctx.db.session() as session:
            for n in range(405):
                session.add(SecurityEventRecord(
                    id=f"e{n:03}", host_id="h1" if n < 201 else "h2", host_name="Server", kind="bruteforce",
                    severity="warning", title="Ereignis", detail={}, created_at=created_at,
                ))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for params in ({"before": created_at.isoformat()}, {"before_id": "e000"}):
                assert (await client.get("/defender/events", params=params)).status_code == 400
            assert "400" in app.openapi()["paths"]["/defender/events"]["get"]["responses"]
            first = (await client.get("/defender/events", params={"host": "h1"})).json()
            assert [e["id"] for e in first] == [f"e{n:03}" for n in range(200, 0, -1)]
            cursor = first[-1]
            older = (await client.get("/defender/events", params={
                "host": "h1", "before": cursor["created_at"], "before_id": cursor["id"],
            })).json()
            assert [e["id"] for e in older] == ["e000"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("host_id", [None, "h1"])
async def test_bulk_acknowledgment_reaches_older_events_and_returns_totals(host_id, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_sdk import Actor
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.defender_api import build_routers
    from nodvard_deck_ext_shield.guard import Guard, GuardUnavailable
    from nodvard_deck_ext_shield.models import SecurityEventRecord
    from nodvard_deck_ext_shield.patching import save_baseline

    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        ctx.api = SimpleNamespace(current_actor=lambda: Actor.user("u1", "anna"), require_permission=lambda permission: lambda: None)
        defender = Defender(ctx)
        guard = Guard(ctx, defender)
        current_files = AsyncMock(side_effect=GuardUnavailable("Server nicht erreichbar."))
        monkeypatch.setattr(guard, "_current_files", current_files)
        await save_baseline(ctx, "h1", "files", {"accepted": {}, "alerted": {}})
        created_at = datetime.now(UTC)
        async with sm() as session:
            for n in range(2408):
                kind = "bruteforce" if n < 1200 or n >= 2405 else "file_changed" if n < 2400 else "new_port"
                detail = {"ports": [{"container": "app"}]} if kind == "new_port" else {}
                session.add(SecurityEventRecord(
                    id=f"e{n:05}", host_id="h1" if n < 2405 else "h2", host_name="Server", kind=kind,
                    severity="warning", title="Ereignis", detail=detail,
                    created_at=created_at - timedelta(seconds=1 if host_id and n < 1300 else 0),
                ))
            await session.commit()
        _, manage = build_routers(ctx, defender, guard=guard)
        app = FastAPI()
        app.include_router(manage)
        scope = f"?host={host_id}" if host_id else ""
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/defender/events/acknowledge-all{scope}")
        done = 1200 if host_id else 1203
        assert response.status_code == 200
        assert response.json() == {"acknowledged": done, "kept_open": 1205}
        assert len(ctx.audits) == done
        assert current_files.await_count == 1
        remaining = await guard.list_events(limit=3000)
        assert len(remaining) == 1205 + (3 if host_id else 0)
        assert all(e["kind"] != "bruteforce" for e in remaining if e["host_id"] == "h1")
        assert await guard.acknowledge_all(host_id=host_id) == (0, 1205)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_package_updates_to_binaries_are_accepted_silently():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    engine, sm = await _engine()
    ctx = _Ctx(sm, [
        _output(bins=f"{SHA_A} 755 root 1 10 pkg-ok /usr/bin/sudo"),
        _output(bins=f"{SHA_B} 755 root 2 10 pkg-ok /usr/bin/sudo"),
    ])
    guard = Guard(ctx, Defender(ctx))
    await guard.inspect(ctx._host)
    assert (await guard.inspect(ctx._host))["events"] == 0
    assert ctx.notes == []
    await engine.dispose()


@pytest.mark.asyncio
async def test_unreadable_sshd_config_is_not_shown_as_safe():
    """Ohne root liefert `sshd -T` nichts -- die Oberflaeche zeigte trotzdem
    gruen "Sicher eingestellt", obwohl gar nichts geprueft wurde."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    no_root = _output().replace("@@uid\n0\n", "@@uid\n1000\n").replace("@@ports", "@@sshd\n\n@@ports")
    safe = _output().replace("@@ports", "@@sshd\nport 22\npermitrootlogin prohibit-password\npasswordauthentication no\n@@ports")
    engine, sm = await _engine()
    ctx = _Ctx(sm, [no_root, safe])
    guard = Guard(ctx, Defender(ctx))

    await guard.inspect(ctx._host)
    view = (await guard.overview())["hosts"][0]["view"]
    assert view["is_root"] is False and view["ssh_findings"] is None

    await guard.inspect(ctx._host)
    view = (await guard.overview())["hosts"][0]["view"]
    assert view["ssh_findings"] == [] and view["ssh_port"] == "22"
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("f2b", "bruteforce_severity", "f2b_down"), [
    ("noaccess", "warning", False),
    ("stopped", "critical", True),
    ("none", "critical", False),
    ("running", "warning", False),
])
async def test_unreadable_fail2ban_raises_no_false_alarm(monkeypatch, f2b, bruteforce_severity, f2b_down):
    """Ohne root ist der Fail2ban-Zustand nur unbekannt -- kein taegliches
    "Fail2ban laeuft nicht" und kein "kritisch" fuer Fehlversuche deswegen."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    attempts = "\n".join(f"17588002{i:02d}.1 pve2 sshd[{i}]: Failed password for root from 203.0.113.9 port {i} ssh2" for i in range(3))
    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(f2b=f2b), _output(f2b=f2b, ssh=attempts)])
    guard = Guard(ctx, Defender(ctx))
    clock = _clock(monkeypatch)

    await guard.inspect(ctx._host)
    clock["now"] += timedelta(minutes=15)
    await guard.inspect(ctx._host)
    kinds = {e["kind"]: e for e in await guard.list_events()}
    assert kinds["bruteforce"]["severity"] == bruteforce_severity
    assert ("fail2ban_down" in kinds) is f2b_down
    o = await guard.overview()
    assert o["hosts"][0]["view"]["fail2ban"] == f2b
    assert o["summary"]["fail2ban_running"] == (1 if f2b == "running" else 0)
    assert o["summary"]["fail2ban_unreadable"] == (1 if f2b == "noaccess" else 0)
    await engine.dispose()


def _clock(monkeypatch) -> dict:
    from nodvard_deck_ext_shield import defender

    clock = {"now": datetime(2026, 1, 1, 3, 0, tzinfo=UTC)}
    monkeypatch.setattr(defender, "_now", lambda: clock["now"])
    return clock


async def _f2b_run(monkeypatch, *steps: tuple[int, str]):
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(f2b=state) for _, state in steps] + [_output()])
    guard = Guard(ctx, Defender(ctx))
    clock = _clock(monkeypatch)
    for seconds, _ in steps:
        clock["now"] += timedelta(seconds=seconds)
        await guard.inspect(ctx._host)
    events = [e for e in await guard.list_events(include_acknowledged=True) if e["kind"] == "fail2ban_down"]
    await engine.dispose()
    return ctx, events


@pytest.mark.asyncio
async def test_short_fail2ban_stop_stays_silent(monkeypatch):
    ctx, events = await _f2b_run(monkeypatch, (0, "stopped"), (900, "running"))
    assert events == [] and ctx.notes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("gap", "count"), [(60, 0), (239, 0), (240, 1), (900, 1)])
async def test_fail2ban_has_to_stay_stopped(monkeypatch, gap, count):
    ctx, events = await _f2b_run(monkeypatch, (0, "stopped"), (gap, "stopped"))
    assert len(events) == count and len(ctx.notes) == count


@pytest.mark.asyncio
async def test_lasting_fail2ban_stop_is_reported_once_a_day(monkeypatch):
    _, events = await _f2b_run(monkeypatch, (0, "stopped"), (300, "stopped"), (3600, "stopped"), (86_401, "stopped"))
    assert len(events) == 2


@pytest.mark.asyncio
async def test_running_fail2ban_closes_the_event_and_a_new_stop_is_reported(monkeypatch):
    ctx, events = await _f2b_run(monkeypatch, (0, "stopped"), (300, "stopped"), (300, "running"))
    assert [e["acknowledged"] for e in events] == [True]
    closed = [a for a in ctx.audits if a["action"] == "shield.guard_acknowledged"]
    assert [(a["correlation_id"], a["target_id"], a["reason"]) for a in closed] == [
        (events[0]["id"], "h1", "Fail2ban läuft wieder"),
    ]
    assert len(ctx.notes) == 1

    ctx, events = await _f2b_run(
        monkeypatch, (0, "stopped"), (300, "stopped"), (300, "running"), (300, "stopped"), (300, "stopped"),
    )
    assert sorted(e["acknowledged"] for e in events) == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["noaccess", "none"])
async def test_unknown_fail2ban_keeps_the_event_and_ends_the_streak(monkeypatch, state):
    _, events = await _f2b_run(monkeypatch, (0, "stopped"), (300, "stopped"), (300, state))
    assert [e["acknowledged"] for e in events] == [False]

    _, events = await _f2b_run(monkeypatch, (0, "stopped"), (300, state), (300, "stopped"))
    assert events == []


@pytest.mark.asyncio
async def test_running_fail2ban_closes_only_its_own_events(monkeypatch):
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard
    from nodvard_deck_ext_shield.models import SecurityEventRecord

    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(f2b="running")])
    guard = Guard(ctx, Defender(ctx))
    _clock(monkeypatch)
    rows = [("old", "h1", "fail2ban_down"), ("other-host", "h2", "fail2ban_down"), ("other-kind", "h1", "bruteforce")]
    async with ctx.db.session() as session:
        for event_id, host_id, kind in rows:
            session.add(SecurityEventRecord(
                id=event_id, host_id=host_id, host_name=host_id, kind=kind, severity="warning", title=kind,
                detail={}, acknowledged=False, created_at=datetime(2025, 12, 31, tzinfo=UTC),
            ))

    await guard.inspect(ctx._host)

    events = await guard.list_events(include_acknowledged=True)
    assert {e["id"]: e["acknowledged"] for e in events} == {"old": True, "other-host": False, "other-kind": False}
    await engine.dispose()


async def _f2b_open_events(monkeypatch, *ids: str):
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard
    from nodvard_deck_ext_shield.models import SecurityEventRecord

    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(f2b="running"), _output(f2b="running", ssh=SSH_LINES.splitlines()[5])])
    guard = Guard(ctx, Defender(ctx))
    clock = _clock(monkeypatch)
    await guard.inspect(ctx._host)
    async with ctx.db.session() as session:
        for event_id in ids:
            session.add(SecurityEventRecord(
                id=event_id, host_id="h1", host_name="pve2", kind="fail2ban_down", severity="warning",
                title="fail2ban_down", detail={}, acknowledged=False, created_at=datetime(2025, 12, 31, tzinfo=UTC),
            ))
    clock["now"] += timedelta(minutes=15)
    return engine, ctx, guard


@pytest.mark.asyncio
async def test_failed_closing_audit_keeps_new_events_and_the_other_entries(monkeypatch):
    engine, ctx, guard = await _f2b_open_events(monkeypatch, "first", "second")
    audit = ctx.audit.log
    failed: list[str] = []

    async def failing(**kw):
        if kw["action"] == "shield.guard_acknowledged" and not failed:
            failed.append(kw["correlation_id"])
            raise RuntimeError("Protokoll nicht erreichbar")
        await audit(**kw)

    ctx.audit.log = failing

    assert await guard.inspect(ctx._host) == {"events": 1}
    events = {e["id"]: e for e in await guard.list_events(include_acknowledged=True)}
    assert [e["acknowledged"] for e in events.values() if e["kind"] == "new_login_ip"] == [False]
    assert events["first"]["acknowledged"] and events["second"]["acknowledged"]
    assert len(ctx.notes) == 1
    written = [a["correlation_id"] for a in ctx.audits if a["action"] == "shield.guard_acknowledged"]
    assert len(failed) == 1 and written == [i for i in ("first", "second") if i != failed[0]]
    await engine.dispose()


@pytest.mark.asyncio
async def test_failed_closing_write_keeps_the_event_for_the_next_check(monkeypatch):
    from nodvard_deck_ext_shield.models import SecurityEventRecord

    engine, ctx, guard = await _f2b_open_events(monkeypatch, "open")
    session_factory = ctx.db.session

    @asynccontextmanager
    async def failing():
        async with session_factory() as session:
            yield session
            if any(isinstance(row, SecurityEventRecord) and row.acknowledged for row in session.dirty):
                raise RuntimeError("Datenbank gesperrt")

    ctx.db.session = failing

    assert await guard.inspect(ctx._host) == {"events": 1}
    events = {e["id"]: e for e in await guard.list_events(include_acknowledged=True)}
    assert events["open"]["acknowledged"] is False and len(ctx.notes) == 1

    ctx.db.session = session_factory
    await guard.inspect(ctx._host)
    events = {e["id"]: e for e in await guard.list_events(include_acknowledged=True)}
    assert events["open"]["acknowledged"] is True
    await engine.dispose()


@pytest.fixture
def guard_services(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"))
    loaded = set(sys.modules)
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    yield Guard, Defender
    for name in set(sys.modules) - loaded:
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "status", "error_code"), [
    ("journal", "complete", None), ("clock-change", "partial", None), ("capped", "partial", None),
    ("short-journal", "partial", None),
    ("clock", "unavailable", "clock_unavailable"), ("unreadable", "unavailable", "log_unavailable"),
])
async def test_guard_keeps_ssh_count_status_in_overview_and_briefing(guard_services, source, status, error_code):
    Guard, Defender = guard_services
    failure = "host sshd[1]: Failed password for test from 192.0.2.1 port 22 ssh2"
    if status == "unavailable":
        output = (_output(ssh="!unavailable") if source == "unreadable"
                  else _output().replace("@@ssh\n", "@@sshclock\n"))
        expected = "Anzahl fehlgeschlagener SSH-Anmeldungen (24 h) unbekannt"
    elif source == "clock-change":
        output = _output(ssh=f"Oct 25 02:45:00 {failure}\nOct 25 03:10:00 {failure}").replace(
            "@@ssh\n",
            "@@sshclock\n2026-10-25T02:15:00+0100\n2026-10-26T02:15:00+0100\n"
            "@@sshclockchange\n1792890000\n+0200\n@@ssh\n",
        )
        expected = "mindestens 1 fehlgeschlagene SSH-Anmeldungen"
    else:
        marker = {"capped": "\n!partial", "short-journal": "\n!journal-short"}.get(source, "")
        output = _output(ssh=f"1792894200 {failure}{marker}")
        expected = ("mindestens " if marker else "") + "1 fehlgeschlagene SSH-Anmeldungen"
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [output])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        overview = await guard.overview()
        view = overview["hosts"][0]["view"]
        assert bool(view.get("ssh_window_error")) is (status == "unavailable")
        assert view.get("ssh_window_error_code") == error_code
        assert view["ssh_window_uncertain"] is (status == "partial")
        assert view["ssh_journal_short"] is (source == "short-journal")
        assert overview["summary"]["ssh_window_status"] == status
        assert overview["summary"]["failed_24h"] == (0 if status == "unavailable" else 1)
        line, _ = await guard.summary_line()
        assert line.startswith(f"Einbruchschutz: {expected}")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("other_responds", [False, True], ids=["unavailable", "partial"])
async def test_guard_includes_failed_host_checks_in_the_ssh_count_status(guard_services, other_responds):
    Guard, Defender = guard_services
    engine, sm = await _engine()
    try:
        good = _output(ssh="1792894200 host sshd[1]: Failed password for root from 192.0.2.1 port 22 ssh2")
        ctx = _Ctx(sm, ["@@uid\n0\n@@ssh\n", good])
        guard = Guard(ctx, Defender(ctx))
        other = ctx._host.model_copy(update={"id": "h2"})
        if other_responds:
            async def hosts(tag=None):
                return [ctx._host, other]

            ctx.hosts.list = hosts
        assert "error" in await guard.inspect(ctx._host)
        if other_responds:
            assert await guard.inspect(other) == {"events": 0}
        summary = (await guard.overview())["summary"]
        assert summary["ssh_window_status"] == ("partial" if other_responds else "unavailable")
        assert summary["failed_24h"] == int(other_responds)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("checked_count", [None, 0, 1], ids=["unchecked", "mixed-empty", "mixed-counted"])
async def test_guard_api_includes_unchecked_hosts_in_the_ssh_count_status(guard_services, checked_count):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_deck_ext_shield.defender_api import build_routers

    Guard, Defender = guard_services
    engine, sm = await _engine()
    try:
        ssh = "1792894200 host sshd[1]: Failed password for root from 192.0.2.1 port 22 ssh2" if checked_count else ""
        ctx = _Ctx(sm, [_output(ssh=ssh)])
        other = ctx._host.model_copy(update={"id": "h2", "name": "ungeprüft", "display_name": "ungeprüft"})

        async def hosts(tag=None):
            return [ctx._host, other] if checked_count is not None else [ctx._host]

        ctx.hosts.list = hosts
        ctx.api = SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)
        defender = Defender(ctx)
        guard = Guard(ctx, defender)
        if checked_count is not None:
            assert await guard.inspect(ctx._host) == {"events": 0}
        read, _ = build_routers(ctx, defender, guard=guard)
        app = FastAPI()
        app.include_router(read)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/defender/guard")
        assert response.status_code == 200
        overview = response.json()
        assert overview["hosts"][-1]["view"] is None
        assert overview["summary"]["hosts"] == (1 if checked_count is None else 2)
        assert overview["summary"]["ssh_window_status"] == ("unavailable" if checked_count is None else "partial")
        assert overview["summary"]["failed_24h"] == (checked_count or 0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_hosts", [True, False], ids=["unchecked", "empty"])
async def test_security_widget_and_briefing_show_unknown_ssh_state_before_first_check(guard_services, has_hosts):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_deck_ext_shield.defender import build_briefing
    from nodvard_deck_ext_shield.defender_api import build_routers

    Guard, Defender = guard_services
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        if not has_hosts:
            async def no_hosts(tag=None):
                return []

            ctx.hosts.list = no_hosts
        ctx.api = SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)
        defender = Defender(ctx)
        guard = Guard(ctx, defender)
        read, _ = build_routers(ctx, defender, guard=guard)
        app = FastAPI()
        app.include_router(read)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/defender/widgets/security")
        assert response.status_code == 200
        rows = response.json()["data"]
        line, todo = await guard.summary_line()
        if not has_hosts:
            assert rows == []
            assert (line, todo) == (None, [])
            return
        [row] = rows
        assert row["title"] == "Einbruchschutz"
        assert row["label"] == "SSH-Zählung unvollständig"
        assert row["tone"] == "warn"
        assert row["subtitle"] == "Anzahl der SSH-Fehlversuche unbekannt · 0 gesperrt · Fail2ban 0/1"
        expected_line = (
            "Einbruchschutz: Anzahl fehlgeschlagener SSH-Anmeldungen (24 h) unbekannt, "
            "0 gesperrt, 0 offene Ereignis(se)"
        )
        assert line == expected_line
        assert todo == []
        overview = {
            "summary": {"score": 50, "protected": 0, "hosts": 1, "open_threats": 0, "quarantined": 0, "findings_30d": 0},
            "hosts": [],
        }
        _, body, _ = build_briefing(overview, [ctx._host], guard=(line, todo))
        assert line in body
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_guard_keeps_a_fully_read_empty_ssh_window_at_zero(guard_services):
    Guard, Defender = guard_services
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output()])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        overview = await guard.overview()
        assert overview["hosts"][0]["view"]["ssh_log_readable"] is True
        summary = overview["summary"]
        assert summary["ssh_window_status"] == "complete"
        assert summary["failed_24h"] == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_guard_marks_a_saved_empty_legacy_log_as_unknown(guard_services):
    from nodvard_deck_ext_shield.patching import save_baseline

    Guard, Defender = guard_services
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [])
        guard = Guard(ctx, Defender(ctx))
        await save_baseline(ctx, ctx._host.id, "guard", {"ssh_log_found": False, "failed_24h": 0})
        overview = await guard.overview()
        assert overview["summary"]["ssh_window_status"] == "unavailable"
        assert overview["hosts"][0]["view"]["ssh_log_readable"] is None
    finally:
        await engine.dispose()


def test_briefing_includes_guard_line():
    from nodvard_deck_ext_shield.defender import build_briefing

    overview = {"summary": {"score": 90, "protected": 1, "hosts": 1, "open_threats": 0, "quarantined": 0, "findings_30d": 0}, "hosts": []}
    _title, body, level = build_briefing(overview, [], None, ("Einbruchschutz: 12 fehlgeschlagene SSH-Anmeldungen", ["1 neue offene Port(s) prüfen"]))
    assert "Einbruchschutz: 12" in body and "Zu tun: 1 neue offene Port(s) prüfen" in body and level == "warning"


@pytest.mark.parametrize(("status", "count"), [
    (None, "57 SSH-Fehlversuche"),
    ("partial", "mindestens 57 SSH-Fehlversuche"),
    ("unavailable", "Anzahl der SSH-Fehlversuche unbekannt"),
])
def test_security_widget_combines_updates_and_guard(status, count):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from nodvard_deck_ext_shield.defender_api import build_routers

    class _Upd:
        async def overview(self, *, show_output):
            assert show_output is False
            return {"summary": {"checked": 2, "hosts": 2, "up_to_date": 1, "packages": 3, "security": 2, "reboot": 1}}

    class _Guard:
        async def overview(self):
            return {"hosts": [{"view": {"failed_24h": 57}}],
                    "summary": {"open_events": 1, "failed_24h": 57, "banned": 1, "fail2ban_running": 1, "fail2ban_unreadable": 1,
                                "hosts": 2, "ssh_window_status": status}}

        async def list_events(self, limit=4):
            return [{"title": "Neuer offener Port: 4444/tcp (nc)", "host_name": "pve2", "kind_label": "Neuer offener Port", "severity": "warning"}]

    ctx = SimpleNamespace(api=SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None))
    read, _ = build_routers(ctx, object(), _Upd(), _Guard())
    app = FastAPI()
    app.include_router(read)
    rows = TestClient(app).get("/defender/widgets/security").json()["data"]
    assert rows[0] == {"title": "Updates", "label": "2 Sicherheit", "tone": "danger", "subtitle": "1/2 Server aktuell · Neustart nötig: 1"}
    assert rows[1]["title"] == "Einbruchschutz" and rows[1]["label"] == "1 Ereignis(se)"
    assert rows[1]["subtitle"].startswith(count)
    assert rows[1]["subtitle"].endswith("Fail2ban 1/2 (1 nicht lesbar)")  # ohne root nur unbekannt
    assert rows[2] == {"title": "Neuer offener Port: 4444/tcp (nc)", "subtitle": "pve2", "label": "Neuer offener Port", "tone": "warn"}


def test_sshd_config_findings(ix):
    cfg, findings = ix.check_sshd([
        "port 22", "permitrootlogin yes", "passwordauthentication yes", "permitemptypasswords no",
        "pubkeyauthentication yes", "maxauthtries 10", "x11forwarding yes",
    ])
    assert cfg["port"] == "22"
    by_key = {f.key: f for f in findings}
    assert by_key["permitrootlogin"].severity == "critical"
    assert by_key["passwordauthentication"].severity == "warning"
    assert by_key["maxauthtries"].advice == "MaxAuthTries 3" and "x11forwarding" in by_key

    _cfg, safe = ix.check_sshd(["port 2222", "permitrootlogin prohibit-password", "passwordauthentication no",
                                 "kbdinteractiveauthentication no", "maxauthtries 3", "x11forwarding no"])
    assert safe == []
    assert ix.check_sshd([]) == ({}, [])
    snap = ix.parse_guard("@@uid\n0\n@@sshd\npermitrootlogin yes\npasswordauthentication no\n@@ports\n@@end\n")
    assert [f.severity for f in snap.ssh_findings] == ["info"]


# --- Zufaellige Ports (NFS-Server) -----------------------------------------


def _ss(proto: str, port: int, proc: str | None, addr: str = "0.0.0.0", *, fd: int = 4) -> str:
    users = f' users:(("{proc}",pid=1{port % 100},fd={fd}))' if proc else ""
    state = "LISTEN" if proto == "tcp" else "UNCONN"
    return f"{proto}   {state} 0      64           {addr}:{port}        0.0.0.0:*{users}"


def _nfs_server_ports(mountd_udp, mountd_tcp, statd, lockd, avahi, statd_udp=723) -> str:
    """So sieht `ss -tulnp` auf dem NFS-Server (Raspberry Pi) aus -- nach jedem Start andere Ports."""
    lines = [_ss("tcp", 22, "sshd"), _ss("tcp", 2049, None), _ss("tcp", 111, "rpcbind"), _ss("udp", 5353, "avahi-daemon")]
    lines += [_ss("udp", p, "rpc.mountd") for p in mountd_udp] + [_ss("udp", p, "rpc.mountd", "[::]") for p in mountd_udp]
    lines += [_ss("tcp", p, "rpc.mountd") for p in mountd_tcp]
    lines += [_ss("udp", statd_udp, "rpc.statd")] + [_ss("tcp", p, "rpc.statd") for p in statd]
    lines += [_ss("tcp", p, None) for p in lockd] + [_ss("udp", p, "avahi-daemon") for p in avahi]
    return "\n".join(lines)


BOOT_1 = _nfs_server_ports(
    [58094, 37692, 44294, 52320, 52424, 55807], [37767, 54617, 60843, 53249, 59599, 48301],
    [57590, 50491, 42071, 40503], [39259, 46145, 53530, 50468], [57581, 44628],
)
BOOT_2 = _nfs_server_ports(
    [40001, 41002, 42003, 43004, 44005, 45006], [46007, 47008, 48009, 49010, 50011, 51012],
    [52013, 53014, 54015, 55016], [56017, 57018, 58019, 59020], [60021, 33022], statd_udp=801,
)


def test_random_ports_of_nfs_and_kernel_share_one_key_each(ix):
    ports = ix.parse_ports(BOOT_1.splitlines())
    keys = {p.key for p in ports}
    assert keys == {
        "tcp/22/sshd", "tcp/111/rpcbind", "tcp/2049/?", "udp/5353/avahi-daemon", "udp/dyn/rpc.statd",
        "udp/dyn/rpc.mountd", "tcp/dyn/rpc.mountd", "tcp/dyn/rpc.statd", "tcp/dyn/-", "udp/dyn/avahi-daemon",
    }
    by_key = {p.key: p for p in ports}
    assert by_key["udp/dyn/rpc.mountd"].count == 6  # IPv4 und IPv6 desselben Ports zaehlen einmal
    assert by_key["tcp/dyn/-"].count == 4 and by_key["tcp/dyn/-"].label == "wechselnde Ports/tcp (ohne Programm)"
    assert by_key["tcp/22/sshd"].label == "22/tcp (sshd)" and not by_key["tcp/22/sshd"].dynamic
    # Nach dem "Neustart" mit ganz anderen Ports entstehen dieselben Schluessel
    assert {p.key for p in ix.parse_ports(BOOT_2.splitlines())} == keys


def test_rpc_port_in_reserved_range_changes_per_start_but_fixed_ports_stay_visible(ix):
    # rpc.statd waehlt seinen UDP-Port zuerst im Bereich 600-1023: jeder Start eine andere Nummer
    assert {p.key for p in ix.parse_ports([_ss("udp", 723, "rpc.statd")])} == {"udp/dyn/rpc.statd"}
    assert {p.key for p in ix.parse_ports([_ss("udp", 801, "rpc.statd")])} == {"udp/dyn/rpc.statd"}
    # feste Ports (rpcbind 111, SSH 22) und fremde Programme im niedrigen Bereich bleiben einzeln
    keys = {p.key for p in ix.parse_ports([_ss("tcp", 111, "rpcbind"), _ss("udp", 111, "rpcbind"), _ss("tcp", 700, "nc"),
                                           _ss("tcp", 4444, "rpc.mountd")])}
    assert keys == {"tcp/111/rpcbind", "udp/111/rpcbind", "tcp/700/nc", "tcp/4444/rpc.mountd"}
    # Ein alter Stand mit der Portnummer deckt den Sammeleintrag ab
    dyn = ix.parse_ports([_ss("udp", 801, "rpc.statd")])[0]
    assert ix.port_is_known(dyn, {"udp/723/rpc.statd"})
    assert not ix.port_is_known(dyn, {"udp/723/nc"})


@pytest.mark.parametrize("proc", ["tailscaled", "rpcbind", "avahi-daemon", "dhclient", "dhcpcd", "chronyd", "Tailscaled",
                                  "pihole-FTL", "dnsmasq", "unbound", "named"])
def test_builtin_programs_with_changing_udp_ports_collapse(ix, proc):
    first = ix.parse_ports([_ss("udp", 41641, proc), _ss("udp", 50123, proc, "[::]")])
    second = ix.parse_ports([_ss("udp", 36001, proc)])
    assert [p.dynamic for p in first] == [True] and [p.key for p in first] == [p.key for p in second]
    assert first[0].count == 2


def test_cloudflared_udp_ports_share_a_key_after_restart(ix):
    fixed = [_ss("tcp", 40000, "cloudflared"), _ss("udp", 20241, "cloudflared")]
    first = ix.parse_ports([*fixed, _ss("udp", 41641, "cloudflared"), _ss("udp", 50123, "cloudflared", "[::]")])
    second = ix.parse_ports([*fixed, _ss("udp", 36001, "cloudflared")], dynamic_processes=["chronyd"])
    assert {p.key for p in first} == {p.key for p in second} == {
        "tcp/40000/cloudflared", "udp/20241/cloudflared", "udp/dyn/cloudflared",
    }
    assert next(p for p in first if p.dynamic).count == 2
    assert ix.port_is_known(next(p for p in second if p.dynamic), {"udp/41641/cloudflared"})
    assert not ix.parse_ports([_ss("udp", 40000, "cloudflared")], dynamic_min=49152)[0].dynamic


def test_configured_cloudflared_tcp_ports_keep_the_existing_group(ix):
    [port] = ix.parse_ports([_ss("tcp", 45021, "cloudflared")], dynamic_processes=["cloudflared"])
    assert port.key == "tcp/dyn/cloudflared"
    assert ix.port_is_known(port, {"tcp/dyn/cloudflared"})


def test_cloudflared_settings_help_explains_the_udp_default_and_tcp_override(ix):
    path = Path(ix.__file__).resolve().parents[2] / "settings.schema.json"
    description = json.loads(path.read_text(encoding="utf-8"))["properties"]["guard_dynamic_processes"]["description"]
    assert re.search(r"cloudflared[^.]*automatisch[^.]*UDP", description)
    assert re.search(r"cloudflared[^.]*hier einträgst[^.]*TCP", description)


@pytest.mark.parametrize("proc", ["chronyd", "dhclient", "dhcpcd", "avahi-daemon", "rpcbind", "tailscaled", "pihole-FTL",
                                  "dnsmasq", "unbound", "named"])
@pytest.mark.parametrize("port", [4444, 40000])
def test_fake_builtin_name_on_tcp_port_is_reported(ix, proc, port):
    # Den Programmnamen kann jeder setzen (`exec -a chronyd`): ein TCP-Dienst unter diesem Namen
    # bleibt einzeln sichtbar und meldet als neuer Port.
    ports = ix.parse_ports([_ss("tcp", port, proc)])
    assert [(p.key, p.dynamic) for p in ports] == [(f"tcp/{port}/{proc}", False)]
    assert not ix.port_is_known(ports[0], {"tcp/dyn/chronyd", f"tcp/{port + 1}/{proc}"})
    # Auch wenn der Name (alter gespeicherter Wert) zusaetzlich in der Einstellung steht
    assert not ix.parse_ports([_ss("tcp", port, proc)], dynamic_processes=[proc, "rpc.statd"])[0].dynamic


PIHOLE_FIXED = [_ss("tcp", 53, "pihole-FTL"), _ss("udp", 53, "pihole-FTL"), _ss("udp", 67, "pihole-FTL"),
                _ss("tcp", 4711, "pihole-FTL", "127.0.0.1")]


def test_pihole_query_ports_collapse_but_its_fixed_ports_stay_visible(ix):
    first = ix.parse_ports([*PIHOLE_FIXED, _ss("udp", 48593, "pihole-FTL"), _ss("udp", 58697, "pihole-FTL")])
    second = ix.parse_ports([*PIHOLE_FIXED, _ss("udp", 33017, "pihole-FTL")])
    fixed = {"tcp/53/pihole-FTL", "udp/53/pihole-FTL", "udp/67/pihole-FTL", "tcp/4711/pihole-FTL"}
    assert {p.key for p in first} == {p.key for p in second} == {*fixed, "udp/dyn/pihole-FTL"}
    assert next(p for p in first if p.dynamic).count == 2
    # Unterhalb des dynamischen Bereichs bleibt auch ein UDP-Port einzeln sichtbar
    assert {p.key for p in ix.parse_ports([_ss("udp", 5335, "pihole-FTL")])} == {"udp/5335/pihole-FTL"}
    # Wer die Zufallsports früher einzeln bestätigt hat, bekommt keine neue Meldung
    assert ix.port_is_known(next(p for p in second if p.dynamic), {"udp/48593/pihole-FTL"})


@pytest.mark.asyncio
async def test_pihole_reports_no_new_port_after_its_next_queries():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    engine, sm = await _engine()
    scans = [[*PIHOLE_FIXED, _ss("udp", 41000 + n * 1111, "pihole-FTL")] for n in range(3)]
    ctx = _Ctx(sm, [_output(ports="\n".join(lines)) for lines in scans])
    guard = Guard(ctx, Defender(ctx))
    assert [(await guard.inspect(ctx._host))["events"] for _ in scans] == [0, 0, 0]
    await engine.dispose()


GAME_RANGE = {"name": "srcds_linux", "protocol": "udp", "from": 27015, "to": 27030}


def test_port_ranges_are_checked_strictly(ix):
    assert ix.port_ranges([GAME_RANGE]) == [ix.PortRange("srcds_linux", "udp", 27015, 27030)]
    assert ix.port_ranges([{**GAME_RANGE, "protocol": "both", "from": 27030, "to": 27015}]) == [
        ix.PortRange("srcds_linux", "udp", 27015, 27030), ix.PortRange("srcds_linux", "tcp", 27015, 27030)]
    assert ix.port_ranges([{"name": "Mein-Dienst", "from": 5000, "to": 5000}]) == [ix.PortRange("mein-dienst", "udp", 5000, 5000)]
    # Unter 1024 nur mit Häkchen: ohne zählt der Bereich erst ab 1024, ganz darunter gar nicht
    assert ix.port_ranges([{**GAME_RANGE, "from": 100, "to": 1500}]) == [ix.PortRange("srcds_linux", "udp", 1024, 1500)]
    assert ix.port_ranges([{**GAME_RANGE, "from": 100, "to": 200}]) == []
    assert ix.port_ranges([{**GAME_RANGE, "from": 100, "to": 200, "allow_low": True}]) == [
        ix.PortRange("srcds_linux", "udp", 100, 200)]
    assert ix.port_ranges([{**GAME_RANGE, "from": 100, "to": 200, "allow_low": "true"}]) == []


def test_a_wide_port_range_needs_its_own_tick_and_never_reaches_below_1024(ix):
    everything = {**GAME_RANGE, "from": 1, "to": 65535}
    assert ix.port_ranges([everything]) == [ix.PortRange("srcds_linux", "udp", 1024, 2023)]
    assert ix.port_ranges([{**everything, "allow_low": True}]) == [ix.PortRange("srcds_linux", "udp", 1, 1000)]
    assert ix.port_ranges([{**everything, "wide": True}]) == [ix.PortRange("srcds_linux", "udp", 1024, 65535)]
    assert ix.port_ranges([{**everything, "wide": True, "allow_low": True}]) == [ix.PortRange("srcds_linux", "udp", 1024, 65535)]
    assert ix.port_ranges([{**everything, "wide": "true"}]) == [ix.PortRange("srcds_linux", "udp", 1024, 2023)]
    # Genau 1000 Ports gehen ohne Häkchen, einer mehr wird gekürzt.
    assert ix.port_ranges([{**GAME_RANGE, "from": 10000, "to": 10999}]) == [ix.PortRange("srcds_linux", "udp", 10000, 10999)]
    assert ix.port_ranges([{**GAME_RANGE, "from": 10000, "to": 11000}]) == [ix.PortRange("srcds_linux", "udp", 10000, 10999)]
    assert ix.port_ranges([{**GAME_RANGE, "from": 1, "to": 1023, "wide": True, "allow_low": True}]) == []


def test_only_the_first_50_port_ranges_count(ix):
    entries = [{**GAME_RANGE, "name": f"dienst{i}"} for i in range(60)]
    assert [r.process for r in ix.port_ranges(entries)] == [f"dienst{i}" for i in range(ix.PORT_RANGES_MAX)]
    assert ix.PORT_RANGES_MAX == 50
    # Auch fehlerhafte Einträge zählen mit: Was nach den ersten 50 steht, gilt nie.
    assert ix.port_ranges(["kaputt"] * 50 + [GAME_RANGE]) == []


def test_ssh_stays_visible_next_to_a_wide_range(ix):
    ranges = ix.port_ranges([{"name": "sshd", "protocol": "tcp", "from": 1, "to": 65535, "wide": True, "allow_low": True}])
    (port,) = ix.parse_ports([_ss("tcp", 22, "sshd")], ranges=ranges)
    assert port.span is None and port.key == "tcp/22/sshd"


@pytest.mark.parametrize("entry", [
    {**GAME_RANGE, "name": "zwei worte"},
    {**GAME_RANGE, "name": "a" * 16},
    {**GAME_RANGE, "name": ""},
    {**GAME_RANGE, "name": None},
    {**GAME_RANGE, "protocol": "icmp"},
    {**GAME_RANGE, "from": 0},
    {**GAME_RANGE, "to": 65536},
    {**GAME_RANGE, "from": True},
    {**GAME_RANGE, "from": "27015"},
    {**GAME_RANGE, "from": 27015.0},
    {"name": "srcds_linux", "from": 27015},
    "srcds_linux 27015-27030",
])
def test_a_broken_port_range_does_not_count(ix, entry):
    assert ix.port_ranges([entry]) == []
    assert ix.port_ranges(entry) == []


def test_ports_in_an_own_range_count_as_one_entry(ix):
    ranges = ix.port_ranges([GAME_RANGE])
    lines = [_ss("udp", 27015, "srcds_linux"), _ss("udp", 27016, "SRCDS_linux", "[::]"), _ss("udp", 27031, "srcds_linux"),
             _ss("tcp", 27015, "srcds_linux"), _ss("udp", 27020, "nc"), _ss("udp", 27021, None)]
    ports = {p.key: p for p in ix.parse_ports(lines, ranges=ranges)}
    assert set(ports) == {"udp/27015-27030/srcds_linux", "udp/27015-27030/SRCDS_linux", "udp/27031/srcds_linux",
                          "tcp/27015/srcds_linux", "udp/27020/nc", "udp/27021/?"}
    collective = ports["udp/27015-27030/srcds_linux"]
    assert collective.dynamic and collective.span == (27015, 27030)
    assert collective.label == "Ports 27015–27030/udp (srcds_linux, eigener Bereich)"
    later = ix.parse_ports([_ss("udp", 27029, "srcds_linux")], ranges=ranges)
    assert [p.key for p in later] == ["udp/27015-27030/srcds_linux"]
    # Ohne root kein Programmname, also auch kein eigener Bereich
    assert [p.key for p in ix.parse_ports([_ss("udp", 27015, None)], ranges=ranges, is_root=False)] == ["udp/27015/?"]


def test_ports_confirmed_one_by_one_cover_the_new_range(ix):
    port = ix.parse_ports([_ss("udp", 27020, "srcds_linux")], ranges=ix.port_ranges([GAME_RANGE]))[0]
    assert ix.port_is_known(port, {"udp/27016/srcds_linux"})
    assert not ix.port_is_known(port, {"udp/27031/srcds_linux"})
    assert not ix.port_is_known(port, {"tcp/27016/srcds_linux", "udp/27016/nc", "udp/dyn/srcds_linux"})


@pytest.mark.asyncio
async def test_a_game_server_in_its_range_reports_only_once_and_ports_outside_still_do():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    engine, sm = await _engine()
    base = [_ss("tcp", 22, "sshd")]
    scans = [base, [*base, _ss("udp", 27015, "srcds_linux")], [*base, _ss("udp", 27022, "srcds_linux")],
             [*base, _ss("udp", 27040, "srcds_linux")]]
    ctx = _Ctx(sm, [_output(ports="\n".join(lines)) for lines in scans],
               settings={"bruteforce_threshold": 3, "guard_port_ranges": [GAME_RANGE]})
    guard = Guard(ctx, Defender(ctx))
    assert (await guard.inspect(ctx._host))["events"] == 0
    assert (await guard.inspect(ctx._host))["events"] == 1
    assert (await guard.list_events())[0]["title"] == "Neuer offener Port: Ports 27015–27030/udp (srcds_linux, eigener Bereich)"
    assert (await guard.inspect(ctx._host))["events"] == 0
    assert (await guard.inspect(ctx._host))["events"] == 1
    assert (await guard.list_events())[0]["title"] == "Neuer offener Port: 27040/udp (srcds_linux)"
    view = (await guard.overview())["hosts"][0]["view"]
    assert {p["key"]: p["span"] for p in view["ports"]} == {"tcp/22/sshd": None, "udp/27040/srcds_linux": None}
    await engine.dispose()


def test_tailscaled_tcp_counts_as_changing_only_on_its_tailscale_address(ix):
    def dyn(addr):
        return ix.parse_ports([_ss("tcp", 45678, "tailscaled", addr)])[0].dynamic

    assert dyn("100.64.0.7") and dyn("100.127.255.1") and dyn("[fd7a:115c:a1e0::5]")
    assert not dyn("0.0.0.0") and not dyn("[::]") and not dyn("192.168.2.10") and not dyn("100.128.0.1")
    # NFS-Hilfsdienste oeffnen wirklich zufaellige TCP-Ports
    assert ix.parse_ports([_ss("tcp", 45678, "rpc.statd")])[0].dynamic


def test_setting_adds_to_builtin_list_instead_of_replacing_it(ix):
    # Ein frueher gespeicherter Wert (nur die alten drei) darf tailscaled nicht wieder ausschliessen
    old_saved = ["rpc.mountd", "rpc.statd", "avahi-daemon"]
    assert ix.parse_ports([_ss("udp", 41641, "tailscaled")], dynamic_processes=old_saved)[0].dynamic
    assert ix.parse_ports([_ss("udp", 41641, "tailscaled")], dynamic_processes=[])[0].dynamic
    assert ix.parse_ports([_ss("tcp", 50000, "mein-dienst")], dynamic_processes=[])[0].dynamic is False
    assert ix.parse_ports([_ss("tcp", 50000, "mein-dienst")], dynamic_processes=["Mein-Dienst"])[0].dynamic


def test_without_root_random_udp_ports_collapse_but_tcp_stays_visible(ix):
    unprivileged = "@@uid\n1000\n"
    lines = [_ss("tcp", 22, None), _ss("udp", 41641, None), _ss("udp", 52000, None), _ss("udp", 5353, None),
             _ss("tcp", 45000, None), _ss("tcp", 8081, None)]
    snap = ix.parse_guard(unprivileged + _output(ports="\n".join(lines))[len("@@uid\n0\n"):])
    keys = sorted(p.key for p in snap.ports)
    assert keys == ["tcp/22/?", "tcp/45000/?", "tcp/8081/?", "udp/5353/?", "udp/dyn/?"]
    collective = next(p for p in snap.ports if p.dynamic)
    assert collective.count == 2 and collective.label == "wechselnde Ports/udp (Programm nicht lesbar)"
    assert not ix.port_is_known(collective, {"udp/dyn/home-assistant/homeassistant"})
    # Alte Staende mit einzelnen "udp/<Port>/?" decken den Sammeleintrag ab
    assert ix.port_is_known(collective, {"udp/41641/?"})


@pytest.mark.asyncio
async def test_port_rows_say_when_the_program_is_unreadable_because_there_is_no_root():
    """Der Sammeleintrag "udp/dyn/?" ohne root steht fuer Programme, die nicht lesbar sind -- nicht fuer
    Kernel-Sockets. Die Oberflaeche braucht dafuer `unreadable` in der Port-Zeile und im Ereignis."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    def as_user(text: str) -> str:
        return text.replace("@@uid\n0\n", "@@uid\n1000\n")

    base = [_ss("tcp", 22, None)]
    engine, sm = await _engine()
    ctx = _Ctx(sm, [as_user(_output(ports="\n".join(base))), as_user(_output(ports="\n".join([*base, _ss("udp", 41641, None)])))])
    guard = Guard(ctx, Defender(ctx))
    assert (await guard.inspect(ctx._host))["events"] == 0
    assert (await guard.inspect(ctx._host))["events"] == 1
    [event] = await guard.list_events()
    [port] = event["detail"]["ports"]
    assert port["key"] == "udp/dyn/?" and port["dynamic"] is True and port["unreadable"] is True
    rows = {p["key"]: p for p in (await guard.overview())["hosts"][0]["view"]["ports"]}
    assert rows["udp/dyn/?"]["unreadable"] is True and rows["tcp/22/?"]["unreadable"] is False
    await engine.dispose()

    # Mit root sind es Kernel-Sockets (ohne Prozess): nicht "unreadable"
    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(ports="\n".join(base)), _output(ports="\n".join([*base, _ss("udp", 41641, None)]))])
    guard = Guard(ctx, Defender(ctx))
    await guard.inspect(ctx._host)
    await guard.inspect(ctx._host)
    rows = {p["key"]: p for p in (await guard.overview())["hosts"][0]["view"]["ports"]}
    assert rows["udp/dyn/-"]["dynamic"] is True and rows["udp/dyn/-"]["unreadable"] is False
    await engine.dispose()


@pytest.mark.asyncio
async def test_random_udp_ports_of_tailscale_and_rpc_raise_no_alarm_but_new_web_server_does():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    def host(ts_udp, ts_tcp, statd_udp, mountd, extra=""):
        lines = [_ss("tcp", 22, "sshd"), _ss("udp", ts_udp, "tailscaled"), _ss("udp", ts_udp, "tailscaled", "[::]"),
                 _ss("tcp", ts_tcp, "tailscaled", "100.64.0.7"), _ss("udp", statd_udp, "rpc.statd"),
                 _ss("udp", mountd, "rpc.mountd"), _ss("tcp", mountd + 1, "rpc.mountd")]
        return _output(ports="\n".join(lines) + extra)

    engine, sm = await _engine()
    web = "\n" + _ss("tcp", 8081, "python3")
    ctx = _Ctx(sm, [host(41641, 34567, 723, 40001), host(55102, 41234, 801, 52000), host(36000, 47000, 650, 60000),
                    host(36000, 47000, 650, 60000, web), host(36000, 47000, 650, 60000, web)])
    guard = Guard(ctx, Defender(ctx))
    assert (await guard.inspect(ctx._host))["events"] == 0
    assert (await guard.inspect(ctx._host))["events"] == 0
    assert (await guard.inspect(ctx._host))["events"] == 0
    assert (await guard.inspect(ctx._host))["events"] == 1
    assert (await guard.list_events())[0]["title"] == "Neuer offener Port: 8081/tcp (python3)"
    assert (await guard.inspect(ctx._host))["events"] == 0
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("proto", ["tcp", "udp"])
async def test_old_python_baseline_does_not_accept_new_containers(shield_guard, proto):
    Guard, Defender = shield_guard

    containers = "\n".join(
        f"{letter * 64}|/ha-{letter}|ghcr.io/home-assistant/home-assistant:stable|host|{100 + ord(letter)}"
        for letter in "abc"
    )

    def query(*entries):
        return _output(
            ports="\n".join(_ss(proto, port, "python3").replace(f"pid=1{port % 100}", f"pid={pid}")
                            for port, pid, _ in entries),
            containers=containers,
            cgroups="\n".join([
                *(f"{100 + ord(letter)}|0::/docker/{letter * 64}" for letter in "abc"),
                *(f"{pid}|0::/docker/{letter * 64}" for _, pid, letter in entries),
            ]),
        )

    engine, sm = await _engine()
    ctx = _Ctx(sm, [
        _output(ports=_ss(proto, 45001, "python3")),
        query((45001, 201, "a"), (45002, 202, "b")),
        query((45003, 203, "a"), (45004, 204, "b")),
        query((45003, 203, "a"), (45004, 204, "b"), (45005, 205, "c")),
    ])
    guard = Guard(ctx, Defender(ctx))
    try:
        assert (await guard.inspect(ctx._host))["events"] == 0
        assert (await guard.inspect(ctx._host))["events"] == 1
        [event] = await guard.list_events()
        assert 'Container „ha-a“' in event["title"]
        assert 'Container „ha-b“' in event["title"]
        assert {p["container"] for p in event["detail"]["ports"]} == {"ha-a", "ha-b"}
        overview = await guard.overview()
        assert {p["container"] for p in overview["hosts"][0]["view"]["ports"]} == {"ha-a", "ha-b"}
        assert {p["key"] for p in event["detail"]["ports"]} == {
            f"{proto}/dyn/home-assistant/ha-a", f"{proto}/dyn/home-assistant/ha-b",
        }
        assert await guard.acknowledge(event["id"])
        assert (await guard.inspect(ctx._host))["events"] == 0
        assert (await guard.inspect(ctx._host))["events"] == 1
        [event] = await guard.list_events()
        assert 'Container „ha-c“' in event["title"]
        assert [p["container"] for p in event["detail"]["ports"]] == ["ha-c"]
        assert [p["key"] for p in event["detail"]["ports"]] == [f"{proto}/dyn/home-assistant/ha-c"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_local_home_assistant_hint_does_not_suppress_warning(shield_guard):
    Guard, Defender = shield_guard
    container_id = "a" * 64
    container = f"{container_id}|/homeassistant|ghcr.io/home-assistant/home-assistant:stable|host|100"
    groups = f"100|0::/docker/{container_id}\n121|0::/docker/{container_id}"
    local_socket = _ss("tcp", 45021, "python3", "127.0.0.1")
    public_socket = _ss("tcp", 45121, "python3", fd=5)
    local = _output(ports=local_socket, containers=container, cgroups=groups)
    exposed = _output(ports=f"{local_socket}\n{public_socket}", containers=container, cgroups=groups)
    descriptors = [tuple(row.split("|")[1:3]) for row in exposed.splitlines() if row.startswith("fd|")]
    assert len(set(descriptors)) == len(descriptors) == 2

    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output(), local, local, exposed])
        guard = Guard(ctx, Defender(ctx))
        assert (await guard.inspect(ctx._host))["events"] == 0
        assert (await guard.inspect(ctx._host))["events"] == 1
        [hint] = await guard.list_events()
        assert hint["severity"] == "info"
        assert hint["detail"]["ports"][0]["key"] == "tcp/dyn/home-assistant/homeassistant"
        assert (await guard.inspect(ctx._host))["events"] == 0
        assert ctx.notes == []

        guard = Guard(ctx, Defender(ctx))
        assert (await guard.inspect(ctx._host))["events"] == 1
        events = await guard.list_events()
        assert len(events) == 2
        [warning] = [event for event in events if event["severity"] == "warning"]
        [port] = warning["detail"]["ports"]
        assert port["public"] and port["port"] == 45121
        assert port["key"] == hint["detail"]["ports"][0]["key"]
        assert (await guard.inspect(ctx._host))["events"] == 0
        assert [note.severity.value for note in ctx.notes] == ["warning"]
        assert await guard.acknowledge(warning["id"])
        assert await guard.list_events() == []
        assert (await guard.inspect(ctx._host))["events"] == 0
    finally:
        await engine.dispose()


def _ha_scan(*listeners, docker_status=None):
    instances = {cid: (name, 100 + i) for i, (cid, name, _, _) in enumerate(listeners)}
    return _output(
        ports="\n".join(
            f'tcp LISTEN 0 128 {address}:{port} 0.0.0.0:* users:(("python3",pid={200 + i},fd=3))'
            for i, (_, _, address, port) in enumerate(listeners)
        ),
        containers=docker_status if docker_status is not None else "\n".join(
            f"{cid}|/{name}|ghcr.io/home-assistant/home-assistant:stable|host|{pid}"
            for cid, (name, pid) in instances.items()
        ),
        cgroups="\n".join(
            [f"{200 + i}|0::/docker/{cid}" for i, (cid, _, _, _) in enumerate(listeners)]
            + ([f"{pid}|0::/docker/{cid}" for cid, (_, pid) in instances.items()] if docker_status is None else [])
        ),
    )


@pytest.mark.asyncio
async def test_old_local_port_approval_does_not_hide_public_binding_during_docker_failure(shield_guard):
    Guard, Defender = shield_guard
    local = (SHA_A, "homeassistant", "127.0.0.1", 45002)

    def scan(docker_status=None):
        return _ha_scan(local, (SHA_A, "homeassistant", "127.0.0.1", 45001), docker_status=docker_status)

    legacy, grouped, stalled = scan("!empty"), scan(), scan("!unavailable")
    exposed = stalled.replace("127.0.0.1:45002", "0.0.0.0:45002")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [legacy, grouped, stalled, exposed, grouped])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [hint] = await guard.list_events()
        assert hint["severity"] == "info"
        [group] = hint["detail"]["ports"]
        assert group["container_id"] == SHA_A and group["count"] == 2
        assert await guard.acknowledge(hint["id"])
        assert await guard.inspect(ctx._host) == {"events": 0}

        assert await guard.inspect(ctx._host) == {"events": 1}
        assert await guard.inspect(ctx._host) == {"events": 0}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
        [port] = warning["detail"]["ports"]
        assert port["public"] and port["port"] == 45002
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_open_local_port_hint_does_not_hide_warning_during_docker_failure(shield_guard):
    Guard, Defender = shield_guard
    local = (SHA_A, "homeassistant", "127.0.0.1", 45002)
    stalled = _ha_scan(local, docker_status="!unavailable")
    grouped = _ha_scan(local)
    exposed = stalled.replace("127.0.0.1:45002", "0.0.0.0:45002")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_ha_scan(docker_status="!unavailable"), stalled, grouped, exposed, exposed])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [hint] = await guard.list_events()
        assert hint["severity"] == "info"
        [single] = hint["detail"]["ports"]
        assert single["container"] is None and not single["public"]

        assert await guard.inspect(ctx._host) == {"events": 1}
        events = await guard.list_events()
        assert len(events) == 2 and all(event["severity"] == "info" for event in events)
        [group] = [port for event in events for port in event["detail"]["ports"] if port.get("container_id") == SHA_A]
        assert not group["public"]
        assert ctx.notes == []

        assert await guard.inspect(ctx._host) == {"events": 1}
        assert await guard.inspect(ctx._host) == {"events": 0}
        [warning] = [event for event in await guard.list_events() if event["severity"] == "warning"]
        [port] = warning["detail"]["ports"]
        assert port["key"] == single["key"] and port["public"]
        assert [note.severity.value for note in ctx.notes] == ["warning"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_first_scan_during_docker_failure_does_not_hide_public_binding(shield_guard):
    Guard, Defender = shield_guard
    local = _ha_scan((SHA_A, "homeassistant", "127.0.0.1", 45002), docker_status="!unavailable")
    exposed = local.replace("127.0.0.1:45002", "0.0.0.0:45002")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [local, local, exposed, exposed])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 0}
        [port] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert not port["public"] and not port["new"]
        assert ctx.notes == []

        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        [exposed_port] = warning["detail"]["ports"]
        assert warning["severity"] == "warning"
        assert exposed_port["key"] == port["key"] and exposed_port["public"]
        [current] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert current["new"] and current["public"]
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert [note.severity.value for note in ctx.notes] == ["warning"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_scan", [True, False], ids=["erster-lauf", "bestaetigt"])
async def test_local_cloudflared_group_does_not_cover_public_binding(shield_guard, first_scan):
    Guard, Defender = shield_guard
    local = _output(ports=_ss("udp", 45021, "cloudflared", "127.0.0.1"))
    restarted = local.replace("45021", "45022")
    exposed = restarted.replace("127.0.0.1", "0.0.0.0")
    engine, sm = await _engine()
    try:
        outputs = [local, restarted, exposed] if first_scan else [_output(), local, restarted, exposed]
        ctx = _Ctx(sm, outputs)
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        if not first_scan:
            assert await guard.inspect(ctx._host) == {"events": 1}
            [hint] = await guard.list_events()
            assert hint["severity"] == "info"
            assert await guard.acknowledge(hint["id"])
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
        assert warning["detail"]["ports"][0]["key"] == "udp/dyn/cloudflared"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("previous_binding", "scoped"), [
    (None, False), ("local", False), ("local", True), ("public", False), ("public_then_local", True),
])
async def test_legacy_cloudflared_group_preserves_previous_binding(shield_guard, previous_binding, scoped):
    from nodvard_deck_ext_shield.patching import save_baseline

    Guard, Defender = shield_guard
    key = "udp/dyn/cloudflared"
    local = _output(ports=_ss("udp", 45021, "cloudflared", "127.0.0.1"))
    exposed = local.replace("127.0.0.1:45021", "0.0.0.0:45022")
    engine, sm = await _engine()
    try:
        scans = {None: [local], "local": [local], "public": [exposed], "public_then_local": [exposed, local]}
        outputs = [*scans[previous_binding], *([local] if previous_binding == "public" else []), exposed]
        ctx = _Ctx(sm, outputs, settings={"guard_dynamic_processes": ["cloudflared"]})
        guard = Guard(ctx, Defender(ctx))
        if previous_binding is None:
            await save_baseline(ctx, "h1", "ports", {"known": [key], "alerted": []})
        for _ in scans[previous_binding]:
            assert await guard.inspect(ctx._host) == {"events": 0}
        if previous_binding is not None:
            saved = {"known": [key], "alerted": []}
            if scoped:
                saved["unscoped_ports"] = []
            await save_baseline(ctx, "h1", "ports", saved)
        if previous_binding == "public":
            assert await guard.inspect(ctx._host) == {"events": 0}
        public_approval = previous_binding == "public" or scoped
        assert await guard.inspect(ctx._host) == {"events": int(not public_approval)}
        if public_approval:
            assert await guard.list_events() == []
            return
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
        assert warning["detail"]["ports"][0]["key"] == key
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_local_port_baseline_covers_new_range_only_on_loopback(shield_guard):
    Guard, Defender = shield_guard
    local = _ss("udp", 27016, "srcds_linux", "127.0.0.1")
    stalled = _output(ports=local, containers="!unavailable")
    exposed = stalled.replace("127.0.0.1:27016", "0.0.0.0:27016")
    engine, sm = await _engine()
    try:
        settings = {"guard_port_ranges": []}
        ctx = _Ctx(sm, [stalled, stalled, exposed], settings=settings)
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        settings["guard_port_ranges"] = [GAME_RANGE]
        assert await guard.inspect(ctx._host) == {"events": 0}
        [port] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert port["span"] == [27015, 27030] and not port["new"]
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_confirmed_local_port_covers_new_dynamic_group_only_on_loopback(shield_guard):
    Guard, Defender = shield_guard
    local = _output(ports=_ss("tcp", 45021, "app", "127.0.0.1"), containers="!empty")
    exposed = local.replace("127.0.0.1:45021", "0.0.0.0:45021")
    engine, sm = await _engine()
    try:
        settings = {"guard_dynamic_processes": []}
        ctx = _Ctx(sm, [_output(), local, local, exposed], settings=settings)
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [hint] = await guard.list_events()
        assert await guard.acknowledge(hint["id"])
        settings["guard_dynamic_processes"] = ["app"]
        assert await guard.inspect(ctx._host) == {"events": 0}
        [current] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert current["dynamic"] and not current["new"]
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_local_port_approval_is_scoped_during_persistent_docker_failure(shield_guard):
    from nodvard_deck_ext_shield.patching import save_baseline

    Guard, Defender = shield_guard
    local = _ha_scan((SHA_A, "ha", "127.0.0.1", 45001), docker_status="!unavailable")
    exposed = local.replace("127.0.0.1:45001", "0.0.0.0:45001")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [local, exposed, exposed])
        await save_baseline(ctx, "h1", "ports", {"known": ["tcp/45001/python3"], "alerted": []})
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
        assert await guard.acknowledge(warning["id"])
        assert await guard.inspect(ctx._host) == {"events": 0}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("sockets", [1, 2])
@pytest.mark.parametrize("socket_replaced", [False, True])
async def test_inode_less_container_approval_requires_docker_verification(shield_guard, sockets, socket_replaced):
    from nodvard_deck_ext_shield.patching import load_baseline, save_baseline

    Guard, Defender = shield_guard
    key = f"container/udp/{SHA_A}"
    group = f"0::/docker/{SHA_A}"
    instance = f"{SHA_A}|/ha|homeassistant/home-assistant:stable|host|100"
    legacy = ("udp", "0.0.0.0", 45001, [("python3", 200, [(('0', ''), f"/docker/{SHA_A}")])])
    socket_id = sha256(repr(legacy).encode()).hexdigest()
    listeners = ['udp UNCONN 0 0 0.0.0.0:45001 0.0.0.0:* users:(("python3",pid=200,fd=3))']
    if sockets == 2:
        listeners.append(listeners[0].replace("fd=3", "fd=4"))
    verified = _output(ports="\n".join(listeners), containers=instance, cgroups=f"100|{group}\n200|{group}")
    verified = verified.replace("fd=3)) ino:45001", "fd=3)) ino:18001").replace("fd|200|3|45001", "fd|200|3|18001")
    stalled = verified.replace(instance, "!unavailable")
    replacement = stalled.replace("ino:18001", "ino:18002").replace("fd|200|3|18001", "fd|200|3|18002")
    engine, sm = await _engine()
    try:
        first = replacement if socket_replaced else stalled
        ctx = _Ctx(sm, [first, first, verified, stalled])
        await save_baseline(ctx, "h1", "ports", {"known": [key], "container_sockets": {key: [socket_id]}, "alerted": []})
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 1}
        view = (await guard.overview())["hosts"][0]["view"]
        assert view["ports"][0]["new"]
        assert (await load_baseline(ctx, "h1", "ports"))["known"] == [key]
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 0}
        view = (await guard.overview())["hosts"][0]["view"]
        assert not view["ports"][0]["new"]
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_acknowledgment_leaves_unselected_port_events_open(shield_guard):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_deck_ext_shield.defender_api import build_routers
    from nodvard_sdk import Actor

    Guard, Defender = shield_guard
    first = (SHA_A, "ha-a", "0.0.0.0", 45001)
    second = (SHA_B, "ha-b", "0.0.0.0", 45002)
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output(), _ha_scan(first), _ha_scan(first, second)])
        ctx.api = SimpleNamespace(current_actor=lambda: Actor.user("u1", "anna"), require_permission=lambda permission: lambda: None)
        defender = Defender(ctx)
        guard = Guard(ctx, defender)
        _, manage = build_routers(ctx, defender, guard=guard)
        app = FastAPI()
        app.include_router(manage)
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [visible] = await guard.list_events()
        assert await guard.inspect(ctx._host) == {"events": 1}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = "/defender/events/acknowledge-all"
            empty = await client.post(path, json={"event_ids": []})
            assert empty.json() == {"acknowledged": 0, "kept_open": 0}
            other_host = await client.post(f"{path}?host=other", json={"event_ids": [visible["id"]]})
            assert other_host.json() == {"acknowledged": 0, "kept_open": 0}
            done = await client.post(path, json={"event_ids": [visible["id"]]})
            assert done.json() == {"acknowledged": 1, "kept_open": 0}
        [late] = await guard.list_events()
        assert late["detail"]["ports"][0]["container"] == "ha-b"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("public_first", [False, True])
async def test_mixed_container_group_retires_legacy_single_port(shield_guard, public_first):
    Guard, Defender = shield_guard
    local = (SHA_A, "ha", "127.0.0.1", 45002)
    public = (SHA_A, "ha", "0.0.0.0", 45003)
    group = _ha_scan(*(public, local) if public_first else (local, public))
    old = _output(ports=_ss("tcp", 45002, "python3", "127.0.0.1"), containers="!empty")
    standalone = _output(ports=_ss("tcp", 45002, "python3"), containers="!empty")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [old, group, standalone])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert warning["detail"]["ports"][0]["container"] == "ha"
        assert await guard.acknowledge(warning["id"])
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        [port] = warning["detail"]["ports"]
        assert warning["severity"] == "warning" and port["container"] is None and port["port"] == 45002
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_failed_port_scan_preserves_socket_baseline(shield_guard):
    Guard, Defender = shield_guard
    listener = (SHA_A, "ha", "0.0.0.0", 45001)
    failed = _output(ports="!unavailable", containers="!unavailable", ssh=SSH_LINES)
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_ha_scan(listener), failed, _ha_scan(listener, docker_status="!unavailable")])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        await guard.inspect(ctx._host)
        view = (await guard.overview())["hosts"][0]["view"]
        assert view["ports_unavailable"] and view["failed_24h"] > 0
        assert await guard.inspect(ctx._host) == {"events": 0}
        view = (await guard.overview())["hosts"][0]["view"]
        assert not view.get("ports_unavailable") and not view["ports"][0]["new"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_public_container_binding_retires_old_single_port_baseline(shield_guard):
    Guard, Defender = shield_guard
    old = _output(ports=_ss("tcp", 45001, "python3", "127.0.0.1"), containers="!empty")
    group = _ha_scan((SHA_A, "ha", "0.0.0.0", 45001))
    standalone = _output(ports=_ss("tcp", 45001, "python3"), containers="!empty")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [old, group, standalone])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert await guard.acknowledge(warning["id"])
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
        assert warning["detail"]["ports"][0]["container"] is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_first_scan_learns_only_observed_public_container_sockets(shield_guard):
    Guard, Defender = shield_guard
    original = (SHA_A, "ha", "0.0.0.0", 45001)
    additional = (SHA_A, "ha", "0.0.0.0", 45002)
    first_scan = _ha_scan(original)
    later_scan = _ha_scan(original, additional)
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [first_scan, first_scan, later_scan, later_scan])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        [port] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert not port["new"]
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
        assert warning["detail"]["ports"][0]["container"] == "ha"
        assert await guard.acknowledge(warning["id"])
        assert await guard.inspect(ctx._host) == {"events": 0}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_scan_with_fewer_owners", [
    "docker", "outage", "old-owner-hash", "old-owner-hash-after-close", "old-binding-hash",
])
async def test_initial_public_socket_needs_matching_evidence_after_an_owner_leaves(shield_guard, first_scan_with_fewer_owners):
    from nodvard_deck_ext_shield.patching import save_baseline

    Guard, Defender = shield_guard
    instance = f"{SHA_A}|/ha|homeassistant/home-assistant:stable|host|100"
    group = f"0::/docker/{SHA_A}"
    first_owner = '("python3",pid=200,fd=3)'
    second_owner = '("python3",pid=201,fd=4)'
    listener = 'tcp LISTEN 0 128 0.0.0.0:45001 0.0.0.0:* users:('
    shared = _output(ports=f"{listener}{first_owner},{second_owner})", containers=instance,
                     cgroups=f"100|{group}\n200|{group}\n201|{group}")
    remaining = _output(ports=f"{listener}{second_owner})", containers=instance, cgroups=f"100|{group}\n201|{group}")
    stalled = remaining.replace(instance, "!unavailable")
    replacement = remaining.replace("ino:45001", "ino:45002").replace("fd|201|4|45001", "fd|201|4|45002")
    engine, sm = await _engine()
    try:
        scans = {
            "docker": [shared, remaining, stalled, replacement],
            "outage": [shared, stalled, remaining, replacement],
            "old-owner-hash": [shared.replace(instance, "!unavailable"), stalled, remaining, replacement],
            "old-owner-hash-after-close": [stalled, stalled, remaining, replacement],
            "old-binding-hash": [stalled, stalled, remaining, replacement],
        }[first_scan_with_fewer_owners]
        ctx = _Ctx(sm, scans)
        guard = Guard(ctx, Defender(ctx))
        if first_scan_with_fewer_owners.startswith("old-"):
            key = f"container/tcp/{SHA_A}"
            binding = ("tcp", "0.0.0.0", 45001)
            memberships = [("python3", pid, [(('0', ''), group[3:])]) for pid in (200, 201)]
            owner_hash = sha256(repr((*binding, memberships, "45001")).encode()).hexdigest()
            binding_hash = sha256(repr((*binding, "45001")).encode()).hexdigest()
            initial = owner_hash if first_scan_with_fewer_owners.startswith("old-owner-hash") else binding_hash
            await save_baseline(ctx, "h1", "ports", {
                "known": [], "known_local": [key], "alerted": [],
                "container_sockets": {key: [owner_hash]}, "initial_public_sockets": {key: [initial]},
            })
        first_warning = first_scan_with_fewer_owners == "old-owner-hash-after-close"
        assert await guard.inspect(ctx._host) == {"events": int(first_warning)}
        if first_warning:
            [warning] = await guard.list_events()
            assert warning["severity"] == "warning"
            assert warning["detail"]["ports"][0]["container"] is None
        for expected in [0, int(first_warning)]:
            assert await guard.inspect(ctx._host) == {"events": expected}
        assert await guard.inspect(ctx._host) == {"events": 0 if first_warning else 1}
        events = await guard.list_events()
        assert len(events) == (2 if first_warning else 1)
        assert all(event["severity"] == "warning" for event in events)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_same_socket_with_an_outside_owner_is_not_deferred(shield_guard):
    Guard, Defender = shield_guard
    initial = _ha_scan((SHA_A, "ha", "0.0.0.0", 45001))
    stalled = _ha_scan((SHA_A, "ha", "0.0.0.0", 45001), docker_status="!unavailable")
    foreign_group = b64encode(b"0::/user.slice").decode()
    outside = stalled.replace('fd=3))', 'fd=3),("python3",pid=201,fd=4))').replace(
        "@@files\n", f"201|{foreign_group}\nfd|201|4|45001\n@@files\n",
    )
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [initial, outside])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_location", ["descendant", "outside", "missing", "sibling", "legacy-matching", "legacy-sibling"])
async def test_docker_outage_requires_all_container_cgroups(shield_guard, ix, owner_location):
    from nodvard_deck_ext_shield.patching import load_baseline, save_baseline

    Guard, Defender = shield_guard
    path = f"/docker/{SHA_A}"
    init_cpu = f"7:cpu:{path}/init"
    init_pids = f"8:pids:{path}/init"
    owner_pids = {
        "descendant": f"8:pids:{path}/init/worker",
        "outside": "8:pids:/user.slice",
        "missing": "",
        "sibling": f"8:pids:{path}/other",
        "legacy-matching": init_pids,
        "legacy-sibling": f"8:pids:{path}/other",
    }[owner_location]
    listener = 'tcp LISTEN 0 128 0.0.0.0:45001 0.0.0.0:* users:(("python3",pid=200,fd=3),("python3",pid=201,fd=4))'
    instance = f"{SHA_A}|/ha|homeassistant/home-assistant:stable|host|100"
    scan = _output(ports=listener, containers=instance, cgroups=f"100|{init_cpu}\n200|{init_cpu}\n201|{init_cpu}")
    cpu64 = b64encode(init_cpu.encode()).decode()

    def groups(pid, *lines):
        data = "\n".join(line for line in lines if line)
        return f"{pid}|{b64encode(data.encode()).decode()}"

    scan = scan.replace(f"100|{cpu64}", groups(100, init_cpu, init_pids, "9:memory:/"))
    scan = scan.replace(f"200|{cpu64}", groups(200, init_cpu, init_pids, "9:memory:/unrelated"))
    initial = scan.replace(f"201|{cpu64}", groups(201, init_cpu, init_pids, "9:memory:/"))
    current = scan.replace(f"201|{cpu64}", groups(201, init_cpu, owner_pids, "9:memory:/"))
    stalled = current.replace(instance, "!unavailable")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [initial, stalled, stalled, current])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        if owner_location.startswith("legacy-"):
            [port] = ix.parse_guard(initial).ports
            [owner_hash] = port.binding_socket_ids
            stored = await load_baseline(ctx, "h1", "ports")
            stored.pop("container_cgroups")
            stored["container_sockets"] = {port.approval_key: [owner_hash]}
            stored["initial_public_sockets"] = {port.approval_key: [owner_hash]}
            await save_baseline(ctx, "h1", "ports", stored)
        expected = owner_location not in {"descendant", "legacy-matching"}
        assert await guard.inspect(ctx._host) == {"events": int(expected)}
        [during] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert during["new"] is expected
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 0}
        [after] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert after["new"] is expected
        assert after.get("container_id") == (None if expected else SHA_A)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("group_by_range", [False, True])
async def test_old_local_listener_scopes_approval_when_already_grouped(shield_guard, group_by_range):
    from nodvard_deck_ext_shield.patching import save_baseline

    Guard, Defender = shield_guard
    local = _output(ports=_ss("udp", 45001, "python3", "127.0.0.1"), containers="!unavailable")
    public = local.replace("127.0.0.1:45001", "0.0.0.0:45001")
    settings = (
        {"guard_port_ranges": [{"name": "python3", "from": 45000, "to": 45010}]}
        if group_by_range else {"guard_dynamic_processes": ["python3"]}
    )
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [local, public], settings=settings)
        await save_baseline(ctx, "h1", "ports", {"known": ["udp/45001/python3"], "alerted": []})
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert not (await guard.overview())["hosts"][0]["view"]["ports"][0]["new"]
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_public", [False, True])
async def test_initial_public_socket_matches_only_public_bindings_during_outage(shield_guard, unknown_public):
    Guard, Defender = shield_guard
    local = (SHA_A, "ha", "127.0.0.1", 45001)
    public = (SHA_A, "ha", "0.0.0.0", 45001)
    initial = _ha_scan(local, public)
    stalled = _ha_scan(local, public, docker_status="!unavailable")
    initial, stalled = (
        scan.replace("fd=3)) ino:45001", "fd=3)) ino:45002", 1).replace("fd|200|3|45001", "fd|200|3|45002")
        for scan in (initial, stalled)
    )
    if unknown_public:
        extra = _ss("tcp", 45001, "python3", "[::]")
        stalled = stalled.replace("@@ports\n", f"@@ports\n{extra}\n")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [initial, stalled])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": int(unknown_public)}
        [port] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert port["public"] and port["new"] == unknown_public
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_bulk_acknowledgment_leaves_public_group_unapproved(shield_guard):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_deck_ext_shield.defender_api import build_routers
    from nodvard_sdk import Actor

    Guard, Defender = shield_guard
    group = _ha_scan((SHA_A, "ha", "0.0.0.0", 45001))
    ordinary = _ss("tcp", 8080, "web")
    scan = group.replace("@@ports\n", f"@@ports\n{ordinary}\n")
    later = _ha_scan((SHA_A, "ha", "0.0.0.0", 45002)).replace("@@ports\n", f"@@ports\n{ordinary}\n")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output(), scan, later])
        ctx.api = SimpleNamespace(current_actor=lambda: Actor.user("u1", "anna"), require_permission=lambda permission: lambda: None)
        defender = Defender(ctx)
        guard = Guard(ctx, defender)
        _, manage = build_routers(ctx, defender, guard=guard)
        app = FastAPI()
        app.include_router(manage)
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [mixed] = await guard.list_events()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = "/defender/events/acknowledge-all"
            response = await client.post(path)
            assert response.status_code == 200
            assert response.json() == {"acknowledged": 0, "kept_open": 1}
            assert [e["id"] for e in await guard.list_events()] == [mixed["id"]]
            selected = await client.post(path, json={"event_ids": [mixed["id"]]})
            assert selected.json() == {"acknowledged": 1, "kept_open": 0}
        assert await guard.inspect(ctx._host) == {"events": 0}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_security_summaries_include_failed_port_scan(shield_guard):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from nodvard_deck_ext_shield.defender import build_briefing
    from nodvard_deck_ext_shield.defender_api import build_routers

    Guard, Defender = shield_guard
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output(ports="!unavailable")])
        ctx.api = SimpleNamespace(current_actor=lambda: None, require_permission=lambda permission: lambda: None)
        defender = Defender(ctx)
        guard = Guard(ctx, defender)
        read, _ = build_routers(ctx, defender, guard=guard)
        app = FastAPI()
        app.include_router(read)
        assert await guard.inspect(ctx._host) == {"events": 0}
        overview = await guard.overview()
        assert overview["summary"]["ports_unavailable"] == 1
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            [row] = (await client.get("/defender/widgets/security")).json()["data"]
        assert row["tone"] == "warn"
        assert "Portprüfung fehlgeschlagen" in row["subtitle"]
        protection = {"summary": {"hosts": 0, "open_threats": 0}, "hosts": []}
        _, body, level = build_briefing(protection, [ctx._host], guard=await guard.summary_line())
        assert "Portprüfung fehlgeschlagen" in body
        assert level == "warning"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm_hint", [False, True])
async def test_container_assignment_retires_local_single_port_approval(shield_guard, confirm_hint):
    Guard, Defender = shield_guard
    listener = (SHA_A, "homeassistant", "127.0.0.1", 45002)
    stalled = _ha_scan(listener, docker_status="!unavailable")
    standalone = _output(ports=_ss("tcp", 45002, "python3", "127.0.0.1"), containers="!empty")
    engine, sm = await _engine()
    try:
        scans = [stalled, _ha_scan(listener), standalone]
        ctx = _Ctx(sm, [_output(), *scans] if confirm_hint else scans)
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        if confirm_hint:
            assert await guard.inspect(ctx._host) == {"events": 1}
            [hint] = await guard.list_events()
            assert await guard.acknowledge(hint["id"])
        assert await guard.inspect(ctx._host) == {"events": 1}
        [group] = await guard.list_events()
        assert await guard.acknowledge(group["id"])
        assert await guard.inspect(ctx._host) == {"events": 1}
        [hint] = await guard.list_events()
        [port] = hint["detail"]["ports"]
        assert hint["severity"] == "info" and port["container"] is None
        assert port["key"] == "tcp/45002/python3" and not port["public"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("warning_already_open", [False, True])
async def test_confirmed_local_single_port_hint_does_not_hide_public_binding(shield_guard, warning_already_open):
    Guard, Defender = shield_guard
    local = _ha_scan((SHA_A, "homeassistant", "127.0.0.1", 45002), docker_status="!unavailable")
    exposed = local.replace("127.0.0.1:45002", "0.0.0.0:45002")
    engine, sm = await _engine()
    try:
        before_confirmation = [exposed] if warning_already_open else []
        ctx = _Ctx(sm, [_output(), local, *before_confirmation, local, exposed, exposed])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [hint] = await guard.list_events()
        assert hint["severity"] == "info"
        if warning_already_open:
            assert await guard.inspect(ctx._host) == {"events": 1}
        assert await guard.acknowledge(hint["id"])
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 0 if warning_already_open else 1}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning" and warning["detail"]["ports"][0]["public"]
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert [note.severity.value for note in ctx.notes] == ["warning"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_first_scan_with_only_local_home_assistant_ports_still_allows_a_warning(shield_guard):
    Guard, Defender = shield_guard
    ha = (SHA_A, "homeassistant")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_ha_scan((*ha, "127.0.0.1", 45001)), _ha_scan((*ha, "127.0.0.1", 45002)),
                        _ha_scan((*ha, "0.0.0.0", 45003))])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 0}
        [local] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert not local["new"]
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
        assert warning["detail"]["ports"][0]["port"] == 45003
        [public] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert public["new"]
        assert await guard.inspect(ctx._host) == {"events": 0}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_home_assistant_approval_follows_the_container_id(shield_guard):
    Guard, Defender = shield_guard
    name = "homeassistant"
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output(), _ha_scan((SHA_A, name, "0.0.0.0", 45001)),
                        _ha_scan((SHA_A, name, "0.0.0.0", 45002)), _ha_scan((SHA_B, name, "0.0.0.0", 45003))])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [first] = await guard.list_events()
        assert first["detail"]["ports"][0]["container_id"] == SHA_A
        assert await guard.acknowledge(first["id"])
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [replacement] = await guard.list_events()
        assert replacement["severity"] == "warning"
        [port] = replacement["detail"]["ports"]
        assert port["container"] == name and port["container_id"] == SHA_B and port["port"] == 45003
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("docker_failure", ["", "!unavailable"])
@pytest.mark.parametrize("address", ["0.0.0.0", "127.0.0.1"])
async def test_confirmed_home_assistant_socket_during_docker_failure(shield_guard, docker_failure, address):
    Guard, Defender = shield_guard
    listener = (SHA_A, "homeassistant", address, 45001)
    ha = _ha_scan(listener)
    stalled = _ha_scan(listener, docker_status=docker_failure)
    new_socket = _ss("tcp", 45002, "python3")
    stalled_with_new = stalled.replace("@@containers", f"{new_socket}\n@@containers")
    without_container = _ha_scan(listener, docker_status="!empty")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output(), ha, stalled, stalled_with_new, ha, without_container])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [first] = await guard.list_events()
        assert await guard.acknowledge(first["id"])

        assert await guard.inspect(ctx._host) == {"events": 0}
        [port] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert port["port"] == 45001 and not port["new"]
        assert await guard.list_events() == []
        assert len(ctx.notes) == int(address == "0.0.0.0")

        assert await guard.inspect(ctx._host) == {"events": 1}
        assert await guard.inspect(ctx._host) == {"events": 0}
        [event] = await guard.list_events()
        assert [p["port"] for p in event["detail"]["ports"]] == [45002]
        assert await guard.inspect(ctx._host) == {"events": 1}
        assert {p["port"] for e in await guard.list_events() for p in e["detail"]["ports"]} == {45001, 45002}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("warning_already_open", [False, True])
async def test_acknowledging_a_local_container_hint_preserves_public_warnings(shield_guard, warning_already_open):
    Guard, Defender = shield_guard
    local = _ha_scan((SHA_A, "ha", "127.0.0.1", 45001))
    public = _ha_scan((SHA_A, "ha", "0.0.0.0", 45002))
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output(), local, public] if warning_already_open else [_output(), local, local, public])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [hint] = await guard.list_events()
        warning_ids = []
        if warning_already_open:
            assert await guard.inspect(ctx._host) == {"events": 1}
            warning_ids = [event["id"] for event in await guard.list_events() if event["severity"] == "warning"]
        assert hint["severity"] == "info"
        assert await guard.acknowledge(hint["id"])
        assert [event["id"] for event in await guard.list_events()] == warning_ids
        if not warning_already_open:
            assert await guard.inspect(ctx._host) == {"events": 0}
            [port] = (await guard.overview())["hosts"][0]["view"]["ports"]
            assert not port["new"]
            assert await guard.inspect(ctx._host) == {"events": 1}
        assert await guard.inspect(ctx._host) == {"events": 0}
        [warning] = await guard.list_events()
        assert warning["severity"] == "warning"
        [port] = (await guard.overview())["hosts"][0]["view"]["ports"]
        assert port["public"] and port["new"]
        assert await guard.acknowledge(warning["id"])
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.list_events() == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_acknowledging_container_warnings_keeps_unconfirmed_groups_open(shield_guard):
    Guard, Defender = shield_guard
    ha, other = (SHA_A, "ha-a"), (SHA_B, "ha-b")
    local_a, local_b = (*ha, "127.0.0.1", 45001), (*other, "127.0.0.1", 45002)
    public_a, public_b = (*ha, "0.0.0.0", 45003), (*other, "0.0.0.0", 45004)
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output(), _ha_scan(local_a, local_b), _ha_scan(public_a, local_b), _ha_scan(public_a, public_b)])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [hint] = await guard.list_events()
        assert await guard.inspect(ctx._host) == {"events": 1}
        [warning] = [event for event in await guard.list_events() if event["severity"] == "warning"]
        assert await guard.acknowledge(warning["id"])
        assert [event["id"] for event in await guard.list_events()] == [hint["id"]]
        assert await guard.inspect(ctx._host) == {"events": 1}
        selected = {event["id"] for event in await guard.list_events()}
        assert await guard.acknowledge_all(event_ids=selected) == (2, 0)
        assert await guard.list_events() == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_home_assistant_host_ports_are_grouped_only_with_verified_container_data(shield_guard):
    Guard, Defender = shield_guard

    ha_id = "a" * 64
    other_id = "b" * 64
    foreign_id = "c" * 64
    containers = "\n".join([
        f"{ha_id}|/homeassistant|ghcr.io/home-assistant/home-assistant:stable|host|101",
        f"{other_id}|/homeassistant-test|ghcr.io/home-assistant/home-assistant:stable|host|102",
        f"{foreign_id}|/foreign-python|example/python:latest|host|103",
    ])

    def query(port: int, *, pid: int, container_data: str = containers, cgroup: str | None = ha_id) -> str:
        socket = _ss("tcp", port, "python3").replace(f"pid=1{port % 100}", f"pid={pid}")
        path = cgroup if cgroup is not None and cgroup.startswith("/") else f"/docker/{cgroup}"
        association = f"{pid}|0::{path}" if cgroup is not None else ""
        init_groups = f"101|0::/docker/{ha_id}\n102|0::/docker/{other_id}\n103|0::/docker/{foreign_id}"
        return _output(ports=socket, containers=container_data, cgroups=f"{init_groups}\n{association}")

    engine, sm = await _engine()
    ctx = _Ctx(sm, [
        query(45001, pid=201),
        query(45002, pid=202),
        query(45008, pid=209, cgroup=f"/user.slice/user-1000.slice/ha-{ha_id}.service"),
        query(45003, pid=203, cgroup=None),
        query(45004, pid=204, cgroup="not-a-container"),
        query(45005, pid=205, cgroup=foreign_id),
        query(45006, pid=206, cgroup=other_id),
        query(8123, pid=207),
        query(45007, pid=208, container_data="", cgroup=ha_id),
    ])
    guard = Guard(ctx, Defender(ctx))

    assert (await guard.inspect(ctx._host))["events"] == 0
    assert (await guard.inspect(ctx._host))["events"] == 1
    [warning] = await guard.list_events()
    assert warning["detail"]["ports"][0]["container_id"] == ha_id
    assert await guard.acknowledge(warning["id"])
    for expected in (45008, 45003, 45004, 45005, 45006, 8123, 45007):
        assert (await guard.inspect(ctx._host))["events"] == 1
        [event] = await guard.list_events()
        [port] = event["detail"]["ports"]
        assert port["port"] == expected
        if expected == 45006:
            assert port["container"] == "homeassistant-test"
            assert port["key"] == "tcp/dyn/home-assistant/homeassistant-test"
        else:
            assert str(expected) in event["title"]
        assert await guard.acknowledge(event["id"])
    await engine.dispose()


@pytest.mark.asyncio
async def test_backdoor_named_like_builtin_program_on_tcp_is_reported():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    base = [_ss("tcp", 22, "sshd"), _ss("udp", 41641, "chronyd")]
    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(ports="\n".join(base)), _output(ports="\n".join([*base, _ss("tcp", 4444, "chronyd")])),
                    _output(ports="\n".join([*base, _ss("tcp", 40000, "chronyd")]))])
    guard = Guard(ctx, Defender(ctx))
    assert (await guard.inspect(ctx._host))["events"] == 0
    assert (await guard.inspect(ctx._host))["events"] == 1
    assert (await guard.list_events())[0]["title"] == "Neuer offener Port: 4444/tcp (chronyd)"
    assert (await guard.inspect(ctx._host))["events"] == 1
    assert (await guard.list_events())[0]["title"] == "Neuer offener Port: 40000/tcp (chronyd)"
    await engine.dispose()


def test_dynamic_range_and_root_decide_what_is_random(ix):
    lines = [_ss("tcp", 40000, "rpc.mountd"), _ss("tcp", 45000, None), _ss("tcp", 4444, "rpc.mountd")]
    # Untergrenze aus ip_local_port_range: 40000 liegt darunter, 45000 darueber
    snap = ix.parse_guard(_output(ports="\n".join(lines)).replace("@@ports", "@@range\n49152\t65535\n@@ports"))
    assert snap.dynamic_min == 49152 and not any(p.dynamic for p in snap.ports)
    snap = ix.parse_guard(_output(ports="\n".join(lines)).replace("@@ports", "@@range\n40000\t60999\n@@ports"))
    assert snap.dynamic_min == 40000
    assert {p.key for p in snap.ports} == {"tcp/dyn/rpc.mountd", "tcp/dyn/-", "tcp/4444/rpc.mountd"}
    # Ohne Angabe (oder Unsinn) gilt 32768
    assert ix.parse_guard(_output()).dynamic_min == 32768
    assert ix.parse_port_range(["1 2"]) == 32768
    # Eine zu niedrige Untergrenze (1024) wuerde feste Kernel-Ports wie 2049 verschlucken
    assert ix.parse_port_range(["1024 65535"]) == 32768
    # Ein Eintrag, der kein Text ist, legt den Guard nicht lahm
    assert ix.parse_ports([_ss("tcp", 45000, "rpc.mountd")], dynamic_processes=[None, 5, "rpc.mountd"])[0].dynamic
    # Ohne root sind Programme namenlos -- dann darf nichts hinter "tcp/dyn/-" verschwinden
    unprivileged = _output(ports=_ss("tcp", 45000, None)).replace("@@uid\n0\n", "@@uid\n1000\n")
    assert [p.key for p in ix.parse_guard(unprivileged).ports] == ["tcp/45000/?"]


def test_legacy_entry_below_range_does_not_cover_collective_entry(ix):
    dyn = next(p for p in ix.parse_ports([_ss("udp", 40000, "avahi-daemon")]) if p.dynamic)
    assert ix.port_is_known(dyn, {"udp/40000/avahi-daemon"})
    assert not ix.port_is_known(dyn, {"udp/5353/avahi-daemon"})


def test_guard_command_reads_the_dynamic_port_range(ix):
    cmd = ix.guard_command()
    assert "@@range" in cmd and cmd.index("@@range") < cmd.index("@@ports")
    assert "/proc/sys/net/ipv4/ip_local_port_range" in cmd


@pytest.mark.asyncio
async def test_reboot_with_new_random_ports_raises_no_event_but_new_program_does():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard

    fixed_new = BOOT_2 + "\n" + _ss("tcp", 4444, "nc")
    random_new = BOOT_2 + "\n" + _ss("tcp", 41000, "nc")
    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(ports=BOOT_1), _output(ports=BOOT_2), _output(ports=BOOT_1), _output(ports=fixed_new),
                    _output(ports=fixed_new), _output(ports=random_new)])
    guard = Guard(ctx, Defender(ctx))

    assert (await guard.inspect(ctx._host))["events"] == 0  # erster Blick: nur merken
    assert (await guard.inspect(ctx._host))["events"] == 0  # "Neustart": andere Zufallsports
    assert (await guard.inspect(ctx._host))["events"] == 0  # und noch einmal
    assert not any(p["new"] for p in (await guard.overview())["hosts"][0]["view"]["ports"])

    assert (await guard.inspect(ctx._host))["events"] == 1  # neues Programm auf festem Port
    ev = (await guard.list_events())[0]
    assert ev["title"] == "Neuer offener Port: 4444/tcp (nc)"
    assert (await guard.inspect(ctx._host))["events"] == 0

    # Ein unbekanntes Programm in Zufallsbereich meldet auch (es steht nicht in der Liste)
    assert (await guard.inspect(ctx._host))["events"] == 1
    assert (await guard.list_events())[0]["title"] == "Neuer offener Port: 41000/tcp (nc)"

    view = (await guard.overview())["hosts"][0]["view"]
    dyn = {p["key"]: p for p in view["ports"] if p["dynamic"]}
    assert dyn["udp/dyn/rpc.mountd"]["count"] == 6 and not dyn["udp/dyn/rpc.mountd"]["new"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_setting_extends_the_list_and_old_baselines_still_match():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard
    from nodvard_deck_ext_shield.patching import save_baseline

    engine, sm = await _engine()
    # Stand von vor dem Update: je Zufallsport ein Eintrag
    old_known = ["tcp/22/sshd", "tcp/2049/?", "tcp/111/rpcbind", "udp/5353/avahi-daemon", "udp/723/rpc.statd",
                 "udp/58094/rpc.mountd", "tcp/37767/rpc.mountd", "tcp/57590/rpc.statd", "tcp/39259/?", "udp/57581/avahi-daemon"]
    extra = _ss("tcp", 50123, "mein-dienst")
    ctx = _Ctx(sm, [_output(ports=BOOT_2), _output(ports=BOOT_2 + "\n" + extra), _output(ports=BOOT_2 + "\n" + extra)])
    guard = Guard(ctx, Defender(ctx))
    await save_baseline(ctx, "h1", "ports", {"known": old_known, "alerted": []})

    assert (await guard.inspect(ctx._host))["events"] == 0  # alte Eintraege decken die neuen Sammelschluessel ab
    assert (await guard.inspect(ctx._host))["events"] == 1  # mein-dienst ist noch nicht in der Liste
    assert (await guard.list_events())[0]["title"] == "Neuer offener Port: 50123/tcp (mein-dienst)"

    await engine.dispose()

    # Mit der Einstellung zaehlt auch mein-dienst als "wechselnde Ports": einmal melden, dann derselbe Eintrag
    engine, sm = await _engine()
    dyn = ["rpc.mountd", "rpc.statd", "avahi-daemon", "mein-dienst"]
    ctx2 = _Ctx(sm, [_output(ports=BOOT_2), _output(ports=BOOT_2 + "\n" + _ss("tcp", 50123, "mein-dienst")),
                     _output(ports=BOOT_2 + "\n" + _ss("tcp", 51999, "mein-dienst"))],
                settings={"bruteforce_threshold": 3, "guard_dynamic_processes": dyn})
    guard2 = Guard(ctx2, Defender(ctx2))
    assert (await guard2.inspect(ctx2._host))["events"] == 0
    assert (await guard2.inspect(ctx2._host))["events"] == 1
    assert (await guard2.list_events())[0]["title"] == "Neuer offener Port: wechselnde Ports/tcp (mein-dienst)"
    assert await guard2.acknowledge((await guard2.list_events())[0]["id"])
    assert (await guard2.inspect(ctx2._host))["events"] == 0  # anderer Zufallsport, derselbe Eintrag
    await engine.dispose()


@pytest.mark.parametrize("sep", ["\u2028", "\u0085", "\x0c", "\u2029", "\x1c"])
def test_sections_split_only_at_newline(ix, sep):
    """Ein Name mit einem Unicode-Zeilentrenner darf keine Abschnittsmarke vortaeuschen (grep trennt nur an \\n)."""
    out = f"@@ports\ntcp LISTEN 0 0 0.0.0.0:22 users:((\"x{sep}@@ssh{sep}y\",pid=1))\n@@end\n"
    sections = ix._sections(out)
    assert "ssh" not in sections
    assert any(":22" in line for line in sections["ports"])


@pytest.mark.asyncio
async def test_a_push_names_the_kind_of_each_event_only_once(monkeypatch):
    """Bisher stand vor jedem Titel noch einmal die Art: „Neuer offener Port: Neuer offener Port: …“, „Datei geändert:
    Wichtige Datei geändert: …“. Jetzt nur dort, wo der Titel sie nicht selbst nennt. Alle Arten in einer Meldung."""
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import EVENT_LABEL, Guard

    base_ports = 'tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=3))'
    accepted = "1758800100.1 pve2 sshd[1]: Accepted publickey for root from 192.168.1.20 port 1 ssh2"
    first = _output(f2b="stopped", ports=base_ports, files=f"{SHA_A} 644 root 1 10 - /etc/passwd", ssh=accepted)
    second = _output(
        f2b="stopped",
        ports=base_ports + '\ntcp LISTEN 0 128 0.0.0.0:4444 0.0.0.0:* users:(("nc",pid=66,fd=3))',
        files=f"{SHA_B} 644 root 2 11 - /etc/passwd",
        ssh="\n".join([
            accepted,
            "1758800200.1 pve2 sshd[2]: Accepted password for root from 45.66.77.88 port 2 ssh2",
            *(f"175880020{n}.1 pve2 sshd[{n}]: Failed password for root from 203.0.113.9 port {n} ssh2" for n in (3, 4, 5)),
        ]),
    )
    engine, sm = await _engine()
    ctx = _Ctx(sm, [first, second])
    guard = Guard(ctx, Defender(ctx))
    clock = _clock(monkeypatch)
    await guard.inspect(ctx._host)
    clock["now"] += timedelta(minutes=15)
    await guard.inspect(ctx._host)

    assert {e["kind"] for e in await guard.list_events()} == set(EVENT_LABEL), "jede Art kommt vor"
    assert sorted(ctx.notes[0].body.splitlines()) == [
        "- Angriff auf SSH: 3 fehlgeschlagene SSH-Anmeldungen von 1 Adresse(n)",
        "- Anmeldung von neuer Adresse: root@45.66.77.88",
        "- Fail2ban ist installiert, läuft aber nicht",
        "- Neuer offener Port: 4444/tcp (nc)",
        "- Wichtige Datei geändert: /etc/passwd",
    ]
    await engine.dispose()


SHA_C = "c" * 64


def _full_rule(user: str) -> str:
    import hashlib

    return hashlib.sha256(f"{user} ALL=(root) NOPASSWD: ALL\n".encode()).hexdigest()


def _state(sha: str, mode: str, owner: str) -> dict:
    return {"sha256": sha, "mode": mode, "owner": owner}


def _setup_run(**over):
    """Ein Lauf von „Mit Passwort einrichten“ für den Benutzer `nodvard`, wie der Kern ihn festhält: Benutzer angelegt,
    Schlüssel eingetragen, sudo-Regel und Hilfsskript-Regel geschrieben, die alte Regel ersetzt."""
    from nodvard_deck_ext_shield import intrusion as ix

    run = {
        "from": "2026-10-16T08:00:00+00:00", "to": "2026-10-16T08:00:40+00:00", "user": "nodvard",
        "actions": ["key_added", "legacy_rule_removed", "user_created"],
        "files": {
            "/etc/passwd": {"before": _state(SHA_A, "644", "root"), "after": _state(SHA_B, "644", "root")},
            "/etc/shadow": {"before": _state(SHA_A, "640", "root"), "after": _state(SHA_B, "640", "root")},
            "/home/nodvard/.ssh/authorized_keys": {"before": None, "after": _state(SHA_B, "600", "nodvard")},
        },
        "sudoers": {"/etc/sudoers.d/nodvard-nodvard": _full_rule("nodvard"), "/etc/sudoers.d/nodvard_shield_nodvard": SHA_C},
        "legacy_sudoers": {"/etc/sudoers.d/lattice-nodvard": _full_rule("nodvard")},
    }
    run.update(over)
    return ix.setup_run({"setup_run": run})


def _entry(path: str, sha: str, mode: str, owner: str):
    from nodvard_deck_ext_shield import intrusion as ix

    return ix.FileEntry(path=path, sha256=sha, mode=mode, owner=owner, mtime=0.0, size=1, verify="-")


def _adopted(run, path, old, new) -> bool:
    from nodvard_deck_ext_shield import intrusion as ix

    change = ix.diff_files({path: old} if old else {}, {path: new} if new else {})
    assert len(change) == 1
    return ix.adopted_by_setup(change[0], new, old, run)


def test_setup_run_is_read_from_the_host_metadata():
    from nodvard_deck_ext_shield import intrusion as ix

    assert ix.setup_run(None) is None
    assert ix.setup_run({"setup_run": {"from": "kaputt", "to": "2026-10-16T08:00:00+00:00"}}) is None
    run = _setup_run()
    assert run.end - run.start == 40 and run.user == "nodvard" and "user_created" in run.actions
    # Ohne Zeitzone gilt UTC (wie `utcnow()` im Kern).
    naive = ix.setup_run({"setup_run": {"from": "2026-10-16T08:00:00", "to": "2026-10-16T08:00:40"}})
    assert naive.start == run.start and naive.actions == frozenset() and naive.files == {}


def test_own_setup_is_adopted_only_exactly_as_reported():
    run = _setup_run()
    old_pw, new_pw = _state(SHA_A, "644", "root"), _entry("/etc/passwd", SHA_B, "644", "root")
    assert _adopted(run, "/etc/passwd", old_pw, new_pw)
    assert _adopted(run, "/etc/shadow", _state(SHA_A, "640", "root"), _entry("/etc/shadow", SHA_B, "640", "root"))
    assert _adopted(run, "/home/nodvard/.ssh/authorized_keys", None, _entry("/home/nodvard/.ssh/authorized_keys", SHA_B, "600", "nodvard"))
    rule = _entry("/etc/sudoers.d/nodvard-nodvard", _full_rule("nodvard"), "440", "root")
    assert _adopted(run, rule.path, None, rule)
    assert _adopted(run, "/etc/sudoers.d/nodvard_shield_nodvard", None, _entry("/etc/sudoers.d/nodvard_shield_nodvard", SHA_C, "440", "root"))
    assert _adopted(run, "/etc/sudoers.d/lattice-nodvard", _state(_full_rule("nodvard"), "440", "root"), None)


def test_foreign_changes_are_never_adopted_even_right_after_the_setup():
    """Gegenproben: alles, was der Befehl nicht genau so gemeldet hat, meldet der Wächter weiter."""
    run = _setup_run()
    # Nur Rechte geändert (chmod 666 /etc/shadow), auch mit passender Aktion.
    assert not _adopted(run, "/etc/shadow", _state(SHA_A, "640", "root"), _entry("/etc/shadow", SHA_A, "666", "root"))
    # Inhalt wie gemeldet, aber zusätzlich andere Rechte.
    assert not _adopted(run, "/etc/shadow", _state(SHA_A, "640", "root"), _entry("/etc/shadow", SHA_B, "666", "root"))
    # Beliebiger Inhalt in /etc/passwd (nicht der gemeldete Stand danach), und ein anderer Stand davor.
    assert not _adopted(run, "/etc/passwd", _state(SHA_A, "644", "root"), _entry("/etc/passwd", SHA_C, "644", "root"))
    assert not _adopted(run, "/etc/passwd", _state(SHA_C, "644", "root"), _entry("/etc/passwd", SHA_B, "644", "root"))
    # Ein fremder Schlüssel (anderer Inhalt als gemeldet), egal welche Änderungszeit die Datei trägt.
    keys = "/home/nodvard/.ssh/authorized_keys"
    assert not _adopted(run, keys, None, _entry(keys, SHA_C, "600", "nodvard"))
    assert not _adopted(run, keys, None, _entry(keys, SHA_B, "644", "nodvard"))
    assert not _adopted(run, "/home/anna/.ssh/authorized_keys", None, _entry("/home/anna/.ssh/authorized_keys", SHA_B, "600", "anna"))
    # Neue fremde sudo-Regeln, auch mit Namen, die nach Nodvard Deck klingen.
    for path in ("/etc/sudoers.d/nodvard-evil", "/etc/sudoers.d/lattice-evil", "/etc/sudoers.d/nodvard_shield_evil", "/etc/sudoers.d/backdoor"):
        assert not _adopted(run, path, None, _entry(path, _full_rule("nodvard"), "440", "root")), path
    # Die eigene Regel mit anderem Inhalt oder anderen Rechten.
    own = "/etc/sudoers.d/nodvard-nodvard"
    assert not _adopted(run, own, None, _entry(own, _full_rule("evil"), "440", "root"))
    assert not _adopted(run, own, None, _entry(own, _full_rule("nodvard"), "644", "root"))
    # Die alte Regel nur gelöscht und nur, wenn sie genau die ersetzte war; angelegt wird sie nie still.
    legacy = "/etc/sudoers.d/lattice-nodvard"
    assert not _adopted(run, legacy, _state(SHA_C, "440", "root"), None)
    assert not _adopted(run, legacy, None, _entry(legacy, _full_rule("nodvard"), "440", "root"))


def test_a_full_rule_removed_by_the_setup_is_adopted_only_as_reported():
    from nodvard_deck.services import host_setup

    out = "Die volle sudo-Regel nodvard-nodvard wurde entfernt.\n"
    record = host_setup.setup_record(
        "nodvard", host_setup.setup_report(out, user="nodvard"), sudo=True, full_sudo=False, drop_full_rule=True,
    )
    run = _setup_run(**record)
    own, legacy = "/etc/sudoers.d/nodvard-nodvard", "/etc/sudoers.d/lattice-nodvard"
    assert _adopted(run, own, _state(_full_rule("nodvard"), "440", "root"), None)
    assert not _adopted(run, legacy, _state(_full_rule("nodvard"), "440", "root"), None), "nicht gemeldet"
    assert not _adopted(run, own, _state(SHA_C, "440", "root"), None), "anderer Inhalt"
    assert not _adopted(run, own, None, _entry(own, _full_rule("nodvard"), "440", "root")), "nie still angelegt"
    unannounced = _setup_run(**{**record, "actions": []})
    assert not _adopted(unannounced, own, _state(_full_rule("nodvard"), "440", "root"), None)


def test_a_key_line_repaired_for_dropbear_is_adopted_like_an_added_key():
    from nodvard_deck.services import host_setup

    keys = "/home/nodvard/.ssh/authorized_keys"
    mark = host_setup.STATE_MARK
    out = f"{host_setup.KEY_FIXED}\n{mark} before {SHA_A} 600 nodvard {keys}\n{mark} after {SHA_B} 600 nodvard {keys}\n"
    run = _setup_run(**host_setup.setup_record("nodvard", host_setup.setup_report(out, user="nodvard"), sudo=False))
    assert run.actions == frozenset({"key_fixed"})
    assert _adopted(run, keys, _state(SHA_A, "600", "nodvard"), _entry(keys, SHA_B, "600", "nodvard"))
    assert not _adopted(run, keys, _state(SHA_A, "600", "nodvard"), _entry(keys, SHA_C, "600", "nodvard"))
    assert not _adopted(run, keys, _state(SHA_C, "600", "nodvard"), _entry(keys, SHA_B, "600", "nodvard"))


def test_without_the_matching_action_nothing_is_adopted():
    run = _setup_run(actions=["groups_added"])
    assert not _adopted(run, "/etc/passwd", _state(SHA_A, "644", "root"), _entry("/etc/passwd", SHA_B, "644", "root"))
    assert not _adopted(
        run, "/home/nodvard/.ssh/authorized_keys", None, _entry("/home/nodvard/.ssh/authorized_keys", SHA_B, "600", "nodvard")
    )
    assert not _adopted(run, "/etc/sudoers.d/lattice-nodvard", _state(_full_rule("nodvard"), "440", "root"), None)
    # Ohne Stand vorher/nachher (Bericht fehlt, etwa ohne sha256sum auf dem Server) auch nicht.
    bare = _setup_run(files={})
    assert not _adopted(bare, "/etc/passwd", _state(SHA_A, "644", "root"), _entry("/etc/passwd", SHA_B, "644", "root"))


@pytest.mark.asyncio
async def test_own_setup_is_taken_over_quietly_but_other_changes_still_alert():
    """Nach „Mit Passwort einrichten“ übernimmt der Wächter genau das, was der Befehl gemeldet hat, still (im Verlauf,
    schon erledigt, keine Meldung). Eine fremde Datei, ein abweichender Stand und alles nach der ersten Prüfung melden
    weiter."""
    import time
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard
    from nodvard_deck_ext_shield.patching import schedule_zone
    from nodvard_sdk import Host

    t = float(int(time.time())) - 100  # der Lauf ist vorbei, die nächste Prüfung verbraucht ihn
    rule = _full_rule("nodvard")
    record = {
        "from": datetime.fromtimestamp(t, UTC).isoformat(), "to": datetime.fromtimestamp(t + 40, UTC).isoformat(),
        "user": "nodvard", "actions": ["user_created", "key_added", "legacy_rule_removed"],
        "files": {
            "/etc/passwd": {"before": _state(SHA_A, "644", "root"), "after": _state(SHA_B, "644", "root")},
            # gemeldet, aber danach noch einmal geändert: nicht mehr von der Einrichtung
            "/etc/shadow": {"before": _state(SHA_A, "640", "root"), "after": _state(SHA_B, "640", "root")},
            "/home/nodvard/.ssh/authorized_keys": {"before": _state(SHA_A, "600", "nodvard"), "after": _state(SHA_B, "600", "nodvard")},
        },
        "sudoers": {"/etc/sudoers.d/nodvard-nodvard": rule},
        "legacy_sudoers": {"/etc/sudoers.d/lattice-nodvard": rule},
    }
    before = "\n".join([
        f"{SHA_A} 644 root 1 10 - /etc/passwd",
        f"{SHA_A} 640 root 1 10 - /etc/shadow",
        f"{SHA_A} 600 nodvard 1 10 - /home/nodvard/.ssh/authorized_keys",
        f"{SHA_A} 644 root 1 10 - /etc/crontab",
        f"{rule} 440 root 1 10 - /etc/sudoers.d/lattice-nodvard",
    ])
    after = "\n".join([
        f"{SHA_B} 644 root {t + 5} 11 - /etc/passwd",
        f"{SHA_C} 640 root {t + 6} 11 - /etc/shadow",
        f"{SHA_B} 600 nodvard {t + 20} 11 - /home/nodvard/.ssh/authorized_keys",
        f"{SHA_B} 644 root {t + 10} 11 - /etc/crontab",  # im Zeitfenster, aber nicht von der Einrichtung
        f"{rule} 440 root {t + 30} 11 - /etc/sudoers.d/nodvard-nodvard",
        f"{rule} 440 root {t + 30} 11 - /etc/sudoers.d/nodvard-evil",
    ])
    later = after.replace(f"{SHA_B} 644 root {t + 5} 11 - /etc/passwd", f"{SHA_C} 644 root {t + 5} 11 - /etc/passwd")
    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(files=before), _output(files=after), _output(files=later)])
    ctx._host = Host(id="h1", name="pve2", display_name="pve2", address="10.0.0.2", credential_username="nodvard",
                     metadata={"setup_run": record})
    guard = Guard(ctx, Defender(ctx))

    # Erster Blick vor der Einrichtung: nur merken. Im Test läuft er erst danach, darum zurückdatiert.
    await guard.inspect(ctx._host)
    files = await load_files(ctx)
    files["checked_at"] = t - 100
    files.pop("setup_seen", None)
    await save_files(ctx, files)
    assert (await guard.inspect(ctx._host))["events"] == 2

    at = datetime.fromtimestamp(t, await schedule_zone(ctx)).strftime("%H:%M")
    events = await guard.list_events(include_acknowledged=True)
    quiet = next(e for e in events if e["detail"].get("by_setup"))
    loud = next(e for e in events if not e["detail"].get("by_setup"))
    assert quiet["severity"] == "info" and quiet["acknowledged"] is True
    assert quiet["title"].startswith(f"Nach der Einrichtung durch Nodvard Deck um {at} übernommen: ")
    assert {c["path"] for c in quiet["detail"]["changes"]} == {
        "/etc/passwd", "/home/nodvard/.ssh/authorized_keys", "/etc/sudoers.d/nodvard-nodvard", "/etc/sudoers.d/lattice-nodvard",
    }
    assert all(f"durch die Einrichtung von Nodvard Deck um {at}" in c["note"] for c in quiet["detail"]["changes"])
    assert {c["path"] for c in loud["detail"]["changes"]} == {"/etc/shadow", "/etc/crontab", "/etc/sudoers.d/nodvard-evil"}
    assert len(ctx.notes) == 1 and "/etc/passwd" not in ctx.notes[0].body and "/etc/crontab" in ctx.notes[0].body

    # Der Lauf ist verbraucht: Eine spätere Änderung an derselben Datei meldet der Wächter, auch wenn sie noch so aussähe.
    assert (await load_files(ctx))["setup_seen"] == record["to"]
    assert (await guard.inspect(ctx._host))["events"] == 1
    events = await guard.list_events(include_acknowledged=True)
    newest = max(events, key=lambda e: e["created_at"])
    assert not newest["detail"].get("by_setup") and {c["path"] for c in newest["detail"]["changes"]} == {"/etc/passwd"}

    o = await guard.overview()
    assert o["hosts"][0]["open_events"] == 2, "die übernommene Einrichtung zählt nicht als offen"
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("setup_repeated", [False, True])
async def test_partial_file_check_keeps_setup_evidence_only_for_unseen_files(shield_guard, setup_repeated):
    from datetime import UTC, datetime, timedelta

    Guard, Defender = shield_guard
    rule_path = "/etc/sudoers.d/lattice-nodvard"
    rule = _full_rule("nodvard")
    passwd = f"{SHA_A} 644 root 1 10 - /etc/passwd"
    limited = _output(files=passwd).replace("@@uid\n0\n", "@@uid\n1000\n")
    restored = _output(files=passwd.replace(SHA_A, SHA_B))
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [_output(files=f"{passwd}\n{rule} 440 root 1 10 - {rule_path}"), limited, limited, restored])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        end = datetime.now(UTC) - timedelta(seconds=1)
        files = await load_files(ctx)
        files["checked_at"] = (end - timedelta(minutes=2)).timestamp()
        await save_files(ctx, files)
        ctx._host.metadata["setup_run"] = {
            "from": (end - timedelta(minutes=1)).isoformat(), "to": end.isoformat(), "user": "nodvard",
            "actions": ["legacy_rule_removed", "user_created"], "legacy_sudoers": {rule_path: rule},
            "files": {"/etc/passwd": {"before": _state(SHA_A, "644", "root"), "after": _state(SHA_B, "644", "root")}},
        }
        assert await guard.inspect(ctx._host) == {"events": 0}
        if setup_repeated:
            from nodvard_deck.services import host_setup
            from nodvard_deck.services.hosts import record_setup_run

            run_end = datetime.now(UTC)
            host_row = SimpleNamespace(host_metadata=ctx._host.metadata)
            report = host_setup.setup_report("", user="nodvard")
            record = host_setup.setup_record("nodvard", report, sudo=True)
            record_setup_run(host_row, run_end, run_end, record=record)
            ctx._host.metadata.update(host_row.host_metadata)
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 2}
        [warning] = await guard.list_events()
        assert [change["path"] for change in warning["detail"]["changes"]] == ["/etc/passwd"]
        [adopted] = [event for event in await guard.list_events(include_acknowledged=True) if event["acknowledged"]]
        assert adopted["detail"]["by_setup"] is True
        assert [change["path"] for change in adopted["detail"]["changes"]] == [rule_path]
        assert rule_path not in (await load_files(ctx))["accepted"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_unchanged_setup_report_preserves_evidence_for_unreadable_file(shield_guard):
    from datetime import UTC, datetime, timedelta

    from nodvard_deck.services import host_setup
    from nodvard_deck.services.hosts import record_setup_run

    Guard, Defender = shield_guard
    path = "/etc/gshadow"
    passwd = f"{SHA_A} 644 root 1 10 - /etc/passwd"
    group = f" 640 root 1 10 - {path}"
    before = _output(files=f"{passwd}\n{SHA_A}{group}")
    limited = _output(files=passwd).replace("@@uid\n0\n", "@@uid\n1000\n")
    after = _output(files=f"{passwd}\n{SHA_B}{group}")
    engine, sm = await _engine()
    try:
        ctx = _Ctx(sm, [before, limited, limited, after])
        guard = Guard(ctx, Defender(ctx))
        assert await guard.inspect(ctx._host) == {"events": 0}
        mark = host_setup.STATE_MARK

        def setup(end, old, action=""):
            output = f"{action}\n{mark} before {old} 640 root {path}\n{mark} after {SHA_B} 640 root {path}"
            report = host_setup.setup_report(output, user="nodvard")
            record = host_setup.setup_record("nodvard", report, sudo=False)
            row = SimpleNamespace(host_metadata=ctx._host.metadata)
            record_setup_run(row, end, end, record=record)
            ctx._host.metadata.update(row.host_metadata)

        end = datetime.now(UTC) - timedelta(seconds=1)
        files = await load_files(ctx)
        files["checked_at"] = (end - timedelta(seconds=1)).timestamp()
        await save_files(ctx, files)
        setup(end, SHA_A, "Zur Gruppe sudo hinzugefügt.")
        assert await guard.inspect(ctx._host) == {"events": 0}
        setup(datetime.now(UTC), SHA_B)
        assert await guard.inspect(ctx._host) == {"events": 0}
        assert await guard.inspect(ctx._host) == {"events": 1}
        [event] = await guard.list_events(include_acknowledged=True)
        assert event["acknowledged"] and event["detail"]["by_setup"]
        assert (await load_files(ctx))["accepted"][path]["sha256"] == SHA_B
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_own_setup_is_not_adopted_when_a_check_ran_after_it():
    """Lag die vorige Prüfung schon nach dem Lauf, hätte sie seine Änderungen gesehen: Was jetzt neu ist, stammt nicht
    von ihm, auch wenn es zum gemeldeten Stand passt."""
    import time
    from datetime import UTC, datetime

    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.guard import Guard
    from nodvard_sdk import Host

    t = float(int(time.time())) - 600
    record = {
        "from": datetime.fromtimestamp(t, UTC).isoformat(), "to": datetime.fromtimestamp(t + 40, UTC).isoformat(),
        "user": "nodvard", "actions": ["user_created"],
        "files": {"/etc/passwd": {"before": _state(SHA_A, "644", "root"), "after": _state(SHA_B, "644", "root")}},
    }
    engine, sm = await _engine()
    ctx = _Ctx(sm, [_output(files=f"{SHA_A} 644 root 1 10 - /etc/passwd"), _output(files=f"{SHA_B} 644 root 2 11 - /etc/passwd")])
    ctx._host = Host(id="h1", name="pve2", display_name="pve2", address="10.0.0.2", credential_username="nodvard",
                     metadata={"setup_run": record})
    guard = Guard(ctx, Defender(ctx))
    await guard.inspect(ctx._host)  # erster Blick: nach dem Lauf, verbraucht ihn
    assert (await guard.inspect(ctx._host))["events"] == 1
    events = await guard.list_events(include_acknowledged=True)
    assert len(events) == 1 and not events[0]["detail"].get("by_setup")
    await engine.dispose()


async def load_files(ctx):
    from nodvard_deck_ext_shield.patching import load_baseline

    return await load_baseline(ctx, "h1", "files")


async def save_files(ctx, files):
    from nodvard_deck_ext_shield.patching import save_baseline

    await save_baseline(ctx, "h1", "files", files)


def test_the_core_record_is_what_the_guard_reads():
    """Der Kern schreibt `setup_run`, der Wächter liest ihn: dasselbe Format, dieselbe Prüfsumme der sudo-Regel."""
    from nodvard_deck.services import host_setup

    mark = host_setup.STATE_MARK
    out = "\n".join([
        "Benutzer nodvard angelegt.",
        "Die alte sudo-Regel lattice-nodvard wurde durch nodvard-nodvard ersetzt.",
        f"{mark} before {SHA_A} 644 root /etc/passwd",
        f"{mark} after {SHA_B} 644 root /etc/passwd",
    ])
    record = host_setup.setup_record("nodvard", host_setup.setup_report(out, user="nodvard"), sudo=True)
    run = _setup_run(**record)
    assert _adopted(run, "/etc/passwd", _state(SHA_A, "644", "root"), _entry("/etc/passwd", SHA_B, "644", "root"))
    rule = _entry("/etc/sudoers.d/nodvard-nodvard", _full_rule("nodvard"), "440", "root")
    assert _adopted(run, rule.path, None, rule)
    assert _adopted(run, "/etc/sudoers.d/lattice-nodvard", _state(_full_rule("nodvard"), "440", "root"), None)
