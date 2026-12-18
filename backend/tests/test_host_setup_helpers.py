"""Einrichtungsbefehl mit Hilfsskripten (`build_setup_script(..., helpers=...)`): Die Skripte der Module kommen gzip- und base64-
kodiert mit, werden auf dem Server gegen ihre sha256 geprüft und root-eigen abgelegt, jedes mit einer eigenen sudo-Regel
nur für sich. Das alles nur, wenn jeder Ordner bis `/` root gehört und der Benutzer dort nicht schreiben kann. Was
scheitert, gibt einen Hinweis; die übrige Einrichtung (volle Regel, Schlüssel) läuft weiter.

Läuft das Skript wirklich in `sh`, gegen die Attrappen aus `test_host_setup_script.py` plus eigene für `stat`, `id`
und `install`."""

from __future__ import annotations

import base64
import hashlib
import random
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from test_host_setup_script import KEY, _command_script, _run, _sandbox, _stub, needs_sh

from nodvard_deck.ext.root_helpers import RootHelperFile
from nodvard_deck.services import host_setup
from nodvard_deck.services.host_setup import SetupError, build_setup_script


def _helper(ext_id: str, version: int = 1, body: str = "") -> RootHelperFile:
    text = f"#!/bin/sh\nset -eu\nHELPER_VERSION={version}\n{body}[ \"${{1:-}}\" = version ] && echo {version}\n"
    return RootHelperFile(
        ext_id=ext_id, ext_name=f"Modul {ext_id}", version=version,
        install_path=f"/usr/local/lib/nodvard-deck/{ext_id}-root", text=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


SHIELD, SYSTEM = _helper("shield"), _helper("system", 2)


USER = "deck"


def _helper_sandbox(
    tmp_path: Path, *, stat_values: dict[tuple[str, str], str] | None = None, writable: tuple[str, ...] = (),
    acls: dict[str, str] | None = None, create_parent: bool = True, **kw
):
    """Wie `_sandbox` mit Ordner für die Hilfsskripte und `captured/` für sudoers-Dateien; `stat` (sonst root, Gruppe root, 755),
    `runuser ... test -w` (der Test läuft womöglich als root) und `getfacl -c` antworten nach den Parametern."""
    bin_dir, _, log = _sandbox(tmp_path, user=USER, **kw)
    can_write = "".join(f"    {shlex.quote(path)}) exit 0;;\n" for path in writable)
    _stub(bin_dir / "runuser", f'''echo "runuser $*" >> "{log}"
shift 2
[ "$1" = "--" ] && shift
export SUDO_LIST_AS_USER=1
if [ "$1" = test ] && [ "$2" = -w ]; then
  case "$3" in
{can_write}    *) exit 1;;
  esac
fi
exec "$@"
''')
    helper_dir = tmp_path / "usr-local-lib" / "nodvard-deck"
    if create_parent:
        helper_dir.parent.mkdir()
    captured = tmp_path / "captured"
    captured.mkdir()
    _stub(bin_dir / "install", f'''echo "install $*" >> "{log}"
if [ "$1" = "-d" ]; then for a in "$@"; do last=$a; done; mkdir -p "$last"; exit $?; fi
for a in "$@"; do src=$dest; dest=$a; done
case "$dest" in
  /etc/sudoers.d/*|"{captured}"/*) cp "$src" "{captured}/${{dest##*/}}"; exit $?;;
  "{helper_dir}"/*) cp "$src" "$dest" && chmod 0755 "$dest"; exit $?;;
esac
exit 0
''')
    cases = "".join(f'  {shlex.quote(f"{fmt}|{path}")}) echo {shlex.quote(value)};;\n' for (fmt, path), value in (stat_values or {}).items())
    _stub(bin_dir / "stat", f'''[ "$1" = -c ] || exit 2
case "$2|$3" in
{cases}  %u\\|*) echo 0;;
  %a\\|*) echo 755;;
  %g\\|*) echo 0;;
  %G\\|*) echo root;;
  *) exit 2;;
esac
''')
    _stub(bin_dir / "id", f'''case "$1" in
  -gn) echo {USER};;
  *) exit 0;;
esac
''')
    # `sudoers-main` ersetzt `captured/`, wenn die Hauptdatei das Verzeichnis nicht einbindet.
    _stub(bin_dir / "sudo", f'''echo "sudo $*" >> "{log}"
[ "$1" = -n ] || exit 1
[ ! -e "{tmp_path}/sudo-kaputt" ] || exit 1
command=$2
arg=${{3:-}}
if [ "$command" = -l ] && [ -e "{tmp_path}/sudo-listpw-always" ]; then
  [ "$arg" = -U ] && [ "${{4:-}}" = {USER} ] && [ -z "${{SUDO_LIST_AS_USER:-}}" ] || exit 1
fi
[ "$command" != -l ] || echo "User {USER} may run the following commands:"
set -- "{captured}"/*
if [ -e "{tmp_path}/sudoers-main" ]; then
  set -- "{tmp_path}/sudoers-main"
fi
for f do
  [ -e "$f" ] || continue
  rule=$(sed -n "s|^{USER} ALL=(root) NOPASSWD: ||p" "$f")
  case $rule in
    "") continue;;
    sha256:*) [ ! -e "{tmp_path}/sudo-ohne-pruefsumme" ] || continue;;
  esac
  if [ "$command" = -l ]; then echo "    (root) NOPASSWD: $rule"; continue; fi
  [ "$arg" = version ] || exit 1
  case $rule in
    ALL|"$command") exec sh "$command" version;;
    sha256:*" $command")
      digest=$(sha256sum "$command")
      [ "${{rule%% *}}" = "sha256:${{digest%% *}}" ] && exec sh "$command" version;;
  esac
done
[ "$command" = -l ]
''')
    acl_cases = "".join(f"  {shlex.quote(path)}) printf %s {shlex.quote(text)};;\n" for path, text in (acls or {}).items())
    _stub(bin_dir / "getfacl", f'''[ "$1" = -c ] || exit 2
case "$2" in
{acl_cases}  *) printf "user::rwx\\ngroup::r-x\\nother::r-x\\n\\n";;
esac
''')
    return bin_dir, log, helper_dir, captured


def _script(helper_dir: Path, *helpers: RootHelperFile, user: str = USER, sudo: bool = True) -> str:
    return build_setup_script(
        user, KEY, sudo=sudo, helpers=helpers, helper_dir=str(helper_dir), full_sudo=sudo,
    )[0]


@needs_sh
def test_helpers_are_installed_with_their_own_rule_next_to_the_full_one(tmp_path):
    bin_dir, log, helper_dir, captured = _helper_sandbox(tmp_path)
    done = _run(_script(helper_dir, SYSTEM, SHIELD), bin_dir)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (helper_dir / "shield-root").read_text() == SHIELD.text
    assert (helper_dir / "system-root").read_text() == SYSTEM.text
    assert (captured / "nodvard-deck").read_text() == "deck ALL=(root) NOPASSWD: ALL\n"
    assert (captured / "nodvard_shield_deck").read_text() == (
        f"deck ALL=(root) NOPASSWD: sha256:{SHIELD.sha256} {helper_dir}/shield-root\n"
    )
    assert (captured / "nodvard_system_deck").read_text() == host_setup.helper_rule("deck", SYSTEM, str(helper_dir))
    calls = log.read_text()
    assert "install -m 0755 -o root -g root " in calls and f" {helper_dir}/shield-root" in calls
    assert f"install -d -m 0755 -o root -g root {helper_dir}" in calls
    lines = done.stdout.splitlines()
    assert "Hilfsskript shield-root (Version 1) eingerichtet, mit eigener sudo-Regel." in lines
    assert "Hilfsskript system-root (Version 2) eingerichtet, mit eigener sudo-Regel." in lines
    assert lines[-1].startswith("Fertig.") and "Hinweis" not in done.stdout
    assert host_setup.setup_messages(done.stdout) == [
        host_setup.KEY_ADDED,
        "Hilfsskript shield-root (Version 1) eingerichtet, mit eigener sudo-Regel.",
        "Hilfsskript system-root (Version 2) eingerichtet, mit eigener sudo-Regel.",
    ]

    # Ein zweiter Lauf ändert nichts und meldet dasselbe, nur der Schlüssel steht schon da.
    again = _run(_script(helper_dir, SYSTEM, SHIELD), bin_dir)
    assert again.returncode == 0 and again.stdout == done.stdout.replace(f"{host_setup.KEY_ADDED}\n", "")


@needs_sh
def test_a_damaged_helper_is_not_installed_and_gets_no_rule(tmp_path):
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    broken = RootHelperFile(**{**SHIELD.__dict__, "sha256": "0" * 64})
    done = _run(_script(helper_dir, broken, SYSTEM), bin_dir)
    assert done.returncode == 0, "ein Hilfsskript ist bisher nicht nötig, der Rest der Einrichtung gilt"
    assert (
        "Hinweis: Das Hilfsskript shield-root wurde nicht eingerichtet: Die Datei ließ sich nicht prüfen oder nicht sicher "
        "ablegen." in done.stdout
    )
    assert not (helper_dir / "shield-root").exists() and not (captured / "nodvard_shield_deck").exists()
    assert (helper_dir / "system-root").exists() and (captured / "nodvard_system_deck").exists()
    assert (captured / "nodvard-deck").exists() and "Fertig." in done.stdout


@needs_sh
def test_a_helper_without_fallback_fails_the_setup_next_to_the_full_rule(tmp_path):
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    docker = RootHelperFile(**{**_helper("docker").__dict__, "sha256": "0" * 64, "sudo_fallback": False})
    done = _run(_script(helper_dir, docker, SHIELD), bin_dir)
    assert done.returncode == 1, "ohne sein Skript hat das Modul auch mit der vollen Regel kein root"
    assert (
        "FEHLER: Das Hilfsskript docker-root wurde nicht eingerichtet: Die Datei ließ sich nicht prüfen oder nicht sicher "
        "ablegen." in done.stdout
    )
    assert (captured / "nodvard-deck").exists() and (captured / "nodvard_shield_deck").exists()
    assert not (captured / "nodvard_docker_deck").exists()


@needs_sh
def test_a_damaged_helper_with_fallback_stays_a_note_next_to_one_without(tmp_path):
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    docker = RootHelperFile(**{**_helper("docker").__dict__, "sudo_fallback": False})
    broken = RootHelperFile(**{**SHIELD.__dict__, "sha256": "0" * 64})
    done = _run(_script(helper_dir, docker, broken), bin_dir)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Hinweis: Das Hilfsskript shield-root wurde nicht eingerichtet" in done.stdout
    assert "Hilfsskript docker-root (Version 1) eingerichtet, mit eigener sudo-Regel." in done.stdout
    assert (captured / "nodvard_docker_deck").exists() and not (captured / "nodvard_shield_deck").exists()


@pytest.mark.parametrize(
    ("stat_values", "writable"),
    [
        ({("%u", "PARENT"): "1000"}, ()),
        ({("%a", "PARENT"): "777"}, ()),
        ({("%a", "PARENT"): "1777"}, ()),
        ({("%a", "PARENT"): "2775"}, ()),
        ({("%a", "PARENT"): "2775", ("%g", "PARENT"): "50", ("%G", "PARENT"): "staff"}, ()),
        ({("%u", "/"): "1000"}, ()),
        ({("%a", "HELPERS"): "757"}, ()),
        ({("%u", "FILE"): "1000"}, ()),
        ({}, ("PARENT",)),
    ],
    ids=[
        "ordner-gehoert-benutzer", "ordner-fuer-alle", "ordner-sticky", "gruppe-root", "fremde-gruppe", "wurzel",
        "hilfsordner",
        "datei", "benutzer-darf-schreiben",
    ],
)
@needs_sh
def test_helpers_are_skipped_unless_only_root_can_change_them(tmp_path, stat_values, writable):
    """`benutzer-darf-schreiben`: Rechte, die man an den Bits nicht sieht (etwa eine ACL), zählen auch."""
    helper_dir = tmp_path / "usr-local-lib" / "nodvard-deck"
    paths = {"PARENT": str(helper_dir.parent), "HELPERS": str(helper_dir), "FILE": str(helper_dir / "shield-root"), "/": "/"}
    bin_dir, _, helper_dir, captured = _helper_sandbox(
        tmp_path, stat_values={(fmt, paths[p]): v for (fmt, p), v in stat_values.items()},
        writable=tuple(paths[p] for p in writable),
    )
    done = _run(_script(helper_dir, SHIELD), bin_dir)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (captured / "nodvard_shield_deck").exists(), "ohne sichere Ablage keine eigene Regel"
    assert "eingerichtet, mit eigener sudo-Regel" not in done.stdout
    assert "Hinweis:" in done.stdout and (captured / "nodvard-deck").exists() and "Fertig." in done.stdout


SKIPPED = "Hinweis: Deshalb wurden die Hilfsskripte übersprungen, die Module nutzen die volle sudo-Regel."


@needs_sh
def test_a_folder_another_group_may_write_skips_the_helpers_with_the_way_out(tmp_path):
    # Wie /usr/local/lib auf älteren Debian (2775 root:staff).
    helper_dir = tmp_path / "usr-local-lib" / "nodvard-deck"
    parent = str(helper_dir.parent)
    bin_dir, _, helper_dir, captured = _helper_sandbox(
        tmp_path, stat_values={("%a", parent): "2775", ("%g", parent): "50", ("%G", parent): "staff"},
    )
    done = _run(_script(helper_dir, SHIELD), bin_dir)
    assert done.returncode == 0 and not (captured / "nodvard_shield_deck").exists(), done.stdout
    assert (captured / "nodvard-deck").exists() and "Fertig." in done.stdout
    # Aus der Ausgabe, nicht aus `setup_messages`: Die kürzt lange Zeilen, und der Testordner hat einen langen Pfad.
    lines = done.stdout.splitlines()
    assert lines[lines.index(host_setup.KEY_ADDED) + 1:-1] == [
        f"Hinweis: Im Ordner {parent} darf die Gruppe staff schreiben (Rechte 2775). Wer in ihr ist, könnte die "
        f"Hilfsskripte austauschen und wäre damit root. Abhilfe als root: chmod g-w {parent}",
        "Hinweis: Ältere Debian lassen die Gruppe staff in /usr/local und /usr/local/lib schreiben. Abhilfe als root für "
        "beide auf einmal: chmod g-w /usr/local /usr/local/lib",
        SKIPPED,
    ]


@needs_sh
@pytest.mark.parametrize("missing", ["base64", "gzip"])
def test_a_missing_tool_is_an_error_next_to_the_full_rule_when_a_helper_has_no_fallback(tmp_path, missing):
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    # Alle Werkzeuge außer dem fehlenden, die Attrappen gehen vor.
    only = tmp_path / "only"
    only.mkdir()
    for tool in bin_dir.iterdir():
        (only / tool.name).symlink_to(tool)
    for folder in (Path("/usr/bin"), Path("/bin")):
        for tool in folder.iterdir() if folder.is_dir() else ():
            if tool.name != missing and not (only / tool.name).exists() and not (only / tool.name).is_symlink():
                (only / tool.name).symlink_to(tool)
    docker = RootHelperFile(**{**_helper("docker").__dict__, "sudo_fallback": False})
    done = subprocess.run(
        [shutil.which("sh"), "-c", _script(helper_dir, docker)], capture_output=True, text=True,
        env={"PATH": str(only), "LC_ALL": "C.UTF-8"}, timeout=30, check=False,
    )
    assert done.returncode == 1, done.stdout + done.stderr
    assert "FEHLER: base64, gzip, sha256sum oder stat fehlt hier, die Hilfsskripte wurden übersprungen." in done.stdout
    assert (captured / "nodvard-deck").exists()


@needs_sh
def test_a_skipped_folder_is_an_error_when_a_helper_has_no_fallback(tmp_path):
    helper_dir = tmp_path / "usr-local-lib" / "nodvard-deck"
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path, stat_values={("%u", str(helper_dir.parent)): "1000"})
    docker = RootHelperFile(**{**_helper("docker").__dict__, "sudo_fallback": False})
    done = _run(_script(helper_dir, docker, SHIELD), bin_dir)
    assert done.returncode == 1, done.stdout
    assert (
        "FEHLER: Deshalb wurden die Hilfsskripte übersprungen, Modul shield nutzt die volle sudo-Regel, Modul docker hat "
        "hier kein root." in done.stdout.splitlines()
    )
    assert SKIPPED not in done.stdout and (captured / "nodvard-deck").exists()


@pytest.mark.parametrize("getfacl", [True, False], ids=["mit-getfacl", "ohne-getfacl"])
@needs_sh
def test_a_folder_the_root_group_may_write_skips_the_helpers(tmp_path, getfacl):
    helper_dir = tmp_path / "usr-local-lib" / "nodvard-deck"
    parent = str(helper_dir.parent)
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path, stat_values={("%a", parent): "2775"})
    if not getfacl:
        _stub(bin_dir / "getfacl", "exit 127\n")
    done = _run(_script(helper_dir, SHIELD), bin_dir)
    assert done.returncode == 0 and not (captured / "nodvard_shield_deck").exists(), done.stdout
    lines = done.stdout.splitlines()
    assert lines[lines.index(host_setup.KEY_ADDED) + 1:-1] == [
        (
            f"Hinweis: Im Ordner {parent} darf die Gruppe root schreiben (Rechte 2775). Wer in ihr ist, könnte die "
            f"Hilfsskripte austauschen und wäre damit root. Abhilfe als root: chmod g-w {parent}"
        ),
        SKIPPED,
    ]


@needs_sh
def test_a_symlinked_helper_folder_is_never_used(tmp_path):
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    helper_dir.symlink_to(elsewhere, target_is_directory=True)
    done = _run(_script(helper_dir, SHIELD), bin_dir)
    assert done.returncode == 0
    assert not list(elsewhere.iterdir()) and not (captured / "nodvard_shield_deck").exists()
    lines = done.stdout.splitlines()
    assert f"Hinweis: {helper_dir} ist ein Link. Die Hilfsskripte gehören in einen echten Ordner." in " ".join(lines)
    assert SKIPPED in lines


@needs_sh
def test_without_visudo_the_helpers_are_skipped_quietly(tmp_path):
    bin_dir, _, helper_dir, _ = _helper_sandbox(tmp_path, with_visudo=False)
    done = _run(_script(helper_dir, SHIELD), bin_dir)
    assert done.returncode == 0
    assert "sudo ist nicht installiert" in done.stdout and "Hilfsskript" not in done.stdout
    assert not (helper_dir / "shield-root").exists()


@needs_sh
def test_a_helper_rule_is_taken_back_when_the_whole_config_breaks(tmp_path):
    # Die Gesamtprüfungen vorher und nach der vollen Regel klappen, die dritte (nach der Regel für shield-root) nicht.
    bin_dir, log, helper_dir, _ = _helper_sandbox(tmp_path, visudo_whole_fails_on_call=3)
    done = _run(_script(helper_dir, SHIELD), bin_dir)
    assert done.returncode == 0, done.stdout
    assert "rm -f /etc/sudoers.d/nodvard_shield_deck" in log.read_text()
    assert (
        "Hinweis: Das Hilfsskript shield-root wurde nicht eingerichtet: Seine sudo-Regel hat die Prüfung mit visudo nicht "
        "bestanden." in done.stdout
    )


@needs_sh
def test_helpers_are_installed_when_another_file_already_breaks_visudo(tmp_path):
    """Scheitert `visudo -c` an einer fremden Datei, werden die Hilfsskripte trotzdem eingerichtet: Es zählt die Prüfung
    der eigenen Datei."""
    bin_dir, log, helper_dir, captured = _helper_sandbox(tmp_path, visudo_whole_fails=True)
    done = _run(_script(helper_dir, SHIELD, SYSTEM), bin_dir)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (captured / "nodvard_shield_deck").exists() and (captured / "nodvard_system_deck").exists()
    assert "Hilfsskript shield-root (Version 1) eingerichtet, mit eigener sudo-Regel." in done.stdout
    assert "Hilfsskript system-root (Version 2) eingerichtet, mit eigener sudo-Regel." in done.stdout
    assert "wurde nicht eingerichtet" not in done.stdout
    calls = log.read_text()
    assert "visudo -c -q -f /etc/sudoers.d/nodvard_shield_deck" in calls
    assert "rm -f /etc/sudoers.d/" not in calls


@needs_sh
def test_temp_files_are_removed(tmp_path):
    bin_dir, _, helper_dir, _ = _helper_sandbox(tmp_path)
    script = _script(helper_dir, SHIELD, SYSTEM)
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "LC_ALL": "C.UTF-8", "TMPDIR": str(tmpdir)}
    done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env, timeout=30, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert list(tmpdir.iterdir()) == []


def test_helpers_require_sudo_except_for_root():
    for user, sudo in ((USER, False), ("root", True), ("root", False)):
        script, _ = build_setup_script(user, KEY, sudo=sudo, helpers=[SHIELD])
        if user == "root":
            assert "HS shield-root" in script and "base64" in script
            assert "visudo" not in script and "/etc/sudoers.d/" not in script
        else:
            assert "Hilfsskript" not in script and "base64" not in script


def test_with_helpers_the_script_keeps_its_shape():
    script, one_liner = build_setup_script(USER, KEY, sudo=True, helpers=[SHIELD, SYSTEM], full_sudo=True)
    assert "'" not in script and "\n\n" not in script
    assert _command_script(one_liner) == "; ".join(script.split("\n"))
    assert max(len(line.encode("utf-8")) for line in one_liner.splitlines()) <= 1000
    assert script.index("NOPASSWD: ALL") < script.index("HS shield-root") < script.index("HS system-root")
    assert script.index("HS system-root") < script.index('[ -z "$F" ]'), "vor der Schlussprüfung"
    for source in (script, one_liner):
        done = subprocess.run(["sh", "-n"], input=source, capture_output=True, encoding="utf-8", timeout=20, check=False)
        assert done.returncode == 0, done.stderr
    assert 'D="/usr/local/lib/nodvard-deck"' in script and '"/etc/sudoers.d/nodvard_shield_$U"' in script


@pytest.mark.parametrize(
    "bad",
    [
        RootHelperFile(**{**SHIELD.__dict__, "ext_id": "Shield"}),
        RootHelperFile(**{**SHIELD.__dict__, "ext_id": "a b"}),
        RootHelperFile(**{**SHIELD.__dict__, "ext_id": "x;id"}),
        RootHelperFile(**{**SHIELD.__dict__, "sha256": "zz"}),
        RootHelperFile(**{**SHIELD.__dict__, "version": 0}),
    ],
)
def test_invalid_helpers_are_refused(bad):
    with pytest.raises(SetupError):
        build_setup_script(USER, KEY, sudo=True, helpers=[bad])


def test_a_helper_twice_or_a_strange_folder_is_refused():
    with pytest.raises(SetupError):
        build_setup_script(USER, KEY, sudo=True, helpers=[SHIELD, SHIELD])
    for folder in ("relativ", "/a//b", "/a/../b", '/a"b', "/a b", "/a/$(id)"):
        with pytest.raises(SetupError):
            build_setup_script(USER, KEY, sudo=True, helpers=[SHIELD], helper_dir=folder)


def test_a_command_that_would_be_too_long_is_refused():
    # Zufälliger Text lässt sich nicht weiter komprimieren, die Skripte bleiben im Befehl so groß, wie sie sind.
    noise = random.Random(7)
    big = [_helper(f"modul-{i}", body="# " + base64.b64encode(noise.randbytes(12000)).decode() + "\n") for i in range(10)]
    with pytest.raises(SetupError, match="zu lang"):
        build_setup_script(USER, KEY, sudo=True, helpers=big)


def test_notes_name_the_helpers():
    notes = host_setup.setup_notes(USER, groups=[], sudo=True, helpers=["shield-root", "system-root"])
    assert any("shield-root, system-root" in n and "Die Module rufen ein Skript nur auf" in n for n in notes)
    # Die Hinweise beschreiben den heutigen Stand, keine Vorgeschichte und keine Pläne.
    assert not any(word in n for n in notes for word in ("noch nicht", "schon", "Später", "weiter über"))
    assert not any("Hilfsskripte" in n for n in host_setup.setup_notes(USER, groups=[], sudo=True))
    assert not any("Hilfsskripte" in n for n in host_setup.setup_notes(USER, groups=[], sudo=False, helpers=["x-root"]))


def _visudo_without_digests(bin_dir: Path, log: Path) -> None:
    """visudo wie vor sudo 1.8.7 oder von sudo-rs: Eine Datei mit `sha256:` gilt als Fehler."""
    _stub(bin_dir / "visudo", f'''echo "visudo $*" >> "{log}"
for a in "$@"; do f=$a; done
case "$*" in *-f*) ! grep -q "sha256:" "$f";; *) exit 0;; esac
''')


@needs_sh
def test_the_rule_carries_the_checksum_or_says_why_not(tmp_path):
    bin_dir, log, helper_dir, captured = _helper_sandbox(tmp_path)
    done = _run(_script(helper_dir, SHIELD), bin_dir)
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"sha256:{SHIELD.sha256} " in (captured / "nodvard_shield_deck").read_text()
    assert "Prüfsumme" not in done.stdout

    (tmp_path / "alt").mkdir()
    bin_dir, log, helper_dir, captured = _helper_sandbox(tmp_path / "alt")
    _visudo_without_digests(bin_dir, log)
    done = _run(_script(helper_dir, SHIELD), bin_dir)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (captured / "nodvard_shield_deck").read_text() == f"deck ALL=(root) NOPASSWD: {helper_dir}/shield-root\n"
    assert host_setup.setup_messages(done.stdout)[-1] == host_setup.PLAIN_RULE
    assert host_setup.setup_report(done.stdout, user="deck")["plain_rules"] == ["shield"]


def _narrow(helper_dir: Path, *helpers: RootHelperFile) -> str:
    return build_setup_script(USER, KEY, sudo=True, helpers=helpers, helper_dir=str(helper_dir), full_sudo=False)[0]


@needs_sh
def test_a_checksum_that_sudo_does_not_list_falls_back_to_the_plain_rule(tmp_path):
    # Auch neben der vollen Regel, mit der jeder Startversuch klappen würde.
    bin_dir, _, helper_dir, captured = _helper_sandbox(tmp_path)
    (tmp_path / "sudo-ohne-pruefsumme").write_text("")
    done = _run(_script(helper_dir, SHIELD, SYSTEM), bin_dir)
    assert done.returncode == 0, done.stdout + done.stderr
    rule = (captured / "nodvard_shield_deck").read_text()
    assert rule == host_setup.helper_rule(USER, SHIELD, str(helper_dir), digest=False)
    messages = host_setup.setup_messages(done.stdout)
    assert "Hilfsskript shield-root (Version 1) eingerichtet, mit eigener sudo-Regel ohne Prüfsumme." in messages
    assert done.stdout.count(host_setup.PLAIN_RULE) == 1, "ein Hinweis für alle Skripte"
    report = host_setup.setup_report(done.stdout, user=USER)
    assert report["plain_rules"] == ["shield", "system"]
    record = host_setup.setup_record(USER, report, sudo=True, helpers=[SHIELD, SYSTEM], helper_dir=str(helper_dir))
    assert record["sudoers"]["/etc/sudoers.d/nodvard_shield_deck"] == hashlib.sha256(rule.encode()).hexdigest()


@needs_sh
def test_the_checksum_stays_when_sudo_lists_nothing(tmp_path):
    bin_dir, log, helper_dir, captured = _helper_sandbox(tmp_path)
    (tmp_path / "sudo-kaputt").write_text("")
    done = _run(_narrow(helper_dir, SHIELD), bin_dir)
    assert (captured / "nodvard_shield_deck").read_text() == host_setup.helper_rule(USER, SHIELD, str(helper_dir))
    assert "Prüfsumme" not in done.stdout
    assert [line for line in log.read_text().splitlines() if line.startswith("sudo ")] == ["sudo -n -l"]
