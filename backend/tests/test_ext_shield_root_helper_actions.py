"""Nodvard Shield: Quarantäne, Wiederherstellen, Löschen, Fail2ban und Installieren über das Hilfsskript `shield-root`
(ab Version 3, Quarantäne und Wiederherstellen in der Form ab Version 8).

Gleichlauf: Der bisherige Befehl und das Skript laufen in gleich vorbereiteten Ordnern. Ausgabe (nach `helper_text`),
Rückgabewert und der Zustand der Dateien danach müssen gleich sein. Das Skript meldet Sätze als `@@msg=<kennung>` (nur
ASCII), das Modul setzt denselben Satz ein wie bei seinem eigenen Befehl. Verschoben wird auf beiden Wegen nur, was ClamAV
selbst findet, zurückgelegt nur an den Ort, der dabei hinterlegt wurde (der Befehl des Moduls nimmt dafür die Funktionen
des Skripts; das Dashboard gilt nicht als vertrauenswürdig)."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "shield"
SCRIPT = EXT_DIR / "root-helper" / "shield-root.sh"
SH = shutil.which("sh") or "sh"

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None, reason="braucht eine echte POSIX-Shell")


@pytest.fixture(autouse=True)
def _ext_shield_on_path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


def _av():
    from nodvard_deck_ext_shield import antivirus

    return antivirus


def _helper(base: Path, *, path: str = "/usr/bin:/bin") -> Path:
    """Kopie des echten Skripts mit eigener Quarantäne unter `base/q` und dem angegebenen festen PATH."""
    text = SCRIPT.read_text(encoding="ascii")
    text = text.replace("PATH=/usr/sbin:/usr/bin:/sbin:/bin", f"PATH={path}")
    text = re.sub(r"(?m)^QDIR=.*$", f"QDIR={base / 'q'}", text)
    helper = base / "shield-root"
    helper.write_text(text)
    helper.chmod(0o755)
    return helper


# Attrappen für ClamAV: Eine Datei mit "eicar" im Inhalt ist ein Fund. `clamd`: "an" (antwortet auf --ping), "aus";
# `clamscan`: "ok" oder "fehler" (Rückgabewert 2). Jeder Aufruf landet in `aufrufe.log`.
_CLAMSCAN = """#!/bin/sh
echo "clamscan $*" >> {log}
[ {mode} = fehler ] && exit 2
for a; do f=$a; done
if grep -q eicar "$f" 2>/dev/null; then echo "$f: Eicar-Test-Signature FOUND"; exit 1; fi
echo "$f: OK"
"""
_CLAMDSCAN = """#!/bin/sh
echo "clamdscan $*" >> {log}
[ {clamd} = an ] || exit 2
[ "$1" = --ping ] && exit 0
for a; do f=$a; done
if [ {clamd_finds} = ja ] && grep -q eicar "$f" 2>/dev/null; then echo "$f: Eicar-Test-Signature FOUND"; exit 1; fi
echo "$f: OK"
"""


def _scanner(base: Path, *, clamscan: str = "ok", clamd: str = "aus", clamd_finds: str = "ja") -> str:
    """Ordner mit den Attrappen (neben `base`, damit `_state` sie nicht sieht) und der PATH für das Skript dazu."""
    tools = base.parent / f"{base.name}-werkzeug"
    tools.mkdir(parents=True, exist_ok=True)
    log = tools / "aufrufe.log"
    for name, body in (("clamscan", _CLAMSCAN), ("clamdscan", _CLAMDSCAN)):
        (tools / name).write_text(body.format(log=log, mode=clamscan, clamd=clamd, clamd_finds=clamd_finds))
        (tools / name).chmod(0o755)
    return f"{tools}:/usr/bin:/bin"


def _calls(base: Path) -> list[str]:
    log = base.parent / f"{base.name}-werkzeug" / "aufrufe.log"
    return log.read_text().splitlines() if log.exists() else []


def _run_old(command: str, *, env_path: str = "/usr/bin:/bin", lc_all: str = "C") -> tuple[int, str]:
    done = subprocess.run([SH, "-c", command], capture_output=True, text=True, timeout=60, check=False, env={"PATH": env_path, "LC_ALL": lc_all})
    return done.returncode, _av().helper_text(done.stdout)


def _run_new(helper: Path, *args: str, lc_all: str = "C") -> tuple[int, str]:
    done = subprocess.run([SH, str(helper), *args], capture_output=True, text=True, timeout=60, check=False, env={"LC_ALL": lc_all})
    return done.returncode, _av().helper_text(done.stdout)


def _state(base: Path) -> dict[str, str]:
    """Was unter `base` liegt (ohne das Skript): Art, Rechte und Inhalt, mit Pfaden relativ zu `base`."""
    out = {}
    for path in sorted(base.rglob("*")):
        rel = str(path.relative_to(base))
        if rel == "shield-root":
            continue
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            out[rel] = "link->" + os.readlink(path).replace(str(base), "BASE")
        elif stat.S_ISDIR(info.st_mode):
            out[rel] = f"dir {stat.S_IMODE(info.st_mode):o}"
        elif stat.S_ISFIFO(info.st_mode):
            out[rel] = "fifo"
        else:
            # Ohne root ist eine Datei mit Rechten 000 nicht lesbar; verglichen wird dann nur, dass sie es nicht ist.
            raw = path.read_bytes() if os.access(path, os.R_OK) else b"<nicht lesbar>"
            data = raw.replace(str(base).encode(), b"BASE")
            out[rel] = f"file {stat.S_IMODE(info.st_mode):o} {info.st_nlink} {data!r}"
    return out


def _scene(base: Path, kind: str) -> str:
    """Legt eine Ausgangslage unter `base` an und gibt den Pfad der gefundenen Datei zurück."""
    work = base / "work"
    work.mkdir(parents=True)
    victim = work / "evil.sh"
    if kind == "normal":
        victim.write_text("x5o!p%@ap[4\\pzx54(p^)7cc)7}$eicar")
        victim.chmod(0o750)
    elif kind == "symlink":
        (base / "ziel").write_text("geheim")
        victim.symlink_to(base / "ziel")
    elif kind == "path_link":
        real = base / "echt"
        real.mkdir()
        (real / "evil.sh").write_text("x")
        work.rmdir()
        work.symlink_to(real, target_is_directory=True)
    elif kind == "hardlink":
        victim.write_text("x")
        os.link(victim, base / "zweiter-name")
    elif kind == "gone":
        pass
    return str(victim)


@pytest.mark.parametrize("kind", ["normal", "symlink", "path_link", "hardlink", "gone"])
def test_quarantine_behaves_like_the_old_command(tmp_path, monkeypatch, kind):
    av = _av()
    old_base, new_base = tmp_path / "alt", tmp_path / "neu"
    old_victim, new_victim = _scene(old_base, kind), _scene(new_base, kind)
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(old_base / "q"))
    old = _run_old(av.quarantine_command(old_victim, "f1_evil.sh"), env_path=_scanner(old_base))
    new = _run_new(_helper(new_base, path=_scanner(new_base)), *av.quarantine_args(new_victim, "f1_evil.sh"))
    assert new == old
    assert _state(new_base) == _state(old_base)
    if kind == "normal":
        state = _state(new_base)
        assert old == (0, "@@mode=0750\n") and state["q/f1_evil.sh"].startswith("file 0 1 ")
        assert state["q"] == state["q/.herkunft"] == state["q/.pruefen"] == "dir 700"
        assert state["q/.herkunft/f1_evil.sh"] == "file 600 1 b'0750\\nBASE/work/evil.sh\\n'"


@pytest.mark.parametrize(("error", "marker", "message"), [
    ("mv: No space left on device", "quarantine_no_space", "kein Platz mehr"),
    ("mv: Disk quota exceeded", "quarantine_no_space", "Speicherlimit ist erreicht"),
    ("mv: Read-only file system", "quarantine_move_failed", "ließ sich nicht"),
])
def test_failed_move_keeps_the_finding_and_reports_the_reason(tmp_path, error, marker, message):
    av = _av()
    victim = Path(_scene(tmp_path, "normal"))
    path = _scanner(tmp_path)
    tools = Path(path.split(":", 1)[0])
    (tools / "mv").write_text(f"#!/bin/sh\nprintf '%s\\n' '{error}' >&2\nexit 1\n")
    (tools / "mv").chmod(0o755)

    code, output = _run_new(_helper(tmp_path, path=path), "quarantine", str(victim), "f1_evil.sh")

    assert code == 1 and output == av.HELPER_MESSAGES[marker] + "\n"
    assert message in output and "nicht mehr vorhanden" not in output
    assert victim.read_text() == "x5o!p%@ap[4\\pzx54(p^)7cc)7}$eicar"
    assert list((tmp_path / "q" / ".pruefen").iterdir()) == []


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize(("error", "marker"), [
    ("No space left on device", "quarantine_no_space"),
    ("Disk quota exceeded", "quarantine_no_space"),
    ("Read-only file system", "quarantine_move_failed"),
])
def test_failed_move_reports_the_reason_in_a_german_session(tmp_path, monkeypatch, route, error, marker):
    av = _av()
    victim = Path(_scene(tmp_path, "normal"))
    path = _scanner(tmp_path)
    tools = Path(path.split(":", 1)[0])
    (tools / "mv").write_text(
        f'#!/bin/sh\nif [ "$LC_ALL" = C ]; then echo "mv: {error}" >&2; '
        'else echo "mv: Fehler beim Verschieben" >&2; fi\nexit 1\n'
    )
    (tools / "mv").chmod(0o755)
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))

    if route == "direct":
        result = _run_old(av.quarantine_command(str(victim), "f1_evil.sh"), env_path=path, lc_all="de_DE.UTF-8")
    else:
        result = _run_new(_helper(tmp_path, path=path), "quarantine", str(victim), "f1_evil.sh", lc_all="de_DE.UTF-8")

    assert result == (1, av.HELPER_MESSAGES[marker] + "\n")
    assert victim.read_text() == "x5o!p%@ap[4\\pzx54(p^)7cc)7}$eicar"
    assert list((tmp_path / "q" / ".pruefen").iterdir()) == []
    assert not (tmp_path / "q" / "f1_evil.sh").exists()
    assert not (tmp_path / "q" / ".herkunft" / "f1_evil.sh").exists()


def test_failed_move_of_a_disappeared_source_still_reports_gone(tmp_path):
    av = _av()
    victim = Path(_scene(tmp_path, "normal"))
    path = _scanner(tmp_path)
    tools = Path(path.split(":", 1)[0])
    (tools / "mv").write_text('#!/bin/sh\nrm -f "$3"\necho "mv: No space left on device" >&2\nexit 1\n')
    (tools / "mv").chmod(0o755)

    code, output = _run_new(_helper(tmp_path, path=path), "quarantine", str(victim), "f1_evil.sh")

    assert (code, output) == (3, av.HELPER_MESSAGES["gone"] + "\n")


def _quarantined(base: Path, monkeypatch, *, mode: str = "640", origin: bool = True) -> str:
    """Eine Datei, die schon in der Quarantäne liegt (wie nach `quarantine`), mit Rechten und Ursprung in der Ablage."""
    (base / "q" / ".herkunft").mkdir(parents=True)
    (base / "q").chmod(0o700)
    (base / "q" / ".herkunft").chmod(0o700)
    (base / "work").mkdir()
    target = base / "q" / "f1_evil.sh"
    target.write_text("inhalt")
    target.chmod(0)
    original = str(base / "work" / "evil.sh")
    if origin:
        (base / "q" / ".herkunft" / "f1_evil.sh").write_text(f"{mode}\n{original}\n")
    return original


@pytest.mark.parametrize(("kind", "expected"), [
    ("quarantined", "@@state=quarantined\n@@mode=0640\n"),
    ("no_origin", "@@state=quarantined\n"),
    ("checking", "@@state=checking\n"),
    ("absent", "@@state=absent\n"),
    ("no_quarantine_yet", "@@state=absent\n"),
    ("link", "@@state=absent\n"),
    ("origin_link", "@@state=quarantined\n"),
    ("origin_fifo", "@@state=quarantined\n"),
])
def test_quarantine_state_behaves_like_the_old_command_and_changes_nothing(tmp_path, monkeypatch, kind, expected):
    av = _av()
    results = []
    for side in ("alt", "neu"):
        base = tmp_path / side
        if kind != "no_quarantine_yet":
            _quarantined(base, monkeypatch, origin=kind != "no_origin")
        if kind in ("checking", "absent", "link"):
            (base / "q" / "f1_evil.sh").unlink()
        if kind == "checking":
            (base / "q" / ".pruefen").mkdir(mode=0o700)
            (base / "q" / ".pruefen" / "f1_evil.sh").write_text("inhalt")
        if kind == "link":
            (base / "fremd").write_text("geheim")
            (base / "q" / "f1_evil.sh").symlink_to(base / "fremd")
        if kind in ("origin_link", "origin_fifo"):
            (base / "q" / ".herkunft" / "f1_evil.sh").unlink()
            if kind == "origin_link":
                (base / "fremd").write_text("644\nfremde Datei\n")
                (base / "q" / ".herkunft" / "f1_evil.sh").symlink_to(base / "fremd")
            else:
                os.mkfifo(base / "q" / ".herkunft" / "f1_evil.sh")
        before = _state(base) if base.exists() else {}
        monkeypatch.setattr(av, "QUARANTINE_DIR", str(base / "q"))
        if side == "alt":
            result = _run_old(av.quarantine_state_command("f1_evil.sh"))
        else:
            base.mkdir(exist_ok=True)
            result = _run_new(_helper(base), *av.quarantine_state_args("f1_evil.sh"))
        assert {k: v for k, v in _state(base).items() if k != "shield-root"} == before
        results.append(result)
    assert results[0] == results[1] == (0, expected)


@pytest.mark.parametrize("name", ["", ".herkunft", "../x", "a/b", "f1 evil"])
def test_quarantine_state_refuses_odd_names(tmp_path, name):
    av = _av()
    with pytest.raises(ValueError):
        av.quarantine_state_args(name)
    code, _out = _run_new(_helper(tmp_path), "quarantine-state", name)
    assert code != 0


@pytest.mark.parametrize("kind", ["roundtrip", "occupied", "folder_missing", "folder_link", "not_in_quarantine"])
def test_restore_behaves_like_the_old_command(tmp_path, monkeypatch, kind):
    av = _av()
    results = []
    for side in ("alt", "neu"):
        base = tmp_path / side
        original = _quarantined(base, monkeypatch)
        if kind == "occupied":
            Path(original).write_text("neu angelegt")
        elif kind == "folder_missing":
            shutil.rmtree(base / "work")
        elif kind == "folder_link":
            shutil.rmtree(base / "work")
            (base / "anderswo").mkdir()
            (base / "work").symlink_to(base / "anderswo", target_is_directory=True)
        elif kind == "not_in_quarantine":
            (base / "q" / "f1_evil.sh").unlink()
        qpath = str(base / "q" / "f1_evil.sh")
        monkeypatch.setattr(av, "QUARANTINE_DIR", str(base / "q"))
        if side == "alt":
            code, out = _run_old(av.restore_command(qpath))
        else:
            code, out = _run_new(_helper(base), *av.restore_args(qpath))
        results.append(((code, out.replace(str(base), "BASE")), _state(base)))
    assert results[1] == results[0]
    if kind == "roundtrip":
        (code, out), state = results[0]
        assert (code, out) == (0, "@@restored_to=BASE/work/evil.sh\nok\n")
        assert state["work/evil.sh"] == "file 640 1 b'inhalt'"


def test_delete_behaves_like_the_old_command(tmp_path, monkeypatch):
    av = _av()
    results = []
    for side in ("alt", "neu"):
        base = tmp_path / side
        _quarantined(base, monkeypatch)
        monkeypatch.setattr(av, "QUARANTINE_DIR", str(base / "q"))
        qpath = str(base / "q" / "f1_evil.sh")
        result = _run_old(av.delete_command(qpath)) if side == "alt" else _run_new(_helper(base), *av.delete_args(qpath))
        results.append((result, _state(base)))
    assert results[1] == results[0] and results[0][0] == (0, "ok\n")


def _stubs(base: Path, scripts: dict[str, str]) -> Path:
    bin_dir = base / "bin"
    bin_dir.mkdir(parents=True)
    if scripts.keys() & {"clamscan", "lynis"}:
        (bin_dir / "grep").symlink_to(shutil.which("grep"))
    for name, body in scripts.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body)
        (bin_dir / name).chmod(0o755)
    return bin_dir


@pytest.mark.parametrize("code", [1, 73])
def test_delete_reports_rm_failure(tmp_path, monkeypatch, code):
    av = _av()
    _quarantined(tmp_path, monkeypatch)
    qpath = tmp_path / "q" / "f1_evil.sh"
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(qpath.parent))
    bin_dir = _stubs(tmp_path, {"rm": f"exit {code}\n"})
    helper = _helper(tmp_path, path=f"{bin_dir}:/usr/bin:/bin")

    assert _run_new(helper, *av.delete_args(str(qpath))) == (code, "")
    assert qpath.exists()
    assert (qpath.parent / ".herkunft" / qpath.name).exists()


@pytest.mark.parametrize(("ip", "unban"), [("203.0.113.9", False), ("2001:db8::1", True)])
def test_ban_behaves_like_the_old_command(tmp_path, ip, unban):
    from nodvard_deck_ext_shield import intrusion as ix

    bin_dir = _stubs(tmp_path, {"fail2ban-client": 'echo "fail2ban-client $*"\n'})
    old = _run_old(ix.ban_command(ip, "sshd", unban=unban), env_path=f"{bin_dir}:/usr/bin:/bin")
    new = _run_new(_helper(tmp_path, path=f"{bin_dir}:/usr/bin:/bin"), *ix.ban_args(ip, "sshd", unban=unban))
    assert new == old == (0, f"fail2ban-client set sshd {'unbanip' if unban else 'banip'} {ip}\n")


@pytest.mark.parametrize(
    ("package", "tools"),
    [
        ("clamav", {"apt-get": 'echo "apt-get $* $DEBIAN_FRONTEND"\n', "clamscan": "echo 'ClamAV 1.4.3'\n"}),
        ("clamav", {"dnf": 'echo "dnf $*"\n', "clamscan": "echo 'ClamAV 1.4.3'\n"}),
        ("clamav", {"apk": 'echo "apk $*"\n', "clamscan": "echo 'ClamAV 1.4.3'\n"}),
        ("lynis", {"apt-get": 'echo "apt-get $* $DEBIAN_FRONTEND"\n', "lynis": "echo 3.1.4\n"}),
        ("lynis", {"dnf": 'echo "dnf $*"\n', "lynis": "echo 3.1.4\n"}),
        ("lynis", {"apk": 'echo "apk $*"\n', "lynis": "echo 3.1.4\n"}),
        ("lynis", {}),
        ("signatures", {"systemctl": '[ "$1" = cat ] && exit 1\necho "systemctl $*"\n', "freshclam": "echo freshclam; exit 3\n"}),
        ("unattended", {}),
    ],
    ids=[
        "clamav-apt", "clamav-dnf", "clamav-apk", "lynis-apt", "lynis-dnf", "lynis-apk", "ohne-paketmanager",
        "signaturen", "unattended-ohne-apt",
    ],
)
def test_install_behaves_like_the_old_command(tmp_path, package, tools):
    """Nur Attrappen im PATH, damit nichts wirklich installiert oder unter /etc geschrieben wird."""
    av = _av()
    bin_dir = _stubs(tmp_path, tools)
    old = _run_old(av.INSTALL_COMMANDS[package], env_path=str(bin_dir))
    new = _run_new(_helper(tmp_path, path=str(bin_dir)), "install", package)
    assert new == old


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize(("package", "manager", "program"), [
    ("clamav", "apk", "clamscan"),
    ("lynis", "apt-get", "lynis"),
])
def test_install_requires_a_working_program(tmp_path, route, package, manager, program):
    av = _av()
    tools = {manager: "exit 0\n", program: "echo kaputt; exit 1\n"}
    bin_dir = _stubs(tmp_path, tools)
    result = (_run_old(av.INSTALL_COMMANDS[package], env_path=str(bin_dir)) if route == "direct"
              else _run_new(_helper(tmp_path, path=str(bin_dir)), "install", package))
    assert result[0] == 1
    assert "nicht aufrufbar installiert" in result[1]


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize(("package", "program", "version", "installed"), [
    ("clamav", "clamscan", "", False),
    ("clamav", "clamscan", "nur eine Warnung", False),
    ("clamav", "clamscan", "ClamAV .", False),
    ("clamav", "clamscan", "  ClamAV 1.4.3  ", True),
    ("clamav", "clamscan", "ClamAV 1.4.3/27410/Wed Sep 24 08:23:12 2026", True),
    ("lynis", "lynis", "", False),
    ("lynis", "lynis", "  none  ", False),
    ("lynis", "lynis", "nur eine Warnung", False),
    ("lynis", "lynis", "  3.1.4  ", True),
])
def test_install_and_status_agree_on_version_output(tmp_path, route, package, program, version, installed):
    av = _av()
    bin_dir = _stubs(tmp_path, {"apk": "exit 0\n", program: f"printf '%s\\n' {shlex.quote(version)}\n"})
    code, output = (_run_old(av.INSTALL_COMMANDS[package], env_path=str(bin_dir)) if route == "direct"
                    else _run_new(_helper(tmp_path, path=str(bin_dir)), "install", package))
    _, status_output = _run_old(av.STATUS_COMMAND, env_path=str(bin_dir))
    status = av.parse_status(status_output)
    assert (code, getattr(status, f"{package}_installed")) == (0 if installed else 1, installed)
    expected_text = version.strip() if installed else "nicht aufrufbar installiert"
    assert expected_text in output


@pytest.mark.parametrize("route", ["direct", "helper"])
def test_package_manager_failure_is_not_hidden(tmp_path, route):
    av = _av()
    bin_dir = _stubs(tmp_path, {
        "apk": '[ "$1" = add ] || exit 0\necho Paketfehler\nexit 1\n', "clamscan": "echo darf-nicht-laufen; exit 0\n",
    })
    result = (_run_old(av.INSTALL_COMMANDS["clamav"], env_path=str(bin_dir)) if route == "direct"
              else _run_new(_helper(tmp_path, path=str(bin_dir)), "install", "clamav"))
    assert result == (1, "Paketfehler\n")


@pytest.mark.parametrize("route", ["direct", "helper"])
def test_signatures_without_systemd_fail_clearly(tmp_path, route):
    av = _av()
    bin_dir = _stubs(tmp_path, {"freshclam": "exit 0\n"})
    result = (_run_old(av.INSTALL_COMMANDS["signatures"], env_path=str(bin_dir)) if route == "direct"
              else _run_new(_helper(tmp_path, path=str(bin_dir)), "install", "signatures"))
    assert result[0] == 2
    assert "systemd ist nicht aktiv" in result[1] and "OpenRC wird noch nicht unterstützt" in result[1]


@pytest.mark.parametrize("route", ["direct", "helper"])
def test_signatures_on_degraded_systemd_run_freshclam(tmp_path, route):
    av = _av()
    bin_dir = _stubs(tmp_path, {
        "systemctl": '''case "$1" in
    is-system-running) echo degraded; exit 1;;
    cat) exit 1;;
    show|stop|is-active) exit 0;;
    enable) echo "systemctl $*";;
    *) exit 99;;
esac
''',
        "freshclam": "echo freshclam\n",
    })
    result = (_run_old(av.INSTALL_COMMANDS["signatures"], env_path=str(bin_dir)) if route == "direct"
              else _run_new(_helper(tmp_path, path=str(bin_dir)), "install", "signatures"))
    assert result == (0, "systemctl enable clamav-freshclam\nfreshclam\nsystemctl enable --now clamav-freshclam\n")


@pytest.mark.parametrize(("program", "version", "field"), [
    ("clamscan", "ClamAV 1.4.3", "clamav"), ("lynis", "3.1.4", "lynis"),
])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_status_uses_only_successful_version_output(tmp_path, program, version, field, exit_code):
    av = _av()
    bin_dir = _stubs(tmp_path, {program: f"echo '{version}'; exit {exit_code}\n"})
    code, output = _run_old(av.STATUS_COMMAND, env_path=str(bin_dir))
    status = av.parse_status(output)
    assert code == 0
    assert getattr(status, f"{field}_installed") is (exit_code == 0)
    assert getattr(status, f"{field}_version") == (version.removeprefix("ClamAV ") if exit_code == 0 else None)


@pytest.mark.parametrize(("service_code", "active"), [(0, True), (3, False), (1, None), (127, None)])
def test_status_uses_openrc_even_with_systemctl_on_path(tmp_path, service_code, active):
    av = _av()
    bin_dir = _stubs(tmp_path, {
        "systemctl": "exit 1\n",
        "rc-service": f'[ "$*" = "freshclam status" ] || exit 99\nexit {service_code}\n',
    })
    (tmp_path / "openrc").mkdir()
    command = av.STATUS_COMMAND.replace("/run/openrc", shlex.quote(str(tmp_path / "openrc")))
    command = command.replace("/run/systemd/system", shlex.quote(str(tmp_path / "no-systemd")))
    code, output = _run_old(command, env_path=str(bin_dir))
    status = av.parse_status(output)
    assert code == 0 and status.init_system == "openrc"
    assert status.freshclam_active is active


@pytest.mark.parametrize("python_exit", [0, 1], ids=["empty", "failed"])
@pytest.mark.parametrize("operation", ["status", "clamav", "lynis", "signatures"])
def test_hand_script_aborts_before_docker_if_command_generation_fails(tmp_path, python_exit, operation):
    bin_dir = _stubs(tmp_path, {
        "python": f'[ "$1" = -c ] || exit 99\n[ "$3" = {operation} ] && exit {python_exit}\necho "echo status"\n',
        "docker": "echo 'Docker wurde aufgerufen'\n",
    })
    script = EXT_DIR.parents[1] / "tests" / "hand" / "shield-installation-nachstellen.sh"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    result = subprocess.run([SH, str(script)], env=env, capture_output=True, text=True, check=False, timeout=5)
    assert result.returncode != 0
    assert f"Befehl für {operation} konnte nicht erzeugt werden." in result.stderr
    assert "Docker wurde aufgerufen" not in result.stdout


@pytest.mark.parametrize((
    "clamav", "lynis", "signatures", "before_clamav", "after_clamav", "after_lynis", "diagnosis", "missing_version", "expected",
), [
    (0, 0, 2, "none", "ClamAV 1.4.3", "3.1.4", "expected", None, 0),
    (0, 0, 2, "none", "ClamAV 1.4.3", "3.1.4", "expected", "ClamAV", 1),
    (0, 0, 2, "none", "ClamAV 1.4.3", "3.1.4", "expected", "Lynis", 1),
    (0, 0, 2, "none", "ClamAV 1.4.3", "3.1.4", "", None, 1),
    (0, 0, 2, "none", "ClamAV 1.4.3", "3.1.4", "anderer Fehler", None, 1),
    (1, 0, 2, "none", "ClamAV 1.4.3", "3.1.4", "expected", None, 1),
    (0, 1, 2, "none", "ClamAV 1.4.3", "3.1.4", "expected", None, 1),
    (0, 0, 0, "none", "ClamAV 1.4.3", "3.1.4", "expected", None, 1),
    (0, 0, 2, "ClamAV 1.4.3", "ClamAV 1.4.3", "3.1.4", "expected", None, 1),
    (0, 0, 2, "none", "none", "3.1.4", "expected", None, 1),
    (0, 0, 2, "none", "ClamAV 1.4.3", "none", "expected", None, 1),
])
def test_hand_script_checks_step_codes_and_status(
    tmp_path, clamav, lynis, signatures, before_clamav, after_clamav, after_lynis, diagnosis, missing_version, expected,
):
    signature_diagnosis = _av().FRESHCLAM_NO_INIT if diagnosis == "expected" else diagnosis
    clamav_proof = "" if missing_version == "ClamAV" else "ClamAV 1.4.3"
    lynis_proof = "" if missing_version == "Lynis" else "3.1.4"
    package_log = """awk 'BEGIN { for (i=0; i<20000; i++) print "Paket wird eingerichtet" }'; """ if expected == 0 else ""
    state = shlex.quote(str(tmp_path))
    bin_dir = _stubs(tmp_path, {
        "python": f'exec {shlex.quote(sys.executable)} "$@"\n',
        "docker": f'''case "$1:$5" in
    exec:*"echo @@clam;"*)
        if [ -f {state}/"$2-installiert" ]; then
            clamav={shlex.quote(after_clamav)}
            lynis={shlex.quote(after_lynis)}
        else
            clamav={shlex.quote(before_clamav)}
            lynis=none
        fi
        printf '@@clam\\n%s\\n@@init\\nnone\\n@@fresh\\n@@lynis\\n%s\\n@@end\\n' "$clamav" "$lynis"
        ;;
    exec:*"clamscan --version"*) {package_log}printf '%s' {shlex.quote(clamav_proof)}; exit {clamav};;
    exec:*"lynis --version"*) case "$2" in *alpine*) exit 1;; esac; {package_log}printf '%s' {shlex.quote(lynis_proof)}; exit {lynis};;
    exec:*"freshclam --quiet"*) touch {state}/"$2-installiert"; printf '%s' {shlex.quote(signature_diagnosis)} >&2; exit {signatures};;
    run:*) echo Container-Start;;
    rm:*) echo Container-Entfernung >&2;;
    *) exit 99;;
esac
''',
    })
    script = EXT_DIR.parents[1] / "tests" / "hand" / "shield-installation-nachstellen.sh"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    result = subprocess.run([SH, str(script)], env=env, capture_output=True, text=True, check=False, timeout=120)
    assert result.stdout.count("Container-Start") == 3
    assert result.stdout.count("@@end") == 6
    assert result.stderr.count("Container-Entfernung") == 3
    assert result.returncode == expected
    if missing_version:
        # Alpine hat kein Lynis-Paket: Dort endet die Installation mit 1 und es gibt keinen Nachweis.
        assert result.stderr.count(f"Versionsnachweis für {missing_version} fehlt.") == (2 if missing_version == "Lynis" else 3)
    if diagnosis != "expected":
        assert result.stderr.count("Begründung für den Abbruch ohne systemd fehlt") == 3


_FRESHCLAM_SYSTEMCTL = '''case "$1" in
    show) exit 0;;
    cat) [ "{unit_present}" = yes ];;
    is-active)
        shift
        quiet=no
        if [ "$1" = --quiet ]; then quiet=yes; shift; fi
        rc=3
        for unit do
            active=inactive
            read -r active enabled < "{state}/$unit" 2>/dev/null || true
            [ "$quiet" = yes ] || printf '%s\\n' "$active"
            [ "$active" != active ] || rc=0
        done
        exit "$rc"
        ;;
    is-enabled)
        read -r active enabled < "{state}/clamav-freshclam"
        [ "$2" = --quiet ] || printf '%s\\n' "$enabled"
        [ "$enabled" = enabled ]
        ;;
    disable)
        shift
        [ "$1" = --now ] || exit 2
        shift
        for unit do printf 'inactive disabled\n' > "{state}/$unit"; done
        ;;
    reset-failed)
        shift
        for unit do
            [ "$unit" = clamav-freshclam.service ] && unit=clamav-freshclam
            read -r active enabled < "{state}/$unit" || continue
            [ "$active" != failed ] || printf 'inactive %s\n' "$enabled" > "{state}/$unit"
        done
        exit 0
        ;;
    stop)
        shift
        for unit do
            [ "$unit" = clamav-freshclam ] && unit=clamav-freshclam
            read -r active enabled < "{state}/$unit" 2>/dev/null || continue
            printf 'inactive %s\n' "$enabled" > "{state}/$unit"
        done
        ;;
    enable)
        shift
        start=no
        if [ "$1" = --now ]; then start=yes; shift; fi
        for unit do
            if [ "$start" = no ]; then
                read -r active enabled < "{state}/$unit"
                printf '%s enabled\n' "$active" > "{state}/$unit"
                continue
            fi
            if [ "$unit" = clamav-freshclam ]; then
                read -r once_active once_enabled < "{state}/clamav-freshclam-once.service" 2>/dev/null || true
                if [ "$once_active" = active ]; then
                    printf 'failed enabled\n' > "{state}/clamav-freshclam"
                    exit 23
                fi
                if [ "{start_code}" != 0 ]; then
                    printf 'failed enabled\n' > "{state}/clamav-freshclam"
                    exit {start_code}
                fi
                printf '{started_state} enabled\n' > "{state}/clamav-freshclam"
            else
                printf 'active enabled\n' > "{state}/$unit"
            fi
        done
        ;;
    *) exit 2;;
esac
'''


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize(("package", "unit_present", "command_code"), [
    ("clamav", "yes", 0),
    ("signatures", "yes", 0),
    ("signatures", "yes", 3),
    ("clamav", "no", 0),
    ("signatures", "no", 0),
    ("clamav", "yes", 17),
])
def test_install_disables_freshclam_once(tmp_path, route, package, unit_present, command_code):
    av = _av()
    state = tmp_path / "units"
    state.mkdir()
    units = ["clamav-freshclam-once.timer", "clamav-freshclam-once.service"]
    for unit in [*(units if unit_present == "yes" else []), "clamav-freshclam"]:
        (state / unit).write_text("active enabled\n")
    bin_dir = _stubs(tmp_path, {
        "apt-get": f'[ "$1" = update ] && exit 0\nexit {command_code}\n',
        "clamscan": "echo 'ClamAV 1.4.3'\n",
        "freshclam": f'exit {command_code}\n',
        "systemctl": _FRESHCLAM_SYSTEMCTL.format(state=state, unit_present=unit_present, start_code=0, started_state="active"),
    })

    if route == "direct":
        code, _ = _run_old(av.INSTALL_COMMANDS[package], env_path=str(bin_dir))
    else:
        code, _ = _run_new(_helper(tmp_path, path=str(bin_dir)), "install", package)

    assert code == command_code
    cleaned = unit_present == "yes" and (package == "signatures" or command_code == 0)
    for unit in units:
        if unit_present == "yes":
            assert (state / unit).read_text() == ("inactive disabled\n" if cleaned else "active enabled\n")
        else:
            assert not (state / unit).exists()
    assert (state / "clamav-freshclam").read_text() == "active enabled\n"


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize("unit_present", ["yes", "no"])
@pytest.mark.parametrize("service_state", ["inactive disabled", "active disabled"])
@pytest.mark.parametrize("command_code", [0, 3])
def test_signatures_enables_disabled_freshclam(tmp_path, route, unit_present, service_state, command_code):
    av = _av()
    state = tmp_path / "units"
    state.mkdir()
    units = ["clamav-freshclam-once.timer", "clamav-freshclam-once.service"]
    if unit_present == "yes":
        for unit in units:
            (state / unit).write_text("active enabled\n")
    (state / "clamav-freshclam").write_text(service_state + "\n")
    bin_dir = _stubs(tmp_path, {
        "freshclam": f'''if [ "{unit_present}" = yes ]; then
    read -r active enabled < "{state}/clamav-freshclam-once.service"
    [ "$active" != active ] || exit 23
fi
exit {command_code}
''',
        "systemctl": _FRESHCLAM_SYSTEMCTL.format(
            state=state, unit_present=unit_present, start_code=0, started_state="active",
        ),
    })

    if route == "direct":
        code, out = _run_old(av.INSTALL_COMMANDS["signatures"], env_path=str(bin_dir))
    else:
        code, out = _run_new(_helper(tmp_path, path=str(bin_dir)), "install", "signatures")

    assert code == command_code
    assert "Automatische Signaturupdates konnten nicht aktiviert werden" not in out
    assert (state / "clamav-freshclam").read_text() == "active enabled\n"
    for unit in units:
        if unit_present == "yes":
            assert (state / unit).read_text() == "inactive disabled\n"
        else:
            assert not (state / unit).exists()


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize("command_code", [0, 3])
@pytest.mark.parametrize(("start_code", "started_state"), [(1, "failed"), (0, "inactive")])
def test_signatures_keeps_timer_on_freshclam_start_failure(tmp_path, route, command_code, start_code, started_state):
    av = _av()
    state = tmp_path / "units"
    state.mkdir()
    units = ["clamav-freshclam-once.timer", "clamav-freshclam-once.service"]
    for unit in [*units, "clamav-freshclam"]:
        (state / unit).write_text("active enabled\n")
    bin_dir = _stubs(tmp_path, {
        "freshclam": f"exit {command_code}\n",
        "systemctl": _FRESHCLAM_SYSTEMCTL.format(
            state=state, unit_present="yes", start_code=start_code, started_state=started_state,
        ),
    })

    if route == "direct":
        code, out = _run_old(av.INSTALL_COMMANDS["signatures"], env_path=str(bin_dir))
    else:
        code, out = _run_new(_helper(tmp_path, path=str(bin_dir)), "install", "signatures")

    assert code == command_code
    assert ("Automatische Signaturupdates konnten nicht aktiviert werden" in out) is (command_code != 0)
    assert (state / "clamav-freshclam").read_text() == f"{started_state} enabled\n"
    assert (state / "clamav-freshclam-once.timer").read_text() == "active enabled\n"
    assert (state / "clamav-freshclam-once.service").read_text() == "inactive disabled\n"


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize("package", ["cleanup", "clamav", "signatures"])
@pytest.mark.parametrize(("failed_command", "error"), [
    ("reset-failed", ("Failed to reset failed state of unit clamav-freshclam-once.service: "
                      "Unit clamav-freshclam-once.service not loaded.")),
    ("disable", "Failed to disable unit: Unit file clamav-freshclam-once.service does not exist."),
])
def test_freshclam_cleanup_accepts_units_with_nothing_to_stop(tmp_path, route, package, failed_command, error):
    av = _av()
    state = tmp_path / "units"
    state.mkdir()
    (state / "clamav-freshclam").write_text("active enabled\n")
    (state / "clamav-freshclam-once.timer").write_text("inactive disabled\n")
    (state / "clamav-freshclam-once.service").write_text("inactive static\n")
    systemctl = _FRESHCLAM_SYSTEMCTL.format(state=state, unit_present="yes", start_code=0, started_state="active")
    systemctl = f'if [ "$1" = {failed_command} ]; then echo {shlex.quote(error)} >&2; exit 1; fi\n' + systemctl
    bin_dir = _stubs(tmp_path, {
        "apt-get": "exit 0\n", "clamscan": "echo 'ClamAV 1.4.3'\n", "freshclam": "exit 0\n",
        "systemctl": systemctl,
    })
    assert _run_old(f"systemctl {failed_command} clamav-freshclam-once.service 2>&1", env_path=str(bin_dir)) == (1, error + "\n")
    if package == "cleanup":
        command = (av.FRESHCLAM_ONCE_CLEANUP if route == "direct" else
                   av._helper_functions(("freshclam_once_cleanup",)) + "freshclam_once_cleanup")
        code, output = _run_old(command, env_path=str(bin_dir))
    elif route == "direct":
        code, output = _run_old(av.INSTALL_COMMANDS[package], env_path=str(bin_dir))
    else:
        code, output = _run_new(_helper(tmp_path, path=str(bin_dir)), "install", package)
    assert code == 0, output
    assert av.FRESHCLAM_NOT_STARTED not in output
    assert (state / "clamav-freshclam").read_text() == "active enabled\n"
    assert (state / "clamav-freshclam-once.timer").read_text() == "inactive disabled\n"


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize("cleanup_code", [0, 1])
def test_freshclam_cleanup_rejects_a_timer_that_remains_active(tmp_path, route, cleanup_code):
    av = _av()
    bin_dir = _stubs(tmp_path, {"systemctl": '''case "$1" in
    cat|is-enabled|is-active) exit 0;;
    disable|reset-failed) exit 1;;
    *) exit 99;;
esac
'''.replace("disable|reset-failed) exit 1", f"disable|reset-failed) exit {cleanup_code}")})
    command = (av.FRESHCLAM_ONCE_CLEANUP if route == "direct" else
               av._helper_functions(("freshclam_once_cleanup",)) + "freshclam_once_cleanup")
    assert _run_old(command, env_path=str(bin_dir))[0] == 1


@pytest.mark.parametrize("route", ["direct", "helper"])
def test_signatures_restart_the_service_even_after_cleanup_failure(tmp_path, route):
    av = _av()
    state = tmp_path / "units"
    state.mkdir()
    (state / "clamav-freshclam").write_text("active enabled\n")
    bin_dir = _stubs(tmp_path, {
        "freshclam": "exit 0\n",
        "systemctl": _FRESHCLAM_SYSTEMCTL.format(state=state, unit_present="no", start_code=0, started_state="active"),
    })
    if route == "direct":
        command = av.INSTALL_COMMANDS["signatures"].replace(av.FRESHCLAM_ONCE_CLEANUP, "false")
        code, output = _run_old(command, env_path=str(bin_dir))
    else:
        helper = _helper(tmp_path, path=str(bin_dir))
        text = helper.read_text()
        text = text.replace(av._helper_functions(("freshclam_once_cleanup",)), "freshclam_once_cleanup() { return 1; }\n")
        helper.write_text(text)
        code, output = _run_new(helper, "install", "signatures")
    assert code == 0, output
    assert (state / "clamav-freshclam").read_text() == "active enabled\n"
    assert not (state / "clamav-freshclam-once.timer").exists()


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize("timer", ["clamav-freshclam-once.timer", "clamav-freshclam.timer", "clamav-update.timer", "freshclam.timer"])
@pytest.mark.parametrize("timer_active", [False, True])
def test_signatures_require_an_active_timer_when_the_service_cannot_start(tmp_path, route, timer, timer_active):
    av = _av()
    state = tmp_path / "units"
    state.mkdir()
    (state / "clamav-freshclam").write_text("inactive enabled\n")
    (state / timer).write_text("active enabled\n" if timer_active else "inactive enabled\n")
    systemctl = _FRESHCLAM_SYSTEMCTL.format(state=state, unit_present="no", start_code=1, started_state="failed")
    systemctl = 'if [ "$*" = "enable --now clamav-freshclam-once.timer" ]; then exit 1; fi\n' + systemctl
    bin_dir = _stubs(tmp_path, {"freshclam": "exit 0\n", "systemctl": systemctl})
    result = (_run_old(av.INSTALL_COMMANDS["signatures"], env_path=str(bin_dir)) if route == "direct" else
              _run_new(_helper(tmp_path, path=str(bin_dir)), "install", "signatures"))
    assert result == ((0, "") if timer_active else (1, av.FRESHCLAM_NOT_STARTED + "\n"))


@pytest.mark.parametrize(("service", "timer", "timer_state", "init", "expected"), [
    ("active", "clamav-freshclam-once.timer", "inactive", "systemd", True),
    ("inactive", "clamav-freshclam-once.timer", "active", "systemd", True),
    ("inactive", "clamav-freshclam.timer", "active", "systemd", True),
    ("inactive", "clamav-update.timer", "active", "systemd", True),
    ("inactive", "freshclam.timer", "active", "systemd", True),
    ("inactive", "clamav-freshclam-once.timer", "inactive", "systemd", False),
    ("inactive", "apt-daily.timer", "active", "systemd", False),
    ("inactive", "clamav-freshclam-once.timer", "active", "none", None),
])
def test_status_checks_the_activity_of_listed_signature_timers(tmp_path, service, timer, timer_state, init, expected):
    av = _av()
    state = tmp_path / "units"
    state.mkdir()
    (state / "clamav-freshclam").write_text(f"{service} enabled\n")
    (state / timer).write_text(f"{timer_state} enabled\n")
    timers = ("Sat 2026-12-05 16:27:33 CET 23h left Fri 2026-12-04 16:27:33 CET 1min 2s ago "
              f"{timer} {timer.removesuffix('.timer')}.service\n")
    systemctl = f'if [ "$1" = list-timers ]; then printf %s {shlex.quote(timers)}; exit 0; fi\n'
    systemctl += _FRESHCLAM_SYSTEMCTL.format(state=state, unit_present="yes", start_code=0, started_state="active")
    bin_dir = _stubs(tmp_path, {
        "systemctl": systemctl,
        "clamscan": "echo 'ClamAV 1.0.7/27410/Fri Dec  4 16:27:30 2026'\n",
    })
    if init == "systemd":
        (tmp_path / "systemd").mkdir()
    command = av.STATUS_COMMAND.replace("/run/systemd/system", shlex.quote(str(tmp_path / "systemd")))
    command = command.replace("/run/openrc", shlex.quote(str(tmp_path / "no-openrc")))
    code, output = _run_old(command, env_path=str(bin_dir))
    status = av.parse_status(output)
    assert code == 0 and status.init_system == init
    assert status.signature_version == "27410"
    assert status.freshclam_active is expected
    assert _run_old("systemctl is-enabled clamav-freshclam", env_path=str(bin_dir)) == (0, "enabled\n")
    assert _run_old("systemctl list-timers --all --no-legend --no-pager", env_path=str(bin_dir)) == (0, timers)


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize("service_state", ["active disabled"])
def test_clamav_install_keeps_timer_without_continuous_updates(tmp_path, route, service_state):
    av = _av()
    state = tmp_path / "units"
    state.mkdir()
    units = ["clamav-freshclam-once.timer", "clamav-freshclam-once.service"]
    for unit in units:
        (state / unit).write_text("active enabled\n")
    (state / "clamav-freshclam").write_text(service_state + "\n")
    bin_dir = _stubs(tmp_path, {
        "apt-get": "exit 0\n",
        "clamscan": "echo 'ClamAV 1.4.3'\n",
        "systemctl": _FRESHCLAM_SYSTEMCTL.format(
            state=state, unit_present="yes", start_code=0, started_state="active",
        ),
    })

    if route == "direct":
        code, _ = _run_old(av.INSTALL_COMMANDS["clamav"], env_path=str(bin_dir))
    else:
        code, _ = _run_new(_helper(tmp_path, path=str(bin_dir)), "install", "clamav")

    assert code == 0
    assert (state / "clamav-freshclam").read_text() == service_state + "\n"
    for unit in units:
        assert (state / unit).read_text() == "active enabled\n"


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize("package", ["clamav", "signatures"])
@pytest.mark.parametrize("once_failed", [False, True], ids=["einmalig-aktiv", "beide-fehlgeschlagen"])
def test_clamav_install_repairs_existing_freshclam_conflict(tmp_path, route, package, once_failed):
    av = _av()
    state = tmp_path / "units"
    state.mkdir()
    (state / "clamav-freshclam").write_text("failed enabled\n")
    once_state = "failed enabled\n" if once_failed else "active enabled\n"
    (state / "clamav-freshclam-once.timer").write_text(once_state)
    (state / "clamav-freshclam-once.service").write_text(once_state)
    freshclam = f'''read -r active enabled < "{state}/clamav-freshclam-once.service"
[ "$active" != active ]
'''
    bin_dir = _stubs(tmp_path, {
        "apt-get": "exit 0\n",
        "clamscan": "echo 'ClamAV 1.4.3'\n",
        "freshclam": freshclam,
        "systemctl": _FRESHCLAM_SYSTEMCTL.format(
            state=state, unit_present="yes", start_code=0, started_state="active",
        ),
    })

    def run():
        if route == "direct":
            return _run_old(av.INSTALL_COMMANDS[package], env_path=str(bin_dir))
        return _run_new(_helper(tmp_path, path=str(bin_dir)), "install", package)

    assert run()[0] == 0
    expected = {
        "clamav-freshclam": "active enabled\n",
        "clamav-freshclam-once.timer": "inactive disabled\n",
        "clamav-freshclam-once.service": "inactive disabled\n",
    }
    assert {unit: (state / unit).read_text() for unit in expected} == expected
    assert run()[0] == 0
    assert {unit: (state / unit).read_text() for unit in expected} == expected


@pytest.mark.parametrize("manager", ["apt-get", "dnf", "apk"])
def test_install_fail2ban_behaves_like_the_old_command(tmp_path, manager):
    """Nur die eigene Datei wird geschrieben, die übrige Konfiguration bleibt erhalten."""
    av = _av()
    etc = tmp_path / "etc"
    directory = etc / "fail2ban" / "jail.d"
    directory.mkdir(parents=True)
    local = etc / "fail2ban" / "jail.local"
    local.write_text("[sshd]\nmaxretry = 9\n")
    conf = etc / "fail2ban" / "jail.conf"
    conf.write_text("[DEFAULT]\nbantime = 900\n")
    jail = directory / "nodvard.local"
    tools = {
        manager: f'echo "{manager} $* $DEBIAN_FRONTEND"\n',
        "systemctl": 'echo "systemctl $*"\n',
        "fail2ban-client": 'echo "fail2ban-client $*"\n',
    }
    bin_dir = _stubs(tmp_path, tools)
    for name in ("mkdir", "sh"):
        (bin_dir / name).symlink_to(shutil.which(name))
    old = _run_old(av.INSTALL_COMMANDS["fail2ban"].replace("/etc/fail2ban", str(etc / "fail2ban")), env_path=str(bin_dir))
    old_jail = jail.read_text()
    jail.unlink()
    helper = _helper(tmp_path, path=str(bin_dir))
    helper.write_text(re.sub(r"(?m)^ETCDIR=.*$", f"ETCDIR={etc}", helper.read_text()))
    new = _run_new(helper, "install", "fail2ban")
    assert new == old
    assert f"{manager} " in new[1] and "fail2ban-client ping" in new[1]
    assert jail.read_text() == old_jail == "[sshd]\nenabled = true\nbackend = systemd\n"
    assert new[1].index("fail2ban-client -t") < new[1].index("fail2ban-client reload")
    assert local.read_text() == "[sshd]\nmaxretry = 9\n"
    assert conf.read_text() == "[DEFAULT]\nbantime = 900\n"


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize("reload_code", [1, 7])
def test_install_fail2ban_stops_on_reload_failure(tmp_path, route, reload_code):
    av = _av()
    etc = tmp_path / "etc"
    directory = etc / "fail2ban" / "jail.d"
    directory.mkdir(parents=True)
    (directory / "nodvard.local").write_text("[sshd]\nenabled = true\nbackend = systemd\n")
    bin_dir = _stubs(tmp_path, {
        "dnf": 'echo "dnf $*"\n',
        "systemctl": 'echo "systemctl $*"\n',
        "fail2ban-client": f'echo "fail2ban-client $*"\nif [ "$1" = reload ]; then exit {reload_code}; fi\nexit 0\n',
    })
    if route == "direct":
        command = av.INSTALL_COMMANDS["fail2ban"].replace("/etc/fail2ban", str(etc / "fail2ban"))
        code, output = _run_old(command, env_path=str(bin_dir))
    else:
        helper = _helper(tmp_path, path=str(bin_dir))
        helper.write_text(re.sub(r"(?m)^ETCDIR=.*$", f"ETCDIR={etc}", helper.read_text()))
        code, output = _run_new(helper, "install", "fail2ban")
    assert code == reload_code
    assert output.splitlines() == [
        "dnf install -y fail2ban", "fail2ban-client -t", "systemctl enable --now fail2ban", "fail2ban-client reload",
    ]


@pytest.mark.parametrize(
    "args",
    [
        ["quarantine", "relativ/x", "f1_x"], ["quarantine", "/tmp/x", "a/b"], ["quarantine", "/tmp/x", ".."],
        ["quarantine", "/tmp/", "f1_x"], ["quarantine", "/tmp/x"], ["quarantine", "/tmp/x", ".herkunft"],
        ["quarantine", "/tmp/x", ".pruefen"], ["restore", ".pruefen"], ["delete", ".pruefen"],
        ["restore", "f1_x", "/tmp/x", "644"], ["restore", "f1_x", "/etc/cron.d/x"], ["restore", "../x"],
        ["restore", ".herkunft"], ["restore"], ["delete", "../../etc/passwd"], ["delete", ".herkunft"],
        ["delete", ""], ["ban", "1.2.3.4;id", "sshd"], ["ban", "1.2.3.4", "-x"], ["ban", "1.2.3.4"], ["unban", "", "sshd"],
        ["install", "evil"], ["install"],
    ],
)
def test_strange_arguments_are_refused(tmp_path, args):
    done = subprocess.run([SH, str(_helper(tmp_path)), *args], capture_output=True, text=True, timeout=30, check=False)
    assert (done.returncode, done.stdout) == (64, ""), (args, done.stderr)


def test_helper_text_puts_back_the_sentences_of_the_module():
    av = _av()
    assert av.helper_text("@@msg=symlink\n") == av.SYMLINK_REFUSED + "\n"
    assert av.helper_text("x\n@@msg=restore_stuck /srv/a b\n") == f"x\n{av.RESTORE_STUCK} /srv/a b\n"
    assert av.helper_text("@@msg=unbekannt\n@@mode=640\n") == "@@msg=unbekannt\n@@mode=640\n"
    assert set(av.HELPER_MESSAGES) >= {
        m for m in re.findall(r"@@msg=([a-z0-9_]+)", SCRIPT.read_text(encoding="ascii"))
    }, "jede Kennung im Skript hat ihren Satz"


def test_only_paths_directly_in_the_quarantine_go_to_the_helper():
    av = _av()
    q = av.QUARANTINE_DIR
    assert av.restore_args(f"{q}/f1_x") == ["restore", "f1_x"]
    assert av.delete_args(f"{q}/f1_x") == ["delete", "f1_x"]
    for bad in ("/anderswo/f1_x", f"{q}/a b", f"{q}/.herkunft", f"{q}/.f1_x", f"{q}//f1_x", f"{q}/./f1_x"):
        with pytest.raises(ValueError):
            av.restore_args(bad)
        with pytest.raises(ValueError):
            av.delete_args(bad)


# --- Was das Skript dem Dashboard nicht glaubt ----------------------------------------------------------------------


def _quarantine(way: str, base: Path, monkeypatch, path: str, victim: str, name: str) -> tuple[int, str]:
    """`quarantine` über das Skript (`neu`) oder mit dem Befehl des Moduls ohne Skript (`alt`, etwa Anmeldung als root)."""
    av = _av()
    if way == "neu":
        return _run_new(_helper(base, path=path), *av.quarantine_args(victim, name))
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(base / "q"))
    return _run_old(av.quarantine_command(victim, name), env_path=path)


@pytest.mark.parametrize("way", ["neu", "alt"])
@pytest.mark.parametrize(("content", "clamscan", "expected"), [
    ("nur text", "ok", (6, "QUARANTINE_NOT_FOUND")),
    ("x5o eicar", "fehler", (7, "QUARANTINE_UNCHECKED")),
])
def test_quarantine_moves_only_what_clamav_finds_itself(tmp_path, monkeypatch, way, content, clamscan, expected):
    """Ein Aufruf mit einer sauberen Datei (etwa /etc/shadow) verschiebt nichts; ohne Prüfung auch nicht."""
    av = _av()
    victim = tmp_path / "work" / "sauber.conf"
    victim.parent.mkdir()
    victim.write_text(content)
    victim.chmod(0o640)
    code, out = _quarantine(way, tmp_path, monkeypatch, _scanner(tmp_path, clamscan=clamscan), str(victim), "f1_x")
    assert (code, out) == (expected[0], getattr(av, expected[1]) + "\n")
    assert victim.read_text() == content and (victim.stat().st_mode & 0o777) == 0o640
    assert sorted(str(p.relative_to(tmp_path / "q")) for p in (tmp_path / "q").rglob("*")) == [".herkunft", ".pruefen"]


@pytest.mark.parametrize(("clamd_finds", "clamscan_runs"), [("ja", False), ("nein", True)])
def test_quarantine_asks_clamd_first_and_clamscan_without_size_limit(tmp_path, clamd_finds, clamscan_runs):
    """clamd zuerst; findet er nichts (etwa wegen seiner Größengrenze), prüft clamscan bis 4000 MB. Geprüft wird erst am
    Ort und nach dem Verschieben im Prüfordner noch einmal, beide Male gleich."""
    victim = tmp_path / "work" / "evil.sh"
    victim.parent.mkdir()
    victim.write_text("x5o eicar")
    helper = _helper(tmp_path, path=_scanner(tmp_path, clamd="an", clamd_finds=clamd_finds))
    assert _run_new(helper, "quarantine", str(victim), "f1_evil.sh")[0] == 0
    checked = tmp_path / "q" / ".pruefen" / "f1_evil.sh"

    def check(path: str) -> list[str]:
        clamscan = [f"clamscan --no-summary --max-filesize=4000M --max-scansize=4000M {path}"] if clamscan_runs else []
        return ["clamdscan --ping 1", f"clamdscan --fdpass --no-summary {path}", *clamscan]

    assert _calls(tmp_path) == [*check("./evil.sh"), *check(str(checked))]


def test_restore_goes_back_only_to_the_place_recorded_at_quarantine(tmp_path):
    """Früher nahm `restore` Ort und Rechte vom Aufrufer: eine Datei aus der Quarantäne landete so z. B. mit 0644 in
    /etc/cron.d. Jetzt nur noch der Name; Ort und Rechte kommen aus der Ablage, die `quarantine` angelegt hat."""
    victim = tmp_path / "work" / "evil.sh"
    victim.parent.mkdir()
    victim.write_text("x5o eicar")
    victim.chmod(0o750)
    elsewhere = tmp_path / "cron.d"
    elsewhere.mkdir()
    helper = _helper(tmp_path, path=_scanner(tmp_path))
    assert _run_new(helper, "quarantine", str(victim), "f1_evil.sh") == (0, "@@mode=0750\n")
    refused = subprocess.run([SH, str(helper), "restore", "f1_evil.sh", str(elsewhere / "x"), "644"],
                             capture_output=True, text=True, timeout=30, check=False)
    assert (refused.returncode, refused.stdout) == (64, "")
    assert list(elsewhere.iterdir()) == [] and (tmp_path / "q" / "f1_evil.sh").exists()
    assert _run_new(helper, "restore", "f1_evil.sh") == (0, f"@@restored_to={victim}\nok\n")
    assert victim.read_text() == "x5o eicar" and (victim.stat().st_mode & 0o777) == 0o750
    assert sorted(p.name for p in (tmp_path / "q").rglob("*")) == [".herkunft", ".pruefen"]


@pytest.mark.parametrize("way", ["neu", "alt"])
@pytest.mark.parametrize("record", [
    None, "abc\n/tmp/x\n", "4755x\n/tmp/x\n", "88\n/tmp/x\n", "00640\n/tmp/x\n", "644\n", "644\nrelativ/x\n",
    "644\n/tmp/\n", "644\n/tmp/..\n", "link", "fifo",
])
def test_restore_without_a_usable_record_leaves_the_file_in_quarantine(tmp_path, monkeypatch, way, record):
    """Ohne Ablage (etwa eine Datei, die vor dem Update in die Quarantäne kam) oder mit einer kaputten bleibt sie dort,
    auch ohne Skript: Ort und Rechte aus der Datenbank zählen nicht."""
    av = _av()
    original = _quarantined(tmp_path, monkeypatch, origin=False)
    entry = tmp_path / "q" / ".herkunft" / "f1_evil.sh"
    if record == "link":
        (tmp_path / "fremd").write_text(f"644\n{tmp_path}/anderswo\n")
        entry.symlink_to(tmp_path / "fremd")
    elif record == "fifo":
        os.mkfifo(entry)
    elif record is not None:
        entry.write_text(record)
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    qpath = str(tmp_path / "q" / "f1_evil.sh")
    if way == "neu":
        code, out = _run_new(_helper(tmp_path), *av.restore_args(qpath))
    else:
        code, out = _run_old(av.restore_command(qpath))
    if record is not None and record.startswith("644\n"):
        assert (code, out) == (64, "")  # kein gültiger Pfad: das Skript bricht ab
    else:
        assert (code, out) == (3, av.RESTORE_NO_ORIGIN + "\n")
    assert not Path(original).exists() and (tmp_path / "q" / "f1_evil.sh").exists()
    assert not any(p.name.startswith(".nodvard") for p in tmp_path.rglob("*"))


@pytest.mark.parametrize("way", ["neu", "alt"])
@pytest.mark.parametrize(("mode", "record"), [(0o4755, "4755"), (0o2750, "2750"), (0o044, "0044"), (0o000, "0000")])
def test_the_mode_comes_back_exactly_as_it_went_into_quarantine(tmp_path, monkeypatch, way, mode, record):
    av = _av()
    victim = tmp_path / "work" / "evil.sh"
    victim.parent.mkdir()
    victim.write_text("x5o eicar")
    victim.chmod(mode)
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    qpath = str(tmp_path / "q" / "f1_evil.sh")
    # Ohne root ist eine Datei mit 044 oder 000 nicht lesbar: die Attrappe meldet stets einen Fund.
    scanner = _scanner_script(tmp_path, "found=1")
    if way == "neu":
        helper = _helper(tmp_path, path=scanner)
        moved = _run_new(helper, *av.quarantine_args(str(victim), "f1_evil.sh"))
    else:
        moved = _run_old(av.quarantine_command(str(victim), "f1_evil.sh"), env_path=scanner)
    assert moved == (0, f"@@mode={record}\n")
    assert (tmp_path / "q" / ".herkunft" / "f1_evil.sh").read_text() == f"{record}\n{victim}\n"
    back = _run_new(helper, *av.restore_args(qpath)) if way == "neu" else _run_old(av.restore_command(qpath))
    assert back == (0, f"@@restored_to={victim}\nok\n")
    assert stat.S_IMODE(victim.stat().st_mode) == mode
    victim.chmod(0o600)
    assert victim.read_text() == "x5o eicar"


@pytest.mark.parametrize("way", ["neu", "alt"])
@pytest.mark.parametrize(("stored", "mode"), [("0", 0o000), ("44", 0o044), ("640", 0o640), ("4755", 0o4755)])
def test_restore_still_reads_records_without_leading_zeros(tmp_path, monkeypatch, way, stored, mode):
    av = _av()
    original = _quarantined(tmp_path, monkeypatch, mode=stored)
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(tmp_path / "q"))
    qpath = str(tmp_path / "q" / "f1_evil.sh")
    if way == "neu":
        result = _run_new(_helper(tmp_path), *av.restore_args(qpath))
    else:
        result = _run_old(av.restore_command(qpath))
    assert result == (0, f"@@restored_to={original}\nok\n")
    assert stat.S_IMODE(Path(original).stat().st_mode) == mode


@pytest.mark.parametrize(("stored", "shown"), [
    ("0", "0000"), ("44", "0044"), ("4755", "4755"), ("88", None), ("", None),
])
def test_quarantine_state_shows_every_record_with_four_digits(tmp_path, monkeypatch, stored, shown):
    av = _av()
    results = []
    for side in ("alt", "neu"):
        base = tmp_path / side
        _quarantined(base, monkeypatch, mode=stored)
        monkeypatch.setattr(av, "QUARANTINE_DIR", str(base / "q"))
        if side == "alt":
            results.append(_run_old(av.quarantine_state_command("f1_evil.sh")))
        else:
            results.append(_run_new(_helper(base), *av.quarantine_state_args("f1_evil.sh")))
    mode_line = f"@@mode={shown}\n" if shown else ""
    assert results[0] == results[1] == (0, f"@@state=quarantined\n{mode_line}")


@pytest.mark.parametrize("name", ["zeilen\numbruch.sh", "ende mit umbruch\n", "-n evil.sh"])
def test_the_record_keeps_odd_file_names_exactly(tmp_path, name):
    folder = tmp_path / "ordner mit\numbruch"
    folder.mkdir()
    victim = folder / name
    victim.write_text("x5o eicar")
    victim.chmod(0o750)
    av = _av()
    qname = av.quarantine_name("f1", str(victim))
    helper = _helper(tmp_path, path=_scanner(tmp_path))
    assert _run_new(helper, "quarantine", str(victim), qname) == (0, "@@mode=0750\n")
    assert not os.path.lexists(victim)
    assert _run_new(helper, "restore", qname) == (0, f"@@restored_to={victim}\nok\n")
    assert victim.read_text() == "x5o eicar" and (victim.stat().st_mode & 0o777) == 0o750
    assert [p.name for p in folder.iterdir()] == [name]


# --- Prüfordner und Besitz der Quarantäne ---------------------------------------------------------------------------


def _scanner_doing(base: Path, during: str) -> str:
    """Attrappe für clamscan (clamd aus), die während der Prüfung `during` ausführt: wie jemand, dem der Ordner der
    Datei gehört und der dort in diesem Moment etwas austauscht. Fund, wenn die geprüfte Datei "eicar" enthält."""
    tools = base.parent / f"{base.name}-werkzeug"
    tools.mkdir(parents=True, exist_ok=True)
    (tools / "clamscan").write_text(
        '#!/bin/sh\nfor a; do f=$a; done\nif grep -q eicar "$f" 2>/dev/null; then r=1; else r=0; fi\n'
        f"{during}\nexit $r\n"
    )
    (tools / "clamdscan").write_text("#!/bin/sh\nexit 2\n")
    for name in ("clamscan", "clamdscan"):
        (tools / name).chmod(0o755)
    return f"{tools}:/usr/bin:/bin"


@pytest.mark.parametrize("way", ["neu", "alt"])
def test_swapped_directory_does_not_block_the_next_quarantine(tmp_path, monkeypatch, way):
    work = tmp_path / "work"
    work.mkdir()
    victim = work / "evil.sh"
    victim.write_text("eicar")
    swapped = work / "ersatz"
    swapped.mkdir()
    (swapped / "notizen").write_text("behalten")
    path = _scanner_doing(tmp_path, f'if [ -d "{swapped}" ]; then rm -f "{victim}"; mv "{swapped}" "{victim}"; fi')
    code, out = _quarantine(way, tmp_path, monkeypatch, path, str(victim), "f1_x")
    assert code == 4
    assert not (tmp_path / "q" / ".pruefen" / "f1_x").exists()
    kept = next((tmp_path / "q").glob(".abgewiesen.*/f1_x"))
    assert (kept / "notizen").read_text() == "behalten"
    assert str(kept) in out
    victim.write_text("eicar")
    assert _quarantine(way, tmp_path, monkeypatch, _scanner(tmp_path), str(victim), "f1_x")[0] == 0


@pytest.mark.parametrize("way", ["neu", "alt"])
def test_a_file_swapped_in_during_the_check_stays_where_it_is(tmp_path, monkeypatch, way):
    """Früher prüfte ClamAV die Datei nur an ihrem Ort, verschoben wurde danach: Wem der Ordner gehört, der konnte sie in
    der Zwischenzeit (ohne clamd gut eine Minute) gegen eine andere tauschen, und die wanderte als root in die
    Quarantäne. Jetzt prüft ClamAV einen Fund im Prüfordner, in dem nur root schreibt, noch einmal: Die untergeschobene
    Datei fällt dort durch und geht zurück an ihren Ort."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "evil.sh").write_text("x5o eicar")
    (work / "evil.sh").chmod(0o750)
    (work / "anna.txt").write_text("annas notizen")
    path = _scanner_doing(tmp_path, f"mv -f '{work}/anna.txt' '{work}/evil.sh' 2>/dev/null")
    av = _av()
    assert _quarantine(way, tmp_path, monkeypatch, path, str(work / "evil.sh"), "f1_evil.sh") == (6, av.QUARANTINE_NOT_FOUND + "\n")
    assert not (tmp_path / "q" / "f1_evil.sh").exists()
    assert (work / "evil.sh").read_text() == "annas notizen"
    assert list((tmp_path / "q" / ".pruefen").iterdir()) == []


def test_a_clean_file_goes_back_unchanged_after_the_check(tmp_path):
    av = _av()
    work = tmp_path / "work"
    work.mkdir()
    victim = work / "sauber.conf"
    victim.write_text("nur text")
    victim.chmod(0o640)
    before = victim.stat()
    helper = _helper(tmp_path, path=_scanner(tmp_path))
    assert _run_new(helper, "quarantine", str(victim), "f1_x") == (6, av.QUARANTINE_NOT_FOUND + "\n")
    after = victim.stat()
    assert victim.read_text() == "nur text"
    assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (before.st_ino, before.st_mode, before.st_mtime_ns)
    assert [p.name for p in work.iterdir()] == ["sauber.conf"]  # kein Zwischenordner bleibt liegen
    assert list((tmp_path / "q" / ".pruefen").iterdir()) == []


@pytest.mark.parametrize("taken", ["file", "link"])
def test_a_clean_file_whose_place_was_taken_meanwhile_stays_in_the_check_folder(tmp_path, taken):
    """Am Ort ein Fund, im Prüfordner sauber (dazwischen getauscht): Die Datei geht zurück. Ist ihr Platz inzwischen
    belegt, nichts überschreiben und keiner Verknüpfung folgen: Sie bleibt im Prüfordner, die Meldung sagt wo."""
    av = _av()
    work = tmp_path / "work"
    work.mkdir()
    victim = work / "sauber.conf"
    victim.write_text("x5o eicar")
    (tmp_path / "ziel").write_text("nicht anfassen")
    marker = tmp_path / "erste-pruefung"
    take = f"echo fremd > '{victim}'" if taken == "file" else f"ln -s '{tmp_path}/ziel' '{victim}'"
    swap = f"touch '{marker}'; printf 'nur text' > '{work}/neu' && mv -f '{work}/neu' '{victim}'"
    during = f"if [ -e '{marker}' ]; then {take}; else {swap}; fi"
    helper = _helper(tmp_path, path=_scanner_doing(tmp_path, during))
    checked = tmp_path / "q" / ".pruefen" / "f1_x"
    assert _run_new(helper, "quarantine", str(victim), "f1_x") == (4, f"{av.QUARANTINE_KEPT} {checked}\n")
    assert checked.read_text() == "nur text" and (tmp_path / "ziel").read_text() == "nicht anfassen"
    assert victim.is_symlink() if taken == "link" else victim.read_text() == "fremd\n"
    assert [p.name for p in work.iterdir()] == ["sauber.conf"]


def test_a_clean_file_stays_in_its_place_while_it_is_checked(tmp_path):
    """Früher wanderte jede Datei vor der Prüfung in den Prüfordner, auch eine saubere Systemdatei, und bei einem Abbruch
    blieb sie dort liegen. Jetzt prüft ClamAV zuerst am Ort; verschoben wird nur ein Fund."""
    av = _av()
    work = tmp_path / "work"
    work.mkdir()
    victim = work / "sauber.conf"
    victim.write_text("nur text")
    seen = tmp_path / "gesehen.log"
    helper = _helper(tmp_path, path=_scanner_doing(tmp_path, f"if [ -f '{victim}' ]; then echo da; else echo weg; fi >> '{seen}'"))
    assert _run_new(helper, "quarantine", str(victim), "f1_x") == (6, av.QUARANTINE_NOT_FOUND + "\n")
    assert seen.read_text() == "da\n", "einmal geprüft, die ganze Zeit am Ort"
    assert victim.read_text() == "nur text"
    assert list((tmp_path / "q" / ".pruefen").iterdir()) == []


def test_an_abort_during_the_second_check_puts_the_file_back(tmp_path):
    """Bricht der Aufruf ab, während die Datei im Prüfordner liegt (etwa die Zeitgrenze), legt die Falle sie zurück."""
    work = tmp_path / "work"
    work.mkdir()
    victim = work / "evil.sh"
    victim.write_text("x5o eicar")
    victim.chmod(0o750)
    marker = tmp_path / "erste-pruefung"
    during = f"if [ -e '{marker}' ]; then kill -TERM $PPID; else touch '{marker}'; fi"
    helper = _helper(tmp_path, path=_scanner_doing(tmp_path, during))
    assert _run_new(helper, "quarantine", str(victim), "f1_evil.sh")[0] == 143
    assert victim.read_text() == "x5o eicar" and stat.S_IMODE(victim.stat().st_mode) == 0o750
    assert not (tmp_path / "q" / "f1_evil.sh").exists()
    assert list((tmp_path / "q" / ".pruefen").iterdir()) == []
    assert [p.name for p in work.iterdir()] == ["evil.sh"]


def _scanner_script(base: Path, body: str) -> str:
    """Attrappe für clamscan (clamd aus) mit eigenem Ablauf `body`; `$f` ist die geprüfte Datei, `$n` zählt die Aufrufe
    mit (1, 2, …) und `$found` sagt, ob sie "eicar" enthält. Gibt den PATH für das Skript zurück."""
    tools = base.parent / f"{base.name}-werkzeug"
    tools.mkdir(parents=True, exist_ok=True)
    count = tools / "anzahl"
    (tools / "clamscan").write_text(
        '#!/bin/sh\nfor a; do f=$a; done\n'
        f'n=$(($(cat "{count}" 2>/dev/null || echo 0) + 1)); echo "$n" > "{count}"\n'
        'if grep -q eicar "$f" 2>/dev/null; then found=1; else found=0; fi\n'
        f"{body}\n"
        '[ "$found" = 1 ] && exit 1\nexit 0\n'
    )
    (tools / "clamdscan").write_text("#!/bin/sh\nexit 2\n")
    for name in ("clamscan", "clamdscan"):
        (tools / name).chmod(0o755)
    return f"{tools}:/usr/bin:/bin"


def _wait_for(path: Path, seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} kam nicht"
        time.sleep(0.02)


def test_two_calls_with_the_same_name_keep_the_record_of_the_one_that_moved_the_file(tmp_path):
    """Version 7 verwarf einen Fehler von `mv` (`|| true`): Zwei gleichzeitige Aufrufe mit demselben Namen prüften beide
    am Ort, der schnellere verschob die Datei, der andere machte mit dessen Datei im Prüfordner weiter. Wer dann als
    Zweiter fertig wurde, scheiterte am letzten `mv` und löschte dabei die Herkunft; „Wiederherstellen“ meldete danach
    `restore_no_origin`. Jetzt hört der langsamere Aufruf auf, sobald sein `mv` scheitert, und fasst nichts an."""
    av = _av()
    work = tmp_path / "work"
    work.mkdir()
    victim = work / "evil.sh"
    victim.write_text("x5o eicar")
    victim.chmod(0o750)
    sync = tmp_path.parent / f"{tmp_path.name}-takt"
    sync.mkdir()
    helper = tmp_path / "shield-root"
    second = f"LC_ALL=C sh '{helper}' quarantine '{victim}' f1_evil.sh > '{sync}/b.out' 2>&1; echo $? > '{sync}/b.rc'"
    # 1: Prüfung am Ort von Aufruf A, startet Aufruf B und wartet, bis B die Datei verschoben hat.
    # 2: Prüfung am Ort von B. 3: Prüfung von B im Prüfordner, wartet auf das Zeichen "weiter".
    body = (
        f'if [ "$n" = 1 ]; then ( {second} ) </dev/null >/dev/null 2>&1 &\n'
        f"  while [ ! -e '{sync}/b-verschoben' ]; do sleep 0.02; done\n"
        f"elif [ \"$n\" = 3 ]; then touch '{sync}/b-verschoben'; while [ ! -e '{sync}/weiter' ]; do sleep 0.02; done; fi"
    )
    _helper(tmp_path, path=_scanner_script(tmp_path, body))
    first = _run_new(helper, "quarantine", str(victim), "f1_evil.sh")
    (sync / "weiter").touch()
    _wait_for(sync / "b.rc")
    assert first == (3, av.HELPER_MESSAGES["gone"] + "\n")
    assert (sync / "b.rc").read_text().strip() == "0" and "@@mode=0750" in (sync / "b.out").read_text()
    assert not victim.exists()
    origin = tmp_path / "q" / ".herkunft" / "f1_evil.sh"
    assert origin.read_text() == f"0750\n{victim}\n"
    assert (tmp_path / "q" / "f1_evil.sh").exists()
    assert list((tmp_path / "q" / ".pruefen").iterdir()) == []
    assert _run_new(helper, "restore", "f1_evil.sh")[0] == 0
    assert victim.read_text() == "x5o eicar" and stat.S_IMODE(victim.stat().st_mode) == 0o750


def test_a_call_whose_move_was_skipped_leaves_the_other_file_in_the_check_folder_alone(tmp_path):
    """`mv -n` meldet ein Überspringen nicht überall als Fehler (je nach coreutils-Version). Liegt dieselbe Datei danach
    noch am Ort, gehört, was im Prüfordner liegt, einem anderen Aufruf: aufhören, nichts verschieben, nichts löschen."""
    av = _av()
    work = tmp_path / "work"
    work.mkdir()
    victim = work / "evil.sh"
    victim.write_text("x5o eicar")
    checks = tmp_path / "q" / ".pruefen"
    # Der andere Aufruf legt seine Datei genau zwischen der Prüfung am Ort und dem Verschieben in den Prüfordner.
    body = f"if [ \"$n\" = 1 ]; then echo 'von nebenan' > '{checks}/f1_evil.sh'; fi"
    tools = tmp_path.parent / f"{tmp_path.name}-werkzeug"
    tools.mkdir(parents=True)
    (tools / "mv").write_text('#!/bin/sh\nfor a; do last=$a; done\n[ -e "$last" ] && exit 0\nexec /bin/mv "$@"\n')
    (tools / "mv").chmod(0o755)
    helper = _helper(tmp_path, path=_scanner_script(tmp_path, body))
    assert _run_new(helper, "quarantine", str(victim), "f1_evil.sh") == (5, av.QUARANTINE_CHECK_BUSY + "\n")
    assert victim.read_text() == "x5o eicar"
    assert (checks / "f1_evil.sh").read_text() == "von nebenan\n"
    assert not (tmp_path / "q" / "f1_evil.sh").exists() and not (tmp_path / "q" / ".herkunft" / "f1_evil.sh").exists()


def test_a_second_signal_while_putting_back_does_not_leave_the_file_halfway(tmp_path):
    """Die Falle legt die Datei in zwei Schritten zurück (Zwischenordner, dann umbenennen). Kam während dessen ein
    zweites Signal, lief die Falle ein zweites Mal los, fand den Platz im Zwischenordner belegt und hörte auf: Die Datei
    blieb im Zwischenordner liegen. Jetzt nimmt die Falle während des Zurücklegens kein Signal mehr an."""
    work = tmp_path / "work"
    work.mkdir()
    victim = work / "evil.sh"
    victim.write_text("x5o eicar")
    victim.chmod(0o750)
    tools = tmp_path.parent / f"{tmp_path.name}-werkzeug"
    tools.mkdir(parents=True)
    armed, sent = tools / "scharf", tools / "gesendet"
    # Das erste Signal kommt in der zweiten Prüfung, das zweite beim ersten mv der Falle (Prüfordner → Zwischenordner).
    (tools / "mv").write_text(
        f"#!/bin/sh\nif [ -e '{armed}' ] && [ ! -e '{sent}' ]; then touch '{sent}'; kill -TERM $PPID; fi\n"
        'exec /bin/mv "$@"\n'
    )
    (tools / "mv").chmod(0o755)
    body = f"if [ \"$n\" = 2 ]; then touch '{armed}'; kill -TERM $PPID; fi"
    helper = _helper(tmp_path, path=_scanner_script(tmp_path, body))
    assert _run_new(helper, "quarantine", str(victim), "f1_evil.sh")[0] == 143
    assert sent.exists(), "das zweite Signal kam an"
    assert victim.read_text() == "x5o eicar" and stat.S_IMODE(victim.stat().st_mode) == 0o750
    assert [p.name for p in work.iterdir()] == ["evil.sh"], "kein Zwischenordner bleibt liegen"
    assert list((tmp_path / "q" / ".pruefen").iterdir()) == []
    assert not (tmp_path / "q" / "f1_evil.sh").exists()


def test_a_signal_right_after_the_move_puts_the_file_back(tmp_path):
    """Die Falle stand früher erst nach dem `mv` in den Prüfordner: Ein Signal genau dazwischen ließ die Datei dort liegen.
    Jetzt steht sie davor."""
    work = tmp_path / "work"
    work.mkdir()
    victim = work / "evil.sh"
    victim.write_text("x5o eicar")
    victim.chmod(0o640)
    tools = tmp_path.parent / f"{tmp_path.name}-werkzeug"
    tools.mkdir(parents=True)
    done = tools / "gesendet"
    # Signal am Ende des ersten mv (Ort → Prüfordner), bevor die Shell weitermacht.
    (tools / "mv").write_text(
        f"#!/bin/sh\n/bin/mv \"$@\" || exit $?\nif [ ! -e '{done}' ]; then touch '{done}'; kill -TERM $PPID; fi\n"
    )
    (tools / "mv").chmod(0o755)
    helper = _helper(tmp_path, path=_scanner_script(tmp_path, ""))
    assert _run_new(helper, "quarantine", str(victim), "f1_evil.sh")[0] == 143
    assert victim.read_text() == "x5o eicar" and stat.S_IMODE(victim.stat().st_mode) == 0o640
    assert [p.name for p in work.iterdir()] == ["evil.sh"]
    assert list((tmp_path / "q" / ".pruefen").iterdir()) == []


def test_a_leftover_in_the_check_folder_is_never_overwritten(tmp_path):
    av = _av()
    victim = tmp_path / "work" / "evil.sh"
    victim.parent.mkdir()
    victim.write_text("x5o eicar")
    checks = tmp_path / "q" / ".pruefen"
    checks.mkdir(parents=True)
    for folder in (tmp_path / "q", checks):
        folder.chmod(0o700)
    (checks / "f1_evil.sh").write_text("von vorhin")
    helper = _helper(tmp_path, path=_scanner(tmp_path))
    assert _run_new(helper, "quarantine", str(victim), "f1_evil.sh") == (5, av.QUARANTINE_CHECK_BUSY + "\n")
    assert victim.read_text() == "x5o eicar" and (checks / "f1_evil.sh").read_text() == "von vorhin"
    assert not (tmp_path / "q" / "f1_evil.sh").exists()


@pytest.mark.parametrize("use_helper", [True, False])
@pytest.mark.skipif(shutil.which("flock") is None, reason="braucht flock für die sichere Ablage")
def test_quarantine_retries_with_a_leftover_directory_in_the_check_folder(tmp_path, monkeypatch, use_helper):
    victim = tmp_path / "work" / "test.txt"
    victim.parent.mkdir()
    victim.write_text("x5o eicar")
    qdir = tmp_path / "q"
    checks = qdir / ".pruefen"
    name = "f1_test.txt"
    leftover = checks / name
    leftover.mkdir(parents=True)
    for folder in (qdir, checks):
        folder.chmod(0o700)
    (leftover / "alt.txt").write_text("von vorhin")

    path = _scanner(tmp_path)
    if use_helper:
        code, output = _run_new(_helper(tmp_path, path=path), "quarantine", str(victim), name)
    else:
        av = _av()
        monkeypatch.setattr(av, "QUARANTINE_DIR", str(qdir))
        code, output = _run_old(av.quarantine_command(str(victim), name), env_path=path)

    assert code == 0, output
    assert (qdir / name).is_file()
    assert not victim.exists()
    assert not leftover.exists()
    [kept] = qdir.glob(".abgewiesen.*")
    assert (kept / name / "alt.txt").read_text() == "von vorhin"


def _unsafe_quarantine(base: Path, kind: str) -> Path:
    """Ordner der Quarantäne, die weder Skript noch Befehl annehmen dürfen; gibt einen Ordner zurück, der leer bleibt."""
    q = base / "q"
    elsewhere = base / "anderswo"
    elsewhere.mkdir(parents=True)
    if kind == "q_link":
        q.symlink_to(elsewhere, target_is_directory=True)
        return elsewhere
    q.mkdir()
    q.chmod(0o755 if kind == "q_open" else 0o700)
    if kind == "q_foreign":
        os.chown(q, 65534, 65534)
    elif kind == "herkunft_link":
        (q / ".herkunft").symlink_to(elsewhere, target_is_directory=True)
    elif kind == "pruefen_file":
        (q / ".herkunft").mkdir(mode=0o700)
        (q / ".pruefen").write_text("")
    return elsewhere


_NOT_ROOT = pytest.mark.skipif(os.geteuid() != 0 if hasattr(os, "geteuid") else True, reason="chown braucht root")


@pytest.mark.parametrize(
    "kind", ["q_link", "q_open", "herkunft_link", "pruefen_file", pytest.param("q_foreign", marks=[pytest.mark.needs_root, _NOT_ROOT])],
)
def test_quarantine_takes_only_folders_of_root_alone(tmp_path, monkeypatch, kind):
    """Wie LOCKDIR beim Scan: Verknüpfung, fremder Besitzer oder andere Rechte als 700 → nichts verschoben, nichts
    angelegt (Skript und Befehl des Moduls gleich)."""
    av = _av()
    results = []
    for side in ("alt", "neu"):
        base = tmp_path / side
        victim = base / "work" / "evil.sh"
        victim.parent.mkdir(parents=True)
        victim.write_text("x5o eicar")
        elsewhere = _unsafe_quarantine(base, kind)
        if side == "alt":
            monkeypatch.setattr(av, "QUARANTINE_DIR", str(base / "q"))
            result = _run_old(av.quarantine_command(str(victim), "f1_evil.sh"), env_path=_scanner(base))
        else:
            result = _run_new(_helper(base, path=_scanner(base)), "quarantine", str(victim), "f1_evil.sh")
        assert victim.read_text() == "x5o eicar" and list(elsewhere.iterdir()) == []
        results.append((result, _state(base)))
    assert results[1] == results[0]
    assert results[0][0] == (5, av.QUARANTINE_DIR_UNSAFE + "\n")


@pytest.mark.parametrize("way", ["neu", "alt"])
@pytest.mark.parametrize("kind", ["q_open", "herkunft_open", "herkunft_link", pytest.param("herkunft_foreign", marks=[pytest.mark.needs_root, _NOT_ROOT])])
def test_restore_trusts_the_record_only_in_folders_of_root_alone(tmp_path, monkeypatch, kind, way):
    """Ort und Rechte kommen aus der Ablage; die zählt nur, wenn außer root niemand sie anlegen oder ändern kann."""
    av = _av()
    original = _quarantined(tmp_path, monkeypatch)
    q = tmp_path / "q"
    cron = tmp_path / "cron.d"
    cron.mkdir()
    if kind == "q_open":
        q.chmod(0o755)
    elif kind == "herkunft_open":
        (q / ".herkunft").chmod(0o755)
    elif kind == "herkunft_foreign":
        os.chown(q / ".herkunft", 65534, 65534)
    else:
        forged = tmp_path / "gefaelscht"
        forged.mkdir()
        (forged / "f1_evil.sh").write_text(f"644\n{cron}/x\n")
        shutil.rmtree(q / ".herkunft")
        (q / ".herkunft").symlink_to(forged, target_is_directory=True)
    monkeypatch.setattr(av, "QUARANTINE_DIR", str(q))
    if way == "neu":
        result = _run_new(_helper(tmp_path), "restore", "f1_evil.sh")
    else:
        result = _run_old(av.restore_command(str(q / "f1_evil.sh")))
    assert result == (5, av.QUARANTINE_DIR_UNSAFE + "\n")
    assert not Path(original).exists() and list(cron.iterdir()) == [] and (q / "f1_evil.sh").exists()


def _install(tmp_path: Path, route: str, package: str, bin_dir: Path) -> tuple[int, str]:
    av = _av()
    return (_run_old(av.INSTALL_COMMANDS[package], env_path=str(bin_dir)) if route == "direct"
            else _run_new(_helper(tmp_path, path=str(bin_dir)), "install", package))


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize(("package", "program", "version"), [
    ("clamav", "clamscan", "ClamAV 1.4.3"),
    ("lynis", "lynis", "3.1.4"),
])
def test_install_goes_on_when_the_apt_package_lists_cannot_be_refreshed(tmp_path, route, package, program, version):
    """Eine einzige unerreichbare Zusatzquelle lässt `apt-get update` mit 100 enden, etwa die Enterprise-Quelle eines
    Proxmox-Knotens ohne Abo. Mit den vorhandenen Listen lässt sich trotzdem installieren."""
    calls = tmp_path / "calls"
    apt = f'echo "$1" >> "{calls}"\n[ "$1" = update ] && exit 100\nexit 0\n'
    bin_dir = _stubs(tmp_path, {"apt-get": apt, program: f"echo '{version}'\n"})
    assert _install(tmp_path, route, package, bin_dir) == (0, f"{version}\n")
    assert calls.read_text().split() == ["update", "install"]


@pytest.mark.parametrize("route", ["direct", "helper"])
@pytest.mark.parametrize("update_code", [0, 1, 2])
def test_install_refreshes_the_apk_index_before_adding(tmp_path, route, update_code):
    """Ohne frischen Index sucht `apk add` Dateien, die der Spiegelserver nicht mehr hat; ein Index, der sich nicht laden
    lässt, verhindert die Installation aus dem vorhandenen nicht."""
    calls = tmp_path / "calls"
    apk = f'echo "$*" >> "{calls}"\n[ "$1" = update ] && exit {update_code}\nexit 0\n'
    bin_dir = _stubs(tmp_path, {"apk": apk, "clamscan": "echo 'ClamAV 1.4.3'\n"})
    assert _install(tmp_path, route, "clamav", bin_dir) == (0, "ClamAV 1.4.3\n")
    assert calls.read_text().splitlines() == ["update", "add clamav clamav-libunrar"]


_APK_SEARCH = """[ "$1 $2" = "search -e" ] || exit 1
{warning}case $3 in {found}) echo "$3-1.0-r0";; esac
exit {code}
"""
_APK_WARNING = "echo 'WARNING: updating and opening https://mirror.example/main: DNS: transient error' >&2\n"
_APT_CACHE = """if [ "$#" -eq 1 ]; then
    echo "Package files:"
    echo " 100 /var/lib/dpkg/status"
    echo "     release a=now"
    {sources}exit 0
fi
echo "$2:"
echo "  Installed: (none)"
case $2 in {found}) echo "  Candidate: 1.0";; *) echo "  Candidate: (none)";; esac
"""
_APT_SOURCES = 'echo " 500 http://deb.example/debian bookworm/main amd64 Packages"\n    '
_NOTHING = "__nichts__"


@pytest.mark.parametrize(("manager", "package", "found", "index", "expected"), [
    ("apk", "lynis", "clamav|clamav-libunrar", "ok", "no"),
    ("apk", "clamav", "clamav|clamav-libunrar", "ok", "yes"),
    ("apk", "clamav", "clamav", "ok", "no"),
    ("apk", "lynis", _NOTHING, "leer", "unknown"),
    ("apk", "clamav", _NOTHING, "leer", "unknown"),
    ("apk", "lynis", "clamav|clamav-libunrar", "teilweise", "unknown"),
    ("apk", "clamav", "clamav|clamav-libunrar", "teilweise", "yes"),
    ("apt-get", "lynis", "clamav|clamav-freshclam", "ok", "no"),
    ("apt-get", "clamav", "clamav|clamav-freshclam", "ok", "yes"),
    ("apt-get", "clamav", "clamav", "ok", "no"),
    ("apt-get", "lynis", _NOTHING, "leer", "unknown"),
    ("apt-get", "clamav", _NOTHING, "leer", "unknown"),
])
def test_install_facts_report_whether_the_package_sources_have_the_package(
    tmp_path, manager, package, found, index, expected,
):
    """Ein leerer Paketindex (Quellen unerreichbar) führt kein Paket: Das heißt „unbekannt“, nicht „gibt es nicht“."""
    av = _av()
    tools = {manager: "exit 0\n"}
    if manager == "apk":
        names = _NOTHING if index == "leer" else f"{found}|busybox"
        tools["apk"] = _APK_SEARCH.format(
            found=names, warning=_APK_WARNING if index != "ok" else "", code=1 if index == "leer" else 0,
        )
    else:
        tools["apt-cache"] = _APT_CACHE.format(found=found, sources="" if index == "leer" else _APT_SOURCES)
    bin_dir = _stubs(tmp_path, tools)
    (bin_dir / "awk").symlink_to(shutil.which("awk"))
    code, output = _run_old(av.INSTALL_FACTS_COMMANDS[package], env_path=str(bin_dir))
    shown = "apt" if manager == "apt-get" else manager
    assert (code, output) == (0, f"@@manager\n{shown}\n@@available\n{expected}\n@@end\n")
    reason = None
    if expected == "no":
        reason = av.PACKAGE_UNAVAILABLE_APT if manager == "apt-get" else av.PACKAGE_UNAVAILABLE
        if (manager, package) == ("apk", "lynis"):
            reason = av.LYNIS_NOT_FOR_ALPINE
    assert av.install_failure_reason(package, output) == reason
