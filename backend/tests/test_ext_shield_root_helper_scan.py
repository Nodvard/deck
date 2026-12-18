"""Nodvard Shield: Virenscan und Wächter über das Hilfsskript `shield-root` (ab Version 6).

Gleichlauf: Der bisherige Befehl (`antivirus.guard_command` mit `build_scan_command` bzw. `build_watch_command`) und
das Skript laufen gegen dieselben Attrappen über denselben Ordnerbaum; nur Sperre und Hilfsdateien liegen je Seite
woanders. Die Ausgabe muss gleich sein, auch die Argumente, mit denen `clamscan` aufgerufen wird (die Attrappe gibt sie
aus)."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from contextlib import ExitStack
from pathlib import Path

import pytest
from shield_helper_kit import EXT_DIR, SCRIPT, SH, helper_copy, run_sh, stubs

MARK = "@@scan-rc-0123456789abcdef="
HEX = "0123456789abcdef"

needs_sh = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("sh") is None or shutil.which("find") is None,
    reason="braucht eine echte POSIX-Shell und find",
)
# Ohne root nimmt der alte Befehl die Sperre im Heimatordner (im Test ohne HOME: gar keine), das Skript läuft immer als
# root. Nur die Tests zur Sperre selbst brauchen deshalb root.
needs_root = pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="braucht root")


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


# Gibt jedes Argument aus (die Dateiliste ohne ihren zufälligen Namen, dafür ihren Inhalt). Ein Name mit "evil" ist ein
# Fund (Code 1).
CLAMSCAN = r'''rc=0
for a in "$@"; do
    case $a in
        --file-list=*) echo "opt:--file-list"; while IFS= read -r f; do echo "list:$f"; case $f in *evil*) rc=1;; esac; done < "${a#--file-list=}" ;;
        -*) echo "opt:$a" ;;
        *) echo "file:$a"; case $a in *evil*) rc=1;; esac ;;
    esac
done
echo "Scanned files: 2"
exit $rc
'''


def _tree(tmp_path: Path) -> Path:
    """Ein Baum mit frisch geänderten Dateien: sauber, Fund, ausgenommener Ordner (auch mit Sonderzeichen), ungewöhnlicher
    Name (Zeilenumbruch), ein Ordner als Verknüpfung."""
    tree = tmp_path / "baum"
    (tree / "a" / "sub").mkdir(parents=True)
    (tree / "a" / "sauber.txt").write_text("x")
    (tree / "a" / "sub" / "evil.sh").write_text("x")
    (tree / "a" / "aus").mkdir()
    (tree / "a" / "aus" / "evil-ausgenommen.sh").write_text("x")
    (tree / "a" / "we[i]rd*").mkdir()
    (tree / "a" / "we[i]rd*" / "evil-auch-aus.sh").write_text("x")
    (tree / "a" / "zeile\numbruch-evil.sh").write_text("x")
    (tree / "b").mkdir()
    (tree / "b" / "evil2.sh").write_text("x")
    (tree / "link").symlink_to(tree / "b", target_is_directory=True)
    return tree


def _memory_awk(available: int | str) -> str:
    return f'case "$*" in */proc/meminfo) echo "{available}";; *) exec /usr/bin/awk "$@";; esac\n'


def _scan_both(tmp_path: Path, paths: list[str], *, exclude: list[str], tools: dict[str, str] | None = None,
               limit_s: int = 600, wait_s: int = 30, prepare=None, use_clamd: bool = False,
               memory: str | None = None, clamd_conf: str | None = None,
               daemon_config: str | None = "MaxFileSize 1000M\nMaxScanSize 1000M\n") -> list[tuple[int, str]]:
    av = _av()
    outs = []
    for name in ("alt", "neu"):
        base = tmp_path / name
        bin_dir = stubs(base, {
            "clamscan": CLAMSCAN, "clamdscan": "exit 1\n", "awk": _memory_awk(2097152), **(tools or {}),
        })
        path = f"{bin_dir}:/usr/bin:/bin"
        if clamd_conf is not None:
            daemon_config = clamd_conf
        conf = base / "etc" / "clamav" / "clamd.conf"
        if daemon_config is not None:
            conf.parent.mkdir(parents=True)
            conf.write_text(daemon_config)
        if prepare is not None:
            prepare(base)
        if name == "alt":
            scan = av.build_scan_command(paths, max_filesize_mb=50, exclude=exclude, mark=MARK, use_clamd=use_clamd)
            scan = scan.replace("ETCDIR=/etc;", f"ETCDIR={shlex.quote(str(base / 'etc'))};")
            command = av.guard_command(scan,
                                       mark=MARK, limit_s=limit_s, wait_s=wait_s, root_dir=str(base / "lock"))
            if memory is not None:
                mem = base / "meminfo"
                mem.write_text(memory)
                command = command.replace("/proc/meminfo", str(mem))
            command = command.replace("/etc/clamav/clamd.conf", str(conf))
            outs.append(run_sh([SH, "-c", command], path))
        else:
            args = av.scan_helper_args(paths, max_filesize_mb=50, exclude=exclude, mark=MARK, limit_s=limit_s, wait_s=wait_s,
                                       use_clamd=use_clamd)
            helper = helper_copy(base, path=path, sdmark=base / "sd")
            helper.write_text(helper.read_text().replace("/etc/clamav/clamd.conf", str(conf)))
            if memory is not None:
                mem = base / "meminfo"
                mem.write_text(memory)
                helper.write_text(helper.read_text().replace("/proc/meminfo", str(mem)))
            outs.append(run_sh([SH, str(helper), *args], "/nicht-da"))
    return outs


CLAMD = '''[ "$1" != --ping ] || exit 0
for a in "$@"; do
    case $a in --file-list=*)
        while IFS= read -r f; do
            case $f in *evil*) printf '%s: Test.Signature FOUND\n' "$f"; found=1;; esac
        done < "${a#--file-list=}"
    ;; esac
done
exit "${found:-0}"
'''


def _recording_clamd(visits: Path) -> str:
    return CLAMD.replace('case $f in *evil*)', f'printf "%s\\n" "$f" >> {shlex.quote(str(visits))}; case $f in *evil*)')


ENOUGH_MEMORY = "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n"
LOW_MEMORY = "MemTotal: 524288 kB\nMemAvailable: 131072 kB\n"


SCAN_TIMEOUT = f'''kill -ALRM "${{SCAN_TIMEOUT_PID:?}}"
exec {shlex.quote(sys.executable)} -c 'import signal; signal.pause()'
'''


@pytest.fixture
def scan_timeout():
    timeout = shutil.which("timeout")
    assert timeout is not None
    return {
        "timeout": f'''case $1 in --version) exec {shlex.quote(timeout)} "$@";; esac
kill_after=$2
shift 3
export SCAN_TIMEOUT_PID=$$
exec {shlex.quote(timeout)} -k "$kill_after" 0 "$@"
''',
        "sleep": "exit 99",
    }


@needs_sh
def test_scan_timeout_is_triggered_by_the_scanner(tmp_path, scan_timeout):
    bin_dir = stubs(tmp_path, scan_timeout)
    finding = f"{tmp_path / 'evil.sh'}: Test.Signature FOUND\n"
    scanner = f"printf '%s' {shlex.quote(finding)}\n{SCAN_TIMEOUT}"
    command = f"timeout -k 1 5 true && timeout -k 15 600 sh -c {shlex.quote(scanner)}"
    rc, output = run_sh([SH, "-c", command], f"{bin_dir}:/usr/bin:/bin")
    assert (rc, output) == (124, finding)


@needs_sh
@pytest.mark.parametrize("memory", [ENOUGH_MEMORY, LOW_MEMORY], ids=["mit-speicher", "ohne-speicher"])
def test_quick_scan_prefers_the_running_daemon_even_with_available_memory(tmp_path, memory):
    root = tmp_path / "ordinary"
    root.touch()
    visits = tmp_path / "visited"
    old, new = _scan_both(tmp_path, [str(root)], exclude=[], tools={"clamdscan": _recording_clamd(visits)},
                          use_clamd=True, memory=memory)
    assert old == new
    assert visits.read_text().splitlines() == [str(root)] * 2
    assert "opt:" not in new[1]
    assert new[1].endswith(f"{MARK}0\n")
    result = _av().parse_scan_output(new[1], MARK, [str(root)])
    assert result.status == "error" and "Größenlimits" in result.error and result.files_scanned is None


@needs_sh
@pytest.mark.parametrize("memory", [ENOUGH_MEMORY, LOW_MEMORY], ids=["mit-speicher", "ohne-speicher"])
def test_quick_scan_retries_when_the_daemon_disconnects(tmp_path, memory):
    infected = tmp_path / "evil.sh"
    infected.touch()
    paths = [str(infected), str(tmp_path / "missing")]
    daemon = '[ "$1" != --ping ] || exit 0; echo "ERROR: Connection lost"; exit 2'
    standalone = """for f in "$@"; do case $f in */evil.sh) target=$f;; esac; done
test -r "$target" || exit 2
printf '%s: Test.Signature FOUND\n' "$target"
echo 'Scanned files: 1'
echo 'Infected files: 1'
exit 1
"""
    old, new = _scan_both(tmp_path, paths, exclude=[], use_clamd=True, memory=memory,
                          tools={"clamdscan": daemon, "clamscan": standalone})
    assert old == new
    result = _av().parse_scan_output(new[1], MARK, paths)
    assert "Scanpfad" in result.error
    if memory == ENOUGH_MEMORY:
        assert (result.status, result.findings, result.files_scanned) == (
            "infected", [(str(infected), "Test.Signature")], 1,
        )
        assert not result.unreliable
    else:
        assert not result.findings and "1536 MiB" in result.error


@needs_sh
def test_quick_scan_reports_both_memory_and_missing_roots(tmp_path):
    root = tmp_path / "existing"
    root.mkdir()
    paths = [str(root), str(tmp_path / "missing")]
    old, new = _scan_both(tmp_path, paths, exclude=[], use_clamd=True, memory=LOW_MEMORY)
    assert old == new
    result = _av().parse_scan_output(new[1], MARK, paths)
    assert result.status == "error" and "Arbeitsspeicher" in result.error and "Scanpfad" in result.error


@needs_sh
@pytest.mark.parametrize("memory", [ENOUGH_MEMORY, LOW_MEMORY], ids=["mit-speicher", "ohne-speicher"])
def test_quick_scan_checks_reachable_roots_when_one_is_missing(tmp_path, memory):
    root = tmp_path / "link"
    root.symlink_to(tmp_path / "missing", target_is_directory=True)
    infected = tmp_path / "evil.sh"
    infected.touch()
    paths = [str(root), str(infected)]
    standalone = """for f in "$@"; do case $f in */link) exit 2;; */evil.sh) target=$f;; esac; done
test -r "$target" || exit 2
printf '%s: Test.Signature FOUND\n' "$target"
echo 'Infected files: 1'
exit 1
"""
    old, new = _scan_both(tmp_path, paths, exclude=[], tools={"clamdscan": CLAMD, "clamscan": standalone},
                          use_clamd=True, memory=memory)
    assert old == new
    result = _av().parse_scan_output(new[1], MARK, paths)
    assert result.findings == [(str(infected), "Test.Signature")]
    assert result.status == "infected" and "Scanpfad" in result.error


@needs_sh
def test_quick_scan_uses_clamd_with_exclusions_and_more_than_2000_files(tmp_path):
    tree = tmp_path / "baum"
    tree.mkdir()
    for i in range(2001):
        (tree / f"file-{i}").write_text("x")
    (tree / "evil.sh").write_text("x")
    excluded = tree / "aus+nahme"
    excluded.mkdir()
    (excluded / "evil.sh").write_text("x")
    visits = tmp_path / "visited"
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[str(excluded)], tools={"clamdscan": _recording_clamd(visits)},
                          use_clamd=True, memory=LOW_MEMORY)
    assert old == new
    assert len(visits.read_text().splitlines()) == 2 * 2002
    result = _av().parse_scan_output(new[1], MARK, [str(tree)])
    assert result.status == "infected" and result.findings == [(str(tree / "evil.sh"), "Test.Signature")]
    assert result.files_scanned is None and result.unreliable and result.skipped == 0
    assert result.confirmed_paths == {str(tree / "evil.sh")}
    assert "opt:" not in new[1]


@needs_sh
@pytest.mark.parametrize("memory", [ENOUGH_MEMORY, LOW_MEMORY], ids=["mit-speicher", "ohne-speicher"])
def test_quick_scan_root_stays_on_its_filesystem(tmp_path, memory):
    log = tmp_path / "find-args"
    tools = {"clamdscan": CLAMD, "find":
             f'found=0; for a in "$@"; do [ "$a" != -xdev ] || found=1; done; echo "$found" >> "{log}"; exit 0'}
    old, new = _scan_both(tmp_path, ["/"], exclude=[], tools=tools, use_clamd=True, memory=memory)
    assert old == new
    assert log.read_text().splitlines() == ["1", "1"]
    assert "opt:" not in new[1]


@needs_sh
@pytest.mark.parametrize("memory", [ENOUGH_MEMORY, LOW_MEMORY], ids=["mit-speicher", "ohne-speicher"])
def test_quick_scan_keeps_the_file_size_limit(tmp_path, memory):
    tree = tmp_path / "baum"
    tree.mkdir()
    for name, size in [("small", 1), ("limit", 50 * 1024 * 1024), ("large", 50 * 1024 * 1024 + 1)]:
        with (tree / name).open("wb") as file:
            file.truncate(size)
    visits = tmp_path / "visited"
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], tools={"clamdscan": _recording_clamd(visits)},
                          use_clamd=True, memory=memory)
    assert old == new and f"@@scan-limits-unverified-{HEX}\n{MARK}0\n" in new[1]
    assert sorted(visits.read_text().splitlines()) == sorted([str(tree / "small"), str(tree / "limit")] * 2)


@needs_sh
def test_quick_scan_reports_unchecked_names_that_cannot_go_in_a_file_list(tmp_path):
    tree = tmp_path / "baum"
    tree.mkdir()
    (tree / "line\nbreak").write_text("x")
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], tools={"clamdscan": CLAMD},
                          use_clamd=True, memory=LOW_MEMORY)
    assert old == new and "opt:" not in new[1]
    result = _av().parse_scan_output(new[1], MARK, [str(tree)])
    assert result.status == "error" and "unvollständig" in result.error


@needs_sh
def test_quick_scan_checks_regular_files_despite_nested_symlinks(tmp_path):
    tree = tmp_path / "baum"
    tree.mkdir()
    infected = tree / "evil.sh"
    infected.write_text("x")
    (tree / "link").symlink_to(infected)
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], tools={"clamdscan": CLAMD},
                          use_clamd=True, memory=LOW_MEMORY)
    assert old == new
    result = _av().parse_scan_output(new[1], MARK, [str(tree)])
    assert result.findings == [(str(infected), "Test.Signature")] and result.files_scanned is None


@needs_sh
def test_quick_scan_keeps_clamd_findings_after_server_timeout(tmp_path, scan_timeout):
    infected = tmp_path / "evil.sh"
    infected.write_text("x")
    daemon = CLAMD.replace('exit "${found:-0}"', SCAN_TIMEOUT)
    for _, output in _scan_both(tmp_path, [str(infected)], exclude=[], tools={**scan_timeout, "clamdscan": daemon},
                               use_clamd=True, memory=LOW_MEMORY):
        assert output.endswith(f"@@scan-timeout-{HEX}\n"), output
        assert MARK not in output, output
        result = _av().parse_scan_output(output, MARK, [str(infected)])
        assert result.findings == [(str(infected), "Test.Signature")]
        assert result.status == "infected" and result.aborted and result.paths_unsure


@needs_sh
@pytest.mark.parametrize("memory", [ENOUGH_MEMORY, LOW_MEMORY], ids=["mit-speicher", "ohne-speicher"])
def test_quick_scan_does_not_count_files_above_the_daemon_limit(tmp_path, memory):
    tree = tmp_path / "baum"
    tree.mkdir()
    (tree / "ordinary").write_text("x")
    with (tree / "evil-large").open("wb") as file:
        file.truncate(26 * 1024 * 1024)
    daemon = CLAMD.replace('case $f in *evil*)', 'test "$(wc -c < "$f")" -le 26214400 || continue; case $f in *evil*)')
    standalone = """for a in "$@"; do last=$a; done
test -r "$last/evil-large" || exit 2
printf '%s/evil-large: Test.Signature FOUND\n' "$last"
echo 'Scanned files: 2'
exit 1
"""
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], tools={"clamdscan": daemon, "clamscan": standalone},
                          use_clamd=True, memory=memory, clamd_conf="MaxFileSize 25M\nMaxScanSize 200M\n")
    assert old == new
    result = _av().parse_scan_output(new[1], MARK, [str(tree)])
    assert result.status == "error" and "Größenlimits" in result.error and result.files_scanned is None
    assert result.findings == [] and "opt:" not in new[1]


@needs_sh
@pytest.mark.parametrize("memory", [ENOUGH_MEMORY, LOW_MEMORY], ids=["mit-speicher", "ohne-speicher"])
def test_quick_scan_does_not_trust_a_daemon_with_an_old_size_limit(tmp_path, memory):
    tree = tmp_path / "baum"
    tree.mkdir()
    infected = tree / "evil-large"
    with infected.open("wb") as file:
        file.truncate(26 * 1024 * 1024)
    daemon = CLAMD.replace('case $f in *evil*)', 'test "$(wc -c < "$f")" -le 26214400 || continue; case $f in *evil*)')
    standalone = f"printf '%s: Test.Signature FOUND\\n' '{infected}'\necho 'Infected files: 1'\nexit 1"
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], tools={"clamdscan": daemon, "clamscan": standalone},
                          use_clamd=True, memory=memory)
    assert old == new
    result = _av().parse_scan_output(new[1], MARK, [str(tree)])
    assert result.status == "error" and "unvollständig" in result.error and result.files_scanned is None
    assert result.findings == [] and "opt:" not in new[1]


@needs_sh
def test_quick_scan_keeps_daemon_findings_after_a_daemon_error(tmp_path):
    tree = tmp_path / "baum"
    tree.mkdir()
    first = tree / "first"
    first.touch()
    daemon = (
        '[ "$1" != --ping ] || exit 0\n'
        f"printf '%s: Test.Signature FOUND\\n' '{first}'\necho 'ERROR: connection lost'\nexit 1"
    )
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], tools={"clamdscan": daemon},
                          use_clamd=True, memory=LOW_MEMORY)
    assert old == new
    result = _av().parse_scan_output(new[1], MARK, [str(tree)])
    assert result.status == "infected" and result.section_incomplete and result.unreliable
    assert result.findings == [(str(first), "Test.Signature")]


@needs_sh
def test_quick_scan_keeps_daemon_findings_after_a_file_listing_error(tmp_path):
    infected = tmp_path / "evil.sh"
    infected.touch()
    find = f"printf '%s\\n' '{infected}'\nexit 1"
    old, new = _scan_both(tmp_path, [str(infected)], exclude=[], tools={"clamdscan": CLAMD, "find": find},
                          use_clamd=True, memory=LOW_MEMORY)
    assert old == new
    result = _av().parse_scan_output(new[1], MARK, [str(infected)])
    assert result.status == "infected" and result.infected == 1 and result.section_incomplete
    assert result.findings == [(str(infected), "Test.Signature")] and result.unreliable


@needs_sh
def test_quick_scan_reports_a_broken_symlink_as_scan_root(tmp_path):
    root = tmp_path / "link"
    root.symlink_to(tmp_path / "missing", target_is_directory=True)
    old, new = _scan_both(tmp_path, [str(root)], exclude=[], tools={"clamdscan": CLAMD},
                          use_clamd=True, memory=LOW_MEMORY)
    assert old == new
    result = _av().parse_scan_output(new[1], MARK, [str(root)])
    assert result.status == "error" and "Scanpfad" in result.error


@needs_sh
@pytest.mark.parametrize("memory", [ENOUGH_MEMORY, LOW_MEMORY], ids=["mit-speicher", "ohne-speicher"])
@pytest.mark.parametrize("with_files", [False, True], ids=["leer", "mit-datei"])
def test_quick_scan_does_not_infer_coverage_from_daemon_success(tmp_path, with_files, memory):
    tree = tmp_path / "baum"
    tree.mkdir()
    target = tree / "ordinary"
    if with_files:
        target.touch()
    visits = tmp_path / "visited"
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], tools={"clamdscan": _recording_clamd(visits)},
                          use_clamd=True, memory=memory)
    assert old == new and new[1].endswith(f"{MARK}0\n")
    av = _av()
    result = av.parse_scan_output(new[1], MARK, [str(tree)])
    if with_files:
        assert visits.read_text().splitlines() == [str(target)] * 2
        assert result.status == "error" and result.section_incomplete and result.files_scanned is None
        assert result.error == av.CLAMD_LIMITS_UNVERIFIED_MESSAGE
    else:
        assert not visits.exists()
        assert result.status == "clean" and result.files_scanned == 0


@needs_sh
@pytest.mark.parametrize("memory", [
    LOW_MEMORY, "MemTotal: 8388608 kB\nMemAvailable: 131072 kB\n", "MemTotal: 8388608 kB\nMemAvailable: 0 kB\n",
])
def test_quick_scan_refuses_to_load_a_database_without_memory(tmp_path, memory):
    root = tmp_path / "ordinary"
    root.touch()
    old, new = _scan_both(tmp_path, [str(root)], exclude=[], tools={"clamdscan": "exit 1"},
                          use_clamd=True, memory=memory)
    assert old == new and f"@@scan-memory-{HEX}\n" in new[1]
    assert "opt:" not in new[1] and MARK not in new[1]
    result = _av().parse_scan_output(new[1], MARK, [str(root)])
    assert result.status == "error" and "Arbeitsspeicher" in result.error


EXCLUDES = ["/srv/a+b", "/data/x[1]/", "relativ", "/home/../etc", "/" + "y" * 600, "/tmp/**", "/a//b/./c"]


@needs_sh
@pytest.mark.parametrize("kind", ["quick", "deep", "custom"])
def test_a_scan_behaves_like_the_old_command(tmp_path, kind):
    av = _av()
    tree = _tree(tmp_path)
    paths = {"quick": [str(tree / "a"), str(tree / "link"), str(tree / "fehlt")], "deep": ["/"],
             "custom": [str(tree / "a" / "sub")]}[kind]
    old, new = _scan_both(tmp_path, paths, exclude=EXCLUDES if kind == "custom" else [])
    assert new == old
    out = old[1]
    assert out.startswith(f"@@scan-roots-{HEX}=")
    assert ("opt:--cross-fs=no" in out) == (kind == "deep")
    assert f"opt:--exclude-dir={av.scan_exclude_regex('/proc')}" in out
    if kind == "custom":
        assert "opt:--exclude-dir=^/srv/a\\+b(/|$)" in out and "opt:--exclude-dir=^/tmp(/|$)" in out
    assert out.endswith(f"Scanned files: 2\n@@scan-fallback-{HEX}\n{MARK}0\n") and old[0] == 0


@pytest.mark.needs_root
@needs_sh
@needs_root
def test_a_busy_server_makes_the_scan_wait_and_give_up_like_before(tmp_path, scan_timeout):
    import fcntl

    with ExitStack() as locks:
        def hold(base: Path) -> None:
            (base / "lock").mkdir(mode=0o700)
            fh = locks.enter_context((base / "lock" / "scan.lock").open("a"))
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)

        old, new = _scan_both(tmp_path, ["/tmp"], exclude=[], tools=scan_timeout,
                              limit_s=10, wait_s=1, prepare=hold)
    assert new == old and old[1] == f"@@scan-busy-{HEX}\n"


@needs_sh
def test_the_time_limit_ends_the_scan_like_before(tmp_path, scan_timeout):
    old, new = _scan_both(tmp_path, ["/tmp"], exclude=[], tools={**scan_timeout, "clamscan": SCAN_TIMEOUT}, limit_s=4)
    assert new == old and old[1].endswith(f"@@scan-timeout-{HEX}\n"), (old, new)
    assert MARK not in old[1], old[1]


@needs_sh
@pytest.mark.parametrize("rc", [0, 1])
def test_scans_use_the_running_daemon_without_loading_signatures(tmp_path, rc):
    tree = _tree(tmp_path)
    (tree / "b").chmod(0o700)
    (tree / "b" / "evil2.sh").chmod(0o600)
    calls = tmp_path / "clamd-calls"
    clamd = ('case "$1" in --ping) exit 0;; esac\n'
             'for a in "$@"; do case $a in /*) [ -r "$a" ] || exit 2;; esac; done\n'
             f'printf "%s\\n" "$@" >> {shlex.quote(str(calls))}\n'
             + (f'echo "{tree}/b/evil2.sh: Eicar FOUND"\n' if rc else "")
             + f"exit {rc}\n")
    old, new = _scan_both(tmp_path, [str(tree / "b")], exclude=[], tools={
        "clamdscan": clamd, "clamscan": "echo SECOND_DATABASE; exit 99\n",
        "awk": _memory_awk(0),
    })
    assert new == old
    out = new[1]
    assert "SECOND_DATABASE" not in out
    expected = []
    for side in ("alt", "neu"):
        expected += ["--fdpass", "--no-summary", "-i", f"--config-file={tmp_path}/{side}/etc/clamav/clamd.conf",
                     str(tree / "b" / "evil2.sh")]
    assert calls.read_text().splitlines() == expected
    assert out.endswith(f"{MARK}{rc}\n")


@needs_sh
@pytest.mark.parametrize("clamd", [
    "exit 1\n",
    'case "$1" in --ping) exit 0;; esac; echo "ERROR: Connection lost"; exit 2\n',
    'case "$1" in --ping) exit 0;; esac; echo "no reply from clamd"; exit 1\n',
])
@pytest.mark.parametrize("available,allowed", [(524288, False), (1572864, True), ("", False), ("kaputt", False)])
def test_fallback_checks_memory_and_explains_why_it_stops(tmp_path, clamd, available, allowed):
    tree = _tree(tmp_path) / "b"
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], tools={
        "clamdscan": clamd, "clamscan": "echo SECOND_DATABASE; exit 0\n",
        "awk": _memory_awk(available),
    })
    assert new == old
    out = new[1]
    assert ("SECOND_DATABASE" in out) is allowed
    assert f"@@scan-fallback-{HEX}" in out
    if not allowed:
        assert "ERROR:" in out and "Arbeitsspeicher" in out
        assert out.endswith(f"{MARK}2\n")
        result = _av().parse_scan_output(out, MARK, roots=[str(tree)])
        assert result.status == "error" and "Arbeitsspeicher" in result.error


@needs_sh
def test_daemon_scan_keeps_exclusions_sizes_and_symlink_roots(tmp_path):
    tree = _tree(tmp_path)
    (tree / "b" / "zu-gross").write_bytes(b"")
    with (tree / "b" / "zu-gross").open("wb") as fh:
        fh.truncate(51 * 1024 * 1024)
    calls = tmp_path / "clamd-calls"
    clamd = f'case "$1" in --ping) exit 0;; esac; printf "%s\\n" "$@" >> {shlex.quote(str(calls))}\n'
    old, new = _scan_both(tmp_path, [str(tree / "a"), str(tree / "link")],
                         exclude=[str(tree / "a" / "aus"), str(tree / "a" / "we[i]rd*")], tools={
                             "clamdscan": clamd, "clamscan": "echo SECOND_DATABASE; exit 99\n",
                         })
    assert new == old
    out = new[1]
    logged = calls.read_text()
    assert "SECOND_DATABASE" not in out and "zu-gross" not in logged
    assert "evil-ausgenommen" not in logged and "evil-auch-aus" not in logged
    assert f"{tree}/link/evil2.sh\n" in logged
    assert "Unusual file names: 1\n" in out


@needs_sh
@pytest.mark.parametrize("config", ["MaxFileSize 25M\nMaxScanSize 100M\n", "MaxFileSize 50M\nMaxScanSize 25600K\n"])
def test_daemon_scan_reports_files_over_the_daemons_limits(tmp_path, config):
    tree = _tree(tmp_path) / "b"
    with (tree / "zu-gross").open("wb") as fh:
        fh.truncate(30 * 1024 * 1024)
    clamd = 'for a in "$@"; do case $a in */zu-gross) echo FORWARDED;; esac; done\n'
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], daemon_config=config, tools={
        "clamdscan": clamd, "clamscan": "echo SECOND_DATABASE; exit 99\n",
    })
    assert new == old
    assert "FORWARDED" not in new[1] and "SECOND_DATABASE" not in new[1]
    result = _av().parse_scan_output(new[1], MARK, roots=[str(tree)])
    assert (result.status, result.files_scanned) == ("error", None)
    assert "1 Datei" in result.error and "ungeprüft" in result.error


@needs_sh
def test_daemon_scan_does_not_count_files_with_unverified_limits(tmp_path):
    tree = tmp_path / "daten"
    tree.mkdir()
    with (tree / "datei").open("wb") as fh:
        fh.truncate(30 * 1024 * 1024)
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], daemon_config="MaxFileSize 50M\nMaxScanSize 100M\n",
                         tools={"clamdscan": "exit 0\n", "awk": _memory_awk(0)})
    assert new == old
    result = _av().parse_scan_output(new[1], MARK, roots=[str(tree)])
    assert result.status == "error" and result.files_scanned is None
    assert "Größenlimits" in result.error


@needs_sh
def test_daemon_scan_keeps_findings_at_the_time_limit(tmp_path):
    tree = _tree(tmp_path) / "b"
    clamd = ('case "$1" in --ping) exit 0;; esac\n'
             f'echo "{tree}/evil2.sh: Eicar FOUND"\nsleep 20\n')
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], limit_s=4, tools={"clamdscan": clamd})
    assert new == old and new[1].endswith(f"@@scan-timeout-{HEX}\n")
    result = _av().parse_scan_output(new[1], MARK, roots=[str(tree)])
    assert result.findings == [(f"{tree}/evil2.sh", "Eicar")]
    assert result.status == "infected" and result.aborted and result.unreliable


@needs_sh
@pytest.mark.parametrize("available", [0, 1572864])
def test_daemon_scan_keeps_findings_when_it_falls_back(tmp_path, available):
    tree = _tree(tmp_path) / "b"
    clamd = ('case "$1" in --ping) exit 0;; esac\n'
             f'echo "{tree}/evil2.sh: Eicar FOUND"\necho "ERROR: Connection lost"\nexit 2\n')
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], tools={
        "clamdscan": clamd,
        "clamscan": 'echo "Scanned files: 1"; echo "Infected files: 0"; exit 0\n',
        "awk": _memory_awk(available),
    })
    assert new == old
    result = _av().parse_scan_output(new[1], MARK, roots=[str(tree)])
    assert result.findings == [(f"{tree}/evil2.sh", "Eicar")]
    assert result.status == "infected" and result.unreliable
    if not available:
        assert result.aborted


@pytest.mark.parametrize("fallback_errors", [0, 1])
def test_fallback_can_confirm_findings_after_a_path_error(fallback_errors):
    finding = "/scan/fund: Eicar FOUND\n"
    out = (
        f"{finding}/scan/datei: Permission denied. ERROR\n@@scan-retry-{HEX}\n"
        f"{finding}Scanned files: 2\nInfected files: 1\nTotal errors: {fallback_errors}\n"
        f"@@scan-fallback-{HEX}\n{MARK}1\n"
    )
    result = _av().parse_scan_output(out, MARK, roots=["/scan"])
    assert result.status == "infected" and result.findings == [("/scan/fund", "Eicar")]
    assert result.unreliable is bool(fallback_errors)


def test_fallback_hint_is_kept_with_the_scan_result():
    out = f"Scanned files: 1\n@@scan-fallback-{HEX}\n{MARK}0\n"
    result = _av().parse_scan_output(out, MARK)
    assert result.status == "clean" and result.errors == [_av().CLAMD_FALLBACK_MESSAGE]


def test_scan_functions_match_the_helper():
    text = SCRIPT.read_text(encoding="ascii")
    assert _av()._SCAN_MEMORY + _av()._CLAMD_BATCH + _av()._CLAMD_SCAN == (
        text[text.index("scan_memory() {"):text.index("scan_run() {")]
    )
    assert _av()._WATCH_CLAMD + _av()._WATCH_LIST == text[text.index("watch_clamd() {"):text.index("watch_run() {")]
    assert all(error.removeprefix("Scan fehlgeschlagen: ") in text for error in _av().SCAN_MEMORY_ERRORS)
    assert _av().HELPER_SCAN_VERSION <= _av().HELPER_BUNDLED[0]


@needs_sh
def test_ssh_deep_scan_accepts_relative_roots(tmp_path):
    av = _av()
    tree = tmp_path / "daten"
    tree.mkdir()
    infected = tree / "evil.sh"
    infected.touch()
    conf = tmp_path / "etc" / "clamav" / "clamd.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("MaxFileSize 50M\nMaxScanSize 100M\n")
    daemon = """[ "$1" != --ping ] || exit 0
for f in "$@"; do case $f in */evil.sh) target=$f;; esac; done
test -r "$target" || exit 2
printf '%s: Test.Signature FOUND\n' "$(readlink -f -- "$target")"
exit 1
"""
    bin_dir = stubs(tmp_path, {"clamdscan": daemon, "awk": _memory_awk(0)})
    command = av.build_scan_command(["daten"], mark=MARK)
    command = command.replace("ETCDIR=/etc;", f"ETCDIR={shlex.quote(str(tmp_path / 'etc'))};")
    code, output = run_sh([SH, "-c", f"cd {shlex.quote(str(tmp_path))} && {command}"], f"{bin_dir}:/usr/bin:/bin")
    assert code == 0
    result = av.parse_scan_output(output, MARK, ["daten"])
    assert result.confirmed_paths == {str(infected)}
    assert "Arbeitsspeicher" not in output


@needs_sh
@pytest.mark.parametrize("rc", [0, 1])
def test_daemon_batches_use_the_helper_without_shell_command_text(tmp_path, rc):
    tree = tmp_path / "daten"
    tree.mkdir()
    finding = tree / "fund;$(touch fremder-befehl)\nzeile"
    finding.touch()
    bin_dir = stubs(tmp_path, {
        "sh": "echo SHELL_COMMAND_TEXT; exit 99\n",
        "clamdscan": 'case "$1" in --ping) exit 0;; esac\n'
                     + (f'printf "%s: Eicar FOUND\\n" {shlex.quote(str(finding))}\n' if rc else "")
                     + f"exit {rc}\n",
        "clamscan": "echo SECOND_DATABASE; exit 99\n",
        "awk": _memory_awk(0),
    })
    helper = helper_copy(tmp_path, path=f"{bin_dir}:/usr/bin:/bin", sdmark=tmp_path / "sd")
    conf = tmp_path / "etc" / "clamav" / "clamd.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("MaxFileSize 50M\nMaxScanSize 100M\n")
    args = _av().scan_helper_args([str(tree)], max_filesize_mb=50, exclude=[], mark=MARK, limit_s=600, wait_s=30)
    done = subprocess.run([SH, str(helper), *args], capture_output=True, text=True, timeout=30, check=False,
                          cwd=tmp_path)
    assert done.returncode == 0 and done.stderr == ""
    assert done.stdout.endswith(f"Unusual file names: 1\n{MARK}{rc}\n")
    assert "SHELL_COMMAND_TEXT" not in done.stdout and "SECOND_DATABASE" not in done.stdout
    assert not (tmp_path / "fremder-befehl").exists()
    if rc:
        assert f"{finding}: Eicar FOUND\n" in done.stdout


@needs_sh
@pytest.mark.parametrize("paths,cross_fs", [(["/"], False), (["/srv", "/home"], True)])
def test_daemon_scan_keeps_the_filesystem_boundary(tmp_path, paths, cross_fs):
    calls = tmp_path / "find-calls"
    old, new = _scan_both(tmp_path, paths, exclude=[], tools={
        "clamdscan": "exit 0\n", "clamscan": "echo SECOND_DATABASE; exit 99\n",
        "find": f'printf "%s\\n" "$@" >> {shlex.quote(str(calls))}\n',
    })
    assert new == old and "SECOND_DATABASE" not in new[1]
    assert ("-xdev\n" in calls.read_text()) is (not cross_fs)


@needs_sh
@pytest.mark.parametrize("use_clamd", [False, True], ids=["tiefenscan", "schnellscan"])
def test_scans_include_proxmox_ipc_files(tmp_path, use_clamd):
    tree = tmp_path / "dev" / "shm"
    tree.mkdir(parents=True)
    ipc = tree / "qb-1234-5678-pve2-data"
    ipc.write_text("ipc")
    visits = tmp_path / "visited"
    clamd = f'''[ "$1" != --ping ] || exit 0
exec >> {shlex.quote(str(visits))}
for a in "$@"; do
case $a in
--file-list=*) while IFS= read -r p; do printf 'file:%s\\n' "$p"; done < "${{a#--file-list=}}";;
-*) ;;
*) printf 'file:%s\\n' "$a";;
esac
done
'''
    find = f"""n=$#
for a in "$@"; do
    case $a in /dev/shm/*) a={shlex.quote(str(tmp_path))}$a;; esac
    set -- "$@" "$a"
done
shift "$n"
exec /usr/bin/find "$@"
"""
    tools = {"clamdscan": clamd, "find": find}
    old, new = _scan_both(tmp_path, [str(tree)], exclude=[], use_clamd=use_clamd, tools=tools)
    assert old == new
    assert visits.read_text().splitlines() == [f"file:{ipc}"] * 2
    for _, output in _watch_both(tmp_path, [str(tree)], skip=[], tools=tools):
        assert f"Scanned files: 0\n{MARK}0\n" in output
    assert visits.read_text().splitlines() == [f"file:{ipc}"] * 2


def _watch_both(tmp_path: Path, paths: list[str], *, skip: list[str], use_clamd: bool = False,
                tools: dict[str, str] | None = None, minutes: int = 10, limit_s: int = 300,
                mark: str = MARK, resume: str | None = None, prepare=None) -> list[tuple[int, str]]:
    av = _av()
    outs = []
    for name in ("alt", "neu"):
        base = tmp_path / name
        bin_dir = stubs(base, {"clamscan": CLAMSCAN, "awk": _memory_awk(2097152), **(tools or {})})
        path = f"{bin_dir}:/usr/bin:/bin"
        if prepare is not None:
            prepare(base)
        if name == "alt":
            command = av.build_watch_command(paths, minutes=minutes, max_filesize_mb=50, use_clamd=use_clamd, mark=mark,
                                             skip_folders=skip, resume=resume)
            command = av.guard_command(command, mark=mark, limit_s=limit_s, wait_s=None, root_dir=str(base / "lock"))
            command = f"HOME={shlex.quote(str(base))}; " + command
            outs.append(run_sh([SH, "-c", command], path))
        else:
            args = av.watch_helper_args(paths, minutes=minutes, max_filesize_mb=50, use_clamd=use_clamd, mark=mark,
                                        skip_folders=skip, limit_s=limit_s, resume=resume)
            helper = helper_copy(base, path=path, sdmark=base / "sd")
            outs.append(run_sh([SH, str(helper), *args], "/nicht-da"))
            assert list((base / "run").iterdir()) == [], "keine Hilfsdateien bleiben liegen"
    return outs


@needs_sh
@pytest.mark.parametrize("skip", [[], ["/x"]], ids=["ohne-ausnahmen", "mit-ausnahmen"])
def test_the_watch_behaves_like_the_old_command(tmp_path, skip):
    tree = _tree(tmp_path)
    if skip:
        skip = [str(tree / "a" / "aus") + "/", str(tree / "a" / "we[i]rd*"), "relativ"]
    paths = [str(tree / "a"), str(tree / "link"), str(tree / "fehlt")]
    old, new = _watch_both(tmp_path, paths, skip=skip)
    assert new == old
    out = old[1]
    assert f"list:{tree / 'a' / 'sub' / 'evil.sh'}" in out and f"list:{tree / 'link' / 'evil2.sh'}" in out
    assert f"file:{tree / 'a' / 'zeile'}\numbruch-evil.sh" in out and "Unusual file names: 1\n" in out
    assert ("ausgenommen" in out) == (not skip) and ("auch-aus" in out) == (not skip)
    assert out.endswith(f"{MARK}1\n")


@needs_sh
@pytest.mark.parametrize("odd_finding", [True, False])
@pytest.mark.parametrize("with_clamd", [True, False])
def test_watch_reports_a_finding_and_a_failure_in_separate_batches(tmp_path, odd_finding, with_clamd):
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "normal").touch()
    (watched / "odd\nname").touch()
    finding = 'printf "%s: Test.Signature FOUND\\n" "$file"; exit 1'
    error = 'echo "ERROR: Scan interrupted"; exit 2'
    normal = error if odd_finding else finding
    odd = finding if odd_finding else error
    tools = {"clamscan": f'''
for arg in "$@"; do
    case $arg in --file-list=*)
        read -r file < "${{arg#--file-list=}}"
        echo 'Scanned files: 1'
        echo 'Infected files: {int(not odd_finding)}'
        {normal};;
    esac
done
for file in "$@"; do :; done
{odd}
''', "clamdscan": '[ "$1" != --ping ] || exit 0; exit 2'}
    for _, output in _watch_both(tmp_path, [str(watched)], skip=[], tools=tools, use_clamd=with_clamd):
        result = _av().parse_scan_output(output, MARK, [str(watched)])
        assert output.endswith(f"{MARK}1\n")
        assert result.status == "infected" and result.infected == 1
        assert result.unreliable and result.section_incomplete and "Scan interrupted" in result.hint


@needs_sh
@pytest.mark.parametrize("with_clamd", [True, False])
def test_watch_reports_an_odd_name_scan_that_fails_without_a_message(tmp_path, with_clamd):
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "normal").touch()
    (watched / "odd\nname").touch()
    tools = {"clamscan": f'''
for arg in "$@"; do
    case $arg in --file-list=*)
        echo "WARNING: Can't open file {watched}/weg: No such file or directory"
        echo 'Scanned files: 1'
        echo 'Infected files: 0'
        exit 2;;
    esac
done
exit 2
''', "clamdscan": '[ "$1" != --ping ] || exit 0; exit 0'}
    for _, output in _watch_both(tmp_path, [str(watched)], skip=[], tools=tools, use_clamd=with_clamd):
        assert f"@@scan-odd-error-{HEX}=2\n" in output
        result = _av().parse_scan_output(output, MARK, [str(watched)])
        assert result.status == "error" and "Scan fehlgeschlagen" in result.error, output


@needs_sh
@pytest.mark.parametrize("clamd", [
    'case "$1" in --ping) exit 0;; esac; echo "/x/evil: Eicar FOUND"; exit 1\n',
    'case "$1" in --ping) exit 0;; esac; echo "ERROR: Verbindung weg"; exit 2\n',
    "exit 1\n",
], ids=["clamd-antwortet", "clamd-fehler", "clamd-aus"])
def test_the_watch_over_clamd_behaves_like_the_old_command(tmp_path, clamd):
    tree = _tree(tmp_path)
    old, new = _watch_both(tmp_path, [str(tree / "b")], skip=[], use_clamd=True, tools={"clamdscan": clamd})
    assert new == old
    assert ("Scanned files: 1\n" in old[1]) == ("FOUND" in clamd)


@needs_sh
@pytest.mark.parametrize("level", ["ERROR", "WARNING"])
@pytest.mark.parametrize("fallback_rc", [0, 2])
def test_watch_retries_daemon_read_errors_before_counting_files(tmp_path, level, fallback_rc):
    watched = tmp_path / "watched"
    watched.mkdir()
    unreadable = watched / "unreadable"
    unreadable.touch()
    tools = {
        "clamdscan": f'[ "$1" != --ping ] || exit 0\necho "{level}: Can\'t access file {unreadable}"\nexit 2\n',
        "clamscan": (
            'printf "Scanned files: 1\\nInfected files: 0\\n"'
            '\n' if fallback_rc == 0 else
            'printf "Scanned files: 0\\nInfected files: 0\\nTotal errors: 1\\n"\nexit 2\n'
        ),
    }

    for _, output in _watch_both(tmp_path, [str(watched)], skip=[], use_clamd=True, tools=tools):
        assert f"@@scan-retry-{HEX}\n" in output
        result = _av().parse_scan_output(output, MARK, [str(watched)])
        if fallback_rc == 0:
            assert result.status == "clean" and result.files_scanned == 1
        else:
            assert result.status == "error" and result.section_incomplete and result.files_scanned == 0


@needs_sh
def test_watch_retries_when_tee_cannot_write_the_complete_output(tmp_path):
    tree = tmp_path / "daten"
    tree.mkdir()
    (tree / "ordinary").touch()
    daemon = """[ "$1" != --ping ] || exit 0
echo "WARNING: Can't access file /scan/gone"
echo "ERROR: Connection lost"
exit 2
"""
    tee = """IFS= read -r line
printf '%s\n' "$line" > "$1"
printf '%s\n' "$line"
cat >/dev/null
exit 1
"""
    outputs = _watch_both(tmp_path, [str(tree)], skip=[], use_clamd=True,
                          tools={"clamdscan": daemon, "tee": tee})
    for _, output in outputs:
        assert f"@@scan-retry-{HEX}\n" in output
        assert f"list:{tree / 'ordinary'}\n" in output


@needs_sh
def test_watch_keeps_daemon_findings_at_the_time_limit(tmp_path):
    tree = tmp_path / "daten"
    tree.mkdir()
    finding = tree / "fund"
    finding.touch()
    clamd = ('case "$1" in --ping) exit 0;; esac\n'
             f'echo "{finding}: Eicar FOUND"\nsleep 20\n')
    outputs = _watch_both(tmp_path, [str(tree)], skip=[], use_clamd=True, limit_s=4, tools={"clamdscan": clamd})
    for _, output in outputs:
        assert output.endswith(f"@@scan-timeout-{HEX}\n")
        result = _av().parse_scan_output(output, MARK, roots=[str(tree)], limit_s=4)
        assert result.status == "infected" and result.aborted and result.unreliable
        assert result.findings == [(str(finding), "Eicar")]


@needs_sh
@pytest.mark.parametrize("use_clamd", [False, True])
@pytest.mark.parametrize("odd_name", [False, True])
def test_watch_clamscan_also_stops_when_memory_is_low(tmp_path, use_clamd, odd_name):
    tree = tmp_path / "daten"
    tree.mkdir()
    (tree / ("zeile\numbruch" if odd_name else "datei")).write_text("x")
    old, new = _watch_both(tmp_path, [str(tree)], skip=[], use_clamd=use_clamd, tools={
        "clamscan": "echo SECOND_DATABASE; exit 0\n", "clamdscan": "exit 1\n",
        "awk": 'case "$*" in */proc/meminfo) echo 524288;; *) exec /usr/bin/awk "$@";; esac\n',
    })
    assert new == old
    assert "SECOND_DATABASE" not in new[1] and "Arbeitsspeicher" in new[1]
    assert new[1].endswith(f"{MARK}2\n")


@needs_sh
@pytest.mark.parametrize("available", [524288, 1572864])
def test_watch_keeps_daemon_findings_when_it_falls_back(tmp_path, available):
    tree = tmp_path / "daten"
    tree.mkdir()
    finding = tree / "fund"
    finding.touch()
    old, new = _watch_both(tmp_path, [str(tree)], skip=[], use_clamd=True, tools={
        "clamdscan": ('case "$1" in --ping) exit 0;; esac\n'
                      f'echo "{finding}: Eicar FOUND"\necho "ERROR: Connection lost"\nexit 1\n'),
        "clamscan": 'echo "Scanned files: 1"; echo "Infected files: 0"; exit 0\n',
        "awk": _memory_awk(available),
    })
    assert new == old
    result = _av().parse_scan_output(new[1], MARK, roots=[str(tree)])
    assert result.status == "infected" and result.findings == [(str(finding), "Eicar")]
    assert result.unreliable
    if available < 1572864:
        assert result.aborted and result.hint.startswith(_av().SCAN_MEMORY_ERRORS[1])


@pytest.mark.needs_root
@needs_sh
@needs_root
def test_the_watch_never_waits_for_the_lock(tmp_path):
    flock = 'case "$1" in --version) echo "flock from util-linux";; *) echo "flock $*";; esac\n'
    tree = _tree(tmp_path)
    old, new = _watch_both(tmp_path, [str(tree / "b")], skip=[], tools={"flock": flock})
    assert new == old and "flock -n 9\n" in old[1]


@needs_sh
def test_the_watch_checks_at_most_2000_files_like_before(tmp_path):
    many = tmp_path / "viele"
    many.mkdir()
    for i in range(2003):
        (many / f"f{i:04d}").write_text("x")
    old, new = _watch_both(tmp_path, [str(many)], skip=[])
    assert new == old and "Skipped files: 3\n" in old[1] and old[1].count("list:") == 2000


@needs_sh
def test_watch_prioritizes_new_files_across_roots_after_reaching_the_limit(tmp_path):
    av = _av()
    backlog = tmp_path / "backlog"
    later_root = tmp_path / "later"
    backlog.mkdir()
    later_root.mkdir()
    for i in range(av.WATCH_MAX_FILES + 1):
        (backlog / f"f{i:04d}").touch()
    paths = [str(backlog), str(later_root)]
    for _, output in _watch_both(tmp_path / "first", paths, skip=[]):
        assert "Skipped files: 1\n" in output

    time.sleep(0.02)
    latest = later_root / "übertragen.txt"
    latest.touch()
    os.utime(latest, (1, 1))
    for _, output in _watch_both(tmp_path / "next", paths, skip=[], minutes=20):
        assert f"list:{latest}\n" in output
        assert "Skipped files: 2\n" in output and output.count("list:") == av.WATCH_MAX_FILES


def _clamd_dropping_the_first_file(record: Path) -> str:
    """clamd meldet die erste Datei der Liste als nicht erreichbar, nachdem sie gelöscht wurde (Pfad in `record`)."""
    return f"""
[ "$1" != --ping ] || exit 0
for arg do
    case $arg in --file-list=*) list=${{arg#--file-list=}};; esac
done
read -r first < "$list"
rm -f "$first"
printf '%s\\n' "$first" > '{record}'
echo "ERROR: Can't access file $first"
exit 2
"""


def _restore_dropped(record: Path):
    def prepare(base: Path) -> None:
        if record.exists():
            Path(record.read_text().strip()).touch()
    return prepare


@needs_sh
def test_a_watch_whose_only_file_vanished_counts_no_checked_file(tmp_path):
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "kurz.tmp").touch()
    record = tmp_path / "geloescht"
    old, new = _watch_both(tmp_path, [str(watched)], skip=[], use_clamd=True, prepare=_restore_dropped(record),
                           tools={"clamdscan": _clamd_dropping_the_first_file(record)})
    assert new == old
    assert "Scanned files: 0\n" in old[1], old[1]
    result = _av().parse_scan_output(old[1], MARK, [str(watched)])
    assert (result.status, result.files_scanned) == ("clean", 0), old[1]


@needs_sh
@pytest.mark.skipif(shutil.which("flock") is None, reason="braucht flock für den gespeicherten Stapel")
def test_a_capped_watch_over_clamd_keeps_its_batch_when_a_file_vanished(tmp_path):
    av = _av()
    watched = tmp_path / "watched"
    watched.mkdir()
    for i in range(av.WATCH_MAX_FILES + 1):
        (watched / f"f{i:04d}").touch()
    record = tmp_path / "geloescht"
    for _, output in _watch_both(tmp_path, [str(watched)], skip=[], use_clamd=True, prepare=_restore_dropped(record),
                                 tools={"clamdscan": _clamd_dropping_the_first_file(record)}):
        assert "Skipped files: 1\n" in output
        assert f"Scanned files: {av.WATCH_MAX_FILES - 1}\n" in output
        result = av.parse_scan_output(output, MARK, [str(watched)])
        assert result.watch_batch == HEX, output[-400:]
        assert "Ohne gespeicherten Fortschritt" not in result.error


@needs_sh
@pytest.mark.skipif(shutil.which("flock") is None, reason="braucht flock für den gespeicherten Stapel")
def test_watch_finishes_a_capped_batch_on_the_next_run(tmp_path):
    av = _av()
    first_root = tmp_path / "first-root"
    second_root = tmp_path / "second-root"
    first_root.mkdir()
    second_root.mkdir()
    oldest = first_root / "oldest.txt"
    oldest.touch()
    time.sleep(0.02)
    for i in range(av.WATCH_MAX_FILES):
        (second_root / f"copy-{i:04d}").touch()
    paths = [str(first_root), str(second_root)]
    tools = {"clamscan": r"""
        for arg do
            case $arg in --file-list=*) list=${arg#--file-list=};; esac
        done
        [ -r "$list" ] || exit 2
        n=0
        while IFS= read -r path; do
            printf 'list:%s\n' "$path"
            n=$((n+1))
        done < "$list"
        printf 'Scanned files: %s\nInfected files: 0\n' "$n"
    """}

    for _, output in _watch_both(tmp_path, paths, skip=[], tools=tools):
        assert f"list:{oldest}\n" not in output
        assert "Skipped files: 1\n" in output
        result = av.parse_scan_output(output, MARK, paths)
        assert result.watch_batch == HEX
        assert "Ohne gespeicherten Fortschritt" not in result.error

    retry_mark = "@@scan-rc-1234567890abcdef="
    for _, output in _watch_both(tmp_path, paths, skip=[], tools=tools, mark=retry_mark):
        assert f"list:{oldest}\n" not in output
        assert "Skipped files: 1\n" in output

    changed = second_root / "copy-0000"
    changed.write_text("changed")
    for _, output in _watch_both(
        tmp_path, paths, skip=[], tools=tools, minutes=20,
        mark="@@scan-rc-2345678901abcdef=", resume="1234567890abcdef",
    ):
        assert f"list:{oldest}\n" in output
        assert f"list:{changed}\n" in output
        assert output.count("list:") == 2
        assert "Skipped files:" not in output

    # Nach einer Wiederherstellung kann Deck keine oder nur eine ältere Bestätigung haben.
    previously_checked = second_root / "copy-0001"
    for mark, saved_batch in (("@@scan-rc-3456789012abcdef=", None), ("@@scan-rc-4567890123abcdef=", HEX)):
        for _, output in _watch_both(
            tmp_path, paths, skip=[], tools=tools, mark=mark, resume=saved_batch,
        ):
            assert f"list:{previously_checked}\n" in output
            assert "Skipped files: 1\n" in output


@needs_sh
def test_watch_reports_a_direct_clamscan_read_failure(tmp_path):
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "reachable").touch()
    (watched / "unreadable").touch()
    tools = {
        "clamscan": 'printf "Scanned files: 1\\nInfected files: 0\\nTotal errors: 1\\n"; exit 2\n',
    }
    for _, output in _watch_both(tmp_path, [str(watched)], skip=[], tools=tools):
        result = _av().parse_scan_output(output, MARK, [str(watched)])
        assert result.status == "error"
        assert result.section_incomplete and result.files_scanned == 1
        assert "konnte es 1 Datei(en) oder Ordner nicht lesen" in result.error


@needs_sh
@pytest.mark.parametrize("with_file", [False, True])
def test_watch_reports_a_failed_directory_walk(tmp_path, with_file):
    watched = tmp_path / "watched"
    watched.mkdir()
    reachable = watched / "reachable"
    if with_file:
        reachable.touch()
    tools = {"find": '/usr/bin/find "$@"\nexit 1\n'}
    for _, output in _watch_both(tmp_path, [str(watched)], skip=[], tools=tools):
        result = _av().parse_scan_output(output, MARK, [str(watched)])
        assert result.status == "error"
        assert "Dateiliste" in result.error
        assert (f"list:{reachable}\n" in output) == with_file


@needs_sh
def test_quick_scan_without_daemon_reports_a_read_failure(tmp_path):
    root = tmp_path / "watched"
    root.mkdir()
    tools = {
        "clamscan": 'printf "Scanned files: 1\\nInfected files: 0\\nTotal errors: 1\\n"; exit 2\n',
    }
    for _, output in _scan_both(tmp_path, [str(root)], exclude=[], use_clamd=True, tools=tools):
        result = _av().parse_scan_output(output, MARK, [str(root)])
        assert result.status == "error"
        assert result.section_incomplete and result.files_scanned == 1
        assert "konnte es 1 Datei(en) oder Ordner nicht lesen" in result.error


@needs_sh
def test_old_files_are_not_checked_by_the_watch(tmp_path):
    tree = _tree(tmp_path)
    for f in (tree / "b").iterdir():
        os.utime(f, (1, 1))
    old, new = _watch_both(tmp_path, [str(tree / "b")], skip=[], minutes=1)
    # Die Änderungszeit des Eintrags (ctime) ist frisch: Der Wächter prüft sie trotzdem, wie bisher.
    assert new == old


@pytest.mark.parametrize(
    "args",
    [
        ["scan"], ["scan", MARK, "600", "30", "50", "--"], ["scan", MARK, "600", "30", "50", "^/a", "/b"],
        ["scan", "@@scan-rc-0123=", "600", "30", "50", "--", "/b"], ["scan", MARK, "0", "30", "50", "--", "/b"],
        ["scan", MARK, "600", "x", "50", "--", "/b"], ["scan", MARK, "600", "30", "1234567", "--", "/b"],
        ["scan", MARK, "600", "30", "050", "--", "/b"], ["scan", MARK, "600", "30", "50", "/proc", "--", "/b"],
        ["scan", MARK, "600", "30", "50", "^", "--", "/b"], ["scan", MARK, "600", "30", "50", "--", "relativ"],
        ["scan", MARK, "600", "30", "50", "--", "-r"],
        ["watch", MARK, "300", "10", "50", "2", "--", "/b"], ["watch", MARK, "300", "10", "50", "0", "^/x", "--", "/b"],
        ["watch", MARK, "300", "10", "50", "0", "/", "--", "/b"], ["watch", MARK, "300", "10", "50", "0", "--", "b"],
        ["watch", MARK, "300", "-1", "50", "0", "--", "/b"],
        ["scan-run", "x", MARK, "50", "--", "/b"], ["scan-run", "w0", MARK, "50", "--", "/b"],
        ["watch-run", "n", MARK, "10", "50", "1", "--", "-x"],
        ["clamd-batch"], ["clamd-batch", "relativ"], ["clamd-batch", "--config-file=/tmp/fremd"],
        ["odd-scan"], ["odd-scan", "/etc/passwd", "/etc/shadow", "/tmp/x"],
    ],
)
@needs_sh
def test_strange_arguments_are_refused(tmp_path, args):
    helper = helper_copy(tmp_path, path="/nicht-da", sdmark=tmp_path / "sd")
    done = subprocess.run([SH, str(helper), *args], capture_output=True, text=True, timeout=30, check=False)
    assert (done.returncode, done.stdout) == (64, ""), (args, done.stderr)
    assert not (tmp_path / "lock").exists()


@needs_sh
def test_odd_scan_writes_only_into_its_own_files(tmp_path):
    """`odd-scan` hängt an zwei Dateien an: nur an eigene, echte Dateien von mktemp im Ordner für Hilfsdateien."""
    bin_dir = stubs(tmp_path, {"clamscan": CLAMSCAN, "awk": _memory_awk(2097152)})
    helper = helper_copy(tmp_path, path=f"{bin_dir}:/usr/bin:/bin", sdmark=tmp_path / "sd")
    run = tmp_path / "run"
    out, rc = (run / "tmp.AAAAAAAAAA"), (run / "tmp.BBBBBBBBBB")
    out.write_text("")
    rc.write_text("")
    (run / "tmp.CCCCCCCCCC").symlink_to(tmp_path / "ziel")
    (tmp_path / "ziel").write_text("")
    for args in ([str(run / "tmp.CCCCCCCCCC"), str(rc)], [str(out), str(tmp_path / "ziel")], [str(out), str(run / "tmp.kurz")],
                 [str(out), str(rc), "relativ"]):
        done = subprocess.run([SH, str(helper), "odd-scan", *args, "/b/evil"][: 5 if len(args) == 2 else 4], capture_output=True,
                              text=True, timeout=30, check=False)
        assert done.returncode == 64, args
    assert out.read_text() == rc.read_text() == (tmp_path / "ziel").read_text() == ""
    env = {"PATH": "/usr/bin:/bin", "ODD_SCAN_OUT": str(out), "ODD_SCAN_RC": str(rc)}
    done = subprocess.run([SH, str(helper), "odd-scan", str(out), str(rc), "/b/evil", "/b/gut"], capture_output=True, text=True,
                          timeout=30, check=False, env=env)
    assert done.returncode == 0 and rc.read_text() == "1 2\n" and "file:/b/evil\n" in out.read_text()


@needs_sh
def test_odd_scan_refuses_files_of_another_run(tmp_path):
    bin_dir = stubs(tmp_path, {"clamscan": CLAMSCAN})
    helper = helper_copy(tmp_path, path=f"{bin_dir}:/usr/bin:/bin", sdmark=tmp_path / "sd")
    run = tmp_path / "run"
    own_out, own_rc = run / "tmp.AAAAAAAAAA", run / "tmp.BBBBBBBBBB"
    other_out, other_rc = run / "tmp.CCCCCCCCCC", run / "tmp.DDDDDDDDDD"
    for f in (own_out, own_rc, other_out, other_rc):
        f.write_text("")
    for env in ({}, {"ODD_SCAN_OUT": str(own_out), "ODD_SCAN_RC": str(own_rc)}):
        done = subprocess.run([SH, str(helper), "odd-scan", str(other_out), str(other_rc), "/b/evil"], capture_output=True,
                              text=True, timeout=30, check=False, env={"PATH": "/usr/bin:/bin", **env})
        assert done.returncode == 64, env
    assert other_out.read_text() == other_rc.read_text() == ""


@needs_sh
def test_the_watch_aborts_on_a_result_line_that_is_not_numbers(tmp_path):
    find = 'echo "0 1 x" >>"$ODD_SCAN_RC"\n'
    base = tmp_path / "w"
    bin_dir = stubs(base, {"clamscan": CLAMSCAN, "find": find})
    helper = helper_copy(base, path=f"{bin_dir}:/usr/bin:/bin", sdmark=base / "sd")
    tree = _tree(tmp_path)
    args = _av().watch_helper_args([str(tree / "b")], minutes=10, max_filesize_mb=50, use_clamd=False, mark=MARK,
                                   skip_folders=[], limit_s=300)
    _, out = run_sh([SH, str(helper), *args], "/nicht-da")
    assert "Unusual file names" not in out and MARK + "0" not in out and MARK + "1" not in out
    assert list((base / "run").iterdir()) == []


def test_the_dashboard_passes_the_same_settings():
    av = _av()
    args = av.scan_helper_args(["/srv", "/home"], max_filesize_mb=70, exclude=["/srv/a+b", "relativ"], mark=MARK,
                               limit_s=3600, wait_s=360)
    regexes = [av.scan_exclude_regex(p) for p in ["/proc", "/sys", "/dev", "/run", av.QUARANTINE_DIR, "/srv/a+b"]]
    assert args == ["scan", MARK, "3600", "360", "70", *regexes, "--", "/srv", "/home"]
    args = av.watch_helper_args(["/tmp"], minutes=12, max_filesize_mb=70, use_clamd=True, mark=MARK,
                                skip_folders=["/srv/x*/", "relativ", "/"], limit_s=300)
    assert args == ["watch", MARK, "300", "12", "70", "1", "/srv/x\\*", "--", "/tmp"]
    for bad in ({"paths": []}, {"paths": ["relativ"]}, {"paths": ["/a\x00b"]}, {"mark": "@@scan-rc-x="}, {"limit_s": 0},
                {"limit_s": 1_000_000}):
        kwargs = {"paths": ["/tmp"], "mark": MARK, "limit_s": 300, **bad}
        paths = kwargs.pop("paths")
        assert av.scan_helper_args(paths, max_filesize_mb=50, exclude=[], wait_s=30, **kwargs) is None, bad
        assert av.watch_helper_args(paths, minutes=10, max_filesize_mb=50, use_clamd=False, skip_folders=[], **kwargs) is None
    assert av.watch_helper_args(["/tmp"], minutes=0, max_filesize_mb=50, use_clamd=False, mark=MARK, skip_folders=[],
                                limit_s=300) is None


def test_the_script_uses_the_places_and_limits_of_the_module():
    av = _av()
    manifest = tomllib.loads((EXT_DIR / "extension.toml").read_text(encoding="utf-8"))["extension"]
    assert av.HELPER_SCAN_VERSION <= manifest["root_helper"]["version"]
    assert av.HELPER_QUICK_SCAN_VERSION <= manifest["root_helper"]["version"]
    text = SCRIPT.read_text(encoding="ascii")
    assert f"LOCKDIR={av.LOCK_DIR_ROOT}\n" in text and f"N={av.LOCK_FILE}\n" in text
    assert f'T="timeout -k {av.KILL_AFTER_S} $limit"' in text
    assert f"limit=$((limit_s-{av.TIMEOUT_MARGIN_S}))" in text
    assert f"-gt {2 * av.TIMEOUT_MARGIN_S} ]" in text
    assert f"++count <= {av.WATCH_MAX_FILES} " in text and f"printf '%0{av._LONG_PATH_BYTES}d' 0" in text
    assert av.WATCH_EXCLUDED == ["/dev/shm/qb-*"] and "-not -path '/dev/shm/qb-*'" in text
    assert f'echo "{av._ODD_NAME_LABEL}: $T"' in text
    assert f'echo "{av._SKIPPED_LABEL}: $S"' in text
