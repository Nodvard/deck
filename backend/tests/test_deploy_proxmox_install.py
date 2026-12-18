from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "install-proxmox-lxc.sh"
needs_bash = pytest.mark.skipif(
    os.name != "posix" or shutil.which("bash") is None, reason="braucht Bash unter POSIX"
)


def test_checked_in_proxmox_installer_matches_compose_bytes():
    compose = (ROOT / "deploy/compose.standalone.yml").read_bytes()
    sha = hashlib.sha256(compose).hexdigest()
    assert f'readonly COMPOSE_SHA256="{sha}"' in SCRIPT.read_text(encoding="utf-8")


@needs_bash
@pytest.mark.parametrize("tampered", [False, True])
def test_compose_checksum_is_checked_before_docker_starts(tmp_path: Path, tampered: bool):
    compose = (ROOT / "deploy/compose.standalone.yml").read_bytes()
    source = SCRIPT.read_text(encoding="utf-8")
    checksum = next(line for line in source.splitlines() if line.startswith("readonly COMPOSE_SHA256="))
    payload = tmp_path / "download.yml"
    payload.write_bytes(compose + (b"\n# veraendert\n" if tampered else b""))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "curl": 'while [ "$1" != -o ]; do shift; done; cp "$COMPOSE_SOURCE" "$2"',
        "apt-get": "exit 0",
        "docker": 'echo "$*" >> "$DOCKER_LOG"',
    }.items():
        program = bin_dir / name
        program.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        program.chmod(0o755)
    directory = tmp_path / "deck"
    assignment = next(line for line in source.splitlines() if line.startswith("install_cmd="))
    command = f"version=1.0.2\ncompose_url=https://example.invalid/compose.yml\n{checksum}\n{assignment}\nbash -c \"$install_cmd\""
    log = tmp_path / "docker.log"
    done = subprocess.run(
        ["bash", "-c", command.replace("/opt/nodvard-deck", str(directory))],
        env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}", "COMPOSE_SOURCE": str(payload), "DOCKER_LOG": str(log)},
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert (done.returncode == 0) is not tampered, done.stdout + done.stderr
    assert log.exists() is not tampered


def test_documented_proxmox_download_checks_a_release_before_execution():
    guide = (ROOT / "docs/13-INSTALLATION.md").read_text(encoding="utf-8")
    install = guide.split("#### Proxmox: Installation mit einem Befehl\n", 1)[1].split("#### ", 1)[0]
    assert "/main/" not in install and "/releases/download/v$VERSION/" in install
    assert install.index("sha256sum -c -") < install.index('bash "$DIR/install-deck-lxc.sh"')


@needs_bash
@pytest.mark.parametrize("tampered", [False, True])
def test_documented_proxmox_command_rejects_a_modified_installer(tmp_path: Path, tampered: bool):
    guide = (ROOT / "docs/13-INSTALLATION.md").read_text(encoding="utf-8")
    install = guide.split("#### Proxmox: Installation mit einem Befehl\n", 1)[1].split("#### ", 1)[0]
    command = re.search(r"```bash\n(.*?)```", install, re.DOTALL).group(1)
    original = 'printf installiert > "$INSTALL_LOG"\n'
    sha = hashlib.sha256(original.encode()).hexdigest()
    payload = tmp_path / "download.sh"
    payload.write_text(original + ("echo fremd\n" if tampered else ""), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text('#!/bin/sh\nwhile [ "$1" != -o ]; do shift; done; cp "$INSTALL_SOURCE" "$2"\n', encoding="utf-8")
    curl.chmod(0o755)
    log = tmp_path / "installed"
    done = subprocess.run(
        ["bash", "-c", command], input=f"1.0.2\n{sha}\n", capture_output=True, text=True, timeout=10, check=False,
        env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}", "INSTALL_SOURCE": str(payload), "INSTALL_LOG": str(log), "TMPDIR": str(tmp_path)},
    )
    assert (done.returncode == 0) is not tampered, done.stdout + done.stderr
    assert log.exists() is not tampered


def _write_guard(tmp_path: Path):
    if sys.platform != "linux" or platform.machine() not in {"x86_64", "aarch64"}:
        pytest.skip("Schreibsperre braucht Linux auf x86_64 oder aarch64")
    create_ruleset, add_rule, restrict_self = 444, 445, 446
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    abi = libc.syscall(create_ruleset, 0, 0, 1)
    if abi < 0 and ctypes.get_errno() not in {errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM}:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if abi < 3:
        pytest.skip("Schreibsperre braucht Landlock ABI 3 oder neuer")

    class PathBeneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int)]

    def checked(result):
        if result < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        return result

    def restrict():
        # Alle Dateisystemrechte bis TRUNCATE außer Ausführen und Lesen sperren.
        access = ctypes.c_uint64(((1 << 15) - 1) & ~((1 << 0) | (1 << 2) | (1 << 3)))
        ruleset = checked(libc.syscall(create_ruleset, ctypes.byref(access), ctypes.sizeof(access), 0))
        try:
            for path, rights in ((tmp_path, access.value), (Path("/dev/null"), 1 << 1)):
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
                try:
                    rule = PathBeneath(rights, fd)
                    checked(libc.syscall(add_rule, ruleset, 1, ctypes.byref(rule), 0))
                finally:
                    os.close(fd)
            checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
            checked(libc.syscall(restrict_self, ruleset, 0))
        finally:
            os.close(ruleset)

    return restrict


def _run(
    tmp_path: Path, *, euid: int = 0, proxmox: bool = True, restrict_writes: bool = False, **overrides: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "commands"
    programs = {
        "pct": f'''#!/bin/sh
echo "pct $*" >> "{log}"
[ "$1" = status ] && exit 1
if [ "$1" = exec ] && [ "$4" = hostname ]; then printf '203.0.113.10\\n'; fi
exit 0
''',
        "pvesm": "#!/bin/sh\nprintf 'Name Type Status Total Used Available %%\\nlocal dir active 1 1 1 1\\n'\n",
        "pveam": """#!/bin/sh
case "$1" in available) printf 'system debian-13-standard_13.0-1_amd64.tar.zst\\nsystem debian-13-standard_13.0-1_arm64.tar.zst\\n';; list) :;; esac
""",
        "pvesh": "#!/bin/sh\nprintf '101\\n'\n",
        "dpkg": "#!/bin/sh\n[ \"$1\" = --print-architecture ] && printf 'amd64\\n'\n",
        "curl": """#!/bin/sh
case "$*" in *url_effective*) printf 'https://github.com/nodvard/deck/releases/tag/v1.0.2';; esac
""",
    }
    for name, body in programs.items():
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    pve = tmp_path / "pve-version"
    if proxmox:
        pve.touch()
    source = SCRIPT.read_text(encoding="utf-8")
    assert source.count("$EUID") == source.count("/etc/pve/.version") == 1
    # Nur die Systemmerkmale ersetzen; die Prüfungen laufen in Bash unverändert.
    script = tmp_path / "install.sh"
    script.write_text(source.replace("$EUID", str(euid)).replace("/etc/pve/.version", str(pve)), encoding="utf-8")
    env = os.environ | {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "DECK_DRY_RUN": "1",
        "DECK_CTID": "101",
        "DECK_HOSTNAME": "nodvard-deck",
        "DECK_TEMPLATE_STORAGE": "local",
        "DECK_STORAGE": "local",
        "DECK_CORES": "2",
        "DECK_MEMORY": "2048",
        "DECK_DISK": "16",
        "DECK_BRIDGE": "vmbr0",
        "LC_ALL": "C",
    } | overrides
    return subprocess.run(
        ["bash", str(script)], env=env, text=True, capture_output=True, check=False, timeout=10,
        preexec_fn=_write_guard(tmp_path) if restrict_writes else None,
    )


@needs_bash
def test_dry_run_builds_unprivileged_debian_lxc_command(tmp_path: Path):
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "pct create 101 local:vztmpl/debian-13-standard_13.0-1_amd64.tar.zst" in result.stdout
    assert "pveam update" in result.stdout
    # Proxmox-Shells setzen teils TMPDIR=/tmp/user/0, das es im Container nicht gibt.
    assert "TMPDIR=/tmp" in result.stdout
    assert "--unprivileged 1" in result.stdout
    create_command = next(line for line in result.stdout.splitlines() if "pct create " in line)
    assert "--onboot 1" in create_command
    assert "--features nesting=1\\,keyctl=1" in result.stdout
    assert "ip=dhcp" in result.stdout
    assert "v1.0.2/deploy/compose.standalone.yml" in result.stdout
    assert "ghcr.io/nodvard/deck:1.0.2" in result.stdout
    assert "Trockenlauf beendet" in result.stdout


@needs_bash
def test_rejects_invalid_values_before_pct_create(tmp_path: Path):
    result = _run(tmp_path, DECK_HOSTNAME="nicht_gültig")
    assert result.returncode != 0
    assert "RFC 1123 ungültig" in result.stderr
    assert "pct create" not in result.stdout


@needs_bash
@pytest.mark.parametrize("ctid", ["101", "234"])
def test_success_prints_host_shell_entry_command(tmp_path: Path, ctid: str):
    result = _run(tmp_path, DECK_DRY_RUN="0", DECK_CTID=ctid)
    assert result.returncode == 0, result.stderr
    assert "http://203.0.113.10:8080" in result.stdout
    assert f"pct enter {ctid}" in result.stdout.splitlines()
    assert f"pct create {ctid} " in (tmp_path / "commands").read_text(encoding="utf-8")


def test_documented_lxc_access_starts_on_proxmox_host():
    guide = (ROOT / "docs/13-INSTALLATION.md").read_text(encoding="utf-8")
    install = guide.split("#### Proxmox: Installation mit einem Befehl\n", 1)[1].split("#### ", 1)[0]
    assert "Shell" in install and "Proxmox-Knoten" in install
    assert "pct enter <CT-ID>" in install
    update = guide.split("#### Proxmox: Installation des Skripts aktualisieren\n", 1)[1].split("#### ", 1)[0]
    assert "pct enter <CT-ID>" in update
    assert "Konsole des Containers" not in update


@needs_bash
def test_rejects_storage_not_reported_by_pvesm(tmp_path: Path):
    result = _run(tmp_path, DECK_STORAGE="fremd")
    assert result.returncode != 0
    assert "Containerspeicher 'fremd'" in result.stderr


@needs_bash
def test_rejects_invalid_network_bridge(tmp_path: Path):
    result = _run(tmp_path, DECK_BRIDGE="vmbr0,firewall=0")
    assert result.returncode != 0
    assert "Netzwerkbrücke ist ungültig" in result.stderr
    assert "pct create" not in result.stdout


@needs_bash
def test_dry_run_writes_only_to_tmp_path(tmp_path: Path):
    result = _run(tmp_path, restrict_writes=True)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "commands").read_text(encoding="utf-8") == "pct status 101\n"


@needs_bash
@pytest.mark.parametrize(("command", "existing"), [
    ("printf changed > {path}", True),
    ("bash -c {shell}", True),
    ("touch {path}", False),
])
def test_dry_run_guard_rejects_child_process_writes(tmp_path: Path, monkeypatch, command: str, existing: bool):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    if existing:
        outside.write_text("original", encoding="utf-8")
    path = shlex.quote(str(outside))
    write = command.format(path=path, shell=shlex.quote(f"printf changed > {path}"))
    source = SCRIPT.read_text(encoding="utf-8") + f"\n{write}\n"
    original_read = Path.read_text

    def read(path, *args, **kwargs):
        return source if path == SCRIPT else original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)

    result = _run(allowed, restrict_writes=True)

    assert result.returncode != 0, "Schreibzugriff des Kindprozesses wurde nicht gesperrt"
    assert "Permission denied" in result.stderr
    if existing:
        assert outside.read_text(encoding="utf-8") == "original"
    else:
        assert not outside.exists()


@needs_bash
@pytest.mark.parametrize(("euid", "proxmox", "error"), [
    (1000, True, "als root"),
    (0, False, "Kein Proxmox-VE-Knoten erkannt"),
])
def test_rejects_unsupported_host(tmp_path: Path, euid: int, proxmox: bool, error: str):
    result = _run(tmp_path, euid=euid, proxmox=proxmox)
    assert result.returncode != 0
    assert error in result.stderr
    assert not (tmp_path / "commands").exists()


@needs_bash
def test_documented_lxc_update_changes_the_pinned_image(tmp_path: Path):
    guide = (ROOT / "docs/13-INSTALLATION.md").read_text(encoding="utf-8")
    commands = [block for block in re.findall(r"```bash\n(.*?)```", guide, re.DOTALL)
                if block.startswith("cd /opt/nodvard-deck\n")]
    assert len(commands) == 1, "Update-Befehle für die LXC-Installation fehlen"
    command = commands[0]
    version = re.search(r"^VERSION=(\d+\.\d+\.\d+)$", command, re.MULTILINE).group(1)
    assert version != "1.0.2"
    compose = (ROOT / "deploy/compose.standalone.yml").read_text(encoding="utf-8").replace(
        "ghcr.io/nodvard/deck:latest", "ghcr.io/nodvard/deck:1.0.2"
    )
    (tmp_path / "compose.yml").write_text(compose, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text('''#!/bin/sh
printf '%s: %s\\n' "$*" "$(sed -n 's/^    image: //p' compose.yml)" >> "$COMMAND_LOG"
''', encoding="utf-8")
    docker.chmod(0o755)
    log = tmp_path / "commands"
    result = subprocess.run(
        ["bash", "-c", command.replace("/opt/nodvard-deck", shlex.quote(str(tmp_path)))],
        env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}", "COMMAND_LOG": str(log)},
        text=True, capture_output=True, check=False, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        f"compose pull: ghcr.io/nodvard/deck:{version}",
        f"compose up -d: ghcr.io/nodvard/deck:{version}",
    ]
    assert (tmp_path / "compose.yml").read_text(encoding="utf-8") == compose.replace(
        "ghcr.io/nodvard/deck:1.0.2", f"ghcr.io/nodvard/deck:{version}"
    )
