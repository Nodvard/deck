import shlex
import shutil
import subprocess
import sys

import pytest
from shield_helper_kit import SH, helper_copy, stubs, wait_for

pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("sh"), reason="braucht eine POSIX-Shell")
TOKEN = "a" * 32


@pytest.fixture
def server(tmp_path):
    conf = tmp_path / "etc/ssh/sshd_config.d/nodvard-haertung.conf"
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "calls"
    process = tmp_path / "proc/120/cmdline"
    process.parent.mkdir(parents=True)
    process.write_bytes(b"sshd: /usr/sbin/sshd -D [listener] 0 of 10-100 startups\0")
    tools = {
        "sshd": f'''echo "sshd $*" >> '{log}'
if [ ! -f '{tmp_path}/silent' ]; then
    echo 'debug2: load_server_config: filename sshd_config' >&2
fi
if [ -f '{tmp_path}/match-block' ]; then
    echo "debug3: checking syntax for 'Match User legacy' on line 1" >&2
fi
if [ "$1" = -t ]; then
    case "$*" in *Unknown*) exit 255 ;; esac
    if [ -f '{tmp_path}/needs-runtime' ] && [ ! -d '{tmp_path}/run/sshd' ]; then
        echo 'Missing privilege separation directory: /run/sshd' >&2
        exit 1
    fi
    [ ! -f '{tmp_path}/invalid' ] || [ ! -f '{conf}' ] || exit 1
    [ ! -f '{tmp_path}/invalid-without-conf' ] || [ -f '{conf}' ]
elif [ -f '{tmp_path}/ignored' ]; then
    [ ! -f '{tmp_path}/fail-cleanup' ] || touch '{tmp_path}/invalid-without-conf'
    echo 'passwordauthentication yes'
elif [ -f '{conf}' ]; then
    [ ! -f '{tmp_path}/later-query-fails' ] || touch '{tmp_path}/service-query-fails'
    tr 'A-Z' 'a-z' < '{conf}' | if [ -f '{tmp_path}/report-filter' ]; then sed -f '{tmp_path}/report-filter'; else cat; fi
else
    echo 'passwordauthentication yes'
fi
''',
        "ss": f'''[ ! -f '{tmp_path}/listeners-fail' ] || exit 1
if [ -f '{tmp_path}/listeners' ]; then cat '{tmp_path}/listeners'
elif [ -f '{tmp_path}/socket-active' ]; then echo 'LISTEN 0 4096 *:22 *:* users:(("systemd",pid=1,fd=25))'; fi
''',
        "ps": f'''[ "$*" = '-p 121 -o lstart=' ] && [ ! -f '{tmp_path}/start-time-unavailable' ] || exit 1
echo 'Sat Jan 1 00:00:00 2000'
''',
        "stat": f'''if [ "$1:$2:$3" = '-c:%Z:--' ]; then
    shift 3
    newer=
    [ ! -f '{tmp_path}/newer-configuration' ] || read -r newer < '{tmp_path}/newer-configuration'
    for path do
        if [ "$path" = "$newer" ]; then
            echo 1000000000
        else
            echo 900000000
        fi
    done
    exit
fi
exec /usr/bin/stat "$@"
''',
        "service": f'''echo "service $*" >> '{log}'
[ "$*" = 'sshd reload' ] && rm -f '{tmp_path}/loaded-sshd.service'
''',
        "systemctl": f'''standalone_active() {{
    case "$1" in
        ssh.service) [ -f '{tmp_path}/standalone-ssh-active' ] ;;
        sshd.service)
            [ -f '{tmp_path}/standalone-sshd-active' ] ||
                {{ [ ! -f '{tmp_path}/socket-active' ] && [ ! -f '{tmp_path}/socket-failed' ] &&
                   [ ! -f '{tmp_path}/standalone-ssh-active' ] &&
                   [ ! -f '{tmp_path}/no-standalone' ]; }}
            ;;
        *) return 1 ;;
    esac
}}
if [ "$1" = --job-mode=ignore-dependencies ]; then
    echo "systemctl $*" >> '{log}'
    shift
elif [ -f '{tmp_path}/reload-waits-for-boot-unit' ] && {{ [ "$1" = reload ] || [ "$1" = restart ]; }}; then
    exit 1
fi
if [ "$1" = is-active ]; then
    echo "systemctl $*" >> '{log}'
    case "$3" in
        ssh.socket) [ -f '{tmp_path}/socket-active' ] || exit 3 ;;
        ssh.service|sshd.service) standalone_active "$3" || exit 3 ;;
        *) exit 4 ;;
    esac
    exit $?
fi
if [ "$1" = show ]; then
    echo "systemctl $*" >> '{log}'
    case "$3:$5" in
        LoadState:ssh.socket)
            if [ -f '{tmp_path}/socket-configured' ] || [ -f '{tmp_path}/socket-active' ]; then echo loaded; else echo not-found; fi
            ;;
        Listen:ssh.socket)
            if [ -f '{tmp_path}/socket-listen' ]; then cat '{tmp_path}/socket-listen'; else echo '[::]:22 (Stream)'; fi
            ;;
        BindToDevice:ssh.socket)
            if [ -f '{tmp_path}/socket-device' ]; then cat '{tmp_path}/socket-device'; else echo; fi
            ;;
        Accept:ssh.socket)
            if [ -f '{tmp_path}/socket-accept' ]; then echo yes; else echo no; fi
            ;;
        Triggers:ssh.socket)
            [ ! -f '{tmp_path}/triggers-query-fails' ] || exit 1
            if [ -f '{tmp_path}/socket-target' ]; then cat '{tmp_path}/socket-target'; else echo ssh.service; fi
            ;;
        ExecStart:*.service)
            [ ! -f '{tmp_path}/execstart-query-fails' ] || exit 1
            options=-D
            if [ -f '{tmp_path}/start-options' ]; then options=$(cat '{tmp_path}/start-options'); fi
            program=/usr/sbin/sshd
            if [ -f '{tmp_path}/start-program' ]; then program=$(cat '{tmp_path}/start-program'); fi
            echo "{{ path=$program ; argv[]=$program $options ; ignore_errors=no ; }}"
            ;;
        Environment:*.service|PassEnvironment:*.service)
            [ ! -f '{tmp_path}/'"$3" ] || cat '{tmp_path}/'"$3"
            ;;
        EnvironmentFiles:*.service)
            [ ! -f '{tmp_path}/ssh-environment-file' ] || echo '/etc/default/ssh (ignore_errors=yes)'
            ;;
        MainPID:*.service)
            if [ -f '{tmp_path}/pid-'"$5" ]; then cat '{tmp_path}/pid-'"$5"; else echo 120; fi
            ;;
        KillMode:*.service)
            if [ -f '{tmp_path}/kill-mode-sticky' ] && [ -f '{tmp_path}/kill-mode-at-restart' ]; then echo process
            elif [ -f '{tmp_path}/kill-mode-changes' ] && [ -f '{conf}' ]; then echo control-group
            elif [ -f '{tmp_path}/kill-mode-loaded' ] && [ ! -f '{tmp_path}/kill-mode-locked' ]; then echo process
            elif [ -f '{tmp_path}/kill-mode' ]; then cat '{tmp_path}/kill-mode'
            else echo process; fi
            ;;
        ActiveState:ssh.socket)
            if [ -f '{tmp_path}/socket-failed' ]; then echo failed
            elif [ -f '{tmp_path}/socket-active' ]; then echo active
            else echo inactive; fi
            ;;
        ActiveState:*.service)
            if [ -f '{tmp_path}/state-'"$5" ]; then cat '{tmp_path}/state-'"$5"; exit; fi
            if [ -f '{tmp_path}/service-query-fails' ]; then
                if [ -f '{tmp_path}/start-during-apply' ] && [ -f '{conf}' ]; then
                    cp '{conf}' '{tmp_path}/loaded-configuration'
                    touch '{tmp_path}/service-active'
                fi
                exit 1
            fi
            if [ -f '{tmp_path}/service-active' ] || [ -f '{tmp_path}/active-'"$5" ] || standalone_active "$5"; then
                echo active
            else
                echo inactive
            fi
            ;;
        Id:*.service)
            if [ -f '{tmp_path}/service-alias' ] && [ "$5" = sshd.service ]; then
                echo ssh.service
            else
                echo "$5"
            fi
            ;;
        *) exit 1 ;;
    esac
    exit $?
fi
case "$1" in
    daemon-reload)
        echo "$*" >> '{log}'
        rm -f '{tmp_path}/kill-mode-loaded'
        [ ! -f '{tmp_path}/start-options-on-disk' ] || mv '{tmp_path}/start-options-on-disk' '{tmp_path}/start-options'
        if grep -qsx KillMode=process '{tmp_path}'/run/systemd/system/*.service.d/*.conf; then
            touch '{tmp_path}/kill-mode-loaded'
        fi
        exit ;;
    stop)
        echo "$*" >> '{log}'
        echo inactive > '{tmp_path}/state-'"$2"
        exit ;;
    reset-failed)
        echo "$*" >> '{log}'
        rm -f '{tmp_path}/starts' '{tmp_path}/state-'"$2"
        [ "${3:-}" != ssh.socket ] || rm -f '{tmp_path}/socket-failed'
        exit ;;
    start)
        echo "$*" >> '{log}'
        [ "$2" = ssh.socket ] && [ ! -f '{tmp_path}/socket-start-fails' ] || exit 1
        touch '{tmp_path}/socket-active'
        exit ;;
    restart)
        echo "$*" >> '{log}'
        systemctl show -p KillMode --value "$2" > '{tmp_path}/kill-mode-at-restart'
        echo start >> '{tmp_path}/starts'
        if [ "$(wc -l < '{tmp_path}/starts')" -gt 5 ]; then
            rm -f '{tmp_path}/socket-active'
            touch '{tmp_path}/socket-failed'
            exit 1
        fi
        if [ -f '{tmp_path}/port-in-use' ]; then
            rmdir '{tmp_path}/run/sshd'
            echo failed > '{tmp_path}/state-'"$2"
            exit 1
        fi
        if [ -f '{tmp_path}/restart-inactive' ]; then
            echo inactive > '{tmp_path}/state-'"$2"
            exit 0
        fi
        if [ -f '{tmp_path}/start-fails' ]; then
            echo activating > '{tmp_path}/state-'"$2"
            exit 0
        fi
        if [ -f '{tmp_path}/recover' ] || [ -f '{tmp_path}/reload-kills-sshd' ] ||
           [ -f '{tmp_path}/recover-service' ]; then
            echo active > '{tmp_path}/state-'"$2"
        fi ;;
    reload)
        echo "reload $*" >> '{log}'
        if [ -f '{tmp_path}/socket-active' ] && [ -f '{tmp_path}/reload-kills-sshd' ]; then
            echo failed > '{tmp_path}/state-'"$2"
            exit 1
        fi
        if [ -f '{tmp_path}/reload-kills-sshd' ]; then
            touch '{tmp_path}/dies-after-reload'
            exit 0
        fi ;;
    *) exit 1 ;;
esac
[ ! -f '{tmp_path}/reload-fails' ] && [ ! -f '{tmp_path}/reload-fails-'"$2" ] || exit 1
case "$2" in *.service) unit=$2 ;; *) unit=$2.service ;; esac
if [ -f '{conf}' ]; then
    [ ! -f '{tmp_path}/reload-with-conf-fails-'"$unit" ] || exit 1
    cp '{conf}' '{tmp_path}/loaded-'"$unit"
else
    [ ! -f '{tmp_path}/reload-without-conf-fails-'"$unit" ] || exit 1
    rm -f '{tmp_path}/loaded-configuration' '{tmp_path}/loaded-'"$unit"
fi
''',
        "nohup": f'''echo watchdog >> '{log}'
touch '{tmp_path}/watchdog'
if [ -f '{tmp_path}/automatic-rollback' ]; then
    timeout 5 "$@"
    printf '%s\\n' "$?" > '{tmp_path}/done'
fi
''',
        "systemd-run": "exit 1\n",
        "getent": f"""if [ "$2" = root ] && [ -d '{tmp_path}/roothome' ]; then
    echo 'root:x:0:0::{tmp_path}/roothome:/bin/sh'
else
    echo 'deck:x:1000:1000::{home}:/bin/sh'
fi
""",
        "runuser": 'shift 3\nexec "$@"\n',
        "ssh-keygen": "exit 0\n",
        "sleep": f'''if [ "$1" = 1 ] && [ -f '{tmp_path}/dies-after-reload' ]; then
    echo failed > '{tmp_path}/state-sshd.service'
    rm -f '{tmp_path}/dies-after-reload'
    [ ! -f '{tmp_path}/needs-runtime' ] || rmdir '{tmp_path}/run/sshd'
fi
if [ "$1" = 10 ]; then
    echo retry >> '{tmp_path}/retries'
    if [ -f '{tmp_path}/recover' ] && [ "$(wc -l < '{tmp_path}/retries')" = 5 ]; then
        rm -f '{tmp_path}/restart-inactive'
    fi
fi
''',
        "rm": f'''for file do
    if [ "$file" = '{conf}' ] && [ -f '{tmp_path}/delete-fails' ]; then
        echo 'cannot remove configuration' >&2
        exit 1
    fi
done
exec /bin/rm "$@"
''',
    }
    bin_dir = stubs(tmp_path, tools)
    path = f"{bin_dir}:/usr/bin:/bin"
    sd = tmp_path / "sd"
    sd.mkdir()
    helper = helper_copy(tmp_path, path=path, sdmark=sd)

    def run(op, *args, user="deck", sudo_user=None):
        env = {"PATH": path, "LC_ALL": "C"}
        if sudo_user: env["SUDO_USER"] = sudo_user
        return subprocess.run([SH, str(helper), "ssh-hardening", op, user, *args], env=env,
                              capture_output=True, text=True, timeout=10, check=False)

    return run, conf, home, log


@pytest.mark.parametrize("user,root", [("deck", "no"), ("root", "prohibit-password")])
def test_apply_validate_reload_confirm_and_off(server, user, root):
    run, conf, _, log = server
    result = run("apply", TOKEN, user=user)
    assert result.returncode == 0, result.stderr
    wait_for(log.parent / "watchdog")
    pending = run("status", user=user)
    assert "@@hardened=no" in pending.stdout and "@@managed=yes" in pending.stdout
    assert conf.read_text() == f"PasswordAuthentication no\nPermitRootLogin {root}\nKbdInteractiveAuthentication no\nMaxAuthTries 3\n"
    lines = log.read_text().splitlines()
    assert lines.index("sshd -t") < next(i for i, line in enumerate(lines) if line.startswith("reload "))
    assert lines.count("sshd -t") == 2
    assert "watchdog" in lines
    assert run("confirm", TOKEN, user=user).returncode == 0
    assert "@@hardened=yes" in run("status", user=user).stdout
    assert run("expire", TOKEN, user=user).returncode == 0
    assert conf.exists()
    assert run("off", user=user).returncode == 0
    assert not conf.exists()
    assert "@@hardened=no" in run("status", user=user).stdout


@pytest.mark.parametrize("failure", ["invalid", "ignored", "reload-fails"])
def test_apply_failure_preserves_foreign_file(server, tmp_path, failure):
    run, conf, _, log = server
    other = tmp_path / "etc/ssh/sshd_config"
    other.parent.mkdir(parents=True)
    other.write_text("# bleibt\n")
    (tmp_path / failure).touch()
    result = run("apply", TOKEN)
    assert result.returncode != 0
    assert "shield-root:" in result.stderr, "ein Fehlschlag nennt den Grund"
    pending = tmp_path / "run/nodvard-shield-ssh/pending"
    if failure == "reload-fails":
        assert not conf.exists()
        assert pending.read_text().strip() == TOKEN
        status = run("status")
        assert "@@managed=yes" in status.stdout
        assert "@@reload=pending" in status.stdout
    else:
        assert not conf.exists()
        assert not pending.exists()
    assert other.read_text() == "# bleibt\n"
    if failure == "invalid":
        assert log.read_text().splitlines().count("sshd -t") == 3


def test_failed_off_restores_confirmed_change(server, tmp_path):
    run, conf, _, _ = server
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    original = conf.read_text()
    fail = tmp_path / "reload-without-conf-fails-sshd.service"
    fail.touch()
    result = run("off")
    assert result.returncode != 0
    assert "@@hardened=no" not in result.stdout
    assert conf.read_text() == original
    status = run("status")
    assert "@@managed=yes" in status.stdout
    assert "@@hardened=yes" in status.stdout
    assert not (tmp_path / "run/nodvard-shield-ssh/pending").exists()
    fail.unlink()
    assert run("off").returncode == 0
    assert not conf.exists()
    status = run("status")
    assert "@@hardened=no" in status.stdout
    assert "@@managed=yes" not in status.stdout


@pytest.mark.parametrize("op", ["apply", "off", "rollback", "expire"])
def test_missing_sshd_runtime_directory_is_created(server, tmp_path, op):
    run, conf, _, log = server
    runtime = tmp_path / "run/sshd"
    (tmp_path / "needs-runtime").touch()
    if op != "apply":
        assert run("apply", TOKEN).returncode == 0
        runtime.rmdir()
    assert not runtime.exists()
    result = run(op, *([] if op == "off" else [TOKEN]))
    assert result.returncode == 0, result.stderr
    assert runtime.is_dir() and runtime.stat().st_mode & 0o777 == 0o755
    assert conf.exists() is (op == "apply")
    assert not any("restart" in line or "start " in line for line in log.read_text().splitlines())


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("op", ["off", "rollback", "expire"])
def test_socket_activation_restarts_only_a_running_service(server, tmp_path, active, op):
    run, conf, _, log = server
    (tmp_path / "socket-active").touch()
    if active:
        (tmp_path / "service-active").touch()
    assert run("apply", TOKEN).returncode == 0
    result = run(op, *([] if op == "off" else [TOKEN]))
    assert result.returncode == 0, result.stderr
    assert not conf.exists()
    calls = log.read_text().splitlines()
    assert "systemctl is-active --quiet ssh.socket" in calls
    actions = [line for line in calls if line.startswith(("reload ", "reset-failed ", "restart ", "start "))]
    assert actions == (["reset-failed ssh.service", "restart ssh.service"] * 2 if active else [])
    for index, call in enumerate(calls):
        if call.startswith("restart "):
            assert "sshd -t" in calls[:index]


def test_socket_survives_twelve_hardenings_and_removals(server, tmp_path):
    run, conf, _, log = server
    for flag in ("socket-active", "service-active", "reload-kills-sshd"):
        (tmp_path / flag).touch()
    for _ in range(12):
        assert run("apply", TOKEN).returncode == 0
        assert run("confirm", TOKEN).returncode == 0
        assert run("off").returncode == 0
        assert (tmp_path / "socket-active").exists()
    assert log.read_text().splitlines().count("restart ssh.service") == 24
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("op", ["rollback", "off", "expire", "boot-revert"])
@pytest.mark.parametrize("connect", [False, True])
def test_recovery_after_failed_socket_start(server, tmp_path, op, connect):
    run, conf, _, log = server
    for flag in ("socket-active", "service-active", "start-fails"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode != 0
    assert (tmp_path / "state-ssh.service").read_text().strip() == "activating"
    assert "@@reload=pending" in run("status").stdout
    (tmp_path / "start-fails").unlink()
    (tmp_path / "recover-service").touch()
    if connect:
        (tmp_path / "socket-active").unlink()
        (tmp_path / "socket-failed").touch()
        (tmp_path / "socket-configured").touch()
        (tmp_path / "state-ssh.service").write_text("failed\n")
    if op == "boot-revert":
        _reboot(tmp_path)
    before = len(log.read_text().splitlines())
    result = run(op, *([TOKEN] if op in ("rollback", "expire") else []))
    assert result.returncode == 0, result.stderr
    assert "@@socket=inactive" not in result.stdout
    calls = log.read_text().splitlines()[before:]
    if connect:
        assert "stop ssh.service" not in calls
        assert calls.index("sshd -t") < calls.index("reset-failed ssh.service ssh.socket")
        assert calls.index("reset-failed ssh.service ssh.socket") < calls.index("start ssh.socket")
        assert calls.index("start ssh.socket") < calls.index("restart ssh.service")
    assert (tmp_path / "socket-active").exists()
    assert (tmp_path / "state-ssh.service").read_text().strip() == "active"
    _assert_no_hardening_files(conf, tmp_path)
    assert "@@managed=yes" not in run("status").stdout


@pytest.mark.parametrize("op", ["apply", "off", "rollback"])
@pytest.mark.parametrize("options", ["", "-o Unknown=yes"], ids=["runtime directory", "start options"])
def test_reload_succeeds_but_sshd_dies(server, tmp_path, op, options):
    """Mit dem Dienst räumt systemd auch /run/sshd ab. Läuft SSH nicht mehr, darf keine Prüfung den Neustart verhindern."""
    run, conf, _, log = server
    (tmp_path / "needs-runtime").touch()
    defaults = tmp_path / "etc/default/ssh"
    defaults.parent.mkdir(parents=True)
    defaults.write_text(f'SSHD_OPTS="{options}"\n')
    if op != "apply":
        assert run("apply", TOKEN).returncode == 0
    if op == "off":
        assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "reload-kills-sshd").touch()
    result = run(op, *([] if op == "off" else [TOKEN]))
    assert result.returncode == (1 if op == "apply" else 0)
    assert "restart sshd.service" in log.read_text().splitlines()
    assert (tmp_path / "state-sshd.service").read_text().strip() == "active"
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("recover", [False, True])
def test_expire_retries_inactive_restart(server, tmp_path, recover):
    run, conf, _, log = server
    for flag in ("socket-active", "service-active", "restart-inactive"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode != 0
    assert run("off").returncode != 0
    assert "@@reload=pending" in run("status").stdout
    if recover:
        (tmp_path / "recover").touch()
    before = len(log.read_text().splitlines())
    result = run("expire", TOKEN)
    assert (tmp_path / "retries").read_text().splitlines() == ["retry"] * 5
    assert log.read_text().splitlines()[before:].count("restart ssh.service") == 6
    if recover:
        assert result.returncode == 0
        _assert_no_hardening_files(conf, tmp_path)
    else:
        assert result.returncode != 0
        assert "@@reload=pending" in run("status").stdout


def test_socket_apply_refuses_to_restart_when_sshd_is_disabled(server, tmp_path):
    run, conf, _, log = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "service-active").touch()
    disabled = conf.parent.parent / "sshd_not_to_be_run"
    disabled.parent.mkdir(parents=True)
    disabled.touch()

    result = run("apply", TOKEN)

    assert result.returncode != 0
    assert "cannot verify SSH service" in result.stderr
    assert "@@pending=yes" not in result.stdout
    assert disabled.exists() and not conf.parent.exists()
    _assert_no_hardening_files(conf, tmp_path)
    assert "restart " not in log.read_text()
    assert run("rollback", TOKEN).returncode == 0
    assert "restart " not in log.read_text()

    disabled.unlink()
    assert run("apply", TOKEN).returncode == 0
    assert conf.exists()
    assert "restart ssh.service" in log.read_text().splitlines()


@pytest.mark.parametrize("op", ["off", "rollback", "expire"])
@pytest.mark.parametrize(("block", "text"), [
    ("ssh/sshd_not_to_be_run", ""),
    ("default/ssh", 'SSHD_OPTS="-o Unknown=yes"\n'),
    ("default/ssh", "\tSSHD_OPTS\t= -o Unknown=yes\n"),
    # Für systemd gehört ein Kommentar hinter dem Wert zu den Optionen.
    ("default/ssh", 'SSHD_OPTS="-4" # Unknown\n'),
    ("../start-options", "-D $SSHD_OPTS -o Unknown=yes"),
    ("../start-program", "/usr/sbin/sshd-missing"),
], ids=["disabled", "options", "unquoted", "comment", "start command", "program"])
def test_removal_keeps_ssh_running_if_it_could_not_start_again(server, tmp_path, block, text, op):
    """Mit Startsperre, falschem Startbefehl oder falschen Startoptionen bliebe SSH nach einem Neustart aus."""
    run, conf, _, log = server
    for flag in ("socket-active", "service-active", "recover-service"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode == 0
    if op == "off":
        assert run("confirm", TOKEN).returncode == 0
    blocker = tmp_path / "etc" / block
    blocker.parent.mkdir(exist_ok=True)
    blocker.write_text(text)
    before = len(log.read_text().splitlines())
    args = [] if op == "off" else [TOKEN]

    result = run(op, *args)

    assert result.returncode != 0
    assert "sshd_not_to_be_run, SSHD_OPTS or ExecStart blocks SSH" in result.stderr
    assert not any(line.startswith(("restart ", "stop ")) for line in log.read_text().splitlines()[before:])
    assert conf.exists() == (op == "off")
    assert "@@managed=yes" in run("status").stdout

    blocker.unlink()
    assert run(op, *args).returncode == 0
    _assert_no_hardening_files(conf, tmp_path)


def test_removal_checks_the_start_command_after_reloading_units(server, tmp_path):
    """Für KillMode=process lädt das Skript die Dienstdateien neu. Eine kaputte wirkt erst danach."""
    run, conf, _, log = server
    for flag in ("socket-active", "service-active", "recover-service"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "kill-mode").write_text("control-group")
    (tmp_path / "start-options-on-disk").write_text("-D -o Unknown=yes")
    before = len(log.read_text().splitlines())

    result = run("off")

    assert result.returncode != 0
    assert "ExecStart blocks SSH" in result.stderr
    assert not any(line.startswith(("restart ", "stop ")) for line in log.read_text().splitlines()[before:])
    assert conf.exists()
    assert not (tmp_path / "run/systemd/system/ssh.service.d").exists()


@pytest.mark.parametrize(("path", "text"), [
    ("default/ssh", '# nur IPv4\nSSHD_OPTS="-4"\n'),
    ("default/ssh", "SSHD_OPTS=-4\n"),
    ("default/ssh", "SSHD_OPTS='-o Unknown=yes'\nSSHD_OPTS='-4'\r\n"),
    ("../start-options", "-D -4 $SSHD_OPTS"),
], ids=["quoted", "unquoted", "last line", "start command"])
def test_removal_restarts_ssh_with_changed_valid_options(server, tmp_path, path, text):
    """Gelesen wird wie bei systemd: ohne Shell, die letzte Zeile gilt."""
    run, conf, _, log = server
    for flag in ("socket-active", "service-active", "recover-service"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    changed = tmp_path / "etc" / path
    changed.parent.mkdir(exist_ok=True)
    changed.write_text(text)

    result = run("off")

    assert result.returncode == 0, result.stderr
    assert "sshd -t -D -4" in log.read_text().splitlines()
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("mode", ["control-group", "mixed"])
def test_unsafe_kill_mode_blocks_apply(server, tmp_path, mode):
    run, conf, _, log = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "service-active").touch()
    (tmp_path / "kill-mode").write_text(mode)
    result = run("apply", TOKEN)
    assert result.returncode != 0
    assert "@@unsafe-kill-mode=yes" in result.stdout
    assert not conf.parent.exists()
    _assert_no_hardening_files(conf, tmp_path)
    assert "restart " not in log.read_text()


@pytest.mark.parametrize("op", ["off", "rollback", "expire", "boot-revert"])
@pytest.mark.parametrize("mode", ["control-group", "mixed"])
def test_removal_keeps_open_sessions_with_any_kill_mode(server, tmp_path, mode, op):
    """Nur KillMode=process lässt offene Sitzungen einen Neustart überleben. Für dessen Dauer setzt das Skript es selbst."""
    run, conf, _, log = server
    for flag in ("socket-active", "service-active", "recover-service"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode == 0
    if op == "off":
        assert run("confirm", TOKEN).returncode == 0
    elif op == "boot-revert":
        _reboot(tmp_path)
    loaded = tmp_path / "loaded-ssh.service"
    assert loaded.exists()
    (tmp_path / "kill-mode").write_text(mode)
    before = len(log.read_text().splitlines())

    result = run(op, *([TOKEN] if op in ("rollback", "expire") else []))

    assert result.returncode == 0, result.stderr
    assert "@@unsafe-kill-mode=yes" not in result.stdout
    calls = [line for line in log.read_text().splitlines()[before:] if line in ("daemon-reload", "restart ssh.service")]
    assert calls == ["daemon-reload", "restart ssh.service", "daemon-reload"]
    assert (tmp_path / "kill-mode-at-restart").read_text().strip() == "process"
    assert not (tmp_path / "run/systemd/system/ssh.service.d").exists()
    assert (tmp_path / "socket-active").exists()
    assert (tmp_path / "state-ssh.service").read_text().strip() == "active"
    assert not loaded.exists()
    _assert_no_hardening_files(conf, tmp_path)
    assert "@@managed=yes" not in run("status").stdout


def test_boot_revert_leaves_inactive_units_alone(server, tmp_path):
    run, conf, _, log = server
    (tmp_path / "socket-active").touch()
    assert run("apply", TOKEN).returncode == 0
    _reboot(tmp_path)
    (tmp_path / "socket-active").unlink()
    (tmp_path / "socket-configured").touch()
    (tmp_path / "no-standalone").touch()
    assert run("boot-revert").returncode == 0
    assert not any(line.startswith(("start ", "restart ", "reload ")) for line in log.read_text().splitlines())
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("failure", ["service-query-fails", "later-query-fails"])
def test_socket_service_query_failure_blocks_apply(server, tmp_path, failure):
    run, conf, _, log = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "service-active").touch()
    (tmp_path / failure).touch()
    result = run("apply", TOKEN)
    assert result.returncode != 0
    assert "@@pending=yes" not in result.stdout
    if failure == "service-query-fails":
        _assert_no_hardening_files(conf, tmp_path)
        assert not conf.parent.exists()
    else:
        assert not conf.exists()
        assert "@@reload=pending" in run("status").stdout
    assert not any(line.startswith("reload ") for line in log.read_text().splitlines())


def test_rejected_hardening_stays_removed_when_service_query_fails(server, tmp_path):
    run, conf, _, _ = server
    for flag in ("socket-active", "service-active", "match-block", "later-query-fails"):
        (tmp_path / flag).touch()

    result = run("apply", TOKEN)

    assert result.returncode != 0
    assert "validation failed" in result.stderr
    assert not conf.exists()
    result = run("expire", TOKEN)
    assert result.returncode != 0
    assert not conf.exists()


@pytest.mark.parametrize("op", ["off", "rollback", "expire"])
def test_removal_keeps_its_socket_target_when_another_service_starts(server, tmp_path, op):
    run, conf, _, log = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "socket-target").write_text("sshd-custom.service\n")
    (tmp_path / "service-active").touch()
    assert run("apply", TOKEN).returncode == 0
    if op == "off":
        assert run("confirm", TOKEN).returncode == 0
        _reboot(tmp_path)
        (tmp_path / "socket-target").write_text("ssh.service\n")
        (tmp_path / "service-active").unlink()
        (tmp_path / "active-sshd-custom.service").touch()
    (tmp_path / "standalone-sshd-active").touch()

    result = run(op, *([] if op == "off" else [TOKEN]))

    assert result.returncode == 0, result.stderr
    _assert_no_hardening_files(conf, tmp_path)
    second = "reload reload sshd-custom.service" if op == "off" else "restart sshd-custom.service"
    expected = ["restart sshd-custom.service", second, "reload reload sshd.service"]
    assert [line for line in log.read_text().splitlines() if line.startswith(("reload ", "restart "))] == expected


def test_rollback_waits_for_reload_if_service_started_during_apply(server, tmp_path):
    run, conf, _, _ = server
    for flag in ("socket-active", "later-query-fails", "start-during-apply"):
        (tmp_path / flag).touch()

    assert run("apply", TOKEN).returncode != 0
    assert not conf.exists()
    loaded = tmp_path / "loaded-configuration"
    assert "PasswordAuthentication no" in loaded.read_text()

    result = run("rollback", TOKEN)
    assert result.returncode != 0
    assert "@@rollback=yes" not in result.stdout
    assert loaded.exists()
    status = run("status").stdout
    assert all(marker in status.splitlines() for marker in ("@@unconfirmed=yes", "@@reload=pending", "@@managed=yes"))

    (tmp_path / "service-query-fails").unlink()
    result = run("rollback", TOKEN)
    assert result.returncode == 0, result.stderr
    assert "@@rollback=yes" in result.stdout
    assert not loaded.exists()
    _assert_no_hardening_files(conf, tmp_path)


def _assert_no_hardening_files(conf, tmp_path):
    assert not conf.exists()
    assert not (tmp_path / "run/nodvard-shield-ssh/pending").exists()
    assert not (tmp_path / "etc/ssh/nodvard-haertung.pending").exists()
    assert not (tmp_path / "etc/ssh/nodvard-haertung.reload-target").exists()
    units = tmp_path / "etc/systemd/system"
    assert not (units / "nodvard-ssh-revert.service").exists()
    assert not (units / "multi-user.target.wants/nodvard-ssh-revert.service").is_symlink()


@pytest.mark.parametrize("standalone", ["ssh", "sshd"])
@pytest.mark.parametrize("socket_service_active", [False, True])
def test_additional_active_ssh_service_blocks_socket_apply(server, tmp_path, standalone, socket_service_active):
    run, conf, _, log = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "socket-target").write_text("sshd-custom.service\n")
    (tmp_path / f"standalone-{standalone}-active").touch()
    if socket_service_active:
        (tmp_path / "service-active").touch()

    result = run("apply", TOKEN)

    assert result.returncode != 0
    assert "@@pending=yes" not in result.stdout
    _assert_no_hardening_files(conf, tmp_path)
    assert not conf.parent.exists()
    assert not any(line.startswith("reload ") for line in log.read_text().splitlines())


def test_socket_service_alias_does_not_count_as_another_service(server, tmp_path):
    run, _, _, log = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "socket-target").write_text("ssh.service\n")
    (tmp_path / "service-active").touch()
    (tmp_path / "standalone-ssh-active").touch()
    (tmp_path / "standalone-sshd-active").touch()
    (tmp_path / "service-alias").touch()

    result = run("apply", TOKEN)

    assert result.returncode == 0, result.stderr
    assert [line for line in log.read_text().splitlines() if line.startswith(("reload ", "restart "))] == ["restart ssh.service"]


@pytest.mark.parametrize("aliases", [False, True])
def test_standalone_apply_requires_one_ssh_service(server, tmp_path, aliases):
    run, conf, _, log = server
    (tmp_path / "standalone-ssh-active").touch()
    (tmp_path / "standalone-sshd-active").touch()
    if aliases:
        (tmp_path / "service-alias").touch()

    result = run("apply", TOKEN)

    if aliases:
        assert result.returncode == 0, result.stderr
        assert "@@pending=yes" in result.stdout
    else:
        assert result.returncode != 0
        assert "@@pending=yes" not in result.stdout
        _assert_no_hardening_files(conf, tmp_path)
        assert not any(line.startswith("reload ") for line in log.read_text().splitlines())


def test_socket_activation_reloads_its_configured_service(server, tmp_path):
    run, _, _, log = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "socket-target").write_text("sshd-custom.service\n")
    (tmp_path / "service-active").touch()
    (tmp_path / "start-options").write_text("-D $SSHD_OPTS")
    (tmp_path / "ssh-environment-file").touch()
    defaults = tmp_path / "etc/default/ssh"
    defaults.parent.mkdir(parents=True)
    defaults.write_text('# SSH options\nSSHD_OPTS=""\n')
    (tmp_path / "listeners").write_text(
        'LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=120,fd=3),("systemd",pid=1,fd=2))\n'
    )
    result = run("apply", TOKEN)
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    assert [line for line in calls if line.startswith(("reload ", "restart "))] == ["restart sshd-custom.service"]


@pytest.mark.parametrize("socket", [False, True])
@pytest.mark.parametrize("options", ["-D -f /etc/ssh/custom.conf", "-D -o PasswordAuthentication=yes"])
def test_apply_rejects_nonstandard_sshd_options(server, tmp_path, options, socket):
    run, conf, _, log = server
    if socket:
        (tmp_path / "socket-active").touch()
        (tmp_path / "socket-target").write_text("sshd-custom.service\n")
    (tmp_path / "start-options").write_text(options)

    result = run("apply", TOKEN)

    assert result.returncode != 0
    assert "@@pending=yes" not in result.stdout
    _assert_no_hardening_files(conf, tmp_path)
    assert not any(line.startswith("reload ") for line in log.read_text().splitlines())


@pytest.mark.parametrize("socket", [False, True])
@pytest.mark.parametrize("source", ["environment", "running-process"])
def test_apply_rejects_options_outside_execstart(server, tmp_path, source, socket):
    run, conf, _, _ = server
    if socket:
        (tmp_path / "socket-active").touch()
        (tmp_path / "active-ssh.service").touch()
    if source == "environment":
        (tmp_path / "start-options").write_text("-D $SSHD_OPTS")
        (tmp_path / "ssh-environment-file").touch()
        defaults = tmp_path / "etc/default/ssh"
        defaults.parent.mkdir(parents=True)
        defaults.write_text('SSHD_OPTS="-f /etc/ssh/custom.conf"\n')
    else:
        (tmp_path / "proc/120/cmdline").write_bytes(b"sshd: /usr/sbin/sshd -D -f /etc/ssh/custom.conf [listener] 0 of 10-100 startups\0")

    assert run("apply", TOKEN).returncode != 0
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("socket", [False, True])
def test_apply_rejects_a_second_custom_listener(server, tmp_path, socket):
    run, conf, _, _ = server
    if socket:
        (tmp_path / "socket-active").touch()
        (tmp_path / "socket-target").write_text("sshd-custom.service\n")
        (tmp_path / "active-sshd-custom.service").touch()
    (tmp_path / "listeners").write_text(
        'LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=120,fd=3),("systemd",pid=1,fd=2))\n'
        'LISTEN 0 128 0.0.0.0:2222 0.0.0.0:* users:(("sshd",pid=121,fd=3))\n'
    )

    result = run("apply", TOKEN)

    assert result.returncode != 0
    assert "@@pending=yes" not in result.stdout
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("listener_parent,session_parent,session_uids,other_exe,allowed", [
    pytest.param(121, 120, (0, 0), None, True, id="privilege-separated"),
    pytest.param(120, 120, (0, 0), None, True, id="direct-parent"),
    pytest.param(121, 120, (1000, 0), None, False, id="parent-real-uid"),
    pytest.param(121, 120, (0, 1000), None, False, id="parent-effective-uid"),
    pytest.param(121, 120, (0, 0), 121, False, id="parent-executable"),
    pytest.param(121, 1, (0, 0), None, False, id="parent-outside-service"),
    pytest.param(121, 120, (0, 0), 122, False, id="listener-executable"),
])
def test_apply_checks_ssh_session_listener(
    server, tmp_path, listener_parent, session_parent, session_uids, other_exe, allowed,
):
    run, conf, _, log = server
    process = tmp_path / "proc"
    main_exe = process / "120/exe"
    main_exe.touch()
    for pid, parent, (uid, euid) in ((121, session_parent, session_uids), (122, listener_parent, (1000, 1000))):
        directory = process / str(pid)
        directory.mkdir()
        exe = directory / "exe"
        if pid == other_exe:
            exe.touch()
        else:
            exe.hardlink_to(main_exe)
        (directory / "status").write_text(f"PPid:\t{parent}\nUid:\t{uid}\t{euid}\t{uid}\t{uid}\n")
    (tmp_path / "listeners").write_text(
        'LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=120,fd=3))\n'
        'LISTEN 0 128 127.0.0.1:2222 0.0.0.0:* users:(("sshd",pid=122,fd=4))\n'
    )

    result = run("apply", TOKEN)

    if allowed:
        assert result.returncode == 0, result.stderr
        assert "@@pending=yes" in result.stdout.splitlines()
    else:
        assert result.returncode != 0
        assert "cannot verify SSH service" in result.stderr
        assert "@@pending=yes" not in result.stdout.splitlines()
        _assert_no_hardening_files(conf, tmp_path)
        assert not any(line.startswith("reload ") for line in log.read_text().splitlines())


SECOND_SSHD = "sshd: /usr/sbin/sshd -f /etc/ssh/other [listener] 0 of 10-100 startups"


def _add_process(tmp_path, pid, parent, uid, title):
    directory = tmp_path / f"proc/{pid}"
    directory.mkdir(exist_ok=True)
    (directory / "cmdline").write_bytes(title.encode() + b"\0")
    (directory / "status").write_text(f"PPid:\t{parent}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    if pid != 120:
        (directory / "exe").hardlink_to(tmp_path / "proc/120/exe")


@pytest.mark.parametrize(("title", "uid", "child", "allowed"), [
    ("sshd: deck [priv]", 0, True, True),
    ("sshd: root@notty", 0, False, True),
    ("sshd: deck@notty", 1000, False, False),
    (SECOND_SSHD, 0, False, False),
    (SECOND_SSHD, 0, True, False),
    ("/usr/sbin/sshd -D -p 2222", 0, False, False),
], ids=["user", "root", "without root", "second sshd", "session of a second sshd", "unnamed sshd"])
def test_forwarded_port_of_a_session_from_before_a_restart(server, tmp_path, title, uid, child, allowed):
    """Startet der SSH-Dienst neu, bleiben offene Sitzungen bestehen und hängen danach an PID 1."""
    run, conf, _, _ = server
    (tmp_path / "proc/120/exe").touch()
    _add_process(tmp_path, 121, 1, uid, title)
    _add_process(tmp_path, 122, 121, 1000, "sshd: deck@notty")
    (tmp_path / "listeners").write_text(
        'LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=120,fd=3))\n'
        f'LISTEN 0 128 127.0.0.1:9022 0.0.0.0:* users:(("sshd",pid={122 if child else 121},fd=9))\n'
    )

    result = run("apply", TOKEN)

    assert (result.returncode == 0) == allowed, result.stderr
    assert conf.exists() == allowed


def test_confirmation_accepts_a_forwarded_port_after_the_restart(server, tmp_path):
    run, conf, _, _ = server
    for flag in ("socket-active", "service-active", "recover-service"):
        (tmp_path / flag).touch()
    (tmp_path / "proc/120/exe").touch()
    _add_process(tmp_path, 121, 120, 0, "sshd: root@notty")
    (tmp_path / "listeners").write_text(
        'LISTEN 0 4096 *:22 *:* users:(("sshd",pid=120,fd=3),("systemd",pid=1,fd=25))\n'
        'LISTEN 0 128 127.0.0.1:6010 0.0.0.0:* users:(("sshd",pid=121,fd=9))\n'
    )
    assert run("apply", TOKEN).returncode == 0
    _add_process(tmp_path, 130, 1, 0, "sshd: /usr/sbin/sshd -D [listener] 0 of 10-100 startups")
    (tmp_path / "pid-ssh.service").write_text("130\n")
    (tmp_path / "proc/121/status").write_text("PPid:\t1\nUid:\t0\t0\t0\t0\n")
    listeners = (tmp_path / "listeners").read_text()
    (tmp_path / "listeners").write_text(listeners.replace("pid=120", "pid=130"))

    result = run("confirm", TOKEN)

    assert result.returncode == 0, result.stderr
    assert conf.exists()


@pytest.mark.parametrize("old_active", [False, True])
def test_off_reloads_the_changed_socket_target_before_clearing_state(server, tmp_path, old_active):
    run, conf, _, _ = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "socket-target").write_text("sshd-old.service\n")
    if old_active:
        (tmp_path / "active-sshd-old.service").touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    hardened = conf.read_bytes()
    old_loaded = tmp_path / "loaded-sshd-old.service"

    (tmp_path / "socket-target").write_text("sshd-new.service\n")
    (tmp_path / "active-sshd-new.service").touch()
    loaded = tmp_path / "loaded-sshd-new.service"
    shutil.copyfile(conf, loaded)
    fail = tmp_path / "reload-fails-sshd-new.service"
    fail.touch()

    result = run("off")

    assert result.returncode != 0
    assert "@@hardened=no" not in result.stdout
    assert "@@managed=yes" in run("status").stdout
    assert loaded.read_bytes() == hardened
    if old_active:
        assert old_loaded.is_file()
        assert old_loaded.read_bytes() == hardened
    fail.unlink()
    assert run("off").returncode == 0
    assert not loaded.exists() and not old_loaded.exists()
    _assert_no_hardening_files(conf, tmp_path)


def test_off_reports_unknown_after_failed_restoration_reload(server, tmp_path):
    run, conf, _, _ = server
    (tmp_path / "socket-active").touch()
    target = tmp_path / "socket-target"
    target.write_text("sshd-old.service\n")
    (tmp_path / "active-sshd-old.service").touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    hardened = conf.read_bytes()
    old_loaded = tmp_path / "loaded-sshd-old.service"
    assert old_loaded.read_bytes() == hardened

    target.write_text("sshd-new.service\n")
    new_active = tmp_path / "active-sshd-new.service"
    new_active.touch()
    (tmp_path / "reload-without-conf-fails-sshd-new.service").touch()
    (tmp_path / "reload-with-conf-fails-sshd-old.service").touch()

    assert run("off").returncode != 0
    assert conf.read_bytes() == hardened
    assert not old_loaded.exists()
    target.write_text("sshd-old.service\n")
    new_active.unlink()
    status = run("status")
    assert status.returncode == 0, status.stderr
    assert {"@@hardened=unknown", "@@managed=yes"} <= set(status.stdout.splitlines())
    assert "@@hardened=yes" not in status.stdout

    assert run("off").returncode == 0
    assert "@@hardened=no" in run("status").stdout
    _assert_no_hardening_files(conf, tmp_path)


def test_off_reloads_the_previous_standalone_service_after_socket_activation(server, tmp_path):
    run, conf, _, _ = server
    (tmp_path / "standalone-sshd-active").touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    old_loaded = tmp_path / "loaded-sshd.service"
    assert old_loaded.read_bytes() == conf.read_bytes()

    (tmp_path / "socket-active").touch()
    (tmp_path / "active-ssh.service").touch()
    new_loaded = tmp_path / "loaded-ssh.service"
    shutil.copyfile(conf, new_loaded)

    result = run("off")

    assert result.returncode == 0, result.stderr
    assert "@@hardened=no" in result.stdout
    assert not old_loaded.exists() and not new_loaded.exists()
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("aliases", [False, True])
def test_off_reloads_the_current_standalone_service(server, tmp_path, aliases):
    run, conf, _, log = server
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    target = tmp_path / "etc/ssh/nodvard-haertung.reload-target"
    assert target.read_text().strip() == "sshd.service"
    (tmp_path / "loaded-sshd.service").unlink()
    (tmp_path / "standalone-ssh-active").touch()
    if aliases:
        (tmp_path / "service-alias").touch()
        (tmp_path / "standalone-sshd-active").touch()
    loaded = tmp_path / "loaded-ssh.service"
    shutil.copyfile(conf, loaded)
    before = len(log.read_text().splitlines())

    result = run("off")

    assert result.returncode == 0, result.stderr
    assert "@@hardened=no" in result.stdout
    assert not loaded.exists()
    assert [line for line in log.read_text().splitlines()[before:] if line.startswith("reload ")] == [
        "reload reload ssh.service",
    ]
    _assert_no_hardening_files(conf, tmp_path)


def test_off_reloads_legacy_standalone_service_and_socket_target(server, tmp_path):
    run, conf, _, _ = server
    (tmp_path / "standalone-sshd-active").touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "etc/ssh/nodvard-haertung.reload-target").unlink()
    (tmp_path / "socket-active").touch()
    (tmp_path / "active-ssh.service").touch()
    old_loaded = tmp_path / "loaded-sshd.service"
    new_loaded = tmp_path / "loaded-ssh.service"
    shutil.copyfile(conf, new_loaded)

    result = run("off")

    assert result.returncode == 0, result.stderr
    assert "@@hardened=no" in result.stdout
    assert not old_loaded.exists() and not new_loaded.exists()
    _assert_no_hardening_files(conf, tmp_path)


def _custom_ssh_service(tmp_path, target, custom):
    if target == "socket":
        (tmp_path / "socket-active").touch()
        (tmp_path / "active-ssh.service").touch()
    else:
        (tmp_path / "standalone-ssh-active").touch()
    if target == "legacy":
        (tmp_path / "etc/ssh/nodvard-haertung.reload-target").unlink()
    (tmp_path / "pid-ssh.service").write_text("121\n")
    cmdline = tmp_path / "proc/121/cmdline"
    cmdline.parent.mkdir()
    for path in ("root", "ns/mnt"):
        current = tmp_path / "proc/self" / path
        current.parent.mkdir(parents=True, exist_ok=True)
        current.touch()
        daemon = cmdline.parent / path
        daemon.parent.mkdir(parents=True, exist_ok=True)
        daemon.hardlink_to(current)
    if target == "socket":
        cmdline.write_bytes(f"/usr/sbin/sshd\0-D\0-f{custom.as_posix()}\0".encode())
    else:
        cmdline.write_bytes(f"sshd: /usr/sbin/sshd -D -f {custom.as_posix()} [listener] 0 of 10-100 startups\0".encode())


@pytest.mark.parametrize("target", ["standalone", "socket", "legacy"])
@pytest.mark.parametrize("include", ["none", "direct", "nested", "independent", "unmatched", "symlink"])
def test_off_reloads_only_services_using_the_managed_configuration(server, tmp_path, target, include):
    run, conf, _, log = server
    (tmp_path / "standalone-sshd-active").touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    custom = tmp_path / "etc/ssh/independent.conf"
    extra = custom.parent / "extra"
    extra.mkdir()
    separate = extra / "separate.conf"
    separate.write_text("Port 2222\n")
    config = {
        "none": "Port 2222\n",
        "direct": f"Include={conf.as_posix()}\n",
        "nested": f'Include "{extra.as_posix()}/*.conf"\n',
        "independent": f'# Include {conf.as_posix()}\niNcLuDe=extra/*.conf "{separate.as_posix()}"\n',
        "unmatched": "Include extra/no-match*.conf\n",
        "symlink": f"Include {separate.as_posix()}\n",
    }[include]
    if include == "nested":
        separate.write_text("Match all\n    Include sshd_config.d/*.conf\n")
    if include == "symlink":
        separate.unlink()
        separate.symlink_to(conf)
    custom.write_text(config)
    _custom_ssh_service(tmp_path, target, custom)
    (tmp_path / "reload-fails-ssh.service").touch()
    before = len(log.read_text().splitlines())

    result = run("off")

    calls = log.read_text().splitlines()[before:]
    needs_reload = include in ("direct", "nested", "symlink")
    action = "restart ssh.service" if target == "socket" else "reload reload ssh.service"
    assert (action in calls) is needs_reload
    assert "reload reload sshd.service" in calls
    if needs_reload:
        assert result.returncode != 0
        assert conf.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert "@@hardened=no" in result.stdout
        _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("change", ["root-file", "included-file", "glob-entry", "unknown-start"])
def test_off_requires_reload_when_loaded_configuration_cannot_be_proven(server, tmp_path, change):
    run, conf, _, _ = server
    (tmp_path / "standalone-sshd-active").touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    custom = conf.parent.parent / "custom.conf"
    extra = custom.parent / "extra"
    extra.mkdir()
    leaf = extra / "leaf.conf"
    custom.write_text("Include extra/*.conf\n" if change != "root-file" else f"Include {conf}\n")
    leaf.write_text(f"Include {conf}\n")
    _custom_ssh_service(tmp_path, "standalone", custom)
    loaded = tmp_path / "loaded-ssh.service"
    shutil.copyfile(conf, loaded)
    if change == "root-file":
        custom.write_text("Port 2222\n")
        newer = custom
    elif change == "included-file":
        leaf.write_text("Port 2222\n")
        newer = leaf
    else:
        leaf.unlink()
        newer = extra
    if change == "unknown-start":
        (tmp_path / "start-time-unavailable").touch()
    else:
        (tmp_path / "newer-configuration").write_text(f"{newer.as_posix()}\n")
    fail = tmp_path / "reload-fails-ssh.service"
    fail.touch()

    result = run("off")

    assert result.returncode != 0
    assert "@@hardened=no" not in result.stdout
    assert loaded.read_bytes() == conf.read_bytes()
    assert (custom.parent / "nodvard-haertung.reload-target").is_file()
    fail.unlink()
    assert run("off").returncode == 0
    assert not loaded.exists()
    _assert_no_hardening_files(conf, tmp_path)


def test_rollback_reloads_a_service_started_during_confirmation(server, tmp_path):
    run, conf, _, _ = server
    (tmp_path / "standalone-sshd-active").touch()
    assert run("apply", TOKEN).returncode == 0
    custom = conf.parent.parent / "custom.conf"
    custom.write_text(f"Include {conf}\n")
    _custom_ssh_service(tmp_path, "standalone", custom)
    loaded = tmp_path / "loaded-ssh.service"
    shutil.copyfile(conf, loaded)
    custom.write_text("Port 2222\n")
    (tmp_path / "newer-configuration").write_text(f"{custom.as_posix()}\n")
    fail = tmp_path / "reload-fails-ssh.service"
    fail.touch()

    result = run("rollback", TOKEN)

    assert result.returncode != 0
    assert "@@rollback=yes" not in result.stdout
    assert not conf.exists() and loaded.exists()
    assert "@@reload=pending" in run("status").stdout
    fail.unlink()
    assert run("rollback", TOKEN).returncode == 0
    assert not loaded.exists()
    _assert_no_hardening_files(conf, tmp_path)


def test_apply_without_systemd_cannot_confirm_a_custom_configuration(server, tmp_path):
    run, conf, _, log = server
    (tmp_path / "sd").rmdir()
    custom = conf.parent.parent / "custom.conf"
    (tmp_path / "proc/120/cmdline").write_bytes(f"/usr/sbin/sshd\0-D\0-f\0{custom}\0".encode())

    assert "@@systemd=no" in run("status").stdout.splitlines()
    result = run("apply", TOKEN)

    assert result.returncode != 0
    assert "cannot verify SSH service" in result.stderr
    assert "@@pending=yes" not in result.stdout
    _assert_no_hardening_files(conf, tmp_path)
    calls = log.read_text().splitlines() if log.exists() else []
    assert not any(line.startswith("service ") for line in calls)


def test_existing_hardening_without_systemd_can_still_be_removed(server, tmp_path):
    run, conf, _, log = server
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "sd").rmdir()

    assert "@@hardened=unknown" in run("status").stdout
    result = run("off")

    assert result.returncode == 0, result.stderr
    assert "@@hardened=no" in result.stdout
    assert "service sshd reload" in log.read_text().splitlines()
    assert not (tmp_path / "loaded-sshd.service").exists()
    _assert_no_hardening_files(conf, tmp_path)


def test_apply_without_socket_or_active_service_leaves_configuration_unchanged(server, tmp_path):
    run, conf, _, log = server
    (tmp_path / "no-standalone").touch()

    result = run("apply", TOKEN)

    assert result.returncode != 0
    assert "cannot verify SSH service" in result.stderr
    _assert_no_hardening_files(conf, tmp_path)
    assert not any(line.startswith("reload ") for line in log.read_text().splitlines())


def test_expire_reloads_saved_service_if_socket_query_fails(server, tmp_path):
    run, conf, _, _ = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "socket-target").write_text("sshd-custom.service\n")
    (tmp_path / "active-sshd-custom.service").touch()
    assert run("apply", TOKEN).returncode == 0
    loaded = tmp_path / "loaded-sshd-custom.service"
    assert loaded.read_bytes() == conf.read_bytes()
    fail = tmp_path / "triggers-query-fails"
    fail.touch()

    result = run("expire", TOKEN)

    assert result.returncode != 0
    assert "@@rollback=yes" not in result.stdout
    assert not conf.exists() and not loaded.exists()
    assert {"@@managed=yes", "@@reload=pending", "@@unconfirmed=yes"} <= set(run("status").stdout.splitlines())
    fail.unlink()
    assert run("off").returncode == 0
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("socket", [False, True])
def test_status_is_unknown_after_service_query_failure(server, tmp_path, socket):
    run, conf, _, _ = server
    if socket:
        (tmp_path / "socket-active").touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "execstart-query-fails").touch()

    result = run("status")

    assert result.returncode == 0, result.stderr
    assert {"@@hardened=unknown", "@@managed=yes"} <= set(result.stdout.splitlines())
    assert "@@hardened=no" not in result.stdout
    assert conf.exists()
    assert run("off").returncode == 0
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("operation", ["confirm", "status", "legacy-status"])
def test_standalone_configuration_change_cannot_be_confirmed(server, tmp_path, operation):
    run, conf, _, _ = server
    assert run("apply", TOKEN).returncode == 0
    if operation != "confirm":
        assert run("confirm", TOKEN).returncode == 0
    if operation == "legacy-status":
        (tmp_path / "etc/ssh/nodvard-haertung.reload-target").unlink()
    (tmp_path / "proc/120/cmdline").write_bytes(
        b"sshd: /usr/sbin/sshd -D -f /etc/ssh/custom.conf [listener] 0 of 10-100 startups\0"
    )

    if operation == "confirm":
        assert run("confirm", TOKEN).returncode != 0
    else:
        status = run("status")
        assert {"@@hardened=unknown", "@@managed=yes"} <= set(status.stdout.splitlines())
    assert conf.exists()


def test_failed_validation_keeps_confirmed_hardening_available_for_retry(server, tmp_path):
    run, conf, _, log = server
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    hardened = conf.read_bytes()
    reloads = sum(line.startswith("reload ") for line in log.read_text().splitlines())
    invalid = tmp_path / "invalid-without-conf"
    invalid.touch()
    result = run("off")
    assert result.returncode != 0
    assert {"@@restored=hardening", "@@reload=skipped"} <= set(result.stdout.splitlines())
    assert "@@restored=yes" not in result.stdout
    assert "@@hardened=no" not in result.stdout
    assert sum(line.startswith("reload ") for line in log.read_text().splitlines()) == reloads
    status = run("status")
    assert "@@managed=yes" in status.stdout and "@@hardened=yes" in status.stdout
    assert conf.read_bytes() == hardened
    invalid.unlink()
    assert run("off").returncode == 0
    assert "@@managed=yes" not in run("status").stdout


@pytest.mark.parametrize("op", ["off", "rollback", "expire"])
def test_failed_validation_leaves_unconfirmed_hardening_removed(server, tmp_path, op):
    run, conf, _, log = server
    original = tmp_path / "etc/ssh/sshd_config"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"# original\nPasswordAuthentication yes\n")
    assert run("apply", TOKEN).returncode == 0
    (tmp_path / "invalid-without-conf").touch()
    before = [line for line in log.read_text().splitlines() if line != "watchdog"]
    result = run(op, *([] if op == "off" else [TOKEN]))
    assert result.returncode != 0
    assert "@@restored=yes" in result.stdout and "@@reload=skipped" in result.stdout
    assert "@@hardened=no" not in result.stdout and "@@rollback=yes" not in result.stdout
    assert "original configuration restored" in result.stderr
    assert not conf.exists()
    assert original.read_bytes() == b"# original\nPasswordAuthentication yes\n"
    after = [line for line in log.read_text().splitlines() if line != "watchdog"]
    assert after == before + ["sshd -t"] * (6 if op == "expire" else 1)
    (tmp_path / "invalid-without-conf").unlink()
    assert run(op, *([] if op == "off" else [TOKEN])).returncode == 0
    assert not conf.exists()


def test_failed_apply_does_not_restore_rejected_hardening(server, tmp_path):
    run, conf, _, _ = server
    (tmp_path / "ignored").touch()
    (tmp_path / "fail-cleanup").touch()
    result = run("apply", TOKEN)
    assert result.returncode != 0
    assert "@@restored=yes" in result.stdout and "@@reload=skipped" in result.stdout
    assert not conf.exists()


@pytest.mark.parametrize("op", ["off", "rollback", "expire"])
def test_failed_removal_keeps_pending_change(server, tmp_path, op):
    run, conf, _, log = server
    assert run("apply", TOKEN).returncode == 0
    wait_for(tmp_path / "watchdog")
    calls = log.read_text()
    (tmp_path / "delete-fails").touch()
    result = run(op, *([] if op == "off" else [TOKEN]))
    assert result.returncode != 0
    assert "@@hardened=no" not in result.stdout
    assert "@@rollback=yes" not in result.stdout
    assert conf.exists()
    assert (tmp_path / "run/nodvard-shield-ssh/pending").read_text().strip() == TOKEN
    assert log.read_text() == calls


def test_failed_apply_cleanup_keeps_pending_change(server, tmp_path):
    run, conf, _, log = server
    (tmp_path / "ignored").touch()
    (tmp_path / "delete-fails").touch()
    result = run("apply", TOKEN)
    assert result.returncode != 0
    assert "@@pending=yes" not in result.stdout
    assert conf.exists()
    assert (tmp_path / "run/nodvard-shield-ssh/pending").read_text().strip() == TOKEN
    assert log.read_text().splitlines().count("sshd -t") == 2


def test_match_block_prevents_confirmation(server, tmp_path):
    run, conf, _, _ = server
    assert run("apply", TOKEN).returncode == 0
    (tmp_path / "match-block").touch()
    result = run("confirm", TOKEN)
    assert result.returncode != 0
    assert "@@hardened=yes" not in result.stdout
    assert "@@hardened=no" in run("status").stdout
    assert conf.exists()
    assert (tmp_path / "run/nodvard-shield-ssh/pending").read_text().strip() == TOKEN


def test_missing_debug_output_prevents_confirmation(server, tmp_path):
    run, _, _, _ = server
    assert run("apply", TOKEN).returncode == 0
    (tmp_path / "silent").touch()
    assert run("confirm", TOKEN).returncode != 0
    assert "@@hardened=no" in run("status").stdout


@pytest.fixture
def openssh_server(server, tmp_path):
    sshd = shutil.which("sshd")
    keygen = shutil.which("ssh-keygen")
    if not sshd or not keygen:
        pytest.skip("braucht OpenSSH-Server und ssh-keygen")
    run, conf, _, _ = server
    key = tmp_path / "host-key"
    subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True,
                   capture_output=True, text=True, timeout=10)
    config = tmp_path / "etc/ssh/sshd_config"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f"HostKey {key}\nUsePAM no\nInclude {conf.parent}/*.conf\n")
    check = subprocess.run([sshd, "-T", "-f", str(config)], check=False, capture_output=True, text=True, timeout=10)
    if "Missing privilege separation directory" in check.stderr:
        pytest.skip(check.stderr.strip())
    assert check.returncode == 0, check.stderr
    stubs(tmp_path, {"sshd": f'exec {shlex.quote(sshd)} -f {shlex.quote(str(config))} "$@"\n'})
    return run, conf, config, sshd


def test_openssh_global_hardening_can_be_confirmed(openssh_server):
    run, conf, _, _ = openssh_server
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    assert "@@hardened=yes" in run("status").stdout
    assert conf.exists()


@pytest.mark.parametrize("operation", ["apply", "confirm", "status"])
@pytest.mark.parametrize("conditional", [
    "mAtCh\tuSeR legacy\npAsSwOrDaUtHeNtIcAtIoN yes\n",
    "Match Address 192.0.2.0/24\nKbdInteractiveAuthentication yes\n",
])
def test_password_match_is_not_reported_as_hardened(openssh_server, tmp_path, operation, conditional):
    run, conf, config, sshd = openssh_server
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text("PasswordAuthentication no\nPermitRootLogin no\nKbdInteractiveAuthentication no\nMaxAuthTries 3\n")
    included = tmp_path / "conditional.conf"
    included.write_text(conditional)
    with config.open("a") as output:
        output.write(f"Include {included}\n")
    global_state = subprocess.run([sshd, "-T", "-f", str(config)], check=True,
                                  capture_output=True, text=True, timeout=10).stdout
    matched_state = subprocess.run([sshd, "-T", "-f", str(config), "-C", "user=legacy,addr=192.0.2.1,host=example"],
                                   check=True, capture_output=True, text=True, timeout=10).stdout
    setting = conditional.splitlines()[1].split()[0].lower()
    assert f"{setting} no\n" in global_state
    assert f"{setting} yes\n" in matched_state
    if operation == "apply":
        conf.unlink()
    elif operation == "confirm":
        state = tmp_path / "run/nodvard-shield-ssh"
        state.mkdir()
        (state / "pending").write_text(TOKEN + "\n")
    result = run(operation, *([] if operation == "status" else [TOKEN]))
    assert "@@hardened=yes" not in result.stdout
    if operation == "status":
        assert "@@hardened=no" in result.stdout
    else:
        assert result.returncode != 0


@pytest.mark.parametrize("op", ["rollback", "expire"])
def test_unconfirmed_change_rolls_back(server, op):
    run, conf, _, log = server
    assert run("apply", TOKEN).returncode == 0
    assert run(op, TOKEN).returncode == 0
    assert not conf.exists()
    assert run("confirm", TOKEN).returncode != 0
    assert sum(line.startswith("reload") for line in log.read_text().splitlines()) == 2


def test_watchdog_rolls_back_without_confirmation(server, tmp_path):
    run, conf, _, log = server
    waiting = tmp_path / "waiting"
    release = tmp_path / "release"
    done = tmp_path / "done"
    (tmp_path / "automatic-rollback").touch()
    stubs(tmp_path, {
        "sleep": f'''[ "$1" = 60 ] || exit 0
printf '%s\\n' "$*" > '{waiting}'
while [ ! -f '{release}' ]; do /bin/sleep 0.05; done
''',
    })
    assert run("apply", TOKEN).returncode == 0
    wait_for(waiting, timeout_s=3)
    assert waiting.read_text().strip() == "60"
    pending = tmp_path / "run/nodvard-shield-ssh/pending"
    assert conf.exists() and pending.read_text().strip() == TOKEN
    release.touch()
    wait_for(done, timeout_s=7)
    assert done.read_text().strip() == "0"
    assert not conf.exists()
    assert not pending.exists()
    assert sum(line.startswith("reload") for line in log.read_text().splitlines()) == 2


def test_old_timer_cannot_remove_new_change(server):
    run, conf, _, _ = server
    assert run("apply", TOKEN).returncode == 0
    assert run("off").returncode == 0
    assert run("apply", "b" * 32).returncode == 0
    assert run("expire", TOKEN).returncode == 0
    assert conf.exists()
    assert run("confirm", "b" * 32).returncode == 0


@pytest.mark.parametrize("newer", [False, True])
def test_rollback_without_matching_pending_is_not_confirmed(server, newer):
    run, conf, _, log = server
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    if newer:
        assert run("off").returncode == 0
        assert run("apply", "b" * 32).returncode == 0
    reloads = sum(line.startswith("reload") for line in log.read_text().splitlines())
    result = run("rollback", TOKEN)
    assert result.returncode != 0
    assert "@@rollback=yes" not in result.stdout
    assert conf.exists()
    assert run("expire", TOKEN).returncode == 0
    assert conf.exists()
    assert sum(line.startswith("reload") for line in log.read_text().splitlines()) == reloads
    if newer:
        assert run("confirm", "b" * 32).returncode == 0


def test_repeated_rollback_is_confirmed_when_file_is_gone(server):
    run, conf, _, log = server
    assert run("apply", TOKEN).returncode == 0
    assert run("rollback", TOKEN).returncode == 0
    result = run("rollback", TOKEN)
    assert result.returncode == 0
    assert "@@rollback=yes" in result.stdout
    assert not conf.exists()
    assert sum(line.startswith("reload") for line in log.read_text().splitlines()) == 2


def test_existing_file_and_wrong_confirmation_are_preserved(server):
    run, conf, _, _ = server
    assert run("apply", TOKEN).returncode == 0
    original = conf.read_text()
    assert run("apply", "b" * 32).returncode != 0
    assert run("confirm", "b" * 32).returncode != 0
    assert conf.read_text() == original


def test_authorized_key_is_checked_and_added_separately_without_duplicates(server):
    run, conf, home, log = server
    assert "@@authorized=no" in run("status", "ssh-ed25519", "AAAA").stdout
    for _ in range(2):
        result = run("add-key", "ssh-ed25519", "AAAA")
        assert result.returncode == 0, result.stderr
    keys = home / ".ssh/authorized_keys"
    assert keys.read_text().count("ssh-ed25519 AAAA") == 1
    assert keys.stat().st_mode & 0o777 == 0o600
    assert keys.parent.stat().st_mode & 0o777 == 0o700
    assert "@@authorized=yes" in run("status", "ssh-ed25519", "AAAA").stdout
    assert not conf.exists() and not log.exists()


def test_key_does_not_follow_symlink(server, tmp_path):
    run, _, home, _ = server
    target = tmp_path / "untouched"
    target.mkdir()
    (home / ".ssh").symlink_to(target, target_is_directory=True)
    assert run("add-key", "ssh-ed25519", "AAAA").returncode != 0
    assert list(target.iterdir()) == []


def test_root_key_follows_cluster_symlink_without_chmod(server, tmp_path):
    run, conf, home, log = server
    (home / ".ssh").mkdir()
    target = tmp_path / "pve-priv-authorized_keys"
    original = "ssh-rsa AAAAcluster admin\n"
    target.write_text(original)
    target.chmod(0o640)
    keys = home / ".ssh/authorized_keys"
    keys.symlink_to(target)
    for command in ("touch", "chmod"):
        stubs(tmp_path, {command: f'''for file do
    [ "$file" != .ssh/authorized_keys ] || exit 1
done
exec /bin/{command} "$@"
'''})
    assert "@@authorized=no" in run("status", "ssh-ed25519", "AAAA", user="root").stdout
    for _ in range(2):
        result = run("add-key", "ssh-ed25519", "AAAA", user="root")
        assert result.returncode == 0, result.stderr
        assert "@@authorized=yes" in result.stdout
    assert keys.is_symlink() and keys.readlink() == target
    assert target.read_text() == original + "\nssh-ed25519 AAAA\n"
    assert target.stat().st_mode & 0o777 == 0o640
    assert "@@authorized=yes" in run("status", "ssh-ed25519", "AAAA", user="root").stdout
    assert not conf.exists() and not log.exists()


def test_key_file_symlink_is_rejected_for_other_users(server, tmp_path):
    run, _, home, _ = server
    (home / ".ssh").mkdir()
    target = tmp_path / "untouched"
    target.write_text("ssh-rsa AAAAold admin\n")
    keys = home / ".ssh/authorized_keys"
    keys.symlink_to(target)
    assert run("add-key", "ssh-ed25519", "AAAA").returncode != 0
    assert keys.is_symlink()
    assert target.read_text() == "ssh-rsa AAAAold admin\n"


@pytest.mark.parametrize("op,args", [("apply", []), ("apply", ["../bad"]), ("off", ["extra"]),
                                     ("anything", []), ("add-key", ["ssh-ed25519", "$(id)"]),
                                     ("status", ["ssh-ed25519"]), ("add-key", ["bad", "AAAA"])])
def test_bad_arguments_do_not_change_ssh(server, op, args):
    run, conf, home, _ = server
    assert run(op, *args).returncode != 0
    assert not conf.exists() and not (home / ".ssh").exists()


def test_sudo_cannot_add_a_key_for_another_user(server):
    run, conf, home, _ = server
    assert run("add-key", "ssh-ed25519", "AAAA", user="root", sudo_user="deck").returncode != 0
    assert not conf.exists() and not (home / ".ssh").exists()


def test_existing_key_options_are_preserved(server):
    run, _, home, _ = server
    (home / ".ssh").mkdir()
    keys = home / ".ssh/authorized_keys"
    original = 'from="10.0.0.1",no-port-forwarding ssh-ed25519 AAAA deck\n'
    keys.write_text(original)
    assert "@@authorized=yes" in run("status", "ssh-ed25519", "AAAA").stdout
    assert run("add-key", "ssh-ed25519", "AAAA").returncode == 0
    assert keys.read_text() == original


def test_configuration_symlink_is_rejected(server, tmp_path):
    run, conf, _, _ = server
    conf.parent.mkdir(parents=True)
    target = tmp_path / "foreign"
    target.write_text("unverändert\n")
    conf.symlink_to(target)
    assert run("apply", TOKEN).returncode != 0
    assert run("off").returncode != 0
    assert target.read_text() == "unverändert\n"


def _root_keys(tmp_path, text):
    keys = tmp_path / "roothome/.ssh/authorized_keys"
    keys.parent.mkdir(parents=True)
    keys.write_text(text)


@pytest.mark.parametrize("keys,root", [
    ('from="10.0.0.1" ssh-ed25519 AAAAadmin nico@pc\n', "prohibit-password"),
    ("# ssh-ed25519 AAAAold\n\n", "no"),
    (None, "no"),
])
def test_root_with_keys_is_not_locked_out_by_other_user(server, tmp_path, keys, root):
    run, conf, home, _ = server
    (tmp_path / "roothome").mkdir()
    if keys is not None:
        _root_keys(tmp_path, keys)
    assert run("add-key", "ssh-ed25519", "AAAA").returncode == 0
    status = run("status")
    assert ("@@root_keys=yes" in status.stdout) == (root != "no")
    assert run("apply", TOKEN).returncode == 0
    assert f"PermitRootLogin {root}\n" in conf.read_text()
    assert run("confirm", TOKEN).returncode == 0
    assert "@@hardened=yes" in run("status").stdout
    assert (home / ".ssh/authorized_keys").read_text().count("ssh-ed25519 AAAA\n") == 1


def test_root_status_does_not_report_root_keys(server, tmp_path):
    run, _, _, _ = server
    _root_keys(tmp_path, "ssh-ed25519 AAAAadmin\n")
    assert "@@root_keys=yes" not in run("status", user="root").stdout


@pytest.mark.parametrize("condition", ["unmanaged", "hardened", "match-block", "silent", "sshd-fails", "invalid-key"])
def test_root_status_leaves_no_files(server, tmp_path, condition):
    run, conf, _, log = server
    if condition != "unmanaged":
        conf.parent.mkdir(parents=True)
        conf.write_text("PasswordAuthentication no\nPermitRootLogin prohibit-password\n"
                        "KbdInteractiveAuthentication no\nMaxAuthTries 3\n")
    if condition in ("match-block", "silent"):
        (tmp_path / condition).touch()
    if condition == "invalid-key":
        stubs(tmp_path, {"ssh-keygen": "exit 1\n"})
    if condition == "sshd-fails":
        stubs(tmp_path, {"sshd": (tmp_path / "bin/sshd").read_text() + "exit 1\n"})
    original = conf.read_bytes() if conf.exists() else None
    for _ in range(2):
        result = run("status", "ssh-ed25519", "AAAA", user="root")
        assert (result.returncode == 0) is (condition != "invalid-key"), result.stderr
        if condition != "invalid-key":
            assert "@@authorized=no" in result.stdout
            assert ("@@hardened=yes" in result.stdout) is (condition == "hardened")
        assert list((tmp_path / "run").iterdir()) == []
        assert (conf.read_bytes() if conf.exists() else None) == original
    calls = log.read_text().splitlines() if log.exists() else []
    expected = [] if condition in ("unmanaged", "invalid-key") else [
        "systemctl is-active --quiet ssh.socket",
        "systemctl show -p ActiveState --value ssh.socket",
        "systemctl is-active --quiet ssh.service",
        "systemctl is-active --quiet sshd.service",
        "systemctl show -p Id --value sshd.service",
        "systemctl show -p ExecStart --value sshd.service",
        "systemctl show -p ActiveState --value sshd.service",
        "systemctl show -p MainPID --value sshd.service",
        "sshd -T -ddd",
    ]
    assert calls == expected * 2


def test_root_status_checks_a_real_key_without_a_file(server, tmp_path):
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        pytest.skip("braucht ssh-keygen")
    run, _, _, _ = server
    key = tmp_path / "deck-key"
    subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True,
                   capture_output=True, text=True, timeout=10)
    stubs(tmp_path, {"ssh-keygen": f'''[ "$*" = '-l -f /dev/stdin' ] || exit 1
exec {shlex.quote(keygen)} "$@"
'''})
    result = run("status", *key.with_suffix(".pub").read_text().split()[:2], user="root")
    assert result.returncode == 0, result.stderr
    assert "@@authorized=no" in result.stdout and "@@hardened=no" in result.stdout
    assert list((tmp_path / "run").iterdir()) == []


def test_root_status_preserves_existing_state(server, tmp_path):
    run, _, _, _ = server
    state = tmp_path / "run/nodvard-shield-ssh"
    state.mkdir(mode=0o755)
    (state / "lock").write_text("bleibt\n")
    (state / "pending").write_text(TOKEN + "\n")
    before = {p.name: p.read_bytes() for p in state.iterdir()}
    mode = state.stat().st_mode
    result = run("status", "ssh-ed25519", "AAAA", user="root")
    assert result.returncode == 0, result.stderr
    assert "@@hardened=no" in result.stdout
    assert {p.name: p.read_bytes() for p in state.iterdir()} == before
    assert state.stat().st_mode == mode


def _systemd_run(tmp_path, log, rc=0):
    stubs(tmp_path, {"systemd-run": f'echo "systemd-run $*" >> \'{log}\'\nexit {rc}\n'})


def test_watchdog_runs_as_its_own_systemd_unit(server, tmp_path):
    run, _, _, log = server
    _systemd_run(tmp_path, log)
    assert run("apply", TOKEN).returncode == 0
    lines = log.read_text().splitlines()
    call = next(line for line in lines if line.startswith("systemd-run"))
    helper = tmp_path / "shield-root"
    assert call == f"systemd-run --unit=nodvard-ssh-expire-{TOKEN} --collect --quiet /bin/sh {helper} ssh-hardening expire deck {TOKEN}"
    assert "watchdog" not in lines


EFFECTIVE_LINES = [
    ("passwordauthentication", "yes"),
    ("kbdinteractiveauthentication", "yes"),
    ("maxauthtries", "6"),
    ("permitrootlogin", "yes"),
]


def _report_other(tmp_path, name, value):
    (tmp_path / "report-filter").write_text(f"s/^{name} .*/{name} {value}/\n")


@pytest.mark.parametrize("name,value", EFFECTIVE_LINES)
@pytest.mark.parametrize("operation", ["apply", "confirm", "status"])
def test_each_effective_sshd_line_is_checked(server, tmp_path, name, value, operation):
    run, _, _, _ = server
    if operation != "apply":
        assert run("apply", TOKEN).returncode == 0
    if operation == "status":
        assert run("confirm", TOKEN).returncode == 0
    _report_other(tmp_path, name, value)
    result = run(operation, *([] if operation == "status" else [TOKEN]))
    assert "@@hardened=yes" not in result.stdout
    if operation == "status":
        assert "@@hardened=no" in result.stdout
    else:
        assert result.returncode != 0


def test_watchdog_falls_back_when_systemd_run_fails(server, tmp_path):
    run, _, _, log = server
    _systemd_run(tmp_path, log, rc=1)
    assert run("apply", TOKEN).returncode == 0
    wait_for(tmp_path / "watchdog")
    assert "watchdog" in log.read_text().splitlines()


def _reboot(tmp_path):
    shutil.rmtree(tmp_path / "run/nodvard-shield-ssh")


def test_unconfirmed_change_is_rolled_back_at_boot(server, tmp_path):
    run, conf, _, _ = server
    assert run("apply", TOKEN).returncode == 0
    unit = tmp_path / "etc/systemd/system/nodvard-ssh-revert.service"
    wants = tmp_path / "etc/systemd/system/multi-user.target.wants/nodvard-ssh-revert.service"
    assert "ssh-hardening boot-revert root" in unit.read_text()
    assert wants.is_symlink()
    _reboot(tmp_path)
    assert conf.exists()
    status = run("status").stdout
    assert "@@unconfirmed=yes" in status and "@@hardened=no" in status
    assert run("boot-revert", user="root").returncode == 0
    assert not conf.exists() and not unit.exists() and not wants.is_symlink()
    assert not (tmp_path / "etc/ssh/nodvard-haertung.pending").exists()
    assert "@@unconfirmed=yes" not in run("status").stdout


def test_boot_unit_precedes_socket_and_custom_service(server, tmp_path):
    run, _, _, _ = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "socket-target").write_text("sshd-custom.service\n")

    assert run("apply", TOKEN).returncode == 0

    unit = (tmp_path / "etc/systemd/system/nodvard-ssh-revert.service").read_text().splitlines()
    before = next(line for line in unit if line.startswith("Before=")).removeprefix("Before=").split()
    assert {"ssh.socket", "sshd-custom.service"} <= set(before)
    assert "DefaultDependencies=no" in unit


def test_boot_revert_keeps_state_if_the_running_service_cannot_reload(server, tmp_path):
    run, conf, _, _ = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "socket-target").write_text("sshd-custom.service\n")
    assert run("apply", TOKEN).returncode == 0
    _reboot(tmp_path)
    (tmp_path / "active-sshd-custom.service").touch()
    loaded = tmp_path / "loaded-sshd-custom.service"
    shutil.copyfile(conf, loaded)
    fail = tmp_path / "reload-fails-sshd-custom.service"
    fail.touch()

    result = run("boot-revert", user="root")

    assert result.returncode != 0
    assert not conf.exists() and loaded.exists()
    status = run("status").stdout.splitlines()
    assert {"@@managed=yes", "@@reload=pending", "@@unconfirmed=yes"} <= set(status)
    fail.unlink()
    assert run("off").returncode == 0
    assert not loaded.exists()
    _assert_no_hardening_files(conf, tmp_path)


def test_boot_revert_can_restart_a_running_ordered_service(server, tmp_path):
    run, conf, _, _ = server
    (tmp_path / "socket-active").touch()
    (tmp_path / "socket-target").write_text("sshd-custom.service\n")
    assert run("apply", TOKEN).returncode == 0
    _reboot(tmp_path)
    (tmp_path / "active-sshd-custom.service").touch()
    (tmp_path / "reload-waits-for-boot-unit").touch()
    loaded = tmp_path / "loaded-sshd-custom.service"
    shutil.copyfile(conf, loaded)

    result = run("boot-revert", user="root")

    assert result.returncode == 0, result.stderr
    assert "systemctl --job-mode=ignore-dependencies restart sshd-custom.service" in (tmp_path / "calls").read_text()
    assert not loaded.exists()
    _assert_no_hardening_files(conf, tmp_path)


def test_boot_revert_leaves_a_change_inside_the_confirmation_window(server):
    run, conf, _, _ = server
    assert run("apply", TOKEN).returncode == 0
    assert run("boot-revert", user="root").returncode == 0
    assert conf.exists()


def test_confirmed_change_leaves_no_boot_marker(server, tmp_path):
    run, conf, _, _ = server
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    assert not (tmp_path / "etc/systemd/system/nodvard-ssh-revert.service").exists()
    _reboot(tmp_path)
    assert run("boot-revert", user="root").returncode == 0
    assert conf.exists()
    assert "@@hardened=yes" in run("status").stdout


def test_two_factor_pam_is_reported_and_blocks_apply(server, tmp_path):
    run, conf, _, _ = server
    assert "@@two_factor=yes" not in run("status").stdout
    pam = tmp_path / "etc/pam.d/sshd"
    pam.parent.mkdir(parents=True)
    pam.write_text("auth required pam_google_authenticator.so\n")
    assert "@@two_factor=yes" in run("status").stdout
    result = run("apply", TOKEN)
    assert result.returncode != 0 and "two-factor" in result.stderr
    assert not conf.exists()
    pam.write_text("# auth required pam_google_authenticator.so\n")
    assert "@@two_factor=yes" not in run("status").stdout


def test_authentication_methods_with_a_code_count_as_two_factor(server, tmp_path):
    run, _, _, _ = server
    cfg = tmp_path / "etc/ssh/sshd_config"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("AuthenticationMethods publickey,keyboard-interactive\n")
    assert "@@two_factor=yes" in run("status").stdout
    cfg.write_text("AuthenticationMethods publickey\n")
    assert "@@two_factor=yes" not in run("status").stdout


@pytest.mark.parametrize("op", ["off", "rollback", "expire", "boot-revert"])
@pytest.mark.parametrize("triggers", ["", "ssh@0-192.0.2.1:22-192.0.2.2:50000.service\n"], ids=["no session", "open session"])
@pytest.mark.parametrize("socket", ["inactive", "failed", "active"])
def test_removal_with_a_socket_that_starts_one_sshd_per_connection(server, tmp_path, socket, triggers, op):
    """Ältere Systeme liefern ssh.socket mit Accept=yes aus. Triggers nennt dort keinen Dienst, sondern offene Verbindungen."""
    run, conf, _, log = server
    for flag in ("socket-configured", "socket-accept", "standalone-ssh-active"):
        (tmp_path / flag).touch()
    (tmp_path / "socket-target").write_text(triggers)
    assert run("apply", TOKEN).returncode == 0
    if op == "off":
        assert run("confirm", TOKEN).returncode == 0
    if socket != "inactive":
        (tmp_path / f"socket-{socket}").touch()
    if socket == "active":
        (tmp_path / "standalone-ssh-active").unlink()
    if op == "boot-revert":
        _reboot(tmp_path)
    before = len(log.read_text().splitlines())

    result = run(op, *([TOKEN] if op in ("rollback", "expire") else []))

    assert result.returncode == 0, result.stderr
    assert ("@@socket=inactive" in result.stdout) == (socket == "failed")
    changed = [line for line in log.read_text().splitlines()[before:] if line.startswith(("reload ", "restart ", "start ", "stop "))]
    assert changed == ([] if socket == "active" else ["reload reload ssh.service"])
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("service", [False, True])
@pytest.mark.parametrize("triggers", ["", "ssh@0-192.0.2.1:22-192.0.2.2:50000.service\n"], ids=["no session", "open session"])
def test_apply_refuses_an_active_socket_that_starts_one_sshd_per_connection(server, tmp_path, triggers, service):
    run, conf, _, _ = server
    for flag in ("socket-active", "socket-accept", *(["standalone-ssh-active"] if service else [])):
        (tmp_path / flag).touch()
    (tmp_path / "socket-target").write_text(triggers)

    assert run("apply", TOKEN).returncode != 0
    _assert_no_hardening_files(conf, tmp_path)
    assert not conf.parent.exists()


def _fail_socket(run, tmp_path, op, service, configured):
    """Härtet einen Server mit Socket. Danach ist der Socket ausgefallen und startet nicht mehr."""
    for flag in ("socket-active", "service-active", "recover-service"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode == 0
    if op == "off":
        assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "socket-active").unlink()
    for flag in ("socket-failed", "socket-start-fails", *(["socket-configured"] if configured else [])):
        (tmp_path / flag).touch()
    (tmp_path / "state-ssh.service").write_text(service)


@pytest.mark.parametrize("op", ["off", "rollback", "expire"])
@pytest.mark.parametrize("mode", ["process", "control-group", "mixed"])
@pytest.mark.parametrize("configured", [False, True])
def test_removal_only_reloads_ssh_running_without_its_failed_socket(server, tmp_path, configured, mode, op):
    """Nach einem stop bliebe SSH aus, wenn der Socket nicht startet oder die eigene Sitzung mit dem Dienst endet."""
    run, conf, _, log = server
    _fail_socket(run, tmp_path, op, "active", configured)
    (tmp_path / "kill-mode").write_text(mode)
    before = len(log.read_text().splitlines())

    result = run(op, *([] if op == "off" else [TOKEN]))

    calls = log.read_text().splitlines()[before:]
    assert result.returncode == 0, result.stderr
    assert "@@socket=inactive" in result.stdout
    assert not any(line.startswith(("stop ", "start ", "restart ")) for line in calls)
    assert any(line.startswith("reload ") for line in calls)
    assert (tmp_path / "state-ssh.service").read_text().strip() == "active"
    assert not (tmp_path / "loaded-ssh.service").exists()
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("op", ["off", "rollback", "expire"])
@pytest.mark.parametrize("configured", [False, True])
def test_removal_starts_ssh_even_if_the_socket_stays_down(server, tmp_path, configured, op):
    run, conf, _, log = server
    _fail_socket(run, tmp_path, op, "failed", configured)
    before = len(log.read_text().splitlines())

    result = run(op, *([] if op == "off" else [TOKEN]))

    calls = log.read_text().splitlines()[before:]
    assert result.returncode == 0, result.stderr
    assert "@@socket=inactive" in result.stdout
    assert "stop ssh.service" not in calls
    assert ("start ssh.socket" in calls) == configured
    assert "restart ssh.service" in calls
    assert (tmp_path / "state-ssh.service").read_text().strip() == "active"
    assert not (tmp_path / "socket-active").exists()
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("op", ["off", "rollback", "expire"])
@pytest.mark.parametrize("mode", ["process", "control-group"])
def test_failed_start_leaves_a_running_sshd_its_runtime_directory(server, tmp_path, mode, op):
    """Ein sshd ohne Dienst hält den Port, der Start scheitert. Ohne /run/sshd nähme er keine Verbindung mehr an."""
    run, _, _, log = server
    _fail_socket(run, tmp_path, op, "failed", True)
    (tmp_path / "port-in-use").touch()
    (tmp_path / "kill-mode").write_text(mode)

    result = run(op, *([] if op == "off" else [TOKEN]))

    assert result.returncode != 0
    assert "@@socket=inactive" not in result.stdout, "der nächste Versuch kann den Socket noch starten"
    assert "restart ssh.service" in log.read_text().splitlines()
    assert (tmp_path / "run/sshd").is_dir()
    assert not (tmp_path / "run/systemd/system/ssh.service.d").exists()
    assert "@@managed=yes" in run("status").stdout


@pytest.mark.parametrize("op", ["off", "rollback"])
@pytest.mark.parametrize("mode", ["control-group", "mixed"])
def test_removal_leaves_ssh_alone_if_open_sessions_cannot_be_kept(server, tmp_path, mode, op):
    run, _, _, log = server
    for flag in ("socket-active", "service-active", "recover-service"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode == 0
    if op == "off":
        assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "kill-mode").write_text(mode)
    (tmp_path / "kill-mode-locked").touch()
    before = len(log.read_text().splitlines())

    result = run(op, *([] if op == "off" else [TOKEN]))

    assert result.returncode != 0
    assert "restart ssh.service" not in log.read_text().splitlines()[before:]
    assert not (tmp_path / "run/systemd/system/ssh.service.d").exists()
    assert "@@managed=yes" in run("status").stdout


@pytest.mark.parametrize("op", ["off", "rollback", "expire"])
@pytest.mark.parametrize("marked", [False, True])
def test_only_a_marked_restart_starts_a_failed_service_without_a_saved_target(server, tmp_path, marked, op):
    """Ältere Härtungen haben kein gespeichertes Ziel. Ein ausgefallener Dienst gehört dann nicht sicher dazu."""
    run, _, _, log = server
    assert run("apply", TOKEN).returncode == 0
    if op == "off":
        assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "etc/ssh/nodvard-haertung.reload-target").unlink()
    for flag in ("no-standalone", "recover-service"):
        (tmp_path / flag).touch()
    for unit in ("ssh.service", "sshd.service"):
        (tmp_path / f"state-{unit}").write_text("failed")
    if marked:
        (tmp_path / "run/nodvard-shield-ssh/restart-ssh.service").touch()
    before = len(log.read_text().splitlines())

    result = run(op, *([] if op == "off" else [TOKEN]))

    calls = log.read_text().splitlines()[before:]
    assert (result.returncode == 0) == marked
    assert ("restart ssh.service" in calls) == marked
    assert "restart sshd.service" not in calls


def test_kill_mode_changed_after_writing_is_not_reported_as_an_early_refusal(server, tmp_path):
    run, conf, _, _ = server
    for flag in ("socket-active", "service-active", "recover-service", "kill-mode-changes"):
        (tmp_path / flag).touch()
    result = run("apply", TOKEN)
    assert result.returncode != 0
    assert "@@unsafe-kill-mode=yes" not in result.stdout
    assert "cannot verify SSH service" in result.stderr
    _assert_no_hardening_files(conf, tmp_path)


SOCKET_LINE = 'LISTEN 0 4096 *:22 *:* users:(("systemd",pid=1,fd=25))\n'


@pytest.mark.parametrize("listeners", [
    'LISTEN 0 4096 *:22 *:* users:(("sshd",pid=303,fd=3),("systemd",pid=1,fd=25))\n',
    "",
    None,
], ids=["shared", "empty", "query fails"])
def test_removal_fails_unless_systemd_holds_the_socket_alone(server, tmp_path, listeners):
    """systemd hält den Dienst für beendet. Ein sshd daneben nimmt weiter Verbindungen mit den alten Werten an."""
    run, conf, _, _ = server
    (tmp_path / "socket-active").touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    if listeners is None:
        (tmp_path / "listeners-fail").touch()
    else:
        (tmp_path / "listeners").write_text(listeners)

    assert run("off").returncode != 0
    assert conf.exists()


@pytest.mark.parametrize("other", [
    'LISTEN 0 4096 *:2222 *:* users:(("sshd",pid=404,fd=3),("systemd",pid=1,fd=30))\n',
    'LISTEN 0 128 127.0.0.1:8022 0.0.0.0:* users:(("sshd",pid=505,fd=8))\n',
], ids=["second sshd", "forwarded port"])
def test_listeners_on_other_ports_do_not_block_the_removal(server, tmp_path, other):
    run, conf, _, _ = server
    (tmp_path / "socket-active").touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "listeners").write_text(SOCKET_LINE + other)

    result = run("off")

    assert result.returncode == 0, result.stderr
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("owners", [
    '("sshd",pid=606,fd=3)', '("sshd",pid=606,fd=3),("systemd",pid=1,fd=31)',
], ids=["independent sshd", "independent socket"])
@pytest.mark.parametrize(("listen", "device", "local", "other"), [
    ("192.0.2.10:22", "", "192.0.2.10:22", "192.0.2.11:22"),
    ("[::]:22", "wg0", "*%wg0:22", "*%eth0:22"),
    ("192.0.2.10:22", "wg0", "192.0.2.10%wg0:22", "192.0.2.10:22"),
    ("[fe80::1]:22%wg0", "", "[fe80::1]%wg0:22", "[fe80::1]%eth0:22"),
], ids=["address", "interface", "address on interface", "link-local"])
def test_only_the_ssh_socket_itself_counts(server, tmp_path, listen, device, local, other, owners, shared):
    """Ein unabhängiger sshd darf auf derselben Portnummer an einer anderen Adresse oder Schnittstelle lauschen."""
    run, conf, _, _ = server
    (tmp_path / "socket-active").touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "socket-listen").write_text(f"{listen} (Stream)\n")
    (tmp_path / "socket-device").write_text(f"{device}\n")
    own = '("sshd",pid=303,fd=3),("systemd",pid=1,fd=25)' if shared else '("systemd",pid=1,fd=25)'
    (tmp_path / "listeners").write_text(f"LISTEN 0 128 {other} *:* users:({owners})\nLISTEN 0 4096 {local} *:* users:({own})\n")

    result = run("off")

    assert (result.returncode != 0) == shared, result.stderr
    assert conf.exists() == shared


@pytest.mark.parametrize("sticky", [False, True])
def test_removal_reports_a_kill_mode_it_could_not_restore(server, tmp_path, sticky):
    run, conf, _, _ = server
    for flag in ("socket-active", "service-active", "recover-service"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "kill-mode").write_text("control-group")
    (tmp_path / "kill-mode-at-restart").unlink()
    if sticky:
        (tmp_path / "kill-mode-sticky").touch()

    result = run("off")

    assert result.returncode == 0, result.stderr
    assert ("@@kill-mode=process" in result.stdout) == sticky
    _assert_no_hardening_files(conf, tmp_path)


@pytest.mark.parametrize("op", ["off", "rollback"])
def test_unknown_kill_mode_leaves_ssh_running_as_it_is(server, tmp_path, op):
    run, _, _, log = server
    for flag in ("socket-active", "service-active", "recover-service"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode == 0
    if op == "off":
        assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "kill-mode").write_text("")
    before = len(log.read_text().splitlines())

    result = run(op, *([] if op == "off" else [TOKEN]))

    assert result.returncode != 0
    assert "restart ssh.service" not in log.read_text().splitlines()[before:]
    assert "@@managed=yes" in run("status").stdout


@pytest.mark.parametrize("mode", ["process", "control-group"])
def test_drop_in_of_an_interrupted_run_is_cleaned_up(server, tmp_path, mode):
    run, _, _, _ = server
    for flag in ("socket-active", "service-active", "recover-service"):
        (tmp_path / flag).touch()
    assert run("apply", TOKEN).returncode == 0
    assert run("confirm", TOKEN).returncode == 0
    (tmp_path / "kill-mode").write_text(mode)
    drop_in = tmp_path / "run/systemd/system/ssh.service.d/zzz-nodvard-killmode.conf"
    drop_in.parent.mkdir(parents=True)
    drop_in.write_text("[Service]\nKillMode=process\n")
    (tmp_path / "kill-mode-loaded").touch()

    result = run("off")

    assert result.returncode == 0, result.stderr
    assert "@@kill-mode=process" not in result.stdout
    assert not drop_in.exists()
    assert (tmp_path / "kill-mode-at-restart").read_text().strip() == "process"
