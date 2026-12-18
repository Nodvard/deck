from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from nodvard_deck.core import ssh

SRC = Path(__file__).resolve().parents[2] / "extensions" / "shield" / "src"
MARK = "@@scan-rc-0123456789abcdef="


@pytest.fixture
def av(monkeypatch):
    monkeypatch.syspath_prepend(str(SRC))
    from nodvard_deck_ext_shield import antivirus

    yield antivirus
    for name in list(sys.modules):
        if name.startswith("nodvard_deck_ext_shield"):
            del sys.modules[name]


def test_deep_scan_command_fits_the_ssh_command_line(av):
    command = av.build_scan_command(["/"], mark=MARK)
    command = av.guard_command(command, mark=MARK, limit_s=8 * 60 * 60, wait_s=300)
    args = av.scan_helper_args(["/"], max_filesize_mb=50, exclude=None, mark=MARK,
                               limit_s=8 * 60 * 60, wait_s=300)
    assert args is not None
    command = av.via_helper(args, command, version=av.HELPER_SCAN_VERSION, required=False)

    ssh.check_command_line(command)


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None, reason="braucht eine POSIX-Shell")
@pytest.mark.parametrize("finding", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_daemon_access_errors_are_accepted_only_for_missing_files(av, tmp_path, finding, missing):
    path = tmp_path / "gone"
    if not missing:
        path.touch()
    output = ("/tmp/fund: Test.Signature FOUND\n" if finding else "")
    output += f"ERROR: Can't access file {path}\n"
    script = (
        av._WATCH_CLAMD
        + f"L=/dev/null; O={shlex.quote(str(tmp_path / 'output'))}; "
        + 'stdbuf() { shift 2; "$@"; }; '
        + f"clamdscan() {{ printf %s {shlex.quote(output)}; return 2; }}; "
        + "watch_clamd; accepted=$?; "
        + "printf 'accepted=%s rc=%s\\n' \"$accepted\" \"$R\""
    )
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=10, check=True)

    assert f"accepted={0 if missing else 1} rc=2" in result.stdout
    assert output in result.stdout


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None, reason="braucht eine POSIX-Shell")
def test_accepted_daemon_exit_does_not_mark_an_odd_name_finding_as_a_scan_failure(av, tmp_path):
    results = tmp_path / "results"
    results.write_text("1 1\n", encoding="ascii")
    helper = av.HELPER_FILE.read_text(encoding="ascii")
    merge = re.search(r"(?m)^F=\$R T=0 E=0\n.*?(?=^read -r S wf)", helper, re.DOTALL)
    assert merge is not None

    for command in (av._ODD_NAME_MERGE, merge[0]):
        script = f"C=1; R=2; hex=0123456789abcdef; Y={shlex.quote(str(results))}; " + command + 'echo "rc=$R"'
        result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=10, check=True)
        assert "Unusual file names: 1" in result.stdout
        assert "rc=1" in result.stdout
        assert "watch-error" not in result.stdout
