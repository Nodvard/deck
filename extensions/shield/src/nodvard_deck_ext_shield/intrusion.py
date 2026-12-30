"""Einbruchschutz und Datei-Wächter, reine Teile: ein Befehl je Server sammelt SSH-Anmeldungen, Fail2ban-Status,
offene Ports und Prüfsummen; die Funktionen werten die Ausgabe aus und vergleichen sie mit dem bestätigten Stand.
Ausführen, Speichern und Melden steht in `guard.py`."""

from __future__ import annotations

import ipaddress
import json
import re
import shlex
from base64 import b64decode, b64encode
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal

from nodvard_sdk import strip_terminal_control_sequences

DEFAULT_WATCH_FILES = [
    "/etc/passwd", "/etc/shadow", "/etc/group", "/etc/gshadow",
    "/etc/sudoers", "/etc/sudoers.d/*",
    "/etc/ssh/sshd_config", "/etc/ssh/sshd_config.d/*",
    "/root/.ssh/authorized_keys", "/home/*/.ssh/authorized_keys",
    "/etc/crontab", "/etc/cron.d/*", "/var/spool/cron/crontabs/*",
    "/etc/ld.so.preload", "/etc/hosts", "/etc/pam.d/sshd", "/etc/pam.d/common-auth",
    "/etc/profile", "/etc/bash.bashrc", "/root/.bashrc", "/etc/rc.local",
]

# Paketprüfsummen bestätigen den Inhalt einer Programmdatei; Rechte und Besitzer werden separat verglichen.
WATCH_BINARIES = [
    "/usr/bin/sudo", "/usr/sbin/sshd", "/usr/bin/ssh", "/usr/bin/passwd", "/usr/bin/login", "/usr/bin/su",
    "/usr/bin/ls", "/usr/bin/ps", "/usr/bin/ss", "/usr/bin/top", "/usr/bin/find", "/usr/sbin/cron",
]

# Programme, die bei jedem Start neue zufällige Ports wählen; ihre Ports im dynamischen Bereich zählen als ein Eintrag
# ("udp/dyn/rpc.mountd"). Fest eingebaut, die Einstellung "guard_dynamic_processes" fügt weitere hinzu (ein
# gespeicherter Wert würde sonst eine später erweiterte Vorgabe überdecken).
DEFAULT_DYNAMIC_PROCESSES = [
    "tailscaled",  # UDP- und TCP-Port der Tailscale-Adresse
    "cloudflared",
    "rpc.mountd", "rpc.statd", "rpcbind",  # NFS-Hilfsdienste (RPC)
    "avahi-daemon",  # mDNS-Antwort-Ports
    "dhclient", "dhcpcd",  # neben Port 68 zufällige Ports
    "chronyd",  # zufälliger Quell-Port beim Zeitabgleich (acquisitionport)
    "pihole-FTL", "dnsmasq", "unbound", "named",  # zufälliger Quell-Port je DNS-Anfrage nach außen
]
# RPC-Dienste (libtirpc) suchen ihren Port zuerst im reservierten Bereich 600-1023 (bindresvport); auch dort wechselt
# er bei jedem Start. Feste Ports wie 111 (rpcbind) liegen darunter und bleiben einzeln sichtbar.
RESERVED_DYNAMIC_PROCESSES = {"rpc.mountd", "rpc.statd", "rpcbind"}
RESERVED_DYNAMIC_PORT_MIN = 600
RESERVED_DYNAMIC_PORT_MAX = 1023
# Den Programmnamen (`comm`) wählt jedes Programm selbst, eine Hintertür kann sich "chronyd" nennen. Darum gilt die
# Ausnahme nur, wo das echte Programm wechselnde Ports öffnet (sonst bleibt der Port sichtbar): UDP bei allen, TCP nur
# bei mountd/statd und bei tailscaled auf der eigenen Tailscale-Adresse (von außen nicht erreichbar).
TCP_DYNAMIC_PROCESSES = {"rpc.mountd", "rpc.statd"}
TAILSCALE_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
# Untergrenze des dynamischen Bereichs, falls ip_local_port_range nicht lesbar ist.
DEFAULT_DYNAMIC_PORT_MIN = 32768
# Eigene Bereiche je Programm (Einstellung "guard_port_ranges"). Unter 1024 liegen feste Dienste wie SSH und DNS,
# dort gilt ein Bereich nur mit ausdrücklichem Häkchen. Mehr als PORT_RANGE_MAX_SPAN Ports gibt es nur mit eigenem
# Häkchen ("wide"), und ein solcher Bereich reicht nie unter 1024: Sonst verbärge 1-65535 jeden neuen Port.
PORT_RANGE_PROCESS_RE = re.compile(r"[A-Za-z0-9._:@+-]{1,15}")
PORT_RANGE_LOW_MIN = 1024
PORT_RANGE_MAX_SPAN = 1000
PORT_RANGES_MAX = 50
MAX_GUARD_OUTPUT_CHARS = 4 * 1024 * 1024
MAX_PORT_DATA_CHARS = 1024 * 1024

_SAFE_GLOB_RE = re.compile(r"^/[A-Za-z0-9_./*@+-]+$")
_SSH_LOG_LIMIT = 20_000
_SSH_LOG_BYTES = 2 * 1024 * 1024

# journalctl liefert auch Metadaten, die für die Auswertung nicht benötigt werden.
_GUARD_SSH_JOURNAL_ROWS = r"""awk -v p="$ssh_patterns" '
    $0 == "!unavailable" { print; next }
    {
        row = ""
        while (match($0, /"(MESSAGE|SYSLOG_IDENTIFIER|_SYSTEMD_UNIT|__REALTIME_TIMESTAMP)"[ \t]*:[ \t]*"([^"\\]|\\.)*"/)) {
            field = substr($0, RSTART, RLENGTH)
            $0 = substr($0, RSTART + RLENGTH)
            sub(/[ \t]*:[ \t]*/, ":", field)
            row = row (row == "" ? "" : ",") field
        }
        if (row ~ ("\"MESSAGE\":\"(" p ")")) print "{" row "}"
    }'"""

# Dieselbe Grenze nutzt shield-root. Ganze Zeilen behalten, damit keine gekürzte Meldung ausgewertet wird.
_GUARD_SSH_TAIL = r"""guard_ssh_tail() {
    LC_ALL=C awk -v max="$1" -v limit="$2" -v p="$ssh_patterns" '
        $0 ~ p {
            n = length($0) + 1
            if (n > max) { cut = 1; next }
            while (used + n > max) {
                if (++lo in rows) { used -= length(rows[lo]) + 1; delete rows[lo] }
                cut = 1
            }
            rows[NR] = $0
            used += n
        }
        END {
            if (NR > limit) { cut = 1; if (lo < 1) lo = 1 }
            for (i = lo + 1; i <= NR; i++) if (i in rows) print rows[i]
            if (cut) print "!partial"
        }'; }; """

# Der Punkt bewahrt leere Zeilen am Dateiende. Bei zwei großen Dateien bekommt jede mindestens die Hälfte des Budgets.
_GUARD_SSH_FILES = r"""guard_ssh_files() {
    auth_data=$(tail -n "$(($2 + 1))" /var/log/auth.log 2>/dev/null && printf .) || auth_data=
    secure_data=$(tail -n "$(($2 + 1))" /var/log/secure 2>/dev/null && printf .) || secure_data=
    if [ -z "$auth_data" ] && [ -z "$secure_data" ]; then return 0; fi

    auth_rows=$(printf '%s' "${auth_data%.}" | guard_ssh_tail "$1" "$2"; printf .)
    secure_limit=$(($1 - ${#auth_rows} + 1))
    half=$(($1 / 2))
    [ "$secure_limit" -ge "$half" ] || secure_limit=$half
    secure_rows=$(printf '%s' "${secure_data%.}" | guard_ssh_tail "$secure_limit" "$2"; printf .)
    auth_limit=$(($1 - ${#secure_rows} + 1))
    if [ "$((${#auth_rows} - 1))" -gt "$auth_limit" ]; then
        auth_rows=$(printf '%s' "${auth_data%.}" | guard_ssh_tail "$auth_limit" "$2"; printf .)
    fi

    if [ -n "$auth_data" ]; then
        printf '==> /var/log/auth.log <==\n%s' "${auth_rows%.}"
    fi
    if [ -n "$secure_data" ]; then
        printf '==> /var/log/secure <==\n%s' "${secure_rows%.}"
    fi
}; """

# Dieselbe Besitzerliste wertet auch shield-root bei der Erfassung aus.
_GUARD_OWNER_FDS = r"""awk '
    ($1 == "tcp" || $1 == "udp") && NF >= 7 {
        rest = $0
        for (i = 0; i < 6; i++) sub(/^[[:space:]]*[^[:space:]]+/, "", rest)
        if (!sub(/^[[:space:]]+users:\(/, "", rest)) next
        pairs = ""
        while (match(rest, /^\("[^"\r]*",pid=[0-9]+,fd=[0-9]+\)/)) {
            owner = substr(rest, 1, RLENGTH)
            rest = substr(rest, RLENGTH + 1)
            sub(/^[^"]*"[^"]*",pid=/, "", owner)
            sub(/,fd=/, " ", owner)
            sub(/\)$/, "", owner)
            split(owner, fields, " ")
            if (length(fields[1]) > 10 || length(fields[2]) > 10) break
            pairs = pairs owner "\n"
            if (rest ~ /^\)([[:space:]]|$)/) {
                printf "%s", pairs
                break
            }
            if (!sub(/^,/, "", rest)) break
        }
    }'"""
_GUARD_PROC_PORTS = (
    r"""awk -v table="$table" 'FNR > 1 && $10 ~ /^[1-9][0-9]*$/ &&
    ((table ~ /^tcp/ && $4 == "0A") || (table ~ /^udp/ && $4 == "07")) {
        print "proc|" table "|" $2 "|" $4 "|" $10
    }' "/proc/net/$table" 2>/dev/null"""
)


def guard_files(watch_files: list[str] | None = None) -> list[str]:
    """Die überwachten Dateien, streng auf Pfadzeichen und `*` gefiltert. `fullmatch`: `$` ließe einen Zeilenumbruch am
    Ende durch, und der Befehl bräche dann mit einem Syntaxfehler ab."""
    return [f for f in (watch_files or DEFAULT_WATCH_FILES) if _SAFE_GLOB_RE.fullmatch(f) and ".." not in f]


def guard_args(watch_files: list[str] | None = None) -> list[str]:
    """Aufruf des Hilfsskripts für dieselbe Abfrage wie `guard_command` (`shield-root guard <dateien> -- <programme>`)."""
    return ["guard", *guard_files(watch_files), "--", *WATCH_BINARIES]


def guard_command(watch_files: list[str] | None = None) -> str:
    files = guard_files(watch_files)
    # Die Shell löst die Globs auf, deshalb nicht gequotet; vorher streng auf Pfadzeichen und `*` gefiltert.
    file_list = " ".join(files)
    bin_list = " ".join(shlex.quote(b) for b in WATCH_BINARIES)
    return (
        _GUARD_SSH_TAIL
        + _GUARD_SSH_FILES
        + "echo @@uid; id -u; "
        "ssh_patterns='Failed password|Failed publickey|Invalid user|Accepted |Connection closed by authenticating user'; "
        "L=$({ journalctl --system --since '24 hours ago' --no-pager -q --all -o json "
        "SYSLOG_IDENTIFIER=sshd SYSLOG_IDENTIFIER=sshd-session SYSLOG_IDENTIFIER=sshd-auth "
        "+ _SYSTEMD_UNIT=ssh.service _SYSTEMD_UNIT=sshd.service 2>/dev/null || printf '\\n!unavailable\\n'; } "
        f"| {_GUARD_SSH_JOURNAL_ROWS} | tail -n {_SSH_LOG_LIMIT + 1}); "
        "journal_ok=yes; case \"$L\" in *'!unavailable') L=; journal_ok=no ;; esac; "
        f"ssh_logs=; [ -n \"$L\" ] || ssh_logs=$(LC_ALL=C guard_ssh_files {_SSH_LOG_BYTES} {_SSH_LOG_LIMIT}); "
        "if [ -n \"$ssh_logs\" ]; then echo @@sshclock; ssh_hi=$(date +%s) "
        "&& ssh_lo=$((ssh_hi - 86400)) "
        "&& ssh_start=$(date -d \"@$ssh_lo\" +%Y-%m-%dT%H:%M:%S%z) "
        "&& ssh_end=$(date -d \"@$ssh_hi\" +%Y-%m-%dT%H:%M:%S%z) "
        "&& { printf '%s\\n' \"$ssh_start\" \"$ssh_end\"; "
        "ssh_before=${ssh_start#*T??:??:??}; ssh_after=${ssh_end#*T??:??:??}; "
        "ssh_prior=; if [ \"$ssh_before\" = \"$ssh_after\" ]; then "
        "ssh_lo=$((ssh_lo - 86400)); ssh_prior=$(date -d \"@$ssh_lo\" +%z) && [ -n \"$ssh_prior\" ] || ssh_prior=!partial; "
        "ssh_before=$ssh_prior; fi; "
        "if [ \"$ssh_before\" != \"$ssh_after\" ]; then echo @@sshclockchange; "
        "while [ \"$ssh_before\" != '!partial' ] && [ \"$((ssh_hi - ssh_lo))\" -gt 1 ]; do "
        "ssh_mid=$(((ssh_lo + ssh_hi) / 2)); ssh_offset=$(date -d \"@$ssh_mid\" +%z) && [ -n \"$ssh_offset\" ] || break; "
        "if [ \"$ssh_offset\" = \"$ssh_before\" ]; then ssh_lo=$ssh_mid; else ssh_hi=$ssh_mid; fi; "
        "done; if [ \"$((ssh_hi - ssh_lo))\" -eq 1 ]; then echo \"$ssh_hi\"; "
        "[ -z \"$ssh_prior\" ] || echo \"$ssh_prior\"; else echo '!partial'; fi; fi; "
        "echo @@ssh; printf '%s\\n' \"$ssh_logs\"; }; "
        # Ein erfolgreiches journalctl ohne Eintrag belegt keinen Zugriff auf das Systemjournal.
        "else echo @@ssh; system_entry=; if [ \"$journal_ok\" = yes ] && [ -z \"$L\" ]; then "
        "system_entry=$(journalctl --system --no-pager -q -n 1 -o short-unix 2>/dev/null) || system_entry=; fi; "
        "if [ -z \"$L$system_entry\" ]; then echo '!unavailable'; else "
        f"printf '%s\\n' \"$L\" | guard_ssh_tail {_SSH_LOG_BYTES} {_SSH_LOG_LIMIT}; "
        "if ! older_entry=$(journalctl --system --until '24 hours ago' --no-pager -q -r -n 1 -o short-unix 2>/dev/null) "
        "|| [ -z \"$older_entry\" ]; then echo '!journal-short'; fi; fi; fi; "
        # Ohne root scheitert `ping` am Socket-Recht ("Permission denied ... you must be root"): Das heißt
        # "nicht lesbar", nicht "gestoppt".
        "echo @@f2b; if command -v fail2ban-client >/dev/null 2>&1; then "
        "o=$(fail2ban-client ping 2>&1); rc=$?; "
        "if [ \"$rc\" -eq 0 ]; then echo running; "
        "for j in $(fail2ban-client status 2>/dev/null | sed -n 's/.*Jail list:[[:space:]]*//p' | tr ',' ' '); do "
        "echo \"@@jail $j\"; fail2ban-client status \"$j\" 2>/dev/null; done; "
        "elif printf '%s' \"$o\" | grep -qiE 'permission denied|you must be root'; then echo noaccess; "
        "else echo stopped; fi; else echo none; fi; "
        "echo @@sshd; sshd_bin=$(command -v sshd || printf %s /usr/sbin/sshd); "
        "sshd_output=$(\"$sshd_bin\" -T 2>&1); sshd_rc=$?; if [ \"$sshd_rc\" -eq 0 ]; then "
        "sshd_config=$(printf '%s\\n' \"$sshd_output\" | grep -iE "
        "'^(port|permitrootlogin|passwordauthentication|permitemptypasswords|pubkeyauthentication|maxauthtries|x11forwarding|kbdinteractiveauthentication) '; "
        "); [ -z \"$sshd_config\" ] || printf '%s\\n' \"$sshd_config\"; echo @@sshderror; "
        "[ -n \"$sshd_config\" ] || echo '!Die Ausgabe von sshd -T war leer.'; "
        "else echo @@sshderror; printf '%s\\n' \"${sshd_output:-sshd -T ist fehlgeschlagen (Exit-Code $sshd_rc).}\" | sed 's/^/!/'; fi; "
        "echo @@range; cat /proc/sys/net/ipv4/ip_local_port_range 2>/dev/null; "
        # Der Prozessname in `users:(("name",...` kommt vom Programm selbst und kann Zeilenumbrüche enthalten
        # ("a\n@@ssh\nb"). Nur Zeilen, die mit tcp/udp beginnen, kommen durch: sonst könnte ein Prozess hier eine
        # Abschnittsmarke vortäuschen und die SSH-/Fail2ban-Daten überschreiben.
        "guard_ports() { "
        "if sockets=$(ss -H -tulnpe 2>/dev/null) || sockets=$(ss -tulnpe 2>/dev/null); then :; "
        "elif sockets=$(ss -tulnp 2>/dev/null); then "
        "printf '!proc-net:%s\\n' \"$(printf '\\001\\000' | od -An -tu2 | tr -d '[:space:]')\"; "
        "for table in tcp tcp6 udp udp6; do " + _GUARD_PROC_PORTS + "; done; "
        "else return 1; fi; "
        "printf '%s\\n' \"$sockets\" | grep -E '^(tcp|udp)[[:space:]]' || :; }; S=$(guard_ports) || S=!unavailable; "
        # Die Docker-Daten sind optional. Auch bei einem hängenden Daemon muss die Abfrage die Endmarke liefern.
        "guard_containers() { C=!empty; if command -v docker >/dev/null 2>&1; then "
        "if ! ids=$(timeout -k 1 5 docker ps -q 2>/dev/null); then C=!unavailable; elif [ -n \"$ids\" ]; then "
        "C=$(timeout -k 1 5 docker inspect --type container --format '{{.Id}}|{{.Name}}|{{.Config.Image}}|{{.HostConfig.NetworkMode}}|{{.State.Pid}}' $ids 2>/dev/null) || C=!unavailable; fi; fi; "
        "printf '%s\\n' \"$C\"; }; C=$(guard_containers); "
        "guard_cgroups() { { printf '%s\\n' \"$1\" | " + _GUARD_OWNER_FDS + "; "
        "printf '%s\\n' \"$C\" | cut -d'|' -f5 | grep -E '^[1-9][0-9]*$'; } | sort -u | "
        "awk '{fds[$1]=fds[$1] \" \" $2} END {for (p in fds) print p fds[p]}' | sort -n | "
        "while read -r p fds; do ( "
        "if ! cd \"/proc/$p\" 2>/dev/null || ! data=$(base64 -w 0 cgroup 2>/dev/null); then "
        "[ -z \"$fds\" ] || printf '%s|!\\n' \"$p\"; exit 0; fi; printf '%s|%s\\n' \"$p\" \"$data\"; "
        "for fd in $fds; do if ! link=$(readlink \"fd/$fd\" 2>/dev/null); then "
        "if [ -x fd ] || [ ! -e cgroup ]; then printf '%s|!\\n' \"$p\"; fi; continue; fi; "
        "case $link in socket:\\[*\\]) ino=${link#socket:\\[}; ino=${ino%\\]} ;; *) printf '%s|!\\n' \"$p\"; continue ;; esac; "
        "case $ino in '' | *[!0-9]*) continue ;; esac; printf 'fd|%s|%s|%s\\n' \"$p\" \"$fd\" \"$ino\"; "
        "done ); done; }; "
        # Verschwindet ein Prozess während der Abfrage, kann seine Socket-Zeile bereits veraltet sein.
        "G=$(guard_cgroups \"$S\"); "
        "if printf '%s\\n' \"$G\" | grep -q '^[0-9][0-9]*|!$'; then "
        "if S=$(guard_ports); then [ \"$C\" = '!unavailable' ] || C=$(guard_containers); G=$(guard_cgroups \"$S\"); "
        "if printf '%s\\n' \"$G\" | grep -q '^[0-9][0-9]*|!$'; then S=!unavailable; fi; "
        "else S=!unavailable; fi; fi; "
        "echo @@ports; printf '%s\\n' \"$S\"; "
        "echo @@containers; printf '%s\\n' \"$C\"; "
        "echo @@cgroups64; echo '!socket-fds'; printf '%s\\n' \"$G\"; "
        "guard_file() { printf '%s %s %s b64:%s\\n' \"$(sha256sum 2>/dev/null < \"$1\" | cut -d' ' -f1)\" "
        "\"$(stat -c '%a %U %Y %s' \"$1\" 2>/dev/null)\" \"$2\" \"$(printf '%s' \"$1\" | base64 -w 0)\"; }; "
        "echo @@files; for f in " + file_list + "; do [ -f \"$f\" ] || continue; "
        "guard_file \"$f\" -; done; "
        "echo @@bins; for f in " + bin_list + "; do [ -f \"$f\" ] || continue; v=-; "
        "if command -v dpkg >/dev/null 2>&1; then r=$(readlink -f \"$f\"); "
        "a=$r; case $r in /usr/bin/* | /usr/sbin/*) a=${r#/usr} ;; /bin/* | /sbin/*) a=/usr$r ;; esac; "
        "[ \"$(readlink -f \"$a\")\" = \"$r\" ] || a=$r; "
        "p=$(dpkg -S \"$r\" 2>/dev/null | head -n 1 | cut -d: -f1); [ -z \"$p\" ] && p=$(dpkg -S \"$f\" 2>/dev/null | head -n 1 | cut -d: -f1); "
        "[ -z \"$p\" ] && p=$(dpkg -S \"$a\" 2>/dev/null | head -n 1 | cut -d: -f1); "
        "if [ -n \"$p\" ]; then m=$(md5sum \"$f\" | cut -d' ' -f1); "
        "if grep -qE \"^$m  (${r#/}|${f#/}|${a#/})$\" /var/lib/dpkg/info/$p.md5sums /var/lib/dpkg/info/$p:*.md5sums 2>/dev/null; "
        "then v=pkg-ok; else v=pkg-mismatch; fi; fi; fi; "
        "guard_file \"$f\" \"$v\"; done; "
        "echo @@end"
    )


# --- Auswerten ---


@dataclass
class Login:
    user: str
    ip: str
    method: str
    ts: float | None


@dataclass
class Attacker:
    ip: str
    count: int = 0
    users: set[str] = field(default_factory=set)
    last_ts: float | None = None


CgroupMemberships = dict[tuple[str, str], str]
CgroupPaths = dict[int, CgroupMemberships]


@dataclass(frozen=True)
class HomeAssistantContainer:
    id: str
    name: str
    cgroup_roots: tuple[tuple[str, str, str], ...] = field(default=(), compare=False)


def port_approval_key(key: str, container_id: str | None) -> str:
    if container_id is None:
        return key
    proto = key.split("/", 1)[0]
    return f"container/{proto}/{container_id}"


@dataclass
class Port:
    proto: str
    address: str
    port: int
    process: str | None
    # Zufälliger Port (Programm mit wechselnden Ports oder Kernel-Socket ohne Prozess): Ein Eintrag steht dann für
    # alle Ports dieser Art, `count` sagt, wie viele es sind.
    dynamic: bool = False
    count: int = 1
    # Ohne root zeigt `ss` keinen Programmnamen: Ein UDP-Port im Zufallsbereich wird dann mit allen anderen dieser Art
    # zusammengefasst ("udp/dyn/?"), statt einzeln zu melden.
    unreadable: bool = False
    # Eigener Bereich (von, bis) aus der Einstellung, in den der Port fällt.
    span: tuple[int, int] | None = None
    container: str | None = None
    container_id: str | None = None
    socket_ids: set[str | None] = field(default_factory=set)
    binding_socket_ids: dict[str, str] = field(default_factory=dict)
    public_socket_ids: dict[str, str] = field(default_factory=dict)
    socket_containers: dict[str, set[str]] = field(default_factory=dict)
    unverified_public: bool = False
    listener_keys: set[str] = field(default_factory=set)
    public_listener_keys: set[str] = field(default_factory=set)
    container_cgroups: tuple[tuple[str, str, str], ...] = ()
    socket_cgroups: dict[str, list[CgroupMemberships]] = field(default_factory=dict)

    @property
    def listener_key(self) -> str:
        return f"{self.proto}/{self.port}/{self.process or '?'}"

    @property
    def key(self) -> str:
        if self.container is not None:
            return f"{self.proto}/dyn/home-assistant/{self.container}"
        if self.span is not None:
            return f"{self.proto}/{self.span[0]}-{self.span[1]}/{self.process}"
        if self.dynamic:
            return f"{self.proto}/dyn/{self.process or ('?' if self.unreadable else '-')}"
        return self.listener_key

    @property
    def approval_key(self) -> str:
        return port_approval_key(self.key, self.container_id)

    @property
    def label(self) -> str:
        if self.container is not None:
            return f"Container „{self.container}“: wechselnde Ports/{self.proto} ({self.process or 'ohne Programm'})"
        if self.span is not None:
            low, high = self.span
            ports = f"Port {low}" if low == high else f"Ports {low}–{high}"
            return f"{ports}/{self.proto} ({self.process}, eigener Bereich)"
        if self.dynamic and self.unreadable:
            return f"wechselnde Ports/{self.proto} (Programm nicht lesbar)"
        if self.dynamic:
            return f"wechselnde Ports/{self.proto} ({self.process or 'ohne Programm'})"
        return f"{self.port}/{self.proto} ({self.process or '?'})"

    @property
    def public(self) -> bool:
        address, _, device = self.address.strip("[]").partition("%")
        return not (device == "lo" or address.startswith("127.") or address == "::1" or address.startswith("::ffff:127."))


@dataclass
class FileEntry:
    path: str
    sha256: str
    mode: str
    owner: str
    mtime: float
    size: int
    verify: str  # pkg-ok | pkg-mismatch | -
    binary: bool = False


@dataclass
class SshFinding:
    key: str
    value: str
    severity: str  # info | warning | critical
    text: str
    advice: str


def check_sshd(lines: list[str]) -> tuple[dict[str, str], list[SshFinding]]:
    """Wertet `sshd -T` aus (die wirksame Konfiguration, inkl. Include-Dateien)."""
    cfg: dict[str, str] = {}
    for line in lines:
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            cfg[parts[0].lower()] = parts[1].strip().lower()
    out: list[SshFinding] = []
    if not cfg:
        return cfg, out
    password = cfg.get("passwordauthentication") == "yes" or cfg.get("kbdinteractiveauthentication") == "yes"
    root = cfg.get("permitrootlogin", "")
    if cfg.get("permitemptypasswords") == "yes":
        out.append(SshFinding("permitemptypasswords", "yes", "critical", "Anmeldung mit LEEREM Passwort erlaubt",
                              "PermitEmptyPasswords no"))
    if root == "yes" and password:
        out.append(SshFinding("permitrootlogin", root, "critical", "root darf sich mit Passwort anmelden",
                              "PermitRootLogin prohibit-password (nur mit Schlüssel)"))
    elif root == "yes":
        out.append(SshFinding("permitrootlogin", root, "info", "root-Anmeldung erlaubt (Passwort ist aber aus)",
                              "PermitRootLogin prohibit-password"))
    if password:
        out.append(SshFinding("passwordauthentication", "yes", "warning", "Anmeldung mit Passwort erlaubt",
                              "Mit SSH-Schlüsseln anmelden und PasswordAuthentication no setzen"))
    try:
        tries = int(cfg.get("maxauthtries", "6"))
    except ValueError:
        tries = 6
    if tries > 6:
        out.append(SshFinding("maxauthtries", str(tries), "info", f"{tries} Versuche je Verbindung erlaubt", "MaxAuthTries 3"))
    if cfg.get("x11forwarding") == "yes":
        out.append(SshFinding("x11forwarding", "yes", "info", "X11-Weiterleitung an", "X11Forwarding no"))
    return cfg, out


F2B_STATES = ("none", "stopped", "running", "noaccess")


@dataclass
class GuardSnapshot:
    is_root: bool = False
    root_error: str | None = None
    failures: dict[str, Attacker] = field(default_factory=dict)
    logins: list[Login] = field(default_factory=list)
    fail2ban: str = "none"  # none | stopped | running | noaccess (ohne root nicht lesbar)
    jails: dict[str, dict[str, Any]] = field(default_factory=dict)
    ports: list[Port] = field(default_factory=list)
    files: dict[str, FileEntry] = field(default_factory=dict)
    ssh_log_found: bool = False
    sshd: dict[str, str] = field(default_factory=dict)
    ssh_findings: list[SshFinding] = field(default_factory=list)
    dynamic_min: int = DEFAULT_DYNAMIC_PORT_MIN
    sshd_error: str | None = None
    ssh_window_uncertain: bool = False
    ssh_window_error: str | None = None
    containers_unavailable: bool = False
    ports_unavailable: bool = False
    ssh_window_error_code: Literal["log_unavailable", "clock_unavailable"] | None = None
    ssh_journal_short: bool = False

    @property
    def banned(self) -> set[str]:
        return {ip for j in self.jails.values() for ip in j.get("banned", [])}

    @property
    def failed_total(self) -> int:
        return sum(a.count for a in self.failures.values())


class GuardOutputError(ValueError):
    pass


def _sections(output: str) -> dict[str, list[str]]:
    if len(output) > MAX_GUARD_OUTPUT_CHARS:
        raise GuardOutputError("Die Antwort des Servers ist zu groß.")
    output = strip_terminal_control_sequences(output)
    sections: dict[str, list[str]] = {}
    current: str | None = None
    # Nur am Zeilenvorschub trennen wie grep in den Befehlen: `splitlines()` trennt auch an U+2028, U+0085,
    # Formularvorschub usw., und ein Prozess- oder Benutzername mit so einem Zeichen könnte eine Abschnittsmarke
    # `@@…` vortäuschen.
    for raw in output.split("\n"):
        line = raw.rstrip("\r")
        stripped = line.strip()
        if re.fullmatch(r"@@[a-z0-9]+", stripped):
            current = stripped[2:]
            if current in sections:
                raise GuardOutputError("Die Antwort des Servers enthält doppelte Abschnitte.")
            sections[current] = []
        elif current is not None and stripped:
            sections[current].append(line)
    return sections


_TS_UNIX_RE = re.compile(r"^(\d{9,11}(?:\.\d+)?)\s")
_TS_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\S+")
_TS_SYSLOG_RE = re.compile(r"^([A-Z][a-z]{2}) +(\d{1,2}) (\d{2}):(\d{2}):(\d{2}) ")
_AUTH_FILE_HEADER = re.compile(r"^==> .* <==$")
_SYSLOG_MONTHS = {month: i for i, month in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}
# Die Meldung beginnt nach dem ersten "sshd[pid]: ", davor stehen nur Zeit und Servername. Dahinter kann der vom
# Angreifer gewählte Benutzername alles enthalten, auch ein zweites "from <ip>" oder eine ganze "Accepted ..."-Meldung.
# Darum Muster nur am Meldungsanfang, und bei "Invalid user" gilt das letzte "from <ip>" (das hängt sshd selbst an).
_MSG_START_RE = re.compile(r"^.*?\bsshd(?:-session|-auth)?\[\d+\]: ")
_FAILED_RE = re.compile(r"Failed (?:password|publickey) for (?P<invalid>invalid user )?(?P<user>\S+) from (?P<ip>\S+) port")
_INVALID_RE = re.compile(r"Invalid user (?P<user>.*) from (?P<ip>\S+)(?: port \d+)?\s*$")
_AUTHUSER_RE = re.compile(r"Connection closed by authenticating user (?P<user>\S+) (?P<ip>\S+) port")
_ACCEPTED_RE = re.compile(r"Accepted (?P<method>\S+) for (?P<user>\S+) from (?P<ip>\S+) port")


_IP_CHARS_RE = re.compile(r"[0-9A-Fa-f:.]+")


def _auth_timestamp(line: str, end: datetime) -> datetime | None:
    try:
        if unix := _TS_UNIX_RE.match(line):
            return datetime.fromtimestamp(float(unix[1]), UTC)
        if iso := _TS_ISO_RE.match(line):
            return datetime.fromisoformat(iso[0])
        if syslog := _TS_SYSLOG_RE.match(line):
            month = _SYSLOG_MONTHS[syslog[1]]
            day, hour, minute, second = map(int, syslog.groups()[1:])
            year = end.year if (month, day) <= (end.month, end.day) else end.year - 1
            return datetime(year, month, day, hour, minute, second)
    except (KeyError, OSError, OverflowError, ValueError):
        pass
    return None


def _auth_time_bounds(candidates: list[tuple[datetime, ...]]) -> list[tuple[datetime, ...]]:
    """Frühester und spätester Zeitpunkt je Zeile bei chronologischer Reihenfolge in derselben Datei."""
    earliest: list[datetime] = []
    for times in candidates:
        lower = next((ts for ts in times if not earliest or earliest[-1] <= ts), None)
        if lower is None:
            return candidates  # Die Reihenfolge widerspricht den Zeitstempeln.
        earliest.append(lower)
    latest: list[datetime] = []
    for times in reversed(candidates):
        latest.append(times[-1] if not latest or times[-1] <= latest[-1] else times[0])
    return list(zip(earliest, reversed(latest), strict=True))


def _recent_auth_file(
    lines: list[str], start: datetime, end: datetime, local_windows: list[tuple[datetime, datetime]],
    repeated: tuple[datetime, datetime] | None,
) -> tuple[list[tuple[datetime, str]], bool]:
    selected: dict[int, datetime] = {}
    repeated_rows: list[int] = []
    candidates: list[tuple[datetime, ...]] = []
    uncertain = False
    local_bounds = [(lower.replace(tzinfo=None), upper.replace(tzinfo=None), lower.tzinfo) for lower, upper in local_windows]
    if repeated is not None:
        after, before = repeated
        repeat_start, repeat_end = after.replace(tzinfo=None), before.replace(tzinfo=None)
        earliest_repeat = repeat_start.replace(tzinfo=before.tzinfo)
        latest_repeat = repeat_end.replace(tzinfo=after.tzinfo)
    for index, line in enumerate(lines):
        ts = _auth_timestamp(line, end)
        if ts is None:
            uncertain = uncertain or _MSG_START_RE.match(line) is not None
            continue
        if ts.tzinfo is not None:
            if repeated is not None and earliest_repeat <= ts < latest_repeat:
                repeated_rows.append(index)
                candidates.append((ts,))
            elif start <= ts <= end:
                selected[index] = ts
        elif repeated is not None and repeat_start <= ts < repeat_end:
            repeated_rows.append(index)
            candidates.append((ts.replace(tzinfo=before.tzinfo), ts.replace(tzinfo=after.tzinfo)))
        else:
            for lower, upper, offset in local_bounds:
                if lower <= ts <= upper:
                    selected[index] = ts.replace(tzinfo=offset)
                    break

    for index, times in zip(repeated_rows, _auth_time_bounds(candidates), strict=True):
        in_window = [start <= ts <= end for ts in times]
        if all(in_window):
            selected[index] = times[0]
        elif any(in_window):
            uncertain = True
    return [(selected[index], line) for index, line in enumerate(lines) if index in selected], uncertain


def _recent_auth_lines(lines: list[str], clock: list[str], clock_change: list[str]) -> tuple[list[str], bool] | None:
    try:
        start, end = map(datetime.fromisoformat, clock)
    except ValueError:
        return None
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        return None
    # Die Zeitmarke aus der Shell hat Sekundenauflösung.
    end = end.replace(microsecond=999_999)
    clock_uncertain = clock_change == ["!partial"]
    # Ohne belastbare Zeitzoneninfo sind nur Zeitstempel mit Offset eindeutig.
    local_windows = [] if clock_uncertain else [(start, end)]
    repeated = None
    try:
        transition = datetime.fromtimestamp(int(clock_change[0]), UTC) if clock_change else None
        before_tz = datetime.strptime(clock_change[1], "%z").tzinfo if len(clock_change) > 1 else start.tzinfo
    except (OSError, OverflowError, ValueError):
        transition = None
    if transition is not None and transition <= end:
        before, after = transition.astimezone(before_tz), transition.astimezone(end.tzinfo)
        local_before, local_after = before.replace(tzinfo=None), after.replace(tzinfo=None)
        if local_after < local_before:
            repeated = (after, before)
        if start < transition:
            local_windows = [(start, before - datetime.resolution), (after, end)]
    elif not clock_uncertain and start.utcoffset() > end.utcoffset():
        # Ohne Umschaltzeitpunkt kommen bei einer Rückstellung beide Offsets infrage.
        local_windows.append((start.astimezone(end.tzinfo), end.astimezone(start.tzinfo)))

    files: list[list[str]] = [[]]
    for line in lines:
        if _AUTH_FILE_HEADER.fullmatch(line):
            if files[-1]:
                files.append([])
        else:
            files[-1].append(line)
    recent = []
    uncertain = clock_uncertain
    for file_lines in files:
        file_recent, file_uncertain = _recent_auth_file(file_lines, start, end, local_windows, repeated)
        recent.extend(file_recent)
        uncertain |= file_uncertain
    if len(recent) > _SSH_LOG_LIMIT:
        recent.sort(key=lambda entry: entry[0])
        uncertain = True
    return [line for _, line in recent[-_SSH_LOG_LIMIT:]], uncertain


def _valid_ip(ip: str) -> bool:
    """Nur echte Adressen ohne IPv6-Scope-ID: `ipaddress` lässt hinter `%` fast alles durch (`fe80::1%$(id)`), und
    die SSH-Zeilen kommen vom Angreifer. So eine "IP" darf nie als Angreifer erscheinen oder gesperrt werden."""
    if not _IP_CHARS_RE.fullmatch(ip):
        return False
    try:
        ipaddress.ip_address(ip)
        return True
    except ValueError:
        return False


def _journal_auth_message(line: str) -> tuple[str, float] | None:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict):
        return None
    if row.get("_SYSTEMD_UNIT") not in ("ssh.service", "sshd.service") and row.get("SYSLOG_IDENTIFIER") not in (
        "sshd", "sshd-session", "sshd-auth",
    ):
        return None
    message = row.get("MESSAGE")
    timestamp = row.get("__REALTIME_TIMESTAMP")
    if not isinstance(message, str) or "\n" in message or "\r" in message:
        return None
    if not isinstance(timestamp, str) or not re.fullmatch(r"[0-9]{1,17}", timestamp):
        return None
    return message, int(timestamp) / 1_000_000


def parse_ssh(lines: list[str]) -> tuple[dict[str, Attacker], list[Login]]:
    failures: dict[str, Attacker] = {}
    logins: list[Login] = []
    for line in lines:
        if line.startswith("{"):
            journal = _journal_auth_message(line)
            if journal is None:
                continue
            msg, ts = journal
        else:
            m_msg = _MSG_START_RE.match(line)
            if not m_msg:
                continue
            m_ts = _TS_UNIX_RE.match(line)
            ts = float(m_ts.group(1)) if m_ts else None
            msg = line[m_msg.end():]
        m = _ACCEPTED_RE.match(msg)
        if m:
            if _valid_ip(m.group("ip")):
                logins.append(Login(user=m.group("user"), ip=m.group("ip"), method=m.group("method"), ts=ts))
            continue
        m = _FAILED_RE.match(msg)
        if m and m.group("invalid"):
            continue  # schon über die "Invalid user"-Zeile gezählt
        m = m or _INVALID_RE.match(msg) or _AUTHUSER_RE.match(msg)
        if not m or not _valid_ip(m.group("ip")):
            continue
        a = failures.setdefault(m.group("ip"), Attacker(ip=m.group("ip")))
        a.count += 1
        if m.group("user"):
            a.users.add(m.group("user")[:64])
        if ts:
            a.last_ts = max(a.last_ts or 0, ts)
    return failures, logins


_JAIL_FIELD_RE = re.compile(r"(Currently failed|Total failed|Currently banned|Total banned|Banned IP list):\s*(.*)$")


def parse_jails(lines: list[str]) -> tuple[str, dict[str, dict[str, Any]]]:
    state = lines[0].strip() if lines else "none"
    jails: dict[str, dict[str, Any]] = {}
    current: dict[str, Any] | None = None
    for line in lines[1:]:
        s = line.strip()
        if s.startswith("@@jail "):
            current = jails.setdefault(s[7:].strip(), {"banned": [], "currently_failed": 0, "total_failed": 0, "total_banned": 0})
            continue
        m = _JAIL_FIELD_RE.search(s)
        if current is None or not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        if key == "Banned IP list":
            current["banned"] = [ip for ip in value.split() if _valid_ip(ip)]
        else:
            try:
                current[key.lower().replace(" ", "_")] = int(value)
            except ValueError:
                pass
    return state, jails


# "tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=812,fd=3))"
_PORT_RE = re.compile(r"^(?P<proto>tcp|udp)\s+\S+\s+\d+\s+\d+\s+(?P<local>\S+)\s+\S+(?P<users>.*)$")
_PORT_OWNER_RE = re.compile(r'\("(?P<proc>[^"\r\n]*)",pid=(?P<pid>[0-9]{1,10}),fd=(?P<fd>[0-9]{1,10})\)')
_PORT_INODE_RE = re.compile(r"(?:uid:[0-9]{1,10}\s+)?ino:([0-9]{1,20})(?:\s|$)")
_SOCKET_FD_RE = re.compile(r"fd\|([0-9]{1,10})\|([0-9]{1,10})\|([0-9]{1,20})")
_PROC_PORT_RE = re.compile(r"proc\|(tcp6?|udp6?)\|([0-9A-F]{8}|[0-9A-F]{32}):([0-9A-F]{4})\|(0A|07)\|([1-9][0-9]{0,19})")
_CONTAINER_RE = re.compile(r"^(?P<id>[0-9a-f]{64})\|/(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]{0,127})\|(?P<image>[^|]+)\|host\|(?P<pid>[1-9][0-9]{0,9})$")


def _port_owners(value: str) -> tuple[list[tuple[str, int, str]] | None, str | None]:
    """Liest Socket-Besitzer und die dazugehörige Inode-Nummer."""
    value = value.strip()
    inode = _PORT_INODE_RE.match(value)
    if not value or inode:
        return [], inode[1] if inode else None
    if not value.startswith("users:("):
        return None, None
    out: list[tuple[str, int, str]] = []
    pos = len("users:(")
    while True:
        match = _PORT_OWNER_RE.match(value, pos)
        if match is None:
            return None, None
        out.append((match["proc"], int(match["pid"]), match["fd"]))
        pos = match.end()
        if value[pos:pos + 1] == ")":
            extra = value[pos + 1:]
            if not extra:
                return out, None
            inode = _PORT_INODE_RE.match(extra.lstrip())
            return (out, inode[1]) if extra[0].isspace() and inode else (None, None)
        if value[pos:pos + 1] != ",":
            return None, None
        pos += 1


def _proc_port_inodes(lines: list[str]) -> dict[tuple[str, str, int], set[str]]:
    if not lines or lines[0] not in ("!proc-net:1", "!proc-net:256"):
        return {}
    little_endian = lines[0] == "!proc-net:1"
    inodes: dict[tuple[str, str, int], set[str]] = {}
    for line in lines[1:]:
        match = _PROC_PORT_RE.fullmatch(line)
        if not match:
            continue
        table, address, port, state, inode = match.groups()
        proto = table[:3]
        if (len(address) != (32 if table.endswith("6") else 8)
                or state != ("0A" if proto == "tcp" else "07")):
            continue
        raw = bytes.fromhex(address)
        if little_endian:
            raw = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
        ip = ipaddress.ip_address(raw)
        number = int(port, 16)
        inodes.setdefault((proto, str(ip), number), set()).add(inode)
        if ip.is_unspecified:
            inodes.setdefault((proto, "*", number), set()).add(inode)
    return inodes


def _plain_port_inode(inodes: dict[tuple[str, str, int], set[str]], proto: str, address: str, port: int) -> str | None:
    # /proc/net führt die IP ohne Schnittstelle. Socket und Besitzer müssen dieselbe Inode belegen.
    address = address.split("%", 1)[0].strip("[]")
    if address != "*":
        try:
            address = str(ipaddress.ip_address(address))
        except ValueError:
            return None
    matches = inodes.get((proto, address, port))
    return next(iter(matches)) if matches and len(matches) == 1 else None


_DOCKER_CGROUP_RE = re.compile(r"/(?:docker-([0-9a-f]{64})\.scope|([0-9a-f]{64}))(?=/|$)")


def _shared_docker_cgroups(memberships: list[CgroupMemberships]) -> set[str]:
    roots = [
        {(hierarchy, path[:match.end()], match[1] or match[2])
         for hierarchy, path in paths.items() for match in _DOCKER_CGROUP_RE.finditer(path)}
        for paths in memberships
    ]
    return {cid for _, _, cid in set.intersection(*roots)}


def _cgroup_paths(cgroups: list[str], *, encoded: bool = False) -> CgroupPaths:
    records: dict[int, list[str]] = {}
    for line in cgroups:
        pid, separator, value = line.partition("|")
        if separator and len(pid) <= 10 and pid.isascii() and pid.isdecimal():
            records.setdefault(int(pid), []).append(value)
    groups: CgroupPaths = {}
    for pid, lines in records.items():
        if encoded:
            if len(lines) != 1:
                continue
            try:
                data = b64decode(lines[0], validate=True).decode("utf-8", errors="surrogateescape")
            except ValueError:
                continue
            lines = data.removesuffix("\n").split("\n")
        memberships = _cgroup_memberships(lines)
        if memberships:
            groups[pid] = memberships
    return groups


def _cgroup_memberships(lines: list[str]) -> CgroupMemberships:
    memberships: CgroupMemberships = {}
    hierarchies: set[str] = set()
    for line in lines:
        parts = line.split(":", 2)
        if len(parts) != 3:
            return {}
        hierarchy, controllers, path = parts
        # Ein Zeilenumbruch im Pfad kann eine zweite Mitgliedschaft vortäuschen.
        if (not re.fullmatch(r"0|[1-9][0-9]*", hierarchy) or hierarchy in hierarchies
                or not path.startswith("/") or len(path) > 4096):
            return {}
        hierarchies.add(hierarchy)
        memberships[hierarchy, controllers] = path
    return memberships


def matches_cgroup_roots(memberships: CgroupMemberships, roots: Iterable[tuple[str, str, str]]) -> bool:
    for hierarchy, controllers, root in roots:
        path = memberships.get((hierarchy, controllers), "")
        if path != root and not path.startswith(root + "/"):
            return False
    return True


def _home_assistant_pids(containers: list[str], groups: CgroupPaths) -> dict[int, HomeAssistantContainer]:
    found: dict[str, HomeAssistantContainer] = {}
    seen: set[str] = set()
    for line in containers:
        match = _CONTAINER_RE.fullmatch(line.strip())
        if not match:
            continue
        image = match.group("image").split("@", 1)[0].split(":", 1)[0].lower()
        if image in {"ghcr.io/home-assistant/home-assistant", "homeassistant/home-assistant"}:
            container_id = match.group("id")
            if container_id in seen:
                found.pop(container_id, None)
                continue
            seen.add(container_id)
            # Gemeinsame Hierarchien wie `/` belegen keine Containerzugehörigkeit.
            memberships = groups.get(int(match.group("pid")), {})
            roots = tuple(
                (hierarchy, controllers, path) for (hierarchy, controllers), path in memberships.items()
                if {container_id, f"docker-{container_id}.scope"} & set(path.split("/"))
            )
            if roots:
                found[container_id] = HomeAssistantContainer(container_id, match.group("name"), roots)
    by_root: dict[tuple[str, str, str], list[HomeAssistantContainer]] = {}
    for container in found.values():
        # Eine erforderliche Hierarchie reicht als Index, die übrigen werden beim Treffer geprüft.
        by_root.setdefault(container.cgroup_roots[0], []).append(container)
    if not by_root:
        return {}
    out: dict[int, HomeAssistantContainer] = {}
    for pid, memberships in groups.items():
        matches = []
        for (hierarchy, controllers), path in memberships.items():
            while path:
                for container in by_root.get((hierarchy, controllers, path), ()):
                    if matches_cgroup_roots(memberships, container.cgroup_roots):
                        matches.append(container)
                path = path.rpartition("/")[0]
        if len(matches) == 1:
            out[pid] = matches[0]
    return out


def parse_port_range(lines: list[str]) -> int:
    """Untergrenze des dynamischen Portbereichs aus `ip_local_port_range` ("32768 60999")."""
    for line in lines:
        m = re.match(r"^\s*([0-9]{1,5})\s+([0-9]{1,5})\s*$", line)
        # Untergrenze mindestens 10000, sonst rutschen feste Kernel-Ports (z. B. 2049) in den Sammeleintrag
        if m and 10000 <= int(m.group(1)) <= int(m.group(2)) <= 65535:
            return int(m.group(1))
    return DEFAULT_DYNAMIC_PORT_MIN


def _on_tailscale(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.strip("[]"))
    except ValueError:
        return False
    return any(ip.version == net.version and ip in net for net in TAILSCALE_NETS)


@dataclass(frozen=True)
class PortRange:
    process: str
    proto: str
    low: int
    high: int


def port_ranges(entries: object) -> list[PortRange]:
    """Die gültigen Einträge der Einstellung "guard_port_ranges", höchstens die ersten PORT_RANGES_MAX. Ein fehlerhafter
    Eintrag gilt nicht, ein zu breiter wird auf PORT_RANGE_MAX_SPAN Ports gekürzt; die übrigen Ports melden einzeln."""
    if not isinstance(entries, list):
        return []
    out: list[PortRange] = []
    for entry in entries[:PORT_RANGES_MAX]:
        if not isinstance(entry, dict):
            continue
        name, protocol = entry.get("name"), entry.get("protocol", "udp")
        bounds = [entry.get("from"), entry.get("to")]
        if not isinstance(name, str) or not PORT_RANGE_PROCESS_RE.fullmatch(name) or protocol not in ("udp", "tcp", "both"):
            continue
        if not all(isinstance(b, int) and not isinstance(b, bool) and 1 <= b <= 65535 for b in bounds):
            continue
        low, high = sorted(bounds)
        wide = entry.get("wide") is True
        if wide or entry.get("allow_low") is not True:
            low = max(low, PORT_RANGE_LOW_MIN)
        if not wide:
            high = min(high, low + PORT_RANGE_MAX_SPAN - 1)
        if low > high:
            continue
        for proto in ("udp", "tcp") if protocol == "both" else (protocol,):
            out.append(PortRange(name.lower(), proto, low, high))
    return out


def _builtin_allows(name: str, proto: str, address: str) -> bool:
    """Darf ein Port des eingebauten Programms `name` auf diesem Protokoll als wechselnd gelten?"""
    if proto == "udp":
        return True
    if name == "tailscaled":
        return _on_tailscale(address)
    return name in TCP_DYNAMIC_PROCESSES


def parse_ports(lines: list[str], *, dynamic_processes: list[str] | None = None, dynamic_min: int = DEFAULT_DYNAMIC_PORT_MIN,
                is_root: bool = True, ranges: list[PortRange] | None = None,
                home_assistant_pids: dict[int, HomeAssistantContainer] | None = None,
                cgroups: CgroupPaths | None = None, socket_fds: set[tuple[int, str, str]] | None = None) -> list[Port]:
    """Wertet `ss -tulnp` aus. Zufällige Ports (>= `dynamic_min`) wechselnder Programme und Kernel-Sockets bekommen
    einen Schlüssel ohne Port, sonst meldet jeder Neustart 15 "neue" Ports; RPC-Dienste zählen auch im Bereich
    600-1023 so. Ports in einem eigenen Bereich (`ranges`) zählen je Bereich als ein Eintrag."""
    builtin = {n.lower() for n in DEFAULT_DYNAMIC_PROCESSES}
    configured = {n.strip().lower() for n in (dynamic_processes or []) if isinstance(n, str) and n.strip()}
    # Eine ausdrückliche Einstellung für cloudflared gilt auch für TCP.
    extra = configured - (builtin - {"cloudflared"})
    ports: dict[str, Port] = {}
    seen: dict[str, set[int]] = {}
    proc_inodes = _proc_port_inodes(lines)
    for line in lines:
        m = _PORT_RE.match(line.strip())
        if not m:
            continue
        local = m.group("local")
        addr, _, port = local.rpartition(":")
        if len(port) > 5 or not port.isascii() or not port.isdecimal():
            continue
        num = int(port)
        proto = m.group("proto")
        owners, inode = _port_owners(m.group("users"))
        if owners and inode is None and proc_inodes:
            inode = _plain_port_inode(proc_inodes, proto, addr, num)
        verified = bool(owners) and socket_fds is not None and inode is not None and all(
            (pid, fd, inode) in socket_fds for _, pid, fd in owners
        )
        proc = owners[0][0] if owners else None
        unreadable = False
        span = None
        if owners is None:
            # Ungültige Besitzer sind keine Kernel-Sockets und dürfen keine Sammelfreigabe übernehmen.
            dynamic = False
        elif proc:
            # Der Name allein ist fälschbar, darum zählen eingebaute Programme nur auf ihren echten Protokollen.
            lower = proc.lower()
            span = next(((r.low, r.high) for r in ranges or () if r.process == lower and r.proto == proto
                         and r.low <= num <= r.high), None)
            allowed = lower in extra or (lower in builtin and _builtin_allows(lower, proto, addr.split("%")[0]))
            dynamic = span is not None or (allowed and (
                num >= dynamic_min
                or (lower in RESERVED_DYNAMIC_PROCESSES and RESERVED_DYNAMIC_PORT_MIN <= num <= RESERVED_DYNAMIC_PORT_MAX)
            ))
        # Sockets ohne Prozess gelten nur mit root als Kernel-Sockets: Ohne root sind auch normale Programme namenlos,
        # und eine neue Hintertür bliebe hinter dem Sammeleintrag verborgen. Nur UDP wird auch dann zusammengefasst
        # (Zufallsports sind dort der Normalfall: Tailscale, DHCP, mDNS), ein TCP-Dienst bleibt einzeln sichtbar.
        elif is_root:
            dynamic = num >= dynamic_min
        else:
            dynamic = unreadable = proto == "udp" and num >= dynamic_min
        container = None
        if owners and verified and home_assistant_pids and num >= dynamic_min:
            containers = {home_assistant_pids.get(pid) for _, pid, _ in owners}
            if len(containers) == 1:
                [container] = containers
                dynamic = dynamic or container is not None
            else:
                # Teilen sich verschiedene Besitzer den Socket, bleibt der Port einzeln sichtbar.
                dynamic = unreadable = False
                span = None
        p = Port(proto=proto, address=addr, port=num, process=proc, dynamic=dynamic, unreadable=unreadable, span=span,
                 container=container.name if container else None, container_id=container.id if container else None,
                 container_cgroups=container.cgroup_roots if container else ())
        # IPv4 und IPv6 desselben Dienstes nur einmal zeigen, die öffentliche Adresse gewinnt.
        key = p.approval_key
        existing = ports.get(key)
        seen.setdefault(key, set()).add(num)
        if existing is None or (p.public and not existing.public):
            if existing is not None:
                p.listener_keys = existing.listener_keys
                p.public_listener_keys = existing.public_listener_keys
                p.socket_ids = existing.socket_ids
                p.binding_socket_ids = existing.binding_socket_ids
                p.public_socket_ids = existing.public_socket_ids
                p.socket_containers = existing.socket_containers
                p.socket_cgroups = existing.socket_cgroups
                p.unverified_public = existing.unverified_public
            ports[key] = p
        group = ports[key]
        group.listener_keys.add(p.listener_key)
        if p.public:
            group.public_listener_keys.add(p.listener_key)
        if cgroups is not None:
            socket_id = None
            if num >= dynamic_min and owners and verified and all(pid in cgroups for _, pid, _ in owners):
                memberships = sorted((name, pid, sorted(cgroups[pid].items())) for name, pid, _ in owners)
                binding = (proto, addr, num)
                socket_id = sha256(repr((*binding, memberships, inode)).encode()).hexdigest()
                binding_id = sha256(repr((*binding, inode)).encode()).hexdigest()
                group.binding_socket_ids[socket_id] = binding_id
                owner_groups = [cgroups[pid] for _, pid, _ in owners]
                group.socket_containers[socket_id] = _shared_docker_cgroups(owner_groups)
                group.socket_cgroups[socket_id] = owner_groups
                if p.public:
                    group.public_socket_ids[socket_id] = binding_id
            elif p.public:
                group.unverified_public = True
            group.socket_ids.add(socket_id)
    for key, p in ports.items():
        if p.dynamic:
            p.count = len(seen[key])
    return sorted(ports.values(), key=lambda p: (p.dynamic, p.port, p.proto))


_LEGACY_PORT_KEY_RE = re.compile(r"^(?P<proto>tcp|udp)/(?P<port>\d+)/(?P<proc>.+)$")


def port_is_known(port: Port, known: set[str], *, dynamic_min: int = DEFAULT_DYNAMIC_PORT_MIN,
                  known_local: set[str] | None = None) -> bool:
    """Ist der Port im bestätigten Stand? Ältere Stände kennen Ports mit Nummer je Programm ("udp/58094/rpc.mountd");
    sie decken den Sammeleintrag ab, damit nicht überall auf einmal "neue" Ports gemeldet werden."""
    key = port.approval_key
    if key in known or (not port.public and known_local is not None and key in known_local):
        return True
    if port.container is not None:
        return False
    known_for_binding = known if port.public or known_local is None else known | known_local
    if port.span is not None:
        low, high = port.span
        return any(
            m.group("proto") == port.proto and m.group("proc") == port.process and low <= int(m.group("port")) <= high
            for m in map(_LEGACY_PORT_KEY_RE.match, known_for_binding) if m
        )
    if not port.dynamic:
        return False
    legacy_proc = port.process or "?"
    for k in known_for_binding:
        m = _LEGACY_PORT_KEY_RE.match(k)
        if not m or m.group("proto") != port.proto or m.group("proc") != legacy_proc:
            continue
        num = int(m.group("port"))
        reserved = legacy_proc.lower() in RESERVED_DYNAMIC_PROCESSES and RESERVED_DYNAMIC_PORT_MIN <= num <= RESERVED_DYNAMIC_PORT_MAX
        if num >= dynamic_min or reserved:
            return True
    return False


def parse_files(lines: list[str], *, binary: bool) -> dict[str, FileEntry]:
    out: dict[str, FileEntry] = {}
    for line in lines:
        parts = line.strip().split(" ", 6)
        if len(parts) < 7 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            continue
        sha, mode, owner, mtime, size, verify, path = parts
        try:
            if path.startswith("b64:"):
                raw = b64decode(path[4:], validate=True)
                if not raw.startswith(b"/"):
                    continue
                try:
                    path = raw.decode("utf-8")
                except UnicodeDecodeError:
                    path = "b64:" + b64encode(raw).decode("ascii")
            elif not path.startswith("/"):
                continue
            out[path] = FileEntry(path=path, sha256=sha, mode=mode, owner=owner, mtime=float(mtime), size=int(size),
                                  verify=verify, binary=binary)
        except ValueError:
            continue
    return out


def _raw_file_path(key: str) -> bytes | None:
    if not key.startswith("b64:"):
        return None
    try:
        raw = b64decode(key[4:], validate=True)
    except ValueError:
        return None
    return raw if raw.startswith(b"/") else None


def file_path(key: str) -> str:
    raw = _raw_file_path(key)
    if raw is None:
        return key
    # Der Vorsatz unterscheidet den Anzeigenamen von einem gültigen absoluten Pfad.
    return "[Rohbytes] " + raw.replace(b"\\", b"\\\\").decode("utf-8", errors="backslashreplace")


def legacy_file_keys(keys: Iterable[str]) -> dict[str, list[str]]:
    aliases: dict[str, list[str]] = {}
    for key in keys:
        if (raw := _raw_file_path(key)) is not None:
            path = raw.decode("utf-8", errors="replace")
            aliases.setdefault(path, []).append(key)
    return aliases


def migrate_file_keys(accepted: dict[str, Any], current: dict[str, FileEntry]) -> None:
    for path, keys in legacy_file_keys(current).items():
        if len(keys) == 1 and path in accepted and path not in current:
            accepted[keys[0]] = accepted.pop(path)


def parse_guard(output: str, dynamic_processes: list[str] | None = None, ranges: list[PortRange] | None = None) -> GuardSnapshot:
    s = _sections(output)
    uid_rows = s.get("uid", [])
    uid = uid_rows[-1].strip() if uid_rows else ""
    root_error = None
    if "uid" not in s:
        root_error = "Root-Prüfung „id -u“ fehlgeschlagen: Der UID-Abschnitt fehlt."
    elif not uid_rows:
        root_error = "Root-Prüfung „id -u“ fehlgeschlagen: Die Ausgabe war leer."
    elif not re.fullmatch(r"[0-9]{1,10}", uid):
        root_error = ("Root-Prüfung „id -u“ fehlgeschlagen: Die letzte Ausgabezeile war keine gültige UID "
                      f"({len(uid_rows)} Zeilen, Inhalt ausgeblendet).")
    dynamic_min = parse_port_range(s.get("range", []))
    ssh_rows = s.get("ssh", [])
    ssh_lines = [line for line in ssh_rows if line not in {"!partial", "!unavailable", "!journal-short"}]
    ssh_log_found = "ssh" in s and "!unavailable" not in ssh_rows
    ssh_journal_short = "!journal-short" in ssh_rows
    ssh_window_uncertain = ssh_journal_short or "!partial" in ssh_rows
    ssh_window_error = None
    ssh_window_error_code: Literal["log_unavailable", "clock_unavailable"] | None = None
    if "!unavailable" in ssh_rows:
        ssh_lines = []
        ssh_window_error = "Die SSH-Protokolle konnten nicht gelesen werden."
        ssh_window_error_code = "log_unavailable"
    elif "sshclock" in s:
        recent = _recent_auth_lines(ssh_lines, s["sshclock"], s.get("sshclockchange", []))
        if recent is None:
            ssh_lines = []
            ssh_window_error = "Das SSH-Zeitfenster konnte nicht bestimmt werden."
            ssh_window_error_code = "clock_unavailable"
        else:
            ssh_lines, auth_uncertain = recent
            ssh_window_uncertain |= auth_uncertain
    failures, logins = parse_ssh(ssh_lines)
    state, jails = parse_jails(s.get("f2b", []))
    files = parse_files(s.get("files", []), binary=False)
    files.update(parse_files(s.get("bins", []), binary=True))
    sshd, ssh_findings = check_sshd(s.get("sshd", []))
    sshd_error_lines = (line[1:].strip() for line in s.get("sshderror", []) if line.startswith("!"))
    sshd_error = " ".join(dict.fromkeys(sshd_error_lines))[:300]
    if "Missing privilege separation directory: /run/sshd" in sshd_error:
        sshd_error = SSHD_RUNTIME_MISSING
    containers = s.get("containers", [])
    ports = s.get("ports", [])
    cgroups64 = s.get("cgroups64", [])
    port_data_size = sum(len(line) + 1 for section in (ports, containers, cgroups64) for line in section)
    ports_unavailable = "!unavailable" in ports or port_data_size > MAX_PORT_DATA_CHARS
    open_ports = []
    if not ports_unavailable:
        groups = {}
        socket_fds = set()
        if "!socket-fds" in cgroups64:
            groups = _cgroup_paths(cgroups64, encoded=True)
            socket_fds = {(int(m[1]), m[2], m[3]) for line in cgroups64 if (m := _SOCKET_FD_RE.fullmatch(line))}
        open_ports = parse_ports(
            ports, dynamic_processes=dynamic_processes, dynamic_min=dynamic_min, is_root=uid == "0", ranges=ranges,
            home_assistant_pids=_home_assistant_pids(containers, groups), cgroups=groups, socket_fds=socket_fds,
        )
    # Ältere Hilfsskripte liefern beim Ausfall und bei leerer Docker-Liste denselben leeren Abschnitt.
    containers_unavailable = not containers or "!unavailable" in containers
    return GuardSnapshot(
        sshd=sshd, ssh_findings=ssh_findings,
        sshd_error=(sshd_error or None) if not sshd else None,
        is_root=uid == "0", root_error=root_error,
        failures=failures, logins=logins, fail2ban=state if state in F2B_STATES else "none",
        jails=jails, ports=open_ports,
        files=files, ssh_log_found=ssh_log_found, dynamic_min=dynamic_min,
        ssh_window_uncertain=ssh_window_uncertain, ssh_window_error=ssh_window_error,
        ssh_window_error_code=ssh_window_error_code,
        ssh_journal_short=ssh_journal_short,
        containers_unavailable=containers_unavailable,
        ports_unavailable=ports_unavailable,
    )


# --- Vergleich mit dem bestätigten Stand ---


@dataclass
class Change:
    path: str
    change: str  # changed | added | removed
    severity: str  # info | warning | critical
    note: str
    auto_accept: bool = False


_CRITICAL_FILES = ("/etc/ld.so.preload", "authorized_keys", "/etc/sudoers", "/etc/passwd", "/etc/shadow")


def guard_complete(output: str) -> bool:
    """Ob die Abfrage bis zum Ende kam; fehlt der Datei-Abschnitt, hieße jede Datei fälschlich „gelöscht“."""
    try:
        sections = _sections(output)
    except GuardOutputError:
        return False
    return "files" in sections and "end" in sections


def diff_files(accepted: dict[str, dict[str, Any]], current: dict[str, FileEntry]) -> list[Change]:
    changes: list[Change] = []
    for path, entry in current.items():
        old = accepted.get(path)
        if old is None:
            sev = "critical" if path == "/etc/ld.so.preload" else "warning"
            note = "neu angelegt"
            if "authorized_keys" in file_path(path):
                note = "neue SSH-Schlüsseldatei – wer darf sich hier anmelden?"
            changes.append(Change(path=path, change="added", severity=sev, note=note))
            continue
        same_metadata = old.get("mode") == entry.mode and old.get("owner") == entry.owner
        if old.get("sha256") == entry.sha256 and same_metadata:
            continue
        if entry.binary and (entry.verify != "pkg-ok" or same_metadata):
            if entry.verify == "pkg-ok":
                changes.append(Change(path=path, change="changed", severity="info", note="durch Paket-Update geändert (passt zum Paket)", auto_accept=True))
            elif entry.verify == "pkg-mismatch":
                changes.append(Change(path=path, change="changed", severity="critical",
                                      note="Programmdatei passt NICHT zum installierten Paket – mögliches Rootkit!"))
            else:
                changes.append(Change(path=path, change="changed", severity="warning", note="Programmdatei geändert"))
            continue
        what = []
        if old.get("sha256") != entry.sha256:
            what.append("Inhalt")
        if old.get("mode") != entry.mode:
            what.append(f"Rechte {old.get('mode')} → {entry.mode}")
        if old.get("owner") != entry.owner:
            what.append(f"Besitzer {old.get('owner')} → {entry.owner}")
        sev = "critical" if path == "/etc/ld.so.preload" else "warning"
        changes.append(Change(path=path, change="changed", severity=sev, note=", ".join(what) + " geändert"))
    for path in accepted:
        if path not in current:
            display = file_path(path)
            severity = "warning" if any(k in display for k in _CRITICAL_FILES) else "info"
            changes.append(Change(path=path, change="removed", severity=severity, note="gelöscht"))
    return changes


# --- Eigene Einrichtung durch Nodvard Deck ---

# Welche Aktion des Einrichtungsbefehls (laut seiner Ausgabe) eine Konto-Datei ändern darf.
_SETUP_ACCOUNT_ACTIONS = {
    "/etc/passwd": {"user_created"}, "/etc/shadow": {"user_created"},
    "/etc/group": {"user_created", "groups_added"}, "/etc/gshadow": {"user_created", "groups_added"},
}
_SETUP_USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")


@dataclass(frozen=True)
class SetupRun:
    """Der letzte Lauf des Einrichtungsbefehls durch Nodvard Deck (`Host.metadata["setup_run"]`, vom Kern)."""

    start: float
    end: float
    key: str
    user: str
    actions: frozenset[str]
    files: dict[str, Any]
    sudoers: dict[str, Any]
    legacy_sudoers: dict[str, Any]
    removed_sudoers: dict[str, Any] = field(default_factory=dict)


def _timestamp(value: Any) -> float:
    moment = datetime.fromisoformat(value)
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


def setup_run(metadata: dict[str, Any] | None) -> SetupRun | None:
    run = (metadata or {}).get("setup_run")
    if not isinstance(run, dict):
        return None
    try:
        start, end = _timestamp(run["from"]), _timestamp(run["to"])
    except (KeyError, TypeError, ValueError):
        return None
    user, actions = run.get("user"), run.get("actions")

    def mapping(key: str) -> dict[str, Any]:
        value = run.get(key)
        return value if isinstance(value, dict) else {}

    return SetupRun(
        start=start, end=end, key=str(run["to"]), user=user if isinstance(user, str) else "",
        actions=frozenset(a for a in actions if isinstance(a, str)) if isinstance(actions, list) else frozenset(),
        files=mapping("files"), sudoers=mapping("sudoers"), legacy_sudoers=mapping("legacy_sudoers"),
        removed_sudoers=mapping("removed_sudoers"),
    )


def _keys_file(user: str) -> str:
    return "/root/.ssh/authorized_keys" if user == "root" else f"/home/{user}/.ssh/authorized_keys"


def _same(entry: FileEntry | dict[str, Any] | None, state: Any) -> bool:
    """Gleicher Stand wie gemeldet (Prüfsumme, Rechte, Besitzer), oder beide fehlen."""
    if entry is None or state is None:
        return entry is None and state is None
    if not isinstance(state, dict):
        return False
    if isinstance(entry, FileEntry):
        values = (entry.sha256, entry.mode, entry.owner)
    else:
        values = (entry.get("sha256"), entry.get("mode"), entry.get("owner"))
    return values == (state.get("sha256"), state.get("mode"), state.get("owner"))


def adopted_by_setup(change: Change, entry: FileEntry | None, old: dict[str, Any] | None, run: SetupRun) -> bool:
    """Erkennt eigene Einrichtungsänderungen nur anhand bestätigter Aktionen und exakt passender Dateistände."""
    user, path = run.user, change.path
    if not _SETUP_USER_RE.fullmatch(user):
        return False
    if old is not None and entry is not None and old.get("sha256") == entry.sha256:
        return False
    name = path.rsplit("/", 1)[-1]
    if path.startswith("/etc/sudoers.d/"):
        if entry is None:
            if old is None:
                return False
            legacy = run.legacy_sudoers.get(path)
            if name == f"lattice-{user}" and "legacy_rule_removed" in run.actions and isinstance(legacy, str):
                return old.get("sha256") == legacy
            removed = run.removed_sudoers.get(path)
            return (
                name in (f"nodvard-{user}", f"lattice-{user}") and "full_rule_removed" in run.actions
                and isinstance(removed, str) and old.get("sha256") == removed
            )
        own = name == f"nodvard-{user}" or re.fullmatch(rf"nodvard_[a-z][a-z0-9-]{{1,63}}_{re.escape(user)}", name)
        expected = run.sudoers.get(path)
        return bool(own) and isinstance(expected, str) and entry.sha256 == expected and (entry.mode, entry.owner) == ("440", "root")
    keys_file = path == _keys_file(user)
    if path in _SETUP_ACCOUNT_ACTIONS:
        allowed = bool(_SETUP_ACCOUNT_ACTIONS[path] & run.actions)
    else:
        allowed = keys_file and bool({"key_added", "key_fixed"} & run.actions)
    state = run.files.get(path)
    if not allowed or entry is None or not isinstance(state, dict) or "before" not in state or "after" not in state:
        return False
    if not _same(entry, state["after"]) or not _same(old, state["before"]):
        return False
    if old is None or (old.get("mode"), old.get("owner")) != (entry.mode, entry.owner):
        # Neu angelegt oder andere Rechte: nur die eigene Schlüsseldatei, so wie der Befehl sie setzt.
        return keys_file and entry.mode == "600" and entry.owner == user
    return True


def file_entry_dict(e: FileEntry) -> dict[str, Any]:
    return {"sha256": e.sha256, "mode": e.mode, "owner": e.owner, "mtime": e.mtime, "size": e.size, "verify": e.verify, "binary": e.binary}


_JAIL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# `fail2ban-client set <name> …` liest diese Namen als Einstellung des Servers, nicht als Jail:
# `set logtarget banip <ip>` legt das Protokoll von Fail2ban auf die Datei `/banip` um.
_FAIL2BAN_SETTINGS = frozenset({
    "loglevel", "logtarget", "syslogsocket", "allowipv6", "dbfile", "dbpurgeage", "dbmaxmatches", "thread",
})


def ban_args(ip: str, jail: str = "sshd", *, unban: bool = False) -> list[str]:
    """Aufruf des Hilfsskripts für dasselbe wie `ban_command` (prüft die Angaben wie dort)."""
    ban_command(ip, jail, unban=unban)
    return ["unban" if unban else "ban", ip, jail]


def ban_command(ip: str, jail: str = "sshd", *, unban: bool = False) -> str:
    """Läuft als root, deshalb IP und Jail streng prüfen und quoten; gesperrt werden nur Adressen anderer Rechner."""
    if not _valid_ip(ip):
        raise ValueError("Ungültige IP-Adresse.")
    if not valid_jail(jail):
        raise ValueError("Ungültiger Jail-Name.")
    if not unban and _never_ban(ipaddress.ip_address(ip)):
        raise ValueError(BAN_SPECIAL_REFUSED)
    return f"fail2ban-client set {shlex.quote(jail)} {'unbanip' if unban else 'banip'} {shlex.quote(ip)}"


BAN_SPECIAL_REFUSED = ("Das ist keine Adresse eines anderen Rechners (etwa 127.0.0.1 oder eine Sammeladresse), "
                       "Fail2ban kann sie nicht sinnvoll sperren.")
DECK_SELF_REFUSED = ("Über diese Adresse erreicht Nodvard Deck den Server. Eine Sperre würde Deck aussperren, und "
                     "entsperren ginge dann nur noch direkt am Server.")
DECK_ADDRESS_UNKNOWN = ("Nodvard Deck konnte nicht feststellen, über welche Adresse es mit dem Server verbunden ist. "
                        "Ohne diese Angabe sperrt Shield keine Adresse, damit sich Deck nicht selbst aussperrt. "
                        "Direkt am Server geht es mit „fail2ban-client set <Jail> banip <Adresse>“.")
BROWSER_SELF_REFUSED = ("Von dieser Adresse aus nutzt du gerade Nodvard Deck. Eine Sperre könnte dich selbst "
                        "aussperren, deshalb sperrt Shield sie nicht. Muss sie trotzdem gesperrt werden, dann von "
                        "einem anderen Rechner aus.")
NOT_BANNED_NOTE = "Die Adresse war schon nicht mehr gesperrt."
# systemd legt den Ordner beim Start des SSH-Dienstes an. Die Prüfung liest nur, sie nennt den Grund und legt nichts an.
SSHD_RUNTIME_MISSING = ("Auf dem Server fehlt der Ordner /run/sshd, deshalb ließ sich SSH nicht prüfen. "
                        "Meist läuft der SSH-Dienst gerade nicht. Prüfe ihn mit „systemctl status ssh“.")
JAILS_UNKNOWN = ("Shield weiß noch nicht, welche Jails Fail2ban auf diesem Server hat. Bitte zuerst "
                 "„Alle jetzt prüfen“, dann sperren.")
JAILS_NONE = "Fail2ban hat auf diesem Server keinen Jail eingeschaltet und kann deshalb nichts sperren."
# Die Gegenstelle der SSH-Verbindung; OpenSSH führt `SSH_CLIENT` als veraltet, `SSH_CONNECTION` beginnt genauso.
_SSH_PEER = "${SSH_CLIENT:-${SSH_CONNECTION:-}}"


def deck_address_command(output_format: str = "%s\\n") -> str:
    return f'peer="{_SSH_PEER}"; printf {shlex.quote(output_format)} "${{peer%% *}}"'


# Als angemeldeter Benutzer, nie über sudo: sudo setzt die Umgebung zurück, beide Variablen fehlen dort.
DECK_ADDRESS_COMMAND = deck_address_command()


def _never_ban(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        # Je nach Python-Version prüft `ipaddress` die eingebettete IPv4-Adresse sonst nicht mit.
        addr = addr.ipv4_mapped
    return addr.is_loopback or addr.is_unspecified or addr.is_multicast or addr.is_reserved


def canonical_ip(raw: str) -> str:
    """Die Adresse in der Schreibweise, die Fail2ban und sshd ausgeben (IPv4 auch aus `::ffff:…`); sonst ValueError."""
    text = raw.strip()
    if not _valid_ip(text):
        raise ValueError("Ungültige IP-Adresse.")
    addr = ipaddress.ip_address(text)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def valid_jail(name: object) -> bool:
    return isinstance(name, str) and _JAIL_RE.fullmatch(name) is not None and name.lower() not in _FAIL2BAN_SETTINGS


def forwarded_hosts(values: list[str]) -> list[str]:
    """Die Adressen aus `X-Forwarded-For` (Kopfzeilen, durch Kommas getrennt), ohne Port; Unlesbares bleibt stehen."""
    hosts = []
    for value in values:
        for entry in (part.strip() for part in value.split(",")):
            if entry.startswith("[") and "]" in entry:
                entry = entry[1:entry.index("]")]
            elif entry.count(":") == 1:
                entry = entry.partition(":")[0]
            if entry:
                hosts.append(entry)
    return hosts


def same_address(a: str, b: str) -> bool:
    """Ob zwei Adressen derselbe Rechner sind (IPv4 auch als `::ffff:…`); ungültige zählen nie als gleich."""
    try:
        return canonical_ip(a) == canonical_ip(b)
    except ValueError:
        return False


def was_not_banned(exit_code: int | None, output: str) -> bool:
    """Ob Fail2ban beim Entsperren nichts zu tun hatte: neuere Versionen melden `0` Adressen, ältere einen Fehler."""
    return "is not banned" in output or (exit_code == 0 and output.strip() == "0")


def is_deck_address(ip: str, output: str) -> bool:
    """Ob `ip` die Adresse ist, über die Deck den Server erreicht (Ausgabe von `DECK_ADDRESS_COMMAND`)."""
    return same_address(output.strip().partition("%")[0], ip)


def deck_address_guard(ip: str) -> str:
    """Shell-Vorspann vor sudo bzw. dem Hilfsskript: bricht ab, wenn `ip` die Adresse ist, über die Deck verbunden ist,
    oder sich das nicht feststellen lässt."""
    ip = canonical_ip(ip)
    addr = ipaddress.ip_address(ip)
    # Dropbear schreibt IPv4 bei Dual-Stack als `::ffff:…`, link-lokale IPv6 kommen mit Zone (`fe80::1%eth0`).
    forms = [shlex.quote(ip)]
    if addr.version == 4:
        forms.append(shlex.quote(f"::ffff:{ip}"))
    elif addr.is_link_local:
        forms.append(shlex.quote(ip) + "%*")
    return (
        f'peer="{_SSH_PEER}"; '
        f'case "$peer" in "") echo {shlex.quote(DECK_ADDRESS_UNKNOWN)} >&2; exit 5;; esac; '
        f'case "${{peer%% *}}" in {"|".join(forms)}) echo {shlex.quote(DECK_SELF_REFUSED)} >&2; exit 5;; esac; '
    )
