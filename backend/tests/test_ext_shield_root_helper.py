"""Nodvard Shield: die nur lesenden Abfragen über das Hilfsskript `shield-root` (ab Version 2): `guard` (Einbruchschutz
und Datei-Wächter), `detect-templates` (Wächter-Vorlagen) und `refresh-packages` (Paketlisten der Update-Zentrale).

Ohne root-Anmeldung nimmt der Befehl zuerst das Hilfsskript, wenn es Byte für Byte das mitgelieferte ist (sha256) und sudo
es erlaubt, sonst den alten Weg. Ein verändertes oder veraltetes Skript läuft nie, auch nicht für `version`; ohne anderen
Weg sagt die Meldung, dass der Server neu eingerichtet werden muss. Das Skript muss genau dasselbe ausgeben wie der
bisherige Befehl: Das prüfen die Gleichlauf-Tests, die beide in derselben Umgebung (Attrappen im PATH) laufen lassen."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

EXT_DIR = Path(__file__).resolve().parents[2] / "extensions" / "shield"
SCRIPT = EXT_DIR / "root-helper" / "shield-root.sh"
FIXED_PATH = "PATH=/usr/sbin:/usr/bin:/sbin:/bin"
SH = shutil.which("sh") or "sh"

needs_sh = pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None, reason="braucht eine echte POSIX-Shell")


@pytest.fixture(autouse=True)
def _ext_shield_on_path(monkeypatch, tmp_path):
    """Die Erweiterung ist kein installiertes Paket: Pfad nur für diese Tests setzen und die Module danach vergessen.
    Das Hilfsskript liegt im Test nicht unter /usr/local/lib, sondern in `tmp_path`."""
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    from nodvard_deck_ext_shield import antivirus

    monkeypatch.setattr(antivirus, "HELPER", str(tmp_path / "shield-root"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


def _av():
    from nodvard_deck_ext_shield import antivirus

    return antivirus


def _ix():
    from nodvard_deck_ext_shield import intrusion

    return intrusion


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def _helper_copy(
    tmp_path: Path, bin_dir: Path, *, version: int | None = None, installed: bool = True, extra: str = ""
) -> Path:
    """Kopie des echten Skripts unter `antivirus.HELPER`, deren fester PATH zuerst auf die Attrappen zeigt; `extra` ist
    eine Zeile hinter dem Kopf."""
    helper = Path(_av().HELPER)
    text = _copy_text(bin_dir, version)
    if extra:
        text = text.replace("\n", f"\n{extra}\n", 1)
    helper.write_text(text)
    helper.chmod(0o755 if installed else 0o644)
    return helper


def _copy_text(bin_dir: Path, version: int | None) -> str:
    text = SCRIPT.read_text(encoding="ascii").replace(FIXED_PATH, f"PATH={bin_dir}:/usr/bin:/bin")
    text = text.replace("TMPRUN=/run\n", f"TMPRUN={bin_dir.parent}/run\n")
    if version is not None:
        text = re.sub(r"(?m)^HELPER_VERSION=\d+$", f"HELPER_VERSION={version}", text)
    return text


def _env(bin_dir: Path) -> dict[str, str]:
    return {"PATH": f"{bin_dir}:/usr/bin:/bin", "LC_ALL": "C"}


def _sh(command: str, bin_dir: Path, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([SH, "-c", command], capture_output=True, text=True, timeout=60, check=False, env=_env(bin_dir), cwd=cwd)


def _helper(helper: Path, bin_dir: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([SH, str(helper), *args], capture_output=True, text=True, timeout=60, check=False, env=_env(bin_dir), cwd=cwd)


# --- Der Befehl: erst das Hilfsskript, dann der alte Weg -----------------------------------------------------------


def test_the_command_tries_the_helper_first(monkeypatch):
    av = _av()
    from nodvard_sdk import root_helper_path

    monkeypatch.setattr(av, "HELPER", root_helper_path("shield"))
    cmd = av.via_helper(["guard", "/etc/passwd", "--", "/usr/bin/sudo"], "echo alt", version=2, required=False)
    path = "/usr/local/lib/nodvard-deck/shield-root"
    matches = f"[ -x {path} ] && [ \"$(sha256sum < {path} 2>/dev/null)\" = \"{av.HELPER_BUNDLED[1]}  -\" ]"
    assert av.helper_matches() == matches
    assert cmd == (
        "U=$(id -u 2>/dev/null) || U='!failed'; "
        "U=$(printf '%s\\n' \"$U\" | { R=; T=$(printf '\\t'); C=$(printf '\\r'); while IFS= read -r L; do "
        'L=${L#"${L%%[! "$T"]*}"}; L=${L%"${L##*[! "$T$C"]}"}; '
        '[ -z "$L" ] || R=$L; done; printf %s "$R"; }); '
        'case "$U" in !failed) ;; "") U="!empty";; *[!0-9]*) U="!invalid";; '
        '*) [ "${#U}" -le 10 ] || U="!invalid";; esac; '
        'if [ "$U" = 0 ]; then sh -c \'echo alt\'; '
        f"elif {matches} && [ \"$(sudo -n {path} version 2>/dev/null)\" -ge 2 ] 2>/dev/null; then "
        f"sudo -n {path} guard /etc/passwd -- /usr/bin/sudo; "
        "elif sudo -n true 2>/dev/null; then sudo -n sh -c 'echo alt'; "
        "else sh -c 'echo alt'; fi"
    )
    assert av.via_helper(["x"], "echo alt", version=2).endswith(
        f"else echo '@@noroot'; if [ -e {path} ] && ! {{ {matches}; }}; then if [ -r {path} ]; then "
        f"echo \"@@noroot-helper $(sed -n 's/^HELPER_VERSION=//p' {path} 2>/dev/null | head -n 1)\"; "
        "else echo '@@noroot-helper-unreadable'; fi; fi; "
        'case "$U" in !empty|!invalid|!failed) echo "@@noroot-uid ${U#!}";; esac; exit 126; fi'
    )


def test_the_module_compares_against_the_file_the_setup_brings():
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    version = re.search(r"(?m)^HELPER_VERSION=(\d+)$", SCRIPT.read_text(encoding="utf-8"))
    assert version is not None
    assert manifest["root_helper"]["version"] == int(version[1])
    assert _av().HELPER_BUNDLED == (manifest["root_helper"]["version"], hashlib.sha256(SCRIPT.read_bytes()).hexdigest())


@needs_sh
def test_inventory_uses_rpm_epoch_architecture_and_signature_tags(tmp_path):
    fmt = (r"ii \t%{NAME}\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\t%{SOURCERPM}"
           r"\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\t%{ARCH}\t%{RSAHEADER:pgpsig}\n")
    package = "ii \tbeispiel\t2:1.0-1\tbeispiel-1.0-1.src.rpm\t2:1.0-1\tx86_64\tRSA/SHA256"
    extra = f'''command() {{ [ "$*" = '-v rpm' ]; }}
rpm() {{
    [ "$#" -eq 3 ] && [ "$1:$2" = '-qa:--qf' ] && [ "$3" = {shlex.quote(fmt)} ] || return 1
    printf '%s\\n' {shlex.quote(package)}
}}
'''
    helper = _helper_copy(tmp_path, tmp_path, extra=extra)

    result = _helper(helper, tmp_path, "package-inventory")

    assert result.returncode == 0, result.stderr
    assert f"@@packages\n{package}\n@@end\n" in result.stdout


def test_helper_matches_uses_bundled_version_for_guard_package_paths():
    av = _av()
    assert av.HELPER_SCAN_VERSION == av.HELPER_QUICK_SCAN_VERSION == av.HELPER_WATCH_VERSION == 47
    assert av.HELPER_BUNDLED[0] == 49


def test_helper_matches_rejects_an_older_checksum_for_guard_package_paths():
    av = _av()
    assert av.HELPER_BUNDLED[1] in av.helper_matches()
    assert "0148c39140979ee17f94a9450823393e102976f63807798c23592c80fbe238a7" not in av.helper_matches()
    assert "69d049ca85508508864e8803bbb97b0234efcb45239e18d6f6b1f16ceb245da4" not in av.helper_matches()
    assert "4e13b1940b2887d11732025ea872b2e17948a6b7e6d7c62d1d8b5994095d8e93" not in av.helper_matches()


def test_helper_matches_uses_the_bundled_checksum_for_signature_setup():
    av = _av()
    assert hashlib.sha256(SCRIPT.read_bytes()).hexdigest() in av.helper_matches()
    assert "22006f963a63cb8dbbc20c99aacb795e28408d32c8f725ddbd82931c00da8b5e" not in av.helper_matches()
    assert "f78fb995db612a2b11a97dbc75d8e22a49b3bd676d4ff6f104b2ef0ffbec8b6f" not in av.helper_matches()
    assert "22710f104436034180793c20a5146d5b18ce1348b97bf01375f9a062c8d16758" not in av.helper_matches()
    assert "de2d78fd5bef7812109634e2a50c83cf8821fcbe34764aac59eb9f0321c733bc" not in av.helper_matches()


@needs_sh
@pytest.mark.parametrize("name", [
    "guard", "guard_owner_fds", "guard_ssh_tail", "refresh_packages", "fail2ban_config_write",
])
def test_helper_functions_keep_nested_blocks(name):
    text = _av()._helper_functions([name])
    assert text is not None
    done = subprocess.run([SH, "-n"], input=text, capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 0, done.stderr


@needs_sh
def test_extracted_helper_functions_have_complete_shell_syntax():
    names = [
        *_av()._QUARANTINE_FUNCTIONS, "restore", "guard", "guard_owner_fds", "guard_ssh_tail", "refresh_packages",
        "fail2ban_config_write", "scan_memory", "clamd_batch", "clamd_scan", "scan_cleanup", "scan_tmp", "scan_find",
        "scan_files", "scan_quick", "watch_clamd", "watch_run", "freshclam_once_cleanup",
    ]
    text = _av()._helper_functions(names)
    assert text is not None
    assert 'command=$1' not in text
    assert 'cmd=$1' not in text
    done = subprocess.run([SH, "-n"], input=text, capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("ending", ["}", ")"])
def test_helper_functions_end_after_nested_blocks(tmp_path, monkeypatch, ending):
    source = f'''first() {"{" if ending == "}" else "("}
{{
printf '%s\\n' before
}}
awk 'END {{
print "after"
}}
'
printf '%s\\n' finished
{ending} # ende
second() {{
echo second
}} # ende
[ "$#" -ge 1 ]||die "Unterbefehl fehlt"
'''
    script = tmp_path / "helper"
    script.write_text(source, encoding="ascii")
    av = _av()
    monkeypatch.setattr(av, "HELPER_FILE", script)
    first, rest = source.split("second()", 1)
    assert av._helper_functions(["first"]) == first
    assert av._helper_functions(["second", "first"]) == "second()" + rest.split('[ "$#"', 1)[0] + first
    assert av._helper_functions(["missing"]) is None
    script.write_text(source.replace(" # ende", "", 1), encoding="ascii")
    assert av._helper_functions(["first"]) is None
    script.write_text(source.replace(f"\n{ending} # ende\nsecond()", "\nsecond()"), encoding="ascii")
    assert av._helper_functions(["first"]) is None


def test_without_the_shipped_file_only_the_old_way_is_left(monkeypatch):
    av = _av()
    monkeypatch.setattr(av, "HELPER_BUNDLED", None)
    assert av.helper_matches() is None
    assert av.via_helper(["x"], "echo alt", version=2) == av.as_root("echo alt")
    # Ein Lauf, den das mitgelieferte Skript nicht kann, geht auch nie an ein Skript auf dem Server.
    monkeypatch.setattr(av, "HELPER_BUNDLED", (2, "0" * 64))
    assert av.via_helper(["x"], "echo alt", version=3, required=False) == av.as_root("echo alt", required=False)


@needs_sh
@pytest.mark.parametrize("kind", ["scan", "scan-clamd", "watch"])
def test_scans_with_helper_45_use_the_fallback(tmp_path, kind):
    av = _av()
    bin_dir, log = _routing_world(tmp_path, helper_version=45, full_rule=False)
    av.HELPER_BUNDLED = av._bundled_helper(Path(av.HELPER))
    version = {
        "scan": av.HELPER_SCAN_VERSION,
        "scan-clamd": av.HELPER_QUICK_SCAN_VERSION,
        "watch": av.HELPER_WATCH_VERSION,
    }[kind]

    done = _sh(av.via_helper([kind], "echo alt", version=version, required=False), bin_dir)

    assert done.returncode == 0 and done.stdout == "alt\n"
    assert log.read_text().splitlines() == ["sudo -n true"]


def test_the_needed_version_is_one_the_module_brings():
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    assert _av().HELPER_READ_VERSION <= manifest["root_helper"]["version"]


def test_guard_uses_the_bundled_helper():
    from nodvard_deck_ext_shield import guard

    assert guard.GUARD_HELPER_VERSION <= _av().HELPER_BUNDLED[0]
    assert f"-ge {guard.GUARD_HELPER_VERSION} ]" in guard.guard_as_root(None)


def test_the_commands_pass_the_deny_patterns():
    from nodvard_deck.core.deny_patterns import match_deny_patterns
    from nodvard_deck_ext_shield import guard, updates, watch_templates

    for cmd in (guard.guard_as_root(None), watch_templates.detect_command(), updates.status_command(refresh=True)):
        assert match_deny_patterns(cmd) is None, cmd


def test_a_trailing_newline_in_a_watched_file_is_dropped():
    """`re.match` mit `$` ließ `/etc/x\\n` durch; der Befehl brach dann mit einem Syntaxfehler ab."""
    ix = _ix()
    assert ix.guard_files(["/etc/x\n", "/etc/passwd", "/home/*/.ssh/authorized_keys"]) == ["/etc/passwd", "/home/*/.ssh/authorized_keys"]
    assert ix.guard_args(["/etc/passwd"]) == ["guard", "/etc/passwd", "--", *ix.WATCH_BINARIES]


def _routing_world(
    tmp_path: Path, *, helper_version: int | None, full_rule: bool, installed: bool = True, extra: str = "",
    uid: int = 1000,
):
    """`sudo` als Attrappe: erlaubt das Hilfsskript (mit `helper_version`) und, bei `full_rule`, `true` und `sh -c`.
    Als mitgeliefert gilt die Kopie mit Version 2 (`HELPER_BUNDLED`); jede andere Version oder `extra` ist ein anderer
    Inhalt. `None`: Version 2, aber sudo erlaubt das Skript nicht."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    log.write_text("")
    _stub(bin_dir / "id", f'if [ "$1" = -u ]; then echo {uid}; else exec /usr/bin/id "$@"; fi\n')
    _av().HELPER_BUNDLED = (2, hashlib.sha256(_copy_text(bin_dir, 2).encode("ascii")).hexdigest())
    helper = _helper_copy(tmp_path, bin_dir, version=helper_version or 2, installed=installed, extra=extra)
    allowed = "1" if helper_version is not None else ""
    full = "1" if full_rule else ""
    _stub(bin_dir / "sudo", f'''echo "sudo $*" >> "{log}"
[ "$1" = -n ] || exit 1
shift
case "$1" in
  {helper}) [ -n "{allowed}" ] || exit 1; shift; exec sh "{helper}" "$@";;
  true) [ -n "{full}" ];;
  sh) [ -n "{full}" ] || exit 1; exec "$@";;
  *) exit 1;;
esac
''')
    return bin_dir, log


@needs_sh
def test_with_a_fitting_helper_only_the_helper_runs(tmp_path):
    av = _av()
    bin_dir, log = _routing_world(tmp_path, helper_version=2, full_rule=False)
    _stub(bin_dir / "apt-get", "exit 0\n")
    done = _sh(av.via_helper(["refresh-packages"], "echo alt", version=2, required=True), bin_dir)
    assert done.returncode == 0 and "alt" not in done.stdout
    assert log.read_text().splitlines() == [f"sudo -n {av.HELPER} version", f"sudo -n {av.HELPER} refresh-packages"]


@needs_sh
@pytest.mark.parametrize(
    ("helper_version", "installed", "extra"),
    [(1, True, ""), (3, True, ""), (2, True, 'touch "$0.lief"'), (None, True, ""), (2, False, "")],
    ids=["alt", "neuer", "veraendert", "nicht-erlaubt", "nicht-ausfuehrbar"],
)
def test_otherwise_the_old_way_runs(tmp_path, helper_version, installed, extra):
    """Nur das mitgelieferte Skript wird gefragt (`version`), ein anderes läuft nie, auch nicht für die Version."""
    av = _av()
    bin_dir, log = _routing_world(tmp_path, helper_version=helper_version, full_rule=True, installed=installed, extra=extra)
    done = _sh(av.via_helper(["refresh-packages"], "echo alt", version=2, required=True), bin_dir)
    assert done.stdout.strip() == "alt"
    calls = log.read_text().splitlines()
    assert calls[-2:] == ["sudo -n true", "sudo -n sh -c echo alt"]
    assert (f"sudo -n {av.HELPER} version" in calls) == (helper_version is None)
    assert not Path(f"{av.HELPER}.lief").exists()


@needs_sh
def test_without_any_root_a_read_runs_as_the_user(tmp_path):
    av = _av()
    bin_dir, _ = _routing_world(tmp_path, helper_version=None, full_rule=False)
    assert _sh(av.via_helper(["x"], "echo als-benutzer", version=2, required=False), bin_dir).stdout.strip() == "als-benutzer"
    required = _sh(av.via_helper(["x"], "echo als-benutzer", version=2, required=True), bin_dir)
    assert (required.stdout.strip(), required.returncode) == (av.NO_ROOT, 126)
    assert av.no_root_message(required.stdout) == av.NO_ROOT_MESSAGE


@needs_sh
@pytest.mark.parametrize(
    ("helper_version", "extra", "what"),
    [
        (1, "", "ist veraltet (Version 1, Dashboard hat 2)"),
        (2, "# geaendert", "ist verändert (Version 2, anderer Inhalt)"),
        (3, "", "ist verändert oder neuer als dieses Dashboard"),
    ],
    ids=["alt", "veraendert", "neuer"],
)
def test_with_only_a_foreign_helper_the_message_asks_to_set_up_again(tmp_path, helper_version, extra, what):
    """Nur die enge Regel und ein Skript, das nicht das mitgelieferte ist: nicht „keine root-Rechte“, sondern der Hinweis
    auf das Skript mit „neu einrichten“."""
    av = _av()
    bin_dir, log = _routing_world(tmp_path, helper_version=helper_version, full_rule=False, extra=extra)
    done = _sh(av.via_helper(["refresh-packages"], "echo alt", version=2, required=True), bin_dir)
    assert done.returncode == 126 and done.stdout.split()[0] == av.NO_ROOT
    message = av.no_root_message(done.stdout)
    assert message.startswith(f"Das Hilfsskript auf dem Server {what}, darum fehlen die root-Rechte.")
    assert message.endswith("(Einrichtungsbefehl mit „Root-Rechte ohne Passwort“).")
    assert not any(av.HELPER in c for c in log.read_text().splitlines())


@needs_sh
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root darf jede Datei lesen")
def test_an_unreadable_helper_gets_its_own_marker_and_message(tmp_path):
    """Nur die enge Regel und ein Skript, das der Benutzer nicht lesen kann: Die Prüfsumme lässt sich nicht bilden, also
    weder „veraltet“ noch „verändert“, sondern eine eigene Kennung und ein eigener Satz."""
    av = _av()
    bin_dir, log = _routing_world(tmp_path, helper_version=2, full_rule=False)
    Path(av.HELPER).chmod(0)
    done = _sh(av.via_helper(["refresh-packages"], "echo alt", version=2, required=True), bin_dir)
    assert done.returncode == 126
    assert done.stdout.splitlines() == [av.NO_ROOT, av.NO_ROOT_HELPER_UNREADABLE]
    assert av.no_root_message(done.stdout).startswith("Das Hilfsskript auf dem Server lässt sich nicht lesen,")
    assert not any(av.HELPER in c for c in log.read_text().splitlines())


def test_helper_only_and_the_old_command_do_not_mix():
    av = _av()
    with pytest.raises(ValueError):
        av.via_helper(["version"], "echo alt", version=2, helper_only=True)
    with pytest.raises(ValueError):
        av.via_helper(["version"], None, version=2)


def test_helper_only_needs_a_shipped_helper_that_can_do_it(monkeypatch):
    av = _av()
    monkeypatch.setattr(av, "HELPER_BUNDLED", (2, "0" * 64))
    with pytest.raises(ValueError, match="mitgelieferte Hilfsskript"):
        av.via_helper(["version"], None, version=3, helper_only=True)
    monkeypatch.setattr(av, "HELPER_BUNDLED", None)
    with pytest.raises(ValueError, match="mitgelieferte Hilfsskript"):
        av.via_helper(["version"], None, version=2, helper_only=True)


def test_helper_only_has_no_old_way_in_the_command():
    av = _av()
    cmd = av.via_helper(["ban", "203.0.113.9", "my jail"], None, version=2, helper_only=True)
    assert "sh -c" not in cmd and "sudo -n true" not in cmd
    assert f"sudo -n {shlex.quote(av.HELPER)} ban 203.0.113.9 'my jail';" in cmd


@needs_sh
@pytest.mark.parametrize("uid", [1000, 0], ids=["benutzer", "root"])
def test_helper_only_runs_the_shipped_helper(tmp_path, uid):
    av = _av()
    bin_dir, log = _routing_world(tmp_path, helper_version=2, full_rule=True, uid=uid)
    done = _sh(av.via_helper(["version"], None, version=2, helper_only=True), bin_dir)
    assert (done.returncode, done.stdout) == (0, "2\n")
    sudo = [] if uid == 0 else [f"sudo -n {av.HELPER} version"] * 2
    assert log.read_text().splitlines() == sudo


@needs_sh
@pytest.mark.parametrize("route", ["direct", "helper", "helper-only"])
def test_banner_before_uid_does_not_send_root_through_sudo(tmp_path, route):
    av = _av()
    bin_dir, log = _routing_world(tmp_path, helper_version=None, full_rule=False, uid=0)
    _stub(bin_dir / "id", "printf 'Willkommen im LXC\\n0\\n'\n")
    command = {
        "direct": av.as_root("echo root"),
        "helper": av.via_helper(["version"], "echo root", version=2),
        "helper-only": av.via_helper(["version"], None, version=2, helper_only=True),
    }[route]
    done = _sh(command, bin_dir)
    assert (done.returncode, done.stdout) == (0, "2\n" if route == "helper-only" else "root\n")
    assert log.read_text() == ""


@needs_sh
@pytest.mark.parametrize("route", ["direct", "helper", "helper-only", "reboot"])
@pytest.mark.parametrize("output", ["0\\n", "Willkommen\\n \\t0\\r\\n \\t\\n"])
def test_root_without_awk_or_sudo_executes_the_action(tmp_path, route, output):
    av = _av()
    from nodvard_deck_ext_shield import patching, updates

    bin_dir, log = _routing_world(tmp_path, helper_version=None, full_rule=False, uid=0)
    (bin_dir / "sudo").unlink()
    for tool in ("sh", "sha256sum"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    _stub(bin_dir / "id", f"printf '{output}'\n")
    _stub(bin_dir / "shutdown", "echo root\n")
    command = {
        "direct": av.as_root("echo root"),
        "helper": av.via_helper(["version"], "echo root", version=2),
        "helper-only": av.via_helper(["version"], None, version=2, helper_only=True),
        "reboot": patching.reboot_as_root(updates.REBOOT_COMMAND),
    }[route]
    done = subprocess.run([SH, "-c", command], env={"PATH": str(bin_dir), "LC_ALL": "C"},
                          capture_output=True, text=True, timeout=10, check=False)
    assert (done.returncode, done.stdout, done.stderr) == (0, "2\n" if route == "helper-only" else "root\n", "")
    assert log.read_text() == ""


@needs_sh
@pytest.mark.parametrize("body,detail", [
    ("exit 0", "Ausgabe war leer"),
    ("echo vertraulicher-Banner; echo root", "keine gültige UID"),
    ("echo 0; exit 1", "mit einem Fehler beendet"),
])
@pytest.mark.parametrize("route", ["direct", "helper"])
def test_failed_uid_is_reported_without_running_the_command(tmp_path, body, detail, route):
    av = _av()
    bin_dir, _ = _routing_world(tmp_path, helper_version=None, full_rule=False)
    _stub(bin_dir / "id", body + "\n")
    command = av.as_root("echo ausgeführt") if route == "direct" else av.via_helper(["version"], "echo ausgeführt", version=2)
    done = _sh(command, bin_dir)
    message = av.no_root_message(done.stdout)
    assert done.returncode == 126 and "ausgeführt" not in done.stdout
    assert "id -u" in message and detail in message and "vertraulich" not in message


@needs_sh
@pytest.mark.parametrize("uid", [1000, 0], ids=["benutzer", "root"])
@pytest.mark.parametrize(
    ("helper_version", "installed", "extra"),
    [(1, True, ""), (3, True, ""), (2, True, 'touch "$0.lief"'), (2, False, "")],
    ids=["alt", "neuer", "veraendert", "nicht-ausfuehrbar"],
)
def test_helper_only_never_takes_the_old_way(tmp_path, uid, helper_version, installed, extra):
    av = _av()
    bin_dir, log = _routing_world(
        tmp_path, helper_version=helper_version, full_rule=True, installed=installed, extra=extra, uid=uid
    )
    done = _sh(av.via_helper(["version"], None, version=2, helper_only=True), bin_dir)
    assert done.returncode == 126 and done.stdout.splitlines()[0] == av.NO_ROOT
    assert av.no_root_message(done.stdout).startswith("Das Hilfsskript auf dem Server ")
    assert log.read_text() == ""
    assert not Path(f"{av.HELPER}.lief").exists()


@needs_sh
@pytest.mark.parametrize("uid", [1000, 0], ids=["benutzer", "root"])
def test_helper_only_names_a_missing_helper(tmp_path, uid):
    av = _av()
    bin_dir, log = _routing_world(tmp_path, helper_version=2, full_rule=True, uid=uid)
    Path(av.HELPER).unlink()
    done = _sh(av.via_helper(["version"], None, version=2, helper_only=True), bin_dir)
    assert (done.returncode, done.stdout.splitlines()) == (126, [av.NO_ROOT, av.NO_ROOT_HELPER_MISSING])
    assert av.no_root_message(done.stdout) == av.HELPER_MISSING_MESSAGE
    assert len(av.HELPER_MISSING_MESSAGE) <= 200
    assert log.read_text() == ""


@needs_sh
def test_helper_only_without_sudo_for_the_helper_says_no_root(tmp_path):
    av = _av()
    bin_dir, log = _routing_world(tmp_path, helper_version=None, full_rule=False)
    done = _sh(av.via_helper(["version"], None, version=2, helper_only=True), bin_dir)
    assert (done.returncode, done.stdout.splitlines()) == (126, [av.NO_ROOT])
    assert av.no_root_message(done.stdout) == av.NO_ROOT_MESSAGE
    assert log.read_text().splitlines() == [f"sudo -n {av.HELPER} version"]


def test_the_message_believes_only_a_plain_version_number():
    av = _av()
    unknown = "Das Hilfsskript auf dem Server ist verändert oder neuer als dieses Dashboard"
    for line in ("@@noroot-helper 8; rm -rf /", "@@noroot-helper ", "@@noroot-helper", "@@noroot-helper 99999"):
        assert av.no_root_message(f"@@noroot\n{line}\n").startswith(unknown), line
    assert av.no_root_message("@@noroot\n") == av.NO_ROOT_MESSAGE


def test_the_unreadable_marker_counts_only_as_a_line_of_its_own():
    av = _av()
    unreadable = av.no_root_message(f"{av.NO_ROOT}\n{av.NO_ROOT_HELPER_UNREADABLE}\n")
    assert unreadable.startswith("Das Hilfsskript auf dem Server lässt sich nicht lesen, darum fehlen die root-Rechte.")
    # Im Text einer anderen Zeile zählt die Kennung nicht, und sie ist kein `@@noroot-helper <Version>`.
    assert av.no_root_message(f"{av.NO_ROOT}\nx {av.NO_ROOT_HELPER_UNREADABLE}\n") == av.NO_ROOT_MESSAGE


@pytest.mark.parametrize("line", ["@@noroot-helper 1", "@@noroot-helper 2", "@@noroot-helper 9999", "@@noroot-helper", "@@noroot-helper-unreadable"])
def test_every_helper_message_fits_into_200_characters(line):
    """Anzeigen mit einer Zeile schneiden lange Meldungen ab, dann fehlt der Teil mit „neu einrichten“."""
    av = _av()
    av.HELPER_BUNDLED = (9999, "0" * 64)
    message = av.no_root_message(f"@@noroot\n{line}\n")
    assert len(message) <= 200 and "neu einrichten" in message


# --- Gleichlauf: das Skript gibt aus, was der alte Befehl ausgibt -----------------------------------------------------


def _guard_world(tmp_path: Path) -> tuple[Path, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    failure = _journal_row("Failed password for root from 203.0.113.9 port 22 ssh2", timestamp=1700000000)
    login = _journal_row("Accepted publickey for deck from 198.51.100.7 port 22 ssh2", timestamp=1700000001)
    _stub(bin_dir / "journalctl", f'''case " $* " in
        *" --since "*) printf '%s\\n' {shlex.join([failure, login])} ;;
        *) echo '1699800000 host systemd[1]: Started services' ;;
    esac
    ''')
    _stub(bin_dir / "fail2ban-client", '''case "$1 $2" in
  "ping ") echo pong;;
  "status ") printf "Status\\n|- Number of jail:\\t1\\n\\`- Jail list:\\tsshd\\n";;
  "status sshd") printf "Status for the jail: sshd\\n|- Currently banned:\\t1\\n";;
esac
''')
    _stub(bin_dir / "sshd", 'printf "port 22\\npermitrootlogin no\\nusepam yes\\npasswordauthentication no\\n"\n')
    _stub(bin_dir / "ss", 'printf "tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\\nNetid x\\n"\n')
    _stub(bin_dir / "docker", "exit 0\n")
    _stub(bin_dir / "cat", 'if [ "$1" = /proc/sys/net/ipv4/ip_local_port_range ]; then echo "32768 60999"; else exec /usr/bin/cat "$@"; fi\n')
    files_dir = tmp_path / "etc"
    (files_dir / "conf.d").mkdir(parents=True)
    for name in ("passwd", "conf.d/a.conf", "conf.d/b.conf"):
        (files_dir / name).write_text(name + "\n")
    patterns = [str(files_dir / "passwd"), str(files_dir / "conf.d" / "*.conf"), str(files_dir / "fehlt"), str(files_dir / "leer" / "*")]
    return bin_dir, patterns


@needs_sh
def test_guard_gives_the_same_output_as_the_old_command(tmp_path):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    helper = _helper_copy(tmp_path, bin_dir)
    old = _sh(ix.guard_command(patterns), bin_dir, cwd=tmp_path)
    new = _helper(helper, bin_dir, *ix.guard_args(patterns), cwd=tmp_path)
    assert new.returncode == 0, new.stderr
    assert new.stdout == old.stdout
    assert not ix.parse_guard(new.stdout).containers_unavailable
    # Nicht nur leere Abschnitte: Die Attrappen und Dateien kommen wirklich an.
    for expected in ("Failed password for root", "running", "@@jail sshd", "permitrootlogin no", "0.0.0.0:22"):
        assert expected in new.stdout, expected
    assert str(tmp_path / "etc/conf.d/b.conf") in ix.parse_guard(new.stdout).files


@needs_sh
@pytest.mark.parametrize("collector", ["command", "helper"])
def test_guard_round_trips_watched_file_with_line_break(tmp_path, collector):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    watched = tmp_path / "etc/conf.d/two\nwords.conf"
    watched.write_text("example")
    done = _guard_with_proc(tmp_path, bin_dir, patterns, collector)
    assert done.returncode == 0, done.stderr
    assert ix.guard_complete(done.stdout)
    entry = ix.parse_guard(done.stdout).files[str(watched)]
    assert entry.sha256 == hashlib.sha256(b"example").hexdigest()


@needs_sh
@pytest.mark.parametrize("collector", ["command", "helper"])
def test_guard_filename_cannot_inject_report_sections(tmp_path, collector):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    watched = tmp_path / "etc/conf.d/name\n@@uid\n1234\n@@end\n@@files\r.conf"
    watched.write_text("example")
    done = _guard_with_proc(tmp_path, bin_dir, patterns, collector)
    assert done.returncode == 0, done.stderr
    assert ix.guard_complete(done.stdout)
    assert done.stdout.splitlines().count("@@uid") == 1
    assert done.stdout.splitlines().count("@@end") == 1
    assert ix.parse_guard(done.stdout).files[str(watched)].sha256 == hashlib.sha256(b"example").hexdigest()


@needs_sh
@pytest.mark.parametrize("collector", ["command", "helper"])
@pytest.mark.parametrize(("resolved", "package_path"), [
    ("/usr/bin/ls", "/bin/ls"), ("/usr/bin/ps", "/bin/ps"), ("/usr/bin/ss", "/bin/ss"),
    ("/usr/bin/su", "/bin/su"), ("/usr/bin/login", "/bin/login"), ("/usr/sbin/cron", "/sbin/cron"),
    ("/bin/ls", "/usr/bin/ls"), ("/sbin/cron", "/usr/sbin/cron"),
])
@pytest.mark.parametrize("state", ["unchanged", "changed", "other-file", "changed-mode"])
def test_guard_checks_merged_usr_package_paths(tmp_path, monkeypatch, collector, resolved, package_path, state):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    program = tmp_path / "program"
    program.write_bytes(b"original")
    info = tmp_path / "info"
    info.mkdir()
    checksum = hashlib.md5(program.read_bytes()).hexdigest()
    (info / "test-package.md5sums").write_text(f"{checksum}  {package_path.lstrip('/')}\n")
    if state == "changed":
        program.write_bytes(b"modified")
    elif state == "changed-mode":
        program.chmod(0o4755)
    alias_target = "/opt/other" if state == "other-file" else resolved
    _stub(bin_dir / "readlink", f'''case "$2" in
  {package_path}) printf '%s\\n' '{alias_target}';;
  {program}) printf '%s\\n' '{resolved}';;
  *) exec /usr/bin/readlink "$@";;
esac
''')
    _stub(bin_dir / "dpkg", f'''[ "$1" = -S ] || exit 1
shift
status=0
for query do
  if [ "$query" = '{package_path}' ]; then
    printf '%s\\n' 'test-package: {package_path}'
  else
    status=1
  fi
done
exit "$status"
''')
    monkeypatch.setattr(ix, "WATCH_BINARIES", [str(program)])
    if collector == "command":
        done = _sh(ix.guard_command(patterns).replace("/var/lib/dpkg/info", str(info)), bin_dir)
    else:
        helper = _helper_copy(tmp_path, bin_dir)
        helper.write_text(helper.read_text().replace("/var/lib/dpkg/info", str(info)))
        done = _helper(helper, bin_dir, *ix.guard_args(patterns))
    assert done.returncode == 0, done.stderr
    assert ix.guard_complete(done.stdout)
    expected = {"unchanged": "pkg-ok", "changed": "pkg-mismatch", "other-file": "-", "changed-mode": "pkg-ok"}
    files = ix.parse_guard(done.stdout).files
    entry = files[str(program)]
    assert entry.verify == expected[state]
    if state == "changed-mode":
        assert entry.mode == "4755"
        accepted = {str(program): {**ix.file_entry_dict(entry), "mode": "755"}}
        [change] = ix.diff_files(accepted, {str(program): entry})
        assert change.severity == "warning"
        assert not change.auto_accept


def _guard_with_proc(tmp_path, bin_dir, patterns, collector):
    ix = _ix()
    def fake_proc(text):
        return text.replace("/proc/$p", f"{tmp_path}/proc/$p").replace("/proc/net/$table", f"{tmp_path}/net/$table")

    if collector == "command":
        return _sh(fake_proc(ix.guard_command(patterns)), bin_dir)
    helper = _helper_copy(tmp_path, bin_dir)
    helper.write_text(fake_proc(helper.read_text()))
    return _helper(helper, bin_dir, *ix.guard_args(patterns))


@needs_sh
@pytest.mark.parametrize("collector", ["command", "helper"])
def test_guard_reports_a_failed_port_scan(tmp_path, collector):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "ss", "exit 1\n")
    done = _guard_with_proc(tmp_path, bin_dir, patterns, collector)
    assert done.returncode == 0, done.stderr
    assert ix.guard_complete(done.stdout)
    snap = ix.parse_guard(done.stdout)
    assert snap.ports_unavailable and snap.failed_total == 1


@needs_sh
@pytest.mark.parametrize("collector", ["command", "helper"])
@pytest.mark.parametrize("same_socket", [False, True])
@pytest.mark.parametrize("port_probe", ["no_header", "extended", "plain"])
def test_guard_checks_the_socket_inode_before_assigning_a_pid(tmp_path, collector, same_socket, port_probe):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    container_id = "a" * 64
    owner = tmp_path / "proc/201"
    owner.mkdir(parents=True)
    (owner / "cgroup").write_text("0::/user.slice\n")
    socket = 'tcp LISTEN 0 128 0.0.0.0:45001 0.0.0.0:* users:(("python3",pid=201,fd=3))'
    net = tmp_path / "net"
    net.mkdir()
    (net / "tcp").write_text(
        "  sl  local_address rem_address   st  tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 00000000:AFC9 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 1001\n"
    )
    _stub(bin_dir / "ss", f'''case "$*" in
  '-H -tulnpe') [ '{port_probe}' = no_header ] || exit 1; echo '{socket} ino:1001 sk:1';;
  '-tulnpe') [ '{port_probe}' = extended ] || exit 1; printf '%s\\n' 'Netid State Recv-Q Send-Q Local Peer Process' '{socket} ino:1001 sk:1';;
  '-tulnp') printf '%s\\n' 'Netid State Recv-Q Send-Q Local Peer Process' '{socket}';;
  *) exit 1;;
esac
''')
    _stub(bin_dir / "docker", f'''case "$1" in
  ps) echo {container_id};;
  inspect)
    printf '0::/docker/{container_id}\\n' > '{owner / "cgroup"}'
    echo '{container_id}|/homeassistant|ghcr.io/home-assistant/home-assistant:stable|host|201';;
esac
''')
    inode = 1001 if same_socket else 1002
    _stub(bin_dir / "readlink", f'if [ "$1" = fd/3 ]; then echo "socket:[{inode}]"; else exec /usr/bin/readlink "$@"; fi\n')
    done = _guard_with_proc(tmp_path, bin_dir, patterns, collector)
    assert done.returncode == 0, done.stderr
    [port] = ix.parse_guard(done.stdout).ports
    assert port.port == 45001 and port.process == "python3"
    assert port.container_id == (container_id if same_socket else None)
    assert bool(port.socket_ids - {None}) == same_socket


@needs_sh
@pytest.mark.parametrize("collector", ["command", "helper"])
def test_guard_reads_descriptors_only_from_the_socket_owner_list(tmp_path, collector):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    owner = tmp_path / "proc/201"
    owner.mkdir(parents=True)
    (owner / "cgroup").write_text("0::/user.slice\n")
    _stub(bin_dir / "ss", '''printf '%s\\n' \
      'tcp LISTEN 0 128 0.0.0.0:45001 0.0.0.0:* users:(("worker(2)",pid=201,fd=3)) ino:1001 sk:1 note:(pid=201,fd=4)' \
      'tcp LISTEN 0 128 0.0.0.0:45002 0.0.0.0:* ino:1002 sk:2'
''')
    _stub(bin_dir / "readlink", '''case "$1" in
  fd/3) echo 'socket:[1001]';;
  fd/4) echo 'socket:[1002]';;
  *) exec /usr/bin/readlink "$@";;
esac
''')
    done = _guard_with_proc(tmp_path, bin_dir, patterns, collector)
    assert done.returncode == 0, done.stderr
    assert [row for row in done.stdout.splitlines() if row.startswith("fd|")] == ["fd|201|3|1001"]
    assert [port.port for port in ix.parse_guard(done.stdout).ports] == [45001, 45002]


@needs_sh
@pytest.mark.parametrize("collector", ["command", "helper"])
@pytest.mark.parametrize(
    "second_scan", ["new_listener", "late_restart", "missing_cgroup", "missing_fd", "empty", "same_listener", "failed"],
)
def test_guard_rechecks_sockets_after_their_owner_exits(tmp_path, collector, second_scan):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    container_id = "a" * 64
    old = 'tcp LISTEN 0 128 0.0.0.0:45001 0.0.0.0:* users:(("python3",pid=201,fd=3)) ino:1001 sk:1'
    new = 'tcp LISTEN 0 128 0.0.0.0:45002 0.0.0.0:* users:(("python3",pid=202,fd=3)) ino:1002 sk:2'
    old_cgroup = tmp_path / "proc/201/cgroup"
    vanished = tmp_path / "owner-vanished"
    _stub(bin_dir / "readlink", f'''if [ "$1" = fd/3 ]; then
  if [ "$PWD" = '{old_cgroup.parent}' ] && [ -f '{vanished}' ]; then exit 1; fi
  echo "socket:[1002]"
else
  exec /usr/bin/readlink "$@"
fi
''')
    for pid in (201, 202):
        cgroup = tmp_path / f"proc/{pid}/cgroup"
        cgroup.parent.mkdir(parents=True)
        cgroup.write_text(f"0::/docker/{container_id}\n")
    if second_scan == "missing_fd":
        (old_cgroup.parent / "fd").mkdir()
    retry = {
        "new_listener": f"echo '{new}'", "late_restart": f"echo '{new}'",
        "missing_cgroup": f"echo '{new}'", "missing_fd": f"echo '{new}'", "empty": "exit 0",
        "same_listener": f"echo '{old}'", "failed": "exit 1",
    }[second_scan]
    calls = tmp_path / "ss.calls"
    _stub(bin_dir / "ss", f'''echo "$1" >>'{calls}'
if [ ! -f '{vanished}' ]; then
  echo '{old}'
else
  {retry}
fi
''')
    _stub(bin_dir / "docker", f'''case "$1" in
  ps) echo {container_id};;
  inspect)
    pid=202
    if [ ! -f '{vanished}' ]; then
      touch '{vanished}'
      case '{second_scan}' in
        missing_fd) ;;
        missing_cgroup) rm '{old_cgroup}';;
        *) rm '{old_cgroup}'; rmdir '{old_cgroup.parent}';;
      esac
      if [ '{second_scan}' = late_restart ]; then pid=201; fi
    fi
    echo "{container_id}|/homeassistant|ghcr.io/home-assistant/home-assistant:stable|host|$pid";;
esac
''')
    done = _guard_with_proc(tmp_path, bin_dir, patterns, collector)
    assert done.returncode == 0, done.stderr
    assert ix.guard_complete(done.stdout)
    assert old_cgroup.exists() == (second_scan == "missing_fd")
    expected_calls = ["-H", "-H", "-tulnpe", "-tulnp"] if second_scan == "failed" else ["-H", "-H"]
    assert calls.read_text().splitlines() == expected_calls
    snap = ix.parse_guard(done.stdout)
    if second_scan in {"new_listener", "late_restart", "missing_cgroup", "missing_fd"}:
        [port] = snap.ports
        assert (port.port, port.container_id) == (45002, container_id)
    else:
        assert snap.ports == []
        assert snap.ports_unavailable == (second_scan != "empty")


@needs_sh
@pytest.mark.parametrize("collector", ["command", "helper"])
@pytest.mark.parametrize("second_owner", ["container", "foreign", "multiline"])
def test_guard_collects_every_owner_of_a_shared_listener(tmp_path, collector, second_owner):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    container_id = "a" * 64
    fmt = "{{.Id}}|{{.Name}}|{{.Config.Image}}|{{.HostConfig.NetworkMode}}|{{.State.Pid}}"
    _stub(bin_dir / "docker", f'''case "$1" in
  ps) echo {container_id};;
  inspect)
    [ "$5" = '{fmt}' ] || exit 1
    echo '{container_id}|/homeassistant|ghcr.io/home-assistant/home-assistant:stable|host|100';;
esac
''')
    proc_dir = tmp_path / "proc"
    listener_group = f"/docker/{container_id}"
    second_group = f"{listener_group}/workers" if second_owner == "container" else f"/user.slice/ha-{container_id}.service"
    if second_owner == "multiline":
        second_group += f"\n0::{listener_group}"
    for pid, group in ((100, listener_group), (201, listener_group), (202, second_group)):
        (proc_dir / str(pid)).mkdir(parents=True)
        (proc_dir / str(pid) / "cgroup").write_text(f"0::{group}\n")
    keys = []
    for port, pids in ((45001, (201, 202)), (45002, (202, 201))):
        owners = ",".join(f'("python3",pid={pid},fd=3)' for pid in pids)
        socket = f"tcp LISTEN 0 128 0.0.0.0:{port} 0.0.0.0:* users:({owners}) uid:1000 ino:1001 sk:1"
        _stub(bin_dir / "ss", f"printf '%s\\n' '{socket}'\n")
        _stub(bin_dir / "readlink", 'if [ "$1" = fd/3 ]; then echo "socket:[1001]"; else exec /usr/bin/readlink "$@"; fi\n')
        done = _guard_with_proc(tmp_path, bin_dir, patterns, collector)
        assert done.returncode == 0, done.stderr
        keys.append([p.key for p in ix.parse_guard(done.stdout).ports])
    assert keys == ([["tcp/dyn/home-assistant/homeassistant"]] * 2 if second_owner == "container"
                    else [["tcp/45001/python3"], ["tcp/45002/python3"]])


@needs_sh
@pytest.mark.parametrize("collector", ["command", "helper"])
@pytest.mark.parametrize("stalled", ["ps", "inspect"])
def test_guard_completes_when_docker_stalls(tmp_path, collector, stalled):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    real_timeout = shutil.which("timeout", path="/usr/bin:/bin")
    if real_timeout is None:
        pytest.skip("braucht timeout")
    _stub(bin_dir / "timeout", f'shift 3\nexec {real_timeout} -k 1 0.5 "$@"\n')
    container_id = "a" * 64
    calls = tmp_path / "docker.calls"
    _stub(bin_dir / "docker", f'''echo "$1" >>'{calls}'
case "$1" in
  ps) echo {container_id};;
  inspect) echo '{container_id}|/homeassistant|ghcr.io/home-assistant/home-assistant:stable|host|100';;
esac
if [ "$1" = {stalled} ]; then exec sleep 2; fi
''')
    helper = _helper_copy(tmp_path, bin_dir)
    done = (_sh(ix.guard_command(patterns), bin_dir) if collector == "command"
            else _helper(helper, bin_dir, *ix.guard_args(patterns)))
    assert done.returncode == 0, done.stderr
    assert ix.guard_complete(done.stdout)
    assert calls.read_text().splitlines() == (["ps"] if stalled == "ps" else ["ps", "inspect"])
    snap = ix.parse_guard(done.stdout)
    assert ix._sections(done.stdout)["containers"] == ["!unavailable"]
    assert snap.containers_unavailable
    assert snap.failed_total == 1
    assert [p.port for p in snap.ports] == [22]
    assert str(tmp_path / "etc/passwd") in snap.files


@needs_sh
@pytest.mark.parametrize("lowercase", [False, True], ids=["camelcase", "kleinbuchstaben"])
def test_guard_reads_sshd_config(tmp_path, lowercase):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    config = (
        "Port 2222\nPermitRootLogin yes\nPasswordAuthentication yes\nPermitEmptyPasswords no\n"
        "PubkeyAuthentication yes\nMaxAuthTries 3\nX11Forwarding no\nKbdInteractiveAuthentication no\nUsePAM yes\n"
    )
    if lowercase:
        config = config.lower()
    _stub(bin_dir / "sshd", f"cat <<'EOF'\n{config}EOF\nprintf 'sshd: warning\\n' >&2\n")
    helper = _helper_copy(tmp_path, bin_dir)
    for done in (_sh(ix.guard_command(patterns), bin_dir), _helper(helper, bin_dir, *ix.guard_args(patterns))):
        assert done.returncode == 0, done.stderr
        snap = ix.parse_guard(done.stdout)
        assert snap.sshd == {
            "port": "2222", "permitrootlogin": "yes", "passwordauthentication": "yes", "permitemptypasswords": "no",
            "pubkeyauthentication": "yes", "maxauthtries": "3", "x11forwarding": "no", "kbdinteractiveauthentication": "no",
        }
        assert [f.key for f in snap.ssh_findings] == ["permitrootlogin", "passwordauthentication"]
        assert snap.sshd_error is None
        assert ix.guard_complete(done.stdout)


@needs_sh
def test_guard_keeps_sshd_stderr_separate(tmp_path):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "id", "echo 0\n")
    _stub(bin_dir / "sshd", "printf 'sshd: no hostkeys available -- exiting.\nPort 2222\n@@uid\n1000\n' >&2\nexit 1\n")
    helper = _helper_copy(tmp_path, bin_dir)
    helper.write_text(helper.read_text().replace("/usr/sbin/sshd -T", "sshd -T"))
    command = ix.guard_command(patterns).replace("/usr/sbin/sshd -T", "sshd -T")
    for done in (_sh(command, bin_dir), _helper(helper, bin_dir, *ix.guard_args(patterns))):
        assert done.returncode == 0, done.stderr
        snap = ix.parse_guard(done.stdout)
        assert snap.sshd == {} and snap.ssh_findings == []
        assert snap.sshd_error == "sshd: no hostkeys available -- exiting. Port 2222 @@uid 1000"
        assert snap.is_root
        assert ix.guard_complete(done.stdout)


@needs_sh
@pytest.mark.parametrize("partial", [False, True])
def test_guard_rejects_failed_sshd_output(tmp_path, partial):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    output = "printf 'port 2222\\n'; " if partial else ""
    _stub(bin_dir / "sshd", output + "printf 'Invalid configuration\\n' >&2; exit 1\n")
    helper = _helper_copy(tmp_path, bin_dir)
    for done in (_sh(ix.guard_command(patterns), bin_dir), _helper(helper, bin_dir, *ix.guard_args(patterns))):
        assert done.returncode == 0, done.stderr
        snap = ix.parse_guard(done.stdout)
        assert snap.sshd == {} and snap.ssh_findings == []
        assert "Invalid configuration" in snap.sshd_error
        assert ix.guard_complete(done.stdout)


@needs_sh
@pytest.mark.parametrize("as_root", [False, True])
def test_guard_names_the_missing_runtime_directory(tmp_path, as_root):
    """Mit Hilfsskript und bei Anmeldung als root ohne: gleiche Meldung, und der Ordner bleibt, wie er ist."""
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    runtime = tmp_path / "run/sshd"
    _stub(bin_dir / "sshd", f"[ -d '{runtime}' ] || {{ echo 'Missing privilege separation directory: /run/sshd' >&2; exit 255; }}\n")
    if as_root:
        done = subprocess.run(["sh", "-c", ix.guard_command(patterns)], capture_output=True, text=True, timeout=60,
                              check=False, env={"PATH": f"{bin_dir}:/usr/bin:/bin", "LC_ALL": "C"})
    else:
        done = _helper(_helper_copy(tmp_path, bin_dir), bin_dir, *ix.guard_args(patterns))
    assert ix.parse_guard(done.stdout).sshd_error == ix.SSHD_RUNTIME_MISSING
    assert not runtime.exists()


@needs_sh
def test_guard_explains_empty_sshd_output(tmp_path):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "sshd", "exit 0\n")
    helper = _helper_copy(tmp_path, bin_dir)
    for done in (_sh(ix.guard_command(patterns), bin_dir), _helper(helper, bin_dir, *ix.guard_args(patterns))):
        snap = ix.parse_guard(done.stdout)
        assert snap.sshd == {}
        assert snap.sshd_error == "Die Ausgabe von sshd -T war leer."
        assert ix.guard_complete(done.stdout)


@pytest.mark.parametrize("config", ["", "port 22\n"])
def test_sshd_error_reaches_the_view(config):
    from nodvard_deck_ext_shield.guard import Guard

    reason = "sshd: no hostkeys available -- exiting."
    snap = _ix().parse_guard(f"@@sshd\n{config}@@sshderror\n!{reason}\n!second line\n@@end\n")
    expected = None if config else f"{reason} second line"
    assert snap.sshd_error == expected
    view = Guard(None, None)._view(snap, {}, {}, {})
    assert view["ssh_error"] == expected
    assert view["ssh_findings"] == ([] if config else None)


def test_sshd_error_keeps_each_line_once():
    snap = _ix().parse_guard(
        "@@sshd\n@@sshderror\n!sshd: unexpected error\n!missing configuration\n"
        "!sshd: unexpected error\n@@end\n"
    )
    assert snap.sshd_error == "sshd: unexpected error missing configuration"


def test_sshd_error_is_short():
    snap = _ix().parse_guard("@@sshderror\n!" + "x" * 500 + "\n@@end\n")
    assert snap.sshd_error == "x" * 300


@needs_sh
@pytest.mark.parametrize("extra", [0, 3])
def test_guard_keeps_twenty_thousand_journal_lines(tmp_path, extra):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", rf"""case " $* " in
    *" --until "*) echo '1699800000 host systemd[1]: Started services'; exit 0 ;;
esac
awk -v extra={extra} 'BEGIN {{
        for (i = 0; i < 20000 + extra; i++) {{
            ip = i < extra ? "::2" : "::"
            printf "{{\"MESSAGE\":\"Invalid user u from %s\",\"SYSLOG_IDENTIFIER\":\"sshd\",\"__REALTIME_TIMESTAMP\":\"%d000000\"}}\n", ip, 70000000 + i
        }}
    }}'
    """)
    helper = _helper_copy(tmp_path, bin_dir)
    for done in (_sh(ix.guard_command(patterns), bin_dir), _helper(helper, bin_dir, *ix.guard_args(patterns))):
        assert done.returncode == 0, done.stderr
        snap = ix.parse_guard(done.stdout)
        assert set(snap.failures) == {"::"}
        assert snap.failed_total == 20_000
        assert snap.failures["::"].last_ts == 70019999 + extra
        assert snap.ssh_window_uncertain is bool(extra)


@needs_sh
@pytest.mark.parametrize("old_journalctl", [False, True], ids=["aktuell", "ohne-output-fields"])
def test_guard_keeps_realistic_journal_rows_within_the_byte_budget(tmp_path, old_journalctl):
    bin_dir, patterns = _guard_world(tmp_path)
    record = json.dumps({
        "__CURSOR": "s=" + "a" * 32 + ";i=1732;b=" + "b" * 32 + ";m=75bcd15;t=65efe7c320000;x=1234567890abcdef",
        "__MONOTONIC_TIMESTAMP": "123456789",
        "_BOOT_ID": "b" * 32,
        "__REALTIME_TIMESTAMP": "1792977200000000",
        "SYSLOG_IDENTIFIER": "sshd-session",
        "_SYSTEMD_UNIT": "ssh.service",
        "MESSAGE": "Failed password for guest from 192.0.2.1 port 43123 ssh2",
    })
    reject_output_fields = 'case "$*" in *--output-fields=*) exit 1 ;; esac' if old_journalctl else ":"
    _stub(bin_dir / "journalctl", f'''
case " $* " in
    *" --until "*) echo '1699800000 host systemd[1]: Started services'; exit 0 ;;
    *" --since "*" -o json "*) ;;
    *) exit 1 ;;
esac
{reject_output_fields}
awk -v record={shlex.quote(record)} 'BEGIN {{ for (i = 0; i < 10000; i++) print record }}'
''')
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        snap = _ix().parse_guard(done.stdout)
        assert snap.ssh_log_found
        assert snap.failed_total == 10_000
        assert not snap.ssh_window_uncertain


@needs_sh
@pytest.mark.parametrize("source", ["journal", "files"])
def test_guard_bounds_ssh_output_without_losing_other_checks(tmp_path, source):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    if source == "journal":
        _stub(bin_dir / "journalctl", r"""awk 'BEGIN {
            for (i = 0; i < 20000; i++)
                printf "{\"MESSAGE\":\"Failed password for root from 192.0.2.1 port 22 %180s\",\"SYSLOG_IDENTIFIER\":\"sshd\",\"__REALTIME_TIMESTAMP\":\"1792894200000000\"}\n", ""
        }'
        """)
    else:
        _stub(bin_dir / "journalctl", "exit 1\n")
        for name in ("auth.log", "secure"):
            (tmp_path / name).write_text(
                f"2026-10-25T02:25:00+0100 host sshd[1]: Failed password for root from 192.0.2.1 port 22 {'x' * 180}\n"
                * 20_000
            )
        _guard_stub_date(bin_dir, "echo +0100")
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        assert len(done.stdout) < ix.MAX_GUARD_OUTPUT_CHARS
        assert ix.guard_complete(done.stdout)
        snap = ix.parse_guard(done.stdout)
        assert 0 < snap.failed_total < 20_000
        assert snap.ssh_window_uncertain
        assert snap.fail2ban == "running"
        assert len(snap.ports) == 1
        assert patterns[0] in snap.files


def _guard_with_auth_logs(tmp_path, bin_dir, patterns):
    ix = _ix()
    command = ix.guard_command(patterns).replace("/var/log/", f"{tmp_path}/")
    helper = _helper_copy(tmp_path, bin_dir)
    helper.write_text(helper.read_text().replace("/var/log/", f"{tmp_path}/"))
    yield _sh(command, bin_dir)
    yield _helper(helper, bin_dir, *ix.guard_args(patterns))


def _guard_stub_date(bin_dir, offset_probe="exit 1"):
    _stub(bin_dir / "date", f"""case "$*" in
        +%s) echo 1792977300 ;;
        *1792890900*%S%z) echo 2026-10-25T02:15:00+0100 ;;
        *1792977300*%S%z) echo 2026-10-26T02:15:00+0100 ;;
        '-d @'*' +%z') {offset_probe} ;;
        *) exit 1 ;;
    esac
    """)


@needs_sh
@pytest.mark.parametrize("probe", ["lookback", "midpoint"])
def test_guard_excludes_ambiguous_entries_when_offset_search_fails(tmp_path, probe):
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", "exit 1\n")
    if probe == "lookback":
        _guard_stub_date(bin_dir)
    else:
        _guard_stub_date(bin_dir, 'if [ "$2" = @1792804500 ]; then echo +0200; else exit 1; fi')
    (tmp_path / "auth.log").write_text(
        "Oct 25 02:45:00 host sshd[1]: Failed password for root from 192.0.2.1 port 22 ssh2\n"
        "2026-10-25T02:45:00+0100 host sshd[1]: Failed password for root from 192.0.2.2 port 22 ssh2\n"
    )
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        snap = _ix().parse_guard(done.stdout)
        assert set(snap.failures) == {"192.0.2.2"}
        assert snap.ssh_window_uncertain and snap.ssh_window_error is None


@needs_sh
@pytest.mark.parametrize(("journal", "auth_readable"), [
    ("missing", False), ("missing", True), ("failed-with-output", False),
    ("system", False), ("user-only", False), ("user-only", True),
])
def test_guard_distinguishes_unreadable_logs_from_empty_logs(tmp_path, journal, auth_readable):
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", {
        "missing": "exit 1\n",
        "failed-with-output": (
            "printf %s " + shlex.quote(_journal_row("Failed password for guest from 192.0.2.1 port 43123 ssh2"))
            + "\nexit 1\n"
        ),
        "system": """case " $* " in
    *" --since "*) exit 0 ;;
    *" --system "*) echo "1792977299 host systemd[1]: Started service" ;;
    *) exit 1 ;;
esac
""",
        "user-only": """case " $* " in
    *" --system "*) exit 0 ;;
    *" -t "*) exit 0 ;;
    *) echo "1792977299 host systemd[1234]: Started user service" ;;
esac
""",
    }[journal])
    _guard_stub_date(bin_dir, "echo +0100")
    if auth_readable:
        (tmp_path / "auth.log").touch()
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        snap = _ix().parse_guard(done.stdout)
        assert bool(snap.ssh_window_error) == (journal != "system" and not auth_readable)
        assert snap.ssh_log_found is (journal == "system" or auth_readable)
        assert not snap.ssh_window_uncertain
        assert snap.failed_total == 0
        assert snap.fail2ban == "running"


@needs_sh
@pytest.mark.parametrize("match", [
    "SYSLOG_IDENTIFIER=sshd", "SYSLOG_IDENTIFIER=sshd-session", "SYSLOG_IDENTIFIER=sshd-auth",
    "_SYSTEMD_UNIT=ssh.service", "_SYSTEMD_UNIT=sshd.service",
])
def test_guard_reads_ssh_journal_identifiers_and_units(tmp_path, match):
    bin_dir, patterns = _guard_world(tmp_path)
    calls = tmp_path / "journal-args"
    key, value = match.split("=", 1)
    program = value if key == "SYSLOG_IDENTIFIER" else "openssh"
    unit = value if key == "_SYSTEMD_UNIT" else None
    messages = ["Failed password for root from 192.0.2.1 port 22 ssh2",
                "Accepted publickey for deck from 192.0.2.2 port 22 ssh2"]
    records = [_journal_row(msg, program=program, unit=unit) for msg in messages]
    short_rows = [f"1792977200 host {program}[1]: {msg}" for msg in messages]
    _stub(bin_dir / "journalctl", f'''
case " $* " in *" --system "*) ;; *) exit 1 ;; esac
case " $* " in *" --until "*) echo '1792800000 host systemd[1]: Started service'; exit 0 ;; esac
printf '%s\\n' "$@" > '{calls}'
found=no
for arg do [ "$arg" != '{match}' ] || found=yes; done
[ "$found" = yes ] || exit 0
case " $* " in
    *" -o json "*) printf '%s\\n' {shlex.join(records)} ;;
    *) printf '%s\\n' {shlex.join(short_rows)} ;;
esac
''')
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        snap = _ix().parse_guard(done.stdout)
        assert snap.ssh_log_found and snap.ssh_window_error is None
        assert snap.failed_total == 1
        assert [(login.user, login.ip) for login in snap.logins] == [("deck", "192.0.2.2")]
        args = calls.read_text().splitlines()
        calls.unlink()
        assert args[args.index("--since") + 1] == "24 hours ago"
        assert not any(arg.startswith(("--directory", "--file")) for arg in args)
        matches = args[args.index("SYSLOG_IDENTIFIER=sshd"):]
        assert matches == [
            "SYSLOG_IDENTIFIER=sshd", "SYSLOG_IDENTIFIER=sshd-session", "SYSLOG_IDENTIFIER=sshd-auth",
            "+", "_SYSTEMD_UNIT=ssh.service", "_SYSTEMD_UNIT=sshd.service",
        ]


@needs_sh
@pytest.mark.parametrize("storage", ["run/log/journal", "var/log/journal"])
def test_guard_reads_real_system_journal(tmp_path, storage):
    journalctl = shutil.which("journalctl")
    remote = shutil.which("systemd-journal-remote")
    if not remote and Path("/usr/lib/systemd/systemd-journal-remote").is_file():
        remote = "/usr/lib/systemd/systemd-journal-remote"
    if not journalctl or not remote:
        pytest.skip("braucht journalctl und systemd-journal-remote")

    root = tmp_path / "root"
    machine = "0123456789abcdef0123456789abcdef"
    boot = "123456789abcdef0123456789abcdef0"
    journal = root / storage / machine / "system.journal"
    journal.parent.mkdir(parents=True)
    (root / "etc").mkdir()
    (root / "etc" / "machine-id").write_text(f"{machine}\n")
    now = int(time.time())
    rows = [
        (now - 90_000, "systemd", "init.scope", "Started services"),
        (now - 89_999, "sshd", "ssh.service", "Accepted publickey for old from 192.0.2.7 port 22 ssh2"),
        (now - 60, "sshd-auth", "other.service", "Failed password for root from 192.0.2.1 port 22 ssh2"),
        (now - 59, "openssh", "ssh.service", "Accepted publickey for deck from 192.0.2.2 port 22 ssh2"),
    ]
    exported = "".join(
        f"__REALTIME_TIMESTAMP={ts * 1_000_000}\n__MONOTONIC_TIMESTAMP={(i + 1) * 1_000_000}\n"
        f"_BOOT_ID={boot}\n_MACHINE_ID={machine}\n_HOSTNAME=host\n"
        f"SYSLOG_IDENTIFIER={program}\n_SYSTEMD_UNIT={unit}\nMESSAGE={msg}\n\n"
        for i, (ts, program, unit, msg) in enumerate(rows)
    )
    created = subprocess.run(
        [remote, "--split-mode=none", f"--output={journal}", "-"],
        input=exported, text=True, capture_output=True, check=False, timeout=30,
    )
    assert created.returncode == 0, created.stderr
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", f'exec {shlex.quote(journalctl)} --root={shlex.quote(str(root))} "$@"\n')
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        snap = _ix().parse_guard(done.stdout)
        assert snap.ssh_log_found and snap.ssh_window_error is None and not snap.ssh_window_uncertain
        assert snap.failed_total == 1
        assert [(login.user, login.ip) for login in snap.logins] == [("deck", "192.0.2.2")]


@needs_sh
def test_guard_marks_a_short_empty_journal_as_partial(tmp_path):
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", '''case " $* " in
    *" --since "*|*" --until "*) exit 0 ;;
    *" --system "*) echo '1792977299 host systemd[1]: Started service' ;;
    *) exit 1 ;;
esac
''')
    assert not (tmp_path / "auth.log").exists()
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        snap = _ix().parse_guard(done.stdout)
        assert snap.ssh_log_found
        assert snap.ssh_window_error is None and snap.ssh_window_uncertain
        assert snap.ssh_journal_short
        assert snap.failed_total == 0 and snap.logins == []


@needs_sh
def test_guard_uses_auth_log_when_ssh_unit_only_logged_a_service_message(tmp_path):
    bin_dir, patterns = _guard_world(tmp_path)
    _guard_stub_date(bin_dir, "echo +0100")
    message = "Server listening on 0.0.0.0 port 22."
    record = _journal_row(message, program="openssh", unit="ssh.service")
    _stub(bin_dir / "journalctl", f'''case " $* " in
        *" -o json "*) printf '%s\\n' {shlex.quote(record)} ;;
        *) echo '1792977200 host openssh[1]: {message}' ;;
    esac
    ''')
    (tmp_path / "auth.log").write_text(
        "2026-10-25T02:25:00+0100 host sshd[1]: Accepted publickey for deck from 192.0.2.2 port 22 ssh2\n"
    )
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        snap = _ix().parse_guard(done.stdout)
        assert [login.ip for login in snap.logins] == ["192.0.2.2"]


def _journal_row(message, *, program="sshd", unit=None, timestamp=1792977200):
    row = {"MESSAGE": message, "SYSLOG_IDENTIFIER": program, "__REALTIME_TIMESTAMP": str(timestamp * 1_000_000)}
    if unit is not None:
        row["_SYSTEMD_UNIT"] = unit
    return json.dumps(row)


def test_guard_accepts_journal_logins_by_unit_and_preserves_the_time():
    message = "Accepted publickey for deck from 192.0.2.2 port 22 ssh2"
    trusted = _journal_row(message, program="openssh", unit="ssh.service")
    unrelated = _journal_row(message, program="openssh", unit="other.service")
    embedded = _journal_row(f"User message: {message}", program="openssh", unit="ssh.service")
    snap = _ix().parse_guard(f"@@ssh\n{trusted}\n{unrelated}\n{embedded}\n@@end\n")
    assert [(login.ip, login.ts) for login in snap.logins] == [("192.0.2.2", 1792977200)]


@needs_sh
@pytest.mark.parametrize("program", ["sshd", "sshd-session"])
@pytest.mark.parametrize("timestamp", ["Oct 25 02:25:00", "2026-10-25T02:25:00+0100"])
@pytest.mark.parametrize("recent", [False, True])
def test_guard_reads_rsyslog_ssh_without_a_system_journal(tmp_path, program, timestamp, recent):
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", "exit 1\n")
    _guard_stub_date(bin_dir, "echo +0100")
    if not recent:
        timestamp = timestamp.replace("25", "24", 1)
    (tmp_path / "auth.log").write_text(
        f"{timestamp} host {program}[1]: Failed password for root from 192.0.2.1 port 22 ssh2\n"
        f"{timestamp} host {program}[2]: Accepted publickey for deck from 192.0.2.2 port 22 ssh2\n"
    )
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        snap = _ix().parse_guard(done.stdout)
        assert snap.ssh_log_found and snap.ssh_window_error is None
        assert not snap.ssh_window_uncertain
        assert snap.failed_total == int(recent)
        assert [login.user for login in snap.logins] == (["deck"] if recent else [])


@needs_sh
@pytest.mark.parametrize(("auth_count", "secure_count"), [(20_000, None), (0, 20_000), (18_000, 2_000)])
def test_guard_shares_the_ssh_output_budget_between_auth_files(tmp_path, auth_count, secure_count):
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", "exit 1\n")
    _guard_stub_date(bin_dir, "echo +0100")
    for name, count, ip in (("auth.log", auth_count, "192.0.2.1"), ("secure", secure_count, "192.0.2.2")):
        if count is not None:
            (tmp_path / name).write_text(
                f"2026-10-25T02:25:00+0100 host sshd[1]: Failed password for root from {ip} port 22 ssh2\n" * count
            )
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        snap = _ix().parse_guard(done.stdout)
        assert snap.failed_total == 20_000
        assert not snap.ssh_window_uncertain


@needs_sh
@pytest.mark.parametrize("extra", [0, 2])
def test_guard_counts_trailing_blank_lines_towards_the_auth_file_limit(tmp_path, extra):
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", "exit 1\n")
    _guard_stub_date(bin_dir, "echo +0100")
    (tmp_path / "auth.log").write_text(
        "2026-10-25T02:25:00+0100 host sshd[1]: Failed password for root from 192.0.2.1 port 22 ssh2\n"
        + "andere Meldung\n" * 19_997 + "\n" * (2 + extra)
    )
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        snap = _ix().parse_guard(done.stdout)
        assert snap.failed_total == int(extra == 0)
        assert snap.ssh_window_uncertain is bool(extra)


@needs_sh
@pytest.mark.parametrize(("secure_time", "auth_count", "total"), [
    (None, 4, 4),
    ("Dec 30 00:00:00", 4, 4),
    ("Dec 31 01:00:01", 2, 20_000),
], ids=["empty", "old", "recent"])
def test_guard_counts_only_recent_entries_from_auth_files(tmp_path, secure_time, auth_count, total):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", "exit 0\n")
    _stub(bin_dir / "date", """case "$*" in
        +%s) echo 1798758000 ;;
        *+%z) echo +0200 ;;
        *1798671600*) echo 2026-12-31T01:00:00+0200 ;;
        *1798758000*) echo 2027-01-01T01:00:00+0200 ;;
    esac
    """)
    entries = [
        ("Dec 31 00:59:59", "203.0.113.9"),
        ("Dec 31 01:00:00", "198.51.100.7"),
        ("Jan  1 00:59:59", "198.51.100.7"),
        ("Jan  1 01:00:01", "203.0.113.9"),
        ("2026-12-30T22:59:59+00:00", "203.0.113.9"),
        ("2026-12-30T23:00:00.001+00:00", "198.51.100.7"),
        ("2027-01-01T00:59:59+02:00", "198.51.100.7"),
        ("ohne Zeitangabe", "203.0.113.9"),
    ]
    auth_log = tmp_path / "auth.log"
    lines = [f"{ts} host sshd[1]: Failed password for root from {ip} port 22 ssh2" for ts, ip in entries]
    extra_recent = 10_000 if total == 20_000 else 0
    auth_log.write_text("\n".join(lines) + "\n" +
                        "Dec 31 01:00:01 host sshd[2]: Failed password for root from 192.0.2.6 port 22 ssh2\n" * extra_recent)
    secure = tmp_path / "secure"
    secure.write_text((f"{secure_time} host sshd[2]: Failed password for root from 192.0.2.7 port 22 ssh2\n"
                       * (20_000 - extra_recent))
                      if secure_time else "")
    command = ix.guard_command(patterns).replace("/var/log/", f"{tmp_path}/")
    helper = _helper_copy(tmp_path, bin_dir)
    helper.write_text(helper.read_text().replace("/var/log/", f"{tmp_path}/"))
    for done in (_sh(command, bin_dir), _helper(helper, bin_dir, *ix.guard_args(patterns))):
        assert done.returncode == 0, done.stderr
        snap = ix.parse_guard(done.stdout)
        assert "203.0.113.9" not in snap.failures
        assert snap.failures["198.51.100.7"].count == auth_count
        assert snap.failed_total == total


@needs_sh
def test_guard_reports_unusable_ssh_window_when_date_fails(tmp_path):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", "exit 1\n")
    _stub(bin_dir / "date", "exit 1\n")
    (tmp_path / "auth.log").touch()
    for done in _guard_with_auth_logs(tmp_path, bin_dir, patterns):
        assert done.returncode == 0, done.stderr
        assert ix.guard_complete(done.stdout)
        assert ix.parse_guard(done.stdout).ssh_window_error == "Das SSH-Zeitfenster konnte nicht bestimmt werden."


@needs_sh
@pytest.mark.parametrize(("end", "start", "window_start", "window_end", "change"), [
    (1792890900, 1792804500, "2026-10-24T03:15:00+0200", "2026-10-25T02:15:00+0100", ["1792890000"]),
    (1792977300, 1792890900, "2026-10-25T02:15:00+0100", "2026-10-26T02:15:00+0100", ["1792890000", "+0200"]),
])
def test_guard_reports_the_offset_change_in_auth_file_fallback(tmp_path, end, start, window_start, window_end, change):
    ix = _ix()
    bin_dir, patterns = _guard_world(tmp_path)
    _stub(bin_dir / "journalctl", "exit 0\n")
    _stub(bin_dir / "date", f"""case "$*" in
        +%s) echo {end} ;;
        *{start}*%S%z) echo {window_start} ;;
        *{end}*%S%z) echo {window_end} ;;
        '-d @'*' +%z') if [ "${{2#@}}" -lt 1792890000 ]; then echo +0200; else echo +0100; fi ;;
        *) exit 1 ;;
    esac
    """)
    (tmp_path / "auth.log").touch()
    (tmp_path / "secure").touch()
    command = ix.guard_command(patterns).replace("/var/log/", f"{tmp_path}/")
    helper = _helper_copy(tmp_path, bin_dir)
    helper.write_text(helper.read_text().replace("/var/log/", f"{tmp_path}/"))
    for done in (_sh(command, bin_dir), _helper(helper, bin_dir, *ix.guard_args(patterns))):
        assert done.returncode == 0, done.stderr
        assert ix._sections(done.stdout).get("sshclockchange") == change


@pytest.mark.parametrize(("timestamp", "failed_total", "uncertain"), [
    ("2026-11-28 14:00:00+01:00", 1, False),
    ("2026-11-28 14:00:00.250+01:00", 1, False),
    ("2026-11-28 14:00:01+01:00", 0, False),
    ("2026-11-27 13:59:59+01:00", 0, False),
    ("2026-11-28 14:00:00+99:00", 0, True),
    ("ohne Zeitangabe", 0, True),
])
def test_guard_counts_only_ssh_failures_within_the_logfile_window(timestamp, failed_total, uncertain):
    output = (
        "@@uid\n0\n@@sshclock\n2026-11-27T14:00:00+0100\n2026-11-28T14:00:00+0100\n"
        "@@ssh\n==> /var/log/auth.log <==\n"
        f"{timestamp} host sshd[1]: Failed password for root from 192.0.2.1 port 22 ssh2\n"
        "@@end\n"
    )
    snap = _ix().parse_guard(output)
    assert snap.is_root and snap.ssh_log_found
    assert snap.failed_total == failed_total
    assert snap.ssh_window_uncertain is uncertain


def test_guard_keeps_recent_syslog_entries_after_clock_rollback():
    output = (
        "@@sshclock\n2026-10-24T03:15:00+0200\n2026-10-25T02:15:00+0100\n"
        "@@sshclockchange\n1792890000\n@@ssh\n"
        "Oct 25 02:45:00 host sshd[1]: Accepted publickey for admin from 192.0.2.1 port 12345 ssh2\n"
        "2026-10-25T02:45:00+02:00 host sshd[2]: Accepted publickey for admin from 192.0.2.2 port 12345 ssh2\n"
        "2026-10-25T02:59:59.500 host sshd[6]: Accepted publickey for admin from 192.0.2.6 port 12345 ssh2\n"
        "2026-10-25T02:45:00+01:00 host sshd[3]: Accepted publickey for admin from 192.0.2.3 port 12345 ssh2\n"
        "Oct 25 03:00:00 host sshd[4]: Accepted publickey for admin from 192.0.2.4 port 12345 ssh2\n"
        "Oct 24 03:00:00 host sshd[5]: Accepted publickey for admin from 192.0.2.5 port 12345 ssh2\n"
        "@@end\n"
    )
    assert [login.ip for login in _ix().parse_guard(output).logins] == ["192.0.2.1", "192.0.2.2", "192.0.2.6"]


def test_guard_excludes_old_or_ambiguous_syslog_entries_at_the_window_start():
    output = (
        "@@sshclock\n2026-10-25T02:15:00+0100\n2026-10-26T02:15:00+0100\n"
        "@@sshclockchange\n1792890000\n+0200\n@@ssh\n"
        "==> /var/log/auth.log <==\n"
        "Oct 25 02:45:00 host sshd[1]: Failed password for root from 192.0.2.1 port 22 ssh2\n"
        "Oct 25 02:15:00 host sshd[2]: Failed password for root from 192.0.2.2 port 22 ssh2\n"
        "Oct 25 02:45:00 host sshd[3]: Failed password for root from 192.0.2.3 port 22 ssh2\n"
        "2026-10-25T02:55:00+01:00 host sshd[4]: Failed password for root from 192.0.2.4 port 22 ssh2\n"
        "==> /var/log/secure <==\n"
        "Oct 25 02:55:00 host sshd[5]: Failed password for root from 192.0.2.5 port 22 ssh2\n"
        "Oct 25 03:10:00 host sshd[6]: Failed password for root from 192.0.2.6 port 22 ssh2\n"
        "@@end\n"
    )
    snap = _ix().parse_guard(output)
    assert set(snap.failures) == {"192.0.2.2", "192.0.2.3", "192.0.2.4", "192.0.2.6"}
    assert snap.ssh_window_uncertain


@needs_sh
def test_guard_with_the_default_lists_gives_the_same_output(tmp_path):
    """Die echten Standardlisten (Systemdateien, Programme mit dpkg-Abgleich), so wie sie auf dem Server laufen."""
    ix = _ix()
    bin_dir, _ = _guard_world(tmp_path)
    helper = _helper_copy(tmp_path, bin_dir)
    old = _sh(ix.guard_command(None), bin_dir, cwd=tmp_path)
    new = _helper(helper, bin_dir, *ix.guard_args(None), cwd=tmp_path)
    assert new.returncode == 0, new.stderr
    assert new.stdout == old.stdout and "@@bins" in new.stdout


@needs_sh
@pytest.mark.parametrize(
    "args",
    [
        [], ["/etc/passwd"], ["etc/passwd", "--"], ["/etc/../shadow", "--"], ["/etc/x;id", "--"], ["/etc/$(id)", "--"],
        ["/etc/a b", "--"], ["--", "/usr/bin/*"], ["--", "relativ"], ["/etc/x\n", "--"],
    ],
)
def test_guard_refuses_strange_arguments(tmp_path, args):
    bin_dir, _ = _guard_world(tmp_path)
    helper = _helper_copy(tmp_path, bin_dir)
    done = _helper(helper, bin_dir, "guard", *args)
    assert (done.returncode, done.stdout) == (64, ""), (args, done.stderr)


def _detect_world(tmp_path: Path) -> Path:
    """`grep` und `sed` lesen statt der festen Systempfade Dateien im tmp-Ordner."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    root = tmp_path / "root"
    (root / "etc" / "samba").mkdir(parents=True)
    (root / "etc" / "samba" / "smb.conf").write_text("[global]\n   workgroup = X\n[daten]\n   path = /srv/daten\n")
    (root / "etc" / "exports").write_text("# Kommentar\n/srv/nfs 10.0.0.0/8(rw)\n")
    (root / "var" / "www" / "nextcloud" / "config").mkdir(parents=True)
    (root / "var" / "www" / "nextcloud" / "config" / "config.php").write_text("  'datadirectory' => '/srv/nextcloud',\n")
    for tool in ("grep", "sed"):
        real = shutil.which(tool, path="/usr/bin:/bin")
        _stub(bin_dir / tool, f'''n=0
for a in "$@"; do
  case "$a" in
    /etc/*|/var/www/*) a="{root}$a";;
  esac
  if [ "$n" -eq 0 ]; then set --; n=1; fi
  set -- "$@" "$a"
done
exec {real} "$@"
''')
    return bin_dir


@needs_sh
def test_detect_templates_gives_the_same_output_as_the_old_command(tmp_path):
    from nodvard_deck_ext_shield import watch_templates as wt

    bin_dir = _detect_world(tmp_path)
    helper = _helper_copy(tmp_path, bin_dir)
    old = _sh(wt.DETECT_SCRIPT, bin_dir)
    new = _helper(helper, bin_dir, "detect-templates")
    assert new.returncode == 0, new.stderr
    assert new.stdout == old.stdout
    for expected in ("[daten]", "path = /srv/daten", "/srv/nfs", "/srv/nextcloud"):
        assert expected in new.stdout, expected
    assert _helper(helper, bin_dir, "detect-templates", "x").returncode == 64


@needs_sh
def test_refresh_packages_gives_the_same_output_as_the_old_command(tmp_path):
    from nodvard_deck_ext_shield import updates as up

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir / "apt-get", 'printf "Hit:1 x\\nE: kaputt\\nW: Warnung\\nErr:2 y\\n" >&2\n')
    helper = _helper_copy(tmp_path, bin_dir)
    old = _sh(up.REFRESH_COMMAND, bin_dir)
    new = _helper(helper, bin_dir, "refresh-packages")
    assert new.returncode == 0, new.stderr
    assert new.stdout == old.stdout == "E: kaputt\nW: Warnung\nErr:2 y\n"
    assert _helper(helper, bin_dir, "refresh-packages", "x").returncode == 64


@needs_sh
@pytest.mark.parametrize("line", ["dpkg: error: failed to read package database", "open: Permission denied", "command timed out"])
def test_refresh_helper_preserves_failure_code_and_diagnostic(tmp_path, line):
    from nodvard_deck_ext_shield import updates as up

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir / "apt-get", f"echo '{line}' >&2\nexit 100\n")
    helper = _helper_copy(tmp_path, bin_dir)
    old = _sh(up.REFRESH_COMMAND, bin_dir)
    new = _helper(helper, bin_dir, "refresh-packages")
    assert new.returncode == old.returncode == 100
    assert new.stdout == old.stdout == f"{line}\n"


@needs_sh
@pytest.mark.parametrize("code", [0, 100])
def test_refresh_output_is_bounded_and_hides_credentials(tmp_path, code):
    from nodvard_deck_ext_shield import updates as up

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    line = "E: Failed to fetch https://user:" "secret@mirror.example/InRelease " + "x" * 2000
    _stub(bin_dir / "apt-get", f"i=0; while [ $i -lt 60 ]; do echo '{line}' >&2; i=$((i + 1)); done\nexit {code}\n")
    helper = _helper_copy(tmp_path, bin_dir)
    old = _sh(up.REFRESH_COMMAND, bin_dir)
    new = _helper(helper, bin_dir, "refresh-packages")
    assert new.returncode == old.returncode == code
    assert new.stdout == old.stdout
    assert len(new.stdout.splitlines()) == 20
    assert all(len(line) <= 500 for line in new.stdout.splitlines())
    assert "https://mirror.example/InRelease" in new.stdout
    assert "user" not in new.stdout and "secret" not in new.stdout
    command = f"{up.REFRESH_COMMAND}; echo @@end"
    assert _sh(command, bin_dir).stdout.endswith("@@end\n")


@needs_sh
def test_refresh_helper_sets_c_locale(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir / "apt-get", 'printf "%s\\n" "$LC_ALL"\nexit 100\n')
    helper = _helper_copy(tmp_path, bin_dir)
    result = subprocess.run([SH, str(helper), "refresh-packages"], capture_output=True, text=True, timeout=60,
                            check=False, env={**_env(bin_dir), "LC_ALL": "POSIX"})
    assert result.returncode == 100 and result.stdout == "C\n"


def _refresh_world(tmp_path, tool, body):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("grep", "sed", "head", "tail", "cut", "awk"):
        (bin_dir / name).symlink_to(shutil.which(name))
    _stub(bin_dir / tool, body)
    helper = Path(_av().HELPER)
    helper.write_text(SCRIPT.read_text(encoding="ascii").replace(FIXED_PATH, f"PATH={bin_dir}"))
    return helper, {"PATH": str(bin_dir), "LC_ALL": "C"}


@needs_sh
@pytest.mark.parametrize(("manager", "tool", "line", "package", "code"), [
    ("apt", "apt-get", "E: Failed to fetch https://mirror.example/InRelease", "openssl/stable 3.0.14 amd64", 100),
    ("dnf", "dnf", "Error: Failed to download metadata for repo 'updates'", "openssl.x86_64 3.0.14 updates", 1),
    ("apk", "apk", "ERROR: https://mirror.example/alpine: temporary error", "openssl-3.0.13-r0 < 3.0.14-r0", 1),
])
def test_refresh_keeps_late_source_errors_and_readable_packages(tmp_path, manager, tool, line, package, code):
    from nodvard_deck_ext_shield import updates as up

    body = ("i=0; while [ $i -lt 40 ]; do echo progress; i=$((i + 1)); done\n"
            f'echo "{line}"\nexit {code}\n')
    helper, env = _refresh_world(tmp_path, tool, body)
    for args in ([SH, "-c", up.REFRESH_COMMAND], [SH, str(helper), "refresh-packages"]):
        result = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False, env=env)
        assert result.returncode == code
        assert line in result.stdout and len(result.stdout.splitlines()) <= 20
        status = up.parse_status(f"@@pm\n{manager}\n@@refresh\n{result.stdout}rc refresh {result.returncode}\n"
                                 f"@@list\n{package}\nrc list 0\n@@end\n")
        assert status.error is None and status.refresh_error
        assert [p.name for p in status.packages] == ["openssl"]


@pytest.mark.skipif(shutil.which("sh") is None, reason="braucht eine POSIX-Shell")
@pytest.mark.parametrize("source", ["fallback", "helper"])
@pytest.mark.parametrize("prefix", [
    pytest.param(r"\033]3008;type=command\007", id="osc-bel"),
    pytest.param(r"\0302\0235" "3008;type=command" r"\0302\0234", id="utf8-c1-osc"),
    pytest.param(r"\0235" "0;title" r"\0304\0234" "-end" r"\0234", id="raw-c1-osc"),
    pytest.param(r"\033[33m", id="csi"),
    pytest.param(r"\0302\0233" "33m", id="utf8-c1-csi"),
    pytest.param(r"\0233" "33m", id="raw-c1-csi"),
    pytest.param(r"\033P1;2|Terminaldaten\033\0134", id="dcs"),
    pytest.param(r"\0302\0220" "1;2|Terminaldaten" r"\0302\0234", id="utf8-c1-dcs"),
    pytest.param(r"\0220" "1;2|Terminaldaten" r"\0234", id="raw-c1-dcs"),
])
def test_successful_apt_refresh_keeps_formatted_source_warning(tmp_path, source, prefix):
    from nodvard_deck_ext_shield import updates as up

    message = "Failed to fetch https://mirror.example/InRelease 503 Service Unavailable (ěm Ĝ ĝ)"
    message_octal = "".join(f"\\0{byte:03o}" for byte in message.encode("utf-8"))
    apt_get = tmp_path / "apt-get"
    body = f"printf '%b\\n' '{prefix}Hit:1 https://mirror.example/' 'W: {prefix}{message_octal}' >&2\n"
    apt_get.write_bytes(f"#!/bin/sh\n{body}".encode("ascii"))
    apt_get.chmod(0o755)
    warning = f"W: {message}"
    path = 'PATH="$PWD:/usr/sbin:/usr/bin:/sbin:/bin"'
    setup = f'{path}; export PATH; [ "$(command -v apt-get)" = "$PWD/apt-get" ] || exit 1\n'
    args = [SH, "-s"]
    command = up.REFRESH_COMMAND
    if source == "helper":
        args += ["--", "refresh-packages"]
        command = SCRIPT.read_text(encoding="ascii").replace(FIXED_PATH, path, 1)
    result = subprocess.run(args, input=(setup + command + "\n").encode("ascii"), cwd=tmp_path, capture_output=True,
                            timeout=15, check=True)
    output = result.stdout.decode("utf-8", errors="replace")
    status = up.parse_status(f"@@pm\napt\n@@refresh\n{output}rc refresh {result.returncode}\n"
                             "@@list\nopenssl/stable 3.0.14 amd64\nrc list 0\n@@end\n")
    assert status.error is None
    assert [p.name for p in status.packages] == ["openssl"]
    assert status.refresh_error == f"Nicht alle Paketquellen erreichbar: {warning}"
    assert output == f"{warning}\n"


@needs_sh
def test_failed_apt_refresh_filters_progress_but_keeps_diagnostics(tmp_path):
    from nodvard_deck_ext_shield import updates as up

    body = ("echo 'W: Failed to fetch https://mirror.example/InRelease'\n"
            "echo 'open: Permission denied'\n"
            "i=0; while [ $i -lt 40 ]; do echo \"Hit:$i https://mirror.example stable InRelease\"; i=$((i + 1)); done\n"
            "exit 100\n")
    helper, env = _refresh_world(tmp_path, "apt-get", body)
    for args in ([SH, "-c", up.REFRESH_COMMAND], [SH, str(helper), "refresh-packages"]):
        result = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False, env=env)
        assert result.returncode == 100
        assert result.stdout == "W: Failed to fetch https://mirror.example/InRelease\nopen: Permission denied\n"
        assert up.status_error_kind(result.stdout) == "permission"
