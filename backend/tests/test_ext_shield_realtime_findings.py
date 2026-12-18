"""Viren-Wächter in Echtzeit: Funde aus dem Protokoll von clamonacc abholen, über clamd gegenprüfen und wie beim
Minuten-Wächter behandeln (Hilfsskript `shield-root` ab Version 12).

Gleichlauf: Der Befehl des Moduls und das Skript laufen gegen dasselbe Protokoll und dieselbe Attrappe von clamdscan;
Ausgabe und Rückgabewert müssen gleich sein."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import sys
from base64 import b64encode
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import asyncssh
import pytest
from exec_gate_helpers import ReadingExec
from shield_helper_kit import EXT_DIR, SH, helper_copy, stubs

needs_sh = pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None, reason="braucht eine echte POSIX-Shell")

EICAR = "Win.Test.EICAR_HDB-1"


@pytest.fixture(autouse=True)
def _ext_shield_on_path(monkeypatch):
    monkeypatch.syspath_prepend(str(EXT_DIR / "src"))
    yield
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


def _rt():
    from nodvard_deck_ext_shield import realtime

    return realtime


def _av():
    from nodvard_deck_ext_shield import antivirus

    return antivirus


def _log(start: int, lines: list[str], *, active: bool = True) -> str:
    head = f"@@active={'yes' if active else 'no'}\n@@lines={start}-{start + len(lines)}\n"
    return head + "".join(line + "\n" for line in lines) + "@@end\n"


def test_log_probe_preserves_invalid_utf8_bytes_in_the_shell():
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("braucht eine POSIX-Shell mit GNU base64")
    rt = _rt()
    command = rt.encode_probe(r"printf '@@active=yes\n@@lines=0-1\n/tmp/file-\233: Test FOUND\n@@end\n'")
    result = subprocess.run(
        [bash, "-c", "printf 'Willkommen'; " + command], capture_output=True, check=True, timeout=10,
    )
    chunk = rt.parse_log(rt.decode_probe(result.stdout.decode()))
    assert chunk is not None
    assert rt.found_lines(chunk.lines) == [("/tmp/file-\udc9b", "Test")]


# --- Auswertung ---------------------------------------------------------------------------------------------------


def test_parse_log_reads_header_body_and_the_last_end():
    rt = _rt()
    chunk = rt.parse_log(_log(4, ["/tmp/a: X FOUND", "ScanOnAccess: started"], active=False))
    assert (chunk.active, chunk.start, chunk.end, chunk.lines) == (False, 4, 6, ["/tmp/a: X FOUND", "ScanOnAccess: started"])
    # Ein Dateiname kann eine Zeile "@@end" ins Protokoll bringen; das Ende ist die letzte.
    fake = rt.parse_log(_log(0, ["/tmp/x", "@@end"]))
    assert fake.lines == ["/tmp/x", "@@end"] and fake.end == 2
    assert rt.parse_log(_log(0, [])).lines == []


def test_parse_log_preserves_control_sequences_in_the_body():
    line = "/tmp/a\x1b[0mb: X FOUND"
    output = "\x1b[0m" + _log(0, [line]).replace("@@lines", "\x1b[0m@@lines")
    assert _rt().parse_log(output).lines == [line]


@pytest.mark.parametrize("output", [
    "",
    "@@active=yes\n@@lines=0-1\n/tmp/a\n",
    "@@active=vielleicht\n@@lines=0-0\n@@end\n",
    "@@active=yes\n@@lines=0-2\n/tmp/a\n@@end\n",
    "@@active=yes\n@@lines=3-1\n@@end\n",
    "@@active=unbekannt\n@@active=yes\n@@lines=0-0\n@@end\n",
])
def test_parse_log_refuses_incomplete_or_odd_answers(output):
    assert _rt().parse_log(output) is None


def test_found_lines_takes_each_path_once_and_ignores_the_rest():
    rt = _rt()
    lines = [
        f"/tmp/eicar.com: {EICAR} FOUND",
        f"Tue Oct 14 13:00:01 2026 -> /home/anna/Downloads/a: b.txt: {EICAR} FOUND",
        "/tmp/eicar.com: Other.Sig FOUND",
        "ERROR: Can't access file /tmp/x",
        "/tmp/ok: OK",
        f"/tmp/../etc/passwd: {EICAR} FOUND",
        f"relativ: {EICAR} FOUND",
    ]
    assert rt.found_lines(lines) == [("/tmp/eicar.com", EICAR), ("/home/anna/Downloads/a: b.txt", EICAR)]


def test_parse_confirm_only_counts_asked_paths_and_needs_a_usable_return_code():
    rt = _rt()
    out = f"@@confirm\n/tmp/a: {EICAR} FOUND\n/tmp/b: OK\n/etc/shadow: {EICAR} FOUND\n@@rc=1\n"
    assert rt.parse_confirm(out, ["/tmp/a", "/tmp/b"]) == {"/tmp/a": EICAR}
    assert rt.parse_confirm("@@confirm\n/tmp/b: OK\n@@rc=0\n", ["/tmp/b"]) == {}
    assert rt.parse_confirm("@@confirm\nERROR: Could not connect to clamd\n@@rc=2\n", ["/tmp/a"]) is None
    assert rt.parse_confirm(f"@@confirm\n/tmp/a: {EICAR} FOUND\n", ["/tmp/a"]) is None
    assert rt.parse_confirm(out.removeprefix("@@confirm\n"), ["/tmp/a", "/tmp/b"]) is None


def test_confirmation_keeps_control_sequences_inside_paths():
    rt = _rt()
    path = "/tmp/a\x1b[0mb"
    output = f"@@confirm\n{path}: {EICAR} FOUND\n@@rc=1\n"
    assert rt.parse_confirm(output, [path]) == {path: EICAR}
    assert rt.parse_confirm(output, ["/tmp/ab"]) is None


@pytest.mark.parametrize("second_line", ["", f"Unbekanntes Format: {EICAR} FOUND\n"], ids=["missing", "unreadable"])
def test_confirmation_does_not_drop_unreadable_findings_from_a_batch(second_line):
    output = f"@@confirm\n/tmp/a: {EICAR} FOUND\n{second_line}@@rc=1\n"
    assert _rt().parse_confirm(output, ["/tmp/a", "/tmp/b"]) is None


def test_confirmation_rejects_an_unreadable_finding_after_the_start_marker():
    output = f"@@confirm\nUnknown: {EICAR} FOUND\n/tmp/a: {EICAR} FOUND\n@@rc=1\n"
    assert _rt().parse_confirm(output, ["/tmp/a"]) is None


def test_commands_refuse_bad_input():
    rt = _rt()
    for line in (-1, True, "3", rt.MAX_LINE + 1):
        with pytest.raises(ValueError):
            rt.log_command(line)
    for paths in ([], [f"/tmp/{i}" for i in range(51)], ["tmp/a"], ["/tmp/a\nb"]):
        with pytest.raises(ValueError):
            rt.confirm_command(paths)


def test_outside_watch():
    rt = _rt()
    assert not rt.outside_watch("/home/a/b", ["/home/"], [])
    assert rt.outside_watch("/homeoffice/b", ["/home"], [])
    assert rt.outside_watch("/home/cache/x", ["/home"], ["/home/cache"])
    assert not rt.outside_watch("/srv/x", ["/"], [])


# --- Echter Lauf: Befehl des Moduls und Hilfsskript ---------------------------------------------------------------

SYSTEMCTL = "[ -e {flag} ]\n"
CLAMDSCAN = """
rc=0
for f in "$@"; do
    case $f in
        --*) continue ;;
    esac
    if [ -e {down} ]; then echo "ERROR: Could not connect to clamd on LocalSocket"; exit 2; fi
    if grep -q EICAR "$f" 2>/dev/null; then echo "$f: Win.Test.EICAR_HDB-1 FOUND"; rc=1; else echo "$f: OK"; fi
done
exit $rc
"""


def _side(base: Path, *, active: bool = True, clamd_down: bool = False):
    flag, down = base / "active", base / "down"
    base.mkdir(parents=True)
    if active:
        flag.touch()
    if clamd_down:
        down.touch()
    bin_dir = stubs(base, {"systemctl": SYSTEMCTL.format(flag=flag), "clamdscan": CLAMDSCAN.format(down=down)})
    sdmark = base / "sd"
    sdmark.mkdir()
    path = f"{bin_dir}:/usr/bin:/bin"
    return SimpleNamespace(base=base, path=path, log=base / "onaccess.log",
                           helper=helper_copy(base, path=path, sdmark=sdmark))


def _run(side, command: str | None, args: list[str] | None) -> tuple[int, str]:
    if command is not None:
        done = subprocess.run([SH, "-c", command], capture_output=True, text=True, timeout=60, check=False,
                              env={"PATH": side.path, "LC_ALL": "C"})
        return done.returncode, done.stdout
    done = subprocess.run([SH, str(side.helper), *args], capture_output=True, text=True, timeout=60, check=False,
                          env={"LC_ALL": "C"})
    return done.returncode, _av().helper_text(done.stdout)


def _log_both(tmp_path, content: str | None, line: int, **kwargs) -> str:
    rt = _rt()
    module, helper = _side(tmp_path / "modul", **kwargs), _side(tmp_path / "skript", **kwargs)
    for side in (module, helper):
        if content is not None:
            side.log.write_text(content)
    got_m = _run(module, rt.log_command(line, log_path=str(module.log), batch=3), None)
    got_h = _run(helper, None, ["realtime-log", str(line)])
    assert got_h == got_m
    assert got_m[0] == 0
    return got_m[1]


LOG = "".join(f"zeile {i}\n" for i in range(1, 6))


@needs_sh
@pytest.mark.parametrize(("content", "line", "start", "lines"), [
    (None, 0, 0, []),
    (LOG, 0, 0, ["zeile 1", "zeile 2", "zeile 3"]),
    (LOG, 3, 3, ["zeile 4", "zeile 5"]),
    (LOG, 5, 5, []),
    # Weniger Zeilen als gemerkt: neues Protokoll, also von vorn.
    (LOG, 9, 0, ["zeile 1", "zeile 2", "zeile 3"]),
    # Die Zeile, die clamonacc gerade schreibt (ohne Zeilenende), kommt erst beim nächsten Mal.
    ("a\nb\nhalb", 0, 0, ["a", "b"]),
    ("/tmp/x\n@@end\n/tmp/y\n", 0, 0, ["/tmp/x", "@@end", "/tmp/y"]),
])
def test_reading_the_log_is_the_same_in_module_and_helper(tmp_path, content, line, start, lines):
    out = _log_both(tmp_path, content, line)
    chunk = _rt().parse_log(out)
    assert (chunk.active, chunk.start, chunk.lines) == (True, start, lines), out


@needs_sh
def test_the_log_says_when_clamonacc_is_not_running(tmp_path):
    chunk = _rt().parse_log(_log_both(tmp_path, LOG, 5, active=False))
    assert (chunk.active, chunk.lines) == (False, [])


def _confirm_both(tmp_path, paths: list[str], **kwargs) -> tuple[int, str]:
    rt = _rt()
    module, helper = _side(tmp_path / "modul", **kwargs), _side(tmp_path / "skript", **kwargs)
    got_m = _run(module, rt.confirm_command(paths), None)
    got_h = _run(helper, None, ["realtime-confirm", *paths])
    assert got_h == got_m
    return got_m


@needs_sh
def test_the_confirmation_is_the_same_in_module_and_helper(tmp_path):
    files = tmp_path / "dateien"
    files.mkdir()
    (files / "eicar.com").write_text("X5O!P%@AP EICAR\n")
    (files / "sauber .txt").write_text("hallo\n")
    paths = [str(files / "eicar.com"), str(files / "sauber .txt")]
    rc, out = _confirm_both(tmp_path, paths)
    assert rc == 0 and _rt().parse_confirm("@@confirm\n" + out, paths) == {paths[0]: EICAR}

    rc, out = _confirm_both(tmp_path / "zwei", paths, clamd_down=True)
    assert rc == 0 and _rt().parse_confirm("@@confirm\n" + out, paths) is None


@needs_sh
def test_the_confirmation_probe_marks_the_start_after_the_shell_banner(tmp_path):
    side = _side(tmp_path / "seite")
    path = side.base / "eicar.com"
    path.write_text("X5O!P%@AP EICAR\n")
    command = _rt().confirm_probe([str(path)])
    rc, out = _run(side, "id() { echo 0; }\nprintf 'NO THREATS FOUND'\n" + command, None)
    assert rc == 0 and out.startswith("NO THREATS FOUND\n@@confirm\n")
    assert _rt().parse_confirm(out, [str(path)]) == {str(path): EICAR}


@needs_sh
def test_original_path_check_only_reports_absence(tmp_path):
    side = _side(tmp_path / "seite")
    (side.base / "vorhanden").touch()
    assert _run(side, None, ["original-path-state", str(side.base / "vorhanden")]) == (0, "")
    assert _run(side, None, ["original-path-state", str(side.base / "fehlt hier")]) == (0, "@@path=absent\n")
    assert _run(side, None, ["original-path-state", str(side.base / "vorhanden" / "datei")]) == (1, "")


@needs_sh
def test_original_path_check_sets_locale_only_for_stat(tmp_path):
    side = _side(tmp_path / "seite")
    stubs(side.base, {"stat": """
if [ "$LC_ALL" = C ]; then
    echo "stat: cannot statx '$2': No such file or directory" >&2
else
    echo "stat: '$2': Datei oder Verzeichnis nicht gefunden" >&2
fi
exit 1
"""})
    text = side.helper.read_text(encoding="ascii")
    text, count = re.subn(r'original-path-state\)\s*original_path_state "\$@"\s*;;',
                          lambda _: 'original-path-state) LC_ALL=POSIX; original_path_state "$@"; printf "%s\\n" "$LC_ALL" ;;',
                          text)
    assert count == 1
    side.helper.write_text(text, encoding="ascii")
    assert _run(side, None, ["original-path-state", str(side.base / "fehlt")]) == (0, "@@path=absent\nPOSIX\n")


@needs_sh
@pytest.mark.parametrize("args", [
    ["realtime-log"],
    ["realtime-log", "01"],
    ["realtime-log", "-1"],
    ["realtime-log", "x"],
    ["realtime-log", "1234567890123"],
    ["realtime-log", "1", "2"],
    ["realtime-confirm"],
    ["realtime-confirm", "tmp/a"],
    ["realtime-confirm", "/tmp/a\nb"],
    ["realtime-confirm", "/tmp/../etc/shadow"],
    ["realtime-confirm", *[f"/tmp/{i}" for i in range(51)]],
    ["original-path-state"],
    ["original-path-state", "tmp/a"],
    ["original-path-state", "/tmp/../x"],
])
def test_the_helper_refuses_bad_arguments(tmp_path, args):
    side = _side(tmp_path / "seite")
    done = subprocess.run([SH, str(side.helper), *args], capture_output=True, text=True, timeout=60, check=False,
                          env={"LC_ALL": "C"})
    assert done.returncode == 64 and done.stderr.startswith("shield-root: "), (done.returncode, done.stderr)


# --- Wächter-Lauf im Defender -------------------------------------------------------------------------------------


class _Ctx:
    """Attrappe: Antworten je Teil des Befehls (`realtime-log`, `realtime-confirm`, Quarantäne), alles mitgeschrieben."""

    def __init__(self, sessionmaker) -> None:
        from nodvard_sdk import Host

        self._sm = sessionmaker
        self.host = Host(id="h1", name="pi", display_name="Raspberry Pi", address="10.0.0.2")
        self.answers: dict[str, str | bytes] = {}
        self.commands: list[str] = []
        self.notes: list = []
        self.audits: list = []
        self.settings_value = {"auto_quarantine": True, "watch_paths": ["/tmp", "/home"]}
        self.settings = SimpleNamespace(get=self._settings)
        self.hosts = SimpleNamespace(list=self._list, get=self._get)
        self.exec = ReadingExec(ext_id="shield", run=self._run)
        self.db = SimpleNamespace(session=self._session)
        self.audit = SimpleNamespace(log=self._audit)
        self.notify = SimpleNamespace(send=self._notify)
        self.ws = SimpleNamespace(broadcast=self._noop)

    async def _settings(self):
        return self.settings_value

    async def _list(self, tag=None):
        return [self.host]

    async def _get(self, host_id):
        return self.host if host_id == "h1" else None

    async def _run(self, host, command, timeout_s=60, *, before_send=None, terminal_controls=False):
        from nodvard_deck.core.ssh import _decode_command_output

        if before_send is not None:
            await before_send()
        self.commands.append(command)
        for key, out in self.answers.items():
            if key in command:
                if key in ("realtime-log", "realtime-confirm"):
                    raw = out.encode("utf-8") if isinstance(out, str) else out
                    out = b"\n@@realtime=" + b64encode(raw) + b"\n"
                stdout = _decode_command_output(out, terminal_controls=terminal_controls)
                return SimpleNamespace(exit_code=0, stdout=stdout, stderr="", duration_ms=5)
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

    async def _noop(self, *a, **k):
        return None


@pytest.fixture
async def shield():
    from nodvard_deck_ext_shield.defender import Defender
    from nodvard_deck_ext_shield.models import Base
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ctx = _Ctx(async_sessionmaker(engine, expire_on_commit=False))
    yield SimpleNamespace(ctx=ctx, defender=Defender(ctx))
    await engine.dispose()


async def _realtime(shield, enabled: bool = True, line: int | None = None) -> None:
    from nodvard_deck_ext_shield.patching import save_baseline

    await save_baseline(shield.ctx, "h1", _rt().STATE_KIND, {"enabled": enabled})
    if line is not None:
        await save_baseline(shield.ctx, "h1", _rt().POSITION_KIND, {"line": line})


async def _watch(shield) -> dict:
    await shield.defender.start_scans([shield.ctx.host], "watch", paths=None, trigger="schedule")
    for _ in range(200):
        await asyncio.sleep(0.01)
        if not shield.defender.is_running("h1", "watch"):
            break
    return (await shield.defender.list_scans(include_watch=True, show_output=True))[0]


async def _position(shield) -> int | None:
    from nodvard_deck_ext_shield.patching import load_baseline

    return ((await load_baseline(shield.ctx, "h1", _rt().POSITION_KIND)) or {}).get("line")


def _minute_runs(ctx) -> int:
    return sum("realtime" not in c and ("--file-list" in c or " watch " in c) for c in ctx.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shell_prefix", ["", "\x1b[0m", "Willkommen\n\x1b[0m", "NO THREATS FOUND\n\x1b[0m"],
    ids=["plain", "ansi", "banner", "banner-found"],
)
async def test_a_confirmed_finding_is_quarantined_and_reported_like_the_watch_does(shield, shell_prefix):
    await _realtime(shield)
    ctx = shield.ctx
    output = _log(0, ["ScanOnAccess: started", f"/tmp/eicar.com: {EICAR} FOUND"])
    reset = "\x1b[0m" if shell_prefix else ""
    ctx.answers = {
        "realtime-log": shell_prefix + output.replace("@@end", f"{reset}@@end"),
        "realtime-confirm": f"{shell_prefix}\n@@confirm\n/tmp/eicar.com: {EICAR} FOUND\n{reset}@@rc=1\n",
        "confirm_finding": "@@mode=644\n",
    }
    scan = await _watch(shield)
    assert (scan["kind"], scan["status"], scan["infected"]) == ("watch", "infected", 1)
    findings = await shield.defender.list_findings()
    assert [(f["path"], f["signature"], f["status"]) for f in findings] == [("/tmp/eicar.com", EICAR, "quarantined")]
    assert ctx.notes and "1 in Quarantäne" in ctx.notes[0].body
    assert sum("confirm_finding" in c for c in ctx.commands) == 1
    assert await _position(shield) == 2
    assert _minute_runs(ctx) == 0
    av, rt = _av(), _rt()
    version = av.HELPER_REALTIME_LOG_VERSION
    assert ctx.commands[0] == rt.encode_probe(av.via_helper(["realtime-log", "0"], rt.log_command(0), version=version))
    assert ctx.commands[1] == rt.encode_probe(rt.confirm_probe(["/tmp/eicar.com"]))


@pytest.mark.asyncio
async def test_the_watch_reads_a_log_header_after_a_raw_csi_byte(shield):
    await _realtime(shield)
    shield.ctx.answers = {"realtime-log": b"\x9b0m" + _log(0, ["ScanOnAccess: started"]).encode("utf-8")}

    scan = await _watch(shield)

    assert scan["status"] == "clean"
    assert await _position(shield) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "shown"),
    [(b"\x9b", "\ufffd"), (b"\r", "\r")],
    ids=["invalid-utf8", "carriage-return"],
)
async def test_an_unusable_path_keeps_the_finding_and_advances_the_log(shield, raw, shown):
    from nodvard_deck_ext_shield.defender import REALTIME_UNCHECKED

    await _realtime(shield)
    ctx = shield.ctx
    ctx.answers = {
        "realtime-log": _log(0, [f"/tmp/file-X: {EICAR} FOUND"]).encode().replace(b"file-X", b"file-" + raw),
        "realtime-confirm": "\n@@confirm\n/tmp/file-\x9b: OK\n@@rc=0\n",
    }

    scan = await _watch(shield)

    assert (scan["status"], scan["error"]) == ("infected", REALTIME_UNCHECKED)
    (finding,) = await shield.defender.list_findings()
    assert (finding["path"], finding["status"], finding["note"]) == (
        "/tmp/file-" + shown, "detected", REALTIME_UNCHECKED,
    )
    assert not any("realtime-confirm" in cmd or "confirm_finding" in cmd for cmd in ctx.commands)
    assert await _position(shield) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_first", [True, False])
async def test_an_unusable_path_does_not_block_quarantine_of_a_confirmed_finding(shield, monkeypatch, invalid_first):
    from nodvard_deck_ext_shield.defender import REALTIME_UNCHECKED

    await _realtime(shield)
    rt = _rt()
    monkeypatch.setattr(rt, "CONFIRM_BATCH", 1)
    path = "/tmp/eicar.com"
    lines = [f"{path}: Other FOUND", f"/tmp/file-X: {EICAR} FOUND"]
    if invalid_first:
        lines.reverse()
    ctx = shield.ctx
    ctx.answers = {
        "realtime-log": _log(0, lines).encode().replace(b"file-X", b"file-\xff"),
        "realtime-confirm": f"\n@@confirm\n{path}: {EICAR} FOUND\n@@rc=1\n",
        "confirm_finding": "@@mode=644\n",
    }

    scan = await _watch(shield)

    assert (scan["status"], scan["infected"], scan["error"]) == ("infected", 2, REALTIME_UNCHECKED)
    findings = {f["path"]: (f["signature"], f["status"], f["note"]) for f in await shield.defender.list_findings()}
    assert findings == {
        path: (EICAR, "quarantined", None),
        "/tmp/file-\ufffd": (EICAR, "detected", REALTIME_UNCHECKED),
    }
    assert [cmd for cmd in ctx.commands if "realtime-confirm" in cmd] == [rt.encode_probe(rt.confirm_probe([path]))]
    assert "1 in Quarantäne" in ctx.notes[0].body
    assert await _position(shield) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_quarantine", [True, False])
async def test_an_unusable_path_stays_visible_beside_the_same_display_path(shield, auto_quarantine):
    from nodvard_deck_ext_shield.defender import REALTIME_UNCHECKED

    await _realtime(shield)
    path = "/tmp/file-\ufffd"
    ctx = shield.ctx
    ctx.settings_value["auto_quarantine"] = auto_quarantine
    ctx.answers = {
        "realtime-log": _log(0, ["/tmp/file-X: Other FOUND", f"{path}: {EICAR} FOUND"]).encode().replace(b"file-X", b"file-\xff"),
        "realtime-confirm": f"\n@@confirm\n{path}: {EICAR} FOUND\n@@rc=1\n",
        "confirm_finding": "@@mode=644\n",
    }

    scan = await _watch(shield)

    assert (scan["infected"], scan["error"]) == (2, REALTIME_UNCHECKED)
    findings = await shield.defender.list_findings()
    assert len(findings) == 2
    assert {(f["path"], f["signature"], f["status"], f["note"]) for f in findings} == {
        (path, EICAR, "quarantined" if auto_quarantine else "detected", None),
        (path, "Other", "detected", REALTIME_UNCHECKED),
    }
    commands = list(ctx.commands)
    assert sum("confirm_finding" in cmd for cmd in commands) == int(auto_quarantine)
    unchecked = next(f for f in findings if f["signature"] == "Other")
    moved, _ = await shield.defender.quarantine(unchecked["id"], actor=None)
    assert not moved and ctx.commands == commands
    assert await _position(shield) == 2


@pytest.mark.asyncio
async def test_a_deep_scan_does_not_delay_reading_realtime_findings(shield):
    await _realtime(shield)
    ctx = shield.ctx
    ctx.settings_value["auto_quarantine"] = False
    ctx.answers = {
        "realtime-log": _log(0, [f"/tmp/eicar.com: {EICAR} FOUND"]),
        "realtime-confirm": f"\n@@confirm\n/tmp/eicar.com: {EICAR} FOUND\n@@rc=1\n",
    }
    shield.defender._running[(ctx.host.id, "deep")] = "deep-scan"

    await shield.defender.start_scans([ctx.host], "watch", paths=None, trigger="schedule", wait=True)

    assert await _position(shield) == 1
    findings = await shield.defender.list_findings()
    assert [(f["path"], f["signature"]) for f in findings] == [("/tmp/eicar.com", EICAR)]
    assert _minute_runs(ctx) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("original", ["absent", "present", "inaccessible", "protected"])
async def test_a_deep_scan_checks_the_original_path_after_concurrent_quarantine(shield, monkeypatch, original):
    from nodvard_sdk import ExecResult

    mark = "@@scan-rc-0123456789abcdef="
    monkeypatch.setattr(_av(), "new_rc_mark", lambda: mark)
    await _realtime(shield)
    ctx = shield.ctx
    folder = "/root" if original == "protected" else "/tmp"
    ctx.settings_value["watch_paths"] = [folder]
    path = f"{folder}/eicar.com"
    found = f"{path}: {EICAR} FOUND"
    ctx.answers = {
        "realtime-log": _log(0, [found]),
        "realtime-confirm": f"\n@@confirm\n{found}\n@@rc=1\n",
        "confirm_finding": "@@mode=644\n",
    }
    scan_started, scan_returns = asyncio.Event(), asyncio.Event()
    stat_calls = []

    async def run(host, command, timeout_s=60, **kwargs):
        if "clamscan -r" in command:
            scan_started.set()
            await scan_returns.wait()
            return SimpleNamespace(exit_code=1, stdout=f"{found}\nScanned files: 1\nInfected files: 1\n{mark}1\n", stderr="")
        if "original-path-state" in command:
            assert f"original-path-state {path}" in command
            if original == "protected":
                return ExecResult(exit_code=0, stdout="@@path=absent\n", stderr="", duration_ms=5)
            return ExecResult(exit_code=1, stdout="", stderr="", duration_ms=5)
        return await ctx._run(host, command, timeout_s=timeout_s, **kwargs)

    async def stat(host, argv, *, timeout_s):
        stat_calls.append((host.id, argv))
        if original == "present":
            return ExecResult(exit_code=0, stdout="", stderr="", duration_ms=5)
        reason = "No such file or directory" if original == "absent" else "Permission denied"
        return ExecResult(exit_code=1, stdout="", stderr=f"stat: cannot statx '{path}': {reason}\n", duration_ms=5)

    monkeypatch.setattr(ctx.exec, "run", run)
    monkeypatch.setattr(ctx.exec, "run_argv", stat)
    pending = asyncio.create_task(shield.defender.start_scans(
        [ctx.host], "deep", paths=[folder], trigger="manual", wait=True, auto_quarantine=False,
    ))
    try:
        await asyncio.wait_for(scan_started.wait(), timeout=5)
        await shield.defender.start_scans([ctx.host], "watch", paths=None, trigger="schedule", wait=True)
        (quarantined,) = await shield.defender.list_findings()
        assert quarantined["status"] == "quarantined"
        assert len(ctx.notes) == 1
    finally:
        scan_returns.set()
        (deep_id,) = await pending

    findings = await shield.defender.list_findings()
    if original in ("absent", "protected"):
        assert [(f["id"], f["status"], f["scan_id"]) for f in findings] == [(quarantined["id"], "quarantined", deep_id)]
        assert len(ctx.notes) == 1
    else:
        assert {f["status"]: f["id"] for f in findings}["quarantined"] == quarantined["id"]
        (detected,) = [f for f in findings if f["status"] == "detected"]
        assert detected["scan_id"] == deep_id
        assert len(ctx.notes) == 2
    assert stat_calls == [(ctx.host.id, ["env", "LC_ALL=C", "stat", "--", path])]


@pytest.mark.asyncio
async def test_failed_restore_preserves_the_quarantine_timestamp(shield, monkeypatch):
    from nodvard_deck_ext_shield import defender as df

    now = datetime(2026, 11, 26, tzinfo=UTC)
    monkeypatch.setattr(df, "_now", lambda: now)
    await _realtime(shield)
    found = f"/tmp/eicar.com: {EICAR} FOUND"
    shield.ctx.answers = {
        "realtime-log": _log(0, [found]),
        "realtime-confirm": f"\n@@confirm\n{found}\n@@rc=1\n",
        "confirm_finding": "@@mode=644\n",
    }
    await _watch(shield)
    (before,) = await shield.defender.list_findings()
    assert before["status"] == "quarantined" and before["status_changed_at"] == now.timestamp()

    now += timedelta(minutes=10)
    await shield.defender.apply_action_result(before["id"], "restore", False, "Zielpfad belegt.")

    (after,) = await shield.defender.list_findings()
    assert after["status"] == "quarantined" and "Zielpfad belegt." in after["note"]
    assert after["status_changed_at"] == before["status_changed_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("elapsed", "warn_while_running"), [(30, False), (480, False), (480, True)])
async def test_the_minute_watch_reports_coverage_lost_to_a_deep_scan(shield, monkeypatch, elapsed, warn_while_running):
    from nodvard_deck_ext_shield import defender as df

    now = datetime(2026, 11, 26, 12, tzinfo=UTC)
    monkeypatch.setattr(df, "_now", lambda: now)
    mark = "@@scan-rc-0123456789abcdef="
    monkeypatch.setattr(df.av, "new_rc_mark", lambda: mark)
    ctx = shield.ctx
    ctx.answers = {"--file-list": f"Scanned files: 0\n{mark}0\n"}
    deep = (ctx.host.id, "deep")

    async def watch():
        await shield.defender.start_scans([ctx.host], "watch", paths=None, trigger="schedule", wait=True)
        return await shield.defender.list_scans(show_output=True)

    shield.defender._running[deep] = "deep-scan"
    assert await watch() == []
    now += timedelta(minutes=elapsed)
    if warn_while_running:
        assert [row["error"] for row in await watch()] == [df.WATCH_BLOCKED_MESSAGE]
        assert [row["error"] for row in await watch()] == [df.WATCH_BLOCKED_MESSAGE]
    assert ctx.commands == []
    del shield.defender._running[deep]

    rows = await watch()

    assert [row["error"] for row in rows] == ([df.WATCH_BLOCKED_MESSAGE] if elapsed == 480 else [])
    assert _minute_runs(ctx) == 1
    minutes = min(elapsed + df.watch_interval_min(ctx.settings_value) + 2, df.WATCH_MAX_WINDOW_MIN)
    assert f"-mmin -{minutes} " in ctx.commands[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("connection_setup_fails", [False, True])
async def test_a_failed_ssh_start_does_not_end_the_minute_watch_pause(shield, monkeypatch, connection_setup_fails):
    from nodvard_deck.core.ssh import SshUnreachable
    from nodvard_deck_ext_shield import defender as df

    now = datetime(2026, 11, 26, tzinfo=UTC)
    monkeypatch.setattr(df, "_now", lambda: now)
    mark = "@@scan-rc-0123456789abcdef="
    monkeypatch.setattr(df.av, "new_rc_mark", lambda: mark)
    ctx = shield.ctx
    ctx.answers = {"--file-list": f"Scanned files: 0\n{mark}0\n"}
    launch_errors = iter([df.SCAN_NOT_STARTED, df.SCAN_CONNECTION_NOT_STARTED])
    failures = 0
    failing = False

    async def run(host, command, timeout_s=60, **kwargs):
        nonlocal failures
        if failing:
            failures += 1
            if connection_setup_fails and failures == 2:
                raise SshUnreachable("Verbindung abgelehnt.")
            rejected = asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, "Test")
            if next(launch_errors) == df.SCAN_CONNECTION_NOT_STARTED:
                raise asyncssh.ConnectionLost("Test") from rejected
            raise rejected
        return await ctx._run(host, command, timeout_s=timeout_s, **kwargs)

    monkeypatch.setattr(ctx.exec, "run", run)

    async def watch():
        await shield.defender.start_scans([ctx.host], "watch", paths=None, trigger="schedule", wait=True)

    await watch()
    deep = (ctx.host.id, "deep")
    shield.defender._running[deep] = "deep-scan"
    now += timedelta(minutes=10)
    await watch()
    del shield.defender._running[deep]
    now += timedelta(hours=5, minutes=40)
    failing = True
    await watch()
    now += timedelta(minutes=5)
    await watch()
    failing = False
    now += timedelta(minutes=15)
    await watch()

    assert f"-mmin -{df.WATCH_MAX_WINDOW_MIN} " in ctx.commands[-1]
    rows = await shield.defender.list_scans(show_output=True)
    assert len(rows) == 3
    assert rows[0]["error"] == df.WATCH_BLOCKED_MESSAGE
    error = "Verbindung abgelehnt." if connection_setup_fails else df.SCAN_CONNECTION_NOT_STARTED
    assert rows[1]["error"] == error
    assert rows[2]["error"] == df.SCAN_NOT_STARTED
    assert ctx.host.id not in shield.defender._watch_busy_since


@pytest.mark.asyncio
async def test_the_next_run_starts_where_the_last_one_stopped(shield):
    await _realtime(shield, line=40)
    shield.ctx.answers = {"realtime-log": _log(40, ["ScanOnAccess: läuft"])}
    scan = await _watch(shield)
    assert scan["status"] == "clean" and await _position(shield) == 41
    assert "realtime-log 40" in shield.ctx.commands[0]
    assert not any("realtime-confirm" in c for c in shield.ctx.commands)


@pytest.mark.asyncio
async def test_a_line_that_the_confirmation_does_not_find_again_is_no_finding(shield):
    """Ein Dateiname mit Zeilenumbruch kann im Protokoll einen Fund für eine fremde Datei vortäuschen."""
    await _realtime(shield)
    shield.ctx.answers = {
        "realtime-log": _log(0, ["/tmp/x", f"/home/anna/.ssh/authorized_keys: {EICAR} FOUND"]),
        "realtime-confirm": "\n@@confirm\n/home/anna/.ssh/authorized_keys: OK\n@@rc=0\n",
    }
    scan = await _watch(shield)
    assert (scan["status"], scan["infected"]) == ("clean", 0)
    assert await shield.defender.list_findings() == []
    assert not any("confirm_finding" in c for c in shield.ctx.commands) and shield.ctx.notes == []


@pytest.mark.asyncio
async def test_findings_outside_the_watched_folders_are_kept_but_never_moved(shield):
    from nodvard_deck_ext_shield.defender import REALTIME_OUTSIDE

    await _realtime(shield)
    shield.ctx.answers = {
        "realtime-log": _log(0, [f"/srv/upload/a.exe: {EICAR} FOUND"]),
        "realtime-confirm": f"\n@@confirm\n/srv/upload/a.exe: {EICAR} FOUND\n@@rc=1\n",
    }
    await _watch(shield)
    findings = await shield.defender.list_findings()
    assert [(f["path"], f["status"]) for f in findings] == [("/srv/upload/a.exe", "detected")]
    assert not any("confirm_finding" in c for c in shield.ctx.commands)
    assert findings[0]["note"] == REALTIME_OUTSIDE and shield.ctx.notes[0].body.endswith(REALTIME_OUTSIDE)


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", ["/tmp/cache", "/tmp//cache/./", "/", "//./"])
async def test_a_new_exclusion_does_not_discard_findings_from_the_running_watch(shield, excluded):
    from nodvard_deck_ext_shield.defender import REALTIME_OUTSIDE

    await _realtime(shield, line=7)
    shield.ctx.settings_value["exclude_paths"] = [excluded]
    path = "/tmp/cache/fund.txt"
    shield.ctx.answers = {
        "realtime-log": _log(7, [f"{path}: {EICAR} FOUND"]),
        "realtime-confirm": f"\n@@confirm\n{path}: {EICAR} FOUND\n@@rc=1\n",
    }

    scan = await _watch(shield)

    assert (scan["status"], scan["infected"]) == ("infected", 1)
    assert any("realtime-confirm" in command for command in shield.ctx.commands)
    findings = await shield.defender.list_findings()
    assert [(f["path"], f["status"], f["note"]) for f in findings] == [(path, "detected", REALTIME_OUTSIDE)]
    assert shield.ctx.notes and shield.ctx.notes[0].body.endswith(REALTIME_OUTSIDE)
    assert not any("confirm_finding" in command for command in shield.ctx.commands)
    assert await _position(shield) == 8


@pytest.mark.asyncio
async def test_new_exclusion_only_blocks_quarantine_for_the_excluded_finding(shield):
    from nodvard_deck_ext_shield.defender import REALTIME_OUTSIDE

    await _realtime(shield)
    ctx = shield.ctx
    ctx.settings_value["exclude_paths"] = ["/tmp/cache"]
    paths = ["/tmp/cache/fund.txt", "/tmp/fund.txt"]
    lines = [f"{path}: {EICAR} FOUND" for path in paths]
    ctx.answers = {
        "realtime-log": _log(0, lines),
        "realtime-confirm": "\n".join(["", "@@confirm", *lines, "@@rc=1", ""]),
        "confirm_finding": "@@mode=644\n",
    }

    scan = await _watch(shield)

    assert (scan["status"], scan["infected"]) == ("infected", 2)
    findings = {finding["path"]: finding for finding in await shield.defender.list_findings()}
    assert (findings[paths[0]]["status"], findings[paths[0]]["note"]) == ("detected", REALTIME_OUTSIDE)
    assert (findings[paths[1]]["status"], findings[paths[1]]["note"]) == ("quarantined", None)
    commands = [command for command in ctx.commands if "confirm_finding" in command]
    assert len(commands) == 1 and paths[1] in commands[0] and paths[0] not in commands[0]
    assert "1 in Quarantäne" in ctx.notes[0].body
    assert await _position(shield) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmation", ["ERROR: Could not connect to clamd\n@@rc=2\n", "@@rc=1\n"])
async def test_without_a_confirmation_the_findings_stay_with_a_note(shield, confirmation):
    from nodvard_deck_ext_shield.defender import REALTIME_UNCHECKED

    await _realtime(shield)
    shield.ctx.answers = {
        "realtime-log": _log(0, [f"/tmp/eicar.com: {EICAR} FOUND"]),
        "realtime-confirm": "\n@@confirm\n" + confirmation,
    }
    scan = await _watch(shield)
    assert scan["status"] == "infected" and scan["error"] == REALTIME_UNCHECKED
    findings = await shield.defender.list_findings()
    assert [(f["path"], f["status"], f["note"]) for f in findings] == [("/tmp/eicar.com", "detected", REALTIME_UNCHECKED)]
    assert not any("confirm_finding" in c for c in shield.ctx.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize(("followup", "legacy_note"), [
    pytest.param("watch", False, id="realtime-confirmed"),
    pytest.param("watch", True, id="legacy-note-with-quarantine-error"),
    pytest.param("deep", False, id="deep-scan-confirmed"),
    pytest.param("unchecked", False, id="still-unchecked"),
    pytest.param("outside", True, id="confirmed-outside-watch"),
    pytest.param("ignored", False, id="manually-ignored"),
])
async def test_refinding_an_unchecked_path_updates_its_note_and_folder_exclusion(
    shield, monkeypatch, followup, legacy_note,
):
    from nodvard_deck_ext_shield.defender import (
        FOLDER_EXCLUDED_NOTE,
        REALTIME_OUTSIDE,
        REALTIME_UNCHECKED,
    )
    from nodvard_deck_ext_shield.models import FindingRecord

    await _realtime(shield)
    ctx = shield.ctx
    ctx.settings_value["auto_quarantine"] = False
    folder = "/tmp/cache"
    path = f"{folder}/fund.txt"
    ctx.answers = {
        "realtime-log": _log(0, [f"{path}: {EICAR} FOUND"]),
        "realtime-confirm": "\n@@confirm\n@@rc=2\n",
    }
    first_scan = await _watch(shield)
    (first,) = await shield.defender.list_findings()
    assert (first["status"], first["note"], first_scan["error"]) == ("detected", REALTIME_UNCHECKED, REALTIME_UNCHECKED)

    previous_error = None
    if legacy_note:
        async with ctx.db.session() as session:
            row = await session.get(FindingRecord, first["id"])
            row.note = (
                "clamd konnte den Fund aus dem Protokoll des Echtzeit-Wächters nicht noch einmal prüfen. Es wurde nichts "
                "automatisch verschoben – bitte auf dem Server nachsehen."
            )
        previous_error = "Quarantäne fehlgeschlagen: Zugriff verweigert.\n\nWeitere Angaben."
        assert await shield.defender._note_quarantine_failure(first["id"], previous_error)
    if followup == "ignored":
        assert await shield.defender.ignore(first["id"])

    signature = EICAR if followup in ("unchecked", "ignored") else "New.Signature"
    hit = f"{path}: {signature} FOUND"
    if followup == "deep":
        mark = "@@scan-rc-0123456789abcdef="
        monkeypatch.setattr(_av(), "new_rc_mark", lambda: mark)
        ctx.answers = {"clamscan -r": f"{hit}\nScanned files: 1\nInfected files: 1\n{mark}1\n"}
        (scan_id,) = await shield.defender.start_scans([ctx.host], "deep", paths=[folder], trigger="manual", wait=True)
    else:
        ctx.answers["realtime-log"] = _log(1, [hit])
        if followup != "unchecked":
            ctx.answers["realtime-confirm"] = f"\n@@confirm\n{hit}\n@@rc=1\n"
        if followup == "outside":
            ctx.settings_value["watch_paths"] = ["/home"]
        scan_id = (await _watch(shield))["id"]

    (updated,) = await shield.defender.list_findings()
    expected_note = {"unchecked": REALTIME_UNCHECKED, "outside": f"{REALTIME_OUTSIDE}\n\n{previous_error}"}.get(
        followup, previous_error,
    )
    assert scan_id != first_scan["id"]
    assert (updated["id"], updated["scan_id"], updated["signature"]) == (first["id"], scan_id, signature)
    assert updated["note"] == expected_note

    ctx.settings_value["exclude_paths"] = [folder]
    await shield.defender.sync_excluded_findings()
    (after,) = await shield.defender.list_findings()
    if followup in ("unchecked", "outside"):
        assert (after["status"], after["note"]) == ("detected", expected_note)
    elif followup == "ignored":
        assert (after["status"], after["note"]) == ("ignored", None)
    else:
        folder_note = FOLDER_EXCLUDED_NOTE.format(folder=folder)
        assert after["status"] == "ignored"
        assert after["note"] == (f"{previous_error}\n{folder_note}" if previous_error else folder_note)

    if followup == "outside":
        ctx.settings_value["exclude_paths"] = []
        ctx.settings_value["watch_paths"] = [folder]
        ctx.answers["realtime-log"] = _log(2, [hit])
        second_refind = await _watch(shield)
        (updated,) = await shield.defender.list_findings()
        assert second_refind["id"] != scan_id
        assert (updated["id"], updated["scan_id"], updated["signature"], updated["note"]) == (
            first["id"], second_refind["id"], signature, previous_error,
        )
        ctx.settings_value["exclude_paths"] = [folder]
        await shield.defender.sync_excluded_findings()
        (after,) = await shield.defender.list_findings()
        assert after["status"] == "ignored"
        assert after["note"] == f"{previous_error}\n{FOLDER_EXCLUDED_NOTE.format(folder=folder)}"


@pytest.mark.asyncio
async def test_finding_lines_in_an_unknown_format_are_a_visible_error(shield):
    from nodvard_deck_ext_shield.defender import REALTIME_UNREADABLE

    await _realtime(shield)
    shield.ctx.answers = {"realtime-log": _log(0, ["ScanOnAccess: Eicar mit Leerzeichen FOUND", "fd[7]: Eicar FOUND"])}
    scan = await _watch(shield)
    assert (scan["status"], scan["error"]) == ("error", REALTIME_UNREADABLE.format(count=2))
    assert await _position(shield) == 2 and await shield.defender.list_findings() == []


@pytest.mark.asyncio
async def test_many_findings_are_confirmed_in_batches(shield):
    await _realtime(shield)
    paths = [f"/tmp/f{i}" for i in range(60)]
    shield.ctx.answers = {
        "realtime-log": _log(0, [f"{p}: {EICAR} FOUND" for p in paths]),
        "realtime-confirm": "\n@@confirm\n" + "".join(f"{p}: {EICAR} FOUND\n" for p in paths) + "@@rc=1\n",
        "confirm_finding": "@@mode=644\n",
    }
    scan = await _watch(shield)
    assert scan["infected"] == 60
    assert sum("realtime-confirm" in c for c in shield.ctx.commands) == 2


@pytest.mark.asyncio
async def test_an_incomplete_batch_keeps_other_batches_confirmed(shield, monkeypatch):
    from nodvard_deck_ext_shield.defender import REALTIME_UNCHECKED

    await _realtime(shield)
    rt = _rt()
    monkeypatch.setattr(rt, "CONFIRM_BATCH", 2)
    paths = [f"/tmp/f{i}" for i in range(6)]
    lines = [f"{path}: {EICAR} FOUND" for path in paths]
    replies = {
        rt.encode_probe(rt.confirm_probe(paths[:2])): [lines[0], f"{paths[1]}: OK"],
        rt.encode_probe(rt.confirm_probe(paths[2:4])): [lines[2]],
        rt.encode_probe(rt.confirm_probe(paths[4:])): [lines[4], f"{paths[5]}: OK"],
    }
    ctx = shield.ctx
    ctx.answers = {"realtime-log": _log(0, lines), "confirm_finding": "@@mode=644\n"}
    run = ctx.exec.run

    async def run_with_batches(host, command, **kwargs):
        if command in replies:
            ctx.answers["realtime-confirm"] = "\n".join(["", "@@confirm", *replies[command], "@@rc=1", ""])
        return await run(host, command, **kwargs)

    monkeypatch.setattr(ctx.exec, "run", run_with_batches)

    scan = await _watch(shield)

    assert (scan["infected"], scan["error"]) == (4, REALTIME_UNCHECKED)
    findings = {f["path"]: (f["status"], f["note"]) for f in await shield.defender.list_findings()}
    assert findings == {
        paths[0]: ("quarantined", None),
        paths[2]: ("detected", REALTIME_UNCHECKED),
        paths[3]: ("detected", REALTIME_UNCHECKED),
        paths[4]: ("quarantined", None),
    }
    assert [cmd for cmd in ctx.commands if "realtime-confirm" in cmd] == list(replies)
    assert await _position(shield) == len(paths)


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "answer"), [
    (False, None),
    # clamonacc läuft nicht und das Protokoll ist abgeholt: dieser Lauf wie bisher im Minuten-Takt.
    (True, _log(7, [], active=False)),
])
async def test_otherwise_the_minute_watch_runs_as_before(shield, enabled, answer):
    await _realtime(shield, enabled=enabled, line=7)
    if answer is not None:
        shield.ctx.answers = {"realtime-log": answer}
    await _watch(shield)
    assert _minute_runs(shield.ctx) == 1
    assert sum("realtime-log" in c for c in shield.ctx.commands) == (1 if enabled else 0)
    assert await _position(shield) == 7


@pytest.mark.asyncio
async def test_stale_realtime_tool_exclusions_fall_back_to_the_minute_watch(shield, monkeypatch):
    from nodvard_deck_ext_shield.defender import PENTEST_EXCLUDES_KIND
    from nodvard_deck_ext_shield.patching import save_baseline

    folder = "/usr/share/exploitdb"
    old_identity = "old-server-key"
    async def ssh_identity(_host_id):
        return "new-server-key"

    monkeypatch.setattr(shield.ctx.hosts, "ssh_identity", ssh_identity, raising=False)
    await save_baseline(shield.ctx, "h1", PENTEST_EXCLUDES_KIND, {"folders": [folder], "checked": {folder: [old_identity]}})
    await save_baseline(shield.ctx, "h1", _rt().STATE_KIND,
                        {"enabled": True, "ssh_identity": old_identity, "exclude": [folder]})
    shield.ctx.settings_value["watch_paths"] = ["/usr/share"]
    shield.ctx.answers = {"realtime-log": _log(0, [])}

    await _watch(shield)

    assert _minute_runs(shield.ctx) == 1
    assert all("realtime-log" not in command and folder not in command for command in shield.ctx.commands)


@pytest.mark.asyncio
async def test_the_fallback_to_the_minute_watch_is_remembered_and_cleared_again(shield):
    """Läuft clamonacc nicht, merkt sich der Lauf den Rückfall (eigene Zeile `DOWN_KIND`); läuft es wieder, ist er weg.
    Der Schalter selbst bleibt dabei unberührt."""
    from nodvard_deck_ext_shield.patching import load_baseline, save_baseline

    async def load(kind: str) -> dict:
        return (await load_baseline(shield.ctx, "h1", kind)) or {}

    await save_baseline(shield.ctx, "h1", _rt().STATE_KIND, {"enabled": True, "changed_at": "2026-10-16T05:00:00+00:00"})
    await save_baseline(shield.ctx, "h1", _rt().POSITION_KIND, {"line": 7})
    shield.ctx.answers = {"realtime-log": _log(7, [], active=False)}
    await _watch(shield)
    first = await load(_rt().DOWN_KIND)
    assert isinstance(first["since"], str) and first["changed_at"] == "2026-10-16T05:00:00+00:00"
    await _watch(shield)
    assert await load(_rt().DOWN_KIND) == first, "der erste Zeitpunkt bleibt"

    shield.ctx.answers = {"realtime-log": _log(7, [])}
    await _watch(shield)
    assert await load(_rt().DOWN_KIND) == {}
    assert await load(_rt().STATE_KIND) == {"enabled": True, "changed_at": "2026-10-16T05:00:00+00:00"}


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [False, True])
async def test_switching_off_during_a_run_stays_off(shield, active):
    """Schaltet jemand aus, während der Lauf das Protokoll holt, schreibt der Lauf danach nicht „eingeschaltet“ zurück
    (weder beim Merken noch beim Löschen des Rückfalls)."""
    from nodvard_deck_ext_shield.patching import load_baseline, save_baseline

    off = {"enabled": False, "changed_at": "2026-10-16T06:00:00+00:00"}
    await save_baseline(shield.ctx, "h1", _rt().STATE_KIND, {"enabled": True, "changed_at": "2026-10-16T05:00:00+00:00"})
    await save_baseline(shield.ctx, "h1", _rt().POSITION_KIND, {"line": 7})
    if active:  # ein Rückfall aus einem früheren Lauf, den dieser Lauf löscht
        await save_baseline(shield.ctx, "h1", _rt().DOWN_KIND, {"since": "2026-10-16T05:30:00+00:00"})
    run = shield.ctx.exec.run

    async def switched_off_meanwhile(host, command, timeout_s=60, **kwargs):
        if "realtime-log" in command:
            await save_baseline(shield.ctx, "h1", _rt().STATE_KIND, off)
        return await run(host, command, timeout_s=timeout_s, **kwargs)

    shield.ctx.exec.run = switched_off_meanwhile
    shield.ctx.answers = {"realtime-log": _log(7, [], active=active)}
    await _watch(shield)
    assert await load_baseline(shield.ctx, "h1", _rt().STATE_KIND) == off


@pytest.mark.asyncio
async def test_lines_written_before_clamonacc_stopped_are_still_collected(shield):
    await _realtime(shield)
    shield.ctx.answers = {
        "realtime-log": _log(0, [f"/tmp/eicar.com: {EICAR} FOUND"], active=False),
        "realtime-confirm": f"\n@@confirm\n/tmp/eicar.com: {EICAR} FOUND\n@@rc=1\n",
        "confirm_finding": "@@mode=644\n",
    }
    scan = await _watch(shield)
    assert scan["infected"] == 1 and _minute_runs(shield.ctx) == 0 and await _position(shield) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "error"), [
    ("@@noroot\n", "NO_ROOT"),
    ("@@noroot\n@@noroot-helper 7\n", "STALE"),
    ("@@active=yes\n@@lines=0-1\n", "BROKEN"),
])
async def test_a_failed_read_is_an_error_row_and_keeps_the_position(shield, answer, error):
    from nodvard_deck_ext_shield.defender import REALTIME_LOG_BROKEN

    await _realtime(shield, line=3)
    shield.ctx.answers = {"realtime-log": answer}
    scan = await _watch(shield)
    assert scan["status"] == "error"
    expected = {"NO_ROOT": _av().NO_ROOT_MESSAGE, "STALE": _av().no_root_message(answer), "BROKEN": REALTIME_LOG_BROKEN}
    assert scan["error"] == expected[error]
    assert error != "STALE" or "veraltet" in scan["error"]
    assert await _position(shield) == 3 and _minute_runs(shield.ctx) == 0
