"""Update-Zentrale, reiner Teil: Befehle bauen und Ausgaben auswerten (Ausführen und Speichern: `patching.py`)."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from nodvard_sdk import strip_terminal_control_sequences

from .antivirus import HELPER_READ_VERSION, via_helper
from .detached import KEPT_BACK_MARK

_SECURITY_RE = re.compile(r"security", re.IGNORECASE)
_PKG_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9+._:~-]*[A-Za-z0-9+._:~])?$")
_PHASING_RC_RE = re.compile(r"rc (inst|all) (\d+)")
_LIST_RC_RE = re.compile(r"rc list (\d+)")
_STATUS_SECTION_RE = re.compile(r"@@([a-z]+)")
_STATUS_DATA_PREFIX = "|"
_PACKAGE_MANAGERS = {"apt", "dnf", "apk"}
_REFRESH_RC_RE = re.compile(r"rc refresh (\d+)")
_SOURCE_ERROR_RE = re.compile(
    r"^(?:[EW]: Failed to fetch |Err:\d+\s+https?://|Error: Failed to download metadata for repo |ERROR:\s+https?://"
    r"|WARNING:\s+(?:updating and opening|opening from cache|Ignoring)\s+https?://)",
    re.IGNORECASE,
)
_URL_CREDENTIALS_RE = re.compile(r"(https?://)[^/\s]*@", re.IGNORECASE)
# Statuszeilen enden mit LF. OSC-Titel können CR und DCS-Daten Unicode-Zeilentrenner enthalten.
_STATUS_CONTROL_RE = re.compile(
    r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c\x9d\r\n\v\f\x1c-\x1e\x85\u2029]*\r"
    r"[^\x07\x1b\x9c\x9d\n\v\f\x1c-\x1e\x85\u2029]*(?:\x07|\x1b\\|\x9c)"
    r"|(?:\x1bP|\x90)[^\x1b\x90\x9c\r\n]*(?:\x1b\\|\x9c)"
)

UNSUPPORTED_MESSAGE = "Kein unterstützter Paketmanager (apt, dnf, apk) gefunden."
REFRESH_PERMISSION_MESSAGE = (
    "Paketlisten konnten nicht neu geladen werden, weil root-Rechte fehlen. Unter „Server & Zugänge“ "
    "den Server mit „Root-Rechte ohne Passwort“ neu einrichten und erneut prüfen."
)
REFRESH_ENTERPRISE_MESSAGE = (
    "Die Proxmox-Enterprise-Paketquelle verlangt ein Abo (401). Ohne Abo die Quelle "
    "„pve-no-subscription“ nutzen und die Enterprise-Quelle abschalten. Die übrigen Quellen wurden geladen."
)

STATUS_ERRORS = {
    "dpkg": ("Die Paketverwaltung meldet einen dpkg-Fehler. Auf dem Server „sudo dpkg --configure -a“ ausführen, "
             "die dort angezeigten Fehler beheben und anschließend erneut prüfen."),
    "locked": ("Die Paketverwaltung ist durch einen anderen Vorgang gesperrt. Bitte warten, bis dieser beendet ist, "
               "und anschließend erneut prüfen. Sperrdateien nicht löschen."),
    "permission": ("Für die Paketprüfung fehlen Root-Rechte. Unter „Server & Zugänge“ den Server mit "
                   "„Root-Rechte ohne Passwort“ neu einrichten und anschließend erneut prüfen."),
    "timeout": ("Zeitüberschreitung bei der Update-Suche. Der Server hat innerhalb des Zeitlimits nicht geantwortet. "
                "Bitte anschließend erneut prüfen."),
    "detection": ("Die Paketprüfung hat kein vollständiges, lesbares Ergebnis geliefert. Die Verbindung zum Server "
                  "prüfen und anschließend erneut prüfen."),
}


def detection_step(output: str) -> str:
    output = strip_terminal_control_sequences(_STATUS_CONTROL_RE.sub("", output))
    sections, _, duplicate = _sections(output)
    manager = (sections.get("pm") or [None])[0]
    if manager not in {"apt", "dnf", "apk", "none"}:
        return "Paketmanager erkennen"
    list_lines = sections.get("list", [])
    list_codes = _exit_codes(list_lines, _LIST_RC_RE)
    list_lines = [line.removeprefix(_STATUS_DATA_PREFIX).strip() for line in list_lines]
    if (duplicate and "end" not in sections) or _package_list_failed(manager, list_lines, list_codes):
        return "Paketliste lesen"
    refresh_codes = _exit_codes(sections.get("refresh", []), _REFRESH_RC_RE)
    if (refresh_codes and refresh_codes != ["0"]) or ("refresh" in sections and "list" not in sections and not refresh_codes):
        return "Paketlisten neu laden"
    if not list_codes:
        return "Paketliste lesen"
    if "end" not in sections:
        if manager == "apt" and "phasing" in sections and _trial_runs(sections["phasing"]) is None:
            return "APT-Probeläufe ausführen"
        return "Ergebnis abschließen"
    return "Paketliste auswerten"


def status_error_kind(output: str, *, stderr: str = "") -> str | None:
    """Bekannte Fehler der Paketverwaltung von leeren Ergebnissen unterscheiden."""
    diagnostics = output.split("\n")
    if stderr:
        diagnostics.extend(strip_terminal_control_sequences(stderr).splitlines())
    text = "\n".join(line for line in diagnostics
                     if not (_APT_RE.match(line) or _DNF_RE.match(line) or _APK_RE.match(line))
                     and not line.startswith(("inst ", "all ", "Conf ", "Remv "))).casefold()
    if any(word in text for word in ("permission denied", "operation not permitted", "are you root", "not root",
                                     "must be root", "superuser privileges", "superuser privilege", "a password is required",
                                     "not in the sudoers", "a terminal is required", "no tty present")):
        return "permission"
    if any(word in text for word in ("could not get lock", "unable to acquire", "unable to lock", "held by process",
                                     "resource temporarily unavailable", "database is locked", "waiting for cache lock",
                                     "another app is currently holding")):
        return "locked"
    if any(word in text for word in ("timed out", "timeout expired", "timeout:", "command timeout", "zeitüberschreitung")):
        return "timeout"
    if re.search(r"\bdpkg\b[^\n]*\b(?:error|fehler|interrupted|failed)\b|\b(?:error|fehler)\b[^\n]*\bdpkg\b", text):
        return "dpkg"
    return None


# Gültige UTF-8-Zeichen als Ganzes lesen, da ihre Folgebytes wie einzelne C1-Steuerzeichen aussehen können.
_APT_STRIP_CONTROLS_AWK = (
    r'BEGIN { esc["\220"] = esc["\302\220"] = "\033P"; '
    r'esc["\233"] = "\302\233"; esc["\234"] = esc["\302\234"] = "\033\\"; '
    r'esc["\235"] = esc["\302\235"] = "\033]" } '
    r'{ rest = $0; clean = ""; '
    r'while (match(rest, /[\220\233-\235]|[\302-\337][\200-\277]|[\340-\357][\200-\277][\200-\277]|'
    r'[\360-\364][\200-\277][\200-\277][\200-\277]/)) { '
    r'seq = substr(rest, RSTART, RLENGTH); '
    r'clean = clean substr(rest, 1, RSTART - 1) ((seq in esc) ? esc[seq] : seq); '
    r'rest = substr(rest, RSTART + RLENGTH) } '
    r'$0 = clean rest; '
    r'gsub(/\033\][^\007\033]*(\007|\033\\)|\033P[^\033\r]*\033\\|'
    r'(\033\[|\302\233)[0-?]*[ -\/]*[@-~]|\033[ -\/]*[0-~]/, "") }'
)


_SCRUB_URLS = "sed -E 's#(https?://)[^/[:space:]]*@#\\1#g'"


REFRESH_COMMAND = (
    "refresh_rc=0; refresh_out=; if command -v apt-get >/dev/null 2>&1; then "
    "refresh_out=$(LC_ALL=C apt-get update -qq 2>&1) || refresh_rc=$?; "
    "refresh_out=$(printf '%s\\n' \"$refresh_out\" | LC_ALL=C awk -v failed=\"$refresh_rc\" "
    f"'{_APT_STRIP_CONTROLS_AWK} /^(E|Err|W):/ || (failed && !/^(Hit|Get|Ign):/)') || exit 1; "
    "elif command -v dnf >/dev/null 2>&1; then refresh_out=$(LC_ALL=C dnf -q makecache 2>&1) || refresh_rc=$?; "
    "elif command -v apk >/dev/null 2>&1; then refresh_out=$(LC_ALL=C apk update -q 2>&1) || refresh_rc=$?; "
    f"fi; refresh_out=$(printf '%s\\n' \"$refresh_out\" | {_SCRUB_URLS}) || exit 1; "
    "refresh_out=$(printf '%s\\n' \"$refresh_out\" | tail -n 20) || exit 1; "
    "refresh_out=$(printf '%s\\n' \"$refresh_out\" | cut -c 1-500) || exit 1; "
    "printf '%s\\n' \"$refresh_out\"; (exit \"$refresh_rc\")"
)
"""Paketlisten neu laden (braucht root); das Hilfsskript macht dasselbe mit `refresh-packages`."""


_APT_TRIAL_AWK = (
    f"{_APT_STRIP_CONTROLS_AWK} "
    '$1 == "Inst" { print kind " " $2; next } '
    f'failed && n++ < 20 {{ print "{_STATUS_DATA_PREFIX}" $0 }}'
)


# Was „Alle einspielen“ einspielen würde, einmal wie eingestellt und einmal mit allen schrittweise verteilten Updates:
# Was nur im zweiten Lauf dabei ist, hält apt wegen Phasing zurück. Fest "C", nur simuliert, braucht kein root.
# Jeder Lauf meldet seinen Exit-Code, denn ein gescheiterter Lauf liefert keine Zeilen und sähe sonst aus wie 0.
# Fehlerzeilen eines gescheiterten Laufs: höchstens 20, ohne Zugangsdaten, gekürzt wie bei REFRESH_COMMAND.
PHASING_COMMAND = (
    "phasing_trial() { phasing_kind=$1; shift; "
    "phasing_out=$(LC_ALL=C apt-get -s \"$@\" upgrade --with-new-pkgs 2>&1); phasing_rc=$?; "
    "phasing_out=$(printf '%s\\n' \"$phasing_out\" | LC_ALL=C awk -v failed=\"$phasing_rc\" -v kind=\"$phasing_kind\" "
    f"'{_APT_TRIAL_AWK}') || return 1; "
    f"phasing_out=$(printf '%s\\n' \"$phasing_out\" | {_SCRUB_URLS}) || return 1; "
    "echo \"rc $phasing_kind $phasing_rc\"; printf '%s\\n' \"$phasing_out\" | cut -c 1-500; }; "
    "echo @@phasing; if command -v apt-get >/dev/null 2>&1; then "
    "phasing_trial inst && phasing_trial all -o APT::Get::Always-Include-Phased-Updates=true || exit 1; fi; "
)


def status_command(*, refresh: bool) -> str:
    """Befehl, der den Update-Stand liest; mit `refresh` lädt er vorher die Paketlisten neu (braucht root)."""
    refresh_part = ""
    if refresh:
        refresh_part = (
            "echo @@refresh; status_out=$( "
            f"{via_helper(['refresh-packages'], REFRESH_COMMAND, version=HELPER_READ_VERSION, required=False)} ); "
            "status_rc=$?; printf '%s\\n' \"$status_out\" | status_data || exit 1; echo \"rc refresh $status_rc\"; "
        )
    # Ein Präfix pro Datenzeile hält Unterbefehle von Abschnittsmarken und Rückgabecodes getrennt.
    return (
        "export LC_ALL=C; "
        f"""status_data() {{ awk '{{ print "{_STATUS_DATA_PREFIX}" $0 }}'; }}; """
        "status_list() { status_out=$(\"$@\" 2>&1); status_rc=$?; "
        "printf '%s\\n' \"$status_out\" | status_data || exit 1; echo \"rc list $status_rc\"; }; "
        "echo @@pm; if command -v apt-get >/dev/null 2>&1; then echo apt; "
        "elif command -v dnf >/dev/null 2>&1; then echo dnf; elif command -v apk >/dev/null 2>&1; then echo apk; else echo none; fi; "
        + refresh_part
        + "echo @@list; if command -v apt-get >/dev/null 2>&1; then status_list apt list --upgradable; "
        "elif command -v dnf >/dev/null 2>&1; then status_list dnf -q check-update; "
        "elif command -v apk >/dev/null 2>&1; then status_list apk version -l '<'; fi; "
        + PHASING_COMMAND
        + "echo @@held; if command -v apt-mark >/dev/null 2>&1; then apt-mark showhold 2>/dev/null | status_data || exit 1; fi; "
        "echo @@pve; if command -v pveversion >/dev/null 2>&1; then echo yes; else echo no; fi; "
        "echo @@security; if command -v dnf >/dev/null 2>&1; then "
        "dnf -q updateinfo list --security 2>/dev/null | status_data || exit 1; fi; "
        "echo @@reboot; if [ -f /var/run/reboot-required ]; then echo yes; "
        "cat /var/run/reboot-required.pkgs 2>/dev/null | status_data || exit 1; "
        "elif command -v needs-restarting >/dev/null 2>&1 && ! needs-restarting -r >/dev/null 2>&1; then echo yes; else echo no; fi; "
        "echo @@kernel; uname -r | status_data || exit 1; "
        "echo @@kernels; ls -1 /boot/vmlinuz-* 2>/dev/null | sed 's#.*/vmlinuz-##' | status_data || exit 1; "
        "echo @@uptime; cut -d' ' -f1 /proc/uptime | status_data || exit 1; "
        "echo @@unattended; if command -v apt-get >/dev/null 2>&1; then "
        "if dpkg -s unattended-upgrades >/dev/null 2>&1; then echo yes; else echo no; fi; else echo n/a; fi; "
        "echo @@end"
    )


@dataclass
class Package:
    name: str
    new_version: str
    current_version: str | None = None
    repo: str | None = None
    security: bool = False
    phased: bool = False
    """apt hält das Update auf diesem Rechner noch zurück, weil Ubuntu es schrittweise verteilt (Phasing)."""
    kept_back: bool = False
    """Kommt nur mit `full-upgrade`, weil dafür andere Pakete ersetzt oder entfernt werden müssten."""
    held: bool = False
    """Auf dem Server mit `apt-mark hold` gesperrt."""

    @property
    def installable(self) -> bool:
        return not (self.phased or self.kept_back or self.held)

    def as_dict(self) -> dict[str, object]:
        return {"name": self.name, "new_version": self.new_version, "current_version": self.current_version,
                "repo": self.repo, "security": self.security, "phased": self.phased, "kept_back": self.kept_back,
                "held": self.held}


@dataclass
class UpdateStatus:
    manager: str | None
    packages: list[Package] = field(default_factory=list)
    reboot_required: bool = False
    reboot_reasons: list[str] = field(default_factory=list)
    kernel: str | None = None
    latest_kernel: str | None = None
    uptime_s: float | None = None
    unattended: bool | None = None
    refresh_error: str | None = None
    error: str | None = None
    error_kind: str | None = None
    unsupported: bool = False
    """Kein bekannter Paketmanager (z. B. ein NAS): kein Fehler, nur „nicht unterstützt“, ohne Warnung."""
    phasing: str = "none"
    """`checked`: beide Probeläufe von apt liefen durch; `unavailable`: einer scheiterte, die Zahl ist unbekannt; `none`: kein apt."""
    pve: bool = False
    """`pveversion` ist da: „Alle Updates“ kann hier dist-upgrade nehmen (Einstellung `proxmox_dist_upgrade`)."""

    @property
    def security_count(self) -> int:
        return sum(1 for p in self.packages if p.security)

    @property
    def phased_count(self) -> int | None:
        if self.phasing == "unavailable":
            return None
        return sum(1 for p in self.packages if p.phased)

    @property
    def kept_back_count(self) -> int | None:
        if self.phasing == "unavailable":
            return None
        return sum(1 for p in self.packages if p.kept_back)

    def as_dict(self) -> dict[str, object]:
        return {
            "manager": self.manager, "packages": [p.as_dict() for p in self.packages], "count": len(self.packages),
            "security_count": self.security_count, "phased_count": self.phased_count, "reboot_required": self.reboot_required,
            "reboot_reasons": self.reboot_reasons, "kernel": self.kernel, "latest_kernel": self.latest_kernel,
            "uptime_s": self.uptime_s, "unattended": self.unattended, "refresh_error": self.refresh_error, "error": self.error,
            "unsupported": self.unsupported, "error_kind": self.error_kind, "phasing": self.phasing, "pve": self.pve,
            "kept_back_count": self.kept_back_count,
            "held_count": sum(1 for p in self.packages if p.held),
            "installable_count": sum(1 for p in self.packages if p.installable),
            "installable_security_count": sum(1 for p in self.packages if p.security and p.installable),
        }


def _list_ok(manager: str, lines: list[str]) -> bool:
    codes = [m.group(1) for raw in lines if (m := _LIST_RC_RE.fullmatch(raw.strip()))]
    if codes != ["0"] and (manager != "dnf" or codes != ["100"]):
        return False
    data = (raw.removeprefix(_STATUS_DATA_PREFIX).strip() for raw in lines)
    return not any(line.startswith(("E:", "Error:", "ERROR:", "error:")) and not _SOURCE_ERROR_RE.match(line)
                   for line in data)


def _complete_status_block(block: dict[str, list[str]]) -> bool:
    managers = [line.strip() for line in block["pm"] if line.strip()]
    if len(managers) != 1:
        return False
    manager = managers[0]
    listing = block.get("list", [])
    if manager == "none":
        return not any(line.strip() for line in listing)
    return manager in _PACKAGE_MANAGERS and _list_ok(manager, listing)


def _sections(output: str) -> tuple[dict[str, list[str]], list[str], bool]:
    """Liest Status und Vorspann und meldet doppelte Listen oder vollständige Blöcke."""
    first: dict[str, list[str]] = {}
    block = first
    preamble: list[str] = []
    current: str | None = None
    for raw in output.split("\n"):
        if match := _STATUS_SECTION_RE.fullmatch(raw.strip()):
            section = match.group(1)
            if current is None and section != "pm":
                continue
            if current == "end" and section != "pm":
                continue
            if section == "pm" and (current == "end" or block is not first):
                block = {}
            if section == "list" and section in block:
                if block is first:
                    return first, preamble, True
                current = "end"
                continue
            current = section
            block[current] = []
            if current == "end" and block is not first and _complete_status_block(block):
                return first, preamble, True
        elif current is None:
            preamble.append(raw)
        elif current != "end":
            block[current].append(raw)
    return first, preamble, False


def _status_diagnostics(sections: dict[str, list[str]], preamble: list[str]) -> str:
    diagnostics = list(preamble)
    for section, lines in sections.items():
        source = False
        for raw in lines:
            line = raw.removeprefix(_STATUS_DATA_PREFIX)
            source = section in {"refresh", "list", "phasing"} and (
                bool(_SOURCE_ERROR_RE.match(line.strip())) or source and line[:1].isspace()
            )
            if not source:
                diagnostics.append(line)
    return "\n".join(diagnostics)


def _exit_codes(lines: list[str], pattern: re.Pattern[str]) -> list[str]:
    return [match[1] for line in lines if (match := pattern.fullmatch(line.strip()))]


def _package_list_failed(manager: str | None, lines: list[str], codes: list[str]) -> bool:
    if codes and codes != ["0"] and not (manager == "dnf" and codes == ["100"]):
        return True
    return any(line.startswith(("E:", "Error:", "ERROR:", "error:")) and not _SOURCE_ERROR_RE.match(line) for line in lines)


# "openssl/stable-security 3.0.14-1~deb12u2 amd64 [upgradable from: 3.0.13-1~deb12u1]"
_APT_RE = re.compile(r"^(?P<name>[^/\s]+)/(?P<repo>\S+)\s+(?P<new>\S+)\s+\S+(?:\s+\[upgradable from: (?P<old>[^\]]+)\])?")
# "kernel-core.x86_64   6.8.9-300.fc40   updates"
_DNF_RE = re.compile(r"^(?P<name>[^\s]+)\.(?P<arch>[A-Za-z0-9_]+)\s+(?P<new>\S+)\s+(?P<repo>\S+)$")
# "busybox-1.36.1-r15 < 1.36.1-r16"
_APK_RE = re.compile(r"^(?P<full>\S+)\s+<\s+(?P<new>\S+)")


def _run_names(lines: list[str]) -> dict[str, set[str]]:
    """Was die beiden Probeläufe einspielen würden (`inst` wie eingestellt, `all` mit Phasing); ohne Architektur wie in
    `apt list`."""
    found: dict[str, set[str]] = {"inst": set(), "all": set()}
    for line in lines:
        kind, _, name = line.partition(" ")
        name = name.split(":", 1)[0]
        if kind in found and _PKG_NAME_RE.match(name):
            found[kind].add(name)
    return found


def _trial_runs(lines: list[str]) -> dict[str, set[str]] | None:
    """Wie `_run_names`, aber `None`, wenn einer der beiden Probeläufe fehlt oder mit einem Fehler endete."""
    codes: dict[str, str] = {}
    for line in lines:
        # Nur echte Leerzeichen: Ein Paketname mit anderem Leerraum könnte sonst eine eigene Zeile vortäuschen.
        if m := _PHASING_RC_RE.fullmatch(line.strip()):
            codes[m.group(1)] = m.group(2)
    if codes.get("inst") != "0" or codes.get("all") != "0":
        return None
    return _run_names([line.strip() for line in lines])


def _held_names(lines: list[str]) -> set[str]:
    """Mit `apt-mark hold` gesperrte Pakete, ohne Architektur."""
    names = {line.split(":", 1)[0] for line in lines}
    return {n for n in names if _PKG_NAME_RE.match(n)}


def _apk_name(full: str) -> tuple[str, str | None]:
    m = re.match(r"^(?P<name>.+?)-(?P<ver>\d[^-]*-r\d+)$", full)
    return (m.group("name"), m.group("ver")) if m else (full, None)


def parse_status(output: str, *, stderr: str = "", exit_code: int | None = 0) -> UpdateStatus:
    output = strip_terminal_control_sequences(_STATUS_CONTROL_RE.sub("", output))
    sections, preamble, duplicate = _sections(output)
    manager = next((line.strip() for line in sections.get("pm", []) if line.strip()), None)
    if duplicate:
        return UpdateStatus(manager=manager if manager in _PACKAGE_MANAGERS else None,
                            error=STATUS_ERRORS["detection"], error_kind="detection")
    error_kind = status_error_kind(_status_diagnostics(sections, preamble), stderr=stderr)
    command_codes = [m.group(1) for section in ("list", "refresh", "phasing") for line in sections.get(section, [])
                     if (m := re.fullmatch(r"rc (?:list|refresh|inst|all) (\d+)", line.strip()))]
    if not error_kind and (exit_code in {124, 137} or any(code in {"124", "137"} for code in command_codes)):
        error_kind = "timeout"
    if error_kind and (manager not in _PACKAGE_MANAGERS or "end" not in sections or "list" not in sections):
        return UpdateStatus(manager=manager if manager in _PACKAGE_MANAGERS else None,
                            error=STATUS_ERRORS[error_kind], error_kind=error_kind)
    if not error_kind and (exit_code != 0 or "end" not in sections or manager not in _PACKAGE_MANAGERS | {"none"}):
        return UpdateStatus(manager=manager if manager in _PACKAGE_MANAGERS else None,
                            error=STATUS_ERRORS["detection"], error_kind="detection")
    if manager == "none":
        return UpdateStatus(manager=None, error=UNSUPPORTED_MESSAGE, unsupported=True)
    if not error_kind and not _list_ok(manager, sections.get("list", [])):
        return UpdateStatus(manager=manager, error=STATUS_ERRORS["detection"], error_kind="detection")
    refresh_codes = _exit_codes(sections.get("refresh", []), _REFRESH_RC_RE)
    runs = _trial_runs(sections.get("phasing", [])) if manager == "apt" else None
    s = {section: [line for raw in lines if (line := raw.removeprefix(_STATUS_DATA_PREFIX).strip())]
         for section, lines in sections.items()}

    packages: list[Package] = []
    dnf_security: set[str] = set()
    for line in s.get("security", []):
        # "FEDORA-2024-1a2b3c Important/Sec. openssl-libs-1:3.2.1-2.fc40.x86_64"
        parts = line.split()
        if len(parts) >= 3:
            dnf_security.add(re.sub(r"-\d.*$", "", parts[-1]))

    inst, every = (runs["inst"], runs["all"]) if runs is not None else (set(), set())
    held = _held_names(s.get("held", [])) if manager == "apt" else set()
    for line in s.get("list", []):
        if manager == "apt":
            m = _APT_RE.match(line)
            if m:
                name, repo = m.group("name"), m.group("repo")
                is_held = name in held
                # Gesperrte zählen für sich. Von den übrigen ist verzögert, was nur der Lauf mit Phasing einspielt, und
                # zurückgehalten, was keiner der beiden einspielt: Das bräuchte full-upgrade.
                planned = runs is not None and not is_held and name not in inst
                packages.append(Package(name=name, new_version=m.group("new"), current_version=m.group("old"),
                                        repo=repo, security=bool(_SECURITY_RE.search(repo)),
                                        phased=planned and name in every, kept_back=planned and name not in every,
                                        held=is_held))
        elif manager == "dnf":
            if line.startswith(("Obsoleting", "Last metadata", "Security:")):
                continue
            m = _DNF_RE.match(line)
            if m:
                name = m.group("name")
                packages.append(Package(name=name, new_version=m.group("new"), repo=m.group("repo"), security=name in dnf_security))
        elif manager == "apk":
            m = _APK_RE.match(line)
            if m:
                name, old = _apk_name(m.group("full"))
                packages.append(Package(name=name, new_version=m.group("new"), current_version=old))

    reboot_lines = s.get("reboot", [])
    reboot = bool(reboot_lines) and reboot_lines[0] == "yes"
    reasons = [p for p in reboot_lines[1:] if p != "yes"][:20]
    kernel = (s.get("kernel") or [None])[0]
    latest = _latest_kernel(kernel, s.get("kernels", [])) if kernel else None
    # Debian/Proxmox legen /var/run/reboot-required nicht an, darum zusätzlich der Kernelvergleich.
    if kernel and latest and latest != kernel and _version_key(latest) > _version_key(kernel):
        reboot = True
        reasons.insert(0, f"neuer Kernel {latest} (läuft: {kernel})")
    try:
        uptime = float((s.get("uptime") or ["x"])[0])
    except ValueError:
        uptime = None
    unattended_raw = (s.get("unattended") or ["n/a"])[0]
    refresh_error = None
    refresh_lines = s.get("refresh", [])
    bad = [ln for ln in refresh_lines if ln.startswith(("E:", "Err:", "Error", "ERROR", "error:"))
           or "Permission denied" in ln or _SOURCE_ERROR_RE.match(ln)]
    if not error_kind and refresh_codes and refresh_codes != ["0"] and not bad:
        error_kind = "detection"
    bad.extend(ln for ln in s.get("list", []) if _SOURCE_ERROR_RE.match(ln))
    if any("Permission denied" in ln or "are you root" in ln for ln in bad):
        refresh_error = REFRESH_PERMISSION_MESSAGE
    elif any(_names_host(ln, PROXMOX_ENTERPRISE_HOST) for ln in bad):
        refresh_error = REFRESH_ENTERPRISE_MESSAGE
    elif bad:
        refresh_error = f"Nicht alle Paketquellen erreichbar: {_URL_CREDENTIALS_RE.sub(r'\1', bad[0])[:200]}"

    packages.sort(key=lambda p: (not p.security, p.name))
    if manager != "apt":
        phasing = "none"
    else:
        phasing = "checked" if runs is not None else "unavailable"
    return UpdateStatus(
        manager=manager, packages=packages, reboot_required=reboot, reboot_reasons=reasons, kernel=kernel,
        latest_kernel=latest, uptime_s=uptime, unattended=True if unattended_raw == "yes" else False if unattended_raw == "no" else None,
        refresh_error=refresh_error, error=STATUS_ERRORS[error_kind] if error_kind else None, error_kind=error_kind,
        phasing=phasing, pve=manager == "apt" and (s.get("pve") or ["no"])[0] == "yes",
    )


PROXMOX_ENTERPRISE_HOST = "enterprise.proxmox.com"
_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)


def _names_host(line: str, host: str) -> bool:
    """Nennt die Zeile eine Adresse auf genau diesem Rechner? Verglichen wird der Hostname, kein Teilstring."""
    for match in _URL_RE.finditer(line):
        try:
            hostname = urlsplit(match.group(0)).hostname
        except ValueError:
            continue
        if hostname == host:
            return True
    return False


def _version_key(version: str) -> tuple[tuple[int, int | str], ...]:
    """Grober Versionsvergleich für Kernel-Namen ("6.8.12-4-pve" < "6.8.12-10-pve")."""
    # Zahl und Text nie direkt vergleichen ((0, Zahl) vor (1, Text)), sonst TypeError ("rpi-v8" gegen "rpi-2712").
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"[.\-+~]", version) if p)


# "6.8.12-4-pve" -> Art "-pve", "6.1.0-25-amd64" -> "-amd64", "6.12.47+rpt-rpi-2712" -> "+rpt-rpi-2712"
_KERNEL_RE = re.compile(r"^\d+(?:\.\d+)*(?:-\d+)?(?P<flavor>.*)$")


def _kernel_flavor(version: str) -> str | None:
    m = _KERNEL_RE.match(version)
    return m.group("flavor") if m else None


def _latest_kernel(running: str, installed: list[str]) -> str | None:
    """Neuester installierter Kernel derselben Art wie der laufende (auf dem Pi liegen rpi-v8 und rpi-2712 nebeneinander)."""
    flavor = _kernel_flavor(running)
    same = [k for k in installed if flavor is not None and _kernel_flavor(k) == flavor]
    return max(same, key=_version_key) if same else None


# --- Einspielen ---------------------------------------------------------------

UPGRADE_DONE = "@@upgrade-done"
REBOOT_MARK = "@@reboot-required"

_APT_OPTS = "-y -q -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"


def runnable(st: dict[str, Any], mode: str, *, full_upgrade: bool = False) -> int:
    """Wie viele Updates ein Lauf dieser Art einspielen würde; mit `full_upgrade` (dist-upgrade) auch die zurückgehaltenen.
    Ein Stand ohne Einteilung (ältere Version) zählt alle außer den verzögerten."""
    if mode == "security":
        if not security_known(st):
            return 0
        return int(st.get("installable_security_count", st.get("security_count")) or 0)
    extra = int(st.get("kept_back_count") or 0) if full_upgrade else 0
    if "installable_count" in st:
        return int(st["installable_count"] or 0) + extra
    return int(st.get("count") or 0) - int(st.get("phased_count") or 0) + extra


def not_installable(st: dict[str, Any], mode: str, *, full_upgrade: bool = False) -> dict[str, int]:
    """Was ein Lauf dieser Art auslässt, je Grund; zusammen mit `runnable` ergibt das alle offenen Updates der Art."""
    if "installable_count" not in st:
        # Ein älterer Stand kennt höchstens die Zahl der verzögerten, und die zählt nur für „Alle Updates“.
        return {"phased": int(st.get("phased_count") or 0) if mode == "all" else 0, "kept_back": 0, "held": 0}
    if mode == "security":
        sec = [p for p in st.get("packages") or [] if p.get("security")]
        counts = {flag: sum(1 for p in sec if p.get(flag)) for flag in ("phased", "kept_back", "held")}
        if not security_known(st):
            # Ohne Probeläufe ist jedes nicht gesperrte Sicherheitsupdate ungeklärt, ein gezielter Lauf entfällt.
            counts["unknown"] = int(st.get("security_count") or len(sec)) - counts["held"]
        return counts
    return {"phased": int(st.get("phased_count") or 0), "kept_back": 0 if full_upgrade else int(st.get("kept_back_count") or 0),
            "held": int(st.get("held_count") or 0)}


def reasons_text(counts: dict[str, int]) -> str:
    """„2 durch Phasing verzögert, 3 zurückgehalten, 1 gesperrt“; leer, wenn nichts ausgelassen wird."""
    return ", ".join(f"{counts[key]} {label}" for key, label in REASON_LABEL.items() if counts.get(key))


REASON_LABEL = {"phased": "durch Phasing verzögert", "kept_back": "zurückgehalten", "held": "gesperrt",
                "unknown": "nicht prüfbar"}

SECURITY_UNKNOWN_MESSAGE = (
    "Sicherheitsupdates lassen sich hier gerade nicht gezielt einspielen: apt konnte die Probe-Installation nicht "
    "durchrechnen, ob ein Paket zurückgehalten ist, bleibt deshalb offen. Den Grund zeigt „apt-get -s upgrade“ auf dem "
    "Server, danach „Prüfen“."
)


def security_known(st: dict[str, Any]) -> bool:
    """Lässt sich sagen, welche Sicherheitsupdates gezielt einspielbar sind? Nicht, wenn die Probeläufe von apt scheiterten."""
    return st.get("phasing") != "unavailable"


def held_back_message(st: dict[str, Any], mode: str, *, full_upgrade: bool = False) -> str:
    what = "Sicherheitsupdates" if mode == "security" else "Updates"
    reasons = reasons_text(not_installable(st, mode, full_upgrade=full_upgrade))
    return (f"Die offenen {what} lassen sich hier gerade nicht einspielen" + (f" ({reasons})" if reasons else "")
            + ". Was zu tun ist, steht beim Server in der Update-Zentrale.")


def security_names(packages: list[dict[str, Any]]) -> list[str]:
    """Sicherheitsupdates für `install --only-upgrade`, nur einspielbare: `install` würde Phasing übergehen, für ein
    zurückgehaltenes Paket andere entfernen und bei einem gesperrten abbrechen."""
    return [p["name"] for p in packages
            if p.get("security") and not p.get("phased") and not p.get("kept_back") and not p.get("held")]


def full_upgrade_here(settings: dict[str, Any], st: dict[str, Any] | None) -> bool:
    """Nimmt „Alle Updates“ hier dist-upgrade? Dieselbe Bedingung wie im Befehl: Einstellung an und `pveversion` vorhanden."""
    return bool(settings.get("proxmox_dist_upgrade")) and (st or {}).get("pve") is True


def wants_dist_upgrade(settings: dict[str, Any], manager: str, mode: str) -> bool:
    """Soll diese von Hand ausgelöste Aktion `dist-upgrade` nehmen (apt, „Alle Updates“, Einstellung an)?"""
    # Das Ergebnis steht im Plan der Aktion (`dist_upgrade`): eine später geänderte Einstellung ändert
    # einen schon vorgeschlagenen Befehl nicht. Automatische Läufe nehmen nie dist-upgrade, es schaut niemand vorher hin.
    return bool(settings.get("proxmox_dist_upgrade")) and manager == "apt" and mode == "all"


def upgrade_command(manager: str, mode: str, security_packages: list[str] | None = None, *, dist_upgrade: bool = False) -> str:
    """Befehl für mode "all", "security" (nur Sicherheitsupdates) oder "cleanup" (Altlasten entfernen).

    `dist_upgrade` gilt nur für apt und "all" und nur auf Proxmox (`pveversion` vorhanden)."""
    tail = f"; R=$?; echo '{UPGRADE_DONE}'; [ -f /var/run/reboot-required ] && echo '{REBOOT_MARK}'; exit $R"
    if manager == "apt":
        prefix = "export DEBIAN_FRONTEND=noninteractive; apt-get update -q"
        if mode == "all":
            # `--with-new-pkgs` zieht neue Abhängigkeiten (z. B. einen neuen Kernel) mit, entfernt aber nie Pakete.
            # Proxmox verlangt dist-upgrade, das auch ersetzen oder entfernen darf.
            if dist_upgrade:
                return (f"{prefix} && if command -v pveversion >/dev/null 2>&1; then apt-get {_APT_OPTS} dist-upgrade; "
                        f"else apt-get {_APT_OPTS} upgrade --with-new-pkgs; fi{tail}")
            return f"{prefix} && apt-get {_APT_OPTS} upgrade --with-new-pkgs{tail}"
        if mode == "security":
            # apt kennt keinen Sicherheitsfilter: gezielt nur die zuletzt als Sicherheitsupdate erkannten Pakete.
            names = [n for n in (security_packages or []) if _PKG_NAME_RE.match(n)]
            if not names:
                raise ValueError("Keine Sicherheitsupdates offen.")
            return f"{prefix} && apt-get {_APT_OPTS} install --only-upgrade {' '.join(shlex.quote(n) for n in names)}{tail}"
        if mode == "cleanup":
            return f"export DEBIAN_FRONTEND=noninteractive; apt-get -y -q autoremove --purge && apt-get clean{tail}"
    if manager == "dnf":
        if mode == "all":
            return f"dnf -y upgrade{tail}"
        if mode == "security":
            return f"dnf -y upgrade --security{tail}"
        if mode == "cleanup":
            return f"dnf -y autoremove && dnf clean packages{tail}"
    if manager == "apk":
        if mode in ("all", "security"):
            return f"apk update -q && apk upgrade{tail}"
        if mode == "cleanup":
            return f"apk cache clean 2>/dev/null; true{tail}"
    raise ValueError(f"Nicht unterstützt: {manager}/{mode}")


def upgrade_args(manager: str, mode: str, security_packages: list[str] | None = None, *,
                 dist_upgrade: bool = False) -> list[str] | None:
    """Derselbe Lauf wie `upgrade_command` als Angaben für `shield-root upgrade-start <lauf-id> ...` (ab Version 4):
    Paketmanager, Art, `dist` oder `plain` und bei apt und "security" die Paketnamen. ValueError wie dort. `None`, wenn
    ein Name nur dank `$` vor einem Zeilenumbruch den Filter passiert: Das Skript lehnte ihn ab, der Lauf geht dann
    ohne Hilfsskript."""
    upgrade_command(manager, mode, security_packages, dist_upgrade=dist_upgrade)
    names = [n for n in (security_packages or []) if _PKG_NAME_RE.match(n)] if (manager, mode) == ("apt", "security") else []
    if not all(_PKG_NAME_RE.fullmatch(n) for n in names):
        return None
    return [manager, mode, "dist" if dist_upgrade and (manager, mode) == ("apt", "all") else "plain", *names]


# Eine Minute Vorlauf: die SSH-Sitzung kann sauber antworten, bevor der Server weg ist.
REBOOT_COMMAND = (
    "if command -v shutdown >/dev/null 2>&1; then shutdown -r +1 'Neustart durch Nodvard Deck nach Updates' 2>&1; "
    "else (sleep 5; reboot) >/dev/null 2>&1 & echo 'Neustart in 5 Sekunden'; fi"
)

MODE_LABEL = {"all": "Alle Updates", "security": "Sicherheitsupdates", "cleanup": "Aufräumen", "reboot": "Neustart"}


@dataclass
class UpgradeResult:
    ok: bool
    upgraded: int = 0
    removed: int = 0
    reboot_required: bool = False
    summary: str = ""
    # Kurzfassung für Protokoll und Meldungen ohne Zeilen vom Server (nur mit Server-Recht sichtbar);
    # `None`: `summary` enthält selbst keine.
    public_summary: str | None = None
    # Das Dashboard wartet nicht mehr, der Lauf kann auf dem Server noch laufen.
    timed_out: bool = False
    # Pakete, die apt zurückhält, weil das Update andere ersetzen oder entfernen müsste.
    kept_back: list[str] = field(default_factory=list)
    aborted: bool = False  # Der Server hat den Abbruch ohne Rückgabecode bestätigt.
    error_kind: str | None = None

    @property
    def public(self) -> str:
        """Text für Protokoll und Meldungen (siehe `public_summary`)."""
        return self.summary if self.public_summary is None else self.public_summary


DETAILS_HINT = "Einzelheiten stehen in der Update-Zentrale."
"""Ersatz für Zeilen vom Server in Texten, die auch ohne Server-Recht sichtbar sind."""


_APT_SUMMARY_RE = re.compile(r"(\d+) upgraded, (\d+) newly installed, (\d+) to remove")
_APT_SUMMARY_DE_RE = re.compile(r"(\d+) aktualisiert, (\d+) neu installiert, (\d+) zu entfernen")


# "The following packages have been kept back:" bzw. "... zurückgehalten:", darunter die Namen eingerückt.
_KEPT_HEADER_RE = re.compile(r"(?:kept back|zur\S*ckgehalten)\s*:$", re.IGNORECASE)
KEPT_BACK_SHOWN = 5


def parse_kept_back(output: str) -> list[str]:
    """Namen der von apt zurückgehaltenen Pakete: aus dem apt-Abschnitt oder aus der Zeile `@@kept-back: a b c`.

    Die Zeile holt `detached.poll_command` aus dem Protokoll; bei langen Läufen fehlt der Abschnitt im Ende."""
    names: list[str] = []
    lines = output.splitlines()
    for i, raw in enumerate(lines):
        line = raw.strip()
        if line.startswith(KEPT_BACK_MARK):
            names += line[len(KEPT_BACK_MARK):].split()
        elif _KEPT_HEADER_RE.search(line):
            for nxt in lines[i + 1:]:
                if not nxt[:1].isspace() or not nxt.strip():
                    break
                names += nxt.split()
    return list(dict.fromkeys(n for n in names if _PKG_NAME_RE.match(n)))


def parse_upgrade_output(output: str, exit_code: int | None) -> UpgradeResult:
    upgraded = removed = 0
    m = _APT_SUMMARY_RE.search(output) or _APT_SUMMARY_DE_RE.search(output)
    if m:
        upgraded = int(m.group(1)) + int(m.group(2))
        removed = int(m.group(3))
    reboot = REBOOT_MARK in output
    ok = exit_code == 0
    public: str | None = None
    if not ok:
        public = "Fehlgeschlagen" + (f" (Rückgabecode {exit_code})" if exit_code is not None else "") + f". {DETAILS_HINT}"
        err = [ln.strip() for ln in output.splitlines() if ln.strip().startswith(("E:", "Error", "error:"))]
        summary = err[-1] if err else (output.strip().splitlines() or ["Fehlgeschlagen"])[-1]
    elif m:
        summary = f"{upgraded} Paket(e) aktualisiert" + (f", {removed} entfernt" if removed else "")
    else:
        summary = "Fertig."
    kept = parse_kept_back(output) if ok else []
    if kept:
        more = f" und {len(kept) - KEPT_BACK_SHOWN} weitere" if len(kept) > KEPT_BACK_SHOWN else ""
        summary += f" – {len(kept)} zurückgehalten ({', '.join(kept[:KEPT_BACK_SHOWN])}{more})"
    if reboot and ok:
        summary += " – Neustart nötig"
    return UpgradeResult(
        ok=ok, upgraded=upgraded, removed=removed, reboot_required=reboot, summary=summary[:300], public_summary=public,
        kept_back=kept,
    )


# Pakete, deren Update den Docker-Dienst (oder containerd darunter) neu startet: Die Container auf dem Server starten
# dann neu, auch Nodvard Deck, wenn es dort läuft. `docker-ce-cli`, Plugins und `runc` starten nichts neu.
_DOCKER_SERVICE_PACKAGES = frozenset({"docker.io", "docker-ce", "docker-engine", "moby-engine", "containerd", "containerd.io", "moby-containerd"})


def docker_packages(packages: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Docker-Pakete unter den offenen Updates: alle und nur die Sicherheitsupdates (je sortiert, ohne Doppelte)."""
    hits = [p for p in packages if isinstance(p, dict) and p.get("name") in _DOCKER_SERVICE_PACKAGES]
    return {
        "all": sorted({str(p["name"]) for p in hits}),
        "security": sorted({str(p["name"]) for p in hits if p.get("security")}),
    }
